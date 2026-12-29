#!/usr/bin/env python3
"""Synthetic-data MCP smoke for the dev-release container (stdlib only).

Exercises the packaged server end-to-end against ``scripts/ci_fake_hermes_http.py``
over real HTTP: MCP initialize handshake, ``tools/list``, then ``tools/call``
for the core five (kanban_list / kanban_show / kanban_create / kanban_comment /
kanban_unblock) asserting the seeded synthetic tasks flow through, plus the
optional bearer auth gate (``--expect-auth``: unauthenticated initialize must
401, authenticated must succeed).

Complements ``ci_mcp_smoke.py`` (handshake + surface manifest) with real data
movement and auth compatibility. Exit 0 on success, 1 on any failure.

Usage:
    python3 scripts/ci_synth_smoke.py --url http://127.0.0.1:8000/mcp \
        [--expect-auth --mcp-token ***]
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-03-26"
CORE_TOOLS = {"kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock"}


class SmokeError(RuntimeError):
    pass


def _post(url: str, payload: dict, session_id: str | None = None,
          bearer: str | None = None) -> tuple[dict | None, str | None, int]:
    """POST one JSON-RPC message; returns (response, session id, HTTP status)."""
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if session_id:
        headers["mcp-session-id"] = session_id
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read().decode()
            status = response.status
            returned_session = response.headers.get("mcp-session-id")
            content_type = response.headers.get("content-type", "")
    except urllib.error.HTTPError as exc:
        return None, None, exc.code
    if not body.strip():
        return None, returned_session, status
    if "text/event-stream" in content_type:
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
            raise SmokeError(f"no JSON-RPC response event for id={payload.get('id')}")
        return message, returned_session, status
    return json.loads(body), returned_session, status


def _result(message: dict | None, what: str) -> dict:
    if message is None:
        raise SmokeError(f"empty response to {what}")
    if "error" in message:
        raise SmokeError(f"{what} returned error: {json.dumps(message['error'])[:300]}")
    result = message.get("result")
    if not isinstance(result, dict):
        raise SmokeError(f"{what} returned no result: {json.dumps(message)[:300]}")
    return result


def _call_output(result: dict, what: str) -> dict:
    """Unwrap a tools/call result into the tool's dict output."""
    if result.get("isError"):
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        raise SmokeError(f"{what} failed: {''.join(texts)[:300]}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    texts = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    try:
        return json.loads(texts)
    except ValueError as exc:
        raise SmokeError(f"{what} returned no parsable output: {texts[:200]}") from exc


def _call(url: str, session_id: str | None, name: str, arguments: dict,
          bearer: str | None) -> dict:
    message, _, status = _post(url, {"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                                     "params": {"name": name, "arguments": arguments}},
                               session_id, bearer)
    if status >= 400:
        raise SmokeError(f"{name}: HTTP {status}")
    return _call_output(_result(message, name), name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--expect-auth", action="store_true",
                        help="verify the bearer auth gate: unauthenticated 401, then authenticated")
    parser.add_argument("--mcp-token", default=None,
                        help="bearer token for the MCP endpoint when --expect-auth is set")
    args = parser.parse_args(argv)

    bearer = args.mcp_token if args.expect_auth else None
    if args.expect_auth:
        message, _, status = _post(args.url, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                       "clientInfo": {"name": "ci-synth-smoke", "version": "1.0.0"}}})
        if status != 401:
            print(f"FAIL: unauthenticated initialize returned HTTP {status}, expected 401",
                  file=sys.stderr)
            return 1
        print("auth gate OK: unauthenticated initialize rejected with 401")

    init, session_id, _status = _post(args.url, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                   "clientInfo": {"name": "ci-synth-smoke", "version": "1.0.0"}}}, None, bearer)
    result = _result(init, "initialize")
    print(f"initialize OK: server={result.get('serverInfo', {}).get('name')} "
          f"protocol={result.get('protocolVersion')}")
    _post(args.url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id, bearer)

    listing, _, status = _post(args.url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                                          "params": {}}, session_id, bearer)
    if status >= 400:
        raise SmokeError(f"tools/list: HTTP {status}")
    names = {tool.get("name") for tool in _result(listing, "tools/list").get("tools", [])}
    missing = CORE_TOOLS - names
    if missing:
        print(f"FAIL: missing core tools: {sorted(missing)}", file=sys.stderr)
        return 1
    print(f"tools/list OK: {len(names)} tools, core five present")

    listed = _call(args.url, session_id, "kanban_list", {}, bearer)
    ids = {task.get("id") for task in listed.get("tasks", [])}
    if not {"t_synth_blocked", "t_synth_todo"} <= ids:
        print(f"FAIL: seeded synthetic tasks not listed: {sorted(ids)}", file=sys.stderr)
        return 1
    print(f"kanban_list OK: {listed.get('total_matching')} synthetic tasks listed")

    shown = _call(args.url, session_id, "kanban_show", {"task_id": "t_synth_blocked"}, bearer)
    if (shown.get("task") or {}).get("title") != "synthetic blocked task":
        print(f"FAIL: kanban_show returned unexpected task: {json.dumps(shown)[:200]}",
              file=sys.stderr)
        return 1
    print("kanban_show OK: synthetic task state matches the seed")

    created = _call(args.url, session_id, "kanban_create",
                    {"title": "synthetic created task", "body": "filed by the smoke"}, bearer)
    new_id = created.get("task_id")
    if not new_id or created.get("status") != "triage":
        print(f"FAIL: kanban_create did not file into triage: {json.dumps(created)[:200]}",
              file=sys.stderr)
        return 1
    print(f"kanban_create OK: {new_id} filed into triage")

    commented = _call(args.url, session_id, "kanban_comment",
                      {"task_id": new_id, "body": "synthetic comment", "author": "smoke"}, bearer)
    if not commented.get("ok"):
        print(f"FAIL: kanban_comment did not succeed: {json.dumps(commented)[:200]}",
              file=sys.stderr)
        return 1
    print("kanban_comment OK: comment appended")

    try:
        unblocked = _call(args.url, session_id, "kanban_unblock", {"task_id": "t_synth_blocked"}, bearer)
        ok = bool(unblocked.get("ok") and unblocked.get("status") == "ready"
                  and unblocked.get("previous_status") == "blocked")
        detail = json.dumps(unblocked)[:200]
    except SmokeError as exc:
        # A retry against a backend a prior attempt already unblocked: the task
        # is 'ready' now, which is the end state this step asserts.
        shown = _call(args.url, session_id, "kanban_show", {"task_id": "t_synth_blocked"}, bearer)
        ok = (shown.get("task") or {}).get("status") == "ready"
        detail = str(exc)[:200]
    if not ok:
        print(f"FAIL: kanban_unblock unexpected result: {detail}", file=sys.stderr)
        return 1
    print("kanban_unblock OK: blocked -> ready")

    print("SYNTH SMOKE OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SmokeError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        sys.exit(1)