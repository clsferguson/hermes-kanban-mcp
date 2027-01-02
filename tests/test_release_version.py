"""Offline tests for the CalVer dev-channel version tool (scripts/release_version.py).

No GitHub, no network: normalization, collision-safe sequencing, stamping and
the env-driven classify mode that the dev release workflow runs.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load_script():
    spec = importlib.util.spec_from_file_location("release_version", REPO / "scripts" / "release_version.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- normalization -------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("v2026.12.00-dev.1", "2026.12.0.dev1"),
    ("2026.12.00-dev.1", "2026.12.0.dev1"),
    ("2026.12.0.dev1", "2026.12.0.dev1"),          # idempotent on the normalized form
    ("v2026.12.03-dev.12", "2026.12.3.dev12"),     # leading zeros stripped (PEP 440)
    ("v2027.01.00-dev.1", "2027.1.0.dev1"),
])
def test_normalize(value, expected):
    assert _load_script().normalize(value) == expected


@pytest.mark.parametrize("value", [
    "", "v", "0.3.0", "v1.2.3", "2026.12.00", "v2026.12.00-dev.", "dev.1",
    "2026.12.00-rc.1", "v2026.12.0-dev.1-extra", "2026.12.00-dev.x",
])
def test_normalize_rejects_non_dev_prereleases(value):
    with pytest.raises(ValueError):
        _load_script().normalize(value)


def test_tag_from_version_round_trip():
    mod = _load_script()
    for version in ("2026.12.0.dev1", "2026.12.3.dev12", "2027.1.0.dev1"):
        tag = mod.tag_from_version(version)
        assert mod.normalize(tag) == version
    assert mod.tag_from_version("2026.12.0.dev1") == "v2026.12.00-dev.1"
    assert mod.tag_from_version("2026.12.3.dev12") == "v2026.12.03-dev.12"
    with pytest.raises(ValueError):
        mod.tag_from_version("2026.12.dev1")       # needs a YYYY.MM.NN core


def test_normalization_matches_packaging_when_available():
    packaging = pytest.importorskip("packaging.version")
    mod = _load_script()
    for tag, expected in (("v2026.12.00-dev.1", "2026.12.0.dev1"),
                          ("v2026.12.03-dev.12", "2026.12.3.dev12")):
        assert packaging.Version(mod.normalize(tag)) == packaging.Version(expected)


# --- collision-safe sequencing ----------------------------------------------------------

def test_resolve_fresh_month_starts_at_zero_zero_dev_one():
    assert _load_script().resolve("2026.12", []) == "v2026.12.00-dev.1"


def test_resolve_advances_dev_sequence_within_a_slot():
    mod = _load_script()
    assert mod.resolve("2026.12", ["v2026.12.00-dev.1"]) == "v2026.12.00-dev.2"
    assert mod.resolve("2026.12", ["v2026.12.00-dev.1", "v2026.12.00-dev.2"]) == "v2026.12.00-dev.3"


def test_resolve_skips_slots_occupied_by_a_stable_release():
    mod = _load_script()
    assert mod.resolve("2026.12", ["v2026.12.00"]) == "v2026.12.01-dev.1"
    assert mod.resolve("2026.12", ["v2026.12.00", "v2026.12.01"]) == "v2026.12.02-dev.1"
    # A stable tag after dev prereleases still advances to the next slot.
    assert mod.resolve("2026.12", ["v2026.12.00-dev.1", "v2026.12.00"]) == "v2026.12.01-dev.1"


def test_resolve_month_rollover_restarts_at_zero_zero():
    mod = _load_script()
    assert mod.resolve("2027.01", ["v2026.12.00-dev.1", "v2026.12.00-dev.2"]) == "v2027.01.00-dev.1"
    with pytest.raises(ValueError):
        mod.resolve("2026-12", [])                  # month must be YYYY.MM


def test_resolve_cli_reads_tags_from_file(tmp_path):
    mod = _load_script()
    tags = tmp_path / "tags.txt"
    tags.write_text("v0.1.0\nv0.2.0\nv2026.12.00-dev.1\n")
    assert mod.main(["resolve", "--month", "2026.12", "--tags", str(tags)]) == 0


# --- classify / validate -----------------------------------------------------------------

def test_classify_emits_the_promotion_plan():
    mod = _load_script()
    fields = mod.classify("v2026.12.00-dev.1", "0123456789abcdef0123456789abcdef01234567")
    assert fields == {
        "version": "2026.12.0.dev1",
        "normalized": "2026.12.0.dev1",
        "stable": "false",
        "channel": "dev",
        "candidate_tag": "sha-0123456789ab",
    }


@pytest.mark.parametrize("tag,sha", [
    ("", "0123456789abcdef0123456789abcdef01234567"),
    ("v0.3.0", "0123456789abcdef0123456789abcdef01234567"),     # stable semver is not a dev tag
    ("v2026.12.0-dev.1", "0123456789abcdef0123456789abcdef01234567"),  # NN must be padded
    ("v2026.12.00-dev.1", "not-a-sha"),
    ("v2026.12.00-dev.1", ""),
])
def test_classify_rejects_bad_input(tag, sha):
    with pytest.raises(ValueError):
        _load_script().classify(tag, sha)


def test_validate_accepts_matching_normalizations():
    mod = _load_script()
    mod.validate("2026.12.0.dev1", "v2026.12.00-dev.1")        # no raise
    mod.validate("v2026.12.00-dev.1", "v2026.12.00-dev.1")
    with pytest.raises(ValueError):
        mod.validate("0.3.0", "v2026.12.00-dev.1")             # unstamped stable version
    with pytest.raises(ValueError):
        mod.validate("2026.12.1.dev1", "v2026.12.00-dev.1")    # wrong slot


def test_classify_cli_mode(monkeypatch, capsys):
    mod = _load_script()
    monkeypatch.setenv("DEV_RELEASE_TAG", "v2026.12.00-dev.1")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main([]) == 0
    out = capsys.readouterr().out
    assert "version=2026.12.0.dev1" in out
    assert "stable=false" in out
    assert "channel=dev" in out
    assert "candidate_tag=sha-0123456789ab" in out


def test_classify_cli_fails_on_bad_tag(monkeypatch, capsys):
    mod = _load_script()
    monkeypatch.setenv("DEV_RELEASE_TAG", "vnope")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main([]) == 2
    assert "FAIL" in capsys.readouterr().err


# --- stamping ------------------------------------------------------------------------------

def test_stamp_rewrites_pyproject_and_init(tmp_path):
    mod = _load_script()
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "hermes-kanban-mcp"\nversion = "0.3.0"\n\n'
                         '[build-system]\nrequires = ["hatchling"]\n')
    init = tmp_path / "__init__.py"
    init.write_text('"""pkg."""\n\n__version__ = "0.3.0"\n')
    mod.stamp("2026.12.0.dev1", pyproject, init, lock=False)
    assert 'version = "2026.12.0.dev1"' in pyproject.read_text()
    assert '__version__ = "2026.12.0.dev1"' in init.read_text()
    # Surrounding content is preserved.
    assert 'name = "hermes-kanban-mcp"' in pyproject.read_text()
    assert '"""pkg."""' in init.read_text()
    # Stamping is idempotent for the same version.
    mod.stamp("2026.12.0.dev1", pyproject, init, lock=False)
    assert pyproject.read_text().count('version = "2026.12.0.dev1"') == 1


def test_stamp_rejects_files_without_a_version_line(tmp_path):
    mod = _load_script()
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "x"\n')
    init = tmp_path / "__init__.py"
    init.write_text('__version__ = "0.3.0"\n')
    with pytest.raises(ValueError):
        mod.stamp("2026.12.0.dev1", pyproject, init, lock=False)
    pyproject.write_text('[project]\nversion = "0.3.0"\n')
    init.write_text('"""pkg."""\n')
    with pytest.raises(ValueError):
        mod.stamp("2026.12.0.dev1", pyproject, init, lock=False)


def test_repo_version_files_are_consistent():
    """The committed tree must carry one normalized version in both metadata files."""
    mod = _load_script()
    pyproject = (REPO / "pyproject.toml").read_text()
    init = (REPO / "src/hermes_kanban_mcp/__init__.py").read_text()
    versions = {
        line.split('"')[1] for line in pyproject.splitlines()
        if line.startswith("version = ")
    } | {
        line.split('"')[1] for line in init.splitlines()
        if line.startswith("__version__ = ")
    }
    assert len(versions) == 1, f"version metadata drifted: {versions}"

# --- tag-from-version / plan modes ----------------------------------------------------------

def test_tag_from_version_cli(capsys):
    mod = _load_script()
    assert mod.main(["tag-from-version", "--version", "2026.12.0.dev1"]) == 0
    assert capsys.readouterr().out.strip() == "v2026.12.00-dev.1"


def _plan_files(tmp_path, pyproject_version, init_version):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(f'[project]\nname = "x"\nversion = "{pyproject_version}"\n')
    init = tmp_path / "__init__.py"
    init.write_text(f'__version__ = "{init_version}"\n')
    tags = tmp_path / "empty_tags.txt"
    tags.write_text("")
    return str(pyproject), str(init), str(tags)


def test_plan_derives_tag_and_flags_unused(tmp_path, monkeypatch, capsys):
    mod = _load_script()
    pyproject, init, _ = _plan_files(tmp_path, "2026.12.0.dev1", "2026.12.0.dev1")
    tags = tmp_path / "tags.txt"
    tags.write_text("v0.1.0\nv0.2.0\n")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main(["plan", "--pyproject", pyproject, "--init", init,
                     "--tags-file", str(tags)]) == 0
    out = capsys.readouterr().out
    assert "tag=v2026.12.00-dev.1" in out
    assert "version=2026.12.0.dev1" in out
    assert "stable=false" in out
    assert "channel=dev" in out
    assert "tag_exists=false" in out
    assert "candidate_tag=sha-0123456789ab" in out


def test_plan_flags_existing_tag(tmp_path, monkeypatch, capsys):
    mod = _load_script()
    pyproject, init, _ = _plan_files(tmp_path, "2026.12.0.dev1", "2026.12.0.dev1")
    tags = tmp_path / "tags.txt"
    tags.write_text("v2026.12.00-dev.1\n")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main(["plan", "--pyproject", pyproject, "--init", init,
                     "--tags-file", str(tags)]) == 0
    assert "tag_exists=true" in capsys.readouterr().out


def test_plan_rejects_drifted_versions(tmp_path, monkeypatch, capsys):
    mod = _load_script()
    pyproject, init, empty = _plan_files(tmp_path, "2026.12.0.dev1", "2026.12.1.dev1")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main(["plan", "--pyproject", pyproject, "--init", init,
                     "--tags-file", empty]) == 2
    assert "drifted" in capsys.readouterr().err


def test_plan_rejects_unstamped_stable_version(tmp_path, monkeypatch, capsys):
    mod = _load_script()
    pyproject, init, empty = _plan_files(tmp_path, "0.3.0", "0.3.0")
    monkeypatch.setenv("COMMIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    assert mod.main(["plan", "--pyproject", pyproject, "--init", init,
                     "--tags-file", empty]) == 2
    assert "FAIL" in capsys.readouterr().err


def test_plan_rejects_bad_sha(tmp_path, monkeypatch, capsys):
    mod = _load_script()
    pyproject, init, empty = _plan_files(tmp_path, "2026.12.0.dev1", "2026.12.0.dev1")
    monkeypatch.setenv("COMMIT_SHA", "not-a-sha")
    assert mod.main(["plan", "--pyproject", pyproject, "--init", init,
                     "--tags-file", empty]) == 2



def test_resolve_does_not_fill_old_sequence_gaps():
    mod = _load_script()
    assert mod.resolve("2026.12", ["v2026.12.00-dev.1", "v2026.12.00-dev.4"]) == "v2026.12.00-dev.5"
    for month in ("2026.00", "2026.13"):
        with pytest.raises(ValueError):
            mod.resolve(month, [])


def test_automatic_tag_uses_exact_sha_for_retry(tmp_path):
    mod = _load_script()
    p, i, _ = _plan_files(tmp_path, "2026.12.0.dev3", "2026.12.0.dev3")
    sha = "a" * 40
    refs = {"v2026.12.00-dev.3": sha}
    assert mod.automatic_tag(Path(p), Path(i), refs, sha, "2027-01-01") == "v2026.12.00-dev.3"
    assert mod.automatic_tag(Path(p), Path(i), refs, "b" * 40, "2026-12-30") == "v2026.12.00-dev.4"
    assert mod.automatic_tag(Path(p), Path(i), refs, "b" * 40, "2027-01-01") == "v2027.01.00-dev.1"


def test_read_tag_refs_rejects_bad_and_duplicate_rows(tmp_path):
    mod = _load_script()
    path = tmp_path / "refs"
    sha = "a" * 40
    path.write_text(f"{sha}\trefs/tags/v2026.12.00-dev.3\n")
    assert mod.read_tag_refs(path) == {"v2026.12.00-dev.3": sha}
    path.write_text("not a valid row")
    with pytest.raises(ValueError):
        mod.read_tag_refs(path)
    path.write_text(f"{sha}\trefs/tags/a\n{sha}\trefs/tags/a\n")
    with pytest.raises(ValueError):
        mod.read_tag_refs(path)


@pytest.mark.parametrize("initial", ["2026.12.0.dev1", "2026.12.0"])
def test_prepare_candidate_deterministic_metadata_only(tmp_path, initial):
    import subprocess

    def git(root, *args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    mod = _load_script()
    first = tmp_path / "first"
    first.mkdir()
    # Exercise both a dev integration and a fast-forward from stable metadata.
    init = first / "src/hermes_kanban_mcp/__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text(f'__version__ = "{initial}"\n')
    (first / "pyproject.toml").write_text(
        f'[project]\nname = "hermes-kanban-mcp"\nversion = "{initial}"\n')
    (first / "uv.lock").write_text(
        f'[[package]]\nname = "hermes-kanban-mcp"\nversion = "{initial}"\n'
        'source = { editable = "." }\n')
    git(first, "init", "-q")
    git(first, "add", ".")
    git(first, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    base = git(first, "rev-parse", "HEAD")
    second = tmp_path / "second"
    git(tmp_path, "clone", "--quiet", str(first), str(second))
    version = "2030.1.0.dev9"
    sha = mod.prepare_candidate(version, "2030-01-01", first)
    assert sha == mod.prepare_candidate(version, "2030-01-01", second)
    assert mod.prepare_candidate(version, "2030-01-02", first) == sha
    assert git(first, "rev-parse", "HEAD^") == base
    assert set(git(first, "diff", "--name-only", base, sha).splitlines()) == {
        "pyproject.toml", "src/hermes_kanban_mcp/__init__.py", "uv.lock"
    }
    assert git(first, "status", "--porcelain") == ""
    assert mod.plan(first / "pyproject.toml", first / "src/hermes_kanban_mcp/__init__.py",
                    [], sha)["normalized"] == version


def test_lock_stamp_refuses_drift(tmp_path):
    mod = _load_script()
    lock = tmp_path / "uv.lock"
    lock.write_text('[[package]]\nname = "hermes-kanban-mcp"\nversion = "1.0.0"\n'
                    'source = { editable = "." }\n')
    with pytest.raises(ValueError, match="drifted"):
        mod._stamp_lockfile(lock, "2.0.0", "3.0.0")
    assert 'version = "1.0.0"' in lock.read_text()

def test_automatic_tag_from_stable_metadata_advances_to_unused_slot(tmp_path):
    mod = _load_script()
    p, i, _ = _plan_files(tmp_path, "2027.1.2", "2027.1.2")
    sha = "a" * 40
    refs = {f"v2027.01.{n:02d}": sha for n in range(3)}
    refs["v2027.01.02-dev.5"] = "b" * 40
    assert mod.automatic_tag(Path(p), Path(i), refs, sha, "2027-01-02") == "v2027.01.03-dev.1"
    refs["v2027.01.03-dev.1"] = "c" * 40
    assert mod.automatic_tag(Path(p), Path(i), refs, sha, "2027-01-02") == "v2027.01.03-dev.2"
    assert mod.automatic_tag(Path(p), Path(i), refs, sha, "2027-02-01") == "v2027.02.00-dev.1"
    with pytest.raises(ValueError):
        mod.plan(Path(p), Path(i), list(refs), sha)


@pytest.mark.parametrize("project,package", [
    ("2027.1.2", "2027.1.3"),
    ("2027.1.2", "2027.1.2.dev1"),
    ("0.3.0", "0.3.0"),
    ("2027.13.2", "2027.13.2"),
    ("2027.1.dev1", "2027.1.dev1"),
])
def test_automatic_tag_refuses_inconsistent_or_invalid_source_versions(tmp_path, project, package):
    mod = _load_script()
    p, i, _ = _plan_files(tmp_path, project, package)
    with pytest.raises(ValueError):
        mod.automatic_tag(Path(p), Path(i), {}, "a" * 40, "2027-01-02")
