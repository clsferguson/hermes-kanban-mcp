#!/usr/bin/env python3
"""CalVer development-channel version tool for the dev release workflow (stdlib only).

The repository publishes two channels (docs/release-channels.md):

* **stable** — reviewed ``main`` pushes (ci.yml) and separately published stable
  CalVer tags/releases. Stable metadata uses the normalized CalVer release core.
  This dev-only tool never rewrites it on main.
* **dev** — the long-lived ``dev`` branch. Each qualifying integration is
  stamped with a CalVer development prerelease ``vYYYY.MM.NN-dev.N`` (padded
  human-facing tag) whose normalized PEP 440 form (e.g. ``2026.12.0.dev1``) is
  the Python package version carried by the wheel and the image metadata.

Sequencing is deterministic and collision-safe: ``resolve`` walks month slots
from ``NN=00`` upward and, within a slot, ``dev.N`` above the highest existing sequence,
never filling gaps in the published sequence. Month rollover starts a fresh ``YYYY.MM`` series
(``NN`` again begins at ``00``). Tags are never reused: a tag that exists at a
different commit means the stamp must be advanced before publishing.

Modes
-----
``classify``  (default, env-driven)  read ``DEV_RELEASE_TAG`` + ``COMMIT_SHA``,
    validate the dev tag shape and print ``$GITHUB_OUTPUT`` lines:
    ``version=``, ``normalized=``, ``stable=false``, ``channel=dev``,
    ``candidate_tag=sha-<first 12 hex>``. Exit 2 on any failure.
``resolve``   compute the next unused dev tag for ``--month`` (or the current
    UTC month) given ``--tags`` (one tag per line, e.g. ``git tag -l``).
``validate``  assert a committed package ``--version`` normalizes to the same
    PEP 440 version as ``--tag``. Exit 2 on mismatch.
``stamp``     rewrite ``version = "..."`` in pyproject.toml and
    ``__version__ = "..."`` in the package ``__init__.py`` to ``--version``
    (``--no-lock`` skips the optional ``uv lock`` refresh).
``normalize`` print the PEP 440 normalization of a tag or version argument.

Every mode is pure and offline; the workflow composes them with ``gh``/``git``.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

#: CalVer development prerelease tag: vYYYY.MM.NN-dev.N (padded NN, dev sequence).
DEV_TAG_RE = re.compile(r"^v(?P<year>\d{4})\.(?P<month>\d{2})\.(?P<nn>\d{2})-dev\.(?P<n>\d+)$")
#: Normalized PEP 440 development prerelease: N(.N)*.devN (no leading zeros).
DEV_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*\.dev\d+$")
#: A PEP 440 version core (release segments only), used by ``validate``/``stamp``.
_VERSION_CORE_RE = re.compile(r"^\d+(?:\.\d+)*$")


def normalize(value: str) -> str:
    """Normalize a dev tag or version to its PEP 440 form (``2026.12.0.dev1``).

    Accepts ``v2026.12.00-dev.1``, ``2026.12.00-dev.1`` and the already
    normalized ``2026.12.0.dev1``. Leading zeros in every numeric segment are
    stripped (PEP 440 normalization); ``-dev.N`` becomes ``.devN``. Raises
    ``ValueError`` for anything that is not a CalVer development prerelease.
    """
    text = (value or "").strip()
    if text.startswith("v"):
        text = text[1:]
    match = re.match(r"^(?P<core>\d+(?:\.\d+)*)(?:[-.]dev\.?(?P<n>\d+))?$", text)
    if match is None:
        raise ValueError(f"not a CalVer development prerelease: {value!r}")
    if match.group("n") is None:
        raise ValueError(f"missing dev prerelease component: {value!r}")
    core = ".".join(str(int(seg)) for seg in match.group("core").split("."))
    normalized = f"{core}.dev{int(match.group('n'))}"
    if not DEV_VERSION_RE.match(normalized):
        raise ValueError(f"normalized form is not PEP 440: {value!r} -> {normalized!r}")
    return normalized


def tag_from_version(version: str) -> str:
    """Inverse of :func:`normalize`: ``2026.12.0.dev1`` -> ``v2026.12.00-dev.1``.

    The release core must be exactly ``YYYY.MM.N`` (three numeric segments) so
    the human-facing tag keeps the padded ``NN`` slot. Raises ``ValueError``
    otherwise.
    """
    normalized = normalize(version)
    core = normalized.split(".dev")[0]
    segments = core.split(".")
    if len(segments) != 3:
        raise ValueError(f"dev tag requires a YYYY.MM.NN core: {version!r} -> {normalized!r}")
    year, month, nn = segments
    return f"v{year}.{int(month):02d}.{int(nn):02d}-dev.{normalized.split('.dev')[1]}"


def resolve(month: str | None = None, tags: list[str] | None = None) -> str:
    """Next unused dev tag for ``month`` (default: current UTC month).

    Deterministic collision-safe sequencing: walk ``NN`` slots from ``00``
    upward; within the first slot that has no stable tag, advance above the highest
    existing ``dev.N`` sequence; never fill gaps in the published sequence. A slot
    already carrying dev prereleases keeps advancing ``dev.N`` (the upcoming
    stable release shares the slot); once the stable tag exists, the next slot
    starts. Raises ``ValueError`` if every probed slot is taken (defensive).
    """
    month = month or _dt.datetime.now(_dt.timezone.utc).strftime("%Y.%m")
    if not re.fullmatch(r"\d{4}\.(0[1-9]|1[0-2])", month):
        raise ValueError(f"month must be YYYY.MM: {month!r}")
    existing = {t.strip() for t in (tags or []) if t.strip()}
    for nn in range(100):  # NN slots 00..99 within the month
        slot = f"v{month}.{nn:02d}"
        if slot in existing:
            continue  # stable release occupies the slot; advance to the next NN
        prefix = f"{slot}-dev."
        sequences = [
            int(tag.removeprefix(prefix))
            for tag in existing
            if tag.startswith(prefix) and tag.removeprefix(prefix).isdigit()
        ]
        n = max(sequences, default=0) + 1
        if n >= 1000:
            raise ValueError(f"slot {slot} exhausted dev sequence")
        return f"{prefix}{n}"
    raise ValueError(f"month {month} exhausted all NN slots")


def classify(tag: str, sha: str) -> dict[str, str]:
    """Validate a dev tag + commit SHA and return the promotion plan fields."""
    match = DEV_TAG_RE.match((tag or "").strip())
    if match is None:
        raise ValueError(f"not a CalVer dev release tag: {tag!r}")
    if not re.fullmatch(r"[0-9a-f]{7,40}", (sha or "").strip()):
        raise ValueError(f"COMMIT_SHA is not a hex git sha: {sha!r}")
    normalized = normalize(tag)
    return {
        "version": normalized,
        "normalized": normalized,
        "stable": "false",
        "channel": "dev",
        "candidate_tag": f"sha-{sha.strip()[:12]}",
    }


def validate(version: str, tag: str) -> None:
    """Assert the committed package version normalizes to the release tag's version."""
    normalized_version = normalize(version)
    normalized_tag = normalize(tag)
    if normalized_version != normalized_tag:
        raise ValueError(
            f"package version {version!r} normalizes to {normalized_version!r}, "
            f"tag {tag!r} normalizes to {normalized_tag!r}"
        )


