"""In-memory stand-in for the Hermes Kanban dashboard API, served over httpx.MockTransport.

Shapes and status codes follow hermes-agent ``plugins/kanban/dashboard/plugin_api.py``:
- every /api/ route 401s without the session token (``auth_middleware``)
- ``GET /board`` -> ``{"columns": [{"name", "tasks"}], ...}``
- ``GET /tasks/{id}`` -> ``{"task", "comments", "events", ...}``; 404 ``{"detail": "task X not found"}``
- ``POST /tasks`` -> ``{"task": {...}}`` (+ optional ``warning``)
- ``POST /tasks/{id}/comments`` -> ``{"ok": true}``; 400 on blank body
- ``PATCH /tasks/{id}`` status=ready from blocked/scheduled -> unblock (todo while a parent is open);
  from review -> reopen; done/review/blocked/scheduled/archived/todo/triage set directly
- ``GET /home-channels`` -> ``{"home_channels": [{platform, chat_id, thread_id, name, subscribed}]}``
  (``subscribed`` computed for ``?task_id=`` from the seeded notify rows)
- ``GET /tasks/{id}/notify-subs`` -> the redacted bounded payload of hermes-agent's
  notification-subscription route; 404 ``task X not found`` for a missing task; with
  ``core_notify_route = False`` (an older core) 404 ``Not Found`` — the route is absent
- ``DELETE /tasks/{id}``, attachments (multipart upload, raw download), and every other route:
  recorded, answered with a canned ``{"ok": true, ...}`` echo of what was sent
"""

from __future__ import annotations

import json
from typing import Any, Optional

import httpx

COLUMNS = ["triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done"]
PREFIX = "/api/plugins/kanban"


