"""Read the macOS jobs of a ci.yml and turn them into shell scripts.

Whatever cannot be reproduced raises a GateError: a step that is skipped silently would
make the attestation a lie. The workflow may come from a fork, so its values are data to
validate, never something to trust.
"""

import json
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import yaml

from mac_gate.proc import GateError

GATE = "needs.plan.outputs.run_tests == 'true'"
DEFAULT_MATRIX = '["default"]'

# Keys that do not change what the steps do are accepted and ignored.
# PyYAML reads the bare key `on` as the boolean True.
WORKFLOW_KEYS = {"name", "on", True, "permissions", "concurrency", "env", "jobs"}
JOB_KEYS = {
    "needs",
    "if",
    "name",
    "runs-on",
    "strategy",
    "steps",
    "permissions",
    "env",
    "timeout-minutes",
}
GITHUB_TIMEOUT_MINUTES = 360  # what a job gets when it does not set its own limit
STEP_KEYS = {
    "name",
    "id",
    "if",
    "uses",
    "with",
    "run",
    "env",
    "working-directory",
    "continue-on-error",
}


@dataclass(frozen=True)
class Step:
    label: str
    script: str
    may_fail: bool = False


@dataclass(frozen=True)
class Plan:
    workflow: dict[Any, Any]
    jobs: dict[str, dict[str, Any]]
    entries: list[str]


def _reject_unknown(where: str, keys: set[Any], known: set[Any]) -> None:
    if extra := keys - known:
        raise GateError(f"{where}: unsupported keys {sorted(map(str, extra))}")


def expand(text: object, entry: str) -> str:
    """Expand ${{ matrix.* }}; any other expression is unsupported."""
    result = re.sub(r"\$\{\{\s*matrix\.[\w-]+\s*\}\}", lambda _: entry, str(text))
    if "${{" in result:
        raise GateError(f"unsupported expression in the workflow: {result.strip()}")
    return result


def step_applies(step: dict[str, Any]) -> bool:
    condition = step.get("if")
    if condition is None:
        return True
    m = re.fullmatch(r"\s*runner\.os == '(\w+)'\s*", str(condition))
    if not m:
        raise GateError(f"unsupported step condition: {condition}")
    return m[1] == "macOS"


def timeout_seconds(name: str, job: dict[str, Any]) -> float:
    """Return the time limit of a job, as GitHub would apply it."""
    minutes = job.get("timeout-minutes", GITHUB_TIMEOUT_MINUTES)
    if isinstance(minutes, bool) or not isinstance(minutes, int | float) or minutes <= 0:
        raise GateError(f"job {name}: unsupported timeout-minutes: {minutes}")
    return minutes * 60


def fetch_depth(name: str, job: dict[str, Any]) -> int:
    """Return how much history actions/checkout fetches; 0 means all of it."""
    checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    if len(checkouts) != 1:
        raise GateError(f"job {name}: expected one actions/checkout step, found {len(checkouts)}")
    depth = (checkouts[0].get("with") or {}).get("fetch-depth", 1)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise GateError(f"job {name}: unsupported fetch-depth: {depth}")
    return depth


INSTALL_UV = "command -v uv >/dev/null || brew install --quiet uv\n"


def setup_uv(inputs: dict[str, Any], entry: str) -> str:
    script = INSTALL_UV
    if "python-version" in inputs:
        # The action sets UV_PYTHON for every later step.
        version = shlex.quote(expand(inputs["python-version"], entry))
        script += f'echo export UV_PYTHON={version} >> "$GATE_TMP/env"\n'
    return script + "uv --version"


def setup_python(inputs: dict[str, Any], entry: str) -> str:
    version = shlex.quote(expand(inputs["python-version"], entry))
    return (
        INSTALL_UV + f"uv python install {version}\n"
        f'uv venv --quiet --seed --python {version} "$GATE_TMP/venv"\n'
        '"$GATE_TMP/venv/bin/python" --version'
    )


def rust_toolchain(inputs: dict[str, Any], entry: str) -> str:
    # The action's default depends on the ref it is used at, which is often a bare SHA.
    toolchain = str(inputs.get("toolchain", ""))
    if not re.fullmatch(r"stable|beta|\d+\.\d+\.\d+", toolchain):
        raise GateError(
            "dtolnay/rust-toolchain: set `toolchain` to stable, beta or a full version, "
            f"found {toolchain!r}"
        )
    components = re.split(r"[,\s]+", str(inputs.get("components", "")).strip())
    if not all(re.fullmatch(r"[a-z0-9-]*", c) for c in components):
        raise GateError(f"dtolnay/rust-toolchain: unsupported components: {components}")
    flags = "".join(f" --component {c}" for c in components if c)
    # Its own homes, so that --host leaves the toolchains of this Mac alone.
    return (
        "cat >> \"$GATE_TMP/env\" <<'EOF'\n"
        'export CARGO_HOME="$GATE_TMP/cargo" RUSTUP_HOME="$GATE_TMP/rustup"\n'
        'export PATH="$CARGO_HOME/bin:$PATH" CARGO_INCREMENTAL=0 CARGO_TERM_COLOR=always\n'
        "EOF\n"
        '. "$GATE_TMP/env"\n'
        "curl --proto '=https' --tlsv1.2 --retry 10 --silent --show-error --fail --location"
        ' https://sh.rustup.rs -o "$GATE_TMP/rustup-init.sh"\n'
        'sh "$GATE_TMP/rustup-init.sh" --default-toolchain none --no-modify-path -y\n'
        f"rustup toolchain install {toolchain}{flags} --profile minimal --no-self-update\n"
        f"rustup default {toolchain}\n"
        "rustc --version --verbose"
    )


