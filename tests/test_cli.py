import json
import os
import signal
import subprocess
import sys
import time

import pytest

from conftest import CI, Project
from mac_gate.cli import main
from mac_gate.workflow import ACTIONS


def fork_pr(sha: str, *, fork: bool, branch: str = "feat/x") -> str:
    return json.dumps({"headRefOid": sha, "headRefName": branch, "isCrossRepository": fork})


def assert_no_vm_left(project: Project) -> None:
    created = [c[3] for c in project.calls("tart", "clone")]
    assert created
    assert created == [c[2] for c in project.calls("tart", "delete")]
    assert not list(project.state.glob("*.running"))


def test_success_without_publish_writes_nothing_to_github(project: Project) -> None:
    project.commit()
    assert main([]) == 0
    assert "entry=3.12 ci=true" in project.log_text()
    assert not project.calls("gh")
    assert_no_vm_left(project)


def test_publish_attests_the_commit_before_the_branch_is_pushed(project: Project) -> None:
    sha = project.commit()
    assert main(["--publish"]) == 0
    assert project.statuses() == ["local/macos (3.12)"]
    status = next(c for c in project.calls("gh", "api") if "/statuses/" in c[2])
    assert status[2] == f"repos/octo/demo/statuses/{sha}"
    assert "description=Passed locally: VM, macOS 15.7.7, Fake M1" in status
    # The commit reached origin, but no branch and no temporary ref stay there.
    remote = ["git", "--git-dir", str(project.origin)]
    subprocess.run([*remote, "cat-file", "-e", sha], check=True)
    refs = subprocess.run([*remote, "for-each-ref"], capture_output=True, text=True).stdout
    assert refs.split()[2:] == ["refs/heads/main"]
    assert not project.git("for-each-ref", "refs/mac-gate")


