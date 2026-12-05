"""学分进度：判断一门课还有没有用（"分够了自动停止"）。

学分统计页只算已结课并给分的课程，所以进度 = 已修学分 + 进行中已报名课程的学分（+ 本轮已选的）。
学分计入课程所属一级平台那一行及其所有上级行（如 通识教育平台 -> 校园活动类），以及"总分"。
先修课程计入"先修课程"行（-> 基础活动 -> 实践创新平台）。

顶级平台超出要求的部分按计入"选修学分"估算。一门课在以下情况都算"有用"：
  它那一行或任一上级行还没达标，或者选修学分还没达标。
全部行（含总分）都达标就是"分够了"，不再报名。
学分统计没读到、或课程平台在统计表里找不到时，不做限制。
"""
from __future__ import annotations

ELECTIVE = "选修学分"
TOTAL = "总分"
PREREQ = "先修课程"


class CreditTracker:
    __slots__ = ("rows", "_elective_base", "_overflow0")

    def __init__(self, report: dict):
        # 平台名 -> [要求, 进度, 上级]
        self.rows = {n: [p.required, p.earned, p.parent] for n, p in report.items()}
        self._elective_base = self.rows[ELECTIVE][1] if ELECTIVE in self.rows else 0.0
        self._overflow0 = self._overflow()

    @property
    def loaded(self) -> bool:
        return bool(self.rows)

    def chain(self, row: str) -> list[str]:
        out = []
        while row and row in self.rows and row not in out:
            out.append(row)
            row = self.rows[row][2]
        return out

    def row_of(self, category: str, prereq: bool) -> str:
        return PREREQ if prereq and PREREQ in self.rows else category

    def need(self, row: str) -> float:
        if row == ELECTIVE:
            req = self.rows[ELECTIVE][0] if ELECTIVE in self.rows else 0.0
            return round(req - self.elective(), 6)
        if row not in self.rows:
            return 0.0
        req, got, _ = self.rows[row]
        return round(req - got, 6)

    def met(self, row: str) -> bool:
        return self.need(row) <= 0

    def _overflow(self) -> float:
        tops = [n for n, (req, got, parent) in self.rows.items() if not parent and n not in (ELECTIVE, TOTAL)]
        return sum(max(0.0, self.rows[n][1] - self.rows[n][0]) for n in tops)

    def elective(self) -> float:
        """选修学分估算：已修 + 进行中课程让顶级平台超出要求的部分。"""
        return self._elective_base + self._overflow() - self._overflow0

    def add(self, category: str, credits: float, prereq: bool = False):
        for r in self.chain(self.row_of(category, prereq)):
            self.rows[r][1] += credits
        if TOTAL in self.rows:
            self.rows[TOTAL][1] += credits

    def useless_reason(self, category: str, prereq: bool = False) -> str | None:
        """课程已经不能再加分时返回原因，否则 None。"""
        if not self.loaded:
            return None
        chain = self.chain(self.row_of(category, prereq))
        if not chain:
            return None          # 统计表里没有这个平台，不限制
        if any(not self.met(r) for r in chain) or not self.met(ELECTIVE):
            return None
        return f"{chain[-1]}及选修学分已够"

    @staticmethod
    def _counted(row: str) -> bool:
        """参与"分够了"判断的行。不含：总分（含志愿服务）；志愿服务（靠志愿时长，不是报名课程）；
        "原实践育人平台""原学术科研平台"等旧平台（新课程只归到"实践创新平台"，报名无法补这两行）。"""
        return row not in (TOTAL, ELECTIVE) and "志愿" not in row and not row.startswith("原")

    def all_done(self) -> bool:
        """报名能拿的学分都够了。"""
        return self.loaded and self.met(ELECTIVE) and all(self.met(r) for r in self.rows if self._counted(r))

    def todo(self) -> list[str]:
        out = [f"{n} 差{self.need(n):g}" for n in self.rows if self._counted(n) and not self.met(n)]
        if ELECTIVE in self.rows and not self.met(ELECTIVE):
            out.append(f"{ELECTIVE} 差{self.need(ELECTIVE):g}")
        return out
