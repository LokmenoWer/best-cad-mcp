# 几何引用与计划恢复的离线验收记录

基线为 `master` 上的 `ff809465acc1c3b0e548bab84740ef794ec00d2f`，项目版本 1.10.4。测试环境为 Windows 11、Python 3.13.7、MCP 2.0.0、pytest 9.1.0、Ruff 0.16.4。采用临时 SQLite、真实计划编译与执行器、MCP 客户端和模拟的 AutoCAD COM 文档。没有打开用户图纸，没有发布或推送。

本轮没有取得单独的历史 Python 文件，依据阶段说明中的尺寸、句柄和失败现象重建 [正式回归](../tests/test_pointer_cad_audit.py)。用例断言修复后的结果。参考 [可运行的旧客户端、几何引用、补丁和安全重规划示例](reviewed-cad-plans.md)。

## 分阶段结果

各阶段按表中顺序实施。失败列记录实现之前实际运行的新测试。同一测试可能在多个阶段复跑，下表数字不能相加。下文的“写入次数”统计模拟 COM 几何操作，SQLite 查询与执行记录另计。

| 阶段 | 现状或失败复现 | 主要代码、依赖与处理 | 相关套件通过 | 全量离线通过 |
| --- | --- | --- | ---: | ---: |
| 0 | 先检查当前源码、CI 和工具集合，建立旧调用样本 | `scripts/compare_tool_contracts.py` 在四个独立进程比较工具契约。`tests/conftest.py` 和 `cad_samples.py` 隔离 CAD 数据与模拟文档 | 333 | 2,895 |
| 1 | 18 项失败，1 项通过。旧提案可将已移动圆心推到 X=42，早期批注漏查 | `constraints.py` 与 `plan.py` 增加原图和目标圆前后检查。`analysis.py`、`common.py` 先按句柄筛选再限量 | 499 | 2,917 |
| 2 | 缺少引用解析模块，测试收集报错 | `geometry_refs.py`、`geometry_read.py`、`geometry_signatures.py` 使用同一读取快照。`image_evidence.py`、`view_grounding.py` 校验有凭据的明确对象 | 317 | — |
| 3 | 9 项失败，缺少批注有效性和重定位 | `cad_database.py`、`annotation_signatures.py` 在私有附表保存几何，复用阶段 2 规则，旧库可重复打开 | 474 | — |
| 4 | 24 项失败，7 项通过。旧计划拒绝引用字段 | `plan_compiler.py` 编译引用并绑定审阅证据。`plan_contract.py`、`plan_graph.py` 和 `plan.py` 复核禁用项、读写、别名和原生回读 | 690 | 3,002 |
| 5 | 首个用例因不接受补丁而失败。随后检出整数和浮点法向导致指纹不一致 | `workflow_patch.py` 与 `workflow.py` 保留全量对齐，按需执行有绑定的直径修改，兼容旧快照指纹 | 611 | — |
| 6 | 31 项失败，11 项通过 | `plan_parameters.py` 对数值槽进行有界求值，几何长度复用阶段 4 的执行守卫，原变量仍单次替换 | 482 | — |
| 7 | 14 项失败。补充测试还发现新建对象的间接别名和中途移孔问题 | `plan_recovery.py`、`run_history.py`、`workflow_recovery.py`、`route_state.py` 按执行记录和重扫结果给出只读建议，保护原范围 | 600，另 3 项 | — |
| 8 | 帮助检查失败，3 组示例因指南缺失报错 | `server.py`、`tool_catalog.py`、`utility_tools.py`、中英文 README 和提示词同步。25 个指南 JSON 块纳入测试。修正 agent 隐藏入口推荐和批注批量查询、作用域比较 | 785，另复跑 69、318、423 项 | 见最终结果 |

每轮相关测试运行前执行 `git diff --check` 和 `python -m ruff check src tests scripts prompts`。基础命令如下，各阶段按目标增加 `tests/test_*.py` 文件。

