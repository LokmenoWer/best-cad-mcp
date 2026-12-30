# Reviewed CAD plans · 可复核的 CAD 计划

These examples use synthetic model-space objects. Each **request** is the arguments object for the named MCP tool. Replace example identifiers with values returned in the **same** workspace, drawing, conversation and thread. Read object results from `structuredContent.result` and check both `isError` and `ok`. A plan proposal never gives permission to edit.

示例只使用合成图元。标为“请求”的 JSON 可作为对应工具的参数，其他代码块会标明插入位置。请用同一工作区、图纸、会话和线程取得的真实值替换示例编号。对象结果见 `structuredContent.result`，先核对 `isError` 和 `ok`。提案本身不授权写入。

## Review a line · 预演圆心连线

An existing client can pass this request to `dry_run_cad_plan`. Old coordinates, `variables`, single-pass `$name`, `save_as`, `depends_on` and handle lists retain their meanings. Direct Python calls still accept the original positional arguments, for example `drawing_tools.draw_line(0, 0, 20, 10)` for an **authorized write**.

旧客户端可直接将此请求交给 `dry_run_cad_plan`。原有坐标、变量单次替换、输出句柄和步骤顺序保持不变。

<!-- case old -->
```json
{"plan":{"steps":[{"op":"draw_line","args":{"start_x":0,"start_y":0,"end_x":20,"end_y":10}}]}}
```

First confirm the drawing with `get_document_info`. Complete a replacement `scan_all_entities` at standard detail or better. Continue pages with the same scan ID and `offset=next_offset`. In the example, A1 and B2 are circles centered at (0,0,0) and (20,10,0). Pass this request to `validate_cad_plan`, then `dry_run_cad_plan`.

先确认原图并完成全量替换扫描。用回执中的图纸和扫描编号替换 `dwg_example` 和 `scan_example`。示例圆 A1、B2 的圆心分别为 (0,0,0)、(20,10,0)。此请求依次用于校验和预演。

<!-- case join -->
```json
{
  "plan": {
    "geometry_refs": {
      "a": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "center"
      },
      "b": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "B2",
        "expected_type": "AcDbCircle",
        "snap": "center"
      }
    },
    "steps": [{"op":"draw_line","ref_args":{"start":"a","end":"b"}}]
  }
}
```

1. Inspect `data.geometry.results`, `steps[].read_handles`, `affected_handles`, native `args`, units and guards. The reference line reads both circles and edits neither. Default preview is offline. Optional `target_display` contacts AutoCAD to highlight existing edit targets.
2. After explicit approval, pass **exactly** `data.reviewed_plan` as `plan` to `execute_cad_plan` with `allow_modify=true` and a fresh `request_id`. Never reconstruct the request from displayed native arguments. Keep the transaction and validation defaults. Check readbacks, rescan and validate before saving.
3. The server checks the review token, revision and native evidence before writing. Changes to an input, scan, drawing, process or session require a new preview. Split a plan that edits a source before reading it. External edits can still race a native call.

先看只读来源、实际写入目标、原生参数和保护条件。确认后原样传回 `data.reviewed_plan`，显式给出写权限和新请求号。严禁只复制推导出的坐标。执行前复核图纸、扫描和原生几何，执行后检查回读和验收结果。输入变动、重扫、换图、换会话或重启后均应重新预演。前序步骤会修改后续来源时应拆开计划。外部并发编辑仍可能发生在检查与写入之间。

**Rejected request · 错误请求** — A start point cannot have both coordinates and a reference. 同一端点不能同时给出坐标和引用。

<!-- case bad-join -->
```json
{
  "plan": {
    "geometry_refs": {
      "a": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "center"
      }
    },
    "steps": [{"op":"draw_line","args":{"start_x":0,"start_y":0,"end_x":1,"end_y":2},"ref_args":{"start":"a"}}]
  }
}
```

## Source identity · 区分目标和取值

Each following object is **one value** in the `geometry_refs` map. Name up to 256 references with distinct ASCII identifiers of 1–64 characters. A pick needs exactly one source. `expected_type` is the native parent type. Use `entity` for a handle, `center`, `start`, `end`, `min` or `max` for a WCS point, and `radius` or supported `length` for a drawing-unit number. Only extrema take a nonzero XY `axis`.

下列每个对象是 `geometry_refs` 中一个名字对应的值。每项只指定一种来源，取值类型必须与槽位一致。不能用标签、最近候选或单独的边号作为身份。投影极值需要非零二维测量轴。

