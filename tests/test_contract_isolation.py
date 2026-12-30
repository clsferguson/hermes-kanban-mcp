"""Fail-closed isolation regression for the contract-test sandbox.

Incident: the old ``real_app`` fixture imported ``hermes_cli.kanban_db`` before touching
the environment and overrode only ``HERMES_HOME``/``Path.home``, so the inherited worker
pins (``HERMES_KANBAN_DB`` pointing at the live DB, ``HERMES_KANBAN_BOARD``, the
``HERMES_DELEGATED_CHILD_CONTEXT`` fence marker) won resolution and contract runs created
and leaked production fixture cards (deletion was separate, authorized cleanup). These tests drive the fixture helpers directly against a
disposable synthetic decoy DB that stands in for the inherited 'live' pin — no production
database, no gateway, no live API. Same opt-in environment as ``tests/test_contract.py``
(``HERMES_AGENT_SRC`` + importable hermes-agent).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from tests.test_contract import (
    SandboxEscape,
    _build_contract_app,
    _require_sandboxed,
    _set_isolated_env,
)

pytestmark = pytest.mark.skipif(not os.environ.get("HERMES_AGENT_SRC"),
                                reason="HERMES_AGENT_SRC not set (contract test is opt-in)")

_IDENTITY_ENV_KEYS = (
    "HERMES_DELEGATED_CHILD_CONTEXT",
    "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK",
    "HERMES_KANBAN_GOAL_MODE", "HERMES_KANBAN_GOAL_MAX_TURNS",
)


def _seed_decoy(tmp_path: Path, monkeypatch) -> tuple[Path, bytes, int]:
    """Create the disposable synthetic decoy (the inherited 'live' pin) and snapshot it."""
    decoy_root = tmp_path / "decoy-root"
    decoy_db = decoy_root / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(decoy_root))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(decoy_db))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    for key in _IDENTITY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    import hermes_cli.kanban_db as kb
    kb.init_db()
    conn = sqlite3.connect(decoy_db)
    kb.create_task(conn, title="decoy-card")
    conn.commit()
    rows = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    conn.close()
    return decoy_db, decoy_db.read_bytes(), rows


def _simulate_worker_env(monkeypatch, tmp_path: Path, decoy_db: Path) -> Path:
    """Recreate the dispatched-worker inheritance that caused the incident."""
    live_root = tmp_path / "worker-live-root"
    (live_root / "profiles" / "developer").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(live_root / "profiles" / "developer"))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(decoy_db))                # inherited live pin
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")                 # inherited board pin
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(live_root / "kanban" / "workspaces"))
    monkeypatch.setenv("HERMES_KANBAN_ATTACHMENTS_ROOT", str(live_root / "kanban" / "attachments"))
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", str(live_root))  # fence marker
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")                 # worker identity
    return live_root


def test_escape_guard_fails_fast_when_path_escapes(tmp_path, monkeypatch):
    """Old fixture ordering (HERMES_HOME + Path.home only, pins inherited) must trip
    the fail-closed gate instead of silently writing to the live pin."""
    import hermes_cli.kanban_db as kb
    decoy_db, _, _ = _seed_decoy(tmp_path, monkeypatch)
    _simulate_worker_env(monkeypatch, tmp_path, decoy_db)
    home = tmp_path / "old-home" / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    assert Path(kb.kanban_db_path()).resolve() == decoy_db.resolve()
    with pytest.raises(SandboxEscape, match="escaped sandbox"):
        _require_sandboxed(kb, sandbox)


def test_isolated_build_writes_only_to_sandbox_and_leaves_decoy_unchanged(tmp_path, monkeypatch):
    import hermes_cli.kanban_db as kb
    pytest.importorskip("fastapi")
    decoy_db, before_bytes, before_rows = _seed_decoy(tmp_path, monkeypatch)
    _simulate_worker_env(monkeypatch, tmp_path, decoy_db)
    case = tmp_path / "case-a"
    app = _build_contract_app(case, monkeypatch)
    assert app is not None
    sandbox = (case / "sandbox").resolve()
    resolved = _require_sandboxed(kb, sandbox)
    conn = sqlite3.connect(resolved["db"])
    kb.create_task(conn, title="sandbox-card")
    conn.commit()
    sandbox_rows = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    conn.close()
    assert sandbox_rows == 1
    assert decoy_db.read_bytes() == before_bytes          # decoy bytes untouched
    conn2 = sqlite3.connect(decoy_db)
    assert conn2.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == before_rows
    conn2.close()


def test_explicit_board_resolution_stays_sandboxed(tmp_path, monkeypatch):
    import hermes_cli.kanban_db as kb
    sandbox = _set_isolated_env(monkeypatch, tmp_path, board="explicit-board").resolve()
    default_path = Path(kb.kanban_db_path()).resolve()
    explicit_path = Path(kb.kanban_db_path(board="other-board")).resolve()
    assert default_path.is_relative_to(sandbox)
    assert explicit_path.is_relative_to(sandbox)
    assert default_path == (sandbox / "kanban-root" / "kanban.db").resolve()


def test_repeated_builds_and_cleanup(tmp_path, monkeypatch):
    import hermes_cli.kanban_db as kb
    pytest.importorskip("fastapi")
    decoy_db, before_bytes, _ = _seed_decoy(tmp_path, monkeypatch)
    _simulate_worker_env(monkeypatch, tmp_path, decoy_db)
    for name in ("case-a", "case-b"):
        case = tmp_path / name
        app = _build_contract_app(case, monkeypatch)
        assert app is not None
        resolved = _require_sandboxed(kb, (case / "sandbox").resolve())
        assert resolved["db"].exists()
    assert decoy_db.read_bytes() == before_bytes
    live_root = tmp_path / "worker-live-root"
    assert not (live_root / "kanban.db").exists()         # nothing landed on the live root
