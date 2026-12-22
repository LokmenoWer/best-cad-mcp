"""CAD MCP Tools — Hatch boundary, properties, gradients, and advanced fill operations."""
from typing import Optional, List
import json
from src.operation_result import controller_message as _controller_message
from src.cad_controller import get_controller
from src.cad_database import get_database
from src.document_scope import document_scope as _document_scope
from src.cad_utils import format_error as _format_error, format_success

ctrl = get_controller()
db = get_database()


@_document_scope()
def hatch_add_boundary(handle: str, boundary_handles: List[str]) -> str:
    """为已有填充对象添加外边界环（闭合的曲线实体列表）。

    也可传入 add_hatch 返回的 pending_hatch_id，在原图中提交并获取真实填充句柄。
    边界实体必须形成一个封闭区域。

    Args:
        handle:          填充对象句柄
        boundary_handles: 边界实体句柄列表（圆、闭合多段线等）
    """
    try:
        if handle.startswith("pending-hatch:"):
            result = ctrl.add_hatch(pending_hatch_id=handle, boundary_handles=boundary_handles)
            if not result.get("success"):
                return _controller_message(result)
            return format_success("已创建闭合填充", handle=result["handle"], pattern=result["pattern"],
                                  count=result["count"], loop_count=result["loop_count"])
        hatch_obj = ctrl._get_entity(handle)
        if hatch_obj is None:
            return _format_error(f"未找到填充对象 {handle}")
        if hatch_obj.ObjectName != "AcDbHatch":
            return _format_error(f"实体 {handle} 不是填充对象")
        entities = [ctrl._get_entity(h) for h in boundary_handles]
        if not entities or any(entity is None for entity in entities):
            return _format_error("无法找到所有边界实体")
        result = ctrl.hatch_boundary(hatch_obj, entities, handle=handle, boundary_handles=boundary_handles)
        if isinstance(result, dict) and not result.get("success"):
            return _controller_message(result)
        if result is None:
            return "错误: 未能确认添加填充边界"
        return format_success(
            f"已为填充 {handle} 添加 1 个外环（{len(entities)} 个边界实体）",
            handle=result.Handle,
            count=len(entities),
            loop_count=result.NumberOfLoops,
        )
    except Exception as e:
        return _format_error(f"添加边界失败: {e}")


def hatch_add_inner_loop(handle: str, inner_handles: List[str]) -> str:
    """向已有填充对象添加内部环（孤岛/空洞）。

    每次添加一个内部环。多条曲线应首尾连接，组成同一个闭合边界。

    Args:
        handle:        填充对象句柄
        inner_handles: 内部环实体句柄列表（闭合曲线）
    """
    try:
        r = ctrl.hatch_append_inner_loop(handle, inner_handles)
        if not r.get("success"):
            return _controller_message(r)
        return format_success(
            r["message"], handle=r["handle"], islands=r["islands"], count=r["count"], loop_count=r["loop_count"]
        )
    except Exception as exc:
        return _format_error(f"添加内部环失败: {exc}")


def hatch_set_properties(handle: str,
                           pattern_scale: Optional[float] = None,
                           pattern_angle: Optional[float] = None,
                           pattern_double: Optional[bool] = None,
                           hatch_style: Optional[int] = None) -> str:
    """设置已有填充对象的图案属性。

    可同时修改多个属性。渐变和实心填充仅可设置孤岛样式。

    Args:
        handle:         填充对象句柄
        pattern_scale:  预定义或自定义命名图案的正缩放比例
        pattern_angle:  填充图案旋转角度（度）
        pattern_double: 是否启用双线填充（仅用户定义图案）
        hatch_style:    孤岛检测样式: 0=Normal(普通), 1=Outer(外部), 2=Ignore(忽略)
    """
    r = ctrl.hatch_set_properties(handle, pattern_scale, pattern_angle,
                                     pattern_double, hatch_style)
    if r["success"]:
        return format_success(r["message"], handle=handle,
                              changed=str(r.get("changed", {})))
    return _format_error(r["message"])


def hatch_get_properties(handle: str) -> str:
    """获取填充对象的所有可读属性。

    返回填充图案名称、缩放、角度、面积、环数等信息。

    Args:
        handle: 填充对象句柄
    """
    r = ctrl.hatch_get_properties(handle)
    return json.dumps(r, indent=2, ensure_ascii=False)


def hatch_set_gradient(handle: str, gradient_type: int = 0,
                        color1: str = "cyan",
                        color2: str = "blue") -> str:
    """将已有填充对象设置为渐变色填充。

    渐变类型: 0=线性渐变, 1=圆柱体, 2=反转圆柱体, 3=球体...

    Args:
        handle:         填充对象句柄
        gradient_type:  渐变类型（0-8）
        color1:         起始颜色名称 (red/yellow/green/cyan/blue/magenta)
        color2:         终止颜色名称
    """
    r = ctrl.hatch_set_gradient(handle, gradient_type, color1, color2)
    if r["success"]:
        return _controller_message(r)
    return f"设置渐变填充失败: {r['message']}"
