"""도구 실행 전 자료의 크기·형식·유한 수를 검사한다. 오류에 인자 원문은 넣지 않는다."""
from __future__ import annotations

import math


def bounded(value, depth=0):
    if depth > 12:
        return False
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return abs(value) <= 1_000_000_000_000 and math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= 8000
    if isinstance(value, (list, tuple)):
        return len(value) <= 200 and all(bounded(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return len(value) <= 100 and all(isinstance(k, str) and len(k) <= 100 and bounded(v, depth + 1) for k, v in value.items())
    return False


def matches(value, schema):
    kind = schema.get("type")
    if kind == "integer" and type(value) is not int:
        return False
    if kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        return False
    if kind == "string" and not isinstance(value, str):
        return False
    if kind == "boolean" and not isinstance(value, bool):
        return False
    if kind == "array" and (not isinstance(value, list) or not all(matches(v, schema.get("items", {})) for v in value)):
        return False
    if kind == "object":
        if not isinstance(value, dict) or set(schema.get("required", [])) - value.keys():
            return False
        props = schema.get("properties")
        if isinstance(props, dict) and (set(value) - props.keys() or any(not matches(v, props[k]) for k, v in value.items())):
            return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if type(value) in (int, float):
        return value >= schema.get("minimum", -math.inf) and value <= schema.get("maximum", math.inf)
    return True


def valid(value, schema):
    return isinstance(value, dict) and bounded(value) and matches(value, schema)
