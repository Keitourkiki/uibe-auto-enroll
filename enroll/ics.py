"""极简 .ics 日历拉取与 VEVENT/VTODO 解析（零依赖）。

shortcut: 只解析一次性 VEVENT（DTSTART/DTEND），忽略 RRULE 重复事件；时区只认 UTC（Z 后缀）
与无时区（直接按北京时间）。够用后再升级为完整 RRULE/TZID 支持。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import urllib.request

log = logging.getLogger(__name__)

_BEIJING = timezone(timedelta(hours=8))


def _parse_dt(s: str) -> datetime:
    s = s.strip()
    if s.endswith("Z"):
        dt = datetime.strptime(s[:-1], "%Y%m%dT%H%M%S")
        return dt.replace(tzinfo=timezone.utc).astimezone(_BEIJING).replace(tzinfo=None)
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(s)


def parse_ics(text: str) -> list[tuple[datetime, datetime, str]]:
    """解析 VEVENT 与 VTODO（待办：DTSTART~DUE），返回 [(start, end, summary)]（北京时间）。
    跳过全天事件、没有 DTSTART 的待办与重复事件。"""
    events: list[tuple[datetime, datetime, str]] = []
    for _, block in re.findall(r"BEGIN:(VEVENT|VTODO)(.*?)END:\1", text, re.S | re.I):
        props: dict[str, str] = {}
        for line in block.splitlines():
            line = line.strip()
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k = k.split(";")[0].upper()
            if k in ("DTSTART", "DTEND", "DUE", "SUMMARY"):
                props[k] = v
        if "DTSTART" not in props:
            continue
        try:
            start = _parse_dt(props["DTSTART"])
            stop = props.get("DTEND") or props.get("DUE")
            end = _parse_dt(stop) if stop else start + timedelta(hours=1)
        except ValueError:
            continue  # 全天事件（VALUE=DATE）等，跳过
        if end <= start:
            continue
        events.append((start, end, props.get("SUMMARY", "")))
    return events


def fetch(url: str, cache_file: Path, timeout: float = 5) -> list[tuple[datetime, datetime, str]]:
    """拉取 .ics 并缓存到本地，解析返回事件。失败抛异常，由调用方决定是否回退缓存。"""
    req = urllib.request.Request(url, headers={"User-Agent": "uibe-auto-enroll/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(text, encoding="utf-8")
    return parse_ics(text)


def load_cache(cache_file: Path) -> list[tuple[datetime, datetime, str]]:
    if not cache_file.exists():
        return []
    return parse_ics(cache_file.read_text(encoding="utf-8"))
