/**
 * Read the published pair and optional ISO-25 and cover annotation tests.
 * The independent decoder is installed separately. No CAD or network calls.
 */
import assert from "node:assert/strict"
import { createHash } from "node:crypto"
import { readFileSync, writeFileSync } from "node:fs"
import { join, resolve } from "node:path"
import { pathToFileURL } from "node:url"
import { parseArgs } from "node:util"

const { values } = parseArgs({
  options: {
    dependencies: { type: "string", default: "build/dwg-checks" },
    drawings: { type: "string", default: "examples/planetary-drive" },
    dimensions: { type: "string" },
    annotation: { type: "string" },
    installed: { type: "string" },
    arrays: { type: "string" },
    output: { type: "string" },
  },
})
const pkg = resolve(values.dependencies, "node_modules/@mlightcad/libredwg-web")
const readJSON = file => JSON.parse(readFileSync(file, "utf8"))
const { name, version } = readJSON(join(pkg, "package.json"))
assert.equal(name, "@mlightcad/libredwg-web")
assert.equal(version, "0.9.16")
const { LibreDwg, Dwg_Error } = await import(pathToFileURL(join(pkg, "dist/libredwg-web.js")))
const reader = await LibreDwg.create(join(pkg, "wasm"))

function readDrawing(file, inspect) {
  const bytes = readFileSync(file)
  assert.equal(bytes.subarray(0, 6).toString(), "AC1032")
  // Read the decoder's status directly so a warning survives into the report.
  // FS is the in-memory WASM filesystem, separate from the local DWG.
  const wasm = reader.wasmInstance
  const path = "input.dwg"
  wasm.FS.writeFile(path, bytes)
  let ptr
  let status
  try {
    const result = wasm.dwg_read_file(path)
    ptr = result.data
    status = result.error
    assert.ok(ptr)
    assert.ok(status === 0 || status === Dwg_Error.UNHANDLEDCLASS, "DWG decoder error " + status)
    const db = reader.convert(ptr)
    const sha256 = createHash("sha256").update(bytes).digest("hex")
    return { sha256, warnings: status ? [Dwg_Error[status]] : [], ...inspect(db, ptr) }
  } finally {
    wasm.FS.unlink(path)
    if (ptr && (status & Dwg_Error.OUTOFMEM)) wasm.dwg_abandon(ptr)
    else if (ptr) reader.dwg_free(ptr)
  }
}

function model(db) {
  const byHandle = new Map(db.entities.map(entity => [entity.handle, entity]))
  assert.equal(byHandle.size, 525)
  assert.equal(byHandle.size, db.entities.length)
  return { byHandle, blocks: db.tables.BLOCK_RECORD.entries }
}

function inspectBore(drawing, expected, text) {
  const bore = drawing.byHandle.get("96")
  const dim = drawing.byHandle.get("1EA")
  assert.equal(bore.type, "CIRCLE")
  assert.equal(bore.layer, "M-FLANGE")
  assert.deepEqual(bore.center, { x: 339.5, y: 184, z: 0 })
  assert.equal(dim.subclassMarker, "AcDbDiametricDimension")
  assert.equal(dim.styleName, "ISO-25")
  assert.equal(dim.text, expected.text_override)
  close(40, bore.radius * 2)
  close(expected.bore_diameter_mm, bore.radius * 2)
  close(expected.measurement_mm, dim.measurement)
  close(bore.radius * 2, dim.measurement)
  const labels = drawing.blocks.find(b => b.name === dim.name).entities.filter(e => e.type === "MTEXT")
  assert.equal(labels.length, 1)
  const [label] = labels
  assert.equal(label.text, text)
  for (const point of [dim.definitionPoint, dim.centerPoint]) {
    close(bore.radius, Math.hypot(point.x - bore.center.x, point.y - bore.center.y, point.z - bore.center.z))
  }
  close(2 * bore.center.x, dim.definitionPoint.x + dim.centerPoint.x)
  close(2 * bore.center.y, dim.definitionPoint.y + dim.centerPoint.y)
  for (const [i, key] of ["x", "y", "z"].entries()) {
    close(expected.text_position[i], label.insertionPoint[key])
    if (i < 2) close(expected.text_position[i], dim.textPoint[key])
  }
  return {
    dimension_handle: dim.handle, bore_handle: bore.handle, measurement_mm: dim.measurement,
    bore_diameter_mm: bore.radius * 2, override: dim.text, block: dim.name, text_handle: label.handle,
    display_text: label.text, text_position: [dim.textPoint.x, dim.textPoint.y, label.insertionPoint.z],
  }
}

