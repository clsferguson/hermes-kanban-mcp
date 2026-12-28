"""The full-coverage tools added in v0.2: request shapes, status guards, attachments, tool selection."""

from __future__ import annotations

import base64
import json

import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.server import CORE_TOOLS, build_server, select_tools
from tests.conftest import call
from tests.fake_hermes import FakeHermes

pytestmark = pytest.mark.anyio


def last(hermes: FakeHermes, method: str, suffix: str = ""):
    reqs = hermes.calls(method, suffix)
    assert reqs, f"no {method} *{suffix} request"
    return reqs[-1]


def sent_json(req) -> dict:
    return json.loads(req.content)


def patches(hermes: FakeHermes) -> list:
    return hermes.calls("PATCH")


# --- tool selection ---------------------------------------------------------------------

def _specs():
    return build_server(HermesClient("http://x")).kanban_all_tool_specs


def test_select_presets_globs_and_excludes():
    specs = _specs()
    assert select_tools(specs, ["@core"], None) == set(CORE_TOOLS)
    ro = select_tools(specs, ["@readonly"], None)
    assert "kanban_list" in ro and "kanban_complete" not in ro and all(specs[n].read_only for n in ro)
    assert select_tools(specs, ["kanban_*attachment*"], None) == {
        "kanban_list_attachments", "kanban_get_attachment", "kanban_upload_attachment", "kanban_delete_attachment"}
    everything = select_tools(specs, None, None)
    assert len(everything) == len(specs)
    no_destroy = select_tools(specs, None, ["kanban_delete*", "kanban_complete"])
    assert "kanban_delete" not in no_destroy and "kanban_complete" not in no_destroy
    assert "kanban_list" in no_destroy


@pytest.mark.parametrize("enabled,disabled,msg", [
    (["kanban_nope"], None, "matches no tool"),
    (["@bogus"], None, "unknown tool preset"),
    (["@core"], ["@core"], "empty"),
])
def test_select_rejects_bad_input(enabled, disabled, msg):
    with pytest.raises(ValueError, match=msg):
        select_tools(_specs(), enabled, disabled)


async def test_server_only_lists_selected_tools(hermes):
    http = HermesClient("http://h", token="secret", transport=hermes.transport)
    server = build_server(http, enabled=["@core", "kanban_complete"])
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == set(CORE_TOOLS) | {"kanban_complete"}
        err, _ = await call(client, "kanban_delete", {"task_id": "x"})
        assert err


# --- create / edit / assign / delete ----------------------------------------------------

async def test_create_task_sends_full_payload(mcp_client, hermes):
    err, out = await call(mcp_client, "kanban_create_task", {
        "title": " Build it ", "assignee": "coder", "parents": ["t_1"], "skills": ["git"],
        "max_runtime_seconds": 600, "reasoning_effort": "high"})
    assert not err, out
    body = sent_json(last(hermes, "POST", "/tasks"))
    assert body["title"] == "Build it" and body["assignee"] == "coder" and body["triage"] is False
    assert body["parents"] == ["t_1"] and body["skills"] == ["git"] and body["max_runtime_seconds"] == 600
    assert "model_override" not in body  # unset fields are not sent
    assert out["status"] == "ready"


async def test_edit_patches_only_given_fields(mcp_client, hermes):
    tid = hermes.add("old")
    err, out = await call(mcp_client, "kanban_edit", {"task_id": tid, "title": "new", "clear_model_override": True})
    assert not err, out
    assert sent_json(last(hermes, "PATCH")) == {"title": "new", "clear_model_override": True}
    assert hermes.tasks[tid]["title"] == "new"


@pytest.mark.parametrize("args,msg", [({}, "nothing to change"), ({"title": "  "}, "title cannot be empty")])
async def test_edit_validation(mcp_client, hermes, args, msg):
    tid = hermes.add("x")
    err, text = await call(mcp_client, "kanban_edit", {"task_id": tid, **args})
    assert err and msg in text and not patches(hermes)


