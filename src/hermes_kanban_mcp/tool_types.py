"""Shared schema annotations and payload utilities for tool groups."""
from __future__ import annotations
from typing import Annotated, Any, Optional

from pydantic import Field

BoardArg = Annotated[Optional[str], Field(
    description="Kanban board slug. Omit to use the server's configured default board "
                "(HERMES_BOARD) or, failing that, Hermes' active board.")]
TaskId = Annotated[str, Field(description="Task id (use kanban_list to discover ids).")]


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}
