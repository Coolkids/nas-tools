"""为 MCP 订阅生成精确搜索词，不改变网页留空时的搜索策略。"""
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.media.meta import MetaInfo, ReleaseGroupsMatcher
from app.utils import StringUtils
from config import Config


class Spec(BaseModel):
    """完整指定用 manual。样本用 filename，原文片段不得改写，用户指定项放 overrides。"""
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["tmdb", "filename", "manual"]
    value: str | None = Field(default=None, max_length=512)
    sample_filename: str | None = Field(default=None, max_length=512)
    title_part: str | None = Field(default=None, max_length=256)
    subtitle_language: str | None = Field(default=None, max_length=64)
    overrides: dict[Literal["team", "title_part", "subtitle_language"], str] = Field(default_factory=dict)


class Review(ValueError):
    def __init__(self, message, **details):
        self.details = details
        super().__init__(message)


def text(value, field, optional=False):
    if not isinstance(value, str) or (not optional and not value.strip()) or len(value) > 512 or any(
            unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in value):
        raise Review(f"{field}不能为空、超过 512 字符或包含控制字符")
    return value


def normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value or "").casefold() if c.isalnum())


def sample_info(filename):
    text(filename, "样本文件名")
    if "/" in filename or "\\" in filename:
        raise Review("请仅提供文件名，不要包含路径")
    meta = MetaInfo(title=filename, include_ai=False, record=False)
    matcher = ReleaseGroupsMatcher()
    team = matcher.match(title=filename) or getattr(meta, "resource_team", None) or ""
    # 保留联合组，只有已知字幕组或用户配置的组才可自动使用。
    custom = ((Config().get_config("laboratory") or {}).get("release_groups") or "").strip(";")
    groups = "|".join([*matcher.RELEASE_GROUPS["anime"], *([custom.replace(";", "|")] if custom else [])])
    trusted = bool(team and all(matcher.match(title=f"[{part}]", groups=groups) == part
                                or "字幕" in part for part in team.split("@")))
    season = re.search(r"(?i)(?<![a-z])S(\d{1,4})(?=E(?:P)?\d|[\W_]|$)|第(\d{1,4})季", filename)
    return dict(team=team, team_verified=trusted, title=meta.get_name() if meta else None,
                season=int(season[1] or season[2]) if season else None,
                episode=bool(re.search(r"(?i)(?<![a-z])E(?:P)?\d+|第\d+[集话話]", filename)))


def names(info, movie):
    field = "title" if movie else "name"
    aliases = (info.get("alternative_titles") or {}).get("titles" if movie else "results")
    translations = (info.get("translations") or {}).get("translations")
    return field, aliases, translations


def default_word(info, movie):
    field, aliases, translations = names(info, movie)
    if not isinstance(aliases, list) or not isinstance(translations, list):
        raise Review("TMDB 别名或译名数据不完整，请重试", retryable=True)
    english = set()
    chinese = [info.get(field)]
    if info.get("original_language") == "en":
        english.add(normalized(info.get("original_" + field)))
    for row in translations:
        value = (row.get("data") or {}).get(field)
        if row.get("iso_639_1") == "en" and value:
            english.add(normalized(value))
        elif row.get("iso_639_1") == "zh":
            chinese.append(value)
    for index, row in enumerate(aliases):
        value = (row.get("title") or "").strip()
        if not value:
            continue
        lang = (row.get("iso_639_1") or row.get("language") or "").lower().split("-")[0]
        region = row.get("iso_3166_1")
        if lang in ("zh", "chinese") or region in ("CN", "TW", "HK"):
            chinese.append(value)
        if lang:
            accepted = lang in ("en", "eng", "english")
        else:
            accepted = bool(normalized(value) and normalized(value) in english)
            if not accepted and region in ("US", "GB", "AU", "NZ", "IE", "CA") and re.search("[A-Za-z]", value):
                # 地区不能单独证明语言，缺少原名或译名佐证时优先保留排序歧义。
                if re.fullmatch(r"[\x20-\x7e’–—]+", value):
                    accepted = bool(re.search(r"(?i)\b(the|of|and|with|from|for|this|that|my|your|is|to)\b", value))
                    if not accepted:
                        raise Review("靠前别名语言不明确，请核实后完整指定搜索词", alias=value, index=index)
        if accepted:
            return dict(keyword=text(value, "英文别名"), source="tmdb_en", alias_index=index)
    for value in chinese:
        if value and StringUtils.is_chinese(value):
            return dict(keyword=text(value.strip(), "中文片名"), source="tmdb_zh")
    raise Review("未找到可靠英文别名或中文片名，请完整指定搜索词")


