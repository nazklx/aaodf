from __future__ import annotations
import copy
import json
import os
from pathlib import Path

# config.json is the checked-in, credential-free default profile. The web UI writes
# user values to cfg/config.user.json.
# AAODF_CONFIG lets the web UI run a job with per-job overrides.
ROOT = Path(__file__).resolve().parent.parent
CFG_DIR = ROOT / "cfg"
CONFIG_TEMPLATE_FILE = ROOT / "config.json"
CONFIG_FILE = Path(os.environ["AAODF_CONFIG"]) if os.environ.get("AAODF_CONFIG") else CFG_DIR / "config.user.json"
LEGACY_CONFIG_FILE = ROOT / "config.user.json"

DESCRIPTION_FIELD_DEFAULTS = {
    "video": {
        "title": True, "year": True, "overview": True, "tagline": False, "genres": True,
        "runtime": True, "release_date": False, "status": False, "language": True,
        "countries": True, "networks": False, "creators": False, "seasons": False,
        "episodes": False, "homepage": False, "tmdb": True, "imdb": True, "tvdb": True,
        "poster": False, "screenshots": True,
    },
    "music": {
        "title": True, "creator": True, "year": True, "label": True, "country": False,
        "barcode": False, "status": False, "format": True, "type": False, "genres": True,
        "track_count": False, "tracklist": True, "source_link": True, "cover": True,
    },
    "book": {
        "title": True, "author": True, "year": True, "publisher": True, "isbn": True,
        "pages": True, "language": True, "subjects": True, "description": True,
        "edition_count": False, "source_link": True, "cover": True,
    },
}

DESCRIPTION_FIELD_OPTIONS = {
    "video": tuple(DESCRIPTION_FIELD_DEFAULTS["video"]),
    "music": tuple(DESCRIPTION_FIELD_DEFAULTS["music"]),
    "book": tuple(DESCRIPTION_FIELD_DEFAULTS["book"]),
}

DEFAULT_CONFIG = {
    "announce_url": "",
    "tmdb_api_key": "",
    "tracker_api_token": "",
    "upload_endpoint": "",
    "setup_completed": False,
    "confirm_before_upload": True,
    "anonymous_upload": False,
    "personal_release": False,
    "stream_optimized": False,
    # Promotion flags sent with every upload (the tracker ignores them unless your account may set them).
    "free": 0,              # freeleech percentage: 0 = off, 1-100 = that % free
    "free_days": 0,         # days the freeleech lasts, 0 = never expires
    "doubleup": False,      # double upload
    "doubleup_days": 0,     # days double upload lasts, 0 = never expires
    "featured": False,      # featured / sticky
    "group_separator": "-",
    "run_as_user": "",
    "tracker_search_endpoint": "",
    # Tracker search requests per minute (duplicate scans). Deliberately well under the
    # ~60/min many UNIT3D trackers allow per API token, since pagination also counts.
    "tracker_search_rate_limit": 30,
    "download_client": None,

    # ---- Music (MusicBrainz) and books / audiobooks (Open Library) ----
    # "auto" detects video / music / audiobook / book from the files. Force one with
    # video, music, audiobook or book (also settable per job in the web UI or with --type).
    "media_type": "auto",
    "musicbrainz_enabled": True,
    "openlibrary_enabled": True,
    # Without a match there is no source link to hand to the tracker, so by default the upload is
    # skipped. Set to false to upload anyway (named after the folder, description without a link).
    "require_metadata_match": True,
    # Put the cover (Cover Art Archive / Open Library covers) at the top of the description.
    "include_cover_in_description": True,
    # Metadata fields included in generated descriptions. Users can customize each media type.
    "description_fields": copy.deepcopy(DESCRIPTION_FIELD_DEFAULTS),
    # MusicBrainz and Open Library ask API clients to identify themselves: put a contact in here,
    # e.g. "aaodf/1.0 ( you@example.com )".
    "metadata_user_agent": "aaodf/1.0 (+https://github.com/nazklx/aaodf)",
    "metadata_timeout_seconds": 30,
    "musicbrainz_url": "https://musicbrainz.org",
    "musicbrainz_request_interval": 1.1,    # seconds between MusicBrainz requests (they allow 1/s)
    "coverart_url": "https://coverartarchive.org",
    "openlibrary_url": "https://openlibrary.org",
    "openlibrary_covers_url": "https://covers.openlibrary.org",
    "openlibrary_request_interval": 1.0,    # seconds between Open Library requests
    # How book / audiobook folders are named when there are no usable tags:
    # "author_title" ("Author - Title (Year)") or "title_author".
    "book_name_order": "author_title",
    # (Category / type ids for music, audiobooks and books are hardcoded in src/tracker.py.)
    "media_resolution_id": 0,     # resolution_id sent for non-video uploads; 0 = leave it out
    # Name of the extra upload form field that carries the MusicBrainz / Open Library link.
    # "" = no extra field; the link is always part of the description either way.
    "musicbrainz_link_field": "",
    "openlibrary_link_field": "",

    "screenshot_count": 18,
    "movie_screenshot_count": 2,
    "screenshot_start_seconds": 60,
    "screenshot_interval_seconds": 240
}

