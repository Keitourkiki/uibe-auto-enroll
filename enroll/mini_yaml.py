"""轻量级 YAML 解析与生成（纯标准库实现，替代 PyYAML）。

完整支持本项目 config.yaml 与 timetable.yaml 所需的块级字典、块级列表、
行内列表/字典（[...] / {...}）、注释、字符串引号、布尔值、整数与浮点数。
"""
from __future__ import annotations

from datetime import date
import json
import re
from typing import Any


def _strip_comment(line: str) -> str:
    in_q: str | None = None
    esc = False
    for i, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_q == '"':
            esc = True
            continue
        if ch in ('"', "'"):
            if in_q is None:
                in_q = ch
            elif in_q == ch:
                in_q = None
        elif ch == "#" and in_q is None and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _split_flow(inner: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    in_q: str | None = None
    esc = False
    for ch in inner:
        if esc:
            cur.append(ch)
            esc = False
            continue
        if ch == "\\" and in_q == '"':
            cur.append(ch)
            esc = True
            continue
        if ch in ('"', "'"):
            if in_q is None:
                in_q = ch
            elif in_q == ch:
                in_q = None
            cur.append(ch)
        elif in_q is None and ch in "[{":
            depth += 1
            cur.append(ch)
        elif in_q is None and ch in "]}":
            depth -= 1
            cur.append(ch)
        elif in_q is None and depth == 0 and ch == ",":
            items.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _split_kv(text: str) -> tuple[str, str] | None:
    in_q: str | None = None
    esc = False
    for i, ch in enumerate(text):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_q == '"':
            esc = True
            continue
        if ch in ('"', "'"):
            if in_q is None:
                in_q = ch
            elif in_q == ch:
                in_q = None
        elif ch == ":" and in_q is None and (i + 1 == len(text) or text[i + 1].isspace()):
            return text[:i].strip(), text[i + 1:].strip()
    return None


def _parse_scalar(s: str) -> Any:
    s = s.strip()
    if not s or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except Exception:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_parse_scalar(x) for x in _split_flow(inner)] if inner else []
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out = {}
        for part in _split_flow(inner):
            kv = _split_kv(part)
            if kv:
                out[_parse_key(kv[0])] = _parse_scalar(kv[1])
        return out
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            return date.fromisoformat(s)
        except ValueError:
            pass
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", s):
        return float(s)
    return s


def _parse_key(k: str) -> Any:
    val = _parse_scalar(k)
    return val if isinstance(val, (int, str)) else str(k)


def safe_load(text: str) -> Any:
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        cleaned = _strip_comment(raw)
        stripped = cleaned.lstrip(" ")
        if stripped:
            lines.append((len(cleaned) - len(stripped), stripped))
    if not lines:
        return None

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(lines) or lines[idx][0] < min_indent:
            return None, idx
        base_indent = lines[idx][0]
        is_list = lines[idx][1] == "-" or lines[idx][1].startswith("- ")
        if is_list:
            arr: list[Any] = []
            while idx < len(lines):
                ind, content = lines[idx]
                if ind < base_indent:
                    break
                if ind != base_indent or not (content == "-" or content.startswith("- ")):
                    break
                rest = content[1:].strip()
                idx += 1
                if not rest:
                    val, idx = parse_block(idx, base_indent + 1)
                    arr.append(val)
                else:
                    kv = _split_kv(rest)
                    if kv is not None:
                        item: dict[Any, Any] = {}
                        k, v_str = _parse_key(kv[0]), kv[1]
                        if v_str:
                            item[k] = _parse_scalar(v_str)
                        elif idx < len(lines) and lines[idx][0] >= base_indent + 2 and (
                            lines[idx][1] == "-" or lines[idx][1].startswith("- ")
                        ):
                            val, idx = parse_block(idx, base_indent + 2)
                            item[k] = val
                        else:
                            val, idx = parse_block(idx, base_indent + 3)
                            item[k] = val if val is not None else None
                        if idx < len(lines) and lines[idx][0] > base_indent:
                            sub, idx = parse_block(idx, base_indent + 1)
                            if isinstance(sub, dict):
                                item.update(sub)
                        arr.append(item)
                    else:
                        arr.append(_parse_scalar(rest))
            return arr, idx
        else:
            mapping: dict[Any, Any] = {}
            while idx < len(lines):
                ind, content = lines[idx]
                if ind < base_indent:
                    break
                if ind != base_indent or content == "-" or content.startswith("- "):
                    break
                kv = _split_kv(content)
                idx += 1
                if kv is None:
                    continue
                k, v_str = _parse_key(kv[0]), kv[1]
                if v_str:
                    mapping[k] = _parse_scalar(v_str)
                elif idx < len(lines) and lines[idx][0] >= base_indent and (
                    lines[idx][1] == "-" or lines[idx][1].startswith("- ")
                ):
                    val, idx = parse_block(idx, base_indent)
                    mapping[k] = val
                else:
                    val, idx = parse_block(idx, base_indent + 1)
                    mapping[k] = val
            return mapping, idx

    result, _ = parse_block(0, 0)
    return result


def _dump_scalar(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if (not s or s in ("null", "true", "false", "~")
            or s[0] in "-?:,[]{}#&*!|>'\"%@` " or s[-1] == " " or ": " in s or " #" in s):
        return json.dumps(s, ensure_ascii=False)
    return s


def safe_dump(data: Any, allow_unicode: bool = True, sort_keys: bool = False) -> str:
    out: list[str] = []

    def emit(obj: Any, indent: int) -> None:
        prefix = " " * indent
        if isinstance(obj, dict):
            items = sorted(obj.items()) if sort_keys else obj.items()
            for k, v in items:
                ks = _dump_scalar(k)
                if isinstance(v, dict) and v:
                    out.append(f"{prefix}{ks}:")
                    emit(v, indent + 2)
                elif isinstance(v, list) and v:
                    out.append(f"{prefix}{ks}:")
                    emit(v, indent)
                elif isinstance(v, list):
                    out.append(f"{prefix}{ks}: []")
                elif isinstance(v, dict):
                    out.append(f"{prefix}{ks}: {{}}")
                else:
                    out.append(f"{prefix}{ks}: {_dump_scalar(v)}")
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict) and item:
                    first = True
                    for k, v in item.items():
                        ks = _dump_scalar(k)
                        p = f"{prefix}- " if first else f"{prefix}  "
                        first = False
                        if isinstance(v, (dict, list)) and v:
                            out.append(f"{p}{ks}:")
                            emit(v, indent + 2)
                        elif isinstance(v, list):
                            out.append(f"{p}{ks}: []")
                        elif isinstance(v, dict):
                            out.append(f"{p}{ks}: {{}}")
                        else:
                            out.append(f"{p}{ks}: {_dump_scalar(v)}")
                else:
                    out.append(f"{prefix}- {_dump_scalar(item)}")

    emit(data, 0)
    return "\n".join(out) + "\n"
