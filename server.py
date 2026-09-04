#!/usr/bin/env python3
"""
Cueback AI proxy — serves the prototype AND a /api/summarise endpoint that turns a
project brief into a composer-facing summary. The AI provider is swappable, so you can
use a FREE one. Your keys (when a provider needs one) stay here, never in the page.

Run:
    cd "/Volumes/AHAAAAAA/Claude/code/composer"
    python3 server.py            # then open http://localhost:8787

Pick a provider with the PROVIDER env var (auto-detected if you don't set it):
    PROVIDER=ollama   (FREE, local, private — needs the Ollama app + a pulled model)
    PROVIDER=gemini   (FREE cloud tier — needs GEMINI_API_KEY from Google AI Studio)
    PROVIDER=groq     (FREE cloud tier — needs GROQ_API_KEY from console.groq.com)
    PROVIDER=anthropic(paid — needs ANTHROPIC_API_KEY; best quality)

Auto-detect order when PROVIDER is unset: anthropic key → gemini key → groq key → ollama.

Free / local example (recommended):
    1) Install Ollama from https://ollama.com  (then it runs in the background)
    2) In Terminal:  ollama pull llama3.2
    3) python3 server.py      (PROVIDER defaults to ollama when no keys are set)

Nothing breaks without a provider: if the AI call fails, the endpoint returns an error
and the browser quietly falls back to the built-in offline summariser.

Optional model overrides:  OLLAMA_MODEL, GEMINI_MODEL, GROQ_MODEL, ANTHROPIC_MODEL
Optional:  PORT (default 8787), OLLAMA_URL (default http://localhost:11434)
"""

import hmac
import json
import os
import re
import secrets
import sys
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8787"))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")

MIME = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8", ".svg": "image/svg+xml", ".ico": "image/x-icon",
    ".png": "image/png", ".jpg": "image/jpeg", ".mp3": "audio/mpeg", ".wav": "audio/wav",
}

SYSTEM = (
    "You are helping a screen composer. You are given a filled-in onboarding brief for a "
    "scoring project. Extract the facts into a flat JSON object — do NOT write prose, and "
    "do NOT format it; another program lays it out.\n\n"
    "Use exactly these keys. Set a key to \"\" (or [] for access) when the brief does not "
    "cover it. NEVER invent, guess, or pad — empty is correct when the brief is silent.\n"
    "- \"title\": the project or track name, or the artist.\n"
    "- \"deadline\": due / delivery / release dates as a short phrase; else \"\".\n"
    "- \"access\": ONLY passwords, login codes, or URLs/links stated in the brief — NOT "
    "reference tracks, temp music, or titles; else [].\n"
    "- \"project\": what it is — format, length, platforms — as one short phrase.\n"
    "- \"references_mood\": reference titles, tone words, and sound textures.\n"
    "- \"emotional_arc\": how the feeling should change across the piece; else \"\".\n"
    "- \"key_moments\": specific scenes or hits to catch, with timestamps if the brief gives them; else \"\".\n"
    "- \"instruments\": musical instruments or specific sounds the client asked for; else \"\".\n"
    "- \"notes\": anything else genuinely useful; else \"\".\n\n"
    "Each value is a short plain-text phrase, not a paragraph. Respond with ONLY the JSON object."
)


def provider():
    p = os.environ.get("PROVIDER", "").strip().lower()
    if p:
        return p
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("GROQ_API_KEY"):
        return "groq"
    return "ollama"


def _http_json(url, payload=None, headers=None, method="POST", timeout=120):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


_SECTIONS = ["Project + Deadline", "References / Mood", "Emotional Arc",
             "Key Moments", "Instruments", "Notes", "Still need from client"]


