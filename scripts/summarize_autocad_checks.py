"""Create a public coverage index without publishing machine paths or raw CAD transcripts.

Supply manifests in chronological order. A later attempt replaces the whole
case. Failed attempts remain in the history and cannot count as a pass.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


# Only these native reports have public schemas. Never copy arbitrary case
# output into the index, as some files contain drawings or local paths.
CASE_REPORTS = {
    "files_view": ("files_view-calibration.json", "view-calibration.json"),
    "selection_text": ("selection_text.json", "text-replacements.json"),
    "typeface": ("localized-fonts.json", "localized-fonts.json"),
    "rotated_view": ("rotated_view.json", "rotated-view.json"),
    "rotated_mapping": ("rotated_mapping.json", "rotated-mapping.json"),
    "twisted_mapping": ("twisted_mapping.json", "twisted-mapping.json"),
    "bottom_mapping": ("bottom_mapping.json", "bottom-mapping.json"),
    "foreign_text_group": ("foreign_text_group.json", "foreign-text-group.json"),
    "document_status": ("document_status.json", "layout-switches.json"),
    "table": ("table.json", "table-heights.json"),
}


def report_digest(path):
    """Identify one result despite formatting, newline or Unicode escaping differences."""
    obj = json.loads(path.read_bytes())
    canonical = json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def summarize(tools, version, manifests, dimensions, workflow, interactive=()):
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Missing MCP version for this catalog.")
    catalog = set(tools)
    cases = {}
    history = []
    setup = set()

    def require_version(report, source):
        if not isinstance(report, dict) or report.get("version") != version:
            raise ValueError(f"Missing or mismatched MCP version in {source}. Expected {version}.")

    def names(values):
        if not isinstance(values, list) or not all(isinstance(v, str) and v in catalog for v in values):
            raise ValueError(f"Unknown tool list for {version}.")
        return sorted(set(values))

    def timeline(report):
        calls = report.get("timeline")
        if not isinstance(calls, list) or not calls:
            raise ValueError("Missing or malformed tool timeline.")
        for row in calls:
            if not isinstance(row, dict) or type(row.get("is_error")) is not bool or "tool" not in row:
                raise ValueError("Missing or malformed tool timeline.")
        return {
            "calls": len(calls),
            "tools": names([c["tool"] for c in calls if not c["is_error"]]),
            # An unexpected error while waiting for undo may be followed by
            # a successful read. It is not an intentional rejection test.
            "refusals": names([c["tool"] for c in calls if c["is_error"] and c.get("expected_error") is True]),
        }

    for manifest in manifests:
        require_version(manifest, "capability manifest")
        setup.update(names(manifest["setup"]))
        failures, repeats = [], []
        for name, check in manifest["cases"].items():
            if not name.isidentifier() or type(check["calls"]) is not int or check["calls"] < 1:
                raise ValueError("Invalid case identifier or call count.")
            if name in cases:
                repeats.append(name)
            if check["passed"] is not True:
                failures.append(name)
            cases[name] = {
                "passed": check["passed"] is True,
                "calls": check["calls"],
                "tools": names(check["tools"]),
                "refusals": names(check["refusals"]),
            }
            if "report_sha256" in check:
                digest = check["report_sha256"]
                if name not in CASE_REPORTS or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                    raise ValueError(f"Invalid report digest for {name}.")
                cases[name]["report_sha256"] = digest
        history.append({"case_count": len(manifest["cases"]), "failed": sorted(failures), "repeated": sorted(repeats)})

    if not cases or not all(v["passed"] for v in cases.values()):
        raise ValueError("Resolve all failing cases before publishing coverage.")
    require_version(dimensions, "dimension report")
    if dimensions.get("ok") is not True or dimensions.get("reopened") is not True or dimensions.get("failures") != {}:
        raise ValueError("Incomplete dimension round trip.")
    require_version(workflow, "design workflow report")
    if workflow.get("saved_and_reopened") is not True or workflow.get("validation_passed") is not True:
        raise ValueError("Incomplete design round trip.")
    additional = {"dimension_edits": timeline(dimensions), "design_workflow": timeline(workflow)}
    for report in interactive:
        require_version(report, "interactive report")
        case = report.get("case")
        if case not in ("selection", "preview", "virtual-device") or report.get("passed") is not True:
            raise ValueError("Cannot publish a partial interactive check.")
        additional[case] = timeline(report)
    ok, refused = set(setup), set()
    for entry in (*cases.values(), *additional.values()):
        ok.update(entry["tools"])
        refused.update(entry["refusals"])
    return {
        "version": version,
        "registered_tools": len(catalog),
        "tools_with_successful_reply": len(ok),
        "tools_with_success_and_refusal": len(ok & refused),
        "refusal_only": sorted(refused - ok),
        "outside_passing_traces": sorted(catalog - ok - refused),
        "attempts": history,
        "setup": sorted(setup),
        "cases": dict(sorted(cases.items())),
        "additional": additional,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, action="append", required=True)
    parser.add_argument("--dimensions", type=Path, required=True)
    parser.add_argument("--workflow", type=Path, required=True)
    parser.add_argument("--interactive", type=Path, action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    def read(path):
        return json.loads(path.read_text(encoding="utf-8-sig"))

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix="cad-coverage-") as tmp:
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=tmp,
            CAD_MCP_LOG_PATH=str(Path(tmp) / "check.log"),
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_TOOLS_INCLUDE="",
            CAD_MCP_TOOLS_EXCLUDE="",
            CAD_MCP_LOG_LEVEL="WARNING",
            CAD_MCP_STRICT_PREFLIGHT="0",
        )
        from src import server
        import logging

        try:
            report = summarize(
                [tool.name for tool in server._registered_tools()],
                server.mcp.version,
                [read(m) for m in args.manifest],
                read(args.dimensions),
                read(args.workflow),
                [read(m) for m in args.interactive],
            )
        finally:
            logging.shutdown()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in report.items() if k not in {"cases", "additional"}}, indent=2))


if __name__ == "__main__":
    main()
