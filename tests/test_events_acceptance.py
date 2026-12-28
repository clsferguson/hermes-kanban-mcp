"""Full §9 acceptance suite remainder: wiring, recovery, storms, parity, bridges."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from hermes_kanban_mcp.events.bridge import RecordingBridge
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret
from hermes_kanban_mcp.events.webhook import WebhookSender, verify_signature

import hermes_kanban_mcp.server as srv


def _row(row_id, kind="completed", task_id="t_0001", payload=None):
    return {"id": row_id, "task_id": task_id, "run_id": None, "kind": kind,
            "payload": payload, "created_at": 1_700_000_000 + row_id}


def _hub(store, **kw):
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t", **kw)


# --- §9.1 main() wiring: disabled default vs enabled -------------------------------

def test_main_disabled_by_default(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_URL", "http://hermes.test:9119")
    monkeypatch.setenv("HERMES_TOKEN", "secret")
    monkeypatch.delenv("HERMES_KANBAN_EVENTS", raising=False)
    monkeypatch.setattr(srv.MCPServer, "run", lambda self, *a, **k: None)
    srv.main([])
    err = capsys.readouterr().err
    assert f"{len(srv.TOOL_CATEGORIES)} tools enabled" in err
    assert "events: on" not in err


def test_main_enabled(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HERMES_URL", "http://hermes.test:9119")
    monkeypatch.setenv("HERMES_TOKEN", "secret")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS", "1")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_BOARDS", "default")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(srv.MCPServer, "run", lambda self, *a, **k: None)
    srv.main([])
    err = capsys.readouterr().err
    assert f"{len(srv.TOOL_CATEGORIES) + 2} tools enabled" in err
    assert "events: on for boards default" in err


# --- §9.7 fresh single-use challenge -------------------------------------------------

@pytest.mark.anyio
async def test_fresh_challenge_each_verification(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    challenges: list[str] = []

    def handler(request):
        import json as _json

        body = _json.loads(request.content)
        challenges.append(body["challenge"])
        return _resp(200, {"challenge": body["challenge"]})

    from tests.test_events_webhook import _resolver

    sender = WebhookSender(store=store, inner_transport=_mock(handler),
                           resolver=_resolver("52.94.236.24"))
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    ok1, _, _ = await sender.verify_endpoint(sub)
    key = f"cred|{sub.callback_url}"
    store._verification_cache[key] = 0.0  # expire the cached verification
    ok2, _, _ = await sender.verify_endpoint(sub)
    assert ok1 and ok2
    assert len(challenges) == 2 and challenges[0] != challenges[1]
    await sender.aclose()


def _mock(handler):
    import httpx

    return httpx.MockTransport(handler)


def _resp(code, json_body=None, text=None, headers=None):
    import httpx

    if json_body is not None:
        return httpx.Response(code, json=json_body, headers=headers)
    return httpx.Response(code, text=text or "", headers=headers)


# --- §9.10 tail resumes from the persisted cursor ------------------------------------

def test_tail_resumes_from_persisted_cursor(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    from hermes_kanban_mcp.events.envelope import make_envelope

    store.record_board_event("default", make_envelope("default", _row(5)))
    hub = _hub(store)
    tail = hub._tail_for("default")
    assert tail.since == 5


# --- §9.11 crash recovery: at-least-once, no duplicates beyond dedup ------------------

class FakeSender:
    def __init__(self):
        self.calls: list[str] = []

    async def deliver(self, subscriber, envelope):
        self.calls.append(envelope["eventId"])
        return "delivered", 200

    def retry_delay(self, attempts):
        return 0.0


@pytest.mark.anyio
async def test_crash_recovery_drains_idempotently(tmp_path):
    path = str(tmp_path / "s.json")
    store1 = SubscriberStore(path)
    hub1 = _hub(store1)
    sub = store1.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                        secret=generate_secret())
    hub1.feed_rows("default", [_row(1)])
    # "crash": drop hub1, rebuild from the persisted store.
    store2 = SubscriberStore(path)
    hub2 = _hub(store2)
    sender = FakeSender()
    hub2.sender = sender
    # The same row is re-fed (at-least-once) plus a new one.
    hub2.feed_rows("default", [_row(1), _row(2)])
    await hub2.drain()
    assert sender.calls == ["hbkmcp:default:1", "hbkmcp:default:2"]
    assert hub2.store.get(sub.id).last_cursor == 2


# --- §9.13 storms: heartbeats never deliver; commented opt-in loop documented ----------

def test_heartbeat_storm_yields_no_deliveries(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    rows = [_row(i, kind="heartbeat") for i in range(1, 51)] + [_row(51)]
    envs = hub.feed_rows("default", rows)
    assert len(envs) == 1
    assert [i["event_id"] for i in hub.store.pending(sub.id)] == ["hbkmcp:default:51"]


def test_commented_loop_is_off_by_default_opt_in_on(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    wake_sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                            secret=generate_secret())
    loop_sub = store.upsert(principal=None, delivery="webhook", callback_url="https://b.test/h",
                            secret=generate_secret(),
                            scope=SubscriptionScope(categories=("info",)))
    hub.feed_rows("default", [_row(1, kind="commented", payload={"author": "x", "len": 4})])
    assert hub.store.pending(wake_sub.id) == []           # commented off by default
    assert [i["event_id"] for i in hub.store.pending(loop_sub.id)] == ["hbkmcp:default:1"]


# --- §9.14 lifecycle semantics: run_failed keeps the retry-vs-terminal distinction ------

def test_run_failed_preserves_kind(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    env = hub.feed_rows("default", [_row(1, kind="failed", payload={"reason": "boom"})])[0]
    assert env["name"] == "kanban.task.run_failed"
    assert env["data"]["kind"] == "failed"
    # Metadata-only default: the summary carries the kind; payload detail
    # stays behind kanban_show (or the opt-in preview, asserted below).
    assert env["data"]["summary"] == "failed"
    preview_hub = _hub(store, preview_payload=True)
    env2 = preview_hub.feed_rows("default", [_row(2, kind="failed", payload={"reason": "boom"})])[0]
    assert "reason=boom" in env2["data"]["summary"]


# --- §9.15 credential rotation honored at delivery time ---------------------------------

@pytest.mark.anyio
async def test_rotation_honored_at_delivery(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    seen: list[tuple[str, bool]] = []

    def handler(request):
        import json as _json

        body = _json.loads(request.content)
        if body.get("type") == "verification":
            return _resp(200, {"challenge": body["challenge"]})
        current = store.list(delivery="webhook")[0]
        # Rotation window: deliveries may carry dual (space-separated) signatures;
        # the current secret must verify for at least one of them.
        sigs = request.headers["webhook-signature"].split(" ")
        seen.append((request.headers["webhook-id"],
                     any(verify_signature(current.secret, request.headers["webhook-id"],
                                          request.headers["webhook-timestamp"], request.content,
                                          s) for s in sigs)))
        return _resp(200)

    from tests.test_events_webhook import _resolver

    sender = WebhookSender(store=store, inner_transport=_mock(handler),
                           resolver=_resolver("52.94.236.24"))
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    hub = _hub(store)
    hub.sender = sender
    hub.feed_rows("default", [_row(1)])
    store.rotate_secret(sub.id)  # rotation between enqueue and delivery
    await hub.drain()
    assert seen == [("hbkmcp:default:1", True)]
    await sender.aclose()


# --- §9.16 poll fallback parity: identical envelopes ------------------------------------

def test_webhook_and_poll_share_envelopes(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    hub.store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                     secret=generate_secret())
    envs = hub.feed_rows("default", [_row(1)])
    polled = hub.store.poll("default", None, SubscriptionScope())
    assert polled["events"][0] == envs[0]


# --- bridge contract: one fake/portable bridge ------------------------------------------

class BoomBridge:
    name = "boom"

    async def push(self, envelope):
        raise RuntimeError("bridge down")


@pytest.mark.anyio
async def test_bridge_contract_failures_are_isolated(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    good = RecordingBridge("good")
    bad = RecordingBridge("bad", accept=False)
    hub = _hub(store, bridges=[good, bad, BoomBridge()])
    envs = hub.feed_rows("default", [_row(1)])
    await hub._flush_bridges()  # the independent adapter lane's flush pass
    assert good.received == envs
    outcomes = {(a["detail"], a["outcome"]) for a in store._audit if a["event_id"] == "hbkmcp:default:1"}
    assert ("good", "bridge_pushed") in outcomes
    assert ("bad", "bridge_rejected") in outcomes
    assert ("boom", "bridge_rejected") in outcomes

# --- documented ChatGPT lifecycle: subscribe -> challenge -> deliver -> unsubscribe ---

@pytest.mark.anyio
async def test_documented_lifecycle_end_to_end(tmp_path):
    """Positive path through the documented wire contract with a controlled
    mock callback transport: pre-acceptance challenge, filtered signed
    delivery, idempotent unsubscribe that stops delivery."""
    from hermes_kanban_mcp.events.extension import KanbanEventsExtension
    from tests.test_events_webhook import _resolver

    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    requests: list = []

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200, json={"ok": True})

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handler),
                           resolver=_resolver("52.94.236.24"))
    hub.sender = sender
    ext = KanbanEventsExtension(hub, credentials={"ops": "tok123"}, sender=sender)
    bindings = {m.method: m for m in ext.methods()}
    secret = "whsec_" + base64.b64encode(b"01234567890123456789012345678901").decode()
    result = await bindings["events/subscribe"].handler(None, bindings["events/subscribe"].params_type(
        name="kanban.task.completed", arguments={"task_id": "t_0001"},
        delivery={"mode": "webhook", "url": "https://a.test/hook", "secret": secret},
        credential="tok123"))
    # Challenge verified before acceptance: unique msg_verification id + correlation header.
    verify = requests[0]
    assert verify.headers["webhook-id"].startswith("msg_verification_")
    assert verify.headers["X-MCP-Subscription-Id"] == result["id"]
    # Only the matching event is delivered; the non-matching one is filtered server-side.
    hub.feed_rows("default", [_row(1, "completed", task_id="t_0001"),
                              _row(2, "completed", task_id="t_other")])
    await hub.drain()
    deliveries = requests[1:]
    assert len(deliveries) == 1
    body = json.loads(deliveries[0].content)
    assert body["name"] == "kanban.task.completed"
    assert body["data"]["task_id"] == "t_0001"
    assert verify_signature(secret, deliveries[0].headers["webhook-id"],
                            deliveries[0].headers["webhook-timestamp"],
                            deliveries[0].content, deliveries[0].headers["webhook-signature"])
    # Documented unsubscribe: empty result; delivery stops immediately.
    stopped = await bindings["events/unsubscribe"].handler(None, bindings["events/unsubscribe"].params_type(
        name="kanban.task.completed", arguments={"task_id": "t_0001"},
        delivery={"mode": "webhook", "url": "https://a.test/hook"}, credential="tok123"))
    assert stopped == {}
    hub.feed_rows("default", [_row(3, "completed", task_id="t_0001")])
    await hub.drain()
    assert len(requests) == 2  # nothing further delivered
    await sender.aclose()
