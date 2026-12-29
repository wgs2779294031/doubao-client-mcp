"""Validate the small JSON Schema subset used by the stdio and CLI tools."""
import math


def validate(value, rule, path="arguments"):
    kind = rule.get("type")
    matches = {
        "string": type(value) is str,
        "integer": type(value) is int,
        "number": type(value) is int or type(value) is float and math.isfinite(value),
        "boolean": type(value) is bool,
        "array": type(value) is list,
        "object": type(value) is dict,
    }
    if kind and not matches.get(kind):
        raise ValueError(f"{path} 需要 {kind}")
    if "enum" in rule and value not in rule["enum"]:
        raise ValueError(f"{path} 不在允许的选项中")
    if kind == "object":
        props = rule.get("properties", {})
        for name in rule.get("required", []):
            if name not in value:
                raise ValueError(f"缺少 {path}.{name}")
        for name, item in value.items():
            if name not in props:
                raise ValueError(f"{path} 含未声明的字段，请检查工具参数")
            validate(item, props[name], f"{path}.{name}")
    elif kind == "array":
        if not rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", len(value)):
            raise ValueError(f"{path} 项数不符合要求")
        for n, item in enumerate(value):
            validate(item, rule.get("items", {}), f"{path}[{n}]")
        if rule.get("uniqueItems") and len(value) != len(set(value)):
            raise ValueError(f"{path} 含重复项")
    elif kind == "string" and len(value.strip()) < rule.get("minLength", 0):
        raise ValueError(f"{path} 不能为空")
    elif kind in ("integer", "number") and not rule.get("minimum", value) <= value <= rule.get("maximum", value):
        raise ValueError(f"{path} 超出范围")