async def test_assign_uses_reassign_without_reclaim(mcp_client, hermes):
    tid = hermes.add("x")
    err, _ = await call(mcp_client, "kanban_assign", {"task_id": tid, "profile": "coder", "reason": "fit"})
    assert not err
    req = last(hermes, "POST", "/reassign")
    assert sent_json(req) == {"profile": "coder", "reclaim_first": False, "reason": "fit"}


async def test_delete(mcp_client, hermes):
    tid = hermes.add("x")
    err, out = await call(mcp_client, "kanban_delete", {"task_id": tid})
    assert not err and out["deleted"] is True and tid not in hermes.tasks


# --- status verbs -----------------------------------------------------------------------

async def test_complete_sends_handoff_fields(mcp_client, hermes):
    tid = hermes.add("x", "running")
    err, out = await call(mcp_client, "kanban_complete", {"task_id": tid, "result": "r", "summary": "s",
                                                          "metadata": {"pr": 7}})
    assert not err, out
    assert sent_json(last(hermes, "PATCH")) == {"status": "done", "result": "r", "summary": "s", "metadata": {"pr": 7}}
    assert out["previous_status"] == "running" and out["status"] == "done"


async def test_complete_surfaces_open_parent_conflict(mcp_client, hermes):
    tid = hermes.add("x", "running")
    hermes.open_parents.add(tid)
    err, text = await call(mcp_client, "kanban_complete", {"task_id": tid})
    assert err and "409" in text and "unsatisfied parent" in text


async def test_request_review_routes_to_reviewer(mcp_client, hermes):
    tid = hermes.add("x", "ready", assignee="coder")
    err, out = await call(mcp_client, "kanban_request_review", {"task_id": tid, "reviewer": "reviewer",
                                                                "summary": "check auth"})
    assert not err, out
    assert sent_json(last(hermes, "PATCH")) == {"status": "review", "summary": "check auth", "assignee": "reviewer"}
    assert out["status"] == "review"


async def test_reopen_review_from_review(mcp_client, hermes):
    tid = hermes.add("x", "review")
    err, out = await call(mcp_client, "kanban_reopen_review", {"task_id": tid})
    assert not err and out["status"] == "ready" and out["previous_status"] == "review"


@pytest.mark.parametrize("status", ["running", "ready", "done", "blocked", "triage"])
async def test_reopen_review_refuses_other_statuses(mcp_client, hermes, status):
    tid = hermes.add("x", status)
    err, text = await call(mcp_client, "kanban_reopen_review", {"task_id": tid})
    assert err and "not in review" in text and not patches(hermes)


async def test_block_and_schedule_send_reason(mcp_client, hermes):
    a = hermes.add("a", "ready")
    b = hermes.add("b", "todo")
    err, out = await call(mcp_client, "kanban_block", {"task_id": a, "reason": "needs creds"})
    assert not err and out["status"] == "blocked"
    assert sent_json(last(hermes, "PATCH")) == {"status": "blocked", "block_reason": "needs creds"}
    err, out = await call(mcp_client, "kanban_schedule", {"task_id": b, "reason": "after release"})
    assert not err and out["status"] == "scheduled"


async def test_block_conflict_is_surfaced(mcp_client, hermes):
    tid = hermes.add("x", "triage")
    err, text = await call(mcp_client, "kanban_block", {"task_id": tid})
    assert err and "409" in text


@pytest.mark.parametrize("status,hint", [("running", "kanban_reclaim"), ("review", "kanban_reopen_review")])
async def test_move_refuses_running_and_review(mcp_client, hermes, status, hint):
    tid = hermes.add("x", status)
    err, text = await call(mcp_client, "kanban_move", {"task_id": tid, "to": "todo"})
    assert err and hint in text and not patches(hermes)


@pytest.mark.parametrize("status", ["done", "archived"])
async def test_move_refuses_finished_work(mcp_client, hermes, status):
    tid = hermes.add("x", status)
    err, text = await call(mcp_client, "kanban_move", {"task_id": tid, "to": "todo"})
    assert err and "kanban_reopen" in text and not patches(hermes)