TYPE_IDS = {
    "disc": 1,
    "remux": 2,
    "encode": 3,
    "webdl": 4,
    "webrip": 5,
    "hdtv": 6,
}

RESOLUTION_IDS = {
    "4320p": 1, "2160p": 2, "1080p": 3, "1080i": 4, "720p": 5,
    "576p": 6, "576i": 7, "480p": 8, "480i": 9, "Other": 10,
}

# "video" auto-detects movie / TV; the subtypes after it force how a video release is handled
# (keep in step with VIDEO_SUBTYPES in core.py).
MEDIA_TYPES = ("auto", "video", "movie", "moviepack", "tv", "anime", "animemovie", "animemoviepack",
               "music", "audiobook", "book")

_PLACEHOLDER_SECRETS = {
    "",
    "#",
    "long api read access token",
    "api token from your user settings in tracker",
    "https://tracker.com/announce/xayz4add",
    "https://tracker.com/api/upload",
}


def has_configured_secret(value: object) -> bool:
    """Return false for empty values and the sample credentials from older templates."""
    if not isinstance(value, str):
        return bool(value)
    return value.strip().lower() not in _PLACEHOLDER_SECRETS


def _read_json_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _base_config() -> dict:
    config = copy.deepcopy(DEFAULT_CONFIG)
    template = _read_json_object(CONFIG_TEMPLATE_FILE)
    if template:
        config.update(template)
    return config


def _write_config_file(path: Path, data: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=4)
    tmp.replace(path)


def _migrate_user_config_location() -> None:
    """Move the old root-level user config into cfg without replacing an existing config."""
    if os.environ.get("AAODF_CONFIG") or CONFIG_FILE.exists() or not LEGACY_CONFIG_FILE.is_file():
        return
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        os.replace(LEGACY_CONFIG_FILE, CONFIG_FILE)
        CONFIG_FILE.chmod(0o600)
    except FileNotFoundError:                 # another process may have moved it first
        pass
    except OSError:
        pass                                  # load_config still reads the legacy file below


def _clean_legacy_example(data: dict) -> dict:
    cleaned = copy.deepcopy(data)
    for key in ("announce_url", "tmdb_api_key", "tracker_api_token", "upload_endpoint"):
        if not has_configured_secret(cleaned.get(key)):
            cleaned[key] = ""
    client = cleaned.get("download_client")
    sample_client = {
        "type": "qbittorrent",
        "url": "http://localhost:8080",
        "username": "admin",
        "category": "upload-movie",
        "tags": "",
        "save_path": "/qbittorrent/downloads/movies",
        "password": "password",
    }
    if isinstance(client, dict) and all(client.get(key) == value for key, value in sample_client.items()):
        cleaned["download_client"] = None
    elif isinstance(client, dict) and client.get("password") == "password":
        client = dict(client)
        client["password"] = ""
        cleaned["download_client"] = client
    if cleaned.get("metadata_user_agent") == "aaodf/1.0 ( you@example.com )":
        cleaned["metadata_user_agent"] = DEFAULT_CONFIG["metadata_user_agent"]
    return cleaned


