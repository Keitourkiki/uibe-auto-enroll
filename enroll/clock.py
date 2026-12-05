"""统一使用北京时间（UTC+8，无夏令时）。网站上的时间都是不带时区的北京时间，这里也返回不带时区的值以便直接比较。"""
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))


def now() -> datetime:
    return datetime.now(BEIJING).replace(tzinfo=None)