@pytest.mark.parametrize("status", ["done", "archived"])
async def test_reopen_finished_work(mcp_client, hermes, status):
    tid = hermes.add("x", status)
    err, out = await call(mcp_client, "kanban_reopen", {"task_id": tid})
    assert not err, out
    assert sent_json(last(hermes, "PATCH")) == {"status": "todo"}
    assert out["previous_status"] == status and out["status"] == "todo"


@pytest.mark.parametrize("status", ["triage", "todo", "ready", "running", "blocked", "review"])
async def test_reopen_refuses_open_work(mcp_client, hermes, status):
    tid = hermes.add("x", status)
    err, text = await call(mcp_client, "kanban_reopen", {"task_id": tid, "to": "ready"})
    assert err and "not done or archived" in text and not patches(hermes)


@pytest.mark.parametrize("tool", ["kanban_block", "kanban_schedule", "kanban_request_review"])
async def test_run_ending_verbs_refuse_running(mcp_client, hermes, tool):
    tid = hermes.add("x", "running")
    err, text = await call(mcp_client, tool, {"task_id": tid})
    assert err and "kanban_reclaim" in text and not patches(hermes)


async def test_move_promotes_triage(mcp_client, hermes):
    tid = hermes.add("x", "triage")
    err, out = await call(mcp_client, "kanban_move", {"task_id": tid, "to": "todo"})
    assert not err and out["status"] == "todo" and out["previous_status"] == "triage"


async def test_move_rejects_unknown_target(mcp_client, hermes):
    tid = hermes.add("x", "triage")
    err, _ = await call(mcp_client, "kanban_move", {"task_id": tid, "to": "done"})
    assert err and not patches(hermes)


async def test_archive(mcp_client, hermes):
    tid = hermes.add("x", "done")
    err, out = await call(mcp_client, "kanban_archive", {"task_id": tid})
    assert not err and out["status"] == "archived"


async def test_bulk_update_payload_and_validation(mcp_client, hermes):
    err, _ = await call(mcp_client, "kanban_bulk_update", {"ids": ["a", "b"], "priority": 3, "archive": True})
    assert not err
    assert sent_json(last(hermes, "POST", "/tasks/bulk")) == {"ids": ["a", "b"], "priority": 3, "archive": True}
    err, text = await call(mcp_client, "kanban_bulk_update", {"ids": ["a"]})
    assert err and "nothing to change" in text


# --- links, workers, runs, dispatch, reads ------------------------------------------------

async def test_link_and_unlink(mcp_client, hermes):
    err, _ = await call(mcp_client, "kanban_link", {"parent_id": "p", "child_id": "c"})
    assert not err and sent_json(last(hermes, "POST", "/links")) == {"parent_id": "p", "child_id": "c"}
    err, _ = await call(mcp_client, "kanban_unlink", {"parent_id": "p", "child_id": "c"})
    req = last(hermes, "DELETE", "/links")
    assert not err and req.url.params["parent_id"] == "p" and req.url.params["child_id"] == "c"


