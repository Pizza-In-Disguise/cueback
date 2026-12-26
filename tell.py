"""Tells the composer when a client has said something.

Not once per note: a while after they've stopped, or straight away when they
say they're done. What's new is worked out when it's sent, so a note that was
written and taken back is never mentioned.
"""

from __future__ import annotations

import threading
import time

QUIET, MOST, SOON = 300.0, 1200.0, 5.0  # seconds: after the last note; at most, from the first; when they're done
KINDS = {"lands": "Lands here", "changes": "Changes here", "backs-off": "Backs off here"}


def _list(x) -> list[dict]:
    return [i for i in x if isinstance(i, dict)] if isinstance(x, list) else []


def _said(x, most: int = 500) -> str:
    return " ".join(x.split())[:most] if isinstance(x, str) else ""


def _clock(x) -> str:
    s = int(x) if isinstance(x, (int, float)) and 0 <= x < 1e6 else 0
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


def heard(film: dict) -> dict:
    """What the composer has been told about, once they've been told about this film."""
    return {
        "marks": {str(m.get("id")): m.get("check") for m in _list(film.get("marks")) if m.get("by") == "director"},
        "music": {str(v.get("id")): v.get("verdict") for c in _list(film.get("cues")) for v in _list(c.get("versions"))},
        "sent": (film.get("sent") or {}).get("at"),
    }


def news(film: dict, was: dict) -> dict | None:
    marks, music = was.get("marks") or {}, was.get("music") or {}
    new, answers, verdicts = [], [], []
    for m in sorted(_list(film.get("marks")), key=lambda m: m["at"] if isinstance(m.get("at"), (int, float)) else 0):
        if m.get("by") != "director":
            continue
        line = {"at": _clock(m.get("at")), "text": _said(m.get("text")) or KINDS.get(str(m.get("kind")), "A mark")}
        if str(m.get("id")) not in marks:
            new.append(line)
        elif m.get("check") in ("yes", "not-yet") and m["check"] != marks[str(m.get("id"))]:
            answers.append({**line, "yes": m["check"] == "yes"})
    for c in _list(film.get("cues")):
        for v in _list(c.get("versions")):
            if v.get("verdict") in ("approved", "changes") and v["verdict"] != music.get(str(v.get("id"))):
                verdicts.append({"cue": _said(f"{c.get('number') or ''} {c.get('name') or ''}", 80), "yes": v["verdict"] == "approved", "text": _said(v.get("wantsText"))})
    sent = film.get("sent") or {}
    done = bool(sent.get("at")) and sent.get("at") != was.get("sent")
    if not (new or answers or verdicts or done):
        return None
    return {
        "film": _said(film.get("title"), 80) or "Your film", "who": _said((film.get("people") or {}).get("director"), 60) or "Your director",
        "done": done, "message": _said(sent.get("message")) if done else "", "marks": new[:60], "more": max(0, len(new) - 60), "answers": answers[:60], "music": verdicts[:60],
    }


class Teller:
    def __init__(self, tell):
        self.tell = tell  # does it for one film; False if it should be tried again
        self.waiting: dict[str, tuple[float, float, bool]] = {}
        self.lock, self.wake, self.ending = threading.Lock(), threading.Event(), False
        threading.Thread(target=self._run, daemon=True).start()

    def soon(self, code: str, done: bool) -> None:
        now = time.monotonic()
        with self.lock:
            first, _, was_done = self.waiting.get(code, (now, now, False))
            self.waiting[code] = (first, now, done or was_done)
        self.wake.set()

    def _due(self, first: float, last: float, done: bool) -> bool:
        now = time.monotonic()
        return now - last >= (SOON if done else QUIET) or now - first >= MOST

    def _run(self) -> None:
        while not self.ending:
            self.wake.wait(timeout=1 if self.waiting else None)
            self.wake.clear()
            for code, w in list(self.waiting.items()):
                if not self.ending and self._due(*w):
                    self._one(code)

    def _one(self, code: str) -> None:
        with self.lock:
            w = self.waiting.pop(code, None)
        if not w:
            return
        try:
            self.tell(code)
        except Exception as e:
            print(f"an alert is waiting: {e}", flush=True)
            with self.lock:
                self.waiting.setdefault(code, (time.monotonic(), time.monotonic(), False))

    def close(self) -> None:
        """The host is about to sleep: say what there is to say."""
        self.ending = True
        self.wake.set()
        for code in list(self.waiting):
            self._one(code)