```powershell
python -m pytest -q -m "not autocad_com" tests/test_tool_profile_counts.py tests/test_tool_discovery.py tests/test_mcp_v2_native.py tests/test_plan_contracts.py tests/test_plan_graph.py tests/test_plan_document_guard.py
```

| 阶段 | 本阶段覆盖的主要测试文件，省略 `tests/test_` 和 `.py` |
| --- | --- |
| 0 | `legacy_plan_calls`、`design_workflow`、`plan_verification` |
| 1 | `pointer_cad_audit`、`constraints`、`plan_verification`、`transform_readback`、`all_interfaces`、`cache_isolation`、`run_history` |
| 2 | `geometry_refs`、`dimension_references`、`curve_topology_contract`、`view_grounding_math`、`vlm_grounding_safety`、`cache_isolation` |
| 3 | `annotation_relocation`、`all_interfaces`、`scan_snapshots`、`curve_topology_contract`、`cache_isolation`、`geometry_refs` |
| 4 | `geometry_plans`、`plan_dsl`、`dimension_references`、`dimension_edits`、`plan_verification`、`design_workflow`、`run_history` |
| 5 | `workflow_patch`、`design_workflow`、`plan_verification`、`run_history`、`geometry_plans`、`dimension_edits`、`legacy_plan_calls` |
| 6 | `plan_parameters`、`plan_dsl`、`design_workflow`、`plan_verification`、`geometry_plans`、`workflow_patch`、`geometry_refs`、`legacy_plan_calls` |
| 7 | `plan_recovery`、`run_history`、`plan_verification`、`design_workflow`、`route_state`、`workflow_patch`、`plan_parameters`、`geometry_plans`、`pointer_cad_audit`、`write_safety` |
| 8 | `reviewed_plan_examples`、`readme_showcase`、`all_interfaces` 及前述主要回归。批量查找另复跑 `annotation_relocation`、`scan_snapshots`、`cache_isolation` 和 `pointer_cad_audit` |

第一次在受限沙箱运行原始全量套件得到 2,880 通过、8 失败、1 跳过、3 排除、487 个子测试通过。受限的是 Windows 目录联接、硬链接和模拟升级脚本的系统查询。使用同一虚拟环境在具备上述系统能力的 Windows 环境重跑，阶段 0 加入六个兼容性样例后全量通过，未修改 CI、放宽验收容差或跳过原有断言。

## 兼容性审查

用同一个 Python 和 MCP SDK 分别启动四个全新 stdio 服务，显式清除 include/exclude 覆盖。在改动前保存临时 `tools/list`，改动后比较完整名称集合、原参数顺序、类型、必填项、默认值、枚举、输出 schema 和工具权限标记。仅忽略描述与无语义的排列。普通旧计划正例和空步骤反例也经独立客户端往返。

| 配置 | 工具数 | 相对基线的成员差异 | 新旧 stdio |
| --- | ---: | --- | --- |
| agent | 63 | 无 | 均通过 |
| lean | 125 | 无 | 均通过 |
| core | 222 | 无 | 均通过 |
| full | 331 | 无 | 均通过 |

另以 Python AST 比较基线中 1,280 个公开函数或方法的显式声明。原有参数位置、注解、默认值和返回注解均保留。10 处声明末尾新增可选项，除下表的服务层变动，还包括同名 Python 层的参数，以及 `common.all_annotations` 的 `entity_handle`、`include_validity`，`image_evidence.register` 的 `overlay_stamp` 和 `PlanRun.finish` 的 `diagnostics`。内部运行记录新增可选的设计凭据标记。此检查不推断动态生成的 Python 签名。

没有注册新工具，也没有放开危险操作。显式排除高于包含，普通计划、短引用展开和新编译路径都核对实际操作。直接绘图、裸句柄、任意基点缩放、可选的两项 `feature_refs`、列表输出、旧的 `$name`、`save_as`、`depends_on`、`bindings`、`binding_id`、请求去重和撤销流程继续使用旧入口。

