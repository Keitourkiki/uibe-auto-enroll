from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import tempfile
import time as time_mod
import unittest
import unittest.mock

from enroll import clock
from enroll.client import MockClient, PlatformCredit
from enroll.config import RULE_CHAIN_DEFAULT, TimePreference, load_config
from enroll.models import STATUS_OPEN, Activity
from enroll.runner import Runner
from enroll.schedule_checker import ScheduleChecker
from enroll.strategy import ASK, Strategy
from enroll.timetable import ClassSlot, Timetable


def _cfg():
    cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
    cfg.time_preferences = [TimePreference(3, [1, 2, 3, 5])]
    cfg.timetable = Timetable(
        date(2026, 9, 7),
        [ClassSlot("课", 1, time(15, 20), time(17, 40), set())],
        timedelta(minutes=15),
    )
    # 冲突判断只用上面的测试课表，不读项目目录里个人的 timetable.yaml / temp_overrides.yaml
    cfg.schedule = ScheduleChecker(cfg.timetable, Path(tempfile.mkdtemp()) / "temp_overrides.yaml")
    cfg.prefer_keywords = ["金融"]
    cfg.max_per_category = 99
    return cfg


def _act(aid: str, title: str, plat: str, credits: float, start: datetime, hours: float, dept: str = "") -> Activity:
    return Activity(
        id=aid,
        title=title,
        platform=plat,
        credits=credits,
        start=start,
        end=start + timedelta(hours=hours),
        department=dept,
        status=STATUS_OPEN,
        detail_loaded=True,
    )


