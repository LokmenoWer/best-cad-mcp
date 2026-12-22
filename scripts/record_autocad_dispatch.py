"""Measure real pywin32 method exits while running one existing verification client.

    python scripts/record_autocad_dispatch.py build/dispatch.json capabilities --output-dir build/all

Choose the audit type library with --progid before the output path, or set
CAD_MCP_AUTOCAD_PROGID. The same preference is passed to the verification client.
Requires CPython 3.12+ for sys.monitoring. This wrapper leaves dispatch,
arguments and return values alone. It records generated wrapper names, counts
and uniquely attributable source locations. A normal method exit is not proof
of a successful CAD operation.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import runpy
import sys

CLIENTS = {
    "capabilities": "verify_autocad_capabilities.py",
    "dimensions": "verify_dimension_edits.py",
    "workflow": "verify_design_workflow.py",
    "interactive": "verify_autocad_interactive.py",
}
PROGID_ENV = "CAD_MCP_AUTOCAD_PROGID"


def _registered_library(progid):
    """Resolve the static contract without opening or attaching to AutoCAD."""
    from scripts.audit_autocad_com import registered_library

    requested = progid if progid is not None else os.getenv(PROGID_ENV, "")
    if requested.strip():
        return registered_library(requested.strip())
    if progid is not None:
        raise ValueError("--progid cannot be blank.")
    try:
        return registered_library("AutoCAD.Application")
    except FileNotFoundError:
        # Some installations register only versioned ProgIDs. Use the same
        # registry-only discovery and ordering as the controller.
        from src.cad_controller import CADController

        for candidate in CADController._autocad_prog_id_candidates():
            if candidate == "AutoCAD.Application":
                continue
            try:
                return registered_library(candidate)
            except FileNotFoundError:
                continue
        raise ValueError("No registered AutoCAD type library found. Specify --progid.") from None


def _library_identity(metadata):
    """Compare the library, allowing generic and versioned aliases for the same registration."""
    fields = ("guid", "version", "sha256")
    if (
        not isinstance(metadata, dict)
        or any(not isinstance(metadata.get(k), str) or not metadata[k].strip() for k in fields)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", metadata["sha256"])
    ):
        raise ValueError("Missing or invalid type library fingerprint. Re-record with a registered type library.")
    return tuple(metadata[key].casefold() for key in fields)


def wrapper_name(code):
    path = code.co_filename
    if not path.startswith("<COMObject ") and "/gen_py/" not in path.replace("\\", "/").lower():
        return None
    name = code.co_name
    return name if name.isidentifier() and not name.startswith("_") else None


def _exit_counts(values):
    if not isinstance(values, dict) or any(
        key not in {"returned", "raised"} or type(value) is not int or value < 0 for key, value in values.items()
    ):
        raise ValueError("Unexpected method counts.")
    # An explicit zero must not turn an unobserved site into an observed one.
    return Counter({key: value for key, value in values.items() if value})


class CallSites:
    """Count only direct calls matching a known file, line and method name."""

    def __init__(self, source, root):
        self.index = {}
        self.counts = {}
        for site in source["sites"]:
            if site["access"] != "call" or not site["member"]:
                continue
            path, line, column = site["path"], site["line"], site["column"]
            member = site["member"]
            label = f"{path}:{line}:{column} {member}"
            self.counts[label] = Counter()
            key = os.path.normcase(str(root / path)), line, member.casefold()
            # Bytecode line numbers alone cannot disambiguate two equal calls.
            self.index[key] = label if key not in self.index else None

    def record(self, code, name, outcome, frame):
        if frame.f_code is not code or frame.f_back is None:
            return
        caller = frame.f_back
        key = os.path.normcase(caller.f_code.co_filename), caller.f_lineno, name.casefold()
        label = self.index.get(key)
        if label:
            self.counts[label][outcome] += 1

    def merge(self, counts, *, methods=None):
        if not isinstance(counts, dict) or self.counts.keys() != counts.keys():
            raise ValueError("The call sites differ. Re-run the client with this revision.")
        incoming = {label: _exit_counts(values) for label, values in counts.items()}
        if methods is not None:
            # Each direct observation is also a method exit. Indirect calls can
            # increase method totals, but cannot cover a deficit in another run.
            direct = {}
            for label, values in incoming.items():
                direct.setdefault(label.rsplit(" ", 1)[1].casefold(), Counter()).update(values)
            if any(not direct[name.casefold()] <= totals for name, totals in methods.items()):
                raise ValueError("Direct call counts exceed the reported method counts.")
        for label, values in incoming.items():
            self.counts[label].update(values)

    def report(self):
        return {
            "total": len(self.counts),
            "with_normal_return": sum(bool(v["returned"]) for v in self.counts.values()),
            "exception_only": sum(bool(v["raised"]) and not v["returned"] for v in self.counts.values()),
            "unobserved": sum(not v for v in self.counts.values()),
            "counts": self.counts,
        }


@contextmanager
def observe(sites=None):
    monitor = getattr(sys, "monitoring", None)
    if monitor is None:
        raise RuntimeError("Recording dispatch requires CPython 3.12 or newer.")
    tool = next((i for i in (3, 4, 5) if monitor.get_tool(i) is None), None)
    if tool is None:
        raise RuntimeError("No free monitoring slot. Run the recorder separately from profilers.")
    returned, raised = Counter(), Counter()

    def success(code, _offset, _result):
        name = wrapper_name(code)
        if name:
            returned[name] += 1
            if sites is not None:
                sites.record(code, name, "returned", sys._getframe(1))
        else:
            return monitor.DISABLE

    def failure(code, _offset, _exception):
        name = wrapper_name(code)
        if name:
            raised[name] += 1
            if sites is not None:
                sites.record(code, name, "raised", sys._getframe(1))

    monitor.use_tool_id(tool, "AutoCAD method exits")
    try:
        monitor.register_callback(tool, monitor.events.PY_RETURN, success)
        monitor.register_callback(tool, monitor.events.PY_UNWIND, failure)
        monitor.set_events(tool, monitor.events.PY_RETURN | monitor.events.PY_UNWIND)
        yield returned, raised
    finally:
        monitor.set_events(tool, 0)
        monitor.register_callback(tool, monitor.events.PY_RETURN, None)
        monitor.register_callback(tool, monitor.events.PY_UNWIND, None)
        monitor.free_tool_id(tool)


def inventory(source, observations):
    """Match by native spelling without counting alternate capitalizations twice."""
    members = {}
    for site in source["sites"]:
        name = site["member"]
        if site["access"] == "call" and name:
            members.setdefault(name.casefold(), name)
    totals = {key: Counter() for key in members}
    for returned, raised in observations:
        for label, counts in (("returned", returned), ("raised", raised)):
            for name, count in counts.items():
                if name.casefold() in totals:
                    totals[name.casefold()][label] += count
    methods = {members[key]: dict(totals[key]) for key in sorted(members)}
    return {
        "source_sha256": source["source_sha256"],
        "type_library": source.get("type_library"),
        "distinct_source_names": len(methods),
        "names_with_normal_return": sum(bool(v.get("returned")) for v in methods.values()),
        "exception_only": [name for name, counts in methods.items() if counts and not counts.get("returned")],
        "unobserved": [name for name, counts in methods.items() if not counts],
        "methods": methods,
    }


def _combine(source, sites, targets):
    seen = set()
    expected = inventory(source, ())["methods"].keys()
    library = _library_identity(source.get("type_library"))
    observations = []
    for target in targets:
        path = Path(target).resolve()
        info = path.stat()
        # Hard links can have different resolved paths. Independent runs may
        # legitimately produce identical counts, so compare files, not content.
        identity = (info.st_dev, info.st_ino) if info.st_ino else path
        if identity in seen:
            raise ValueError("Duplicate method inventory path. Supply each file only once.")
        seen.add(identity)
        part = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(part, dict)
            or part.get("source_sha256") != source["source_sha256"]
            or part.get("client") not in tuple(CLIENTS)
        ):
            raise ValueError("Only combine individual client results from the same revision.")
        if _library_identity(part.get("type_library")) != library:
            raise ValueError("The type library differs. Use matching recordings and --progid.")
        methods = part.get("methods")
        if not isinstance(methods, dict) or methods.keys() != expected:
            raise ValueError("The method names differ. Re-run the client with this revision.")
        methods = {name: _exit_counts(values) for name, values in methods.items()}
        locations = part.get("call_sites")
        sites.merge(locations.get("counts") if isinstance(locations, dict) else None, methods=methods)
        observations.append(
            tuple({name: v[field] for name, v in methods.items() if v[field]} for field in ("returned", "raised"))
        )
    return observations


def markdown(report, source_root=None):
    """Summarize normal exits and list every static site without a direct normal return."""
    sites = report["call_sites"]
    totals, seen = Counter(), Counter()
    unresolved = []
    for label, events in sites["counts"].items():
        location, member = label.rsplit(" ", 1)
        totals[member.casefold()] += 1
        if events.get("returned"):
            seen[member.casefold()] += 1
        else:
            path, line, column = location.rsplit(":", 2)
            link = f"{path} L{line}.{column}"
            if source_root:
                link = f"[{link}]({source_root}/{path}#L{line})"
            unresolved.append((member, events.get("raised", 0), link))
    lines = [
        "# AutoCAD ActiveX method coverage",
        "",
        f"Observed a normal pywin32 return for **{report['names_with_normal_return']} of "
        f"{report['distinct_source_names']} method names**. A direct call matched **{sites['with_normal_return']} "
        f"of {sites['total']} source locations** with a normal return.",
        "",
        "A void return or an error code can both count as normal. Check the drawing evidence for the actual outcome. "
        "The same method name can belong to different interfaces. Counts include negative tests and recovery paths.",
        "",
        "下表统计方法调用与源码位置。正常返回仍可能包含错误码。图纸是否改对，需要另外核对原生读数和保存文件。",
        "",
        "## Methods",
        "",
        "Methods without a normal return appear first. Direct coverage counts locations, regardless of frequency.",
        "",
        "| Method | Normal exits | Exceptions | Direct coverage |",
        "| --- | ---: | ---: | ---: |",
    ]
    ordered = sorted(report["methods"].items(), key=lambda pair: (bool(pair[1].get("returned")), pair[0].casefold()))
    for name, events in ordered:
        key = name.casefold()
        lines.append(
            f"| {name} | {events.get('returned', 0)} | {events.get('raised', 0)} | {seen[key]}/{totals[key]} |"
        )
    lines += [
        "",
        "## Source locations without a confirmed normal return",
        "",
        "The recorder requires one unambiguous match by direct caller, line and method. A missing observation "
        "may indicate an indirect call, a shared line, an untested path or a method outside the generated wrappers. "
        "Properties are outside the scope of this report.",
        "",
        "| Method | Exceptions | Source line and column |",
        "| --- | ---: | --- |",
    ]
    lines.extend(f"| {method} | {count} | {link} |" for method, count, link in sorted(unresolved))
    lines += ["", f"Source SHA-256 {report['source_sha256']}", ""]
    if library := report.get("type_library"):
        lines += [
            f"Audit type library `{library['guid']}` version `{library['version']}` "
            f"via `{library['progid']}`. File SHA-256 `{library['sha256']}`.",
            "",
        ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--progid", help="Registered AutoCAD application ProgID. Overrides CAD_MCP_AUTOCAD_PROGID.")
    parser.add_argument("--markdown", type=Path, help="Also write a review table. Supply before the client name.")
    parser.add_argument("output", type=Path, help="New file for a method inventory or combined report.")
    parser.add_argument("client", choices=[*CLIENTS, "combine"])
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    if options.output.exists():
        parser.error("Use a new method inventory path.")
    if options.markdown and (options.markdown.exists() or options.markdown.resolve() == options.output.resolve()):
        parser.error("Use a separate new Markdown path.")
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here.parent))
    from scripts.audit_autocad_com import audit

    try:
        source = audit(here.parent / "src", _registered_library(options.progid))
        _library_identity(source.get("type_library"))
    except (ImportError, OSError, ValueError) as exc:
        parser.error(f"Cannot resolve the audit type library. {exc}")
    sites = CallSites(source, here.parent / "src")
    if options.client == "combine":
        if not options.arguments:
            parser.error("Provide completed method inventories to combine.")
        try:
            observations = _combine(source, sites, options.arguments)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    else:
        script = here / CLIENTS[options.client]
        original = sys.argv
        previous = os.getenv(PROGID_ENV)
        try:
            sys.argv = [str(script), *options.arguments]
            os.environ[PROGID_ENV] = source["type_library"]["progid"]
            with observe(sites) as counts:
                try:
                    runpy.run_path(str(script), run_name="__main__")
                except SystemExit as result:
                    if result.code not in (None, 0):
                        raise
        finally:
            sys.argv = original
            if previous is None:
                os.environ.pop(PROGID_ENV, None)
            else:
                os.environ[PROGID_ENV] = previous
        observations = [counts]
        if not any(counts):
            parser.error("The client recorded no pywin32 wrappers.")
    report = {"client": options.client, **inventory(source, observations), "call_sites": sites.report()}
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(report, indent=2) + "\n")
    if options.markdown:
        parent = options.markdown.resolve().parent
        link = None
        if parent.is_relative_to(here.parent):
            link = Path(os.path.relpath(here.parent / "src", parent)).as_posix()
        parent.mkdir(parents=True, exist_ok=True)
        with options.markdown.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(markdown(report, link))
    print("Names with normal returns", report["names_with_normal_return"], "of", len(report["methods"]))


if __name__ == "__main__":
    main()