def make_word(spec, info, movie, season, sample, sample_hint):
    if spec and spec.mode == "manual":
        return dict(keyword=text(spec.value, "完整搜索词"), source="manual")
    if spec and spec.value is not None:
        raise Review("完整搜索词请使用 manual 模式")
    if (not spec and not sample) or (spec and spec.mode == "tmdb"):
        return default_word(info, movie)
    if not spec:
        raise Review("请从样本提取标题和字幕语言，或显式选择 tmdb 模式")
    filename = spec.sample_filename or sample
    hint = sample_hint if filename == sample and sample_hint else sample_info(filename)
    if hint["season"] is not None and hint["season"] != season or movie and hint["episode"]:
        raise Review("样本与目标类型或季号不符，请分季提供样本")
    fields = {}
    for key, value in (("team", hint["team"]), ("title_part", spec.title_part),
                       ("subtitle_language", spec.subtitle_language)):
        if key in spec.overrides:
            fields[key] = text(spec.overrides[key], key, optional=True).strip()
            continue
        if key == "team" and not hint["team_verified"]:
            raise Review("字幕组不明确，请用户指定 team", detected=hint["team"])
        part = text(value, key).strip(" []【】()（）")
        if not part or (key != "team" and part not in filename):
            raise Review(f"{key} 必须来自样本原文，用户指定内容请放入 overrides")
        fields[key] = part
    lang = fields["subtitle_language"]
    title = fields["title_part"]
    if "subtitle_language" not in spec.overrides and (not re.search(
            r"(?i)简|繁|簡|中字|中英|双语|雙語|(?<![a-z0-9])(?:CH[ST]|GB|BIG5|ZH|ENG|JPN)+(?![a-z0-9])", lang)
            or re.search(r"配音|音轨|音軌|\d{3,4}p|AAC|DTS", lang, re.I)):
        raise Review("无法核实字幕语言，请用户指定")
    if "title_part" not in spec.overrides and (re.search(
            r"(?i)(?<![a-z0-9])(?:S\d{1,4}(?:E(?:P)?\d+)?|E(?:P)?\d+|\d{3,4}p|[hx]\.?26[45]|HEVC|AV1)(?![a-z0-9])| - \d+$|\.(mkv|mp4)$", title)
            or (lang and title.endswith(lang)) or (hint["team"] and title.startswith(hint["team"] + "]"))):
        raise Review("标题仍含发布标签或集号，请重新提取")
    field, aliases, translations = names(info, movie)
    candidates = [info.get(field), info.get("original_"+field)]
    candidates.extend(a.get("title") for a in aliases or [])
    candidates.extend((t.get("data") or {}).get(field) for t in translations or [])
    if spec.title_part and spec.title_part not in filename:
        raise Review("请提供样本中的标题原文，用户指定的标题放入 overrides")
    sample_name = spec.title_part or hint["title"]
    if not sample_name or normalized(sample_name) not in {normalized(n) for n in candidates if n}:
        raise Review("样本标题无法与 TMDB 作品对应，请核实原文片段或使用完整指定模式")
    keyword = " ".join(part for part in (fields["team"], title, lang) if part)
    return dict(keyword=text(keyword, "样本搜索词"), source="filename", fields=fields,
                overrides=list(spec.overrides))
