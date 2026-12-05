"""报名审批队列（approvals.json）。

需要审批的课程不会自动报名，而是登记在这里等你处理：
  python main.py --pending            查看待审批
  python main.py --approve ID [ID..]  同意（之后自动报名，仍受同类型、冲突等规则约束）
  python main.py --reject ID [ID..]   拒绝（之后不再提示）
  也可以回复通知邮件"同意 ID" / "拒绝 ID" / "同意 全部"，见 notify.py
"""
from __future__ import annotations

import logging
from pathlib import Path

from . import clock
from .jsonfile import load_json, save_json
from .models import Activity

log = logging.getLogger(__name__)

PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"


def _iso(d) -> str:
    return d.isoformat() if d else ""


class ApprovalStore:
    __slots__ = ("path", "data")

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, dict] = load_json(path, {})

    def save(self):
        save_json(self.path, self.data, indent=2)

    def mtime(self) -> float:
        return self.path.stat().st_mtime if self.path.exists() else 0.0

    def status(self, aid: str) -> str | None:
        e = self.data.get(aid)
        return e["status"] if e else None

    def request(self, a: Activity, reason: str) -> bool:
        """登记审批请求，新登记返回 True（用于只通知一次）。已有记录则更新报名时间。"""
        if e := self.data.get(a.id):
            e["signup_start"], e["signup_end"] = _iso(a.signup_start), _iso(a.signup_end)
            self.save()
            return False
        self.data[a.id] = {
            "status": PENDING, "title": a.title, "platform": a.platform, "credits": a.credits,
            "start": a.start.isoformat(), "end": a.end.isoformat(), "reason": reason,
            "signup_start": _iso(a.signup_start), "signup_end": _iso(a.signup_end),
            "requested": clock.now().isoformat(timespec="seconds"),
        }
        self.save()
        return True

    def decide(self, ids: list[str], status: str) -> list[str]:
        """ids 含 "*" 时处理全部待审批；含 "title:..." 时按标题匹配待审批。"""
        expanded: list[str] = []
        pend = None
        for i in ids:
            if i == "*":
                pend = pend if pend is not None else self.pending()
                expanded.extend(k for k, _ in pend)
            elif i.startswith("title:"):
                pend = pend if pend is not None else self.pending()
                title = i[6:]
                expanded.extend(k for k, v in pend if v.get("title") == title)
            else:
                expanded.append(i)
        done = []
        for i in dict.fromkeys(expanded):
            if i in self.data:
                self.data[i]["status"] = status
                self.data[i]["decided"] = clock.now().isoformat(timespec="seconds")
                done.append(i)
            else:
                log.warning("没有这条审批：%s", i)
        self.save()
        return done

    def flag(self, aid: str, key: str) -> bool:
        """给记录打一次性标记（如 reminded），首次打上返回 True。"""
        e = self.data.get(aid)
        if not e or e.get(key):
            return False
        e[key] = clock.now().isoformat(timespec="seconds")
        self.save()
        return True

    def pending(self) -> list[tuple[str, dict]]:
        now = clock.now().isoformat()
        return sorted(((k, v) for k, v in self.data.items()
                       if v["status"] == PENDING and v["end"] > now), key=lambda kv: kv[1]["start"])
