"""逐函数复刻 CAS 登录页 des.js 的 strEnc（其置换表与密钥编排和标准 DES 不同，不能用标准库替代）。

CAS 表单字段：rsa = strEnc(用户名 + 密码 + lt, '1', '2', '3')。
优化：预先生成所有密钥轮的子密钥表，避免对明文的每个 4 字符分组重复计算密钥编排。
"""
from __future__ import annotations

_S = (
    ((14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7), (0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8),
     (4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0), (15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13)),
    ((15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10), (3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5),
     (0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15), (13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9)),
    ((10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8), (13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1),
     (13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7), (1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12)),
    ((7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15), (13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9),
     (10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4), (3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14)),
    ((2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9), (14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6),
     (4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14), (11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3)),
    ((12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11), (10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8),
     (9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6), (4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13)),
    ((4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1), (13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6),
     (1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2), (6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12)),
    ((13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7), (1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2),
     (7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8), (2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11)),
)
_P = (15, 6, 19, 20, 28, 11, 27, 16, 0, 14, 22, 25, 4, 17, 30, 9,
      1, 7, 23, 13, 31, 26, 2, 8, 18, 12, 29, 5, 21, 10, 3, 24)
_FP = (39, 7, 47, 15, 55, 23, 63, 31, 38, 6, 46, 14, 54, 22, 62, 30,
       37, 5, 45, 13, 53, 21, 61, 29, 36, 4, 44, 12, 52, 20, 60, 28,
       35, 3, 43, 11, 51, 19, 59, 27, 34, 2, 42, 10, 50, 18, 58, 26,
       33, 1, 41, 9, 49, 17, 57, 25, 32, 0, 40, 8, 48, 16, 56, 24)
_PC2 = (13, 16, 10, 23, 0, 4, 2, 27, 14, 5, 20, 9, 22, 18, 11, 3, 25, 7, 15, 6, 26, 19, 12, 1,
        40, 51, 30, 36, 46, 54, 29, 39, 50, 44, 32, 47, 43, 48, 38, 55, 33, 52, 45, 41, 49, 35, 28, 31)
_LOOP = (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1)


def _str_to_bt(s: str) -> list[int]:
    bt = []
    for i in range(4):
        k = ord(s[i]) if i < len(s) else 0
        bt.extend((k >> (15 - j)) & 1 for j in range(16))
    return bt


def _chunks(s: str) -> list[str]:
    return [s[i:i + 4] for i in range(0, len(s), 4)]


def _generate_keys(kb: list[int]) -> list[list[int]]:
    key = [0] * 56
    for i in range(7):
        for j, k in zip(range(8), range(7, -1, -1)):
            key[i * 8 + j] = kb[8 * k + i]
    keys = []
    for i in range(16):
        for _ in range(_LOOP[i]):
            l, r = key[0], key[28]
            key[0:27] = key[1:28]
            key[28:55] = key[29:56]
            key[27], key[55] = l, r
        keys.append([key[x] for x in _PC2])
    return keys


def _init_permute(d: list[int]) -> list[int]:
    ip = [0] * 64
    for i, m, n in ((i, 1 + 2 * i, 2 * i) for i in range(4)):
        for j, k in zip(range(7, -1, -1), range(8)):
            ip[i * 8 + k] = d[j * 8 + m]
            ip[i * 8 + k + 32] = d[j * 8 + n]
    return ip


def _expand(r: list[int]) -> list[int]:
    ep = [0] * 48
    for i in range(8):
        ep[i * 6] = r[31] if i == 0 else r[i * 4 - 1]
        ep[i * 6 + 1:i * 6 + 5] = r[i * 4:i * 4 + 4]
        ep[i * 6 + 5] = r[0] if i == 7 else r[i * 4 + 4]
    return ep


def _sbox(e: list[int]) -> list[int]:
    out = []
    for m in range(8):
        row = e[m * 6] * 2 + e[m * 6 + 5]
        col = e[m * 6 + 1] * 8 + e[m * 6 + 2] * 4 + e[m * 6 + 3] * 2 + e[m * 6 + 4]
        v = _S[m][row][col]
        out.extend((v >> (3 - b)) & 1 for b in range(4))
    return out


def _enc_with_keys(data: list[int], keys: list[list[int]]) -> list[int]:
    ip = _init_permute(data)
    left, right = ip[:32], ip[32:]
    for i in range(16):
        f = _sbox([a ^ b for a, b in zip(_expand(right), keys[i])])
        f = [f[x] for x in _P]
        left, right = right, [a ^ b for a, b in zip(f, left)]
    final = right + left
    return [final[x] for x in _FP]


def _bt64_to_hex(bt: list[int]) -> str:
    return "".join("%X" % int("".join(map(str, bt[i * 4:i * 4 + 4])), 2) for i in range(16))


def str_enc(data: str, *keys: str) -> str:
    schedules = [_generate_keys(_str_to_bt(c)) for k in keys if k for c in _chunks(k)]
    out = []
    for chunk in _chunks(data):
        bt = _str_to_bt(chunk)
        for sched in schedules:
            bt = _enc_with_keys(bt, sched)
        out.append(_bt64_to_hex(bt))
    return "".join(out)
