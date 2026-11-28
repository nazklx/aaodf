"""Torrent-description rendering from metadata returned by the supported providers."""
from __future__ import annotations

from .config import DESCRIPTION_FIELD_DEFAULTS, load_config
from .models import MediaMeta, TmdbInfo


def _preferences() -> dict:
    configured = load_config().get("description_fields")
    result = {}
    for kind, defaults in DESCRIPTION_FIELD_DEFAULTS.items():
        selected = configured.get(kind, {}) if isinstance(configured, dict) else {}
        if not isinstance(selected, dict):
            selected = {}
        result[kind] = {
            field: selected.get(field, enabled) if isinstance(selected.get(field, enabled), bool) else enabled
            for field, enabled in defaults.items()
        }
    return result


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _list(value: object) -> str:
    if isinstance(value, (list, tuple, set)):
        return ", ".join(dict.fromkeys(_text(item) for item in value if _text(item)))
    return _text(value)


def _image(url: object) -> str:
    source = _text(url)
    return f"[img]{source}[/img]" if source else ""


def _detail(label: str, value: object) -> str:
    text = _text(value)
    return f"[b]{label}:[/b] {text}" if text else ""


def _section(label: str, value: object) -> str:
    text = _text(value)
    return f"[b]{label}[/b]\n{text}" if text else ""


def _tmdb_links(info: TmdbInfo) -> dict[str, str]:
    links = {"tmdb": f"https://www.themoviedb.org/{info.kind}/{info.id}"}
    if info.imdb_id:
        links["imdb"] = f"https://www.imdb.com/title/tt{info.imdb_id:07d}/"
    if info.tvdb_id:
        links["tvdb"] = f"https://thetvdb.com/series/{info.tvdb_id}"
    return links


def video_description(info: TmdbInfo | None, release: str = "") -> str:
    """Render a conventional video description, using only enabled, available metadata."""
    fields = _preferences()["video"]
    extra = info.extra if info else {}
    title = info.title if info else _text(release)
    year = info.year if info else None
    heading = " ".join(part for part in (_text(title), f"({year})" if year and fields["year"] else "") if part)
    if not fields["title"]:
        heading = f"({year})" if year and fields["year"] else ""

    parts = []
    if heading:
        parts.append(f"[b][center][size=25][color=#2be598]{heading}[/color][/size][/center][/b]" + "\n")
    if fields["tagline"]:
        parts.append(_text(extra.get("tagline")))
    if fields["poster"]:
        parts.append(_image(extra.get("poster_url")))
    if fields["overview"] and info:
        parts.append(_section("Synopsis", info.overview) + "\n")

    details = [
        _detail("Genres", _list(extra.get("genres"))) if fields["genres"] else "",
        _detail("Runtime", extra.get("runtime_label")) if fields["runtime"] else "",
        _detail("Release date", extra.get("release_date")) if fields["release_date"] else "",
        _detail("Status", extra.get("status")) if fields["status"] else "",
        _detail("Original language", extra.get("original_language")) if fields["language"] else "",
        _detail("Country", _list(extra.get("countries"))) if fields["countries"] else "",
        _detail("Network", _list(extra.get("networks"))) if fields["networks"] else "",
        _detail("Created by", _list(extra.get("creators"))) if fields["creators"] else "",
        _detail("Seasons", extra.get("number_of_seasons")) if fields["seasons"] else "",
        _detail("Episodes", extra.get("number_of_episodes")) if fields["episodes"] else "",
        _detail("Official site", extra.get("homepage")) if fields["homepage"] else "",
    ]
    parts.extend(item for item in details if item)

    if info:
        links = _tmdb_links(info)
        link_lines = [
            _detail("TMDB", links.get("tmdb")) if fields["tmdb"] else "",
            _detail("IMDb", links.get("imdb")) if fields["imdb"] else "",
            _detail("TVDB", links.get("tvdb")) if fields["tvdb"] else "",
        ]
        link_lines = [line for line in link_lines if line]
        if link_lines:
            parts.append("\n[b]More information[/b]\n" + "\n\n".join(link_lines))

    return "\n".join(part for part in parts if part)


def media_description(meta: MediaMeta) -> str:
    """Render MusicBrainz or Open Library fields in a torrent-friendly layout."""
    kind = "music" if meta.kind == "music" else "book"
    fields = _preferences()[kind]
    extra = meta.extra
    title = _text(meta.title) if fields["title"] else ""
    creator_key = "creator" if kind == "music" else "author"
    creator = _text(meta.creators) if fields[creator_key] else ""
    heading = " — ".join(part for part in (creator, title) if part)
    if fields["year"] and meta.year:
        heading = f"{heading} ({meta.year})" if heading else str(meta.year)

    parts = []
    if fields["cover"]:
        parts.append(_image(extra.get("cover_url")))
    if heading:
        parts.append(f"[b]{heading}[/b]")

    if kind == "music":
        details = [
            _detail("Label", _list(extra.get("labels"))) if fields["label"] else "",
            _detail("Country", extra.get("country")) if fields["country"] else "",
            _detail("Barcode", extra.get("barcode")) if fields["barcode"] else "",
            _detail("Status", extra.get("status")) if fields["status"] else "",
            _detail("Format", _list(extra.get("formats"))) if fields["format"] else "",
            _detail("Type", extra.get("primary_type")) if fields["type"] else "",
            _detail("Genres", _list(extra.get("genres"))) if fields["genres"] else "",
            _detail("Tracks", extra.get("track_count")) if fields["track_count"] else "",
        ]
        parts.extend(item for item in details if item)
        if fields["tracklist"]:
            parts.append(_section("Tracklist", "\n".join(extra.get("tracklist") or [])))
    else:
        details = [
            _detail("Publisher", _list(extra.get("publishers"))) if fields["publisher"] else "",
            _detail("ISBN", extra.get("isbn")) if fields["isbn"] else "",
            _detail("Pages", extra.get("pages")) if fields["pages"] else "",
            _detail("Language", _list(extra.get("languages"))) if fields["language"] else "",
            _detail("Subjects", _list(extra.get("subjects"))) if fields["subjects"] else "",
            _detail("Editions", extra.get("edition_count")) if fields["edition_count"] else "",
        ]
        parts.extend(item for item in details if item)
        if fields["description"]:
            parts.append(_section("Description", extra.get("description")))

    source_label = meta.source_name
    if fields["source_link"]:
        parts.append(_detail(source_label, meta.url))
    return "\n\n".join(part for part in parts if part)


def screenshots_section(links: list[str]) -> str:
    """Return uploaded screenshot markup when that section is enabled."""
    if not links or not _preferences()["video"]["screenshots"]:
        return ""
    return "[b]Screenshots[/b]\n" + "\n".join(links)
