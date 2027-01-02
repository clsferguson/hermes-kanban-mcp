"""MCP server for the Hermes Agent Kanban dashboard API.

Every agent-facing route of ``plugins/kanban/dashboard/plugin_api.py`` is reachable through a tool.
Left out on purpose (see ``EXCLUDED_ROUTES``): the ``/events`` WebSocket, and the admin writes
(board create/update/delete/switch/export/import, profile descriptions, orchestration settings);
their read-only counterparts are included. Tools are split one
per *verb* rather than one generic "update" tool, so each capability can be switched on or off on
its own in MCPHub / Claude, and each carries MCP annotations (``readOnlyHint``,
``destructiveHint``, ``idempotentHint``) for annotation-based filtering.

The server itself can also be narrowed with ``HERMES_KANBAN_TOOLS`` / ``HERMES_KANBAN_EXCLUDE_TOOLS``
(names, globs, or the presets ``@core``, ``@readonly``, ``@all``), and with ``HERMES_KANBAN_META_TOOLS``
(``--meta-tools``) collapsed to the ``kanban_discover`` + ``kanban_call`` discovery surface; the
typed tools remain the default.
"""

from __future__ import annotations

import argparse
import inspect
from datetime import datetime, timezone
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, Iterable, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool
from mcp.types import ToolAnnotations
from pydantic import Field

from hermes_kanban_mcp import __version__
from hermes_kanban_mcp.auth import McpAuthConfig
from hermes_kanban_mcp.client import HermesClient, HermesError, seg
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.tailer import RetainedTail
from hermes_kanban_mcp.guides import GUIDES_VERSION, guide_topics, read_guide, register_guide_resources
from hermes_kanban_mcp.board_views import (
    LIST_DEFAULT_LIMIT, LIST_MAX_LIMIT, SHOW_MAX_EVENTS, SHOW_MAX_SECTION, SHOW_EXPANDABLE,
    _compact, project_board, project_task,
)
from hermes_kanban_mcp.events.tools import register_event_tools
from hermes_kanban_mcp.tool_attachments import (
    ATTACHMENT_DEFAULT_MAX_BYTES, ATTACHMENT_MAX_BYTES, _as_text, _filename_from,
    register_attachment_tools,
)
from hermes_kanban_mcp.tool_discovery import StrictToolArguments, register_meta_tools
from hermes_kanban_mcp.tool_policy import (
    CORE_TOOLS, TOOL_NAMES, META_TOOL_NAMES, DISCOVER_MAX_RESULTS, TOOL_CATEGORIES,
    ToolSpec, _bulk_policy_gaps, _bulk_policy_violations, _meta_bulk_violations, _expand,
    select_tools, tool_selected,
)
from hermes_kanban_mcp.tool_types import BoardArg, TaskId, HandoffMetadata, handoff_payload, _drop_none

# Mirrors hermes_cli.kanban_workflow.DEFAULT_WORKFLOW column keys + ARCHIVED.
TaskStatus = Literal["triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done", "archived"]
MoveTarget = Literal["triage", "todo", "ready"]
BulkStatus = Literal["triage", "todo", "scheduled", "ready", "blocked", "review", "done"]
Severity = Literal["warning", "error", "critical"]

DEFAULT_LLM_TIMEOUT = 180.0
# Statuses kanban_db.unblock_task accepts. PATCH status=ready from any OTHER status
# does something else entirely (review -> reopen verdict, running -> kill the worker),
# so the unblock tool refuses those up front.
UNBLOCKABLE = frozenset({"blocked", "scheduled"})
# Reopening these re-gates descendants and can stop their workers: kanban_reopen only.
REOPENABLE = frozenset({"done", "archived"})

# Routes deliberately not wrapped by any tool, with the reason (checked by tests/test_coverage.py).
_ADMIN = "Hermes administration, not agent work: use the dashboard (or the hermes CLI)"
EXCLUDED_ROUTES: dict[tuple[str, str], str] = {
    ("WEBSOCKET", "/events"): "live event stream; MCP tools are request/response "
                              "(kanban_show returns a task's events); consumed internally by "
                              "the optional event tailer (HERMES_KANBAN_EVENTS)",
    ("POST", "/boards"): _ADMIN,
    ("PATCH", "/boards/{slug}"): _ADMIN,
    ("DELETE", "/boards/{slug}"): _ADMIN + "; can hard-delete a whole board",
    ("POST", "/boards/{slug}/switch"): _ADMIN + "; changes the active board for every client",
    ("POST", "/boards/{slug}/export"): _ADMIN + "; writes files on the Hermes host",
    ("POST", "/boards/import"): _ADMIN + "; reads files on the Hermes host",
    ("PATCH", "/profiles/{profile_name}"): _ADMIN + "; rewrites the descriptions routing depends on",
    ("POST", "/profiles/{profile_name}/describe-auto"): _ADMIN,
    ("PUT", "/orchestration"): _ADMIN + "; rewrites config.yaml",
}

# CreateTaskBody fields newer Hermes cores may lack. Capability is positively established
# from the core's OpenAPI schema before POST — never create-then-detect, because the
# dispatcher can claim the task on derived status while a silently dropped field was meant
# to park it (initial_status) or gate publication (completion_contract).
CREATE_GAP_FIELDS = ("completion_contract", "initial_status", "max_retries", "branch_name")


@dataclass
class _Registry:
    specs: dict[str, ToolSpec] = field(default_factory=dict)


_TOOL_GROUPS = (
    "- Discover/read: kanban_list (ids + status), kanban_show (full task), kanban_task_log, kanban_stats, "
    "kanban_diagnostics, kanban_assignees, kanban_list_boards.\n"
    "- File work: kanban_create (always into Triage, safest) or kanban_create_task (full options; an "
    "assigned non-triage task can be dispatched to a worker immediately; Triage can also be auto-processed).\n"
    "- Collaborate: kanban_comment, kanban_link / kanban_unlink, attachments.\n"
    "- Move work: kanban_unblock, kanban_block, kanban_schedule, kanban_move, kanban_assign, "
    "kanban_request_review. For timed work use kanban_schedule until, verify scheduled_until; a plain Scheduled status is not a timer.\n"
    "- Outcome decisions (only when you are entitled to make them): kanban_complete, "
    "kanban_reopen_review, kanban_reopen, kanban_archive, kanban_delete.\n"
    "- Worker control: kanban_reclaim, kanban_terminate_run, kanban_dispatch.\n"
)
INSTRUCTIONS = (
    "Tools for a Hermes Agent Kanban board. Some may be disabled by the operator. Use only the available tools; do not work around restrictions.\n"
    + _TOOL_GROUPS
    + "Each status change has its own tool; there is no generic status setter. Every task-scoped tool "
    "takes an optional `board`.\n"
    "- Read the applicable workflow guide before creating, scheduling or subscribing: kanban_guide_list / kanban_guide_get return concise guidance per tool "
    "domain, filtered to available capabilities; the same guides are MCP resources under kanban://guides/*."
)
# Discovery mode (HERMES_KANBAN_META_TOOLS=true): the catalogued tools collapse to two meta tools.
META_INSTRUCTIONS = (
    "Tools for a Hermes Agent Kanban board, in discovery mode. Use only tools in your available catalog; do not work around restrictions. Some catalogued tools may be disabled "
    "by the operator.\n"
    "- kanban_discover(query, category): search the tool catalog (names, descriptions, input schemas, "
    "annotation hints); an empty query lists the categories.\n"
    "- kanban_call(tool, args): run a catalogued tool by name; args are validated against its schema.\n"
    + _TOOL_GROUPS
    + "Each status change has its own tool; there is no generic status setter. Every task-scoped tool "
    "takes an optional `board`.\n"
    "- Read the applicable workflow guide before creating, scheduling or subscribing: kanban_guide_list / kanban_guide_get return concise guidance per tool "
    "domain; the same guides are MCP resources under kanban://guides/*."
)

