"""Route a title to one of the user's own library folders (电影 / 美剧 / 动漫 ...).

Quark has no genre metadata of its own, so Cue infers a coarse category from what it
already knows: the Douban genre text, the release name (SxxExx, 第N集, 动画 markers),
and language/country cues. The mapping itself is user configured, because every
library is organised differently.
"""

from __future__ import annotations

import posixpath
import re

from .core import normalize_cloud_path

# Default categories: keys are what Cue infers, values are the user's folder names.
DEFAULT_CATEGORIES = {
    "movie": "电影",
    "tv": "剧集",
    "anime": "动漫",
}
DEFAULT_CATEGORY_ROOT = "/media"

_SERIES_RE = re.compile(
    r"(?:S\d{1,2}\s*E\d{1,3}|S\d{1,2}\b(?!\d)|第\s*\d{1,3}\s*[集话話期]|"
    r"\bEP?\d{1,3}\b|Season\s*\d{1,2}|\b全\s*\d{1,3}\s*集)",
    re.I,
)
_ANIME_HINT_RE = re.compile(
    r"(动漫|动画|アニメ|anime|TV版|剧场版|字幕组|压制组|BDRip.*?(?:HEVC|x265).*?(?:AAC|FLAC)|"
    r"简繁|多字幕|BDMV.*?(?:TV|OVA))",
    re.I,
)
_ANIME_TITLE_RE = re.compile(r"(猫和老鼠|海贼王|火影|柯南|龙珠|进击的巨人|鬼灭|咒术|间谍过家家|奥特曼|高达)")
_MOVIE_HINT_RE = re.compile(
    r"(BluRay|Blu-ray|REMUX|WEB-DL|WEBDL|HDRip|\bBD\b|UHD|\bDV\b|DoVi|\bHDR10?\+?\b|2160p|1080p|720p)",
    re.I,
)


def infer_category(genres: str = "", title: str = "", episode_hint: str = "") -> str:
    """Return ``anime`` / ``tv`` / ``movie`` for a title.

    ``genres`` is Douban's genre text when available, which is the strongest signal.
    """
    genre_text = str(genres or "")
    haystack = " ".join(x for x in (genre_text, title or "", episode_hint or "") if x)
    if not haystack.strip():
        return "movie"

    # 1) Douban genre keywords win.
    if "动画" in genre_text or "动漫" in genre_text:
        return "anime"
    if re.search(r"纪录片|真人秀|脱口秀", genre_text):
        return "tv"
    if "电视剧" in genre_text or "剧集" in genre_text or "短片集" in genre_text:
        return "tv"
    if "电影" in genre_text:
        return "movie"

    # 2) Release-name structure: episodic markers mean a series, not a movie.
    episodic = bool(_SERIES_RE.search(haystack))
    if episodic:
        if _ANIME_HINT_RE.search(haystack) or _ANIME_TITLE_RE.search(title or ""):
            return "anime"
        return "tv"

    # 3) Anime-specific packing without episode numbers still maps to anime.
    if _ANIME_TITLE_RE.search(title or ""):
        return "anime"

    # 4) A plain single feature release is a movie.
    return "movie"


def category_path(root: str, categories: dict | None, category: str) -> str:
    """Join the configured library root with the folder for ``category``.

    Falls back to the root itself when the category is not mapped, so an incomplete
    config never writes into a surprising place.
    """
    base = normalize_cloud_path(root or "/", default="/")
    mapping = dict(DEFAULT_CATEGORIES, **(categories or {}))
    folder = str(mapping.get(category) or "").strip().strip("/")
    if not folder:
        return base
    if ".." in folder.split("/") or "\\" in folder:
        return base
    return normalize_cloud_path(posixpath.join(base, folder), default=base)


def parse_categories(raw) -> dict[str, str]:
    """Validate a user-supplied mapping of {'movie': '电影', ...}."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key in ("movie", "tv", "anime"):
        val = str(raw.get(key) or "").strip()
        if not val:
            continue
        if "\\" in val or ".." in val.split("/") or val.startswith("/"):
            raise ValueError(f"{key} 的分类目录必须是相对路径，例如 电影 或 电影/华语")
        out[key] = val.strip("/")
    return out
