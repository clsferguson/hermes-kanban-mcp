#!/usr/bin/env python3
"""Synthetic Hermes Kanban backend for the container smoke (stdlib only).

Serves the dashboard plugin API shapes the packaged MCP server consumes
(``GET /board``, ``GET/POST/PATCH /tasks/...``, comments) over real HTTP with
the deployment bearer token, so the dev-release smoke can exercise the full
tool surface against deterministic synthetic data instead of an unreachable
``HERMES_URL``. Mirrors ``tests/fake_hermes.py`` (MockTransport) in wire shape;
this is the live-HTTP counterpart used inside the smoke container.

Seeded tasks: ``t_synth_blocked`` (blocked) and ``t_synth_todo`` (todo) —
enough for kanban_list/kanban_show/kanban_unblock assertions. Created tasks
land in triage, matching the real plugin's create path.

Usage:
    python3 scripts/ci_fake_hermes_http.py --port 9000 --token ***
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = "/api/plugins/kanban"
COLUMNS = ["triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done"]


def _seed() -> dict[str, dict]:
    base = {
        "id": "", "title": "", "body": None, "assignee": None, "status": "todo",
        "priority": 0, "created_by": "synthetic-seed", "created_at": 1_700_000_000,
        "started_at": None, "completed_at": None, "workspace_kind": "scratch",
        "workspace_path": None, "claim_lock": None, "claim_expires": None, "tenant": None,
        "block_kind": None, "scheduled_until": None, "idempotency_key": None,
        "age": {}, "latest_summary": None, "current_run_started_at": None,
    }
    blocked = {**base, "id": "t_synth_blocked", "title": "synthetic blocked task",
               "status": "blocked", "block_reason": "seeded for smoke"}
    todo = {**base, "id": "t_synth_todo", "title": "synthetic todo task", "status": "todo"}
    return {blocked["id"]: blocked, todo["id"]: todo}


class State:
    def __init__(self, token: str) -> None:
        self.token = token
        self.lock = threading.Lock()
        self.tasks = _seed()
        self.comments: dict[str, list[dict]] = {tid: [] for tid in self.tasks}
        self.events: dict[str, list[dict]] = {
            tid: [{"id": 1, "task_id": tid, "kind": "created", "payload": None,
                   "created_at": 1, "run_id": None}] for tid in self.tasks}
        self._n = len(self.tasks)


class Handler(BaseHTTPRequestHandler):
    state: State  # set by serve()

    def log_message(self, fmt: str, *args) -> None:  # quiet: the smoke prints its own trace
        pass

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {self.state.token}"

    def _body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return None
        try:
            return json.loads(self.rfile.read(length))
        except ValueError:
            return None

    def do_GET(self) -> None:
        if not self._authorized():
            return self._send(401, {"detail": "Unauthorized"})
        path = self.url_path()
        if path == f"{PREFIX}/board":
            return self._send(200, self._board())
        match = re.fullmatch(re.escape(PREFIX) + r"/tasks/([^/]+)", path)
        if match:
            tid = match.group(1)
            if tid not in self.state.tasks:
                return self._send(404, {"detail": f"task {tid} not found"})
            return self._send(200, {
                "task": self.state.tasks[tid],
                "comments": self.state.comments.get(tid, []),
                "events": self.state.events.get(tid, []),
                "attachments": [], "links": {"parents": [], "children": []},
                "link_tasks": [], "child_results": [], "runs": []})
        self._send(404, {"detail": "Not Found"})

    def do_POST(self) -> None:
        if not self._authorized():
            return self._send(401, {"detail": "Unauthorized"})
        path = self.url_path()
        body = self._body() or {}
        if path == f"{PREFIX}/tasks":
            title = (body.get("title") or "").strip()
            if not title:
                return self._send(400, {"detail": "title is required"})
            with self.state.lock:
                self.state._n += 1
                tid = f"t_synth_{self.state._n:04d}"
                task = {"id": tid, "title": title, "body": body.get("body"),
                        "assignee": body.get("assignee"), "status": "triage",
                        "priority": body.get("priority", 0), "created_by": "synthetic",
                        "created_at": 1_700_000_100 + self.state._n, "tenant": body.get("tenant")}
                self.state.tasks[tid] = task
                self.state.comments[tid] = []
                self.state.events[tid] = [{"id": 1, "task_id": tid, "kind": "created",
                                           "payload": None, "created_at": 1, "run_id": None}]
            return self._send(200, {"task": task})
        match = re.fullmatch(re.escape(PREFIX) + r"/tasks/([^/]+)/comments", path)
        if match:
            tid = match.group(1)
            if tid not in self.state.tasks:
                return self._send(404, {"detail": f"task {tid} not found"})
            text = (body.get("body") or "").strip()
            if not text:
                return self._send(400, {"detail": "body is required"})
            with self.state.lock:
                self.state.comments.setdefault(tid, []).append(
                    {"id": len(self.state.comments[tid]) + 1, "task_id": tid,
                     "author": body.get("author") or "host", "body": text, "created_at": 2})
            return self._send(200, {"ok": True})
        self._send(404, {"detail": "Not Found"})

    def do_PATCH(self) -> None:
        if not self._authorized():
            return self._send(401, {"detail": "Unauthorized"})
        match = re.fullmatch(re.escape(PREFIX) + r"/tasks/([^/]+)", self.url_path())
        if not match:
            return self._send(404, {"detail": "Not Found"})
        tid = match.group(1)
        body = self._body() or {}
        with self.state.lock:
            task = self.state.tasks.get(tid)
            if task is None:
                return self._send(404, {"detail": f"task {tid} not found"})
            status = body.get("status")
            if status == "ready" and task["status"] in ("blocked", "scheduled"):
                task["status"] = "ready"
            elif status is not None:
                task["status"] = status
            for key in ("title", "body", "priority", "result", "block_reason"):
                if body.get(key) is not None:
                    task[key] = body[key]
        return self._send(200, {"task": task})

    def url_path(self) -> str:
        return self.path.split("?", 1)[0]

    def _board(self) -> dict:
        cols = {name: [] for name in COLUMNS}
        for task in self.state.tasks.values():
            card = {**task, "link_counts": {"parents": 0, "children": 0},
                    "comment_count": len(self.state.comments.get(task["id"], [])),
                    "progress": None, "diagnostics": []}
            cols[task["status"] if task["status"] in cols else "todo"].append(card)
        return {"columns": [{"name": name, "tasks": value} for name, value in cols.items()],
                "tenants": [], "assignees": [], "latest_event_id": 0, "now": 0}


def serve(port: int, token: str) -> None:
    state = State(token)
    handler = type("BoundHandler", (Handler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    print(f"synthetic Hermes backend on 127.0.0.1:{port} "
          f"({len(state.tasks)} seeded tasks)", flush=True)
    server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--token", default="smoke-token")
    args = parser.parse_args(argv)
    serve(args.port, args.token)
    return 0


if __name__ == "__main__":
    sys.exit(main())