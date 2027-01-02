"""Webhook delivery plugin: challenge, Standard Webhooks HMAC, SSRF-safe transport (design §6.2).

Outbound hardening per the ChatGPT MCP-events contract and SEP-3415:
- HTTPS-only absolute callback URLs, no userinfo/fragment.
- DNS resolved at dial time; **all** resolved addresses must be public
  (private/loopback/link-local/CGNAT/reserved rejected); the validated IP is
  dialed while the hostname is preserved for TLS (SNI + cert check), so a
  rebinding answer cannot redirect the connection to an internal host.
- No redirects, no ambient proxy env.
- Fresh single-use verification challenge before delivery; success cached per
  (principal, URL) for a bounded period.
- Standard Webhooks HMAC-SHA256: ``webhook-id`` == envelope ``eventId``,
  signature over exactly the serialized bytes sent.
- 10 s timeout, bounded exponential backoff + jitter, per-subscriber and
  global quotas, drop-and-audit past the bound.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import time
import urllib.parse
from typing import Any, Awaitable, Callable, Optional

import httpx

from hermes_kanban_mcp.events.store import Subscriber, decode_secret, validate_secret

#: Per-subscriber and global delivery quotas (design §6.2).
PER_SUBSCRIBER_QUOTA = 60
GLOBAL_QUOTA = 300
QUOTA_WINDOW_SECONDS = 60.0
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_TIMEOUT = 10.0
VERIFICATION_CACHE_SECONDS = 3600.0
#: Challenge-failure categories that are transient (endpoint temporarily
#: unavailable): a failed re-challenge defers via the finite retry budget
#: instead of silently dropping the event. Everything else (4xx, bad echo)
#: is permanent for this endpoint and drops.
TRANSIENT_VERIFY_REASONS = frozenset({"connection_refused", "timeout", "http_5xx"})


class DeliveryCancelled(Exception):
    """The grant ceased to authorize this pending send."""


class WebhookDestinationError(Exception):
    """A callback URL that fails validation or SSRF policy, with a category."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason  # url_scheme | url_shape | dns | not_public | connect
        super().__init__(f"{reason}: {detail}" if detail else reason)


def validate_callback_url(url: str) -> urllib.parse.SplitResult:
    """HTTPS-only, absolute, no userinfo, no fragment, no query tricks."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise WebhookDestinationError("url_shape", str(exc)) from exc
    if parsed.scheme != "https":
        raise WebhookDestinationError("url_scheme", f"scheme {parsed.scheme!r}, need https")
    if not parsed.hostname:
        raise WebhookDestinationError("url_shape", "missing host")
    if parsed.username or parsed.password:
        raise WebhookDestinationError("url_shape", "userinfo not allowed")
    if parsed.fragment:
        raise WebhookDestinationError("url_shape", "fragment not allowed")
    return parsed


def is_public_address(address: str) -> bool:
    """True only for globally routable, non-private/non-reserved addresses."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return bool(ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local
                                      or ip.is_reserved or ip.is_multicast))


