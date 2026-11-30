"""Smarter duplicate detection against the tracker.

The old scan did one substring search ("Title Year" / "Author - Title") and called every hit a
duplicate. That misses releases the tracker names differently (ebooks above all) and flags
things that are not duplicates (another season, an episode vs. a pack, a different encode).

This module does it in three steps:

1. describe_local()  - work out what the local item really is: title, year, TV scope (episode /
                       season pack / several seasons / complete series), quality tags, formats,
                       sizes, embedded ebook / audio metadata.
2. build_queries()   - several fallback queries (no year, punctuation / accent variants, both
                       "Author - Title" orders, embedded metadata, ...). Results are cached per
                       scan, so ten episodes of one show cost one search.
3. evaluate()        - every tracker result is parsed the same way and compared with the local
                       item: title (token based, order independent), scope, resolution, source
                       type, codec, HDR, edition, format and file size. Each result gets a verdict:

    duplicate  same release (or already inside a pack you would be uploading an episode of)
    similar    same title and scope but a different quality / format / size - an alternate release
    partial    you have a season pack; the tracker only has some individual episodes of it
    possible   the title only loosely matches - worth a look, not conclusive
"""
from __future__ import annotations

import logging
import os
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import load_config
from .core import ANIME_SUBTYPES, episode_info, find_videos, human_size, pick_sources
from .media import (_split_release, file_class, media_sources, media_tags,
                    parse_book_release, parse_music_release)
from .parsers import mediainfo_tags, parse_tags, pick_type
from .tracker import _tracker_get, _tracker_search_url

log = logging.getLogger(__name__)

MAX_QUERIES = 3             # broad (bare title) queries per item
MAX_PART_QUERIES = 2        # focused title fragments to find punctuation / subtitle variants
MAX_TOTAL_QUERIES = 9       # hard cap per item, including fragments, narrowing and specific queries
MAX_PAGES = 10              # result pages (100 each) read per query
EXACT_SIZE = 0.005          # sizes this close are treated as the same bytes (0.5 %)
VIDEO_SIZE_TOLERANCE = 0.25  # same scope + quality but more than 25 % apart = different encode
TEXT_SIZE_TOLERANCE = 0.15   # same for ebooks / music / audiobooks
TITLE_SAME = 0.85
TITLE_POSSIBLE = 0.70

RANK = {"duplicate": 0, "similar": 1, "partial": 2, "possible": 3}

# ---------------------------------------------------------------- text helpers

_STOP_WORDS = {"the", "a", "an", "and", "of", "by"}
# Words that only describe the release. They are dropped from both sides before titles are compared.
_JUNK_VIDEO = {
    "proper", "repack", "internal", "multi", "dual", "hybrid", "complete", "extended", "unrated",
    "uncut", "theatrical", "remastered", "restored", "imax", "criterion", "directors", "cut",
    "edition", "redux", "amzn", "nf", "dsnp", "hmax", "atvp", "hulu", "pcok", "pmtp", "uhd",
    "hdr", "dv", "hdr10", "hdtv", "remux", "web", "dl", "rip",
}
_JUNK_TEXT = {"lib", "org", "libgen", "com", "www", "net", "retail", "ebook", "ebooks", "isbn"}


