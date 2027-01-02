"""Optional NPM-style bearer auth for the MCP endpoint (design t_e6f25521 #233).

Covers the full contract of ``HERMES_KANBAN_MCP_ACCESS_TOKEN``:
- config validation: unset/blank disabled, <32 chars fails fast at startup;
- ``StaticTokenVerifier``: constant-time acceptance of the configured token only;
- wire gate: missing/wrong bearer -> structured 401 on initialize; valid bearer
  -> 200 and the events surface answers; auth-disabled stays byte-identical;
- principal binding: a verified bearer principal binds subscribe/refresh/
  unsubscribe ownership with no additive credential param;
- ownership isolation: cross-principal refresh creates a new identity,
  cross-principal/anonymous legacy unsubscribe fails closed, wrong credential
  denied;
- redacted RPC-level subscription diagnostic categories (no URL/secret/auth);
- the token never appears in startup stderr.
"""

from __future__ import annotations

import base64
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
from mcp.shared.exceptions import MCPError

from hermes_kanban_mcp.events.extension import (
    CALLBACK_ENDPOINT_ERROR,
    FORBIDDEN_ERROR,
    KanbanEventsExtension,
)
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore

from tests.test_transports import live_fake  # noqa: F401  (shared fixture)

pytestmark = pytest.mark.anyio

ENTRY = shutil.which("hermes-kanban-mcp", path=str(Path(sys.executable).parent))

TOKEN = "kt_" + "0123456789abcdef" * 3  # 67 chars, >= MIN_TOKEN_LENGTH
SHORT_TOKEN = "s" * 31  # one below the minimum
OTHER_TOKEN = "ot_" + "0123456789abcdef" * 3
DOC_SECRET = "whsec_" + base64.b64encode(b"01234567890123456789012345678901").decode()
OPS_CRED = "tok123"
TV_CRED = "tok456"
WRONG_CRED = "nope999"
# The exact principal shape ``authenticated_principal`` yields for the static
# verifier's AccessToken(client_id="bearer:kanban-mcp", scopes=[]):
# compact_json((client_id, issuer, subject)) with no claims and no subject.
BEARER_PRINCIPAL = '["bearer:kanban-mcp",null,null]'


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _post(url: str, payload: dict, session_id: str | None = None, bearer: str | None = None):
    """POST one JSON-RPC message; returns (status, parsed response, session id)."""
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if session_id:
        headers["mcp-session-id"] = session_id
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            status, resp_headers = response.status, response.headers
            body = response.read().decode()
    except urllib.error.HTTPError as exc:
        status, resp_headers = exc.code, exc.headers
        body = exc.read().decode()
    sid = resp_headers.get("mcp-session-id")
    if not body.strip():
        return status, None, sid  # 202 Accepted for notifications
    if "text/event-stream" not in resp_headers.get("content-type", ""):
        return status, json.loads(body), sid
    message = None
    for blk in body.split("\n\n"):
        for line in blk.splitlines():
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
    return status, message, sid


