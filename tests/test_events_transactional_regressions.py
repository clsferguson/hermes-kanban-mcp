"""Transaction + privacy regressions for the documented events/* contract.

Every defect ChatGPT reproduced on the isolated source is pinned here:
- subscribe commits only after the challenge verifies (rejected challenge leaves
  no active record; failed refresh preserves the existing good grant/secret;
  a concurrent unsubscribe during verification is never left unverified);
- owner+URL+scope is verified against the correct principal (A and B can both
  hold a record; B can stop its own; a third principal is forbidden);
- the resume cursor contract: replay of retained events, explicit truncation
  for out-of-window positions, explicit invalid-cursor error (no silent loss);
- re-challenge transient errors retry/defer instead of dropping;
- TTL/config numeric bounds (nan/-1/inf/0 rejected), very short grants;
- credential parse errors redact the token; non-ASCII compare_digest fails closed;
- envelope summaries are metadata-only by default with an opt-in allowlisted
  preview and explicit truncation markers;
- SDK bearer principals need no legacy credential fallback;
- expiration/refresh semantics survive a store restart;
- no callback secret or URL leaks through error paths.
"""

from __future__ import annotations

import base64
import json
import os

import httpx
import pytest
from mcp.shared.exceptions import MCPError

from hermes_kanban_mcp.events.config import EventsConfig
from hermes_kanban_mcp.events.envelope import make_envelope, redact_summary
from hermes_kanban_mcp.events.extension import (
    CALLBACK_ENDPOINT_ERROR,
    FORBIDDEN_ERROR,
    INVALID_PARAMS,
    KanbanEventsExtension,
)
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret
from hermes_kanban_mcp.events.webhook import WebhookSender

OPS_CRED = "tok123"
TV_CRED = "tok456"
DOC_SECRET = "whsec_" + base64.b64encode(b"01234567890123456789012345678901").decode()
DOC_SECRET_2 = "whsec_" + base64.b64encode(b"abcdefgh0123456789012345678901234").decode()
URL = "https://receiver.test/hook"


def _resolver(*ips):
    return lambda host, port: [(2, 1, 6, "", (ip, 0)) for ip in ips]


def _envelope(event_id="hbkmcp:default:1", cursor=1):
    return {"eventId": event_id, "name": "kanban.task.completed", "timestamp": "t",
            "data": {"board": "default", "cursor": cursor}, "cursor": f"default:{cursor}"}


@pytest.fixture
def hub(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t",
                    default_ttl=3600, refresh_window=300)


def _ext(hub, credentials=None, sender=None, **kw):
    return KanbanEventsExtension(hub, credentials=credentials or {"ops": OPS_CRED, "tv": TV_CRED},
                                 sender=sender, **kw)


async def _call(ext, method, **params):
    binding = {m.method: m for m in ext.methods()}
    handler = binding[method]
    return await handler.handler(None, handler.params_type(**params))


def _doc(name="kanban.task.completed", url=URL, secret=DOC_SECRET, **kw):
    return {"name": name, "delivery": {"mode": "webhook", "url": url, "secret": secret}, **kw}


class FakeSender:
    """Scripted verification outcome; ``on_verify`` hooks run inside the call."""

    def __init__(self, ok=True, reason="verified", on_verify=None):
        self.ok = ok
        self.reason = reason
        self.on_verify = on_verify
        self.seen: list[str] = []

    async def verify_endpoint(self, subscriber):
        self.seen.append(subscriber.id)
        if self.on_verify is not None:
            self.on_verify(subscriber)
        return self.ok, self.reason, 200 if self.ok else None


# --- transactional subscribe ----------------------------------------------------

@pytest.mark.anyio
async def test_rejected_challenge_leaves_no_active_record(hub):
    ext = _ext(hub, sender=FakeSender(ok=False, reason="challenge_failed"))
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc())
    assert exc.value.code == CALLBACK_ENDPOINT_ERROR
    assert hub.store.list(delivery="webhook") == []
    # Nothing persisted either: the store file was never written (the batch
    # rolled back before any save), or describes no subscribers.
    if os.path.exists(hub.store.path):
        assert json.loads(open(hub.store.path).read())["subscribers"] == []


@pytest.mark.anyio
async def test_failed_refresh_preserves_good_grant_and_secret(hub):
    ext = _ext(hub, sender=FakeSender())
    first = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc())
    record = hub.store.get(first["id"])
    good_secret, good_expiry, good_refresh = record.secret, record.expires_at, record.refresh_before
    # Replacement secret + failing challenge: the old grant/secret must survive.
    failing = _ext(hub, sender=FakeSender(ok=False, reason="connection_refused"))
    with pytest.raises(MCPError):
        await _call(failing, "events/subscribe", credential=OPS_CRED,
                    **_doc(secret=DOC_SECRET_2))
    record = hub.store.get(first["id"])
    assert record.secret == good_secret
    assert record.secret_prev is None
    assert record.expires_at == good_expiry
    assert record.refresh_before == good_refresh
    assert record.revoked is False


