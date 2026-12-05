"""密钥读取：环境变量优先，其次 Windows 凭据管理器（通过 ctypes 直接调用 advapi32，零第三方依赖，且与 keyring 完全兼容）。

保存：python main.py --save-secret 名称     （运行时输入，不回显）
名称：uibe_password / smtp_password / serverchan_key / pushplus_token / bark_key
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os

SERVICE = "uibe_auto_enroll"
NAMES = ("uibe_password", "smtp_password", "serverchan_key", "pushplus_token", "bark_key")

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_ENTERPRISE = 3


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_PCREDENTIALW = ctypes.POINTER(_CREDENTIALW)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_CredReadW = _advapi32.CredReadW
_CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_PCREDENTIALW)]
_CredReadW.restype = wintypes.BOOL
_CredWriteW = _advapi32.CredWriteW
_CredWriteW.argtypes = [_PCREDENTIALW, wintypes.DWORD]
_CredWriteW.restype = wintypes.BOOL
_CredFree = _advapi32.CredFree
_CredFree.argtypes = [ctypes.c_void_p]
_CredFree.restype = None


def _cred_read(target: str) -> tuple[str, str] | None:
    ptr = _PCREDENTIALW()
    if not _CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        return None
    try:
        cred = ptr.contents
        user = cred.UserName or ""
        raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize) if cred.CredentialBlobSize else b""
        try:
            val = raw.decode("utf-16-le")
        except UnicodeDecodeError:
            val = raw.decode("utf-8", "replace")
        return user, val
    finally:
        _CredFree(ptr)


def _cred_write(target: str, username: str, password: str) -> None:
    blob = password.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIALW(
        Flags=0,
        Type=_CRED_TYPE_GENERIC,
        TargetName=target,
        Comment="Stored by uibe_auto_enroll",
        CredentialBlobSize=len(blob),
        CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)),
        Persist=_CRED_PERSIST_ENTERPRISE,
        UserName=username,
    )
    if not _CredWriteW(ctypes.byref(cred), 0):
        raise ctypes.WinError(ctypes.get_last_error())


def get_secret(name: str) -> str:
    v = os.environ.get(name.upper(), "")
    if v:
        return v
    try:
        res = _cred_read(SERVICE)
        if res and res[0] == name:
            return res[1]
        res = _cred_read(f"{name}@{SERVICE}")
        return res[1] if res else ""
    except Exception:
        return ""


def set_secret(name: str, value: str) -> None:
    existing = _cred_read(SERVICE)
    if existing and existing[0]:
        _cred_write(f"{existing[0]}@{SERVICE}", existing[0], existing[1])
    _cred_write(SERVICE, name, value)
