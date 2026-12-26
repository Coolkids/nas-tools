"""区分发行年份和作品名称中的四位数字。"""

from datetime import datetime
import re


def plausible_release_year(value):
    """允许近期预告作品，但不把遥远未来的数字当作发行年份。"""
    return type(value) is int and 1870 <= value <= datetime.now().year + 1


def year_in_titles(value, titles):
    if type(value) is not int:
        return False
    pattern = re.compile(r"(?<!\d)" + str(value) + r"(?!\d)")
    return any(isinstance(title, str) and pattern.search(title) for title in titles)


def explicit_release_year(value, texts):
    """识别独立括号、年份标签或片名与季集标记之间的年份。"""
    if not plausible_release_year(value):
        return False
    year = str(value)
    pattern = re.compile(r"(?:\(\s*" + year + r"\s*\)|\[\s*" + year
        + r"\s*\]|【\s*" + year + r"\s*】|(?:发行年份|首播年份|播出年份|年份)\s*[:：=]?\s*"
        + year + r"(?!\d))")
    before_episode = re.compile(r"(?i)\S[ ._-]+" + year + r"[ ._-]+S\d{1,3}E\d{1,5}(?!\d)")
    return any(isinstance(text, str) and (pattern.search(text) or before_episode.search(text)) for text in texts)


def release_year(value, *, titles=()):
    """标题中出现同一数字时不将其作为年份证据。"""
    return value if plausible_release_year(value) and not year_in_titles(value, titles) else None


def air_year(date):
    if isinstance(date, str) and len(date) >= 4 and date[:4].isdecimal():
        return int(date[:4])
    return None


def release_years(info, kind, season=None, episodes=()):
    """只采信作品本身、指定季及本次集数的日期，不使用其他季集的年份。"""
    if kind == "movie":
        return {air_year(info.get("release_date"))} - {None}
    years = {air_year(info.get("first_air_date"))}
    if season is not None:
        years.update(air_year(row.get("air_date")) for row in info.get("seasons") or ()
                     if isinstance(row, dict) and row.get("season_number") == season)
        years.update(air_year(row.get("air_date")) for row in episodes
                     if row.get("season_number") == season)
    return years - {None}


def episode_years(client, tv_id, info, season, numbers, requested, *, cache, budget):
    """首播年和季年份都未命中时，才按实际集号补查跨年播出的日期。"""
    missing = requested - release_years(info, "tv", season)
    if not missing or season is None or not numbers:
        return set()
    row = next((r for r in info.get("seasons") or ()
                if isinstance(r, dict) and r.get("season_number") == season), None)
    if not row:
        return set()
    start = air_year(row.get("air_date"))
    # 已完结剧集的末播日期和当前季首播日期可排除明显不相干的年份。
    end = air_year(info.get("last_air_date")) if info.get("status") in ("Ended", "Canceled") else None
    missing = {year for year in missing if (not start or year >= start) and (not end or year <= end)}
    if not missing:
        return set()
    found = set()
    for number in numbers:
        if number < 1 or (type(row.get("episode_count")) is int and number > row["episode_count"]):
            continue
        data = client.episode(tv_id, season, number, client.language, cache=cache, budget=budget)
        year = air_year(data.get("air_date"))
        if year in missing:
            found.add(year)
            if found == missing:
                break
    return found
