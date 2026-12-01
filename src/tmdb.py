from __future__ import annotations
import re
import requests
from .config import TMDB_API_KEY, load_config
from .models import TmdbInfo
from .core import ANIME_SUBTYPES, MOVIE_SUBTYPES, PACK_SUBTYPES, TV_SUBTYPES, short_msg

TMDB_API = "https://api.themoviedb.org/3"
_SEASON_RE = re.compile(r"\bS\d{1,2}(?:E\d{1,3})?\b|\bSeason \d+\b|\bComplete Series\b", re.I)
_STOP_RE = re.compile(r"\b(?:480|576|720|1080|2160)[pi]\b|\b4K\b|\bUHD\b|\b(?:BluRay|Blu-Ray|BDRip|BRRip|WEB-?DL|WEB-?Rip|HDTV|REMUX|DVDRip|HDRip)\b", re.I)
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
# Where an anime title ends: " - 05", "E05", "2nd Season", "S2".
_ANIME_CUT_RE = re.compile(
    r"\s-\s\d{1,4}(?:v\d)?(?![A-Za-z0-9])|(?<![A-Za-z0-9])(?:EP?|Episode)\s?\d{1,4}(?![A-Za-z0-9])|"
    r"\b\d{1,2}(?:st|nd|rd|th) Season\b|\bS\d{1,2}\b", re.I)
_YEAR_RANGE_RE = re.compile(r"\b((?:19|20)\d{2})\s*[-\u2013~]\s*(?:19|20)?\d{2,4}\b")
_PACK_WORD_RE = re.compile(
    r"\b(?:complete|collection|trilogy|duology|quadrilogy|pentalogy|hexalogy|anthology|saga|box\s?set|"
    r"pack|film series|movie series|movies|films)\b", re.I)
_LEADING_NUMBER_RE = re.compile(r"^\d{1,3}(?:\s*[-.)]\s*|\s+)")

