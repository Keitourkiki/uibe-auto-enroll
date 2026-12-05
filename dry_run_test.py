"""干跑自测（不联网、不报名，只在临时目录读写文件，"今天"固定为 2026-12-03）：
  ① 网页写入：非法/已过日期拦截，与已报名讲座冲突时先确认、force 后写入，Host / Content-Type 校验
  ② 邮件指令：MM-DD 年份推断与防手误，IMAP 全程 PEEK、只给命中指令的邮件标已读，写入并回信
  ③ 跨进程并发写入 temp_overrides.yaml 不丢规则
  ④ .docx 课表两步导入：解析不写盘（含周末课），确认后只写勾选的课程
  ⑤ 热加载：改 config.yaml 规则立即生效；改 timetable.yaml 立即复查已报名讲座

运行（项目根目录下）：python dry_run_test.py
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest import mock
import urllib.error
import urllib.request

from enroll import clock
from enroll.overrides import TempOverrides, parse_input

NOW = datetime(2026, 12, 3, 12, 0)
ME = "me@qq.com"


def setup(tmp: Path) -> str:
    (tmp / "timetable.yaml").write_text(
        "periods:\n  1: \"08:00-09:30\"\nclasses: []\n", encoding="utf-8")
    (tmp / "config.yaml").write_text(
        "timetable:\n  file: timetable.yaml\n  semester_start: \"2026-09-07\"\n  buffer_minutes: 15\n"
        "schedule:\n  temp_overrides_file: temp_overrides.yaml\n  enrolled_file: enrolled.json\n"
        "mail_listener:\n  enabled: true\n"
        f"notify:\n  channels: [email]\n  email:\n    user: \"{ME}\"\n    allowed_senders: [\"{ME}\"]\n",
        encoding="utf-8")
    return str(tmp / "config.yaml")


def test_web_write():
    tmp = Path(tempfile.mkdtemp())
    cfg = setup(tmp)
    # 已报名未开讲讲座：12-10 15:00-16:30（缓冲 15 分钟 => 14:45-16:45 视为冲突区）
    (tmp / "enrolled.json").write_text(json.dumps([
        {"id": "A1", "title": "已报名讲座", "start": "2026-12-10T15:00:00", "end": "2026-12-10T16:30:00"}
    ], ensure_ascii=False), encoding="utf-8")
    ov_file = tmp / "temp_overrides.yaml"
    text = lambda: ov_file.read_text(encoding="utf-8") if ov_file.exists() else ""

    from web_ui import App, make_server
    app = App(cfg)

    code, obj = app.add_override({"kind": "block", "time": "格式错误"})
    assert code == 400, (code, obj)
    code, obj = app.add_override({"kind": "block", "time": "12-01 10:00-11:00"})   # 过去 180 天内：手误
    assert code == 400 and "已过" in obj["error"], (code, obj)

    req = {"kind": "block", "time": "12-10 14:00-16:00", "reason": "突发调课"}
    code, obj = app.add_override(req)
    assert code == 409 and obj["confirm"] and "已报名讲座" in obj["conflicts"][0], (code, obj)
    assert "2026-12-10 14:00" not in text(), "未确认前不应写入"
    code, obj = app.add_override({**req, "force": True})
    assert code == 200 and obj["warnings"] and obj["item"]["time"] == "2026-12-10 14:00-16:00", (code, obj)

    code, obj = app.add_override({"kind": "block", "time": "01-05 10:00-11:00", "reason": "面试"})
    assert code == 200 and obj["item"]["time"] == "2027-01-05 10:00-11:00" and not obj["warnings"], (code, obj)
    code, obj = app.delete_override({"kind": "block", "time": "2027-01-05 10:00-11:00"})
    assert code == 200, (code, obj)
    code, obj = app.delete_override({"kind": "block", "time": "2027-01-05 10:00-11:00"})
    assert code == 400, (code, obj)
    assert "2026-12-10 14:00-16:00" in text() and "2027-01-05" not in text(), text()

    # HTTP 层：浏览器实际走的路径（端口 0 = 系统分配，Host 白名单跟随实际端口）
    server = make_server(app, 0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本机请求不走系统代理

    def call(path, body=None, headers=None):
        r = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                   data=None if body is None else body.encode("utf-8"), headers=headers or {})
        try:
            with opener.open(r, timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        payload = json.dumps({"kind": "block", "time": "12-20 10:00-11:00"})
        assert call("/api/state") == 200
        assert call("/api/state", headers={"Host": f"evil.example:{port}"}) == 403      # DNS 重绑定
        assert call("/api/overrides", payload, {"Content-Type": "text/plain"}) == 415   # 跨站表单
        assert call("/api/overrides", payload, {"Content-Type": "application/json"}) == 200
    finally:
        server.shutdown()
        server.server_close()
    print("✓ 场景1 网页写入：非法/已过→400；冲突→409 待确认，force→200+警告；省略年份正确补全；"
          "按时间删除；Host/Content-Type 校验生效")


class FakeIMAP:
    """只记录调用的假 IMAP：fetch 返回邮件头或全文，store 记录标记。"""

    def __init__(self, msgs: dict[bytes, bytes]):
        self.msgs, self.fetches, self.stores = msgs, [], []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, *a):
        pass

    def select(self, *a):
        pass

    def search(self, *a):
        return "OK", [b" ".join(self.msgs)]

    def fetch(self, num, spec):
        self.fetches.append(spec)
        raw = self.msgs[num]
        part = raw.split(b"\n\n", 1)[0] + b"\n\n" if "HEADER" in spec else raw
        return "OK", [(num + b" (BODY[] {%d}" % len(part), part), b")"]

    def store(self, num, *flags):
        self.stores.append((num, *flags))


def _mail(sender: str, subject: str, body: str, name: str = "", **headers) -> bytes:
    m = MIMEText(body, "plain", "utf-8")
    m["From"] = formataddr((name, sender)) if name else sender
    m["To"] = ME
    m["Subject"] = Header(subject, "utf-8")
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    return m.as_bytes().replace(b"\r\n", b"\n")


def test_mail_parse():
    import mail_listener
    from enroll.config import load_config

    # 年份推断：省略年份默认今年；早于今天超过 180 天算明年；过去 180 天内拒绝；写了年份的过去日期也拒绝
    assert parse_input("12-05 09:00-11:00")[0] == datetime(2026, 12, 5, 9, 0)
    assert parse_input("01-05 09:00-11:00")[0] == datetime(2027, 1, 5, 9, 0)
    assert parse_input("06-05 09:00-11:00")[0] == datetime(2027, 6, 5, 9, 0)   # 早于今天 181 天：明年
    for bad, why in (("12-01 09:00-11:00", "已过"), ("06-06 09:00-11:00", "已过"),     # 正好 180 天：仍算手误
                     ("2026-12-02 09:00-11:00", "已过"), ("02-30 09:00-11:00", "不存在")):
        try:
            parse_input(bad)
            raise AssertionError(f"应拒绝：{bad}")
        except ValueError as e:
            assert why in str(e), (bad, e)

    body = ("屏蔽 12-05 09:00-11:00 面试\n释放 2026-12-07 15:20-17:40\n屏蔽 12-01 08:00-09:00 打错的日期\n"
            "> 屏蔽 12-06 10:00-11:00 引用原文应忽略")
    subject = "Re: 屏蔽 01-05 14:00-16:30 期末考试"
    cmds = mail_listener.parse_override_commands(body, subject)
    assert cmds == [
        ("block", "01-05 14:00-16:30", "期末考试"),
        ("block", "12-05 09:00-11:00", "面试"),
        ("free", "2026-12-07 15:20-17:40", ""),
        ("block", "12-01 08:00-09:00", "打错的日期"),
    ], cmds

    tmp = Path(tempfile.mkdtemp())
    cfg = load_config(setup(tmp))
    imap = FakeIMAP({
        b"1": _mail(ME, "【二课审批】某讲座", "屏蔽 12-20 10:00-11:00", name="成长惠园自动报名", X_Auto_Enroll="1"),
        b"2": _mail("other@qq.com", "屏蔽 12-21 10:00-11:00", ""),
        b"3": _mail(ME, subject, body),
        b"4": _mail(ME, "Re:【二课审批】某讲座", "同意", In_Reply_To="<x@qq.com>"),
    })
    replies = []
    with mock.patch.object(mail_listener, "_open_imap", return_value=imap), \
         mock.patch.object(mail_listener, "_reply", side_effect=lambda *a: replies.append(a)), \
         mock.patch.object(mail_listener, "get_secret", return_value="x"):
        n = mail_listener.poll_once(cfg)

    assert n == 1, n
    assert all("PEEK" in f for f in imap.fetches), imap.fetches
    assert imap.stores == [(b"3", "+FLAGS", "\\Seen")], imap.stores   # 通知、陌生人、审批回复都保持未读
    data = (tmp / "temp_overrides.yaml").read_text(encoding="utf-8")
    for t in ("2027-01-05 14:00-16:30", "2026-12-05 09:00-11:00", "2026-12-07 15:20-17:40"):
        assert t in data, (t, data)
    for t in ("12-20", "12-21", "12-06", "2026-12-01"):
        assert t not in data, (t, data)
    _, to, _, applied, failed = replies[0]
    assert to == ME and len(applied) == 3 and "2027-01-05" in applied[0], applied
    assert len(failed) == 1 and "已过" in failed[0], failed
    print("✓ 场景2 邮件指令：年份推断与防手误正确；全程 PEEK，只有指令邮件被标已读；"
          "3 条写入、1 条已过日期回信报错")


def test_docx_import():
    from tests.test_timetable_docx import SAMPLE_DOCX
    from web_ui import App
    from enroll.config import load_config

    tmp = Path(tempfile.mkdtemp())
    app = App(setup(tmp))
    tt = tmp / "timetable.yaml"
    before = tt.read_text(encoding="utf-8")
    code, p = app.parse_docx_upload({"filename": "学生课表.docx",
                                     "data_base64": base64.b64encode(SAMPLE_DOCX).decode()})
    assert code == 200 and len(p["classes"]) == 12 and len(p["warnings"]) == 1, (code, p)
    assert any(c["weekday"] == 6 for c in p["classes"]), "周末课默认要解析出来"
    assert tt.read_text(encoding="utf-8") == before, "第一步只解析，不应写盘"

    picked = [c for c in p["classes"] if c["weekday"] < 6]   # 模拟在预览里取消勾选周末网课
    periods = {str(k): v for k, v in p["periods"].items()}  # 浏览器发来的 JSON 键是字符串
    code, obj = app.import_timetable({"periods": periods, "classes": picked})
    assert code == 200, obj
    slots = load_config(tmp / "config.yaml").timetable.slots
    assert len(slots) == len(picked) and all(s.weekday < 6 for s in slots), slots

    bad = lambda raw: app.parse_docx_upload({"filename": "x.docx", "data_base64": base64.b64encode(raw).decode()})
    assert bad(b"hello")[0] == 400
    assert bad(b"PK\x03\x04" + b"0" * (2 * 1024 * 1024))[0] == 413
    code, obj = app.import_timetable({"periods": periods, "classes": [{"name": "x", "weekday": 9, "periods": [1]}]})
    assert code == 400, obj
    print(f"✓ 场景4 课表导入：解析 {len(p['classes'])} 门（含周末）+ 1 条无法识别，解析不写盘；"
          f"只写入勾选的 {len(picked)} 门；非 docx/超 2 MB/非法星期被拒")


def test_rules_hot_reload():
    from enroll.client import MockClient
    from enroll.config import load_config
    from enroll.models import STATUS_OPEN, Activity
    from enroll.runner import Runner

    tmp = Path(tempfile.mkdtemp())
    cfg_path = Path(setup(tmp))
    (tmp / "enrolled.json").write_text(json.dumps([
        {"id": "A1", "title": "已报名讲座", "start": "2026-12-10T15:00:00", "end": "2026-12-10T16:30:00"}
    ], ensure_ascii=False), encoding="utf-8")
    cfg = load_config(cfg_path)
    runner = Runner(cfg, MockClient(cfg), reload=lambda: load_config(cfg_path))
    sent = []
    runner.notifier = type("Spy", (), {"send": lambda self, t, b: sent.append(t) or True})()

    def bump(path: Path, text: str, sec: int):
        path.write_text(text, encoding="utf-8")
        os.utime(path, (time.time() + sec,) * 2)

    bump(cfg_path, cfg_path.read_text(encoding="utf-8")
         + "rules:\n  rule_chain: [prereq, credits, start]\n  max_per_category: 99\n  max_per_day: 1\n"
           "  confirm_keywords: [选拔]\n", 5)
    runner._on_files_changed()   # 后台每个调度 TICK（30 秒）调用一次
    s = runner.strategy
    mk = lambda i, title, h: Activity(id=i, title=title, platform="通识教育平台", credits=0.2,
                                      start=datetime(2026, 12, 7, h), end=datetime(2026, 12, 7, h + 1),
                                      status=STATUS_OPEN, detail_loaded=True)
    picked = s.select([mk("1", "讲座甲", 9), mk("2", "讲座乙", 19)], [], mode=None)
    assert cfg.rule_chain == ["prereq", "credits", "start"] and len(picked) == 1, (cfg.rule_chain, picked)
    assert s.approval_reason(mk("3", "辩论队选拔赛", 14)) == "标题含需确认词“选拔”"

    bump(tmp / "timetable.yaml", 'periods:\n  4: "15:20-17:40"\nclasses:\n'
         '  - name: 临时加课\n    weekday: 4\n    periods: [4]\n    weeks: ""\n', 10)
    runner._on_files_changed()
    runner._on_files_changed()
    assert sent == ["⚠️ 已报名讲座出现时间冲突"], sent
    print("✓ 场景5 热加载：改 config.yaml 后规则链、每日上限、需确认词立即生效；"
          "改 timetable.yaml 后立即复查已报名讲座，冲突只警告一次")


def _worker(args):
    path, day, n = args
    ov = TempOverrides(Path(path))
    for i in range(n):
        ov.add("block", f"{day} {8 + i:02d}:00-{8 + i:02d}:30", "")
    return n


def test_concurrent_write():
    path = Path(tempfile.mkdtemp()) / "temp_overrides.yaml"
    base = clock.now().date() + timedelta(days=30)   # 子进程没有固定"今天"，用真实日期之后的日子
    jobs = [(str(path), (base + timedelta(days=k)).isoformat(), 10) for k in range(4)]
    with multiprocessing.Pool(4) as pool:
        total = sum(pool.map(_worker, jobs))
    got = len(TempOverrides(path).data["block"])
    assert got == total, f"并发写入丢了规则：{got}/{total}"
    print(f"✓ 场景3 跨进程并发：4 个进程同时写入 {total} 条，一条不丢")


if __name__ == "__main__":
    with mock.patch.object(clock, "now", return_value=NOW):
        test_web_write()
        test_mail_parse()
        test_docx_import()
        test_rules_hot_reload()
    test_concurrent_write()
    print("全部通过（干跑，未联网、未报名）")
