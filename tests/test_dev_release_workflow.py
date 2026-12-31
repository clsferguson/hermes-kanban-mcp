"""Offline gating tests for the dev-channel release workflow (dev-release.yml).

No GitHub, no GHCR, no network: assert the structural invariants the dev
release gate depends on (owned-fork + exact-ref guard, least-privilege
permissions, SHA-pinned actions, classify -> pytest -> dual-arch build/smoke ->
digest promotion ordering, :latest never touched on dev), the release.yml
dev-tag exclusion, and run actionlint when installed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DEV_PATH = REPO / ".github/workflows/dev-release.yml"
DEV = DEV_PATH.read_text()
RELEASE_PATH = REPO / ".github/workflows/release.yml"
# release.yml arrives with the selected product candidate lineage; the dev-tag
# exclusion guard is verified when that file is present (integration step).
RELEASE = RELEASE_PATH.read_text() if RELEASE_PATH.exists() else ""
CI_PATH = REPO / ".github/workflows/ci.yml"
CI = CI_PATH.read_text()
CHANNELS_DOC = REPO / "docs/release-channels.md"


def _job_block(text: str, name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \w|\Z)", text, re.M | re.S)
    assert match, f"job {name} not found"
    return match.group(1)


# --- trigger surface and guards ---------------------------------------------------------

def test_dev_triggers_only_on_dev_push_and_dispatch():
    assert re.search(r"^on:\n  push:\n    branches: \[dev\]", DEV, re.M)
    assert "workflow_dispatch:" in DEV
    for forbidden in ("pull_request", "pull_request_target", "schedule",
                      "workflow_call", "release:", "create:", "delete:"):
        assert forbidden not in DEV, forbidden


def test_classify_guard_is_owned_fork_and_exact_dev_ref():
    block = _job_block(DEV, "classify")
    assert "github.repository == 'clsferguson/hermes-kanban-mcp'" in block
    assert "github.ref == 'refs/heads/dev'" in block
    # Manual dispatch must name dev exactly (exact ref check).
    assert "inputs.ref == 'dev'" in block


def test_top_level_permissions_are_empty():
    assert re.search(r"^permissions: \{\}", DEV, re.M)


def test_every_action_is_sha_pinned():
    uses = re.findall(r"uses:\s*(\S+)", DEV)
    assert uses, "no actions found"
    for action in uses:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action), f"unpinned action: {action}"


def test_least_privilege_job_permissions():
    for job in ("classify", "pytest"):
        perms = re.search(r"permissions:\n((?:      \w+: \w+\n)+)", _job_block(DEV, job)).group(1)
        assert "contents: read" in perms
        assert "packages:" not in perms
    build_perms = re.search(r"permissions:\n((?:      \w+: \w+\n)+)",
                            _job_block(DEV, "build-smoke")).group(1)
    assert "contents: read" in build_perms
    assert "packages: write" in build_perms
    promote_perms = re.search(r"permissions:\n((?:      \w+: \w+\n)+)",
                              _job_block(DEV, "promote")).group(1)
    assert "contents: write" in promote_perms
    assert "packages: write" in promote_perms


def test_gate_ordering():
    assert re.search(r"^    needs: classify$", _job_block(DEV, "pytest"), re.M)
    assert re.search(r"^    needs: \[classify, pytest\]$", _job_block(DEV, "build-smoke"), re.M)
    assert re.search(r"^    needs: \[classify, build-smoke\]$", _job_block(DEV, "promote"), re.M)
    # Only stale runs skip; exact release retries verify and repair matching state.
    assert "needs.classify.outputs.skip != 'true'" in _job_block(DEV, "promote")


# --- publish semantics --------------------------------------------------------------------

def test_promote_never_touches_latest():
    block = _job_block(DEV, "promote")
    assert "docker buildx imagetools create" in block
    assert '-t "${IMAGE}:dev"' in block
    assert "IMAGE}:latest" not in block
    assert "DIGEST: ${{ needs.build-smoke.outputs.digest }}" in block
    # Promotion only retags by digest; it never runs containers itself.
    assert "docker run" not in block


def test_only_one_image_push_exists():
    # The candidate build is the only step that pushes an image; the public
    # :dev/version tags are created by digest promotion afterwards.
    assert DEV.count("push: true") == 1


def test_build_smoke_runs_surface_events_and_synthetic_smokes():
    block = _job_block(DEV, "build-smoke")
    assert block.count("ci_mcp_smoke.py") >= 3          # amd64, arm64, events
    assert "--platform linux/arm64" in block
    assert "--expect-tools 51 --require-events" in block  # events contract
    assert "ci_synth_smoke.py" in block                  # synthetic data CRUD
    assert "--expect-auth" in block                      # bearer auth gate
    assert "ci_fake_hermes_http.py" in block             # synthetic backend


def test_dual_arch_verification_tolerates_json_spacing():
    # The first live run failed here: ``imagetools inspect --raw`` emitted
    # pretty-printed JSON, so a compact-only grep could never match. The check
    # must tolerate arbitrary spacing between key and value.
    block = _job_block(DEV, "build-smoke")
    for arch in ("amd64", "arm64"):
        assert f'"architecture":[[:space:]]*"{arch}"' in block, (
            f"dual-arch verification for {arch} is not spacing-tolerant")
    assert '"architecture":"' not in block, (
        "compact-only architecture match regressed")


def test_pytest_gate_verifies_wheel_and_installed_wheel_suite():
    block = _job_block(DEV, "pytest")
    assert "uv build --wheel" in block
    assert "wheel version metadata OK" in block         # metadata verification
    assert ".venv-installed/bin/python -m pytest" in block


def test_release_yml_excludes_dev_tags_and_guards_the_fork():
    if not RELEASE:
        pytest.skip("release.yml not present on the baseline branch; verified at "
                    "candidate integration (integration-candidate-deps patch)")
    block = _job_block(RELEASE, "classify")
    assert "!contains(github.ref_name, '-dev.')" in block
    assert "github.repository == 'clsferguson/hermes-kanban-mcp'" in block


def test_ci_yml_stable_publish_semantics_untouched():
    # The stable path keeps its main-only trigger and :latest publish; the dev
    # channel adds no trigger to it.
    assert re.search(r"^on:\n  push:\n    branches: \[main\]", CI, re.M)
    assert ":latest" in CI
    assert "dev" not in re.search(r"branches: \[(.*?)\]", CI).group(1)


def test_channels_document_records_the_invariants():
    assert CHANNELS_DOC.exists()
    text = CHANNELS_DOC.read_text().lower()
    for needle in ("yyyy.mm.nn", "month rollover", "immutable", "collision",
                   "rollback", "watchtower", "prerelease", "dev.n"):
        assert needle in text, f"docs/release-channels.md missing {needle!r}"


def test_actionlint_passes():
    actionlint = shutil.which("actionlint")
    if actionlint is None:
        pytest.skip("actionlint not installed")
    for path in (DEV_PATH, RELEASE_PATH):
        if not path.exists():
            continue
        result = subprocess.run([actionlint, str(path)], cwd=REPO,
                                capture_output=True, text=True)
        assert result.returncode == 0, f"{path}: {result.stdout + result.stderr}"

def test_exact_stamped_candidate_is_recreated_in_every_gate():
    for job in ("pytest", "build-smoke", "promote"):
        block = _job_block(DEV, job)
        assert "scripts/release_version.py prepare" in block
        assert 'test "${ACTUAL}" = "${CANDIDATE}"' in block
    classify = _job_block(DEV, "classify")
    assert "git ls-remote --refs origin" in classify
    assert "scripts/release_version.py auto-plan" in classify
    assert "cancel-in-progress: false" in DEV
    assert "uv lock --check" in _job_block(DEV, "pytest")


def test_candidate_image_is_reused_and_smoked_by_digest():
    block = _job_block(DEV, "build-smoke")
    assert "steps.existing.outputs.digest == 'missing'" in block
    assert "OCI_VCS_REF=${{ needs.classify.outputs.candidate-sha }}" in block
    assert block.count("org.opencontainers.image.revision") == 2
    assert block.count('version("hermes-kanban-mcp")') == 2
    assert block.count("@${{ steps.candidate.outputs.digest }}") >= 4


def test_promotion_refuses_collision_and_verifies_exact_state():
    block = _job_block(DEV, "promote")
    assert "git push --atomic" in block
    assert "git push --force" not in block
    assert "Version image collision" in block
    assert "Tag collision" in block
    assert '--verify-tag --prerelease --latest=false' in block
    assert "gh api" in block and "--paginate" in block
    assert block.index("Pin immutable image version") < block.index("Create or verify the GitHub prerelease")
    assert block.index("Create or verify the GitHub prerelease") < block.index("Advance the mutable dev image")


@pytest.mark.parametrize("status,message,expected", [
    (0, "sha256:" + "a" * 64, "sha256:" + "a" * 64),
    (1, "manifest unknown", "missing"),
    (1, "ghcr.io/example/project:dev: not found", "missing"),
    (1, "unauthorized: authentication required", None),
    (1, "network unavailable", None),
    (0, "unexpected output", None),
])
def test_registry_digest_distinguishes_missing_from_errors(tmp_path, status, message, expected):
    fake = tmp_path / "docker"
    fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$FAKE_MESSAGE\" >&2\nexit \"$FAKE_STATUS\"\n")
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
               FAKE_MESSAGE=message, FAKE_STATUS=str(status))
    result = subprocess.run(["bash", str(REPO / "scripts/ci_registry_digest.sh"),
                             "ghcr.io/example/project:dev"], env=env,
                            capture_output=True, text=True)
    if expected is None:
        assert result.returncode != 0
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected
