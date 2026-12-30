"""A bounded arithmetic DAG. Only an explicit parameter leaf can fill a numeric slot."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
import operator

from .geometry_refs import NAME
from .geometry_signatures import MAX_COORD
from .plan_contract import InvalidPlan, finite_number

_MAX_DEFINITIONS = 128
_MAX_NODES = 400
_MAX_DEPTH = 16
_MAX_OPERATIONS = 160
_MAX_USES = 512
_FUNCTIONS = {"add": operator.add, "subtract": operator.sub, "multiply": operator.mul, "divide": operator.truediv}
_SLOTS = {
    "draw_circle": {"center_x", "center_y", "radius"},
    "draw_line": {f"{end}_{axis}" for end in ("start", "end") for axis in "xyz"},
    "scale_entity": {"scale"},
    "add_linear_dimension": {"x1", "y1", "z1", "x2", "y2", "z2", "text_x", "text_y", "text_z"},
}


def _checked(value, path):
    if not finite_number(value) or abs(value) > MAX_COORD:
        raise InvalidPlan(path, "Expected a finite number of magnitude at most 1e9.")
    return value


def _kind(op, a, b, path):
    # Bare numbers take their meaning from the slot. A native length stays a
    # length until divided by another length. Never feed a raw length to scale.
    if op in ("add", "subtract"):
        if not a or not b or a == b:
            return a or b
    elif op == "multiply":
        if a != "length" or b != "length":
            return "length" if "length" in (a, b) else a or b
    elif b != "length":
        return a
    elif a != "scalar":
        return "scalar"
    raise InvalidPlan(path, "Incompatible lengths and scalars.")


class Parameters:
    def __init__(self, source, reserved, results):
        inputs, derived = source.get("parameters", {}), source.get("derived", {})
        for key, mapping in (("parameters", inputs), ("derived", derived)):
            if not isinstance(mapping, dict):
                raise InvalidPlan(key, "Expected a mapping of names to numeric definitions.")
        if not 1 <= len(inputs) + len(derived) <= _MAX_DEFINITIONS:
            raise InvalidPlan("parameters", f"Use 1 to {_MAX_DEFINITIONS} distinct definitions.")
        for key, mapping in (("parameters", inputs), ("derived", derived)):
            for name in mapping:
                if not isinstance(name, str) or not NAME.fullmatch(name):
                    raise InvalidPlan(key, "Use identifiers up to 64 characters without $.")
                if name in reserved:
                    raise InvalidPlan(f"{key}.{name}", "Name already used by a variable, binding, output or definition.")
                reserved.add(name)
        names = sorted(inputs.keys() | derived.keys())
        self.values, self.kinds = {}, {}
        self.parents = {n: set() for n in names}
        self.reads = {n: set() for n in names}
        self.ancestors = {n: {n} for n in names}
        self.affected = {n: [] for n in names}
        self.nodes = self.operations = self.uses = 0
        self.results = results
        programs = {}
        for name in [*sorted(inputs), *sorted(derived)]:
            if name in inputs:
                path = f"parameters.{name}"
                _checked(inputs[name], path)
                tree = inputs[name]
            else:
                path = f"derived.{name}"
                tree = derived[name]
                if not isinstance(tree, dict):
                    raise InvalidPlan(path, "Use a structured expression or a named input.")
            programs[name] = list(self._parse(name, tree, path, 0))
        try:
            order = TopologicalSorter({k: sorted(v) for k, v in self.parents.items()}).static_order()
            for name in order:
                for parent in self.parents[name]:
                    self.ancestors[name].update(self.ancestors[parent])
                    self.reads[name].update(self.reads[parent])
                self.values[name], self.kinds[name] = self._compute(programs[name])
        except CycleError as exc:
            raise InvalidPlan(f"derived.{exc.args[1][0]}", "Cyclic parameter dependency.") from exc

    def _parse(self, name, node, path, depth):
        self.nodes += 1
        if self.nodes > _MAX_NODES or depth > _MAX_DEPTH:
            raise InvalidPlan(path, "Expression node or nesting limit exceeded.")
        if not isinstance(node, dict):
            yield "number", _checked(node, path), path
        elif node.keys() == {"param"}:
            ref = node["param"]
            if not isinstance(ref, str) or ref not in self.parents:
                raise InvalidPlan(path, "Unknown parameter.")
            self.parents[name].add(ref)
            yield "param", ref, path
        elif node.keys() == {"geometry"}:
            ref = node["geometry"]
            if not isinstance(ref, str) or self.results.get(ref, {}).get("value_kind") != "length":
                raise InvalidPlan(path, "Expected a verified length reference.")
            self.reads[name].add(ref)
            yield "length", _checked(self.results[ref]["value"], path), path
        elif (node.keys() == {"op", "args"} and isinstance(node["op"], str) and node["op"] in _FUNCTIONS
              and isinstance(node["args"], list) and len(node["args"]) == 2):
            self.operations += 1
            if self.operations > _MAX_OPERATIONS:
                raise InvalidPlan(path, "Too many arithmetic operations.")
            for i, arg in enumerate(node["args"]):
                yield from self._parse(name, arg, f"{path}.args[{i}]", depth+1)
            yield "op", node["op"], path
        else:
            raise InvalidPlan(path, "Use param, geometry or a binary add/subtract/multiply/divide expression.")

    def _compute(self, program):
        stack = []
        for kind, value, path in program:
            if kind == "param":
                stack.append((self.values[value], self.kinds[value]))
            elif kind == "op":
                (b, right), (a, left) = stack.pop(), stack.pop()
                if value == "divide" and not b:
                    raise InvalidPlan(path, "Cannot divide by zero.")
                result = _FUNCTIONS[value](a, b)
                stack.append((_checked(result, path), _kind(value, left, right, path)))
            else:
                stack.append((value, "length" if kind == "length" else None))
        return stack.pop()

    def substitute(self, index, step, used):
        step = dict(step)
        names = set()
        for container in ("args", "ref_args"):
            if container not in step:
                continue
            args = dict(step[container])
            for key, item in args.items():
                if not isinstance(item, dict) or "param" not in item:
                    continue
                path = f"steps[{index}].{container}.{key}"
                name, op = item["param"], step.get("op")
                allowed = (key in _SLOTS.get(op, ()) if container == "args"
                           else op == "add_linear_dimension" and key == "offset")
                if not allowed or item.keys() != {"param"} or not isinstance(name, str) or name not in self.values:
                    raise InvalidPlan(path, "Use a declared parameter in a supported numeric slot.")
                self.uses += 1
                if self.uses > _MAX_USES:
                    raise InvalidPlan(path, "Too many parameter uses.")
                value, kind = self.values[name], self.kinds[name]
                if key == "scale":
                    if kind == "length" or not 1e-6 <= value <= 1e6:
                        raise InvalidPlan(path, "Expected a scalar scale from 1e-6 to 1e6.")
                elif kind == "scalar":
                    raise InvalidPlan(path, "Expected a length in drawing units.")
                args[key] = value
                names.update(self.ancestors[name])
                used.update(self.reads[name])
            step[container] = args
        for name in names:
            self.affected[name].append(step.get("step_id") or f"step_{index+1}")
        return step

    def report(self):
        if not self.uses:
            raise InvalidPlan("parameters", "Use a declared parameter in at least one numeric slot.")
        return {"values": self.values, "dependencies": {k: sorted(v) for k, v in self.parents.items()},
                "geometry_reads": {k: sorted(v) for k, v in self.reads.items()}, "affected_steps": self.affected}
