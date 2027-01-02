# Release channels: stable and dev

This repository publishes through two independent channels. The **stable** channel publishes verified main commits; the **dev** channel is a continuously integrated development prerelease lane
for eligible completed work. Nothing in the dev channel touches stable
publication semantics or production.

## Stable channel

- **Source of truth:** `main`.
- **Workflow:** `.github/workflows/ci.yml` (push to `main`) is the existing stable path.
  No alternate stable tag-triggered publishing workflow is enabled on dev.
- **Package metadata:** the stable candidate uses the normalized CalVer package version
  in `pyproject.toml`, `src/hermes_kanban_mcp/__init__.py` and `uv.lock` (e.g.
  `2026.12.0` for `v2026.12.00`). No `.devN` suffix on stable. The dev workflow
  never relabels `main`.
- **Release record:** after review of the exact stable candidate and successful main CI,
  create the corresponding immutable Git tag and non-prerelease GitHub release. Confirm
  the tag targets the reviewed commit and record the published image digest and commit-SHA
  image tag in release notes. The main workflow does not create version tags or GitHub
  releases automatically.
- **Images:** `ghcr.io/<owner>/<repo>:latest` tracks `main`; `:<commit-sha>` is the stable immutable image tag. `:latest` moves only from `main`.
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
  `pyproject.toml`, `__init__.py`, `uv.lock` and the built wheel on the dev branch.
- **Workflow:** `.github/workflows/dev-release.yml` — push to `dev` (plus an optional
  manual dispatch that must name `dev` exactly). Owned-fork + exact-ref guarded, minimal
  per-job permissions, all actions SHA-pinned, `GITHUB_TOKEN` the only credential.
- **Gate order:** `classify` (choose a dev version from authoritative remote tags,
  prepare a deterministic metadata-only commit; skip stale triggers) → `pytest` (suite, wheel build, wheel-version
  metadata check, suite re-run against the installed wheel) → `build-smoke` (dual-arch
  candidate under the immutable `sha-<commit>` tag; surface-manifest smoke on both
  architectures; events contract; synthetic-data CRUD + bearer auth-gate smoke) →
  `promote` (atomically advance the dev ref and pin the tested git tag; pin the tested image
  version, verify the GitHub **prerelease**, then update `:dev`).
- **Never:** the dev channel never updates `:latest`, never publishes a stable tag, never
  moves production, and no dev tag is reclassified or promoted as stable.

### Collision-safe sequencing and month rollover

`scripts/release_version.py resolve --month YYYY.MM` computes the next unused dev tag
deterministically: it walks `NN` slots from `00` upward, skips any slot occupied by a
stable `vYYYY.MM.NN` tag, and within the first free slot increments above the highest
existing `dev.N`, never filling gaps. Tags are **never reused**:

- A new dev push selects the next version automatically, including when dev is fast-forwarded from a stable main commit. Stable source metadata is accepted for preparing the dev stamp, but published dev tags and validation still require a dev prerelease version. Each job recreates the same
  metadata-only commit from the trigger SHA; the test and build gates use that commit.
- An exact existing tag on the current SHA is reused on retry. The existing candidate
  image is verified and tested by digest, missing matching publication pieces are
  completed, and conflicting image tags or release metadata are rejected.
- Ref lookup failures do not mean a release is absent. A stale dev trigger is skipped;
  promotion checks the current dev ref again before moving tags.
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
3. Push the eligible source commit to the owned `dev` branch. No manual version
   bump is needed. The workflow prepares a deterministic stamp, runs its gates,
   then uses an atomic non-force push to advance dev and create the git version tag.
4. Verify the remote stamped SHA, `:dev`/version image digests and the prerelease.
   A failed publication can be retried from the current dev branch without consuming
   another version after the git tag has been created. Do not delete or overwrite
   existing candidate/version tags. A stale trigger may leave an unpromoted
   candidate image; it never advances the mutable channel.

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