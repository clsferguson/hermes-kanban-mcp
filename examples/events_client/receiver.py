"""Framework-neutral, SDK-free example of a single-grant webhook receiver.

This module starts no server and performs no network calls or task actions.
Bind the receiver to your own authenticated, HTTPS endpoint and durable inbox.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Callable, Mapping, Sequence

MAX_BODY_BYTES = 256 * 1024
TIMESTAMP_TOLERANCE_SECONDS = 300


def _key(secret: str) -> bytes:
    if not secret.startswith("whsec_"):
        raise ValueError("invalid signing secret")
    encoded = secret[6:]
    try:
        key = base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
    except ValueError:
        raise ValueError("invalid signing secret") from None
    if not 24 <= len(key) <= 64:
        raise ValueError("invalid signing secret")
    return key


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate JSON key")
        result[name] = value
    return result


def _no_constant(value):
    raise ValueError("non-JSON number")


def receive(
    headers: Mapping[str, str],
    body: bytes,
    *,
    secrets: Sequence[str],
    board: str,
    event_name: str,
    accept: Callable[[dict], bool],
    task_id: str | None = None,
    subscription_id: str | None = None,
    now: float | None = None,
) -> tuple[int, dict]:
    """Return HTTP status and JSON response for one authenticated webhook.

    `accept` must atomically persist an event by eventId within this grant's
    durable inbox, returning True for already accepted duplicates as well.
    Return False (or raise) if persistence fails; no 2xx is sent in that case.
    Use one configured endpoint/secret set per grant, including during
    registration. The subscription id header is correlation, not identity.
    HTTP infrastructure must reject ambiguous duplicate headers and bound the
    request before buffering this body. Never log bodies, headers or secrets.
    """
    if isinstance(secrets, str) or not secrets:
        raise ValueError("configure at least one signing secret")
    keys = tuple(_key(secret) for secret in secrets)
    if len(body) > MAX_BODY_BYTES:
        return 413, {"error": "body_too_large"}
    normalized = {}
    for name, value in headers.items():
        lower = name.lower()
        if lower in normalized:
            return 400, {"error": "ambiguous_headers"}
        normalized[lower] = value
    envelope_id = normalized.get("webhook-id", "")
    timestamp = normalized.get("webhook-timestamp", "")
    signatures = normalized.get("webhook-signature", "")
    correlation = normalized.get("x-mcp-subscription-id", "")
    if (not envelope_id or len(envelope_id) > 1024 or
            not timestamp.isascii() or not timestamp.isdecimal() or
            len(timestamp) > 12 or not signatures or len(signatures) > 4096):
        return 401, {"error": "invalid_signature"}
    if abs((time.time() if now is None else now) - int(timestamp)) > TIMESTAMP_TOLERANCE_SECONDS:
        return 401, {"error": "stale_signature"}
    signed = f"{envelope_id}.{timestamp}.".encode("utf-8") + body
    expected = [
        "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode("ascii")
        for key in keys
    ]
    # Rotation may send multiple space-separated v1 signatures. Compare all
    # provided candidates to all configured keys; reject non-ASCII candidates.
    candidates = [item for item in signatures.split() if item.isascii() and item.startswith("v1,")]
    matched = False
    for candidate in candidates:
        for signature in expected:
            matched |= hmac.compare_digest(candidate, signature)
    if not matched:
        return 401, {"error": "invalid_signature"}
    if not correlation or (subscription_id is not None and correlation != subscription_id):
        return 403, {"error": "subscription_mismatch"}
    try:
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_constant=_no_constant)
    except (UnicodeError, ValueError, RecursionError):
        return 400, {"error": "invalid_json"}
    if not isinstance(payload, dict):
        return 400, {"error": "invalid_payload"}
    if payload.get("type") == "verification":
        challenge = payload.get("challenge")
        if (not envelope_id.startswith("msg_verification_") or
                not isinstance(challenge, str) or not challenge or len(challenge) > 1024):
            return 400, {"error": "invalid_challenge"}
        return 200, {"challenge": challenge}
    data = payload.get("data")
    if (payload.get("eventId") != envelope_id or not isinstance(data, dict) or
            not isinstance(payload.get("timestamp"), str) or
            not isinstance(payload.get("cursor"), str)):
        return 400, {"error": "invalid_envelope"}
    if (payload.get("name") != event_name or data.get("board") != board or
            (task_id is not None and data.get("task_id") != task_id)):
        return 403, {"error": "scope_mismatch"}
    # Validate the pointer fields used by consumers; unknown fields are allowed
    # for forward compatibility but must never be treated as instructions.
    if (not isinstance(data.get("kind"), str) or not isinstance(data.get("category"), str) or
            not isinstance(data.get("summary"), str) or
            type(data.get("wake_default")) is not bool or "cursor" not in data or
            (data["cursor"] is not None and type(data["cursor"]) is not int) or
            "task_id" not in data or (data["task_id"] is not None and
                                      not isinstance(data["task_id"], str)) or
            "run_id" not in data or (data["run_id"] is not None and
                                     type(data["run_id"]) is not int)):
        return 400, {"error": "invalid_envelope"}
    try:
        accepted = accept(payload)
    except Exception:
        return 503, {"error": "inbox_unavailable"}
    if accepted is not True:
        return 503, {"error": "inbox_unavailable"}
    return 200, {"accepted": True}
