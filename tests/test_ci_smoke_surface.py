"""Unit tests for the CI smoke script's version-aware tool-surface manifest.

Offline: exercises check_surface/resolve_surface directly and drift-guards the
embedded CATALOGUED_TOOLS manifest against the live build_server registry, so
the 47-tool typed surface and the 49-tool integrated surface (bundled guide
tools) are both validated exactly and neither can silently diverge.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.server import build_server

REPO = Path(__file__).resolve().parents[1]


def _load_smoke():
    spec = importlib.util.spec_from_file_location(
        "ci_mcp_smoke", REPO / "scripts" / "ci_mcp_smoke.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manifest_sizes():
    smoke = _load_smoke()
    assert len(smoke.CATALOGUED_TOOLS) == 47
    assert len(smoke.GUIDE_TOOLS) == 2
    assert len(smoke.META_TOOLS) == 2
    assert len(smoke.SURFACE_MANIFEST["integrated"]) == 49


def test_auto_resolves_every_known_surface():
    smoke = _load_smoke()
    typed, failures = smoke.check_surface(set(smoke.CATALOGUED_TOOLS))
    assert failures == [] and typed == "typed"
    integrated, failures = smoke.check_surface(
        set(smoke.CATALOGUED_TOOLS) | set(smoke.GUIDE_TOOLS))
    assert failures == [] and integrated == "integrated"
    meta, failures = smoke.check_surface(set(smoke.META_TOOLS))
    assert failures == [] and meta == "meta"


def test_explicit_surface_mismatch_fails():
    smoke = _load_smoke()
    target, failures = smoke.check_surface(set(smoke.CATALOGUED_TOOLS), surface="integrated")
    assert target == "integrated" and failures and "missing" in failures[0]


def test_unknown_tool_fails_auto_with_diff():
    smoke = _load_smoke()
    target, failures = smoke.check_surface(set(smoke.CATALOGUED_TOOLS) | {"kanban_extra"})
    assert target is None and failures and "kanban_extra" in failures[0]


def test_missing_tool_fails_auto():
    smoke = _load_smoke()
    names = set(smoke.CATALOGUED_TOOLS) - {"kanban_list"}
    target, failures = smoke.check_surface(names)
    assert target is None and failures and "kanban_list" in failures[0]


def test_expect_tools_override():
    smoke = _load_smoke()
    _, failures = smoke.check_surface(set(smoke.CATALOGUED_TOOLS), expect_tools=47)
    assert failures == []
    _, failures = smoke.check_surface(set(smoke.CATALOGUED_TOOLS), expect_tools=49)
    assert failures and "expected 49" in failures[0]


def test_manifest_drift_guard_against_server_registry():
    smoke = _load_smoke()
    server = build_server(HermesClient("http://hermes.test:9119"))
    actual = set(server.kanban_all_tool_specs)
    typed_manifests = (smoke.CATALOGUED_TOOLS,
                       smoke.CATALOGUED_TOOLS | smoke.GUIDE_TOOLS)
    assert actual in typed_manifests, (
        f"server surface {sorted(actual)} matches no typed manifest; update "
        f"scripts/ci_mcp_smoke.py CATALOGUED_TOOLS/GUIDE_TOOLS")