function inspectCover(folder) {
  const first = readDrawing(join(folder, "orbit-09.dwg"), model)
  const second = readDrawing(join(folder, "orbit-10.dwg"), model)
  const changed = []
  const tables = []
  for (const [handle, before] of first.byHandle) {
    const after = second.byHandle.get(handle)
    assert.ok(after, handle)
    if (before.type === "ACAD_TABLE") {
      // The reader omits the table cells. Compare its display block and
      // leave cell validation to the independent DXF and ActiveX checks.
      const graphics = drawing => drawing.blocks.find(b => b.handle === before.blockRecordHandle).entities
      const original = graphics(first)
      assert.equal(original.length, 74)
      assert.deepEqual(original, graphics(second))
      tables.push({
        handle,
        display_objects: original.length,
        owner_ids: [before.ownerDictionaryHardId, after.ownerDictionaryHardId],
      })
      assert.deepEqual({ ...before, ownerDictionaryHardId: after.ownerDictionaryHardId }, after)
    } else if (before.type === "CIRCLE" && before.radius !== after.radius) {
      assert.equal(before.layer, "M-FLANGE")
      assert.equal(before.radius, 4.5)
      assert.equal(after.radius, 5)
      assert.deepEqual({ ...before, radius: 5 }, after)
      changed.push(handle)
    } else {
      assert.deepEqual(before, after, `Unexpected DWG difference at handle ${handle}`)
    }
  }
  assert.equal(tables.length, 1)
  assert.deepEqual(changed.sort(), ["98", "99", "9A", "9B", "9C", "9D", "9E", "9F"])
  return {
    sha256: { "orbit-09.dwg": first.sha256, "orbit-10.dwg": second.sha256 },
    warnings: { "orbit-09.dwg": first.warnings, "orbit-10.dwg": second.warnings },
    model_space_entities: first.byHandle.size,
    radius_changes: changed,
    table: tables[0],
    bore: inspectBore(second, {
      measurement_mm: 40, bore_diameter_mm: 40, text_override: "", text_position: [345.5, 188.36, 0],
    }, "∅40"),
  }
}

function inspectAnnotations(folder, cover) {
  const native = readJSON(join(folder, "report.json"))
  assert.equal(native.source_sha256, cover.sha256["orbit-10.dwg"])
  assert.equal(native.dimension_handle, cover.bore.dimension_handle)
  assert.equal(native.bore_handle, cover.bore.bore_handle)
  const checks = {}
  for (const [stage, override, display] of [
    ["literal", "40 ±0.1", "40 ±0.1"],
    ["reference", "REF <>", "REF ∅40"],
    ["cleared", "", "∅40"],
  ]) {
    const expected = native.observations[stage]
    assert.equal(expected.text_override, override)
    const check = readDrawing(join(folder, "test-only-" + stage + ".dwg"),
      db => inspectBore(model(db), expected, display))
    if (stage === "reference") assert.notDeepEqual(check.text_position, cover.bore.text_position)
    else check.text_position.forEach((v, i) => close(cover.bore.text_position[i], v))
    checks[stage] = check
  }
  return checks
}

function inspectInstalled(folder, cover) {
  const native = readJSON(join(folder, "report.json"))
  assert.equal(native.ok, true)
  assert.equal(native.original_sha256, cover.sha256["orbit-09.dwg"])
  const checks = {}
  for (const [stage, file, override, display] of [
    ["reopened", "改孔 Ø10.dwg", "", "∅40"],
    ["annotation_reopened", "直径标注.dwg", "参考 REF <> ±0.1", "参考 REF ∅40 ±0.1"],
    ["cleared_reopened", "恢复自动文字.dwg", "", "∅40"],
  ]) {
    const { label, circles } = native[stage]
    assert.equal(label.handle, cover.bore.dimension_handle)
    assert.equal(label.text_override, override)
    assert.equal(circles.bore.handle, cover.bore.bore_handle)
    assert.equal(Object.keys(circles).length, 11)
    checks[stage] = readDrawing(join(folder, file), db => {
      const drawing = model(db)
      const holes = []
      for (const [role, item] of Object.entries(circles)) {
        const circle = drawing.byHandle.get(item.handle)
        assert.equal(circle.type, "CIRCLE")
        assert.equal(circle.layer, "M-FLANGE")
        close(item.diameter, circle.radius * 2)
        for (const [i, key] of ["x", "y", "z"].entries()) close(item.center[i], circle.center[key])
        if (role.startsWith("hole_")) {
          holes.push(item.handle)
          close(10, circle.radius * 2)
        }
      }
      assert.deepEqual(holes.sort(), cover.radius_changes)
      return inspectBore(drawing, {
        text_override: label.text_override, text_position: label.text_position,
        bore_diameter_mm: circles.bore.diameter, measurement_mm: label.measurement,
      }, display)
    })
  }
  return checks
}

function close(expected, observed) {
  assert.ok(Number.isFinite(observed) && Math.abs(observed - expected) < 1e-6,
    `Expected ${expected}, found ${observed}`)
}

