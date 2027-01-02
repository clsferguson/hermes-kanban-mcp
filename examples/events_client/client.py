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



def prepare_create_watch(board_state: dict, *, board: str, idempotency_key: str,
                         create_arguments: dict) -> dict:
    """Build a caller-persisted plan BEFORE invoking a create tool.

    This is a local record, not a new MCP method. Persist it before the POST,
    use the same idempotency key for sequential retries, and do not replace
    its original cursor with the checkpoint from a retry response. Hermes
    does not guarantee atomic concurrent create deduplication.
    """
    cursor = board_state.get("cursor")
    generation = board_state.get("generation")
    if (board_state.get("ok") is not True or board_state.get("board") != board
            or not isinstance(board, str) or not board
            or type(cursor) is not int or cursor < 0
            or type(generation) is not int or generation < 1
            or not isinstance(idempotency_key, str) or not idempotency_key.strip()
            or not isinstance(create_arguments, dict)):
        raise ValueError("explicit board, original event checkpoint and stable create key required")
    if ("board" in create_arguments and create_arguments["board"] != board
            or "idempotency_key" in create_arguments
            and create_arguments["idempotency_key"] != idempotency_key):
        raise ValueError("create arguments conflict with the persisted plan")
    return {"version": 1, "board": board, "generation": generation, "cursor": cursor,
            "create_arguments": {**create_arguments, "board": board,
                                 "idempotency_key": idempotency_key}}


def subscribe_created(request_id: int, *, plan: dict, create_result: dict,
                      current_board_state: dict, name: str, url: str, secret: str,
                      ttl_ms: int = 3_600_000, credential: str | None = None) -> dict:
    """Build task-scoped replay from the ORIGINAL saved create checkpoint.

    Revalidate the board identity just before registration. Numeric equality
    of a local generation cannot rule out an undetected source replacement.
    Always check the subscribe result for truncation/partial replay and
    reconcile against the canonical task when evidence is incomplete.
    """
    board, generation, cursor = plan.get("board"), plan.get("generation"), plan.get("cursor")
    task_id = create_result.get("task_id")
    task = create_result.get("task")
    create_args = plan.get("create_arguments")
    key = create_args.get("idempotency_key") if isinstance(create_args, dict) else None
    attempted_cursor = create_result.get("events_cursor")
    current_cursor = current_board_state.get("cursor")
    if (plan.get("version") != 1 or not isinstance(board, str) or not board
            or not isinstance(key, str) or not key or not name.startswith("kanban.task.")
            or type(generation) is not int or generation < 1
            or type(cursor) is not int or cursor < 0
            or not isinstance(task_id, str) or not task_id
            or not isinstance(task, dict) or task.get("id") != task_id
            or task.get("idempotency_key") != key
            or create_result.get("events_board") != board
            or create_result.get("events_generation") != generation
            or type(attempted_cursor) is not int or attempted_cursor < cursor
            or current_board_state.get("ok") is not True
            or current_board_state.get("board") != board
            or current_board_state.get("generation") != generation
            or type(current_cursor) is not int or current_cursor < attempted_cursor):
        raise ValueError("create identity/checkpoint not established; reconcile the canonical task")
    return subscribe(request_id, name=name, board=board, task_id=task_id,
                     url=url, secret=secret, ttl_ms=ttl_ms,
                     cursor=f"{board}:{cursor}", credential=credential)
