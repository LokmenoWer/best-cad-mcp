"""CAD MCP Tools — Layer management (full CRUD, freeze/thaw, lock/unlock, isolate)."""
from src.operation_result import controller_message as _controller_message
from src.cad_controller import get_controller
from src.cad_database import get_database
from src.cad_utils import format_success

ctrl = get_controller()
db = get_database()


def create_layer(name: str, color: int = 7,
                 linetype: str = "Continuous",
                 lineweight: int | None = None) -> str:
    """创建新图层或修改已有图层的颜色。

    Args:
        name:     图层名称
        color:    颜色索引 (1=红, 2=黄, 3=绿, 4=青, 5=蓝, 6=洋红, 7=白/黑)
        linetype: 线型名称 (Continuous, Dashed, Center, Hidden, etc.)
    """
    r = (
        ctrl.create_layer(name, color, linetype)
        if lineweight is None
        else ctrl.create_layer(name, color, linetype, lineweight=lineweight)
    )
    if r["success"]:
        color_note = ""
        if r.get("color_set") is False:
            color_note = f"，但颜色设置未完成: {r.get('color_warning')}"
        if r.get("existing"):
            return f"图层 '{name}' 已存在{color_note}"
        return format_success(f"已创建图层 '{name}'{color_note}",
                              color=color, linetype=linetype,
                              lineweight=r.get("lineweight"),
                              lineweight_mode=r.get("lineweight_mode"))
    return f"创建图层失败: {r['message']}"


def delete_layer(name: str) -> str:
    """删除图层（不能删除当前图层、图层0或包含实体的图层）。

    Args:
        name: 图层名称
    """
    r = ctrl.delete_layer(name)
    return _controller_message(r)


def rename_layer(old_name: str, new_name: str) -> str:
    """重命名图层。

    Args:
        old_name: 当前图层名
        new_name: 新图层名
    """
    r = ctrl.rename_layer(old_name, new_name)
    return _controller_message(r)


def freeze_layer(name: str) -> str:
    """冻结指定图层（冻结的图层不可见且不参与重生成）。

    Args:
        name: 图层名称
    """
    r = ctrl.set_layer_state(name, frozen=True)
    return _controller_message(r)


def thaw_layer(name: str) -> str:
    """解冻指定图层。

    Args:
        name: 图层名称
    """
    r = ctrl.set_layer_state(name, frozen=False)
    return _controller_message(r)


def lock_layer(name: str) -> str:
    """锁定图层（锁定的图层可见但不可编辑）。

    Args:
        name: 图层名称
    """
    r = ctrl.set_layer_state(name, locked=True)
    return _controller_message(r)


def unlock_layer(name: str) -> str:
    """解锁图层。

    Args:
        name: 图层名称
    """
    r = ctrl.set_layer_state(name, locked=False)
    return _controller_message(r)


def turn_off_layer(name: str) -> str:
    """关闭图层（不可见但参与重生成）。

    Args:
        name: 图层名称
    """
    r = ctrl.set_layer_state(name, on=False)
    return _controller_message(r)


def turn_on_layer(name: str) -> str:
    """打开图层。

    Args:
        name: 图层名称
    """
    r = ctrl.set_layer_state(name, on=True)
    return _controller_message(r)


def set_current_layer(name: str) -> str:
    """将指定图层设为当前图层（后续绘图在此图层上）。

    Args:
        name: 图层名称
    """
    r = ctrl.set_current_layer(name)
    return _controller_message(r)


def get_all_layers() -> str:
    """列出所有图层及其状态（名称、颜色、冻结/锁定/开关状态）。"""
    layers = ctrl.get_all_layers()
    if not layers:
        return "无图层信息"
    lines = [f"共 {len(layers)} 个图层:"]
    for i, layer in enumerate(layers):
        status = []
        if layer["is_frozen"]: status.append("冻结")
        if layer["is_locked"]: status.append("锁定")
        if not layer["is_on"]: status.append("关闭")
        status_str = ",".join(status) if status else "正常"
        lines.append(
            f"  [{i}] {layer['name']:<20s} 颜色:{layer['color']:<3d} "
            f"线型:{layer['linetype']:<12s} [{status_str}]")
    return "\n".join(lines)


def isolate_layer(name: str) -> str:
    """隔离图层：关闭除指定图层外的所有图层。

    Args:
        name: 要保留的图层名称
    """
    try:
        r = ctrl.isolate_layer(name)
        if r.get("success"):
            return _controller_message(r)
        return f"隔离图层失败: {r.get('message', '')}"
    except Exception as e:
        return f"隔离图层失败: {e}"


def unisolate_layers() -> str:
    """取消图层隔离：打开所有图层。"""
    try:
        r = ctrl.unisolate_layers()
        if r.get("success"):
            return _controller_message(r)
        return f"取消隔离失败: {r.get('message', '')}"
    except Exception as e:
        return f"取消隔离失败: {e}"


def save_layers_to_db() -> str:
    """将当前图纸的图层配置保存到数据库。"""
    layers = ctrl.get_all_layers()
    db.save_layers(layers)
    return format_success(f"已保存 {len(layers)} 个图层配置到数据库")