function inspectArrays(file) {
  return readDrawing(file, db => {
    const block = db.tables.BLOCK_RECORD.entries.find(b => b.name === "Bore")
    assert.equal(block.entities.length, 1)
    const [circle] = block.entities
    assert.equal(circle.type, "CIRCLE")
    assert.deepEqual(circle.center, { x: 0, y: 0, z: 0 })
    close(1, circle.radius)
    const inserts = db.entities.filter(e => e.type === "INSERT" && e.name === "Bore")
    assert.equal(inserts.length, 5)
    const checks = {}
    // Enumerate all locations from persisted fields, independently of the
    // runtime's constant-time calculation and the first instance's COM box.
    for (const [name, x, y, rows, columns, dr, dc, angle, scale, expected] of [
      ["rotated", 20, 25, 3, 4, 30, 40, Math.PI / 2, 2, [-42, 23, 22, 147]],
      ["negative", 20, 120, 2, 2, 15.25, -20.75, 0, 1, [-1.75, 119, 21, 136.25]],
      ["single", 320, 145, 1, 1, 0, 0, 0, 1, [319, 144, 321, 146]],
      ["subunit", 250, 155, 1, 2, 0, 0.125, 0, 1, [249, 154, 251.125, 156]],
    ]) {
      const found = inserts.filter(e => Math.hypot(e.insertionPoint.x - x, e.insertionPoint.y - y) < 1e-6)
      assert.equal(found.length, 1)
      const [e] = found
      assert.deepEqual(e.extrusionDirection, { x: 0, y: 0, z: 1 })
      assert.equal(e.rowCount, rows)
      assert.equal(e.columnCount, columns)
      close(dr, e.rowSpacing)
      close(dc, e.columnSpacing)
      close(scale, e.xScale)
      close(scale, e.yScale)
      close(angle, e.rotation)
      const xs = [], ys = [], radius = circle.radius * e.xScale
      for (let r = 0; r < e.rowCount; r++) {
        for (let c = 0; c < e.columnCount; c++) {
          const dx = c * e.columnSpacing, dy = r * e.rowSpacing
          xs.push(e.insertionPoint.x + dx * Math.cos(e.rotation) - dy * Math.sin(e.rotation))
          ys.push(e.insertionPoint.y + dx * Math.sin(e.rotation) + dy * Math.cos(e.rotation))
        }
      }
      const box = [Math.min(...xs) - radius, Math.min(...ys) - radius,
        Math.max(...xs) + radius, Math.max(...ys) + radius]
      box.forEach((v, i) => close(expected[i], v))
      checks[name] = { handle: e.handle, instances: xs.length, row_spacing: e.rowSpacing,
        column_spacing: e.columnSpacing, bounds: box }
    }
    return { checks }
  })
}

function inspectDimensions(folder) {
  const native = readJSON(join(folder, "report.json"))
  assert.deepEqual(native.failures, {})
  assert.equal(native.reopened, true)
  const expected = {
    aligned: "40",
    rotated: "REF 35",
    radial: "REF R10",
    diametric: "REF ∅20",
    ordinate: "REF 145",
    angular: "REF 90°",
    "3point_angular": "REF 90°",
    arc: "REF 23.56",
  }
  assert.deepEqual(Object.keys(native.dimensions).sort(), Object.keys(expected).sort())
  return readDrawing(join(folder, "dimensions.dwg"), (db, ptr) => {
    const checks = {}
    const blocks = new Map(db.tables.BLOCK_RECORD.entries.map(b => [b.name, b.entities]))
    for (const [kind, body] of Object.entries(expected)) {
      const { before, after, reopened } = native.dimensions[kind]
      const handle = reopened.handle
      assert.equal(handle, before.handle)
      assert.equal(handle, after.handle)
      assert.match(handle, /^[0-9A-F]+$/)
      // ARC_DIMENSION can be absent from the high-level entity array.
      // Resolve every kind from its binary record using the original handle.
      const id = BigInt("0x" + handle)
      const obj = reader.dwg_resolve_handle_silent(ptr, id)
      assert.ok(obj)
      assert.equal(reader.dwg_obj_get_handle_value(obj), id)
      const record = reader.dwg_object_to_entity_tio(obj)
      assert.ok(record)
      const read = key => reader.dwg_dynapi_entity_data(record, key)
      const measurement = read("act_measurement")
      const override = read("user_text")
      const mid = read("text_midpt")
      const point = [mid.x, mid.y, read("elevation")]
      const block = reader.dwg_entity_get_block_name(record, "block")
      const labels = blocks.get(block).filter(e => e.type === "MTEXT")
      assert.equal(labels.length, 1)
      const [label] = labels
      assert.equal(label.text, body)
      assert.equal(override, kind === "aligned" ? "" : "REF <>")
      close(before.measurement, measurement)
      for (const item of [after, reopened]) {
        close(item.measurement, measurement)
        assert.equal(item.text_override, override)
        for (const [i, key] of ["x", "y", "z"].entries()) {
          close(item.text_position[i], point[i])
          close(item.text_position[i], label.insertionPoint[key])
        }
      }
      checks[kind] = {
        handle, measurement, override, point, block, text_handle: label.handle, display_text: label.text,
      }
    }
    return { checks }
  })
}

const report = { decoder: { name, version }, cover: inspectCover(values.drawings) }
if (values.dimensions) report.dimensions = inspectDimensions(values.dimensions)
if (values.annotation) report.annotation = inspectAnnotations(values.annotation, report.cover)
if (values.installed) report.installed = inspectInstalled(values.installed, report.cover)
if (values.arrays) report.arrays = inspectArrays(values.arrays)
const json = JSON.stringify(report, null, 2) + "\n"
if (values.output) writeFileSync(values.output, json, { flag: "wx" })
else process.stdout.write(json)
