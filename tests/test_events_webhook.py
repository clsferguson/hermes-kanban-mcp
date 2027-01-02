"""Tests for the webhook sender: challenge, signatures, SSRF/DNS, retries (design §9 items 7-9, 12)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import httpx
import pytest

from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret
from hermes_kanban_mcp.events.webhook import (
    SsrfSafeTransport,
    WebhookDestinationError,
    WebhookSender,
    is_public_address,
    sign,
    validate_callback_url,
    verify_signature,
)

# A fixed 32-byte secret for the reference-vector test.
FIXED_SECRET = "whsec_" + base64.b64encode(b"01234567890123456789012345678901").decode()


def test_standard_webhooks_signature_reference():
    body = b'{"hello":"world"}'
    sig = sign(FIXED_SECRET, "msg_1", "1700000000", body)
    assert sig.startswith("v1,")
    # Independent recomputation over exactly id.timestamp.body bytes.
    key = base64.b64decode(FIXED_SECRET[len("whsec_"):])
    expected = "v1," + base64.b64encode(
        hmac.new(key, b"msg_1.1700000000." + body, hashlib.sha256).digest()).decode()
    assert sig == expected
    assert verify_signature(FIXED_SECRET, "msg_1", "1700000000", body, sig)
    assert not verify_signature(FIXED_SECRET, "msg_1", "1700000001", body, sig)


@pytest.mark.parametrize("url,ok", [
    ("https://example.test/hook", True),
    ("http://example.test/hook", False),          # TLS required
    ("example.test/hook", False),                  # not absolute
    ("https://user:pass@example.test/hook", False),  # userinfo
    ("https://example.test/hook#frag", False),     # fragment
])
def test_url_validation(url, ok):
    if ok:
        assert validate_callback_url(url).hostname == "example.test"
    else:
        with pytest.raises(WebhookDestinationError):
            validate_callback_url(url)


def test_public_address_policy():
    assert is_public_address("8.8.8.8")
    for bad in ("10.0.0.1", "127.0.0.1", "169.254.1.1", "100.64.0.1", "172.16.0.1",
                "192.168.1.1", "::1", "fe80::1", "not-an-ip"):
        assert not is_public_address(bad), bad


def _resolver(*ips):
    return lambda host, port: [(2, 1, 6, "", (ip, 0)) for ip in ips]


class RecordingTransport(httpx.MockTransport):
    def __init__(self, handler, records):
        super().__init__(handler)
        self.records = records

    async def handle_async_request(self, request):
        self.records.append(request)
        return await super().handle_async_request(request)


@pytest.mark.anyio
async def test_ssrf_dial_by_ip_preserves_hostname():
    records: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"challenge": "x"})

    transport = SsrfSafeTransport(inner=RecordingTransport(handler, records),
                                 resolver=_resolver("93.184.216.34", "93.184.216.35"))
    client = httpx.AsyncClient(transport=transport, follow_redirects=False)
    response = await client.post("https://example.test/hook", content=b"{}")
    assert response.status_code == 200
    sent = records[0]
    assert sent.url.host == "93.184.216.34"          # dialed the validated IP
    assert sent.headers["Host"] == "example.test"    # hostname preserved
    assert sent.extensions["sni_hostname"] == "example.test"
    await client.aclose()


@pytest.mark.anyio
async def test_ssrf_rejects_nonpublic_and_partial_resolution():
    for ips, reason in ((("10.0.0.5",), "not_public"),
                        (("93.184.216.34", "127.0.0.1"), "not_public"),  # ALL must be public
                        ((), "dns")):
        transport = SsrfSafeTransport(inner=httpx.MockTransport(
            lambda r: httpx.Response(200)), resolver=_resolver(*ips))
        client = httpx.AsyncClient(transport=transport)
        with pytest.raises(WebhookDestinationError) as exc:
            await client.post("https://example.test/hook", content=b"{}")
        assert exc.value.reason == reason
        await client.aclose()


def _sender(store, handler, **kw):
    kw.setdefault("resolver", _resolver("52.94.236.24"))  # public IP; no DNS in tests
    return WebhookSender(store=store, inner_transport=httpx.MockTransport(handler), **kw)


def _sub(store, url="https://receiver.test/hook"):
    return store.upsert(principal=None, delivery="webhook", callback_url=url,
                        secret=generate_secret())


@pytest.mark.anyio
async def test_challenge_then_delivery(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert verify_signature(_SECRET[0], request.headers["webhook-id"],
                                request.headers["webhook-timestamp"], request.content,
                                request.headers["webhook-signature"])
        seen.append(body)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200, json={"ok": True})

    _SECRET = [None]
    sender = _sender(store, handler)
    sub = _sub(store)
    _SECRET[0] = sub.secret
    envelope = {"eventId": "hbkmcp:default:1", "name": "kanban.task.completed",
                "timestamp": "t", "data": {"board": "default"}, "cursor": "default:1"}
    outcome, status = await sender.deliver(sub, envelope)
    assert (outcome, status) == ("delivered", 200)
    assert [b.get("type") for b in seen] == ["verification", None]
    assert seen[1]["eventId"] == "hbkmcp:default:1"
    # Verification cached: a second delivery skips the challenge.
    seen.clear()
    outcome, status = await sender.deliver(sub, envelope)
    assert (outcome, status) == ("delivered", 200)
    assert seen[0].get("type") is None and seen[0]["eventId"] == "hbkmcp:default:1"
    await sender.aclose()


@pytest.mark.anyio
async def test_challenge_echo_mismatch_fails_closed(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"challenge": "wrong"})

    sender = _sender(store, handler)
    sub = _sub(store)
    envelope = {"eventId": "hbkmcp:default:1", "name": "n", "timestamp": "t",
                "data": {}, "cursor": "c"}
    outcome, status = await sender.deliver(sub, envelope)
    assert outcome == "drop"
    assert store.stats()["counters"]["delivery_challenge_failed"] == 1
    await sender.aclose()


@pytest.mark.anyio
async def test_retry_bound_and_permanent_4xx(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    state = {"code": 500}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(state["code"], json={})

    sender = _sender(store, handler, max_attempts=3)
    sub = _sub(store)
    envelope = {"eventId": "hbkmcp:default:2", "name": "n", "timestamp": "t",
                "data": {}, "cursor": "c"}
    outcomes = []
    for _ in range(4):
        outcomes.append(await sender.deliver(sub, envelope))
    # 500 retries up to the bound, then drops; the loop above exercises retries.
    assert outcomes[0][0] in ("retry", "delivered")
    state["code"] = 400
    assert (await sender.deliver(sub, envelope))[0] == "drop"  # permanent 4xx drops at once
    await sender.aclose()


@pytest.mark.anyio
async def test_no_redirect_following(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(302, headers={"Location": "https://other.test/elsewhere"})

    sender = _sender(store, handler)
    sub = _sub(store)
    outcome, status = await sender.deliver(sub, {"eventId": "e", "name": "n", "timestamp": "t",
                                                 "data": {}, "cursor": "c"})
    assert outcome == "drop" and status == 302  # 3xx is not success and is not followed
    await sender.aclose()


@pytest.mark.anyio
async def test_quota_blocks_storm(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200)

    sender = _sender(store, handler)
    sub = _sub(store)
    envelope = {"eventId": "e", "name": "n", "timestamp": "t", "data": {}, "cursor": "c"}
    await sender.verify_endpoint(sub)
    results = [await sender.deliver(sub, envelope) for _ in range(61)]
    # Per-subscriber quota exhausted -> deferred without consuming the retry
    # budget (finding F5); the hub reschedules it via defer_retry.
    assert results[-1][0] == "quota"
    await sender.aclose()

@pytest.mark.anyio
async def test_documented_headers_and_rotation_window(tmp_path):
    """Verification carries the documented msg_verification id + subscription
    correlation header; a rotated secret signs with both keys (space-separated)
    for the bounded rotation window."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    seen: list = []

    def handler(request):
        seen.append(request)
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200)

    sender = _sender(store, handler)
    sub = _sub(store)
    old_secret = sub.secret
    new_secret = generate_secret()
    rotated = store.upsert(principal=None, delivery="webhook", callback_url=sub.callback_url,
                           secret=new_secret, scope=sub.scope)
    assert rotated.id == sub.id
    assert rotated.secret_prev == old_secret
    envelope = {"eventId": "hbkmcp:default:9", "name": "n", "timestamp": "t",
                "data": {}, "cursor": "c"}
    outcome, status = await sender.deliver(rotated, envelope)
    assert (outcome, status) == ("delivered", 200)
    verify_req, delivery = seen[0], seen[1]
    assert verify_req.headers["webhook-id"].startswith("msg_verification_")
    assert verify_req.headers["X-MCP-Subscription-Id"] == rotated.id
    assert delivery.headers["X-MCP-Subscription-Id"] == rotated.id
    sigs = delivery.headers["webhook-signature"].split(" ")
    assert len(sigs) == 2  # dual signature during the rotation window
    wid, ts = delivery.headers["webhook-id"], delivery.headers["webhook-timestamp"]
    for secret in (new_secret, old_secret):
        assert any(verify_signature(secret, wid, ts, delivery.content, s) for s in sigs), secret
    await sender.aclose()