def fold(text: object) -> str:
    """Lower-case, accent-free, punctuation-free text: "Amélie's  Café!" -> "amelies cafe"."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.casefold().replace("&", " and ")
    text = re.sub(r"[’'`´]", "", text)
    return re.sub(r"[\W_]+", " ", text).strip()


def tokens(text: object, *, collapse: bool = True, drop_single: bool = False,
           junk: set[str] | None = None) -> list[str]:
    """Comparable word list. `collapse` joins initials ("S.H.I.E.L.D." -> "shield")."""
    words = fold(text).split()
    if collapse:
        out: list[str] = []
        run: list[str] = []
        for w in words + [""]:
            if len(w) == 1 and w.isalpha():
                run.append(w)
                continue
            out.extend(["".join(run)] if len(run) >= 2 else run)
            run = []
            if w:
                out.append(w)
        words = out
    words = [w for w in words if w not in _STOP_WORDS]
    if drop_single:
        words = [w for w in words if len(w) > 1 or w.isdigit()]
    if junk:
        kept = [w for w in words if w not in junk]
        words = kept or words
    return words


def _numbers(words: set[str]) -> set[str]:
    return {w for w in words if w.isdigit()}


def _clean_query(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[._]+", " ", text)).strip(" -._")


# ---------------------------------------------------------------- TV scope

_EP_RE = re.compile(r"(?<![A-Za-z0-9])S(\d{1,3})[ ._-]?E(\d{1,4})", re.I)
_EP_MORE_RE = re.compile(r"[ ._]?(?:-[ ._]?E?|E)(\d{1,4})(?![0-9]|[pPiI](?![A-Za-z]))", re.I)
_X_EP_RE = re.compile(r"(?<![A-Za-z0-9])(\d{1,2})x(\d{2,3})(?![A-Za-z0-9])", re.I)
_SEASON_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,2})[ ._]?(?:-|to)[ ._]?S?(\d{1,2})(?![0-9]|E\d)", re.I)
_SEASONS_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:Seasons?|Series)[ ._]*(\d{1,2})"
    r"(?:[ ._]*(?:-|to|&|and|\+)[ ._]*(?:(?:Seasons?|Series)[ ._]*)?(\d{1,2}))?(?![0-9])", re.I)
_SEASON_RE = re.compile(r"(?<![A-Za-z0-9])S(\d{1,3})(?![A-Za-z0-9])", re.I)
_COMPLETE_RE = re.compile(r"(?<![A-Za-z0-9])complete[ ._-]*(?:series|show|run|seasons?)(?![A-Za-z0-9])", re.I)
_DATE_RE = re.compile(r"(?<![0-9])((?:19|20)\d{2})[ ._-](\d{2})[ ._-](\d{2})(?![0-9])")

_STOP_RE = re.compile(
    r"\b(?:480|576|720|1080|2160|4320)[pi]\b|\b4K\b|\bUHD\b|"
    r"\b(?:BluRay|Blu-Ray|BDRip|BRRip|WEB-?DL|WEB-?Rip|HDTV|REMUX|DVDRip|HDRip)\b", re.I)
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


@dataclass(frozen=True)
class Scope:
    """What a release contains. kind: movie | episode | season | seasons | series."""
    kind: str = "movie"
    seasons: frozenset = frozenset()     # whole seasons (a pack), or every season found in the files
    episodes: frozenset = frozenset()    # {(season, episode)}
    date: str | None = None              # daily shows: "2024-03-05"

    @property
    def is_tv(self) -> bool:
        return self.kind != "movie"

    @property
    def everything(self) -> bool:
        """A complete-series pack that does not list its seasons."""
        return self.kind == "series" and not self.seasons

    def label(self) -> str:
        if self.kind == "movie":
            return "Movie"
        if self.date and self.kind == "episode":
            return self.date
        if self.kind == "episode":
            return fmt_eps(self.episodes)
        if self.kind == "season":
            return f"Season {min(self.seasons)} pack" if self.seasons else "Season pack"
        if self.kind == "seasons":
            return f"Seasons {min(self.seasons)}-{max(self.seasons)}"
        return "Complete series"


def fmt_eps(episodes) -> str:
    """{(1,1),(1,2),(1,3),(1,5)} -> "S01E01-E03, E05"."""
    out: list[str] = []
    by_season: dict[int, list[int]] = {}
    for s, e in sorted(episodes):
        by_season.setdefault(s, []).append(e)
    for s, eps in by_season.items():
        ranges: list[list[int]] = []
        for e in eps:
            if ranges and e == ranges[-1][1] + 1:
                ranges[-1][1] = e
            else:
                ranges.append([e, e])
        parts = [f"E{a:02d}" if a == b else f"E{a:02d}-E{b:02d}" for a, b in ranges]
        out.append(f"S{s:02d}" + ", ".join(parts))
    return ", ".join(out)


def _episodes_after(match: re.Match, text: str) -> set[tuple[int, int]]:
    season, eps = int(match.group(1)), [int(match.group(2))]
    pos = match.end()
    while m := _EP_MORE_RE.match(text, pos):
        n = int(m.group(1))
        if "-" in m.group(0) and 0 < n - eps[-1] <= 200:
            eps.extend(range(eps[-1] + 1, n + 1))
        else:
            eps.append(n)
        pos = m.end()
    return {(season, e) for e in eps}


def parse_scope(text: str) -> Scope:
    """TV scope from a release name: S01E05, S01E01-E03, S01, S01-S03, Seasons 1-3, Complete Series..."""
    episodes: set[tuple[int, int]] = set()
    for m in _EP_RE.finditer(text):
        episodes |= _episodes_after(m, text)
    for m in _X_EP_RE.finditer(text):
        episodes.add((int(m.group(1)), int(m.group(2))))
    seasons: set[int] = set()
    for m in _SEASON_RANGE_RE.finditer(text):
        a, b = int(m.group(1)), int(m.group(2))
        if 0 <= b - a <= 60:
            seasons.update(range(a, b + 1))
    for m in _SEASONS_WORD_RE.finditer(text):
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if 0 <= b - a <= 60:
            seasons.update(range(a, b + 1))
    for m in _SEASON_RE.finditer(text):
        seasons.add(int(m.group(1)))
    complete = bool(_COMPLETE_RE.search(text))
    date = None
    for m in _DATE_RE.finditer(text):
        if 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
            date = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            break
    if date and not episodes and not seasons:
        return Scope("episode", date=date)
    if episodes:
        return Scope("episode", episodes=frozenset(episodes))
    if complete:
        return Scope("series", seasons=frozenset(seasons))
    if len(seasons) > 1:
        return Scope("seasons", seasons=frozenset(seasons))
    if seasons:
        return Scope("season", seasons=frozenset(seasons))
    return Scope()


def _covers(remote: Scope, season: int) -> bool:
    return remote.kind in ("season", "seasons", "series") and (remote.everything or season in remote.seasons)


def scope_relation(local: Scope, remote: Scope) -> str | None:
    """How the tracker release relates to the local one.

    same     identical scope
    covered  the tracker release contains everything local has (a pack that holds your episode)
    partial  the tracker has some of it (individual episodes of your season pack)
    None     unrelated (another season / episode, or movie vs. show)
    """
    if local.is_tv != remote.is_tv:
        return None
    if not local.is_tv:
        return "same"
    if local.date or remote.date:
        return "same" if local.date == remote.date else None

    if local.kind == "episode":
        if remote.kind == "episode":
            if local.episodes == remote.episodes:
                return "same"
            if local.episodes <= remote.episodes:
                return "covered"
            return "partial" if local.episodes & remote.episodes else None
        return "covered" if all(_covers(remote, s) for s, _ in local.episodes) else None

    # local is a season pack, several seasons or a whole series
    if remote.kind in ("season", "seasons", "series"):
        if remote.everything:
            return "same" if local.kind == "series" else "covered"
        if local.everything:
            return "partial"
        if remote.seasons == local.seasons:
            return "same"
        if remote.seasons >= local.seasons:
            return "covered"
        return "partial" if remote.seasons & local.seasons else None
    # the tracker has single episodes
    inside = {e for e in remote.episodes if local.everything or e[0] in local.seasons}
    return "partial" if inside else None


# ---------------------------------------------------------------- release-name parsing

def split_video_name(name: str) -> tuple[str, int | None]:
    """(title, year) from a movie / show release name."""
    text = re.sub(r"[{\[].*?[}\]]", " ", name)
    text = re.sub(r"[._()]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    cut = len(text)
    for rx in (_EP_RE, _X_EP_RE, _SEASON_RANGE_RE, _SEASONS_WORD_RE, _SEASON_RE, _COMPLETE_RE, _DATE_RE, _STOP_RE):
        m = rx.search(text)
        if m and m.start() > 0:
            cut = min(cut, m.start())
    head = text[:cut].strip()
    year = None
    years = [m for m in _YEAR_RE.finditer(head) if m.start() > 0]
    if years:
        year = int(years[-1].group())
        head = head[: years[-1].start()]
    return head.strip(" -") or text, year


def title_similarity(a: list[str], b: list[str]) -> float:
    """0..1. Order independent; conflicting numbers do not match, but a missing number may.

    Trackers sometimes omit a sequel number present in the local filename. That should remain a
    partial match unless the release year also confirms it; it should not erase an otherwise
    strong title match.
    """
    A, B = set(a), set(b)
    if not A or not B:
        return 0.0
    if A == B:
        return 1.0
    numbers_a, numbers_b = _numbers(A), _numbers(B)
    if numbers_a and numbers_b and numbers_a != numbers_b:
        return 0.0
    jac = len(A & B) / len(A | B)
    if A < B or B < A:
        short, long_ = sorted((A, B), key=len)
        return max(jac, 0.5 + 0.5 * len(short) / len(long_))
    return jac


def _same_title_missing_number(a: list[str], b: list[str]) -> bool:
    """True when titles differ only by one sequel number omitted on one side."""
    A, B = set(a), set(b)
    numbers_a, numbers_b = _numbers(A), _numbers(B)
    if bool(numbers_a) == bool(numbers_b) or len(numbers_a | numbers_b) != 1:
        return False
    core_a, core_b = A - numbers_a, B - numbers_b
    return bool(core_a) and core_a == core_b


# ---------------------------------------------------------------- quality helpers

def _canon_res(value: object) -> str | None:
    s = str(value or "").lower().replace(" ", "")
    if "4k" in s or "uhd" in s:
        return "2160p"
    m = re.search(r"(4320|2160|1080|720|576|480)([pi])?", s)
    return f"{m.group(1)}{m.group(2) or 'p'}" if m else None


def _canon_type(value: object) -> str | None:
    s = re.sub(r"[^a-z0-9]", "", str(value or "").lower())
    if not s:
        return None
    if "remux" in s:
        return "remux"
    if "webdl" in s or s == "web":
        return "webdl"
    if "webrip" in s:
        return "webrip"
    if "hdtv" in s:
        return "hdtv"
    if "disc" in s or "bdmv" in s:
        return "disc"
    if "encode" in s or s in ("bluray", "bdrip", "brrip", "dvdrip", "hdrip", "dvd"):
        return "encode"
    return None


_TYPE_LABEL = {"remux": "Remux", "webdl": "WEB-DL", "webrip": "WEBRip", "hdtv": "HDTV",
               "disc": "Full Disc", "encode": "Encode"}
_CODEC_FAMILY = {"x264": "h264", "h264": "h264", "avc": "h264", "x265": "h265", "h265": "h265",
                 "hevc": "h265", "av1": "av1", "vc1": "vc1", "mpeg2": "mpeg2", "vp9": "vp9",
                 "xvid": "xvid", "divx": "divx"}


def _codec(value: object) -> str | None:
    return _CODEC_FAMILY.get(re.sub(r"[^a-z0-9]", "", str(value or "").lower()))


def _hdr(value: object) -> frozenset:
    return frozenset(str(value or "").split())


def _tags_type(tags: dict) -> str | None:
    key, known = pick_type(tags)
    return key if known else None


def _to_bytes(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    m = re.fullmatch(r"\s*([\d.,]+)\s*([KMGT]?)i?B?\s*", str(value or ""), re.I)
    if not m:
        return None
    try:
        number = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return int(number * 1024 ** "BKMGT".index(m.group(2).upper() or "B")) or None


def _size_rel(local_sizes: list[int], remote: int | None) -> tuple[float | None, int | None]:
    """Smallest relative difference between the tracker size and any plausible local size."""
    if not remote or not local_sizes:
        return None, None
    best = min(local_sizes, key=lambda s: abs(s - remote) / max(s, remote))
    return abs(best - remote) / max(best, remote), best


# ---------------------------------------------------------------- the local release

_FORMAT_RE = re.compile(r"(?<![A-Za-z0-9])(EPUB|PDF|MOBI|AZW3|AZW|DJVU|FB2|CBZ|CBR|M4B|MP3|FLAC|AAC|ALAC|OPUS|OGG|WAV)(?![A-Za-z0-9])", re.I)
_QUALITY_RE = re.compile(r"(?<![A-Za-z0-9])(V0|V1|V2|320|256|192|128|24[ -]?bit|16[ -]?bit)(?![A-Za-z0-9])", re.I)


def _formats(text: str) -> set[str]:
    return {m.group(1).upper() for m in _FORMAT_RE.finditer(text)}


def _audio_quality(text: str) -> str | None:
    m = _QUALITY_RE.search(text)
    return re.sub(r"[ -]", "", m.group(1).lower()) if m else None


@dataclass
class LocalRelease:
    path: Path
    media: str                      # video | music | audiobook | book
    name: str
    title: str = ""
    year: int | None = None
    scope: Scope = field(default_factory=Scope)
    tags: dict = field(default_factory=dict)
    formats: set = field(default_factory=set)
    quality: str | None = None      # audio bitrate / bit depth ("320", "v0", "24bit")
    sizes: list = field(default_factory=list)
    total_size: int = 0
    files: int = 0
    candidates: list = field(default_factory=list)   # [(author, title)] for music / books
    meta: dict = field(default_factory=dict)         # embedded tags (ebook OPF, audio tags)
    first_video: Path | None = None
    probed: bool = False
    mi_ok: bool = False

    @property
    def is_video(self) -> bool:
        return self.media == "video"

    def probe(self) -> None:
        """Fill resolution / codec / HDR from mediainfo when the name did not say (needs the
        mediainfo binary; silently does nothing without it)."""
        if self.probed or not self.first_video:
            return
        self.probed = True
        found = mediainfo_tags(self.first_video)
        self.mi_ok = bool(found)
        for key in ("resolution", "video", "audio", "hdr"):
            if not self.tags.get(key) and found.get(key):
                self.tags[key] = found[key]

    def summary(self) -> dict:
        if self.is_video:
            display = f"{self.title} ({self.year})" if self.year else self.title
        else:
            author, title = self.candidates[0] if self.candidates else ("", self.title)
            display = f"{author} - {title}" if author else title
        out: dict = {"media": self.media, "title": self.title, "year": self.year, "display": display,
                     "size": self.total_size, "files": self.files}
        if self.is_video:
            t = self.tags
            out.update(scope=self.scope.label(), kind=self.scope.kind,
                       episodes=len(self.scope.episodes) or None,
                       resolution=t.get("resolution"), type=_TYPE_LABEL.get(_tags_type(t) or ""),
                       codec=t.get("video"), hdr=t.get("hdr"), edition=t.get("edition"))
        else:
            out.update(formats=sorted(self.formats), quality=self.quality,
                       author=(self.candidates[0][0] if self.candidates else ""))
        return out


def _tree_sizes(path: Path, sources: list[Path]) -> tuple[int, int, list[int]]:
    """(total bytes of everything in the folder, bytes of the media files, plausible sizes)."""
    def size(p: Path) -> int:
        try:
            return p.stat().st_size
        except OSError:
            return 0

    if path.is_file():
        n = size(path)
        return n, n, [n] if n else []
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        total += sum(size(Path(root) / f) for f in files)
    media = sum(size(p) for p in sources)
    sizes = [total, media]
    by_ext: dict[str, int] = {}
    for p in sources[:300]:
        by_ext[p.suffix.lower()] = by_ext.get(p.suffix.lower(), 0) + size(p)
    sizes += list(by_ext.values()) + [size(p) for p in sources[:50]]
    return total, media, sorted({s for s in sizes if s > 0})


def _text_candidates(name: str, media: str) -> list[tuple[str, str, int | None]]:
    """(author, title, year) guesses from a file / folder name. Name order is ambiguous, so both
    orders are tried, plus the whole text as one bag of words."""
    order = str(load_config().get("book_name_order", "author_title"))
    swapped = "title_author" if order == "author_title" else "author_title"
    out: list[tuple[str, str, int | None]] = []
    if media == "music":
        a, t, y = parse_music_release(name)
        out.append((a or "", t, y))
        if a:
            out.append((t, a, y))
    else:
        for guess in (order, swapped):
            a, t, y = parse_book_release(name, guess)
            out.append((a or "", t, y))
    text, year = _split_release(name)
    out.append(("", text, year))
    return [c for c in dict.fromkeys(out) if c[1]]


def describe_local(path: Path, media: str | None, subtype: str = "") -> LocalRelease:
    """Everything the matcher needs to know about a local file / folder."""
    path = Path(path)
    media = media or {"audio": "music", "book": "book"}.get(file_class(path) or "", "video")
    name = path.stem if path.is_file() else path.name
    local = LocalRelease(path=path, media=media, name=name)

    if media == "video":
        local.title, local.year = split_video_name(name)
        try:
            videos = find_videos(path)
            sources = pick_sources(videos, subtype, path if path.is_dir() else None)
        except OSError:
            videos = sources = []
        local.first_video = sources[0] if sources else None
        local.files = len(videos)
        local.tags = parse_tags(path.name if path.is_dir() else name,
                                *([local.first_video.stem] if local.first_video else []))
        local.scope = _local_scope(name, sources, subtype in ANIME_SUBTYPES)
        local.total_size, _, local.sizes = _tree_sizes(path, sources)
        return local

    try:
        sources = media_sources(path, media)
    except OSError:
        sources = []
    local.files = len(sources)
    local.total_size, _, local.sizes = _tree_sizes(path, sources)
    try:
        local.meta = media_tags(media, sources)
    except Exception as exc:  # noqa: BLE001 - tag reading is a bonus, never fatal
        log.debug("Tag read failed for %s: %s", path, exc)
        local.meta = {}
    raw = _text_candidates(name, media)
    candidates: list[tuple[str, str]] = []
    meta = local.meta
    m_title = meta.get("album") or meta.get("title")
    m_author = meta.get("albumartist") or meta.get("artist") or ""
    if m_title:
        candidates.append((m_author, m_title))
    candidates += [(a, t) for a, t, _ in raw]
    local.candidates = list(dict.fromkeys(candidates))
    local.title = local.candidates[0][1] if local.candidates else name
    local.year = meta.get("year") or next((y for _, _, y in raw if y), None)
    local.formats = {p.suffix.lstrip(".").upper() for p in sources} if media == "book" else set()
    label = str(meta.get("format") or "")
    if media != "book":
        if label:
            local.formats.add(label.split()[0].upper())
        local.formats |= _formats(name)
        local.quality = _audio_quality(label) or _audio_quality(name)
    return local


def _local_scope(name: str, sources: list[Path], anime: bool = False) -> Scope:
    """Scope from the files first (that is what gets uploaded), the name second."""
    named = parse_scope(name)
    eps = {i for i in (episode_info(p, anime) for p in sources) if i}
    if not eps:
        return named
    seasons = frozenset(s for s, _ in eps)
    if len(sources) == 1 and len(eps) == 1:
        return Scope("episode", episodes=frozenset(eps))
    if named.kind == "series":
        return Scope("series", seasons=seasons, episodes=frozenset(eps))
    if len(seasons) == 1:
        return Scope("season", seasons=seasons, episodes=frozenset(eps))
    return Scope("seasons", seasons=seasons, episodes=frozenset(eps))


# ---------------------------------------------------------------- tracker search

_SIZE_KEYS = ("size", "file_size", "total_size", "size_bytes")


def _attrs(item: dict) -> dict:
    return item.get("attributes") if isinstance(item.get("attributes"), dict) else item


def _first(attrs: dict, keys: tuple) -> object:
    for key in keys:
        if attrs.get(key) not in (None, ""):
            return attrs[key]
    return None


def _has_more(body: dict, page: int, data: list, first_len: int) -> bool:
    """Is there another page? Uses whatever paging info the tracker sends (meta.last_page,
    links.next); with none, a full page is assumed to have a successor."""
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    links = body.get("links") if isinstance(body.get("links"), dict) else {}
    try:
        if meta.get("last_page") is not None:
            return page < int(meta["last_page"])
    except (TypeError, ValueError):
        pass
    if "next" in links:
        return bool(links.get("next"))
    return len(data) >= max(10, first_len)


def search_raw(query: str, cancel: threading.Event | None = None) -> tuple[list[dict], bool]:
    """One tracker search ("name" filter), all pages up to MAX_PAGES.

    Returns (records, truncated): truncated means the cap was hit while more results existed,
    so the release you are looking for may be beyond it. Records carry what the old
    search_tracker threw away (size, category, details link...). Rate limiting and retries come
    from tracker._tracker_get."""
    current = load_config()
    token = str(current.get("tracker_api_token", "")).strip()
    if not token or token == "#":
        raise RuntimeError("TRACKER_API_TOKEN is empty; tracker duplicate search cannot run.")
    endpoint = _tracker_search_url()
    if not endpoint.startswith(("http://", "https://")):
        raise RuntimeError("Configure upload_endpoint or tracker_search_endpoint in Settings before scanning.")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    records: list[dict] = []
    page, truncated, first_len, previous = 1, False, 0, None
    while True:
        body = _tracker_get(endpoint, headers, {"name": query, "perPage": 100, "page": page}, cancel).json()
        if not isinstance(body, dict):
            raise ValueError("Tracker search returned an unexpected response format.")
        data = body.get("data", [])
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise ValueError("Tracker search response did not contain a result list.")
        ids = []
        for item in data:
            if not isinstance(item, dict):
                continue
            a = _attrs(item)
            ids.append(item.get("id") or a.get("id") or a.get("name"))
            link = a.get("details_link") or a.get("url")
            records.append({
                "id": item.get("id") or a.get("id"),
                "name": str(a.get("name") or a.get("title") or "Unknown torrent"),
                "size": _to_bytes(_first(a, _SIZE_KEYS)),
                "seeders": a.get("seeders"),
                "resolution": a.get("resolution"),
                "type": a.get("type"),
                "category": a.get("category"),
                "year": a.get("release_year") or a.get("year"),
                "url": link if isinstance(link, str) and link.startswith(("http://", "https://")) else None,
            })
        if page == 1:
            first_len = len(data)
        if page > 1 and ids == previous:      # the tracker ignored "page" and sent the same results
            break
        previous = ids
        if not data or not _has_more(body, page, data, first_len):
            break
        if page >= MAX_PAGES:
            truncated = True
            break
        page += 1
    return records, truncated


def _qkey(query: str) -> str:
    """Cache / dedupe key. Literal (case-insensitive) on purpose: "Am\u00e9lie" and "Amelie" are
    different searches even though they fold to the same words."""
    return " ".join(query.casefold().split())


def _search_cached(query: str, cancel, cache: dict, search: Callable) -> tuple[list[dict], bool]:
    key = _qkey(query)
    if key not in cache:
        cache[key] = search(query, cancel)
    return cache[key]


# ---------------------------------------------------------------- queries

def _ascii_variant(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("&", " and ")
    text = re.sub(r"[\u2019'`\u00b4]", "", text)
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s-]", " ", text)).strip()


def _title_variants(title: str) -> list[str]:
    base = _clean_query(title)
    out = [base, _ascii_variant(base)]
    if re.match(r"(?i)the\s+\S", base):
        out.append(base.split(None, 1)[1])
    head = re.split(r"\s*:\s*|\s+[-\u2013]\s+", base, maxsplit=1)[0].strip()
    if head and len(head) >= 4 and head != base:
        out.append(head)
    return out


def _unique(queries: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for q in queries:
        key = _qkey(q)
        if len(fold(q)) >= 2 and key not in seen:
            seen.add(key)
            out.append(q.strip())
    return out


def _video_title_fragments(title: str) -> list[str]:
    """Search stable parts of a title separately when punctuation breaks a full-name query."""
    words = [word for word in tokens(title) if not word.isdigit()]
    fragments = [" ".join(words[:2])] if len(words) >= 2 else []
    if words and len(words[-1]) >= 4 and words[-1] not in words[:2]:
        fragments.append(words[-1])
    return _unique(fragments)[:MAX_PART_QUERIES]


def build_queries(local: LocalRelease) -> list[str]:
    """Broad queries (no year), most specific first."""
    if local.is_video:
        return _unique(_title_variants(local.title))
    qs: list[str] = []
    meta_title = local.meta.get("album") or local.meta.get("title")
    if meta_title:
        qs += _title_variants(str(meta_title))[:2]
    for _, title in local.candidates[:-1] or local.candidates:
        qs += _title_variants(title)[:2]
    if local.candidates:
        qs.append(_clean_query(local.candidates[-1][1]))     # whole text as one query
    return _unique(qs)


def specific_queries(local: LocalRelease) -> list[str]:
    """Title + year for movies. These come FIRST: they return a handful of results, where a bare
    "Up" matches a thousand names that merely contain the letters "up". Trackers write the year
    as "Up 2009", "Up (2009)" or "Up.2009", so all three are tried until one finds the title."""
    if not (local.is_video and local.year and not local.scope.is_tv):
        return []
    bases = _title_variants(local.title)[:2]
    out: list[str] = []
    for b in bases:
        out += [f"{b} {local.year}", f"{b} ({local.year})"]
    out.append(".".join(bases[0].split()) + f".{local.year}")
    return _unique(out)


def plan_queries(local: LocalRelease) -> list[str]:
    spec = specific_queries(local)
    broad = build_queries(local)[:MAX_QUERIES]
    if spec:
        # One broad query is a safety net for names without a year; short titles skip it.
        # "Up", "It", "Her": a bare-title search matches half the tracker, the year queries decide.
        broad = [] if len(fold(local.title)) <= 3 else broad[:1]
    parts = _video_title_fragments(local.title) if local.is_video else []
    return _unique(spec + broad + parts)[:MAX_TOTAL_QUERIES]


def narrow_queries(local: LocalRelease) -> list[str]:
    """Used when a broad query hit the page cap (so the match may be beyond it)."""
    if local.is_video:
        base = _clean_query(local.title)
        if local.scope.is_tv:
            seasons = sorted(local.scope.seasons or {s for s, _ in local.scope.episodes})
            if not seasons:
                return []
            tok = f"S{seasons[0]:02d}"
            out = [f"{base} {tok}"]
            if local.year:
                out = [f"{base} {local.year} {tok}", f"{base} ({local.year}) {tok}"] + out
            return _unique(out)
        return _unique([f"{base} {local.year}"]) if local.year else []
    return _unique([a for a, _ in local.candidates if a][:2])


# ---------------------------------------------------------------- comparison
# Every compare function returns (title_matched, match, why_ignored, title_score).

def _size_note(local_size: int | None, remote_size: int | None) -> str:
    if not local_size or not remote_size:
        return ""
    if abs(local_size - remote_size) / max(local_size, remote_size) <= EXACT_SIZE:
        return "identical size"
    diff = (remote_size - local_size) / local_size
    return f"{abs(diff) * 100:.0f}% {'larger' if diff > 0 else 'smaller'} than yours"


def _video_match(local: LocalRelease, rec: dict) -> tuple[bool, dict | None, str | None, float]:
    rname = rec["name"]
    rtitle, ryear = split_video_name(rname)
    ryear = ryear or _year_of(rec.get("year"))
    local_title_tokens = tokens(local.title, junk=_JUNK_VIDEO)
    remote_title_tokens = tokens(rtitle, junk=_JUNK_VIDEO)
    score = title_similarity(local_title_tokens, remote_title_tokens)
    number_omitted = bool(local.year and ryear == local.year
                          and _same_title_missing_number(local_title_tokens, remote_title_tokens))
    if number_omitted:
        score = 1.0             # the year disambiguates a missing sequel number
    if score < TITLE_POSSIBLE:
        return False, None, None, score
    if local.year and ryear and abs(local.year - ryear) > 1:
        return True, None, f"year {ryear}, yours is {local.year}", score
    rscope = parse_scope(rname)
    relation = scope_relation(local.scope, rscope)
    if relation is None:
        return True, None, f"tracker has {rscope.label()}, yours is {local.scope.label()}", score

    rt = parse_tags(rname)
    if not (local.tags.get("resolution") and local.tags.get("video")):
        local.probe()
    lt = local.tags
    l_res, r_res = _canon_res(lt.get("resolution")), _canon_res(rec.get("resolution")) or _canon_res(rt.get("resolution"))
    l_type, r_type = _tags_type(lt), _canon_type(rec.get("type")) or _tags_type(rt)
    l_codec, r_codec = _codec(lt.get("video")), _codec(rt.get("video"))
    l_hdr, r_hdr = _hdr(lt.get("hdr")), _hdr(rt.get("hdr"))
    l_ed, r_ed = (lt.get("edition") or "").lower(), (rt.get("edition") or "").lower()

    diffs: list[str] = []
    if l_res and r_res and l_res != r_res:
        diffs.append(f"resolution: tracker {r_res} / yours {l_res}")
    if l_type and r_type and l_type != r_type:
        diffs.append(f"source: tracker {_TYPE_LABEL[r_type]} / yours {_TYPE_LABEL[l_type]}")
    if l_codec and r_codec and l_codec != r_codec:
        diffs.append(f"codec: tracker {rt.get('video')} / yours {lt.get('video')}")
    if (l_hdr or r_hdr) and l_hdr != r_hdr and (l_hdr or local.mi_ok):
        diffs.append(f"HDR: tracker {' '.join(sorted(r_hdr)) or 'SDR'} / yours {' '.join(sorted(l_hdr)) or 'SDR'}")
    if l_ed != r_ed:
        diffs.append(f"edition: tracker {rt.get('edition') or 'standard'} / yours {lt.get('edition') or 'standard'}")

    reasons: list[str] = []
    if relation == "same":
        reasons.append(f"same {rscope.label()}" if rscope.is_tv else "same title and year")
    elif relation == "covered":
        reasons.append(f"{rscope.label()} already includes {local.scope.label()}")
    else:
        reasons.append(f"tracker has {rscope.label()} ({_partial_note(rscope)})")
    if number_omitted:
        reasons.append("tracker title omits a number; the release year matches")
    quality = " ".join(x for x in (r_res, _TYPE_LABEL.get(r_type or ""), rt.get("video")) if x)
    if rt.get("group") and rt.get("group") == lt.get("group"):
        reasons.append(f"same group ({rt['group']})")

    rel, local_size = (None, None)
    note = ""
    if relation == "same":
        rel, local_size = _size_rel(local.sizes, rec.get("size"))
        note = _size_note(local_size, rec.get("size"))
        if rel is not None:
            reasons.append(f"size: {note}")
    exact_size = rel is not None and rel <= EXACT_SIZE

    if relation == "partial":
        verdict = "partial"
    elif exact_size and not any(d.startswith(("resolution", "edition")) for d in diffs):
        verdict = "duplicate"
    elif diffs:
        verdict = "similar"
        reasons += ["different " + d for d in diffs]
    elif rel is not None and rel > VIDEO_SIZE_TOLERANCE:
        verdict = "similar"
        reasons.append("same quality tags but a very different size (another encode?)")
    else:
        verdict = "duplicate"
    if score < TITLE_SAME and verdict in ("duplicate", "similar"):
        verdict = "possible"
        reasons.append("title only partly matches")
    return True, _result(rec, verdict, relation, reasons, score, rscope, note, quality), None, score


def _partial_note(remote: Scope) -> str:
    return "an individual release" if remote.kind == "episode" else "only part of what you have"


def _year_of(value: object) -> int | None:
    m = _YEAR_RE.search(str(value or ""))
    return int(m.group()) if m else None


def _text_class(local: LocalRelease, n: set[str]) -> tuple[str | None, float]:
    """("exact" | "possible" | None, closeness 0..1) of a tracker name's words vs every local guess."""
    best: str | None = None
    closeness = 0.0
    for author, title in local.candidates:
        a = set(tokens(author, collapse=False, drop_single=True, junk=_JUNK_TEXT))
        t = set(tokens(title, collapse=False, drop_single=True, junk=_JUNK_TEXT))
        if not t:
            continue
        both = a | t
        closeness = max(closeness, len(both & n) / len(both | n))
        if _numbers(both) != _numbers(n):      # volume / sequel numbers must agree
            continue
        extras = len(n - a - t)
        title_cov = len(t & n) / len(t)
        auth_ok = not a or len(a & n) / len(a) >= 0.5
        if title_cov == 1 and a <= n and extras == 0:
            return "exact", closeness
        if title_cov >= TITLE_SAME and auth_ok and extras <= 6:
            best = "possible"
    return best, closeness


