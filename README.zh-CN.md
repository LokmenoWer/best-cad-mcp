[English](README.md) · **简体中文**　|　[安装](#安装) · [下载交互演示](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html) · [打开整张图纸](examples/planetary-drive/orbit-10.pdf) · [演示实测](docs/validation-v1.10.0.md) · [v1.11.0 版本说明](docs/releases/v1.11.0.md)

[![best-cad-mcp v1.10.0。行星减速器拆解示意，橙色引线指向端盖上要扩大的安装孔。](docs/images/orbit-hero-zh.jpg)](examples/planetary-drive/README.md)

**best-cad-mcp 让 AI 智能体直接操作 Windows 上的 AutoCAD。** 它能读取当前 DWG，列出准备修改的对象，改完再从 AutoCAD 读回尺寸和坐标。

> 把端盖上的八个安装孔从 Ø9 扩到 Ø10。孔心不动，沉孔、齿形和明细表都保留。

我们用 AutoCAD 2020 在一张含 **525 个图元**的装配图上执行了这条要求。编译器生成八步改孔计划，每一步都绕原圆心放大一个圆。独立比对两版 DXF 的模型空间几何，只有这八个圆的半径发生了变化。

![端盖上需要修改的八个圆，句柄从 98 到 9F。右侧叠放了 98 号孔修改前后的实际轮廓，蓝色虚线是原孔，橙色实线是新孔。](docs/images/orbit-proof-zh.png)

| 要核对的事 | 实测结果 |
| --- | --- |
| 选对了哪几个圆？ | 句柄从 `98` 到 `9F`，没有新增或删除图元。 |
| 孔心偏了多少？ | 八个孔的最大中心偏移为 **0 mm**。 |
| 其他地方变了吗？ | 另外 **517 个图元**的比对字段一致，原生明细表的 60 个单元格也逐个核对过。 |
| 再提一次同样的要求呢？ | 保存、关闭、重开并重扫后，编译器返回 `satisfied`，待执行 **0 步**。 |

[改前 DWG](examples/planetary-drive/orbit-09.dwg) · [改后 DWG](examples/planetary-drive/orbit-10.dwg) · [逐孔实测记录](examples/planetary-drive/verification.json) · [独立 DXF 比对结果](examples/planetary-drive/dxf-verification.json)

**改到一半中断了怎么办？** [下载离线演示页](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html)，用浏览器打开，切到「中断恢复」。默认显示实机中断时的状态。第三个孔已经改好，进程却没收到确认。点选任意孔，就能看到剩余计划。这里回放的是从两版 DXF 取数后，[穷举 256 种完成状态得到的编译结果](docs/evidence/v1.10.0/feature-recovery.json)。也可以[下载整套图纸和演示](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip)。

## 安装

准备一台 Windows 电脑、Python 3.11 或更高版本，以及支持 ActiveX 的正版桌面版 AutoCAD。先启动 AutoCAD，等它空闲，再用同一个 Windows 账户运行下面两条命令。模型由你使用的 MCP 客户端提供，服务通过本机标准输入输出通信。

```powershell
python -m pip install --upgrade "best-cad-mcp[geometry,visual]==1.11.0"
cad-mcp-doctor --check-autocad
```

`geometry` 提供去重叠面积计算，`visual` 用于查看栅格图像。只做常规绘图和编辑也可以安装基础包。把下面的 `C:\CAD\Demo` 换成一个**已经存在、可写的项目目录**，保存配置后重启客户端。通过 pip 安装的用户升级时，重新执行上面两条命令并重启客户端即可。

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

<details>
<summary>在 Codex 中配置，或排查找不到启动程序的问题</summary>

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

如果客户端找不到 `cad-mcp`，在 PowerShell 里运行 `(Get-Command cad-mcp).Source`，把输出的完整路径填入 `command`。JSON 里的反斜杠要写两次。连接失败时，先检查 AutoCAD 有没有弹窗正在等待操作，再运行诊断命令。

</details>

**第一次可以先试只读操作。** 在 AutoCAD 里选中一个尺寸标注，让智能体告诉你当前图纸的路径、选中对象的句柄、实际测量值和覆盖文字，先别改图。

## 写入前复核几何

**v1.11.0 新增。** 如果有人在上次扫描后移动了孔，重新扫描后可以只改孔径，保留新孔心。计划也能从已有几何读取尺寸，并在写入前重新核对。操作中断时，先对照执行记录和重扫结果，再决定哪些步骤仍需执行。

[可运行的 CADPlan 示例](docs/reviewed-cad-plans.md) 包含圆心连线、有符号偏移标注、参数化挡板和回执丢失后的重规划。已有坐标调用和普通计划可沿用原参数。

- 完整扫描后，用 `geometry_refs` 和步骤的 `ref_args` 指定几何来源，也可用 `parameters` 和 `derived` 计算数值。先校验再预演。若返回 `data.reviewed_plan`，核对来源和目标后原样传回，显式授权并使用新请求号。
- 四种配置均可用 `explain_entity(handle, include_validity=true)` 检查批注。建议的新边号需人工确认并重新预演。`lean`、`core`、`full` 开放私有批注更新。
- 用 `compile_cad_workflow` 的完整绑定和 `patch` 只改选定直径。失败后先查 `get_cad_plan_run`，确认执行已停并重扫。已核实的绑定设计可用 `replan_from` 生成新的只读提案。
- **请重新生成缺少计划级圆检查的旧半径和直径修复提案。** 旧提案无法核实原圆心是否仍在原位。普通手写缩放仍支持任意有效基点。

各配置的工具名称和成员保持不变。升级前可查阅[新增可选参数](docs/evidence/v1.11.0/client-upgrade.json)和[分阶段离线验收记录](docs/validation-reviewed-plans.zh-CN.md)。

## 1.10.4 升级提示

图像工具现在[分别配置参考图和导出目录](#配置图像目录)。升级后请重启服务，重新导出视图，再按快照 ID 取图。离线 WMF 映射仍可查询坐标。要确认本次是否生成了新图，请检查 `visual_evidence_generated`。

## 1.10.3 升级提示

同一填充图元中，两个共边或共角的相邻区域现在都会计入面积。如果之前用过这类填充的面积统计结果，建议升级后重新计算。生成 AutoLISP 命令时，`1000000.000001` 和 `1000000.000002` 这样的相近坐标也能保留差异。

## 1.10.2 升级提示

用 `bind_all_dimensions` 保存已核实的尺寸引用，重扫图纸副本后可批量复核。基准代号 `A-B` 不再触发建筑图分类。[图面检查](#复核开放轮廓和跨图元标注)支持检测穿过文字框的圆和圆弧，重复直线只扣一次分，修复建议会保护填充边界。还可查看[扫描和 PDF 检查结果](#查看分类扫描和打印结果)。

## 1.10.1 升级提示

开放多段线默认交给人工复核。若原有流程需要闭合轮廓，请用 `boundary_handles` 指定已确认的边界。跨图元标注、公差框避让和明细表排版的用法见[制图示例](#复核开放轮廓和跨图元标注)。

## 1.10.0 怎么改一张已有的图

### 把设计要求和当前图纸对上

`compile_cad_workflow` 会把设计参数和完整扫描结果对照。缺少的特征可以新建，参数有变化的特征可以单独修改。已经满足要求时，执行计划为空。候选对象不唯一时，先停下来核对。

例如，`hole_003` 表示端盖的第三个安装孔。它和原生圆的对应关系只在**指定图纸的相应版本**里有效。我们专门把 DWG 另存了一份，保留所有相同的句柄。拿原图的计划去修改副本时，[服务拒绝了这次写入](docs/validation-v1.10.0.md)。

**预演和执行可以用同一个短编号。** 设 `compact=true` 后，服务临时保存完整计划，智能体无需在每次调用时重写坐标。八孔示例的 `plan` 参数从 [5,191 字节缩到 83 字节](docs/validation-v1.10.0.md#plan-size-and-review)，预演仍会列出每一步。编号只在原服务、图纸、会话、线程和那次扫描内有效，最长保留 30 分钟，缓存满时可能提前失效。

<details>
<summary>展开复现实测的八步改孔计划</summary>

打开 [orbit-09.dwg](examples/planetary-drive/orbit-09.dwg) 的工作副本，在 AutoCAD 中切到「模型」选项卡，确认单位为毫米。执行 `scan_all_entities`，传入 `detail_level="standard"`，等扫描完整，再把下面的请求交给 `compile_cad_workflow`。

```json
{
  "spec": {
    "kind": "flange",
    "center": [339.5, 184],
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

1. 确认 `status="satisfied"`，一起保留返回的 `bindings` 和 `binding_id`。
2. 把 `spec.hole_diameter` 改为 `10`。在 `spec` 旁边加上原来的 `bindings` 和 `binding_id`，再加 `"compact": true`，重新调用 `compile_cad_workflow`。检查 `data.changes` 里有八个孔要改、三个圆要保留。
3. 把返回的 `data.plan` 原样作为 `plan` 参数，依次调用 `validate_cad_plan` 和 `dry_run_cad_plan`。预演会展开八步 `scale_entity`，逐一核对句柄、圆心和比例。参考[示例](examples/planetary-drive/generate_demo.py)，检查编译器自动生成的 `preserve` 是否包含外圆、中心孔和轮毂。要在 AutoCAD 里核对选中了哪八个孔，再调用一次 `dry_run_cad_plan`，在 `plan` 旁加上 `"target_display": "show"`。改为 `"clear"` 可取消临时高亮。两次调用都保留实体原色。
4. 确认计划后，用 `execute_cad_plan` 执行，传入 `allow_modify=true` 和新的 `request_id`。读回各个图元并另存为新 DWG。使用 `agent` 配置时，在 AutoCAD 里手动关闭并重开新文件。重新扫描后，只传更新为 Ø10 的 `spec` 进行编译。新文件有自己的绑定，预期返回 `satisfied`，待执行零步。
5. 如果调用超时，重连时沿用同一工作区、会话和线程。先调用 `get_document_info` 确认仍在原图，再用原请求编号查询 `get_cad_plan_run`。确认执行已停止后，复量各孔、检查撤销结果，重新扫描。带上原来的绑定信息和 Ø10 目标重新编译。只对确认过的剩余步骤使用新请求编号。

内置的 `flange`、`ring`、`bolt_circle` 和 `hole_grid` 四类设计会在世界坐标的 XY 平面、标高 0 处创建可编辑的圆。齿轮、剖面等其他几何可以用 CADPlan 组合，给中间结果命名，再声明依赖和验收条件。[P-018 示例](examples/planetary-drive/README.md) 展示了两种方式如何配合。

</details>

### 第三步没收到成功回执，该从哪一步继续？

我们在测试副本上关闭自动回滚，故意让第三步校验失败，再换一个 MCP 进程接手。`get_cad_plan_run` 只确认了两步，但重新测量发现，第三个孔 `9A` 也已经是 Ø10。如果跳过检查，单独重做第三步的缩放，就会再次放大这个孔。

![第三个孔已改但没有成功回执。重扫测得三个直径 10 的孔，后续计划仅修改剩余五孔。](docs/images/orbit-recovery-zh.png)

[这次实机续做](docs/evidence/v1.10.0/continuation.json) 拒绝了重复请求和过期扫描。重新扫描并带上原来的特征绑定后，新计划只改 `9B` 到 `9F`，还会核对前三孔、外圆、轮毂和中心孔。另做的 [256 种中断状态对照](docs/validation-v1.10.0.md#what-happens-after-an-interruption) 覆盖了八个孔所有完成或未完成的组合。

### 改标注文字时，保留真实测量值

端盖中心孔的实测直径是 **40 mm**。在副本上把标注写成 `42 ±0.1`，默认计划检查发现文字和孔径不符，执行了撤销。随后重新读取圆和标注，确认孔径、自动文字和原位置都已恢复。[查看这次拦截和回读](docs/evidence/v1.10.0/cover-label.json)。

下面是同一份 DWG 三次改字后，保存、关闭、重开，再由 AutoCAD 出图的结果。中间的 `<>` 会跟随标注的实际测量值，左边手动填写的数字不会。

![同一中心孔的三次原生出图。写入 40 ±0.1，移动并加 REF 前缀，清除覆盖后自动显示直径 40。](docs/images/orbit-label-zh.png)

打开[离线演示](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018.html)的「标注核验」，切换同一位置的三次出图，对照保存在图里的显示文字。[图纸包](https://github.com/LokmenoWer/best-cad-mcp/releases/download/v1.10.0/P018-drawings.zip) 的 `labels/` 文件夹里有这三个状态的 DWG 和 PDF。解压后打开 `Checks-ZH.html`，搜 `1EA` 可对照标注读数，搜 `set_dimension_text_override` 可查到测试这个工具的场景。

修改自己的图纸时，先选中尺寸标注，改前改后各调用一次 `get_dimension_measurement`。

| 操作 | 调用方式 |
| --- | --- |
| 给实测值加前缀，让数值继续跟随几何 | `set_dimension_text_override`，传 `text="REF <>"` |
| 去掉文字覆盖，恢复自动显示 | `set_dimension_text_override`，传 `text=""` |
| 移动标注文字，保留已有引线 | `set_dimension_text_position`，传句柄和目标世界坐标 |
| [添加或移除引线](docs/evidence/v1.10.0/dimension-leaders.json) | 同一工具传 `with_leader=true` 或 `false`。只改引线时传原坐标 |
| 单独改一条普通文字或多行文字 | 在 `full` 配置下用 `set_text_properties`，传 `handle` 和 `text` |

[实测的八种标注](scripts/verify_dimension_edits.py) 在保存重开后都保留了原测量值。再[独立读取 DWG 的显示文字](docs/evidence/v1.10.0/native-dwg.json)，直径 20 mm 的标注显示 `REF ∅20`，半径 10 mm 的标注显示 `REF R10`，清除覆盖的标注恢复显示 `40`。

[标注逐项读数](docs/evidence/v1.10.0/dimension-edits.json) · [按方法名和代码行查 COM 实测](docs/evidence/v1.10.0/dispatch-counts.md) · [核查范围与需人工操作的项目](docs/autocad-compatibility.md)

## 打开整张装配图

[![AutoCAD 原生导出的 P-018 A1 图纸，含三行星齿轮组、通过行星销的轴向剖面、端盖、啮合放大图和八项明细表。](docs/images/orbit-sheet.png)](examples/planetary-drive/orbit-10.pdf)

**P-018 行星减速器**采用 18 齿太阳轮、三个 21 齿行星轮和固定的 60 齿内齿圈。[齿形测试](tests/test_planetary_profiles.py) 检查了一个啮合周期内的轮廓间隙。上面这张图由 AutoCAD 出图，页首的三维拆解示意另用导出的轮廓制作。图纸用于概念验证，未给出制造公差和载荷校核。

[放大查看 A1 PDF](examples/planetary-drive/orbit-10.pdf) · [改前 DXF](examples/planetary-drive/orbit-09.DXF) · [改后 DXF](examples/planetary-drive/orbit-10.DXF) · [生成与核验步骤](examples/planetary-drive/README.md)

<details>
<summary>以前的 AutoCAD 案例</summary>

- [图纸与视图坐标映射](docs/images/readme-cad-real.png)
- [联轴器装配图](docs/images/live-flange-coupling-demo.png)，分 19 个阶段，共 163 步 · [A3 PDF](examples/live-flange-coupling-demo/flange-coupling-assembly-readme-demo.pdf)
- [法兰轮毂详图](docs/images/a4-flanged-hub-detail.png)，纸面尺寸 297.039 × 209.903 mm · [A4 PDF](examples/a4-mechanical-detail/a4-flanged-hub-detail-showcase.pdf) · [编号叠图](docs/images/a4-flanged-hub-detail-vlm-overlay.png) · [看图记录](examples/a4-mechanical-detail/vlm-review-observed.json) · [核验结果](examples/a4-mechanical-detail/vlm-verification.json)

</details>

## 选择客户端能看到的工具

| `CAD_MCP_TOOL_PROFILE` | 工具数 | 适合的工作 |
| --- | ---: | --- |
| `agent` | 63 | 初次使用、规划、看图、修改和复核 |
| `lean` | 125 | 常规制图 |
| `core` | 222 | 不设环境变量时的默认配置 |
| `full` | 331 | 专项操作，包含交互工具 |

`recommend_cad_tools` 接受中英文请求。用 `get_tool_help` 可以查看 `cadplan.draw_circle` 这类计划步骤的参数。配置档决定工具是否展示，`CAD_MCP_TOOLS_EXCLUDE` 显式排除的操作在计划里也会被拦截。只接入可信客户端。

- **动手前**，先核对活动文件和单位，在副本上操作。框选可能漏掉视口之外的对象，先缩放到目标区域，再核对句柄。
- **外部改图后**，重新扫描并刷新特征绑定。大图用 `scan_id` 和 `offset=next_offset` 续读，用 `build_drawing_ir` 分页筛选。
- **导出大图索引时**，给 `export_drawing_ir` 传入 `expected_scan_id`，每页另存一个文件。根据回执里的 `pages.entities.next_offset` 续读。[每页最多 10 万个图元](docs/releases/v1.10.0.md#read-a-large-drawing)。整图计划验收仍要求一次完整扫描，图元总数不能超过 10 万。
- **自研客户端从 1.9.1 升级时**，先检查 `isError`，再从 `structuredContent.result` 读取对象。若要沿用原来每页 1,000 个图元和全部 11 个数据部分，给 `build_drawing_ir` 传 `profile="full"` 和 `entity_limit=1000`。[兼容旧版的读取示例](docs/releases/v1.10.0.md#existing-clients)
- **使用 `full` 配置从旧版升级时**，注意 `delete_selection_set` 会移除选择集并保留图元，`clear_selection_set` 会清空选集。要删除集内图元需显式调用 `erase_selection_entities`。只读搜文字时传 `find_text(pattern="REF", highlight_color=0)`。
- **保护项目数据**。图纸索引、私有批注和执行记录放在 `<CAD_MCP_WORKSPACE_ROOT>/.cad_mcp/` 下。哪些内容会发给外部模型取决于客户端设置。同一工作区可以共享图纸缓存。如果客户端没有提供会话和线程编号，各聊天还会共用默认执行记录。需要分开记录时，分别设置 `CAD_MCP_CONVERSATION_ID` 和 `CAD_MCP_THREAD_ID`。中断重连时沿用原值。

### 配置图像目录

服务端将参考图和导出产物分开管理。下表中的默认目录位于 `CAD_MCP_WORKSPACE_ROOT` 下。未设置工作区时，使用服务进程的工作目录。

| 服务端环境变量 | 默认目录 | 用途 |
| --- | --- | --- |
| `CAD_MCP_IMAGE_INPUT_ROOTS` | `cad_image_inputs` | 允许 `view_image`、`prepare_image_trace` 和 `draw_raster_image` 读取参考图 |
| `CAD_MCP_IMAGE_OUTPUT_ROOTS` | `cad_visual_exports` | 保存视图、叠图、切片、描图产物和预览图 |

每个变量可指定多个本机绝对目录，设置后会替换对应的默认目录。Windows 用 `;` 分隔，Linux 用 `:` 分隔。相对文件名以第一个目录为基准。旧客户端可继续传入任一允许目录内的绝对路径。请使用自己控制的专用目录，避开符号链接、Windows 联接点、其他重解析点和硬链接文件。输入目录只放允许模型查看的图片。

例如，工作区为 `C:\CAD\Demo` 时，默认可把参考图放在 `C:\CAD\Demo\cad_image_inputs\part.png`，然后调用 `view_image(path="part.png")`。复查导出图时，向 `get_snapshot_image` 传入 `snapshot_id`。输出路径本身不授予读取权限。

服务进程在内存中保留最近 256 份快照和描图的来源记录，并按工作区、图纸、会话及线程隔离。服务重启、记录被淘汰或文件被替换后，需要重新导出或准备描图。离线 WMF 模式仍可提供坐标映射。判断是否有新图像时，请检查 `visual_evidence_generated`。

### 复核开放轮廓和跨图元标注

`propose_repair_plan(issue_ids=[])` 仍会检查全部问题。开放多段线默认进入 `manual_review`，计入 `review_count`，不扣分。确认设计意图后，在 `boundary_handles` 传入要闭合的句柄。只有至少三个顶点、同标高、无自交且面积非零的直边轮廓会生成闭合步骤。执行前会重新读取顶点、图层和开放状态，执行后检查 `Closed`。

例如，键槽的直边长 94 mm，圆头半径 6 mm。要从左端面量到圆头最右端，可给 `add_linear_dimension` 的 CADPlan 步骤传入以下参数。两个句柄代表直边和圆弧，也可用先前步骤的 `$变量`。

```python
dimension_step = {
    "op": "add_linear_dimension",
    "args": {
        "x1": 154, "y1": 302, "x2": 254, "y2": 302, "text_x": 204, "text_y": 330,
        "feature_refs": [{"handle": "ECB", "snap": "start"}, {"handle": "ED1", "snap": "max"}],
    },
}
```

- 依次指定两个特征。直线支持 `start`、`end`，圆和圆弧支持 `center`，正 Z 法向的曲线还支持沿测量方向的 `min`、`max` 极点。工具核对两条尺寸界线、圆弧范围和缩放后的测量值。引用随同一文档最近 256 个对齐标注暂存，不写入 DWG。重开后可用 `bind_dimension_to_geometry` 的 `feature_refs` 单次复核。
- **批量复核尺寸**。完整扫描原图后调用 `bind_all_dimensions`，保存 `data.reference_snapshot`。快照只包含已核实的显式特征引用。若要手工指定，传入 `feature_refs_by_handle={"107B": dimension_step["args"]["feature_refs"]}`，将示例中的 `107B` 换成实际标注句柄。每个尺寸的投影跨度乘 `DIMLFAC` 后应等于原生测量值。
- **重开或另存后**，用相同的扫描选项完整扫描副本，把保存的整个对象作为 `reference_snapshot` 传给 `extract_drawing_constraints`，再运行 `check_drawing_constraints`。只想查看绑定时可传给 `bind_all_dimensions`。快照指纹允许路径、工作区和独立文字变化，核对非文字图元的句柄、类型、图层、几何和引用表。匹配失败会保留原有约束缓存。直接传入的 `feature_refs_by_handle` 视为本次新选取的特征，两种输入只能选一种。
- **文字净空**。在 CADPlan 顶层或 `validate_geometry` 传入 `annotation_boxes=[{"bbox":[165,285,194,293],"handles":["A1","A2"]}]`。使用实际文字的轴对齐外接框和所属句柄，避免把箭头和尺寸界线框进去。其他直线、XY 平面内的圆和圆弧、可定位的对齐或旋转尺寸线进入框内会触发高严重性问题。仅接触边界时放行。`validation_report.coverage.annotation_overlap` 给出检查范围和状态，未传框时为 `missing_input`。
- **重复线**。同一对直线只扣一次分，`evidence.reasons` 保留重复和完全重叠两个原因。`passed` 只反映是否存在高严重性或严重问题，仍需看 `issue_count`。用 `checks=["partial_line_overlaps"]` 单独复查部分共线重叠，不扣分。涉及填充时用 `detail_level="full"` 重扫，修复计划会保留填充引用的边界，引用不明时转为人工复核。
- `extract_drawing_constraints` 和 `check_drawing_constraints` 默认返回全部结果。传 `detail="issues"` 只取违反和待核项，传 `detail="summary"` 只取计数。两者都保留完整缓存。
- `add_table` 可分别设置 `unmerge_title=true` 和 `cell_alignment=5`，拆分首行并将全表居中。若创建后失败，先检查 `structuredContent.partial_table` 的句柄、阶段和从零计的行列。用 `copy_dimension_style(source="document", new_name="Assembly")` 保存当前文档覆盖值，省略 `source_name`。
- 中断后查看 `get_cad_plan_run` 的 `run.evidence`。其中 `phase` 标明失败位置，`undo_requested` 只表示已请求撤销。核实原图并重扫后再决定剩余工作，避免重放未确认步骤。

### 查看分类、扫描和打印结果

- `summarize_drawing` 与 `analyze_drawing_intent` 返回首选领域、前两名分差 `domain_score_margin` 和命中来源 `evidence_sources`。`relative_score` 和兼容字段 `confidence` 表示相对最高分的比例。`A-`、`E-` 和 `S-` 只匹配图层名前缀。
- 在扫描回执、CAD-IR 的 `quality.coverage.scan` 和 CADPlan 的 `data.validation_summary.scans` 查看图纸与扫描 ID、`cache_hit` 和 `entity_count_delta`。原生扫描始终重新读取。净变化只统计同一图纸前后两次完整扫描的数量差，没有可比基线时为 `null`。计划还列出各次扫描耗时。
- 为 `export_pdf` 或 `plot_to_file` 设置 `strict_pdf_check=true`，额外严格读取 PDF 目录和页面树。重复的 `/PageMode` 等兼容性问题会写入 `structuredContent.warnings`。原有页面验收规则保持不变。

## 开发与验证

[第三个孔没收到回执，从哪一步继续？](docs/agent-architecture.zh-CN.md) 结合实测和论文，解释特征绑定、计划预演和中断恢复，也对比了直接写脚本能做到什么。[实测报告](docs/validation-v1.10.0.md) 将本地数据库耗时和 AutoCAD 实机操作分开统计。在 AutoCAD 2020 上，[交替扫描这张 525 图元的装配图](docs/validation-v1.10.0.md#standard-scan-in-autocad)，启用页内接口缓存后，中位数从 21.77 秒降到 10.92 秒。

在两版 P-018 的本地数据库里，[单独匹配直径标注 `1EA`](docs/validation-v1.10.0.md#binding-a-real-dimension) 都从 154 个候选中找到了圆 `96`，用时比 1.9.1 缩短到原来的 **1/106 至 1/93**。批量匹配四条标注时，有一条结论发生了变化。[看图了解为什么 116 mm 的跨距不该绑到 122 mm 的中心线上](docs/agent-architecture.zh-CN.md)。

<details>
<summary>展开查看合成样本的提速和适用范围</summary>

用 24 个标注匹配 250 个圆，三种场景的中位提速为 **1,300–4,160 倍**。缩到 3 个标注和 16 个圆，提速为 **19–73 倍**。单独对比叠图模块，从 4,000 条线生成 15 个图元片段时，中位提速为 **2,747 倍**。完整区域查询提升 **18–28 倍**，单条多段线同时生成实体和片段叠图时为 **0.99 倍**。AutoCAD 启动、绘图和出图的时间另计。

</details>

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

[实机验收](docs/autocad-compatibility.md) · [智能体评测](docs/agent-benchmark.md) · [仅限独立 EXE 的升级脚本](scripts/upgrade_cad_mcp.ps1) · [MIT 许可](LICENSE)

私有批注和基于指针的图纸上下文设计参考了 [Pointer-CAD](https://github.com/Snitro/Pointer-CAD)。