@pytest.mark.parametrize("tool,args,method,path,params,body", [
    ("kanban_reclaim", {"task_id": "T", "reason": "stuck"}, "POST", "/tasks/T/reclaim", {}, {"reason": "stuck"}),
    ("kanban_active_workers", {}, "GET", "/workers/active", {}, None),
    ("kanban_get_run", {"run_id": 4}, "GET", "/runs/4", {}, None),
    ("kanban_inspect_run", {"run_id": 4}, "GET", "/runs/4/inspect", {}, None),
    ("kanban_terminate_run", {"run_id": 4}, "POST", "/runs/4/terminate", {}, {}),
    ("kanban_task_log", {"task_id": "T", "tail": 500}, "GET", "/tasks/T/log", {"tail": "500"}, None),
    ("kanban_dispatch", {"dry_run": True, "max_spawn": 2}, "POST", "/dispatch", {"dry_run": "true", "max": "2"}, None),
    ("kanban_stats", {}, "GET", "/stats", {}, None),
    ("kanban_assignees", {}, "GET", "/assignees", {}, None),
    ("kanban_diagnostics", {"severity": "error"}, "GET", "/diagnostics", {"severity": "error"}, None),
    ("kanban_list_attachments", {"task_id": "T"}, "GET", "/tasks/T/attachments", {}, None),
    ("kanban_delete_attachment", {"attachment_id": 9}, "DELETE", "/attachments/9", {}, None),
    ("kanban_home_channels", {"task_id": "T"}, "GET", "/home-channels", {"task_id": "T"}, None),
    ("kanban_home_subscribe", {"task_id": "T", "platform": "telegram"}, "POST",
     "/tasks/T/home-subscribe/telegram", {}, None),
    ("kanban_home_unsubscribe", {"task_id": "T", "platform": "telegram"}, "DELETE",
     "/tasks/T/home-subscribe/telegram", {}, None),
    ("kanban_notify_subs", {"task_id": "T"}, "GET", "/tasks/T/notify-subs", {}, None),
])
async def test_simple_routes(tool, args, method, path, params, body):
    hermes = FakeHermes(token="secret")
    hermes.add("t", id="T")
    # Task-scoped tools that the stateful fake answers itself are covered elsewhere; here, the
    # echo tells us exactly what was sent.
    http = HermesClient("http://h", token="secret", transport=hermes.transport, default_board="eng")
    async with Client(build_server(http)) as client:
        err, out = await call(client, tool, args)
    assert not err, out
    req = hermes.requests[-1]
    assert req.method == method and req.url.path.endswith("/api/plugins/kanban" + path)
    got = dict(req.url.params)
    assert got.pop("board") == "eng"  # board-scoped routes carry the default board
    assert got == params
    if body is not None:
        assert json.loads(req.content or b"{}") == body


@pytest.mark.parametrize("tool,args,method,path,params,body", [
    ("kanban_workflow", {}, "GET", "/workflow", {}, None),
    ("kanban_config", {}, "GET", "/config", {}, None),
    ("kanban_model_options", {}, "GET", "/model-options", {}, None),
    ("kanban_projects", {}, "GET", "/projects", {}, None),
    ("kanban_list_boards", {"include_archived": True}, "GET", "/boards", {"include_archived": "true"}, None),
    ("kanban_list_profiles", {}, "GET", "/profiles", {}, None),
    ("kanban_get_orchestration", {}, "GET", "/orchestration", {}, None),
    ("kanban_estimate", {"title": "draft", "body": "b"}, "POST", "/estimate", {}, {"title": "draft", "body": "b"}),
])
async def test_unscoped_routes_never_send_board(tool, args, method, path, params, body):
    hermes = FakeHermes(token="secret")
    http = HermesClient("http://h", token="secret", transport=hermes.transport, default_board="eng")
    async with Client(build_server(http)) as client:
        err, out = await call(client, tool, args)
    assert not err, out
    req = hermes.requests[-1]
    assert req.method == method and req.url.path.endswith("/api/plugins/kanban" + path)
    assert dict(req.url.params) == params
    if body is not None:
        assert json.loads(req.content) == body


async def test_path_segments_are_encoded(mcp_client, hermes):
    await call(mcp_client, "kanban_home_subscribe", {"task_id": "../board", "platform": "a/b"})
    assert hermes.requests[-1].url.raw_path.endswith(b"/tasks/..%2Fboard/home-subscribe/a%2Fb")


# --- auxiliary-LLM tools get the long timeout --------------------------------------------

@pytest.mark.parametrize("tool,args", [
    ("kanban_specify", {"task_id": "T"}),
    ("kanban_decompose", {"task_id": "T"}),
    ("kanban_estimate", {"task_id": "T"}),
])
async def test_llm_tools_use_llm_timeout(tool, args):
    hermes = FakeHermes(token="secret")
    hermes.add("t", id="T")
    http = HermesClient("http://h", token="secret", transport=hermes.transport, timeout=5)
    async with Client(build_server(http, llm_timeout=321, default_author="me")) as client:
        err, out = await call(client, tool, args)
    assert not err, out
    req = hermes.requests[-1]
    assert req.extensions["timeout"]["read"] == 321
    if tool in ("kanban_specify", "kanban_decompose"):
        assert json.loads(req.content) == {"author": "me"}


