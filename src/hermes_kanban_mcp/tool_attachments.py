"""Attachment tools and MIME conversion helpers."""
from __future__ import annotations

import base64
from typing import Annotated, Any, Callable, Optional

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from hermes_kanban_mcp.client import HermesClient, HermesError, seg
from hermes_kanban_mcp.tool_types import BoardArg, TaskId, _drop_none

ATTACHMENT_DEFAULT_MAX_BYTES = 1_000_000
ATTACHMENT_MAX_BYTES = 25 * 1024 * 1024

# --- attachment helpers -----------------------------------------------------------------

_TEXT_TYPES = ("text/", "application/json", "application/xml", "application/yaml", "application/x-yaml",
               "application/javascript", "application/toml", "application/x-sh")


def _as_text(raw: bytes, content_type: str) -> Optional[str]:
    ctype = content_type.split(";")[0].strip().lower()
    looks_text = ctype.startswith(_TEXT_TYPES) or ctype.endswith(("+json", "+xml"))
    if not looks_text and ctype not in ("application/octet-stream", ""):
        return None
    if b"\x00" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _filename_from(disposition: Optional[str]) -> Optional[str]:
    if not disposition:
        return None
    from email.message import Message

    msg = Message()
    msg["content-disposition"] = disposition
    return msg.get_filename()


def register_attachment_tools(tool: Callable, api: Callable, client: HermesClient,
                              default_author: Optional[str]) -> None:
    # ===================================================================================
    # Attachments
    # ===================================================================================

    @tool(("GET", "/tasks/{task_id}/attachments"), read_only=True)
    async def kanban_list_attachments(task_id: TaskId, board: BoardArg = None) -> dict[str, Any]:
        """List a task's attachments (id, filename, content type, size, uploader)."""
        return await api("GET", f"/tasks/{seg(task_id, 'task_id')}/attachments", board=board)

    @tool(("GET", "/attachments/{attachment_id}"), read_only=True)
    async def kanban_get_attachment(
        attachment_id: Annotated[int, Field(description="Attachment id (from kanban_list_attachments).")],
        max_bytes: Annotated[int, Field(ge=1, le=ATTACHMENT_MAX_BYTES,
                                        description="Size cap for the returned content.")] = ATTACHMENT_DEFAULT_MAX_BYTES,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Download an attachment. Text comes back as `text` (truncated to max_bytes); binary files
        come back as `content_base64` (refused if larger than max_bytes)."""
        try:
            resp = await client.request_raw("GET", f"/attachments/{seg(attachment_id, 'attachment_id')}",
                                            board=board)
        except HermesError as exc:
            raise ToolError(str(exc))
        raw = resp.content
        ctype = resp.headers.get("content-type", "application/octet-stream")
        filename = _filename_from(resp.headers.get("content-disposition"))
        out: dict[str, Any] = {"attachment_id": attachment_id, "filename": filename,
                               "content_type": ctype, "size": len(raw)}
        text = _as_text(raw, ctype)
        if text is not None:
            clipped = raw[:max_bytes].decode("utf-8", errors="ignore") if len(raw) > max_bytes else text
            out.update(text=clipped, truncated=len(raw) > max_bytes)
            return out
        if len(raw) > max_bytes:
            raise ToolError(f"attachment is {len(raw)} bytes of binary data, over max_bytes={max_bytes}")
        out["content_base64"] = base64.b64encode(raw).decode("ascii")
        return out

    @tool(("POST", "/tasks/{task_id}/attachments"))
    async def kanban_upload_attachment(
        task_id: TaskId,
        filename: Annotated[str, Field(min_length=1, description="File name to store it under.")],
        text: Annotated[Optional[str], Field(description="File content as text (UTF-8)...")] = None,
        content_base64: Annotated[Optional[str], Field(description="...or as base64 for binary files.")] = None,
        content_type: Annotated[Optional[str], Field(description="MIME type, e.g. text/markdown.")] = None,
        uploaded_by: Annotated[Optional[str], Field(description="Recorded as the uploader.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Attach a file to a task (workers can read it). Pass exactly one of text / content_base64."""
        if (text is None) == (content_base64 is None):
            raise ToolError("pass exactly one of text or content_base64")
        if text is not None:
            content = text.encode("utf-8")
            content_type = content_type or "text/plain; charset=utf-8"
        else:
            try:
                content = base64.b64decode(content_base64, validate=True)
            except (ValueError, TypeError) as exc:
                raise ToolError(f"content_base64 is not valid base64: {exc}")
        try:
            return await client.upload(
                f"/tasks/{seg(task_id, 'task_id')}/attachments", filename=filename, content=content,
                content_type=content_type, form=_drop_none({"uploaded_by": uploaded_by or default_author}),
                board=board)
        except HermesError as exc:
            raise ToolError(str(exc))

    @tool(("DELETE", "/attachments/{attachment_id}"), destructive=True)
    async def kanban_delete_attachment(
        attachment_id: Annotated[int, Field(description="Attachment id.")], board: BoardArg = None,
    ) -> dict[str, Any]:
        """Delete an attachment (file and record)."""
        return await api("DELETE", f"/attachments/{seg(attachment_id, 'attachment_id')}", board=board)
