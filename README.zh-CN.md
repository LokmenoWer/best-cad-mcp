# best-cad-mcp

<!-- mcp-name: io.github.LokmenoWer/best-cad-mcp -->

[![PyPI](https://img.shields.io/pypi/v/best-cad-mcp?color=3775A9)](https://pypi.org/project/best-cad-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/best-cad-mcp)](https://pypi.org/project/best-cad-mcp/)
![Platform](https://img.shields.io/badge/platform-Windows-0078D4)
[![License](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)

**让智能体在本地 MCP 会话里，稳妥地操作真实 AutoCAD 图纸。**

通过 COM 画一条线不算难。真正让人不放心的是后面这些事：智能体选中的
到底是哪个实体，尺寸是从 AutoCAD 读出来的还是猜出来的，某一步失败以后，
客户端是不是还接着保存了图纸？

best-cad-mcp 就是围绕这些问题做的。它提供真实句柄、可预演的多步计划、
按文档隔离的校验，以及能落到文件上检查的 PDF 和视觉导出。图纸被称为“完成”
之前，这些结果都应该能拿出来复核。

[English](README.md) · [安装](#安装) · [真实图纸](#看看它实际做了什么) · [工作流程](#一次正常的制图会话) · [安全使用](#安全使用)

![在真实 AutoCAD 中通过 MCP 生成的法兰联轴器装配图](docs/images/live-flange-coupling-demo.png)

*这张装配图来自真实 AutoCAD：19 个受控阶段、163 个 CADPlan 步骤、91 个模型空间
实体，最终扫描为 0 个几何问题。客户端是确定性复现脚本，不是“一句话直出”的演示。
可以查看 [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf)
和[完整运行报告](examples/live-flange-coupling-demo/verification-report.json)。*

## 为什么要把流程做得这么啰嗦？

我们不希望智能体靠“左上方那个圆”来描述对象。它应该先扫描图纸，拿到句柄，
解释这个句柄，然后只修改这个目标。

我们也不希望一个 40 步的修改在第 12 步出错后，后面的保存和导出照常运行。
CADPlan 可以先校验、再 dry-run，执行需要明确授权；出错就停下，修改后重新扫描。

最后，一个“通过”的结果应该真的有内容。尺寸要保留 AutoCAD 原生测量值，
校验只能使用当前文档的扫描，PDF 要在写盘以后检查，PNG 没生成就应该直说，
而不是把“工具调用结束了”当作“视觉证据已经生成”。

AutoCAD 始终是图纸的真实来源。SQLite 放在 DWG 外面，只保存扫描结果、语义对象、
约束和审阅历史。模型不会为了记事，在图纸里添加隐藏辅助图层或看不见的标记。

## 看看它实际做了什么

下面这些文件都由本地 MCP 客户端和真实 AutoCAD 生成，不是手工画出来的效果示意。

- **轴承座三视图**：90 步、81 个实体，包含尺寸和剖面线，最终 0 个几何问题。
  查看 [AutoCAD PNG](docs/images/readme-cad-real.png)、
  [DWG](docs/artifacts/readme-real-cad/bearing-housing-three-view.dwg) 和
  [CADPlan](docs/artifacts/readme-real-cad/cadplan.json)。
- **法兰联轴器装配图**：半剖、端视、爆炸示意、8 项 BOM 和对应引线。
  查看[图纸 PNG](docs/images/live-flange-coupling-demo.png)、
  [DXF](examples/live-flange-coupling-demo/flange-coupling-assembly-final.DXF) 和
  [复现说明](examples/live-flange-coupling-demo/README.md)。
- **A4 法兰轮毂零件图**：横向 A4，8 个阶段、46 步，导出页面实测
  297.039 × 209.903 mm。查看[图纸 PNG](docs/images/a4-flanged-hub-detail.png)、
  [A4 PDF](examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf) 和
  [复现说明](examples/a4-mechanical-detail/README.md)。

这些图纸都标记为 `DEMO - NOT FOR MANUFACTURE`。它们用来展示流程和检查方法，
不代表已经通过正式 ISO、GB、ASME 或其他标准认证。

### 一次好的 VLM 审阅，也应该允许“不确定”

在 A4 图纸审阅中，模型提交了 5 个视觉发现。其中 4 个成功定位到真实句柄；
第 5 个是四孔阵列，但模型给出的句柄与几何候选对不上，于是它一直保持
`ambiguous`，没有被强行塞进语义图。

这正是我们想要的行为：证据一致时给出明确答案，证据不一致时保留问题，
而不是把成功率写得更好看。

可以查看[编号覆盖层](docs/images/a4-flanged-hub-detail-vlm-overlay.png)、
[原始观察记录](examples/a4-mechanical-detail/vlm-review-observed.json)和
[定位与融合报告](examples/a4-mechanical-detail/vlm-verification.json)。
整个审阅过程不修改 DWG。

## 安装

需要 Windows、Python 3.11+、已授权的 AutoCAD（推荐 2020 或更新版本）和一个
MCP 客户端。AutoCAD 与 MCP 服务要使用同一个 Windows 用户运行。

```powershell
python -m pip install --upgrade best-cad-mcp
```

如果需要 PNG 覆盖层和视觉审阅辅助，安装 visual extra：

```powershell
python -m pip install --upgrade "best-cad-mcp[visual]"
```

如果需要展开块并计算去除重叠后的有效面积，再安装 geometry extra：

```powershell
python -m pip install --upgrade "best-cad-mcp[geometry]"
```

启动 AutoCAD 并等待它空闲。AutoCAD 2020 使用 `acad.exe /Automation` 启动时，
COM 注册通常更稳定。然后运行预检：

```powershell
cad-mcp-doctor --check-autocad
```

预检通过后，让 MCP 客户端启动 `cad-mcp` 即可。

### Codex

```toml
[mcp_servers.best-cad-mcp]
command = "cad-mcp"
cwd = 'C:\CAD\your-project'
enabled = true
startup_timeout_sec = 30
tool_timeout_sec = 120
default_tools_approval_mode = "writes"

[mcp_servers.best-cad-mcp.env]
CAD_MCP_TOOL_PROFILE = "core"
CAD_MCP_WORKSPACE_ROOT = 'C:\CAD\your-project'
```

修改配置后重启 Codex，用 `/mcp` 查看连接状态。
`CAD_MCP_WORKSPACE_ROOT` 应指向正在处理的 CAD 项目，而不是这个源码仓库。

### 使用 JSON 配置的客户端

```json
{
  "mcpServers": {
    "best-cad-mcp": {
      "command": "cad-mcp",
      "env": {
        "CAD_MCP_TOOL_PROFILE": "core",
        "CAD_MCP_WORKSPACE_ROOT": "C:\\CAD\\your-project"
      }
    }
  }
}
```

<details>
<summary>想从源码运行？</summary>

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev,visual,geometry]"
.\.venv\Scripts\python.exe -m src.doctor --check-autocad
```

源码模式下，在仓库目录运行 `python -m src.server`。
`CAD_MCP_WORKSPACE_ROOT` 仍然指向需要索引的独立 CAD 项目。

</details>

## 一次正常的制图会话

第一句话可以很简单：

> 先扫描当前图纸，不要修改。告诉我有哪些重复几何，以及哪些尺寸没有把握绑定。

后续通常按这个节奏走：

1. **检查运行环境**：真实操作前，先让
   `check_runtime_environment(check_autocad=true)` 通过。
2. **先扫描，再理解**：`scan_all_entities` 把活动 DWG 读入当前文档作用域。
   只有需要 primitive 关系时才开启完整拓扑。
3. **重要目标单独确认**：通过 CAD-IR、摘要、语义检测、`explain_entity` 和尺寸绑定，
   把一堆实体整理成可以讨论的对象。
4. **多步修改先写计划**：先运行 `validate_cad_plan` 和 `dry_run_cad_plan`，
   再明确调用 `execute_cad_plan(..., allow_modify=true, transactional=true)`。
5. **修改后重新读图**：复扫、校验、导出干净视图或 PDF；只有操作员确认要保留时
   才保存。

如果只是改一个已知对象，不必强行套大计划。先解释句柄，做一次精确的句柄修改，
再把同一个句柄读回来就够了。

## 工具箱里有什么？

常规制图功能基本都在：二维和三维几何、图层、块、属性、填充、文字、尺寸、
引线、表格、布局，以及 PDF/DXF/DWF/图片导出。

在此之上，项目重点补的是那些方便监督智能体工作的能力：

- 按句柄修改，并回读原生属性；
- CAD-IR、语义图、几何约束和修复建议；
- CADPlan 变量、依赖、句柄捕获、后置条件和回滚尝试；
- 干净栅格、自适应覆盖层、tile 裁剪和像素/世界坐标映射；
- 通过 `ImageDrawingSpec`、比例标定和保真检查完成单图临摹；
- 块展开，以及考虑重叠的有效面积算量。

### v1.9.1 修了些为什么值得说？

这些改动会直接影响结果是否可信，所以单独讲一下：

- 纯数字实体句柄不会再被当成缺失的尺寸测量值。
- 1:2 图面保留原生测量值和 DIMLFAC 证据，重复孔等文字覆盖也参与判断。
- 活动 DWG 与其他图纸的旧扫描混用时，校验会停止，而不是继续打分。
- PDF 写盘后检查页面尺寸、裁切、留白和可选必需文字；AutoCAD 2020 的窗口与
  自定义比例会回读确认，原打印设置也会恢复。
- CADPlan 失败会成为 MCP 错误，而不是一次“成功调用”里藏着坏消息。
  暂时忙 COM 错误只对失败步骤延迟重试一次。
- 视图导出明确区分 `ready`、`degraded` 和 `failed`，分别报告 CAD 导出、栅格化、
  覆盖层和映射阶段。旧栅格文件不会冒充本次新证据。
- 表格返回真实行高、边界和碰撞；多重引线和显式/ByLayer 线宽支持原生回读；
  文档可以枚举、查询锁，并按完整路径关闭。

完整清单见 [v1.9.1 发布说明](docs/releases/v1.9.1.md)。

### 工具档位

日常先用 `core`。它是服务端默认值，覆盖常规受控工作流，又不会一次把所有专用和
兼容工具都摆到模型面前。

| 档位 | 工具数 | 什么时候用 |
| --- | ---: | --- |
| `lean` | 120 | 常见制图与检查，希望工具面更小 |
| `core` | 217 | 默认档位，适合正常受控 CAD 工作 |
| `full` | 328 | 需要专用或旧版兼容操作时显式开启 |

通过 `CAD_MCP_TOOL_PROFILE=lean|core|full` 选择；更细的控制可以使用
`CAD_MCP_TOOLS_INCLUDE` 和 `CAD_MCP_TOOLS_EXCLUDE`。

## 安全使用

这个项目仍处于 Beta。重要图纸请使用副本，保存、关闭、删除、原始命令和计划执行
都应保留人工确认。

还有几个边界值得记住：

- 回滚基于 AutoCAD undo mark，是尽力恢复，不等于备份系统。
- 尺寸绑定可能存在歧义或保持未绑定，这些情况按 `unknown` 处理，不会被算作满足，
  也不会被顺手“修好”。
- 顶视/平面模型空间是最可靠的视觉定位场景。twist 会被标记，非平面视图使用近似，
  复杂 paper-space 视口可能降低映射置信度。
- SVG 回退可以给人看，但不是 VLM 可直接读取的栅格。请检查导出阶段和
  `visual_evidence_generated`。
- `required_text` 要求 PDF 中存在可提取文字。SHX 可能只导出为矢量；需要这项检查时
  请使用 TrueType 样式。
- 大型图纸扫描有上限，结果可能截断。完整拓扑也比 summary 拓扑更耗时。
- 图片临摹依赖 Agent 侧 VLM 和可靠的尺寸标定，服务器不会在背后调用模型提供商。

数据库位于 `<CAD_MCP_WORKSPACE_ROOT>/.cad_mcp/workspace.db`。日志、视觉导出和
图片临摹产物相对服务工作目录写入。AutoCAD 仍是真实来源；图纸在服务之外发生变化后，
记得重新扫描。

## 出问题时先看哪里？

**AutoCAD 明明开着，服务却连不上。**先运行
`cad-mcp-doctor --check-autocad`，检查 Windows 账户和权限级别；
AutoCAD 2020 再确认是否使用 `/Automation` 启动。

**校验返回 `drawing_scope_mismatch`。**激活目标 DWG，重新运行
`scan_all_entities(clear_db=true)`。扫描路径和活动文档完整路径必须属于同一文件。

**PDF 被裁切，或者标题文字缺失。**标注修改后先 regen，检查纸张、方向和打印窗口；
需要从 PDF 提取文字时使用 TrueType。

**视图只生成了 SVG，或者某个阶段失败。**查看 `data.stages` 和
`snapshot.visual_evidence_generated`。栅格覆盖层可安装 `[visual]`；
Windows 上 WMF 也可以使用原生 GDI+ 转换。

**计划因为 AutoCAD 暂时忙而停止。**关闭模态提示，等待空闲，检查 `com_retry` 和
`rollback_status` 后再试。执行器不会不加判断地重放整个批次。

**升级时 `cad-mcp.exe` 被占用。**用 `list_open_documents`、
`close_drawing(filepath=...)` 和 `get_drawing_lock_status` 找到占用者。
`scripts/upgrade_cad_mcp.ps1` 把停止、等待释放、哈希校验安装、备份和重启放在同一脚本里。

机器可读诊断命令：

```powershell
cad-mcp-doctor --json
```

## 开发

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,visual,geometry]"
python -m pytest -q -m "not autocad_com"
```

可选真机回归会创建隔离测试图纸并关闭，不使用生产 DWG：

```powershell
$env:CAD_MCP_RUN_LIVE = "1"
python -m pytest -q -p no:faulthandler tests/test_p0_autocad_live.py tests/test_block_expansion_live.py
Remove-Item Env:CAD_MCP_RUN_LIVE
```

真机回归覆盖原生 1:2 尺寸与绑定、文档作用域、线宽、表格布局和碰撞、多重引线、
fit 与固定窗口 A4 PDF、必需标题文字，以及栅格/覆盖层对齐。

欢迎贡献。请让修改保持聚焦，为行为变化补回归测试，并保留这个基本节奏：
扫描、规划、校验、执行、复核。比较模型能力时，使用
[agent 闭环评测指南](docs/agent-benchmark.md) 记录真实运行，不把合成 grounding 测试
当成模型基准。

## 致谢与许可证

模型私有标注和 pointer-style CAD 上下文设计在概念上参考了公开的
[Pointer-CAD](https://github.com/Snitro/Pointer-CAD) 项目和论文。
本仓库没有复制 Pointer-CAD 源码。

MIT，见 [LICENSE](LICENSE)。
