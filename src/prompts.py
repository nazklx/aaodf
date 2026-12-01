"""Questions a job asks when it cannot work something out by itself.

In a terminal the question is a normal menu. When stdin is a pipe (the web UI) the question goes out
as one `PROMPT {json}` line and the answer comes back as one line of JSON on stdin:
    {"media_type": "moviepack"}                       media type question
    {"media_type": "movie", "tmdb": "<link or id>"}   TMDB question (blank tmdb = skip)
If nobody can answer (stdin closed) the functions return None and the caller carries on as before."""
from __future__ import annotations
import json
import re
import sys

from .core import SUBTYPE_LABELS

PROMPT_MARKER = "PROMPT "
# Order of the choices: the usual answer for "several videos, no episode numbers" first.
CHOICE_ORDER = ("moviepack", "movie", "tv", "anime", "animemovie", "animemoviepack")
_AUTO_LABEL = "Auto-detect (no change)"

_TMDB_LINK_RES = (
    re.compile(r"(?:https?://)?(?:www\.)?themoviedb\.org/(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?(movie|tv)/(\d{1,9})(?:[-/?#].*)?", re.I),
    re.compile(r"(movie|tv)/(\d{1,9})", re.I),
    re.compile(r"()(\d{1,9})"),
)

def parse_tmdb_link(text: str) -> tuple[str | None, int] | None:
    """(kind, id) from a TMDB link ("https://www.themoviedb.org/movie/603-the-matrix"), "tv/1396" or
    a bare id (kind None). None when the text is none of those."""
    value = str(text or "").strip()
    for rx in _TMDB_LINK_RES:
        if (m := rx.fullmatch(value)) and int(m.group(2)) > 0:
            return (m.group(1).lower() or None), int(m.group(2))
    return None

def choices(include_auto: bool = True) -> list[list[str]]:
    out = [[value, SUBTYPE_LABELS[value]] for value in CHOICE_ORDER]
    return out + [["", _AUTO_LABEL]] if include_auto else out

def _from_web() -> bool:
    return not sys.stdin.isatty()

def _web_answer(payload: dict) -> dict | None:
    print(PROMPT_MARKER + json.dumps(payload), flush=True)
    line = sys.stdin.readline()
    if not line:
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}

def _menu(options: list[list[str]], default: str) -> str | None:
    """Numbered terminal menu. ENTER takes `default`; None when stdin is closed."""
    labels = dict(options)
    for i, (_, label) in enumerate(options, 1):
        print(f"  {i}) {label}")
    while True:
        try:
            raw = input(f"Media type [1-{len(options)}, ENTER = {labels.get(default, _AUTO_LABEL)}]: ").strip()
        except EOFError:
            return None
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        print("Not a valid choice.")

def ask_media_type(reason: str, default: str = "moviepack") -> str | None:
    """Ask which video media type a release is. Returns a subtype ("" = keep auto-detect) or None."""
    options = choices()
    if _from_web():
        answer = _web_answer({"kind": "media_type", "reason": reason, "choices": options, "default": default})
        if answer is None:
            return None
        value = answer.get("media_type")
        return value if value in dict(options) else ""
    print(reason)
    return _menu(options, default)

def ask_tmdb(reason: str, subtype: str = "", error: str = "") -> dict | None:
    """Ask for the media type and a TMDB link after the automatic lookup failed.
    Returns {"media_type": subtype or "", "tmdb": text} (blank tmdb = skip) or None when nobody can answer."""
    options = choices()
    if _from_web():
        answer = _web_answer({"kind": "tmdb", "reason": reason, "choices": options, "default": subtype, "error": error})
        if answer is None:
            return None
        value = answer.get("media_type")
        return {"media_type": value if value in dict(options) else subtype, "tmdb": str(answer.get("tmdb") or "").strip()}
    if error:
        print(error)
    else:
        print(reason)
    media_type = _menu(options, subtype)
    if media_type is None:
        return None
    try:
        link = input("TMDB link, e.g. https://www.themoviedb.org/movie/603 (ENTER = skip): ").strip()
    except EOFError:
        return None
    return {"media_type": media_type, "tmdb": link}
