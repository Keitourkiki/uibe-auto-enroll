"""报名优先级与选课策略。

排序规则链（rules.rule_chain，从前往后依次比较，前一条分不出高下才看下一条；不在列表里 = 关闭）：
  prereq        先修课程：标题或平台含 priority_keywords，最高优先，忽略筛选、同类上限与每日/每周上限
                （只要求"报名中"、本人学院可报、尚未报名）；关闭后按普通课程处理。有则固定第一位
  gap           所属平台学分还没达标的优先
  efficiency    学分效率 = 学分 / 投入小时（跨天活动的投入小时见 categorize）
  preferred     开课部门属于 prefer_departments 或标题含 prefer_keywords 的优先
  fit           讲座所在上午/下午/晚上，当天原本就有课的优先
  time_priority time_preferences 的权重（只影响排序；直接报名还是审批仍由 time_preferences 决定）
  credits       学分多的优先
  start         开始早的优先
  可选：small_class（报名上限 <= small_class_capacity 的小班优先）、online（标题含 online_keywords 的优先）、
       class_day（固定课表当天有课的优先，即无课日降权）
默认链 = 前 8 条，与旧版固定排序完全一致。

筛选（reject_reason，命中即不报；先修课程不受影响）：exclude_* 黑名单、学分/时长/效率门槛、
  after_target=skip 时本平台达标即不报、无课日学分效率门槛；select 里另有同类上限、时间重叠、每日/每周上限。

直接报名 / 审批（见 approval_reason）：
  - 完全落在某个 priority > 0 时段内、时长不超过 3 小时的课程直接报名
  - 其余（不在直接报名时段、跨天活动、时长超过 3 小时、与上课冲突的先修课程、标题含 confirm_keywords）
    需要审批，进入 approvals.json，审批通过后才报名
"""
from __future__ import annotations

from collections import Counter
import dataclasses
from dataclasses import dataclass

from .config import Config, TimePreference
from .credits import PREREQ, CreditTracker
from .models import Activity

TOP_PRIORITY = 10 ** 6


def _rule_matches(rule: TimePreference, act: Activity) -> bool:
    if rule.weekdays and act.start.isoweekday() not in rule.weekdays:
        return False
    d = act.start.date()
    if rule.date_from and d < rule.date_from:
        return False
    if rule.date_to and d > rule.date_to:
        return False
    if rule.start and act.start.time() < rule.start:
        return False
    if rule.end and act.end.time() > rule.end:
        return False
    return True


def time_priority(act: Activity, prefs: list[TimePreference]) -> int:
    """返回匹配规则中的最高优先级；命中任一负优先级规则则视为不可用。没有匹配返回 0。
    跨天/超长的活动没有固定上课时段，时间偏好不适用，返回 0。"""
    if act.flexible:
        return 0
    matched = [r.priority for r in prefs if _rule_matches(r, act)]
    if any(p < 0 for p in matched):
        return min(matched)
    return max(matched, default=0)


@dataclass(slots=True)
class ScoredActivity:
    activity: Activity
    time_priority: int
    forced: bool = False      # 先修课程等最高优先级课程
    preferred: bool = False   # 开课部门或标题关键词命中偏好
    gap: bool = False         # 所属平台自身仍未达标
    fit: bool = False         # 当天对应时段原本就有课
    small: bool = False       # 小班（报名上限 <= small_class_capacity）
    online: bool = False      # 标题含线上关键词
    class_day: bool = True    # 固定课表当天有课（跨天活动按有课处理，不降权）


# 规则名 -> 排序键（越小越靠前）
LEVELS = {
    "prereq": lambda s: not s.forced,
    "gap": lambda s: not s.gap,
    "efficiency": lambda s: -round(s.activity.credits_per_hour, 4),
    "preferred": lambda s: not s.preferred,
    "fit": lambda s: not s.fit,
    "time_priority": lambda s: -s.time_priority,
    "credits": lambda s: -s.activity.credits,
    "start": lambda s: s.activity.start,
    "small_class": lambda s: not s.small,
    "online": lambda s: not s.online,
    "class_day": lambda s: not s.class_day,
}


AUTO, ASK = "auto", "ask"


