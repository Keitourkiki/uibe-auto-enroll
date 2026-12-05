"""本地网页配置台：仅监听 127.0.0.1，标准库 http.server + 单文件原生 HTML/CSS/JS（零构建、零 CDN、完全离线）。

用法：python web_ui.py [-c config.yaml] [--port 18500]
页面从上到下：临时调课（block/free）、报名规则（规则链 + 筛选规则 + 无课日策略 + 时间优先级）、
固定课表（.docx 上传导入 + 手动增删改）、日程同步与通知（ics_urls、邮件指令开关）。
- 临时规则写 temp_overrides.yaml（enroll.overrides：跨进程锁 + 原子写入），添加/删除立即生效。新增 block 与
  "已报名未开讲"讲座（enrolled.json）冲突时先返回 409 + 冲突详情，前端确认后带 force: true 再提交即写入；
  非法/已过的日期返回 400。
- 顶栏"保存"把时间优先级、rules、ics_urls、mail_listener 写回 config.yaml（写完用 load_config 校验，失败则还原），
  课表写回 timetable.yaml；后台进程 30 秒内热加载并复查已报名讲座。
- .docx 导入两步：POST /api/timetable/parse-docx 只解析不写盘；POST /api/timetable/import 只写用户勾选的课程。
- 只接受 Host 为 127.0.0.1/localhost:<实际监听端口>、Content-Type 为 application/json 的写请求，请求体上限 3 MB。
shortcut: 改写 config.yaml 会用 mini_yaml 重写整文件、丢失其中文注释；完整注释版见 config.example.yaml。
"""
from __future__ import annotations

import argparse
import base64
import binascii
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import sys

from enroll import mini_yaml as yaml
from enroll.config import AFTER_TARGET, RULE_CHAIN_DEFAULT, RULE_CHAIN_OPTIONAL, load_config
from enroll.jsonfile import atomic_write, load_json, locked, save_yaml
from enroll.overrides import TempOverrides, parse_input
from enroll.timetable import Timetable, parse_docx, save_timetable

log = logging.getLogger(__name__)

DEFAULT_PORT = 18500           # 5000 一带常被 Windows（Hyper-V/WSL）保留，监听会报 WinError 10013
MAX_BODY = 3 * 1024 * 1024     # 请求体上限：2 MB 的 .docx 转 Base64 后约 2.7 MB
MAX_DOCX = 2 * 1024 * 1024
_PERIOD_RE = re.compile(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}")

# 网页可改的 rules 字段 -> 类型；默认值与含义在 enroll/config.py、config.example.yaml
RULE_FIELDS = {
    "rule_chain": "chain",
    "priority_keywords": "list", "prefer_departments": "list", "prefer_keywords": "list",
    "small_class_capacity": "int", "online_keywords": "list",
    "exclude_keywords": "list", "exclude_platforms": "list", "exclude_departments": "list",
    "after_target": "enum", "max_per_day": "int", "max_per_week": "int",
    "max_duration_hours": "float", "min_credits": "float", "min_credits_per_hour": "float",
    "free_day_min_credits_per_hour": "float", "confirm_keywords": "list",
}


def _ser_pref(p) -> dict:
    return {
        "name": p.name,
        "priority": p.priority,
        "weekdays": p.weekdays,
        "start": p.start.strftime("%H:%M") if p.start else "",
        "end": p.end.strftime("%H:%M") if p.end else "",
        "date_from": p.date_from.isoformat() if p.date_from else "",
        "date_to": p.date_to.isoformat() if p.date_to else "",
    }


def _norm_pref(p: dict) -> dict:
    out = {"name": str(p.get("name", "")).strip(), "priority": int(p.get("priority", 0))}
    wd = p.get("weekdays", [])
    if not isinstance(wd, list):
        wd = [x for x in str(wd).replace("，", ",").split(",") if x.strip()]
    out["weekdays"] = [int(x) for x in wd]
    for k in ("start", "end", "date_from", "date_to"):
        v = str(p.get(k, "")).strip()
        if v:
            out[k] = v
    return out


def _norm_class(c: dict) -> dict:
    periods = c.get("periods", [])
    if not isinstance(periods, list):
        periods = [x for x in str(periods).replace("，", ",").split(",") if x.strip()]
    weekday = int(c.get("weekday", 1))
    if not 1 <= weekday <= 7:
        raise ValueError(f"星期应为 1~7，收到 {weekday}")
    return {
        "name": str(c.get("name", "")).strip(),
        "weekday": weekday,
        "periods": [int(x) for x in periods],
        "weeks": str(c.get("weeks", "")).strip(),
        "place": str(c.get("place", "")).strip(),
    }


def _norm_rule(key: str, kind: str, v):
    if kind in ("list", "chain"):
        if not isinstance(v, list):
            raise ValueError(f"{key} 应为列表")
        out = [str(x).strip() for x in v if str(x).strip()]
        if kind == "chain" and (bad := [x for x in out if x not in RULE_CHAIN_DEFAULT + RULE_CHAIN_OPTIONAL]):
            raise ValueError(f"未知排序规则：{'、'.join(bad)}")
        return out
    if kind == "enum":
        if v not in AFTER_TARGET:
            raise ValueError(f"{key} 只能是 {' / '.join(AFTER_TARGET)}")
        return v
    x = int(v) if kind == "int" else float(v)
    if x < 0:
        raise ValueError(f"{key} 不能为负数")
    return x


def _check_timetable(periods: dict, classes: list[dict]):
    """用课表加载器本身校验（节次存在、时间与周次格式正确），出错抛 ValueError/KeyError。"""
    Timetable.from_config({"periods": periods, "classes": classes})