**Directed edge · 有向边** — For a square with vertices (0,0), (10,0), (10,10), (0,10), the start of e2 is (10,10,0). Scan with `topology_detail="full"` for edge picks.

<!-- case edge -->
```json
{
  "kind": "geometry_ref",
  "version": 1,
  "drawing_id": "dwg_example",
  "scan_id": "scan_example",
  "handle": "A1",
  "expected_type": "AcDbPolyline",
  "snap": "start",
  "primitive_key": "e2"
}
```

**Private annotation · 私有批注** — The existing annotation `top` must have verified geometry.

<!-- case annotation -->
```json
{
  "kind": "geometry_ref",
  "version": 1,
  "drawing_id": "dwg_example",
  "scan_id": "scan_example",
  "expected_type": "AcDbPolyline",
  "snap": "start",
  "annotation_id": "top"
}
```

**Bound feature · 绑定特征** — Reuse both fields from the original two-hole design.

<!-- case feature -->
```json
{
  "kind": "geometry_ref",
  "version": 1,
  "drawing_id": "dwg_example",
  "scan_id": "scan_example",
  "expected_type": "AcDbCircle",
  "snap": "center",
  "feature": "hole_001",
  "bindings": {"hole_001":"A1","hole_002":"A2"},
  "binding_id": "binding_example"
}
```

**Visual evidence · 视觉证据** — Use an explicit unique single-entity overlay in the same snapshot from `export_view_image_with_mapping`. Its server receipt, scan and image must still match. Multiple objects, changed images, an evicted receipt or a restart require new evidence. A rank or label cannot authorize a pick.

<!-- case overlay -->
```json
{
  "kind": "geometry_ref",
  "version": 1,
  "drawing_id": "dwg_example",
  "scan_id": "scan_example",
  "expected_type": "AcDbCircle",
  "snap": "center",
  "snapshot_id": "snapshot_example",
  "overlay_id": "E001"
}
```

**Invalid source values · 错误来源** — A parent is missing, two identities compete, a binding ID is missing, or an overlay lacks its snapshot.

<!-- case bad-sources -->
```json
[
  {
    "kind": "geometry_ref",
    "version": 1,
    "drawing_id": "dwg_example",
    "scan_id": "scan_example",
    "expected_type": "AcDbPolyline",
    "snap": "start",
    "primitive_key": "e2"
  },
  {
    "kind": "geometry_ref",
    "version": 1,
    "drawing_id": "dwg_example",
    "scan_id": "scan_example",
    "handle": "A1",
    "expected_type": "AcDbCircle",
    "snap": "center",
    "annotation_id": "top"
  },
  {
    "kind": "geometry_ref",
    "version": 1,
    "drawing_id": "dwg_example",
    "scan_id": "scan_example",
    "expected_type": "AcDbCircle",
    "snap": "center",
    "feature": "hole_001",
    "bindings": {"hole_001":"A1"}
  },
  {
    "kind": "geometry_ref",
    "version": 1,
    "drawing_id": "dwg_example",
    "scan_id": "scan_example",
    "expected_type": "AcDbCircle",
    "snap": "center",
    "overlay_id": "E001"
  }
]
```

**Request for `explain_entity` · 批注有效性查询请求**

<!-- case validity -->
```json
{"handle":"A1","include_validity":true}
```

| Status | What to do | 处理方法 |
| --- | --- | --- |
| `valid` | Review the verified source and direction. | 复核几何及方向。 |
| `rebound` | Inspect the single proposed match and explicitly adopt it. | 只有一个建议匹配，需显式采纳。 |
| `ambiguous` | Inspect candidates manually. At most eight edge matches are returned. | 多个匹配，人工确认，最多列八项。 |
| `stale` | Refresh incomplete or changed evidence. Old labels without signatures remain readable. | 证据不足或已变化，旧批注仍可读。 |
| `missing` | Check the original scope and parent. | 核对图纸、会话、父实体及可访问性。 |

Inserting (5,0) in the first side moves the old top edge from e2 to e3. Reading never rewrites the mark. With `lean`, `core` or `full`, inspect `list_spatial_annotations(include_validity=true)`, then update the same `annotation_id` through `add_spatial_annotation` **after** confirming the new parent, key and direction. Preview again. A disappeared parent cannot be replaced by geometric similarity. The `agent` profile can inspect with `explain_entity`. Omit the flag for the original fields.