class SsrfSafeTransport(httpx.AsyncBaseTransport):
    """Resolves, validates and pins the destination IP (see module docstring)."""

    def __init__(self, inner: Optional[httpx.AsyncBaseTransport] = None,
                 resolver: Optional[Callable[..., Any]] = None):
        self._inner = inner if inner is not None else httpx.AsyncHTTPTransport(
            trust_env=False, retries=0, http2=False, limits=httpx.Limits(max_keepalive_connections=0))
        self._resolver = resolver or socket.getaddrinfo

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        port = request.url.port
        try:
            infos = await asyncio.to_thread(self._resolver, host, port)
        except OSError as exc:
            raise WebhookDestinationError("dns", f"{host}: {exc}") from exc
        addresses = sorted({info[4][0] for info in infos})
        if not addresses:
            raise WebhookDestinationError("dns", f"no addresses for {host}")
        for address in addresses:
            if not is_public_address(address):
                raise WebhookDestinationError("not_public", f"{host} -> {address}")
        pinned = addresses[0]
        host_header = host if port in (None, 443) else f"{host}:{port}"
        headers = {str(k).lower(): v for k, v in request.headers.items()}
        headers["host"] = host_header
        rewrited = request.url.copy_with(host=pinned)
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = host  # TLS verification keeps the hostname
        pinned_request = httpx.Request(
            method=request.method, url=rewrited, headers=headers,
            stream=request.stream, extensions=extensions)
        send_guard = extensions.pop("delivery_guard", None)
        if send_guard is not None and not send_guard():
            raise DeliveryCancelled()
        pinned_request.extensions.pop("delivery_guard", None)
        return await self._inner.handle_async_request(pinned_request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def sign(secret: str, webhook_id: str, timestamp: str, body: bytes) -> str:
    """Standard Webhooks signature: HMAC-SHA256 over ``id.timestamp.body``.

    Signs exactly the serialized bytes that are sent (design §6.2).
    """
    key = decode_secret(secret)
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def sign_for(subscriber: Subscriber, webhook_id: str, timestamp: str, body: bytes,
             now: Optional[float] = None) -> str:
    """Signature(s) for one request: dual space-separated Standard Webhooks
    signatures while a rotated-out secret is inside its rotation window."""
    keys = subscriber.active_secrets(now)
    if not keys:
        raise ValueError("subscription has no signing secret")
    return " ".join(sign(key, webhook_id, timestamp, body) for key in keys)


def verify_signature(secret: str, webhook_id: str, timestamp: str, body: bytes, signature: str) -> bool:
    expected = sign(secret, webhook_id, timestamp, body)
    return hmac.compare_digest(expected, signature)


class WebhookSender:
    """Delivers envelopes to verified HTTPS webhook endpoints."""

    def __init__(self, *, store: Any = None, inner_transport: Optional[httpx.AsyncBaseTransport] = None,
                 resolver: Optional[Callable[..., Any]] = None, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                 timeout: float = DEFAULT_TIMEOUT,
                 verification_ttl: float = VERIFICATION_CACHE_SECONDS,
                 clock: Callable[[], float] = time.time):
        self.store = store
        self.max_attempts = max_attempts
        self.timeout = timeout
        self.verification_ttl = verification_ttl
        self._clock = clock
        self._quota: dict[str, list[float]] = {}
        self._global_quota: list[float] = []
        self._client = httpx.AsyncClient(
            transport=SsrfSafeTransport(inner=inner_transport, resolver=resolver),
            follow_redirects=False, timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- quotas ---------------------------------------------------------------

    def _quota_ok(self, subscriber_id: str) -> bool:
        now = self._clock()
        self._quota = {sid: fresh for sid, times in self._quota.items()
                       if (fresh := [t for t in times if now - t < QUOTA_WINDOW_SECONDS])}
        recent = self._quota.get(subscriber_id, [])
        globe = [t for t in self._global_quota if now - t < QUOTA_WINDOW_SECONDS]
        if len(recent) >= PER_SUBSCRIBER_QUOTA or len(globe) >= GLOBAL_QUOTA:
            self._quota[subscriber_id] = recent
            self._global_quota = globe
            return False
        recent.append(now)
        globe.append(now)
        self._quota[subscriber_id] = recent
        self._global_quota = globe
        return True

    def retry_delay(self, attempts: int) -> float:
        """Exponential backoff with jitter (design §6.2): 2^attempts seconds,
        capped, +/-25% jitter."""
        delay = min(60.0, float(2 ** max(0, attempts - 1)))
        return delay * (0.75 + 0.5 * os.urandom(1)[0] / 255.0)

    # --- challenge verification -------------------------------------------------

    async def verify_endpoint(self, subscriber: Subscriber) -> tuple[bool, str, Optional[int]]:
        """Send a fresh single-use challenge; require 2xx + constant-time echo.
        Results cache per (principal, URL) for a bounded period. Returns
        ``(ok, reason, status)`` where ``reason`` is a categorized
        ``WebhookErrorCategory`` value (or ``cached``/``verified``)."""
        cache_key = subscriber.verification_key()
        if self.store is not None:
            cached_until = self.store.verification_valid_until(cache_key, self._clock())
            if cached_until is not None:
                # A new scope shares the existing owner/endpoint proof; retain
                # its actual expiry, never issue a fresh verification lifetime.
                subscriber.verified = True
                subscriber.verified_until = cached_until
                return True, "cached", None
        challenge = secrets.token_hex(16)
        payload = {"type": "verification", "challenge": challenge}
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        # Documented verification webhook-id shape: unique, e.g. msg_verification_123.
        outcome, status, echoed, category = await self._post(
            subscriber, body, f"msg_verification_{secrets.token_hex(8)}")
        if outcome != "delivered" or status is None:
            return False, category or "connection_refused", status
        if not (200 <= status < 300):
            return False, f"http_{status // 100}xx" if status >= 400 else "challenge_failed", status
        if not echoed:
            return False, "challenge_failed", status
        if not hmac.compare_digest(str(echoed), challenge):
            return False, "challenge_failed", status
        if self.store is not None:
            until = self._clock() + self.verification_ttl
            self.store.set_verification(cache_key, until)
            subscriber.verified = True
            subscriber.verified_until = until
        return True, "verified", status

    # --- delivery ----------------------------------------------------------------

    async def deliver(self, subscriber: Subscriber, envelope: dict[str, Any],
                      *, send_guard: Optional[Callable[[], bool]] = None) -> tuple[str, Optional[int]]:
        """One delivery attempt outcome: delivered | retry | quota | drop.

        ``retry`` consumes the hub's finite retry budget; ``quota`` defers
        without consuming it (finding F5). Verification follows the bounded
        cache contract only (finding F4): a successful challenge is trusted
        while its bounded window is open and never by a persistent flag alone.
        """
        if not subscriber.callback_url or not validate_secret(subscriber.secret or ""):
            return "drop", None
        if not self._quota_ok(subscriber.id):
            return "quota", None
        if subscriber.delivery == "webhook":
            cache_key = subscriber.verification_key()
            now = self._clock()
            verified = bool(self.store is not None
                            and self.store.get_verification(cache_key, now))
            if not verified and subscriber.verified and subscriber.verified_until is not None:
                verified = now < subscriber.verified_until  # bounded persistent cache
            if not verified:
                # Expired or absent proof: re-challenge before transmitting.
                ok, reason, status = await self.verify_endpoint(subscriber)
                if not ok:
                    if self.store is not None:
                        self.store.bump("delivery_challenge_failed")
                    # Transient endpoint failure: defer via the finite retry
                    # budget (retry), never silently drop. Permanent failures
                    # (4xx, bad echo) drop — fail closed.
                    if reason in TRANSIENT_VERIFY_REASONS:
                        return "retry", status
                    return "drop", status
        # Sign exactly the serialized bytes sent: the envelope itself.
        body = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        outcome, status, _echoed, _category = await self._post(subscriber, body, str(envelope["eventId"]), send_guard=send_guard)
        if outcome == "cancelled":
            return "cancelled", None
        if outcome == "delivered" and status is not None and 200 <= status < 300:
            return "delivered", status
        if outcome == "delivered" and status is not None and status >= 500:
            return "retry", status
        if outcome == "delivered" and status == 429:
            return "retry", status
        if outcome == "delivered":
            return "drop", status  # 4xx other than 429: permanent for this event
        return "retry", None      # transport/destination error: retryable

    async def _post(self, subscriber: Subscriber, body: bytes,
                    webhook_id: str, *, send_guard: Optional[Callable[[], bool]] = None
                    ) -> tuple[str, Optional[int], Any, Optional[str]]:
        """POST signed bytes. Returns (outcome, status, echoed_challenge, category)."""
        timestamp = str(int(self._clock()))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "hermes-kanban-mcp-events/1",
            "webhook-id": webhook_id,
            "webhook-timestamp": timestamp,
            "webhook-signature": sign_for(subscriber, webhook_id, timestamp, body),
            # Documented correlation header on verification and deliveries.
            "X-MCP-Subscription-Id": subscriber.id,
        }
        try:
            validate_callback_url(subscriber.callback_url or "")
            if send_guard is not None and not send_guard():
                return "cancelled", None, None, None
            async with asyncio.timeout(self.timeout):
                async with self._client.stream(
                    "POST", subscriber.callback_url or "", content=body, headers=headers,
                    extensions={"delivery_guard": send_guard},
                ) as response:
                    status = response.status_code
                    # Only challenge responses require an echo; ordinary event
                    # responses are not buffered. Bound the full response body.
                    echoed: Any = None
                    if webhook_id.startswith("msg_verification_"):
                        chunks = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(chunks) + len(chunk) > 16384:
                                return "delivered", status, None, "challenge_failed"
                            chunks.extend(chunk)
                        try:
                            parsed = json.loads(chunks)
                            if isinstance(parsed, dict):
                                echoed = parsed.get("challenge")
                        except (ValueError, UnicodeError):
                            echoed = chunks.decode("utf-8", errors="replace") or None
                    return "delivered", status, echoed, None
        except DeliveryCancelled:
            return "cancelled", None, None, None
        except WebhookDestinationError:
            return "error", None, None, None
        except (httpx.TimeoutException, TimeoutError):
            return "error", None, None, "timeout"
        except httpx.ConnectError:
            return "error", None, None, "connection_refused"
        except httpx.HTTPError:
            return "error", None, None, "connection_refused"
