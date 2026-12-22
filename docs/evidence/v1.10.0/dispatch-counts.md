# AutoCAD ActiveX method coverage

Observed a normal pywin32 return for **158 of 163 method names**. A direct call matched **354 of 401 source locations** with a normal return.

A void return or an error code can both count as normal. Check the drawing evidence for the actual outcome. The same method name can belong to different interfaces. Counts include negative tests and recovery paths.

下表统计方法调用与源码位置。正常返回仍可能包含错误码。图纸是否改对，需要另外核对原生读数和保存文件。

## Methods

Methods without a normal return appear first. Direct coverage counts locations, regardless of frequency.

| Method | Normal exits | Exceptions | Direct coverage |
| --- | ---: | ---: | ---: |
| DisplayPlotPreview | 0 | 0 | 0/1 |
| LoadArx | 0 | 0 | 0/1 |
| PlotToDevice | 0 | 0 | 0/1 |
| SelectOnScreen | 0 | 0 | 0/2 |
| UnloadArx | 0 | 0 | 0/1 |
| Add | 323 | 0 | 17/21 |
| Add3DFace | 2 | 0 | 1/1 |
| Add3DMesh | 1 | 0 | 1/1 |
| Add3DPoly | 1 | 0 | 1/1 |
| AddArc | 2 | 0 | 1/1 |
| AddAttribute | 3 | 0 | 1/1 |
| AddBox | 8 | 0 | 1/1 |
| AddCircle | 76 | 0 | 3/3 |
| AddCone | 1 | 0 | 1/1 |
| AddCylinder | 1 | 0 | 1/1 |
| AddDim3PointAngular | 1 | 0 | 1/1 |
| AddDimAligned | 11 | 0 | 2/2 |
| AddDimAngular | 1 | 0 | 1/1 |
| AddDimArc | 1 | 0 | 1/1 |
| AddDimDiametric | 1 | 0 | 1/1 |
| AddDimOrdinate | 1 | 0 | 1/1 |
| AddDimRadial | 2 | 0 | 1/1 |
| AddDimRotated | 1 | 0 | 1/1 |
| AddEllipse | 2 | 0 | 1/1 |
| AddEllipticalCone | 1 | 0 | 1/1 |
| AddEllipticalCylinder | 1 | 0 | 1/1 |
| AddExtrudedSolid | 1 | 0 | 1/1 |
| AddExtrudedSolidAlongPath | 1 | 0 | 1/1 |
| AddHatch | 5 | 0 | 1/1 |
| AddItems | 94 | 0 | 2/2 |
| AddLeader | 2 | 0 | 1/1 |
| AddLightWeightPolyline | 15 | 0 | 1/1 |
| AddLine | 70 | 0 | 1/1 |
| AddMInsertBlock | 4 | 0 | 1/1 |
| AddMLeader | 1 | 0 | 1/1 |
| AddMLine | 1 | 0 | 1/1 |
| AddMText | 4 | 0 | 2/2 |
| AddPoint | 1 | 0 | 1/1 |
| AddPolyfaceMesh | 1 | 0 | 1/1 |
| AddPViewport | 1 | 0 | 1/1 |
| AddRaster | 2 | 0 | 1/1 |
| AddRay | 1 | 0 | 1/1 |
| AddRegion | 3 | 0 | 1/1 |
| AddRevolvedSolid | 1 | 0 | 1/1 |
| AddShape | 1 | 0 | 1/1 |
| AddSolid | 1 | 0 | 1/1 |
| AddSphere | 1 | 0 | 1/1 |
| AddSpline | 4 | 0 | 1/1 |
| AddTable | 4 | 0 | 1/1 |
| AddText | 17 | 0 | 1/1 |
| AddTolerance | 1 | 0 | 1/1 |
| AddTorus | 1 | 0 | 1/1 |
| AddTrace | 1 | 0 | 1/1 |
| AddVertex | 2 | 0 | 1/1 |
| AddWedge | 1 | 0 | 1/1 |
| AddXline | 1 | 0 | 1/1 |
| AngleFromXAxis | 1 | 0 | 1/1 |
| AngleToReal | 1 | 0 | 1/1 |
| AngleToString | 1 | 0 | 1/1 |
| AppendInnerLoop | 2 | 0 | 1/1 |
| AppendItems | 1 | 0 | 1/1 |
| AppendOuterLoop | 6 | 0 | 2/2 |
| ArrayPolar | 1 | 0 | 1/1 |
| ArrayRectangular | 2 | 0 | 1/1 |
| AttachExternalReference | 2 | 0 | 1/1 |
| AuditInfo | 1 | 0 | 1/1 |
| Boolean | 1 | 0 | 1/1 |
| CheckInterference | 4 | 0 | 1/2 |
| Clear | 8 | 0 | 2/2 |
| Close | 140 | 0 | 1/1 |
| Copy | 1 | 0 | 1/1 |
| CopyFrom | 13 | 0 | 4/4 |
| CopyObjects | 5 | 0 | 1/1 |
| Delete | 187 | 0 | 8/13 |
| Display | 2 | 0 | 1/1 |
| DistanceToReal | 1 | 0 | 1/1 |
| EndUndoMark | 11 | 0 | 1/1 |
| Erase | 1 | 0 | 1/1 |
| Evaluate | 14 | 0 | 5/7 |
| Explode | 2 | 0 | 1/1 |
| Export | 92 | 0 | 1/1 |
| GetAcadState | 1551 | 19 | 4/5 |
| GetAttributes | 9 | 0 | 1/1 |
| GetBoundingBox | 164 | 0 | 2/4 |
| GetBulge | 56 | 0 | 5/5 |
| GetCanonicalMediaNames | 2 | 0 | 1/1 |
| GetColumnWidth | 36 | 0 | 1/1 |
| GetConstantAttributes | 9 | 0 | 1/1 |
| GetCustomScale | 11 | 0 | 3/3 |
| GetExtensionDictionary | 1 | 0 | 1/1 |
| GetFont | 49 | 0 | 3/3 |
| GetInterfaceObject | 6 | 42 | 1/1 |
| GetLoopAt | 24 | 0 | 2/2 |
| GetMargin | 40 | 0 | 1/1 |
| GetPlotDeviceNames | 5 | 0 | 1/2 |
| GetPlotStyleTableNames | 1 | 0 | 1/1 |
| GetRowHeight | 71 | 0 | 4/4 |
| GetRowType | 7 | 0 | 1/1 |
| GetText | 19 | 0 | 2/2 |
| GetTextHeight | 5 | 0 | 1/1 |
| GetVariable | 4153 | 1 | 28/29 |
| GetWidth | 4 | 0 | 2/2 |
| GetWindowToPlot | 10 | 0 | 2/2 |
| GetXData | 7 | 0 | 2/2 |
| HandleToObject | 964 | 26 | 5/6 |
| Highlight | 6 | 0 | 1/1 |
| Import | 2 | 0 | 1/1 |
| InsertBlock | 8 | 0 | 1/1 |
| IntersectWith | 6 | 0 | 2/2 |
| Item | 1639 | 82 | 61/71 |
| ListArx | 1 | 0 | 1/1 |
| Load | 3 | 0 | 1/1 |
| Mirror | 1 | 0 | 1/1 |
| Mirror3D | 1 | 0 | 1/1 |
| Move | 2 | 0 | 1/1 |
| Offset | 1 | 0 | 1/1 |
| Open | 37 | 0 | 1/3 |
| PlotToFile | 5 | 0 | 4/5 |
| PolarPoint | 1 | 0 | 1/1 |
| PurgeAll | 1 | 0 | 1/1 |
| RealToString | 1 | 0 | 1/1 |
| RefreshPlotDeviceInfo | 14 | 0 | 4/7 |
| Regen | 199 | 0 | 5/5 |
| Reload | 1 | 0 | 1/1 |
| Rotate | 4 | 0 | 1/1 |
| Rotate3D | 1 | 0 | 1/1 |
| Save | 41 | 0 | 1/1 |
| SaveAs | 104 | 0 | 1/1 |
| ScaleEntity | 12 | 0 | 1/1 |
| SectionSolid | 1 | 0 | 1/1 |
| Select | 73 | 0 | 6/6 |
| SelectAtPoint | 1 | 0 | 1/1 |
| SelectByPolygon | 4 | 0 | 1/1 |
| SendCommand | 30 | 0 | 6/7 |
| SetBulge | 3 | 0 | 1/1 |
| SetCellValue | 10 | 0 | 1/1 |
| SetColumnWidth | 2 | 0 | 1/1 |
| SetCustomScale | 1 | 0 | 1/2 |
| SetFont | 13 | 0 | 1/1 |
| SetLayoutsToPlot | 1 | 0 | 1/1 |
| SetMargin | 40 | 0 | 1/1 |
| SetPattern | 1 | 0 | 1/1 |
| SetRGB | 6 | 0 | 2/3 |
| SetRowHeight | 11 | 0 | 3/3 |
| SetText | 1 | 0 | 1/1 |
| SetTextHeight | 5 | 0 | 1/1 |
| SetVariable | 25 | 0 | 2/4 |
| SetView | 11 | 0 | 1/1 |
| SetWidth | 2 | 0 | 1/1 |
| SetWindowToPlot | 1 | 0 | 1/2 |
| SetXData | 2 | 0 | 1/1 |
| SliceSolid | 1 | 0 | 1/1 |
| StartUndoMark | 11 | 0 | 1/1 |
| TransformBy | 1 | 0 | 1/1 |
| TranslateCoordinates | 196 | 0 | 7/8 |
| Unload | 1 | 0 | 1/1 |
| Update | 342 | 137 | 16/16 |
| ZoomAll | 1 | 0 | 1/1 |
| ZoomCenter | 26 | 0 | 3/3 |
| ZoomExtents | 42 | 0 | 1/1 |
| ZoomPrevious | 1 | 0 | 1/1 |
| ZoomScaled | 1 | 0 | 1/1 |
| ZoomWindow | 21 | 0 | 1/1 |

