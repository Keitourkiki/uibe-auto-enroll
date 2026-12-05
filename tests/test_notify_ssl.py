from datetime import date, datetime, timedelta
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import patch

from enroll import clock
from enroll.approvals import REJECTED, ApprovalStore
from enroll.client import MockClient
from enroll.config import TimePreference, load_config
from enroll.models import STATUS_OPEN, Activity
from enroll.notify import NotifyConfig, _open_imap, _open_smtp, fetch_email_commands, parse_commands
from enroll.runner import Runner
from enroll.timetable import Timetable


class TestNotifySSL(unittest.TestCase):
    def test_open_smtp_and_imap_bypass_tun(self):
        cfg = NotifyConfig(
            channels=["email"],
            email_user="a@qq.com",
            email_to="a@qq.com",
            reply_approval=True,
        )
        with (
            patch("enroll.notify.network.is_tun_hijacked", return_value=True),
            patch("enroll.notify.network.direct_endpoint", return_value=("198.51.100.1", "192.0.2.1")),
            patch("enroll.notify._DirectSMTP_SSL") as mock_smtp,
            patch("enroll.notify._DirectIMAP4_SSL") as mock_imap,
        ):
            self.assertIs(_open_smtp(cfg), mock_smtp.return_value)
            mock_smtp.assert_called_once_with("smtp.qq.com", 465, "198.51.100.1", "192.0.2.1", timeout=20)
            self.assertIs(_open_imap(cfg), mock_imap.return_value)
            mock_imap.assert_called_once_with("imap.qq.com", 993, "198.51.100.1", "192.0.2.1", timeout=20)

    def test_open_smtp_fallback_on_ssl_eof(self):
        cfg = NotifyConfig(channels=["email"], email_user="a@qq.com", email_to="a@qq.com")
        sentinel = object()
        with (
            patch("enroll.notify.network.is_tun_hijacked", return_value=False),
            patch("enroll.notify.smtplib.SMTP_SSL", side_effect=ssl.SSLEOFError(8, "EOF")),
            patch("enroll.notify.network.direct_endpoint", return_value=("198.51.100.1", "192.0.2.1")),
            patch("enroll.notify._DirectSMTP_SSL", return_value=sentinel),
        ):
            self.assertIs(_open_smtp(cfg), sentinel)

    def test_approval_notification_retries_after_send_failure(self):
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
        tmp = Path(tempfile.mkdtemp())
        cfg.state_file = tmp / "state.json"
        cfg.approvals_file = tmp / "approvals.json"
        cfg.time_preferences = [TimePreference(3, [1, 2, 3, 5])]
        cfg.max_per_category = 99

        act = Activity(
            id="sat1",
            title="周末讲座",
            platform="校园文化平台",
            credits=0.2,
            start=datetime(2026, 11, 28, 10, 0),
            end=datetime(2026, 11, 28, 11, 0),
            status=STATUS_OPEN,
            detail_loaded=True,
        )
        runner = Runner(cfg, MockClient(cfg))
        calls = []
        should_ok = [False]

        class ToggleNotifier:
            def send(self, title, body):
                calls.append((title, body))
                return should_ok[0]

        runner.notifier = ToggleNotifier()

        runner._request_approvals([act], [])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("notified", runner.approvals.data["sat1"])

        should_ok[0] = True
        runner._request_approvals([act], [])
        self.assertEqual(len(calls), 2)
        self.assertIn("notified", runner.approvals.data["sat1"])

        runner._request_approvals([act], [])
        self.assertEqual(len(calls), 2)

    def test_multiple_approvals_sent_as_separate_emails(self):
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
        tmp = Path(tempfile.mkdtemp())
        cfg.state_file = tmp / "state.json"
        cfg.approvals_file = tmp / "approvals.json"
        cfg.time_preferences = [TimePreference(3, [1, 2, 3, 5])]
        cfg.timetable = Timetable(date(2026, 9, 7), [])
        cfg.max_per_category = 99

        a1 = Activity(
            id="sat1", title="周六讲座甲", platform="校园文化平台", credits=0.2,
            start=datetime(2026, 11, 28, 9, 0), end=datetime(2026, 11, 28, 10, 0),
            status=STATUS_OPEN, detail_loaded=True,
        )
        a2 = Activity(
            id="sat2", title="周六讲座乙", platform="社团活动平台", credits=0.2,
            start=datetime(2026, 11, 28, 14, 0), end=datetime(2026, 11, 28, 15, 0),
            status=STATUS_OPEN, detail_loaded=True,
        )
        runner = Runner(cfg, MockClient(cfg))
        calls = []
        results = [True, False, True]

        class PartialNotifier:
            def send(self, title, body):
                calls.append((title, body))
                return results.pop(0)

        runner.notifier = PartialNotifier()
        runner._request_approvals([a1, a2], [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "【二课审批】周六讲座甲")
        self.assertIn("ID: sat1", calls[0][1])
        self.assertIn("第12周", calls[0][1])
        self.assertEqual(calls[1][0], "【二课审批】周六讲座乙")
        self.assertIn("ID: sat2", calls[1][1])
        self.assertIn("notified", runner.approvals.data["sat1"])
        self.assertNotIn("notified", runner.approvals.data["sat2"])

        runner._request_approvals([a1, a2], [])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2][0], "【二课审批】周六讲座乙")
        self.assertIn("notified", runner.approvals.data["sat2"])

    def test_parse_commands_single_course_reply(self):
        quoted_single = "报名\n\n-----原始邮件-----\n课程名称：测试（ID: uYcjWmw5nmA）"
        self.assertEqual(parse_commands(quoted_single), [("approve", ["uYcjWmw5nmA"])])

        self.assertEqual(
            parse_commands("拒绝", subject="回复: 【二课审批】周末讲座"),
            [("reject", ["title:周末讲座"])],
        )
        tmp = Path(tempfile.mkdtemp())
        store = ApprovalStore(tmp / "approvals.json")
        future = clock.now() + timedelta(days=2)
        act = Activity(
            id="sat1", title="周末讲座", platform="校园文化平台", credits=0.2,
            start=future, end=future + timedelta(hours=1),
            status=STATUS_OPEN, detail_loaded=True,
        )
        store.request(act, "不在直接报名时段")
        self.assertEqual(store.decide(["title:周末讲座"], REJECTED), ["sat1"])
        self.assertEqual(store.status("sat1"), REJECTED)

        quoted_multi = "同意\n\n-----原始邮件-----\nID: a1\nID: a2"
        self.assertEqual(parse_commands(quoted_multi, subject="Re: 需要审批：2 门课程"), [])

        notif_body = "报名时间：11-30 12:00 ~ 12-03 14:50\n触发原因：不在直接报名时段"
        self.assertEqual(parse_commands(notif_body, subject="【二课审批】测试讲座"), [])

    def test_fetch_email_skips_self_notifications(self):
        cfg = NotifyConfig(
            channels=["email"],
            email_user="a@qq.com",
            email_to="a@qq.com",
            allowed_senders=["a@qq.com"],
            reply_approval=True,
        )
        hdr1 = b"From: a@qq.com\r\nSubject: self\r\nX-Auto-Enroll: 1\r\n\r\n"
        hdr2 = b"From: a@qq.com\r\nSubject: Re: test\r\n\r\n"
        raw2 = (
            b"From: a@qq.com\r\nSubject: Re: test\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            + "同意\n\n-----原始邮件-----\nID: sat1".encode("utf-8")
        )
        fetched, stored = [], []

        class FakeIMAP:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def login(self, u, p):
                return "OK", []
            def select(self, m):
                return "OK", [b"2"]
            def search(self, cs, crit):
                return "OK", [b"1 2"]
            def fetch(self, num, part):
                fetched.append((num, part))
                if "HEADER" in part:
                    return "OK", [(b"1", hdr1 if num == b"1" else hdr2)]
                return "OK", [(b"2", raw2)]
            def store(self, num, op, flags):
                stored.append((num, op, flags))
                return "OK", []

        with (
            patch("enroll.notify._open_imap", return_value=FakeIMAP()),
            patch("enroll.notify.get_secret", return_value="pw"),
        ):
            cmds = fetch_email_commands(cfg)
        self.assertEqual(cmds, [("approve", ["sat1"])])
        self.assertNotIn((b"1", "(BODY.PEEK[])"), fetched)
        self.assertEqual(stored, [(b"2", "+FLAGS", "\\Seen")])


if __name__ == "__main__":
    unittest.main()
