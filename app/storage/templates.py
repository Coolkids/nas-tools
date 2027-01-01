"""内置过滤模板不依赖运行时 SQL 引擎。"""

import json
from pathlib import Path


def builtin_filter_groups():
    path = Path(__file__).resolve().parents[2] / "config/filter_groups.json"
    return json.loads(path.read_text(encoding="utf-8"))


def builtin_rss_parsers():
    path = Path(__file__).resolve().parents[2] / "config/rss_parsers.json"
    return json.loads(path.read_text(encoding="utf-8"))
