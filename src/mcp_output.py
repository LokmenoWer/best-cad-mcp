"""Keep the documented tool response shape stable across native MCP SDK releases."""

from __future__ import annotations

from inspect import Signature
from typing import Annotated, Any, get_origin

from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict
from pydantic_core import to_json


class _TextOutput(BaseModel):
    # Command receipts can also include handles, scan cursors or routing evidence.
    model_config = ConfigDict(extra="allow")
    result: str


class _ObjectOutput(BaseModel):
    result: dict[str, Any]


def tool_signature(signature: Signature) -> Signature:
    """Publish the actual object on the wire regardless of SDK auto-wrapping rules."""
    annotation = signature.return_annotation
    if annotation is str:
        schema = _TextOutput
    elif annotation is dict or get_origin(annotation) is dict:
        schema = _ObjectOutput
    else:
        return signature
    return signature.replace(return_annotation=Annotated[CallToolResult, schema])


def tool_result(
    result: str | dict,
    *,
    text: str | None = None,
    error: bool = False,
    fields: dict | None = None,
) -> CallToolResult:
    """Provide a readable fallback alongside the same structured payload for both protocols."""
    if text is None:
        text = str(result) if isinstance(result, str) else to_json(result, fallback=str, indent=2).decode()
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={"result": result, **(fields or {})},
        is_error=error,
    )
