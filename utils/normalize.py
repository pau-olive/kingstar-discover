from __future__ import annotations

import json
import re
from typing import Any


_PRICE_RE = re.compile(r"\d[\d\s.,]*")
_EMOJI_RE = re.compile(r"[\U00010000-\U0010ffff]")


def load_normalize_rules(raw: str | dict | None) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw

    text = str(raw).strip()
    if not text:
        return {}

    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("El JSON de normalización debe ser un objeto")
    return parsed


def _regex_flags(spec: dict[str, Any]) -> int:
    flags = 0
    raw_flags = spec.get("flags")
    if raw_flags is None:
        return flags

    items = raw_flags if isinstance(raw_flags, list) else [raw_flags]
    for item in items:
        value = str(item).strip().lower()
        if value in {"i", "ignorecase"}:
            flags |= re.IGNORECASE
        elif value in {"m", "multiline"}:
            flags |= re.MULTILINE
        elif value in {"s", "dotall"}:
            flags |= re.DOTALL
    return flags


def _take_first_price(value: Any) -> str:
    match = _PRICE_RE.search(str(value or ""))
    if not match:
        return ""

    raw = re.sub(r"\s+", "", match.group(0).replace("\xa0", " ")).strip()
    last_dot = raw.rfind(".")
    last_comma = raw.rfind(",")
    decimal_pos = max(last_dot, last_comma)

    if decimal_pos == -1:
        return re.sub(r"[^\d]", "", raw)

    int_part = re.sub(r"[^\d]", "", raw[:decimal_pos])
    dec_part = re.sub(r"[^\d]", "", raw[decimal_pos + 1:])
    if not int_part and not dec_part:
        return ""
    if not dec_part:
        return int_part
    return f"{int_part}.{dec_part}"


def _apply_operation(value: Any, op_spec: Any) -> Any:
    if isinstance(op_spec, str):
        op = op_spec.strip().lower()
        spec: dict[str, Any] = {"op": op}
    elif isinstance(op_spec, dict):
        spec = op_spec
        op = str(spec.get("op") or "").strip().lower()
    else:
        return value

    text = "" if value is None else str(value)

    if op == "strip":
        return text.strip()
    if op == "collapse_spaces":
        return re.sub(r"\s+", " ", text).strip()
    if op == "strip_emojis":
        return _EMOJI_RE.sub("", text)
    if op == "take_first_price":
        return _take_first_price(text)
    if op == "regex_replace":
        pattern = str(spec.get("pattern") or "")
        repl = str(spec.get("repl") or spec.get("replacement") or "")
        return re.sub(pattern, repl, text, flags=_regex_flags(spec))
    if op == "regex_extract":
        pattern = str(spec.get("pattern") or "")
        match = re.search(pattern, text, flags=_regex_flags(spec))
        if not match:
            return ""
        group = int(spec.get("group", 0) or 0)
        return match.group(group)
    if op == "remove_chars":
        chars = str(spec.get("chars") or "")
        return text.translate({ord(ch): None for ch in chars})
    if op == "truncate":
        length = max(0, int(spec.get("length", 0) or 0))
        return text[:length] if length else text

    return value


def apply_normalize_rules(sample: dict, rules_raw: str | dict | None) -> dict:
    rules = load_normalize_rules(rules_raw)
    if not rules:
        return dict(sample or {})

    normalized = dict(sample or {})
    for field, operations in rules.items():
        if field not in normalized:
            continue
        current = normalized.get(field)
        ops = operations if isinstance(operations, list) else [operations]
        for op_spec in ops:
            current = _apply_operation(current, op_spec)
        normalized[field] = current
    return normalized


def apply_normalize_rules_batch(samples: list[dict], rules_raw: str | dict | None) -> list[dict]:
    return [apply_normalize_rules(sample, rules_raw) for sample in samples or []]