"""配置加载。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time
import logging
import os
from pathlib import Path

from . import mini_yaml as yaml
from .keystore import get_secret
from .notify import NotifyConfig
from .schedule_checker import ScheduleChecker
from .timetable import Timetable


log = logging.getLogger(__name__)

# 排序规则链：默认 8 条 = 旧版固定排序；可选 3 条默认关闭。prereq 有则固定在第一位（先修课程本来就单独先报）
RULE_CHAIN_DEFAULT = ("prereq", "gap", "efficiency", "preferred", "fit", "time_priority", "credits", "start")
RULE_CHAIN_OPTIONAL = ("small_class", "online", "class_day")
AFTER_TARGET = ("keep", "skip")


def _str_list(v) -> list[str]:
    return [str(x).strip() for x in (v or []) if str(x).strip()]


def _rule_chain(v) -> list[str]:
    if v is None:
        return list(RULE_CHAIN_DEFAULT)
    known = RULE_CHAIN_DEFAULT + RULE_CHAIN_OPTIONAL
    chain = list(dict.fromkeys(_str_list(v)))
    if bad := [x for x in chain if x not in known]:
        log.warning("rules.rule_chain 里有未知规则，已忽略：%s", "、".join(bad))
    chain = [x for x in chain if x in known]
    return ["prereq"] + [x for x in chain if x != "prereq"] if "prereq" in chain else chain


def _nonneg(v, name: str, cast=float):
    x = cast(v)
    if x < 0:
        raise ValueError(f"rules.{name} 不能为负数：{v}")
    return x


@dataclass(slots=True)
class TimePreference:
    """一条时间偏好规则。priority > 0 的时段直接报名，越大越优先；priority < 0 表示该时段不可用。
    不落在任何 priority > 0 时段内的课程需要审批（approval.enabled 为 true 时）。

    weekdays: 1-7 表示周一到周日，空表示不限
    start/end: 每天的时间范围，活动需完全落在其中，空表示整天
    date_from/date_to: 日期范围，空表示不限
    """

    priority: int
    weekdays: list[int] = field(default_factory=list)
    start: time | None = None
    end: time | None = None
    date_from: date | None = None
    date_to: date | None = None
    name: str = ""


@dataclass(slots=True)
class Config:
    base_url: str
    login_method: str           # auto / cookie / password / cas
    cookie: str
    username: str
    password: str
    my_college: str
    time_preferences: list[TimePreference]
    category_level: int
    priority_keywords: list[str]
    stop_when_enough: bool
    prefer_departments: list[str]
    max_per_category: int
    category_limits: dict[str, int]
    exclude_keywords: list[str]
    exclude_platforms: list[str]
    min_credits_per_hour: float
    max_duration_hours: float
    max_session_hours: float
    long_activity_hours: float
    hours_overrides: dict[str, float]
    poll_interval: float
    request_interval: float
    max_pages: int
    max_enroll_per_run: int
    dry_run: bool
    state_file: Path
    probe_dir: Path
    timetable: Timetable
    timetable_file: Path
    approval_enabled: bool
    approval_max_hours: float
    flexible_needs_approval: bool
    approvals_file: Path
    notify: NotifyConfig
    log_file: Path
    remind_before_minutes: float
    snipe_interval: float = 0.5   # 开放时刻抢报的请求间隔（秒）
    snipe_window: float = 120     # 抢报持续多久（秒），之后改为普通重试
    network_mode: str = "auto"    # auto：直连优先，不通再试系统代理；direct：只直连；system：只走系统代理
    offline_start: time | None = None   # 每天关机时段，如 00:00-08:00
    offline_end: time | None = None
    interactive: bool = True      # 后台运行时为 False：缺少密码直接报错而不是等待输入
    prefer_keywords: list[str] = field(default_factory=list)
    credit_targets: dict[str, float] = field(default_factory=dict)
    ics_urls: list[str] = field(default_factory=list)
    temp_overrides_file: Path = field(default_factory=lambda: Path("temp_overrides.yaml"))
    enrolled_file: Path = field(default_factory=lambda: Path("enrolled.json"))
    ics_cache_dir: Path = field(default_factory=lambda: Path("cache/ics"))
    ics_timeout: float = 5
    mail_listener_enabled: bool = True
    mail_listener_poll_minutes: float = 3
    schedule: ScheduleChecker | None = None
    config_file: Path = field(default_factory=lambda: Path("config.yaml"))   # 后台热加载时检查它的修改时间
    # ---- 规则链（排序）与扩展筛选规则，含义见 config.example.yaml 的 rules 段；缺省值 = 旧版行为
    rule_chain: list[str] = field(default_factory=lambda: list(RULE_CHAIN_DEFAULT))
    small_class_capacity: int = 30
    online_keywords: list[str] = field(default_factory=lambda: ["线上", "腾讯会议", "直播"])
    exclude_departments: list[str] = field(default_factory=list)
    after_target: str = "keep"
    max_per_day: int = 0
    max_per_week: int = 0
    min_credits: float = 0
    free_day_min_credits_per_hour: float = 0
    confirm_keywords: list[str] = field(default_factory=list)


def _parse_time(v) -> time | None:
    if v is None or v == "":
        return None
    if isinstance(v, int):  # YAML 1.1 会把未加引号的 18:00 解析成六十进制整数 1080
        return time(v // 60, v % 60)
    h, m = str(v).split(":")[:2]
    return time(int(h), int(m))


def _parse_date(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v))


def load_config(path: str | Path) -> Config:
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    site = data.get("site", {})
    auth = data.get("auth", {})
    me = data.get("me", {})
    rules = data.get("rules", {})
    run = data.get("run", {})
    approval = data.get("approval", {})

    # 课表：config.yaml 的 timetable 段写学期起始日等设置，课程列表放在单独文件（可由 --import-timetable 生成）
    tt_cfg = dict(data.get("timetable") or {})
    tt_file = path.parent / tt_cfg.get("file", "timetable.yaml")
    if tt_file.exists():
        tt_cfg = {**(yaml.safe_load(tt_file.read_text(encoding="utf-8")) or {}), **tt_cfg}

    prefs = [
        TimePreference(
            priority=int(p.get("priority", 0)),
            weekdays=[int(d) for d in p.get("weekdays", [])],
            start=_parse_time(p.get("start")),
            end=_parse_time(p.get("end")),
            date_from=_parse_date(p.get("date_from")),
            date_to=_parse_date(p.get("date_to")),
            name=p.get("name", ""),
        )
        for p in data.get("time_preferences", [])
    ]

    sched = data.get("schedule") or {}
    ml = data.get("mail_listener") or {}
    ics_urls = [str(u).strip() for u in (sched.get("ics_urls") or []) if str(u).strip()]
    timetable = Timetable.from_config(tt_cfg)
    schedule = ScheduleChecker(
        timetable,
        path.parent / sched.get("temp_overrides_file", "temp_overrides.yaml"),
        ics_urls=ics_urls,
        ics_cache_dir=path.parent / sched.get("ics_cache_dir", "cache/ics"),
        ics_timeout=float(sched.get("ics_timeout", 5)),
    )

    return Config(
        base_url=site.get("base_url", "https://ea.uibe.edu.cn").rstrip("/"),
        login_method=auth.get("method", "auto"),
        # 敏感信息优先从环境变量读取，避免写进配置文件
        cookie=os.environ.get("UIBE_COOKIE", auth.get("cookie", "")),
        username=os.environ.get("UIBE_USERNAME", str(auth.get("username", ""))),
        password=get_secret("uibe_password"),   # 环境变量 UIBE_PASSWORD 或 Windows 凭据管理器
        my_college=me.get("college", ""),
        time_preferences=prefs,
        category_level=int(rules.get("category_level", 1)),
        priority_keywords=list(rules.get("priority_keywords", ["先修课程"]) or []),
        stop_when_enough=bool(rules.get("stop_when_enough", True)),
        prefer_departments=[str(d).strip() for d in (rules.get("prefer_departments") or []) if str(d).strip()],
        max_per_category=int(rules.get("max_per_category", 1)),
        category_limits={str(k): int(v) for k, v in (rules.get("category_limits") or {}).items()},
        exclude_keywords=list(rules.get("exclude_keywords") or []),
        exclude_platforms=list(rules.get("exclude_platforms") or []),
        min_credits_per_hour=float(rules.get("min_credits_per_hour", 0)),
        max_duration_hours=float(rules.get("max_duration_hours", 0)),
        max_session_hours=float(rules.get("max_session_hours", 12)),
        long_activity_hours=float(rules.get("long_activity_hours", 2)),
        hours_overrides={str(k): float(v) for k, v in (rules.get("hours_overrides") or {}).items()},
        poll_interval=float(run.get("poll_interval", 60)),
        request_interval=float(run.get("request_interval", 1.5)),
        max_pages=int(run.get("max_pages", 10)),
        max_enroll_per_run=int(run.get("max_enroll_per_run", 5)),
        dry_run=bool(run.get("dry_run", True)),
        state_file=path.parent / run.get("state_file", "state.json"),
        probe_dir=path.parent / run.get("probe_dir", "_probe"),
        timetable=timetable,
        timetable_file=tt_file,
        approval_enabled=bool(approval.get("enabled", True)),
        approval_max_hours=float(approval.get("max_hours", 3)),
        flexible_needs_approval=bool(approval.get("flexible_needs_approval", True)),
        approvals_file=path.parent / approval.get("file", "approvals.json"),
        notify=NotifyConfig.from_dict(data.get("notify")),
        log_file=path.parent / run.get("log_file", "logs/enroll.log"),
        remind_before_minutes=float(approval.get("remind_before_minutes", 120)),
        snipe_interval=float(run.get("snipe_interval", 0.5)),
        snipe_window=float(run.get("snipe_window", 120)),
        network_mode=str((data.get("network") or {}).get("mode", "auto")),
        offline_start=_parse_time((run.get("offline_hours") or [None, None])[0]),
        offline_end=_parse_time((run.get("offline_hours") or [None, None])[1]),
        prefer_keywords=[str(k).strip() for k in (rules.get("prefer_keywords") or []) if str(k).strip()],
        credit_targets={str(k): float(v) for k, v in (rules.get("credit_targets") or {}).items()},
        ics_urls=ics_urls,
        temp_overrides_file=path.parent / sched.get("temp_overrides_file", "temp_overrides.yaml"),
        enrolled_file=path.parent / sched.get("enrolled_file", "enrolled.json"),
        ics_cache_dir=path.parent / sched.get("ics_cache_dir", "cache/ics"),
        ics_timeout=float(sched.get("ics_timeout", 5)),
        mail_listener_enabled=bool(ml.get("enabled", True)),
        mail_listener_poll_minutes=float(ml.get("poll_minutes", 3)),
        schedule=schedule,
        config_file=path,
        rule_chain=_rule_chain(rules.get("rule_chain")),
        small_class_capacity=_nonneg(rules.get("small_class_capacity", 30), "small_class_capacity", int),
        online_keywords=_str_list(rules.get("online_keywords", ["线上", "腾讯会议", "直播"])),
        exclude_departments=_str_list(rules.get("exclude_departments")),
        after_target=_after_target(rules.get("after_target", "keep")),
        max_per_day=_nonneg(rules.get("max_per_day", 0), "max_per_day", int),
        max_per_week=_nonneg(rules.get("max_per_week", 0), "max_per_week", int),
        min_credits=_nonneg(rules.get("min_credits", 0), "min_credits"),
        free_day_min_credits_per_hour=_nonneg(rules.get("free_day_min_credits_per_hour", 0),
                                              "free_day_min_credits_per_hour"),
        confirm_keywords=_str_list(rules.get("confirm_keywords")),
    )


def _after_target(v) -> str:
    v = str(v).strip()
    if v not in AFTER_TARGET:
        raise ValueError(f"rules.after_target 只能是 keep 或 skip，收到：{v}")
    return v
