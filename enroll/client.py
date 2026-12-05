"""网站访问层。

已确认的页面：
  课程列表  GET /Index/Class/index/navid/{1 未开始 | 2 报名中}/p/{页码}.html，每页 20 条
  课程详情  GET /Index/Class/view/aid/{aid}.html（登录后）
           "课程概况"：活动时间、报名时间、所属平台、报名上限
           "报名条件"：分数、"面向所有学院" 或 "面向XX学院 ，其他学院不允许报名"
           报名按钮 path="/User/Mine/apply/classid/{aid}.html"
  报名对话框 GET /User/Mine/apply/classid/{aid}.html
           <form action="/User/Mine/apply.html" method="POST">，含"剩余名额：N"，结束后显示"报名已结束"
           提交后按站点通用约定返回 JSON {status: 1 成功, info: 提示, url: 跳转}
  我的课程  GET /User/Mine/index.html?navid=1（进行中） / navid=2（待评价），列：课程名称 / 课程类型 / 所属平台(一级) /
           课程时间 / 学分 / 报名时间 / 评价时间；课程链接为 /User/Mine/bookdetail/id/{id}.html
  学分统计  GET /User/Report/score.html，各平台 最低学分要求 / 已修学分 / 是否达标
  个人中心  GET /User/Index/index.html，含 姓名(学号) 和 学院
"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
import time
from urllib.parse import urljoin

from . import auth, clock, http_client as requests, network
from .config import Config
from .html_dom import parse_html
from .models import STATUS_CLOSED, STATUS_OPEN, STATUS_SOON, Activity, EnrollResult

log = logging.getLogger(__name__)

_DT = r"\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}"
_TIME_RE = re.compile(rf"活动时间：\s*({_DT})\s*-\s*({_DT})")
_RANGE_RE = re.compile(rf"({_DT})\s*-\s*({_DT})")
_AID_RE = re.compile(r"/(?:Index/Class/view/aid|User/Class/viewclass/classid|User/Mine/apply/classid)/([\w-]+)\.html")


def _dt(s: str) -> datetime:
    return datetime.strptime(re.sub(r"\s+", " ", s.strip()), "%Y-%m-%d %H:%M")


def _field(text: str, name: str) -> str:
    m = re.search(name + r"：\s*([^\n]+)", text)
    return m.group(1).strip() if m else ""


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- 页面解析

def parse_list_page(html: str) -> list[Activity]:
    soup = parse_html(html)
    out = []
    for card in soup.select("div.card.mb-2"):
        a = card.select_one("h3 a[href*='/Index/Class/view/aid/']")
        if a is None:
            continue
        text = card.get_text("\n")
        m = _TIME_RE.search(_clean(text))
        if not m:
            log.debug("跳过无法解析时间的课程：%s", a.get_text(strip=True))
            continue
        credits = re.search(r"([\d.]+)", _field(text, "课程学分") or "0")
        badge = card.select_one(".badge")
        out.append(Activity(
            id=_AID_RE.search(a["href"]).group(1),
            title=a.get_text(strip=True),
            platform=_clean(_field(text, "所属平台")),
            credits=float(credits.group(1)) if credits else 0.0,
            start=_dt(m.group(1)),
            end=_dt(m.group(2)),
            department=_field(text, "开课部门"),
            status=badge.get_text(strip=True) if badge else "",
        ))
    return out


def parse_colleges(condition: str) -> list[str]:
    """'面向所有学院' -> []；'面向国际关系学院 ，其他学院不允许报名' -> ['国际关系学院']。"""
    cond = re.sub(r"\s+", "", condition)
    if not cond or "所有学院" in cond:
        return []
    m = re.search(r"面向(.+?)(?:[，,。;；]其他|[，,。;；]|$)", cond)
    if not m:
        return []
    return [x for x in re.split(r"[、,，/及和]", m.group(1)) if x]


def parse_detail_page(html: str, a: Activity) -> None:
    soup = parse_html(html)
    info = {}
    for blk in soup.select("div.mb-4.text-center"):
        label, divs = blk.find("h5"), blk.find_all("div", recursive=False)
        if label and divs:
            info[label.get_text(strip=True)] = divs[-1].get_text(" ", strip=True)
    if m := _RANGE_RE.search(info.get("报名时间", "")):
        a.signup_start, a.signup_end = _dt(m.group(1)), _dt(m.group(2))
    if m := _RANGE_RE.search(info.get("活动时间", "")):
        a.start, a.end = _dt(m.group(1)), _dt(m.group(2))
    if info.get("所属平台"):
        a.platform = _clean(info["所属平台"])
    if m := re.search(r"(\d+)", info.get("报名上限", "")):
        a.capacity = int(m.group(1))
    for card in soup.select(".ribbon-box"):
        ribbon = card.select_one(".ribbon")
        if ribbon and "报名条件" in ribbon.get_text():
            content = card.select_one(".ribbon-content")
            a.condition = _clean(content.get_text(" ", strip=True)) if content else ""
            a.colleges = parse_colleges(a.condition)
            if m := re.search(r"分数：\s*([\d.]+)", card.get_text(" ", strip=True)):
                a.credits = float(m.group(1))
    btn = soup.select_one("a[path*='/User/Mine/apply/']")
    a.apply_path = btn["path"] if btn else ""
    a.detail_loaded = True


@dataclass(slots=True)
class EnrolledCourse:
    """"我的课程"中的一行。"""
    book_id: str
    title: str
    platform: str          # 只有一级平台
    credits: float
    signup_at: datetime | None


def parse_mine_page(html: str) -> list[EnrolledCourse]:
    soup = parse_html(html)
    table = soup.select_one("table.layui-table")
    if table is None:
        return []
    heads = [th.get_text(strip=True) for th in table.select("thead th")]
    col = {h: i for i, h in enumerate(heads)}
    out = []
    for tr in table.select("tbody tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) < len(heads):
            continue
        link = tds[col.get("课程名称", 0)].find("a")
        if link is None:
            continue
        m = re.search(r"/id/([\w-]+)\.html", link.get("href", "") or "")
        cr = re.search(r"[\d.]+", tds[col["学分"]].get_text()) if "学分" in col else None
        su = re.search(_DT, tds[col["报名时间"]].get_text()) if "报名时间" in col else None
        out.append(EnrolledCourse(
            book_id=m.group(1) if m else "",
            title=link.get_text(strip=True),
            platform=tds[col["所属平台"]].get_text(strip=True) if "所属平台" in col else "",
            credits=float(cr.group()) if cr else 0.0,
            signup_at=_dt(su.group()) if su else None,
        ))
    return out


@dataclass(slots=True)
class PlatformCredit:
    name: str
    required: float
    earned: float
    satisfied: bool
    parent: str = ""       # 上级行，如 "通识教育平台" 的上级是 "校园活动类"；顶级为空


def parse_score_report(html: str) -> dict[str, PlatformCredit]:
    """学分统计表。名称前的 "—" 个数表示层级："— 通识教育平台" 属于上方的 "校园活动类"，
    "—— 先修课程" 属于上方的 "— 基础活动"。要求取"减免后最低学分要求"列。"""
    soup = parse_html(html)
    out = {}
    stack: list[str] = []          # stack[i] = 当前第 i 层的行名
    for tr in soup.select("table tbody tr"):
        tds = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(tds) < 6:
            continue
        raw = tds[0].strip()
        depth = len(raw) - len(raw.lstrip("—-"))
        name = raw.lstrip("—- ").strip()
        try:
            req, earned = float(tds[4] or tds[1]), float(tds[3])
        except ValueError:
            continue
        del stack[depth:]
        parent = stack[-1] if stack else ""
        stack.append(name)
        out[name] = PlatformCredit(name, req, earned, earned >= req, parent)
    return out


@dataclass(slots=True)
class ApplyForm:
    action: str
    fields: dict[str, str]
    missing: list[str]       # 需要用户填写但为空的字段
    remaining: int | None    # 剩余名额
    notice: str              # "报名已结束" 等提示
    submittable: bool


def parse_apply_page(html: str, page_url: str) -> ApplyForm:
    soup = parse_html(html)
    form = soup.select_one("form")
    text = _clean(soup.get_text(" "))
    m = re.search(r"剩余名额[：:]\s*(\d+)", text)
    remaining = int(m.group(1)) if m else None
    alert = soup.select_one(".alert")
    notice = _clean(alert.get_text(" ")) if alert else ""
    if form is None:
        return ApplyForm("", {}, [], remaining, notice or "未找到报名表单", False)

    fields, missing = {}, []
    for el in form.find_all(["input", "select", "textarea"]):
        name = el.get("name")
        if not name or el.get("disabled") is not None:
            continue
        typ = (el.get("type") or "").lower()
        if typ in ("submit", "button", "file", "reset"):
            continue
        if typ in ("checkbox", "radio"):
            if el.get("checked") is not None:
                fields[name] = el.get("value", "on") or "on"
            continue
        if el.name == "select":
            opt = el.find("option", selected=True) or el.find("option")
            val = (opt.get("value", opt.get_text(strip=True)) or "") if opt else ""
        elif el.name == "textarea":
            val = el.get_text()
        else:
            val = el.get("value", "") or ""
        fields[name] = val
        if not val and typ != "hidden" and ("required" in (el.get("lay-verify") or "") or el.has_attr("required")):
            missing.append(el.get("placeholder") or name)
    has_submit = bool(form.select("button, input[type=submit], [lay-submit]"))
    closed = any(k in notice for k in ("已结束", "未开始", "已满", "已报名", "不允许", "不符合"))
    tag = re.search(r"<form\b[^>]*>", html, re.I)
    acts = re.findall(r'\baction\s*=\s*"([^"]*)"', tag.group(0)) if tag else []
    action = urljoin(page_url, acts[0]) if acts and acts[0] else page_url
    return ApplyForm(action, fields, missing, remaining, notice, has_submit and not closed)


# ---------------------------------------------------------------- 客户端

_FINAL_NOTICES = ("已结束", "已满", "已报名", "不允许", "不符合")


class NetworkError(Exception):
    """连不上学校网站（不在校园网、代理/TUN 规则不对等），消息里带原因判断。"""


class BaseClient(abc.ABC):
    my_credits: dict[str, PlatformCredit] = {}

    @abc.abstractmethod
    def login(self) -> None: ...

    @abc.abstractmethod
    def ensure_login(self) -> None: ...

    @abc.abstractmethod
    def list_activities(self) -> list[Activity]: ...

    @abc.abstractmethod
    def list_enrolled(self, known: list[Activity]) -> list[Activity]: ...

    @abc.abstractmethod
    def fill_detail(self, activity: Activity) -> None: ...

    @abc.abstractmethod
    def enroll(self, activity: Activity, fast: bool = False) -> EnrollResult: ...

    def server_offset(self) -> timedelta:
        return timedelta(0)

    def list_pending_evaluation(self) -> list[tuple[str, str, datetime | None]]:
        return []


class UibeClient(BaseClient):
    __slots__ = ("cfg", "s", "_last_req", "my_credits", "_detail_cache", "route")

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
            "Referer": cfg.base_url + "/",
        })
        self._last_req = 0.0
        self.my_credits = {}
        # 仅缓存解析后的字段元组而非原始 HTML 字符串，大幅减小常驻内存占用并避免重复解析 DOM
        self._detail_cache: dict[str, tuple[float, tuple]] = {}
        self.s.trust_env = False
        self.route = "direct"
        if cfg.network_mode == "system":
            self._use_system_proxy()

    def _use_system_proxy(self) -> bool:
        sp = network.system_proxies()
        if not sp:
            return False
        self.s.proxies.update(sp)
        self.route = "system"
        log.info("改走系统代理访问学校网站：%s", sp)
        return True

    def check_route(self) -> None:
        """每轮开始前确认能连上学校网站；auto 模式下直连不通时改走系统代理，都不通则抛出带原因的异常。"""
        url = self.cfg.base_url + "/"
        try:
            self.s.get(url, timeout=15).raise_for_status()
            return
        except requests.RequestException as e:
            first = e
        if self.cfg.network_mode == "auto" and self.route == "direct" and self._use_system_proxy():
            try:
                self.s.get(url, timeout=15).raise_for_status()
                return
            except requests.RequestException:
                self.s.proxies.clear()
                self.route = "direct"
        elif self.route == "system":
            self.s.proxies.clear()
            self.route = "direct"
        raise NetworkError(f"{type(first).__name__}: {first}\n{network.failure_hint()}")

    def _throttle(self):
        wait = self.cfg.request_interval - (time.monotonic() - self._last_req)
        if wait > 0:
            time.sleep(wait)
        self._last_req = time.monotonic()

    def _get(self, path: str, fast: bool = False) -> str:
        """fast=True 用于开放时刻抢报：不做请求间隔限制，超时更短。"""
        if not fast:
            self._throttle()
        r = self.s.get(urljoin(self.cfg.base_url + "/", path), timeout=5 if fast else 20)
        r.raise_for_status()
        return r.text

    def server_offset(self) -> timedelta:
        """服务器时间 - 本机时间（按 HTTP Date 头，精度约 1 秒），用于对准开放时刻。"""
        from email.utils import parsedate_to_datetime
        t0 = time.time()
        r = self.s.head(self.cfg.base_url + "/", timeout=5)
        t1 = time.time()
        date = r.headers.get("Date") or r.headers.get("date")
        if not date:
            return timedelta(0)
        server = parsedate_to_datetime(date).timestamp() + 0.5   # Date 只到秒，取该秒中点
        return timedelta(seconds=server - (t0 + t1) / 2)

    def login(self) -> None:
        self.check_route()
        method = auth.login(self.s, self.cfg)
        log.info("登录成功（方式：%s）", method)
        self._load_profile()
        self.load_credits()

    def ensure_login(self) -> None:
        """长时间运行时会话会过期：每轮开始前检查，失效则重新登录（Cookie 方式失效后会改用 CAS）。"""
        self.check_route()
        if auth.is_logged_in(self.s, self.cfg.base_url):
            self.load_credits()
            return
        log.info("登录已失效，重新登录")
        self.s.cookies.clear()
        if self.cfg.login_method == "cookie":
            self.cfg.login_method = "auto"
        self.cfg.cookie = ""
        self.login()

    def _load_profile(self) -> None:
        """从个人中心读取姓名、学号、学院；配置未填学院时自动使用。"""
        soup = parse_html(self._get("/User/Index/index.html"))
        card = soup.select_one(".card.bg-pattern .text-center")
        if card is None:
            return
        h4, p = card.find("h4"), card.find("p")
        name = h4.get_text(strip=True) if h4 else ""
        college = p.get_text(strip=True) if p else ""
        if not self.cfg.my_college and college:
            self.cfg.my_college = college
        log.info("当前用户：%s，学院：%s", name, self.cfg.my_college or "未知")

    def load_credits(self) -> None:
        try:
            self.my_credits = parse_score_report(self._get("/User/Report/score.html"))
        except Exception as e:
            log.warning("读取学分统计失败：%s", e)
            return
        todo = [f"{p.name} {p.earned}/{p.required}" for p in self.my_credits.values()
                if not p.satisfied and p.name != "总分"]
        log.info("未达标平台：%s", "；".join(todo) or "无")

    def list_activities(self) -> list[Activity]:
        """只拉取"报名中"(navid=2) 和"未开始"(navid=1) 两个列表，各自翻页到不满一页为止。"""
        seen: dict[str, Activity] = {}
        for navid in (2, 1):
            for p in range(1, self.cfg.max_pages + 1):
                items = parse_list_page(self._get(f"/Index/Class/index/navid/{navid}/p/{p}.html"))
                for a in items:
                    seen.setdefault(a.id, a)
                if len(items) < 20:
                    break
        acts = list(seen.values())
        log.info("课程列表：%d 门（报名中 %d，即将开放 %d）", len(acts),
                 sum(a.status == STATUS_OPEN for a in acts), sum(a.status == STATUS_SOON for a in acts))
        return acts

    def fill_detail(self, activity: Activity) -> None:
        """从详情页补充报名时间、报名上限、面向学院、报名入口（需登录）。
        详情页内容基本不变，缓存 12 小时解析结果以减少请求并节约内存。"""
        now = time.time()
        cached = self._detail_cache.get(activity.id)
        if cached and now - cached[0] < 12 * 3600:
            (activity.signup_start, activity.signup_end, activity.start, activity.end,
             activity.platform, activity.capacity, activity.condition, colleges,
             activity.credits, activity.apply_path) = cached[1]
            activity.colleges = list(colleges)
            activity.detail_loaded = True
            return
        html = self._get(f"/Index/Class/view/aid/{activity.id}.html")
        parse_detail_page(html, activity)
        self._detail_cache = {k: v for k, v in self._detail_cache.items() if now - v[0] < 12 * 3600}
        self._detail_cache[activity.id] = (
            now,
            (activity.signup_start, activity.signup_end, activity.start, activity.end,
             activity.platform, activity.capacity, activity.condition, tuple(activity.colleges),
             activity.credits, activity.apply_path),
        )

    def _book_detail_activity(self, c: EnrolledCourse) -> Activity | None:
        """"报名详情"页的"课程概况"与课程详情页结构相同，含活动时间和完整所属平台。"""
        if not c.book_id:
            return None
        try:
            html = self._get(f"/User/Mine/bookdetail/id/{c.book_id}.html")
        except Exception as e:
            log.warning("读取报名详情失败 %s: %s", c.title, e)
            return None
        a = Activity(c.book_id, c.title, c.platform, c.credits, datetime.min, datetime.min)
        parse_detail_page(html, a)
        return a if a.start != datetime.min else None

    def list_enrolled(self, known: list[Activity]) -> list[Activity]:
        """读取"我的课程 - 进行中"。活动时间优先用本轮课程列表中同名课程补全，其次查报名详情页。"""
        rows = parse_mine_page(self._get("/User/Mine/index.html?navid=1"))
        by_title = {a.title: a for a in known}
        out = []
        for c in rows:
            a = by_title.get(c.title) or self._book_detail_activity(c)
            if a is None:
                log.warning("无法确定已报名课程的活动时间，仅用于学分类型计数：%s", c.title)
                far = datetime(1970, 1, 1)
                a = Activity(c.book_id, c.title, c.platform, c.credits, far, far)
            if not a.platform:
                a.platform = c.platform
            out.append(a)
        return out

    def list_pending_evaluation(self) -> list[tuple[str, str, datetime | None]]:
        """读取"我的课程 - 待评价"，通过报名详情页获取活动结束时间。"""
        rows = parse_mine_page(self._get("/User/Mine/index.html?navid=2"))
        out = []
        for c in rows:
            a = self._book_detail_activity(c)
            out.append((c.title, c.book_id, a.end if a else None))
        return out

    def enroll(self, activity: Activity, fast: bool = False) -> EnrollResult:
        """打开报名对话框，像点"提交报名"按钮一样提交其中的表单（实测字段：classid、SPAM）。"""
        path = activity.apply_path or f"/User/Mine/apply/classid/{activity.id}.html"
        page_url = urljoin(self.cfg.base_url + "/", path)
        form = parse_apply_page(self._get(path, fast=fast), page_url)
        if form.remaining == 0:
            return EnrollResult(activity.id, False, "剩余名额为 0")
        if not form.submittable:
            final = any(k in form.notice for k in _FINAL_NOTICES)
            return EnrollResult(activity.id, False, form.notice or "报名表单不可提交",
                                retry=fast and not final)
        if form.missing:
            return EnrollResult(activity.id, False, "报名表单需要填写：" + "、".join(form.missing))
        if "classid" not in form.fields:
            return EnrollResult(activity.id, False, f"报名表单缺少 classid，字段：{sorted(form.fields)}")
        log.info("提交报名 %s classid=%s", form.action, form.fields["classid"])
        if not fast:
            self._throttle()
        r = self.s.post(form.action, data=form.fields, timeout=10 if fast else 20,
                        headers={"X-Requested-With": "XMLHttpRequest", "Referer": page_url})
        try:
            body = r.json()
        except ValueError:
            text = _clean(parse_html(r.text).get_text(" "))[:200]
            return EnrollResult(activity.id, "成功" in text, f"非 JSON 响应：{text}", submitted=True)
        msg = str(body.get("msg") or body.get("info") or "")
        if "status" in body:
            ok = str(body["status"]) == "1"
        else:
            ok = "成功" in msg and "失败" not in msg
        return EnrollResult(activity.id, ok, msg, submitted=True)

    def probe(self) -> Path:
        """采集本人有资格报名的"报名中"课程的报名对话框（只打开，不提交）。"""
        d = self.cfg.probe_dir / "logged_in4"
        d.mkdir(parents=True, exist_ok=True)
        saved = 0
        for a in parse_list_page(self._get("/Index/Class/index/navid/2.html")):
            self.fill_detail(a)
            if a.colleges and self.cfg.my_college not in a.colleges:
                log.info("跳过（仅面向%s）：%s", "/".join(a.colleges), a.title)
                continue
            path = a.apply_path or f"/User/Mine/apply/classid/{a.id}.html"
            html = self._get(path)
            name = f"apply_{a.id}.html"
            (d / name).write_text(f"<!-- {path} {a.title} -->\n" + html, encoding="utf-8")
            form = parse_apply_page(html, urljoin(self.cfg.base_url + "/", path))
            log.info("已保存 %s：%s，提示=%s，剩余名额=%s，字段=%s",
                     name, a.title, form.notice or "无", form.remaining, sorted(form.fields))
            saved += 1
            if saved >= 3:
                break
        if not saved:
            log.warning("当前没有你有资格报名的'报名中'课程，可等有新课程开放后再运行 --probe")
        return d


class MockClient(BaseClient):
    """假数据客户端，用于离线调试。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._enrolled: list[Activity] = []
        self.my_credits = {}
        base = clock.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

        def mk(i, title, plat, cr, day, h, dur, status=STATUS_OPEN, colleges=()):
            st = base + timedelta(days=day, hours=h)
            return Activity(str(i), title, plat, cr, st, st + timedelta(hours=dur),
                            status=status, colleges=list(colleges), detail_loaded=True)

        self._acts = [
            mk(1, "思政讲座A", "通识教育平台 / 社会科学", 0.5, 0, 14, 2),
            mk(2, "思政讲座B", "通识教育平台 / 自然科学", 1.0, 1, 19, 1.5),
            mk(3, "音乐会", "校园文化平台 / 文化艺术", 1.0, 2, 19, 3),
            mk(4, "书法课", "校园文化平台 / 文化艺术", 0.5, 0, 14.5, 1),       # 与 1 时间冲突
            mk(5, "劳动实践", "社团活动平台 / 实践体验", 2.0, 5, 9, 4),
            mk(6, "志愿服务", "社团活动平台 / 公益奉献", 1.0, 6, 9, 1),
            mk(7, "即将开放的讲座", "国际培养平台 / 国际交流", 3.0, 1, 10, 1, status=STATUS_SOON),
            mk(8, "科研沙龙", "实践创新平台 / 基础活动 / 科研类", 1.0, 3, 19, 2),
            mk(9, "学院专场", "校园文化平台 / 学术实践", 2.0, 4, 19, 1, colleges=["金融学院"]),
            mk(10, "先修课程：学术写作", "实践创新平台 / 基础活动 / 先修课程", 0.2, 2, 14, 3),  # 周三下午
            mk(11, "国际讲座 0.2分1h", "国际培养平台 / 国际文化", 0.2, 4, 19, 1),
            mk(12, "国际论坛 0.6分2h", "国际培养平台 / 国际交流", 0.6, 5, 14, 2),
            mk(13, "思想引导 0.1分1h", "思想引导平台", 0.1, 3, 10, 1),
            mk(14, "思想引导 0.4分1.5h", "思想引导平台", 0.4, 3, 14, 1.5),
            mk(15, "心理健康MOOC 0.4分跨一个月", "思想引导平台", 0.4, 0, 0, 24 * 30),
        ]

    def login(self) -> None:
        log.info("[mock] 登录成功")

    def ensure_login(self) -> None:
        pass

    def list_activities(self) -> list[Activity]:
        return list(self._acts)

    def list_enrolled(self, known: list[Activity]) -> list[Activity]:
        return list(self._enrolled)

    def fill_detail(self, activity: Activity) -> None:
        pass

    def enroll(self, activity: Activity, fast: bool = False) -> EnrollResult:
        if activity.capacity and activity.enrolled_count >= activity.capacity:
            return EnrollResult(activity.id, False, "剩余名额为 0")
        self._enrolled.append(activity)
        return EnrollResult(activity.id, True, "[mock] 报名成功", submitted=True)
