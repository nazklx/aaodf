"""Flask web UI for the uploader: file browser, job queue, image library, settings."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import secrets
import shutil
import re
import subprocess
from pathlib import Path

from flask import Flask, Response, abort, jsonify, make_response, redirect, request, send_file, send_from_directory

from src.config import (
    DESCRIPTION_FIELD_DEFAULTS,
    MEDIA_TYPES,
    has_configured_secret,
    load_config,
    save_config,
)
from src.media import file_class
from .builder import register as register_builder
from .jobs import ACTIVE, OUTPUT, ROOT, STATE_DIR, JobManager, clean_options, clean_plan_edits, inspect_target
from .scanner import ScanBusy, ScanManager, ScanTooLarge, path_size

SENSITIVE = ("announce_url", "tmdb_api_key", "tracker_api_token", "upload_endpoint")
BOOL_KEYS = ("confirm_before_upload", "anonymous_upload", "personal_release", "stream_optimized",
             "musicbrainz_enabled", "openlibrary_enabled", "require_metadata_match", "include_cover_in_description",
             "setup_completed")
STR_KEYS = ("group_separator", "run_as_user", "tracker_search_endpoint", "metadata_user_agent")
# Base URLs of the metadata services (must be http(s)); the link fields are the optional extra upload
# form field names that carry the MusicBrainz / Open Library link to the tracker.
URL_KEYS = ("musicbrainz_url", "coverart_url", "openlibrary_url", "openlibrary_covers_url")
LINK_FIELD_KEYS = ("musicbrainz_link_field", "openlibrary_link_field")
ENUM_KEYS = {"media_type": MEDIA_TYPES, "book_name_order": ("author_title", "title_author")}
NUM_KEYS = ("screenshot_count", "movie_screenshot_count", "screenshot_start_seconds",
            "screenshot_interval_seconds", "tracker_search_rate_limit",
            "media_resolution_id", "metadata_timeout_seconds")
FLOAT_KEYS = {"musicbrainz_request_interval": (1.0, 60.0), "openlibrary_request_interval": (0.0, 60.0)}
_LINK_FIELD_RE = re.compile(r"^[A-Za-z0-9_.\-\[\]]{0,64}$")
# Default promotion flags (saved with the user settings, overridable per job); read-only in the web UI.
PROMO_KEYS = ("free", "free_days", "doubleup", "doubleup_days", "featured")
MAX_ENTRIES = 5000
COOKIE = "aaodf_token"
API_PREFIX = "/aaodf-api"


class ApiPrefixMiddleware:
    """Keep this Flask UI's API routes out of the workspace's shared /api path."""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == API_PREFIX:
            environ["PATH_INFO"] = "/api"
        elif path.startswith(API_PREFIX + "/"):
            environ["PATH_INFO"] = path[len(API_PREFIX):]
        return self.app(environ, start_response)


def create_app(fs_root: Path, token: str, max_concurrent: int = 1) -> Flask:
    app = Flask(__name__, static_folder=str(Path(__file__).parent / "static"), static_url_path="/static")
    app.wsgi_app = ApiPrefixMiddleware(app.wsgi_app)
    manager = JobManager(max_concurrent)
    scanner = ScanManager()
    fs_root = fs_root.resolve()
    OUTPUT.mkdir(exist_ok=True)

    # ---------- auth ----------
    @app.before_request
    def guard():
        if request.endpoint == "static":
            return None
        supplied = request.cookies.get(COOKIE) or request.headers.get("X-Token", "")
        if hmac.compare_digest(supplied, token):
            if request.method not in ("GET", "HEAD") and not request.is_json:
                abort(415)  # forces a CORS preflight, blocks cross-site form posts
            return None
        if request.method == "GET" and request.path == "/" and hmac.compare_digest(request.args.get("token", ""), token):
            resp = make_response(redirect("/"))
            resp.set_cookie(COOKIE, token, httponly=True, samesite="Strict")
            return resp
        if request.path == "/":
            return Response("Open the URL printed in the terminal (it contains ?token=...).", 401)
        return jsonify(error="unauthorized"), 401

    @app.errorhandler(Exception)
    def on_error(e):
        code = getattr(e, "code", 500)
        if code == 500:
            app.logger.exception(e)
        return jsonify(error=getattr(e, "description", str(e))), code if isinstance(code, int) else 500

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    # ---------- filesystem ----------
    def safe_path(raw: str) -> Path:
        p = Path(os.path.realpath(raw or str(fs_root)))
        if p != fs_root and fs_root not in p.parents:
            abort(403, f"Outside the allowed root ({fs_root})")
        return p

    @app.get("/api/fs")
    def fs_list():
        p = safe_path(request.args.get("path", str(fs_root)))
        if not p.is_dir():
            abort(400, "Not a directory")
        show_hidden = request.args.get("hidden") == "1"
        entries, truncated = [], False
        try:
            with os.scandir(p) as it:
                for e in it:
                    if not show_hidden and e.name.startswith("."):
                        continue
                    if len(entries) >= MAX_ENTRIES:
                        truncated = True
                        break
                    try:
                        st = e.stat()
                        is_dir = e.is_dir()
                    except OSError:
                        continue
                    entries.append({
                        "name": e.name, "path": os.path.join(str(p), e.name), "dir": is_dir,
                        "size": None if is_dir else st.st_size, "mtime": st.st_mtime,
                        "kind": None if is_dir else file_class(e.name),     # video / audio / book
                        "video": (not is_dir) and file_class(e.name) == "video",
                    })
        except PermissionError:
            abort(403, "Permission denied")
        entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        parent = str(p.parent) if p != fs_root else None
        return jsonify(path=str(p), parent=parent, root=str(fs_root), entries=entries, truncated=truncated)

    @app.get("/api/fs/size")
    def fs_size():
        """Recursive size of one folder (the Files tab asks for these one by one, so listing stays fast)."""
        raw = request.args.get("path", "")
        if not raw:
            abort(400, "No path given")
        p = safe_path(raw)
        if not p.exists():
            abort(404, "No such path")
        return jsonify(path=str(p), size=path_size(p))

    @app.get("/api/inspect")
    def inspect():
        return jsonify(inspect_target(safe_path(request.args.get("path", "")), request.args.get("type", "auto")))

    @app.post("/api/duplicates/scan")
    def duplicate_scan():
        body = request.get_json() or {}
        raw_directory = str(body.get("path", "")).strip()
        if not raw_directory:
            abort(400, "Select a download directory")
        directory = safe_path(raw_directory)
        if not directory.is_dir():
            abort(400, "Select a valid download directory")
        try:
            return jsonify(scan=scanner.start(directory))
        except ScanBusy:
            abort(409, "A scan is already running - wait for it or cancel it first")
        except ScanTooLarge as exc:
            abort(413, str(exc))

    @app.get("/api/duplicates/scan")
    def duplicate_scan_status():
        try:
            since = int(request.args.get("since", 0))
        except ValueError:
            since = 0
        return jsonify(scan=scanner.snapshot(request.args.get("id", ""), since))

    @app.post("/api/duplicates/scan/cancel")
    def duplicate_scan_cancel():
        return jsonify(ok=scanner.cancel())

    # ---------- jobs ----------
    @app.get("/api/jobs")
    def jobs_list():
        return jsonify(jobs=manager.list(), max_concurrent=manager.max_concurrent)

    @app.post("/api/jobs")
    def jobs_add():
        body = request.get_json()
        paths = [str(safe_path(p)) for p in body.get("paths", [])]
        if not paths:
            abort(400, "No paths given")
        opts = body.get("options", {})
        if not isinstance(opts, dict):
            abort(400, "options must be an object")
        try:
            clean = clean_options(opts)
        except ValueError as exc:
            abort(400, str(exc))
        created, skipped = manager.add(paths, clean)
        return jsonify(created=created, skipped=skipped)

    @app.get("/api/jobs/<jid>")
    def job_get(jid):
        j = manager.get(jid) or abort(404, "No such job")
        return jsonify(j.public(len(manager.logs.get(jid, []))))

    @app.get("/api/jobs/<jid>/log")
    def job_log(jid):
        if not manager.get(jid):
            abort(404, "No such job")
        since = int(request.args.get("since", 0))
        return jsonify(lines=manager.log_since(jid, since), since=since)

    def action(fn, *a):
        err = fn(*a)
        if err:
            abort(409, err)
        return jsonify(ok=True)

    @app.post("/api/jobs/<jid>/proceed")
    def job_proceed(jid):
        keep = (request.get_json(silent=True) or {}).get("keep")
        if keep is not None:
            if (not isinstance(keep, list) or len(keep) > MAX_ENTRIES
                    or not all(isinstance(n, str) and n.lower().endswith(".png") and "/" not in n and "\\" not in n
                               for n in keep)):
                abort(400, "keep must be a list of image file names")
        return action(manager.proceed, jid, keep)

    @app.post("/api/jobs/<jid>/confirm")
    def job_confirm(jid):
        body = request.get_json() or {}
        fields = body.get("fields")
        if fields is not None:
            try:
                fields = clean_plan_edits(fields)
            except ValueError as exc:
                abort(400, str(exc))
        return action(manager.confirm, jid, bool(body.get("go")), fields)

    @app.post("/api/jobs/<jid>/answer")
    def job_answer(jid):
        body = request.get_json(silent=True)
        return action(manager.answer, jid, body if isinstance(body, dict) else {})

    @app.post("/api/jobs/<jid>/regenerate")
    def job_regen(jid):
        return action(manager.regenerate, jid)

    @app.post("/api/jobs/<jid>/cancel")
    def job_cancel(jid):
        return jsonify(ok=manager.cancel(jid))

    @app.post("/api/jobs/<jid>/retry")
    def job_retry(jid):
        j = manager.retry(jid)
        if not j:
            abort(409, "Cannot retry (still active or already queued)")
        return jsonify(job=j)

    @app.delete("/api/jobs/<jid>")
    def job_delete(jid):
        if not manager.remove(jid):
            abort(409, "Job is still active")
        return jsonify(ok=True)

    @app.post("/api/jobs/clear")
    def jobs_clear():
        return jsonify(removed=manager.clear_finished())

    @app.post("/api/queue")
    def queue_settings():
        manager.set_max_concurrent(int(request.get_json().get("max_concurrent", 1)))
        return jsonify(max_concurrent=manager.max_concurrent)

    # ---------- output library / images ----------
    def out_dir(name: str) -> Path:
        if "/" in name or "\\" in name or not name.startswith("UPLOAD."):
            abort(400, "Bad folder name")
        p = OUTPUT / name
        if not p.is_dir():
            abort(404, "No such output folder")
        return p

    def image_path(name: str, img: str) -> Path:
        if "/" in img or "\\" in img or not img.lower().endswith(".png"):
            abort(400, "Bad image name")
        p = out_dir(name) / img
        if not p.is_file():
            abort(404, "No such image")
        return p

    def job_for(name: str):
        return next((j for j in manager.jobs.values() if j.out_dir == name and j.status in ACTIVE), None)

    @app.get("/api/outputs")
    def outputs_list():
        items = []
        for d in OUTPUT.glob("UPLOAD.*"):
            if not d.is_dir():
                continue
            pngs = list(d.glob("*.png"))
            owner = job_for(d.name)
            items.append({
                "name": d.name, "images": len(pngs), "mtime": d.stat().st_mtime,
                "torrent": any(d.glob("*.torrent")), "job": owner.id if owner else None,
                "cover": sorted(p.name for p in pngs)[0] if pngs else None,
            })
        items.sort(key=lambda x: -x["mtime"])
        return jsonify(outputs=items)

    @app.get("/api/outputs/<name>/images")
    def outputs_images(name):
        d = out_dir(name)
        imgs = [{"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime} for p in sorted(d.glob("*.png"))]
        return jsonify(images=imgs)

    @app.get("/api/outputs/<name>/image/<img>")
    def outputs_image(name, img):
        return send_file(image_path(name, img), mimetype="image/png", max_age=0)

    @app.get("/api/outputs/<name>/thumb/<img>")
    def outputs_thumb(name, img):
        src = image_path(name, img)
        st = src.stat()
        key = hashlib.sha1(f"{src}:{st.st_mtime_ns}:{st.st_size}".encode()).hexdigest()
        thumb = STATE_DIR / "thumbs" / f"{key}.jpg"
        if not thumb.exists():
            thumb.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                                "-vf", "scale=480:-2", "-q:v", "5", "-frames:v", "1", str(thumb)],
                               capture_output=True, stdin=subprocess.DEVNULL)
            if r.returncode != 0 or not thumb.exists():
                return send_file(src, mimetype="image/png")
        return send_file(thumb, mimetype="image/jpeg", max_age=3600)

    @app.delete("/api/outputs/<name>/images")
    def outputs_delete_images(name):
        d = out_dir(name)
        owner = job_for(name)
        if owner and owner.status == "running" and owner.stage not in ("frames",):
            abort(409, "A job is using these images right now")
        if owner and owner.regenerating:
            abort(409, "Frames are being regenerated")
        deleted = []
        for img in request.get_json().get("names", []):
            p = image_path(name, img)
            p.unlink()
            deleted.append(img)
        return jsonify(deleted=deleted, remaining=len(list(d.glob("*.png"))))

    @app.delete("/api/outputs/<name>")
    def outputs_delete(name):
        d = out_dir(name)
        if job_for(name):
            abort(409, "An active job uses this folder")
        shutil.rmtree(d)
        return jsonify(ok=True)

    # ---------- settings ----------
    def read_cfg() -> dict:
        return load_config()

    def clean_description_fields(raw: object) -> dict:
        if not isinstance(raw, dict):
            raise ValueError("description_fields must be an object")
        unknown_kinds = set(raw) - set(DESCRIPTION_FIELD_DEFAULTS)
        if unknown_kinds:
            raise ValueError("Unknown description media type: " + ", ".join(sorted(unknown_kinds)))
        cleaned = {}
        for kind, defaults in DESCRIPTION_FIELD_DEFAULTS.items():
            group = raw.get(kind, {})
            if not isinstance(group, dict):
                raise ValueError(f"description_fields.{kind} must be an object")
            unknown_fields = set(group) - set(defaults)
            if unknown_fields:
                raise ValueError(f"Unknown {kind} description field: " + ", ".join(sorted(unknown_fields)))
            cleaned[kind] = {}
            for field, default in defaults.items():
                value = group.get(field, default)
                if not isinstance(value, bool):
                    raise ValueError(f"description_fields.{kind}.{field} must be true or false")
                cleaned[kind][field] = value
        return cleaned

    def config_payload() -> dict:
        cfg = read_cfg()
        out = {k: cfg.get(k) for k in (BOOL_KEYS + STR_KEYS + NUM_KEYS + PROMO_KEYS + URL_KEYS
                                       + LINK_FIELD_KEYS + tuple(ENUM_KEYS) + tuple(FLOAT_KEYS))}
        out["description_fields"] = clean_description_fields(cfg.get("description_fields"))
        client = cfg.get("download_client")
        if isinstance(client, dict) and client:
            out["download_client"] = {k: client.get(k, "") for k in ("type", "url", "username", "category", "tags", "save_path", "download_dir")}
            out["download_client"]["password_set"] = bool(client.get("password"))
        else:
            out["download_client"] = None
        out["secrets"] = {k: has_configured_secret(cfg.get(k)) for k in SENSITIVE}
        return out

    @app.get("/api/config")
    def config_get():
        return jsonify(config_payload())

    def apply_settings(cfg: dict, body: dict) -> list[str]:
        """Validate `body` (the shape the settings form and the export file share) and merge it into
        `cfg`. Raises ValueError with a user-facing message; returns the keys that were applied."""
        applied = [k for k in body if k in BOOL_KEYS + STR_KEYS + NUM_KEYS + PROMO_KEYS + URL_KEYS + LINK_FIELD_KEYS
                   + tuple(ENUM_KEYS) + tuple(FLOAT_KEYS) + ("description_fields", "download_client", "secrets")]
        for k in BOOL_KEYS:
            if k in body:
                cfg[k] = bool(body[k])
        if "description_fields" in body:
            cfg["description_fields"] = clean_description_fields(body["description_fields"])
        for k in STR_KEYS:
            if k in body:
                cfg[k] = str(body[k]).strip()
        limits = {
            "screenshot_count": (1, 200),
            "movie_screenshot_count": (1, 20),
            "screenshot_start_seconds": (0, 86400),
            "screenshot_interval_seconds": (1, 86400),
            "tracker_search_rate_limit": (1, 600),
            "media_resolution_id": (0, 99999999),
            "metadata_timeout_seconds": (1, 300),
            "free": (0, 100),
            "free_days": (0, 3650),
            "doubleup_days": (0, 3650),
        }
        for k in ("doubleup", "featured"):
            if k in body:
                cfg[k] = bool(body[k])
        for k, (minimum, maximum) in limits.items():
            if k in body:
                value = body[k]
                if isinstance(value, bool):
                    raise ValueError(f"{k} must be an integer")
                try:
                    value = int(value)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError(f"{k} must be an integer")
                if not minimum <= value <= maximum:
                    raise ValueError(f"{k} must be between {minimum} and {maximum}")
                cfg[k] = value
        for k, (minimum, maximum) in FLOAT_KEYS.items():
            if k in body:
                value = body[k]
                if isinstance(value, bool):
                    raise ValueError(f"{k} must be a number")
                try:
                    value = float(value)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError(f"{k} must be a number")
                if not minimum <= value <= maximum:   # also rejects NaN
                    raise ValueError(f"{k} must be between {minimum:g} and {maximum:g}")
                cfg[k] = value
        for k, allowed in ENUM_KEYS.items():
            if k in body:
                value = str(body[k]).strip().lower()
                if value not in allowed:
                    raise ValueError(f"{k} must be one of: {', '.join(allowed)}")
                cfg[k] = value
        for k in URL_KEYS:
            if k in body:
                value = str(body[k]).strip().rstrip("/")
                if not re.match(r"^https?://[^\s/]+(/\S*)?$", value):
                    raise ValueError(f"{k} must be an http(s) URL")
                cfg[k] = value
        for k in LINK_FIELD_KEYS:
            if k in body:
                value = str(body[k]).strip()
                if not _LINK_FIELD_RE.match(value):
                    raise ValueError(f"{k} may only contain letters, digits and _ . - [ ] (max 64 characters)")
                cfg[k] = value
        if "download_client" in body:
            incoming = body["download_client"]
            if incoming is None or incoming == {}:
                cfg["download_client"] = None
            elif isinstance(incoming, dict):
                kind = str(incoming.get("type", "")).strip().lower()
                url = str(incoming.get("url", "")).strip()
                if kind not in ("qbittorrent", "transmission") or not url:
                    raise ValueError("Download client needs a supported type and URL")
                previous = cfg.get("download_client") if isinstance(cfg.get("download_client"), dict) else {}
                client = {k: str(incoming.get(k, previous.get(k, ""))).strip() for k in ("type", "url", "username", "category", "tags", "save_path", "download_dir")}
                password = incoming.get("password")
                client["password"] = str(password) if isinstance(password, str) and password else str(previous.get("password", ""))
                cfg["download_client"] = client
            else:
                raise ValueError("download_client must be an object or null")
        incoming_secrets = body.get("secrets") or {}
        if not isinstance(incoming_secrets, dict):
            raise ValueError("secrets must be an object")
        for k in SENSITIVE:  # only overwritten when a new value is sent
            v = incoming_secrets.get(k)
            if isinstance(v, str) and v.strip():
                cfg[k] = v.strip()
        return applied

    @app.put("/api/config")
    def config_put():
        body = request.get_json() or {}
        cfg = read_cfg()
        try:
            apply_settings(cfg, body)
        except ValueError as exc:
            abort(400, str(exc))
        save_config(cfg)
        return config_get()

    # ---------- settings import / export ----------
    EXPORT_FORMAT = "aaodf-settings"

    @app.get("/api/config/export")
    def config_export():
        """Everything the settings form can set, in the shape the importer (and PUT /api/config) accepts.
        Secrets and the download client password are only included when asked for (?secrets=1)."""
        cfg = read_cfg()
        with_secrets = request.args.get("secrets") == "1"
        out = {"format": EXPORT_FORMAT, "version": 1, "includes_secrets": with_secrets}
        for k in (BOOL_KEYS + STR_KEYS + NUM_KEYS + PROMO_KEYS + URL_KEYS + LINK_FIELD_KEYS
                  + tuple(ENUM_KEYS) + tuple(FLOAT_KEYS)):
            out[k] = cfg.get(k)
        out["description_fields"] = clean_description_fields(cfg.get("description_fields"))
        client = cfg.get("download_client")
        if isinstance(client, dict) and client:
            out["download_client"] = {k: client.get(k, "") for k in ("type", "url", "username", "category", "tags", "save_path", "download_dir")}
            if with_secrets:
                out["download_client"]["password"] = client.get("password", "")
        else:
            out["download_client"] = None
        if with_secrets:
            out["secrets"] = {k: (cfg.get(k) if has_configured_secret(cfg.get(k)) else "") for k in SENSITIVE}
        resp = jsonify(out)
        resp.headers["Content-Disposition"] = 'attachment; filename="aaodf-settings.json"'
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/config/import")
    def config_import():
        """Merge an exported settings file into the saved settings. Nothing is saved unless the whole
        file validates; fields missing from the file keep their current value."""
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, "The file is not a settings export")
        if body.get("format") != EXPORT_FORMAT:
            abort(400, "This is not an AAODF settings export (format mismatch)")
        if body.get("version") != 1:
            abort(400, "Unsupported settings export version")
        body = {k: v for k, v in body.items() if k not in ("format", "version", "includes_secrets")}
        if isinstance(body.get("download_client"), dict) and "password" not in body["download_client"]:
            body["download_client"]["password"] = ""      # no password in the file: keep the saved one
        cfg = read_cfg()
        try:
            applied = apply_settings(cfg, body)
        except ValueError as exc:
            abort(400, str(exc))
        cfg["setup_completed"] = True       # importing a profile counts as having set the app up
        save_config(cfg)
        out = config_payload()
        out["imported"] = applied
        return jsonify(out)

    @app.get("/api/tools")
    def tools():
        return jsonify({t: bool(shutil.which(t)) for t in ("ffmpeg", "ffprobe", "mediainfo")})

    register_builder(app, manager)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(description="Web UI for the uploader")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--root", default="/", help="Top-level folder the file browser may access")
    ap.add_argument("--jobs", type=int, default=1, help="Concurrent jobs (default 1)")
    a = ap.parse_args()
    token = os.environ.get("AAODF_WEB_TOKEN") or secrets.token_urlsafe(24)
    app = create_app(Path(a.root), token, a.jobs)
    shown = "127.0.0.1" if a.host in ("0.0.0.0", "::") else a.host
    print(f"\n  Open: http://{shown}:{a.port}/?token={token}\n  (root: {Path(a.root).resolve()})\n", flush=True)
    app.run(host=a.host, port=a.port, threaded=True)


if __name__ == "__main__":
    main()