class TestPreferences(unittest.TestCase):
    def test_lecture_gap_buffer(self):
        s = Strategy(_cfg())
        a1 = _act("1", "讲座一", "通识教育平台", 0.2, datetime(2026, 11, 30, 10, 0), 1.0)
        a2_close = _act("2", "讲座二", "通识教育平台", 0.2, datetime(2026, 11, 30, 11, 10), 1.0)
        self.assertEqual(len(s.select([a1, a2_close], [])), 1)

        a2_ok = _act("2", "讲座二", "通识教育平台", 0.2, datetime(2026, 11, 30, 11, 20), 1.0)
        self.assertEqual(len(s.select([a1, a2_ok], [])), 2)

    def test_sort_efficiency_before_keyword(self):
        s = Strategy(_cfg())
        low_kw = _act("1", "金融主题讲座", "通识教育平台", 0.2, datetime(2026, 11, 30, 9, 0), 2.0)
        high = _act("2", "普通高性价比讲座", "通识教育平台", 0.2, datetime(2026, 11, 30, 9, 0), 1.0)
        ranked = s.rank([low_kw, high])
        self.assertEqual([r.activity.id for r in ranked], ["2", "1"])

        eq_kw = _act("3", "金融讲座", "通识教育平台", 0.2, datetime(2026, 11, 30, 9, 0), 1.0)
        eq_plain = _act("4", "普通讲座", "通识教育平台", 0.2, datetime(2026, 11, 30, 9, 0), 1.0)
        ranked_eq = s.rank([eq_plain, eq_kw])
        self.assertEqual([r.activity.id for r in ranked_eq], ["3", "4"])

    def test_fits_zone(self):
        tt = _cfg().timetable
        self.assertTrue(tt.fits_zone(datetime(2026, 11, 30, 14, 0), datetime(2026, 11, 30, 15, 0)))
        self.assertFalse(tt.fits_zone(datetime(2026, 11, 30, 9, 0), datetime(2026, 11, 30, 10, 0)))

    def test_prereq_approval_by_weekday(self):
        s = Strategy(_cfg())
        sat = _act("1", "先修课程：学术规范", "实践创新平台 / 先修课程", 0.1, datetime(2026, 11, 28, 10, 0), 1.0)
        thu = _act("2", "先修课程：信息检索", "实践创新平台 / 先修课程", 0.1, datetime(2026, 12, 3, 10, 0), 1.0)
        tue = _act("3", "先修课程：学术写作", "实践创新平台 / 先修课程", 0.1, datetime(2026, 12, 1, 10, 0), 1.0)
        self.assertEqual(s.approval_reason(sat), "先修课程不在直接报名时段")
        self.assertEqual(s.approval_reason(thu), "先修课程不在直接报名时段")
        self.assertIsNone(s.approval_reason(tue))

    def test_credit_targets(self):
        cfg = _cfg()
        cfg.credit_targets = {"实践创新平台": 1.0}
        s = Strategy(cfg, {"实践创新平台": PlatformCredit("实践创新平台", 4.0, 1.0, False)})
        p = s.set_progress([])
        self.assertTrue(p.met("实践创新平台"))

    def test_gap_ranks_first(self):
        report = {
            "通识教育平台": PlatformCredit("通识教育平台", 0.6, 0.6, True, "校园活动类"),
            "思想引导平台": PlatformCredit("思想引导平台", 0.4, 0.0, False, "校园活动类"),
            "校园活动类": PlatformCredit("校园活动类", 3.0, 1.0, False),
        }
        s = Strategy(_cfg(), report)
        s.set_progress([])
        a_done = _act("1", "通识讲座", "通识教育平台", 0.2, datetime(2026, 11, 30, 9, 0), 1.0)
        a_gap = _act("2", "思想讲座", "思想引导平台", 0.2, datetime(2026, 11, 30, 9, 0), 1.0)
        ranked = s.rank([a_done, a_gap])
        self.assertEqual([r.activity.id for r in ranked], ["2", "1"])

    def test_evaluation_reminders_day1_and_day5(self):
        cfg = _cfg()
        tmp = Path(tempfile.mkdtemp())
        cfg.state_file = tmp / "state.json"
        cfg.approvals_file = tmp / "approvals.json"

        class EvalClient(MockClient):
            def __init__(self, c, rows):
                super().__init__(c)
                self._rows = rows

            def list_pending_evaluation(self):
                return list(self._rows)

        now = clock.now()
        rows = [
            ("第0天课程", "b0", now),
            ("第1天课程", "b1", now - timedelta(days=1)),
            ("第5天课程", "b5", now - timedelta(days=5)),
            ("第7天过期", "b7", now - timedelta(days=7)),
        ]
        class SpyNotifier:
            def send(self, title, body):
                sent.append((title, body))
                return True

        runner = Runner(cfg, EvalClient(cfg, rows))
        sent = []
        runner.notifier = SpyNotifier()
        runner._remind_evaluations()
        self.assertEqual(len(sent), 1)
        self.assertIn("2 门", sent[0][0])
        self.assertIn("第1天课程", sent[0][1])
        self.assertIn("第5天课程", sent[0][1])
        self.assertNotIn("第0天课程", sent[0][1])
        self.assertNotIn("第7天过期", sent[0][1])
        runner._remind_evaluations()
        self.assertEqual(len(sent), 1)