class Strategy:
    __slots__ = ("cfg", "platform_credits", "approval_status", "progress",
                 "cancelled_ids", "cancelled_titles")

    def __init__(self, cfg: Config, platform_credits: dict | None = None):
        self.cfg = cfg
        self.platform_credits = platform_credits or {}   # 平台名 -> PlatformCredit
        self.approval_status = lambda aid: None          # 由 Runner 注入：aid -> pending/approved/rejected/None
        self.progress = CreditTracker({})                # 学分进度，由 set_progress / select 更新
        self.cancelled_ids: set[str] = set()             # 报名成功后被手动取消的 id/title，不再报名
        self.cancelled_titles: set[str] = set()

    def set_progress(self, already: list[Activity]) -> CreditTracker:
        """学分进度 = 学分统计 + 进行中的已报名课程（already）。"""
        report = self.platform_credits if self.cfg.stop_when_enough else {}
        if report and self.cfg.credit_targets:
            report = {n: dataclasses.replace(p, required=self.cfg.credit_targets.get(n, p.required))
                      for n, p in report.items()}
        t = CreditTracker(report)
        for a in already:
            self.categorize(a)
            t.add(a.category, a.credits, self.is_prereq(a))
        self.progress = t
        return t

    def is_prereq(self, a: Activity) -> bool:
        return any(k in a.title or k in a.platform for k in self.cfg.priority_keywords)

    def is_preferred(self, a: Activity) -> bool:
        dept = a.department.strip()
        dept_ok = bool(dept) and any(d in dept for d in self.cfg.prefer_departments)
        return dept_ok or any(k in a.title for k in self.cfg.prefer_keywords)

    def fills_gap(self, a: Activity) -> bool:
        """所属平台自身是否仍有缺口（不含上级平台与自由额度）。"""
        p = self.progress
        row = p.row_of(a.category, self.is_prereq(a))
        return row in p.rows and not p.met(row)

    def class_conflict(self, a: Activity):
        """与课表/临时规则/外部日历冲突的对象；跨天活动没有固定时段，不检查。"""
        if a.flexible:
            return None
        return self.cfg.schedule.conflict(a.start, a.end)

    def confirm_hit(self, a: Activity) -> str | None:
        """标题命中的"需人工确认"关键词（如 选拔、限大三），没有返回 None。"""
        return next((k for k in self.cfg.confirm_keywords if k in a.title), None)

    def platform_met(self, a: Activity) -> bool:
        """所属平台自身已达标（credit_targets 覆盖后的要求）。"""
        p = self.progress
        row = p.row_of(a.category, self.is_prereq(a))
        return row in p.rows and p.met(row)

    def sort_key(self, s: ScoredActivity) -> tuple:
        return tuple(LEVELS[r](s) for r in self.cfg.rule_chain)

    def approval_reason(self, a: Activity) -> str | None:
        """需要审批的原因，不需要返回 None。"""
        c = self.cfg
        if not c.approval_enabled:
            return None
        if k := self.confirm_hit(a):
            return f"标题含需确认词“{k}”"
        if c.approval_max_hours and a.duration_hours > c.approval_max_hours:
            return f"时长超过{c.approval_max_hours:g}小时"
        if self.is_forced(a):
            if cls := self.class_conflict(a):
                return f"先修课程与{cls.name}冲突"
            if time_priority(a, c.time_preferences) <= 0:
                return "先修课程不在直接报名时段"
            return None
        if a.flexible:
            return "跨天活动" if c.flexible_needs_approval else None
        if time_priority(a, c.time_preferences) <= 0:
            return "不在直接报名时段"
        return None

    def needs_approval(self, a: Activity) -> bool:
        return self.approval_reason(a) is not None

    def categorize(self, a: Activity) -> Activity:
        """设置学分类型，并估算实际投入时间。"""
        c = self.cfg
        a.category = a.platform_level(c.category_level) or "未分类"
        override = next((h for k, h in c.hours_overrides.items() if k in a.title), None)
        a.flexible = a.duration_hours > c.max_session_hours
        if override is not None:
            a.cost_hours = override
        elif a.flexible:
            a.cost_hours = c.long_activity_hours
        else:
            a.cost_hours = 0.0
        return a

    def is_forced(self, a: Activity) -> bool:
        """先修课程最高优先；规则链关闭 prereq，或"先修课程"学分已够（含进行中的）后按普通课程处理。"""
        if "prereq" not in self.cfg.rule_chain or not self.is_prereq(a):
            return False
        return not (PREREQ in self.progress.rows and self.progress.met(PREREQ))

    def category_limit(self, category: str) -> int:
        return self.cfg.category_limits.get(category, self.cfg.max_per_category)

    def _college_ok(self, a: Activity) -> bool:
        return not (a.colleges and self.cfg.my_college and self.cfg.my_college.strip() not in a.colleges)

    def reject_reason(self, a: Activity, require_open: bool = True) -> str | None:
        """返回排除原因，可报名返回 None。"""
        c = self.cfg
        if require_open and not a.signup_open:
            return f"状态:{a.status}"
        if not a.detail_loaded:
            return "详情页获取失败"
        if not self._college_ok(a):
            return f"仅面向{'/'.join(a.colleges)}"
        if a.id in self.cancelled_ids or a.title in self.cancelled_titles:
            return "手动取消，不再报名"
        if not c.approval_enabled and self.confirm_hit(a):
            return "标题含需确认词，但审批未开启"
        if self.is_forced(a):
            return None
        if cls := self.class_conflict(a):
            return f"与上课冲突:{cls.name}"
        if self.approval_status(a.id) == "rejected":
            return "已被你拒绝"
        if a.is_full:
            return "已满"
        if any(k in a.title for k in c.exclude_keywords):
            return "命中排除关键词"
        if any(p in a.platform for p in c.exclude_platforms):
            return "排除平台"
        if any(d in a.department for d in c.exclude_departments):
            return "排除开课部门"
        if why := self.progress.useless_reason(a.category, self.is_prereq(a)):
            return why
        if c.after_target == "skip" and self.platform_met(a):
            return "本平台学分已达标"
        if a.credits < c.min_credits:
            return "学分低于门槛"
        if a.credits_per_hour < c.min_credits_per_hour:
            return "学分效率过低"
        if (c.free_day_min_credits_per_hour and not a.flexible
                and not c.timetable.has_class_on(a.start.date())
                and a.credits_per_hour < c.free_day_min_credits_per_hour):
            return "无课日学分效率不足"
        if c.max_duration_hours and a.hours > c.max_duration_hours:
            return "时长过长"
        if time_priority(a, c.time_preferences) < 0:
            return "不可用时段"
        return None

    def rank(self, activities: list[Activity], require_open: bool = True) -> list[ScoredActivity]:
        c = self.cfg
        out = []
        for a in activities:
            self.categorize(a)
            if self.reject_reason(a, require_open) is None:
                forced = self.is_forced(a)
                tp = TOP_PRIORITY if forced else time_priority(a, c.time_preferences)
                fit = (not a.flexible) and c.timetable.fits_zone(a.start, a.end)
                out.append(ScoredActivity(
                    a, tp, forced, self.is_preferred(a), self.fills_gap(a), fit,
                    small=0 < a.capacity <= c.small_class_capacity,
                    online=any(k in a.title for k in c.online_keywords),
                    class_day=a.flexible or c.timetable.has_class_on(a.start.date())))
        out.sort(key=self.sort_key)
        return out

    def mode_of(self, a: Activity) -> str:
        """AUTO = 可直接报名（直接报名时段内、先修课程，或已审批通过）；ASK = 需要审批。"""
        if self.needs_approval(a) and self.approval_status(a.id) != "approved":
            return ASK
        return AUTO

    def select(self, activities: list[Activity], already: list[Activity],
               require_open: bool = True, mode: str | None = AUTO) -> list[ScoredActivity]:
        """在已报名列表 already 的基础上，选出应报名的课程（按优先级排序）。"""
        progress = self.set_progress(already)
        if progress.all_done():
            return []
        if mode is not None:
            activities = [a for a in activities if self.categorize(a) and self.mode_of(a) == mode]
        c = self.cfg
        enrolled_ids = {a.id for a in already}
        enrolled_titles = {a.title for a in already}
        cat_count: dict[str, int] = {}
        for a in already:
            cat_count[a.category] = cat_count.get(a.category, 0) + 1
        # 每日/每周上限：已报名 + 本轮已选，跨天活动（MOOC 等）不计
        per_day = Counter(a.start.date() for a in already if not a.flexible)
        per_week = Counter(a.start.isocalendar()[:2] for a in already if not a.flexible)

        taken = list(already)
        picked: list[ScoredActivity] = []
        for s in self.rank(activities, require_open):
            a = s.activity
            if a.id in enrolled_ids or a.title in enrolled_titles:
                continue
            if not s.forced:
                if cat_count.get(a.category, 0) >= self.category_limit(a.category):
                    continue
                if any(a.overlaps(t, c.timetable.buffer) for t in taken):
                    continue
                if not a.flexible and (
                        (c.max_per_day and per_day[a.start.date()] >= c.max_per_day)
                        or (c.max_per_week and per_week[a.start.isocalendar()[:2]] >= c.max_per_week)):
                    continue
                if c.after_target == "skip" and self.platform_met(a):
                    continue   # 本轮前面选的课已经让本平台达标
            if progress.useless_reason(a.category, self.is_prereq(a)):
                continue   # 本轮前面选的课已经把这部分学分补够了
            picked.append(s)
            progress.add(a.category, a.credits, self.is_prereq(a))
            taken.append(a)
            cat_count[a.category] = cat_count.get(a.category, 0) + 1
            if not a.flexible:
                per_day[a.start.date()] += 1
                per_week[a.start.isocalendar()[:2]] += 1
        return picked