class App:
    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self.cfg = load_config(self.config_path)

    def _reload(self):
        self.cfg = load_config(self.config_path)

    def _overrides(self) -> TempOverrides:
        return TempOverrides(self.cfg.temp_overrides_file)

    def _tt_raw(self) -> dict:
        f = self.cfg.timetable_file
        return (yaml.safe_load(f.read_text(encoding="utf-8")) or {}) if f.exists() else {}

    def _periods(self) -> dict[int, str]:
        return {int(k): str(v) for k, v in (self._tt_raw().get("periods") or {}).items()}

    def _status(self) -> dict:
        """后台每轮扫描都会重写 enrolled.json，用它的修改时间当"上次扫描时间"（不碰后台的单实例锁）。"""
        p = self.cfg.enrolled_file
        last = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds") if p.exists() else ""
        return {"last_scan": last, "poll_seconds": self.cfg.poll_interval}

    def state(self) -> dict:
        self._reload()
        tt = self.cfg.timetable
        return {
            "preferences": [_ser_pref(p) for p in self.cfg.time_preferences],
            "ics_urls": self.cfg.ics_urls,
            "timetable": {
                "semester_start": tt.semester_start.isoformat() if tt.semester_start else "",
                "buffer_minutes": int(tt.buffer.total_seconds() / 60),
                "periods": self._periods(),
                "classes": self._tt_raw().get("classes") or [],
            },
            "overrides": self._overrides().data,
            "rules": {k: getattr(self.cfg, k) for k in RULE_FIELDS},
            "rule_catalog": list(RULE_CHAIN_DEFAULT + RULE_CHAIN_OPTIONAL),
            "mail_listener": {"enabled": self.cfg.mail_listener_enabled,
                              "poll_minutes": self.cfg.mail_listener_poll_minutes},
            "status": self._status(),
        }

    def save_config(self, body: dict) -> tuple[int, dict]:
        self._reload()
        try:
            prefs = [_norm_pref(p) for p in (body.get("preferences") or [])]
            rules_in = body.get("rules") or {}
            rules = {k: _norm_rule(k, kind, rules_in[k]) for k, kind in RULE_FIELDS.items() if k in rules_in}
            ml = body.get("mail_listener")
            if ml is not None and float(ml.get("poll_minutes", 3)) <= 0:
                raise ValueError("邮件检查间隔须大于 0")
            classes = [_norm_class(c) for c in (body.get("classes") or [])]
            periods = self._periods()
            _check_timetable(periods, classes)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            return 400, {"error": f"内容有误，未保存：{e}"}
        with locked(self.config_path):
            old = self.config_path.read_text(encoding="utf-8")
            data = yaml.safe_load(old) or {}
            data["time_preferences"] = prefs
            data["schedule"] = {**(data.get("schedule") or {}),
                                "ics_urls": [str(u).strip() for u in (body.get("ics_urls") or []) if str(u).strip()]}
            data["rules"] = {**(data.get("rules") or {}), **rules}
            if ml is not None:
                data["mail_listener"] = {**(data.get("mail_listener") or {}), "enabled": bool(ml.get("enabled")),
                                         "poll_minutes": float(ml.get("poll_minutes", 3))}
            save_yaml(self.config_path, data)
            try:
                load_config(self.config_path)   # 用真正的加载器校验，失败就还原，后台永远读不到坏配置
            except Exception as e:
                atomic_write(self.config_path, old)
                return 400, {"error": f"配置有误，未保存：{e}"}
        save_timetable(self.cfg.timetable_file, periods, classes)
        self._reload()
        return 200, {"ok": True, "message": "已保存，后台 30 秒内自动生效"}

    def add_override(self, body: dict) -> tuple[int, dict]:
        self._reload()
        kind = str(body.get("kind", ""))
        time_str = str(body.get("time", "")).strip()
        reason = str(body.get("reason", "")).strip()
        if kind not in ("block", "free"):
            return 400, {"error": f"规则类型应为 block/free，收到 {kind}"}
        try:
            start, end = parse_input(time_str)
        except ValueError as e:
            return 400, {"error": str(e)}
        conflicts = []
        if kind == "block":   # 与已报名讲座冲突：不堵死写入（突发调课），先让用户确认
            buf = self.cfg.timetable.buffer
            for e in load_json(self.cfg.enrolled_file, []):
                s = datetime.fromisoformat(e["start"]) - buf
                en = datetime.fromisoformat(e["end"]) + buf
                if start < en and s < end:
                    conflicts.append(f"{e['title']}（{e['start'][5:16].replace('T', ' ')}）")
        if conflicts and body.get("force") is not True:
            return 409, {"error": "该时段与已报名讲座冲突", "conflicts": conflicts, "confirm": True}
        item = self._overrides().add(kind, time_str, reason)
        return 200, {"ok": True, "item": item,
                     "warnings": [f"与已报名讲座冲突，请记得手动退课：{c}" for c in conflicts]}

    def delete_override(self, body: dict) -> tuple[int, dict]:
        self._reload()
        kind = str(body.get("kind", ""))
        time_str = body.get("time")
        if kind not in ("block", "free") or not isinstance(time_str, str):
            return 400, {"error": "参数错误"}
        try:
            self._overrides().remove(kind, time_str)
        except ValueError as e:
            return 400, {"error": str(e)}
        return 200, {"ok": True}

    def parse_docx_upload(self, body: dict) -> tuple[int, dict]:
        """第一步：只解析不写盘。"""
        if not str(body.get("filename", "")).lower().endswith(".docx"):
            return 400, {"error": "请上传 .docx 文件"}
        try:
            data = base64.b64decode(str(body.get("data_base64", "")), validate=True)
        except (binascii.Error, ValueError):
            return 400, {"error": "文件内容不是合法的 Base64"}
        if len(data) > MAX_DOCX:
            return 413, {"error": "文件超过 2 MB"}
        try:
            return 200, parse_docx(data)
        except ValueError as e:
            return 400, {"error": str(e)}

    def import_timetable(self, body: dict) -> tuple[int, dict]:
        """第二步：把用户在预览里勾选的课程覆盖写入 timetable.yaml。"""
        self._reload()
        try:
            periods = {int(k): str(v) for k, v in (body.get("periods") or {}).items()}
            if not periods or not all(_PERIOD_RE.fullmatch(v) for v in periods.values()):
                raise ValueError("节次时间应为 H:MM-H:MM")
            classes = [_norm_class(c) for c in (body.get("classes") or [])]
            _check_timetable(periods, classes)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            return 400, {"error": f"课表内容有误，未导入：{e}"}
        save_timetable(self.cfg.timetable_file, periods, classes)
        return 200, {"ok": True, "message": f"已导入 {len(classes)} 门课程到 timetable.yaml，后台 30 秒内生效",
                     "timetable": {"periods": periods, "classes": classes}}