def parse_release(release: str, anime: bool = False) -> tuple[str, int | None, bool]:
    text = re.sub(r"[{\[].*?[}\]]", " ", release)
    text = re.sub(r"[._()]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    cut = len(text)
    is_tv = False
    if m := _SEASON_RE.search(text):
        is_tv = True
        cut = m.start()
    if m := _STOP_RE.search(text):
        cut = min(cut, m.start())
    if anime and (m := _ANIME_CUT_RE.search(text)):
        cut = min(cut, m.start())
    head = text[:cut].strip()

    year = None
    years = [m for m in _YEAR_RE.finditer(head) if m.start() > 0]
    if years:
        year = int(years[-1].group())
        head = head[: years[-1].start()]
    return head.strip(" -") or text, year, is_tv

def parse_pack_release(release: str) -> tuple[str, str, int | None]:
    """(search title, display title, first year) of a movie pack folder name:
    "The.Matrix.Trilogy.1999-2003.1080p.BluRay-GRP" -> ("The Matrix", "The Matrix Trilogy", 1999)."""
    text = re.sub(r"[{\[].*?[}\]]", " ", release)
    text = re.sub(r"[._()]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    year = None
    if m := _YEAR_RANGE_RE.search(text):
        year, text = int(m.group(1)), text[:m.start()] + " " + text[m.end():]
    if m := _STOP_RE.search(text):
        text = text[:m.start()]
    if year is None and (years := [m for m in _YEAR_RE.finditer(text) if m.start() > 0]):
        year, text = int(years[0].group()), text[:years[0].start()]
    display = re.sub(r"\s+", " ", text).strip(" -") or release
    search = re.sub(r"\s+", " ", _PACK_WORD_RE.sub(" ", display)).strip(" -") or display
    return search, display, year

def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in ("the", "a", "an", "collection")}

def tmdb_get(path: str, params: dict) -> dict:
    # Read the key per request so a key saved in the web UI works without restarting the server.
    key = str(load_config().get("tmdb_api_key") or TMDB_API_KEY or "").strip()
    headers = {"Accept": "application/json"}
    params = dict(params)
    if key.count(".") == 2:
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    r = requests.get(f"{TMDB_API}{path}", params=params, headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()

def tmdb_find(title: str, year: int | None, is_tv: bool, only: str | None = None) -> TmdbInfo | None:
    """First TMDB match. `only` ("tv" / "movie") searches that type alone instead of falling back to the other."""
    for kind in ((only,) if only else ("tv", "movie") if is_tv else ("movie", "tv")):
        params = {"query": title, "include_adult": "false"}
        if year:
            params["first_air_date_year" if kind == "tv" else "year"] = year
        results = tmdb_get(f"/search/{kind}", params).get("results") or []
        if not results:
            continue
        top = results[0]
        date = (top.get("first_air_date") or top.get("release_date") or "")[:4]
        return TmdbInfo(
            kind=kind,
            id=int(top["id"]),
            title=top.get("name") or top.get("title") or title,
            year=int(date) if date.isdigit() else None,
            overview=(top.get("overview") or "").strip(),
        )
    return None

def tmdb_find_collection(title: str) -> TmdbInfo | None:
    """A TMDB movie collection whose name matches `title`, as its first movie (the tracker needs a
    movie id) carrying the collection's name and overview. None when nothing convincing matches."""
    results = tmdb_get("/search/collection", {"query": title, "include_adult": "false"}).get("results") or []
    wanted = _tokens(title)
    for top in results[:3]:
        name = top.get("name") or ""
        if not (_tokens(name) and _tokens(name) <= wanted):
            continue
        data = tmdb_get(f"/collection/{top['id']}", {})
        parts = [p for p in data.get("parts") or [] if isinstance(p, dict) and p.get("id")]
        if not parts:
            continue
        parts.sort(key=lambda p: (p.get("release_date") or "9999", p["id"]))
        date = (parts[0].get("release_date") or "")[:4]
        return TmdbInfo(
            kind="movie", id=int(parts[0]["id"]), title=data.get("name") or name,
            year=int(date) if date.isdigit() else None,
            overview=(data.get("overview") or parts[0].get("overview") or "").strip())
    return None

def tmdb_find_pack(release: str, names: list[str], anime: bool) -> tuple[TmdbInfo | None, str]:
    """TMDB match for a movie pack. The pack may be one series (matched as a collection) or unrelated
    movies (matched through the file names, first file first). Returns (match, title to name the pack by)."""
    search, display, year = parse_pack_release(release)
    print(f'Searching TMDB for movie collection "{search}"...')
    info = tmdb_find_collection(search)
    if info:
        return info, info.title
    info = tmdb_find(search, year, False, only="movie")
    if info:
        return info, display
    for name in names[:5]:
        title, file_year, _ = parse_release(_LEADING_NUMBER_RE.sub("", name), anime=anime)
        if title and (info := tmdb_find(title, file_year, False, only="movie")):
            print(f'Matched through file name "{name}".')
            return info, display
    return None, display

def tmdb_external_ids(info: TmdbInfo) -> None:
    data = tmdb_get(f"/{info.kind}/{info.id}/external_ids", {})
    imdb = str(data.get("imdb_id") or "")
    info.imdb_id = int(imdb[2:]) if imdb[:2] == "tt" and imdb[2:].isdigit() else 0
    info.tvdb_id = int(data.get("tvdb_id") or 0)

def tmdb_details(info: TmdbInfo) -> None:
    """Fetch the detail fields used by the description customizer."""
    data = tmdb_get(f"/{info.kind}/{info.id}", {"append_to_response": "credits"})
    credits = data.get("credits") if isinstance(data.get("credits"), dict) else {}
    runtime = data.get("runtime")
    if not runtime:
        runtimes = data.get("episode_run_time") or []
        runtime = runtimes[0] if runtimes else None
    try:
        minutes = int(runtime) if runtime else 0
    except (TypeError, ValueError):
        minutes = 0
    runtime_label = f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m" if minutes else ""
    countries = data.get("production_countries") or []
    if info.kind == "tv":
        countries = data.get("origin_country") or countries
    if countries and isinstance(countries[0], dict):
        countries = [country.get("name") or country.get("iso_3166_1") for country in countries]
    info.extra = {
        "tagline": (data.get("tagline") or "").strip(),
        "genres": [genre.get("name") for genre in data.get("genres") or [] if genre.get("name")],
        "runtime_label": runtime_label,
        "release_date": data.get("release_date") or data.get("first_air_date") or "",
        "status": data.get("status") or "",
        "original_language": data.get("original_language") or "",
        "countries": [str(country) for country in countries if country],
        "networks": [network.get("name") for network in data.get("networks") or [] if network.get("name")],
        "creators": [creator.get("name") for creator in data.get("created_by") or [] if creator.get("name")],
        "number_of_seasons": data.get("number_of_seasons"),
        "number_of_episodes": data.get("number_of_episodes"),
        "homepage": data.get("homepage") or "",
        "poster_url": f"https://image.tmdb.org/t/p/w500{data['poster_path']}" if data.get("poster_path") else "",
        # Used by the description builder (not by the field-based generator).
        "original_title": (data.get("original_title") or data.get("original_name") or "").strip(),
        "rating": data.get("vote_average") or 0,
        "votes": data.get("vote_count") or 0,
        "cast": [p.get("name") for p in (credits.get("cast") or [])[:10] if isinstance(p, dict) and p.get("name")],
        "directors": list(dict.fromkeys(
            p.get("name") for p in (credits.get("crew") or [])
            if isinstance(p, dict) and p.get("job") == "Director" and p.get("name"))),
    }

def lookup_pack_movies(names: list[str], anime: bool = False) -> list[dict]:
    """Look up each movie file separately so pack descriptions can show per-film details."""
    movies = []
    for name in names:
        clean_name = _LEADING_NUMBER_RE.sub("", name)
        title, year, _ = parse_release(clean_name, anime=anime)
        movie = {"title": title or clean_name, "year": year, "overview": "", "extra": {},
                 "id": 0, "imdb_id": 0, "tmdb_url": "", "imdb_url": ""}
        if not title:
            movies.append(movie)
            continue
        try:
            print(f'Searching TMDB for pack movie "{title}"' + (f" ({year})..." if year else "..."))
            info = tmdb_find(title, year, False, only="movie")
        except (requests.RequestException, ValueError) as exc:
            print(f"TMDB lookup failed for pack movie {name}: {short_msg(exc)}")
            movies.append(movie)
            continue
        if info is None:
            movies.append(movie)
            continue
        try:
            tmdb_external_ids(info)
        except (requests.RequestException, ValueError) as exc:
            print(f"Could not fetch external ids for {info.label}: {short_msg(exc)}")
        try:
            tmdb_details(info)
        except (requests.RequestException, ValueError) as exc:
            print(f"Could not fetch additional details for {info.label}: {short_msg(exc)}")
        movie.update(title=info.title, year=info.year, overview=info.overview, extra=info.extra,
                     id=info.id, imdb_id=info.imdb_id,
                     tmdb_url=f"https://www.themoviedb.org/movie/{info.id}" if info.id else "",
                     imdb_url=f"https://www.imdb.com/title/tt{info.imdb_id:07d}/" if info.imdb_id else "")
        movies.append(movie)
    return movies

def lookup_tmdb(release: str, tv_hint: bool = False, subtype: str = "", names: list[str] | None = None) -> TmdbInfo | None:
    """TMDB match for a release. `subtype` (see core.VIDEO_SUBTYPES) fixes movie vs TV and enables
    anime title cleaning and movie packs; `names` are the pack's file names (stems)."""
    if not TMDB_API_KEY.strip():
        print("TMDB_API_KEY is empty - skipping description lookup.")
        return None
    anime = subtype in ANIME_SUBTYPES
    only = "tv" if subtype in TV_SUBTYPES else "movie" if subtype in MOVIE_SUBTYPES else None
    title, year, is_tv = parse_release(release, anime=anime)
    is_tv = (only == "tv") if only else (is_tv or tv_hint)
    pack_title = ""
    try:
        if subtype in PACK_SUBTYPES:
            query = release
            info, pack_title = tmdb_find_pack(release, names or [], anime)
        else:
            query = f"{title} ({year})" if year else title
            print(f'Searching TMDB for "{query}"...')
            info = tmdb_find(title, year, is_tv, only=only)
    except (requests.RequestException, ValueError) as e:
        print(f"TMDB lookup failed: {short_msg(e)}")
        return None
    if info is None:
        print(f'No TMDB match found for "{query}".')
        return None
    print(f"Matched on TMDB: {info.label}")
    try:
        tmdb_external_ids(info)
    except (requests.RequestException, ValueError) as e:
        print(f"Could not fetch IMDb/TVDB ids: {short_msg(e)}")
    try:
        tmdb_details(info)
    except (requests.RequestException, ValueError) as e:
        print(f"Could not fetch additional TMDB details: {short_msg(e)}")
    if pack_title:
        info.extra["pack_title"] = pack_title
    if subtype in PACK_SUBTYPES:
        info.extra["pack_movies"] = lookup_pack_movies(names or [], anime)
    if not info.overview:
        print("TMDB has no description for this title.")
    return info

def tmdb_by_id(kind: str, tmdb_id: int) -> TmdbInfo:
    data = tmdb_get(f"/{kind}/{tmdb_id}", {})
    date = (data.get("first_air_date") or data.get("release_date") or "")[:4]
    info = TmdbInfo(
        kind=kind, id=int(data["id"]),
        title=data.get("name") or data.get("title") or "",
        year=int(date) if date.isdigit() else None,
        overview=(data.get("overview") or "").strip(),
    )
    try:
        tmdb_external_ids(info)
    except (requests.RequestException, ValueError):
        pass
    try:
        tmdb_details(info)
    except (requests.RequestException, ValueError):
        pass
    return info