async def test_normal_tools_keep_default_timeout(mcp_client, hermes):
    await call(mcp_client, "kanban_stats")
    assert hermes.requests[-1].extensions["timeout"]["read"] == 30


async def test_estimate_needs_task_or_title(mcp_client, hermes):
    err, text = await call(mcp_client, "kanban_estimate", {})
    assert err and "title" in text and not hermes.requests


# --- attachments ------------------------------------------------------------------------

async def test_text_attachment_roundtrip(mcp_client, hermes):
    tid = hermes.add("x")
    err, out = await call(mcp_client, "kanban_upload_attachment",
                          {"task_id": tid, "filename": "notes.md", "text": "# hi\nthere", "content_type": "text/markdown"})
    assert not err, out
    att = out["attachment"]
    assert att["filename"] == "notes.md" and att["uploaded_by"] == "test-agent"
    err, out = await call(mcp_client, "kanban_get_attachment", {"attachment_id": att["id"]})
    assert not err, out
    assert out["text"] == "# hi\nthere" and out["truncated"] is False and out["filename"] == "notes.md"


async def test_binary_attachment_roundtrip_and_cap(mcp_client, hermes):
    tid = hermes.add("x")
    blob = bytes(range(256)) * 4
    err, out = await call(mcp_client, "kanban_upload_attachment", {
        "task_id": tid, "filename": "b.bin", "content_base64": base64.b64encode(blob).decode(),
        "content_type": "application/octet-stream"})
    assert not err, out
    aid = out["attachment"]["id"]
    err, out = await call(mcp_client, "kanban_get_attachment", {"attachment_id": aid})
    assert not err and base64.b64decode(out["content_base64"]) == blob and "text" not in out
    err, text = await call(mcp_client, "kanban_get_attachment", {"attachment_id": aid, "max_bytes": 10})
    assert err and "over max_bytes" in text


async def test_text_attachment_truncates(mcp_client, hermes):
    tid = hermes.add("x")
    _, out = await call(mcp_client, "kanban_upload_attachment", {"task_id": tid, "filename": "a.txt", "text": "x" * 100})
    err, out = await call(mcp_client, "kanban_get_attachment", {"attachment_id": out["attachment"]["id"], "max_bytes": 10})
    assert not err and out["text"] == "x" * 10 and out["truncated"] is True and out["size"] == 100


@pytest.mark.parametrize("args,msg", [
    ({}, "exactly one"),
    ({"text": "a", "content_base64": "YQ=="}, "exactly one"),
    ({"content_base64": "not base64!"}, "not valid base64"),
])
async def test_upload_validation(mcp_client, hermes, args, msg):
    tid = hermes.add("x")
    err, text = await call(mcp_client, "kanban_upload_attachment", {"task_id": tid, "filename": "f", **args})
    assert err and msg in text and not hermes.calls("POST")


async def test_missing_attachment_404(mcp_client, hermes):
    err, text = await call(mcp_client, "kanban_get_attachment", {"attachment_id": 77})
    assert err and "404" in text


# --- kanban_notify_subs (messaging subscription inspection) ---------------------------------

async def test_notify_subs_route_and_board_param(mcp_client, hermes):
    hermes.add("t", id="T")
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": "T", "board": "eng"})
    assert not err, out
    req = last(hermes, "GET", "/tasks/T/notify-subs")
    assert req.url.params["board"] == "eng"
    assert out["count"] == 0 and out["subscriptions"] == [] and out["info_partial"] is False


async def test_notify_subs_default_board_scoping(hermes):
    hermes.add("t", id="T")
    http = HermesClient("http://h", token="secret", transport=hermes.transport, default_board="eng")
    async with Client(build_server(http)) as client:
        err, out = await call(client, "kanban_notify_subs", {"task_id": "T"})
    assert not err, out
    assert last(hermes, "GET", "/tasks/T/notify-subs").url.params["board"] == "eng"