class Handler(BaseHTTPRequestHandler):
    app: App = None          # 由 make_server 注入
    hosts: set[str] = set()  # 允许的 Host 头，按实际监听端口生成；挡住 DNS 重绑定

    def _json(self, status: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self) -> bool:
        if self.headers.get("Host", "") in self.hosts:
            return True
        self._json(403, {"error": "只接受通过 127.0.0.1 / localhost 访问"})
        return False

    def do_GET(self):
        if not self._host_ok():
            return
        if self.path == "/":
            data = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/api/state":
            self._json(200, self.app.state())
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok():
            return
        # 跨站表单只能发 text/plain 等简单类型，要求 JSON 即可挡住 CSRF（JSON 跨站请求会被浏览器预检拦下）
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._json(415, {"error": "Content-Type 须为 application/json"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= MAX_BODY:
            self.close_connection = True   # 不读请求体，直接断开
            self._json(413, {"error": "请求体过大（上限 3 MB）"})
            return
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            if not isinstance(body, dict):
                raise ValueError("应为 JSON 对象")
        except ValueError as e:
            self._json(400, {"error": f"请求体不是合法 JSON：{e}"})
            return
        routes = {
            "/api/config": self.app.save_config,
            "/api/overrides": self.app.add_override,
            "/api/overrides/delete": self.app.delete_override,
            "/api/timetable/parse-docx": self.app.parse_docx_upload,
            "/api/timetable/import": self.app.import_timetable,
        }
        if self.path not in routes:
            self._json(404, {"error": "not found"})
            return
        try:
            self._json(*routes[self.path](body))
        except Exception as e:  # 前端能读到明确报错
            log.exception("web_ui 处理失败")
            self._json(500, {"error": f"{type(e).__name__}: {e}"})

    def log_message(self, fmt, *args):
        log.info("web_ui %s", fmt % args)


def make_server(app: App, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """只监听 127.0.0.1；Host 白名单跟随实际绑定的端口（--port 0 时为系统分配的端口）。"""
    Handler.app = app
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    real = server.server_address[1]
    Handler.hosts = {f"127.0.0.1:{real}", f"localhost:{real}"}
    return server


HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>成长惠园自动报名 · 本地配置台</title>
<style>
:root{
--font-sans:"Anthropic Sans",-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",Roboto,sans-serif;
--font-mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
--surface-0:#faf9f5;--surface-1:#f4f3ee;--surface-2:#ffffff;
--text-primary:#141413;--text-secondary:#5c5b57;--text-muted:#8c8a84;
--border:rgba(20,20,19,.12);--border-strong:rgba(20,20,19,.24);--border-stronger:rgba(20,20,19,.4);
--bg-accent:rgba(217,119,87,.12);--text-accent:#c6613f;--border-accent:rgba(198,97,63,.3);
--bg-success:rgba(46,125,82,.12);--text-success:#246843;--border-success:rgba(36,104,67,.3);
--bg-warning:rgba(194,120,3,.12);--text-warning:#9a5d00;--border-warning:rgba(154,93,0,.3);
--bg-danger:rgba(201,59,59,.12);--text-danger:#b02a2a;--border-danger:rgba(176,42,42,.3);
--radius:8px;--pad-sm:.5rem;--pad-md:.75rem;--pad-lg:1rem;--pad-xl:1.5rem;
--gap-xs:.25rem;--gap-sm:.5rem;--gap-md:.75rem;--gap-lg:1rem;--gap-xl:1.5rem;
color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
--surface-0:#191918;--surface-1:#222220;--surface-2:#2b2b28;
--text-primary:#f2f1ed;--text-secondary:#a8a6a0;--text-muted:#75736e;
--border:rgba(242,241,237,.12);--border-strong:rgba(242,241,237,.24);--border-stronger:rgba(242,241,237,.4);
--bg-accent:rgba(217,119,87,.18);--text-accent:#e08263;--border-accent:rgba(224,130,99,.35);
--bg-success:rgba(68,168,114,.16);--text-success:#5ec28b;--border-success:rgba(94,194,139,.35);
--bg-warning:rgba(230,154,34,.16);--text-warning:#f0b14b;--border-warning:rgba(240,177,75,.35);
--bg-danger:rgba(229,83,83,.16);--text-danger:#f07575;--border-danger:rgba(240,117,117,.35);
color-scheme:dark}}
:root[data-theme="dark"]{
--surface-0:#191918;--surface-1:#222220;--surface-2:#2b2b28;
--text-primary:#f2f1ed;--text-secondary:#a8a6a0;--text-muted:#75736e;
--border:rgba(242,241,237,.12);--border-strong:rgba(242,241,237,.24);--border-stronger:rgba(242,241,237,.4);
--bg-accent:rgba(217,119,87,.18);--text-accent:#e08263;--border-accent:rgba(224,130,99,.35);
--bg-success:rgba(68,168,114,.16);--text-success:#5ec28b;--border-success:rgba(94,194,139,.35);
--bg-warning:rgba(230,154,34,.16);--text-warning:#f0b14b;--border-warning:rgba(240,177,75,.35);
--bg-danger:rgba(229,83,83,.16);--text-danger:#f07575;--border-danger:rgba(240,117,117,.35);
color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:var(--surface-0);color:var(--text-primary);font-family:var(--font-sans);font-size:16px;line-height:1.7;font-weight:400}
h1{font-size:22px;font-weight:500;margin:0;color:var(--text-primary)}
h2{font-size:18px;font-weight:500;margin:0 0 var(--gap-xs);color:var(--text-primary)}
h3{font-size:16px;font-weight:500;margin:var(--gap-xl) 0 var(--gap-xs);color:var(--text-primary)}
.top{position:sticky;top:0;z-index:1;background:var(--surface-0);border-bottom:.5px solid var(--border)}
.bar{max-width:880px;margin:0 auto;padding:var(--pad-md) var(--pad-lg);display:flex;align-items:center;justify-content:space-between;gap:var(--gap-md);flex-wrap:wrap}
main{max-width:880px;margin:0 auto;padding:var(--pad-lg);display:grid;gap:var(--gap-lg)}
.card{background:var(--surface-2);border:.5px solid var(--border);border-radius:12px;padding:1rem 1.25rem}
.hint{color:var(--text-secondary);font-size:14px;line-height:1.6;margin:0 0 var(--gap-sm)}
.mono{font-family:var(--font-mono);font-size:13px}
.row{display:flex;flex-wrap:wrap;gap:var(--gap-sm);align-items:center}
input,select,button{font-family:inherit;font-size:14px;height:36px;border-radius:var(--radius);border:.5px solid var(--border-strong);background:var(--surface-2);color:var(--text-primary);padding:0 var(--pad-sm)}
input.mono{font-family:var(--font-mono);font-size:13px}
input:hover,select:hover{border-color:var(--border-stronger)}
input:disabled,select:disabled{color:var(--text-muted);background:var(--surface-1);border-color:var(--border)}
input[type=checkbox],input[type=radio]{width:16px;height:16px;padding:0;margin:0;accent-color:var(--text-accent)}
button{cursor:pointer;font-weight:500;background:transparent;padding:0 var(--pad-md);white-space:nowrap}
button:hover{border-color:var(--border-stronger)}
button:disabled{cursor:default;color:var(--text-muted);border-color:var(--border)}
button.primary{background:var(--bg-accent);color:var(--text-accent);border-color:var(--border-accent)}
button.danger{color:var(--text-danger);border-color:var(--border-danger)}
button.quiet{border-color:transparent;color:var(--text-secondary)}
button.quiet:hover:not(:disabled){border-color:var(--border-strong)}
:focus-visible{outline:2px solid var(--text-accent);outline-offset:2px}
table{width:100%;border-collapse:collapse;font-size:14px;margin:var(--gap-sm) 0}
th{font-weight:500;color:var(--text-secondary);text-align:left;font-size:13px;padding:var(--gap-xs) var(--gap-sm);border-bottom:.5px solid var(--border-strong)}
td{padding:var(--gap-xs) var(--gap-sm);border-bottom:.5px solid var(--border);vertical-align:middle}
td input{width:100%}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:12px;line-height:1.2;padding:4px 8px;border-radius:6px;border:.5px solid var(--border);color:var(--text-secondary);background:var(--surface-1);font-weight:400}
.badge.ok{background:var(--bg-success);color:var(--text-success);border-color:var(--border-success)}
.badge.warn{background:var(--bg-warning);color:var(--text-warning);border-color:var(--border-warning)}
.badge.danger{background:var(--bg-danger);color:var(--text-danger);border-color:var(--border-danger)}
.badge.accent{background:var(--bg-accent);color:var(--text-accent);border-color:var(--border-accent)}
.dot{width:8px;height:8px;border-radius:50%;background:currentColor;flex:none}
.note{margin:var(--gap-sm) 0 0;font-size:14px;color:var(--text-secondary)}
.note:empty{display:none}
.note.ok{color:var(--text-success)}.note.warn{color:var(--text-warning)}.note.danger{color:var(--text-danger)}
.rule{display:grid;grid-template-columns:3rem 1fr auto;gap:var(--gap-xs) var(--gap-md);align-items:center;padding:var(--pad-sm) 0;border-bottom:.5px solid var(--border)}
.rule:last-child{border-bottom:0}
.rule .name{font-weight:500;font-size:15px}
.rule .desc{color:var(--text-secondary);font-size:13px;line-height:1.5}
.rule.off .name{color:var(--text-muted)}
.rule .params{grid-column:2 / 4;display:flex;flex-wrap:wrap;gap:var(--gap-sm)}
.rule .params label{display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--text-secondary)}
.idx{font-family:var(--font-mono);font-size:12px;color:var(--text-muted)}
.faux{background:rgba(0,0,0,.45);border-radius:12px;padding:1.5rem;display:flex;justify-content:center;margin-top:var(--gap-md)}
.faux>.card{max-width:680px;width:100%}
.drop{border:.5px solid var(--border-strong);border-radius:12px;padding:var(--pad-xl) var(--pad-lg);text-align:center;background:var(--surface-1)}
.drop.over{border-color:var(--border-accent);background:var(--bg-accent)}
ul.warn{margin:var(--gap-xs) 0;padding-left:1.25rem;color:var(--text-warning);font-size:14px}
@media (max-width:640px){.rule{grid-template-columns:2.5rem 1fr}.rule>.row:last-child{grid-column:2}}
</style>
</head>
<body>
<header class="top">
<div class="bar">
<div class="row"><h1>成长惠园自动报名</h1><span class="badge" id="status"><span class="dot"></span><span id="status-text">读取中</span></span></div>
<div class="row"><p class="note" id="note-top" role="status" style="margin:0"></p><span class="badge warn" id="dirty" hidden><span class="dot"></span>有未保存的修改</span><button type="button" id="theme" class="quiet">深色</button><button type="button" id="save" class="primary">保存</button></div>
</div>
</header>
<main>
<section class="card" aria-labelledby="h-ov">
<h2 id="h-ov">临时调课</h2>
<p class="hint">屏蔽：这段时间不报名；释放：固定课表这段时间临时停课。时间写 <span class="mono">MM-DD HH:MM-HH:MM</span>，可加年份。添加和删除立即生效，不需要点保存。</p>
<div class="row">
<select id="ov-kind" aria-label="规则类型"><option value="block">屏蔽 block</option><option value="free">释放 free</option></select>
<input id="ov-time" class="mono" placeholder="12-20 14:00-16:00" aria-label="时间" style="width:14rem">
<input id="ov-reason" placeholder="原因（可选）" aria-label="原因" style="width:12rem">
<button type="button" id="ov-add">添加</button>
</div>
<p class="note" id="note-ov" role="status"></p>
<div id="ov-confirm"></div>
<table><thead><tr><th>类型</th><th>时间</th><th>原因</th><th></th></tr></thead><tbody id="ov-body"></tbody></table>
</section>
<section class="card" aria-labelledby="h-rules">
<h2 id="h-rules">报名规则</h2>
<h3 style="margin-top:var(--gap-sm)">排序规则链</h3>
<p class="hint">从上到下依次比较，前一条分不出高下才看下一条。关闭的规则不参与排序。</p>
<div id="chain"></div>
<h3>筛选规则</h3>
<p class="hint">命中即不报，先修课程不受影响。关闭等于清空该项；需人工确认的关键词对先修课程同样生效。</p>
<div id="filters"></div>
<h3>无课日策略</h3>
<p class="hint">固定课表里全天无课的日子，按教学周判断。</p>
<div class="row" id="freeday"></div>
<h3>时间优先级</h3>
<p class="hint">优先级大于 0 的时段直接报名，越大越优先；负数表示该时段不报；其余时段的讲座需要审批。星期用逗号分隔，1 是周一。</p>
<table><thead><tr><th>名称</th><th>优先级</th><th>星期</th><th>开始</th><th>结束</th><th>起始日期</th><th>结束日期</th><th></th></tr></thead><tbody id="pref-body"></tbody></table>
<button type="button" id="pref-add">添加时段</button>
</section>
<section class="card" aria-labelledby="h-tt">
<h2 id="h-tt">固定课表</h2>
<div class="drop" id="drop"><p class="hint">把教务系统导出的 .docx 课表拖到这里，解析后先预览，确认才写入</p><button type="button" id="pick">选择 .docx 文件</button><input type="file" id="file" accept=".docx" hidden></div>
<p class="note" id="note-tt" role="status"></p>
<div id="tt-preview"></div>
<p class="hint" style="margin-top:var(--gap-md)">学期第 1 周周一 <span class="mono" id="sem"></span>，赶场缓冲 <span class="mono" id="buf"></span> 分钟，在 config.yaml 的 timetable 段修改。</p>
<table><thead><tr><th>课程</th><th>星期</th><th>节次</th><th>周次</th><th>地点</th><th></th></tr></thead><tbody id="cls-body"></tbody></table>
<button type="button" id="cls-add">添加课程</button>
</section>
<section class="card" aria-labelledby="h-sync">
<h2 id="h-sync">日程同步与通知</h2>
<h3 style="margin-top:var(--gap-sm)">外部日历</h3>
<p class="hint">.ics 订阅链接作为额外冲突源，读取一次性日程和带开始时间的待办，不支持每周重复事件。</p>
<div id="ics"></div>
<button type="button" id="ics-add">添加订阅链接</button>
<h3>邮件指令</h3>
<p class="hint">给自己发“屏蔽 12-05 09:00-11:00 面试”这类邮件，后台写入临时规则并回信确认。</p>
<div class="row"><label class="row"><input type="checkbox" id="ml-on">处理屏蔽和释放邮件</label><label class="row">每<input id="ml-min" class="mono" type="number" min="1" step="1" style="width:5rem" aria-label="检查间隔（分钟）">分钟检查一次</label></div>
</section>
</main>
<script>
const $=s=>document.querySelector(s);
function h(tag,props,...kids){const e=document.createElement(tag);for(const[k,v]of Object.entries(props||{})){if(v===undefined||v===null||v===false)continue;if(k.startsWith("on"))e.addEventListener(k.slice(2),v);else if(k==="class")e.className=v;else if(k==="value")e.value=v;else if(k==="checked")e.checked=!!v;else e.setAttribute(k,v===true?"":v)}for(const c of kids.flat()){if(c===null||c===undefined||c===false)continue;e.append(c instanceof Node?c:document.createTextNode(String(c)))}return e}
const DAYS=["周一","周二","周三","周四","周五","周六","周日"];
const CHAIN={
prereq:["先修课程","标题或所属平台含关键词的课程最高优先，忽略筛选与上限；关闭后按普通课程处理",[["priority_keywords","识别关键词","list"]]],
gap:["平台学分未达标","所属平台学分还没够的优先",[]],
efficiency:["学分效率","学分除以投入小时，高的优先",[]],
preferred:["个人偏好","开课部门或标题关键词命中的优先",[["prefer_departments","开课部门","list"],["prefer_keywords","标题关键词","list"]]],
fit:["时段贴合","讲座所在的上午、下午或晚上，当天原本有课的优先",[]],
time_priority:["时间优先级","按下方时间优先级表的权重",[]],
credits:["学分多优先","",[]],
start:["开始早优先","",[]],
small_class:["小班优先","报名上限不超过设定人数的优先",[["small_class_capacity","人数上限","int"]]],
online:["线上讲座优先","标题含关键词的优先",[["online_keywords","标题关键词","list"]]],
class_day:["有课日优先","全天无课日子的讲座排后，与下方无课日策略联动",[]]};
const FILTERS=[
["exclude_keywords","排除标题关键词","list","宣讲会，招聘，仅限研究生，大四"],
["exclude_platforms","排除所属平台","list","国际培养平台"],
["exclude_departments","排除开课部门","list","某某学院"],
["max_per_day","每日最多报名（场）","int",2],
["max_per_week","每周最多报名（场）","int",5],
["max_duration_hours","最长时长（小时）","float",3],
["min_credits","最低学分","float",0.2],
["min_credits_per_hour","最低学分效率（分每小时）","float",0.1],
["confirm_keywords","需人工确认的标题关键词，命中转审批","list","选拔，限大三，自带电脑"]];
let S=null,dirty=false;const stash={};
const splitList=v=>String(v).split(/[,，、]/).map(x=>x.trim()).filter(Boolean);
const joinList=a=>(a||[]).join("，");
function touch(){dirty=true;$("#dirty").hidden=false}
function note(id,text,kind){const e=$("#note-"+id);e.textContent=text||"";e.className="note"+(kind?" "+kind:"")}
async function api(path,body){const opt=body===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)};try{const r=await fetch(path,opt);let j={};try{j=await r.json()}catch(e){}return{ok:r.ok,status:r.status,j}}catch(e){return{ok:false,status:0,j:{error:"连不上配置台，请确认 web_ui.py 仍在运行"}}}}
function pad(n){return String(n).padStart(2,"0")}
function fmt(d){return pad(d.getMonth()+1)+"-"+pad(d.getDate())+" "+pad(d.getHours())+":"+pad(d.getMinutes())}
async function load(){const r=await api("/api/state");if(!r.ok){note("top",r.j.error||"读取失败","danger");return}S=r.j;const on=S.rules.rule_chain;S.chain=[...on.map(n=>({n,on:true})),...S.rule_catalog.filter(n=>!on.includes(n)).map(n=>({n,on:false}))];const i=S.chain.findIndex(x=>x.n==="prereq");if(i>0)S.chain.unshift(...S.chain.splice(i,1));S.fon={};for(const[k,,t]of FILTERS)S.fon[k]=t==="list"?S.rules[k].length>0:S.rules[k]>0;dirty=false;$("#dirty").hidden=true;renderStatus();renderOv();renderChain();renderFilters();renderFreeDay();renderPrefs();renderClasses();renderSync()}
function renderStatus(){const b=$("#status"),t=$("#status-text"),last=S.status.last_scan;if(!last){b.className="badge danger";t.textContent="后台还没有扫描记录";return}const d=new Date(last),min=Math.max(0,Math.round((Date.now()-d)/60000)),late=min*60>S.status.poll_seconds*2+300;b.className="badge "+(late?"warn":"ok");t.textContent=(late?"后台可能未运行，上次扫描 ":"后台运行中，上次扫描 ")+fmt(d)+(min<1?"，刚刚":"，"+min+" 分钟前")}
function renderOv(){const tb=$("#ov-body");tb.replaceChildren();const rows=[...S.overrides.block.map(x=>({kind:"block",...x})),...S.overrides.free.map(x=>({kind:"free",...x}))];if(!rows.length){tb.append(h("tr",{},h("td",{colspan:"4",class:"hint"},"暂无临时规则")));return}for(const x of rows)tb.append(h("tr",{},h("td",{},h("span",{class:"badge "+(x.kind==="block"?"danger":"ok")},x.kind==="block"?"屏蔽":"释放")),h("td",{class:"mono"},x.time),h("td",{},x.reason||""),h("td",{style:"text-align:right"},h("button",{type:"button",class:"danger","aria-label":"删除 "+x.time,onclick:()=>delOv(x.kind,x.time)},"删除"))))}
async function loadOv(){const r=await api("/api/state");if(r.ok){S.overrides=r.j.overrides;renderOv()}}
async function addOv(force){$("#ov-confirm").replaceChildren();const body={kind:$("#ov-kind").value,time:$("#ov-time").value,reason:$("#ov-reason").value};if(force)body.force=true;const r=await api("/api/overrides",body);if(r.status===409&&r.j.confirm){showConfirm(r.j.conflicts);return}if(!r.ok){note("ov",r.j.error||"失败："+r.status,"danger");return}const w=r.j.warnings||[];note("ov","已添加 "+r.j.item.time+(w.length?"。"+w.join("；"):""),w.length?"warn":"ok");$("#ov-time").value="";$("#ov-reason").value="";loadOv()}
function showConfirm(list){const close=()=>{$("#ov-confirm").replaceChildren();note("ov","已取消，未写入","warn")};const yes=h("button",{type:"button",class:"primary",onclick:()=>addOv(true)},"仍要写入，稍后手动退课");const box=h("div",{class:"faux"},h("div",{class:"card",role:"alertdialog","aria-labelledby":"cf-t",onkeydown:e=>{if(e.key==="Escape")close()}},h("h3",{id:"cf-t",style:"margin-top:0"},"已与已报名讲座冲突"),h("ul",{class:"warn"},list.map(c=>h("li",{},c))),h("p",{class:"hint"},"写入后这段时间不再报名，但已报上的讲座不会自动退课。是否仍要写入？"),h("div",{class:"row"},yes,h("button",{type:"button",onclick:close},"取消"))));$("#ov-confirm").replaceChildren(box);box.scrollIntoView({behavior:"smooth",block:"center"});yes.focus({preventScroll:true})}
async function delOv(kind,time){const r=await api("/api/overrides/delete",{kind,time});note("ov",r.ok?"已删除 "+time:(r.j.error||"删除失败"),r.ok?"ok":"danger");loadOv()}
function listOrNum(t,v){return t==="list"?joinList(v):String(v)}
function readVal(t,v){return t==="list"?splitList(v):(Number(v)||0)}
function paramInput(k,label,t,disabled){return h("label",{},label,h("input",{class:t==="list"?null:"mono",type:t==="list"?"text":"number",min:t==="list"?null:"0",step:t==="int"?"1":"0.05",value:listOrNum(t,S.rules[k]),disabled,style:t==="list"?"width:18rem":"width:7rem",onchange:e=>{S.rules[k]=readVal(t,e.target.value);touch()}}))}
function move(i,d){const j=i+d;if(j<1||j>=S.chain.length)return;[S.chain[i],S.chain[j]]=[S.chain[j],S.chain[i]];touch();renderChain()}
function renderChain(){const box=$("#chain");box.replaceChildren();const n=S.chain.length;let k=0;S.chain.forEach((it,i)=>{const[label,desc,params]=CHAIN[it.n]||[it.n,"",[]];const pinned=it.n==="prereq";if(it.on)k++;const cb=h("input",{type:"checkbox",checked:it.on,"aria-label":"启用 "+label,onchange:e=>{it.on=e.target.checked;if(it.n==="class_day"&&it.on)S.rules.free_day_min_credits_per_hour=0;touch();renderChain();renderFreeDay()}});box.append(h("div",{class:"rule"+(it.on?"":" off")},h("div",{class:"row"},cb,h("span",{class:"idx"},it.on?String(k):"")),h("div",{},h("div",{class:"name"},label,pinned?h("span",{class:"badge",style:"margin-left:8px"},"固定第一位"):null),desc?h("div",{class:"desc"},desc):null),h("div",{class:"row"},h("button",{type:"button",class:"quiet",disabled:pinned||i<=1,"aria-label":"上移 "+label,onclick:()=>move(i,-1)},"上移"),h("button",{type:"button",class:"quiet",disabled:pinned||i===n-1,"aria-label":"下移 "+label,onclick:()=>move(i,1)},"下移")),params.length?h("div",{class:"params"},params.map(([pk,pl,pt])=>paramInput(pk,pl,pt,!it.on))):null))})}
function renderFilters(){const box=$("#filters");box.replaceChildren();for(const[k,label,t,sample]of FILTERS){const on=S.fon[k];const cb=h("input",{type:"checkbox",checked:on,"aria-label":"启用 "+label,onchange:e=>{S.fon[k]=e.target.checked;if(e.target.checked){if(stash[k]!==undefined)S.rules[k]=stash[k];else if(t!=="list")S.rules[k]=sample}else{stash[k]=S.rules[k];S.rules[k]=t==="list"?[]:0}touch();renderFilters()}});const inp=h("input",{class:t==="list"?null:"mono",type:t==="list"?"text":"number",min:t==="list"?null:"0",step:t==="int"?"1":"0.05",placeholder:t==="list"?"如 "+sample:null,value:on?listOrNum(t,S.rules[k]):"",disabled:!on,style:t==="list"?"width:20rem;max-width:100%":"width:7rem","aria-label":label,onchange:e=>{S.rules[k]=readVal(t,e.target.value);touch()}});box.append(h("div",{class:"rule"+(on?"":" off")},h("div",{class:"row"},cb),h("div",{class:"name"},label),inp))}const sel=h("select",{"aria-label":"平台达标后",onchange:e=>{S.rules.after_target=e.target.value;touch()}},h("option",{value:"keep"},"仍可报，排在后面"),h("option",{value:"skip"},"不再报名"));sel.value=S.rules.after_target;box.append(h("div",{class:"rule"},h("div",{}),h("div",{},h("div",{class:"name"},"平台达标后"),h("div",{class:"desc"},"所属平台学分达到要求后的处理；全部达标仍会整体停止")),sel))}
function fdMode(){return S.rules.free_day_min_credits_per_hour>0?"threshold":(S.chain.find(x=>x.n==="class_day").on?"lower":"normal")}
function setFd(v){if(S.rules.free_day_min_credits_per_hour>0)stash.fd=S.rules.free_day_min_credits_per_hour;S.chain.find(x=>x.n==="class_day").on=v==="lower";S.rules.free_day_min_credits_per_hour=v==="threshold"?(stash.fd||0.15):0;touch();renderChain();renderFreeDay()}
function renderFreeDay(){const box=$("#freeday");box.replaceChildren();const m=fdMode();const opt=(v,label)=>h("label",{class:"row"},h("input",{type:"radio",name:"fd",value:v,checked:m===v,onchange:()=>setFd(v)}),label);box.append(opt("normal","正常报名"),opt("lower","降低优先级"),opt("threshold","学分效率不低于"),h("input",{type:"number",class:"mono",min:"0",step:"0.05",style:"width:7rem","aria-label":"无课日最低学分效率",disabled:m!=="threshold",value:m==="threshold"?String(S.rules.free_day_min_credits_per_hour):"",onchange:e=>{S.rules.free_day_min_credits_per_hour=Number(e.target.value)||0;touch();renderFreeDay()}}),h("span",{class:"hint",style:"margin:0"},"分每小时才报"))}
function renderPrefs(){const tb=$("#pref-body");tb.replaceChildren();S.preferences.forEach((p,i)=>{const f=(k,w,mono,num,ph)=>h("td",{},h("input",{class:mono?"mono":null,type:num?"number":"text",placeholder:ph||null,value:k==="weekdays"?(p.weekdays||[]).join(","):String(p[k]??""),style:w?"width:"+w:null,"aria-label":k,onchange:e=>{const v=e.target.value;p[k]=k==="priority"?(Number(v)||0):k==="weekdays"?v.split(/[,，\\s]+/).map(Number).filter(x=>x>=1&&x<=7):v.trim();touch()}}));tb.append(h("tr",{},f("name",""),f("priority","4.5rem",true,true),f("weekdays","7rem",true,false,"1,2,3"),f("start","5.5rem",true,false,"08:00"),f("end","5.5rem",true,false,"12:10"),f("date_from","8rem",true,false,"2026-12-01"),f("date_to","8rem",true),h("td",{},h("button",{type:"button",class:"danger",onclick:()=>{S.preferences.splice(i,1);touch();renderPrefs()}},"删除"))))})}
function renderClasses(){$("#sem").textContent=S.timetable.semester_start||"未设置";$("#buf").textContent=String(S.timetable.buffer_minutes);const tb=$("#cls-body");tb.replaceChildren();if(!S.timetable.classes.length)tb.append(h("tr",{},h("td",{colspan:"6",class:"hint"},"还没有课程，可上传 .docx 导入或手动添加")));S.timetable.classes.forEach((c,i)=>{const set=(k,v)=>{c[k]=v;touch()};const day=h("select",{"aria-label":"星期",onchange:e=>set("weekday",Number(e.target.value))},DAYS.map((d,j)=>h("option",{value:String(j+1)},d)));day.value=String(c.weekday);tb.append(h("tr",{},h("td",{},h("input",{value:c.name||"","aria-label":"课程名",onchange:e=>set("name",e.target.value.trim())})),h("td",{},day),h("td",{},h("input",{class:"mono",value:(c.periods||[]).join(","),style:"width:5rem","aria-label":"节次",onchange:e=>set("periods",e.target.value.split(/[,，\\s]+/).map(Number).filter(Boolean))})),h("td",{},h("input",{class:"mono",value:String(c.weeks??""),placeholder:"空为每周",style:"width:8rem","aria-label":"周次",onchange:e=>set("weeks",e.target.value.trim())})),h("td",{},h("input",{value:c.place||"",style:"width:7rem","aria-label":"地点",onchange:e=>set("place",e.target.value.trim())})),h("td",{style:"text-align:right"},h("button",{type:"button",class:"danger",onclick:()=>{S.timetable.classes.splice(i,1);touch();renderClasses()}},"删除"))))})}
function renderSync(){const box=$("#ics");box.replaceChildren();S.ics_urls.forEach((u,i)=>box.append(h("div",{class:"row",style:"margin-bottom:var(--gap-sm)"},h("input",{class:"mono",value:u,style:"flex:1","aria-label":"订阅链接",onchange:e=>{S.ics_urls[i]=e.target.value.trim();touch()}}),h("button",{type:"button",class:"danger",onclick:()=>{S.ics_urls.splice(i,1);touch();renderSync()}},"删除"))));if(!S.ics_urls.length)box.append(h("p",{class:"hint"},"未启用"));$("#ml-on").checked=S.mail_listener.enabled;$("#ml-min").value=String(S.mail_listener.poll_minutes)}
async function upload(file){if(!file)return;if(!/\\.docx$/i.test(file.name)){note("tt","请选择 .docx 文件","danger");return}if(file.size>2*1024*1024){note("tt","文件超过 2 MB","danger");return}note("tt","正在解析 "+file.name,"");let b64;try{b64=await new Promise((ok,err)=>{const fr=new FileReader();fr.onload=()=>ok(String(fr.result).split(",")[1]||"");fr.onerror=()=>err(fr.error);fr.readAsDataURL(file)})}catch(e){note("tt","读取文件失败","danger");return}const r=await api("/api/timetable/parse-docx",{filename:file.name,data_base64:b64});if(!r.ok){note("tt","解析失败："+(r.j.error||r.status),"danger");return}note("tt","","");preview(r.j)}
function preview(p){const picks=p.classes.map(()=>true);const go=h("button",{type:"button",class:"primary",onclick:()=>doImport(p,picks)});const sync=()=>{const n=picks.filter(Boolean).length;go.textContent="确认覆盖导入（已选 "+n+" 门）";go.disabled=!n};const close=()=>{$("#tt-preview").replaceChildren();note("tt","已取消导入，课表未改动","warn")};const rows=p.classes.map((c,i)=>h("tr",{},h("td",{},h("input",{type:"checkbox",checked:true,"aria-label":"导入 "+c.name,onchange:e=>{picks[i]=e.target.checked;sync()}})),h("td",{},c.name),h("td",{},DAYS[c.weekday-1]),h("td",{class:"mono"},c.periods.join(",")),h("td",{class:"mono"},c.weeks||"每周"),h("td",{},c.place||"")));const card=h("div",{class:"card",role:"dialog","aria-labelledby":"pv-t",onkeydown:e=>{if(e.key==="Escape")close()}},h("h3",{id:"pv-t",style:"margin-top:0"},"课表解析结果"),h("div",{class:"row"},h("span",{class:"badge accent"},p.classes.length+" 门课程"),p.warnings.length?h("span",{class:"badge warn"},p.warnings.length+" 处无法识别"):h("span",{class:"badge ok"},"全部识别")),h("p",{class:"hint mono",style:"margin-top:var(--gap-sm)"},Object.entries(p.periods).map(([k,v])=>"第"+k+"大节 "+v).join("，")),p.warnings.length?h("ul",{class:"warn"},p.warnings.map(w=>h("li",{},w))):null,h("p",{class:"hint"},"默认全部勾选，含周末课。取消勾选不需要拦截的课，比如网课。确认后会覆盖当前课表，包括尚未保存的课表修改。"),h("table",{},h("thead",{},h("tr",{},["导入","课程","星期","节次","周次","地点"].map(x=>h("th",{},x)))),h("tbody",{},rows)),h("div",{class:"row"},go,h("button",{type:"button",onclick:close},"取消")));sync();const box=h("div",{class:"faux"},card);$("#tt-preview").replaceChildren(box);box.scrollIntoView({behavior:"smooth",block:"start"});go.focus({preventScroll:true})}
async function doImport(p,picks){const classes=p.classes.filter((_,i)=>picks[i]);const r=await api("/api/timetable/import",{periods:p.periods,classes});if(!r.ok){note("tt","导入失败："+(r.j.error||r.status),"danger");return}S.timetable.classes=r.j.timetable.classes;S.timetable.periods=r.j.timetable.periods;$("#tt-preview").replaceChildren();renderClasses();note("tt",r.j.message,"ok")}
async function save(){const btn=$("#save");btn.disabled=true;const body={preferences:S.preferences,ics_urls:S.ics_urls.filter(Boolean),classes:S.timetable.classes,rules:{...S.rules,rule_chain:S.chain.filter(x=>x.on).map(x=>x.n)},mail_listener:{enabled:$("#ml-on").checked,poll_minutes:Number($("#ml-min").value)||3}};const r=await api("/api/config",body);btn.disabled=false;if(!r.ok){note("top","保存失败："+(r.j.error||r.status),"danger");return}await load();note("top",r.j.message,"ok")}
function theme(){return document.documentElement.dataset.theme||(matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light")}
function setTheme(t,keep){if(t)document.documentElement.dataset.theme=t;if(t&&keep!==false)localStorage.setItem("uibe-theme",t);const cur=theme();$("#theme").textContent=cur==="dark"?"浅色":"深色";$("#theme").setAttribute("aria-label","切换到"+(cur==="dark"?"浅色":"深色")+"模式")}
setTheme(localStorage.getItem("uibe-theme"),false);
$("#theme").onclick=()=>setTheme(theme()==="dark"?"light":"dark");
$("#save").onclick=save;
$("#ov-add").onclick=()=>addOv(false);
$("#ov-time").addEventListener("keydown",e=>{if(e.key==="Enter")addOv(false)});
$("#pref-add").onclick=()=>{S.preferences.push({name:"",priority:1,weekdays:[],start:"",end:"",date_from:"",date_to:""});touch();renderPrefs()};
$("#cls-add").onclick=()=>{S.timetable.classes.push({name:"",weekday:1,periods:[],weeks:"",place:""});touch();renderClasses()};
$("#ics-add").onclick=()=>{S.ics_urls.push("");touch();renderSync()};
$("#ml-on").onchange=touch;$("#ml-min").onchange=touch;
$("#pick").onclick=()=>$("#file").click();
$("#file").onchange=e=>{upload(e.target.files[0]);e.target.value=""};
const drop=$("#drop");
["dragenter","dragover"].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.add("over")}));
["dragleave","drop"].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.remove("over")}));
drop.addEventListener("drop",e=>upload(e.dataTransfer.files[0]));
addEventListener("beforeunload",e=>{if(dirty){e.preventDefault();e.returnValue=""}});
setInterval(()=>{if(S)renderStatus()},60000);
load();
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description="成长惠园本地网页配置台")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        server = make_server(App(Path(args.config)), args.port)
    except OSError as e:
        log.error("无法监听 127.0.0.1:%d（端口被占用，或属于 Windows 保留端口）：%s\n"
                  "换个端口试试：python web_ui.py --port 18600", args.port, e)
        sys.exit(1)
    log.info("配置台已启动：http://127.0.0.1:%d（仅本机可访问，Ctrl+C 退出）", server.server_address[1])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("已退出")


if __name__ == "__main__":
    main()
