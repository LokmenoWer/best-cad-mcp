# 阶段 9 · 请你的 AI 帮忙选对圆 | Pick the right ring with your AI

[中文](#cn) · [English](#en) · [基线与指标 / Scores](#scores)

<a id="cn"></a>
## 中文

一张仪表板上有几圈同心圆。你只有一个旧定位框。框可能偏了，目标也可能已经被删掉，又有人在原处画了个一模一样的圆。**什么时候该把当前排名第一的圆交给人复核，什么时候该放弃推荐？**

带上你常用的 AI 编程助手，试一个想法，实际跑一次，把改动和前后对照贴回 GitHub Issue 就行。只用 Python 3.11+ 标准库。实验离线运行，无需 CAD、GPU、模型密钥或真实图纸。AI 工具由参与者自行选择和控制。

### 启动

在新目录运行以下命令，已有项目也可以直接打开研究分支。命令均从仓库根目录执行。

```sh
git clone --depth 1 --single-branch --branch research/stage9-community-compute https://github.com/LokmenoWer/best-cad-mcp.git cad-circle-lab
cd cad-circle-lab
python experiments/stage9/test_scoring.py
python -X utf8 experiments/stage9/run.py --split dev --arm all --markdown
```

初始候选与基线应完全相同。只需改 [candidate.py](candidate.py) 的 `recommend(x)`，返回 `True` 推荐给人复核，或 `False` 暂不推荐。候选顺序固定，不能改选其他圆，不能写图。冻结方案后再运行挑战集。

```sh
python -X utf8 experiments/stage9/run.py --split challenge --arm all --markdown --out challenge-result.json
```

终端会生成能直接粘贴到 GitHub 的表格。`--out` 可选，只新建文件。JSON 含各单位、布局和尺寸分组，以及每张图的得失分布。

### 复制给 AI

```text
请阅读 experiments/stage9/README.md，先实跑评分测试和 dev 的四个条件。
选一个可验证的假设，例如用两侧邻圈的间距判断旧框的偏差是否足以改变选择。
只改 experiments/stage9/candidate.py 的 recommend(x)，只使用当前单次输入。
希望增加大直径中间圈的正确推荐和有效覆盖，同时减少误选、错误接受和同位重建误接受。
只在 dev 上分析和调参。方案定稿后，用同一份代码重跑 dev 和 challenge 的 --arm all --markdown。
给我可复现的补丁、命令、两张表、失败场景和代价，注明是否看过挑战集后又调过参。
不要改评分程序、样本或生产代码，不要自动发帖、提交、推送或操作 CAD。
```

### 怎么看结果

- [contracts.py](contracts.py) 定义单次可用的无量纲几何量、当前组关系和固定的筛选结果。`allowed=False` 时强制放弃。`score` 不表示对象身份的概率。
- 优先比较 `mixed/all` 和 `mixed/large_middle`，并检查没有当前组信息的 `absent/all`。四个条件都没有历史记录。若删除重画前后可见信息完全一样，单靠几何无法证明身份连续。
- 开发集可用于排查错误。评分文件里有标签，请勿让预测函数读取文件、标签、样本次序、其他请求或其他条件。挑战集是公开的独立合成图，反复据此调参后请注明，并尽量补充新图验证。
- 在原 Issue 回帖即可，写明假设、分支提交号、补丁或 fork 链接、运行命令、两份表格，以及哪里更差。也欢迎能复现的反例。如发 PR，请将目标设为 `research/stage9-community-compute`。请勿公开密钥、账号、私有图纸和未经筛选的日志。

**一个试过的办法**　把返回值改为 `return baseline(x) and x.link == "member"`。在挑战集的 `mixed/all` 中，同位重建误接受从 47 减至 22，但正确推荐也从 249 减至 186，误选仍为 4。在 `absent` 下它彻底放弃了推荐。可以试试如何找回损失的 63 次正确推荐，同时保留安全收益。

<a id="en"></a>
## English

A stale selection box points at one of several concentric rings on a dial. It may have drifted. Someone may even have deleted the original and drawn an identical circle in its place. **When should we recommend the top candidate for human review, and when should we abstain?**

Try one idea with your own AI coding assistant, run it, and share the patch and measured results on the GitHub Issue. The offline evaluator uses only the Python 3.11+ standard library. It needs no CAD installation, GPU, model keys or private drawings.

### Run it

Use a fresh checkout. Run these commands from the repository root after cloning.

```sh
git clone --depth 1 --single-branch --branch research/stage9-community-compute https://github.com/LokmenoWer/best-cad-mcp.git cad-circle-lab
cd cad-circle-lab
python experiments/stage9/test_scoring.py
python -X utf8 experiments/stage9/run.py --split dev --arm all --markdown
```

The initial candidate should match the reference exactly. Edit only `recommend(x)` in [candidate.py](candidate.py). Return `True` for a human review suggestion or `False` to abstain. The ranking stays fixed. There is no alternate selection or drawing write. Freeze your idea before running the challenge.

```sh
python -X utf8 experiments/stage9/run.py --split challenge --arm all --markdown --out challenge-result.json
```

Paste the terminal table into your comment. The optional JSON file includes unit, layout and size breakdowns and a distribution of per-drawing changes. Use a fresh output name each time.

### Prompt for your AI

```text
Read experiments/stage9/README.md. Run the scoring tests and all four dev conditions.
Test one hypothesis, e.g. whether the gaps to the rings on either side could explain a box error.
Edit only recommend(x) in experiments/stage9/candidate.py. Use only the current observation.
Aim for more correct large middle-ring suggestions and effective coverage, fewer wrong rings
and fewer false accepts, including identical redraws. Tune only on dev.
Freeze the change. Run both dev and challenge with --arm all --markdown using the same code.
Give me the patch, exact commands, both tables, limitations and any regressions.
Disclose any tuning after seeing challenge results. Keep the scorer, data and production code intact.
Do not post, commit, push, or operate CAD automatically.
```

### Reading the results

- [contracts.py](contracts.py) lists the dimensionless geometry, current group information and frozen filter outputs. `allowed=False` forces abstention. `score` is a geometry signal, never proof of identity.
- Compare `mixed/all` and `mixed/large_middle` first. Check `absent/all` for missing group information. No condition provides edit history. An exact replacement with the same observable inputs cannot be distinguished by geometry alone.
- You can analyze dev errors. Scoring labels are present on disk. Keep the predictor pure. Do not access files, labels, row order, other requests or other conditions during prediction. The challenge uses separate public synthetic drawings. Disclose reuse for tuning and seek an additional independent check.
- Reply on the original Issue with your hypothesis, base commit, patch or fork link, commands, both tables and any trade-offs. Reproducible counterexamples are welcome. Optional PRs should target `research/stage9-community-compute`. Leave out credentials, private drawings and raw logs.

**One experiment we tried**　With `return baseline(x) and x.link == "member"`, challenge `mixed/all` clone false accepts fell from 47 to 22, but correct suggestions fell from 249 to 186 and wrong rings stayed at 4. It abstained on every `absent` request. Can you recover those 63 correct suggestions while keeping the safety gain?

<a id="scores"></a>
## 基线与指标 / Scores

| 数据 / Split | 图 / Drawings | 请求 / Requests | 有效 / Live | 应拒绝 / Negative | 其中同位重建 / Clones |
|---|---:|---:|---:|---:|---:|
| dev | 324 | 1,944 | 972 | 972 | 324 |
| challenge | 216 | 1,296 | 648 | 648 | 216 |

每张图有 6 次请求。两种布局 × 三种单位（毫米、英寸、米）× 三种仪表尺寸组合在每个集合内均衡分布。两组均为新合成图的特征快照。这里评测的是固定候选的推荐决策，无法代表实机 CAD 的端到端性能。

Each drawing contributes six requests. Both splits balance two layouts, three units (mm, inch, m) and three mixes of repeated and custom profiles. These are frozen features from new synthetic drawings. This tests the recommendation decision for a fixed leader. It does not benchmark live CAD.

| 条件 / Arm | 同一批请求下的当前组信息 / Current group evidence on the same requests |
|---|---|
| `mixed` | 部分成员丢失、部分重建后重新入组 / Some missing members and partial reconnection after redraw |
| `absent` | 不提供组信息 / No group information |
| `restored` | 重建圆重新入组 / Replacement rejoins its group |
| `removed` | 重建圆未重新入组 / Replacement stays outside its group |

四种条件重复使用同一批请求，不能相加。`large_middle` 指旧目标直径 ≥ 220 mm 且内外都有同心圆。负例包括删除、移动、缩放和同位重建。

The four arms reuse the same requests. Do not sum them. `large_middle` means an original diameter ≥ 220 mm with concentric neighbors on both sides. Negatives cover deletion, movement, resizing and an identical redraw at the same center, radius and layer.

| 参考 / Reference | 正确 / Correct | 误选 / Wrong ring | 错误接受 / False accept | 重建误接受 / Clone false | 有效覆盖 / Effective |
|---|---:|---:|---:|---:|---:|
| dev · mixed/all | 379/972 | 2/972 | 145/972 | 76/324 | 19.50% |
| challenge · mixed/all | 249/648 | 4/648 | 106/648 | 47/216 | 19.21% |
| challenge · mixed/large_middle | 49/271 | 4/271 | 37/273 | 11/96 | 9.01% |
| challenge · absent/all | 259/648 | 4/648 | 121/648 | 79/216 | 19.98% |

正确和误选以有效目标数为分母，错误接受以负例数为分母，同位重建单列且已计入负例。有效覆盖 = 正确推荐 / 全部请求。全部拒绝的有效覆盖为零。

Correct and wrong-ring rates use live targets. False accepts use negatives. Clone false accepts are a subset, with their own denominator. Effective coverage is correct suggestions divided by all requests. Always abstaining gives zero effective coverage.