class FakeHermes:
    def __init__(self, token: Optional[str] = "secret", mount: str = ""):
        self.token = token
        self.mount = mount.rstrip("/")
        self.tasks: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.open_parents: set[str] = set()  # task ids whose parents are not done
        self.requests: list[httpx.Request] = []
        self.create_warning: Optional[str] = None
        self.force_status: Optional[tuple[int, str]] = None
        self.attachments: dict[int, dict[str, Any]] = {}
        self.notify_subs: dict[str, list[dict[str, Any]]] = {}
        self.home_channels: list[dict[str, Any]] = []
        self.core_notify_route: bool = True  # False simulates an older core (route absent)
        self._n = 0

    # --- seeding ----------------------------------------------------------

    def add(self, title: str, status: str = "todo", **fields: Any) -> str:
        self._n += 1
        tid = fields.pop("id", f"t_{self._n:04d}")
        self.tasks[tid] = {
            "id": tid, "title": title, "body": None, "assignee": None, "status": status,
            "priority": 0, "created_by": "seed", "created_at": 1_700_000_000 + self._n,
            "started_at": None, "completed_at": None, "workspace_kind": "scratch",
            "workspace_path": None, "claim_lock": None, "claim_expires": None, "tenant": None,
            "block_kind": None, "scheduled_until": None, "idempotency_key": None,
            "age": {}, "latest_summary": None, "current_run_started_at": None, **fields}
        self.comments[tid] = []
        self.events[tid] = [{"id": 1, "task_id": tid, "kind": "created", "payload": None,
                             "created_at": 1, "run_id": None}]
        return tid

    def seed_home_channel(self, platform: str, chat_id: str, thread_id: str = "",
                          name: str = "Home") -> None:
        self.home_channels.append({"platform": platform, "chat_id": chat_id,
                                   "thread_id": thread_id, "name": name})

    def seed_notify_sub(self, task_id: str, *, platform: str = "telegram", chat_id: str = "C1",
                        thread_id: str = "", notifier_profile: Optional[str] = None,
                        delivery_mode: Optional[str] = None, chat_type: Optional[str] = None,
                        user_id: Optional[str] = None, delivery_metadata: Optional[dict[str, Any]] = None,
                        created_at: int = 1) -> None:
        metadata = dict(delivery_metadata or {})
        if chat_type:
            # The real add_notify_sub mirrors a supplied chat_type into the
            # metadata copy; the redacted view treats that copy as evidence.
            metadata["chat_type"] = chat_type
        self.notify_subs.setdefault(task_id, []).append({
            "task_id": task_id, "platform": platform, "chat_id": chat_id, "thread_id": thread_id,
            "notifier_profile": notifier_profile, "delivery_mode": delivery_mode,
            "chat_type": chat_type, "user_id": user_id,
            "delivery_metadata": metadata, "created_at": created_at})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def calls(self, method: str, path_suffix: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(path_suffix)]

    # --- routing ----------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.force_status:
            code, detail = self.force_status
            return httpx.Response(code, json={"detail": detail})
        if self.token and request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "Unauthorized"})
        path = request.url.path
        base = self.mount + PREFIX
        if not path.startswith(base):
            return httpx.Response(404, json={"detail": "Not Found"})
        parts = [p for p in path[len(base):].split("/") if p]
        ctype = request.headers.get("content-type", "")
        body = json.loads(request.content) if request.content and "json" in ctype else None
        m = request.method

        if m == "GET" and parts == ["board"]:
            return self._board(request)
        if m == "GET" and parts == ["home-channels"]:
            return self._home_channels(request)
        if m == "GET" and len(parts) == 3 and parts[0] == "tasks" and parts[2] == "notify-subs":
            if not self.core_notify_route:
                return httpx.Response(404, json={"detail": "Not Found"})  # older core: route absent
            tid = parts[1]
            if tid not in self.tasks:
                return httpx.Response(404, json={"detail": f"task {tid} not found"})
            return self._notify_subs(tid)
        if m == "POST" and parts == ["tasks"]:
            return self._create(body)
        if parts[:1] == ["tasks"] and len(parts) >= 2 and parts[1] != "bulk":
            tid = parts[1]
            if tid not in self.tasks:
                return httpx.Response(404, json={"detail": f"task {tid} not found"})
            if m == "GET" and len(parts) == 2:
                return self._show(tid)
            if m == "PATCH" and len(parts) == 2:
                return self._patch(tid, body)
            if m == "DELETE" and len(parts) == 2:
                del self.tasks[tid]
                return httpx.Response(200, json={"deleted": True, "task_id": tid})
            if m == "POST" and parts[2:] == ["comments"]:
                if not (body.get("body") or "").strip():
                    return httpx.Response(400, json={"detail": "body is required"})
                self.comments[tid].append({"id": len(self.comments[tid]) + 1, "task_id": tid,
                                           "author": body.get("author") or "host", "body": body["body"],
                                           "created_at": 2})
                return httpx.Response(200, json={"ok": True})
            if m == "POST" and parts[2:] == ["attachments"]:
                return self._upload(tid, request)
        if parts[:1] == ["attachments"] and len(parts) == 2 and m == "GET":
            att = self.attachments.get(int(parts[1]))
            if att is None:
                return httpx.Response(404, json={"detail": "attachment not found"})
            return httpx.Response(200, content=att["content"], headers={
                "content-type": att["content_type"],
                "content-disposition": f'attachment; filename="{att["filename"]}"'})
        # Everything else: echo what the tool sent so tests can assert on the request shape.
        return httpx.Response(200, json={"ok": True, "echo": {
            "method": m, "path": "/" + "/".join(parts), "params": dict(request.url.params), "json": body}})

    def _upload(self, tid: str, request: httpx.Request) -> httpx.Response:
        raw = request.content
        ctype = request.headers["content-type"]
        boundary = ctype.split("boundary=")[1].encode()
        fields: dict[str, Any] = {}
        for part in raw.split(b"--" + boundary):
            if b"\r\n\r\n" not in part:
                continue
            head, _, data = part.partition(b"\r\n\r\n")
            data = data[:-2] if data.endswith(b"\r\n") else data
            head_s = head.decode()
            name = head_s.split('name="')[1].split('"')[0]
            if 'filename="' in head_s:
                ptype = next((ln.split(":", 1)[1].strip() for ln in head_s.split("\r\n")
                              if ln.lower().startswith("content-type")), "application/octet-stream")
                fields["file"] = {"filename": head_s.split('filename="')[1].split('"')[0],
                                  "content": data, "content_type": ptype}
            else:
                fields[name] = data.decode()
        aid = len(self.attachments) + 1
        f = fields["file"]
        self.attachments[aid] = {**f, "task_id": tid, "uploaded_by": fields.get("uploaded_by")}
        return httpx.Response(200, json={"attachment": {
            "id": aid, "task_id": tid, "filename": f["filename"], "content_type": f["content_type"],
            "size": len(f["content"]), "uploaded_by": fields.get("uploaded_by")}})

    def _board(self, request: httpx.Request) -> httpx.Response:
        tenant = request.url.params.get("tenant")
        include_archived = request.url.params.get("include_archived") == "true"
        cols = {c: [] for c in COLUMNS}
        if include_archived:
            cols["archived"] = []
        for t in self.tasks.values():
            if tenant and t["tenant"] != tenant:
                continue
            if t["status"] == "archived" and not include_archived:
                continue
            card = {**t, "link_counts": {"parents": 0, "children": 0},
                    "comment_count": len(self.comments[t["id"]]), "progress": None,
                    "diagnostics": [{"kind": "noise"}]}
            cols[t["status"] if t["status"] in cols else "todo"].append(card)
        return httpx.Response(200, json={"columns": [{"name": n, "tasks": v} for n, v in cols.items()],
                                         "tenants": [], "assignees": [], "latest_event_id": 0, "now": 0})

    def _show(self, tid: str) -> httpx.Response:
        return httpx.Response(200, json={
            "task": self.tasks[tid], "comments": self.comments[tid], "events": self.events[tid],
            "attachments": [], "links": {"parents": [], "children": []}, "link_tasks": [],
            "child_results": [], "runs": []})

    @staticmethod
    def _home_key(sub: dict[str, Any]) -> tuple[str, str, str]:
        return (str(sub.get("platform") or ""), str(sub.get("chat_id") or ""),
                str(sub.get("thread_id") or ""))

    def _home_channels(self, request: httpx.Request) -> httpx.Response:
        tid = request.url.params.get("task_id")
        subscribed = {self._home_key(s) for s in self.notify_subs.get(tid, [])} if tid else set()
        homes = [{**h, "subscribed": self._home_key(h) in subscribed} for h in self.home_channels]
        return httpx.Response(200, json={"home_channels": homes})

    # Mirrors hermes-agent's KNOWN_NOTIFY_METADATA_KEYS: only these keys cross the wire;
    # anything else on a legacy row reduces to a bounded count, never a key name/value.
    _KNOWN_NOTIFY_METADATA_KEYS = frozenset({
        "chat_type", "thread_id", "parent_chat_id", "guild_id", "slack_team_id",
        "team_id", "scope_id", "hermes_profile", "direct_messages_topic_id",
        "telegram_dm_topic_reply_fallback", "telegram_reply_to_message_id",
    })

    @staticmethod
    def _safe_sub_epoch(value: Any) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return 0

    def _notify_subs(self, tid: str) -> httpx.Response:
        """Mirrors hermes-agent's redacted notify-subs payload (cap 50, allowlisted
        metadata keys, bounded other-count, deterministic sort, partial rows)."""
        subs = sorted(self.notify_subs.get(tid, []),
                      key=lambda s: (str(s.get("platform") or ""),
                                     self._safe_sub_epoch(s.get("created_at")),
                                     str(s.get("chat_id") or ""), str(s.get("thread_id") or "")))
        home_keys = {self._home_key(h) for h in self.home_channels}
        rows = []
        for s in subs[:50]:
            profile = s.get("notifier_profile") or None
            metadata = s.get("delivery_metadata") or {}
            evidenced = metadata.get("chat_type")
            # Mirrors the corrected core: chat_type is evidence-based (the
            # writer's metadata copy), never the stored 'dm' column default.
            chat_type = evidenced if isinstance(evidenced, str) and evidenced.strip() else None
            rows.append({
                "platform": str(s.get("platform") or ""),
                "delivery_mode": s.get("delivery_mode") or None,
                "chat_type": chat_type,
                "notifier_profile": profile,
                "matches_home": self._home_key(s) in home_keys,
                "has_thread": bool(s.get("thread_id")),
                "has_user_id": bool(s.get("user_id") or s.get("user_id_alt")),
                "metadata_keys": sorted(str(k) for k in metadata if str(k) in self._KNOWN_NOTIFY_METADATA_KEYS),
                "metadata_other_count": sum(1 for k in metadata if str(k) not in self._KNOWN_NOTIFY_METADATA_KEYS),
                "created_at": s.get("created_at"),
                "partial": not (profile and chat_type),
            })
        return httpx.Response(200, json={
            "task_id": tid, "board": None, "count": len(rows),
            "truncated": len(subs) > 50,
            "info_partial": any(r["partial"] for r in rows),
            "subscriptions": rows})

    def _create(self, body: dict[str, Any]) -> httpx.Response:
        if not (body.get("title") or "").strip():
            return httpx.Response(400, json={"detail": "title is required"})
        status = "triage" if body.get("triage") else ("ready" if body.get("assignee") else "todo")
        fields = {k: body[k] for k in ("body", "priority", "tenant", "idempotency_key", "assignee") if k in body}
        tid = self.add(body["title"], status=status, created_by="hermes-kanban-mcp", **fields)
        out: dict[str, Any] = {"task": self.tasks[tid]}
        if self.create_warning:
            out["warning"] = self.create_warning
        return httpx.Response(200, json=out)

    def _patch(self, tid: str, body: dict[str, Any]) -> httpx.Response:
        task = self.tasks[tid]
        s = body.get("status")
        if s == "ready":
            if task["status"] in ("blocked", "scheduled"):
                task["status"] = "todo" if tid in self.open_parents else "ready"
                self.events[tid].append({"id": 99, "task_id": tid, "kind": "unblocked", "payload": None,
                                         "created_at": 3, "run_id": None})
            elif task["status"] == "review":
                task["status"] = "todo" if tid in self.open_parents else "ready"  # reopen_review_task
            else:
                if tid in self.open_parents:
                    return httpx.Response(409, json={"detail": "Cannot move to 'ready': blocked by parent(s)"})
                task["status"] = "ready"  # real Hermes would also reclaim a running worker here
        elif s == "done" and tid in self.open_parents:
            return httpx.Response(409, json={"detail": f"cannot move {tid} to 'done': unsatisfied parent"})
        elif s == "blocked" and task["status"] not in ("running", "ready"):
            return httpx.Response(409, json={"detail": "status transition to 'blocked' not valid"})
        elif s is not None:
            task["status"] = s
        for k in ("title", "body", "priority", "result", "block_reason"):
            if body.get(k) is not None:
                task[k] = body[k]
        if s == "review" and body.get("assignee"):
            task["assignee"] = body["assignee"]
        task["_last_patch"] = body
        return httpx.Response(200, json={"task": task})
