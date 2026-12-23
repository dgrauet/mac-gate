import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

FAKES = Path(__file__).parent / "fakes"

CI = """
name: CI
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    steps:
      - id: plan
        env:
          PR_MATRIX: '["3.12"]'
          FULL_MATRIX: '["3.11", "3.12"]'
        run: bash .github/scripts/ci-plan.sh
  test:
    needs: plan
    if: needs.plan.outputs.run_tests == 'true'
    runs-on: macos-15
    strategy:
      matrix:
        python-version: ${{ fromJSON(needs.plan.outputs.pythons) }}
    steps:
      - uses: actions/checkout@abc
      - name: Check
        env:
          PY: ${{ matrix.python-version }}
        run: |
          echo "entry=$PY ci=$CI"
          STEP
"""


class Project:
    """A repository whose origin looks like github.com/octo/demo, with fake tools on PATH."""

    def __init__(self, root: Path) -> None:
        self.path = root / "work"
        self.origin = root / "origin.git"
        self.state = root / "state"
        self.logs = root / "logs"
        self.state.mkdir()

    def git(self, *args: str) -> str:
        r = subprocess.run(
            ["git", *args], cwd=self.path, check=True, capture_output=True, text=True
        )
        return r.stdout.strip()

    def commit(self, step: str = "true", ci: str = CI) -> str:
        (self.path / ".github/workflows").mkdir(parents=True, exist_ok=True)
        (self.path / ".github/workflows/ci.yml").write_text(ci.replace("STEP", step))
        self.git("add", "-A")
        self.git("commit", "-qm", "test: change", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def calls(self, *prefix: str) -> list[list[str]]:
        log = self.state / "calls.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        return [c for c in map(json.loads, lines) if c[: len(prefix)] == list(prefix)]

    def statuses(self) -> list[str]:
        """Contexts of the statuses that were posted."""
        fields = [a for c in self.calls("gh", "api") if "/statuses/" in c[2] for a in c]
        return [f.removeprefix("context=") for f in fields if f.startswith("context=")]

    def log_text(self) -> str:
        return "".join(p.read_text() for p in self.logs.rglob("*.log"))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    p = Project(tmp_path)
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_STATE", str(p.state))
    monkeypatch.setenv("MAC_GATE_LOGS", str(p.logs))
    # No user configuration: it could sign commits or run hooks.
    config = tmp_path / "gitconfig"
    config.write_text(
        "[user]\nname = t\nemail = t@example.com\n[init]\ndefaultBranch = main\n"
        f'[url "{p.origin}"]\ninsteadOf = https://github.com/octo/demo.git\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    p.path.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(p.origin)], check=True)
    p.git("init", "-q")
    p.git("remote", "add", "origin", "https://github.com/octo/demo.git")
    (p.path / ".github/scripts").mkdir(parents=True)
    (p.path / ".github/scripts/ci-plan.sh").write_text('echo "local/macos ($entry)"\n')
    p.commit()
    p.git("push", "-q", "origin", "main")
    p.git("switch", "-qc", "feat/x")
    monkeypatch.chdir(p.path)
    return p


@pytest.fixture
def workflow() -> Callable[..., str]:
    """Build a ci.yml whose gated job has the given extra step, job or workflow lines."""

    def build(step: str = "", job: str = "", top: str = "") -> str:
        text = CI.replace("STEP", "true").rstrip() + "\n"
        if step:
            text += f"      - {step}\n"
        text = text.replace("    runs-on: macos-15\n", f"    runs-on: macos-15\n{job}")
        return text.replace("name: CI\n", f"name: CI\n{top}")

    return build
