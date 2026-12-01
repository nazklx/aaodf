"""Job queue that drives the existing CLI (`python -m src <target>`) as a subprocess.

The CLI blocks on stdin prompts (review images, confirm upload; music, audiobooks and books
skip the image review) and sometimes asks a question of its own (media type, TMDB link; see
src/prompts.py). This module
watches its stdout for those prompts and answers them when the user clicks a
button in the UI, so none of the pipeline code needs to change.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path

from src.config import MEDIA_TYPES, load_config
from src.core import (MOVIE_SUBTYPES, SUBTYPE_LABELS, TV_SUBTYPES, episode_info, find_videos,
                      needs_media_type, pick_sources)
from src.media import detect_kind, media_sources, normalize_hint, video_subtype

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "output"
STATE_DIR = OUTPUT / ".webui"
ACTIVE = {"queued", "running", "awaiting_input", "awaiting_review", "awaiting_confirm"}
SLOT_HOLDING = {"running", "awaiting_input", "awaiting_review", "awaiting_confirm"}
MAX_LOG_LINES = 5000

# Markers printed by the CLI. Kept in one place because the UI depends on them.
M_REVIEW = "Press ENTER to continue"
M_PLAN_START = "Upload details:"
M_PLAN_END = "1) Upload now"
M_CONFIRM = "0) Cancel"
M_FIELDS = "PLAN_FIELDS "       # JSON describing the editable upload form (see src/tracker.py)
M_PROMPT = "PROMPT "          # JSON question from the CLI (see src/prompts.py), answered with one JSON line
M_JOB_NAME = "Job name:"      # the name the CLI settled on (it can differ from the one predicted by inspect_target)
M_BAD_EDIT = "Invalid edit:"
M_CANNOT_UPLOAD = "Cannot upload:"   # non-video category / type ids are not set
# MusicBrainz / Open Library progress lines printed by src/musicbrainz.py and src/openlibrary.py
M_METADATA = ("Searching MusicBrainz", "Looking up MusicBrainz", "Matched on MusicBrainz", "No MusicBrainz match",
              "MusicBrainz lookup", "Searching Open Library", "Matched on Open Library", "No Open Library match",
              "Open Library lookup")

# doubleup / featured are on/off per-job options like the others; free is a percentage and the
# *_days values say how long a promotion lasts (0 = never expires).
JOB_OPTION_KEYS = ("anonymous_upload", "personal_release", "stream_optimized", "doubleup", "featured")
BOOL_OPTIONS = ("review", "auto_upload") + JOB_OPTION_KEYS
SCREENSHOT_RANGE = (1, 200)
PROMO_INT_OPTIONS = {
    "free": ("Free percentage", 0, 100),
    "free_days": ("Free days", 0, 3650),
    "doubleup_days": ("Double upload days", 0, 3650),
}
# Fields the pre-upload editor may change; src/tracker.py apply_edits() validates the values.
PLAN_EDIT_KEYS = (
    "name", "description", "category_id", "type_id", "resolution_id", "tmdb", "imdb", "tvdb",
    "season_number", "episode_number", "anonymous", "personal_release", "stream", "sd",
    "free", "free_days", "doubleup", "doubleup_days", "featured", "source_url",
)


def _whole_number(value: object, label: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(f"{label} must be a whole number")
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} must be a whole number") from None
    if not lo <= n <= hi:
        raise ValueError(f"{label} must be between {lo} and {hi}")
    return n


def clean_plan_edits(raw: object) -> dict:
    """Validate the edits sent from the pre-upload form. Raises ValueError with a user-facing message."""
    if not isinstance(raw, dict):
        raise ValueError("fields must be an object")
    out = {}
    for key, value in raw.items():
        if key not in PLAN_EDIT_KEYS:
            raise ValueError(f"Unknown field: {key}")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{key} must be a whole number")
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"{key} has an invalid value")
        out[key] = int(value) if isinstance(value, float) else value
    return out


def clean_options(raw: dict) -> dict:
    """Validate per-job options sent by the browser. Raises ValueError with a user-facing message.

    screenshot_count: overrides the setting for this job only.
    media_type: auto / video / movie / moviepack / tv / anime / animemovie / animemoviepack / music /
    audiobook / book for this job only (overrides the setting).
    free / free_days / doubleup / doubleup_days / featured: promotion flags for this job's upload.
    category / save_path: override the download client's qBittorrent category / save path
    (Transmission: save_path becomes its download directory) for this job only.
    """
    out = {k: bool(raw[k]) for k in BOOL_OPTIONS if k in raw}
    media_type = raw.get("media_type")
    if media_type not in (None, ""):
        if not isinstance(media_type, str) or media_type.strip().lower() not in MEDIA_TYPES:
            raise ValueError("Media type must be one of: " + ", ".join(MEDIA_TYPES))
        out["media_type"] = media_type.strip().lower()
    count = raw.get("screenshot_count")
    if count not in (None, ""):
        out["screenshot_count"] = _whole_number(count, "Screenshot count", *SCREENSHOT_RANGE)
    for key, (label, lo, hi) in PROMO_INT_OPTIONS.items():
        value = raw.get(key)
        if value not in (None, ""):
            out[key] = _whole_number(value, label, lo, hi)
    for key, label in (("category", "Category"), ("save_path", "Target directory")):
        value = raw.get(key)
        if value in (None, ""):
            continue
        if not isinstance(value, str):
            raise ValueError(f"{label} must be text")
        value = value.strip()
        if len(value) > 1024 or any(ord(c) < 32 for c in value):
            raise ValueError(f"{label} is not valid")
        if value:
            out[key] = value
    return out


def inspect_target(target: Path, hint: object = "auto") -> dict:
    """Predict what the CLI will do with `target` (same logic as src/cli.py)."""
    if not target.exists():
        return {"ok": False, "error": "Path does not exist"}
    hint = normalize_hint(hint)
    kind = detect_kind(target, hint)
    if kind is None:
        what = ("supported media files (video, music, audiobook or book)" if hint == "auto"
                else "video files" if hint == "video" or hint in SUBTYPE_LABELS else f"{hint} files")
        return {"ok": False, "error": f"No {what} found"}
    if kind != "video":
        sources = media_sources(target, kind)
        release = target.name if target.is_dir() else target.stem
        out_dir = f"UPLOAD.{release}"
        return {
            "ok": True, "kind": kind, "videos": 0, "sources": len(sources), "first": sources[0].name,
            "release": release, "name": release, "out_dir": out_dir,
            "output_exists": (OUTPUT / out_dir).exists(), "tv": False,
        }
    subtype = video_subtype(hint)
    videos = find_videos(target)
    # Several videos that are no season pack: the job will ask for the media type (src/cli.py).
    needs_type = hint == "auto" and needs_media_type(target, videos)
    sources = pick_sources(videos, subtype, target if target.is_dir() else None)
    first = sources[0]
    multi = len(sources) > 1
    release = target.name if target.is_dir() else first.stem
    name = release if multi else first.stem
    out_dir = f"UPLOAD.{name}"
    return {
        "ok": True,
        "kind": "video",
        "videos": len(videos),
        "sources": len(sources),
        "first": first.name,
        "release": release,
        "name": name,
        "out_dir": out_dir,
        "output_exists": (OUTPUT / out_dir).exists(),
        "tv": False if subtype in MOVIE_SUBTYPES else True if subtype in TV_SUBTYPES else any(episode_info(v) for v in videos),
        "subtype": subtype,
        "subtype_label": SUBTYPE_LABELS.get(subtype, ""),
        "needs_type": needs_type,
    }


@dataclass
class Job:
    id: str
    target: str
    options: dict
    status: str = "queued"
    stage: str = "queued"
    percent: int = 0
    detail: str = ""
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    name: str | None = None
    out_dir: str | None = None
    link: str | None = None
    media_kind: str = ""                 # video / music / audiobook / book, as reported by the CLI
    subtype: str = ""                    # video subtype label (Anime, Movie / Pack ...), as reported by the CLI
    source_link: str | None = None       # MusicBrainz / Open Library link that goes to the tracker
    uploaded: bool = False
    error: str | None = None
    plan: list = field(default_factory=list)
    plan_fields: dict = field(default_factory=dict)   # editable upload form, only while awaiting confirmation
    prompt: dict = field(default_factory=dict)        # the CLI's open question (media type / TMDB link), only while awaiting input
    frames_total: int = 0
    frames_done: int = 0
    hosted: int = 0
    hosted_total: int = 0
    exit_code: int | None = None
    regenerating: bool = False

    def public(self, log_count: int) -> dict:
        d = asdict(self)
        d["log_count"] = log_count
        return d


class JobManager:
    def __init__(self, max_concurrent: int = 1):
        self.lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self.logs: dict[str, list[str]] = {}
        self.procs: dict[str, subprocess.Popen] = {}
        self.cancelled: set[str] = set()
        self.declined: set[str] = set()
        self.max_concurrent = max_concurrent
        self._save_lock = threading.Lock()   # serializes state.json writes (see _save)
        self._save_seq = 0                   # snapshot counter, taken under self.lock
        self._saved_seq = 0                  # newest snapshot that reached disk
        self._save_warned = 0.0
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "logs").mkdir(exist_ok=True)
        self._load()

    # ---------- persistence ----------
    def _state_file(self) -> Path:
        return STATE_DIR / "state.json"

    def _save(self) -> None:
        """Persist the queue. Never raises: losing a state write must not fail or cancel a job.

        _save() is called from many threads (one per running job plus the web server). They used
        to share a single "state.tmp", so one thread's rename could move the file out from under
        another's ("No such file or directory: state.tmp -> state.json"). Now each write goes to
        its own temp file, writes are serialized, and an older snapshot never overwrites a newer one.
        """
        with self.lock:
            self._save_seq += 1
            seq = self._save_seq
            payload = json.dumps({
                "max_concurrent": self.max_concurrent,
                "jobs": [asdict(self.jobs[i]) for i in self.order if i in self.jobs],
            })
        with self._save_lock:
            if seq < self._saved_seq:
                return                      # a newer snapshot has already been written
            final = self._state_file()
            tmp = final.with_name(f"{final.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
            last_error: Exception | None = None
            for _ in range(3):
                try:
                    STATE_DIR.mkdir(parents=True, exist_ok=True)   # in case output/ was cleaned meanwhile
                    tmp.write_text(payload, encoding="utf-8")
                    os.replace(tmp, final)
                    self._saved_seq = seq
                    return
                except OSError as e:
                    last_error = e
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    time.sleep(0.05)
            now = time.time()
            if now - self._save_warned > 60:    # don't spam the console
                self._save_warned = now
                print(f"Warning: could not save job state: {last_error}", file=sys.stderr)

    def _load(self) -> None:
        try:
            data = json.loads(self._state_file().read_text(encoding="utf-8"))
        except Exception:
            return
        self.max_concurrent = int(data.get("max_concurrent", self.max_concurrent))
        for d in data.get("jobs", []):
            try:
                j = Job(**d)
            except TypeError:
                continue
            if j.status in ACTIVE:
                j.status, j.stage, j.error = "interrupted", "interrupted", "Server restarted while this job was active"
                j.finished = time.time()
            self.jobs[j.id] = j
            self.order.append(j.id)
            lf = STATE_DIR / "logs" / f"{j.id}.log"
            try:
                self.logs[j.id] = lf.read_text(encoding="utf-8", errors="replace").splitlines()[-MAX_LOG_LINES:]
            except OSError:
                self.logs[j.id] = []

    # ---------- public API ----------
    def list(self) -> list[dict]:
        with self.lock:
            return [self.jobs[i].public(len(self.logs.get(i, []))) for i in reversed(self.order)]

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def log_since(self, job_id: str, since: int) -> list[str]:
        with self.lock:
            return self.logs.get(job_id, [])[since:]

    def add(self, paths: list[str], options: dict) -> tuple[list[dict], list[str]]:
        created, skipped = [], []
        with self.lock:
            busy = {j.target for j in self.jobs.values() if j.status in ACTIVE}
            for p in paths:
                if p in busy:
                    skipped.append(p)
                    continue
                job = Job(id=uuid.uuid4().hex[:10], target=p, options=dict(options))
                self.jobs[job.id] = job
                self.order.append(job.id)
                self.logs[job.id] = []
                busy.add(p)
                created.append(job.public(0))
        self._save()
        self._pump()
        return created, skipped

    def set_max_concurrent(self, n: int) -> None:
        self.max_concurrent = max(1, min(8, n))
        self._save()
        self._pump()

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status not in ACTIVE:
                return False
            self.cancelled.add(job_id)
            proc = self.procs.get(job_id)
            if job.status == "queued":
                self._finish(job, "cancelled", "Cancelled while queued")
        if proc:
            self._kill(proc)
        self._save()
        return True

    def retry(self, job_id: str) -> dict | None:
        job = self.jobs.get(job_id)
        if not job or job.status in ACTIVE:
            return None
        created, _ = self.add([job.target], job.options)
        return created[0] if created else None

    def remove(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status in ACTIVE:
                return False
            self.jobs.pop(job_id)
            self.order.remove(job_id)
            self.logs.pop(job_id, None)
        (STATE_DIR / "logs" / f"{job_id}.log").unlink(missing_ok=True)
        self._save()
        return True

    def clear_finished(self) -> int:
        with self.lock:
            ids = [i for i in self.order if self.jobs[i].status not in ACTIVE]
        return sum(self.remove(i) for i in ids)

    def proceed(self, job_id: str, keep: list[str] | None = None) -> str | None:
        """Answer the review prompt (ENTER). Returns an error string or None.

        With `keep` (a list of image file names) only those images are uploaded and every
        other PNG in the job's folder is deleted first. Nothing is deleted unless the whole
        list checks out, so a stale selection can't wipe the wrong images.
        """
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status != "awaiting_review":
                return "Job is not waiting for review"
            if job.regenerating:
                return "Frames are still being regenerated"
            pngs = {p.name: p for p in (OUTPUT / (job.out_dir or "")).glob("*.png")}
            if keep is None:
                if not pngs:
                    return "No images left - regenerate frames or cancel the job"
            else:
                wanted = set(keep)
                if not wanted:
                    return "Select at least one image to keep"
                unknown = sorted(wanted - pngs.keys())
                if unknown:
                    return "These images no longer exist (the list changed): " + ", ".join(unknown[:3])
                dropped = [p for n, p in pngs.items() if n not in wanted]
                for p in dropped:
                    p.unlink(missing_ok=True)
                self._append(job_id, f"Keeping {len(wanted)} selected image(s), deleted {len(dropped)} other(s)")
            job.status, job.stage = "running", "hosting"
            self._write(job_id, "\n")
        self._save()
        return None

    def confirm(self, job_id: str, go: bool, fields: dict | None = None) -> str | None:
        """Answer the confirm prompt. `fields` are edits to the upload form; the CLI validates them
        and, if any are invalid, changes nothing and asks again (the UI sees that as a new prompt)."""
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status != "awaiting_confirm":
                return "Job is not waiting for upload confirmation"
            if go:
                job.status, job.stage, job.error = "running", "uploading", None
                if fields:
                    self._append(job_id, "Applying edits: " + ", ".join(sorted(fields)))
                    self._write(job_id, "u\n" + json.dumps(fields) + "\n")
                else:
                    self._write(job_id, "1\n")
            else:
                self.declined.add(job_id)
                job.status, job.stage = "running", "finalize"
                self._write(job_id, "0\n")
        self._save()
        return None

    def answer(self, job_id: str, body: dict) -> str | None:
        """Answer the CLI's open question: {"media_type": ...} and, for the TMDB question, {"tmdb": ...}.

        The chosen media type is kept in the job's options, so a retry does not ask again and the
        frame regeneration (webui/regen.py) selects the same files as the job."""
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status != "awaiting_input":
                return "Job is not waiting for an answer"
            allowed = {value for value, _ in job.prompt.get("choices", [])}
            media_type = body.get("media_type", "")
            if not isinstance(media_type, str) or media_type not in allowed:
                return "Pick one of the offered media types"
            reply = {"media_type": media_type}
            if job.prompt.get("kind") == "tmdb":
                link = body.get("tmdb") or ""
                if not isinstance(link, str) or len(link) > 300 or any(ord(c) < 32 for c in link):
                    return "The TMDB link is not valid"
                reply["tmdb"] = link.strip()
            if media_type:
                job.options["media_type"] = media_type
                self._set_cfg_media_type(job_id, media_type)
            shown = SUBTYPE_LABELS.get(media_type, "auto-detect")
            self._append(job_id, f"Answered: media type {shown}" + (f", TMDB {reply['tmdb']}" if reply.get("tmdb") else ""))
            job.status, job.prompt = "running", {}
            self._write(job_id, json.dumps(reply) + "\n")
        self._save()
        return None

    def regenerate(self, job_id: str) -> str | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status != "awaiting_review":
                return "Job is not waiting for review"
            if job.regenerating:
                return "Already regenerating"
            job.regenerating = True
        threading.Thread(target=self._regen_worker, args=(job_id,), daemon=True).start()
        return None

    # ---------- internals ----------
    def _write(self, job_id: str, text: str) -> None:
        proc = self.procs.get(job_id)
        if proc and proc.stdin:
            try:
                proc.stdin.write(text)
                proc.stdin.flush()
            except OSError:
                pass

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    def _running_count(self) -> int:
        # Paused jobs still have a live CLI process and keep their concurrency slot.
        return sum(1 for j in self.jobs.values() if j.status in SLOT_HOLDING)

    def _pump(self) -> None:
        with self.lock:
            for jid in self.order:
                if self._running_count() >= self.max_concurrent:
                    break
                job = self.jobs[jid]
                if job.status == "queued":
                    job.status, job.stage, job.started = "running", "starting", time.time()
                    job.percent = 2
                    threading.Thread(target=self._run, args=(jid,), daemon=True).start()
        self._save()

    def _finish(self, job: Job, status: str, error: str | None = None) -> None:
        job.status, job.finished = status, time.time()
        job.stage = status
        job.plan_fields = {}
        job.prompt = {}
        if status in ("finished",) and job.uploaded:
            job.percent = 100
        if error:
            job.error = error

    def _append(self, jid: str, line: str) -> None:
        buf = self.logs.setdefault(jid, [])
        buf.append(line)
        if len(buf) > MAX_LOG_LINES:
            del buf[: len(buf) - MAX_LOG_LINES]
        try:
            (STATE_DIR / "logs").mkdir(parents=True, exist_ok=True)
            with open(STATE_DIR / "logs" / f"{jid}.log", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    @staticmethod
    def _set_cfg_media_type(jid: str, media_type: str) -> None:
        """Put an answered media type into the job's config file, which webui/regen.py reads."""
        path = STATE_DIR / f"cfg-{jid}.json"
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            cfg["media_type"] = media_type
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
        except (OSError, ValueError):
            pass

    def _config_for(self, job: Job) -> Path:
        cfg = load_config()
        for k in JOB_OPTION_KEYS:
            if k in job.options:
                cfg[k] = bool(job.options[k])
        for k in ("screenshot_count", "media_type", *PROMO_INT_OPTIONS):
            if k in job.options:
                cfg[k] = job.options[k]
        category, save_path = job.options.get("category"), job.options.get("save_path")
        if category or save_path:
            client = cfg.get("download_client")
            if isinstance(client, dict) and client:
                client = dict(client)
                if category:
                    client["category"] = category
                if save_path:
                    transmission = str(client.get("type", "")).strip().lower() == "transmission"
                    client["download_dir" if transmission else "save_path"] = save_path
                cfg["download_client"] = client
            else:
                with self.lock:
                    self._append(job.id, "Note: no download client is configured, so the category / target "
                                         "directory for this job are ignored")
        # Without auto-upload the CLI shows its confirm prompt, which the UI answers.
        cfg["confirm_before_upload"] = not job.options.get("auto_upload", False)
        path = STATE_DIR / f"cfg-{job.id}.json"
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return path

    def _run(self, jid: str) -> None:
        job = self.jobs[jid]
        cfg_path = None
        try:
            info = inspect_target(Path(job.target), job.options.get("media_type", "auto"))
            if not info["ok"]:
                with self.lock:
                    self._append(jid, f"Error: {info['error']}: {job.target}")
                    self._finish(job, "failed", info["error"])
                return
            with self.lock:
                clash = next((j for j in self.jobs.values() if j.id != jid and j.out_dir == info["out_dir"]
                              and j.status in ACTIVE), None)
                if clash:
                    self._append(jid, f"Error: output folder {info['out_dir']} is in use by another active job")
                    self._finish(job, "failed", "Output folder is used by another active job")
                    return
                job.name, job.out_dir = info["name"], info["out_dir"]
                if jid in self.cancelled:
                    self._finish(job, "cancelled", "Cancelled")
                    return
            cfg_path = self._config_for(job)
            env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONPATH="src", AAODF_CONFIG=str(cfg_path))
            proc = subprocess.Popen(
                [sys.executable, "-m", "src", job.target], cwd=ROOT, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
            )
            with self.lock:
                self.procs[jid] = proc
                if jid in self.cancelled:
                    self._kill(proc)
            for raw in proc.stdout:
                with self.lock:
                    self._on_line(job, raw.rstrip("\r\n"))
            rc = proc.wait()
            with self.lock:
                job.exit_code = rc
                if jid in self.cancelled:
                    self._finish(job, "cancelled", "Cancelled")
                elif rc != 0:
                    self._finish(job, "failed", job.error or self._last_line(jid) or f"Exited with code {rc}")
                elif job.uploaded:
                    self._finish(job, "finished")
                else:
                    reason = "Upload declined" if jid in self.declined else (job.error or "Ended without uploading")
                    self._finish(job, "finished", reason)
        except Exception as e:  # noqa: BLE001 - surface any launcher error in the UI
            with self.lock:
                self._append(jid, f"Error: {e}")
                self._finish(job, "failed", str(e))
        finally:
            with self.lock:
                self.procs.pop(jid, None)
            if cfg_path:
                cfg_path.unlink(missing_ok=True)
            self._save()
            self._pump()

    def _last_line(self, jid: str) -> str:
        for line in reversed(self.logs.get(jid, [])):
            if line.strip():
                return line.strip()[:300]
        return ""

    def _on_line(self, job: Job, line: str) -> None:
        jid = job.id
        s = line.strip()
        if s.startswith(M_PROMPT):      # the JSON is for the UI; the log gets the question in words
            try:
                self._append(jid, "Question: " + str(json.loads(s[len(M_PROMPT):]).get("reason", "")))
            except (ValueError, AttributeError):
                self._append(jid, line)
        else:
            self._append(jid, line)
        changed = False

        if s.startswith(M_FIELDS):
            try:
                parsed = json.loads(s[len(M_FIELDS):])
            except ValueError:
                parsed = None
            job.plan_fields = parsed if isinstance(parsed, dict) else {}
        elif s.startswith(M_PROMPT):
            try:
                parsed = json.loads(s[len(M_PROMPT):])
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("choices"), list):
                job.prompt = parsed
                job.status = "awaiting_input"
                changed = True
            else:                       # unreadable question: answer with nothing so the CLI carries on
                self._write(jid, "{}\n")
        elif s.startswith(M_JOB_NAME):
            name = s.split(":", 1)[1].strip()
            if name:
                job.name, job.out_dir = name, f"UPLOAD.{name}"
                changed = True
        elif s.startswith("Media type:"):
            job.media_kind = s.split(":", 1)[1].strip()
            changed = True
        elif s.startswith("Video subtype:"):
            job.subtype = s.split(":", 1)[1].strip()
            changed = True
        elif s.startswith("Source link:") and not getattr(job, "_collecting", False):   # the plan summary has a line like it
            job.source_link = s.split(":", 1)[1].strip()
            changed = True
        elif s.startswith(M_METADATA):
            job.stage, job.detail = "metadata", s
            changed = True
        elif m := re.match(r"Extracting (\d+) ", s):
            job.stage, job.frames_total, job.frames_done = "frames", int(m.group(1)), 0
            changed = True
        elif re.match(r"Frame\s+\d+/\d+ .*: (done|FAILED)$", s):
            job.frames_done += 1
        elif s.startswith("Extracted ") and " frames to" in s:
            job.detail = s
        elif M_REVIEW in s:
            if job.options.get("review", True):
                job.status, job.stage = "awaiting_review", "review"
                changed = True
            else:
                job.stage = "hosting"
                self._write(job.id, "\n")
        elif m := re.match(r"\[(\d+)/(\d+)\] ", s):
            job.stage, job.hosted, job.hosted_total = "hosting", int(m.group(1)) - 1, int(m.group(2))
            changed = True
        elif m := re.match(r"Uploaded (\d+)/(\d+) images", s):
            job.hosted, job.hosted_total = int(m.group(1)), int(m.group(2))
        elif s.startswith("No PNG files found"):
            job.error = "No images to upload"
        elif s.startswith("TORRENT DETAILS"):
            job.stage = "finalize"
            changed = True
        elif s.startswith(("Searching TMDB", "Matched on TMDB", "No TMDB match")):
            job.stage, job.detail = "finalize", s
            changed = True
        elif s.startswith("Generating nfo"):
            job.stage = "uploading"
            changed = True
        elif s.startswith(M_PLAN_START):
            job.plan = []
            job._collecting = True  # type: ignore[attr-defined]
        elif M_PLAN_END in s:
            job._collecting = False  # type: ignore[attr-defined]
        elif M_CONFIRM in s:
            job.status, job.stage = "awaiting_confirm", "confirm"
            changed = True
        elif getattr(job, "_collecting", False) and s:
            job.plan.append(s)
        elif s.startswith("Upload successful"):
            job.uploaded = True
            job.error = None
        elif s.startswith("Link:"):
            job.link = s.split(":", 1)[1].strip()
        elif s.startswith(("Upload failed", "Response:", M_BAD_EDIT, M_CANNOT_UPLOAD)):
            job.error = s[:300]
        elif s.endswith("skipping tracker upload.") or s.startswith("Error:"):
            job.error = s[:300]

        job.percent = self._percent(job)
        if changed:
            self._save()

    @staticmethod
    def _percent(j: Job) -> int:
        frac = lambda a, b: (min(a, b) / b) if b else 0
        return {
            "queued": 0, "starting": 2, "metadata": 30,
            "frames": 5 + int(35 * frac(j.frames_done, j.frames_total)),
            "review": 40,
            "hosting": 40 + int(40 * frac(j.hosted, j.hosted_total)),
            "finalize": 85, "confirm": 92, "uploading": 96,
        }.get(j.stage, j.percent)

    def _regen_worker(self, jid: str) -> None:
        job = self.jobs[jid]
        try:
            cmd = [sys.executable, "-m", "webui.regen", job.target, "--name", job.name or "", "--out", str(OUTPUT / (job.out_dir or ""))]
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            job_cfg = STATE_DIR / f"cfg-{jid}.json"  # same per-job config the main run uses (screenshot count)
            if job_cfg.exists():
                env["AAODF_CONFIG"] = str(job_cfg)
            proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, env=env)
            for line in proc.stdout:
                with self.lock:
                    self._append(jid, "[regen] " + line.rstrip())
            proc.wait()
        finally:
            with self.lock:
                job.regenerating = False
