# AutoCAD ActiveX static audit

This source scan never starts AutoCAD. A match cannot confirm a DWG result, a handle's runtime class, VARIANT contents or a successful write.

Scanned 69 Python files. Found 1872 source locations and 1999 candidate accesses after expanding property aliases. These include 401 calls to 163 distinct method names. Another 42 Python COM bridge operations are listed separately in JSON.

| Classification | Calls | All accesses | Interpretation |
| --- | ---: | ---: | --- |
| `interface_match` | 370 | 1649 | Member, access and argument count fit the inferred receiver. |
| `member_only` | 29 | 285 | Member exists. The exact receiver class requires runtime evidence. |
| `method_reference` | 0 | 17 | Method reference assigned to a variable or checked with callable(). |
| `ambiguous_signature` | 2 | 2 | The count depends on how pywin32 handles an unflagged pointer. |
| `dynamic_member` | 0 | 31 | The property or method name is supplied at runtime. |
| `unknown_member` | 0 | 15 | The registered library has no such member. Includes optional probes. |

## Additional checks

- `out_parameters` appears at 22 candidate accesses.
- `unspecified_pointer_direction` appears at 2 candidate accesses.
- `void_result_used` appears at 1 candidate accesses.

## Output parameters

Generated pywin32 wrappers can return output values alongside the native return value. Late-bound calls may need explicit by-reference arguments. An unspecified direction requires a runtime check.

| Method | Native return | Other parameters to verify |
| --- | --- | --- |
| `AddMLeader` | `PTR(IAcadMLeader)` | `leaderLineIndex` (out) |
| `IAcad3DSolid.CheckInterference` | `PTR(IAcad3DSolid)` | `SolidsInterfere` (out) |
| `CopyObjects` | `VARIANT` | `IdPairs` (inout) |
| `GetBoundingBox` | `VOID` | `MinPoint` (out), `MaxPoint` (out) |
| `GetCustomScale` | `VOID` | `Numerator` (out), `Denominator` (out) |
| `IAcadTextStyle.GetFont` | `VOID` | `TypeFace` (out), `Bold` (out), `Italic` (out), `Charset` (out), `PitchAndFamily` (out) |
| `IAcadHatch.GetLoopAt` | `VOID` | `ObjectArray` (out) |
| `IAcadLWPolyline.GetWidth` | `VOID` | `StartWidth` (out), `EndWidth` (out) |
| `IAcadPolyline.GetWidth` | `VOID` | `StartWidth` (out), `EndWidth` (unspecified) |
| `GetWindowToPlot` | `VOID` | `LowerLeft` (out), `UpperRight` (out) |
| `GetXData` | `VOID` | `XDataType` (out), `XDataValue` (out) |

## Unresolved names, argument counts and interface mismatches

Line numbers are relative to each source file under the scanned root. The JSON includes receiver candidates, per-site signatures and output parameters.

| Classification | Source | Scope | Members or access helpers |
| --- | --- | --- | --- |
| `ambiguous_signature` | `cad_controller.py` (1893) | `CADController.polyline_get_width` | `GetWidth` |
| `ambiguous_signature` | `cad_controller.py` (1875) | `CADController.polyline_set_width` | `GetWidth` |
| `dynamic_member` | `cad_controller.py` (2058) | `CADController._create_spline_with_geometry.read_tangent` | `getattr` |
| `dynamic_member` | `cad_controller.py` (2218) | `CADController._create_text_with_geometry.number` | `getattr` |
| `dynamic_member` | `cad_controller.py` (8419) | `CADController._get_pref_object` | `getattr` |
| `dynamic_member` | `cad_controller.py` (5618) | `CADController._read_com_member` | `getattr` |
| `dynamic_member` | `cad_controller.py` (5906) | `CADController._set_com_property` | `com_set` |
| `dynamic_member` | `cad_controller.py` (985) | `CADController._set_pdf_layout_value` | `setattr` |
| `dynamic_member` | `cad_controller.py` (2548) | `CADController._table_auto_warning` | `getattr` |
| `dynamic_member` | `cad_controller.py` (7393, 7400, 7402, 7410, 7415, 7417) | `CADController._write_line_endpoints` | `getattr`, `setattr` |
| `dynamic_member` | `cad_controller.py` (8426) | `CADController.get_preference` | `getattr` |
| `dynamic_member` | `cad_controller.py` (5635, 5637) | `CADController.rename_layer` | `getattr`, `setattr` |
| `dynamic_member` | `cad_controller.py` (6040, 6042) | `CADController.set_current_text_style` | `getattr`, `setattr` |
| `dynamic_member` | `cad_controller.py` (5686, 5689) | `CADController.set_layer_state` | `getattr`, `setattr` |
| `dynamic_member` | `cad_controller.py` (8438, 8440, 8442) | `CADController.set_preference` | `com_set`, `getattr` |
| `dynamic_member` | `cad_controller.py` (8831, 8837, 8838, 8844, 8846, 8847) | `CADController.set_summary_info` | `getattr`, `setattr` |
| `dynamic_member` | `cad_utils.py` (84) | `com_get` | `getattr` |
| `dynamic_member` | `cad_utils.py` (100) | `com_set` | `setattr` |
| `unknown_member` | `cad_controller.py` (6756, 6785) | `CADController._scan_dimension_properties` | `AssociatedHandles`, `AssociativeHandles`, `ChordPoint1`, `ChordPoint2`, `DefPoint`, `DimLinePoint`, `TargetHandles`, `XLine1Point`, `XLine2Point` |
| `unknown_member` | `cad_controller.py` (2518, 2528, 2533) | `CADController._set_auto_row_height` | `AutoRowHeight`, `AutomaticRowHeight` |

## Reproduction

Use the same project revision and the indicated registered library for a type check. Both source fingerprints use LF line endings.

- Source SHA-256 `b0ed1875b793edf382465f10d05527f9d3dfcd22a03029a852476516f931475b`
- Scanner SHA-256 `c8474e490ae1e6630a627ab03f719844145ef23fc1fa3b5c5f65de4277b6726e`
- Type library progid `AutoCAD.Application.23.1`
- Type library description `AutoCAD 2019 Type Library`
- Type library guid `{E2077CF2-3573-4E66-B1DC-01118675056D}`
- Type library version `1.0`
- Type library file `acax23enu.tlb`
- Type library sha256 `55a9f0f3b2b10bef4a3660663c4bfac9bff134cd4a19f6ccedc86e663366094a`

```console
python scripts/audit_autocad_com.py --progid AutoCAD.Application.23.1 --output audit.json --markdown audit.md
```
