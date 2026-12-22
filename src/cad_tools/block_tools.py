"""Block definitions, references and external drawings."""

import os
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, RootModel, ValidationError, field_validator, model_validator

from src.cad_controller import get_controller
from src.cad_database import get_database
from src.cad_utils import format_error, format_success, prepare_drawing_layer as _prepare_drawing_layer
from src.document_scope import document_scope as _document_scope
from src.operation_result import controller_message as _controller_message

ctrl = get_controller()
db = get_database()


class AttributeDefinition(BaseModel):
    """One ATTDEF in the definition's coordinate system."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    tag: str = Field(min_length=1, max_length=256)
    value: str = Field(default="", max_length=256)
    prompt: Optional[str] = Field(default=None, max_length=256)
    x: Optional[float] = None
    y: Optional[float] = None
    z: Optional[float] = None
    height: float = Field(default=2.5, gt=0)
    invisible: bool = False
    constant: bool = False

    @field_validator("tag")
    @classmethod
    def valid_tag(cls, tag):
        if "!" in tag or any(ch.isspace() for ch in tag):
            raise ValueError("An attribute tag cannot contain whitespace or !.")
        return tag.upper()

    @field_validator("tag", "prompt", "value")
    @classmethod
    def valid_text(cls, value):
        if value is not None and "\x00" in value:
            raise ValueError("Embedded NULs cannot be represented in attribute text.")
        return value


class AttributeDefinitions(RootModel[list[AttributeDefinition]]):
    """The same validation runs in CADPlan preflight and in the direct tool."""

    @model_validator(mode="after")
    def distinct_tags(self):
        tags = [item.tag.casefold() for item in self.root]
        if len(set(tags)) != len(tags):
            raise ValueError("Each attribute definition needs a distinct tag.")
        return self


def create_block(
    name: str,
    base_x: float,
    base_y: float,
    base_z: float,
    entity_handles: List[str],
    attribute_definitions: Optional[AttributeDefinitions] = None,
) -> str:
    """Copy existing drawing objects into one block definition and optionally add ATTDEFs."""
    try:
        definitions = AttributeDefinitions.model_validate(
            attribute_definitions if attribute_definitions is not None else [],
            strict=True,
        )
    except ValidationError as exc:
        return format_error(f"Invalid block attributes. {exc}")
    if not entity_handles:
        return format_error("A block definition needs at least one source entity.")
    result = ctrl.create_block(
        name, (base_x, base_y, base_z), entity_handles, attribute_definitions=definitions.model_dump(exclude_none=True)
    )
    if isinstance(result, dict):
        return _controller_message(result)
    return format_success(f"已创建图块 '{name}'", entity_count=result.Count, attribute_count=len(definitions.root))


@_document_scope()
def insert_block(
    name: str,
    x: float,
    y: float,
    z: float = 0.0,
    x_scale: float = 1.0,
    y_scale: float = 1.0,
    z_scale: float = 1.0,
    rotation: float = 0.0,
    layer: Optional[str] = None,
) -> str:
    """Insert a named block, including reflected scale factors."""
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    ref = ctrl.insert_block(name, x, y, z, x_scale, y_scale, z_scale, rotation)
    if isinstance(ref, dict):
        return _controller_message(ref)
    return format_success(
        f"已插入图块 '{name}'",
        handle=ref.Handle,
        position=f"({x}, {y}, {z})",
        scale=f"({x_scale}, {y_scale}, {z_scale})",
        rotation=f"{rotation}°",
    )


def get_all_blocks() -> str:
    """List layout, block and external reference definitions."""
    blocks = ctrl.get_all_blocks()
    if isinstance(blocks, dict):
        return _controller_message(blocks)
    if not blocks:
        return "无图块定义"
    lines = [f"共 {len(blocks)} 个图块:"]
    for i, block in enumerate(blocks):
        tags = []
        if block["is_layout"]:
            tags.append("布局")
        if block["is_xref"]:
            tags.append("外部参照")
        suffix = f" [{','.join(tags)}]" if tags else ""
        lines.append(f"  [{i}] {block['name']:<20s} 实体数:{block['count']:<4d}{suffix}")
    return "\n".join(lines)


def explode_block(handle: str) -> str:
    """Replace a local block reference with the native objects returned by Explode."""
    result = ctrl.explode_entity(handle, block_only=True)
    if not result.get("success"):
        return _controller_message(result)
    db.delete_entity(handle)
    return format_success(
        "已分解图块",
        entity_count=len(result["new_handles"]),
        new_handles=result["new_handles"],
        source_handle=handle,
        source_retained=False,
    )


@_document_scope()
def attach_xref(
    filepath: str,
    insert_x: float = 0,
    insert_y: float = 0,
    insert_z: float = 0,
    scale: float = 1.0,
    rotation: float = 0.0,
    layer: Optional[str] = None,
) -> str:
    """Attach an external DWG and verify its definition, path, transform and load state."""
    path = os.path.abspath(filepath)
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() != ".dwg":
        return format_error("Provide the path of an existing DWG for the external reference.")
    if error := _prepare_drawing_layer(ctrl, layer):
        return error
    result = ctrl.attach_xref(path, (insert_x, insert_y, insert_z), scale, rotation)
    if not result.get("success"):
        return _controller_message(result)
    return format_success(
        f"已附加外部参照: {path}", handle=result["handle"], name=result["name"], loaded=result["loaded"]
    )


def get_xrefs() -> str:
    """Report database availability separately from the saved reference path."""
    refs = ctrl.get_xrefs()
    if isinstance(refs, dict):
        return _controller_message(refs)
    if not refs:
        return "无外部参照"
    lines = [f"共 {len(refs)} 个外部参照:"]
    for i, item in enumerate(refs):
        state = {True: "loaded", False: "unloaded_or_unresolved", None: "unknown"}[item.get("loaded")]
        lines.append(f"  [{i}] {item['name']} state={state} path={item.get('path') or 'unknown'}")
        if state == "unknown" and item.get("database_error"):
            lines.append(f"      database_error={item['database_error']}")
    return "\n".join(lines)


def unload_xref(name: str) -> str:
    """Unload a named xref, preserving its link."""
    return _controller_message(ctrl.set_xref_loaded(name, loaded=False))


def reload_xref(name: str) -> str:
    """Refresh a named xref from its source DWG."""
    return _controller_message(ctrl.set_xref_loaded(name, loaded=True))
