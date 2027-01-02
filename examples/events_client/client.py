"""Portable JSON-RPC request builders; no transport, tokens or session routing.

Pass the returned request to your existing authenticated MCP transport.
Do not log the subscription request: its delivery secret is intentionally present.
"""
from __future__ import annotations


def subscribe(request_id: int, *, name: str, board: str, url: str, secret: str,
              task_id: str | None = None, ttl_ms: int = 3_600_000,
              cursor: str | None = None, credential: str | None = None,
              registered_contexts_only: bool = False) -> dict:
    """Use the same scope and URL for renewal; include a confirmed replay cursor."""
    if not name or not board or not url or not secret or not 0 < ttl_ms <= 30 * 86400 * 1000:
        raise ValueError("explicit event, board, endpoint, secret and bounded TTL required")
    arguments = {"board": board}
    if task_id is not None:
        if not task_id:
            raise ValueError("task_id must not be empty")
        arguments["task_id"] = task_id
    if registered_contexts_only:
        arguments["registered_contexts_only"] = True
    params = {"name": name, "arguments": arguments,
              "delivery": {"mode": "webhook", "url": url, "secret": secret},
              "ttlMs": ttl_ms}
    if cursor is not None:
        params["cursor"] = cursor
    if credential is not None:
        params["credential"] = credential
    return {"jsonrpc": "2.0", "id": request_id, "method": "events/subscribe", "params": params}


def unsubscribe(request_id: int, original_subscription: dict) -> dict:
    """Reconstruct the exact authorized unsubscribe tuple, not its signing secret."""
    source = original_subscription["params"]
    params = {"name": source["name"], "arguments": dict(source["arguments"]),
              "delivery": {"mode": source["delivery"]["mode"], "url": source["delivery"]["url"]}}
    if "credential" in source:
        params["credential"] = source["credential"]
    return {"jsonrpc": "2.0", "id": request_id, "method": "events/unsubscribe", "params": params}
