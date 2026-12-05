"""temp_overrides.yaml 读写（唯一入口）。block/free 两类临时时间规则。

web_ui、mail_listener 与后台进程（清理过期规则）都会写入，因此每次"读-改-写"都包在
jsonfile.locked（线程锁 + 跨进程文件锁）里，写入走原子替换（先 .tmp 再 os.replace）。
文件里时间一律为北京时间 "YYYY-MM-DD HH:MM-HH:MM"（跨午夜的占用请拆成两段）；
用户输入（网页/邮件）可省略年份，见 parse_input。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path

from . import clock, mini_yaml as yaml
from .jsonfile import locked as _locked, save_yaml

_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})-(\d{1,2}:\d{2})$")
_INPUT_RE = re.compile(r"^(?:(\d{4})-)?(\d{1,2})-(\d{1,2})\s+(\d{1,2}:\d{2})-(\d{1,2}:\d{2})$")
PAST_WINDOW = timedelta(days=180)


def parse_range(s: str) -> tuple[datetime, datetime]:
    """'YYYY-MM-DD HH:MM-HH:MM' -> (start, end)。非法或 end<=start 抛 ValueError。"""
    m = _TIME_RE.match(str(s).strip())
    if not m:
        raise ValueError(f"时间格式应为 YYYY-MM-DD HH:MM-HH:MM，收到：{s}")
    d, t1, t2 = m.groups()
    start = datetime.strptime(f"{d} {t1}", "%Y-%m-%d %H:%M")
    end = datetime.strptime(f"{d} {t2}", "%Y-%m-%d %H:%M")
    if end <= start:
        raise ValueError(f"结束时间须晚于开始时间：{s}")
    return start, end


def parse_input(s: str, today: date | None = None) -> tuple[datetime, datetime]:
    """用户输入 '[YYYY-]MM-DD HH:MM-HH:MM'。省略年份时取今年，早于今天超过 180 天的算明年（12 月写 01-05）；
    过去 180 天内的日期（含写了年份的过去日期）视为手误，抛 ValueError 提示日期已过。"""
    m = _INPUT_RE.match(str(s).strip())
    if not m:
        raise ValueError(f"时间格式应为 MM-DD HH:MM-HH:MM（可加年份），收到：{s}")
    y, mo, d, t1, t2 = m.groups()
    today = today or clock.now().date()
    try:
        day = date(int(y or today.year), int(mo), int(d))
        if not y and day < today - PAST_WINDOW:
            day = day.replace(year=today.year + 1)
    except ValueError:
        raise ValueError(f"日期不存在：{y + '-' if y else ''}{mo}-{d}") from None
    if day < today:
        raise ValueError(f"日期 {day} 已过，请检查是否打错")
    return parse_range(f"{day} {t1}-{t2}")


def format_range(start: datetime, end: datetime) -> str:
    return f"{start:%Y-%m-%d %H:%M}-{end:%H:%M}"


class TempOverrides:
    """temp_overrides.yaml 的读写。block/free 每项为 {"time": "...", "reason": ""}。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = self._read()

    def _read(self) -> dict:
        if not self.path.exists():
            return {"block": [], "free": []}
        d = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        return {
            "block": [dict(x) for x in (d.get("block") or [])],
            "free": [dict(x) for x in (d.get("free") or [])],
        }

    def reload(self):
        self.data = self._read()   # 写入是原子替换，读不需要加锁
        return self

    def save(self):
        with _locked(self.path):
            save_yaml(self.path, self.data)

    def add(self, kind: str, time_str: str, reason: str = "") -> dict:
        """新增一条 block/free（年份可省略，自动规范化）；同类型同时段已存在则不重复写入。"""
        if kind not in ("block", "free"):
            raise ValueError(f"未知规则类型：{kind}")
        start, end = parse_input(time_str)
        item = {"time": format_range(start, end), "reason": reason}
        with _locked(self.path):
            data = self._read()          # 锁内重读，避免覆盖其他进程刚写入的规则
            if old := next((it for it in data[kind] if it.get("time") == item["time"]), None):
                self.data = data
                return old
            data[kind].append(item)
            save_yaml(self.path, data)
            self.data = data
        return item

    def remove(self, kind: str, time_str: str):
        """按时间删除（不按序号：页面打开期间后台可能已清理过期项，序号会错位）。"""
        with _locked(self.path):
            data = self._read()
            idx = next((i for i, it in enumerate(data.get(kind, [])) if it.get("time") == time_str), None)
            if idx is None:
                raise ValueError(f"没有这条规则（可能已过期被清理）：{kind} {time_str}")
            data[kind].pop(idx)
            save_yaml(self.path, data)
            self.data = data

    def cleanup_expired(self, now: datetime | None = None) -> bool:
        """删除已结束的规则；有删除返回 True。"""
        now = now or clock.now()
        changed = False
        with _locked(self.path):
            data = self._read()
            for kind in ("block", "free"):
                keep = []
                for it in data[kind]:
                    try:
                        _, end = parse_range(it["time"])
                        if end >= now:
                            keep.append(it)
                    except ValueError:
                        keep.append(it)  # 非法项保留，不误删
                if len(keep) != len(data[kind]):
                    changed = True
                data[kind] = keep
            if changed:
                save_yaml(self.path, data)
            self.data = data
        return changed

    def ranges(self, kind: str) -> list[tuple[datetime, datetime, str]]:
        """返回 [(start, end, reason)]，仅解析合法的项。"""
        out = []
        for it in self.data.get(kind, []):
            try:
                s, e = parse_range(it["time"])
            except ValueError:
                continue
            out.append((s, e, it.get("reason", "")))
        return out