| 入口 | 新字段与边界 |
| --- | --- |
| `explain_entity`、`list_spatial_annotations` | 末尾 `include_validity=False`。启用后批注带 `validity`，默认行结构不变。后一个工具在 agent 下隐藏。 |
| `compile_cad_workflow` | 末尾 `patch=None`、`replan_from=None`。前者含 `update_fields`、`on_external_change`、可选 `confirmed_state`，后者要求 `run_id` 和 `stopped=true`。保留 `create`、`reconcile` 的原默认语义。恢复提案要求展开和新的预演。 |
| `validate_cad_plan`、`dry_run_cad_plan`、`execute_cad_plan` | 原方法签名保留。按需接受计划字段 `geometry_refs`、`parameters`、`derived`，步骤字段 `ref_args`，数值槽引用 `param`，表达式引用 `geometry`。来源一览及完整例子见示例指南。 |
| 服务器生成的计划 | 仅新场景生成 `drawing_scope`、`workflow_patch`、`replan` 或 `review`。静态审查可返回 `geometry`、`parameter_report`、`reviewed_plan`、`read_handles`，补丁返回 `patch`。不要手工拼接签名或把预演的原生参数单独提交。 |
| `get_cad_plan_run` 与失败结果 | 保留原状态和 `impact`。可附加有限长的 `recovery`，含失效引用、依赖、未执行步骤、未确认写入、需复核的句柄及重扫范围。没有最终回执时不能推断执行已停止。 |

## 关键复现与实际写入

| 用例与测试位置 | 修复前或原行为 | 修复后 |
| --- | --- | --- |
| [过期圆心](../tests/test_pointer_cad_audit.py) | 提案后 X 从 30 移到 40，旧缩放会把 X 推到 42，R6 仍可验收 | 变化时缩放 0 次，X=40、R5。未移动时缩放 1 次，X=30、R6。直径 12 也换算为 R6。后一个目标失效时整批 0 次。 |
| [旧手写缩放](../tests/test_legacy_plan_calls.py) | 支持任意合法基点 | 绕 X=30 缩放 X=40 的圆，仍执行 1 次，X=42、R6。 |
| [批注漏查](../tests/test_pointer_cad_audit.py) | A0 的旧标记被 A1 的后续标记挤出全局上限 | 先按实体过滤，A0 命中 1 条，A1 单体上限 1,000，DWG 写入 0 次。 |
| [换边与旧库](../tests/test_annotation_relocation.py) | 上边 e2 会因插入顶点变成右边，原标签仍能读取 | 重扫后建议 e3，显式采纳前拒绝写入。重复候选、反向和不同弧向分别检查。只读查询 0 次写图。 |
| [来源与计划](../tests/test_geometry_refs.py) · [执行](../tests/test_geometry_plans.py) | 过去需手填坐标 | 连接两个圆心只新增 1 条线，原生参数与手写一致。过期、跨图、歧义、先删后用和预演后改源在相应写入前拒绝。 |
| [按字段修改](../tests/test_workflow_patch.py) | 原 reconcile 提议从 X=44 移回 42，再改两孔 | preserve 在实测圆心各缩放 1 次，首孔 X=44，倍率 10/9，移动 0 次。默认冲突、三方冲突均 0 次。 |
| [参数](../tests/test_plan_parameters.py) | 旧协议拒绝新增字段 | 两个独立样例各画圆 1 次，800−20 得直径 780、半径 390，900−20 得 880、440。超限、循环、除零和预演后改值均 0 次。 |
| [八孔恢复](../tests/test_plan_recovery.py) | 第三步回执丢失，持久记录只有 2 步已确认 | 第三步已生效时初次实际改 3 孔，再批准 5 孔。未生效时初次改 2 孔，再批准 6 孔。两条路径最终均为每孔恰改 1 次。 |
| 同一测试中的额外保护 | 首孔后若第二孔被外部移走，仅靠最终检查会先缩放 8 次 | 第二孔操作前停止，实际只写 1 次。八孔 256 种测量组合只做离线编译，逐一核对待改集合、基点和倍率，没有执行 256 次实机测试。 |

