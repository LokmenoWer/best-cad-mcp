# best-cad-mcp

[![PyPI](https://img.shields.io/pypi/v/best-cad-mcp?color=3775A9)](https://pypi.org/project/best-cad-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/best-cad-mcp)](https://pypi.org/project/best-cad-mcp/)
![Windows](https://img.shields.io/badge/platform-Windows-0078D4)
[![MIT](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)

**让智能体在本机 AutoCAD 里看图、预演修改，再量一遍实际画出的结果。**

[English](README.md) · [安装](#安装) · [试画法兰](#试画法兰) · [图纸样例](#图纸样例) · [实测报告](docs/validation-v1.10.0.md) · [升级说明](docs/releases/v1.10.0.md)

> 把 8 个安装孔从 Ø9 改成 Ø10，孔心不动。外缘、轮毂和中心孔都保留。

我们在 AutoCAD 2020 里用这组参数做了实测。智能体客户端拿到每个孔的实体句柄后，计划里只有 **8 次绕各自圆心的缩放**。保存 DWG、关闭再打开，逐个读取圆心、半径、法向和图层，11 个句柄全部保留。再次提交同一设计，编译结果为 **0 步**。[查看实测记录](docs/evidence/v1.10.0/autocad.json)

![AutoCAD 绘制的法兰联轴器装配图，含半剖视图、端视图、分解图和明细表](docs/images/live-flange-coupling-demo.png)

*上图是此前的联轴器装配案例。19 个阶段共执行了 163 步。[查看 A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf) · [查看生成记录](examples/live-flange-coupling-demo/verification-report.json)*

## 安装

需要 Windows、Python 3.11 或更高版本、已授权且支持 COM 的桌面版 AutoCAD，以及支持 MCP 的客户端。用同一个 Windows 账户启动 AutoCAD 和 MCP 服务，等 AutoCAD 空闲后运行下列命令。

```powershell
python -m pip install --upgrade best-cad-mcp
cad-mcp-doctor --check-autocad
```

需要计算包含图块的合并面积或生成位图叠加层时，可安装 `"best-cad-mcp[geometry,visual]"`。服务在本机通过标准输入输出与客户端通信。由客户端提供智能体和看图所用的视觉模型。

把下面的 `C:\CAD\Demo` 换成已有且可写的项目目录。保存配置后重启客户端。

<details open>
<summary>使用 JSON 的客户端</summary>

```json
{
  "mcpServers": {
    "best-cad-mcp": {
      "command": "cad-mcp",
      "env": {
        "CAD_MCP_TOOL_PROFILE": "agent",
        "CAD_MCP_WORKSPACE_ROOT": "C:\\CAD\\Demo"
      }
    }
  }
}
```

</details>

<details>
<summary>Codex 的 config.toml 配置</summary>

```toml
[mcp_servers.best-cad-mcp]
command = "cad-mcp"
cwd = 'C:\CAD\Demo'
startup_timeout_sec = 30
tool_timeout_sec = 120

[mcp_servers.best-cad-mcp.env]
CAD_MCP_TOOL_PROFILE = "agent"
CAD_MCP_WORKSPACE_ROOT = 'C:\CAD\Demo'
```

</details>

第一次接入，可以先让智能体只读检查。

> 确认当前图纸、单位和我选中的对象。扫描模型空间，列出重复图元和没有可靠关联的尺寸。给出实体句柄和判断依据，保持图纸原样。

## 试画法兰

新建一张单位为毫米的空图，切到模型空间。完成 `scan_all_entities` 全量扫描后，把下面的参数交给 `compile_cad_workflow`。第一个孔从 X 轴正向逆时针转 22.5°，其余孔均布在直径 84 毫米的分度圆上。

```json
{
  "spec": {
    "kind": "flange",
    "center": [100, 80],
    "layer": "M-FLANGE",
    "outer_diameter": 116,
    "hub_diameter": 54,
    "bore_diameter": 40,
    "pitch_diameter": 84,
    "count": 8,
    "hole_diameter": 9,
    "start_angle": 22.5
  }
}
```

| 步骤 | 智能体做什么 | 如何检查 |
| --- | --- | --- |
| 生成 | 取出 `result.data.plan`，依次调用 `validate_cad_plan` 和 `dry_run_cad_plan` | 预演应列出 11 个圆和对应的几何检查 |
| 执行 | 在授权范围内调用 `execute_cad_plan`，传入 `allow_modify=true` 和新的 `request_id` | 一起保存返回的 `bindings`、`binding_id` |
| 重复 | 更新扫描结果后，用原参数再次编译 | `status="satisfied"`，`plan=null` |
| 改孔径 | 把 `hole_diameter` 改成 `10`，在 `spec` 同级传入之前保存的两个绑定字段 | 只有 8 次缩放，`changes.keep` 里保留 3 个特征 |
| 验收 | 审阅并执行本次修改，回读原生属性，验证通过且获得保存授权后再存盘 | 8 个孔都是 Ø10，孔心仍在原分度圆上 |

编译器目前支持世界坐标系 XY 平面、零标高的圆环 `ring`、圆周孔系 `bolt_circle`、矩形孔阵列 `hole_grid` 和法兰 `flange`。结果由可单独编辑的圆组成。扫描不完整、匹配有歧义、目标位置被占用或图纸版本变化时，先核对图纸再重新编译。保存操作可能改变图纸版本。保存或重开后先重新扫描，再用上次确认的设计参数编译一次，更新两个绑定字段后再改图。`mode="create"` 跳过匹配，只适合确认空白的区域。

其他几何可以用 CADPlan 组合操作，声明输出变量、依赖和需要回读的属性。用 `get_tool_help(tool_name="cadplan.draw_circle")` 查看操作参数。[智能体架构说明](docs/agent-architecture.md) 解释了如何选择下一步、比较设计与现状，以及执行中断后如何确定剩余工作。

## 图纸样例

这些图纸由确定性 MCP 客户端驱动桌面版 AutoCAD 生成，用来展示绘制和验收流程。投入生产前仍需工程审核。

| 图纸 | 建议查看 | 文件 |
| --- | --- | --- |
| 法兰联轴器装配图 | 半剖、端视、分解、八项明细表和引出标注 | [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf) · [DXF](examples/live-flange-coupling-demo/flange-coupling-assembly-final.DXF) · [复现步骤](examples/live-flange-coupling-demo/README.md) |
| 轴承座三视图 | 90 步生成轮廓、原生尺寸、剖面线和虚线 | [预览](docs/images/readme-cad-real.png) · [DWG](docs/artifacts/readme-real-cad/bearing-housing-three-view.dwg) · [CADPlan](docs/artifacts/readme-real-cad/cadplan.json) |
| 带法兰轮毂零件图 | 横向 A4 出图，PDF 实测 297.039 × 209.903 毫米 | [预览](docs/images/a4-flanged-hub-detail.png) · [PDF](examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf) · [复现步骤](examples/a4-mechanical-detail/README.md) |

轮毂图的视觉审阅提出了 5 项观察，其中 4 项能对应到真实句柄。剩下的四孔阵列与几何证据冲突，系统保留了歧义。可以对照[编号叠加图](docs/images/a4-flanged-hub-detail-vlm-overlay.png)、[视觉模型原始观察](examples/a4-mechanical-detail/vlm-review-observed.json)和[匹配报告](examples/a4-mechanical-detail/vlm-verification.json)。

## 选择工具档位

启动前设置 `CAD_MCP_TOOL_PROFILE`，上面的示例配置使用 `agent`。

| 档位 | 工具数 | 适用场景 |
| --- | ---: | --- |
| `agent` | 60 | 让智能体用更短的工具列表完成查图、制图、规划和验收 |
| `lean` | 122 | 日常绘图和审阅 |
| `core` | 219 | 未设置环境变量时的默认档位 |
| `full` | 330 | 专项功能和兼容旧工作流的操作 |

`recommend_cad_tools` 支持中英文意图，`structuredContent.route` 给出下一步建议。可用 `CAD_MCP_TOOLS_INCLUDE`、`CAD_MCP_TOOLS_EXCLUDE` 调整工具列表。显式排除的操作在 CADPlan 内也会被拦截。档位控制工具发现范围，请只给可信客户端写权限。

## 用在真实项目里

- **保留原图副本。** 核对活动文档路径、空间和单位，删除前仔细检查句柄。预演能检查参数和依赖，实际结果仍需 AutoCAD 回读。
- **按验收条件检查。** 先看 MCP 的 `isError`。计划可以声明前置条件、最终条件，以及 `preserve` 中要保护的属性。默认校验会找出相对原图新增的高危和严重问题，其他级别仍需审阅。
- **超时后先查执行记录。** 在原图和原会话线程中，用原请求编号调用 `get_cad_plan_run`。核对未确认的步骤，重新检查图纸。撤销依赖 AutoCAD 的撤销组，请确认几何确实恢复后再继续。不要盲目重发写入。
- **大图按页读。** 传回 `scan_id` 和 `offset=next_offset`，直到本次扫描完整结束。`build_drawing_ir` 默认返回概览和至多 50 个实体，可按图层、句柄或范围过滤。需要 JSON 文件时用 `export_drawing_ir`，并核对导出清单。计划默认验收扫描上限为 10 万个实体。
- **外部改图后重新扫描。** 以 AutoCAD 当前图形为准。`<CAD_MCP_WORKSPACE_ROOT>/.cad_mcp/workspace.db` 保存本地索引、执行记录和审阅状态。请妥善保管缓存、日志和导出物，升级前备份旧缓存。

<details>
<summary>常见问题</summary>

| 现象 | 优先检查 |
| --- | --- |
| AutoCAD 已启动但连接失败 | 运行 `cad-mcp-doctor --check-autocad --json`，关闭弹窗并核对 Windows 账户。AutoCAD 2020 可用 `acad.exe /Automation` 启动。 |
| 句柄或标注对应不上 | 确认完整图纸路径，重新全量扫描，逐项检查未绑定或有歧义的尺寸。 |
| PDF 被裁切或提取不到文字 | 标注修改后重新生成图形，检查打印窗口、纸张和方向。需要提取文字时使用 TrueType 字体。 |
| 视图只导出 SVG | 检查 `data.stages` 和 `visual_evidence_generated`，按需安装 visual 扩展。俯视图的像素映射最可靠。 |
| 升级时程序被占用 | 先停掉占用它的客户端。可参考 [Windows 升级脚本](scripts/upgrade_cad_mcp.ps1) 的备份和重启步骤。 |

</details>

## 开发与复现

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,geometry,visual]"
python -m ruff check src tests scripts prompts
python -m pytest -q -m "not autocad_com"
python scripts/verify_mcp_v2_stdio.py --profile agent
python scripts/benchmark_mcp.py --verify
```

做实机验证时，准备好空闲的 AutoCAD 和毫米制模板。第一条命令要求一个尚不存在的输出目录，会保留两份测试 DWG 和 JSON 报告。脚本专门在新建的测试图上触发一次保护失败并验证撤销。

```powershell
python scripts/verify_design_workflow.py --output-dir .\build\flange-check
$env:CAD_MCP_RUN_LIVE = "1"
python -m pytest -q -m autocad_com tests/test_p0_autocad_live.py tests/test_block_expansion_live.py
Remove-Item Env:CAD_MCP_RUN_LIVE
```

[实测报告](docs/validation-v1.10.0.md)列出了对照方法、数字和局限。比较智能体完整会话时，可参考[智能体实验指南](docs/agent-benchmark.md)。

## 致谢与许可

私有标注和基于指针的图纸上下文设计参考了 [Pointer-CAD](https://github.com/Snitro/Pointer-CAD)，本项目没有复制其源代码。

[MIT 许可证](LICENSE)。