def _start(proc_args: list[str], env_extra: dict[str, str], tmp_path: Path) -> subprocess.Popen:
    return subprocess.Popen(proc_args, env={**os.environ, **env_extra},
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _wait_ready(proc: subprocess.Popen, port: int) -> None:
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            if proc.poll() is not None:
                pytest.fail(proc.stderr.read().decode())
            time.sleep(0.1)
    pytest.fail("server never became ready")


@pytest.fixture
def hub(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t",
                    default_ttl=3600, refresh_window=300)


def _ext(hub, credentials=None, sender=None):
    return KanbanEventsExtension(hub, credentials=credentials or {"ops": "tok123", "tv": "tok456"},
                                 sender=sender)


async def _call(ext, method, **params):
    binding = {m.method: m for m in ext.methods()}
    handler = binding[method]
    return await handler.handler(None, handler.params_type(**params))


class FakeSender:
    def __init__(self, ok=True, reason="verified"):
        self.ok = ok
        self.reason = reason
        self.verified_for: list[str] = []

    async def verify_endpoint(self, subscriber):
        self.verified_for.append(subscriber.id)
        if self.ok:
            subscriber.verified = True
            subscriber.verified_until = time.time() + 300
        return self.ok, self.reason, 200 if self.ok else None


def _doc_params(name="kanban.task.completed", url="https://receiver.test/hook",
                secret=DOC_SECRET, mode="webhook", **kw):
    return {"name": name,
            "delivery": {"mode": mode, "url": url, "secret": secret}, **kw}


# --- config validation ------------------------------------------------------------

def test_auth_config_disabled_by_default():
    from hermes_kanban_mcp.auth import McpAuthConfig

    config = McpAuthConfig.from_env({})
    assert config.enabled is False
    assert config.token == ""


def test_auth_config_blank_token_disabled():
    from hermes_kanban_mcp.auth import McpAuthConfig

    config = McpAuthConfig.from_env({"HERMES_KANBAN_MCP_ACCESS_TOKEN": "   "})
    assert config.enabled is False


def test_auth_config_short_token_fails_fast():
    from hermes_kanban_mcp.auth import McpAuthConfig

    with pytest.raises(ValueError) as exc:
        McpAuthConfig.from_env({"HERMES_KANBAN_MCP_ACCESS_TOKEN": SHORT_TOKEN})
    assert "HERMES_KANBAN_MCP_ACCESS_TOKEN" in str(exc.value)


def test_auth_config_min_length_accepted_and_stripped():
    from hermes_kanban_mcp.auth import McpAuthConfig

    config = McpAuthConfig.from_env({"HERMES_KANBAN_MCP_ACCESS_TOKEN": f"  {TOKEN}  ",
                                     "HERMES_KANBAN_MCP_PUBLIC_URL": "https://kanbanmcp.test"})
    assert config.enabled is True
    assert config.token == TOKEN
    assert config.public_url == "https://kanbanmcp.test"


def test_auth_config_public_url_optional():
    from hermes_kanban_mcp.auth import McpAuthConfig

    assert McpAuthConfig.from_env({"HERMES_KANBAN_MCP_ACCESS_TOKEN": TOKEN}).public_url is None


def test_auth_settings_resource_server_shape():
    from hermes_kanban_mcp.auth import auth_settings_for

    settings = auth_settings_for("https://kanbanmcp.test")
    assert str(settings.issuer_url) == "https://kanbanmcp.test"
    assert str(settings.resource_server_url) == "https://kanbanmcp.test"
    assert settings.validate_token_resource is False


# --- static verifier ----------------------------------------------------------------

async def test_verifier_accepts_configured_token():
    from hermes_kanban_mcp.auth import PRINCIPAL_CLIENT_ID, StaticTokenVerifier

    token = await StaticTokenVerifier(TOKEN).verify_token(TOKEN)
    assert token is not None
    assert token.client_id == PRINCIPAL_CLIENT_ID
    assert token.scopes == []


async def test_verifier_rejects_everything_else():
    from hermes_kanban_mcp.auth import StaticTokenVerifier

    verifier = StaticTokenVerifier(TOKEN)
    for presented in ("", WRONG_CRED, OTHER_TOKEN, TOKEN[:-1], TOKEN.upper()):
        assert await verifier.verify_token(presented) is None


# --- wire-level gate (real entry point, raw JSON-RPC) --------------------------------

@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_wire_auth_missing_bearer_rejected(live_fake, tmp_path):
    url, _ = live_fake
    port = _free_port()
    proc = _start([ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1",
                   "--port", str(port)],
                  {"HERMES_URL": url, "HERMES_TOKEN": "tok", "HERMES_KANBAN_EVENTS": "1",
                   "HERMES_KANBAN_MCP_ACCESS_TOKEN": TOKEN}, tmp_path)
    try:
        _wait_ready(proc, port)
        status, body, _ = _post(f"http://127.0.0.1:{port}/mcp",
                                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                            "clientInfo": {"name": "wire-test", "version": "1"}}})
        assert status == 401
        assert body["error"] == "invalid_token"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_wire_auth_wrong_bearer_rejected(live_fake, tmp_path):
    url, _ = live_fake
    port = _free_port()
    proc = _start([ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1",
                   "--port", str(port)],
                  {"HERMES_URL": url, "HERMES_TOKEN": "tok", "HERMES_KANBAN_EVENTS": "1",
                   "HERMES_KANBAN_MCP_ACCESS_TOKEN": TOKEN}, tmp_path)
    try:
        _wait_ready(proc, port)
        status, _, _ = _post(f"http://127.0.0.1:{port}/mcp",
                             {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                         "clientInfo": {"name": "wire-test", "version": "1"}}},
                             bearer=WRONG_CRED)
        assert status == 401
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_wire_auth_valid_bearer_accepted(live_fake, tmp_path):
    url, _ = live_fake
    port = _free_port()
    proc = _start([ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1",
                   "--port", str(port)],
                  {"HERMES_URL": url, "HERMES_TOKEN": "tok", "HERMES_KANBAN_EVENTS": "1",
                   "HERMES_KANBAN_EVENTS_STATE_DIR": str(tmp_path / "events"),
                   "HERMES_KANBAN_MCP_ACCESS_TOKEN": TOKEN}, tmp_path)
    try:
        _wait_ready(proc, port)
        base = f"http://127.0.0.1:{port}/mcp"
        status, init, sid = _post(base, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {"protocolVersion": "2025-03-26",
                                                    "capabilities": {},
                                                    "clientInfo": {"name": "wire-test", "version": "1"}}},
                                  bearer=TOKEN)
        assert status == 200
        assert init["result"]["capabilities"].get("events") == {}
        _, listing, _ = _post(base, {"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                                 "params": {}}, sid, bearer=TOKEN)
        assert len(listing["result"]["tools"]) == 51  # events-on surface, auth adds nothing
        _, events, _ = _post(base, {"jsonrpc": "2.0", "id": 3, "method": "events/list",
                                 "params": {}}, sid, bearer=TOKEN)
        assert events["result"]["resultType"] == "complete"
        assert events["result"]["events"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_wire_auth_disabled_unchanged(live_fake, tmp_path):
    url, _ = live_fake
    port = _free_port()
    proc = _start([ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1",
                   "--port", str(port)],
                  {"HERMES_URL": url, "HERMES_TOKEN": "tok", "HERMES_KANBAN_EVENTS": "1",
                   "HERMES_KANBAN_EVENTS_STATE_DIR": str(tmp_path / "events")}, tmp_path)
    try:
        _wait_ready(proc, port)
        status, init, _ = _post(f"http://127.0.0.1:{port}/mcp",
                                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                            "clientInfo": {"name": "wire-test", "version": "1"}}})
        assert status == 200
        assert init["result"]["capabilities"].get("events") == {}
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
def test_wire_auth_fail_fast_startup(live_fake):
    url, _ = live_fake
    env = {**os.environ, "HERMES_URL": url, "HERMES_TOKEN": "tok",
           "HERMES_KANBAN_MCP_ACCESS_TOKEN": SHORT_TOKEN}
    r = subprocess.run([ENTRY], env=env, input="", capture_output=True, text=True, timeout=30)
    assert r.returncode != 0
    assert "HERMES_KANBAN_MCP_ACCESS_TOKEN" in r.stderr


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
def test_wire_auth_token_never_logged(live_fake):
    url, _ = live_fake
    env = {**os.environ, "HERMES_URL": url, "HERMES_TOKEN": "tok",
           "HERMES_KANBAN_EVENTS": "1", "HERMES_KANBAN_MCP_ACCESS_TOKEN": TOKEN}
    r = subprocess.run([ENTRY], env=env, input="", capture_output=True, text=True, timeout=30)
    # stdio run exits on EOF; the startup banner must not leak the bearer.
    assert TOKEN not in r.stderr and TOKEN not in r.stdout


# --- verified-principal owner binding (no additive credential param) ------------------

async def test_verified_principal_binds_owner(hub, monkeypatch):
    import hermes_kanban_mcp.events.extension as ext_module

    monkeypatch.setattr(ext_module, "authenticated_principal", lambda ctx: BEARER_PRINCIPAL)
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", **_doc_params())  # no credential param
    record = hub.store.get(result["id"])
    assert record.principal == BEARER_PRINCIPAL
    assert not record.principal.startswith("credential:")


async def test_principal_wins_over_credential(hub, monkeypatch):
    import hermes_kanban_mcp.events.extension as ext_module

    monkeypatch.setattr(ext_module, "authenticated_principal", lambda ctx: BEARER_PRINCIPAL)
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    assert hub.store.get(result["id"]).principal == BEARER_PRINCIPAL


async def test_cross_principal_refresh_is_new_identity(hub, monkeypatch):
    ext = _ext(hub, sender=FakeSender())
    first = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    monkeypatch.setattr(
        __import__("hermes_kanban_mcp.events.extension", fromlist=["x"]),
        "authenticated_principal", lambda ctx: BEARER_PRINCIPAL)
    second = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    assert first["id"] != second["id"]  # refresh never steals another principal's record
    assert hub.store.get(first["id"]).principal == "credential:ops"
    assert hub.store.get(second["id"]).principal == BEARER_PRINCIPAL


async def test_cross_principal_unsubscribe_forbidden(hub, monkeypatch):
    ext = _ext(hub, sender=FakeSender())
    sub = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    monkeypatch.setattr(
        __import__("hermes_kanban_mcp.events.extension", fromlist=["x"]),
        "authenticated_principal", lambda ctx: BEARER_PRINCIPAL)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/unsubscribe", name="kanban.task.completed", arguments={},
                    delivery={"mode": "webhook", "url": "https://receiver.test/hook"})
    assert exc.value.code == FORBIDDEN_ERROR
    assert hub.store.get(sub["id"]).revoked is False


