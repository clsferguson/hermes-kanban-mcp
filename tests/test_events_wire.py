"""Wire-level proof of the documented events contract against the real entry point.

Speaks raw JSON-RPC over streamable HTTP (stdlib only, like the CI smoke) so
the ``capabilities.events`` advertisement, the ``events/list`` definitions and
the fail-closed anonymous registration are verified on the wire itself, not
just through typed SDK models (which drop unknown capability fields).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from tests.test_transports import live_fake  # noqa: F401  (shared fixture)

pytestmark = pytest.mark.anyio

ENTRY = shutil.which("hermes-kanban-mcp", path=str(Path(sys.executable).parent))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _post(url: str, payload: dict, session_id: str | None = None):
    """POST one JSON-RPC message; returns (parsed response, session id)."""
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if session_id:
        headers["mcp-session-id"] = session_id
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=20) as response:
        body = response.read().decode()
        sid = response.headers.get("mcp-session-id")
        content_type = response.headers.get("content-type", "")
    if not body.strip():
        return None, sid  # 202 Accepted for notifications
    if "text/event-stream" not in content_type:
        return json.loads(body), sid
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
        raise RuntimeError(f"no JSON-RPC response event for id={payload.get('id')}")
    return message, sid


@pytest.mark.skipif(ENTRY is None,
                    reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_wire_events_contract(live_fake, tmp_path):
    url, _fake = live_fake
    port = _free_port()
    proc = subprocess.Popen(
        [ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port)],
        env={**os.environ, "HERMES_URL": url, "HERMES_TOKEN": "tok",
             "HERMES_KANBAN_EVENTS": "1", "HERMES_KANBAN_EVENTS_BOARDS": "default",
             "HERMES_KANBAN_EVENTS_STATE_DIR": str(tmp_path / "events")})
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if proc.poll() is not None:
                    pytest.fail(proc.stderr.read().decode())
                time.sleep(0.1)
        base = f"http://127.0.0.1:{port}/mcp"
        init, sid = _post(base, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                            "clientInfo": {"name": "wire-test", "version": "1"}}})
        caps = init["result"]["capabilities"]
        # Documented advertisement, verified on the raw wire in both handshake
        # eras. (The SDK's per-version sieve drops the SEP-3415 ``extensions``
        # manifest from raw initialize results; it is asserted on the typed
        # in-memory path in test_events_extension.py and injected identically
        # for server/discover by the same middleware.)
        assert caps.get("events") == {}
        _post(base, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)

        listing, _ = _post(base, {"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                                  "params": {}}, sid)
        assert len(listing["result"]["tools"]) == 52       # events-on surface

        events, _ = _post(base, {"jsonrpc": "2.0", "id": 3, "method": "events/list",
                                 "params": {}}, sid)
        definitions = events["result"]["events"]
        assert definitions
        assert events["result"]["resultType"] == "complete"
        for definition in definitions:
            assert {"name", "description", "delivery", "inputSchema",
                    "payloadSchema"} <= set(definition)
            assert definition["delivery"] == ["webhook"]

        # Fail closed on anonymous webhook registration (no credentials set).
        sub, _ = _post(base, {"jsonrpc": "2.0", "id": 4, "method": "events/subscribe",
                              "params": {"name": "kanban.task.completed",
                                         "delivery": {"mode": "webhook",
                                                      "url": "https://receiver.test/h",
                                                      "secret": "whsec_" + "A" * 44}}}, sid)
        assert sub["error"]["code"] == -32015
        assert sub["error"]["data"]["reason"] == "anonymous_denied"
    finally:
        proc.terminate()
        proc.wait(timeout=10)