def _event_extensions(events: Optional[EventHub],
                      credentials: Optional[dict[str, str]]) -> list:
    """The ChatGPT-compatible ``events/*`` extension, only when the hub is wired."""
    if events is None:
        return []
    from hermes_kanban_mcp.events.extension import KanbanEventsExtension

    return [KanbanEventsExtension(events, credentials=credentials, sender=events.sender)]


def _events_lifespan(events: EventHub):
    """Start the tails + drain loop with the server; stop them on shutdown."""
    @asynccontextmanager
    async def _lifespan(server):
        await events.start()
        try:
            yield None
        finally:
            await events.stop()

    return _lifespan


def build_server(
    client: HermesClient,
    *,
    default_author: Optional[str] = None,
    llm_timeout: float = DEFAULT_LLM_TIMEOUT,
    enabled: Optional[Iterable[str]] = None,
    disabled: Optional[Iterable[str]] = None,
    bulk_strict: bool = False,
    meta_tools: bool = False,
    events: Optional[EventHub] = None,
    events_credentials: Optional[dict[str, str]] = None,
    mcp_auth: Optional[McpAuthConfig] = None,
) -> MCPServer:
    """Build the server. ``enabled`` / ``disabled`` take tool names, fnmatch globs, or the presets
    ``@core`` (the original five), ``@readonly`` (tools that change nothing) and ``@all``.
    ``bulk_strict`` makes kanban_bulk_update reject operations whose per-verb tools are disabled
    (env HERMES_KANBAN_BULK_STRICT), state-sensitively: a target status requires ALL per-verb
    tools the core bulk dispatch can invoke for it (no per-id status guard exists, so a pre-read
    would race the dispatcher). Default off keeps the documented bulk bypass.
    ``meta_tools`` (HERMES_KANBAN_META_TOOLS=true / --meta-tools) collapses the surface to
    ``kanban_discover`` + ``kanban_call``; the typed tools stay catalogued behind them and the
    same selection policy applies. Typed mode is the compatibility default.
    ``events`` wires the optional event subsystem (design ``docs/events-subsystem-design.md``):
    two read-only poll tools and an ``events_cursor`` on create responses. When omitted
    (the default) the tool surface is byte-identical to v0.2.0.
    ``mcp_auth`` enables the optional NPM-style bearer gate on the HTTP transports
    (``HERMES_KANBAN_MCP_ACCESS_TOKEN``); when omitted or disabled the server keeps the
    byte-identical anonymous trusted-LAN default and the credential route."""
    # Selection/guide registration share the same deny tokens, even for one-shot iterables.
    enabled = tuple(enabled or ())
    disabled = tuple(disabled or ())
    auth_kwargs: dict[str, Any] = {}
    if mcp_auth is not None and mcp_auth.enabled:
        from hermes_kanban_mcp.auth import StaticTokenVerifier, auth_settings_for

        auth_kwargs["token_verifier"] = StaticTokenVerifier(mcp_auth.token)
        auth_kwargs["auth"] = auth_settings_for(mcp_auth.public_url)
    event_extensions = _event_extensions(events, events_credentials)
    event_tool_names = {"kanban_events_poll", "kanban_events_list"}
    for extension in event_extensions:
        if not meta_tools:
            extension.typed_tools.update(name for name in event_tool_names
                                         if tool_selected(ToolSpec(name, True, False, True, ()), enabled, disabled))
    mcp = MCPServer("hermes-kanban",
                    instructions=META_INSTRUCTIONS if meta_tools else INSTRUCTIONS,
                    version=__version__,
                    extensions=event_extensions,
                    lifespan=_events_lifespan(events) if events is not None else None,
                    **auth_kwargs)
    if events is not None:
        # Documented ChatGPT discovery: advertise capabilities.events on the
        # initialize / server/discover handshake results (SDK ServerCapabilities
        # has no events field, so this is injected on the serialized result).
        from hermes_kanban_mcp.events.extension import EventsCapabilityMiddleware

        mcp.middleware.append(EventsCapabilityMiddleware())
    reg = _Registry()
    catalog: dict[str, dict[str, Any]] = {}
    typed_arguments: dict[str, set[str]] = {}
    selected_holder: set[str] = set()  # filled after tool selection; read by the bulk strict check
    guide_available: set[str] = set()  # actual executable typed capabilities

    async def _probe_gap_support() -> Optional[dict[str, bool]]:
        """Which CreateTaskBody gap fields this Hermes accepts, per its OpenAPI schema.
        None when the capability cannot be established (callers then fail closed)."""
        for mount in ("/api/openapi.json", "/openapi.json"):
            try:
                doc = await client.root_json("GET", mount)
            except HermesError as exc:
                if mount == "/api/openapi.json" and exc.status == 404:
                    continue
                return None
            except Exception:
                return None
            try:
                schema = doc["paths"]["/api/plugins/kanban/tasks"]["post"]["requestBody"]["content"]["application/json"]["schema"]
                ref = schema.get("$ref", "")
                if ref.startswith("#/components/schemas/"):
                    schema = doc["components"]["schemas"][ref.rsplit("/", 1)[-1]]
                props = schema["properties"]
                if isinstance(props, dict):
                    return {f: f in props for f in CREATE_GAP_FIELDS}
            except (KeyError, TypeError, AttributeError):
                return None
        return None

    def _create_event_checkpoint(board: Optional[str]) -> dict[str, Any]:
        """Capture the local replay position before creating, never after the POST."""
        if events is None:
            return {}
        configured = tuple(events.boards)
        resolved = board or client.default_board
        # Match the actual POST target; an omitted board is resolved by Hermes.
        if resolved not in configured:
            return {}
        return {"events_cursor": events.store.board_cursor(resolved),
                "events_generation": events.store.board_generation(resolved),
                "events_board": resolved}

    def tool(*routes: tuple[str, str], read_only: bool = False, destructive: bool = False,
             idempotent: bool = False, llm: bool = False) -> Callable:
        def deco(fn: Callable) -> Callable:
            reg.specs[fn.__name__] = ToolSpec(fn.__name__, read_only, destructive, idempotent, routes, llm)
            ann = ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=(destructive if not read_only else False),
                idempotent_hint=(True if read_only else idempotent),
                open_world_hint=False)
            if meta_tools:
                # Catalogue the SDK Tool (same schema generation as typed registration) instead of
                # exposing it; kanban_discover/kanban_call dispatch through it.
                catalog[fn.__name__] = {"tool": Tool.from_function(fn, name=fn.__name__, annotations=ann),
                                        "fn": fn}
                return fn
            # The public signature declares every accepted argument; ctx is
            # injected by the SDK, never supplied by the model.
            typed_arguments[fn.__name__] = set(inspect.signature(fn).parameters) - {"ctx"}
            return mcp.tool(annotations=ann)(fn)
        return deco

    async def api(method: str, path: str, **kw: Any) -> Any:
        try:
            return await client.request(method, path, **kw)
        except HermesError as exc:
            raise ToolError(str(exc))

    async def current_status(task_id: str, board: Optional[str]) -> str:
        data = await api("GET", f"/tasks/{seg(task_id, 'task_id')}", board=board)
        return (data.get("task") or {}).get("status")

    async def patch(task_id: str, payload: dict[str, Any], board: Optional[str]) -> dict[str, Any]:
        return await api("PATCH", f"/tasks/{seg(task_id, 'task_id')}", board=board, json=payload)

    async def refuse_running(task_id: str, board: Optional[str], verb: str) -> str:
        previous = await current_status(task_id, board)
        if previous == "running":
            raise ToolError(f"task {task_id} is running; {verb} would end the live run. Stop the worker "
                            f"first with kanban_reclaim (it returns the task to ready), then retry")
        return previous

    def task_result(task_id: str, data: dict[str, Any], **extra: Any) -> dict[str, Any]:
        task = data.get("task") or {}
        return {"ok": True, "task_id": task_id, **extra, "status": task.get("status"),
                "task": _compact(task) if task else None}

    # ===================================================================================
    # Core five (unchanged since v0.1)
    # ===================================================================================

    @tool(("GET", "/board"), read_only=True)
    async def kanban_list(
        status: Annotated[Optional[TaskStatus], Field(description="Only tasks in this status.")] = None,
        assignee: Annotated[Optional[str], Field(description="Only tasks assigned to this profile.")] = None,
        tenant: Annotated[Optional[str], Field(description="Only tasks in this tenant/project namespace.")] = None,
        include_archived: Annotated[bool, Field(description="Include archived tasks.")] = False,
        limit: Annotated[int, Field(ge=1, le=LIST_MAX_LIMIT, description="Maximum rows to return.")] = LIST_DEFAULT_LIMIT,
        skip: Annotated[int, Field(ge=0, description="Client-side offset into the filtered rows "
                                                     "(page through large boards; the board snapshot "
                                                     "is fetched whole — see docs/PAGINATION.md).")] = 0,
        search: Annotated[Optional[str], Field(
            description="Client-side case-insensitive substring filter on task titles (Hermes' "
                        "/board has no server-side search).")] = None,
        workflow_template_id: Annotated[Optional[str], Field(
            description="Only tasks using this workflow template id.")] = None,
        current_step_key: Annotated[Optional[str], Field(
            description="Only tasks at this workflow step key.")] = None,
        board: BoardArg = None,
        compact_transport: Annotated[bool, Field(
            description="Request compact board cards from compatible Hermes versions; some timestamps, "
                        "including scheduling deadlines, may be omitted. Default false.")] = False,
    ) -> dict[str, Any]:
        """List Kanban task summaries (id, title, status, assignee, priority, link/comment counts) so you
        can discover task ids. Rows come back in board column order (triage → done); within a queue
        column, in dispatch order. Bounded by `limit`, with truncation metadata; `skip`/`search`
        filter client-side."""
        params: dict[str, Any] = {"tenant": tenant, "workflow_template_id": workflow_template_id,
                                  "current_step_key": current_step_key}
        if include_archived or status == "archived":
            params["include_archived"] = "true"
        if compact_transport:
            params["cards"] = "compact"
        data = await api("GET", "/board", board=board, params=params)
        result = project_board(data, status=status, assignee=assignee, search=search,
                               skip=skip, limit=limit)
        if compact_transport:
            result["compact_transport"] = data.get("cards") == "compact"
        return result

    @tool(("GET", "/tasks/{task_id}"), read_only=True)
    async def kanban_show(
        task_id: TaskId,
        include_heartbeats: Annotated[bool, Field(description="Keep worker heartbeat events (noisy).")] = False,
        run_state_type: Annotated[Optional[Literal["status", "outcome"]], Field(
            description="With run_state_name: filter runs by their 'status' or 'outcome' column.")] = None,
        run_state_name: Annotated[Optional[str], Field(
            description="With run_state_type: exact value to match, e.g. 'reclaimed'.")] = None,
        expand: Annotated[Optional[list[Literal["comments", "runs", "child_results", "link_tasks"]]], Field(
            description="Sections to return uncapped. By default comments, runs, child_results and "
                        "link_tasks are capped at 50 items (most recent kept) with a "
                        "<section>_truncated count, keeping the response small for agents.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Read a task's state: title, body, status, assignee, latest summary, comments,
        recent events, attachments, runs (attempts), parent/child links and child results.
        Bulky sections are compact by default (see `expand`)."""
        if (run_state_type is None) != (run_state_name is None):
            raise ToolError("run_state_type and run_state_name must be passed together")
        data = await api("GET", f"/tasks/{seg(task_id, 'task_id')}", board=board,
                         params={"run_state_type": run_state_type, "run_state_name": run_state_name})
        return project_task(data, include_heartbeats=include_heartbeats, expand=expand)

    @tool(("POST", "/tasks"))
    async def kanban_create(
        title: Annotated[str, Field(min_length=1, description="Short task title.")],
        body: Annotated[Optional[str], Field(description="Opening post: problem, context, constraints, "
                                                         "acceptance criteria, links.")] = None,
        priority: Annotated[int, Field(description="Dispatcher tiebreaker; higher is picked sooner.")] = 0,
        tenant: Annotated[Optional[str], Field(description="Optional tenant/project namespace.")] = None,
        idempotency_key: Annotated[Optional[str], Field(
            description="If a non-archived task with this key exists, its id is returned instead of "
                        "creating a duplicate. Use for retry-safe automation.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """File a new task into the Triage column. Triage tasks are not dispatched; a specifier/
        orchestrator (or a human) fleshes them out and routes them. This tool cannot assign or
        dispatch; use kanban_create_task for that."""
        if not title.strip():
            raise ToolError("title cannot be empty")
        payload: dict[str, Any] = {"title": title.strip(), "priority": int(priority), "triage": True}
        if body is not None:
            payload["body"] = body
        if tenant:
            payload["tenant"] = tenant
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        checkpoint = _create_event_checkpoint(board)
        data = await api("POST", "/tasks", board=board, json=payload)
        task = data.get("task") or {}
        out: dict[str, Any] = {"task_id": task.get("id"), "status": task.get("status"),
                               "task": task, **checkpoint}
        if data.get("warning"):
            out["warning"] = data["warning"]
        return out

    @tool(("POST", "/tasks/{task_id}/comments"))
    async def kanban_comment(
        task_id: Annotated[str, Field(description="Task id to comment on.")],
        body: Annotated[str, Field(min_length=1, description="Markdown comment body.")],
        author: Annotated[Optional[str], Field(
            description="Who is commenting (e.g. your agent name). Hermes overrides this with the "
                        "signed-in identity when the dashboard uses a personal login.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Append a durable comment to a task's thread (questions, findings, rationale). Assigned
        workers read the thread as part of their context."""
        if not body.strip():
            raise ToolError("body cannot be empty")
        await api("POST", f"/tasks/{seg(task_id, 'task_id')}/comments", board=board,
                  json=_drop_none({"body": body, "author": author or default_author}))
        return {"ok": True, "task_id": task_id}

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_unblock(
        task_id: Annotated[str, Field(description="Id of a task currently in 'blocked' or 'scheduled'.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Unblock a blocked (or scheduled) task. It resumes where it left off: 'ready' when all parents
        are done, 'todo' while a parent is still open, or 'review' if it was blocked mid-review. Refuses
        any task that is not blocked/scheduled."""
        previous = await current_status(task_id, board)
        if previous not in UNBLOCKABLE:
            raise ToolError(f"task {task_id} is {previous!r}, not blocked or scheduled; nothing to unblock")
        data = await patch(task_id, {"status": "ready"}, board)
        return task_result(task_id, data, previous_status=previous)

    # ===================================================================================
    # Task creation / editing
    # ===================================================================================

    @tool(("POST", "/tasks"))
    async def kanban_create_task(
        title: Annotated[str, Field(min_length=1, description="Short task title.")],
        body: Annotated[Optional[str], Field(description="Task description / opening post.")] = None,
        assignee: Annotated[Optional[str], Field(
            description="Profile to assign. An assigned task that is not triage/blocked by parents lands "
                        "in 'ready' and can be dispatched to a worker right away.")] = None,
        triage: Annotated[bool, Field(description="File into Triage instead of the work queue.")] = False,
        parents: Annotated[Optional[list[str]], Field(
            description="Parent task ids this task depends on (it waits in 'todo' until they are done).")] = None,
        priority: Annotated[int, Field(description="Dispatcher tiebreaker; higher is picked sooner.")] = 0,
        tenant: Annotated[Optional[str], Field(description="Tenant/project namespace.")] = None,
        workspace_kind: Annotated[Optional[str], Field(
            description="Workspace kind, e.g. 'scratch', 'dir', 'worktree'. Omit for the board default.")] = None,
        workspace_path: Annotated[Optional[str], Field(description="Workspace path for 'dir'/'worktree'.")] = None,
        skills: Annotated[Optional[list[str]], Field(description="Skills to load for the worker.")] = None,
        max_runtime_seconds: Annotated[Optional[int], Field(ge=1, description="Per-run runtime cap.")] = None,
        goal_mode: Annotated[bool, Field(description="Run the worker in goal mode.")] = False,
        goal_max_turns: Annotated[Optional[int], Field(ge=1, description="Turn cap for goal mode.")] = None,
        model_override: Annotated[Optional[str], Field(description="Model to use instead of the profile's.")] = None,
        provider_override: Annotated[Optional[str], Field(description="Provider for model_override.")] = None,
        reasoning_effort: Annotated[Optional[str], Field(
            description="Reasoning effort (e.g. none, minimal, low, medium, high); omit to inherit.")] = None,
        project_id: Annotated[Optional[str], Field(description="Project id; omit to inherit the board's.")] = None,
        idempotency_key: Annotated[Optional[str], Field(
            description="Returns the existing task's id instead of creating a duplicate.")] = None,
        completion_contract: Annotated[Optional[str], Field(
            description="Publication gate for the task: 'local-only' (default when omitted), an "
                        "'OWNER/REPO', or an exact GitHub PR URL. Refused before creation unless "
                        "the Hermes OpenAPI probe positively establishes CreateTaskBody support.")] = None,
        initial_status: Annotated[Optional[Literal["running", "blocked"]], Field(
            description="Park the new task at creation instead of the derived status: 'blocked' waits "
                        "for human ops, 'running' claims immediately. Refused before creation unless "
                        "supported by this Hermes.")] = None,
        max_retries: Annotated[Optional[int], Field(
            ge=0, description="Failure budget before the task blocks (Hermes default applies when "
                              "omitted). Refused before creation unless supported by this Hermes.")] = None,
        branch_name: Annotated[Optional[str], Field(
            description="Git branch for a 'worktree' workspace (only valid with workspace_kind="
                        "'worktree'). Refused before creation unless supported by this Hermes.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Create a task with every option Hermes supports (assignee, parents, workspace, model
        overrides, ...). For a safe 'just file it' create, use kanban_create."""
        if not title.strip():
            raise ToolError("title cannot be empty")
        if branch_name is not None and workspace_kind != "worktree":
            raise ToolError("branch_name is only valid with workspace_kind='worktree'")
        gap_requested = {name: value for name, value in (
            ("completion_contract", completion_contract), ("initial_status", initial_status),
            ("max_retries", max_retries), ("branch_name", branch_name)) if value is not None}
        if gap_requested:
            # Recheck each guarded create: the backend may restart or downgrade.
            # This is a capability preflight, not an atomic cross-backend guarantee.
            gap_support = await _probe_gap_support()
            unsupported = sorted(f for f in gap_requested if not (gap_support or {}).get(f))
            if unsupported:
                raise ToolError(
                    f"this Hermes' CreateTaskBody does not support {', '.join(unsupported)} on "
                    "create; refused before creating so no task is dispatched on stale semantics "
                    "(a companion API extension is needed)")
        payload = _drop_none({
            "title": title.strip(), "body": body, "assignee": assignee, "triage": triage,
            "parents": parents, "priority": int(priority), "tenant": tenant,
            "workspace_kind": workspace_kind, "workspace_path": workspace_path, "skills": skills,
            "max_runtime_seconds": max_runtime_seconds, "goal_mode": goal_mode,
            "goal_max_turns": goal_max_turns, "model_override": model_override,
            "provider_override": provider_override, "reasoning_effort": reasoning_effort,
            "project_id": project_id, "idempotency_key": idempotency_key,
            "completion_contract": completion_contract, "initial_status": initial_status,
            "max_retries": max_retries, "branch_name": branch_name})
        checkpoint = _create_event_checkpoint(board)
        data = await api("POST", "/tasks", board=board, json=payload)
        task = data.get("task") or {}
        out: dict[str, Any] = {"task_id": task.get("id"), "status": task.get("status"),
                               "task": task, **checkpoint}
        if data.get("warning"):
            out["warning"] = data["warning"]
        return out

    @tool(("PATCH", "/tasks/{task_id}"), idempotent=True)
    async def kanban_edit(
        task_id: TaskId,
        title: Annotated[Optional[str], Field(description="New title.")] = None,
        body: Annotated[Optional[str], Field(description="New body (replaces the old one).")] = None,
        priority: Annotated[Optional[int], Field(description="New priority.")] = None,
        model_override: Annotated[Optional[str], Field(description="Set a per-task model override.")] = None,
        provider_override: Annotated[Optional[str], Field(description="Provider for model_override.")] = None,
        clear_model_override: Annotated[bool, Field(description="Remove the model override.")] = False,
        reasoning_effort: Annotated[Optional[str], Field(description="Set the reasoning effort.")] = None,
        clear_reasoning_effort: Annotated[bool, Field(description="Inherit the profile's effort again.")] = False,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Edit a task's content and settings (title, body, priority, model/reasoning overrides).
        Does not change status or assignee; those have their own tools."""
        payload = _drop_none({
            "title": title, "body": body, "priority": priority, "model_override": model_override,
            "provider_override": provider_override, "reasoning_effort": reasoning_effort})
        if clear_model_override:
            payload["clear_model_override"] = True
        if clear_reasoning_effort:
            payload["clear_reasoning_effort"] = True
        if not payload:
            raise ToolError("nothing to change: pass at least one field")
        if title is not None and not title.strip():
            raise ToolError("title cannot be empty")
        return task_result(task_id, await patch(task_id, payload, board))

    @tool(("POST", "/tasks/{task_id}/reassign"), idempotent=True)
    async def kanban_assign(
        task_id: TaskId,
        profile: Annotated[str, Field(description="Profile to assign; empty string unassigns.")],
        reason: Annotated[Optional[str], Field(description="Why (recorded on the task).")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Assign (or unassign) a task's profile. Refused while the task is running; release the
        worker first with kanban_reclaim."""
        data = await api("POST", f"/tasks/{seg(task_id, 'task_id')}/reassign", board=board,
                         json=_drop_none({"profile": profile, "reclaim_first": False, "reason": reason}))
        return {"ok": True, "task_id": task_id, "assignee": data.get("assignee")}

    @tool(("DELETE", "/tasks/{task_id}"), destructive=True)
    async def kanban_delete(task_id: TaskId, board: BoardArg = None) -> dict[str, Any]:
        """Permanently delete a task (no undo). Prefer kanban_archive to just hide it."""
        return await api("DELETE", f"/tasks/{seg(task_id, 'task_id')}", board=board)

    # ===================================================================================
    # Status verbs (one tool each so each can be enabled on its own)
    # ===================================================================================

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True)
    async def kanban_complete(
        task_id: TaskId,
        result: Annotated[Optional[str], Field(description="Final result text stored on the task.")] = None,
        summary: Annotated[Optional[str], Field(description="Handoff summary for downstream tasks.")] = None,
        metadata: Annotated[Optional[HandoffMetadata], Field(description="Defined handoff facts: commit, PR, tests, files, findings, decisions, and named textual facts.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Mark a task done (also how a review is approved). Overrides a live worker's claim, like the
        dashboard does. Refused while a parent is still open. Children waiting on it may start."""
        previous = await current_status(task_id, board)
        data = await patch(task_id, _drop_none(
            {"status": "done", "result": result, "summary": summary, "metadata": handoff_payload(metadata)}), board)
        return task_result(task_id, data, previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_request_review(
        task_id: TaskId,
        summary: Annotated[Optional[str], Field(description="What was done and what to check.")] = None,
        reviewer: Annotated[Optional[str], Field(description="Profile to route the review to.")] = None,
        metadata: Annotated[Optional[HandoffMetadata], Field(description="Defined handoff facts: commit, PR, tests, files, findings, decisions, and named textual facts.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Send a 'ready' task to the Review column (optionally to a specific reviewer profile).
        Refuses running tasks: stop the worker with kanban_reclaim first."""
        previous = await refuse_running(task_id, board, "requesting review")
        data = await patch(task_id, _drop_none(
            {"status": "review", "summary": summary, "metadata": handoff_payload(metadata), "assignee": reviewer}), board)
        return task_result(task_id, data, previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True)
    async def kanban_reopen_review(
        task_id: Annotated[str, Field(description="Id of a task currently in 'review'.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Reject a review: send a task in 'review' back for more work (ready, or todo while a parent
        is open). Add a kanban_comment explaining what to fix. Refuses tasks not in review."""
        previous = await current_status(task_id, board)
        if previous != "review":
            raise ToolError(f"task {task_id} is {previous!r}, not in review")
        return task_result(task_id, await patch(task_id, {"status": "ready"}, board), previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_block(
        task_id: TaskId,
        reason: Annotated[Optional[str], Field(description="Why it is blocked / what it needs.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Block a 'ready' task (Hermes allows nothing else here). Refuses running tasks: stop the
        worker with kanban_reclaim first. Undo with kanban_unblock."""
        previous = await refuse_running(task_id, board, "blocking")
        data = await patch(task_id, _drop_none({"status": "blocked", "block_reason": reason}), board)
        return task_result(task_id, data, previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_schedule(
        task_id: TaskId,
        reason: Annotated[Optional[str], Field(description="What it is waiting for.")] = None,
        board: BoardArg = None,
        until: Annotated[Optional[str], Field(
            description="Future ISO 8601 date-time with explicit UTC offset, e.g. 2030-01-02T13:05:00Z. "
                        "Hermes automatically wakes the task at or after this deadline. Omit for an "
                        "external-event wait requiring a manual unblock.")] = None,
    ) -> dict[str, Any]:
        """Park a todo/ready/blocked task in Scheduled. Set until for automatic timed release;
        no deadline means a manual/event wait. Does not create a second scheduler. Refuses running,
        triage, finished or already-scheduled tasks; never unblock/reassign automatically.
        For delayed work verify the returned scheduled_until and intended assignee."""
        expected = None
        if until is not None:
            try:
                if "T" not in until or not until.strip() == until:
                    raise ValueError("expected an ISO date-time")
                stamp = datetime.fromisoformat(until.replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError("explicit timezone required")
                expected = int(stamp.timestamp())
                if expected <= int(datetime.now(timezone.utc).timestamp()):
                    raise ValueError("deadline must be in the future")
                # Dashboard's existing PATCH accepts a canonical reason marker, not an until
                # field; the core resolves this marker transactionally and persists the timer.
                if reason and "SCHEDULED_UNTIL" in reason:
                    raise ValueError("pass the deadline only in until, not in reason")
                canonical = stamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            except (ValueError, OverflowError, OSError) as exc:
                raise ToolError(f"invalid until: {exc}; supply an ISO 8601 future date-time with timezone") from exc
            task = (await api("GET", f"/tasks/{seg(task_id, 'task_id')}", board=board)).get("task") or {}
            previous = task.get("status")
            if previous == "running":
                raise ToolError("task is running; scheduling would end the live run; stop it with kanban_reclaim first")
            if previous not in {"todo", "ready", "blocked"}:
                raise ToolError(f"task is {previous!r}; scheduling requires todo, ready or blocked")
            if "scheduled_until" not in task:
                raise ToolError("this Hermes does not expose persisted timed scheduling; no task change made")
            reason = f"SCHEDULED_UNTIL={canonical} - {reason}" if reason else f"SCHEDULED_UNTIL={canonical}"
        else:
            previous = await refuse_running(task_id, board, "scheduling")
        data = await patch(task_id, _drop_none({"status": "scheduled", "block_reason": reason}), board)
        saved = data.get("task") or {}
        if expected is not None and (saved.get("status") != "scheduled" or saved.get("scheduled_until") != expected):
            raise ToolError("Hermes returned an unverified timed schedule; inspect kanban_show "
                            "before acting. No automatic unblock or retry was attempted.")
        return task_result(task_id, data, previous_status=previous,
                           scheduled_until=saved.get("scheduled_until"), assignee=saved.get("assignee"))

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_move(
        task_id: TaskId,
        to: Annotated[MoveTarget, Field(description="Target column: triage, todo or ready.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Move an open task between triage, todo and ready (e.g. promote a specified triage task).
        'ready' is refused while a parent is still open. Refuses running tasks (use kanban_reclaim),
        tasks in review (kanban_complete / kanban_reopen_review) and finished tasks (kanban_reopen)."""
        previous = await current_status(task_id, board)
        if previous == "running":
            raise ToolError(f"task {task_id} is running; use kanban_reclaim to stop the worker first")
        if previous == "review":
            raise ToolError(f"task {task_id} is in review; use kanban_complete or kanban_reopen_review")
        if previous in REOPENABLE:
            raise ToolError(f"task {task_id} is {previous}; use kanban_reopen to reopen finished work")
        return task_result(task_id, await patch(task_id, {"status": to}, board), previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True)
    async def kanban_reopen(
        task_id: Annotated[str, Field(description="Id of a task in 'done' or 'archived'.")],
        to: Annotated[MoveTarget, Field(description="Where it goes: triage, todo or ready.")] = "todo",
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Reopen finished (done or archived) work. Its dependents are re-gated: children that had
        started because of it are pulled back and their running workers are stopped. Refuses any
        task that is not done/archived."""
        previous = await current_status(task_id, board)
        if previous not in REOPENABLE:
            raise ToolError(f"task {task_id} is {previous!r}, not done or archived")
        return task_result(task_id, await patch(task_id, {"status": to}, board), previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True, idempotent=True)
    async def kanban_archive(task_id: TaskId, board: BoardArg = None) -> dict[str, Any]:
        """Archive a task (hidden from the board, kept in history). Counts as satisfied for children."""
        previous = await current_status(task_id, board)
        return task_result(task_id, await patch(task_id, {"status": "archived"}, board), previous_status=previous)

    @tool(("POST", "/tasks/bulk"), destructive=True)
    async def kanban_bulk_update(
        ids: Annotated[list[str], Field(min_length=1, description="Task ids to update.")],
        status: Annotated[Optional[BulkStatus], Field(
            description="Status verb applied to each task (done completes, review requests review, "
                        "ready from review reopens it, ready from running reclaims it).")] = None,
        archive: Annotated[bool, Field(description="Archive every task.")] = False,
        assignee: Annotated[Optional[str], Field(description="Assign every task; empty string unassigns.")] = None,
        reclaim_first: Annotated[bool, Field(description="With assignee: stop running workers first.")] = False,
        priority: Annotated[Optional[int], Field(description="Set priority on every task.")] = None,
        result: Annotated[Optional[str], Field(description="With status=done: result text.")] = None,
        summary: Annotated[Optional[str], Field(description="With status=done/review: summary.")] = None,
        metadata: Annotated[Optional[HandoffMetadata], Field(description="Defined handoff facts for status=done/review.")] = None,
        model_override: Annotated[Optional[str], Field(description="Set a model override on every task.")] = None,
        provider_override: Annotated[Optional[str], Field(description="Provider for model_override.")] = None,
        clear_model_override: Annotated[bool, Field(description="Remove model overrides.")] = False,
        reasoning_effort: Annotated[Optional[str], Field(description="Set reasoning effort.")] = None,
        clear_reasoning_effort: Annotated[bool, Field(description="Clear reasoning effort.")] = False,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Apply one change to many tasks; returns a per-id ok/error list. POWERFUL: it can complete,
        reopen, reclaim or archive many tasks at once and bypasses the per-verb tools' guards.
        Not atomic: Hermes iterates the ids independently, so a failed id does not abort its
        siblings. With HERMES_KANBAN_BULK_STRICT, operations whose per-verb tools are disabled are
        rejected up front instead — state-sensitively: a target status needs ALL the per-verb tools
        the bulk dispatch can invoke for it, because no per-id status guard exists to authorize
        narrowly without racing the dispatcher."""
        payload = _drop_none({
            "ids": ids, "status": status, "assignee": assignee, "priority": priority, "result": result,
            "summary": summary, "metadata": handoff_payload(metadata), "model_override": model_override,
            "provider_override": provider_override, "reasoning_effort": reasoning_effort})
        for flag, value in (("archive", archive), ("reclaim_first", reclaim_first),
                            ("clear_model_override", clear_model_override),
                            ("clear_reasoning_effort", clear_reasoning_effort)):
            if value:
                payload[flag] = True
        if len(payload) == 1:
            raise ToolError("nothing to change: pass at least one field besides ids")
        if bulk_strict:
            violations = _bulk_policy_violations(payload, selected_holder)
            if violations:
                raise ToolError("bulk strict mode: " + "; ".join(violations)
                                + " — enable the per-verb tools or unset HERMES_KANBAN_BULK_STRICT")
        return await api("POST", "/tasks/bulk", board=board, json=payload)

    # ===================================================================================
    # Dependencies
    # ===================================================================================

    @tool(("POST", "/links"), idempotent=True)
    async def kanban_link(
        parent_id: Annotated[str, Field(description="Task that must finish first.")],
        child_id: Annotated[str, Field(description="Task that depends on the parent.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Make child_id depend on parent_id. `gated` is true when the child was pulled back to wait."""
        return await api("POST", "/links", board=board, json={"parent_id": parent_id, "child_id": child_id})

    @tool(("DELETE", "/links"), destructive=True, idempotent=True)
    async def kanban_unlink(
        parent_id: Annotated[str, Field(description="Parent task id.")],
        child_id: Annotated[str, Field(description="Child task id.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Remove a dependency. The child may become ready immediately."""
        return await api("DELETE", "/links", board=board, params={"parent_id": parent_id, "child_id": child_id})

    # ===================================================================================
    # Workers, runs, dispatch
    # ===================================================================================

    @tool(("POST", "/tasks/{task_id}/reclaim"), destructive=True)
    async def kanban_reclaim(
        task_id: TaskId,
        reason: Annotated[Optional[str], Field(description="Why the worker is being stopped.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Stop a running task's worker now (SIGTERM, then SIGKILL) and return the task to the queue."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/reclaim", board=board,
                         json=_drop_none({"reason": reason}))

    @tool(("GET", "/workers/active"), read_only=True)
    async def kanban_active_workers(board: BoardArg = None) -> dict[str, Any]:
        """Every running worker: run id, task, profile, pid, heartbeat and claim expiry."""
        return await api("GET", "/workers/active", board=board)

    @tool(("GET", "/runs/{run_id}"), read_only=True)
    async def kanban_get_run(
        run_id: Annotated[int, Field(description="Run id (from kanban_show runs or kanban_active_workers).")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Read one run (attempt) of a task: status, outcome, summary, timings."""
        return await api("GET", f"/runs/{seg(run_id, 'run_id')}", board=board)

    @tool(("GET", "/runs/{run_id}/inspect"), read_only=True)
    async def kanban_inspect_run(
        run_id: Annotated[int, Field(description="Run id.")], board: BoardArg = None,
    ) -> dict[str, Any]:
        """Live process stats for a run's worker (alive, cpu, memory, threads, command line)."""
        return await api("GET", f"/runs/{seg(run_id, 'run_id')}/inspect", board=board)

    @tool(("POST", "/runs/{run_id}/terminate"), destructive=True)
    async def kanban_terminate_run(
        run_id: Annotated[int, Field(description="Run id of an in-flight run.")],
        reason: Annotated[Optional[str], Field(description="Why it is being terminated.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Kill an in-flight run's worker (same effect as kanban_reclaim on its task)."""
        return await api("POST", f"/runs/{seg(run_id, 'run_id')}/terminate", board=board,
                         json=_drop_none({"reason": reason}))

    @tool(("GET", "/tasks/{task_id}/log"), read_only=True)
    async def kanban_task_log(
        task_id: TaskId,
        tail: Annotated[Optional[int], Field(ge=1, le=2_000_000, description="Only the last N bytes.")] = 20_000,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Worker stdout/stderr log for a task (the last `tail` bytes; default 20000)."""
        return await api("GET", f"/tasks/{seg(task_id, 'task_id')}/log", board=board, params={"tail": tail})

    @tool(("POST", "/dispatch"))
    async def kanban_dispatch(
        dry_run: Annotated[bool, Field(description="Only report what would be spawned.")] = False,
        max_spawn: Annotated[int, Field(ge=1, le=64, description="Most workers to spawn this pass.")] = 8,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Run one dispatcher pass now (instead of waiting for the ~60 s tick): spawns workers for
        ready, assigned tasks."""
        return await api("POST", "/dispatch", board=board,
                         params={"dry_run": "true" if dry_run else "false", "max": max_spawn})

    # ===================================================================================
    # Board-level reads
    # ===================================================================================

    @tool(("GET", "/stats"), read_only=True)
    async def kanban_stats(board: BoardArg = None) -> dict[str, Any]:
        """Counts per status and per assignee, plus the age of the oldest ready task."""
        return await api("GET", "/stats", board=board)

    @tool(("GET", "/assignees"), read_only=True)
    async def kanban_assignees(board: BoardArg = None) -> dict[str, Any]:
        """Profiles that tasks can be assigned to (configured profiles plus any in use on the board)."""
        return await api("GET", "/assignees", board=board)

    @tool(("GET", "/diagnostics"), read_only=True)
    async def kanban_diagnostics(
        severity: Annotated[Optional[Severity], Field(description="Minimum severity to include.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Tasks showing distress signals (stuck, crash loops, stale claims...), worst first."""
        return await api("GET", "/diagnostics", board=board, params={"severity": severity})

    @tool(("GET", "/workflow"), read_only=True)
    async def kanban_workflow() -> dict[str, Any]:
        """The board workflow: columns in order and which manual moves are allowed."""
        return await api("GET", "/workflow", scoped=False)

    @tool(("GET", "/config"), read_only=True)
    async def kanban_config() -> dict[str, Any]:
        """Kanban dashboard preferences (default tenant, lane-by-profile, archived default, markdown)."""
        return await api("GET", "/config", scoped=False)

    @tool(("GET", "/model-options"), read_only=True)
    async def kanban_model_options() -> dict[str, Any]:
        """Providers and models valid for model_override."""
        return await api("GET", "/model-options", scoped=False)

    @tool(("GET", "/projects"), read_only=True)
    async def kanban_projects(
        all_agents: Annotated[bool, Field(
            description="Return every agent's projects (each tagged with its owner profile, id/name "
                        "only) instead of the active agent's (id, slug, name, primary path).")] = False,
    ) -> dict[str, Any]:
        """Projects a board can be scoped to (id, slug, name, primary path)."""
        return await api("GET", "/projects", scoped=False,
                         params={"all_agents": "true"} if all_agents else None)

    # ===================================================================================
    # Auxiliary-LLM helpers (slow: these get the longer HERMES_LLM_TIMEOUT)
    # ===================================================================================

    @tool(("POST", "/tasks/{task_id}/specify"), llm=True)
    async def kanban_specify(
        task_id: Annotated[str, Field(description="A triage task to flesh out.")],
        author: Annotated[Optional[str], Field(description="Recorded as the specifier.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Have Hermes' specifier model rewrite a triage task into a full spec (title + body). Slow.
        `ok: false` with a `reason` is a normal outcome, not an error."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/specify", board=board,
                         json=_drop_none({"author": author or default_author}), timeout=llm_timeout)

    @tool(("POST", "/tasks/{task_id}/decompose"), llm=True)
    async def kanban_decompose(
        task_id: Annotated[str, Field(description="A triage task to split up.")],
        author: Annotated[Optional[str], Field(description="Recorded as the decomposer.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Have Hermes' decomposer fan a triage task out into child tasks (returns child_ids). Slow;
        the children are real tasks that may get dispatched."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/decompose", board=board,
                         json=_drop_none({"author": author or default_author}), timeout=llm_timeout)

    @tool(("POST", "/tasks/{task_id}/estimate"), ("POST", "/estimate"), read_only=True, llm=True)
    async def kanban_estimate(
        task_id: Annotated[Optional[str], Field(description="Estimate an existing task...")] = None,
        title: Annotated[Optional[str], Field(description="...or a draft: its title...")] = None,
        body: Annotated[Optional[str], Field(description="...and description.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Rough effort estimate (tokens, S/M/L complexity, rationale) from Hermes' auxiliary model.
        Not a dollar cost. Pass task_id, or a title (+ body) for a task not yet created."""
        if task_id:
            return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/estimate", board=board,
                             timeout=llm_timeout)
        if not (title or "").strip():
            raise ToolError("pass task_id, or a title to estimate a draft")
        return await api("POST", "/estimate", scoped=False, json={"title": title, "body": body},
                         timeout=llm_timeout)

    register_attachment_tools(tool, api, client, default_author)

    # ===================================================================================
    # Home-channel notifications
    # ===================================================================================

    @tool(("GET", "/home-channels"), read_only=True)
    async def kanban_home_channels(
        task_id: Annotated[Optional[str], Field(description="Also report whether this task is subscribed.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Messaging platforms with a configured home channel (Telegram, Discord, ...)."""
        return await api("GET", "/home-channels", board=board, params={"task_id": task_id})

    @tool(("POST", "/tasks/{task_id}/home-subscribe/{platform}"), idempotent=True)
    async def kanban_home_subscribe(
        task_id: TaskId,
        platform: Annotated[str, Field(description="Platform name from kanban_home_channels.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Send a task's updates to a platform's home channel."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/home-subscribe/{seg(platform, 'platform')}",
                         board=board)

    @tool(("DELETE", "/tasks/{task_id}/home-subscribe/{platform}"), idempotent=True)
    async def kanban_home_unsubscribe(
        task_id: TaskId,
        platform: Annotated[str, Field(description="Platform name.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Stop sending a task's updates to a platform's home channel."""
        return await api("DELETE", f"/tasks/{seg(task_id, 'task_id')}/home-subscribe/{seg(platform, 'platform')}",
                         board=board)

    # ===================================================================================
    # Boards, profiles, orchestration: read-only (the admin writes are in EXCLUDED_ROUTES)
    # ===================================================================================

    @tool(("GET", "/boards"), read_only=True)
    async def kanban_list_boards(
        include_archived: Annotated[bool, Field(description="Include archived boards.")] = False,
    ) -> dict[str, Any]:
        """Every board with task counts, its project, and which one is current."""
        return await api("GET", "/boards", scoped=False,
                         params={"include_archived": "true" if include_archived else None})

    @tool(("GET", "/profiles"), read_only=True)
    async def kanban_list_profiles() -> dict[str, Any]:
        """Installed Hermes profiles with their model, provider, description and skill count."""
        return await api("GET", "/profiles", scoped=False)

    @tool(("GET", "/orchestration"), read_only=True)
    async def kanban_get_orchestration() -> dict[str, Any]:
        """Orchestration settings: orchestrator profile, default assignee, auto-decompose,
        auto-promote-children (explicit and resolved values)."""
        return await api("GET", "/orchestration", scoped=False)

    # ===================================================================================

    register_event_tools(tool, client, events)

    # ===================================================================================
    # Workflow guides (bundled skills): callable fallback for clients without MCP resources.
    # The resources and callable fallback share the actual capability-filtered guides.
    # ===================================================================================

    @tool(read_only=True, idempotent=True)
    async def kanban_guide_list() -> dict[str, Any]:
        """List the bundled workflow guides (topic, domain, tools covered, resource uri).
        The same content is available as kanban://guides/* MCP resources; read one with
        kanban_guide_get(topic)."""
        return {"guides_version": GUIDES_VERSION, "topics": guide_topics(guide_available, native_events=events is not None)}

    @tool(read_only=True, idempotent=True)
    async def kanban_guide_get(
        topic: Annotated[str, Field(description="Guide topic (from kanban_guide_list).")],
    ) -> dict[str, Any]:
        """Read one bundled workflow guide (markdown) for the tools you are about to use."""
        try:
            content = read_guide(topic, guide_available, native_events=events is not None)
        except ValueError as exc:
            raise ToolError(str(exc))
        return {"topic": topic, "guides_version": GUIDES_VERSION, "content": content}

    selected = (register_meta_tools(mcp, reg.specs, catalog, enabled, disabled)
                if meta_tools else select_tools(reg.specs, enabled, disabled))
    selected_holder.update(selected)
    if meta_tools:
        # The meta dispatcher separately validates the catalogued object's fields.
        mcp.middleware.append(StrictToolArguments({
            "kanban_discover": {"query", "category"}, "kanban_call": {"tool", "args"},
        }))
    else:
        mcp.middleware.append(StrictToolArguments({n: typed_arguments[n] for n in selected}))
    for extension in event_extensions:
        assert extension.typed_tools == (event_tool_names & selected if not meta_tools else set())
    # In discovery mode the underlying catalog is callable only if the dispatcher
    # itself is available. Do not advertise actionable guides in discover-only mode.
    if not meta_tools or "kanban_call" not in _expand(
            disabled or [], reg.specs, set(reg.specs) | set(META_TOOL_NAMES)):
        guide_available.update(selected)
    if not meta_tools:
        for name in list(reg.specs):
            if name not in selected:
                mcp.remove_tool(name)
    mcp.kanban_tool_specs = {n: s for n, s in reg.specs.items() if n in selected}  # type: ignore[attr-defined]
    mcp.kanban_all_tool_specs = dict(reg.specs)  # type: ignore[attr-defined]
    mcp.kanban_meta_mode = meta_tools  # type: ignore[attr-defined]
    mcp.kanban_guide_resource_count = register_guide_resources(mcp, guide_available, native_events=events is not None)  # type: ignore[attr-defined]
    return mcp


def _split(value: Optional[str]) -> list[str]:
    return [t for t in (value or "").replace(";", ",").split(",") if t.strip()]


def _env_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


# --- entry point ------------------------------------------------------------------------

def _make_latest_event_fetcher(client: HermesClient) -> Callable[[str], Any]:
    """Read the retained-row maximum from GET /board, not an allocation high-water.

    Retention can decrease MAX(task_events.id), even to zero, without a board
    reset. Keep this observation distinct from an authoritative allocation
    cursor so a regression can flag reconciliation without mutating state.
    """
    from uuid import uuid4

    async def fetch_latest(board: str) -> Optional[RetainedTail]:
        try:
            snapshot = await client.request(
                "GET", "/board", board=board,
                params={"cards": "compact", "tenant": f"__events_cursor_probe_{uuid4().hex}"},
                timeout=10.0,
            )
        except HermesError:
            return None
        value = snapshot.get("latest_event_id") if isinstance(snapshot, dict) else None
        return RetainedTail(value) if type(value) is int and value >= 0 else None

    return fetch_latest


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def main(argv: Optional[list[str]] = None) -> None:
    env = os.environ
    p = argparse.ArgumentParser(prog="hermes-kanban-mcp", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--hermes-url", default=env.get("HERMES_URL"),
                   help="Hermes dashboard base URL, e.g. http://hermes.lan:9120 (env HERMES_URL)")
    p.add_argument("--board", default=env.get("HERMES_BOARD"),
                   help="Default board slug (env HERMES_BOARD)")
    p.add_argument("--author", default=env.get("HERMES_KANBAN_MCP_AUTHOR", "hermes-kanban-mcp"),
                   help="Default comment/upload author (env HERMES_KANBAN_MCP_AUTHOR)")
    p.add_argument("--timeout", type=float, default=float(env.get("HERMES_TIMEOUT", "30")),
                   help="HTTP timeout in seconds (env HERMES_TIMEOUT)")
    p.add_argument("--llm-timeout", type=float, default=float(env.get("HERMES_LLM_TIMEOUT", str(DEFAULT_LLM_TIMEOUT))),
                   help="Timeout for the auxiliary-LLM tools: specify, decompose, estimate "
                        "(env HERMES_LLM_TIMEOUT)")
    p.add_argument("--tools", default=env.get("HERMES_KANBAN_TOOLS"),
                   help="Comma-separated allowlist: names, globs, @core, @readonly, @all "
                        "(env HERMES_KANBAN_TOOLS; default all)")
    p.add_argument("--exclude-tools", default=env.get("HERMES_KANBAN_EXCLUDE_TOOLS"),
                   help="Comma-separated denylist, same syntax (env HERMES_KANBAN_EXCLUDE_TOOLS)")
    p.add_argument("--bulk-strict", action=argparse.BooleanOptionalAction,
                   default=_env_bool(env.get("HERMES_KANBAN_BULK_STRICT")),
                   help="Reject kanban_bulk_update operations whose per-verb tools are disabled "
                        "(state-sensitive fail-closed union; env HERMES_KANBAN_BULK_STRICT; "
                        "default off keeps the documented bypass)")
    p.add_argument("--meta-tools", dest="meta_tools", action=argparse.BooleanOptionalAction,
                   default=_env_flag("HERMES_KANBAN_META_TOOLS"),
                   help="Discovery mode: expose kanban_discover + kanban_call only, with the "
                        "catalogued tools behind them (env HERMES_KANBAN_META_TOOLS)")
    p.add_argument("--transport", choices=["stdio", "streamable-http", "sse"],
                   default=env.get("MCP_TRANSPORT", "stdio"), help="MCP transport (env MCP_TRANSPORT)")
    p.add_argument("--host", default=env.get("MCP_HOST", "127.0.0.1"),
                   help="Bind host for HTTP transports (env MCP_HOST)")
    p.add_argument("--port", type=int, default=int(env.get("MCP_PORT", "8000")),
                   help="Bind port for HTTP transports (env MCP_PORT)")
    args = p.parse_args(argv)
    if not args.hermes_url:
        p.error("Hermes URL is required: set HERMES_URL or pass --hermes-url")

    # The token is env-only so it never shows up in a process listing.
    client = HermesClient(args.hermes_url, token=env.get("HERMES_TOKEN") or None,
                          default_board=args.board, timeout=args.timeout)
    # Optional NPM-style bearer gate for the HTTP transports: unset keeps the
    # anonymous trusted-LAN default byte-identical; a short token fails fast.
    try:
        mcp_auth = McpAuthConfig.from_env(env, default_public_url=f"http://{args.host}:{args.port}")
    except ValueError as exc:
        p.error(str(exc))
    # Optional event subsystem: disabled by default; enabled mode opens the
    # dashboard /events tails, persists state under the state dir and wires
    # the events/* extension plus the two poll tools.
    from hermes_kanban_mcp.events.config import EventsConfig

    config = EventsConfig.from_env(env, default_board=args.board)
    events = None
    if config.enabled:
        from hermes_kanban_mcp.events.hub import EventHub
        from hermes_kanban_mcp.events.store import SubscriberStore
        from hermes_kanban_mcp.events.webhook import WebhookSender

        from hermes_kanban_mcp.events.contexts import CallbackContextStore

        store = SubscriberStore(os.path.join(config.state_dir, "events-store.json"))
        contexts = (CallbackContextStore(os.path.join(config.state_dir, "callback-contexts.sqlite3"))
                    if config.contexts_enabled else None)
        events = EventHub(store, boards=config.boards, base_url=args.hermes_url,
                          token=client.token, sender=WebhookSender(store=store),
                          latest_event_fetcher=_make_latest_event_fetcher(client),
                          default_ttl=config.ttl_seconds, refresh_window=config.refresh_window,
                          drain_interval=config.drain_interval,
                          preview_payload=config.payload_preview, contexts=contexts)
    try:
        server = build_server(client, default_author=args.author, llm_timeout=args.llm_timeout,
                              enabled=_split(args.tools), disabled=_split(args.exclude_tools),
                              bulk_strict=args.bulk_strict,
                              meta_tools=args.meta_tools,
                              events=events, events_credentials=config.recipient_credentials,
                              mcp_auth=mcp_auth)
    except ValueError as exc:
        p.error(str(exc))
    if getattr(server, "kanban_meta_mode", False):  # type: ignore[attr-defined]
        print(f"hermes-kanban-mcp {__version__}: meta-tool mode active: exposing kanban_discover + "
              f"kanban_call only ({len(server.kanban_tool_specs)} tools catalogued)",  # type: ignore[attr-defined]
              file=sys.stderr)
    else:
        print(f"hermes-kanban-mcp {__version__}: {len(server.kanban_tool_specs)} tools enabled",  # type: ignore[attr-defined]
              file=sys.stderr)
    if events is not None:
        print(f"events: on for boards {', '.join(config.boards)}; state {config.state_dir}"
              + ("; retained-tail reconciliation probe: on" if events.latest_event_fetcher is not None
                 else "; reset detection: off (no authoritative board cursor provider)"),
              file=sys.stderr)
    if mcp_auth.enabled:
        if args.transport == "stdio":
            print("mcp auth: token set; stdio transport is unauthenticated "
                  "(events credential route applies)", file=sys.stderr)
        else:
            print(f"mcp auth: on for {args.transport} - bearer required on every MCP request",
                  file=sys.stderr)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run(args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
