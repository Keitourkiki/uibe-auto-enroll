"""轻量级 HTTP 会话客户端（基于标准库 urllib.request + http.cookiejar，替代 requests）。

支持 Cookie 自动持久化与跨域名重定向（CAS 单点登录）、直连/系统代理切换（trust_env / proxies）、
表单与 JSON 提交、自定义超时与响应状态码检查。
"""
from __future__ import annotations

import http.client
import http.cookiejar
import json as json_mod
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class RequestException(Exception):
    """所有 HTTP 请求异常的基类。"""


class ConnectionError(RequestException):
    pass


class ProxyError(ConnectionError):
    pass


class HTTPError(RequestException):
    pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_301(self, req, fp, code, msg, headers):
        return fp

    http_error_302 = http_error_303 = http_error_307 = http_error_308 = http_error_301


class CookieStore:
    __slots__ = ("jar",)

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()

    def set(self, name: str, value: str, domain: str = "") -> None:
        cookie = http.cookiejar.Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=bool(domain),
            domain_initial_dot=domain.startswith("."),
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
        self.jar.set_cookie(cookie)

    def clear(self) -> None:
        self.jar.clear()


class Response:
    __slots__ = ("status_code", "headers", "content", "url")

    def __init__(self, status_code: int, headers: dict[str, str], content: bytes, url: str = ""):
        self.status_code = status_code
        self.headers = headers
        self.content = content
        self.url = url

    @property
    def text(self) -> str:
        ctype = self.headers.get("Content-Type") or self.headers.get("content-type") or ""
        enc = "utf-8"
        if "charset=" in ctype.lower():
            enc = ctype.lower().split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.content.decode(enc)
        except (LookupError, UnicodeDecodeError):
            return self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        return json_mod.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code} for {self.url}")


class Session:
    __slots__ = ("headers", "proxies", "trust_env", "cookies")

    def __init__(self):
        self.headers: dict[str, str] = {"User-Agent": "Mozilla/5.0"}
        self.proxies: dict[str, str] = {}
        self.trust_env: bool = True
        self.cookies = CookieStore()

    def request(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, Any] | bytes | str | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        proxies: dict[str, str] | None = None,
        timeout: float = 15,
        allow_redirects: bool = True,
    ) -> Response:
        req_headers = dict(self.headers)
        if headers:
            req_headers.update(headers)

        body: bytes | None = None
        if json is not None:
            body = json_mod.dumps(json, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        elif data is not None:
            if isinstance(data, dict):
                body = urllib.parse.urlencode(data).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = data

        eff_proxies = proxies if proxies is not None else self.proxies
        if eff_proxies:
            proxy_handler = urllib.request.ProxyHandler(eff_proxies)
        elif not self.trust_env:
            proxy_handler = urllib.request.ProxyHandler({})
        else:
            proxy_handler = urllib.request.ProxyHandler()

        handlers: list[urllib.request.BaseHandler] = [
            proxy_handler,
            urllib.request.HTTPCookieProcessor(self.cookies.jar),
        ]
        if not allow_redirects:
            handlers.append(_NoRedirectHandler())

        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method.upper())
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = b"" if method.upper() == "HEAD" else resp.read()
                hdrs = {k: v for k, v in resp.headers.items()}
                return Response(resp.status, hdrs, raw, resp.geturl())
        except urllib.error.HTTPError as e:
            raw = b""
            try:
                if method.upper() != "HEAD":
                    raw = e.read()
            except Exception:
                pass
            hdrs = {k: v for k, v in e.headers.items()} if e.headers else {}
            return Response(e.code, hdrs, raw, e.geturl())
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as e:
            raise ConnectionError(str(e)) from e

    def get(self, url: str, **kw) -> Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw) -> Response:
        return self.request("POST", url, **kw)

    def head(self, url: str, **kw) -> Response:
        return self.request("HEAD", url, **kw)


def post(url: str, **kw) -> Response:
    return Session().post(url, **kw)