# --- legacy unsubscribe ownership, fail closed ------------------------------------------

async def test_legacy_unsubscribe_anonymous_fail_closed(hub):
    ext = _ext(hub, sender=FakeSender())
    sub = await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                      credential=OPS_CRED)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/unsubscribe", subscription_id=sub["subscriptionId"])
    assert exc.value.code == CALLBACK_ENDPOINT_ERROR
    assert exc.value.data["reason"] == "anonymous_denied"
    assert hub.store.get(sub["subscriptionId"]).revoked is False


async def test_legacy_unsubscribe_wrong_credential_denied(hub):
    ext = _ext(hub, sender=FakeSender())
    sub = await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                      credential=OPS_CRED)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/unsubscribe", subscription_id=sub["subscriptionId"],
                    credential=WRONG_CRED)
    assert exc.value.data["reason"] == "credential_unknown"
    assert hub.store.get(sub["subscriptionId"]).revoked is False


async def test_legacy_unsubscribe_owner_credential_ok(hub):
    ext = _ext(hub, sender=FakeSender())
    sub = await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                      credential=OPS_CRED)
    result = await _call(ext, "events/unsubscribe", subscription_id=sub["subscriptionId"],
                         credential=OPS_CRED)
    assert result["ok"] is True
    assert hub.store.get(sub["subscriptionId"]).revoked is True


