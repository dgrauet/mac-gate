# AGENTS.md

Agent context for mac-gate: a CLI that replays a repository's macOS CI jobs in a local VM
and attests the result on GitHub. See `README.md` for usage and
`docs/adr/0001-owner-attestation-through-commit-statuses.md` for the trust model.

## House rules

- **Never skip silently.** A workflow construct that is not reproduced exactly must raise a
  `GateError`. A new action goes in `ACTIONS` with the inputs it accepts, and a test for the
  inputs it refuses.
- **Workflow content is untrusted.** It can come from a fork. On the host it may only be
  parsed, validated and printed through `printable()`; it runs in the VM.
- **Nothing is published before every entry passed.** Keep `publish` after the last run.
- **A VM never outlives the run**, whatever stops it: failure, Ctrl-C or SIGTERM.
- The status name `local/macos (<entry>)` is a contract with the `ci-plan.sh` of each target
  repository. Changing it breaks them all.
- Conventional Commits, pull requests to `main`, specs and plans kept out of the repo.

## Layout

- `src/mac_gate/workflow.py`: `ci.yml` to shell scripts, no side effects.
- `src/mac_gate/boxes.py`: where steps run (`VM`, `Host`).
- `src/mac_gate/github.py`: statuses and CI restart.
- `src/mac_gate/cli.py`: arguments and the order of operations.
- `tests/fakes/`: stand-ins for `tart` and `gh`, so the tests need neither a Mac nor GitHub.

## Gate before every push

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check && uv run pytest
```

The fakes do not prove that a VM behaves like the runner. After a change to `boxes.py` or
`ACTIONS`, run `mac-gate` without `--publish` on a real repository, and compare the test
names and outcomes with the log of a GitHub job on the same code.