在第一条边插入 (5,0) 后，原上边从 e2 变成 e3。读取不会改写原批注。确认父实体、边号和方向后，在开放批注工具的配置中用相同 `annotation_id` 显式更新，再重新预演。旧父实体消失后，不能凭近似几何自动接续。省略有效性选项会保留旧返回结构。

## Native slots · 原生参数槽

The following are `dry_run_cad_plan` requests. Keep literal numeric arguments in `args` and put named picks in `ref_args`. Use `draw_line.start/end`, `draw_circle.center/radius`, `move_entity.handle/from_point/to_point` or `add_linear_dimension.first/second`. Dotted names describe the slots in this text only. Do not send arbitrary field paths.

以下为预演请求。普通数值放在 `args`，几何来源放在 `ref_args`。仅支持上述操作及对应槽位，不能传任意字段路径。

### Move · 移动

Moving A1 to the center of B2 would make the two centers coincide. Review that intent before approval. Only an entity reference can specify the target handle.

<!-- case move -->
```json
{
  "plan": {
    "geometry_refs": {
      "target": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "entity"
      },
      "a": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "center"
      },
      "b": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "B2",
        "expected_type": "AcDbCircle",
        "snap": "center"
      }
    },
    "steps": [{"op":"move_entity","ref_args":{"handle":"target","from_point":"a","to_point":"b"}}]
  }
}
```

**Rejected · 拒绝** — A point cannot identify the edit target. 圆心不能充当目标句柄。

<!-- case bad-move -->
```json
{
  "plan": {
    "geometry_refs": {
      "target": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "entity"
      },
      "a": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "center"
      },
      "b": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "B2",
        "expected_type": "AcDbCircle",
        "snap": "center"
      }
    },
    "steps": [{"op":"move_entity","ref_args":{"handle":"a","from_point":"a","to_point":"b"}}]
  }
}
```

### Dimension · 标注

The signed offset is perpendicular to the normalized axis. With A1 and B2 above, the projected endpoints are (0,0) and (20,0), with text at (10,6). The two picks yield ordered `feature_refs`. Points must be coplanar, the projected span positive and the offset nonzero. Mixed literal and picked origins must align exactly. Axis extrema require the same axis on the reference. Unsupported combinations stop before writing.

有符号偏移沿单位测量轴的左法向计算。此例投影定义点为 (0,0)、(20,0)，文字点为 (10,6)。两项特征按顺序传递。不同平面、投影反向、零跨度或零偏移会被拒绝。

<!-- case dimension -->
```json
{
  "plan": {
    "geometry_refs": {
      "a": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "center"
      },
      "b": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "B2",
        "expected_type": "AcDbCircle",
        "snap": "center"
      }
    },
    "steps": [{"op":"add_linear_dimension","ref_args":{"first":"a","second":"b","axis":[1,0],"offset":6}}]
  }
}
```

**Rejected · 拒绝** — Zero offset. 偏移为零。

<!-- case bad-dimension -->
```json
{
  "plan": {
    "geometry_refs": {
      "a": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "center"
      },
      "b": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "B2",
        "expected_type": "AcDbCircle",
        "snap": "center"
      }
    },
    "steps": [{"op":"add_linear_dimension","ref_args":{"first":"a","second":"b","axis":[1,0],"offset":0}}]
  }
}
```

### Unique intersection · 唯一交点

Here A1 and B2 are finite straight segments from (0,0) to (10,0) and (5,−5) to (5,5). The circle center is (5,0). An endpoint contact is valid. Parallel disjoint segments, overlaps, unresolved lengths and extension-only intersections are rejected.

本例换用两条有限直线段。交点必须在世界 XY 平面、标高 0 且唯一。允许端点接触，禁止重叠或仅延长线相交。

<!-- case cross -->
```json
{
  "plan": {
    "geometry_refs": {
      "u": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbLine",
        "snap": "start"
      },
      "v": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "B2",
        "expected_type": "AcDbLine",
        "snap": "end"
      },
      "p": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "snap": "intersection",
        "intersection": ["u","v"]
      }
    },
    "steps": [{"op":"draw_circle","args":{"radius":2},"ref_args":{"center":"p"}}]
  }
}
```

**Rejected · 拒绝** — The second segment is undeclared. 第二条线段没有声明。

<!-- case bad-cross -->
```json
{
  "plan": {
    "geometry_refs": {
      "u": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbLine",
        "snap": "start"
      },
      "v": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "B2",
        "expected_type": "AcDbLine",
        "snap": "end"
      },
      "p": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "snap": "intersection",
        "intersection": ["u","unknown"]
      }
    },
    "steps": [{"op":"draw_circle","args":{"radius":2},"ref_args":{"center":"p"}}]
  }
}
```

