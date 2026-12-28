"""Offline gating tests for the release workflow and its tag classifier.

No GitHub, no GHCR, no network: assert the structural invariants the release
gate depends on (least-privilege permissions, SHA-pinned actions, the
classify -> pytest -> dual-arch build/smoke -> digest promotion ordering),
exercise scripts/ci_release_tag.py directly, and run actionlint when installed.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RELEASE_PATH = REPO / ".github/workflows/release.yml"
RELEASE = RELEASE_PATH.read_text()
CI_PATH = REPO / ".github/workflows/ci.yml"
CI = CI_PATH.read_text()
README = (REPO / "README.md").read_text()


def _trigger_keys(text: str) -> set[str]:
    """Top-level trigger keys of a workflow's ``on:`` block (indentation-scoped)."""
    keys: set[str] = set()
    inside = False
    for line in text.splitlines():
        if re.match(r"^on:\s*(#.*)?$", line):
            inside = True
            continue
        if not inside:
            continue
        match = re.match(r"^  ([A-Za-z_][\w-]*):", line)
        if match:
            keys.add(match.group(1))
        elif line and not line.startswith((" ", "#")):
            inside = False
    return keys


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- tag classifier logic ----------------------------------------------------------

@pytest.mark.parametrize("tag,version,prerelease,stable", [
    ("v1.2.3", "1.2.3", False, True),
    ("1.2.3", "1.2.3", False, True),
    ("v0.0.0", "0.0.0", False, True),
    ("v10.20.30", "10.20.30", False, True),
    ("v1.2.3-rc.1", "1.2.3-rc.1", True, False),
    ("v1.2.3-alpha.1.beta.2", "1.2.3-alpha.1.beta.2", True, False),
    ("v1.2.3+build.5", "1.2.3+build.5", False, True),
    ("v1.2.3-rc.1+build.5", "1.2.3-rc.1+build.5", True, False),
])
def test_classify_accepts_strict_semver(tag, version, prerelease, stable):
    mod = _load_script("ci_release_tag")
    assert mod.classify(tag) == (version, prerelease, stable)


@pytest.mark.parametrize("tag", [
    "", "v", "vx", "v1.2", "1.2", "v1.2.3.4", "v01.2.3", "v1.02.3", "vv1.2.3",
    "V1.2.3", "v1.2.3-", "v1.2.3+", "release-1.2.3", "v1.2.3 ", "1.2.3-rc..1",
    "v1.2.3-01", "v-1.2.3",
])
def test_classify_rejects_non_semver(tag):
    mod = _load_script("ci_release_tag")
    with pytest.raises(ValueError):
        mod.classify(tag)


def test_main_emits_github_outputs(monkeypatch, capsys):
    mod = _load_script("ci_release_tag")
    monkeypatch.setenv("RELEASE_TAG", "v2.0.0-rc.1")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "version=2.0.0-rc.1" in out
    assert "prerelease=true" in out
    assert "stable=false" in out
    assert "candidate_tag=sha-0123456789ab" in out


def test_main_fails_on_bad_tag(monkeypatch, capsys):
    mod = _load_script("ci_release_tag")
    monkeypatch.setenv("RELEASE_TAG", "vnot-semver")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main() == 2
    assert "FAIL" in capsys.readouterr().err


def test_main_fails_on_bad_sha(monkeypatch, capsys):
    mod = _load_script("ci_release_tag")
    monkeypatch.setenv("RELEASE_TAG", "v1.0.0")
    monkeypatch.setenv("COMMIT_SHA", "not-a-sha")
    assert mod.main() == 2


# --- workflow structural invariants --------------------------------------------------

def test_release_triggers_only_on_version_tags():
    assert re.search(r'^on:\n  push:\n    tags: \["v\*"\]', RELEASE, re.M)