async def test_legacy_unsubscribe_cross_credential_forbidden(hub):
    ext = _ext(hub, sender=FakeSender())
    sub = await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                      credential=OPS_CRED)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/unsubscribe", subscription_id=sub["subscriptionId"],
                    credential=TV_CRED)
    assert exc.value.code == FORBIDDEN_ERROR
    assert hub.store.get(sub["subscriptionId"]).revoked is False


async def test_legacy_unsubscribe_principal_record(hub, monkeypatch):
    import hermes_kanban_mcp.events.extension as ext_module

    ext = _ext(hub, sender=FakeSender())
    monkeypatch.setattr(ext_module, "authenticated_principal", lambda ctx: BEARER_PRINCIPAL)
    sub = await _call(ext, "events/subscribe", **_doc_params(url="https://receiver.test/hook2"))
    assert hub.store.get(sub["id"]).principal == BEARER_PRINCIPAL
    # A verified-principal record is not stopped by a bare credential.
    monkeypatch.setattr(ext_module, "authenticated_principal", lambda ctx: None)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/unsubscribe", credential=OPS_CRED,
                    subscription_id=sub["id"])
    assert exc.value.code == FORBIDDEN_ERROR
    assert hub.store.get(sub["id"]).revoked is False
    monkeypatch.setattr(ext_module, "authenticated_principal", lambda ctx: BEARER_PRINCIPAL)
    result = await _call(ext, "events/unsubscribe", subscription_id=sub["id"])
    assert result["ok"] is True


# --- redacted RPC-level diagnostic categories ---------------------------------------------

