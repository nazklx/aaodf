from __future__ import annotations
import os
import random
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .models import Job

from .config import get_movie_screenshot_count, get_screenshot_settings

VIDEO_EXTS = {".mkv", ".mp4"}
FRAME_WORKERS = 4

# Video subtypes chosen when a job is added. Anime and packs have no SxxExx numbering to rely on.
VIDEO_SUBTYPES = ("movie", "moviepack", "tv", "anime", "animemovie", "animemoviepack")
SUBTYPE_LABELS = {
    "movie": "Movie", "moviepack": "Movie / Pack", "tv": "TV", "anime": "Anime",
    "animemovie": "Anime / Movie", "animemoviepack": "Anime / Movie / Pack",
}
MOVIE_SUBTYPES = frozenset({"movie", "moviepack", "animemovie", "animemoviepack"})
PACK_SUBTYPES = frozenset({"moviepack", "animemoviepack"})
TV_SUBTYPES = frozenset({"tv", "anime"})
ANIME_SUBTYPES = frozenset({"anime", "animemovie", "animemoviepack"})

_EPISODE_RE = re.compile(r"(?<![A-Za-z0-9])S(\d{1,3})[ ._-]?E(\d{1,4})(?![0-9])", re.I)
_SAMPLE_RE = re.compile(r"(?:^|[._\- ])samples?(?:[._\- ]|$)", re.I)
# Bonus material that must not eat screenshots or be mistaken for an episode / movie of a pack.
_EXTRA_RE = re.compile(
    r"(?:^|[\s._\-\[(])(?:NCOP|NCED|creditless|clean[ ._-]?(?:opening|ending)|trailers?|teasers?|PVs?|"
    r"promos?|previews?|featurettes?|extras?|bonus|menus?|behind[ ._-]the[ ._-]scenes|interviews?|"
    r"making[ ._-]of|deleted[ ._-]scenes?)(?:$|[\s._\-\])])", re.I)
_BRACKETS_RE = re.compile(r"[\[{(][^\]})]*[\]})]")
_NO_EPISODE = {480, 576, 720, 1080, 2160, 4320}
# Anime numbering, most to least specific: "E05" / "EP05" / "Episode 5", "Show - 05", "[05]", "Show 05".
_ANIME_EP_RES = (
    re.compile(r"(?<![A-Za-z0-9])(?:EP?|Episode)[ ._-]?(\d{1,4})(?:v\d)?(?![A-Za-z0-9])", re.I),
    re.compile(r"[ ._]-[ ._]+(\d{1,4})(?:v\d)?(?![A-Za-z0-9])"),
)
_ANIME_BRACKET_EP_RE = re.compile(r"\[(\d{1,3})(?:v\d)?\]")
_ANIME_TRAILING_EP_RE = re.compile(r"[ ._](\d{1,4})(?:v\d)?$")
_SEASON_HINT_RES = (
    re.compile(r"(?<![A-Za-z0-9])S(\d{1,2})(?![A-Za-z0-9])", re.I),
    re.compile(r"Season[ ._]?(\d{1,2})", re.I),
    re.compile(r"(\d{1,2})(?:st|nd|rd|th)[ ._]Season", re.I),
)
_YEAR_IN_NAME_RE = re.compile(r"(?<![A-Za-z0-9])((?:19|20)\d{2})(?![A-Za-z0-9])")
# A folder named like a season pack: "Show.S01...", "Show Season 2", "2nd Season", "Complete Series".
_SEASON_PACK_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9])S\d{1,3}(?![A-Za-z0-9])|\bSeasons?[ ._-]?\d{1,2}\b|"
    r"\b\d{1,2}(?:st|nd|rd|th)[ ._]Season\b|\bComplete[ ._-]Series\b", re.I)

def err(msg: str) -> None:
    print(msg, file=sys.stderr)

def _plausible_episode(n: int) -> bool:
    return n > 0 and n not in _NO_EPISODE and not (1900 <= n <= 2099)

def anime_episode(p: Path) -> int | None:
    """Episode number of an anime file name without SxxExx: "[Group] Show - 05 (1080p).mkv" -> 5."""
    stem = p.stem
    text = _BRACKETS_RE.sub(" ", stem)
    for rx in _ANIME_EP_RES:
        for m in reversed(list(rx.finditer(text))):
            if _plausible_episode(int(m.group(1))):
                return int(m.group(1))
    for m in reversed(list(_ANIME_BRACKET_EP_RE.finditer(stem))):
        if _plausible_episode(int(m.group(1))):
            return int(m.group(1))
    if (m := _ANIME_TRAILING_EP_RE.search(text.strip())) and _plausible_episode(int(m.group(1))):
        return int(m.group(1))
    return None

def season_hint(p: Path) -> int | None:
    """Season from the file name or its two parent folders ("Season 2", "S02", "2nd Season")."""
    for text in (p.stem, p.parent.name, p.parent.parent.name):
        for rx in _SEASON_HINT_RES:
            if m := rx.search(text):
                return int(m.group(1))
    return None