class TestApprovalReminder(unittest.TestCase):
    """新发布的课程已临近报名开放时，首次审批邮件后不应紧接着再发一封“审批提醒”。"""

    def _runner(self):
        cfg = _cfg()
        cfg.remind_before_minutes = 120
        cfg.offline_start = cfg.offline_end = None
        tmp = Path(tempfile.mkdtemp())
        cfg.state_file = tmp / "state.json"
        cfg.approvals_file = tmp / "approvals.json"
        runner = Runner(cfg, MockClient(cfg))
        sent: list[str] = []

        class SpyNotifier:
            def send(self, title, body):
                sent.append(title)
                return True

        runner.notifier = SpyNotifier()
        cfg.notify.channels = []   # 不在批量发送之间 sleep
        return runner, sent

    def _thu_lecture(self):
        a = _act("dRONqEBhGoU", "金院投教大讲堂", "国际培养平台 / 国际文化", 0.2,
                 datetime(2026, 12, 3, 14, 0), 1.5)
        a.signup_start = datetime(2026, 12, 2, 12, 0)
        a.signup_end = datetime(2026, 12, 3, 13, 30)
        return a

    def _at(self, t: datetime):
        return unittest.mock.patch.object(clock, "now", return_value=t)

    def test_no_duplicate_when_first_notice_inside_window(self):
        runner, sent = self._runner()
        a = self._thu_lecture()
        with self._at(datetime(2026, 12, 2, 10, 32, 10)):
            runner._request_approvals([a], [])
            runner._remind()
        self.assertEqual(sent, ["【二课审批】金院投教大讲堂"])
        with self._at(datetime(2026, 12, 2, 11, 59)):   # 同一开放时刻的提醒时段内，不再提醒
            runner._remind()
        self.assertEqual(len(sent), 1)
        with self._at(datetime(2026, 12, 3, 11, 31)):   # 临近报名截止：首次通知没覆盖，提醒一次
            runner._remind()
            runner._remind()
        self.assertEqual(sent[1:], ["【二课审批提醒】金院投教大讲堂"])

    def test_reminder_when_first_notice_was_early(self):
        runner, sent = self._runner()
        a = self._thu_lecture()
        with self._at(datetime(2026, 12, 1, 20, 0)):
            runner._request_approvals([a], [])
            runner._remind()
        self.assertEqual(sent, ["【二课审批】金院投教大讲堂"])
        with self._at(datetime(2026, 12, 2, 10, 1)):
            runner._remind()
            runner._remind()
        self.assertEqual(sent[1:], ["【二课审批提醒】金院投教大讲堂"])

    def test_no_reminder_before_first_notice_succeeds(self):
        runner, sent = self._runner()
        a = self._thu_lecture()
        runner.notifier.send = lambda title, body: False   # 首次通知发送失败
        with self._at(datetime(2026, 12, 2, 10, 32)):
            runner._request_approvals([a], [])
            runner._remind()
        self.assertNotIn("notified", runner.approvals.data[a.id])
        self.assertNotIn("reminded", runner.approvals.data[a.id])