@pytest.mark.anyio
async def test_rejected_refresh_does_not_revive_revoked_record(hub):
    ext = _ext(hub, sender=FakeSender())
    first = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc())
    await _call(ext, "events/unsubscribe", credential=OPS_CRED, name="kanban.task.completed",
                arguments={}, delivery={"mode": "webhook", "url": URL})
    assert hub.store.get(first["id"]).revoked is True
    failing = _ext(hub, sender=FakeSender(ok=False, reason="challenge_failed"))
    with pytest.raises(MCPError):
        await _call(failing, "events/subscribe", credential=OPS_CRED, **_doc())
    assert hub.store.get(first["id"]).revoked is True  # revive rolled back


@pytest.mark.anyio
async def test_simultaneous_unsubscribe_during_verification_not_unverified(hub):
    """An unsubscribe landing inside the awaited challenge must leave the
    committed record revoked and receiving nothing (no unverified delivery)."""
    sender = FakeSender(on_verify=lambda sub: hub.store.revoke(sub.id))
    ext = _ext(hub, sender=sender)
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc())
    assert hub.store.get(result["id"]).revoked is True
    hub.feed_rows("default", [{"id": 1, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": 1}])
    assert hub.store.pending(result["id"]) == []  # revoked at route time


@pytest.mark.anyio
async def test_multi_principal_owner_scope_isolation(hub):
    """A and B both hold a record for the same URL+scope; B can stop its own;
    a principal with no record is forbidden, not silently accepted."""
    a = _ext(hub, sender=FakeSender())
    b = _ext(hub, sender=FakeSender())
    sub_a = await _call(a, "events/subscribe", credential=OPS_CRED, **_doc())
    sub_b = await _call(b, "events/subscribe", credential=TV_CRED, **_doc())
    assert sub_a["id"] != sub_b["id"]  # distinct deterministic identities
    # B stops B's own record even though A's was created first.
    assert await _call(b, "events/unsubscribe", credential=TV_CRED, name="kanban.task.completed",
                       arguments={}, delivery={"mode": "webhook", "url": URL}) == {}
    assert hub.store.get(sub_b["id"]).revoked is True
    assert hub.store.get(sub_a["id"]).revoked is False
    # A third principal with no record of its own: forbidden (not a silent {}).
    c = _ext(hub, sender=FakeSender(), credentials={"cw": "tok789"})
    with pytest.raises(MCPError) as exc:
        await _call(c, "events/unsubscribe", credential="tok789", name="kanban.task.completed",
                    arguments={}, delivery={"mode": "webhook", "url": URL})
    assert exc.value.code == FORBIDDEN_ERROR


@pytest.mark.anyio
async def test_error_paths_leak_no_secret_or_url(hub):
    cases = [
        ({"credential": OPS_CRED, **_doc(url="http://receiver.test/hook")}, "url_scheme"),
        ({"credential": OPS_CRED, **_doc()}, "challenge_failed"),
    ]
    for params, reason in cases:
        sender = FakeSender(ok=False, reason="challenge_failed")
        ext = _ext(hub, sender=sender)
        with pytest.raises(MCPError) as exc:
            await _call(ext, "events/subscribe", **params)
        assert exc.value.data["reason"] == reason
        text = json.dumps({"message": exc.value.message, "data": exc.value.data})
        assert DOC_SECRET not in text and URL not in text


# --- resume cursor contract ------------------------------------------------------

@pytest.mark.anyio
async def test_resume_cursor_replays_retained_window(hub):
    hub.feed_rows("default", [{"id": row, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": row} for row in (1, 2, 3)])
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, cursor="default:1",
                         **_doc())
    assert result["truncated"] is False
    assert result["cursor"] == "default:3"  # tail resume position
    replayed = {item["event_id"] for item in hub.store.pending(result["id"])}
    assert replayed == {"hbkmcp:default:2", "hbkmcp:default:3"}


@pytest.mark.anyio
async def test_resume_cursor_truncated_is_explicit_no_silent_loss(hub):
    hub.feed_rows("default", [{"id": 5, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": 5}])
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, cursor="default:1",
                         **_doc())
    assert result["truncated"] is True  # requested position older than retention
    # The retained window is still replayed (nothing retained is skipped).
    assert {item["event_id"] for item in hub.store.pending(result["id"])} == {"hbkmcp:default:5"}


@pytest.mark.anyio
async def test_resume_cursor_ahead_of_tail_truncated(hub):
    hub.feed_rows("default", [{"id": 1, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": 1}])
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, cursor="default:99",
                         **_doc())
    assert result["truncated"] is True
    assert hub.store.pending(result["id"]) == []


@pytest.mark.anyio
async def test_resume_cursor_invalid_is_explicit_error(hub):
    ext = _ext(hub, sender=FakeSender())
    for bad in ("nocolon", "default:abc", ":"):
        with pytest.raises(MCPError) as exc:
            await _call(ext, "events/subscribe", credential=OPS_CRED, cursor=bad, **_doc())
        assert exc.value.code == INVALID_PARAMS
        assert exc.value.data["reason"] == "cursor_invalid"
    assert hub.store.list(delivery="webhook") == []  # fail-fast: nothing persisted


# --- TTL grants ------------------------------------------------------------------

@pytest.mark.anyio
async def test_ttl_zero_negative_and_oversize_rejected(hub):
    ext = _ext(hub, sender=FakeSender())
    for bad in (0, -5, 30 * 24 * 3600 * 1000 + 1):
        with pytest.raises(MCPError) as exc:
            await _call(ext, "events/subscribe", credential=OPS_CRED, ttl_ms=bad, **_doc())
        assert exc.value.code == INVALID_PARAMS
        assert exc.value.data["reason"] == "ttl_out_of_range"
    assert hub.store.list(delivery="webhook") == []


@pytest.mark.anyio
async def test_very_short_ttl_expires_and_refresh_window_honest(hub):
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, ttl_ms=1, **_doc())
    record = hub.store.get(result["id"])
    assert record.expires_at is not None
    assert record.needs_refresh(now=record.expires_at + 1) is True
    assert record.expired(now=record.expires_at + 1) is True
    assert record.expired(now=record.expires_at - 0.0001) is False


# --- rechallenge: transient errors retry/defer, never silently drop ----------------

@pytest.mark.anyio
async def test_rechallenge_transient_error_retries(tmp_path):
    """A transient challenge failure (5xx) must retry, not drop the event."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    counts = {"verification": 0, "delivery": 0}

    def handler(request):
        body = json.loads(request.content)
        if body.get("type") == "verification":
            counts["verification"] += 1
            return httpx.Response(500)
        counts["delivery"] += 1
        return httpx.Response(200)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handler),
                           resolver=_resolver("52.94.236.24"))
    record = store.upsert(principal=None, delivery="webhook", callback_url=URL,
                          secret=generate_secret())
    outcome, status = await sender.deliver(record, _envelope())
    assert outcome == "retry"
    assert counts == {"verification": 1, "delivery": 0}  # no transmission while unverified
    await sender.aclose()


@pytest.mark.anyio
async def test_rechallenge_permanent_error_drops(tmp_path):
    """A permanent challenge failure (bad echo) still drops — fail closed."""
    store = SubscriberStore(str(tmp_path / "s.json"))

    def handler(request):
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": "wrong"})
        return httpx.Response(200)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handler),
                           resolver=_resolver("52.94.236.24"))
    record = store.upsert(principal=None, delivery="webhook", callback_url=URL,
                          secret=generate_secret())
    outcome, _status = await sender.deliver(record, _envelope())
    assert outcome == "drop"
    await sender.aclose()


def test_config_numeric_bounds():
    # TTL and drain interval: finite, strictly positive, bounded.
    for key in ("HERMES_KANBAN_EVENTS_TTL_SECONDS", "HERMES_KANBAN_EVENTS_DRAIN_INTERVAL"):
        for bad in ("nan", "-1", "inf", "0", "abc"):
            with pytest.raises(ValueError):
                EventsConfig.from_env({key: bad})
    # Refresh window: finite, non-negative, bounded (0 is a legal window).
    for bad in ("nan", "-1", "inf", "abc"):
        with pytest.raises(ValueError):
            EventsConfig.from_env({"HERMES_KANBAN_EVENTS_REFRESH_WINDOW": bad})
    config = EventsConfig.from_env({
        "HERMES_KANBAN_EVENTS_TTL_SECONDS": "60",
        "HERMES_KANBAN_EVENTS_REFRESH_WINDOW": "0",
        "HERMES_KANBAN_EVENTS_DRAIN_INTERVAL": "0.5",
    })
    assert (config.ttl_seconds, config.refresh_window, config.drain_interval) == (60.0, 0.0, 0.5)


# --- credential parsing + constant-time comparison -------------------------------

def test_credential_parse_error_redacts_token():
    # Empty name with a token: the old error echoed the whole pair (token leak).
    with pytest.raises(ValueError) as exc:
        EventsConfig.from_env({"HERMES_KANBAN_EVENTS_CREDENTIALS": ":s3cr3t-token"})
    assert "s3cr3t-token" not in str(exc.value)
    # Valid parse still matches in constant time.
    config = EventsConfig.from_env({"HERMES_KANBAN_EVENTS_CREDENTIALS": "ops:s3cr3t-token"})
    assert config.match_credential("s3cr3t-token") == "ops"


def test_non_ascii_credential_fails_closed():
    config = EventsConfig.from_env({"HERMES_KANBAN_EVENTS_CREDENTIALS": "ops:tok123"})
    assert config.match_credential("tökén") is None  # no TypeError
    hub = EventHub(SubscriberStore("/tmp/t9632-nonascii-store.json"),
                   boards=("default",), base_url="http://h", token="t")
    ext = _ext(hub, sender=FakeSender())
    principal, reason = ext._resolve_principal(None, "tökén")
    assert principal is None
    assert reason == "credential_unknown"
    if os.path.exists("/tmp/t9632-nonascii-store.json"):
        os.unlink("/tmp/t9632-nonascii-store.json")


def test_static_verifier_non_ascii_fails_closed():
    from hermes_kanban_mcp.auth import StaticTokenVerifier

    verifier = StaticTokenVerifier("a" * 32)
    import asyncio
    assert asyncio.run(verifier.verify_token("tökén" + "a" * 28)) is None
    assert asyncio.run(verifier.verify_token("a" * 32)) is not None


# --- envelope privacy -------------------------------------------------------------

def test_summary_metadata_only_by_default():
    payload = {"title": "Ship it", "status": "done", "author": "quinn", "len": 42,
               "body": "x" * 500, "Authorization": "***", "token": "***"}
    assert redact_summary(payload, "commented") == "commented"
    env = make_envelope("default", {"id": 1, "task_id": "t_1", "run_id": None,
                                    "kind": "commented", "payload": payload, "created_at": 1})
    summary = env["data"]["summary"]
    assert summary == "commented"
    blob = json.dumps(env)
    assert "***" not in blob and "x" * 100 not in blob


def test_summary_opt_in_preview_allowlisted_and_marked():
    payload = {"title": "Ship it", "status": "done", "body": "x" * 500,
               "Authorization": "***", "token": "***"}
    summary = redact_summary(payload, "commented", preview=True)
    assert "title=Ship it" in summary and "status=done" in summary
    assert "Authorization" not in summary and "token" not in summary and "body" not in summary
    assert len(summary) <= 200
    long_payload = {"title": "y" * 500}
    truncated = redact_summary(long_payload, "commented", preview=True)
    assert truncated.endswith("…")
    env = make_envelope("default", {"id": 1, "task_id": "t_1", "run_id": None,
                                    "kind": "commented", "payload": payload, "created_at": 1},
                        preview=True)
    assert env["data"]["summary"] == redact_summary(payload, "commented", preview=True)


def test_hub_preview_flag_wiring(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = EventHub(store, boards=("default",), base_url="http://h", token="t",
                   preview_payload=True)
    envelopes = hub.feed_rows("default", [{"id": 1, "task_id": "t_1", "run_id": None,
                                           "kind": "commented",
                                           "payload": {"title": "Ship it"}, "created_at": 1}])
    assert "title=Ship it" in envelopes[0]["data"]["summary"]


# --- SDK bearer principal (no legacy credential fallback required) ----------------

@pytest.mark.anyio
async def test_sdk_bearer_principal_needs_no_credential(hub):
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken

    token = AuthenticatedUser(AccessToken(token="bearer-t", client_id="bearer:kanban-mcp",
                                          scopes=[]))
    auth_context_var.set(token)
    try:
        ext = _ext(hub, sender=FakeSender())
        result = await _call(ext, "events/subscribe", **_doc())  # no credential param
        record = hub.store.get(result["id"])
        assert record.principal == '["bearer:kanban-mcp",null,null]'
        assert record.principal.startswith("credential:") is False
        # The same principal stops its own subscription.
        assert await _call(ext, "events/unsubscribe", name="kanban.task.completed",
                           arguments={}, delivery={"mode": "webhook", "url": URL}) == {}
        assert record.revoked is True
    finally:
        auth_context_var.set(None)


# --- expiration/refresh across a restart ------------------------------------------

def test_expiry_and_verification_persist_across_restart(tmp_path):
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    record = store.upsert(principal="credential:ops", delivery="webhook", callback_url=URL,
                          secret=generate_secret(), ttl_seconds=0.05, refresh_window=300)
    store.set_verification("credential:ops|" + URL, record.expires_at + 60)
    store.save()
    reloaded = SubscriberStore(path)
    twin = reloaded.get(record.id)
    assert twin is not None
    assert twin.expires_at == record.expires_at
    assert twin.refresh_before == record.refresh_before
    assert reloaded.get_verification("credential:ops|" + URL, now=record.expires_at - 0.001)
    assert reloaded.expire_sweep(now=record.expires_at + 1) == [record.id]
    assert reloaded.get(record.id).revoked is True