def _text_match(local: LocalRelease, rec: dict) -> tuple[bool, dict | None, str | None, float]:
    rtext, ryear = _split_release(rec["name"])
    n = set(tokens(rtext, collapse=False, drop_single=True, junk=_JUNK_TEXT))
    cls, closeness = _text_class(local, n)
    if cls is None:
        return False, None, None, closeness
    r_formats = _formats(rec["name"])
    r_quality = _audio_quality(rec["name"])
    reasons = ["same title and author" if cls == "exact" else "title / author only loosely match"]
    diffs: list[str] = []
    if r_formats and local.formats and not (r_formats & local.formats):
        diffs.append(f"format: tracker {'/'.join(sorted(r_formats))} / yours {'/'.join(sorted(local.formats))}")
    if local.media != "book" and r_quality and local.quality and r_quality != local.quality:
        diffs.append(f"quality: tracker {r_quality} / yours {local.quality}")
    if local.year and ryear and abs(local.year - ryear) > 1:
        diffs.append(f"year: tracker {ryear} / yours {local.year}")
    rel, local_size = _size_rel(local.sizes, rec.get("size"))
    note = _size_note(local_size, rec.get("size"))
    if rel is not None:
        reasons.append(f"size: {note}")
    exact_size = rel is not None and rel <= EXACT_SIZE

    if cls == "possible":
        # Title / author only loosely match: never more than "possible", unless the bytes agree too.
        verdict = "duplicate" if exact_size and not diffs else "possible"
        reasons += ["different " + d for d in diffs]
    elif diffs:
        verdict = "similar"
        reasons += ["different " + d for d in diffs]
    elif exact_size:
        verdict = "duplicate"
    elif rel is not None and rel > TEXT_SIZE_TOLERANCE:
        verdict = "similar"
        reasons.append("same format but a very different size (another edition?)")
    else:
        verdict = "duplicate"
    score = 1.0 if cls == "exact" else 0.8
    quality = "/".join(sorted(r_formats)) + (f" {r_quality}" if r_quality else "")
    return True, _result(rec, verdict, "same", reasons, score, None, note, quality.strip()), None, score


