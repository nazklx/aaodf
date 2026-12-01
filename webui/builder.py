"""Web API for the description builder: presets, live rendering, metadata lookups, per-job variables.

Everything that decides what a description looks like lives in src/desc_builder.py; this module only
validates requests and shapes responses.
"""
from __future__ import annotations

import json
import re

import requests
from flask import abort, jsonify, request

from src import desc_builder as db
from src.config import has_configured_secret, load_config
from src.core import short_msg
from .jobs import OUTPUT

_MBID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
MAX_CONTEXT_KEYS = 300
MAX_CONTEXT_VALUE = 100_000
SAMPLE_SIZE = 12 * 1024 ** 3


class LookupFailed(Exception):
    """A lookup that found nothing (shown to the user as-is)."""


def clean_context(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_CONTEXT_KEYS:
        abort(400, "context must be an object of variables")
    out: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str) or len(value) > MAX_CONTEXT_VALUE:
            abort(400, "context values must be text")
        out[key] = value
    return out


def _sample_release_parts(category: str, release: str) -> dict:
    """Release-side values for a lookup: parsed from the release name when one is given, else made up."""
    from src.parsers import parse_tags
    sample = db.sample_context(category)
    if category in db.VIDEO and release:
        tags = parse_tags(release)
    elif category in db.VIDEO:
        tags = {"resolution": sample["resolution"], "source": sample["source"], "audio": sample["audio"],
                "video": sample["video_codec"], "hdr": sample["hdr"], "group": sample["group"]}
    else:
        tags = {"format": sample["file_format"], "narrator": sample["narrator"]}
    links = [x for x in sample["screenshots"].split("\n") if x] if category in db.VIDEO else []
    return {"tags": tags, "links": links, "file_count": int(sample["file_count"] or 1)}


def _lookup_video(category: str, query: str, release: str) -> tuple[str, dict]:
    from src.tmdb import (parse_release, tmdb_by_id, tmdb_details, tmdb_external_ids,
                          tmdb_find, tmdb_find_pack)
    if not has_configured_secret(load_config().get("tmdb_api_key")):
        raise LookupFailed("Set your TMDB API key in Settings first.")
    kind = "tv" if category in ("tv", "anime") else "movie"
    pack = category in db.PACK_CATEGORIES
    anime = category in ("anime", "animemovie", "animemoviepack")
    if re.fullmatch(r"\d{1,9}", query):
        try:
            info = tmdb_by_id(kind, int(query))
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                raise LookupFailed(f"TMDB has no {kind} with id {query}.") from None
            raise
    else:
        if pack:
            info, pack_title = tmdb_find_pack(query, [], anime)
            if info:
                info.extra["pack_title"] = pack_title
        else:
            title, year, _ = parse_release(query, anime=anime)
            info = tmdb_find(title, year, kind == "tv", only=kind)
        if info is None:
            label = title if not pack else query
            year_suffix = f" ({year})" if not pack and year else ""
            raise LookupFailed(f'No TMDB match for "{label}"{year_suffix}.')
        for step in (tmdb_external_ids, tmdb_details):      # optional extras: keep going without them
            try:
                step(info)
            except (requests.RequestException, ValueError):
                pass
    parts = _sample_release_parts(category, release or ("" if re.fullmatch(r"\d+", query) else query))
    name = release or db.sample_context(category)["release_name"]
    extra = {}
    if pack:
        sample = db.sample_context(category)
        movie_files = [line.split(". ", 1)[1] for line in sample["movie_filenames"].splitlines()
                       if ". " in line]
        links = parts["links"]
        extra = {
            "movie_files": movie_files,
            "movie_screenshots": {i: links[i * 2:(i + 1) * 2] for i in range(len(movie_files))},
        }
    ctx = db.build_context(category, info=info, release=name, total_size=SAMPLE_SIZE,
                           season_tag="S01" if info.kind == "tv" else "", **parts, **extra)
    return f"{info.label} - TMDB {info.kind} {info.id}", ctx


