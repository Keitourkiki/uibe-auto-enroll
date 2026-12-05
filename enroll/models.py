"""核心数据模型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import clock

STATUS_OPEN = "报名中"
STATUS_SOON = "即将开放"
STATUS_CLOSED = "报名结束"


@dataclass(slots=True)
class Activity:
    """一门课程。列表页提供基本字段，详情页（需登录）补充报名时间、上限、面向学院。"""

    id: str                     # 网址中的 aid / classid，如 4Epw2NFFa2g
    title: str
    platform: str               # 所属平台，如 "校园文化平台 / 文化艺术"
    credits: float              # 课程学分
    start: datetime             # 活动开始
    end: datetime               # 活动结束
    department: str = ""        # 开课部门
    status: str = ""            # 报名中 / 即将开放 / 报名结束
    signup_start: datetime | None = None
    signup_end: datetime | None = None
    colleges: list[str] = field(default_factory=list)  # 面向学院，空表示所有学院
    condition: str = ""         # 报名条件原文
    capacity: int = 0           # 报名上限，0 表示未知
    enrolled_count: int = 0     # 已报名人数（网站未显示，保留字段）
    apply_path: str = ""        # 报名对话框地址，如 /User/Mine/apply/classid/xxx.html
    detail_loaded: bool = False
    category: str = ""          # 学分类型，由 platform 按配置层级截取，见 Strategy
    cost_hours: float = 0.0     # 估算的实际投入小时数，由 Strategy 设置；0 表示按活动时长
    flexible: bool = False      # 跨天/超长的活动（MOOC、打卡、学分补录等），不参与时间冲突判断

    @property
    def signup_open(self) -> bool:
        if self.status:
            return self.status == STATUS_OPEN
        cur = clock.now()
        return bool(self.signup_start and self.signup_end and self.signup_start <= cur < self.signup_end)

    @property
    def duration_hours(self) -> float:
        hours = (self.end - self.start).total_seconds() / 3600
        return max(hours, 0.25)  # 防止时长异常导致除零或比值爆炸

    @property
    def hours(self) -> float:
        return self.cost_hours or self.duration_hours

    @property
    def credits_per_hour(self) -> float:
        return self.credits / max(self.hours, 0.25)

    @property
    def is_full(self) -> bool:
        return self.capacity > 0 and self.enrolled_count >= self.capacity

    def overlaps(self, other: Activity, gap: timedelta = timedelta(0)) -> bool:
        if self.flexible or other.flexible:
            return False
        return self.start < other.end + gap and other.start < self.end + gap

    def platform_level(self, level: int) -> str:
        """level=1 取一级平台（如"校园文化平台"），0 或超出层数取完整路径。"""
        parts = [p.strip() for p in self.platform.split("/") if p.strip()]
        if level <= 0 or level >= len(parts):
            return " / ".join(parts)
        return " / ".join(parts[:level])


@dataclass(slots=True)
class EnrollResult:
    activity_id: str
    success: bool
    message: str = ""
    submitted: bool = False   # False 表示报名对话框检查未通过，没有向服务器提交
    retry: bool = False       # 抢报时：还没开放（或网络失败），应继续重试
