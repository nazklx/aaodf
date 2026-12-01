"""Description builder: BBCode templates with {{variables}}, saved as presets per category.

A template is ordinary BBCode text plus a few placeholders:

    {{title_year}}                  a variable (empty values print nothing)
    {{genres|default:Unknown}}      filters: default, upper, lower, wrap, indent, hang, truncate
    {{#if poster}} ... {{/if}}      conditional blocks ({{#unless x}}, {{else}}, "a or b", "a and b")

Tracker / scene conventions the engine follows on its own:

* A line whose variables are all empty is dropped, so "[b]Label:[/b] {{label}}" disappears when the
  API had no label, and empty BBCode pairs such as "[center][/center]" are removed.
* Text pulled from the metadata APIs is "defanged": anything that looks like a BBCode tag is
  neutralised so a synopsis can never inject markup into the description.
* Output is linted for the usual problems (unbalanced tags, http images, local paths, NFO blocks wider
  than 80 columns, oversized descriptions).

Presets live in cfg/description_preset.user.json (override the location with AAODF_PRESETS). Built-in
presets are read-only; users copy them. Which preset is used for new uploads is stored per category
("assignments"); with no assignment the original field-based description generator is used.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import textwrap
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .models import MediaMeta, TmdbInfo

ROOT = Path(__file__).resolve().parent.parent
PRESET_FILE = (Path(os.environ["AAODF_PRESETS"]) if os.environ.get("AAODF_PRESETS")
               else ROOT / "cfg" / "description_preset.user.json")
LEGACY_PRESET_FILES = (ROOT / "description_presets.user.json", ROOT / "description_preset.user.json")
CONTEXT_FILE = "description_context.json"

CREDIT_BBCODE = ("[center][size=12]Uploaded using [url=https://github.com/nazklx/aaodf]"
                 "Breakadawn's Uploader Tool[/url][/size][/center]")

CATEGORIES = {
    "movie": "Movie", "moviepack": "Movie pack", "tv": "TV show", "anime": "Anime",
    "animemovie": "Anime movie", "animemoviepack": "Anime movie pack",
    "music": "Music", "audiobook": "Audiobook", "book": "Book",
}
PACK_CATEGORIES = ("moviepack", "animemoviepack")
VIDEO = ("movie", "moviepack", "tv", "anime", "animemovie", "animemoviepack")
MAX_PRESETS = 200
MAX_TEMPLATE = 100_000
MAX_DESCRIPTION = 200_000        # the tracker form rejects anything longer (see tracker.apply_edits)
WARN_DESCRIPTION = 60_000
NFO_COLUMNS = 80


class TemplateError(ValueError):
    """The template could not be parsed; the message says which line."""


# --------------------------------------------------------------------------- variables

@dataclass(frozen=True)
class Var:
    key: str
    label: str
    group: str
    cats: tuple
    raw: bool = False        # raw values (URLs, BBCode we generated) are not defanged


_ALL = tuple(CATEGORIES)
_VID = VIDEO
_TV = ("tv", "anime")
_AUD = ("audiobook", "book")

VARIABLES: list[Var] = [
    Var("title", "Title", "Title", _ALL),
    Var("original_title", "Original title (only if different)", "Title", _VID),
    Var("year", "Year", "Title", _ALL),
    Var("title_year", "Title (Year)", "Title", _ALL),
    Var("creator", "Artist / author", "Title", ("music", "audiobook", "book")),
    Var("tagline", "Tagline", "Story", _VID),
    Var("overview", "Synopsis / description", "Story", _VID + _AUD),
    Var("genres", "Genres", "Details", _VID + ("music",)),
    Var("runtime", "Runtime", "Details", _VID),
    Var("release_date", "Release / air date", "Details", _VID),
    Var("status", "Status", "Details", _VID),
    Var("language", "Language", "Details", ("movie", "tv", "audiobook", "book")),
    Var("countries", "Countries", "Details", _VID),
    Var("rating", "Rating (x/10)", "Details", _VID),
    Var("votes", "Vote count", "Details", _VID),
    Var("networks", "TV networks", "Details", _TV),
    Var("seasons", "Season count", "Details", _TV),
    Var("episodes", "Episode count", "Details", _TV),
    Var("season_tag", "Season / episode tag (S01E02)", "Details", _TV),
    Var("directors", "Directors", "People", _VID),
    Var("creators", "Created by", "People", _TV),
    Var("cast", "Top cast", "People", _VID),
    Var("label", "Record label", "Music", ("music",)),
    Var("country", "Release country", "Music", ("music",)),
    Var("barcode", "Barcode", "Music", ("music",)),
    Var("release_status", "Release status", "Music", ("music",)),
    Var("release_type", "Release type", "Music", ("music",)),
    Var("format", "Media format (CD, Digital...)", "Music", ("music",)),
    Var("track_count", "Track count", "Music", ("music",)),
    Var("tracklist", "Tracklist (multi-line)", "Music", ("music",)),
    Var("publisher", "Publisher", "Book", _AUD),
    Var("isbn", "ISBN", "Book", _AUD),
    Var("pages", "Page count", "Book", _AUD),
    Var("subjects", "Subjects", "Book", _AUD),
    Var("edition_count", "Edition count", "Book", _AUD),
    Var("narrator", "Narrator", "Book", ("audiobook",)),
    Var("tmdb_url", "TMDB link", "Links", _VID, True),
    Var("imdb_url", "IMDb link", "Links", _VID, True),
    Var("tvdb_url", "TVDB link", "Links", _VID, True),
    Var("homepage", "Official website", "Links", _VID, True),
    Var("source_url", "MusicBrainz / Open Library link", "Links", ("music", "audiobook", "book"), True),
    Var("source_name", "MusicBrainz / Open Library name", "Links", ("music", "audiobook", "book")),
    Var("source_link", "Source link as [url] BBCode", "Links", ("music", "audiobook", "book"), True),
    Var("tmdb_id", "TMDB id", "IDs", _VID),
    Var("imdb_id", "IMDb id (tt1234567)", "IDs", _VID),
    Var("tvdb_id", "TVDB id", "IDs", _VID),
    Var("poster_url", "Poster URL", "Images", _VID, True),
    Var("poster", "Poster as [img]", "Images", _VID, True),
    Var("cover_url", "Cover URL", "Images", ("music", "audiobook", "book"), True),
    Var("cover", "Cover as [img]", "Images", ("music", "audiobook", "book"), True),
    Var("screenshots", "Screenshots, one per line", "Images", _VID, True),
    Var("screenshots_inline", "Screenshots, side by side", "Images", _VID, True),
    Var("screenshot_count", "Screenshot count", "Images", _VID),
    Var("movie_filenames", "Movie pack filenames", "Pack", PACK_CATEGORIES),
    Var("movie_pack_classic", "Per-movie description, info and screenshots", "Pack", PACK_CATEGORIES, True),
    Var("movie_pack_nfo", "Per-movie NFO description, info and screenshots", "Pack", PACK_CATEGORIES, True),
    Var("release_name", "Release name", "Release", _ALL),
    Var("source", "Media source (BluRay, WEB-DL...)", "Release", _VID),
    Var("resolution", "Resolution", "Release", _VID),
    Var("video_codec", "Video codec", "Release", _VID),
    Var("hdr", "HDR format", "Release", _VID),
    Var("audio", "Audio format", "Release", _VID),
    Var("edition", "Edition", "Release", _VID),
    Var("group", "Release group", "Release", _VID),
    Var("file_format", "File format (FLAC, EPUB...)", "Release", ("music", "audiobook", "book")),
    Var("file_count", "File count", "Release", _ALL),
    Var("total_size", "Total size", "Release", _ALL),
    Var("credit", "Uploader credit line", "Uploader", _ALL, True),
]
VAR_BY_KEY = {v.key: v for v in VARIABLES}
KNOWN = frozenset(VAR_BY_KEY)

FILTER_HELP = [
    ("default:text", "Use this text when the variable is empty"),
    ("upper / lower", "Change case"),
    ("wrap:N", "Wrap long text at N columns (NFO blocks: 56-70)"),
    ("indent:N", "Indent every line by N spaces"),
    ("hang:N", "Indent every line except the first (use after wrap)"),
    ("truncate:N", "Cut the text to N characters"),
]


def describe_variables() -> list[dict]:
    return [{"key": v.key, "label": v.label, "group": v.group, "categories": list(v.cats)} for v in VARIABLES]


# --------------------------------------------------------------------------- building a context

_PUA_RE = re.compile("[]")
_TAG_LIKE_RE = re.compile(r"\[(?=/?[A-Za-z*][^\[\]\n]*\])")


def _txt(value: object) -> str:
    """Flatten a provider value (None, number, list) into clean single text; zero counts count as empty."""
    if value is None or value is False:
        return ""
    if isinstance(value, (list, tuple, set)):
        return ", ".join(dict.fromkeys(t for t in (_txt(i) for i in value) if t))
    text = str(value).strip()
    return "" if text in ("0", "0.0") else text


def _img(url: str) -> str:
    return f"[img]{url}[/img]" if url else ""


def _defang(text: str) -> str:
    """Stop provider text from carrying BBCode: a zero-width space after '[' breaks tag recognition."""
    return _TAG_LIKE_RE.sub("[​", text)


def _safe_text(value: object) -> str:
    return _defang(_txt(value))


def _pack_movie_blocks(files: list[str], movie_data: list, screenshot_groups: dict[int, list[str]],
                       nfo: bool = False, fallback_info: TmdbInfo | None = None) -> str:
    """Render a pack's films in source order, keeping each film's hosted screenshots with its details."""
    blocks = []
    for index, filename in enumerate(files):
        data = movie_data[index] if index < len(movie_data) and isinstance(movie_data[index], dict) else {}
        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
        if not data and index == 0 and fallback_info is not None:
            data = {"title": fallback_info.title, "year": fallback_info.year,
                    "overview": fallback_info.overview, "extra": fallback_info.extra,
                    "id": fallback_info.id, "imdb_id": fallback_info.imdb_id}
            extra = fallback_info.extra or {}
        title = _safe_text(data.get("title")) or _safe_text(Path(filename).stem)
        year = _safe_text(data.get("year"))
        label = f"{title} ({year})" if year else title
        overview = _safe_text(data.get("overview"))
        screenshots = [link for link in screenshot_groups.get(index, []) if isinstance(link, str) and link.strip()]
        values = [
            ("Original title", extra.get("original_title")),
            ("Genres", extra.get("genres")),
            ("Runtime", extra.get("runtime_label")),
            ("Rating", f"{extra.get('rating')}/10" if extra.get("rating") else ""),
            ("Votes", extra.get("votes")),
            ("Release date", extra.get("release_date")),
            ("Language", extra.get("original_language")),
            ("Country", extra.get("countries")),
            ("Director", extra.get("directors")),
            ("Cast", extra.get("cast")),
        ]
        info_lines = [f"[b]{name}:[/b] {_safe_text(value)}"
                      for name, value in values if _txt(value)]
        movie_id = _txt(data.get("id"))
        imdb_id = _txt(data.get("imdb_id"))
        tmdb_url = _txt(data.get("tmdb_url")) or (
            f"https://www.themoviedb.org/movie/{movie_id}" if movie_id else "")
        imdb_url = _txt(data.get("imdb_url")) or (
            f"https://www.imdb.com/title/tt{int(imdb_id):07d}/"
            if imdb_id.isdigit() else "")
        if tmdb_url:
            info_lines.append(f"[b]TMDB:[/b] [url={tmdb_url}]Movie page[/url]")
        if imdb_url:
            info_lines.append(f"[b]IMDb:[/b] [url={imdb_url}]Title page[/url]")
        if nfo:
            details = [f" Filename ..: {_safe_text(filename)}", f" Title .....: {label}"]
            detail_labels = [
                ("Genre", extra.get("genres")), ("Runtime", extra.get("runtime_label")),
                ("Rating", f"{extra.get('rating')}/10" if extra.get("rating") else ""),
                ("Release", extra.get("release_date")), ("Language", extra.get("original_language")),
                ("Country", extra.get("countries")), ("Director", extra.get("directors")),
                ("Cast", extra.get("cast")),
            ]
            details.extend(f" {name:<10}: {_safe_text(value)}" for name, value in detail_labels if _txt(value))
            if tmdb_url:
                details.append(f" TMDB .....: {tmdb_url}")
            if imdb_url:
                details.append(f" IMDb ......: {imdb_url}")
            body_parts = [f"[b]Movie {index + 1}: {label}[/b]"]
            if overview:
                body_parts.extend(("[b]Description[/b]",
                                   "[code]\n" + _indent(_wrap(overview, 70), 1) + "\n[/code]"))
            body_parts.extend(("[b]Info[/b]", "[code]\n" + "\n".join(details) + "\n[/code]"))
            body = "\n\n".join(body_parts)
        else:
            body_parts = [f"[b][size=18]Movie {index + 1}: {label}[/size][/b]"]
            if overview:
                body_parts.extend(("[b]Description[/b]", overview))
            if info_lines:
                body_parts.extend(("[b]Info[/b]", "\n".join(info_lines)))
            body = "\n\n".join(body_parts)
        if screenshots:
            body += "\n\n[b]Screenshots[/b]\n" + "\n".join(screenshots)
        blocks.append(body)
    return "\n\n".join(blocks)


def build_context(category: str, *, info: TmdbInfo | None = None, meta: MediaMeta | None = None,
                  tags: dict | None = None, release: str = "", file_count: int = 0, total_size: int = 0,
                  season_tag: str = "", links: list[str] | None = None,
                  movie_files: list[str] | None = None,
                  movie_screenshots: dict[int, list[str]] | None = None) -> dict[str, str]:
    """Every variable as text. Missing data is the empty string, never an error."""
    from .core import human_size
    tags = tags or {}
    links = [x.strip() for x in (links or []) if isinstance(x, str) and x.strip()]
    c = {v.key: "" for v in VARIABLES}

    if category in VIDEO:
        if info is not None:
            extra = info.extra or {}
            c["title"] = _txt(extra.get("pack_title") if category in PACK_CATEGORIES else info.title)
            c["title"] = c["title"] or _txt(info.title)
            c["year"] = _txt(info.year)
            c["overview"] = _txt(info.overview)
            original = _txt(extra.get("original_title"))
            c["original_title"] = original if original and original != c["title"] else ""
            c["tagline"] = _txt(extra.get("tagline"))
            c["genres"] = _txt(extra.get("genres"))
            c["runtime"] = _txt(extra.get("runtime_label"))
            c["release_date"] = _txt(extra.get("release_date"))
            c["status"] = _txt(extra.get("status"))
            c["language"] = _txt(extra.get("original_language"))
            c["countries"] = _txt(extra.get("countries"))
            c["networks"] = _txt(extra.get("networks"))
            c["creators"] = _txt(extra.get("creators"))
            c["directors"] = _txt(extra.get("directors"))
            c["cast"] = _txt(extra.get("cast"))
            c["seasons"] = _txt(extra.get("number_of_seasons"))
            c["episodes"] = _txt(extra.get("number_of_episodes"))
            c["homepage"] = _txt(extra.get("homepage"))
            try:
                rating = float(extra.get("rating") or 0)
            except (TypeError, ValueError):
                rating = 0.0
            c["rating"] = f"{rating:.1f}/10" if rating > 0 else ""
            c["votes"] = _txt(extra.get("votes"))
            c["tmdb_id"] = _txt(info.id)
            c["tmdb_url"] = f"https://www.themoviedb.org/{info.kind}/{info.id}" if info.id else ""
            if info.imdb_id:
                c["imdb_id"] = f"tt{info.imdb_id:07d}"
                c["imdb_url"] = f"https://www.imdb.com/title/tt{info.imdb_id:07d}/"
            if info.tvdb_id:
                c["tvdb_id"] = _txt(info.tvdb_id)
                c["tvdb_url"] = f"https://thetvdb.com/series/{info.tvdb_id}"
            c["poster_url"] = _txt(extra.get("poster_url"))
            c["poster"] = _img(c["poster_url"])
        else:
            c["title"] = _txt(release)
        c["season_tag"] = season_tag
        c["source"] = _txt(tags.get("source"))
        c["resolution"] = _txt(tags.get("resolution"))
        c["video_codec"] = _txt(tags.get("video"))
        c["hdr"] = _txt(tags.get("hdr"))
        c["audio"] = _txt(tags.get("audio"))
        c["edition"] = _txt(tags.get("edition"))
        c["group"] = _txt(tags.get("group"))
        c["screenshots"] = "\n".join(links)
        c["screenshots_inline"] = " ".join(links)
        c["screenshot_count"] = _txt(len(links))
        if category in PACK_CATEGORIES:
            files = [str(name) for name in (movie_files or [])]
            c["movie_filenames"] = "\n".join(f"{i}. {name}" for i, name in enumerate(files, 1))
            movie_data = (info.extra or {}).get("pack_movies", []) if info else []
            groups = movie_screenshots or {}
            c["movie_pack_classic"] = _pack_movie_blocks(
                files, movie_data, groups, fallback_info=info)
            c["movie_pack_nfo"] = _pack_movie_blocks(
                files, movie_data, groups, nfo=True, fallback_info=info)
    else:
        c["file_format"] = _txt(tags.get("format"))
        c["narrator"] = _txt(tags.get("narrator"))
        if meta is not None:
            extra = meta.extra or {}
            c["title"] = _txt(meta.title)
            c["creator"] = _txt(meta.creators)
            c["year"] = _txt(meta.year)
            c["genres"] = _txt(extra.get("genres"))
            c["source_url"] = _txt(meta.url)
            c["source_name"] = _txt(meta.source_name)
            if meta.url:
                c["source_link"] = f"[url={meta.url}]{meta.source_name}[/url]"
            c["cover_url"] = _txt(extra.get("cover_url"))
            c["cover"] = _img(c["cover_url"])
            if category == "music":
                c["label"] = _txt(extra.get("labels"))
                c["country"] = _txt(extra.get("country"))
                c["barcode"] = _txt(extra.get("barcode"))
                c["release_status"] = _txt(extra.get("status"))
                c["release_type"] = _txt(extra.get("primary_type"))
                c["format"] = _txt(extra.get("formats"))
                c["track_count"] = _txt(extra.get("track_count"))
                c["tracklist"] = "\n".join(_txt(t) for t in (extra.get("tracklist") or []) if _txt(t))
            else:
                c["publisher"] = _txt(extra.get("publishers"))
                c["isbn"] = _txt(extra.get("isbn"))
                c["pages"] = _txt(extra.get("pages"))
                c["language"] = _txt(extra.get("languages"))
                c["subjects"] = _txt(extra.get("subjects"))
                c["edition_count"] = _txt(extra.get("edition_count"))
                c["overview"] = _txt(extra.get("description"))
        else:       # no provider match: fall back to what the files' own tags say
            c["title"] = _txt(tags.get("album") or tags.get("title") or release)
            c["creator"] = _txt(tags.get("albumartist") or tags.get("artist"))
            c["year"] = _txt(tags.get("year"))
            c["isbn"] = _txt(tags.get("isbn"))

    c["title_year"] = f"{c['title']} ({c['year']})" if c["title"] and c["year"] else c["title"]
    c["release_name"] = _txt(release)
    c["file_count"] = _txt(file_count)
    c["total_size"] = human_size(total_size) if total_size > 0 else ""
    c["credit"] = CREDIT_BBCODE

    for key, value in c.items():
        value = _PUA_RE.sub("", value)
        c[key] = value if VAR_BY_KEY[key].raw else _defang(value)
    return c


def category_for_job(job) -> str:
    kind = getattr(job, "media_kind", "video") or "video"
    if kind != "video":
        return kind if kind in CATEGORIES else "book"
    subtype = getattr(job, "subtype", "")
    if subtype in CATEGORIES:
        return subtype
    info = getattr(job, "info", None)
    if info is not None:
        return "tv" if info.kind == "tv" else "movie"
    return "tv" if getattr(job, "tv_hint", False) else "movie"


def context_from_job(job, links: list[str] | None = None) -> tuple[str, dict[str, str]]:
    """(category, variables) for a running job. Works at any stage: whatever is not known yet is empty."""
    category = category_for_job(job)
    season_tag = ""
    if category in VIDEO:
        from .core import ANIME_SUBTYPES, MOVIE_SUBTYPES
        from .parsers import mediainfo_tags, parse_tags, tv_numbers
        if job.tags is None:     # same recipe as tracker.compute_plan, which then reuses job.tags
            tags = parse_tags(job.release, job.first.stem)
            for key, value in mediainfo_tags(job.first).items():
                tags[key] = tags.get(key) or value
            job.tags = tags
        subtype = getattr(job, "subtype", "")
        tv = None if subtype in MOVIE_SUBTYPES else tv_numbers(job.sources, subtype in ANIME_SUBTYPES)
        season_tag = tv[2] if tv else ""
    size = 0
    for path in job.sources:
        try:
            size += path.stat().st_size
        except OSError:
            pass
    sources = getattr(job, "sources", []) or []
    return category, build_context(
        category, info=job.info, meta=job.meta, tags=job.tags, release=job.release,
        file_count=len(job.sources), total_size=size, season_tag=season_tag,
        links=job.links if links is None else links,
        movie_files=[path.name for path in sources] if category in PACK_CATEGORIES else None,
        movie_screenshots=getattr(job, "screenshot_groups", {}) if category in PACK_CATEGORIES else None)


# --------------------------------------------------------------------------- template language

_TOKEN_RE = re.compile(r"\{\{(.*?)\}\}", re.S)
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_MARK_EMPTY, _MARK_FILLED = "", ""
_BB_NAMES = "b|i|u|s|sup|sub|size|color|font|center|left|right|justify|quote|spoiler|code|pre|list|url"
_EMPTY_PAIR_RE = re.compile(r"\[(" + _BB_NAMES + r")(?:=[^\]]*)?\][ \t\n]*\[/\1\]", re.I)

# filter -> kind of argument: None, "text" or (min, max) for a whole number
FILTERS: dict[str, object] = {
    "default": "text", "upper": None, "lower": None,
    "wrap": (10, 200), "indent": (0, 40), "hang": (0, 40), "truncate": (4, 100_000),
}


def _parse_cond(rest: str, line: int) -> tuple[str, list[str]]:
    rest = rest.strip()
    if not rest:
        raise TemplateError(f"Line {line}: a condition needs a variable name")
    tokens = re.split(r"\s+(and|or)\s+", rest, flags=re.I)
    names, ops = tokens[0::2], {o.lower() for o in tokens[1::2]}
    if len(ops) > 1:
        raise TemplateError(f"Line {line}: use either 'and' or 'or' in one condition, not both")
    for name in names:
        if not _NAME_RE.match(name):
            raise TemplateError(f"Line {line}: '{name}' is not a valid variable name")
    return (ops.pop() if ops else "or"), names


def _parse_var(body: str, line: int) -> tuple:
    parts = [p.strip() for p in body.split("|")]
    name = parts[0]
    if not _NAME_RE.match(name):
        raise TemplateError(f"Line {line}: '{name}' is not a valid variable name")
    filters = []
    for part in parts[1:]:
        fname, _, arg = part.partition(":")
        fname = fname.strip().lower()
        if fname not in FILTERS:
            raise TemplateError(f"Line {line}: unknown filter '{fname}' (use: " + ", ".join(FILTERS) + ")")
        spec = FILTERS[fname]
        if spec is None:
            filters.append((fname, None))
        elif spec == "text":
            if not arg.strip():
                raise TemplateError(f"Line {line}: '{fname}' needs a value, e.g. {fname}:N/A")
            filters.append((fname, arg.strip()))
        else:
            lo, hi = spec  # type: ignore[misc]
            try:
                number = int(arg.strip())
            except ValueError:
                raise TemplateError(f"Line {line}: '{fname}' needs a whole number, e.g. {fname}:{lo}") from None
            if not lo <= number <= hi:
                raise TemplateError(f"Line {line}: '{fname}' must be between {lo} and {hi}")
            filters.append((fname, number))
    return ("v", name, filters, line)


def compile_template(text: str) -> list:
    """Parse into nodes: ("t", text) | ("v", name, filters, line) | conditional frame (dict)."""
    text = _PUA_RE.sub("", text)
    root: list = []
    stack: list[dict] = []
    cur = root
    pos = 0

    def line_of(index: int) -> int:
        return text.count("\n", 0, index) + 1

    for m in _TOKEN_RE.finditer(text):
        if m.start() > pos:
            cur.append(("t", text[pos:m.start()]))
        pos = m.end()
        line = line_of(m.start())
        body = m.group(1).strip()
        if not body:
            raise TemplateError(f"Line {line}: empty placeholder")
        if body[0] == "#":
            word, _, rest = body[1:].strip().partition(" ")
            word = word.lower()
            if word not in ("if", "unless"):
                raise TemplateError(f"Line {line}: unknown block '#{word}' (use #if or #unless)")
            mode, names = _parse_cond(rest, line)
            frame = {"word": word, "negate": word == "unless", "mode": mode, "names": names,
                     "then": [], "other": None, "line": line}
            frame["cur"] = frame["then"]
            cur.append(frame)
            stack.append(frame)
            cur = frame["then"]
        elif body.lower() == "else":
            if not stack or stack[-1]["other"] is not None:
                raise TemplateError(f"Line {line}: {{{{else}}}} without an open {{{{#if}}}}")
            stack[-1]["other"] = []
            stack[-1]["cur"] = cur = stack[-1]["other"]
        elif body[0] == "/":
            word = body[1:].strip().lower()
            if not stack or stack[-1]["word"] != word:
                raise TemplateError(f"Line {line}: {{{{/{word}}}}} has no matching {{{{#{word}}}}}")
            stack.pop()
            cur = stack[-1]["cur"] if stack else root
        else:
            cur.append(_parse_var(body, line))
    tail = text[pos:]
    if "{{" in tail:
        raise TemplateError(f"Line {line_of(pos + tail.index('{{'))}: '{{{{' is never closed with '}}}}'")
    if tail:
        cur.append(("t", tail))
    if stack:
        raise TemplateError(f"Line {stack[-1]['line']}: {{{{#{stack[-1]['word']}}}}} is never closed")
    return root


def _wrap(value: str, width: int) -> str:
    return "\n".join(
        textwrap.fill(p, width=width, break_long_words=False, break_on_hyphens=False) if p.strip() else ""
        for p in value.split("\n"))


def _indent(value: str, spaces: int, skip_first: bool = False) -> str:
    pad = " " * spaces
    return "\n".join(line if (i == 0 and skip_first) or not line.strip() else pad + line
                     for i, line in enumerate(value.split("\n")))


def _apply(value: str, filters: list) -> str:
    for name, arg in filters:
        if name == "default":
            value = value if value.strip() else str(arg)
        elif name == "upper":
            value = value.upper()
        elif name == "lower":
            value = value.lower()
        elif name == "wrap":
            value = _wrap(value, int(arg))
        elif name == "indent":
            value = _indent(value, int(arg))
        elif name == "hang":
            value = _indent(value, int(arg), skip_first=True)
        elif name == "truncate" and len(value) > int(arg):
            value = value[:int(arg) - 3].rstrip() + "..."
    return value


def _walk(nodes: list, ctx: dict, out: list, used: dict, empty: dict, unknown: dict) -> None:
    for node in nodes:
        if isinstance(node, dict):
            for name in node["names"]:
                if name not in KNOWN:
                    unknown[name] = True
            flags = [bool(str(ctx.get(n, "")).strip()) for n in node["names"]]
            hit = all(flags) if node["mode"] == "and" else any(flags)
            branch = node["then"] if hit != node["negate"] else (node["other"] or [])
            _walk(branch, ctx, out, used, empty, unknown)
        elif node[0] == "t":
            out.append(node[1])
        else:
            _, name, filters, _line = node
            if name not in KNOWN:
                unknown[name] = True
            raw = _PUA_RE.sub("", str(ctx.get(name, "") or ""))
            used[name] = True
            if not raw.strip():
                empty[name] = True
            value = _apply(raw, filters)
            out.append((_MARK_FILLED if value.strip() else _MARK_EMPTY) + value)


@dataclass
class Rendered:
    text: str
    used: list[str]
    empty: list[str]
    unknown: list[str]


def render(template: str, ctx: dict) -> Rendered:
    nodes = compile_template(template)
    out: list[str] = []
    used: dict = {}
    empty: dict = {}
    unknown: dict = {}
    _walk(nodes, ctx, out, used, empty, unknown)
    lines = []
    for line in "".join(out).split("\n"):
        if _MARK_EMPTY in line and _MARK_FILLED not in line:
            continue                       # every variable on this line was empty
        lines.append(_PUA_RE.sub("", line).rstrip())
    text = "\n".join(lines)
    previous = None
    while previous != text:                # nested empty pairs collapse one layer at a time
        previous, text = text, _EMPTY_PAIR_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return Rendered(text, list(used), [n for n in empty if n in used], list(unknown))


# --------------------------------------------------------------------------- linting

_BB_TAG_RE = re.compile(r"\[(/?)(" + _BB_NAMES + r"|img|\*|hr)(?:=([^\]]*))?\]", re.I)
_PATH_RE = re.compile(r"(?:/home/|/Users/|/mnt/|/srv/|/media/|/root/|[A-Za-z]:\\Users\\)[^\s\[\]]*")
_NO_CLOSE = {"*", "hr"}


def lint_template(template: str, category: str | None = None) -> list[dict]:
    """Template-level notes: variables that do not exist or have no data for this category."""
    nodes = compile_template(template)
    names: dict = {}

    def collect(items: list) -> None:
        for node in items:
            if isinstance(node, dict):
                names.update(dict.fromkeys(node["names"]))
                collect(node["then"])
                collect(node["other"] or [])
            elif node[0] == "v":
                names[node[1]] = True
    collect(nodes)
    notes = []
    for name in names:
        if name not in KNOWN:
            notes.append({"level": "warn", "message": f"Unknown variable {{{{{name}}}}} - it will always be empty."})
        elif category and category not in VAR_BY_KEY[name].cats:
            notes.append({"level": "info",
                          "message": f"{{{{{name}}}}} has no data for {CATEGORIES.get(category, category)} uploads."})
    return notes


def lint_output(text: str) -> list[dict]:
    """Problems in the finished BBCode, written the way a tracker moderator would flag them."""
    notes: list[dict] = []
    if len(text) > MAX_DESCRIPTION:
        notes.append({"level": "error",
                      "message": f"The description is {len(text):,} characters; the upload form accepts {MAX_DESCRIPTION:,}."})
    elif len(text) > WARN_DESCRIPTION:
        notes.append({"level": "warn", "message": f"The description is {len(text):,} characters - trackers may truncate it."})

    stack: list[str] = []
    pos, problems = 0, set()
    while True:
        m = _BB_TAG_RE.search(text, pos)
        if not m:
            break
        pos = m.end()
        closing, name = m.group(1) == "/", m.group(2).lower()
        if name in _NO_CLOSE:
            continue
        if not closing:
            stack.append(name)
            if name in ("code", "pre"):            # contents are literal: skip to the closing tag
                end = re.search(r"\[/" + name + r"\]", text[pos:], re.I)
                if end:
                    pos += end.end()
                    stack.pop()
            continue
        if name in stack:
            while stack and stack[-1] != name:
                problems.add(f"[{stack.pop()}] is never closed")
            stack.pop()
        else:
            problems.add(f"[/{name}] has no matching opening tag")
    problems.update(f"[{name}] is never closed" for name in stack)
    for problem in sorted(problems):
        notes.append({"level": "warn", "message": "Unbalanced BBCode: " + problem + "."})

    images = re.findall(r"\[img(?:=[^\]]*)?\]\s*([^\[\s]+)", text, re.I)
    plain = [u for u in images if u.lower().startswith("http://")]
    if plain:
        notes.append({"level": "warn", "message": f"{len(plain)} image(s) use http:// - most trackers block mixed content, use https."})
    if len(images) > 40:
        notes.append({"level": "warn", "message": f"{len(images)} images - consider fewer or thumbnails."})
    if m := _PATH_RE.search(text):
        notes.append({"level": "warn", "message": f"Looks like a local path ({m.group(0)[:40]}) - remove private paths and usernames."})
    big = [int(n) for n in re.findall(r"\[size=(\d+)\]", text, re.I) if int(n) > 30]
    if big:
        notes.append({"level": "info", "message": f"[size={max(big)}] is very large; headings of 20-26 read better."})
    wide = 0
    for block in re.findall(r"\[(?:code|pre)\](.*?)\[/(?:code|pre)\]", text, re.I | re.S):
        wide += sum(1 for line in block.split("\n") if len(line) > NFO_COLUMNS)
    if wide:
        notes.append({"level": "info", "message": f"{wide} line(s) inside [code]/[pre] are wider than {NFO_COLUMNS} columns (NFO convention); use |wrap:N."})
    return notes


# --------------------------------------------------------------------------- presets

_CLASSIC_FOOTER = """
{{#if screenshots}}
[center][b]Screenshots[/b]
{{screenshots}}[/center]
{{/if}}

{{credit}}"""

_VIDEO_LINKS = """
{{#if tmdb_url or imdb_url or tvdb_url}}
[b]Links[/b]
[b]TMDB:[/b] {{tmdb_url}}
[b]IMDb:[/b] {{imdb_url}}
[b]TVDB:[/b] {{tvdb_url}}
{{/if}}
"""

_VIDEO_RELEASE = """
{{#if source or resolution or video_codec or audio}}
[b]Release[/b]
[b]Source:[/b] {{source}}
[b]Resolution:[/b] {{resolution}}
[b]Video:[/b] {{video_codec}}{{#if hdr}} {{hdr}}{{/if}}
[b]Audio:[/b] {{audio}}
[b]Edition:[/b] {{edition}}
[b]Group:[/b] {{group}}
[b]Size:[/b] {{total_size}}
{{/if}}
"""

_MOVIE_CLASSIC = """[center]
[size=26][b][color=#2be598]{{title_year}}[/color][/b][/size]
[i]{{tagline}}[/i]

{{poster}}
[/center]

{{#if overview}}
[b]Synopsis[/b]
{{overview}}
{{/if}}

[b]Details[/b]
[b]Original title:[/b] {{original_title}}
[b]Genres:[/b] {{genres}}
[b]Runtime:[/b] {{runtime}}
[b]Rating:[/b] {{rating}}{{#if votes}} ({{votes}} votes){{/if}}
[b]Release date:[/b] {{release_date}}
[b]Language:[/b] {{language}}
[b]Country:[/b] {{countries}}
[b]Director:[/b] {{directors}}
[b]Cast:[/b] {{cast}}
[b]Website:[/b] {{homepage}}
""" + _VIDEO_LINKS + _VIDEO_RELEASE + _CLASSIC_FOOTER

_TV_CLASSIC = """[center]
[size=26][b][color=#2be598]{{title_year}}[/color][/b][/size]
{{#if season_tag}}[size=18][b]{{season_tag}}[/b][/size]{{/if}}
[i]{{tagline}}[/i]

{{poster}}
[/center]

{{#if overview}}
[b]Synopsis[/b]
{{overview}}
{{/if}}

[b]Details[/b]
[b]Genres:[/b] {{genres}}
[b]Network:[/b] {{networks}}
[b]Status:[/b] {{status}}
[b]Seasons:[/b] {{seasons}}
[b]Episodes:[/b] {{episodes}}
[b]Episode runtime:[/b] {{runtime}}
[b]First aired:[/b] {{release_date}}
[b]Rating:[/b] {{rating}}{{#if votes}} ({{votes}} votes){{/if}}
[b]Language:[/b] {{language}}
[b]Country:[/b] {{countries}}
[b]Created by:[/b] {{creators}}
[b]Cast:[/b] {{cast}}
[b]Website:[/b] {{homepage}}
""" + _VIDEO_LINKS + _VIDEO_RELEASE + _CLASSIC_FOOTER

_MOVIE_NFO = """[center][b]{{release_name}}[/b]
{{poster}}[/center]

[code]
============================================================
 {{title_year}}
============================================================

 Source .....: {{source}}
 Resolution .: {{resolution}}
 Video ......: {{video_codec}}
 HDR ........: {{hdr}}
 Audio ......: {{audio}}
 Edition ....: {{edition}}
 Size .......: {{total_size}}
 Files ......: {{file_count}}
 Group ......: {{group}}

 Genre ......: {{genres|wrap:60|hang:15}}
 Runtime ....: {{runtime}}
 Rating .....: {{rating}}
 Language ...: {{language}}
 Country ....: {{countries|wrap:60|hang:15}}
 Director ...: {{directors|wrap:60|hang:15}}
 Cast .......: {{cast|wrap:60|hang:15}}
 IMDb .......: {{imdb_url}}
 TMDB .......: {{tmdb_url}}
{{#if overview}}

 SYNOPSIS
 --------
{{overview|wrap:70|indent:1}}
{{/if}}
============================================================
[/code]
{{#if screenshots}}

[center]{{screenshots}}[/center]
{{/if}}

{{credit}}"""

_MOVIEPACK_CLASSIC = """[center][size=26][b][color=#2be598]Movie Pack[/color][/b][/size]
[size=20][b]{{title_year}}[/b][/size]
{{poster}}[/center]

[b]Movie files[/b]
[code]
{{movie_filenames}}
[/code]

{{movie_pack_classic}}

{{credit}}"""

_MOVIEPACK_NFO = """[center][b]{{release_name}}[/b]
[size=20][b]Movie Pack[/b][/size]
{{poster}}[/center]

[b]Movie files[/b]
[code]
{{movie_filenames}}
[/code]

{{movie_pack_nfo}}

{{credit}}"""

_ANIME_MOVIEPACK_CLASSIC = _MOVIEPACK_CLASSIC.replace("Movie Pack", "Anime Movie Pack")
_ANIME_MOVIEPACK_NFO = _MOVIEPACK_NFO.replace("Movie Pack", "Anime Movie Pack")

_TV_NFO = """[center][b]{{release_name}}[/b]
{{poster}}[/center]

[code]
============================================================
 {{title_year}}{{#if season_tag}} {{season_tag}}{{/if}}
============================================================

 Source .....: {{source}}
 Resolution .: {{resolution}}
 Video ......: {{video_codec}}
 HDR ........: {{hdr}}
 Audio ......: {{audio}}
 Edition ....: {{edition}}
 Size .......: {{total_size}}
 Files ......: {{file_count}}
 Group ......: {{group}}

 Genre ......: {{genres|wrap:60|hang:15}}
 Status .....: {{status}}
 Seasons ....: {{seasons}}
 Episodes ...: {{episodes}}
 Runtime ....: {{runtime}}
 Rating .....: {{rating}}
 Language ...: {{language}}
 Country ....: {{countries|wrap:60|hang:15}}
 Network ....: {{networks|wrap:60|hang:15}}
 Created by .: {{creators|wrap:60|hang:15}}
 Cast .......: {{cast|wrap:60|hang:15}}
 TVDB .......: {{tvdb_url}}
 IMDb .......: {{imdb_url}}
 TMDB .......: {{tmdb_url}}
{{#if overview}}

 SYNOPSIS
 --------
{{overview|wrap:70|indent:1}}
{{/if}}
============================================================
[/code]
{{#if screenshots}}

[center]{{screenshots}}[/center]
{{/if}}

{{credit}}"""

_MUSIC_ALBUM = """[center]
{{cover}}
[size=24][b]{{#if creator}}{{creator}} - {{/if}}{{title}}[/b][/size]
[i]{{year}}[/i]
[/center]

[b]Album info[/b]
[b]Artist:[/b] {{creator}}
[b]Album:[/b] {{title}}
[b]Year:[/b] {{year}}
[b]Label:[/b] {{label}}
[b]Country:[/b] {{country}}
[b]Genre:[/b] {{genres}}
[b]Type:[/b] {{release_type}}
[b]Source format:[/b] {{format}}
[b]Audio format:[/b] {{file_format}}
[b]Barcode:[/b] {{barcode}}
[b]Tracks:[/b] {{track_count}}
[b]Size:[/b] {{total_size}}

{{#if tracklist}}
[b]Tracklist[/b]
[code]
{{tracklist}}
[/code]
{{/if}}

[b]MusicBrainz:[/b] {{source_url}}

{{credit}}"""

_MUSIC_NFO = """[center][b]{{release_name}}[/b]
{{cover}}[/center]

[code]
============================================================
 {{#if creator}}{{creator}} - {{/if}}{{title}}
============================================================

 Artist .....: {{creator|wrap:60|hang:15}}
 Album ......: {{title|wrap:60|hang:15}}
 Year .......: {{year}}
 Genre ......: {{genres|wrap:60|hang:15}}
 Label ......: {{label|wrap:60|hang:15}}
 Country ....: {{country}}
 Type .......: {{release_type}}
 Format .....: {{format}}
 File format : {{file_format}}
 Barcode ....: {{barcode}}
 Tracks .....: {{track_count}}
 Files ......: {{file_count}}
 Size .......: {{total_size}}
 MusicBrainz : {{source_url}}
============================================================
[/code]
{{#if tracklist}}

[b]Tracklist[/b]
[code]
{{tracklist}}
[/code]
{{/if}}

{{credit}}"""

_AUDIOBOOK = """[center]
{{cover}}
[size=24][b]{{title}}[/b][/size]
[i]{{#if creator}}by {{creator}}{{/if}}{{#if year}} ({{year}}){{/if}}[/i]
[/center]

{{#if overview}}
[b]Description[/b]
{{overview}}
{{/if}}

[b]Details[/b]
[b]Author:[/b] {{creator}}
[b]Narrator:[/b] {{narrator}}
[b]Publisher:[/b] {{publisher}}
[b]ISBN:[/b] {{isbn}}
[b]Language:[/b] {{language}}
[b]Subjects:[/b] {{subjects}}
[b]Format:[/b] {{file_format}}
[b]Files:[/b] {{file_count}}
[b]Size:[/b] {{total_size}}

[b]Open Library:[/b] {{source_url}}

{{credit}}"""

_AUDIOBOOK_NFO = """[center][b]{{release_name}}[/b]
{{cover}}[/center]

[code]
============================================================
 {{title_year}}
============================================================

 Author .....: {{creator|wrap:60|hang:15}}
 Narrator ...: {{narrator|wrap:60|hang:15}}
 Publisher ..: {{publisher|wrap:60|hang:15}}
 ISBN .......: {{isbn}}
 Language ...: {{language}}
 Subjects ...: {{subjects|wrap:60|hang:15}}
 Format .....: {{file_format}}
 Files ......: {{file_count}}
 Size .......: {{total_size}}
 OpenLibrary : {{source_url}}
{{#if overview}}

 DESCRIPTION
 -----------
{{overview|wrap:70|indent:1}}
{{/if}}
============================================================
[/code]

{{credit}}"""

_BOOK = """[center]
{{cover}}
[size=24][b]{{title}}[/b][/size]
[i]{{#if creator}}by {{creator}}{{/if}}{{#if year}} ({{year}}){{/if}}[/i]
[/center]

{{#if overview}}
[b]Description[/b]
{{overview}}
{{/if}}

[b]Details[/b]
[b]Author:[/b] {{creator}}
[b]Publisher:[/b] {{publisher}}
[b]ISBN:[/b] {{isbn}}
[b]Pages:[/b] {{pages}}
[b]Language:[/b] {{language}}
[b]Subjects:[/b] {{subjects}}
[b]Format:[/b] {{file_format}}
[b]Size:[/b] {{total_size}}

[b]Open Library:[/b] {{source_url}}

{{credit}}"""

_BOOK_NFO = """[center][b]{{release_name}}[/b]
{{cover}}[/center]

[code]
============================================================
 {{title_year}}
============================================================

 Author .....: {{creator|wrap:60|hang:15}}
 Publisher ..: {{publisher|wrap:60|hang:15}}
 ISBN .......: {{isbn}}
 Pages ......: {{pages}}
 Editions ...: {{edition_count}}
 Language ...: {{language}}
 Subjects ...: {{subjects|wrap:60|hang:15}}
 Format .....: {{file_format}}
 Files ......: {{file_count}}
 Size .......: {{total_size}}
 OpenLibrary : {{source_url}}
{{#if overview}}

 DESCRIPTION
 -----------
{{overview|wrap:70|indent:1}}
{{/if}}
============================================================
[/code]

{{credit}}"""

_BUILTIN = [
    ("builtin-movie-classic", "Classic", "movie", _MOVIE_CLASSIC),
    ("builtin-movie-nfo", "Scene / NFO style", "movie", _MOVIE_NFO),
    ("builtin-moviepack-classic", "Classic", "moviepack", _MOVIEPACK_CLASSIC),
    ("builtin-moviepack-nfo", "Scene / NFO style", "moviepack", _MOVIEPACK_NFO),
    ("builtin-tv-classic", "Classic", "tv", _TV_CLASSIC),
    ("builtin-tv-nfo", "Scene / NFO style", "tv", _TV_NFO),
    ("builtin-anime-classic", "Classic", "anime", _TV_CLASSIC),
    ("builtin-anime-nfo", "Scene / NFO style", "anime", _TV_NFO),
    ("builtin-animemovie-classic", "Classic", "animemovie", _MOVIE_CLASSIC),
    ("builtin-animemovie-nfo", "Scene / NFO style", "animemovie", _MOVIE_NFO),
    ("builtin-animemoviepack-classic", "Classic", "animemoviepack", _ANIME_MOVIEPACK_CLASSIC),
    ("builtin-animemoviepack-nfo", "Scene / NFO style", "animemoviepack", _ANIME_MOVIEPACK_NFO),
    ("builtin-music-album", "Album", "music", _MUSIC_ALBUM),
    ("builtin-music-nfo", "Scene / NFO style", "music", _MUSIC_NFO),
    ("builtin-audiobook-classic", "Classic", "audiobook", _AUDIOBOOK),
    ("builtin-audiobook-nfo", "Scene / NFO style", "audiobook", _AUDIOBOOK_NFO),
    ("builtin-book-classic", "Classic", "book", _BOOK),
    ("builtin-book-nfo", "Scene / NFO style", "book", _BOOK_NFO),
]

_lock = threading.RLock()


def builtin_presets() -> list[dict]:
    return [{"id": pid, "name": name, "category": cat, "template": tpl.strip("\n"), "builtin": True, "updated": 0}
            for pid, name, cat, tpl in _BUILTIN]


def _read_store() -> dict:
    path = _preset_read_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    presets = [p for p in data.get("presets", []) if isinstance(p, dict)
               and isinstance(p.get("id"), str) and isinstance(p.get("template"), str)
               and p.get("category") in CATEGORIES and isinstance(p.get("name"), str)]
    assignments = data.get("assignments") if isinstance(data.get("assignments"), dict) else {}
    return {"version": 1, "presets": presets,
            "assignments": {k: v for k, v in assignments.items() if k in CATEGORIES and isinstance(v, str)}}


def _write_store(store: dict) -> None:
    PRESET_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PRESET_FILE.with_name(f"{PRESET_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, PRESET_FILE)


def _preset_read_path() -> Path:
    """Move a legacy root-level preset file into cfg, preserving it if a move is blocked."""
    if os.environ.get("AAODF_PRESETS") or PRESET_FILE.exists():
        return PRESET_FILE
    for legacy in LEGACY_PRESET_FILES:
        if not legacy.is_file():
            continue
        try:
            PRESET_FILE.parent.mkdir(parents=True, exist_ok=True)
            os.replace(legacy, PRESET_FILE)
            return PRESET_FILE
        except FileNotFoundError:              # another process may have moved it first
            return PRESET_FILE
        except OSError:
            return legacy
    return PRESET_FILE


def _public(preset: dict) -> dict:
    return {"id": preset["id"], "name": preset["name"], "category": preset["category"],
            "template": preset["template"], "builtin": bool(preset.get("builtin")),
            "updated": preset.get("updated", 0)}


def list_presets() -> dict:
    with _lock:
        store = _read_store()
        every = builtin_presets() + [dict(p, builtin=False) for p in store["presets"]]
        ids = {p["id"]: p for p in every}
        assignments = {c: pid for c, pid in store["assignments"].items()
                       if pid in ids and ids[pid]["category"] == c}
        return {"presets": [_public(p) for p in every], "assignments": assignments}


def get_preset(preset_id: str) -> dict | None:
    return next((p for p in list_presets()["presets"] if p["id"] == preset_id), None)


def active_preset(category: str) -> dict | None:
    data = list_presets()
    pid = data["assignments"].get(category)
    return next((p for p in data["presets"] if p["id"] == pid), None) if pid else None


def validate_preset(name: object, category: object, template: object) -> tuple[str, str, str]:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise ValueError("The preset name must be 1-80 characters")
    if category not in CATEGORIES:
        raise ValueError("Unknown category: " + str(category))
    if not isinstance(template, str) or len(template) > MAX_TEMPLATE:
        raise ValueError(f"The template must be text of at most {MAX_TEMPLATE:,} characters")
    template = _PUA_RE.sub("", template.replace("\r\n", "\n").replace("\r", "\n"))
    compile_template(template)                     # raises TemplateError with the line number
    return name.strip(), str(category), template


def save_preset(preset_id: str | None, name: object, category: object, template: object) -> dict:
    """Create a preset (no id) or update a user preset. Built-in presets are read-only."""
    name, category, template = validate_preset(name, category, template)
    with _lock:
        store = _read_store()
        if preset_id and preset_id.startswith("builtin-"):
            raise ValueError("Built-in presets are read-only - duplicate it with 'Save as new'")
        if preset_id:
            existing = next((p for p in store["presets"] if p["id"] == preset_id), None)
            if existing is None:
                raise KeyError("No such preset")
            if existing["category"] != category:
                store["assignments"] = {c: p for c, p in store["assignments"].items() if p != preset_id}
            existing.update(name=name, category=category, template=template, updated=int(time.time()))
            saved = existing
        else:
            if len(store["presets"]) >= MAX_PRESETS:
                raise ValueError(f"At most {MAX_PRESETS} presets can be saved")
            saved = {"id": "u-" + secrets.token_hex(5), "name": name, "category": category,
                     "template": template, "updated": int(time.time())}
            store["presets"].append(saved)
        _write_store(store)
        return _public(dict(saved, builtin=False))


def delete_preset(preset_id: str) -> None:
    if preset_id.startswith("builtin-"):
        raise ValueError("Built-in presets cannot be deleted")
    with _lock:
        store = _read_store()
        if not any(p["id"] == preset_id for p in store["presets"]):
            raise KeyError("No such preset")
        store["presets"] = [p for p in store["presets"] if p["id"] != preset_id]
        store["assignments"] = {c: p for c, p in store["assignments"].items() if p != preset_id}
        _write_store(store)


def assign_preset(category: object, preset_id: object) -> dict:
    """Use `preset_id` for new uploads of `category`; an empty id goes back to the field-based generator."""
    if category not in CATEGORIES:
        raise ValueError("Unknown category: " + str(category))
    with _lock:
        store = _read_store()
        if preset_id:
            found = get_preset(str(preset_id))
            if found is None:
                raise KeyError("No such preset")
            if found["category"] != category:
                raise ValueError("That preset belongs to a different category")
            store["assignments"][str(category)] = found["id"]
        else:
            store["assignments"].pop(str(category), None)
        _write_store(store)
    return list_presets()


def export_presets() -> dict:
    with _lock:
        store = _read_store()
    return {"format": "aaodf-description-presets", "version": 1,
            "presets": [{"name": p["name"], "category": p["category"], "template": p["template"]}
                        for p in store["presets"]]}


def import_presets(data: object) -> list[dict]:
    """Add presets from an export. All-or-nothing: one bad preset rejects the file. Always new ids."""
    if not isinstance(data, dict) or data.get("format") != "aaodf-description-presets" or data.get("version") != 1:
        raise ValueError("This is not an AAODF description preset export")
    items = data.get("presets")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ValueError("The file has no preset list")
    cleaned = []
    for item in items:
        try:
            cleaned.append(validate_preset(item.get("name"), item.get("category"), item.get("template")))
        except ValueError as exc:
            raise ValueError(f"Preset '{str(item.get('name'))[:40]}': {exc}") from None
    with _lock:
        store = _read_store()
        if len(store["presets"]) + len(cleaned) > MAX_PRESETS:
            raise ValueError(f"At most {MAX_PRESETS} presets can be saved")
        added = []
        for name, category, template in cleaned:
            preset = {"id": "u-" + secrets.token_hex(5), "name": name, "category": category,
                      "template": template, "updated": int(time.time())}
            store["presets"].append(preset)
            added.append(_public(dict(preset, builtin=False)))
        _write_store(store)
    return added


# --------------------------------------------------------------------------- hooks used by the uploader

def render_for_job(job, links: list[str] | None = None) -> tuple[str, str] | None:
    """(description, preset name) when a preset is assigned to this job's category, else None.
    Raises on a broken preset; the caller falls back to the standard description."""
    category = category_for_job(job)
    preset = active_preset(category)
    if preset is None:
        return None
    _, ctx = context_from_job(job, links)
    text = render(preset["template"], ctx).text
    return (text, f"{CATEGORIES[category]} / {preset['name']}") if text else None


def save_context(job, links: list[str] | None = None) -> None:
    """Write the job's variables next to its torrent so the web UI can build a description at upload
    time. Best effort: a failure here must never interrupt an upload."""
    try:
        category, ctx = context_from_job(job, links)
        target = Path(job.out_dir) / CONTEXT_FILE
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps({"category": category, "release": job.release, "context": ctx}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, target)
    except Exception:       # noqa: BLE001
        pass


# --------------------------------------------------------------------------- sample data

_SAMPLE_LINKS = [f"[url=https://example.com/full{i}.png][img]https://example.com/thumb{i}.png[/img][/url]"
                 for i in range(1, 5)]


def sample_context(category: str) -> dict[str, str]:
    """Believable made-up data so a template can be tried before any API is queried."""
    if category in VIDEO:
        tv = category in _TV
        pack = category in PACK_CATEGORIES
        extra = {
            "original_title": "", "tagline": "Every harbor keeps a secret.", "genres": ["Drama", "Thriller"],
            "runtime_label": "45m" if tv else "2h 6m", "release_date": "2019-10-04", "status": "Ended" if tv else "Released",
            "original_language": "en", "countries": ["United States"], "networks": ["Example Network"] if tv else [],
            "creators": ["Alex Sample"] if tv else [], "directors": [] if tv else ["Jordan Example"],
            "cast": ["Sam Placeholder", "Riley Demo", "Casey Mock", "Morgan Test"],
            "number_of_seasons": 2 if tv else None, "number_of_episodes": 18 if tv else None,
            "homepage": "https://example.com/midnight-harbor", "rating": 7.8, "votes": 1234,
            "poster_url": "https://example.com/poster.jpg",
        }
        info = TmdbInfo(kind="tv" if tv else "movie", id=100001, title="Midnight Harbor", year=2019,
                        overview=("A retired dockmaster is pulled back into the town he left behind when a ship "
                                  "arrives with no crew and a cargo nobody ordered. Over one long night the "
                                  "harbor's oldest secrets come ashore."),
                        imdb_id=1234567, tvdb_id=765432 if tv else 0, extra=extra)
        tags = {"resolution": "1080p", "source": "BluRay", "remux": False, "audio": "DTS-HD MA 5.1",
                "video": "x265", "group": "EXAMPLE", "edition": None, "hdr": "HDR10"}
        name = "Midnight.Harbor." + ("S02.1080p.BluRay.x265-EXAMPLE" if tv else "2019.1080p.BluRay.x265-EXAMPLE")
        if pack:
            second_extra = dict(extra, genres=["Mystery", "Drama"], runtime_label="1h 52m",
                                release_date="2021-03-12", directors=["Morgan Example"],
                                cast=["Alex Sample", "Jamie Demo"], rating=7.4, votes=982)
            info.extra["pack_title"] = "Midnight Harbor Collection"
            info.extra["pack_movies"] = [
                {"title": "Midnight Harbor", "year": 2019, "overview": info.overview,
                 "extra": extra, "id": 100001, "imdb_id": 1234567,
                 "tmdb_url": "https://www.themoviedb.org/movie/100001",
                 "imdb_url": "https://www.imdb.com/title/tt1234567/"},
                {"title": "The Last Lighthouse", "year": 2021,
                 "overview": "A missing keeper's journal leads two strangers to the island where their families first met.",
                 "extra": second_extra, "id": 100002, "imdb_id": 7654321,
                 "tmdb_url": "https://www.themoviedb.org/movie/100002",
                 "imdb_url": "https://www.imdb.com/title/tt7654321/"},
            ]
            return build_context(
                category, info=info, tags=tags, release=name, file_count=2,
                total_size=24 * 1024 ** 3, links=_SAMPLE_LINKS,
                movie_files=["01.Midnight.Harbor.2019.1080p.BluRay.mkv",
                             "02.The.Last.Lighthouse.2021.1080p.BluRay.mkv"],
                movie_screenshots={0: _SAMPLE_LINKS[:2], 1: _SAMPLE_LINKS[2:]})
        return build_context(category, info=info, tags=tags, release=name, file_count=18 if tv else 1,
                             total_size=(38 if tv else 12) * 1024 ** 3, season_tag="S02" if tv else "",
                             links=_SAMPLE_LINKS)
    if category == "music":
        tracks = ["01. Harbor Lights (3:41)", "02. Salt and Rope (4:12)", "03. Low Tide (2:58)", "04. Foghorn (5:03)"]
        meta = MediaMeta(kind="music", source="musicbrainz", id="sample", title="Low Tide", creators="The Placeholders",
                         year=2021, overview="", url="https://musicbrainz.org/release/sample",
                         extra={"labels": ["Example Records"], "country": "US", "barcode": "000000000000",
                                "status": "Official", "formats": ["Digital Media"], "primary_type": "Album",
                                "genres": ["indie rock", "folk"], "track_count": 4, "tracklist": tracks,
                                "cover_url": "https://example.com/cover.jpg"})
        return build_context("music", meta=meta, tags={"format": "FLAC 16bit/44.1kHz"},
                             release="The Placeholders - Low Tide (2021) [FLAC]", file_count=4,
                             total_size=210 * 1024 ** 2)
    meta = MediaMeta(kind=category, source="openlibrary", id="OL1W", title="The Lighthouse Ledger",
                     creators="Robin Example", year=2018, overview="", url="https://openlibrary.org/works/OL1W",
                     extra={"isbn": "9780000000002", "subjects": ["Fiction", "Sea stories"], "edition_count": 6,
                            "cover_url": "https://example.com/cover.jpg", "publishers": ["Example Press"],
                            "pages": 352, "languages": ["eng"],
                            "description": "A keeper's logbook turns up decades late and rewrites the history of a small coastal town."})
    return build_context(category, meta=meta, tags={"format": "M4B" if category == "audiobook" else "EPUB",
                                                    "narrator": "Taylor Demo" if category == "audiobook" else ""},
                         release="Robin Example - The Lighthouse Ledger (2018)", file_count=1,
                         total_size=(420 if category == "audiobook" else 2) * 1024 ** 2)