async def test_notify_subs_redacted_full_payload(mcp_client, hermes):
    tid = hermes.add("t", id="T")
    hermes.seed_home_channel("telegram", "HOMEC1", "")
    hermes.seed_notify_sub(tid, platform="telegram", chat_id="HOMEC1", thread_id="",
                           notifier_profile="dev", delivery_mode="notify+wake", chat_type="dm",
                           delivery_metadata={"scope_id": "S1", "anchor": "***"}, created_at=11)
    hermes.seed_notify_sub(tid, platform="discord", chat_id="SECRETCHAT", thread_id="SECRETTHREAD",
                           notifier_profile="ops", delivery_mode="wake", chat_type="channel",
                           user_id="SECRETUSER", created_at=12)
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": tid})
    assert not err, out
    assert out["count"] == 2 and out["truncated"] is False and out["info_partial"] is False
    # Deterministic order is (platform, created_at, chat_id, thread_id) like the real core:
    # select rows by platform, not position.
    rows = {r["platform"]: r for r in out["subscriptions"]}
    home_row, extra_row = rows["telegram"], rows["discord"]
    assert home_row["matches_home"] is True and home_row["partial"] is False
    assert home_row["delivery_mode"] == "notify+wake" and home_row["chat_type"] == "dm"
    assert home_row["notifier_profile"] == "dev" and home_row["created_at"] == 11
    assert extra_row["matches_home"] is False and extra_row["has_thread"] is True
    assert extra_row["has_user_id"] is True
    # The writer mirrors a supplied chat_type into metadata: allowlisted keys
    # cross ("chat_type", "scope_id"); "anchor" reduces to the bounded count.
    assert home_row["metadata_keys"] == ["chat_type", "scope_id"] and home_row["metadata_other_count"] == 1
    wire = json.dumps(out)
    for secret in ("HOMEC1", "SECRETCHAT", "SECRETTHREAD", "SECRETUSER", "SECRETVALUE",
                   "anchor", "S1"):
        assert secret not in wire
    assert set(home_row) == {"platform", "delivery_mode", "chat_type", "notifier_profile",
                             "matches_home", "has_thread", "has_user_id", "metadata_keys",
                             "metadata_other_count", "created_at", "partial"}


async def test_notify_subs_implicit_default_is_not_evidence(mcp_client, hermes):
    """FakeHermes mirrors the corrected core contract: an owner-stamped row with
    no caller chat type reports null chat_type + partial (the stored 'dm' column
    default is not evidence); an explicitly supplied type is verified."""
    tid = hermes.add("t", id="T")
    hermes.seed_notify_sub(tid, platform="telegram", chat_id="C-IMP", notifier_profile="dev",
                           created_at=21)
    hermes.seed_notify_sub(tid, platform="telegram", chat_id="C-EXP", notifier_profile="dev",
                           chat_type="dm", created_at=22)
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": tid})
    assert not err, out
    by_created = {r["created_at"]: r for r in out["subscriptions"]}
    imp, exp = by_created[21], by_created[22]
    assert imp["chat_type"] is None and imp["partial"] is True
    assert imp["metadata_keys"] == []
    assert exp["chat_type"] == "dm" and exp["partial"] is False
    assert exp["metadata_keys"] == ["chat_type"]
    assert out["info_partial"] is True


async def test_notify_subs_metadata_allowlist_collapses_unknown_keys(mcp_client, hermes):
    """Only allowlisted metadata keys cross the wire; arbitrary legacy keys reduce to a
    bounded count with no key names or values (hermes-agent KNOWN_NOTIFY_METADATA_KEYS)."""
    tid = hermes.add("t", id="T")
    hermes.seed_notify_sub(tid, platform="telegram", chat_id="C1", thread_id="",
                           notifier_profile="dev", chat_type="dm", delivery_mode="notify",
                           delivery_metadata={"anchor": "***", "legacy_blob": "***", "scope_id": "S1"})
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": tid})
    assert not err, out
    row = out["subscriptions"][0]
    # The mirrored chat_type evidence key is allowlisted alongside scope_id.
    assert row["metadata_keys"] == ["chat_type", "scope_id"] and row["metadata_other_count"] == 2
    wire = json.dumps(out)
    assert "anchor" not in wire and "legacy_blob" not in wire and "SECRETVALUE" not in wire