def _setup_is_complete(config: dict) -> bool:
    return all(has_configured_secret(config.get(key)) for key in (
        "announce_url", "tracker_api_token", "upload_endpoint",
    ))


def _migrate_legacy_config() -> dict | None:
    # Existing releases stored user settings directly in config.json. If that file
    # differs from the new safe template, preserve it in the private runtime file.
    if os.environ.get("AAODF_CONFIG"):
        return None
    legacy = _read_json_object(CONFIG_TEMPLATE_FILE)
    if not legacy or legacy == DEFAULT_CONFIG:
        return None
    migrated = _clean_legacy_example(legacy)
    if "setup_completed" not in migrated:
        migrated["setup_completed"] = _setup_is_complete(migrated)
    _write_config_file(CONFIG_FILE, migrated)
    # Replace any old tracked/local config contents with the safe defaults so API
    # credentials do not remain in the file now named config.json.
    CONFIG_TEMPLATE_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=4) + "\n", encoding="utf-8")
    return migrated


def save_config(data: dict) -> None:
    """Save user settings to the private runtime file with owner-only permissions."""
    _write_config_file(CONFIG_FILE, data)


def load_config() -> dict:
    base = _base_config()
    _migrate_user_config_location()
    data = _read_json_object(CONFIG_FILE)
    if data is None and not os.environ.get("AAODF_CONFIG"):
        data = _read_json_object(LEGACY_CONFIG_FILE)
    if data is None:
        data = _migrate_legacy_config() or {}
    config = copy.deepcopy(base)
    config.update(data)
    # Preserve the previous cover-image preference for existing config files.
    if "description_fields" not in data and "include_cover_in_description" in data:
        include_cover = bool(data["include_cover_in_description"])
        for kind in ("music", "book"):
            config["description_fields"][kind]["cover"] = include_cover
    # Old settings files did not track wizard completion. Do not force an already
    # configured installation through setup again.
    if "setup_completed" not in data:
        config["setup_completed"] = _setup_is_complete(config)
    return config

config = load_config()

ANNOUNCE_URL = config.get("announce_url", "#")
TMDB_API_KEY = config.get("tmdb_api_key", "#")
TRACKER_API_TOKEN = config.get("tracker_api_token", "#")
UPLOAD_ENDPOINT = config.get("upload_endpoint", "#")
TRACKER_SEARCH_ENDPOINT = config.get("tracker_search_endpoint", "").strip()
CONFIRM_BEFORE_UPLOAD = config.get("confirm_before_upload", True)
ANONYMOUS_UPLOAD = config.get("anonymous_upload", False)
PERSONAL_RELEASE = config.get("personal_release", False)
STREAM_OPTIMIZED = config.get("stream_optimized", False)
GROUP_SEPARATOR = config.get("group_separator", "-")
RUN_AS_USER = config.get("run_as_user", "").strip()

def get_screenshot_settings() -> tuple[int, int, int]:
    """Read screenshot settings for the active config, including per-job overrides."""
    data = load_config()

    def setting(key: str, default: int, minimum: int) -> int:
        value = data.get(key, default)
        if isinstance(value, bool):
            return default
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return default
        return parsed if parsed >= minimum else default

    return (
        setting("screenshot_count", 18, 1),
        setting("screenshot_start_seconds", 60, 0),
        setting("screenshot_interval_seconds", 240, 1),
    )

def get_movie_screenshot_count() -> int:
    """Screenshot count for each movie (including movies in packs), separate from other video."""
    value = load_config().get("movie_screenshot_count", 2)
    if isinstance(value, bool):
        return 2
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 2
    return parsed if 1 <= parsed <= 20 else 2
