"""Publish the attestation, and restart a CI run that waits for a macOS runner."""

import json
import time
from pathlib import Path
from typing import Any

from mac_gate.proc import GateError, ok, out

REF = "refs/mac-gate/"
CANCEL_POLL_SECONDS = 3
MAX_DESCRIPTION = 140  # GitHub's limit


def context(entry: str) -> str:
    """Name of the status; the plan script of each repository looks for this exact text."""
    return f"local/macos ({entry})"


def make_sha_known(repo: Path, slug: str, sha: str) -> None:
    """GitHub needs the commit before it accepts a status: send it under a temporary ref.

    The status has to exist before the plan job runs, so before the branch is pushed.
    """
    if ok("gh", "api", f"repos/{slug}/git/commits/{sha}"):
        return
    ref = REF + sha
    out("git", "push", "--quiet", "--no-verify", "origin", f"{sha}:{ref}", cwd=repo)
    out("git", "push", "--quiet", "--no-verify", "origin", f":{ref}", cwd=repo)


def publish(slug: str, sha: str, results: dict[str, str]) -> None:
    """Post one successful status per matrix entry."""
    for entry, system in results.items():
        description = f"Passed locally: {system}"[:MAX_DESCRIPTION]
        fields = ("state=success", f"context={context(entry)}", f"description={description}")
        args = [arg for field in fields for arg in ("-f", field)]
        out("gh", "api", f"repos/{slug}/statuses/{sha}", *args)
        print(f"  published {context(entry)} on {sha[:7]}")


def _get(path: str) -> dict[str, Any]:
    return json.loads(out("gh", "api", path))


def rerun(slug: str, sha: str) -> None:
    """Restart the pull request's CI from the plan job, so that it reads the statuses."""
    query = f"actions/workflows/ci.yml/runs?head_sha={sha}&event=pull_request"
    runs = _get(f"repos/{slug}/{query}")["workflow_runs"]
    if not runs:
        raise GateError("no CI run to restart for this commit")
    run = f"repos/{slug}/actions/runs/{runs[0]['id']}"
    if runs[0]["status"] != "completed":
        out("gh", "api", "-X", "POST", f"{run}/cancel")
        for _ in range(60):
            if _get(run)["status"] == "completed":
                break
            time.sleep(CANCEL_POLL_SECONDS)
        else:
            raise GateError("the CI run was not cancelled in time")
    out("gh", "api", "-X", "POST", f"{run}/rerun")
    print(f"  restarted {runs[0]['html_url']}")
