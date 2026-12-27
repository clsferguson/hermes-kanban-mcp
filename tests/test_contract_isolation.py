"""Regression: fail-closed sandbox guard for the contract-test fixture.

The contract fixture (``tests/test_contract.py::real_app``) must never resolve
a production Kanban path from a dispatched worker environment: inherited
``HERMES_KANBAN_DB``/board pins outrank ``HERMES_HOME``/``Path.home``, and a
``HERMES_DELEGATED_CHILD_CONTEXT`` marker fences every write. ``assert_disposable``
is exercised directly here so the isolation contract is proven in the locked
suite too (no hermes-agent required for the escape case).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_contract import assert_disposable


def test_guard_accepts_sandbox_path(tmp_path, monkeypatch):
    # The fixture drops the delegation marker before pinning its sandbox;
    # mirror that environment so the guard proves the positive case.
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    resolved = assert_disposable(tmp_path / "kanban.db", tmp_path)
    assert resolved == (tmp_path / "kanban.db").resolve()


def test_guard_rejects_escaped_path(tmp_path):
    escaped = tmp_path.parent / "elsewhere" / "kanban.db"
    with pytest.raises(AssertionError, match="escaped the sandbox"):
        assert_disposable(escaped, tmp_path)


def test_guard_rejects_fenced_path_under_worker_marker(tmp_path, monkeypatch):
    agent = pytest.importorskip("agent.delegation_context")
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", str(tmp_path))
    inner = tmp_path / "sub" / "kanban.db"
    inner.parent.mkdir()
    with pytest.raises(AssertionError, match="fenced"):
        assert_disposable(inner, tmp_path)
    # Sanity: the marker logic really fences this environment.
    assert agent.kanban_path_is_fenced(inner)