def test_failure_publishes_nothing(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    project.commit(step="exit 3")
    assert main(["--publish"]) == 1
    assert "failed at 'Check'" in capsys.readouterr().err
    assert not project.statuses()
    assert_no_vm_left(project)


def test_steps_stop_at_the_first_error(project: Project) -> None:
    project.commit(step="false\n          echo unreachable-$((1 + 1))")
    assert main([]) == 1
    assert "unreachable-2" not in project.log_text()


@pytest.mark.parametrize(("inputs", "commits"), [("", 1), ("with: {fetch-depth: 0}", 3)])
def test_box_gets_the_history_the_job_asks_for(project: Project, inputs: str, commits: int) -> None:
    ci = CI.replace("actions/checkout@abc", f"actions/checkout@abc\n        {inputs}")
    project.commit()
    sha = project.commit(
        step='echo "commits=$(git rev-list --count HEAD) $(git rev-parse HEAD)"', ci=ci
    )
    assert main([]) == 0
    assert f"commits={commits} {sha}\n" in project.log_text()
    assert not project.git("for-each-ref", "refs/mac-gate")


def test_step_allowed_to_fail_does_not_stop_the_job(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    allowed = "      - run: exit 4\n        continue-on-error: true\n      - name: Check"
    project.commit(ci=CI.replace("      - name: Check", allowed).replace("STEP", "true"))
    assert main(["--publish"]) == 0
    assert "exit 4: FAILED (exit 4), ignored as in the workflow" in capsys.readouterr().out
    assert "entry=3.12" in project.log_text()
    assert project.statuses() == ["local/macos (3.12)"]


def test_one_failing_entry_publishes_none(project: Project) -> None:
    project.commit(step='test "$PY" = 3.11')
    assert main(["--full", "--publish"]) == 1
    assert len(project.calls("tart", "clone")) == 2
    assert not project.statuses()


def test_release_branch_runs_the_full_matrix(project: Project) -> None:
    project.git("switch", "-qc", "release-please--branches--main")
    project.commit()
    assert main(["--publish"]) == 0
    assert project.statuses() == ["local/macos (3.11)", "local/macos (3.12)"]
    assert_no_vm_left(project)


def test_boot_failure_is_an_error(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_BOOT_FAILS", "1")
    project.commit()
    assert main(["--publish"]) == 1
    assert not project.statuses()
    assert_no_vm_left(project)


def test_vm_that_dies_during_a_step_is_an_error(project: Project) -> None:
    project.commit(step='rm "$FAKE_STATE"/*.running; sleep 0.2; kill -9 $$')
    assert main(["--publish"]) == 1
    assert not project.statuses()


def test_missing_image_is_reported_instead_of_downloaded(
    project: Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_IMAGE", "other")
    project.commit()
    assert main([]) == 1
    assert "tart pull" in capsys.readouterr().err
    assert not project.calls("tart", "clone")


def test_sigterm_deletes_the_vm(project: Project) -> None:
    project.commit(step="echo started-$((1 + 1)); sleep 60")
    code = "import sys; from mac_gate.cli import main; sys.exit(main(['--publish']))"
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 20
    while "started-2" not in project.log_text():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    start = time.monotonic()
    p.send_signal(signal.SIGTERM)
    p.communicate(timeout=20)
    assert p.returncode == 1
    assert time.monotonic() - start < 15  # did not wait for the step
    assert not project.statuses()
    assert_no_vm_left(project)


@pytest.mark.parametrize("place", ["VM", "host"])
def test_job_over_its_time_limit_is_stopped(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    place: str,
) -> None:
    monkeypatch.setattr("mac_gate.boxes.Host.system", lambda self: "test")
    monkeypatch.setenv("HOME", str(project.state))
    limit = "    runs-on: macos-15\n    timeout-minutes: 0.03\n"
    ci = CI.replace("    runs-on: macos-15\n", limit)
    # The child outlives its parent shell unless the whole group is killed.
    project.commit(step='(sleep 5; touch "$HOME/survived") & sleep 30', ci=ci)
    start = time.monotonic()
    args = ["--publish"] if place == "VM" else ["--publish", "--host"]
    assert main(args) == 1
    assert time.monotonic() - start < 5
    assert "time limit" in capsys.readouterr().err
    assert not project.statuses()
    time.sleep(max(0, 7 - (time.monotonic() - start)))
    assert not (project.state / "survived").exists()


def test_variables_set_by_an_action_reach_the_later_steps(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = 'echo export UV_PYTHON=3.12 >> "$GATE_TMP/env"'
    monkeypatch.setitem(ACTIONS, "octo/set", (set(), lambda inputs, entry: script))
    ci = CI.replace("      - name: Check", "      - uses: octo/set@x\n      - name: Check")
    project.commit(step='echo "uv=[$UV_PYTHON]"', ci=ci)
    assert main([]) == 0
    assert "uv=[3.12]" in project.log_text()


def test_uncommitted_changes_are_refused(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    (project.path / "new").touch()
    assert main([]) == 1
    assert "uncommitted" in capsys.readouterr().err


def test_commit_behind_main_is_refused(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    project.git("switch", "-q", "main")
    project.commit(step="echo newer")
    project.git("push", "-q", "origin", "main")
    project.git("switch", "-q", "feat/x")
    assert main([]) == 1
    assert "does not contain main" in capsys.readouterr().err


def test_only_the_owner_can_publish(
    project: Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAKE_LOGIN", "someone")
    project.commit()
    assert main(["--publish"]) == 1
    assert "only octo can attest" in capsys.readouterr().err
    assert not project.calls("tart")


def test_repository_that_ignores_statuses_is_refused(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    (project.path / ".github/scripts/ci-plan.sh").write_text("echo\n")
    project.commit()
    assert main(["--publish"]) == 1
    assert "does not read local attestations" in capsys.readouterr().err


def test_fork_never_runs_on_the_host(
    project: Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = project.commit(step='touch "$HOME/pwned"')
    monkeypatch.setenv("FAKE_PR", fork_pr(sha, fork=True))
    monkeypatch.setenv("HOME", str(project.state))
    assert main(["--pr", "5", "--host"]) == 1
    assert "only runs in a VM" in capsys.readouterr().err
    assert not (project.state / "pwned").exists()


def test_pr_tests_its_head_and_restarts_its_ci(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = project.commit(step="echo from-the-pr")
    project.git("push", "-q", "origin", f"{sha}:refs/pull/5/head")
    project.git("switch", "-q", "main")
    monkeypatch.setenv("FAKE_PR", fork_pr(sha, fork=False))
    assert main(["--pr", "5", "--publish", "--rerun"]) == 0
    assert "from-the-pr" in project.log_text()
    writes = [c[4].split("/")[-1] for c in project.calls("gh", "api", "-X", "POST")]
    assert writes == ["cancel", "rerun"]
    calls = [" ".join(c) for c in project.calls("gh")]
    posted = next(i for i, c in enumerate(calls) if "/statuses/" in c)
    assert posted < next(i for i, c in enumerate(calls) if c.endswith("/rerun"))


def test_host_run_does_not_leak_the_environment(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "hunter2")
    monkeypatch.setattr("mac_gate.boxes.Host.system", lambda self: "host, macOS 27")
    project.commit(step='echo "token=[$SECRET_TOKEN]"')
    assert main(["--host"]) == 0
    assert "token=[]" in project.log_text()
    assert not project.calls("tart")


def test_control_characters_of_a_label_are_not_printed(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    project.commit(ci=CI.replace("name: Check", 'name: "a\\e[2Jb"').replace("STEP", "true"))
    assert main([]) == 0
    printed = capsys.readouterr().out
    assert "\x1b" not in printed
    assert "a?[2Jb: ok" in printed


def test_rerun_needs_publish() -> None:
    with pytest.raises(SystemExit):
        main(["--rerun"])


def test_fakes_are_the_ones_used(project: Project) -> None:
    """Guard for every test above: a real tart or gh must never be reached."""
    for tool in ("tart", "gh"):
        found = subprocess.run(["which", tool], capture_output=True, text=True).stdout
        assert found.startswith(os.path.dirname(__file__))
