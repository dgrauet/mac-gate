"""Small subprocess helper shared by the other modules."""

import shlex
import subprocess
from pathlib import Path


class GateError(Exception):
    """The gate cannot give a verdict, or the verdict is a failure."""


def out(*cmd: str, cwd: str | Path | None = None) -> str:
    """Run a command and return its output; a failure is a GateError."""
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise GateError(f"{shlex.join(cmd)} failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def ok(*cmd: str, cwd: str | Path | None = None) -> bool:
    """Tell whether a command succeeds."""
    return subprocess.run(cmd, cwd=cwd, capture_output=True).returncode == 0
