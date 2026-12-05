"""状态/配置文件读写：原子写入（防止断电/睡眠写坏），跨进程文件锁（防止多个进程同时"读-改-写"丢数据），
读到损坏的 JSON 时备份后按空处理，避免后台进程反复崩溃。"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import threading
import time

log = logging.getLogger(__name__)

_thread_lock = threading.RLock()   # 可重入：同一线程先后锁两个文件（如网页保存 config + timetable）不会卡住


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        bad = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        os.replace(path, bad)
        log.error("%s 已损坏（%s），已备份为 %s，按空文件继续", path.name, e, bad.name)
        return default


@contextmanager
def locked(path: Path):
    """进程内线程锁 + 跨进程文件锁（旁路 <文件名>.lock；Windows 用 msvcrt，macOS/Linux 用 fcntl），
    包住一次"读-改-写"。网页、邮件监听、后台进程、--import-timetable 写同一个文件时都走这里。"""
    path = Path(path)
    with _thread_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_name(path.name + ".lock"), "a+") as f:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)   # 被占用时每秒重试，10 秒后抛 OSError
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                # fcntl 锁随文件关闭自动释放


def atomic_write(path: Path, text: str) -> None:
    """先写 .tmp 再 os.replace，读者永远只看到完整的旧文件或新文件。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for i in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows 下另一个进程正在读这个文件，稍等重试
            if i == 4:
                raise
            time.sleep(0.2)


def save_json(path: Path, data, **dump_kw) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, **dump_kw))


def save_yaml(path: Path, data, header: str = "") -> None:
    """YAML 原子写入（不保留原有注释，用于会被程序改写的文件）；header 为写在文件开头的注释。"""
    from . import mini_yaml as yaml
    atomic_write(path, header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
