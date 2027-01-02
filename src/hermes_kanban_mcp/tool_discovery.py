"""Optional catalog-based MCP registration and validated dispatch."""
from __future__ import annotations

import difflib
import sys
from typing import Any, Iterable, Optional

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import ValidationError

from hermes_kanban_mcp.tool_policy import (
    DISCOVER_MAX_RESULTS, META_TOOL_NAMES, TOOL_CATEGORIES, EVENT_TOOL_CATEGORIES,
    ToolSpec, _expand,
    _meta_bulk_violations,
)


def register_meta_tools(mcp: MCPServer, specs: dict[str, ToolSpec],
                        catalog: dict[str, dict[str, Any]],
                        enabled: Optional[Iterable[str]],
                        disabled: Optional[Iterable[str]]) -> set[str]:
    """Register and filter the discovery surface; return selected typed names."""
    universe = set(specs) | set(META_TOOL_NAMES)
    deny_tokens = [t for t in (disabled or []) if t.strip()]
    allow_tokens = [t for t in (enabled or []) if t.strip()]
    denied = _expand(deny_tokens, specs, universe)
    typed_selected = (_expand(allow_tokens, specs, universe) if allow_tokens
                      else set(specs)) - denied
    if not typed_selected:
        raise ValueError("tool selection is empty: check HERMES_KANBAN_TOOLS / HERMES_KANBAN_EXCLUDE_TOOLS")
    catalog = {n: e for n, e in catalog.items() if n in typed_selected}
    policy_excluded = set(specs) - typed_selected
    categories = {**TOOL_CATEGORIES, **{
        name: category for name, category in EVENT_TOOL_CATEGORIES.items() if name in specs
    }}

    def _meta_error(message: str, **extra: Any) -> dict[str, Any]:
        return {"ok": False, "message": message, **extra}

    @mcp.tool(
        description=("Search the Kanban tool catalog by keyword and/or category. Returns matching tool "
                     "names, descriptions, input schemas and annotation hints. Invoke a tool with "
                     "kanban_call(tool=<name>, args=<arguments>). Typed mode exposes individual parameters directly; discovery mode requires the exact catalog schema. An empty query lists the categories."),
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                    idempotent_hint=True, open_world_hint=False),
    )
    async def kanban_discover(query: str = "", category: Optional[str] = None) -> dict[str, Any]:
        """Catalog lookup only; never touches the board, so it works before any Hermes call."""
        needle = (query or "").strip().lower()
        cat = (category or "").strip()
        names = sorted(catalog)
        if cat:
            valid = sorted(set(categories.values()))
            exact = [c for c in valid if c.lower() == cat.lower()]
            if not exact:
                return _meta_error(f"Unknown category '{cat}'.", error_type="unknown_category",
                                   valid_categories=valid)
            cat = exact[0]
            names = [n for n in names if categories[n] == cat]
        if not needle and not cat:
            index: dict[str, list[str]] = {}
            for n in names:
                index.setdefault(categories[n], []).append(n)
            return {"ok": True, "mode": "categories", "total": len(names),
                    "categories": {c: {"count": len(v), "tools": sorted(v)}
                                   for c, v in sorted(index.items())},
                    "hint": "Search with kanban_discover(query=<keyword>) or "
                            "kanban_discover(category=<group>) for input schemas."}
        matches: list[dict[str, Any]] = []
        for n in names:
            entry = catalog[n]
            description = entry["tool"].description or ""
            if needle and needle not in n.lower() and needle not in description.lower():
                continue
            ann = entry["tool"].annotations
            matches.append({"name": n, "category": categories[n], "description": description,
                            "input_schema": {**entry["tool"].parameters, "additionalProperties": False},
                            "annotations": (ann.model_dump(by_alias=True, exclude_none=True)
                                            if ann is not None else None)})
        capped = matches[:DISCOVER_MAX_RESULTS]
        return {"ok": True, "count": len(capped), "total_matching": len(matches),
                "truncated": len(matches) > DISCOVER_MAX_RESULTS, "tools": capped,
                "hint": "Invoke with kanban_call(tool=<name>, args={...}) using the tool's "
                        "input_schema fields."}

    @mcp.tool(
        description=("Run a catalogued Kanban tool by name. Args are validated against the tool's input "
                     "schema (see kanban_discover) before dispatch; unknown tool names return close "
                     "matches. kanban_bulk_update is checked against the tool policy so disabled "
                     "per-verb operations cannot be reached through the bulk bypass."),
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True,
                                    idempotent_hint=False, open_world_hint=False),
    )
    async def kanban_call(ctx: Context, tool: str, args: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        name = (tool or "").strip()
        entry = catalog.get(name)
        if entry is None:
            if name in policy_excluded:
                return _meta_error(f"Tool '{name}' is excluded by the current tool policy "
                                   "(HERMES_KANBAN_TOOLS / HERMES_KANBAN_EXCLUDE_TOOLS).",
                                   error_type="tool_not_allowed", tool=name)
            close = difflib.get_close_matches(name, sorted(catalog), n=5, cutoff=0.2)
            return _meta_error(f"Unknown tool '{name}'.", error_type="unknown_tool",
                               close_matches=close, known_tool_count=len(catalog))
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _meta_error("args must be a JSON object mapping the tool's parameter names to values.",
                               error_type="validation_error", tool=name)
        sdk_tool = entry["tool"]
        fields = sdk_tool.parameters.get("properties", {})
        unknown = sorted(set(args) - set(fields))
        if unknown:
            return _meta_error(f"Unknown arguments for '{name}'; inspect kanban_discover before retrying.",
                               error_type="validation_error", tool=name,
                               issues=[{"field": key, "error": "Unknown argument", "type": "extra_forbidden"}
                                       for key in unknown])
        try:
            validated = sdk_tool.fn_metadata.validate_arguments(dict(args))
        except ValidationError as exc:
            issues = [{"field": ".".join(str(part) for part in issue.get("loc", ())),
                       "error": issue.get("msg"), "type": issue.get("type")}
                      for issue in exc.errors()]
            return _meta_error(f"Arguments failed validation for '{name}'.",
                               error_type="validation_error", tool=name, issues=issues)
        if name == "kanban_bulk_update":
            violations = _meta_bulk_violations(validated, typed_selected)
            if violations:
                return _meta_error("Bulk update would bypass disabled per-verb tools.",
                                   error_type="bulk_policy", tool=name, violations=violations)
        try:
            if sdk_tool.context_kwarg is not None:
                validated[sdk_tool.context_kwarg] = ctx
            return await entry["fn"](**validated)
        except ToolError as exc:
            return _meta_error(str(exc), error_type="tool_error", tool=name)
        except Exception as exc:  # keep diagnostics, but the bearer token never appears in them
            return _meta_error(f"Unexpected {type(exc).__name__}: {exc}",
                               error_type=type(exc).__name__, tool=name)

    print(f"hermes-kanban-mcp: meta-tool mode active: exposing kanban_discover + kanban_call only "
          f"({len(catalog)} tools catalogued, {len(policy_excluded)} excluded by policy).",
          file=sys.stderr)
    mcp.kanban_catalog = catalog  # type: ignore[attr-defined]
    mcp.kanban_policy_excluded = policy_excluded  # type: ignore[attr-defined]
    # Meta names survive an allow list (like the npm pattern); only an explicit
    # deny — name or glob — removes them from the surface.
    for n in META_TOOL_NAMES:
        if n in denied:
            mcp.remove_tool(n)
    return typed_selected


class StrictToolArguments:
    """Reject unknown tool fields before SDK validation can silently drop them.

    Uses the SDK's public request middleware and generated tool signatures.
    No change to event RPCs, selection policy, or caller authorization.
    """
    def __init__(self, allowed: dict[str, set[str]]):
        self.allowed = allowed

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        if ctx.method == "tools/call" and isinstance(ctx.params, dict):
            name = ctx.params.get("name")
            args = ctx.params.get("arguments")
            if isinstance(name, str) and name in self.allowed and isinstance(args, dict):
                unknown = sorted(set(args) - self.allowed[name])
                if unknown:
                    # Only names, never supplied values, are reflected to the caller.
                    return CallToolResult(content=[TextContent(type="text", text=
                        f"Unknown arguments for {name}: {', '.join(unknown)}. Read the tool schema.")],
                        is_error=True)
        result = await call_next(ctx)
        if ctx.method == "tools/list" and isinstance(result, dict):
            for definition in result.get("tools", []):
                if isinstance(definition, dict) and definition.get("name") in self.allowed:
                    schema = definition.get("inputSchema")
                    if isinstance(schema, dict):
                        schema["additionalProperties"] = False
        return result
