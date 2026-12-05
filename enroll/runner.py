"""主流程：拉取课程 -> 补充详情 -> 计算优先级 -> 报名 / 申请审批 -> 记录与通知。

后台模式（run_forever）的调度：
  - 每 poll_interval 完整拉取一次课程信息
  - 可直接报名、或已审批通过的"即将开放"课程：在报名开始时刻抢报，
    若网站状态还没变成"报名中"，之后持续重试
  - 每 approval_poll_minutes 检查一次邮件审批；approvals.json 被修改（命令行审批）时也会立刻处理，
    有新同意的课程就立即跑一轮报名
  - 待审批课程在报名开始（或截止）前 remind_before_minutes 分钟再提醒一次
  - config.yaml / timetable.yaml / temp_overrides.yaml 有修改（网页、邮件、手动）：30 秒内热加载，
    并按 enrolled.json 复查已报名讲座；每轮扫描前也会检查一次
  - mail_listener.enabled 时每 poll_minutes 分钟顺带处理"屏蔽/释放"邮件
  - 以墙上时间分段休眠，电脑睡眠唤醒后会补上错过的任务
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta
import gc
import logging
import time

from . import clock
from .approvals import APPROVED, REJECTED, ApprovalStore
from .client import BaseClient
from .config import Config
from .jsonfile import load_json, save_json
from .models import STATUS_OPEN, STATUS_SOON, Activity
from .notify import Notifier, fetch_email_commands
from .strategy import ASK, AUTO, ScoredActivity, Strategy

log = logging.getLogger(__name__)

TICK = 30                       # 调度循环粒度（秒）
RETRY_EVERY = 15                # 报名开放后状态未更新时的重试间隔（秒）
RETRY_WINDOW = timedelta(minutes=30)
PREPARE_BEFORE = timedelta(seconds=90)   # 开放前多久做一轮准备（登录、确认目标）
SNIPE_LEAD = 3                           # 比开放时刻提前几秒开始请求（抵消对时误差）
EVAL_REMIND_DAYS = (1, 5)                # 课程结束后第几天提醒评价（7 天内须完成）


def describe(a: Activity, s: ScoredActivity | None = None) -> str:
    when = (f"{a.start:%m-%d}~{a.end:%m-%d}(跨天，按{a.hours:g}h计)" if a.flexible
            else f"{a.start:%m-%d(%a) %H:%M}-{a.end:%H:%M}")
    out = f"[{a.category}] {a.title} {when} {a.credits:g}分/{a.hours:.1f}h={a.credits_per_hour:.2f}分/h"
    if a.capacity:
        out += f" 上限{a.capacity}人"
    if a.department:
        out += f" {a.department}开课"
    if a.colleges:
        out += f" 仅{'/'.join(a.colleges)}"
    if a.status == STATUS_SOON and a.signup_start:
        out += f" 报名开始{a.signup_start:%m-%d %H:%M}"
    if s is not None:
        out += " 【先修课程·最高优先】" if s.forced else f" 时间优先级{s.time_priority}"
        if not s.forced:
            if s.gap:
                out += " 【补缺】"
            if s.preferred:
                out += " 【院系/主题优先】"
            if s.fit:
                out += " 【时段贴合】"
            if s.small:
                out += " 【小班】"
            if s.online:
                out += " 【线上】"
    return out


def _trim_working_set():
    """把空闲内存页交还给 Windows（任务管理器里的占用会降下来），失败无所谓。"""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.SetProcessWorkingSetSize(k.GetCurrentProcess(), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
    except Exception:
        pass


def _fmt(iso: str, f: str = "%m-%d %H:%M") -> str:
    return datetime.fromisoformat(iso).strftime(f) if iso else "?"


class Runner:
    __slots__ = (
        "cfg", "client", "notifier", "strategy", "approvals",
        "next_open", "_alerted", "_sent", "snipe_targets", "_sniped", "_reload", "_cfg_mtime", "_watch",
    )

    def __init__(self, cfg: Config, client: BaseClient, reload=None):
        self.cfg = cfg
        self.client = client
        self._reload = reload                    # 无参函数，返回重新加载（并套用命令行参数）后的 Config
        self._cfg_mtime = self._config_mtimes()
        self._watch = self._watched_mtimes()
        self.notifier = Notifier(cfg.notify)
        self.strategy = Strategy(cfg)
        self._reload_approvals()
        self.next_open: datetime | None = None   # 最近一门待报课程的报名开始时间
        self._alerted: set[str] = set()          # 已通知过的错误类型，恢复后清除
        self._sent: set[str] = self._load_sent() # 已发过的一次性通知（跨重启保留）
        self.snipe_targets: list[ScoredActivity] = []
        self._sniped: set[datetime] = set()      # 已抢报过的开放时刻

    def _reload_approvals(self):
        self.approvals = ApprovalStore(self.cfg.approvals_file)
        self.strategy.approval_status = self.approvals.status

    def _config_mtimes(self) -> tuple[float, ...]:
        return tuple(p.stat().st_mtime if p.exists() else 0.0
                     for p in (self.cfg.config_file, self.cfg.timetable_file))

    def _maybe_reload_config(self):
        """config.yaml / timetable.yaml 被网页或手动修改后，在下一轮扫描前热加载；新配置有误时沿用旧配置。"""
        if not self._reload:
            return
        m = self._config_mtimes()
        if m == self._cfg_mtime:
            return
        self._cfg_mtime = m
        try:
            new = self._reload()
        except Exception as e:
            log.warning("配置文件有误，沿用旧配置：%s", e)
            return
        for k in ("username", "password", "my_college"):   # 运行中输入或登录后识别到的值，新配置为空时保留
            if not getattr(new, k):
                setattr(new, k, getattr(self.cfg, k))
        for f in dataclasses.fields(new):   # 原地更新：client / strategy 持有的是同一个 cfg 对象
            setattr(self.cfg, f.name, getattr(new, f.name))
        self.notifier.cfg = self.cfg.notify
        self._reload_approvals()
        log.info("检测到配置文件修改，已重新加载")

    def _watched_mtimes(self) -> tuple:
        p = self.cfg.temp_overrides_file
        return (p.stat().st_mtime if p.exists() else 0.0, *self._config_mtimes())

    def _on_files_changed(self):
        """临时规则、config.yaml、timetable.yaml 被网页/邮件/手动修改后（每个调度 TICK 检查一次）：
        热加载配置，并按 enrolled.json 立即复查已报名讲座（不联网），新冲突发警告邮件。"""
        m = self._watched_mtimes()
        if m == self._watch:
            return
        self._watch = m
        self._maybe_reload_config()
        self._check_enrolled_conflicts()

    def _record(self, a: Activity, success: bool, msg: str):
        path = self.cfg.state_file
        history = load_json(path, [])
        history.append({
            "time": clock.now().isoformat(timespec="seconds"), "id": a.id, "title": a.title,
            "platform": a.platform, "credits": a.credits, "start": a.start.isoformat(),
            "end": a.end.isoformat(), "success": success, "msg": msg,
        })
        save_json(path, history, indent=2)

    def _fill_details(self, acts: list[Activity]):
        for a in acts:
            if a.status in (STATUS_OPEN, STATUS_SOON) and a.end > clock.now() and not a.detail_loaded:
                try:
                    self.client.fill_detail(a)
                except Exception as e:
                    log.warning("获取详情失败 %s: %s", a.title, e)

    def _cancelled(self, enrolled: list[Activity]) -> tuple[set[str], set[str]]:
        """报名成功过但当前不在进行中 => 被手动取消，之后不再报名（含先修课程）。"""
        history = load_json(self.cfg.state_file, [])
        ok_ids = {r.get("id") for r in history if r.get("success")}
        ok_titles = {r.get("title") for r in history if r.get("success")}
        cur_ids = {a.id for a in enrolled}
        cur_titles = {a.title for a in enrolled}
        return ok_ids - cur_ids, ok_titles - cur_titles

    def _inspect_enrolled_conflicts(self, enrolled: list[Activity]):
        """已报名且尚未开讲的讲座：临时规则/.ics 更新若引发新冲突，立即发警告。
        同时把"已报名未开讲"快照写到 enrolled.json 供网页端做写入冲突拦截。"""
        now = clock.now()
        not_started = [a for a in enrolled if not a.flexible and a.start > now]
        save_json(self.cfg.enrolled_file,
                  [{"id": a.id, "title": a.title, "start": a.start.isoformat(), "end": a.end.isoformat()}
                   for a in not_started])
        self._check_enrolled_conflicts()

    def _check_enrolled_conflicts(self):
        """按 enrolled.json 快照复查（不联网），每个新冲突只警告一次。临时规则文件一变化就会调用。"""
        now = clock.now()
        for e in load_json(self.cfg.enrolled_file, []):
            st, en = datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["end"])
            if st <= now:
                continue
            conf = self.cfg.schedule.conflict(st, en)
            if not conf:
                continue
            key = f"conflict:{e['id']}:{st:%Y%m%d%H%M}"
            if key in self._sent:
                continue
            self._sent.add(key)
            self._save_sent()
            self.notifier.send("⚠️ 已报名讲座出现时间冲突",
                f"{e['title']}\n活动时间：{st:%m-%d %H:%M}-{en:%H:%M}\n"
                f"新冲突：{conf.source} {conf.name}\n"
                f"可到网页配置台调整临时规则，或手动取消该讲座。")

    # ------------------------------------------------------------ 审批

    def _approval_text(self, aid: str, e: dict) -> str:
        st = datetime.fromisoformat(e["start"])
        en = datetime.fromisoformat(e["end"])
        wk = self.cfg.timetable.week_of(st.date())
        wk_str = f"第{wk}周 " if wk is not None else ""
        wd = "一二三四五六日"[st.isoweekday() - 1]
        when = (f"{wk_str}{st:%Y-%m-%d}(周{wd}) {st:%H:%M}-{en:%H:%M}"
                if st.date() == en.date() else f"{wk_str}{st:%Y-%m-%d %H:%M} ~ {en:%Y-%m-%d %H:%M}")
        dur = max((en - st).total_seconds() / 3600, 0.25)
        lines = [
            f"课程名称：{e['title']}（ID: {aid}）",
            f"所属平台：{e['platform']}",
            f"学分与时长：{e['credits']:g}分 / {dur:g}小时",
            f"活动时间：{when}",
            f"报名时间：{_fmt(e.get('signup_start', ''))} ~ {_fmt(e.get('signup_end', ''))}",
            f"触发原因：{e.get('reason', '')}",
            f"\n电脑审批：python main.py --approve {aid}（拒绝：--reject {aid}，逐门确认：--review）",
        ]
        if self.cfg.notify.reply_approval:
            lines.append(f"邮件审批：直接回复本邮件“同意”（或“报名”/“确认”/“同意 {aid}”）即可自动报名，回复“拒绝”则取消。")
        return "\n".join(lines)

    # ------------------------------------------------------------ 关机时段

    def in_offline(self, t: datetime) -> bool:
        s, e = self.cfg.offline_start, self.cfg.offline_end
        if not s or not e:
            return False
        tt = t.time()
        return s <= tt < e if s < e else (tt >= s or tt < e)   # 支持跨午夜，如 23:00-07:00

    def offline_begin(self, t: datetime) -> datetime:
        """t 所在关机时段的开始时刻（t 必须在关机时段内）。"""
        s = self.cfg.offline_start
        begin = datetime.combine(t.date(), s)
        return begin if begin <= t else begin - timedelta(days=1)

    def deadline_for(self, t: datetime) -> datetime:
        """需要在 t 之前处理的事，若 t 落在关机时段，要提前到关机前。"""
        return self.offline_begin(t) if self.in_offline(t) else t

    def _warn_offline_opens(self, upcoming: list[ScoredActivity]):
        """可直接报名的课程如果在关机时段开放，提前通知一次（开机后会立即补报）。"""
        for s in upcoming:
            a = s.activity
            if a.signup_start and self.in_offline(a.signup_start) and a.signup_start > clock.now():
                key = f"offline_open:{a.id}:{a.signup_start:%Y%m%d%H%M}"
                if key not in self._sent:
                    if self.notifier.send(
                        f"⏰ 关机时段开放报名：{a.title}",
                        f"{describe(a, s)}\n报名 {a.signup_start:%m-%d %H:%M} 开放，这时电脑通常已关机。"
                        f"开机后程序会立即尝试报名，但名额可能已被报满。\n"
                        f"想确保报上，可以到时在手机微信里扫码报名或手动报名：\n"
                        f"{self.cfg.base_url}/Index/Class/view/aid/{a.id}.html"):
                        self._sent.add(key)
                        self._save_sent()

    def _load_sent(self) -> set[str]:
        p = self.cfg.state_file.with_name("notified.json")
        return set(load_json(p, []))

    def _save_sent(self):
        save_json(self.cfg.state_file.with_name("notified.json"), sorted(self._sent)[-500:])

    def _remind_evaluations(self):
        """课程结束后第 1 天与第 5 天检查待评价列表，仍待评价则发提醒。"""
        today = clock.now().date()
        due: list[tuple[str, datetime]] = []
        pending_keys: list[str] = []
        for title, book_id, end in self.client.list_pending_evaluation():
            if end is None:
                log.warning("无法确定待评价课程结束时间，跳过提醒：%s", title)
                continue
            days = (today - end.date()).days
            if days < 1 or days >= 7:
                continue
            keys = [f"eval:{book_id}:{m}" for m in EVAL_REMIND_DAYS
                    if days >= m and f"eval:{book_id}:{m}" not in self._sent]
            if keys:
                pending_keys.extend(keys)
                due.append((title, end))
        if due:
            lines = [
                f"• {title}（结束 {end:%m-%d %H:%M}，评价截止 {end + timedelta(days=7):%m-%d %H:%M}）"
                for title, end in due
            ]
            lines.append(f"\n请确认已完成签到签退，并及时评价：{self.cfg.base_url}/User/Mine/index.html?navid=2")
            if self.notifier.send(f"📝 评价提醒：{len(due)} 门课程待评价", "\n".join(lines)):
                self._sent.update(pending_keys)
                self._save_sent()

    def _send_approval_batch(self, items: list[tuple[str, dict]], prefix: str, flag_key: str) -> None:
        for i, (aid, e) in enumerate(items):
            if i and self.cfg.notify.channels:
                time.sleep(1.5)
            if self.notifier.send(f"{prefix}{e['title']}", self._approval_text(aid, e)):
                self.approvals.flag(aid, flag_key)

    def _request_approvals(self, activities, taken):
        """为需要审批的课程登记审批请求（报名中和即将开放的都提前申请），每门单独发邮件通知。"""
        cands = [a for a in activities if a.status in (STATUS_OPEN, STATUS_SOON)]
        asks = self.strategy.select(cands, taken, require_open=False, mode=ASK)
        new = {s.activity.id for s in asks
               if self.approvals.request(s.activity, self.strategy.approval_reason(s.activity) or "")}
        for s in asks:
            log.info("[%s审批·%s] %s  ID=%s", "新" if s.activity.id in new else "待",
                     self.strategy.approval_reason(s.activity), describe(s.activity, s), s.activity.id)
        unnotified = [(s.activity.id, self.approvals.data[s.activity.id])
                      for s in asks if not self.approvals.data[s.activity.id].get("notified")]
        self._send_approval_batch(unnotified, "【二课审批】", "notified")

    def _remind(self):
        """报名开始前（或已开放但临近截止）还没审批的，再单独提醒一次。
        首次通知本身就是在提醒时段内发出的（课程发布时已临近开放/截止），内容相同，不再重复提醒；
        首次通知还没发成功的也不提醒，下一轮会重发首次通知。"""
        now = clock.now()
        before = timedelta(minutes=self.cfg.remind_before_minutes)
        due = []
        for aid, e in self.approvals.pending():
            if e.get("reminded") or not e.get("notified"):
                continue
            st = datetime.fromisoformat(e["signup_start"]) if e.get("signup_start") else None
            en = datetime.fromisoformat(e["signup_end"]) if e.get("signup_end") else None
            target = st if st and st > now else (en if en and en > now else None)
            if not target:
                continue
            window = self.deadline_for(target) - before
            if now >= window and datetime.fromisoformat(e["notified"]) < window:
                due.append((aid, e))
        self._send_approval_batch(due, "【二课审批提醒】", "reminded")

    def check_email_approvals(self) -> bool:
        """处理邮件审批，有新同意的返回 True。"""
        try:
            cmds = fetch_email_commands(self.cfg.notify)
        except Exception as e:
            log.warning("检查邮件审批失败：%s", e)
            return False
        approved = False
        for action, ids in cmds:
            done = self.approvals.decide(ids, APPROVED if action == "approve" else REJECTED)
            if done:
                approved |= action == "approve"
                titles = "、".join(self.approvals.data[i]["title"] for i in done)
                self.notifier.send(f"已{'同意' if action == 'approve' else '拒绝'} {len(done)} 门", titles)
        return approved

    # ------------------------------------------------------------ 一轮

    def run_once(self) -> int:
        self.strategy.platform_credits = self.client.my_credits
        activities = self.client.list_activities()
        self._fill_details(activities)
        enrolled = self.client.list_enrolled(activities)
        for a in enrolled:
            self.strategy.categorize(a)
        self.strategy.cancelled_ids, self.strategy.cancelled_titles = self._cancelled(enrolled)
        self._inspect_enrolled_conflicts(enrolled)
        log.info("进行中的已报名课程 %d 门：%s", len(enrolled),
                 "；".join(f"[{a.category}] {a.title}" for a in enrolled) or "无")
        progress = self.strategy.set_progress(enrolled)
        if progress.loaded:
            log.info("学分进度（含进行中）还差：%s", "；".join(progress.todo()) or "无")
        try:
            self._remind_evaluations()
        except Exception as e:
            log.warning("检查待评价失败：%s", e)
        if self.cfg.stop_when_enough and progress.all_done():
            self.next_open, self.snipe_targets = None, []
            log.info("学分已够（含进行中的课程），停止报名")
            if "credits_done" not in self._sent:
                if self.notifier.send("🎓 学分已够，自动报名已停止",
                                      "按学分统计 + 进行中的已报名课程计算，各平台和选修学分都已达到要求（志愿服务除外）。\n"
                                      "程序不再报名，但会继续定时检查；如果有课程被取消或未拿到学分，会自动恢复报名。\n"
                                      "进行中的课程：\n" + "\n".join(f"  [{a.category}] {a.title} {a.credits:g}分" for a in enrolled)):
                    self._sent.add("credits_done")
                    self._save_sent()
            return 0
        if "credits_done" in self._sent:   # 之前够了，现在又不够（课程取消、没拿到学分）
            self._sent.discard("credits_done")
            self._save_sent()
            self.notifier.send("学分又不够了，恢复自动报名", "还差：" + "；".join(progress.todo()))

        picked = self.strategy.select(activities, enrolled, mode=AUTO)
        soon = [a for a in activities if a.status == STATUS_SOON]
        upcoming = self.strategy.select(soon, enrolled + [s.activity for s in picked],
                                        require_open=False, mode=AUTO)
        for s in upcoming:
            log.info("[即将开放·直接报名] %s", describe(s.activity, s))
        self._warn_offline_opens(upcoming)
        opens = [s.activity.signup_start for s in upcoming
                 if s.activity.signup_start and s.activity.signup_start > clock.now() - RETRY_WINDOW]
        self.next_open = min(opens, default=None)
        if self.cfg.approval_enabled:
            self._request_approvals(activities, enrolled + [s.activity for s in picked + upcoming])
        log.info("本轮直接报名候选 %d 门%s", len(picked),
                 f"，下次开放报名 {self.next_open:%m-%d %H:%M}" if self.next_open else "")

        self.snipe_targets = [s for s in upcoming if self.next_open and s.activity.signup_start
                              and abs(s.activity.signup_start - self.next_open) <= timedelta(minutes=1)]

        forced = [s for s in picked if s.forced]
        normal = [s for s in picked if not s.forced][: self.cfg.max_enroll_per_run]
        count = 0
        for s in forced + normal:
            if self.cfg.dry_run:
                log.info("[dry-run] 将报名: %s", describe(s.activity, s))
                continue
            r = self.client.enroll(s.activity)
            if not r.submitted and not r.success:
                log.info("跳过（未提交）：%s %s", describe(s.activity, s), r.message)
                continue
            count += self._handle_result(s, r)
            if r.submitted and not r.success and not s.forced:
                break
        return count

    def _handle_result(self, s: ScoredActivity, r, extra: str = "") -> int:
        a = s.activity
        log.info("%s %s: %s %s%s", "✔" if r.success else "✘", "报名成功" if r.success else "报名失败",
                 describe(a, s), r.message, extra)
        self._record(a, r.success, r.message)
        if r.success:
            self.notifier.send(f"✅ 报名成功：{a.title}",
                               f"{describe(a)}{extra}\n详情：{self.cfg.base_url}/Index/Class/view/aid/{a.id}.html\n"
                               f"服务器返回：{r.message}")
            return 1
        if r.submitted:
            self.notifier.send(f"❌ 报名失败：{a.title}", f"{describe(a)}{extra}\n服务器返回：{r.message}")
        return 0

    # ------------------------------------------------------------ 开放时刻抢报

    def snipe(self) -> None:
        """在开放时刻集中提交：按服务器时间对准，提前 SNIPE_LEAD 秒开始，
        每 snipe_interval 秒直接请求报名对话框，一开放就提交，不再拉课程列表。"""
        open_at = self.next_open
        targets = list(self.snipe_targets)
        if not open_at:
            return
        self._sniped.add(open_at)
        if not targets:
            return
        if self.cfg.dry_run:
            log.info("[dry-run] 将在 %s 抢报：%s", f"{open_at:%H:%M:%S}", "；".join(s.activity.title for s in targets))
            return
        try:
            offset = self.client.server_offset()
        except Exception as e:
            log.warning("读取服务器时间失败，按本机时间：%s", e)
            offset = timedelta(0)
        local_open = open_at - offset
        log.info("准备抢报 %d 门，服务器比本机快 %.1f 秒，开放时刻(本机) %s：%s", len(targets),
                 offset.total_seconds(), f"{local_open:%H:%M:%S}", "；".join(s.activity.title for s in targets))
        start = local_open - timedelta(seconds=SNIPE_LEAD)
        while (wait := (start - clock.now()).total_seconds()) > 0:
            time.sleep(min(wait, 1))

        pending, tries, seen_notice = list(targets), 0, set()
        deadline = local_open + timedelta(seconds=self.cfg.snipe_window)
        approvals_mtime = self.approvals.mtime()
        while pending and clock.now() < deadline:
            if self.approvals.mtime() != approvals_mtime:
                approvals_mtime = self.approvals.mtime()
                self._reload_approvals()
                for s in [s for s in pending if self.approvals.status(s.activity.id) == REJECTED]:
                    pending.remove(s)
                    log.info("审批已取消，不再报名：%s", s.activity.title)
            for s in list(pending):
                try:
                    r = self.client.enroll(s.activity, fast=True)
                except Exception as e:
                    if "net" not in seen_notice:
                        seen_notice.add("net")
                        log.warning("抢报请求失败，继续重试：%s", e)
                    continue
                if r.retry:
                    if r.message not in seen_notice:
                        seen_notice.add(r.message)
                        log.info("报名对话框：%s（%s），继续重试", r.message, s.activity.title)
                    continue
                pending.remove(s)
                late = (clock.now() - local_open).total_seconds()
                if r.success or r.submitted:
                    self._handle_result(s, r, f"\n（开放后 {late:.1f} 秒提交）")
                else:
                    log.info("抢报结束：%s %s（开放后 %.1f 秒）", s.activity.title, r.message, late)
                    if "名额" in r.message:
                        self.notifier.send(f"❌ 没抢到：{s.activity.title}", f"{r.message}，开放后 {late:.1f} 秒检查")
            tries += 1
            if pending:
                time.sleep(self.cfg.snipe_interval)
        if pending:
            log.warning("抢报窗口结束仍未提交：%s，改为每 %d 秒完整重试", "；".join(s.activity.title for s in pending),
                        RETRY_EVERY)
        self._sniped.add(open_at)

    def explain(self):
        """列出报名中/未开始课程及其处理方式，方便调整配置。"""
        self.strategy.platform_credits = self.client.my_credits
        acts = [a for a in self.client.list_activities() if a.end > clock.now()]
        self._fill_details(acts)
        try:
            progress = self.strategy.set_progress(self.client.list_enrolled(acts))
            if progress.loaded:
                log.info("学分进度（含进行中）还差：%s%s", "；".join(progress.todo()) or "无",
                         "，已全部够了，不会再报名" if progress.all_done() else "")
        except Exception as e:
            log.info("未读取学分进度：%s", e)
        for a in sorted(acts, key=lambda x: x.start):
            self.strategy.categorize(a)
            reason = self.strategy.reject_reason(a, require_open=False)
            if reason is None:
                if self.strategy.is_forced(a) and self.strategy.mode_of(a) != ASK:
                    reason = "先修·最高优先"
                elif self.strategy.mode_of(a) == ASK:
                    reason = f"需审批:{self.strategy.approval_reason(a)}"
                elif self.strategy.needs_approval(a):
                    reason = "已审批"
                else:
                    reason = "直接报名"
            log.info("%-14s %s  ID=%s", reason, describe(a), a.id)

    # ------------------------------------------------------------ 后台调度

    def _alert_once(self, kind: str, title: str, body: str):
        if kind not in self._alerted:
            self._alerted.add(kind)
            self.notifier.send(title, body)

    def _cycle(self, why: str):
        log.info("===== 开始一轮（%s） =====", why)
        try:
            self._maybe_reload_config()
            self.client.ensure_login()
            self.run_once()
            self._alerted.clear()
        except Exception as e:
            from .auth import LoginError
            from .client import NetworkError
            if isinstance(e, LoginError):
                log.error("登录失败：%s", e)
                self._alert_once("login", "⚠ 自动报名：登录失败", str(e))
            elif isinstance(e, NetworkError):
                log.error("无法访问成长惠园：%s", e)
                self._alert_once("network", "⚠ 自动报名：无法访问成长惠园", f"{e}\n下一轮会自动重试。")
            else:
                log.exception("本轮执行出错")
                self._alert_once("error", "⚠ 自动报名：运行出错", f"{type(e).__name__}: {e}\n详见 logs/enroll.log")
        finally:
            gc.collect()
            _trim_working_set()

    def run_forever(self):
        poll = timedelta(seconds=self.cfg.poll_interval)
        email_every = timedelta(minutes=self.cfg.notify.approval_poll_minutes)
        log.info("后台运行：每 %.1f 小时拉取课程；%s", poll.total_seconds() / 3600,
                 "dry-run（只记录不报名）" if self.cfg.dry_run else "真实报名")
        next_poll = clock.now()
        next_email = clock.now()
        next_cmd = clock.now()
        last_run = datetime.min
        approvals_mtime = self.approvals.mtime()
        self._watch = self._watched_mtimes()
        while True:
            try:
                now = clock.now()
                why = None
                if (self.next_open and self.next_open not in self._sniped
                        and self.next_open - PREPARE_BEFORE <= now < self.next_open + timedelta(seconds=self.cfg.snipe_window)):
                    planned = self.next_open
                    self._sniped.add(planned)   # 先标记：抢报中途出错也不会在同一时刻反复重入
                    self._reload_approvals()
                    self._cycle(f"{planned:%H:%M} 开放前准备")
                    if (self.next_open and (self.next_open == planned or self.next_open not in self._sniped)
                            and self.next_open - PREPARE_BEFORE - timedelta(minutes=1) <= clock.now()):
                        self.snipe()
                    last_run = clock.now()
                    continue
                if now >= next_poll:
                    why = "定时"
                elif self.next_open and now >= max(self.next_open + timedelta(seconds=1),
                                                   last_run + timedelta(seconds=RETRY_EVERY)):
                    why = f"{self.next_open:%H:%M} 开放报名"
                soon = (now + timedelta(minutes=30)).isoformat()
                urgent = any(e.get("signup_start", "") <= soon and e.get("signup_end", "9") > now.isoformat()
                             for _, e in self.approvals.pending())
                if now >= next_email or (urgent and now >= next_email - email_every + timedelta(minutes=1)):
                    next_email = now + email_every
                    if self.check_email_approvals():
                        why = why or "收到邮件审批"
                if self.cfg.mail_listener_enabled and self.cfg.notify.email_user and now >= next_cmd:
                    next_cmd = now + timedelta(minutes=self.cfg.mail_listener_poll_minutes)
                    try:
                        from mail_listener import poll_once   # 与 main.py 同目录的脚本：顺带处理屏蔽/释放邮件
                        poll_once(self.cfg)
                    except Exception as e:
                        log.warning("检查邮件指令失败：%s", e)
                self._on_files_changed()
                if self.approvals.mtime() != approvals_mtime:
                    self._reload_approvals()
                    if any(e["status"] == APPROVED and not e.get("handled") for e in self.approvals.data.values()):
                        why = why or "审批有更新"
                if why:
                    self._reload_approvals()
                    self._cycle(why)
                    for aid, e in self.approvals.data.items():
                        if e["status"] in (APPROVED, REJECTED):
                            self.approvals.flag(aid, "handled")
                    approvals_mtime = self.approvals.mtime()
                    last_run = clock.now()
                    if why == "定时":
                        next_poll = last_run + poll
                    if self.next_open and self.next_open + RETRY_WINDOW < last_run:
                        self.next_open = None
                self._remind()
                approvals_mtime = self.approvals.mtime()
            except Exception as e:
                # 调度本身出错（文件被占用、抢报中异常等）不退出进程，下一个 TICK 继续
                log.exception("调度循环出错，%d 秒后继续", TICK)
                self._alert_once("loop", "⚠ 自动报名：调度出错", f"{type(e).__name__}: {e}\n进程仍在运行，详见 logs/enroll.log")
                last_run = clock.now()
            time.sleep(TICK)
