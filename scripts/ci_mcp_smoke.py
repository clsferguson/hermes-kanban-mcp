#!/usr/bin/env python3
"""Dependency-free MCP smoke test for the streamable-HTTP endpoint.

Performs a real MCP ``initialize`` handshake, sends ``notifications/initialized``,
then ``tools/list`` and asserts the expected tool surface. Standard library only,
so it can run on a bare CI host against a freshly built or published container
image (no venv, no project dependencies).

The expected surface is verified against the embedded tool manifest below by
exact set equality — never a bare count — so the same script validates the
47-tool typed surface, the 49-tool integrated surface that adds the bundled
guide tools, and the two-tool discovery/meta surface. ``--surface`` pins one
manifest entry; the default ``auto`` accepts whichever known surface the exposed
tools match exactly and fails with a diff report when they match none.
``--expect-tools`` remains as an explicit numeric override.

Usage:
    python3 scripts/ci_mcp_smoke.py --url http://127.0.0.1:8000/mcp
    python3 scripts/ci_mcp_smoke.py --url http://127.0.0.1:8000/mcp --surface integrated

Exit status is 0 on success, 1 on any failure (message on stderr).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-03-26"

# --- expected tool surface manifest -------------------------------------------------
# CATALOGUED_TOOLS: every tool the server registers in typed mode (the upstream
#   catalogued surface, one entry per README tool group).
# GUIDE_TOOLS: the two bundled workflow-guide tools added by the guides feature.
# META_TOOLS: the discovery-mode collapse (kanban_discover/kanban_call only).
# tests/test_ci_smoke_surface.py drift-guards this manifest against the live
# build_server registry so it cannot silently diverge from the server surface.
CATALOGUED_TOOLS = frozenset({
    "kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock",
    "kanban_create_task", "kanban_edit", "kanban_assign", "kanban_delete",
    "kanban_complete", "kanban_request_review", "kanban_reopen_review", "kanban_block",
    "kanban_schedule", "kanban_move", "kanban_reopen", "kanban_archive", "kanban_bulk_update",
    "kanban_link", "kanban_unlink",
    "kanban_reclaim", "kanban_active_workers", "kanban_get_run", "kanban_inspect_run",
    "kanban_terminate_run", "kanban_task_log", "kanban_dispatch",
    "kanban_stats", "kanban_assignees", "kanban_diagnostics", "kanban_workflow",
    "kanban_config", "kanban_model_options", "kanban_projects", "kanban_list_boards",
    "kanban_list_profiles", "kanban_get_orchestration",
    "kanban_specify", "kanban_decompose", "kanban_estimate",
    "kanban_list_attachments", "kanban_get_attachment", "kanban_upload_attachment",
    "kanban_delete_attachment",
    "kanban_home_channels", "kanban_home_subscribe", "kanban_home_unsubscribe",
})
GUIDE_TOOLS = frozenset({"kanban_guide_list", "kanban_guide_get"})
META_TOOLS = frozenset({"kanban_discover", "kanban_call"})
SURFACE_MANIFEST: dict[str, frozenset[str]] = {
    "typed": CATALOGUED_TOOLS,
    "integrated": CATALOGUED_TOOLS | GUIDE_TOOLS,
    "meta": META_TOOLS,
}


def resolve_surface(names: set[str]) -> tuple[str | None, dict[str, set[str]]]:
    """Return ``(unique_exact_surface_or_None, per_surface_symmetric_diffs)``."""
    diffs = {surface: names ^ expected for surface, expected in SURFACE_MANIFEST.items()}
    exact = [surface for surface, diff in diffs.items() if not diff]
    return (exact[0] if len(exact) == 1 else None), diffs


def check_surface(names: set[str], surface: str = "auto",
                  expect_tools: int | None = None) -> tuple[str | None, list[str]]:
    """Exact-set surface verification. Returns ``(resolved_surface, failures)``.

    ``expect_tools`` overrides manifest matching with a bare count check (kept
    for explicit CI use); otherwise the exposed set must equal one manifest
    surface exactly — extra or missing tools both fail.
    """
    if expect_tools is not None:
        if len(names) != expect_tools:
            return None, [f"expected {expect_tools} tools, got {len(names)}"]
        return None, []
    if surface != "auto":
        target = surface
    else:
        target, diffs = resolve_surface(names)
        if target is None:
            closest = min(diffs, key=lambda s: len(diffs[s]))
            return None, [f"exposed tools match no known manifest surface "
                          f"(closest '{closest}': {sorted(diffs[closest])})"]
    expected = SURFACE_MANIFEST[target]
    missing = expected - names
    extra = names - expected
    if missing or extra:
        return target, [f"surface '{target}' mismatch: missing={sorted(missing)} "
                        f"extra={sorted(extra)}"]
    return target, []


def _post(url: str, payload: dict, session_id: str | None = None) -> tuple[dict | None, str | None]:
    """POST one JSON-RPC message; returns (parsed response or None, session id)."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["mcp-session-id"] = session_id
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read().decode()
            returned_session = response.headers.get("mcp-session-id")
            content_type = response.headers.get("content-type", "")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}: {exc.read().decode()[:400]}") from exc

    if not body.strip():
        return None, returned_session

    if "text/event-stream" in content_type:
        # Streamable HTTP may frame the reply as SSE events; find our response id.
        message = None
        for block in body.split("\n\n"):
            for line in block.splitlines():
                if not line.startswith("data:"):
                    continue
                try:
                    parsed = json.loads(line[len("data:"):].strip())
                except json.JSONDecodeError:
                    continue
                if parsed.get("id") == payload.get("id"):
                    message = parsed
                    break
            if message is not None:
                break
        if message is None:
            raise RuntimeError(f"no JSON-RPC response event for id={payload.get('id')} in SSE stream")
        return message, returned_session

    return json.loads(body), returned_session