async def test_diagnostics_view_redacted(hub, monkeypatch):
    ext = _ext(hub, sender=FakeSender())
    await _call(ext, "events/subscribe", credential=OPS_CRED,
                **_doc_params(url="https://receiver.test/hook"))
    monkeypatch.setattr(
        __import__("hermes_kanban_mcp.events.extension", fromlist=["x"]),
        "authenticated_principal", lambda ctx: BEARER_PRINCIPAL)
    await _call(ext, "events/subscribe",
                **_doc_params(url="https://receiver.test/hook2"))
    payload = await _call(ext, "events/list", view="diagnostics")
    assert payload["resultType"] == "complete"
    kinds = {s["principalKind"] for s in payload["subscriptions"]}
    assert kinds == {"credential", "bearer"}
    dump = json.dumps(payload)
    assert "receiver.test" not in dump          # no callback URLs
    assert DOC_SECRET not in dump               # no signing secrets
    assert TOKEN not in dump                    # no auth values
    assert "whsec_" not in dump
    assert payload["counters"]["subscribers"] == 2
    assert payload["subscriptionsTotal"] == 2
    first = await _call(ext, "events/list", view="diagnostics", limit=1)
    second = await _call(ext, "events/list", view="diagnostics", limit=1, skip=1)
    assert first["subscriptionsTruncated"] and not second["subscriptionsTruncated"]
    assert first["subscriptions"][0]["subscriptionId"] != second["subscriptions"][0]["subscriptionId"]
    assert all("queue" in row and "retainedAudit" in row for row in payload["subscriptions"])
    # The legacy state view keeps its existing shape and redaction.
    state = await _call(ext, "events/list", view="state")
    assert "secret" not in state["subscriptions"][0]


async def test_diagnostics_categories_present(hub):
    ext = _ext(hub, sender=FakeSender())
    sub = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    hub.feed_rows("default", [{"id": 1, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": 1}])
    payload = await _call(ext, "events/list", view="diagnostics")
    entry = next(s for s in payload["subscriptions"]
                 if s["subscriptionId"] == sub["id"])
    assert entry["state"] in ("active", "refresh_due")
    assert entry["deliveryStatus"]["active"] is True
    assert entry["challengeVerified"] is True
    assert sorted(entry["eventTypes"]) == ["kanban.task.completed"]


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed")
async def test_wire_context_tools_use_actual_sdk_principal(live_fake, tmp_path):
    """Real SDK/HTTP auth; isolated fake task and scratch context database."""
    from hermes_kanban_mcp.events.contexts import CallbackContextStore

    url, _ = live_fake
    port = _free_port()
    state = tmp_path / "events"
    proc = _start([ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1",
                   "--port", str(port)], {"HERMES_URL": url, "HERMES_TOKEN": "tok",
                   "HERMES_KANBAN_EVENTS": "1", "HERMES_KANBAN_EVENTS_CONTEXTS": "1",
                   "HERMES_KANBAN_EVENTS_STATE_DIR": str(state),
                   "HERMES_KANBAN_MCP_ACCESS_TOKEN": TOKEN}, tmp_path)
    try:
        _wait_ready(proc, port)
        base = f"http://127.0.0.1:{port}/mcp"
        status, _, sid = _post(base, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-03-26",
                                                "capabilities": {},
                                                "clientInfo": {"name": "fixture", "version": "1"}}},
                              bearer=TOKEN)
        assert status == 200
        def rpc(i, name, arguments, bearer=TOKEN):
            return _post(base, {"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}}, sid, bearer=bearer)
        status, answer, _ = rpc(2, "kanban_callback_context_save",
                               {"task_id": "t_seed", "event_name": "kanban.task.completed",
                                "board": "default", "generation": 1, "after_cursor": 0,
                                "topic": "Fixture", "mode": "existing"})
        assert status == 200 and not answer["result"].get("isError"), answer
        content = answer["result"].get("structuredContent") or json.loads(answer["result"]["content"][0]["text"])
        ident = content["id"]
        store = CallbackContextStore(str(state / "callback-contexts.sqlite3"))
        assert store.get(BEARER_PRINCIPAL, ident)["topic"] == "Fixture"
        assert store.get("different-principal", ident) is None
        assert rpc(3, "kanban_callback_context_get", {"context_id": ident}, bearer=OTHER_TOKEN)[0] == 401
        status, answer, _ = rpc(4, "kanban_callback_context_get", {"context_id": ident})
        assert status == 200 and not answer["result"].get("isError"), answer
    finally:
        proc.terminate()
        proc.wait(timeout=10)
