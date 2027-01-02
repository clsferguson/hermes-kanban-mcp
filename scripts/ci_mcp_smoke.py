#!/usr/bin/env python3
"""Dependency-free MCP smoke test for the streamable-HTTP endpoint.

Performs a real MCP ``initialize`` handshake, sends ``notifications/initialized``,
then ``tools/list`` and asserts the expected tool surface. Standard library only,
so it can run on a bare CI host against a freshly built or published container
image (no venv, no project dependencies).

Usage:
    python3 scripts/ci_mcp_smoke.py --url http://127.0.0.1:8000/mcp

Exit status is 0 on success, 1 on any failure (message on stderr).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-03-26"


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
    parser.add_argument("--expect-tools", type=int, default=49,
                        help="expected number of exposed tools (default: 49, the full integrated "
                             "surface: 47 catalogued tools + the two bundled guide tools)")
    parser.add_argument("--require", default="kanban_list,kanban_show,kanban_create,kanban_comment,kanban_unblock",
                        help="comma-separated tool names that must be present")
    parser.add_argument("--require-discovery", action="store_true", help="exercise the discovery dispatcher")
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
    missing = required - names
    print(f"tools/list OK: {len(names)} tools")
    if missing:
        print(f"FAIL: missing required tools: {sorted(missing)}", file=sys.stderr)
        return 1
    if len(names) != args.expect_tools:
        print(f"FAIL: expected {args.expect_tools} tools, got {len(names)}", file=sys.stderr)
        return 1

    if args.require_discovery:
        for request_id, tool, arguments in (
            (5, "kanban_discover", {"query": "kanban_guide_list"}),
            (6, "kanban_call", {"tool": "kanban_guide_list", "args": {}}),
        ):
            message, _ = _post(args.url, {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                                         "params": {"name": tool, "arguments": arguments}}, session_id)
            call = _unwrap(message, tool)
            if call.get("isError"):
                raise RuntimeError(f"{tool} failed")
            value = call.get("structuredContent")
            if not isinstance(value, dict):
                parts = call.get("content", [])
                value = json.loads(parts[0]["text"]) if parts else {}
            if tool == "kanban_discover":
                if not any(row.get("name") == "kanban_guide_list" for row in value.get("tools", [])):
                    raise RuntimeError("guide discovery failed")
            elif not value.get("topics"):
                raise RuntimeError("guide dispatch failed")
        print("discovery contract OK")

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

    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())