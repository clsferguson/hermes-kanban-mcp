"""Reject prerelease or inconsistent metadata before stable publication."""
import re
from pathlib import Path

from release_version import _source_version

if __name__ == "__main__":
    version = _source_version(Path("pyproject.toml"), Path("src/hermes_kanban_mcp/__init__.py"))
    if not re.fullmatch(r"\d{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9]\d?)", version):
        raise SystemExit("Stable publication requires stable normalized CalVer metadata")
    print(version)
