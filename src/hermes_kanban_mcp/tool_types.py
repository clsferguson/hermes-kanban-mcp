"""Shared schema annotations and payload utilities for tool groups."""
from __future__ import annotations
from typing import Annotated, Any, Optional

from pydantic import BaseModel, ConfigDict, Field

BoardArg = Annotated[Optional[str], Field(
    description="Kanban board slug. Omit to use the server's configured default board "
                "(HERMES_BOARD) or, failing that, Hermes' active board.")]
TaskId = Annotated[str, Field(description="Task id (use kanban_list to discover ids).")]


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}

# Handoff facts are intentionally distinct from instructions or actions.

class HandoffFact(BaseModel):
    """An additional named textual fact for the recipient."""
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Annotated[str, Field(min_length=1, max_length=100, description="Fact label.")]
    value: Annotated[str, Field(max_length=2000, description="Short factual value.")]


class HandoffMetadata(BaseModel):
    """Defined optional handoff facts; use summary for prose and facts for extra labels."""
    model_config = ConfigDict(extra="forbid", strict=True)
    changed_files: Annotated[list[str] | None, Field(description="Paths changed.")] = None
    tests_run: Annotated[int | None, Field(ge=0, description="Number of tests executed.")] = None
    test_commands: Annotated[list[str] | None, Field(description="Verification commands actually run.")] = None
    findings: Annotated[list[str] | None, Field(description="Review findings or known limitations.")] = None
    decisions: Annotated[list[str] | None, Field(description="Relevant confirmed decisions.")] = None
    commit: Annotated[str | None, Field(description="Exact reviewed or implemented commit SHA.")] = None
    pr: Annotated[int | None, Field(ge=1, description="Pull request number.")] = None
    pr_url: Annotated[str | None, Field(description="Pull request URL.")] = None
    facts: Annotated[list[HandoffFact] | None, Field(description="Additional named textual facts, not arbitrary JSON.")] = None


def handoff_payload(metadata: HandoffMetadata | None) -> dict[str, Any] | None:
    if metadata is None:
        return None
    return HandoffMetadata.model_validate(metadata).model_dump(exclude_none=True)
