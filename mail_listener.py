"""邮件指令监听：IMAP 轮询白名单发件人的未读邮件，解析"屏蔽/释放"指令写入 temp_overrides.yaml 并回信确认。

用法：python mail_listener.py [-c config.yaml] [--once]
  后台进程（main.py --daemon）在 mail_listener.enabled 为 true 时已顺带轮询，不必再单独运行。
指令（标题或正文，正文支持多行批量，每条一行；年份可省略，规则见 enroll.overrides.parse_input）：
  屏蔽 MM-DD HH:MM-HH:MM [原因]
  释放 MM-DD HH:MM-HH:MM [原因]
白名单 = config.yaml 的 notify.email.allowed_senders（默认 = notify.email.to，即你自己）。
"""
from __future__ import annotations

import argparse
import email
import logging
import re
from email.mime.text import MIMEText
from email.utils import formataddr, parseaddr
from pathlib import Path
import time

from enroll.config import load_config
from enroll.keystore import get_secret
from enroll.notify import _decode, _open_imap, _open_smtp, _plain_text, is_own_notice
from enroll.overrides import TempOverrides

log = logging.getLogger(__name__)

_CMD_RE = re.compile(r"^(屏蔽|释放)\s+((?:\d{4}-)?\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}-\d{1,2}:\d{2})(?:\s+(.*))?$")


def _strip_re(s: str) -> str:
    return re.sub(r"^(?:\s*(?:Re|Fw|Fwd|回复|转发)\s*[:：]\s*)+", "", s or "", flags=re.I).strip()


def parse_override_commands(text: str, subject: str = "") -> list[tuple[str, str, str]]:
    """解析"屏蔽/释放 YYYY-MM-DD HH:MM-HH:MM [原因]"，返回 [(kind, time, reason)]。
    先看标题、再看正文（每行一条），按 (kind, time) 去重。"""
    cmds: list[tuple[str, str, str]] = []

    def scan(line: str):
        line = line.strip()
        if not line or line.startswith(">"):
            return
        m = _CMD_RE.match(line)
        if m:
            kind = "block" if m.group(1) == "屏蔽" else "free"
            cmds.append((kind, m.group(2), (m.group(3) or "").strip()))

    scan(_strip_re(subject))
    for line in text.splitlines():
        scan(line)
    seen, out = set(), []
    for c in cmds:
        if (c[0], c[1]) not in seen:
            seen.add((c[0], c[1]))
            out.append(c)
    return out


def _sender(msg) -> str:
    _, addr = parseaddr(msg.get("From", ""))
    return addr.lower()


def _reply(cfg, to: str, subj: str, applied: list[str], failed: list[str]):
    lines = [f"已处理你的时间指令（主题：{subj}）："]
    lines += [f"  ✓ {x}" for x in applied] or ["  （无有效指令）"]
    lines += [f"  ✗ {x}" for x in failed]
    lines.append("\n指令格式：屏蔽/释放 MM-DD HH:MM-HH:MM [原因]（可加年份 YYYY-）")
    msg = MIMEText("\n".join(lines), "plain", "utf-8")
    msg["Subject"] = "自动报名：已处理时间指令"
    msg["From"] = formataddr(("成长惠园自动报名", cfg.notify.email_user))
    msg["To"] = to
    msg["X-Auto-Enroll"] = "1"
    with _open_smtp(cfg.notify) as s:
        s.login(cfg.notify.email_user, get_secret("smtp_password"))
        s.sendmail(cfg.notify.email_user, [to], msg.as_string())


def poll_once(cfg) -> int:
    if not cfg.mail_listener_enabled:
        return 0
    if not cfg.notify.allowed_senders:
        log.warning("未配置 notify.email.allowed_senders，跳过邮件指令监听")
        return 0
    overrides = TempOverrides(cfg.temp_overrides_file)
    n = 0
    with _open_imap(cfg.notify) as im:
        im.login(cfg.notify.email_user, get_secret("smtp_password"))
        im.select("INBOX")
        typ, data = im.search(None, "UNSEEN")
        if typ != "OK":
            return 0
        for num in (data[0].split() if data and data[0] else []):
            try:
                # 一律 PEEK 拉取，QQ 邮箱不会因读取而自动标已读；只有确认命中指令的邮件才手动标 \Seen
                typ, hraw = im.fetch(num, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT X-AUTO-ENROLL IN-REPLY-TO)])")
                if typ != "OK" or not hraw or not isinstance(hraw[0], tuple):
                    continue
                hdr = email.message_from_bytes(hraw[0][1])
                sender = _sender(hdr)
                if sender not in cfg.notify.allowed_senders or is_own_notice(hdr):
                    continue  # 非白名单邮件、程序自己发的通知/回信：保持未读，不动
                typ, raw = im.fetch(num, "(BODY.PEEK[])")
                if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                    continue
                msg = email.message_from_bytes(raw[0][1])
                subj = _decode(hdr.get("Subject") or msg.get("Subject"))
                cmds = parse_override_commands(_plain_text(msg), subj)
                if not cmds:
                    continue  # 审批回复等其他邮件保持未读，交给对应模块
                applied, failed = [], []
                for kind, t, reason in cmds:
                    label = "屏蔽" if kind == "block" else "释放"
                    try:
                        item = overrides.add(kind, t, reason)   # 回信写出补全年份后的时间，推断错了一眼能看出
                        applied.append(f"{label} {item['time']}" + (f"（{reason}）" if reason else ""))
                    except Exception as e:
                        failed.append(f"{label} {t}：{e}")
                im.store(num, "+FLAGS", "\\Seen")
                _reply(cfg, sender, subj, applied, failed)
                n += 1
                log.info("处理指令邮件（%s）：成功 %d 条，失败 %d 条", sender, len(applied), len(failed))
            except Exception as e:
                log.warning("处理邮件失败：%s", e)
    return n


def main():
    ap = argparse.ArgumentParser(description="成长惠园邮件指令监听")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--once", action="store_true", help="只检查一次就退出")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(Path(args.config))
    if args.once:
        log.info("处理了 %d 封指令邮件", poll_once(cfg))
        return
    interval = max(cfg.mail_listener_poll_minutes * 60, 30)
    log.info("邮件指令监听已启动：每 %.0f 分钟检查一次收件箱", interval / 60)
    while True:
        try:
            poll_once(cfg)
        except Exception as e:
            log.warning("轮询出错：%s", e)
        time.sleep(interval)


if __name__ == "__main__":
    main()