def _result(rec: dict, verdict: str, relation: str, reasons: list[str], score: float,
            rscope: Scope | None, size_note: str = "", quality: str = "") -> dict:
    return {
        "id": rec.get("id"), "name": rec["name"], "url": rec.get("url"), "seeders": rec.get("seeders"),
        "size": rec.get("size"), "size_note": size_note, "quality": quality, "resolution": rec.get("resolution"),
        "type": rec.get("type"), "verdict": verdict, "relation": relation, "reasons": reasons,
        "score": round(score, 3), "_episodes": sorted(rscope.episodes) if rscope else [],
    }


def evaluate(local: LocalRelease, records: list[dict]) -> tuple[list[dict], int, dict]:
    """(matches best first, number of results whose title matched, diagnostics).

    diagnostics["ignored"]: results with the right title that were set aside, and why.
    diagnostics["closest"]: the nearest names that did not match, for the "why wasn't this found" case."""
    compare = _video_match if local.is_video else _text_match
    matches: list[dict] = []
    ignored: list[dict] = []
    near: list[tuple[float, str]] = []
    hits = 0
    for rec in records:
        try:
            hit, match, why, score = compare(local, rec)
        except Exception as exc:  # noqa: BLE001 - one odd tracker name must not kill a whole scan
            log.warning("Could not compare %r with %r: %s", local.name, rec.get("name"), exc)
            continue
        hits += hit
        if match:
            matches.append(match)
        elif hit:
            ignored.append({"name": rec["name"], "size": rec.get("size"), "why": why or "different release"})
        elif score >= 0.3:
            near.append((score, rec["name"]))
    matches.sort(key=lambda m: (RANK[m["verdict"]], -m["score"], -(m["seeders"] or 0)))
    near.sort(key=lambda x: -x[0])
    return matches, hits, {"ignored": ignored[:8], "ignored_count": len(ignored),
                           "closest": [{"name": n, "score": round(sc, 2)} for sc, n in near[:3]]}


