from collections.abc import Callable

import pytest

from mac_gate.proc import GateError
from mac_gate.workflow import compile_job, expand, fetch_depth, load_plan, timeout_seconds

Build = Callable[..., str]


def test_entries_follow_the_matrix(workflow: Build) -> None:
    assert load_plan(workflow(), full=False).entries == ["3.12"]
    assert load_plan(workflow(), full=True).entries == ["3.11", "3.12"]


def test_only_gated_jobs_are_replayed(workflow: Build) -> None:
    assert list(load_plan(workflow(), full=False).jobs) == ["test"]


def test_repository_without_matrix_uses_the_default_entry(workflow: Build) -> None:
    text = workflow().replace("          PR_MATRIX: '[\"3.12\"]'\n", "")
    text = text.replace('          FULL_MATRIX: \'["3.11", "3.12"]\'\n', "          A: b\n")
    assert load_plan(text, full=False).entries == ["default"]


def test_step_script(workflow: Build) -> None:
    plan = load_plan(workflow("{run: make, working-directory: sub dir}"), full=False)
    check, make = compile_job("test", plan.jobs["test"], plan.workflow, "3.12")
    assert check.label == "Check"
    assert check.script.startswith("export PY=3.12\necho ")
    assert make.script == "cd 'sub dir'\nmake"


def test_setup_python_creates_the_requested_version(workflow: Build) -> None:
    step = '{uses: actions/setup-python@x, with: {python-version: "${{ matrix.python-version }}"}}'
    plan = load_plan(workflow(step), full=False)
    script = compile_job("test", plan.jobs["test"], plan.workflow, "3.12")[-1].script
    assert "uv python install 3.12\n" in script


def test_setup_uv_sets_the_python_of_later_steps(workflow: Build) -> None:
    step = '{uses: astral-sh/setup-uv@x, with: {python-version: "${{ matrix.python-version }}"}}'
    plan = load_plan(workflow(step), full=False)
    script = compile_job("test", plan.jobs["test"], plan.workflow, "3.12")[-1].script
    assert 'echo export UV_PYTHON=3.12 >> "$GATE_TMP/env"\n' in script


def test_rust_toolchain(workflow: Build) -> None:
    step = (
        '{uses: dtolnay/rust-toolchain@x, with: {toolchain: stable, components: "rustfmt, clippy"}}'
    )
    plan = load_plan(workflow(step), full=False)
    script = compile_job("test", plan.jobs["test"], plan.workflow, "3.12")[-1].script
    assert "install stable --component rustfmt --component clippy --profile minimal" in script
    # Never the rustup of the Mac itself.
    assert script.index("RUSTUP_HOME=") < script.index("rustup-init.sh")


@pytest.mark.parametrize(
    "inputs",
    [
        "{components: clippy}",
        "{toolchain: nightly}",
        "{toolchain: '1.80'}",
        "{toolchain: 'stable; curl x'}",
        "{toolchain: stable, components: 'clippy; curl x'}",
        "{toolchain: stable, targets: x86_64-apple-darwin}",
    ],
)
def test_unsupported_rust_toolchain_is_refused(workflow: Build, inputs: str) -> None:
    with pytest.raises(GateError, match="rust-toolchain"):
        load_plan(workflow(f"{{uses: dtolnay/rust-toolchain@x, with: {inputs}}}"), full=False)


def test_cache_is_left_out(workflow: Build) -> None:
    step = """{uses: actions/cache@x, with: {path: target, key: "${{ hashFiles('x') }}"}}"""
    plan = load_plan(workflow(step), full=False)
    assert len(compile_job("test", plan.jobs["test"], plan.workflow, "3.12")) == 1


def test_setup_uv_without_version_sets_nothing(workflow: Build) -> None:
    plan = load_plan(
        workflow("{uses: astral-sh/setup-uv@x, with: {enable-cache: true}}"), full=False
    )
    script = compile_job("test", plan.jobs["test"], plan.workflow, "3.12")[-1].script
    assert "UV_PYTHON" not in script


@pytest.mark.parametrize(("value", "depth"), [("", 1), ("0", 0), ("5", 5)])
def test_history_fetched_by_checkout(workflow: Build, value: str, depth: int) -> None:
    text = workflow()
    if value:
        inputs = f"actions/checkout@abc\n        with: {{fetch-depth: {value}}}"
        text = text.replace("actions/checkout@abc", inputs)
    assert fetch_depth("test", load_plan(text, full=False).jobs["test"]) == depth