def episode_info(p: Path, anime: bool = False) -> tuple[int, int] | None:
    m = _EPISODE_RE.search(p.name)
    if m:
        return int(m.group(1)), int(m.group(2))
    if anime and (n := anime_episode(p)):
        return season_hint(p) or 1, n
    return None

def episode_label(p: Path) -> str:
    info = episode_info(p)
    return f"S{info[0]:02d}E{info[1]:02d}" if info else short_name(p, 24)

def _episode_sort_key(p: Path, anime: bool = False) -> tuple:
    info = episode_info(p, anime)
    if info is None:
        return (1, 0, 0, str(p).lower())
    season, episode = info
    return (0, season or 10**6, episode, str(p).lower())

def find_videos(target: Path) -> list[Path]:
    if target.is_file():
        return [target] if target.suffix.lower() in VIDEO_EXTS else []
    videos = [p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    real = [p for p in videos if not any(_SAMPLE_RE.search(part) for part in p.relative_to(target).parts)]
    files = real or videos
    if not any(episode_info(p) for p in files):
        return sorted(files, key=lambda p: (-p.stat().st_size, str(p).lower()))
    return sorted(files, key=_episode_sort_key)

def episode_videos(videos: list[Path], anime: bool = False) -> list[Path]:
    marked = [v for v in videos if episode_info(v, anime)]
    regular = [v for v in marked if episode_info(v, anime)[0] != 0]
    return regular or marked or videos[:1]

def _natural_key(p: Path) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(p.with_suffix("")).lower())]

def _file_size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0

def _is_extra(p: Path, root: Path | None) -> bool:
    try:
        parts = p.relative_to(root).parts if root else (p.parent.name, p.name)
    except ValueError:
        parts = (p.parent.name, p.name)
    return any(_EXTRA_RE.search(part) for part in parts)

def main_videos(videos: list[Path], root: Path | None = None) -> list[Path]:
    """The videos of a release without trailers, featurettes and other bonus material."""
    return [v for v in videos if not _is_extra(v, root)] or list(videos)

def needs_media_type(target: Path, videos: list[Path]) -> bool:
    """True when auto-detect cannot tell what a folder with several videos is.

    A folder is understood when most of its files carry SxxExx numbering or its name reads like a
    season pack ("Show.S01...", "Season 2", "Complete Series"). Several videos that fit neither
    could be a movie pack, a multi-part movie, anime or a TV pack, so the job has to ask."""
    if not target.is_dir():
        return False
    main = main_videos(videos, target)
    if len(main) < 2:
        return False
    numbered = sum(1 for v in main if episode_info(v))
    if numbered * 2 > len(main):
        return False
    return not _SEASON_PACK_NAME_RE.search(target.name)

def pick_sources(videos: list[Path], subtype: str = "", root: Path | None = None) -> list[Path]:
    """The video files of a release that are uploaded and get screenshots, main file first.

    Without a subtype this is the classic behaviour (SxxExx episodes, otherwise the biggest file).
    With one: movie / anime movie = the biggest file; TV and anime = every episode (anime numbered
    by "Show - 05" style names too); movie packs = every movie, in numbering order when the names
    have a number, release-year order when all of them have a year, otherwise by name."""
    if not subtype:
        return episode_videos(videos)
    if len(videos) <= 1:
        return list(videos)

    main = main_videos(videos, root)
    if subtype in ("movie", "animemovie"):
        return [max(main, key=lambda p: (_file_size(p), str(p)))]
    anime = subtype in ANIME_SUBTYPES
    if subtype in PACK_SUBTYPES:
        numbered = [episode_info(v, True) for v in main]
        if all(numbered):
            return sorted(main, key=lambda p: (episode_info(p, True), _natural_key(p)))
        years = [_YEAR_IN_NAME_RE.search(_BRACKETS_RE.sub(" ", v.stem)) or _YEAR_IN_NAME_RE.search(v.stem) for v in main]
        if all(years):
            return sorted(main, key=lambda p: (int((_YEAR_IN_NAME_RE.search(_BRACKETS_RE.sub(" ", p.stem))
                                                    or _YEAR_IN_NAME_RE.search(p.stem)).group(1)), _natural_key(p)))
        return sorted(main, key=_natural_key)
    # tv / anime
    if not any(episode_info(v, anime) for v in main):
        return sorted(main, key=_natural_key)
    return sorted(episode_videos(main, anime), key=lambda p: _episode_sort_key(p, anime))

def video_duration(video: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
            capture_output=True, text=True, check=True,
            stdin=subprocess.DEVNULL,
        ).stdout.strip()
        return float(out)
    except (subprocess.CalledProcessError, ValueError, OSError):
        return None

def short_name(p: Path, width: int = 40) -> str:
    n = p.name
    return n if len(n) <= width else "…" + n[-(width - 1):]