def _coverage(local: LocalRelease, matches: list[dict]) -> dict | None:
    """For a season pack: which of its episodes the tracker already has as single releases."""
    if local.scope.kind not in ("season", "seasons", "series"):
        return None
    partial = [m for m in matches if m["verdict"] == "partial" and m["_episodes"]]
    if not partial:
        return None
    have = {tuple(e) for m in partial for e in m["_episodes"]}
    wanted = set(local.scope.episodes) or have
    return {"have": len(have & wanted), "total": len(wanted) if local.scope.episodes else None,
            "missing": fmt_eps(wanted - have) if local.scope.episodes else ""}


def _headline(local: LocalRelease, status: str, matches: list[dict], checked: int, coverage: dict | None) -> str:
    """One plain-English sentence saying what was found and why."""
    if status == "unmatched":
        return (f"Not on the tracker: nothing relevant among {checked} search result(s)."
                if checked else "Not on the tracker: the searches returned nothing.")
    best = matches[0]
    size = f" ({human_size(best['size'])})" if best.get("size") else ""
    if status == "matched":
        return f"Duplicate: already on the tracker as \"{best['name']}\"{size}."
    verdict = best["verdict"]
    if verdict == "partial":
        have = f"{coverage['have']}/{coverage['total']}" if coverage and coverage.get("total") else "some"
        return f"Not a duplicate: the tracker only has {have} of these episodes as individual releases."
    if verdict == "possible":
        return f"Maybe a duplicate: \"{best['name']}\"{size} looks similar but the title only partly matches."
    diff = next((r[len("different "):] for r in best["reasons"] if r.startswith("different ")), "")
    return (f"Not an exact duplicate: the tracker has a different release \"{best['name']}\"{size}"
            + (f" - {diff}." if diff else "."))