def _coerce_text(v):
    """Models sometimes return summary as a list of bullets or a nested object — flatten to text."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "\n".join(_coerce_text(x) for x in v)
    if isinstance(v, dict):
        return "\n".join(_coerce_text(x) for x in v.values())
    return str(v)


def _clean_summary(s):
    """Drop empty bullets ('- ' with nothing after) and section headers that ended up with no content."""
    kept = []
    for ln in s.splitlines():
        t = ln.strip()
        if not t:
            continue
        if t[:1] in "-•*–—" and t.lstrip("-•*–— ").strip() == "":
            continue  # a bare bullet marker, no content
        kept.append(ln.rstrip())
    heads = {h.lower().rstrip(":") for h in _SECTIONS}

    def is_head(ln):
        return ln.strip().rstrip(":").lower() in heads
    out = []
    for i, ln in enumerate(kept):
        if is_head(ln):
            nxt = kept[i + 1] if i + 1 < len(kept) else None
            if nxt is None or is_head(nxt):
                continue  # orphan header with no bullets under it
        out.append(ln)
    return "\n".join(out).strip()


_FIELD_KEYS = ("deadline", "access", "project", "references_mood",
               "emotional_arc", "key_moments", "instruments", "notes")


def _bullets(val):
    """Split a field value into clean one-line bullets."""
    out = []
    for piece in _coerce_text(val).split("\n"):
        p = piece.strip().lstrip("-•*–— ").strip()
        if p:
            out.append(p)
    return out


def _assemble_brief(d):
    """Turn the model's flat fields into the composer's scannable layout (deterministic)."""
    def g(k):
        return _coerce_text(d.get(k)).strip()

    deadline = g("deadline")
    access_raw = d.get("access")
    access = ([_coerce_text(x).strip() for x in access_raw] if isinstance(access_raw, list)
              else ([g("access")] if g("access") else []))
    access = [a for a in access if a]
    project, refs, arc = g("project"), g("references_mood"), g("emotional_arc")
    moments, instruments, notes = g("key_moments"), g("instruments"), g("notes")

    lines = []
    if deadline:
        lines.append("⚑ " + deadline)
    for a in access:
        lines.append("⚑ " + a)

    for header, val in (("Project + Deadline", project), ("References / Mood", refs),
                        ("Emotional Arc", arc), ("Key Moments", moments),
                        ("Instruments", instruments), ("Notes", notes)):
        bs = _bullets(val)
        if bs:
            lines.append(header)
            lines.extend("- " + b for b in bs)

    need = []
    if not arc:
        need.append("Emotional arc / timeline")
    if not re.search(r"\d{1,2}:\d{2}", moments):
        need.append("Specific scene timestamps")
    if not instruments:
        need.append("Instrument preferences")
    blob = " ".join([project, refs, notes]).lower()
    has_link = any(("http" in a.lower() or "www." in a.lower()) for a in access)
    if not has_link and any(w in blob for w in ("video", "film", "animatic", "rough cut", "rough-cut", "edit", "cut")):
        need.append("Animatic / video link")
    if need:
        lines.append("Still need from client:")
        lines.extend("- " + n for n in need)

    return {"title": g("title").strip('"')[:80], "summary": "\n".join(lines).strip()}


def _extract_json(s):
    """Parse a model reply into {title, summary}. Prefers the flat-field shape (we format
    it ourselves); falls back to a legacy {title, summary} or raw prose."""
    s = (s or "").strip()
    d = None
    try:
        d = json.loads(s)
    except Exception:
        i, j = s.find("{"), s.rfind("}")
        if i != -1 and j != -1:
            try:
                d = json.loads(s[i:j + 1])
            except Exception:
                d = None
    if isinstance(d, dict):
        if any(k in d for k in _FIELD_KEYS):
            return _assemble_brief(d)
        if d.get("summary") or d.get("title"):
            title = _coerce_text(d.get("title")).strip().strip('"')
            return {"title": title[:80], "summary": _clean_summary(_coerce_text(d.get("summary")))}
    first = next((ln.strip(" #-*") for ln in s.splitlines() if ln.strip()), "")
    return {"title": first[:60], "summary": _clean_summary(s)[:1200]}


# ---- providers ----
def summarise_ollama(text):
    model = os.environ.get("OLLAMA_MODEL", "llama3.2")
    body = {"model": model, "stream": False, "format": "json",
            "options": {"temperature": 0.3},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": text[:60000]}]}
    try:
        r = _http_json(OLLAMA_URL + "/api/chat", body, timeout=180)
    except urllib.error.URLError as e:
        raise RuntimeError("Can't reach Ollama at %s (%s). Is the Ollama app running, and have you run `ollama pull %s`?"
                           % (OLLAMA_URL, getattr(e, "reason", e), model))
    return _extract_json((r.get("message") or {}).get("content", ""))


def summarise_gemini(text):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("Set GEMINI_API_KEY (free key from https://aistudio.google.com/apikey).")
    model = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s" % (model, key)
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": text[:60000]}]}],
        "generationConfig": {
            "temperature": 0.3, "responseMimeType": "application/json",
            "responseSchema": {"type": "object",
                               "properties": {"title": {"type": "string"}, "summary": {"type": "string"}},
                               "required": ["title", "summary"]},
        },
    }
    r = _http_json(url, body, timeout=90)
    cand = (r.get("candidates") or [{}])[0]
    parts = ((cand.get("content") or {}).get("parts") or [{}])
    return _extract_json(parts[0].get("text", ""))


def summarise_groq(text):
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        raise RuntimeError("Set GROQ_API_KEY (free key from https://console.groq.com/keys).")
    model = os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant")
    body = {"model": model, "temperature": 0.3, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": text[:60000]}]}
    r = _http_json("https://api.groq.com/openai/v1/chat/completions", body,
                   headers={"Authorization": "Bearer " + key}, timeout=90)
    return _extract_json((r.get("choices") or [{}])[0].get("message", {}).get("content", ""))


_anthropic = None
def summarise_anthropic(text):
    global _anthropic
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("Set ANTHROPIC_API_KEY for the Claude provider.")
    if _anthropic is None:
        import anthropic
        _anthropic = anthropic.Anthropic()
    model = os.environ.get("ANTHROPIC_MODEL", "claude-opus-5")
    resp = _anthropic.messages.create(
        model=model, max_tokens=2048,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "summary": {"type": "string"}},
            "required": ["title", "summary"], "additionalProperties": False}}},
        system=SYSTEM, messages=[{"role": "user", "content": text[:60000]}])
    if getattr(resp, "stop_reason", None) == "refusal":
        raise RuntimeError("model declined this content")
    out = next((b.text for b in resp.content if b.type == "text"), "")
    return _extract_json(out)


def summarise(text):
    p = provider()
    fn = {"ollama": summarise_ollama, "gemini": summarise_gemini,
          "groq": summarise_groq, "anthropic": summarise_anthropic}.get(p)
    if not fn:
        raise RuntimeError("Unknown PROVIDER '%s' (use ollama, gemini, groq, or anthropic)." % p)
    return fn(text)


# ---------------------------------------------------------------------------
# Collaboration backend (Phase 1) — server-side projects, audio & share links.
# Stdlib only, stored on disk under ./data. Token-gated: the EDITOR link
# (composer) can save & upload audio; the VIEWER link (director) is read-only
# but can post feedback. Same code whether it runs on localhost or a host.
# ---------------------------------------------------------------------------
DATA = ROOT / "data"
PROJ_DIR = DATA / "projects"
AUDIO_DIR = DATA / "audio"
MAX_JSON = 8 * 1024 * 1024
MAX_AUDIO = 80 * 1024 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
AUDIO_MIME = {"mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4", "aac": "audio/aac",
              "ogg": "audio/ogg", "flac": "audio/flac", "aif": "audio/aiff", "aiff": "audio/aiff"}


def _ensure_dirs():
    PROJ_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)


def _proj_path(pid):
    return PROJ_DIR / (pid + ".json")


def _load_project(pid):
    p = _proj_path(pid)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return None


def _save_project(obj):
    _ensure_dirs()
    p = _proj_path(obj["id"])
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(obj), "utf-8")
    os.replace(tmp, p)


def _role_for(proj, token):
    if token and hmac.compare_digest(token, proj.get("editorToken", "")):
        return "editor"
    if token and hmac.compare_digest(token, proj.get("viewerToken", "")):
        return "viewer"
    # The project id is itself an unguessable slug (name + random tail), so knowing
    # the link is enough for director access: open the cues and leave marks.
    return "viewer"


SLUG_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"  # no lookalike characters


def _slugify(s):
    s = re.sub(r"[^A-Za-z0-9]+", "-", (s or "").strip().lower()).strip("-")
    return (s[:40].strip("-") or "project")


def _slug_tail(n=6):
    return "".join(secrets.choice(SLUG_ALPHABET) for _ in range(n))


def create_project(workspace=None, title=""):
    _ensure_dirs()
    base = _slugify(title)
    pid = base + "-" + _slug_tail()
    while _proj_path(pid).exists():
        pid = base + "-" + _slug_tail()
    now = int(time.time() * 1000)
    obj = {"id": pid, "editorToken": secrets.token_urlsafe(18),
           "viewerToken": secrets.token_urlsafe(18),
           "title": (title or "Untitled project")[:200],
           "workspace": workspace or {}, "feedback": [],
           "createdAt": now, "updatedAt": now}
    _save_project(obj)
    return obj


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, limit):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n > limit:
            return None
        return self.rfile.read(n) if n else b""

    def _query(self):
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/summarise":
            return self._summarise()
        if path.startswith("/api/collab/"):
            return self._collab_post(path)
        self._json(404, {"error": "not_found"})

    def _summarise(self):
        try:
            raw = self._read_body(MAX_JSON)
            payload = json.loads(raw or b"{}")
            text = (payload.get("text") or "").strip()
        except Exception:
            self._json(400, {"error": "bad_request"}); return
        if not text:
            self._json(400, {"error": "empty"}); return
        try:
            result = summarise(text)
            result["provider"] = {"ollama": "Ollama", "gemini": "Gemini",
                                  "groq": "Groq", "anthropic": "Claude"}.get(provider(), "AI")
            self._json(200, result)
        except Exception as e:
            sys.stderr.write("summarise error (%s): %r\n" % (provider(), e))
            self._json(502, {"error": "summarise_failed", "provider": provider(), "detail": str(e)})

    def _collab_post(self, path):
        q = self._query()
        if path == "/api/collab/create":
            raw = self._read_body(MAX_JSON)
            if raw is None:
                return self._json(413, {"error": "too_large"})
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                return self._json(400, {"error": "bad_json"})
            obj = create_project(body.get("workspace") or {}, body.get("title", ""))
            return self._json(200, {"id": obj["id"], "role": "editor",
                                    "editorToken": obj["editorToken"], "viewerToken": obj["viewerToken"],
                                    "updatedAt": obj["updatedAt"]})
        pid, token = q.get("p", ""), q.get("t", "")
        if not _ID_RE.match(pid):
            return self._json(400, {"error": "bad_id"})
        proj = _load_project(pid)
        if not proj:
            return self._json(404, {"error": "no_project"})
        role = _role_for(proj, token)
        if not role:
            return self._json(403, {"error": "bad_token"})
        if path == "/api/collab/save":
            # Both sides save the shared workspace: the composer edits cues and
            # versions, the director adds marks. Last write wins.
            raw = self._read_body(MAX_JSON)
            if raw is None:
                return self._json(413, {"error": "too_large"})
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                return self._json(400, {"error": "bad_json"})
            if "workspace" in body:
                proj["workspace"] = body["workspace"]
            if body.get("title"):
                proj["title"] = str(body["title"])[:200]
            proj["updatedAt"] = int(time.time() * 1000)
            _save_project(proj)
            return self._json(200, {"ok": True, "updatedAt": proj["updatedAt"]})
        if path == "/api/collab/feedback":
            raw = self._read_body(MAX_JSON)
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                return self._json(400, {"error": "bad_json"})
            item = {"id": secrets.token_urlsafe(8), "role": role,
                    "at": int(time.time() * 1000), "data": body.get("item") or {}}
            proj.setdefault("feedback", []).append(item)
            proj["updatedAt"] = int(time.time() * 1000)
            _save_project(proj)
            return self._json(200, {"ok": True, "feedback": proj["feedback"]})
        if path == "/api/collab/audio":
            if role != "editor":
                return self._json(403, {"error": "read_only"})
            vid, ext = q.get("v", ""), (q.get("ext", "") or "bin").lower()
            if not _ID_RE.match(vid) or ext not in AUDIO_MIME:
                return self._json(400, {"error": "bad_audio_params"})
            raw = self._read_body(MAX_AUDIO)
            if raw is None:
                return self._json(413, {"error": "audio_too_large"})
            d = AUDIO_DIR / pid
            d.mkdir(parents=True, exist_ok=True)
            (d / (vid + "." + ext)).write_bytes(raw)
            return self._json(200, {"ok": True, "bytes": len(raw)})
        return self._json(404, {"error": "not_found"})

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/collab/project":
            return self._collab_project(parsed)
        if path == "/api/collab/audio":
            return self._collab_audio(parsed)
        if path in ("/", ""):
            path = "/index.html"
        target = (ROOT / path.lstrip("/")).resolve()
        if ROOT not in target.parents and target != ROOT:
            self.send_error(403); return
        if not target.is_file() or DATA in target.parents:
            # Pretty project link, e.g. /stellar-haze-4f7k — serve the app itself.
            if "." not in path and re.fullmatch(r"/[A-Za-z0-9_-]{1,64}", path):
                target = ROOT / "index.html"
            else:
                self.send_error(404); return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(target.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _collab_project(self, parsed):
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        pid, token = q.get("p", ""), q.get("t", "")
        if not _ID_RE.match(pid):
            return self._json(400, {"error": "bad_id"})
        proj = _load_project(pid)
        if not proj:
            return self._json(404, {"error": "no_project"})
        role = _role_for(proj, token)
        if not role:
            return self._json(403, {"error": "bad_token"})
        return self._json(200, {"id": pid, "role": role, "title": proj.get("title", ""),
                                "workspace": proj.get("workspace", {}),
                                "feedback": proj.get("feedback", []),
                                "updatedAt": proj.get("updatedAt", 0)})

    def _collab_audio(self, parsed):
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        pid, vid, token = q.get("p", ""), q.get("v", ""), q.get("t", "")
        if not (_ID_RE.match(pid) and _ID_RE.match(vid)):
            return self._json(400, {"error": "bad_id"})
        proj = _load_project(pid)
        if not proj or not _role_for(proj, token):
            return self._json(403, {"error": "bad_token"})
        d = AUDIO_DIR / pid
        files = sorted(d.glob(vid + ".*")) if d.is_dir() else []
        if not files:
            return self._json(404, {"error": "no_audio"})
        f = files[0]
        ctype = AUDIO_MIME.get(f.suffix.lstrip(".").lower(), "application/octet-stream")
        size = f.stat().st_size
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                s, e = rng[6:].split("-", 1)
                start = int(s) if s else 0
                end = int(e) if e else size - 1
                start, end, status = max(0, start), min(end, size - 1), 206
            except Exception:
                start, end, status = 0, size - 1, 200
        length = end - start + 1
        with open(f, "rb") as fh:
            fh.seek(start)
            data = fh.read(length)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data)))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        self.wfile.write(data)


def _status_line():
    p = provider()
    if p == "ollama":
        model = os.environ.get("OLLAMA_MODEL", "llama3.2")
        reachable = False
        try:
            _http_json(OLLAMA_URL + "/api/tags", method="GET", timeout=1.5); reachable = True
        except Exception:
            pass
        return ("ollama (FREE, local) · model %s · %s"
                % (model, "running ✓" if reachable else "Ollama NOT reachable — open the Ollama app and run: ollama pull " + model))
    if p == "gemini":
        return "gemini (FREE cloud) · model %s · key %s" % (
            os.environ.get("GEMINI_MODEL", "gemini-2.0-flash"),
            "set ✓" if os.environ.get("GEMINI_API_KEY") else "MISSING — set GEMINI_API_KEY")
    if p == "groq":
        return "groq (FREE cloud) · model %s · key %s" % (
            os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant"),
            "set ✓" if os.environ.get("GROQ_API_KEY") else "MISSING — set GROQ_API_KEY")
    if p == "anthropic":
        return "anthropic (paid) · model %s · key %s" % (
            os.environ.get("ANTHROPIC_MODEL", "claude-opus-5"),
            "set ✓" if os.environ.get("ANTHROPIC_API_KEY") else "MISSING — set ANTHROPIC_API_KEY")
    return "unknown provider '%s'" % p


def main():
    _ensure_dirs()
    host = os.environ.get("HOST", "127.0.0.1")  # set HOST=0.0.0.0 to accept off-machine / tunnel traffic
    srv = ThreadingHTTPServer((host, PORT), Handler)
    print("Cueback  →  http://localhost:%d  (or http://127.0.0.1:%d)" % (PORT, PORT))
    print("  AI provider:  %s" % _status_line())
    print("  Collaboration: projects & audio stored in %s ; share links via /api/collab" % DATA)
    print("  Bound to %s:%d  (set HOST=0.0.0.0 to allow a tunnel/host to reach it)" % (host, PORT))
    print("  Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