def short_msg(text: object, width: int = 120) -> str:
    lines = str(text).strip().splitlines()
    msg = lines[-1].strip() if lines else ""
    return msg if len(msg) <= width else msg[: width - 1] + "…"

def pause(prompt: str) -> None:
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        import termios, tty
    except ImportError:
        termios = tty = None
    if termios is None or not sys.stdin.isatty():
        sys.stdin.readline()
        return
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
        tty.setcbreak(fd)
        while True:
            ch = os.read(fd, 1)
            if ch in (b"\r", b"\n", b""):
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    sys.stdout.write("\n")

def human_size(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TiB"

def extract_frame(video: Path, ts: int, out: Path) -> str | None:
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-skip_frame", "nokey", "-ss", str(ts), "-i", str(video),
         "-frames:v", "1", "-update", "1", str(out)],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    if r.returncode != 0 or not out.exists():
        return short_msg(r.stderr) or "no frame produced"
    return None

def plan_episode_frames(videos: list[Path], workers: int, frame_count: int) -> list[tuple[Path, int]]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        durations = list(pool.map(video_duration, videos))
    usable = [(v, d) for v, d in zip(videos, durations) if d and d > 60]
    if not usable:      # a pack of very short files still gets frames, spread over all of them
        usable = [(v, d) for v, d in zip(videos, durations) if d and d > 2]
    n = len(usable)
    if n == 0:
        return []

    if n >= frame_count:
        picks = {n // 2} if frame_count == 1 else {
            round(i * (n - 1) / (frame_count - 1)) for i in range(frame_count)
        }
        counts = {i: 1 for i in picks}
    else:
        counts = {i: (frame_count * (i + 1)) // n - (frame_count * i) // n for i in range(n)}

    plan = []
    for i in sorted(counts):
        video, duration = usable[i]
        k = counts[i]
        lo, hi = duration * 0.08, duration * 0.92
        step = (hi - lo) / k
        for j in range(k):
            plan.append((video, int(lo + (j + random.random()) * step)))
    return plan

def extract_frames(videos: list[Path], name: str, out_dir: Path, jitter: bool = False,
                   subtype: str = "") -> None:
    frame_count, first_frame_at, frame_step = get_screenshot_settings()
    workers = min(FRAME_WORKERS, os.cpu_count() or 1)
    jobs = []
    if subtype in MOVIE_SUBTYPES:
        per_movie = get_movie_screenshot_count()
        for movie_index, video in enumerate(videos, 1):
            duration = video_duration(video)
            if duration and duration > 2:
                lo, hi = duration * 0.08, duration * 0.92
                step = (hi - lo) / per_movie
                timestamps = [int(lo + (i + 0.5) * step) for i in range(per_movie)]
                if jitter:
                    reach = max(0, int(step * 0.25))
                    timestamps = [max(1, ts + random.randint(-reach, reach)) for ts in timestamps]
            else:
                timestamps = [first_frame_at + i * frame_step for i in range(per_movie)]
            for frame_index, ts in enumerate(timestamps, 1):
                if duration is not None and ts >= duration:
                    continue
                out = out_dir / f"{name}_movie_{movie_index:02d}_frame_{frame_index:02d}.png"
                jobs.append((len(jobs) + 1, video, ts, out,
                             f"Movie {movie_index} ({video.name}) at {ts}s"))
        print(f"Extracting {len(jobs)} frames ({per_movie} per movie across {len(videos)} movie(s); "
              f"{workers} at a time)...")
    elif len(videos) == 1:
        video = videos[0]
        duration = video_duration(video)
        for i in range(frame_count):
            ts = first_frame_at + i * frame_step
            if jitter:
                reach = max(0, frame_step // 2 - 20)
                ts = max(5, ts + random.randint(-reach, reach))
            if duration is not None and ts >= duration:
                continue
            out = out_dir / f"{name}_frame_{i + 1:02d}.png"
            jobs.append((i + 1, video, ts, out, f"at {ts}s"))
        print(f"Extracting {len(jobs)} frames ({workers} at a time)...")
    else:
        plan = plan_episode_frames(videos, workers, frame_count)
        for i, (video, ts) in enumerate(plan):
            out = out_dir / f"{name}_frame_{i + 1:02d}.png"
            jobs.append((i + 1, video, ts, out, f"{episode_label(video)} at {ts}s"))
        episodes = len({job[1] for job in jobs})
        print(f"Extracting {len(jobs)} random keyframes across {episodes} of {len(videos)} video files ({workers} at a time)...")

    ok_count = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [(idx, label, pool.submit(extract_frame, video, ts, out))
                   for idx, video, ts, out, label in jobs]
        for idx, label, fut in futures:
            if fut.result() is None:
                ok_count += 1
                print(f"  Frame {idx:>2}/{len(jobs)} {label}: done")
            else:
                print(f"  Frame {idx:>2}/{len(jobs)} {label}: FAILED")
    print(f"Extracted {ok_count} frames to: {out_dir}")
