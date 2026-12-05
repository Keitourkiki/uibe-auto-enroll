"""通知与手机审批。

推送通道（可同时开多个，在 config.yaml 的 notify 段配置，密钥用 --save-secret 保存）：
  serverchan  Server酱 → 微信"方糖"服务号消息。sendkey 在 sct.ftqq.com 微信扫码获取
  pushplus    PushPlus → 微信公众号消息。token 在 www.pushplus.plus 微信扫码获取
  bark        Bark → iPhone 原生推送。App Store 安装 Bark，复制 App 里的 https://api.day.app/xxxx
  email       邮件（推荐 QQ 邮箱：手机 QQ 邮箱 App 即时推送）。同时支持"回复邮件审批"

邮件审批：程序每隔 approval_poll_minutes 分钟用 IMAP 检查收件箱，只处理 allowed_senders 发来的邮件，
  正文第一行写 "同意 10 12" / "拒绝 15" / "同意 全部" 即可（引用的原邮件内容会被忽略）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import email
from email.header import decode_header
from email.mime.text import MIMEText
from email.utils import formataddr, parseaddr
import imaplib
import logging
import re
import smtplib
import socket
import ssl

from . import http_client as requests, network
from .keystore import get_secret

log = logging.getLogger(__name__)


@dataclass(slots=True)
class NotifyConfig:
    channels: list[str] = field(default_factory=list)
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    imap_host: str = "imap.qq.com"
    imap_port: int = 993
    email_user: str = ""          # 发件邮箱，也是接收审批回复的邮箱
    email_to: str = ""            # 接收通知的邮箱，默认同 email_user
    allowed_senders: list[str] = field(default_factory=list)  # 允许审批的发件人，默认 email_to
    approval_poll_minutes: float = 5
    reply_approval: bool = False  # 是否允许回复邮件审批；默认关闭，手机只接收通知
    bark_url: str = ""            # 不含密钥时用 bark_key 补全，如 https://api.day.app

    @classmethod
    def from_dict(cls, d: dict | None) -> NotifyConfig:
        d = d or {}
        e = d.get("email") or {}
        nc = cls(
            channels=list(d.get("channels") or []),
            smtp_host=e.get("smtp_host", "smtp.qq.com"), smtp_port=int(e.get("smtp_port", 465)),
            imap_host=e.get("imap_host", "imap.qq.com"), imap_port=int(e.get("imap_port", 993)),
            email_user=e.get("user", ""), email_to=e.get("to", "") or e.get("user", ""),
            allowed_senders=[s.lower() for s in (e.get("allowed_senders") or [])],
            approval_poll_minutes=float(d.get("approval_poll_minutes", 5)),
            reply_approval=bool(e.get("reply_approval", False)),
            bark_url=(d.get("bark") or {}).get("url", "https://api.day.app"),
        )
        if not nc.allowed_senders and nc.email_to:
            nc.allowed_senders = [nc.email_to.lower()]
        return nc


class Notifier:
    __slots__ = ("cfg",)

    def __init__(self, cfg: NotifyConfig):
        self.cfg = cfg

    def send(self, title: str, body: str) -> bool:
        """发送到所有已配置通道；单个通道失败只记日志，不影响报名流程。至少一个成功返回 True。"""
        log.info("【通知】%s\n%s", title, body)
        if not self.cfg.channels:
            return True
        ok = False
        for ch in self.cfg.channels:
            try:
                getattr(self, f"_send_{ch}")(title, body)
                ok = True
            except Exception as e:
                log.warning("通知通道 %s 发送失败：%s", ch, e)
        return ok

    @staticmethod
    def _post(url: str, **kw) -> requests.Response:
        """推送服务都在国内：先按系统设置发（代理开着时走代理），代理软件关了但系统代理没清时改直连。"""
        try:
            r = requests.post(url, timeout=15, **kw)
        except (requests.ProxyError, requests.ConnectionError):
            s = requests.Session()
            s.trust_env = False
            r = s.post(url, timeout=15, **kw)
        r.raise_for_status()
        return r

    def _send_serverchan(self, title, body):
        key = get_secret("serverchan_key")
        self._post(f"https://sctapi.ftqq.com/{key}.send",
                   data={"title": title[:32], "desp": body.replace("\n", "\n\n")})

    def _send_pushplus(self, title, body):
        r = self._post("https://www.pushplus.plus/send", json={
            "token": get_secret("pushplus_token"), "title": title, "content": body, "template": "txt"})
        if r.json().get("code") != 200:
            raise RuntimeError(r.text[:200])

    def _send_bark(self, title, body):
        base = self.cfg.bark_url.rstrip("/")
        key = get_secret("bark_key")
        url = f"{base}/{key}" if key and key not in base else base
        self._post(url, json={"title": title, "body": body, "group": "成长惠园"})

    def _send_email(self, title, body):
        c = self.cfg
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = title
        msg["From"] = formataddr(("成长惠园自动报名", c.email_user))
        msg["To"] = c.email_to
        msg["X-Auto-Enroll"] = "1"
        sent = False
        try:
            with _open_smtp(c) as s:
                s.login(c.email_user, get_secret("smtp_password"))
                s.sendmail(c.email_user, [c.email_to], msg.as_string())
                sent = True
        except ssl.SSLEOFError:
            if not sent:
                raise


class _DirectSMTP_SSL(smtplib.SMTP_SSL):
    """直连真实 IP 并绑定物理网卡出口，同时按原域名校验 TLS 证书。"""

    def __init__(self, host: str, port: int, connect_ip: str, source_ip: str | None, timeout: float = 20):
        self._connect_ip = connect_ip
        super().__init__(host, port, timeout=timeout,
                         source_address=(source_ip, 0) if source_ip else None)

    def _get_socket(self, host, port, timeout):
        sock = socket.create_connection((self._connect_ip, port), timeout, self.source_address)
        try:
            return self.context.wrap_socket(sock, server_hostname=self._host)
        except Exception:
            sock.close()
            raise


class _DirectIMAP4_SSL(imaplib.IMAP4_SSL):
    """直连真实 IP 并绑定物理网卡出口，同时按原域名校验 TLS 证书。"""

    def __init__(self, host: str, port: int, connect_ip: str, source_ip: str | None, timeout: float = 20):
        self._connect_ip = connect_ip
        self._source_ip = source_ip
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout):
        src = (self._source_ip, 0) if self._source_ip else None
        sock = socket.create_connection((self._connect_ip, self.port), timeout, src)
        try:
            return self.ssl_context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def _open_ssl(host: str, port: int, std_cls, direct_cls):
    def _direct():
        ip, src = network.direct_endpoint(host)
        return direct_cls(host, port, ip, src, timeout=20)

    if network.is_tun_hijacked(host, port):
        try:
            return _direct()
        except (ssl.SSLError, OSError):
            return std_cls(host, port, timeout=20)
    try:
        return std_cls(host, port, timeout=20)
    except (ssl.SSLError, OSError):
        return _direct()


def _open_smtp(c: NotifyConfig) -> smtplib.SMTP_SSL:
    return _open_ssl(c.smtp_host, c.smtp_port, smtplib.SMTP_SSL, _DirectSMTP_SSL)


def _open_imap(c: NotifyConfig) -> imaplib.IMAP4_SSL:
    return _open_ssl(c.imap_host, c.imap_port, imaplib.IMAP4_SSL, _DirectIMAP4_SSL)


# ---------------------------------------------------------------- 邮件审批

_QUOTE_MARKERS = ("------------------", "-----原始邮件", "原始邮件", "Original", "发件人", "From:", "在 ", "On ")


def _decode(s: str | None) -> str:
    if not s:
        return ""
    return "".join(p.decode(enc or "utf-8", "replace") if isinstance(p, bytes) else p
                   for p, enc in decode_header(s))


def _plain_text(msg) -> str:
    html = ""
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True) or b""
        text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        if ctype == "text/plain":
            return text
        if ctype == "text/html":
            html = html or text
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", html)
    return re.sub(r"<[^>]+>", "", html)


def is_own_notice(hdr) -> bool:
    """程序自己发出的通知/回信（发件人就是你自己，所以要单独识别），保持未读、不当作指令。"""
    name, _ = parseaddr(hdr.get("From", ""))
    return bool(hdr.get("X-Auto-Enroll")) or (_decode(name) == "成长惠园自动报名" and not hdr.get("In-Reply-To"))


def parse_commands(text: str, subject: str = "") -> list[tuple[str, list[str]]]:
    """只看引用原文之前的内容：'同意 10 12' / '同意 全部'，单门邮件可直接回复 '同意'/'报名'/'确认'/'拒绝'。"""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(">") or any(line.startswith(m) for m in _QUOTE_MARKERS):
            break
        m = re.match(r"^(同意|批准|报名|确认|approve|拒绝|取消|不报|reject)(?:$|[\s:：,，!！。.]+(.*)$)", line, re.I)
        if not m:
            continue
        action = "approve" if m.group(1).lower() in ("同意", "批准", "报名", "确认", "approve") else "reject"
        rest = m.group(2) or ""
        if re.search(r"全部|所有|all", rest, re.I):
            ids = ["*"]
        else:
            ids = re.findall(r"[A-Za-z0-9_-]+", rest)
            if not ids:
                quoted = list(dict.fromkeys(re.findall(r"(?:ID[\s:：]+|--approve\s+)([A-Za-z0-9_-]+)", text)))
                if len(quoted) == 1:
                    ids = quoted
                elif not quoted and subject:
                    t = re.sub(r"^(?:\s*(?:Re|Fw|Fwd|回复|转发)\s*[:：]\s*)+", "", subject, flags=re.I).strip()
                    m_subj = re.match(r"^【二课审批(?:提醒)?】\s*(.+)$", t)
                    if m_subj:
                        ids = [f"title:{m_subj.group(1).strip()}"]
        if ids:
            out.append((action, ids))
    return out


def fetch_email_commands(cfg: NotifyConfig) -> list[tuple[str, list[str]]]:
    """读取未读的审批回复邮件，处理后标记为已读。"""
    if "email" not in cfg.channels or not cfg.reply_approval:
        return []
    cmds = []
    done = False
    try:
        with _open_imap(cfg) as im:
            im.login(cfg.email_user, get_secret("smtp_password"))
            im.select("INBOX")
            typ, data = im.search(None, "UNSEEN")
            for num in (data[0].split() if typ == "OK" else []):
                typ, hraw = im.fetch(num, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT X-AUTO-ENROLL IN-REPLY-TO)])")
                if typ != "OK" or not hraw or not isinstance(hraw[0], tuple):
                    continue
                hdr = email.message_from_bytes(hraw[0][1])
                sender = parseaddr(hdr.get("From", ""))[1].lower()
                if sender not in cfg.allowed_senders:
                    continue  # 其他邮件保持未读，不动
                if is_own_notice(hdr):
                    continue  # 程序自己发出的通知邮件保持未读，不当作审批回复
                typ, raw = im.fetch(num, "(BODY.PEEK[])")
                if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                    continue
                msg = email.message_from_bytes(raw[0][1])
                subj = _decode(hdr.get("Subject") or msg.get("Subject"))
                found = parse_commands(_plain_text(msg), subj)
                if found:
                    im.store(num, "+FLAGS", "\\Seen")
                    log.info("收到邮件审批（%s，主题：%s）：%s", sender, subj, found)
                    cmds.extend(found)
            done = True
    except ssl.SSLEOFError:
        if not done:
            raise
    return cmds
