"""课表：判断课程是否与上课时间冲突。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import logging
import re

log = logging.getLogger(__name__)


def parse_weeks(spec: str) -> set[int]:
    """'4-12,15-16' -> {4..12, 15, 16}；空字符串表示每周。"""
    weeks: set[int] = set()
    for part in re.split(r"[,，、\s]+", str(spec).replace("周", "")):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            weeks.update(range(int(a), int(b) + 1))
        else:
            weeks.add(int(part))
    return weeks


def _t(s: str) -> time:
    h, m = s.strip().split(":")
    return time(int(h), int(m))


_NOON = time(12, 10)
_EVE = time(17, 40)


def _zone(t: time) -> int:
    return 0 if t <= _NOON else (1 if t <= _EVE else 2)


@dataclass(slots=True)
class ClassSlot:
    name: str
    weekday: int              # 1=周一 ... 7=周日
    start: time
    end: time
    weeks: set[int] = field(default_factory=set)   # 空 = 每周
    place: str = ""

    def __str__(self):
        wk = "每周" if not self.weeks else f"第{min(self.weeks)}-{max(self.weeks)}周"
        return f"{self.name}(周{'一二三四五六日'[self.weekday - 1]} {self.start:%H:%M}-{self.end:%H:%M} {wk})"


@dataclass(slots=True)
class Timetable:
    semester_start: date | None          # 第 1 周的周一
    slots: list[ClassSlot]
    buffer: timedelta = timedelta(0)     # 课前课后预留的路上时间

    @classmethod
    def from_config(cls, data: dict | None) -> Timetable:
        data = data or {}
        start = data.get("semester_start")
        if start and not isinstance(start, date):
            start = date.fromisoformat(str(start))
        if isinstance(start, date) and start.isoweekday() != 1:
            start = start - timedelta(days=start.isoweekday() - 1)  # 对齐到周一
        periods = {int(k): v for k, v in (data.get("periods") or {}).items()}
        slots = []
        for c in data.get("classes") or []:
            ps = c.get("periods") or [c.get("period")]
            times = [periods[int(p)].split("-") for p in ps if p is not None]
            if not times:
                continue
            slots.append(ClassSlot(
                name=c.get("name", ""), weekday=int(c["weekday"]),
                start=_t(times[0][0]), end=_t(times[-1][1]),
                weeks=parse_weeks(c.get("weeks", "")), place=c.get("place", ""),
            ))
        tt = cls(start or None, slots, timedelta(minutes=int(data.get("buffer_minutes", 0))))
        if slots and tt.semester_start is None:
            log.warning("课表未设置 semester_start（第 1 周周一的日期），所有课按每周都上处理")
        return tt

    def week_of(self, d: date) -> int | None:
        if self.semester_start is None:
            return None
        return (d - self.semester_start).days // 7 + 1

    def conflict(self, start: datetime, end: datetime) -> ClassSlot | None:
        """返回与 [start, end) 冲突的第一节课；跨天活动逐天检查。"""
        d = start.date()
        while d <= end.date():
            wk = self.week_of(d)
            for s in self.slots:
                if s.weekday != d.isoweekday():
                    continue
                if s.weeks and wk is not None and wk not in s.weeks:
                    continue
                cs = datetime.combine(d, s.start) - self.buffer
                ce = datetime.combine(d, s.end) + self.buffer
                if start < ce and cs < end:
                    return s
            d += timedelta(days=1)
        return None

    def fits_zone(self, start: datetime, end: datetime) -> bool:
        """活动当天对应时段（上午/下午/晚上）是否原本就有课。"""
        if start.date() != end.date():
            return False
        d = start.date()
        wk = self.week_of(d)
        zones = set(range(_zone(start.time()), _zone(end.time()) + 1))
        for s in self.slots:
            if s.weekday != d.isoweekday():
                continue
            if s.weeks and wk is not None and wk not in s.weeks:
                continue
            if not zones.isdisjoint(range(_zone(s.start), _zone(s.end) + 1)):
                return True
        return False

    def has_class_on(self, d: date) -> bool:
        """固定课表里这一天（按当周教学周）有没有课，"无课日策略"用。"""
        wk = self.week_of(d)
        return any(s.weekday == d.isoweekday() and not (s.weeks and wk is not None and wk not in s.weeks)
                   for s in self.slots)


# ---------------------------------------------------------------- 从教务系统导出的 Word 课表导入
# CLI（--import-timetable）与网页上传共用 parse_docx；写文件共用 save_timetable（跨进程锁 + 原子替换）。

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MAX_XML_BYTES = 10 * 1024 * 1024     # word/document.xml 解压后上限，防 zip 炸弹
MAX_WEEK = 30
_CN = "一二三四五六七八九"
_DAYS = "一二三四五六日"
_PERIOD_RE = re.compile(r"^([一二三四五六七八九十]+)\s*[(（]\s*(\d{1,2}:\d{2})\s*[-~～—–]\s*(\d{1,2}:\d{2})\s*[)）]")
_DAY_RE = re.compile(r"(?:星期|周)([一二三四五六日天])")
# 周次串。第一个数字连同紧贴在它前面的数字一起抓（教室号可能直接拼在周次前，如"宁2194-11周"），再由 _find_specs 拆开
_SPEC_RE = re.compile(r"(\d+)((?:-\d{1,2})?(?:周?[,，、]\d{1,2}(?:-\d{1,2})?)*)周")
TIMETABLE_HEADER = ("# 固定周课表（weekday: 1=周一 ... 7=周日；periods 为节次；weeks 为教学周，空 = 每周都上）。\n"
                    "# 网页配置台与 --import-timetable 都会改写本文件；学期第 1 周周一在 config.yaml 的 timetable.semester_start 设置。\n")


def _cell_lines(tc) -> list[str]:
    """单元格文字：<w:br/>、<w:cr/> 和段落 <w:p> 保留为换行（换行是最可靠的分隔），<w:tab/> 当空格。"""
    lines = []
    for p in tc.iter(_W + "p"):
        cur = []
        for node in p.iter():
            if node.tag == _W + "t":
                cur.append(node.text or "")
            elif node.tag in (_W + "br", _W + "cr"):
                lines.append("".join(cur))
                cur = []
            elif node.tag == _W + "tab":
                cur.append(" ")
        lines.append("".join(cur))
    return [x.strip() for x in lines if x.strip()]


def _spec_weeks(text: str) -> set[int] | None:
    """'4-11周,13-16' -> {4..11, 13..16}；任一数字超出 1~30 或起点大于终点返回 None（说明拆错了）。"""
    weeks: set[int] = set()
    for part in re.split(r"周?[,，、]", text):
        a, _, b = part.partition("-")
        a, b = int(a), int(b or a)
        if not 1 <= a <= b <= MAX_WEEK:
            return None
        weeks.update(range(a, b + 1))
    return weeks


def _find_specs(line: str) -> list[tuple[int, int, set[int]]]:
    """一行里所有周次串 -> [(开始下标, 结束下标, 周次)]。
    周次前紧贴的数字串（如 "2194"、"1014"、"72613"）要拆成"前缀 + 周次起点"：优先留 3 位给教室号
    （"求1014-16周" 是 求101 + 4-16周，不是 求10 + 14-16周），其次整串都是周次（"形势与政策13-16周"），
    再次前缀最短；拆完不合法的不要。"""
    out = []
    for m in _SPEC_RE.finditer(line):
        run, rest = m.group(1), m.group(2)
        cands = []
        for k in (1, 2):
            if k > len(run) or run[-k] == "0":
                continue
            p = len(run) - k
            if (w := _spec_weeks(run[-k:] + rest)) is not None:
                cands.append(((p != 3, p != 0, p), m.start(1) + p, w))
        if cands:
            _, start, weeks = min(cands, key=lambda c: c[0])
            out.append((start, m.end(), weeks))
    return out


def parse_cell(lines: list[str]) -> list[tuple[str, set[int], str]]:
    """一个课程单元格 -> [(课程名, 周次, 地点)]，同一门课的多段（换老师、单周 + 其余周）各一条。
    换行是硬分隔：周次串前面的文字（或前面不含周次的行）是课程名；没有课程名的段沿用上一门课；
    同一行两个周次串之间的文字（老师 地点）属于前一段；周次后单独成行的文字也属于前一段。
    地点取每段最后一个词，只有一个词时就是地点（如"自学中心二层"）。识别不出周次抛 ValueError。"""
    found = [_find_specs(ln) for ln in lines]
    segs: list[list] = []      # [课程名, 周次, 周次后的文字]
    pending: list[str] = []    # 还没遇到周次的行，视为课程名（可能折成多行）
    for i, (line, specs) in enumerate(zip(lines, found)):
        if not specs:
            if segs and not any(found[i + 1:]):
                segs[-1][2] += " " + line
            else:
                pending.append(line)
            continue
        pos = 0
        for j, (s, e, weeks) in enumerate(specs):
            before = line[pos:s]
            if j == 0:
                name = ("".join(pending) + before).strip()
                pending = []
                if not name:
                    if not segs:
                        raise ValueError("周次前缺少课程名")
                    name = segs[-1][0]
            else:
                segs[-1][2] += before
                name = segs[-1][0]
            segs.append([name, weeks, ""])
            pos = e
        segs[-1][2] += line[pos:]
    if not segs:
        raise ValueError("无法识别周次")
    return [(name, weeks, (tail.split() or [""])[-1]) for name, weeks, tail in segs]


def _cn_int(s: str) -> int:
    if "十" in s:
        a, _, b = s.partition("十")
        return (_CN.index(a) + 1 if a else 1) * 10 + (_CN.index(b) + 1 if b else 0)
    return _CN.index(s) + 1


def _grid(tr):
    """按网格列（考虑 gridSpan 横向合并）遍历一行 -> (列号, 单元格, 纵向合并状态 None/restart/continue)。"""
    col = 0
    for tc in tr.findall(_W + "tc"):
        pr = tc.find(_W + "tcPr")
        span = pr.find(_W + "gridSpan") if pr is not None else None
        vm = pr.find(_W + "vMerge") if pr is not None else None
        yield col, tc, (vm.get(_W + "val", "continue") if vm is not None else None)
        col += int(span.get(_W + "val", "1")) if span is not None else 1


def parse_docx(data: bytes) -> dict:
    """解析教务系统导出的"学生课表.docx"（zipfile + ElementTree 只读 word/document.xml，零依赖）。
    返回 {"periods": {大节: "8:00-9:30"}, "classes": [...], "warnings": [...]}，classes 可直接写入 timetable.yaml。
    - 表头"星期一~星期日"定列，第一列 "一(8:00-9:30)" 定大节；横向合并按网格列算
    - 纵向合并（vMerge）延续到下一个大节时，把该大节并入同一门课；同一大节内的延续行忽略
    - 同一门课同一天同一大节的多段合并周次、地点去重，一周都不漏；周末课照常导入
    - 有文字但识别不出周次的单元格写进 warnings，不导入
    文件不是 .docx、已损坏或解压后过大时抛 ValueError。"""
    from xml.etree import ElementTree as ET
    import io
    import zipfile

    if data[:4] != b"PK\x03\x04":
        raise ValueError("不是 .docx 文件（缺少 ZIP 文件头）")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        info = zf.getinfo("word/document.xml")
        if info.file_size > MAX_XML_BYTES:
            raise ValueError("word/document.xml 解压后过大，疑似异常文件")
        root = ET.fromstring(zf.read(info))
    except ValueError:
        raise
    except KeyError:
        raise ValueError("文件里没有 word/document.xml，不是 Word 文档") from None
    except Exception as e:
        raise ValueError(f".docx 文件已损坏：{e}") from None

    rows, day_of = [], {}
    for tbl in root.iter(_W + "tbl"):
        rows = tbl.findall(_W + "tr")
        for hi, tr in enumerate(rows):
            day_of = {c: (7 if m.group(1) == "天" else _DAYS.index(m.group(1)) + 1)
                      for c, tc, _ in _grid(tr) if (m := _DAY_RE.search("".join(_cell_lines(tc))))}
            if day_of:
                rows = rows[hi + 1:]
                break
        if day_of:
            break
    if not day_of:
        raise ValueError("没找到带“星期一 ~ 星期日”表头的课表表格")

    periods: dict[int, str] = {}
    records: dict[tuple, dict] = {}
    warnings: list[str] = []
    active: dict[int, list[tuple]] = {}   # 网格列 -> 该列纵向合并起点产生的课程
    pno = None
    for tr in rows:
        cells = list(_grid(tr))
        if not cells:
            continue
        if m := _PERIOD_RE.match("".join(_cell_lines(cells[0][1]))):
            pno = _cn_int(m.group(1))
            periods[pno] = f"{m.group(2)}-{m.group(3)}"
        if pno is None:
            continue
        for col, tc, vm in cells[1:]:
            if col not in day_of:
                continue
            if vm == "continue":
                for key in active.get(col, []):
                    if pno not in records[key]["periods"]:
                        records[key]["periods"].append(pno)
                continue
            active[col] = []
            lines = _cell_lines(tc)
            if not lines:
                continue
            day = day_of[col]
            try:
                segs = parse_cell(lines)
            except ValueError as e:
                warnings.append(f"星期{_DAYS[day - 1]} 第{pno}大节：{e}，原文“{' '.join(lines)}”，未导入")
                continue
            for name, weeks, place in segs:
                key = (name, day, pno)
                r = records.setdefault(key, {"name": name, "weekday": day, "periods": [pno],
                                             "weeks": set(), "place": []})
                r["weeks"] |= weeks
                if place and place not in r["place"]:
                    r["place"].append(place)
                if key not in active[col]:
                    active[col].append(key)
    classes = [{"name": r["name"], "weekday": r["weekday"], "periods": sorted(r["periods"]),
                "weeks": _fmt_weeks(r["weeks"]), "place": "/".join(r["place"])} for r in records.values()]
    classes.sort(key=lambda c: (c["weekday"], c["periods"][0], c["name"]))
    return {"periods": dict(sorted(periods.items())), "classes": classes, "warnings": warnings}


def import_docx(path: str) -> dict:
    from pathlib import Path
    return parse_docx(Path(path).read_bytes())


def save_timetable(path, periods: dict, classes: list[dict]) -> None:
    """写 timetable.yaml（跨进程锁 + 原子替换），CLI 导入、网页导入和网页保存共用。"""
    from .jsonfile import locked, save_yaml
    with locked(path):
        save_yaml(path, {"periods": periods, "classes": classes}, header=TIMETABLE_HEADER)


def _fmt_weeks(weeks: set[int]) -> str:
    ws = sorted(weeks)
    out, i = [], 0
    while i < len(ws):
        j = i
        while j + 1 < len(ws) and ws[j + 1] == ws[j] + 1:
            j += 1
        out.append(f"{ws[i]}-{ws[j]}" if j > i else str(ws[i]))
        i = j + 1
    return ",".join(out)