# ---------------------------------------------------------------- one item

def check_item(local: LocalRelease, cancel: threading.Event | None = None,
               cache: dict | None = None, search: Callable = search_raw) -> dict:
    """Search the tracker for one local item and judge the results.

    Returns {"status": matched | similar | unmatched, "headline": one sentence, "matches": [...],
    "match_count": n, "queries": [...], "search_log": [{query, results, capped, cached}],
    "ignored": [...], "closest": [...], "local": summary, "coverage": ..., "checked": n}."""
    cache = {} if cache is None else cache
    pending = plan_queries(local) or [_clean_query(local.name)]
    searched: list[str] = []
    search_log: list[dict] = []
    records: dict[object, dict] = {}
    narrowed = False
    matches: list[dict] = []
    extra: dict = {"ignored": [], "ignored_count": 0, "closest": []}
    while pending and len(searched) < MAX_TOTAL_QUERIES:
        query = pending.pop(0)
        cached = _qkey(query) in cache
        found, truncated = _search_cached(query, cancel, cache, search)
        searched.append(query)
        search_log.append({"query": query, "results": len(found), "capped": truncated, "cached": cached})
        for rec in found:
            records.setdefault(rec.get("id") or rec["name"], rec)
        matches, hits, extra = evaluate(local, list(records.values()))
        if matches and RANK[matches[0]["verdict"]] < RANK["possible"]:
            break                                    # a solid result: no need to dig further
        if truncated and not narrowed:
            narrowed = True
            seen = {_qkey(q) for q in searched} | {_qkey(q) for q in pending}
            pending = [q for q in narrow_queries(local) if _qkey(q) not in seen] + pending
        elif hits and local.is_video and not truncated:
            break                                    # right show / movie, wrong scope: more queries won't help

    status = "unmatched"
    if matches:
        status = "matched" if matches[0]["verdict"] == "duplicate" else "similar"
    coverage = _coverage(local, matches)
    shown = [{k: v for k, v in m.items() if k != "_episodes"} for m in matches[:10]]
    return {"status": status, "headline": _headline(local, status, matches, len(records), coverage),
            "matches": shown, "match_count": len(matches), "queries": searched, "search_log": search_log,
            "query": searched[0] if searched else "", "local": local.summary(), "coverage": coverage,
            "checked": len(records), "ignored": extra["ignored"], "ignored_count": extra["ignored_count"],
            "closest": extra["closest"] if status == "unmatched" else []}
