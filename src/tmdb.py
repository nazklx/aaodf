from __future__ import annotations
import re
import requests
from .config import TMDB_API_KEY, load_config
from .models import TmdbInfo
from .core import short_msg

TMDB_API = "https://api.themoviedb.org/3"
_SEASON_RE = re.compile(r"\bS\d{1,2}(?:E\d{1,3})?\b|\bSeason \d+\b|\bComplete Series\b", re.I)
_STOP_RE = re.compile(r"\b(?:480|576|720|1080|2160)[pi]\b|\b4K\b|\bUHD\b|\b(?:BluRay|Blu-Ray|BDRip|BRRip|WEB-?DL|WEB-?Rip|HDTV|REMUX|DVDRip|HDRip)\b", re.I)
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")

def parse_release(release: str) -> tuple[str, int | None, bool]:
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
    head = text[:cut].strip()

    year = None
    years = [m for m in _YEAR_RE.finditer(head) if m.start() > 0]
    if years:
        year = int(years[-1].group())
        head = head[: years[-1].start()]
    return head.strip(" -") or text, year, is_tv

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

def tmdb_find(title: str, year: int | None, is_tv: bool) -> TmdbInfo | None:
    for kind in (("tv", "movie") if is_tv else ("movie", "tv")):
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

def lookup_tmdb(release: str, tv_hint: bool = False) -> TmdbInfo | None:
    if not TMDB_API_KEY.strip():
        print("TMDB_API_KEY is empty - skipping description lookup.")
        return None
    title, year, is_tv = parse_release(release)
    is_tv = is_tv or tv_hint
    query = f"{title} ({year})" if year else title
    print(f'Searching TMDB for "{query}"...')
    try:
        info = tmdb_find(title, year, is_tv)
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