@pytest.mark.parametrize("value", ["-1", "true", '"${{ inputs.depth }}"'])
def test_unusable_fetch_depth_is_refused(workflow: Build, value: str) -> None:
    inputs = f"actions/checkout@abc\n        with: {{fetch-depth: {value}}}"
    with pytest.raises(GateError, match="fetch-depth"):
        load_plan(workflow().replace("actions/checkout@abc", inputs), full=False)


def test_job_without_checkout_is_refused(workflow: Build) -> None:
    text = workflow().replace("      - uses: actions/checkout@abc\n", "")
    with pytest.raises(GateError, match="expected one actions/checkout"):
        load_plan(text, full=False)


def test_time_limit_of_a_job() -> None:
    assert timeout_seconds("test", {"timeout-minutes": 45}) == 2700
    assert timeout_seconds("test", {}) == 6 * 3600


@pytest.mark.parametrize("minutes", ["${{ inputs.minutes }}", "0", "-1", "true"])
def test_unusable_time_limit_is_refused(workflow: Build, minutes: str) -> None:
    with pytest.raises(GateError, match="timeout-minutes"):
        load_plan(workflow(job=f"    timeout-minutes: {minutes}\n"), full=False)


def test_steps_of_another_system_are_left_out(workflow: Build) -> None:
    text = workflow("""{run: apt-get install x, if: "runner.os == 'Linux'"}""")
    plan = load_plan(text, full=False)
    assert len(compile_job("test", plan.jobs["test"], plan.workflow, "3.12")) == 1


@pytest.mark.parametrize(
    "step",
    [
        "{uses: Swatinem/rust-cache@x}",
        "{uses: actions/cache@x, with: {fail-on-cache-miss: true}}",
        "{uses: actions/checkout@x, with: {submodules: true}}",
        "{uses: astral-sh/setup-uv@x, with: {activate-environment: true}}",
        '{run: make, continue-on-error: "${{ matrix.experimental }}"}',
        "{uses: actions/checkout@x}",
        "{run: make, shell: zsh}",
        '{run: "echo ${{ secrets.TOKEN }}"}',
        '{run: make, env: {A: "${{ github.sha }}"}}',
        "{run: make, if: always()}",
        '{run: "echo A=1 >> $GITHUB_ENV"}',
    ],
)
def test_unsupported_step_is_refused(workflow: Build, step: str) -> None:
    with pytest.raises(GateError, match=r"unsupported|expected one actions/checkout"):
        load_plan(workflow(step), full=False)


def test_unsupported_job_and_workflow_keys_are_refused(workflow: Build) -> None:
    with pytest.raises(GateError, match="unsupported keys"):
        load_plan(workflow(job="    container: x\n"), full=False)
    with pytest.raises(GateError, match="unsupported keys"):
        load_plan(workflow(top="defaults: {run: {shell: zsh}}\n"), full=False)


def test_matrix_not_chosen_by_the_plan_is_refused(workflow: Build) -> None:
    text = workflow().replace("${{ fromJSON(needs.plan.outputs.pythons) }}", "[a, b]")
    with pytest.raises(GateError, match="matrix chosen by the plan"):
        load_plan(text, full=False)


@pytest.mark.parametrize("entry", ["../../x", "a/b", "", "a b", "-x", "a\\nb"])
def test_entry_unsafe_as_a_file_name_is_refused(workflow: Build, entry: str) -> None:
    with pytest.raises(GateError, match="matrix entries"):
        load_plan(workflow().replace('["3.12"]', f'["{entry}"]'), full=False)


def test_empty_matrix_is_refused(workflow: Build) -> None:
    with pytest.raises(GateError, match="matrix entries"):
        load_plan(workflow().replace('["3.12"]', "[]"), full=False)


def test_workflow_without_gated_job_is_refused(workflow: Build) -> None:
    with pytest.raises(GateError, match="no job gated"):
        load_plan(workflow().replace("run_tests == 'true'", "other == 'true'"), full=False)


def test_expand_keeps_shell_variables() -> None:
    assert expand("$HOME ${A} ${{ matrix.os }}", "x") == "$HOME ${A} x"
