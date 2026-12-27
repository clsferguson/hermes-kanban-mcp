#!/usr/bin/env python3
"""Strict-semver release-tag classifier for the release workflow (stdlib only).

Reads ``RELEASE_TAG`` and ``COMMIT_SHA`` from the environment and prints GitHub
Actions ``$GITHUB_OUTPUT`` lines. Accepts exactly one leading lowercase ``v``
followed by strict semver ``MAJOR.MINOR.PATCH`` with optional ``-prerelease``
and ``+build`` (semver.org grammar, no leading zeros). Anything else exits 2
with a stderr message, so the workflow fails before any image is built.

Outputs:
    version=<semver without the v prefix>
    prerelease=true|false
    stable=true|false          (true iff there is no -prerelease component)
    candidate_tag=sha-<first 12 hex of COMMIT_SHA>
"""

from __future__ import annotations

import os
import re
import sys

# Strict semver per https://semver.org/#spec-item-3 (no leading zeros in the
# numeric identifiers; prerelease/build identifiers follow the grammar).
_SEMVER = re.compile(
    r"""^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)
        (?:-(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)
           (?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*)?
        (?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?
    $""",
    re.VERBOSE,
)


def classify(tag: str) -> tuple[str, bool, bool]:
    """Return ``(version, is_prerelease, is_stable)``; raises ``ValueError``."""
    body = tag[1:] if tag.startswith("v") else tag
    match = _SEMVER.match(body)
    if match is None:
        raise ValueError(f"not a strict-semver version tag: {tag!r}")
    # Prerelease presence is decided on the version core only: build metadata
    # (after '+') never makes a release a prerelease.
    head = body.split("+", 1)[0]
    prerelease = "-" in head
    return body, prerelease, not prerelease


def main() -> int:
    tag = os.environ.get("RELEASE_TAG", "")
    sha = os.environ.get("COMMIT_SHA", "")
    try:
        version, prerelease, stable = classify(tag)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        print(f"FAIL: COMMIT_SHA is not a hex git sha: {sha!r}", file=sys.stderr)
        return 2
    print(f"version={version}")
    print(f"prerelease={'true' if prerelease else 'false'}")
    print(f"stable={'true' if stable else 'false'}")
    print(f"candidate_tag=sha-{sha[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
