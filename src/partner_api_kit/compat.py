"""A small OpenAPI 3 differ that sorts changes into breaking and safe.

It answers one question for CI: can a partner who wrote their client against the old spec
keep working against the new one? The rules, and which direction makes them breaking:

Responses (the partner reads them, so the new spec must promise no more than the old):
  * a field removed, or no longer required              -> breaking
  * a field's type widened (string -> string|null, int -> number) or changed -> breaking
  * a format changed (date-time -> date)                 -> breaking
  * a new enum value                                     -> warning (strict clients choke)
  * a new field                                          -> safe

Requests (the partner writes them, so the new spec must accept everything the old did):
  * a new required field, header or query parameter      -> breaking
  * an optional field or parameter made required         -> breaking
  * a type narrowed or changed, an enum value removed    -> breaking
  * a field removed when extra fields are rejected       -> breaking
  * a new optional field or parameter, a new enum value  -> safe

Endpoints: removing an operation or a success status is breaking; adding one is safe.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


@dataclass(frozen=True)
class Change:
    severity: str  # "breaking", "warning" or "safe"
    code: str
    where: str
    detail: str = ""

    def __str__(self) -> str:
        detail = f" ({self.detail})" if self.detail else ""
        return f"[{self.severity}] {self.code}: {self.where}{detail}"


@dataclass
class Shape:
    types: set[str] = field(default_factory=set)
    format: str | None = None
    enum: set | None = None
    properties: dict[str, Shape] = field(default_factory=dict)
    required: set[str] = field(default_factory=set)
    items: Shape | None = None
    closed: bool = False  # additionalProperties: false


def _resolve(spec: dict, ref: str) -> dict:
    node = spec
    for part in ref.removeprefix("#/").split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def shape_of(schema: dict | None, spec: dict, seen: frozenset = frozenset()) -> Shape:
    """Flatten $ref, anyOf, oneOf and allOf into one comparable Shape."""
    if not schema:
        return Shape(types={"any"})
    if "$ref" in schema:
        ref = schema["$ref"]
        if ref in seen:
            return Shape(types={f"ref:{ref}"})
        return shape_of(_resolve(spec, ref), spec, seen | {ref})
    variants = schema.get("anyOf") or schema.get("oneOf")
    if variants:
        merged = Shape()
        for variant in variants:
            _merge(merged, shape_of(variant, spec, seen))
        return merged
    if "allOf" in schema:
        merged = Shape()
        for part in schema["allOf"]:
            _merge(merged, shape_of(part, spec, seen))
        return merged

    result = Shape()
    kind = schema.get("type")
    if isinstance(kind, list):
        result.types = set(kind)
    elif kind:
        result.types = {kind}
    elif "properties" in schema:
        result.types = {"object"}
    elif "const" in schema or "enum" in schema:
        result.types = {"string"}
    else:
        result.types = {"any"}
    if schema.get("nullable"):
        result.types.add("null")
    result.format = schema.get("format")
    if "enum" in schema:
        result.enum = set(schema["enum"])
    elif "const" in schema:
        result.enum = {schema["const"]}
    for name, sub in schema.get("properties", {}).items():
        result.properties[name] = shape_of(sub, spec, seen)
    result.required = set(schema.get("required", []))
    if "items" in schema:
        result.items = shape_of(schema["items"], spec, seen)
    result.closed = schema.get("additionalProperties") is False
    return result


def _merge(into: Shape, other: Shape) -> None:
    into.types |= other.types
    if other.types - {"null"} and other.format:
        into.format = other.format
    if other.enum is not None:
        into.enum = (into.enum or set()) | other.enum
    into.properties.update(other.properties)
    into.required |= other.required
    if other.items is not None:
        into.items = other.items
    into.closed = into.closed or other.closed


def _expand(types: set[str]) -> set[str]:
    return types | {"integer"} if "number" in types else set(types)


def compare_shapes(old: Shape, new: Shape, where: str, direction: str) -> list[Change]:
    changes: list[Change] = []
    if "any" not in old.types and "any" not in new.types:
        if direction == "response":
            extra = new.types - _expand(old.types)
            if extra == {"null"}:
                changes.append(Change("breaking", "response_became_nullable", where))
            elif extra:
                changes.append(Change("breaking", "response_type_changed", where, _types(old, new)))
        else:
            lost = old.types - _expand(new.types)
            if lost == {"null"}:
                changes.append(Change("breaking", "request_null_no_longer_accepted", where))
            elif lost:
                changes.append(Change("breaking", "request_type_changed", where, _types(old, new)))
    if old.format and new.format and old.format != new.format:
        detail = f"{old.format} -> {new.format}"
        changes.append(Change("breaking", f"{direction}_format_changed", where, detail))

    if direction == "response":
        if new.enum is not None and old.enum is not None:
            for value in sorted(map(str, new.enum - old.enum)):
                changes.append(Change("warning", "response_enum_value_added", where, value))
    else:
        if old.enum is not None and new.enum is not None:
            for value in sorted(map(str, old.enum - new.enum)):
                changes.append(Change("breaking", "request_enum_value_removed", where, value))
        elif old.enum is None and new.enum is not None:
            changes.append(Change("breaking", "request_enum_introduced", where))

    for name in sorted(old.properties.keys() | new.properties.keys()):
        path = f"{where}.{name}" if where else name
        in_old, in_new = name in old.properties, name in new.properties
        if direction == "response":
            if in_old and not in_new:
                changes.append(Change("breaking", "response_property_removed", path))
            elif in_new and not in_old:
                changes.append(Change("safe", "response_property_added", path))
            else:
                if name in old.required and name not in new.required:
                    changes.append(Change("breaking", "response_property_became_optional", path))
                changes += compare_shapes(
                    old.properties[name], new.properties[name], path, direction
                )
        else:
            if in_new and not in_old:
                if name in new.required:
                    changes.append(Change("breaking", "request_property_added_required", path))
                else:
                    changes.append(Change("safe", "request_property_added", path))
            elif in_old and not in_new:
                severity = "breaking" if new.closed else "warning"
                changes.append(Change(severity, "request_property_removed", path))
            else:
                if name in new.required and name not in old.required:
                    changes.append(Change("breaking", "request_property_became_required", path))
                changes += compare_shapes(
                    old.properties[name], new.properties[name], path, direction
                )

    if old.items is not None and new.items is not None:
        changes += compare_shapes(old.items, new.items, f"{where}[]", direction)
    return changes


def _types(old: Shape, new: Shape) -> str:
    return f"{'|'.join(sorted(old.types))} -> {'|'.join(sorted(new.types))}"


def _json_schema(container: dict | None) -> dict | None:
    if not container:
        return None
    content = container.get("content", {})
    media = content.get("application/json") or next(iter(content.values()), None)
    return media.get("schema") if media else None


def _params(spec: dict, path_item: dict, operation: dict) -> dict:
    params = {}
    for param in path_item.get("parameters", []) + operation.get("parameters", []):
        if "$ref" in param:
            param = _resolve(spec, param["$ref"])
        name = param["name"].lower() if param["in"] == "header" else param["name"]
        params[(param["in"], name)] = param
    return params


def diff(old: dict, new: dict) -> list[Change]:
    """All differences between two OpenAPI documents that matter to a client."""
    changes: list[Change] = []
    old_paths, new_paths = old.get("paths", {}), new.get("paths", {})
    for path in sorted(old_paths.keys() | new_paths.keys()):
        old_item, new_item = old_paths.get(path, {}), new_paths.get(path, {})
        for method in METHODS:
            op_old, op_new = old_item.get(method), new_item.get(method)
            label = f"{method.upper()} {path}"
            if op_old and not op_new:
                changes.append(Change("breaking", "operation_removed", label))
            elif op_new and not op_old:
                changes.append(Change("safe", "operation_added", label))
            elif op_old and op_new:
                changes += _diff_operation(old, new, old_item, new_item, op_old, op_new, label)
    return changes


def _diff_operation(old, new, old_item, new_item, op_old, op_new, label) -> list[Change]:
    changes: list[Change] = []
    params_old = _params(old, old_item, op_old)
    params_new = _params(new, new_item, op_new)
    for key in sorted(params_old.keys() | params_new.keys()):
        where = f"{label} {key[0]} parameter {key[1]}"
        p_old, p_new = params_old.get(key), params_new.get(key)
        if p_new and not p_old:
            if p_new.get("required"):
                changes.append(Change("breaking", "request_parameter_added_required", where))
            else:
                changes.append(Change("safe", "request_parameter_added", where))
        elif p_old and not p_new:
            changes.append(Change("warning", "request_parameter_removed", where))
        else:
            if p_new.get("required") and not p_old.get("required"):
                changes.append(Change("breaking", "request_parameter_became_required", where))
            changes += compare_shapes(
                shape_of(p_old.get("schema"), old),
                shape_of(p_new.get("schema"), new),
                where,
                "request",
            )

    body_old, body_new = op_old.get("requestBody"), op_new.get("requestBody")
    where = f"{label} request body"
    if body_new and not body_old:
        if body_new.get("required"):
            changes.append(Change("breaking", "request_body_added_required", where))
    elif body_old and body_new:
        if body_new.get("required") and not body_old.get("required"):
            changes.append(Change("breaking", "request_body_became_required", where))
        changes += _prefixed(
            compare_shapes(
                shape_of(_json_schema(body_old), old),
                shape_of(_json_schema(body_new), new),
                "",
                "request",
            ),
            where,
        )

    resp_old, resp_new = op_old.get("responses", {}), op_new.get("responses", {})
    for status in sorted(resp_old.keys() | resp_new.keys()):
        where = f"{label} response {status}"
        if status in resp_old and status not in resp_new:
            severity = "breaking" if str(status).startswith("2") else "warning"
            changes.append(Change(severity, "response_status_removed", where))
        elif status in resp_new and status not in resp_old:
            changes.append(Change("safe", "response_status_added", where))
        else:
            changes += _prefixed(
                compare_shapes(
                    shape_of(_json_schema(resp_old[status]), old),
                    shape_of(_json_schema(resp_new[status]), new),
                    "",
                    "response",
                ),
                where,
            )
    return changes


def _prefixed(changes: list[Change], prefix: str) -> list[Change]:
    return [
        Change(c.severity, c.code, f"{prefix}: {c.where}" if c.where else prefix, c.detail)
        for c in changes
    ]


def breaking(changes: list[Change]) -> list[Change]:
    return [c for c in changes if c.severity == "breaking"]


def report(changes: list[Change]) -> str:
    if not changes:
        return "No changes."
    order = {"breaking": 0, "warning": 1, "safe": 2}
    lines = [str(c) for c in sorted(changes, key=lambda c: (order[c.severity], c.where, c.code))]
    counts = {s: sum(c.severity == s for c in changes) for s in order}
    lines.append(
        f"{counts['breaking']} breaking, {counts['warning']} warnings, {counts['safe']} safe"
    )
    return "\n".join(lines)


def diff_files(old_path: str | Path, new_path: str | Path) -> list[Change]:
    old = json.loads(Path(old_path).read_text())
    new = json.loads(Path(new_path).read_text())
    return diff(old, new)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m partner_api_kit.compat OLD.json NEW.json", file=sys.stderr)
        return 2
    changes = diff_files(*args)
    print(report(changes))
    return 1 if breaking(changes) else 0


if __name__ == "__main__":
    sys.exit(main())