def test_trigger_surface_is_main_push_and_version_tag_only():
    """Vera release blocker 1: the documented publishing policy is a push to
    ``main`` (CI, including its gated publish job) plus a strict-semver ``v*``
    tag (Release) and nothing else. No pull-request, schedule, dispatch, call,
    release or create trigger may appear without a documented reason."""
    assert _trigger_keys(CI) == {"push"}
    assert _trigger_keys(RELEASE) == {"push"}
    for text in (CI, RELEASE):
        for forbidden in ("pull_request", "pull_request_target", "schedule",
                          "workflow_dispatch", "workflow_call", "release:",
                          "create:", "delete:"):
            assert forbidden not in text


def test_each_workflow_names_its_trigger_scope():
    # The trigger is scoped, not a bare push: CI on the main branch, Release on
    # version tags — the two documented publishing paths.
    assert re.search(r"^on:\n  push:\n    branches: \[main\]", CI, re.M)
    assert re.search(r'^on:\n  push:\n    tags: \["v\*"\]', RELEASE, re.M)


def test_readme_documents_the_tag_publishing_path():
    """The policy sentence and the Release justification must both exist, so
    the tag path cannot stay undocumented and no trigger can be added silently
    (docs and workflow surface drift together here)."""
    flat = " ".join(README.split())
    assert "strict-semver `v*` tags" in flat
    assert "push to `main`" in flat
    assert "no pull-request, schedule or dispatch triggers anywhere" in flat
    assert "release.yml" in flat
    assert "immutable release point" in flat  # the justification, not just the name


def test_top_level_permissions_are_empty():
    assert re.search(r"^permissions: \{\}", RELEASE, re.M)


def test_every_action_is_sha_pinned():
    uses = re.findall(r"uses:\s*(\S+)", RELEASE)
    assert uses, "no actions found"
    for action in uses:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action), f"unpinned action: {action}"


def _job_block(name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \w|\Z)", RELEASE, re.M | re.S)
    assert match, f"job {name} not found"
    return match.group(1)


def test_least_privilege_job_permissions():
    for job in ("classify", "pytest"):
        perms = re.search(r"permissions:\n((?:      \w+: \w+\n)+)", _job_block(job)).group(1)
        assert "contents: read" in perms
        assert "packages:" not in perms
    for job in ("build-smoke", "promote"):
        perms = re.search(r"permissions:\n((?:      \w+: \w+\n)+)", _job_block(job)).group(1)
        assert "contents: read" in perms
        assert "packages: write" in perms


def test_gate_ordering():
    assert re.search(r"^    needs: classify$", _job_block("pytest"), re.M)
    assert re.search(r"^    needs: \[classify, pytest\]$", _job_block("build-smoke"), re.M)
    assert re.search(r"^    needs: \[classify, build-smoke\]$", _job_block("promote"), re.M)


def test_build_pushes_only_the_immutable_candidate_tag():
    block = _job_block("build-smoke")
    build = re.search(r"id: candidate\n.*?tags: (.+)\n", block, re.S)
    assert build, "candidate build step not found"
    tags_line = build.group(1)
    assert "candidate-tag" in tags_line
    assert "latest" not in tags_line
    assert "outputs.version" not in tags_line


def test_promotion_copies_the_tested_digest():
    block = _job_block("promote")
    assert "docker buildx imagetools create" in block
    assert "DIGEST: ${{ needs.build-smoke.outputs.digest }}" in block
    assert "${IMAGE}@${DIGEST}" in block
    # :latest is promoted only for stable (non-prerelease) releases.
    assert 'if [ "$STABLE" = "true" ]' in block


def test_smoke_runs_on_both_platforms_before_promotion():
    block = _job_block("build-smoke")
    assert block.count("ci_mcp_smoke.py") == 2
    assert "--platform linux/arm64" in block
    # Promotion only retags by digest; it never runs containers itself.
    assert "docker run" not in _job_block("promote")


def test_only_one_image_push_exists():
    # The candidate build is the only step that pushes an image; the public
    # version/latest tags are created by digest promotion afterwards.
    assert RELEASE.count("push: true") == 1


def test_actionlint_passes():
    actionlint = shutil.which("actionlint")
    if actionlint is None:
        pytest.skip("actionlint not installed")
    result = subprocess.run([actionlint, str(RELEASE_PATH)], cwd=REPO,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
