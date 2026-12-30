# Release channels: stable and dev

This repository publishes through two independent channels. The **stable** channel is the
original, unchanged path; the **dev** channel is a continuously integrated development prerelease lane
for eligible completed work. Nothing in the dev channel touches stable
publication semantics or production.

## Stable channel (unchanged)

- **Source of truth:** `main`.
- **Workflow:** `.github/workflows/ci.yml` (push to `main`) is the existing stable path.
  No alternate stable tag-triggered publishing workflow is enabled on dev.
- **Package metadata:** `pyproject.toml` / `src/hermes_kanban_mcp/__init__.py` stay
  truthfully at the existing `0.x` version (`0.3.0`) until a separately approved CalVer
  stable promotion. The dev channel never relabels them on `main`.
- **Images:** `ghcr.io/<owner>/<repo>:latest` tracks `main`; `:<commit-sha>` and
  `sha-<commit>` are immutable release points. `:latest` moves only from `main`.
- **Production:** Watchtower consumes `:latest` (stable) only — it must never consume
  `:dev`. No production deploy happens from this document's changes.
- **Gates:** stable publication keeps its full independent review and separate publication approval gates. A Done card alone never
  bypasses them.

## Dev channel (development prerelease)

- **Source of truth:** the long-lived `dev` branch, initially created from the verified stable
  baseline. New independent changes branch from the latest verified `origin/dev`,
  and corrections continue on the same feature branch. Commit and push completed
  work, then serially integrate every eligible, tested cycle into `dev`. Hold
  materially unsafe changes; documented noncritical development limitations are allowed.
- **Versioning:** CalVer `YYYY.MM.NN` with a padded human-facing tag. The first available
  target version begins at `2026.12.00` if unused. A dev prerelease is tagged
  `vYYYY.MM.NN-dev.N` and its normalized PEP 440 Python version is `YYYY.MM.N.devN`
  (for example `v2026.12.00-dev.1` → `2026.12.0.dev1`), which is the version stamped into
  `pyproject.toml`, `__init__.py` and the built wheel on the dev branch.
- **Workflow:** `.github/workflows/dev-release.yml` — push to `dev` (plus an optional
  manual dispatch that must name `dev` exactly). Owned-fork + exact-ref guarded, minimal
  per-job permissions, all actions SHA-pinned, `GITHUB_TOKEN` the only credential.
- **Gate order:** `classify` (derive + validate the CalVer dev tag from the committed
  version, collision/idempotency check) → `pytest` (suite, wheel build, wheel-version
  metadata check, suite re-run against the installed wheel) → `build-smoke` (dual-arch
  candidate under the immutable `sha-<commit>` tag; surface-manifest smoke on both
  architectures; events contract; synthetic-data CRUD + bearer auth-gate smoke) →
  `promote` (copy the exact tested digest to `:dev` and the version tag; create the
  idempotent git tag and the GitHub **prerelease** with digest + version metadata).
- **Never:** the dev channel never updates `:latest`, never publishes a stable tag, never
  moves production, and no dev tag is reclassified or promoted as stable.

### Collision-safe sequencing and month rollover

`scripts/release_version.py resolve --month YYYY.MM` computes the next unused dev tag
deterministically: it walks `NN` slots from `00` upward, skips any slot occupied by a
stable `vYYYY.MM.NN` tag, and within the first free slot walks `dev.N` from `1` upward,
returning the first unused `vYYYY.MM.NN-dev.N`. Tags are **never reused**:

- If the committed version's tag already exists at the **same** commit SHA, the publish
  step is idempotent and skipped (a re-run publishes nothing new).
- If it exists at a **different** SHA, `classify` fails with an instruction to advance the
  dev version (`resolve`, then `stamp`) before merging — no silent tag reuse.
- **Month rollover:** when the calendar month changes, the next release starts a fresh
  `YYYY.MM` series and `NN` begins again at `00` (the existing month's tags are untouched).
- The **immutable SHA** is carried twice: the `sha-<commit>` candidate image tag and the
  git tag `vYYYY.MM.NN-dev.N` pinned to the exact dev commit; the GitHub prerelease
  records the commit SHA and the published image digest.

### Dev integration procedure

1. Fetch and verify the current `origin/dev` SHA. Start new work there; keep the
   same feature branch for corrections and checkpoint it remotely when safe.
2. Serialize integration of eligible, reviewed, clean candidates against current dev.
   If dev moved, verify the combined tree with scoped tests and smoke checks.
   Never force-push or merge unrelated or materially unsafe branches.
3. Stamp the CalVer dev version: `python3 scripts/release_version.py resolve` for the next
   unused tag, then `stamp --version <normalized>` (updates `pyproject.toml`,
   `__init__.py` and refreshes `uv.lock`). Commit on the feature branch before merging.
4. Push `dev` to the owned origin; the dev-release workflow publishes the prerelease
   after all gates pass. Verify the remote SHA, the `:dev`/version tags and the
   prerelease digest.

### Rollback notes

- **Image:** re-promote a previous tested digest: `docker buildx imagetools create
  -t ghcr.io/<owner>/<repo>:dev -t ghcr.io/<owner>/<repo>:<old-version> <image>@<old-digest>`.
  `:latest` is untouched by any dev rollback.
- **Tag/release:** preserve existing immutable tags and releases. Publish a new
  corrective dev release with an advanced `dev.N`; do not delete or reuse tags.
  Never force-push `dev` over published tags.
- **Branch:** revert or correct the affected changes with an ordinary new commit
  and a new dev release; stable `main` is never affected by a dev rollback.

### Verification coverage

The dev gate verifies: version metadata consistency (`plan` rejects drift between
`pyproject.toml` and `__init__.py`), the built wheel's `Version:` matching the declared
version, the full suite against the installed wheel, the events contract (fail-closed
anonymous subscribe) and a synthetic-data end-to-end CRUD smoke
(`scripts/ci_fake_hermes_http.py` + `scripts/ci_synth_smoke.py`) including the bearer
auth gate (unauthenticated `initialize` → 401, authenticated → full surface). Live
webhook *delivery* to a public receiver is not exercised in the container smoke (the SSRF
policy requires a globally routable destination); signing/verification and the
fail-closed subscribe contract are covered by the suite and the wheel-level checks.