class TestDaemonLiveUpdates(unittest.TestCase):
    def test_hot_reload_keeps_cli_and_survives_broken_config(self):
        tmp = Path(tempfile.mkdtemp())
        cfg_path = tmp / "config.yaml"
        src = (Path(__file__).resolve().parent.parent / "config.example.yaml").read_text(encoding="utf-8")
        cfg_path.write_text(src, encoding="utf-8")

        def reload():
            c = load_config(cfg_path)
            c.dry_run = False      # 模拟 --live
            return c

        cfg = reload()
        runner = Runner(cfg, MockClient(cfg), reload=reload)

        def edit(text, bump):
            cfg_path.write_text(text, encoding="utf-8")
            os.utime(cfg_path, (time_mod.time() + bump,) * 2)

        edited = src.replace("priority: 3", "priority: 7", 1)
        edit(edited, 5)
        runner._maybe_reload_config()
        self.assertIs(runner.cfg, cfg)
        self.assertEqual(cfg.time_preferences[0].priority, 7)
        self.assertFalse(cfg.dry_run)

        edit(edited.replace("priority: 7", "priority: abc", 1), 10)
        runner._maybe_reload_config()   # 写错了：沿用旧配置，不抛异常
        self.assertEqual(cfg.time_preferences[0].priority, 7)

    def test_new_block_alerts_enrolled_lecture_once(self):
        from enroll.overrides import TempOverrides
        from enroll.schedule_checker import ScheduleChecker
        cfg = _cfg()
        tmp = Path(tempfile.mkdtemp())
        cfg.state_file = tmp / "state.json"
        cfg.approvals_file = tmp / "approvals.json"
        cfg.enrolled_file = tmp / "enrolled.json"
        cfg.schedule = ScheduleChecker(cfg.timetable, tmp / "temp_overrides.yaml")
        cfg.enrolled_file.write_text(
            '[{"id": "A1", "title": "已报名讲座", "start": "2026-12-10T15:00:00", "end": "2026-12-10T16:30:00"}]',
            encoding="utf-8")
        runner = Runner(cfg, MockClient(cfg))
        sent = []
        runner.notifier = type("Spy", (), {"send": lambda self, t, b: sent.append(t) or True})()
        with unittest.mock.patch.object(clock, "now", return_value=datetime(2026, 12, 3, 12, 0)):
            runner._check_enrolled_conflicts()
            self.assertEqual(sent, [])
            TempOverrides(tmp / "temp_overrides.yaml").add("block", "12-10 14:00-15:00", "调课")
            runner._check_enrolled_conflicts()
            runner._check_enrolled_conflicts()
        self.assertEqual(sent, ["⚠️ 已报名讲座出现时间冲突"])

    def _daemon(self, extra_config: str = ""):
        tmp = Path(tempfile.mkdtemp())
        cfg_path = tmp / "config.yaml"
        cfg_path.write_text("timetable:\n  file: timetable.yaml\n" + extra_config, encoding="utf-8")
        (tmp / "enrolled.json").write_text(
            '[{"id": "A1", "title": "已报名讲座", "start": "2026-12-10T15:00:00", "end": "2026-12-10T16:30:00"}]',
            encoding="utf-8")
        cfg = load_config(cfg_path)
        runner = Runner(cfg, MockClient(cfg), reload=lambda: load_config(cfg_path))
        sent = []
        runner.notifier = type("Spy", (), {"send": lambda self, t, b: sent.append(t) or True})()
        return tmp, cfg_path, runner, sent

    def _bump(self, path: Path, text: str, sec: int):
        path.write_text(text, encoding="utf-8")
        os.utime(path, (time_mod.time() + sec,) * 2)

    def test_timetable_change_triggers_conflict_recheck(self):
        tmp, _, runner, sent = self._daemon()
        with unittest.mock.patch.object(clock, "now", return_value=datetime(2026, 12, 3, 12, 0)):
            runner._on_files_changed()
            self.assertEqual(sent, [])
            self._bump(tmp / "timetable.yaml", 'periods:\n  4: "15:20-17:40"\nclasses:\n'
                       '  - name: 临时加课\n    weekday: 4\n    periods: [4]\n    weeks: ""\n', 5)
            runner._on_files_changed()   # 后台每个 TICK 都会调用：热加载课表并复查已报名讲座
            runner._on_files_changed()
        self.assertEqual(sent, ["⚠️ 已报名讲座出现时间冲突"])
        self.assertEqual(runner.cfg.timetable.slots[0].name, "临时加课")

    def test_hot_reload_applies_new_rules(self):
        _, cfg_path, runner, _ = self._daemon()
        self.assertEqual(runner.strategy.cfg.rule_chain[0], "prereq")
        self._bump(cfg_path, "timetable:\n  file: timetable.yaml\nrules:\n  rule_chain: [credits, start]\n"
                   "  max_per_day: 1\n  confirm_keywords: [选拔]\n", 5)
        runner._on_files_changed()
        c = runner.strategy.cfg   # strategy 与 runner 共用同一个 cfg 对象
        self.assertEqual((c.rule_chain, c.max_per_day, c.confirm_keywords), (["credits", "start"], 1, ["选拔"]))


def _legacy_key(s):
    """旧版写死的排序键，默认规则链必须与它逐项一致。"""
    a = s.activity
    return (not s.forced, not s.gap, -round(a.credits_per_hour, 4), not s.preferred, not s.fit,
            -s.time_priority, -a.credits, a.start)


MON = datetime(2026, 11, 30, 9, 0)


def _mix():
    return [
        _act("1", "普通讲座", "通识教育平台", 0.2, MON, 1.0),
        _act("2", "金融讲座", "通识教育平台", 0.2, MON + timedelta(days=1), 1.0),
        _act("3", "长讲座", "思想引导平台", 0.4, MON + timedelta(days=2), 2.0),
        _act("4", "先修课程：学术规范", "实践创新平台 / 先修课程", 0.1, MON + timedelta(days=4), 1.0),
        _act("5", "下午讲座", "通识教育平台", 0.2, MON.replace(hour=14), 1.0),
        _act("6", "周四讲座", "社团活动平台", 0.3, MON + timedelta(days=3), 1.5),
        _act("7", "高效讲座", "社团活动平台", 0.4, MON + timedelta(days=1, hours=5), 1.0),
    ]


