"""统一动态时间层：固定课表 + 临时 block/free + 外部 .ics，判断讲座时间冲突。

每次 conflict() 前惰性热加载：临时规则按文件 mtime 重载并清理过期项，
.ics 按固定间隔重拉（失败回退本地缓存）。冲突判断给活动起止各加 timetable.buffer
（赶场缓冲），与固定课表、block、.ics 三源逐一比对。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from pathlib import Path

from . import clock
from .overrides import TempOverrides
from .timetable import ClassSlot, Timetable

log = logging.getLogger(__name__)

ICS_REFRESH = timedelta(minutes=30)   # shortcut: 外部日历刷新间隔，暂不暴露成配置


@dataclass(slots=True)
class Conflict:
    source: str    # class / block / ics
    name: str      # 冲突对象描述（课程名 / 原因 / 日历摘要）


def _days(d0, d1):
    d = d0
    while d <= d1:
        yield d
        d += timedelta(days=1)


class ScheduleChecker:
    def __init__(self, timetable: Timetable, overrides_path: Path,
                 ics_urls: list[str] | None = None, ics_cache_dir: Path | None = None,
                 ics_timeout: float = 5):
        self.timetable = timetable
        self.overrides = TempOverrides(overrides_path)
        self.ics_urls = list(ics_urls or [])
        self.ics_cache_dir = Path(ics_cache_dir) if ics_cache_dir else overrides_path.parent / "cache" / "ics"
        self.ics_timeout = ics_timeout
        self._overrides_mtime: float | None = None
        self._ics_at: datetime | None = None
        self._ics_events: list[tuple[datetime, datetime, str]] = []

    def refresh(self):
        now = clock.now()
        m = self.overrides.path.stat().st_mtime if self.overrides.path.exists() else 0.0
        if m != self._overrides_mtime:
            self._overrides_mtime = m
            self.overrides.reload()
            self.overrides.cleanup_expired(now)
        if self.ics_urls and (self._ics_at is None or now - self._ics_at > ICS_REFRESH):
            self._reload_ics(now)

    def _reload_ics(self, now: datetime):
        from . import ics
        self.ics_cache_dir.mkdir(parents=True, exist_ok=True)
        events: list[tuple[datetime, datetime, str]] = []
        for url in self.ics_urls:
            key = url.encode("utf-8").hex()[:24]
            cache = self.ics_cache_dir / f"{key}.ics"
            try:
                events += ics.fetch(url, cache, timeout=self.ics_timeout)
            except Exception as e:
                log.warning("拉取 .ics 失败（%s）：%s，改用本地缓存", url, e)
                events += ics.load_cache(cache)
        self._ics_events = [e for e in events if e[1] > now]
        self._ics_at = now

    def _freed(self, slot: ClassSlot, d) -> bool:
        s = datetime.combine(d, slot.start)
        e = datetime.combine(d, slot.end)
        return any(fs <= s and e <= fe for fs, fe, _ in self.overrides.ranges("free"))

    def conflict(self, start: datetime, end: datetime) -> Conflict | None:
        self.refresh()
        buf = self.timetable.buffer
        # 1) 固定课表（被 free 释放的课忽略）
        for d in _days(start.date(), end.date()):
            wk = self.timetable.week_of(d)
            for s in self.timetable.slots:
                if s.weekday != d.isoweekday():
                    continue
                if s.weeks and wk is not None and wk not in s.weeks:
                    continue
                cs = datetime.combine(d, s.start) - buf
                ce = datetime.combine(d, s.end) + buf
                if start < ce and cs < end and not self._freed(s, d):
                    return Conflict("class", s.name)
        # 2) 临时占用（活动加缓冲，占绝对时间）
        s, e = start - buf, end + buf
        for bs, be, reason in self.overrides.ranges("block"):
            if s < be and bs < e:
                return Conflict("block", reason or "临时占用")
        # 3) 外部日历
        for is_, ie, summary in self._ics_events:
            if s < ie and is_ < e:
                return Conflict("ics", summary or "外部日历")
        return None