# action -> (accepted inputs, shell equivalent). The `cache*` inputs only affect speed.
ACTIONS: dict[str, tuple[set[str], Callable[[dict[str, Any], str], str] | None]] = {
    "actions/checkout": ({"fetch-depth"}, None),
    # A cache only saves time: the VM always starts without one.
    "actions/cache": ({"path", "key", "restore-keys"}, None),
    "actions/setup-python": (
        {"python-version", "cache", "cache-dependency-path"},
        setup_python,
    ),
    "astral-sh/setup-uv": ({"python-version", "enable-cache"}, setup_uv),
    "dtolnay/rust-toolchain": ({"toolchain", "components"}, rust_toolchain),
}


def compile_job(name: str, job: dict[str, Any], workflow: dict[Any, Any], entry: str) -> list[Step]:
    """Turn a job into steps, or raise if any part of it is unsupported."""
    _reject_unknown(f"job {name}", set(job), JOB_KEYS)
    timeout_seconds(name, job)
    fetch_depth(name, job)
    strategy = job.get("strategy") or {}
    _reject_unknown(f"job {name}, strategy", set(strategy), {"fail-fast", "matrix"})
    matrix = strategy.get("matrix") or {}
    if len(matrix) > 1 or any("needs.plan.outputs.pythons" not in str(v) for v in matrix.values()):
        raise GateError(f"job {name}: only the matrix chosen by the plan job is supported")

    job_env = {**(workflow.get("env") or {}), **(job.get("env") or {})}
    steps: list[Step] = []
    for step in job["steps"]:
        _reject_unknown(f"job {name}, step", set(step), STEP_KEYS)
        if not step_applies(step):
            continue
        may_fail = step.get("continue-on-error", False)
        if not isinstance(may_fail, bool):
            raise GateError(f"job {name}: unsupported continue-on-error: {may_fail}")
        if "uses" in step:
            action = str(step["uses"]).split("@")[0]
            if action not in ACTIONS:
                raise GateError(f"job {name}: unsupported action {action}")
            known, build = ACTIONS[action]
            inputs = step.get("with") or {}
            _reject_unknown(action, set(inputs), known)
            if build:
                steps.append(Step(action, build(inputs, entry), may_fail))
            continue
        run = expand(step["run"], entry)
        if re.search(r"GITHUB_(ENV|PATH|OUTPUT|STATE)\b", run):
            raise GateError(f"job {name}: step files such as GITHUB_ENV are unsupported")
        env = {**job_env, **(step.get("env") or {})}
        script = "".join(f"export {k}={shlex.quote(expand(v, entry))}\n" for k, v in env.items())
        if "working-directory" in step:
            script += f"cd {shlex.quote(expand(step['working-directory'], entry))}\n"
        label = str(step.get("name") or run.splitlines()[0])
        steps.append(Step(label, script + run, may_fail))
    if not steps:
        raise GateError(f"job {name}: nothing to run")
    return steps


def load_plan(text: str, *, full: bool) -> Plan:
    """Find the gated jobs and the matrix entries they need."""
    workflow = yaml.safe_load(text)
    _reject_unknown("workflow", set(workflow), WORKFLOW_KEYS)
    jobs = {n: j for n, j in workflow["jobs"].items() if str(j.get("if", "")).strip() == GATE}
    if not jobs:
        raise GateError("ci.yml has no job gated by the plan job")
    plan_steps = workflow["jobs"].get("plan", {}).get("steps", [])
    env = next((s.get("env") or {} for s in plan_steps if s.get("id") == "plan"), None)
    if env is None:
        raise GateError("ci.yml has no step with the id `plan`")
    full_matrix = env.get("FULL_MATRIX", DEFAULT_MATRIX)
    entries = json.loads(full_matrix if full else env.get("PR_MATRIX", full_matrix))
    # Entries name log files on the host and statuses on GitHub.
    if not entries or not all(re.fullmatch(r"\w[\w.+-]*", str(e)) for e in entries):
        raise GateError(f"unsupported matrix entries: {entries!r}")
    plan = Plan(workflow, jobs, [str(e) for e in entries])
    for name, job in jobs.items():
        for entry in plan.entries:
            compile_job(name, job, workflow, entry)
    return plan
