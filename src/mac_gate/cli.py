"""Command line entry point."""

import argparse
import json
import os
import re
import signal
import sys
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from mac_gate.boxes import VM, Host
from mac_gate.github import REF, make_sha_known, publish, rerun
from mac_gate.proc import GateError, ok, out
from mac_gate.workflow import (
    Plan,
    Step,
    compile_job,
    fetch_depth,
    load_plan,
    timeout_seconds,
)

DESCRIPTION = """\
Replay a repository's macOS CI jobs on this Mac and attest the result on GitHub.

  mac-gate                              test HEAD in a VM, publish nothing
  mac-gate --publish                    same, then attest HEAD: run it before pushing
  mac-gate --pr 12 --publish --rerun    unblock PR 12, which waits for a macOS runner
"""


def printable(text: str) -> str:
    """Drop control characters: labels can come from a fork's workflow."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "?", text)


def log_directory() -> Path:
    if custom := os.environ.get("MAC_GATE_LOGS"):
        return Path(custom).expanduser()
    return Path.home() / "Library/Logs/mac-gate"


def pack_commit(repo: Path, sha: str, depth: int) -> bytes:
    """Pack the commit, pushed or not, as a tar of the .git directory a checkout would have.

    Only the history that the job asks for goes in: some repositories weigh gigabytes.
    """
    ref = REF + sha
    limit = [f"--depth={depth}"] if depth else []
    with tempfile.TemporaryDirectory() as tmp:
        git_dir, archive = f"{tmp}/git", Path(f"{tmp}/git.tar")
        out("git", "init", "--quiet", "--bare", git_dir)
        out("git", "update-ref", ref, sha, cwd=repo)
        try:
            out("git", "fetch", "--quiet", *limit, f"file://{repo}", f"{ref}:{ref}", cwd=git_dir)
        finally:
            out("git", "update-ref", "-d", ref, cwd=repo)
        with tarfile.open(archive, "w") as tar:
            tar.add(git_dir, arcname=".git")
        return archive.read_bytes()


def run_entry(
    place: type[Host], name: str, repo: Path, sha: str, plan: Plan, entry: str, log: IO[bytes]
) -> str:
    """Run every gated job for one matrix entry. Returns the systems it ran on."""
    systems: list[str] = []
    for job_name, job in plan.jobs.items():
        steps = compile_job(job_name, job, plan.workflow, entry)
        source = pack_commit(repo, sha, fetch_depth(job_name, job))
        with place(str(job["runs-on"]), log) as box:
            box.put(f"{box.tmp}/git.tar", source)
            work = f"{box.tmp}/{name}"
            clone = (
                f"mkdir {work}\ncd {work}\ntar -xf {box.tmp}/git.tar\nrm {box.tmp}/git.tar\n"
                "git config core.bare false\n"
                # actions/checkout leaves the LFS pointers alone by default.
                f"GIT_LFS_SKIP_SMUDGE=1 git checkout --quiet {sha}"
            )
            system = box.system()
            if system not in systems:
                systems.append(system)
            print(f"  {printable(job_name)} ({entry}) on {system}", flush=True)
            deadline = time.monotonic() + timeout_seconds(job_name, job)
            for step, cwd in [(Step("clone", clone), box.tmp), *((s, work) for s in steps)]:
                label = printable(step.label)
                log.write(f"\n##### {job_name} ({entry}): {label}\n".encode())
                log.flush()
                start = time.monotonic()
                code = box.run(step.script, cwd, deadline - time.monotonic())
                verdict = "ok" if code == 0 else f"FAILED (exit {code})"
                if code and step.may_fail:
                    verdict += ", ignored as in the workflow,"
                print(f"    {label}: {verdict} in {time.monotonic() - start:.0f}s", flush=True)
                if code and not step.may_fail:
                    raise GateError(f"failed at '{label}', log: {log.name}")
    return "; ".join(systems)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="mac-gate",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--pr", type=int, help="test the head of this pull request instead of HEAD")
    p.add_argument("--full", action="store_true", help="full matrix (implied by release PRs)")
    p.add_argument("--host", action="store_true", help="run on this Mac directly, without a VM")
    p.add_argument("--publish", action="store_true", help="attest the commit if everything passes")
    p.add_argument("--rerun", action="store_true", help="with --publish: restart the PR's CI")
    args = p.parse_args(argv)
    if args.rerun and not args.publish:
        p.error("--rerun needs --publish")
    return args


def select_commit(repo: Path, slug: str, args: argparse.Namespace) -> tuple[str, str]:
    """Return the commit to test and its branch name."""
    if args.pr:
        fields = "headRefOid,headRefName,isCrossRepository"
        view = out("gh", "pr", "view", str(args.pr), "-R", slug, "--json", fields)
        pr: dict[str, Any] = json.loads(view)
        if pr["isCrossRepository"] and args.host:
            raise GateError("a fork's code only runs in a VM: drop --host")
        out("git", "fetch", "--quiet", "origin", f"pull/{args.pr}/head", cwd=repo)
        return pr["headRefOid"], pr["headRefName"]
    if out("git", "status", "--porcelain", cwd=repo):
        raise GateError("uncommitted changes: the gate tests a commit, not the working tree")
    branch = out("git", "branch", "--show-current", cwd=repo)
    return out("git", "rev-parse", "HEAD", cwd=repo), branch


def gate(args: argparse.Namespace) -> None:
    repo = Path(out("git", "rev-parse", "--show-toplevel"))
    url = out("git", "config", "--get", "remote.origin.url", cwd=repo)
    m = re.search(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
    if not m:
        raise GateError(f"origin is not a GitHub repository: {url}")
    owner, name = m[1], m[2]
    slug = f"{owner}/{name}"
    if args.publish and (login := out("gh", "api", "user", "--jq", ".login")) != owner:
        raise GateError(f"only {owner} can attest {slug}, gh is logged in as {login}")

    out("git", "fetch", "--quiet", "origin", "main", cwd=repo)
    main_sha = out("git", "rev-parse", "FETCH_HEAD", cwd=repo)
    sha, branch = select_commit(repo, slug, args)
    if not ok("git", "merge-base", "--is-ancestor", main_sha, sha, cwd=repo):
        raise GateError("the commit does not contain main: CI tests the merge, update it first")
    if args.publish:
        plan_script = f"{sha}:.github/scripts/ci-plan.sh"
        if "local/macos" not in out("git", "show", plan_script, cwd=repo):
            raise GateError("this repository's ci-plan.sh does not read local attestations")

    text = out("git", "show", f"{sha}:.github/workflows/ci.yml", cwd=repo)
    plan = load_plan(text, full=args.full or branch.startswith("release-please--"))
    jobs = printable(", ".join(plan.jobs))
    print(f"{slug} {sha[:7]} ({branch or 'detached'}): {jobs} on {', '.join(plan.entries)}")

    logs = log_directory() / name
    logs.mkdir(parents=True, exist_ok=True)
    results: dict[str, str] = {}
    for entry in plan.entries:
        log_path = logs / f"{datetime.now():%Y-%m-%d-%H%M%S}-{sha[:7]}-{entry}.log"
        with log_path.open("wb") as log:
            place = Host if args.host else VM
            results[entry] = run_entry(place, name, repo, sha, plan, entry, log)
        print(f"  log: {log_path}")
    print("PASSED")
    if args.publish:
        make_sha_known(repo, slug, sha)
        publish(slug, sha, results)
        if args.rerun:
            rerun(slug, sha)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Turn a SIGTERM into an exception, so that the VM is stopped and deleted.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("mac-gate: terminated"))
    try:
        gate(args)
    except GateError as e:
        print(f"mac-gate: {printable(str(e))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("mac-gate: interrupted", file=sys.stderr)
        return 130
    return 0