## Parameters · 数值参数

The following request yields diameter 780 and radius 390. Changing 800 to 900 yields 880 and 440. Review `data.parameter_report.values`, `dependencies`, `geometry_reads` and `affected_steps` again. This example proposes a new circle each time. Use a bound design to edit an existing one.

以下预演请求计算出直径 780 和半径 390。输入改成 900 后结果为 880 和 440。改变输入必须重新编译和审查。此例每次执行都会创建新圆，修改已有设计应使用可靠绑定。

<!-- case parameters -->
```json
{
  "plan": {
    "parameters": {"shell_diameter":800,"clearance":20},
    "derived": {
      "baffle_diameter": {"op":"subtract","args":[{"param":"shell_diameter"},{"param":"clearance"}]},
      "baffle_radius": {"op":"divide","args":[{"param":"baffle_diameter"},2]}
    },
    "steps": [{"op":"draw_circle","args":{"center_x":0,"center_y":0,"radius":{"param":"baffle_radius"}}}]
  }
}
```

**Rejected · 拒绝** — Division by zero. 除数不能为零。

<!-- case bad-parameters -->
```json
{
  "plan": {
    "parameters": {"shell_diameter":800,"clearance":20},
    "derived": {
      "baffle_diameter": {"op":"subtract","args":[{"param":"shell_diameter"},{"param":"clearance"}]},
      "baffle_radius": {"op":"divide","args":[{"param":"baffle_diameter"},0]}
    },
    "steps": [{"op":"draw_circle","args":{"center_x":0,"center_y":0,"radius":{"param":"baffle_radius"}}}]
  }
}
```

A guarded native radius can feed a derived expression. The execution checks the source circle again.

原生半径可作为派生量输入，执行前会复核来源圆。

<!-- case read-length -->
```json
{
  "plan": {
    "geometry_refs": {
      "r": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "radius"
      }
    },
    "derived": {"extra":{"op":"add","args":[{"geometry":"r"},2]}},
    "steps": [{"op":"draw_circle","args":{"center_x":50,"center_y":0,"radius":{"param":"extra"}}}]
  }
}
```

**Rejected · 拒绝** — A point is not a length. 坐标点不能代替长度。

<!-- case bad-length -->
```json
{
  "plan": {
    "geometry_refs": {
      "r": {
        "kind": "geometry_ref",
        "version": 1,
        "drawing_id": "dwg_example",
        "scan_id": "scan_example",
        "handle": "A1",
        "expected_type": "AcDbCircle",
        "snap": "center"
      }
    },
    "derived": {"extra":{"op":"add","args":[{"geometry":"r"},2]}},
    "steps": [{"op":"draw_circle","args":{"center_x":50,"center_y":0,"radius":{"param":"extra"}}}]
  }
}
```

- A literal in `parameters` is a finite number. A `derived` tree may use numeric literals, `param`, verified `geometry` lengths and binary `add`, `subtract`, `multiply`, `divide`. No scripts, angle conversion, boolean inputs or nested substitutions in old variables. Names cannot collide with variables, outputs, bindings or geometry. The evaluator uses a stable topological order and keeps native step order.
- Supported `args` slots are point components on a line, circle or linear dimension, circle radius and `scale_entity.scale`. A linear dimension also accepts a parameter at `ref_args.offset`. Bare numbers use the slot's units. A native length can become a scalar through a length ratio. Do not multiply two lengths. Values and intermediate magnitudes are at most 10⁹, scale is in [10⁻⁶, 10⁶]. The limits are 128 definitions, 400 expression nodes, depth 16 from root zero, 160 operations and 512 slot uses per plan.
- 只允许有限数值、明确的参数或长度来源及四种二元运算。名称不能和变量、输出、绑定、几何引用冲突。按确定的依赖顺序计算，保持原生步骤顺序。仅可填直线、圆、线性标注的坐标分量，圆半径、缩放倍率及标注偏移。没有单位或角度自动换算。每份计划最多 128 个定义、400 个节点、16 层嵌套、160 次运算、512 个槽位引用。数值及中间结果绝对值不超过 10⁹，倍率范围为 [10⁻⁶, 10⁶]。

## Field patches · 只改选定直径

