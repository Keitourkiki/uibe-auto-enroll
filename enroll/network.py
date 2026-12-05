"""网络路由：在"系统代理 / TUN / 直连"三种环境下访问只限校园网的成长惠园。

- 访问 ea.uibe.edu.cn / cas.uibe.edu.cn 默认不走系统代理（trust_env=False），
  因为代理的全局模式会把请求发到校外节点，学校会拒绝。
- 直连失败且系统设置了代理时，自动改走系统代理再试一次（代理规则里配了国内直连时可用）。
- TUN 模式在网卡层接管所有流量，程序无法绕过。如果 DNS 被解析成 198.18.x.x（fake-ip），
  或者路由规则把学校域名送去了代理，需要在代理软件里把学校域名设为直连，见 diagnose() 的提示。
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import time
import urllib.request

from . import http_client as requests

log = logging.getLogger(__name__)

SCHOOL_HOSTS = ("ea.uibe.edu.cn", "cas.uibe.edu.cn")
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
DOH_SERVERS = ("223.5.5.5", "1.12.12.12")
_route_cache: tuple[float, str | None] = (0.0, None)
_doh_cache: dict[tuple[str, str | None], tuple[float, list[str]]] = {}

TUN_HINT = (
    "TUN/代理软件需要把学校域名设为直连（以 Clash Verge / mihomo 为例）：\n"
    "  rules 最前面加：  - DOMAIN-SUFFIX,uibe.edu.cn,DIRECT\n"
    "  dns.fake-ip-filter 加：  - '+.uibe.edu.cn'\n"
    "  （v2rayN 等：路由设置里把 domain:uibe.edu.cn 加到直连规则）"
)


def system_proxies() -> dict[str, str]:
    """Windows 系统代理（注册表）或环境变量里的代理。"""
    p = urllib.request.getproxies()
    return {k: v for k, v in p.items() if k in ("http", "https")}


def resolve(host: str) -> list[str]:
    try:
        return sorted({ai[4][0] for ai in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except OSError:
        return []


def is_fake_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in FAKE_IP_NET
    except ValueError:
        return False


def physical_ip() -> str | None:
    """读取 IPv4 默认路由中非虚拟网卡的物理出口 IP（绕过 TUN 接管），缓存 60 秒。"""
    global _route_cache
    now = time.monotonic()
    if now - _route_cache[0] < 60:
        return _route_cache[1]
    ip: str | None = None
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["route", "print", "-4", "0.0.0.0"],
                capture_output=True, text=True, encoding="ascii", errors="ignore",
                timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            routes = []
            for line in out.splitlines():
                m = re.match(r"^\s*0\.0\.0\.0\s+0\.0\.0\.0\s+\S+\s+(\d+\.\d+\.\d+\.\d+)\s+(\d+)", line)
                if m and not is_fake_ip(m.group(1)) and not m.group(1).startswith("127."):
                    routes.append((int(m.group(2)), m.group(1)))
            if routes:
                ip = min(routes)[1]
        except (OSError, subprocess.SubprocessError):
            pass
    _route_cache = (now, ip)
    return ip


def resolve_doh(host: str, source_ip: str | None = None) -> list[str]:
    """经直连物理网卡向国内公共 DoH 查询真实 A 记录，绕过 TUN fake-ip 劫持。"""
    key = (host, source_ip)
    now = time.monotonic()
    cached = _doh_cache.get(key)
    if cached and now - cached[0] < 600:
        return list(cached[1])
    src = (source_ip, 0) if source_ip else None
    for server in DOH_SERVERS:
        conn = http.client.HTTPSConnection(server, timeout=5, source_address=src)
        try:
            conn.request("GET", f"/resolve?name={host}&type=A")
            data = json.loads(conn.getresponse().read())
            ips = [a["data"] for a in (data.get("Answer") or [])
                   if a.get("type") == 1 and not is_fake_ip(a.get("data", ""))]
            if ips:
                _doh_cache[key] = (now, ips)
                return list(ips)
        except (OSError, ValueError, http.client.HTTPException):
            continue
        finally:
            conn.close()
    return []


def is_tun_hijacked(host: str, port: int = 443) -> bool:
    """判断系统 DNS/路由是否把目标域名送进了 TUN fake-ip（198.18.0.0/15）。"""
    ips = [i for i in resolve(host) if ":" not in i]
    if not ips or any(is_fake_ip(i) for i in ips):
        return True
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((ips[0], port))
            local = s.getsockname()[0]
    except OSError:
        return True
    return is_fake_ip(local)


def direct_endpoint(host: str) -> tuple[str, str | None]:
    """解析目标域名的真实 IP 与可直连的物理网卡出口 IP。"""
    src = physical_ip()
    ips = [i for i in resolve(host) if ":" not in i and not is_fake_ip(i)]
    real_ips = ips or resolve_doh(host, src)
    if not real_ips:
        raise OSError(f"无法解析 {host} 的真实 IP")
    return real_ips[0], src


def _try(url: str, proxies: dict | None) -> str:
    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(url, timeout=10, proxies=proxies or {}, allow_redirects=False,
                  headers={"User-Agent": "Mozilla/5.0"})
        return f"HTTP {r.status_code}"
    except requests.RequestException as e:
        return f"失败：{type(e).__name__}"


def diagnose() -> str:
    """生成一份网络诊断报告（--check-network）。"""
    lines = []
    sp = system_proxies()
    lines.append(f"系统代理：{sp or '未设置'}")
    fake, ok_direct, ok_proxy = False, True, bool(sp)
    for host in SCHOOL_HOSTS:
        ips = resolve(host)
        fake |= any(is_fake_ip(i) for i in ips)
        scheme = "https" if host.startswith("ea.") else "http"
        url = f"{scheme}://{host}/" + ("" if host.startswith("ea.") else "cas/login")
        lines.append(f"{host}：DNS {ips or '解析失败'}")
        d = _try(url, None)
        ok_direct &= d.startswith("HTTP")
        lines.append(f"  直连：{d}")
        if sp:
            p = _try(url, sp)
            ok_proxy &= p.startswith("HTTP")
            lines.append(f"  经系统代理：{p}")
    mode = "TUN（fake-ip）" if fake else ("系统代理" if sp else "直连")
    if ok_direct:
        lines.append(f"结论：当前为{mode}环境，程序直连学校网站正常。")
    elif ok_proxy:
        lines.append("结论：直连不通但经系统代理可以访问，程序会自动改走系统代理（network.mode=auto）。")
    else:
        lines.append(f"结论：当前为{mode}环境，无法访问学校网站。")
        lines.append(TUN_HINT if fake else "请确认已连接校园网；开着代理时把 uibe.edu.cn 设为直连。")
    return "\n".join(lines)


def failure_hint() -> str:
    """访问失败时附在通知里的简短原因判断。"""
    ips = resolve(SCHOOL_HOSTS[0])
    if not ips:
        return "DNS 解析失败：可能没联网，或代理软件的 DNS 设置有问题。"
    if any(is_fake_ip(i) for i in ips):
        return "检测到 TUN（学校域名解析为 fake-ip）。若不在校园网以外，多半是代理规则没把学校设为直连。\n" + TUN_HINT
    return "可能不在校园网，或代理规则把学校域名送去了代理节点。运行 python main.py --check-network 查看详情。"