async def test_notify_subs_partial_row_not_fabricated(mcp_client, hermes):
    tid = hermes.add("t", id="T")
    hermes.seed_notify_sub(tid, platform="telegram", chat_id="C1", thread_id="",
                           notifier_profile=None, chat_type=None, delivery_mode=None)
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": tid})
    assert not err, out
    row = out["subscriptions"][0]
    assert row["partial"] is True and out["info_partial"] is True
    assert row["delivery_mode"] is None and row["chat_type"] is None and row["notifier_profile"] is None


async def test_notify_subs_missing_task_no_fallback(mcp_client, hermes):
    err, text = await call(mcp_client, "kanban_notify_subs", {"task_id": "NOPE"})
    assert err and "404" in text and "task NOPE not found" in text
    assert not hermes.calls("GET", "/home-channels")  # task-not-found must not fall back


async def test_notify_subs_legacy_core_fallback(mcp_client, hermes):
    tid = hermes.add("t", id="T")
    hermes.core_notify_route = False
    hermes.seed_home_channel("telegram", "HOMEC1", "")
    hermes.seed_notify_sub(tid, platform="telegram", chat_id="HOMEC1", thread_id="",
                           notifier_profile="dev", delivery_mode="notify+wake", chat_type="dm")
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": tid})
    assert not err, out
    assert out["capability"] == "partial" and out["info_partial"] is True
    assert out["count"] == 1
    row = out["subscriptions"][0]
    assert row["platform"] == "telegram" and row["subscribed"] is True and row["matches_home"] is True
    # nothing fabricated: mode/profile/type/ids stay unknown
    assert row["delivery_mode"] is None and row["chat_type"] is None
    assert row["notifier_profile"] is None and row["partial"] is True
    assert row["has_thread"] is None and row["has_user_id"] is None
    assert row["metadata_keys"] is None and row["metadata_other_count"] is None
    assert "HOMEC1" not in json.dumps(out)
    fb = last(hermes, "GET", "/home-channels")
    assert fb.url.params["task_id"] == tid
    assert "route" in out["note"] and "not verified" in out["note"]


async def test_notify_subs_legacy_fallback_missing_task_not_masked(mcp_client, hermes):
    hermes.core_notify_route = False
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": "NOPE"})
    assert not err, out
    assert out["capability"] == "partial"
    assert out["count"] == 0 and all(r["subscribed"] is False for r in out["subscriptions"])


async def test_notify_subs_truncation(mcp_client, hermes):
    tid = hermes.add("t", id="T")
    for i in range(60):
        hermes.seed_notify_sub(tid, platform="telegram", chat_id=f"C{i}", thread_id="",
                               notifier_profile="dev", chat_type="dm", delivery_mode="notify")
    err, out = await call(mcp_client, "kanban_notify_subs", {"task_id": tid})
    assert not err, out
    assert out["count"] == 50 and out["truncated"] is True


async def test_notify_subs_seg_encoding(mcp_client, hermes):
    hermes.add("t", id="T")
    await call(mcp_client, "kanban_notify_subs", {"task_id": "../board"})
    assert last(hermes, "GET").url.raw_path.endswith(b"/tasks/..%2Fboard/notify-subs")


async def test_notify_subs_auth_error_propagates(hermes):
    tid = hermes.add("t", id="T")
    http = HermesClient("http://h", transport=hermes.transport)  # no token -> fake 401s
    async with Client(build_server(http)) as client:
        err, text = await call(client, "kanban_notify_subs", {"task_id": tid})
    assert err and "401" in text


async def test_notify_subs_selection_policy(hermes):
    http = HermesClient("http://h", token="secret", transport=hermes.transport)
    server = build_server(http, disabled=["kanban_notify*"])
    async with Client(server) as client:
        assert "kanban_notify_subs" not in {t.name for t in (await client.list_tools()).tools}
    server = build_server(http, enabled=["@readonly"])
    async with Client(server) as client:
        assert "kanban_notify_subs" in {t.name for t in (await client.list_tools()).tools}
