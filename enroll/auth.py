"""登录。

成长惠园支持三种方式，method=auto 时按 cookie -> cas -> password 依次尝试：
  cookie   浏览器登录后复制 Cookie，可绕过验证码，最稳妥
  cas      统一身份认证 cas.uibe.edu.cn：rsa = strEnc(用户名+密码+lt, '1','2','3')，
           连同 ul / pl / lt / execution / _eventId 提交，登录后跳回 /User/Login/cas.html。
           实测错误账号时直接返回"用户名密码错误"，未触发验证码。
           注意 CAS 走 http，strEnc 的密钥是公开的，密码在网络上相当于明文，仅在校园网内使用。
  password 成长惠园本地账号：GET /User/Login/get_public_key.html 取 RSA 公钥，
           JSEncrypt（PKCS#1 v1.5，纯标准库实现）加密密码后 POST 表单 userid / password / SPAM。
           实测服务端返回"验证码错误"（页面上无验证码字段），脚本无法独立完成，保留以备后续接入。

遇到验证码时抛出 CaptchaRequired，由上层提示改用 Cookie 方式。
"""
from __future__ import annotations

import base64
import getpass
import logging
import os
from urllib.parse import quote

from .cas_des import str_enc
from .config import Config
from .html_dom import parse_html
from . import http_client as requests

log = logging.getLogger(__name__)

CAS_BASE = "http://cas.uibe.edu.cn/cas/login"


class LoginError(Exception):
    pass


class CaptchaRequired(LoginError):
    pass


def _parse_der_ints(data: bytes) -> list[int]:
    """从 ASN.1 DER 编码的 RSA 公钥中提取整数（模数 n 与指数 e），无需第三方 cryptography 库。"""
    ints: list[int] = []
    i = 0
    n = len(data)
    while i < n:
        tag = data[i]
        i += 1
        if i >= n:
            break
        length = data[i]
        i += 1
        if length & 0x80:
            nbytes = length & 0x7F
            length = int.from_bytes(data[i:i + nbytes], "big")
            i += nbytes
        val = data[i:i + length]
        i += length
        if tag == 0x02:  # INTEGER
            ints.append(int.from_bytes(val, "big"))
        elif tag == 0x30:  # SEQUENCE
            ints.extend(_parse_der_ints(val))
        elif tag == 0x03 and len(val) > 1:  # BIT STRING（跳过首字节 unused bits）
            ints.extend(_parse_der_ints(val[1:]))
    return ints


def _rsa_pkcs1_v15_encrypt(pem: str, plaintext: bytes) -> str:
    """用 PEM 格式 RSA 公钥进行 PKCS#1 v1.5 加密并返回 Base64 字符串（等效于 JSEncrypt）。"""
    b64 = "".join(line.strip() for line in pem.splitlines() if not line.strip().startswith("-----"))
    ints = [x for x in _parse_der_ints(base64.b64decode(b64)) if x > 1]
    if len(ints) < 2:
        raise ValueError("无法解析 RSA 公钥")
    modulus, exponent = ints[0], ints[1]
    k = (modulus.bit_length() + 7) // 8
    ps_len = k - len(plaintext) - 3
    if ps_len < 8:
        raise ValueError("RSA 明文过长")
    ps = bytearray()
    while len(ps) < ps_len:
        ps.extend(b for b in os.urandom(ps_len - len(ps) + 8) if b != 0)
    em = b"\x00\x02" + bytes(ps[:ps_len]) + b"\x00" + plaintext
    c = pow(int.from_bytes(em, "big"), exponent, modulus).to_bytes(k, "big")
    return base64.b64encode(c).decode("ascii")


def _has_captcha(html: str) -> bool:
    soup = parse_html(html)
    # CAS 登录页总会引入 captcha 插件脚本，只有页面上真的出现输入框/图片/拖动容器才算需要验证
    for tag in soup(["script", "style"]):
        tag.decompose()
    for el in soup.select("input, img, div"):
        attrs = " ".join(str(v) for v in el.attrs.values()).lower()
        if any(k in attrs for k in ("captcha", "vcode", "verifycode", "codeimage", "ajax-fc")):
            return True
    return "验证码" in soup.get_text()


def is_logged_in(s: requests.Session, base: str) -> bool:
    html = s.get(base + "/", timeout=15).text
    return "/User/Login/index.html" not in html  # 未登录时页头有"用户登录"按钮


def apply_cookie(s: requests.Session, cookie: str, base: str) -> None:
    domain = base.split("://", 1)[-1].split("/")[0]
    for part in cookie.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            s.cookies.set(k, v, domain=domain)