def stamp(version: str, pyproject: Path, init: Path, *, lock: bool = True) -> None:
    """Rewrite the package version in pyproject.toml and ``__init__.py``.

    ``lock`` runs ``uv lock`` (optional refresh) so the frozen lockfile stays
    consistent with the stamped version for ``uv sync --frozen`` builds.
    """
    normalized = normalize(version)
    pyproject_text = pyproject.read_text()
    new_pyproject, count = re.subn(r'(?m)^version = "[^"]*"$', f'version = "{normalized}"',
                                   pyproject_text, count=1)
    if count != 1:
        raise ValueError(f"pyproject.toml has no single version line: {pyproject!s}")
    init_text = init.read_text()
    new_init, count = re.subn(r'(?m)^__version__ = "[^"]*"$', f'__version__ = "{normalized}"',
                              init_text, count=1)
    if count != 1:
        raise ValueError(f"__init__.py has no single __version__ line: {init!s}")
    pyproject.write_text(new_pyproject)
    init.write_text(new_init)
    if lock:
        subprocess.run(["uv", "lock"], cwd=pyproject.parent, check=True,
                       stdout=subprocess.DEVNULL)


def plan(pyproject: Path, init: Path, tags: list[str], sha: str) -> dict[str, str]:
    """Derive the dev release plan from the committed version metadata.

    Validates that pyproject.toml and the package ``__init__.py`` carry the same
    normalized PEP 440 dev prerelease, derives the human-facing tag, and checks
    it against ``tags`` for collision/idempotency. Returns the ``$GITHUB_OUTPUT``
    fields: ``tag``, ``version``, ``normalized``, ``stable=false``,
    ``channel=dev``, ``candidate_tag=sha-<12>``, ``tag_exists=true|false``.
    Raises ``ValueError`` on any validation failure.
    """
    pyproject_version = _read_version(pyproject, 'version = "', '"')
    init_version = _read_version(init, '__version__ = "', '"')
    normalized = normalize(pyproject_version)
    if normalize(init_version) != normalized:
        raise ValueError(
            f"version metadata drifted: pyproject {pyproject_version!r} vs "
            f"__init__ {init_version!r}")
    tag = tag_from_version(normalized)
    if not re.fullmatch(r"[0-9a-f]{7,40}", (sha or "").strip()):
        raise ValueError(f"COMMIT_SHA is not a hex git sha: {sha!r}")
    return {
        "tag": tag,
        "version": normalized,
        "normalized": normalized,
        "stable": "false",
        "channel": "dev",
        "candidate_tag": f"sha-{sha.strip()[:12]}",
        "tag_exists": "true" if tag in {t.strip() for t in tags} else "false",
    }



