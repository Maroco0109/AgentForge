"""Validation for the small JSON Schema subset that harness tools may use."""

from typing import Any

SCALARS: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
}
ALLOWED_KEYS = {
    "type",
    "description",
    "properties",
    "required",
    "items",
    "enum",
    "additionalProperties",
    "default",
}


def check_schema(schema: Any, path: str = "parameters") -> list[str]:
    """Return problems that make a tool input schema unusable."""
    if not isinstance(schema, dict):
        return [f"{path}: must be an object"]
    errors = [f"{path}: unsupported keyword '{k}'" for k in schema if k not in ALLOWED_KEYS]
    kind = schema.get("type")
    if kind == "object":
        props = schema.get("properties", {})
        if not isinstance(props, dict):
            return errors + [f"{path}.properties: must be an object"]
        required = schema.get("required", [])
        if not isinstance(required, list) or any(r not in props for r in required):
            errors.append(f"{path}.required: must list declared properties")
        for name, sub in props.items():
            errors += check_schema(sub, f"{path}.{name}")
    elif kind == "array":
        errors += check_schema(schema.get("items"), f"{path}[]")
    elif kind not in SCALARS:
        errors.append(f"{path}: unsupported type {kind!r}")
    return errors


def check_value(schema: dict, value: Any, path: str = "arguments") -> list[str]:
    """Return the ways a value breaks its schema. Undeclared properties are errors."""
    kind = schema["type"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: must be one of {schema['enum']}"]
    if kind == "object":
        if not isinstance(value, dict):
            return [f"{path}: must be an object"]
        props = schema.get("properties", {})
        errors = [f"{path}.{r}: required" for r in schema.get("required", []) if r not in value]
        for name, item in value.items():
            if name in props:
                errors += check_value(props[name], item, f"{path}.{name}")
            else:
                errors.append(f"{path}.{name}: not declared")
        return errors
    if kind == "array":
        if not isinstance(value, list):
            return [f"{path}: must be an array"]
        return [
            e for i, v in enumerate(value) for e in check_value(schema["items"], v, f"{path}[{i}]")
        ]
    if isinstance(value, bool) != (kind == "boolean") or not isinstance(value, SCALARS[kind]):
        return [f"{path}: must be {kind}"]
    return []