def _lookup_music(query: str, release: str) -> tuple[str, dict]:
    from src.media import parse_music_release
    from src.musicbrainz import lookup_music
    if _MBID_RE.match(query):
        meta = lookup_music(query, None, None)
    else:
        artist, album, year = parse_music_release(query)
        meta = lookup_music(None, artist, album, year)
    if meta is None:
        raise LookupFailed("No MusicBrainz match. Try 'Artist - Album (Year)' or paste a release id.")
    parts = _sample_release_parts("music", release)
    ctx = db.build_context("music", meta=meta, release=release or meta.label, total_size=SAMPLE_SIZE // 40, **parts)
    return f"{meta.label} - MusicBrainz", ctx


def _lookup_book(category: str, query: str, release: str) -> tuple[str, dict]:
    from src.media import find_isbn, parse_book_release
    from src.openlibrary import lookup_book
    author, title, year = parse_book_release(query)
    candidates = [(title, author, year)] if title else []
    meta = lookup_book(category, candidates, find_isbn(query))
    if meta is None:
        raise LookupFailed("No Open Library match. Try 'Author - Title (Year)' or an ISBN.")
    parts = _sample_release_parts(category, release)
    ctx = db.build_context(category, meta=meta, release=release or meta.label, total_size=SAMPLE_SIZE // 40, **parts)
    return f"{meta.label} - Open Library", ctx


def register(app, manager) -> None:
    @app.get("/api/builder/meta")
    def builder_meta():
        return jsonify(
            categories=db.CATEGORIES, variables=db.describe_variables(),
            filters=[{"name": n, "help": h} for n, h in db.FILTER_HELP],
            samples={c: db.sample_context(c) for c in db.CATEGORIES},
            limits={"template": db.MAX_TEMPLATE, "description": db.MAX_DESCRIPTION})

    @app.get("/api/builder/presets")
    def builder_presets():
        return jsonify(db.list_presets())

    @app.post("/api/builder/presets")
    def builder_preset_save():
        body = request.get_json() or {}
        preset_id = body.get("id") or None
        if preset_id is not None and not isinstance(preset_id, str):
            abort(400, "id must be text")
        try:
            preset = db.save_preset(preset_id, body.get("name"), body.get("category"), body.get("template"))
        except KeyError:
            abort(404, "No such preset")
        except ValueError as exc:
            abort(400, str(exc))
        return jsonify(preset=preset, **db.list_presets())

    @app.delete("/api/builder/presets/<preset_id>")
    def builder_preset_delete(preset_id):
        try:
            db.delete_preset(preset_id)
        except KeyError:
            abort(404, "No such preset")
        except ValueError as exc:
            abort(400, str(exc))
        return jsonify(**db.list_presets())

    @app.put("/api/builder/assignments")
    def builder_assign():
        body = request.get_json() or {}
        try:
            return jsonify(**db.assign_preset(body.get("category"), body.get("preset_id") or ""))
        except KeyError:
            abort(404, "No such preset")
        except ValueError as exc:
            abort(400, str(exc))

    @app.get("/api/builder/export")
    def builder_export():
        resp = jsonify(db.export_presets())
        resp.headers["Content-Disposition"] = 'attachment; filename="aaodf-description-presets.json"'
        return resp

    @app.post("/api/builder/import")
    def builder_import():
        try:
            added = db.import_presets(request.get_json())
        except ValueError as exc:
            abort(400, str(exc))
        return jsonify(added=added, **db.list_presets())

    @app.post("/api/builder/render")
    def builder_render():
        """Render a template against the given variables. Template mistakes come back as ok=false
        with a line number, so the live preview can show them instead of failing."""
        body = request.get_json() or {}
        template, category = body.get("template"), body.get("category")
        if not isinstance(template, str) or len(template) > db.MAX_TEMPLATE:
            abort(400, "template must be text")
        ctx = clean_context(body.get("context"))
        try:
            notes = db.lint_template(template, category if category in db.CATEGORIES else None)
            result = db.render(template, ctx)
        except db.TemplateError as exc:
            return jsonify(ok=False, error=str(exc))
        notes += db.lint_output(result.text)
        return jsonify(ok=True, text=result.text, notes=notes, empty=result.empty,
                       unknown=result.unknown, length=len(result.text))

    @app.post("/api/builder/lookup")
    def builder_lookup():
        """Pull real variables from TMDB / MusicBrainz / Open Library for previewing a template."""
        body = request.get_json() or {}
        category = body.get("category")
        query = str(body.get("query") or "").strip()[:300]
        release = str(body.get("release") or "").strip()[:300]
        if category not in db.CATEGORIES:
            abort(400, "Unknown category")
        if not query:
            abort(400, "Enter a title, an id or a release name to look up")
        try:
            if category in db.VIDEO:
                label, ctx = _lookup_video(category, query, release)
            elif category == "music":
                label, ctx = _lookup_music(query, release)
            else:
                label, ctx = _lookup_book(category, query, release)
        except LookupFailed as exc:
            abort(404, str(exc))
        except requests.RequestException as exc:
            abort(502, "The metadata service could not be reached: " + short_msg(exc))
        return jsonify(label=label, context=ctx, category=category)

    @app.get("/api/builder/job/<jid>")
    def builder_job(jid):
        """The variables of a queued / running job, written by the uploader next to its torrent."""
        job = manager.get(jid) or abort(404, "No such job")
        folder = job.out_dir or ""
        if not folder.startswith("UPLOAD.") or "/" in folder or "\\" in folder:
            abort(404, "This job has no output folder yet")
        try:
            data = json.loads((OUTPUT / folder / db.CONTEXT_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            abort(404, "No description data for this job yet")
        category = data.get("category") if isinstance(data, dict) else None
        if category not in db.CATEGORIES:
            abort(404, "No description data for this job yet")
        listing = db.list_presets()
        return jsonify(category=category, release=str(data.get("release") or ""),
                       context=clean_context(data.get("context")),
                       presets=[p for p in listing["presets"] if p["category"] == category],
                       assigned=listing["assignments"].get(category, ""))
