# mac-gate

Run a repository's macOS CI jobs on your own Mac, in a disposable macOS VM, and let
GitHub Actions skip them when they passed.

GitHub's hosted macOS runners can stay queued for hours. `mac-gate` lets the **owner** of a
repository replace that wait with a local run, while contributors keep the normal CI.

## What the `local/macos (…)` status means

You probably came here from a pull request. This status says that the repository owner ran
the macOS jobs of that exact commit on their own Mac, and that every step passed. The text
of the status names the system used. It is the owner's word, not a proof: the run did not
happen on GitHub's machines. The other CI jobs still run there as usual.

## How it works

1. `mac-gate` reads `.github/workflows/ci.yml` from the commit and replays every job gated
   by `if: needs.plan.outputs.run_tests == 'true'`, once per matrix entry, each time in a
   fresh clone of a macOS image ([Tart](https://tart.run)) with the runner's 3 cores and
   7 GB. The VM is deleted afterwards.
2. If every step passes, it posts one commit status per matrix entry, such as
   `local/macos (3.12)`.
3. The repository's `plan` job sees that the owner's latest status is a success for every
   entry it needs, and skips the macOS jobs. A skipped job satisfies branch protection.

A status belongs to one commit: any new push needs a new run. Without a status, or if it
cannot be read, the macOS jobs run normally.

## Install

Needs an Apple Silicon Mac, [uv](https://docs.astral.sh/uv/), the
[GitHub CLI](https://cli.github.com) logged in as the repository owner, and Tart.

```sh
uv tool install git+https://github.com/dgrauet/mac-gate
# About 30 GB each: take the one your jobs run on.
tart pull ghcr.io/cirruslabs/macos-sequoia-base:latest   # macos-15
tart pull ghcr.io/cirruslabs/macos-tahoe-base:latest     # macos-26, macos-latest
```

## Use

```sh
mac-gate                              # test HEAD, publish nothing
mac-gate --publish                    # test HEAD and attest it: run this before pushing
mac-gate --pr 12 --publish --rerun    # unblock a pull request that waits for a runner
```

| Option | Effect |
|---|---|
| `--full` | every matrix entry; implied on `release-please--*` branches |
| `--host` | run on the Mac itself, without a VM: faster, further from the runner |

The commit must contain the current `main`, because GitHub tests the merge. Your branch is
never pushed for you. Logs go to `~/Library/Logs/mac-gate`, or to `MAC_GATE_LOGS`.

## Set up a repository

The `plan` job needs to read the statuses:

```yaml
plan:
  permissions:
    contents: read
    statuses: read
  # and, in the env of the step that runs ci-plan.sh:
  #   REPO: ${{ github.repository }}
  #   OWNER: ${{ github.repository_owner }}
  #   GH_TOKEN: ${{ github.token }}
```

[mlx-arsenal](https://github.com/dgrauet/mlx-arsenal/tree/22d2d27/.github) is a complete
example: `workflows/ci.yml` and `scripts/ci-plan.sh`. The plan script must check that the
status was **created by the owner's account**, and not only that it exists.

## Limits

- **Supported workflows.** Shell steps, `actions/checkout`, `actions/setup-python`,
  `astral-sh/setup-uv`, `dtolnay/rust-toolchain` (with an explicit `toolchain`) and
  `actions/cache` (ignored: the VM starts without a cache), on `macos-15`, `macos-26` and `macos-latest`. Anything else (another action, expression or key) stops the run with an error
  instead of being skipped.
- **Close to the runner, not identical.** The VM image comes from Cirrus Labs, so its
  preinstalled tools differ from GitHub's: no Rust and no Xcode, for example. A test that
  skips itself when a tool is missing would then pass without testing anything. Install
  every tool the job needs in the workflow, and compare the skipped tests with a GitHub log
  before relying on a new repository.
- **Pull requests from forks.** Read the whole diff first, workflow included. The VM gets no
  folder, clipboard or token, but it has network access, local network included. `--host`
  is refused for forks.

## License

MIT