class TestRuleChain(unittest.TestCase):
    def test_default_chain_matches_legacy_order(self):
        s = Strategy(_cfg())
        ranked = s.rank(_mix())
        self.assertEqual(len(ranked), 7)
        self.assertEqual([s.sort_key(x) for x in ranked], [_legacy_key(x) for x in ranked])
        self.assertEqual([x.activity.id for x in ranked], [x.activity.id for x in sorted(ranked, key=_legacy_key)])

    def test_reorder_and_disable(self):
        cfg = _cfg()
        cfg.rule_chain = ["credits", "start"]
        ids = [x.activity.id for x in Strategy(cfg).rank(_mix())]
        self.assertEqual(ids[:2], ["7", "3"])      # 0.4 分的两门在前，同分按开始时间
        self.assertEqual(ids[-1], "4")             # 关闭 prereq：先修课程按普通课程排，0.1 分垫底
        self.assertFalse(Strategy(cfg).is_forced(_mix()[3]))
        self.assertTrue(Strategy(_cfg()).is_forced(_mix()[3]))

    def test_optional_small_online_class_day(self):
        cfg = _cfg()
        a = _act("a", "普通讲座", "通识教育平台", 0.2, MON + timedelta(days=1), 1.0)
        b = _act("b", "线上讲座（腾讯会议）", "通识教育平台", 0.2, MON + timedelta(days=2), 1.0)
        c_ = _act("c", "小班讲座", "通识教育平台", 0.2, MON + timedelta(days=3), 1.0)
        c_.capacity, a.capacity = 20, 200
        order = lambda chain, acts: [x.activity.id for x in Strategy(_with(cfg, rule_chain=chain)).rank(acts)]
        self.assertEqual(order(list(RULE_CHAIN_DEFAULT), [a, b, c_]), ["a", "b", "c"])
        self.assertEqual(order(["small_class", "start"], [a, b, c_]), ["c", "a", "b"])
        self.assertEqual(order(["online", "start"], [a, b, c_]), ["b", "a", "c"])
        thu = _act("t", "周四讲座", "通识教育平台", 0.2, MON - timedelta(days=4), 1.0)   # 上周四：课表无课
        mon = _act("m", "周一讲座", "通识教育平台", 0.2, MON, 1.0)                      # 周一：课表有课
        self.assertEqual(order(["start"], [thu, mon]), ["t", "m"])
        self.assertEqual(order(["class_day", "start"], [thu, mon]), ["m", "t"])