## Source locations without a confirmed normal return

The recorder requires one unambiguous match by direct caller, line and method. A missing observation may indicate an indirect call, a shared line, an untested path or a method outside the generated wrappers. Properties are outside the scope of this report.

| Method | Exceptions | Source line and column |
| --- | ---: | --- |
| Add | 0 | [cad_controller.py L623.27](../../../src/cad_controller.py#L623) |
| Add | 0 | [cad_controller.py L623.92](../../../src/cad_controller.py#L623) |
| Add | 0 | [cad_controller.py L8287.13](../../../src/cad_controller.py#L8287) |
| Add | 0 | [cad_controller.py L8306.13](../../../src/cad_controller.py#L8306) |
| CheckInterference | 0 | [cad_controller.py L3472.27](../../../src/cad_controller.py#L3472) |
| Delete | 0 | [cad_controller.py L2281.25](../../../src/cad_controller.py#L2281) |
| Delete | 0 | [cad_controller.py L3753.21](../../../src/cad_controller.py#L3753) |
| Delete | 0 | [cad_controller.py L6182.21](../../../src/cad_controller.py#L6182) |
| Delete | 0 | [cad_controller.py L7170.21](../../../src/cad_controller.py#L7170) |
| Delete | 0 | [cad_controller.py L7804.17](../../../src/cad_controller.py#L7804) |
| DisplayPlotPreview | 0 | [cad_controller.py L8158.13](../../../src/cad_controller.py#L8158) |
| Evaluate | 0 | [cad_controller.py L3243.17](../../../src/cad_controller.py#L3243) |
| Evaluate | 0 | [hatch_gradient.py L142.17](../../../src/hatch_gradient.py#L142) |
| GetAcadState | 0 | [cad_controller.py L270.28](../../../src/cad_controller.py#L270) |
| GetBoundingBox | 0 | [cad_controller.py L7283.24](../../../src/cad_controller.py#L7283) |
| GetBoundingBox | 0 | [transform_checks.py L131.25](../../../src/transform_checks.py#L131) |
| GetPlotDeviceNames | 0 | [cad_controller.py L8017.46](../../../src/cad_controller.py#L8017) |
| GetVariable | 0 | [cad_controller.py L527.16](../../../src/cad_controller.py#L527) |
| HandleToObject | 11 | [cad_controller.py L4266.58](../../../src/cad_controller.py#L4266) |
| Item | 0 | [cad_block_geometry.py L400.25](../../../src/cad_block_geometry.py#L400) |
| Item | 0 | [cad_block_geometry.py L403.29](../../../src/cad_block_geometry.py#L403) |
| Item | 0 | [cad_block_geometry.py L417.33](../../../src/cad_block_geometry.py#L417) |
| Item | 0 | [cad_controller.py L3942.24](../../../src/cad_controller.py#L3942) |
| Item | 0 | [cad_controller.py L4402.65](../../../src/cad_controller.py#L4402) |
| Item | 0 | [cad_controller.py L5397.46](../../../src/cad_controller.py#L5397) |
| Item | 0 | [cad_controller.py L6072.21](../../../src/cad_controller.py#L6072) |
| Item | 0 | [cad_controller.py L8192.22](../../../src/cad_controller.py#L8192) |
| Item | 0 | [cad_tools/solid_tools.py L220.28](../../../src/cad_tools/solid_tools.py#L220) |
| Item | 2 | [cad_controller.py L3866.28](../../../src/cad_controller.py#L3866) |
| LoadArx | 0 | [cad_controller.py L8737.13](../../../src/cad_controller.py#L8737) |
| Open | 0 | [cad_controller.py L573.19](../../../src/cad_controller.py#L573) |
| Open | 0 | [cad_controller.py L721.17](../../../src/cad_controller.py#L721) |
| PlotToDevice | 0 | [cad_controller.py L8078.27](../../../src/cad_controller.py#L8078) |
| PlotToFile | 0 | [cad_controller.py L1287.38](../../../src/cad_controller.py#L1287) |
| RefreshPlotDeviceInfo | 0 | [cad_controller.py L1204.25](../../../src/cad_controller.py#L1204) |
| RefreshPlotDeviceInfo | 0 | [cad_controller.py L1206.25](../../../src/cad_controller.py#L1206) |
| RefreshPlotDeviceInfo | 0 | [cad_controller.py L8016.9](../../../src/cad_controller.py#L8016) |
| SelectOnScreen | 0 | [cad_controller.py L8619.53](../../../src/cad_controller.py#L8619) |
| SelectOnScreen | 0 | [cad_controller.py L8620.49](../../../src/cad_controller.py#L8620) |
| SendCommand | 0 | [cad_controller.py L591.13](../../../src/cad_controller.py#L591) |
| SetCustomScale | 0 | [cad_controller.py L1106.21](../../../src/cad_controller.py#L1106) |
| SetRGB | 0 | [cad_controller.py L5545.17](../../../src/cad_controller.py#L5545) |
| SetVariable | 0 | [cad_controller.py L512.21](../../../src/cad_controller.py#L512) |
| SetVariable | 0 | [cad_controller.py L526.13](../../../src/cad_controller.py#L526) |
| SetWindowToPlot | 0 | [cad_controller.py L1108.21](../../../src/cad_controller.py#L1108) |
| TranslateCoordinates | 0 | [cad_controller.py L6342.30](../../../src/cad_controller.py#L6342) |
| UnloadArx | 0 | [cad_controller.py L8746.13](../../../src/cad_controller.py#L8746) |

Source SHA-256 b0ed1875b793edf382465f10d05527f9d3dfcd22a03029a852476516f931475b

Audit type library `{E2077CF2-3573-4E66-B1DC-01118675056D}` version `1.0` via `AutoCAD.Application.23.1`. File SHA-256 `55a9f0f3b2b10bef4a3660663c4bfac9bff134cd4a19f6ccedc86e663366094a`.
