"""Linux 五字段 Cron 的校验与触发器转换。"""
import re

from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger


def linux_cron(expression, timezone=None):
    """将 Linux 五字段表达式转换成调度器触发器。"""
    if not isinstance(expression, str):
        raise ValueError("Cron 必须为文本")
    fields = expression.lower().split()
    if len(fields) != 5:
        raise ValueError("Cron 需要五项：分 时 日 月 星期")
    values = []
    for index, (field, low, high, label) in enumerate(zip(
            fields, (0, 0, 1, 1, 0), (59, 23, 31, 12, 7), "分时日月周")):
        if index in (3, 4):
            names = ("jan feb mar apr may jun jul aug sep oct nov dec" if index == 3
                     else "sun mon tue wed thu fri sat").split()
            aliases = {name: str(i) for i, name in enumerate(names, low)}
            field = re.sub(r"(?<![a-z0-9])[a-z]+(?![a-z0-9])", lambda m: aliases.get(m[0], m[0]), field)
        numbers = set()
        for part in field.split(","):
            match = re.fullmatch(r"(?:[*]|([0-9]{1,2})(?:-([0-9]{1,2}))?)(?:/([0-9]{1,2}))?", part)
            error = f"Cron 的{label}字段无效，请使用 {low}–{high} 范围内的数字、*、列表、范围或步长"
            if not match:
                raise ValueError(error)
            first, last, step = match.groups()
            start = int(first) if first else low
            end = int(last) if last else start if first else high
            if not low <= start <= end <= high or (first and not last and step):
                raise ValueError(error)
            stride = int(step or 1)
            if stride < 1:
                raise ValueError(error)
            numbers.update(range(start, end + 1, stride))
        if index == 4:
            # Linux 从周日开始，APScheduler 从周一开始。
            numbers = {(day - 1) % 7 for day in numbers}
        values.append("*" if field == "*" else ",".join(map(str, sorted(numbers))))
    minute, hour, day, month, weekday = values
    common = dict(minute=minute, hour=hour, month=month, timezone=timezone)
    # 日和星期均指定具体范围时，Linux 在任一字段匹配时执行。
    if not fields[2].startswith("*") and not fields[4].startswith("*"):
        return OrTrigger([CronTrigger(day=day, **common), CronTrigger(day_of_week=weekday, **common)])
    return CronTrigger(day=day, day_of_week=weekday, **common)