def _credentials(cfg: Config) -> tuple[str, str]:
    if not cfg.password:  # 后台运行期间才用 --save-secret 保存的密码也能读到
        from .keystore import get_secret
        cfg.password = get_secret("uibe_password")
    if not cfg.interactive and not (cfg.username and cfg.password):
        raise LoginError("后台运行缺少学号或密码：请在 config.yaml 填 auth.username，"
                         "并运行 python main.py --save-secret uibe_password 保存密码")
    user = cfg.username or input("学号/工号: ").strip()
    pwd = cfg.password or getpass.getpass("密码（不回显）: ")
    cfg.username, cfg.password = user, pwd  # 仅保存在内存中
    return user, pwd


def login_password(s: requests.Session, cfg: Config) -> None:
    base = cfg.base_url
    user, pwd = _credentials(cfg)
    page = s.get(base + "/User/Login/index.html", timeout=15).text
    soup = parse_html(page)
    spam = soup.select_one("input[name=SPAM]")
    pem = s.get(base + "/User/Login/get_public_key.html", timeout=15).text.lstrip("\ufeff").strip()
    enc = _rsa_pkcs1_v15_encrypt(pem, pwd.encode("utf-8"))
    data = {"userid": user, "password": enc}
    if spam is not None:
        data["SPAM"] = spam.get("value", "") or ""
    r = s.post(base + "/User/Login/index.html", data=data, timeout=15)
    if is_logged_in(s, base):
        return
    err = _error_text(r.text)
    if "验证码" in err or _has_captcha(r.text):
        raise CaptchaRequired("成长惠园本地登录要求验证码：" + err)
    raise LoginError("成长惠园本地登录失败：" + err)


def login_cas(s: requests.Session, cfg: Config) -> None:
    base = cfg.base_url
    user, pwd = _credentials(cfg)
    url = f"{CAS_BASE}?service={quote(base + '/User/Login/cas.html', safe='')}"
    page = s.get(url, timeout=15).text
    soup = parse_html(page)
    form = soup.select_one("#loginForm")
    lt = soup.select_one("#lt")
    if form is None or lt is None:
        raise LoginError("CAS 登录页结构已变化，找不到 loginForm / lt")
    lt_v = lt.get("value", "") or ""
    exec_el = soup.select_one("input[name=execution]")
    data = {
        "rsa": str_enc(user + pwd + lt_v, "1", "2", "3"),
        "ul": str(len(user)),
        "pl": str(len(pwd)),
        "lt": lt_v,
        "execution": (exec_el.get("value", "e1s1") if exec_el else "e1s1") or "e1s1",
        "_eventId": "submit",
    }
    action = form.get("action") or "/cas/login"
    r = s.post("http://cas.uibe.edu.cn" + action, data=data, timeout=20)
    if is_logged_in(s, base):
        return
    err = _error_text(r.text)
    if "验证码" in err or _has_captcha(r.text):
        raise CaptchaRequired("统一身份认证要求验证码：" + err)
    raise LoginError("统一身份认证登录失败：" + err)


def _error_text(html: str) -> str:
    soup = parse_html(html)
    for sel in ("#errormsghide", "#errormsg", "p.error", ".alert-danger", ".layui-layer-content"):
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            return el.get_text(strip=True)
    title = soup.title.get_text(strip=True) if soup.title else ""
    return f"未识别到错误信息（页面标题：{title}）"


def login(s: requests.Session, cfg: Config) -> str:
    """登录成功返回使用的方式，失败抛出 LoginError。"""
    method = cfg.login_method
    order = ["cookie", "cas", "password"] if method == "auto" else [method]
    errors = []
    for m in order:
        if m == "cookie":
            if not cfg.cookie:
                continue
            apply_cookie(s, cfg.cookie, cfg.base_url)
            if is_logged_in(s, cfg.base_url):
                return m
            errors.append("Cookie 已失效")
            continue
        try:
            (login_password if m == "password" else login_cas)(s, cfg)
            return m
        except CaptchaRequired as e:
            errors.append(str(e))
        except LoginError as e:
            errors.append(str(e))
            if "密码错误" in str(e):
                break  # 账号密码确定有误时不再换方式重试，避免多次失败触发锁定
        log.warning("%s 登录未成功：%s", m, errors[-1])
    hint = ("\n遇到验证码或登录失败时：在浏览器中登录 ea.uibe.edu.cn，F12 -> 网络 -> 任一请求 -> "
            "复制请求头里的 Cookie，设置环境变量 UIBE_COOKIE 后重试。")
    raise LoginError("；".join(errors) + hint)