Obtain the original `bindings` and `binding_id` from a verified design in this drawing. These are **requests to `compile_cad_workflow`**. Use the original complete map, a full replacement scan, `mode="reconcile"` (default) and the desired specification. Without a patch the workflow reconciles the complete design. A patch only scales bound circles at measured centers. It never creates, deletes or moves a feature.

先获得原图上已确认的完整绑定及其编号。以下为 `compile_cad_workflow` 请求。默认对齐完整规格，显式补丁仅将选中圆绕实测圆心缩放。若原来 Ø9 的首孔从 X=42 移至 44，常规对齐会把它移回 42。下例保留 44，两个孔都按 10/9 缩放。

<!-- case patch -->
```json
{
  "spec": {
    "kind": "bolt_circle",
    "center": [0,0],
    "layer": "0",
    "pitch_diameter": 84,
    "hole_diameter": 10,
    "count": 2,
    "start_angle": 0
  },
  "bindings": {"hole_001":"A1","hole_002":"A2"},
  "binding_id": "binding_example",
  "patch": {"update_fields":["hole_diameter"],"on_external_change":"preserve"}
}
```

Use `hole_diameter` for a flange, bolt circle or hole grid, and `bore_diameter` for a flange or ring. Both may be selected for a flange. The default policy `block` stops on differences outside the patch. Explicit `preserve` keeps the measured layout if nesting, clearances, concentricity and other protected conditions still hold. Inspect `data.patch.differences`, `selected` and `preserved`. Success covers the selected fields only.

**Rejected · 拒绝** — The patch must name supported fields. 空补丁不能回落到默认全量对齐。

<!-- case bad-patch -->
```json
{
  "spec": {
    "kind": "bolt_circle",
    "center": [0,0],
    "layer": "0",
    "pitch_diameter": 84,
    "hole_diameter": 10,
    "count": 2,
    "start_angle": 0
  },
  "bindings": {"hole_001":"A1","hole_002":"A2"},
  "binding_id": "binding_example",
  "patch": {}
}
```

The binding ID describes a mapping. To detect conflicting diameter edits, replace the **entire** `"state_example"` string with the previous `data.patch.current_state` **object** you confirmed. A known Ø9 → Ø11 change conflicts with a Ø10 request. An already measured Ø10 needs no write. Without a baseline the server only reports current differences.

绑定编号只标识映射。法兰、螺栓孔阵和孔网格可改孔径，法兰和圆环可改内孔直径。默认策略阻止范围外差异，显式保留时仍检查实际间距、同心和越界。把占位字符串整体替换为之前确认的状态对象，可比较原确认值、扫描值和目标值。已由 Ø9 变为 Ø11 的孔不会被 Ø10 请求覆盖，已达 Ø10 的孔无需再写。达标只针对所选字段。

<!-- case confirmed -->
```json
{
  "spec": {
    "kind": "bolt_circle",
    "center": [0,0],
    "layer": "0",
    "pitch_diameter": 84,
    "hole_diameter": 10,
    "count": 2,
    "start_angle": 0
  },
  "bindings": {"hole_001":"A1","hole_002":"A2"},
  "binding_id": "binding_example",
  "patch": {"update_fields":["hole_diameter"],"on_external_change":"preserve","confirmed_state":"state_example"}
}
```

**Rejected · 拒绝** — An incomplete state cannot prove the original geometry. 不能用空对象替代原确认状态。

<!-- case bad-confirmed -->
```json
{
  "spec": {
    "kind": "bolt_circle",
    "center": [0,0],
    "layer": "0",
    "pitch_diameter": 84,
    "hole_diameter": 10,
    "count": 2,
    "start_angle": 0
  },
  "bindings": {"hole_001":"A1","hole_002":"A2"},
  "binding_id": "binding_example",
  "patch": {"update_fields":["hole_diameter"],"on_external_change":"preserve","confirmed_state":{}}
}
```

Ordinary reconcile and patch requests accept `compact=true`. Keep `workflow_ref` as the **only** plan key and use the same reference for validation, full preview and authorized execution. Keep the same process, scan and scope. The cache lasts at most 30 minutes, holds 32 entries and 8 MiB, and may evict a reference earlier. Recovery proposals always use the expanded form.

常规对齐和补丁支持短引用。计划只能含 `workflow_ref` 一项，校验、完整预演和执行均原样传回。短引用最多保留 30 分钟，受 32 项和 8 MiB 缓存上限约束，重扫、重启或逐出即失效。恢复提案只使用展开形式。

## Recover a stopped design · 中断后重新规划

