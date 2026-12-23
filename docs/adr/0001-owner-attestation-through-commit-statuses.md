# ADR-0001: Owner attestation through commit statuses

- **Status**: accepted
- **Date**: 2026-12-24

## Context

macOS jobs are required checks, and GitHub's macOS runners can stay queued for hours. The
owner tests on a Mac before pushing, yet waits for the same tests to run again. External
contributions must keep the normal CI.

## Decision

- The macOS jobs of the commit's own `ci.yml` are replayed locally in a disposable VM. Any
  construct that cannot be reproduced is an error, never a silent skip.
- The result is published as one commit status per matrix entry. The plan job of the target
  repository accepts it only if the latest status of each entry is a success **created by
  the repository owner**.
- Branch protection is not changed: a skipped job already satisfies a required check.

## Consequences

- Creating a status needs write access, and the author check rules out bots and other
  collaborators. A fork cannot attest itself.
- A status is tied to a commit, so a later push invalidates it.
- The attestation is a statement by the owner, not a proof of execution.
- Every new kind of workflow step needs explicit support in `mac_gate.workflow`.

## Alternatives considered

- **Admin bypass of branch protection**: merges without any evidence, and skips the Linux
  checks too.
- **Self-hosted runner**: on a public repository, a pull request from a fork could run code
  on the owner's machine.
- **Docker**: only runs Linux containers on a Mac, so no Metal and no Swift toolchain.

## Exit door / revision

Drop the tool if hosted macOS runners stop queueing: without statuses, every repository
falls back to its normal CI with no change.
