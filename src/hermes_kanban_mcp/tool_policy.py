"""Tool catalogue metadata, selection and shared bulk-operation policy.

Keeps capability policy independent of the SDK registration and HTTP handlers.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from typing import Any, Iterable, Optional

# The original v0.1 surface: discover, read, file into triage, comment, unblock.
CORE_TOOLS = ("kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock")
# Kept for backwards compatibility with code that imported it.
TOOL_NAMES = CORE_TOOLS

# The two meta-tool names: they stay registered under an allow list of catalogued names; only an
# explicit deny (name or glob) removes them. They are never catalogued, so kanban_call cannot
# recurse into itself.
META_TOOL_NAMES = ("kanban_discover", "kanban_call")
# Bound on kanban_discover results (total_matching/truncated report what was cut).
DISCOVER_MAX_RESULTS = 20

# Discovery categories, one per README tool group. Checked by tests/test_meta.py against the
# catalogued tool names so it cannot drift.
TOOL_CATEGORIES: dict[str, str] = {
    "kanban_list": "core", "kanban_show": "core", "kanban_create": "core",
    "kanban_comment": "core", "kanban_unblock": "core",
    "kanban_create_task": "create-edit", "kanban_edit": "create-edit",
    "kanban_assign": "create-edit", "kanban_delete": "create-edit",
    "kanban_complete": "status", "kanban_request_review": "status",
    "kanban_reopen_review": "status", "kanban_block": "status", "kanban_schedule": "status",
    "kanban_move": "status", "kanban_reopen": "status", "kanban_archive": "status",
    "kanban_bulk_update": "status",
    "kanban_link": "dependencies", "kanban_unlink": "dependencies",
    "kanban_reclaim": "workers-runs", "kanban_active_workers": "workers-runs",
    "kanban_get_run": "workers-runs", "kanban_inspect_run": "workers-runs",
    "kanban_terminate_run": "workers-runs", "kanban_task_log": "workers-runs",
    "kanban_dispatch": "workers-runs",
    "kanban_stats": "board-reads", "kanban_assignees": "board-reads",
    "kanban_diagnostics": "board-reads", "kanban_workflow": "board-reads",
    "kanban_config": "board-reads", "kanban_model_options": "board-reads",
    "kanban_projects": "board-reads", "kanban_list_boards": "board-reads",
    "kanban_list_profiles": "board-reads", "kanban_get_orchestration": "board-reads",
    "kanban_specify": "llm", "kanban_decompose": "llm", "kanban_estimate": "llm",
    "kanban_list_attachments": "attachments", "kanban_get_attachment": "attachments",
    "kanban_upload_attachment": "attachments", "kanban_delete_attachment": "attachments",
    "kanban_home_channels": "notifications", "kanban_home_subscribe": "notifications",
    "kanban_home_unsubscribe": "notifications",
    # Bundled workflow-guide tools (guides feature branch): categorised here so
    # discovery covers them once merged; inert on their own.
    "kanban_guide_list": "guides", "kanban_guide_get": "guides",
}

@dataclass(frozen=True)
class ToolSpec:
    name: str
    read_only: bool
    destructive: bool
    idempotent: bool
    routes: tuple[tuple[str, str], ...]
    llm: bool = False


# Bulk-operation policy: which per-verb tools each bulk feature duplicates, resolved
# state-sensitively against the real Hermes bulk dispatch (plugins/kanban/dashboard/
# plugin_api.py: _STATUS_HANDLERS, _drag_to, _set_status_direct, _bulk_apply_one).
#
# Each target status maps to EVERY per-verb tool the bulk endpoint can invoke for it,
# depending on each task's current status at apply time:
#   ready:  blocked/scheduled -> unblock, review -> reopen_review, done/archived -> reopen,
#           running -> reclaim (the direct write ends the run), else move
#   todo:   review -> reopen_review, done/archived -> reopen, running -> reclaim, else move
#   triage: done/archived -> reopen, running -> reclaim, else move (the core never queries
#           the current status for triage, but the direct write still duplicates those verbs)
# BulkTaskBody carries no per-id expected-status guard, so strict mode cannot authorize from
# a pre-read without racing the dispatcher: it fails closed and requires ALL candidate verbs
# of the target status to be enabled. A companion API extension (an expected-status guard on
# BulkTaskBody) would allow narrower per-call authorization later.
_BULK_STATUS_TOOLS: dict[str, tuple[str, ...]] = {
    "done": ("kanban_complete",),
    "review": ("kanban_request_review",),
    "blocked": ("kanban_block",),
    "scheduled": ("kanban_schedule",),
    "triage": ("kanban_move", "kanban_reopen", "kanban_reclaim"),
    "todo": ("kanban_move", "kanban_reopen", "kanban_reopen_review", "kanban_reclaim"),
    "ready": ("kanban_move", "kanban_reopen", "kanban_reopen_review", "kanban_reclaim",
              "kanban_unblock"),
}
# result/summary/metadata are consumed only by the done (complete_task) and review
# (request_review) handlers, so their requirement resolves against the payload's own status
# — known at policy time, no race. Any other status (or archive precedence) makes the core
# ignore them; nothing is bypassed, so no verb is required.
_BULK_HANDOFF_VERBS = {"done": "kanban_complete", "review": "kanban_request_review"}
_BULK_FIELD_TOOLS: dict[str, tuple[str, ...]] = {
    "archive": ("kanban_archive",),
    "assignee": ("kanban_assign",),
    # core reassign_task(reclaim_first=True) -> reclaim_task + assign_task: the task-scoped
    # reclaim verb, not terminate (run-scoped — bulk never addresses a run id). Consumed only
    # when assignee is also set; otherwise the core ignores the flag.
    "reclaim_first": ("kanban_reclaim",),
    "priority": ("kanban_edit",),
    "model_override": ("kanban_edit",),
    "provider_override": ("kanban_edit",),
    "reasoning_effort": ("kanban_edit",),
    "clear_model_override": ("kanban_edit",),
    "clear_reasoning_effort": ("kanban_edit",),
}


def _bulk_policy_gaps(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """State-sensitive verb requirements implied by a bulk payload.

    Each gap is ``{"feature", "required": tuple[str, ...]}``; an empty ``required`` marks an
    unmapped (unknown) status, which callers report as a fail-closed violation. Shared by the
    strict and meta formatters so both enforce one policy.
    """
    gaps: list[dict[str, Any]] = []
    status = payload.get("status")
    archive = bool(payload.get("archive"))
    if status is not None and not archive:  # core precedence: archive skips the status verb
        gaps.append({"feature": f"status={status}",
                     "required": _BULK_STATUS_TOOLS.get(str(status), ())})
    for field, required in _BULK_FIELD_TOOLS.items():
        value = payload.get(field)
        if value is None or value is False:
            continue
        if field == "reclaim_first" and payload.get("assignee") is None:
            continue  # core consumes reclaim_first only inside the assignee branch
        gaps.append({"feature": field, "required": required})
    for field in ("result", "summary", "metadata"):
        if payload.get(field) is None or archive:
            continue  # the core ignores handoff fields without a done/review status
        consumer = _BULK_HANDOFF_VERBS.get(str(status) if status is not None else "")
        if consumer is not None:
            gaps.append({"feature": field, "required": (consumer,)})
    return gaps


def _bulk_policy_violations(payload: dict[str, Any], selected: Iterable[str]) -> list[str]:
    """Per-verb tools a bulk payload needs that are not in ``selected`` (strict mode)."""
    chosen = set(selected)
    violations: list[str] = []
    for gap in _bulk_policy_gaps(payload):
        required = gap["required"]
        if not required:
            violations.append(f"{gap['feature']} has no per-verb mapping — refused fail-closed")
            continue
        missing = [t for t in required if t not in chosen]
        if missing:
            violations.append(f"{gap['feature']} needs all of {', '.join(required)} "
                              f"(missing: {', '.join(missing)})")
    return violations


# Event tools exist only when an EventHub is configured. Keep the base catalogue
# stable for consumers that enumerate it, and merge optional categories at registration.
EVENT_TOOL_CATEGORIES = {"kanban_events_list": "events", "kanban_events_poll": "events",
                         **{name: "events" for name in ("kanban_callback_context_save",
                            "kanban_callback_context_get", "kanban_callback_context_list",
                            "kanban_callback_context_revoke")}}


# Meta-dispatch bulk policy: the per-verb tools each kanban_bulk_update feature stands in
# for, resolved state-sensitively against the real Hermes bulk dispatch (plugin_api.py
# _STATUS_HANDLERS/_drag_to/_set_status_direct/_bulk_apply_one), so a disabled verb cannot
# be reached through the bulk bypass. Typed mode keeps the documented upstream bypass; only
# kanban_call enforces this. Shares the state-sensitive table, _BULK_HANDOFF_VERBS and
# _bulk_policy_gaps with the strict bulk policy above — one policy, two report formats.

def _meta_bulk_violations(payload: dict[str, Any], selected: Iterable[str]) -> list[dict[str, Any]]:
    """Bulk features whose per-verb tools are not all in ``selected`` (meta dispatch only).

    Reported as ``{"feature", "disabled_tool"}`` dicts whose ``disabled_tool`` is the first
    missing per-verb tool for the feature; unknown statuses fail closed.
    """
    chosen = set(selected)
    violations: list[dict[str, Any]] = []
    for gap in _bulk_policy_gaps(payload):
        required = gap["required"]
        missing = [t for t in required if t not in chosen] if required else ["(no per-verb mapping)"]
        if missing:
            violations.append({"feature": gap["feature"], "disabled_tool": missing[0]})
    return violations


# --- tool selection ------------------------------------------------------------------

def _token_matches(token: str, name: str, spec: Optional[ToolSpec]) -> bool:
    if token == "@all":
        return spec is not None
    if token == "@core":
        return name in CORE_TOOLS
    if token == "@readonly":
        return spec is not None and spec.read_only
    return fnmatch.fnmatchcase(name, token)


def tool_selected(spec: ToolSpec, enabled: Iterable[str], disabled: Iterable[str]) -> bool:
    """Project the same selection policy onto a known tool before registration."""
    allow = [t.strip() for t in enabled if t.strip()]
    deny = [t.strip() for t in disabled if t.strip()]
    return (not allow or any(_token_matches(t, spec.name, spec) for t in allow)) and not any(
        _token_matches(t, spec.name, spec) for t in deny)


def _expand(tokens: Iterable[str], specs: dict[str, ToolSpec],
            universe: Optional[Iterable[str]] = None) -> set[str]:
    """Resolve selection tokens against ``specs``; globs match ``universe`` (specs plus, in
    discovery mode, the meta-tool names) so a deny rule naming a meta tool validates."""
    names = set(specs) if universe is None else set(universe)
    out: set[str] = set()
    for raw in tokens:
        tok = raw.strip()
        if not tok:
            continue
        if tok.startswith("@") and tok not in ("@all", "@core", "@readonly"):
            raise ValueError(f"unknown tool preset {tok!r} (use @all, @core or @readonly)")
        matched = {n for n in names if _token_matches(tok, n, specs.get(n))}
        if not matched and not tok.startswith("@"):
            raise ValueError(f"{tok!r} matches no tool")
        out |= matched
    return out


def select_tools(specs: dict[str, ToolSpec], enabled: Optional[Iterable[str]],
                 disabled: Optional[Iterable[str]]) -> set[str]:
    enabled = [t for t in (enabled or []) if t.strip()]
    chosen = _expand(enabled, specs) if enabled else set(specs)
    chosen -= _expand(disabled or [], specs)
    if not chosen:
        raise ValueError("tool selection is empty: check HERMES_KANBAN_TOOLS / HERMES_KANBAN_EXCLUDE_TOOLS")
    return chosen