def _with(cfg, **kw):
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class TestExtraFilters(unittest.TestCase):
    def test_blacklist_and_thresholds(self):
        cfg = _with(_cfg(), exclude_departments=["招生办"], min_credits=0.2)
        s = Strategy(cfg)
        dept = _act("d", "宣讲", "通识教育平台", 0.2, MON, 1.0, dept="本科招生办公室招生办")
        low = _act("l", "低分讲座", "通识教育平台", 0.1, MON, 1.0)
        prereq = _act("p", "先修课程：信息检索", "实践创新平台 / 先修课程", 0.1, MON, 1.0)
        self.assertEqual(s.reject_reason(dept), "排除开课部门")
        self.assertEqual(s.reject_reason(low), "学分低于门槛")
        self.assertIsNone(s.reject_reason(prereq))   # 先修课程不受筛选影响

    def test_free_day_efficiency_threshold(self):
        s = Strategy(_with(_cfg(), free_day_min_credits_per_hour=0.15))
        thu = _act("t", "周四讲座", "通识教育平台", 0.2, MON + timedelta(days=3), 1.5)   # 0.133 分/小时
        mon = _act("m", "周一讲座", "通识教育平台", 0.2, MON, 1.5)
        self.assertEqual(s.reject_reason(thu), "无课日学分效率不足")
        self.assertIsNone(s.reject_reason(mon))

    def test_after_target(self):
        report = {
            "通识教育平台": PlatformCredit("通识教育平台", 0.6, 0.6, True, "校园活动类"),
            "校园活动类": PlatformCredit("校园活动类", 3.0, 1.0, False),
        }
        a = _act("g", "通识讲座", "通识教育平台", 0.2, MON, 1.0)
        keep = Strategy(_cfg(), report)
        keep.set_progress([])
        keep.categorize(a)
        self.assertIsNone(keep.reject_reason(a))     # 默认 keep：上级平台还差，仍可报
        skip = Strategy(_with(_cfg(), after_target="skip"), report)
        skip.set_progress([])
        self.assertEqual(skip.reject_reason(a), "本平台学分已达标")
        self.assertEqual(skip.select([a], []), [])

    def test_daily_and_weekly_caps(self):
        acts = [_act(str(i), f"讲座{i}", "通识教育平台", 0.2, MON + timedelta(days=d, hours=h), 1.0)
                for i, (d, h) in enumerate([(0, 0), (0, 10), (1, 0), (2, 0), (7, 0)])]   # 周一 9:00、19:00 …
        day = Strategy(_with(_cfg(), max_per_day=1)).select(acts, [])
        self.assertEqual([x.activity.id for x in day], ["0", "2", "3", "4"])     # 周一只报一场
        week = Strategy(_with(_cfg(), max_per_week=2)).select(acts, [])
        self.assertEqual([x.activity.id for x in week], ["0", "1", "4"])         # 本周两场，下周一另算
        enrolled = [_act("e", "已报名", "社团活动平台", 0.2, MON.replace(hour=19), 1.0)]
        self.assertNotIn("0", [x.activity.id for x in Strategy(_with(_cfg(), max_per_day=1)).select(acts, enrolled)])

    def test_confirm_keywords_go_to_approval(self):
        cfg = _with(_cfg(), confirm_keywords=["选拔"])
        s = Strategy(cfg)
        a = _act("x", "辩论队选拔赛", "通识教育平台", 0.2, MON, 1.0)              # 周一本可直接报名
        p = _act("y", "先修课程：选拔说明会", "实践创新平台 / 先修课程", 0.1, MON, 1.0)
        self.assertEqual(s.approval_reason(a), "标题含需确认词“选拔”")
        self.assertEqual(s.mode_of(a), ASK)
        self.assertEqual(s.mode_of(p), ASK)                                    # 先修课程同样转审批
        cfg.approval_enabled = False
        self.assertEqual(s.reject_reason(a), "标题含需确认词，但审批未开启")


class TestRuleConfig(unittest.TestCase):
    def _load(self, rules: str):
        p = Path(tempfile.mkdtemp()) / "config.yaml"
        p.write_text("rules:\n" + rules, encoding="utf-8")
        return load_config(p)

    def test_old_config_gets_defaults(self):
        c = self._load("  max_per_category: 1\n")
        self.assertEqual(c.rule_chain, ["prereq", "gap", "efficiency", "preferred", "fit", "time_priority",
                                        "credits", "start"])
        self.assertEqual((c.after_target, c.max_per_day, c.max_per_week, c.min_credits, c.small_class_capacity),
                         ("keep", 0, 0, 0, 30))
        self.assertEqual((c.exclude_departments, c.confirm_keywords), ([], []))

    def test_chain_normalized_and_bad_values_rejected(self):
        self.assertEqual(self._load("  rule_chain: [credits, prereq, bogus]\n").rule_chain, ["prereq", "credits"])
        with self.assertRaises(ValueError):
            self._load("  after_target: maybe\n")
        with self.assertRaises(ValueError):
            self._load("  max_per_day: -1\n")


if __name__ == "__main__":
    unittest.main()
