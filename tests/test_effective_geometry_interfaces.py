"""MCP registration contract for block-aware geometry queries."""

from src import server


def test_effective_geometry_tools_are_registered_read_only_with_complete_schema():
    tools = {tool.name: tool for tool in server._registered_tools()}

    for name in ("get_effective_entities", "compute_effective_area"):
        tool = tools[name]
        properties = tool.parameters["properties"]
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.annotations.idempotent_hint is True
        assert properties["expand_blocks"]["default"] is False
        for argument in (
            "layers", "exclude_blocks", "handles", "max_depth",
            "max_entities", "chord_tolerance",
        ):
            assert argument in properties
    assert "unit_to_meters" in tools["compute_effective_area"].parameters["properties"]
    assert "unit_to_meters" not in tools["get_effective_entities"].parameters["properties"]
