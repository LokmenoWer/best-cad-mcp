# best-cad-mcp

<!-- mcp-name: io.github.LokmenoWer/best-cad-mcp -->

[![PyPI](https://img.shields.io/pypi/v/best-cad-mcp?color=3775A9)](https://pypi.org/project/best-cad-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/best-cad-mcp)](https://pypi.org/project/best-cad-mcp/)
![Platform](https://img.shields.io/badge/platform-Windows-0078D4)
[![License](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)

**让智能体通过 MCP 在本机可靠地操作真实 AutoCAD 图纸。**

读取 DWG、理解结构化几何、预演受控修改、验证结果并导出视觉证据；
模型的工作状态保存在图纸之外，不往 DWG 里塞隐藏标记。

[English](https://github.com/LokmenoWer/best-cad-mcp/blob/master/README.md) · [真实示例](#真实-autocad-示例) · [快速开始](#快速开始) · [安全工作流](#受控工作流) · [工具档位](#工具档位) · [安全模型](#安全模型)

![在真实 AutoCAD 中通过 MCP 生成的法兰联轴器装配图](docs/images/live-flange-coupling-demo.png)

*真实 AutoCAD · 19 个受控阶段 · 163 个 CADPlan 步骤 · 91 个实体 · 0 个几何问题。
每个阶段都先校验和 dry-run，再明确执行并复扫。下载 [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf)
或查看[完整运行证据](examples/live-flange-coupling-demo/verification-report.json)。*

> [!IMPORTANT]
> best-cad-mcp 仍处于 Beta。它面向“操作员能审阅计划和证据”的本地受控流程，
> 不应被当作无人值守、可以直接修改重要生产图纸的机器人。

## 为什么选择 best-cad-mcp

很多 CAD 自动化只能画线、圆和矩形。真正可用的智能体还必须知道它改的是
**哪个对象**、为什么选中它，以及结果是否正确。

| 句柄优先控制 | 图纸理解 | 先证据、后信任 |
| --- | --- | --- |
| 扫描 AutoCAD 真实句柄，查询精确实体，并按句柄修改，而不是从标签或像素猜目标。 | 在本地工作区生成 CAD-IR、语义对象与图、尺寸绑定、约束和验证报告。 | 先验证和 dry-run CADPlan，再明确执行、重新扫描，并对照结构化与视觉结果。 |

服务在与 AutoCAD 相同的 Windows 账户下运行，通过 MCP stdio 通信。它原生
使用官方 MCP Python SDK 2.x，可协商 2026-07-28 协议，并保留旧版客户端
协商能力。AutoCAD 始终是真实数据源；SQLite 只保存模型私有上下文、扫描结果
和审阅产物。所有 AutoCAD 工具调用会刻意在单一事件循环线程串行执行，以保持
COM apartment 安全。

## 真实 AutoCAD 示例

**不是效果图，也不是手工 SVG。**下面三张图均来自本机真实 AutoCAD，经本地 MCP
生成、复扫并导出；计划、提示词和验证报告一起公开。

| 多视图零件 | 复杂装配 | 非 A3 自适应图幅 |
| --- | --- | --- |
| [![轴承座三视图](docs/images/readme-cad-real.png)](docs/images/readme-cad-real.png) | [![法兰联轴器装配](docs/images/live-flange-coupling-demo.png)](docs/images/live-flange-coupling-demo.png) | [![A4 法兰轮毂零件图](docs/images/a4-flanged-hub-detail.png)](docs/images/a4-flanged-hub-detail.png) |
| 主视/俯视/剖视、尺寸、填充和视觉定位。90 步，81 个实体，0 个几何问题。 | 半剖、端视、爆炸示意、8 项 BOM 和匹配引线。19 阶段，163 步，129 个语义候选。 | A4 横向零件图、真实尺寸和剖面线。8 阶段，46 步；PDF 实测 297.039 × 209.903 mm。 |
| [DWG](docs/artifacts/readme-real-cad/bearing-housing-three-view.dwg) · [CADPlan](docs/artifacts/readme-real-cad/cadplan.json) · [验证](docs/artifacts/readme-real-cad/geometry-validation.json) | [DXF](examples/live-flange-coupling-demo/flange-coupling-assembly-final.DXF) · [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf) · [报告](examples/live-flange-coupling-demo/verification-report.json) · [复现说明](examples/live-flange-coupling-demo/README.md) | [DXF](examples/a4-mechanical-detail/a4-flanged-hub-detail.DXF) · [A4 PDF](examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf) · [报告](examples/a4-mechanical-detail/verification-report.json) · [复现说明](examples/a4-mechanical-detail/README.md) |

内置 `draw-assembly-diagrams` skill 会先读取用户选择、现有模板和图纸证据，只询问
尚未确定的关键参数；图幅支持 A0–A4、横纵向及配置的自定义尺寸。模型保持真实尺寸，
图框、标题栏、视口和导出窗口从当前图幅派生，而不是复用演示坐标。

这些示例使用可复现的确定性 MCP 客户端执行受控工作流，不宣称是无脚本的一次性
LLM 直出。图纸标记 `DEMO - NOT FOR MANUFACTURE`，不声明正式符合 ISO、GB、ASME
或其他制图标准。

## 快速开始

### 环境要求

- Windows
- 已安装并授权的 AutoCAD，推荐 2020 或更新版本
- AutoCAD 与 MCP 客户端使用同一个 Windows 用户运行
- Python 3.11 或更新版本
- 支持本地 MCP 的客户端

### 安装发布包

```powershell
python -m pip install --upgrade best-cad-mcp
cad-mcp-doctor --check-autocad
```

如需覆盖层渲染和视觉审阅辅助：

```powershell
python -m pip install --upgrade "best-cad-mcp[visual]"
cad-mcp-doctor --check-autocad --require-visual-export
```

如需展开块并计算去除重叠后的有效面积，安装可选 Shapely 几何集成：

```powershell
python -m pip install --upgrade "best-cad-mcp[geometry]"
```

保持 AutoCAD 打开，然后配置 MCP 客户端启动 `cad-mcp`。

### Codex

Codex 支持全局 `~/.codex/config.toml`，也支持已信任项目下的
`.codex/config.toml`。下面是安装发布包后的最小配置，默认使用经过筛选的
`core` 工具档位：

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

编辑后重启 Codex，再用 `/mcp` 检查连接状态。配置作用域和最新字段以
[Codex 官方 MCP 配置文档](https://developers.openai.com/codex/mcp)为准。

### Claude Code 和其他 JSON 配置客户端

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

把它保存为 CAD 项目根目录下的 `.mcp.json`，并从该项目启动客户端。
`CAD_MCP_WORKSPACE_ROOT` 应指向正在处理的 CAD 项目，而不是本仓库。使用安装包
时，让进程 `cwd` 与工作区根目录都指向该项目，可以把运行文件放在一起。

<details>
<summary>从源码安装</summary>

```powershell
git clone https://github.com/LokmenoWer/best-cad-mcp.git
cd best-cad-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[visual,geometry]"
.\.venv\Scripts\python.exe -m src.doctor --check-autocad
```

源码模式下，从仓库目录运行 `python -m src.server`，或把 MCP 服务的
`cwd` 指向仓库；但 `CAD_MCP_WORKSPACE_ROOT` 仍应指向要索引的独立 CAD
项目。

</details>

## 受控工作流

![预检、扫描、预演、执行和验证工作流](https://raw.githubusercontent.com/LokmenoWer/best-cad-mcp/master/docs/images/safe-workflow.zh-CN.svg)

1. **预检**：运行 `check_runtime_environment(check_autocad=true)` 或
   `cad-mcp-doctor --check-autocad`；结果为 `ok=false` 时停止。
2. **扫描**：理解已有 DWG 前，先运行 `scan_all_entities`。需要 primitive
   grounding 或跨实体轮廓时使用 `topology_detail="full"`。
3. **理解**：构建 CAD-IR、汇总图纸、查询语义；重要目标再用
   `explain_entity` 确认。
4. **规划**：把多步修改写成 CADPlan，依次调用 `validate_cad_plan` 和
   `dry_run_cad_plan`。
5. **明确执行**：只有 dry-run 结果可接受且已获修改授权时，才调用
   `execute_cad_plan(..., allow_modify=true, transactional=true)`。
6. **复核**：重新扫描、运行几何验证、导出干净视图与覆盖层；只有操作员确实
   要持久化时才保存 DWG。

精确修改应优先使用 AutoCAD 返回的句柄，而不是从截图猜名称。视觉发现只是
证据：修改前还要确认候选实体和几何。

## 能做什么

| 领域 | 代表能力 |
| --- | --- |
| 二维制图 | 直线、多段线、曲线、圆、面域、填充、文字、尺寸、引线、表格、图层、块和属性 |
| 编辑 | 移动、复制、旋转、缩放、镜像、偏移、修剪、延伸、圆角、倒角、阵列、属性、选择集和句柄定点修改 |
| 图纸理解 | SQLite 扫描、CAD-IR v2、摘要、语义对象/图、约束、尺寸绑定、验证和修复建议 |
| 受控自动化 | CADPlan 变量、依赖、句柄捕获、前后置条件、dry-run、事务执行、撤销和回滚尝试 |
| 视觉定位 | 干净导出、自适应数字覆盖层、像素/世界坐标映射、路径和多边形定位、分块图像及 VLM 发现对齐 |
| 图片临摹 | ImageDrawingSpec、坐标标定、保真度检查、分阶段执行和源图/结果图视觉对比 |
| 机械图 | 多视图、剖视、填充、中心线、尺寸、BOM、气泡序号、布局，以及装配图提示词/技能资源 |
| 三维与输出 | 三维实体及操作、布局、打印、PDF/DXF/DWF/图片导出，以及工具结果内直接返回图片 |

### 块展开算量与有效面积

`get_effective_entities` 和 `compute_effective_area` 支持显式开启递归 INSERT
展开，不调用会修改图纸的 `.Explode()`，也不会把虚拟图元写入以 Handle 为键的
扫描数据库。虚拟记录保留 `root_insert_handle`、`source_handle` 和
`block_path`；Layer `0` 与 `ByBlock` 属性继承父级 INSERT。动态匿名块按实际
名称读取定义，路径中保留 `EffectiveName`。循环引用、超深嵌套、布局、外部参照
和标注块会跳过，并返回结构化统计或警告。

```text
compute_effective_area(
  expand_blocks=True,
  layers=["STRUCT"],
  exclude_blocks=["*TITLE*"],
  unit_to_meters=0.001
)
```

结果始终包含 `raw_sum_area`；安装 `best-cad-mcp[geometry]` 后还会返回
`effective_union_area` 和 `overlap_area`。并集按实际位置计算：不同位置的重复
插入分别计数，模型空间与块内重合轮廓只计一次。闭合多段线（含 bulge）、圆、
完整椭圆和填充边界按 `chord_tolerance` 离散，面积采用 WCS XY 投影。默认
`expand_blocks=False`，原有顶层查询行为保持不变。

### 工具档位

随仓库提供的客户端配置和示例推荐 `core`：它覆盖常规受控工作流，也更容易让
智能体稳定选对工具。为兼容旧版本，没有设置环境变量时 Python 服务会回退到
`full`。

| 档位 | 工具数 | 适用场景 |
| --- | ---: | --- |
| `lean` | 118 | 常见制图与检查任务的最小可靠工具面 |
| `core` | 215 | 推荐默认值，覆盖完整受控 CAD 工作流 |
| `full` | 326 | 全部已注册工具，包括专用和兼容性操作 |

通过 `CAD_MCP_TOOL_PROFILE=lean|core|full` 选择档位；还可以用
`CAD_MCP_TOOLS_INCLUDE` 和 `CAD_MCP_TOOLS_EXCLUDE` 做细粒度控制。

## VLM + 扫描：从“看见”到真实 CAD 句柄

**扫描回答对象是谁，VLM 帮助理解图面在表达什么。**best-cad-mcp 把两种证据放在
同一个闭环里：真实实体/拓扑/尺寸提供精确身份，干净栅格与编号覆盖层提供可见语义；
VLM 返回结构化发现后，还必须经过 schema 校验、像素到句柄定位和冲突复核。

这不是概念演示。我对本次 A4 图纸实际执行了完整流程：扫描 **35 个实体**，检测
**37 个规则语义候选**，为 **35 个实体**生成覆盖层标识，再读取真实 PNG 并提交
5 个发现。结果为 **4 个 grounded、1 个 ambiguous**；只有 4 个已定位发现被融合进
SQLite 语义图，整个审阅过程不修改 DWG。

| 模型实际读取的 AutoCAD PNG | 同一 snapshot 的真实句柄覆盖层 |
| --- | --- |
| ![A4 图纸视觉审阅原图](docs/images/a4-flanged-hub-detail-vlm.png) | ![35 个实体的编号覆盖层](docs/images/a4-flanged-hub-detail-vlm-overlay.png) |

| 视觉发现 | 定位结果 |
| --- | --- |
| 中心通孔，覆盖层 `E014` | `grounded` → 真实圆句柄 `2A1` |
| 上剖面区域，覆盖层 `E023` | `grounded` → hatch 句柄 `2AA` |
| 下剖面区域，覆盖层 `E024` | `grounded` → hatch 句柄 `2AB` |
| 右下角标题栏区域 | `grounded` → 边框句柄 `296` |
| 四孔阵列 | 保持 `ambiguous`，未融合 |

四孔阵列体现了失败关闭的价值：模型声明了四个孔句柄，但 bbox 的候选组却是另一个
单圆；两种定位证据不一致，因此系统保留歧义，而不是为了“成功率”强行接受。完整
[观察 JSON](examples/a4-mechanical-detail/vlm-review-observed.json) 与源图尺寸和
SHA-256 绑定，[验证报告](examples/a4-mechanical-detail/vlm-verification.json) 保留
候选、定位、句柄解释和语义融合结果；[审阅客户端](examples/a4-mechanical-detail/review_vlm.py)
只调用 MCP，不直接操作 COM。

轴承座示例另行保留了 90 步 CADPlan、81 个实体、零问题几何验证和坐标对齐证据。
本次重跑的像素/世界原点最大误差为 `1.869 px`，处于明确设置的 `2 px` 阈值内：
[对齐检查](docs/artifacts/readme-real-cad/view-alignment-check.json) ·
[CADPlan dry-run](docs/artifacts/readme-real-cad/cadplan-dry-run.json) ·
[几何验证](docs/artifacts/readme-real-cad/geometry-validation.json)。

### 从单张图片临摹机械图

完整路径把“不修改图纸的理解与验证”和唯一一次需要明确授权的 DWG 修改阶段
分开，执行后再通过重新扫描和视觉差异比较闭环。本 README 不把生成的流程图当成
临摹证据；真实运行应保留源栅格图、`ImageDrawingSpec`、经过验证和 dry-run 的
CADPlan、结果 DWG 与最终 AutoCAD 导出。

典型循环如下：

1. 调用 `prepare_image_trace(image_path, domain="mechanical")`；
2. 用 `prepare_visual_semantic_context` 和 `get_trace_source_image` 检查全局图与
   tile；
3. 生成 `ImageDrawingSpec/v1`，测量坐标时原样回传该图像的
   `source_ref_template`；
4. 调用 `validate_image_drawing_spec`，再调用 `submit_image_drawing_spec`；
5. 调用 `compile_image_spec_to_cad_plan`；
6. 调用 `validate_image_fidelity_contract(spec, cad_plan)`；
7. 调用 `validate_cad_plan`，再调用 `dry_run_cad_plan`；
8. 获得授权后才调用
   `execute_cad_plan(..., allow_modify=true, transactional=true)`；
9. 重新扫描、验证，并把最终 AutoCAD 导出与源图对比。

不能因为 JSON 合法就直接执行临摹。先检查视图数量、对称性、尺寸、中心线、
孔位，以及源图与渲染图的保真度。

## v1.6 视觉定位

v1.6 引入图纸级边界拓扑：能从多个实体、直线-直线与受支持的直线-曲线交点和
闭合环中组装轮廓。需要 primitive 关系时使用
`scan_all_entities(topology_detail="full")`。定位证据现在包含真实路径/多边形
几何、多句柄候选、自适应覆盖层，以及支持 tile 的像素/世界坐标契约。

这会提高机械轮廓的选择质量，但视觉并不会因此变得绝对可靠。重要修改仍应遵循：

```text
视觉发现 -> 定位候选 -> explain_entity -> 按句柄修改
```

默认 VLM 审阅提示词为 `vlm_review_drawing/v3`。快照 schema 版本会直接返回在
工具结果中；覆盖层 schema 版本存放在工具结果所引用的 sidecar 文件内，严格
消费者可以据此识别契约变化。

## 安全模型

- 修改已有图纸前先读取和扫描。
- 原始命令、删除、purge、audit、保存、关闭和 `execute_cad_plan` 应保留
  客户端明确审批。
- 修改前验证并 dry-run 计划。
- 精确目标使用返回句柄和结构化几何。
- 修改后重新扫描，不使用过期 SQLite 记录。
- 模型私有笔记和空间标注保存在 `.cad_mcp/`，不写入可见 DWG 几何、XData
  或隐藏图层。
- 保存和关闭是两个独立的操作员决定。
- 顶视/平面模型空间是最可靠的定位场景；视图 twist、自定义 UCS、三维几何和
  复杂布局视口会降低置信度。

事务和回滚能降低风险，但无法保证从每一种 AutoCAD 或 COM 故障中恢复。
重要图纸请先使用副本。

## 已知局限

- **视图定位仅在顶视/平面模型空间下精确。**未加 twist 的平面视图能提供数值稳定的
  世界↔像素映射；视图 twist 会被纳入映射并标记；非平面与三维视图退化为二维平面
  近似，返回 `transform_confidence=low` 与显式警告；布局（paperspace）视口映射
  尚不完整支持。这些场景下应携带返回的 `limitations` 与置信度，而不是声称精确定位。
- **栅格覆盖层需要 `[visual]` extra。**缺少 Pillow/cairosvg 时，覆盖层降级为 SVG
  回退并给出警告；WMF 导出依赖 Windows 原生 GDI+ 转换路径。
- **尺寸绑定是启发式的。**尺寸按证据和置信度匹配到候选几何；歧义或无法绑定的
  尺寸按设计保持 `unknown`，绝不会被误报为已满足。
- **语义检测是确定性的、基于规则的。**更丰富的对象（长圆孔、螺栓圆周阵列、墙体、
  门、线缆、标题栏、BOM 表格）以带置信度的候选形式报告，不是保证性分类，且服务器
  内部不运行任何外部模型。
- **CADPlan 只执行固定操作集。**高级三维实体、布尔运算、修剪/延伸、布局编辑、
  打印出图和保存/打开不属于计划操作，这些请直接使用对应 MCP 工具。
- **回滚是尽力而为的。**事务执行基于 AutoCAD undo mark（`StartUndoMark`/
  `EndUndoMark` + undo），无法保证从每一种 COM 或 AutoCAD 故障中恢复；失败的计划
  总会返回 `completed_steps` 供检查。
- **扫描有上限。**`scan_all_entities` 遵循 `max_entities`，超出上限时报告
  `truncated`；`topology_detail="full"` 在大型图纸上开销较大，默认应使用 summary 拓扑。
- **图片临摹依赖 Agent 侧 VLM 与标定。**服务器负责准备、验证、编译和保真约束，
  从不调用模型提供商。没有可靠尺寸标定时，临摹图纸会携带比例警告，不得声称具备
  真实工程比例。
- **仅限 Windows + AutoCAD COM。**工具调用在单一 COM 线程上串行执行，服务器必须与
  AutoCAD 运行在同一 Windows 账户；托管 CI 无法覆盖真实 COM 路径——真机冒烟基准需通过
  `scripts/verify_cad_understanding_workflow.py` 在本机运行。

## 工作区与数据

`CAD_MCP_WORKSPACE_ROOT` 控制
`<workspace>/.cad_mcp/workspace.db`。默认日志、视觉导出和图片临摹产物则相对
MCP 进程 `cwd` 写入 `cad_mcp.log`、`cad_visual_exports/` 和
`cad_image_traces/`。

外部 CAD 项目不会自动获得忽略规则。项目使用 Git 时请加入：

```gitignore
.cad_mcp/
cad_mcp.log
cad_visual_exports/
cad_image_traces/
```

数据库用于连接多轮上下文和工具结果，但 AutoCAD 才是真实来源。如果图纸在
服务之外发生变化，使用存储实体前应重新扫描。看到旧版根目录
`autocad_data.db` 警告时，应先核对迁移，再单独归档旧文件。

## 常见问题

| 现象 | 检查 |
| --- | --- |
| 升级后服务导入失败 | 使用客户端实际调用的同一个 Python 环境运行 `cad-mcp-doctor --json`。best-cad-mcp 1.7+ 要求 MCP Python SDK `>=2,<3`；若 `mcp_sdk_version` 被阻断，请升级包/环境并重启客户端。 |
| AutoCAD 已打开但不可用 | 运行 `cad-mcp-doctor --check-autocad`；确认两个进程使用相同 Windows 账户和权限级别。 |
| 服务暴露的工具太多 | 设置 `CAD_MCP_TOOL_PROFILE=core` 或 `lean`，再重启客户端。 |
| 视觉导出不可用 | `[visual]` 提供 Pillow 栅格覆盖层。在 Windows 上，AutoCAD WMF 会使用原生 GDI+ 回退；ImageMagick/Wand、Inkscape 或 LibreOffice 可作为替代路径。检查 `get_vision_capabilities()` 的 `wmf_to_png_available`；也可先导出 PDF 再外部栅格化。 |
| 查询返回旧实体 | 激活目标图纸并重新运行 `scan_all_entities`。 |
| MCP 从错误目录启动 | 只有源码开发时才把 `cwd` 指向仓库；`CAD_MCP_WORKSPACE_ROOT` 始终指向 CAD 项目。 |
| 计划被拒绝 | 运行 `validate_cad_plan`，检查具体失败步骤，修正后再次 dry-run。 |

输出机器可读诊断：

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

Release 发布流程会校验版本、运行非 COM 测试（`autocad_com` 标记保留给本机
实时 CAD 检查）、验证原生 modern 与 legacy MCP stdio、构建并干净安装 wheel，
再用 Twine 检查并发布到 PyPI 和 MCP Registry。由于 hosted runner 没有
AutoCAD，实时 AutoCAD 预检与 CADPlan 验证必须在本机完成。

欢迎贡献。行为变化请加入回归测试，并保持“扫描 → 规划 → 验证 → 复核”的
安全模型。

比较模型能力时，使用 [agent 闭环评测指南](docs/agent-benchmark.md) 固定图纸、
源码、skill 和 prompt，再记录独立复核的真实运行结果。离线评测记录工具会保留
未执行和未知状态，不把合成 grounding 测试或固定 CADPlan 演示当作模型评测。

## 致谢

模型私有标注和 pointer-style CAD 上下文设计在概念上参考了公开的
[Pointer-CAD](https://github.com/Snitro/Pointer-CAD) 项目和论文。本仓库没有
复制 Pointer-CAD 源码。

## 许可证

MIT。见 [LICENSE](https://github.com/LokmenoWer/best-cad-mcp/blob/master/LICENSE)。