1. Stop issuing writes. Reconnect in the same workspace, conversation and thread. Confirm the original file and revision with `get_document_info`. Call `get_cad_plan_run` with the **old** `request_id`. Read `data.run`, `data.steps` and any `data.recovery`. An unconfirmed step may have taken effect. A rollback request is not evidence of restoration.
2. Confirm the execution owner has stopped. Check the actual drawing, including undo, and run a **new complete replacement scan**. Inspect listed handles as well. A missing receipt, an active or ownerless unfinished run, a handwritten plan or missing bindings requires manual review. Never infer a suffix from the completed count.
3. For a recorded failed or rollback-requested bound design, resubmit the original target, complete bindings, ID and original patch if any. Replace `run_example` with `data.run.run_id`. This request only proposes differences. Unexpected protected changes block the proposal.
4. If satisfied, stop. Otherwise validate and dry-run the **new** proposal. Only after renewed approval pass its unchanged `data.reviewed_plan`, a **new** `request_id` and `allow_modify=true`. Verify the final geometry.

先停写，在原工作区、会话和线程确认原图与文件修订，用旧请求号查执行记录。未确认步骤可能已生效，请求撤销也不代表已恢复。确认执行方已停，实测原图和撤销结果，再进行一次新的全量替换扫描。回执缺失、执行方状态不明、未结束、手写计划或无绑定时需人工复核。

仅对有记录且已失败或请求回滚的绑定设计，提交原目标、完整绑定、编号及原补丁，`run_example` 取自历史记录。若已达标就停止，否则重新校验、预演、授权，用新的请求号提交审查过的新计划。八孔任务中，前两步确认而第三步回执丢失，重扫见三个 Ø10 时只提议改五孔，见两个时改六孔。

<!-- case replan -->
```json
{
  "spec": {
    "kind": "bolt_circle",
    "center": [0,0],
    "layer": "0",
    "pitch_diameter": 84,
    "hole_diameter": 10,
    "count": 2,
    "start_angle": 0
  },
  "bindings": {"hole_001":"A1","hole_002":"A2"},
  "binding_id": "binding_example",
  "patch": {"update_fields":["hole_diameter"],"on_external_change":"preserve"},
  "replan_from": {"run_id":"run_example","stopped":true}
}
```

**Rejected · 拒绝** — Execution has not been confirmed stopped. 未确认停止时不能继续。

<!-- case bad-replan -->
```json
{
  "spec": {
    "kind": "bolt_circle",
    "center": [0,0],
    "layer": "0",
    "pitch_diameter": 84,
    "hole_diameter": 10,
    "count": 2,
    "start_angle": 0
  },
  "bindings": {"hole_001":"A1","hole_002":"A2"},
  "binding_id": "binding_example",
  "patch": {"update_fields":["hole_diameter"],"on_external_change":"preserve"},
  "replan_from": {"run_id":"run_example","stopped":false}
}
```

## Geometry and migration limits · 几何范围与迁移

Use WCS and `drawing_units`. The first version handles planar XY lines, circles, arcs and verified polyline edges. Use positive Z for projected arc extrema, explicit degree or radian arc sweeps, and elevation zero for circle creation, segment intersections and these design workflows. Coordinates are bounded by 10⁹. Reference comparisons use absolute 10⁻⁶ drawing units and 10⁻⁸ for normal components, sweeps and angles in radians. A changed design fingerprint or scan still requires a new proposal. Never substitute bounding boxes for missing evidence.

使用世界坐标和图纸单位。限平面直线、圆、圆弧和证据完整的多段线边。投影弧极值使用正 Z 法向，圆弧必须标注角度单位。画圆、线段交点及设计工作流限标高 0。引用几何比较的绝对容差为 10⁻⁶ 图纸单位，法向分量及弧度角使用 10⁻⁸。扫描或设计指纹变化仍须重新提案。

**Regenerate historical radius and diameter repair proposals** that lack plan-level target-circle checks. Fresh proposals protect the original drawing, center, layer, radius and observed normal and verify the resulting circle. Handwritten scales can still use arbitrary pivots. Existing SQLite data stays readable. Private receipts and signatures remain local. All decisions here use deterministic geometry and recorded evidence. No learned pointer or graph network participates.

**重新生成缺少计划级完整圆保护的历史半径、直径修复提案。** 新提案复核原图、圆心、图层、半径和已有法向，并验收完整目标圆。普通手写缩放仍可指定任意基点。旧库可继续读取。这里采用确定性几何规则和本地记录，未引入训练模型或神经网络指针。