def read_tag_refs(path: Path) -> dict[str, str]:
    """Parse a complete, successful remote tag-ref listing."""
    refs: dict[str, str] = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) != 2:
            raise ValueError("malformed remote tag reference")
        sha, ref = fields
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or not ref.startswith("refs/tags/"):
            raise ValueError("unexpected remote tag reference")
        name = ref.removeprefix("refs/tags/")
        if not name or name in refs:
            raise ValueError(f"duplicate or empty remote tag {name!r}")
        refs[name] = sha
    return refs


def _source_version(pyproject: Path, init: Path) -> str:
    """Read consistent source metadata from a stable or dev integration.

    A stable-to-dev fast-forward is normal after promotion. Permit normalized
    CalVer stable source metadata only here, not in dev tag validation/plan.
    """
    def source_value(raw: str) -> str:
        if re.fullmatch(r"\d{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9]\d?)", raw):
            return raw
        normalized = normalize(raw)
        tag_from_version(normalized)  # preserve the original source-core guard
        return normalized

    project_version = _read_version(pyproject, 'version = "', '"')
    package_version = _read_version(init, '__version__ = "', '"')
    current = source_value(project_version)
    if source_value(package_version) != current:
        raise ValueError(
            f"version metadata drifted: pyproject {project_version!r} vs "
            f"__init__ {package_version!r}")
    return current


