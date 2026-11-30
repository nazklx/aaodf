"""Background tracker duplicate scan.

Tracker searches are rate limited (see `tracker_search_rate_limit`), so a scan of a big
download directory takes minutes. It therefore runs in a thread and the browser polls
for progress instead of holding one long HTTP request open.

The matching itself lives in src/dupes.py. Each item ends up as one of:
  matched    a tracker release is the same as yours (or a pack that already contains it)
  similar    same title but an alternate release (other resolution / source / format / size), only
             some episodes of your season pack, or a loose title match - probably uploadable
  unmatched  nothing relevant on the tracker
  skipped    a folder with no supported media
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from pathlib import Path

from src.config import load_config
from src.dupes import check_item, describe_local
from src.media import MEDIA_EXTS, detect_kind, normalize_hint, video_subtype
from src.tracker import SearchCancelled

log = logging.getLogger(__name__)

MAX_ENTRIES = 5000


def path_size(path: Path) -> int:
    """Total size in bytes of a file, or of everything inside a folder (symlinks are not followed,
    unreadable entries count as 0)."""
    path = Path(path)
    try:
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


class ScanBusy(Exception):
    pass


class ScanTooLarge(Exception):
    pass


class ScanManager:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.scan: dict | None = None
        self.cancel_event = threading.Event()

    # ---------- public API ----------
    def start(self, directory: Path) -> dict:
        with self.lock:
            if self.scan and self.scan["status"] == "running":
                raise ScanBusy()
            candidates = [p for p in directory.iterdir() if not p.name.startswith(".") and p.is_dir()]
            candidates += [p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in MEDIA_EXTS]
            candidates.sort(key=lambda p: (not p.is_dir(), p.name.casefold()))
            if len(candidates) > MAX_ENTRIES:
                raise ScanTooLarge(f"Directory contains more than {MAX_ENTRIES} immediate entries")
            self.cancel_event = threading.Event()
            self.scan = {
                "id": uuid.uuid4().hex[:10], "path": str(directory), "status": "running",
                "total": len(candidates), "done": 0, "searches": 0, "current": "", "error": None,
                "started": time.time(), "finished": None, "results": [],
            }
            threading.Thread(target=self._run, args=(self.scan, candidates, self.cancel_event), daemon=True).start()
            return self._snapshot("", 0)

    def snapshot(self, scan_id: str, since: int) -> dict | None:
        with self.lock:
            return self._snapshot(scan_id, since) if self.scan else None

    def cancel(self) -> bool:
        with self.lock:
            if not self.scan or self.scan["status"] != "running":
                return False
            self.cancel_event.set()
            return True

    # ---------- internals ----------
    def _snapshot(self, scan_id: str, since: int) -> dict:
        s = self.scan
        # A different scan id means the client is looking at an older scan: send everything.
        start = max(0, since) if scan_id == s["id"] else 0
        out = {k: v for k, v in s.items() if k != "results"}
        out["results"] = s["results"][start:]
        out["since"] = start
        return out

    @staticmethod
    def _check(candidate: Path, cancel: threading.Event, cache: dict) -> dict:
        is_dir = candidate.is_dir()
        # Uses the configured media_type (auto-detect by default); per-job overrides don't apply to scans.
        hint = normalize_hint(load_config().get("media_type", "auto"))
        media = detect_kind(candidate, hint)
        item = {
            "path": str(candidate), "name": candidate.name, "kind": "folder" if is_dir else "file",
            "media": media, "query": "", "queries": [], "matches": [], "match_count": 0, "size": 0,
        }
        # A folder with no supported media can't become a job, so don't spend a request on it.
        if is_dir and media is None:
            return {**item, "eligible": False, "status": "skipped", "size": path_size(candidate)}
        local = describe_local(candidate, media, video_subtype(hint))
        result = check_item(local, cancel, cache)
        return {**item, **result, "eligible": True, "size": local.total_size}

    def _run(self, scan: dict, candidates: list[Path], cancel: threading.Event) -> None:
        status, error, name = "done", None, ""
        cache: dict = {}   # tracker results by query: ten episodes of one show cost one search
        try:
            for candidate in candidates:
                if cancel.is_set():
                    raise SearchCancelled()
                name = candidate.name
                with self.lock:
                    scan["current"] = name
                item = self._check(candidate, cancel, cache)
                with self.lock:
                    scan["results"].append(item)
                    scan["done"] += 1
                    scan["searches"] = len(cache)
        except SearchCancelled:
            status = "cancelled"
        except Exception as exc:  # noqa: BLE001 - any failure must end the scan visibly
            log.warning("Duplicate scan failed for %s: %s", name, exc)
            status, error = "failed", f"Tracker search failed for {name}: {exc}"
        with self.lock:
            scan.update(status=status, error=error, finished=time.time(), current="")
