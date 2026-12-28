"""Contract test: hermes-kanban-mcp tools -> HermesClient -> the REAL hermes-agent Kanban router (in-process).

Opt-in. Needs hermes-agent importable (install it into a SEPARATE venv, see README) and
HERMES_AGENT_SRC pointing at the checkout. Mirrors the upstream fixture in
``tests/plugins/test_kanban_dashboard_plugin.py``: bare FastAPI app + router + temp HERMES_HOME.

Isolation contract (incident: an inherited worker pin made contract runs create and leak
production fixture cards). Every Hermes storage/config/board/workspace/log pin a dispatched worker
inherits is overridden BEFORE the first hermes_cli import, the shared Kanban root is pinned
into a unique per-test sandbox, and ``_require_sandboxed`` proves every resolved write target
lives inside that sandbox and is not delegation-fenced BEFORE ``init_db`` runs. HERMES_HOME
alone does not suffice: the ``HERMES_KANBAN_DB`` / ``HERMES_KANBAN_BOARD`` /
``HERMES_KANBAN_WORKSPACES_ROOT`` / ``HERMES_KANBAN_ATTACHMENTS_ROOT`` pins and the
``HERMES_DELEGATED_CHILD_CONTEXT`` marker all outrank it in ``hermes_cli.kanban_db``
resolution, and resolution reads the environment on every call (nothing is cached at import).
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

SRC = os.environ.get("HERMES_AGENT_SRC")
pytestmark = [pytest.mark.anyio,
              pytest.mark.skipif(not SRC, reason="HERMES_AGENT_SRC not set (contract test is opt-in)")]

# Worker/delegation identity keys (agent.delegation_context KANBAN_ENV_KEYS + the fence
# marker). Removing them lifts the write fence for the sandbox; the storage pins are
# overridden separately in _set_isolated_env.
_IDENTITY_ENV_KEYS = (
    "HERMES_DELEGATED_CHILD_CONTEXT",
    "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK",
    "HERMES_KANBAN_GOAL_MODE", "HERMES_KANBAN_GOAL_MAX_TURNS",
)


class SandboxEscape(RuntimeError):
    """A resolved write target left the unique temporary test sandbox (fail-closed)."""


def _set_isolated_env(monkeypatch, tmp_path: Path, *, board: str = "contract") -> Path:
    """Override EVERY inherited Hermes storage/config/board/workspace/log pin and return
    the unique sandbox root. Must run BEFORE any hermes_cli import/initialization."""
    sandbox = tmp_path / "sandbox"
    home = sandbox / "hermes-home"
    root = sandbox / "kanban-root"
    home.mkdir(parents=True)
    root.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))                     # profile home
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))              # shared Kanban root
    monkeypatch.setenv("HERMES_KANBAN_DB", str(root / "kanban.db"))  # inherited live DB pin
    monkeypatch.setenv("HERMES_KANBAN_BOARD", board)                 # inherited board pin
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(root / "kanban" / "workspaces"))
    monkeypatch.setenv("HERMES_KANBAN_ATTACHMENTS_ROOT", str(root / "kanban" / "attachments"))
    for key in _IDENTITY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return sandbox


def _require_sandboxed(kb, sandbox: Path) -> dict[str, Path]:
    """Fail-closed gate: resolve every write target, prove each lives inside the unique
    sandbox and is unfenced, and return the resolved map. Call BEFORE first init/write."""
    targets = {
        "db": kb.kanban_db_path(),
        "home": kb.kanban_home(),
        "boards_root": kb.boards_root(),
        "current_board": kb.current_board_path(),
        "workspaces": kb.workspaces_root(),
        "attachments": kb.attachments_root(),
    }
    root = Path(sandbox).resolve()
    resolved: dict[str, Path] = {}
    for name, raw in targets.items():
        path = Path(raw).expanduser().resolve()
        if not path.is_relative_to(root):
            raise SandboxEscape(
                f"contract write target {name!r} escaped sandbox: {path} not under {root}")
        resolved[name] = path
    from agent.delegation_context import kanban_path_is_fenced
    for name in ("db", "home", "workspaces", "attachments"):
        if kanban_path_is_fenced(resolved[name]):
            raise SandboxEscape(
                f"contract write target {name!r} is still delegation-fenced: {resolved[name]}")
    return resolved


def _build_contract_app(tmp_path: Path, monkeypatch, *, board: str = "contract"):
    """Isolated bare FastAPI app + Kanban router over a fresh sandbox board."""
    sandbox = _set_isolated_env(monkeypatch, tmp_path, board=board)
    kb = pytest.importorskip("hermes_cli.kanban_db")  # import AFTER the env is isolated
    fastapi = pytest.importorskip("fastapi")
    resolved = _require_sandboxed(kb, sandbox)
    used = Path(kb.init_db()).expanduser().resolve()
    if used != resolved["db"]:
        raise SandboxEscape(f"init_db used {used}, sandbox gate verified {resolved['db']}")
    if not used.exists():
        raise SandboxEscape(f"init_db did not create the sandbox DB at {used}")
    plugin_file = Path(SRC) / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_kanban_mcp_contract_kanban_plugin", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = fastapi.FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/kanban")
    return app


@pytest.fixture
def real_app(tmp_path, monkeypatch):
    return _build_contract_app(tmp_path, monkeypatch)


@pytest.fixture
async def real(real_app):
    import httpx
    from mcp import Client

    from hermes_kanban_mcp.client import HermesClient
    from hermes_kanban_mcp.server import build_server

    http = HermesClient("http://hermes.test", transport=httpx.ASGITransport(app=real_app))
    async with Client(build_server(http, default_author="contract")) as client:
        yield client, http
    await http.aclose()


async def _blocked_task(http, title="blocked one") -> str:
    tid = (await http.create_task({"title": title}))["task"]["id"]
    await http.patch_task(tid, {"status": "ready"})
    out = await http.patch_task(tid, {"status": "blocked", "block_reason": "needs a human"})
    assert out["task"]["status"] == "blocked", out
    return tid


async def test_create_lands_in_triage_and_show_reads_it(real):
    from tests.conftest import call
    client, _ = real
    err, out = await call(client, "kanban_create", {"title": "contract", "body": "b", "priority": 3})
    assert not err, out
    assert out["status"] == "triage"
    err, shown = await call(client, "kanban_show", {"task_id": out["task_id"]})
    assert not err and shown["task"]["title"] == "contract" and shown["task"]["status"] == "triage"


async def test_list_filters_against_real_board(real):
    from tests.conftest import call
    client, http = real
    await call(client, "kanban_create", {"title": "tri"})
    tid = await _blocked_task(http)
    _, out = await call(client, "kanban_list", {"status": "blocked"})
    assert [r["id"] for r in out["tasks"]] == [tid]
    _, out = await call(client, "kanban_list", {"status": "triage"})
    assert [r["title"] for r in out["tasks"]] == ["tri"]


async def test_list_archived_query_parses(real):
    from tests.conftest import call
    client, http = real
    tid = (await http.create_task({"title": "old"}))["task"]["id"]
    await http.patch_task(tid, {"status": "archived"})
    err, out = await call(client, "kanban_list", {"status": "archived"})
    assert not err and [r["id"] for r in out["tasks"]] == [tid]


async def test_unblock_real_blocked_task(real):
    from tests.conftest import call
    client, http = real
    tid = await _blocked_task(http)
    err, out = await call(client, "kanban_unblock", {"task_id": tid})
    assert not err, out
    assert out["previous_status"] == "blocked" and out["status"] == "ready"


async def test_unblock_refuses_triage_on_real_hermes(real):
    from tests.conftest import call
    client, _ = real
    _, created = await call(client, "kanban_create", {"title": "t"})
    err, text = await call(client, "kanban_unblock", {"task_id": created["task_id"]})
    assert err and "triage" in text


async def test_comment_roundtrip(real):
    from tests.conftest import call
    client, _ = real
    _, created = await call(client, "kanban_create", {"title": "t"})
    err, _ = await call(client, "kanban_comment", {"task_id": created["task_id"], "body": "hello"})
    assert not err
    _, shown = await call(client, "kanban_show", {"task_id": created["task_id"]})
    assert [(c["author"], c["body"]) for c in shown["comments"]] == [("contract", "hello")]


async def test_real_404_detail(real):
    from tests.conftest import call
    client, _ = real
    err, text = await call(client, "kanban_show", {"task_id": "t_does_not_exist"})
    assert err and "404" in text and "not found" in text


async def test_notify_subs_contract_on_real_router(real):
    """MCP kanban_notify_subs against the real notify-subs route: redacted bounded payload.
    Skips on a Hermes build without the route (the fallback is tested separately)."""
    import json
    import sys

    from tests.conftest import call
    client, _ = real
    mod = sys.modules["hermes_kanban_mcp_contract_kanban_plugin"]
    _, created = await call(client, "kanban_create", {"title": "subs"})
    tid = created["task_id"]
    with mod._board_conn(None) as (board, conn):
        mod.kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="SECRETCHAT",
                               thread_id=None, notifier_profile="contract",
                               chat_type="dm", delivery_mode="notify+wake",
                               delivery_metadata={"anchor": "***"})
    err, out = await call(client, "kanban_notify_subs", {"task_id": tid})
    assert not err, out
    if out.get("capability") == "partial":
        pytest.skip("Hermes build lacks the notify-subs route (fallback tested below)")
    assert out["count"] == 1 and out["task_id"] == tid
    row = out["subscriptions"][0]
    assert row["platform"] == "telegram" and row["delivery_mode"] == "notify+wake"
    assert row["chat_type"] == "dm" and row["notifier_profile"] == "contract"
    # add_notify_sub mirrors chat_type into metadata; "chat_type" is allowlisted and
    # crosses as a key, the arbitrary "anchor" key reduces to metadata_other_count=1.
    assert row["metadata_keys"] == ["chat_type"] and row["metadata_other_count"] == 1
    assert row["partial"] is False
    assert row["has_thread"] is False and row["has_user_id"] is False
    wire = json.dumps(out)
    assert "SECRETCHAT" not in wire and "SECRETVAL" not in wire


async def test_notify_subs_legacy_fallback_on_real_router(real):
    """On a build WITHOUT the route the tool must answer capability=partial from
    /home-channels and fabricate nothing. Skips when the route exists."""
    from tests.conftest import call
    client, _ = real
    _, created = await call(client, "kanban_create", {"title": "subs"})
    err, out = await call(client, "kanban_notify_subs", {"task_id": created["task_id"]})
    assert not err, out
    if out.get("capability") != "partial":
        pytest.skip("Hermes build has the notify-subs route (contract tested above)")
    assert out["info_partial"] is True
    assert all(r["partial"] is True and r["delivery_mode"] is None
               and r["notifier_profile"] is None for r in out["subscriptions"])
    assert "route" in out["note"] and "not verified" in out["note"]