半径或直径的历史自动修复计划若缺少完整圆保护，需要重新生成。旧方案不会自动补齐当时的圆心。重规划只支持能证明原始绑定和目标的失败设计，无法确认归属、停止状态、保护范围或新扫描时需要人工复核。

## 可复查命令和平台限制

在各自的干净 Python 进程中运行以下命令。接口快照保存于仓库之外或忽略的临时目录，不纳入测试依赖。先在原始生产源码上用 `--save`，再对相同 SDK 上的改动使用 `--compare`。

```powershell
git rev-parse HEAD
git status --short
python scripts/compare_tool_contracts.py --save "$env:TEMP/cad-contracts.json"
python scripts/compare_tool_contracts.py --compare "$env:TEMP/cad-contracts.json"
python -m ruff check src tests scripts prompts
python -m pytest -q -m "not autocad_com"
python scripts/benchmark_mcp.py --verify
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
foreach ($profile in @("agent", "lean", "core", "full")) {
    python scripts/verify_mcp_v2_stdio.py --profile $profile
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
git diff --check
git diff --cached --check
git status --short
```

- 最终 Windows 离线套件通过 3,100 项，另有 487 个子测试通过，失败 0、跳过 0，按标记排除真实 COM 测试 3 项。Ruff 和空白检查通过。协议验证覆盖现代和 legacy 两种模式下的工具发现、文件权限、帮助、提示词、资源、工作流预演和无效计划拒绝。
- 从临时源码副本执行 `python -m pip wheel --no-cache-dir --no-deps --no-build-isolation --no-index`。首次使用系统缓存时受临时目录权限限制，重新指定仓库内的临时目录并停用缓存后成功。解包后用 `python -I` 从该包导入 9 个新增生产模块及服务器，运行参数预演，逐字节核对全部 89 个打包源码与提示词文件。没有新增安装依赖。
- 本机没有 Ubuntu 或可用 WSL 发行版。仅检查了 Python 3.11 语法兼容性，未实跑 Ubuntu Python 3.11 + MCP 2.x。未连接真实 AutoCAD。COM 代理身份、并发外部编辑、对象回读、法向、临时高亮和原生撤销仍需在指定版本的临时图纸副本上复验。多次检查无法保证外部并发下绝对原子性。

## 离线性能

同一台机器、同一解释器，以固定合成数据交替运行原始源码和当前源码的 `benchmark_mcp.py --verify` 各 5 次，取中位数。CAD-IR 每次构造 5,000 条线，读取 10 条。标注绑定使用 250 个圆和 8 条标注。批注查询和单线模拟写入各预热 1 次，再按 7 轮、每轮 10 次取轮均值中位数。

| 项目 | 原始源码 | 当前源码 |
| --- | ---: | ---: |
| CAD-IR 摘要拓扑 | 103.87 ms | 105.52 ms |
| CAD-IR 完整拓扑 | 29.72 ms | 28.43 ms |
| 摘要 / 完整返回大小 | 8,501 / 8,316 字节 | 8,501 / 8,316 字节 |
| 批量标注绑定 | 8.31 ms | 8.86 ms |
| 批量绑定数据库连接 | 1 | 1 |
| SQLite 查 A0，另有 A1 的 1,000 条标记 | 26.410 ms，漏查 | 13.066 ms，命中 1 条 |
| 单步画线，关闭整图验证，模拟 COM | 18.211 ms | 17.690 ms |

两组模拟环境均记录 71 次预期画线调用，包含预热。阶段 0 较早的一组独立测量为 120.62 / 29.89 / 8.63 ms，反映了机器负载对绝对时间的影响。上述数值只适用于本地离线样本，不推断实机速度或统计显著性。

批注失效检查使用另一组确定性测试。514 条有签名的标记对 513 个实体，优化前 SQLite 名称比较 263,682 次，改为一次查找集合后 6,173 次。另有两个用例覆盖自定义工作区或图纸编号仅大小写不同的情况，明确只对原生句柄忽略大小写。