def automatic_tag(pyproject: Path, init: Path, refs: dict[str, str],
                  sha: str, date: str) -> str:
    """Choose a monotonically advancing tag, or reuse the exact released SHA."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("automatic release planning requires a full commit SHA")
    day = _dt.date.fromisoformat(date)
    if day.isoformat() != date:
        raise ValueError("date must be YYYY-MM-DD")
    current = _source_version(pyproject, init)
    if DEV_VERSION_RE.fullmatch(current):
        tag = tag_from_version(current)
        if refs.get(tag) == sha:
            return tag
    return resolve(day.strftime("%Y.%m"), list(refs))


def _stamp_lockfile(path: Path, current: str, target: str) -> None:
    """Update only the version of the editable project in the frozen lockfile."""
    text = path.read_text()
    packages = tomllib.loads(text)["package"]
    matches = [p for p in packages if p["name"] == "hermes-kanban-mcp"]
    if len(matches) != 1 or matches[0].get("source") != {"editable": "."}:
        raise ValueError("expected one editable project in uv.lock")
    if matches[0]["version"] != current:
        raise ValueError("uv.lock project version drifted")
    if current == target:
        return
    blocks = re.split(r"(?m)(?=^\[\[package\]\]$)", text)
    count = 0
    for index, block in enumerate(blocks):
        if re.search(r'(?m)^name = "hermes-kanban-mcp"$', block):
            old = f'version = "{current}"'
            new = f'version = "{target}"'
            if block.count(old) != 1:
                raise ValueError("ambiguous lockfile version")
            blocks[index] = block.replace(old, new, 1)
            count += 1
    if count != 1:
        raise ValueError("ambiguous editable project lockfile block")
    updated = "".join(blocks)
    expected = [dict(p, version=target) if p is matches[0] else p for p in packages]
    if tomllib.loads(updated)["package"] != expected:
        raise ValueError("lockfile stamp changed unexpected package metadata")
    path.write_text(updated)


def prepare_candidate(version: str, date: str, root: Path) -> str:
    """Create a deterministic metadata-only commit in a clean CI checkout."""
    if _dt.date.fromisoformat(date).isoformat() != date:
        raise ValueError("date must be YYYY-MM-DD")

    def git(*args: str, env: dict[str, str] | None = None) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, env=env, check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    base = git("rev-parse", "HEAD")
    if git("status", "--porcelain"):
        raise ValueError("release candidate checkout is not clean")
    pyproject = root / "pyproject.toml"
    init = root / "src/hermes_kanban_mcp/__init__.py"
    lockfile = root / "uv.lock"
    current = _source_version(pyproject, init)
    normalized = normalize(version)
    _stamp_lockfile(lockfile, current, normalized)
    if current == normalized:
        return base
    stamp(normalized, pyproject, init, lock=False)
    if plan(pyproject, init, [], base)["normalized"] != normalized:
        raise ValueError("candidate version does not match metadata")
    allowed = {"pyproject.toml", "src/hermes_kanban_mcp/__init__.py", "uv.lock"}
    changed = set(git("diff", "--name-only").splitlines())
    if changed != allowed:
        raise ValueError(f"unexpected candidate changes: {changed}")
    git("add", "--", *sorted(allowed))
    timestamp = git("show", "-s", "--format=%ct", base)
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="github-actions[bot]",
        GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com",
        GIT_COMMITTER_NAME="github-actions[bot]",
        GIT_COMMITTER_EMAIL="41898282+github-actions[bot]@users.noreply.github.com",
        GIT_AUTHOR_DATE=f"@{timestamp} +0000",
        GIT_COMMITTER_DATE=f"@{timestamp} +0000",
    )
    git("-c", "commit.gpgsign=false", "commit", "-m",
        f"chore(dev): stamp {normalized}", env=env)
    return git("rev-parse", "HEAD")


def _read_version(path: Path, prefix: str, suffix: str) -> str:
    """Read the single ``prefix<value>suffix`` line from a file."""
    text = path.read_text()
    matches = re.findall(re.escape(prefix) + r"([^" + re.escape(suffix) + r"]+)" + re.escape(suffix), text)
    if len(matches) != 1:
        raise ValueError(f"{path!s}: expected exactly one {prefix!r} line, got {len(matches)}")
    return matches[0]


def _main_classify() -> int:
    tag = os.environ.get("DEV_RELEASE_TAG", "")
    sha = os.environ.get("COMMIT_SHA", "")
    try:
        fields = classify(tag, sha)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    for key, value in fields.items():
        print(f"{key}={value}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode")

    p_resolve = sub.add_parser("resolve", help="next unused dev tag for a month")
    p_resolve.add_argument("--month", default=None, help="YYYY.MM (default: current UTC month)")
    p_resolve.add_argument("--tags", default=None,
                           help="file with existing tags, one per line (default: stdin)")

    p_validate = sub.add_parser("validate", help="check a committed version against a tag")
    p_validate.add_argument("--version", required=True)
    p_validate.add_argument("--tag", required=True)

    p_stamp = sub.add_parser("stamp", help="rewrite pyproject.toml + __init__.py version")
    p_stamp.add_argument("--version", required=True)
    p_stamp.add_argument("--pyproject", default="pyproject.toml")
    p_stamp.add_argument("--init", default="src/hermes_kanban_mcp/__init__.py")
    p_stamp.add_argument("--no-lock", action="store_true", help="skip the uv lock refresh")

    p_normalize = sub.add_parser("normalize", help="print the PEP 440 normalization")
    p_normalize.add_argument("value")

    p_tag = sub.add_parser("tag-from-version", help="print the padded dev tag for a version")
    p_tag.add_argument("--version", required=True)

    p_plan = sub.add_parser("plan", help="derive the dev release plan from committed metadata")
    p_plan.add_argument("--pyproject", default="pyproject.toml")
    p_plan.add_argument("--init", default="src/hermes_kanban_mcp/__init__.py")
    p_plan.add_argument("--tags-file", default=None,
                        help="file with existing tags, one per line (default: stdin)")

    p_auto = sub.add_parser("auto-plan", help="choose a dev tag from remote tag targets")
    p_auto.add_argument("--refs-file", required=True)
    p_auto.add_argument("--date", required=True)


    p_prepare = sub.add_parser("prepare", help="stamp a deterministic candidate commit")
    p_prepare.add_argument("--version", required=True)
    p_prepare.add_argument("--date", required=True)

    args = parser.parse_args(argv)
    try:
        if args.mode is None or args.mode == "classify":
            return _main_classify()
        if args.mode == "prepare":
            print(prepare_candidate(args.version, args.date, Path.cwd()))
            return 0
        if args.mode == "auto-plan":
            print(automatic_tag(
                Path("pyproject.toml"), Path("src/hermes_kanban_mcp/__init__.py"),
                read_tag_refs(Path(args.refs_file)), os.environ.get("COMMIT_SHA", ""),
                args.date,
            ))
            return 0
        if args.mode == "resolve":
            tags = (Path(args.tags).read_text().splitlines() if args.tags
                    else sys.stdin.read().splitlines())
            print(resolve(args.month, tags))
            return 0
        if args.mode == "validate":
            validate(args.version, args.tag)
            return 0
        if args.mode == "stamp":
            stamp(args.version, Path(args.pyproject), Path(args.init), lock=not args.no_lock)
            return 0
        if args.mode == "normalize":
            print(normalize(args.value))
            return 0
        if args.mode == "tag-from-version":
            print(tag_from_version(args.version))
            return 0
        if args.mode == "plan":
            tags = (Path(args.tags_file).read_text().splitlines() if args.tags_file
                    else sys.stdin.read().splitlines())
            fields = plan(Path(args.pyproject), Path(args.init), tags,
                          os.environ.get("COMMIT_SHA", ""))
            for key, value in fields.items():
                print(f"{key}={value}")
            return 0
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    parser.error(f"unknown mode: {args.mode}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
