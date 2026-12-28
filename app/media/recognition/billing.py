"""北京时间分时计费。金额以千万分之一元累加，单价以百万 Token 为单位。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache

BEIJING = timezone(timedelta(hours=8))
RATE_NAMES = tuple(f"{period}_{kind}" for period in ("peak", "idle") for kind in ("hit", "miss", "output"))


@lru_cache(maxsize=512)
def working_day(day):
    from chinese_calendar import is_workday
    try:
        return is_workday(day)
    except NotImplementedError:
        # 日历尚未发布时，不推断工作日的峰价。
        return None


def period_at(timestamp):
    local = datetime.fromisoformat(timestamp).astimezone(BEIJING)
    if local.weekday() >= 5 or not (9 <= local.hour < 12 or 14 <= local.hour < 18):
        return "idle"
    working = working_day(local.date())
    return None if working is None else "peak" if working else "idle"


def amount(units):
    return f"{units // 10000000}.{units % 10000000:07d}"


def charge(usage, timestamp, prices):
    period = period_at(timestamp)
    usage["period"] = period
    prompt, output = usage["prompt_tokens"], usage["completion_tokens"]
    hit, miss = usage["prompt_cache_hit_tokens"], usage["prompt_cache_miss_tokens"]
    if not period or prompt is None or output is None:
        return
    if hit is None and miss is None:
        # 未报告缓存明细时按未命中估算，原始统计保留未知。
        hit, miss = 0, prompt
        usage["cache_estimated"] = bool(prompt)
    elif hit is None:
        hit = prompt - miss
    elif miss is None:
        miss = prompt - hit
    if min(hit, miss) < 0 or hit + miss != prompt:
        return
    subtotal = 0
    for kind, count in (("hit", hit), ("miss", miss), ("output", output)):
        rate = prices.get(f"{period}_{kind}")
        if count and rate is None:
            return
        subtotal += count * int(Decimal(rate or "0") * 10000000)
    units = (subtotal + 500000) // 1000000
    usage["cost_units"] = units
    usage["cost"] = amount(units)


def totals(items):
    billed = [item for item in items if item.get("cost_units") is not None]
    units = sum(item["cost_units"] for item in billed)
    periods = {item.get("period") for item in items if item.get("api_calls")}
    return {"cost_units": units if billed else None, "cost": amount(units) if billed else None,
            "period": next(iter(periods)) if len(periods) == 1 else None,
            "unpriced": sum(item.get("unpriced", 0) for item in items),
            "cache_estimated": any(item.get("cache_estimated") for item in items)}