def _unwrap(message: dict | None, what: str) -> dict:
    if message is None:
        raise RuntimeError(f"empty response to {what}")
    if "error" in message:
        raise RuntimeError(f"{what} returned error: {json.dumps(message['error'])[:400]}")
    result = message.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"{what} returned no result: {json.dumps(message)[:400]}")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp",
                        help="streamable-HTTP MCP endpoint URL")
    parser.add_argument("--surface", choices=("auto", "typed", "integrated", "meta"),
                        default="auto",
                        help="expected tool surface manifest entry (default: auto — the "
                             "unique known surface the exposed tools match exactly)")
    parser.add_argument("--expect-tools", type=int, default=None,
                        help="override: require exactly this many tools (skips manifest "
                             "matching; the bare-count check only)")
    parser.add_argument("--require", default="kanban_list,kanban_show,kanban_create,kanban_comment,kanban_unblock",
                        help="comma-separated tool names that must be present")
    parser.add_argument("--require-events", action="store_true",
                        help="also verify the documented events contract: capabilities.events, "
                             "events/list definitions and fail-closed anonymous subscribe")
    args = parser.parse_args(argv)

    init, session_id = _post(args.url, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "ci-mcp-smoke", "version": "1.0.0"},
        },
    })
    result = _unwrap(init, "initialize")
    server_info = result.get("serverInfo", {})
    print(f"initialize OK: server={server_info.get('name')} "
          f"protocol={result.get('protocolVersion')} session={'yes' if session_id else 'no'}")
    if not session_id:
        print("WARNING: server did not return an mcp-session-id header", file=sys.stderr)

    _post(args.url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id)

    listing, _ = _post(args.url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                       session_id)
    tools = _unwrap(listing, "tools/list").get("tools", [])
    names = {tool.get("name") for tool in tools}
    required = {name.strip() for name in args.require.split(",") if name.strip()}
    print(f"tools/list OK: {len(names)} tools")

    failures: list[str] = []
    missing = required - names
    if missing:
        failures.append(f"missing required tools: {sorted(missing)}")
    target, surface_failures = check_surface(names, surface=args.surface,
                                             expect_tools=args.expect_tools)
    failures.extend(surface_failures)
    for failure in failures:
        print(f"FAIL: {failure}", file=sys.stderr)
    if failures:
        return 1

    if args.require_events:
        caps = result.get("capabilities", {})
        if caps.get("events") != {}:
            print("FAIL: initialize capabilities missing events", file=sys.stderr)
            return 1
        # Note: the SDK's per-version sieve drops the SEP-3415 ``extensions``
        # manifest from raw initialize results; ``events`` is the documented,
        # load-bearing advertisement (asserted above). The extension manifest is
        # verified on the typed in-memory path instead.
        listing, _ = _post(args.url, {"jsonrpc": "2.0", "id": 3, "method": "events/list",
                                      "params": {}}, session_id)
        definitions = _unwrap(listing, "events/list").get("events", [])
        if not definitions:
            print("FAIL: events/list returned no definitions", file=sys.stderr)
            return 1
        for definition in definitions:
            if not {"name", "description", "delivery", "inputSchema",
                    "payloadSchema"} <= set(definition):
                print(f"FAIL: incomplete event definition {definition.get('name')}",
                      file=sys.stderr)
                return 1
        subscribe, _ = _post(args.url, {
            "jsonrpc": "2.0", "id": 4, "method": "events/subscribe",
            "params": {"name": definitions[0]["name"],
                       "delivery": {"mode": "webhook",
                                    "url": "https://receiver.example.test/hook",
                                    "secret": "whsec_" + "A" * 44}}}, session_id)
        error = subscribe.get("error") or {}
        if error.get("code") != -32015 or (error.get("data") or {}).get("reason") != "anonymous_denied":
            print(f"FAIL: anonymous subscribe not fail-closed: {json.dumps(error)[:200]}",
                  file=sys.stderr)
            return 1
        print("events contract OK: capabilities.events + definitions + fail-closed subscribe")

    print(f"SMOKE OK (surface={target or args.surface})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
