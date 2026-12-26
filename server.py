"""CueBack online: the small site a client's private link opens.

It holds what the composer's CueBack sends it (a light copy of the picture,
the music they chose to share, and the client's screen) and saves what the
client says, so the composer's computer can be off. It makes nothing and
decides nothing: the composer's CueBack does the work and collects the notes.

  CUEBACK_KEY   the composer's key. Without it nobody can add a film.
  CUEBACK_DATA  a folder that survives restarts (a disk, when it's hosted).
                Without one, see vault.py: a private GitHub repository keeps
                everything, and this folder is only a copy.

A client needs only their link. It holds a long random code, which is the only
way in: films are never listed, and search engines are told to stay away.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

import tell
from vault import Vault, VaultTrouble

DATA = Path(os.environ.get("CUEBACK_DATA") or Path(__file__).resolve().parent / "data")
KEY = os.environ.get("CUEBACK_KEY", "").strip()
SLOT = "<!--CUEBACK-FILM-->"

CODE = re.compile(r"[A-Za-z0-9_-]{32,64}")
NAME = re.compile(r"[a-f0-9]{24}(-\d{1,3})?\.(mp4|m4a|mp3|aac|jpg|json|html)")
TYPES = {"mp4": "video/mp4", "m4a": "audio/mp4", "mp3": "audio/mpeg", "aac": "audio/aac", "jpg": "image/jpeg", "json": "application/json"}
MAX_PIECE = 8 * 1024 * 1024
MAX_FILM = 4 * 1024 * 1024
KEEP_FREE = 50 * 1024 * 1024
KEEP_DAYS = 14

REPO, TOKEN = os.environ.get("CUEBACK_GITHUB_REPO", "").strip(), os.environ.get("CUEBACK_GITHUB_TOKEN", "").strip()
vault: Vault | None = Vault(REPO, TOKEN) if REPO and TOKEN else None


@asynccontextmanager
async def life(_app):
    yield
    if vault:
        await run_in_threadpool(teller.close)
        await run_in_threadpool(vault.close)


app = FastAPI(title="CueBack", docs_url=None, redoc_url=None, openapi_url=None, lifespan=life)
_lock = threading.RLock()
_fetching: dict[str, threading.Lock] = {}


@app.exception_handler(VaultTrouble)
async def no_vault(_request: Request, exc: VaultTrouble) -> JSONResponse:
    return JSONResponse({"detail": f"The site couldn’t reach where films are kept. {exc}"}, status_code=503)


@app.middleware("http")
async def manners(request: Request, call_next):
    res = await call_next(request)
    res.headers["X-Robots-Tag"] = "noindex, nofollow"
    res.headers["Referrer-Policy"] = "no-referrer"
    res.headers["X-Content-Type-Options"] = "nosniff"
    res.headers["X-Frame-Options"] = "DENY"
    res.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; "
        "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    res.headers.setdefault("Cache-Control", "no-store")
    return res


# ---- helpers ----
def composer(request: Request) -> None:
    said = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if len(KEY) < 24:
        raise HTTPException(503, "This site has no key yet. Set CUEBACK_KEY to at least 24 characters.")
    if not hmac.compare_digest(said.encode(), KEY.encode()):
        raise HTTPException(401, "That key doesn’t match the site’s.")


def folder(code: str) -> Path:
    if not CODE.fullmatch(code):
        raise HTTPException(404, "There’s nothing at this link.")
    return DATA / "films" / code


def read(code: str) -> dict:
    try:
        return json.loads((folder(code) / "film.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    # not here since the site last woke up
    with _lock:
        if vault and not (folder(code) / "film.json").is_file() and (kept := vault.read(code)):
            write(code, kept)
            return kept
    if vault and (folder(code) / "film.json").is_file():
        return read(code)
    raise HTTPException(404, "There’s nothing at this link.")


def bring(code: str, name: str) -> Path | None:
    """A file of the film, fetched if it isn't here."""
    target = folder(code) / "files" / name
    if target.is_file():
        return target
    with _lock:
        one = _fetching.setdefault(f"{code}/{name}", threading.Lock())
    with one:
        if target.is_file():
            return target
        if name.endswith(".jpg"):  # stills travel together, in one file
            together = bring(code, f"{name.split('-')[0]}.json")
            stills = json.loads(together.read_text()).get("stills") if together else None
            for i, still in enumerate(stills or []):
                (together.parent / f"{together.stem}-{i}.jpg").write_bytes(base64.b64decode(still))
            return target if target.is_file() else None
        return target if vault and vault.get(code, name, target) else None


def bring_all(code: str, names: list[str]) -> None:
    for name in names:
        try:
            bring(code, name)
        except (VaultTrouble, HTTPException, OSError):
            return


def here(code: str, name: str) -> bool:
    return vault.has(code, name) if vault else (folder(code) / "files" / name).is_file()


def write(code: str, kept: dict) -> None:
    where = folder(code)
    where.mkdir(parents=True, exist_ok=True)
    target = where / "film.json"
    day = where / "days" / f"{dt.date.today().isoformat()}.json"
    if target.is_file() and not day.exists():
        day.parent.mkdir(exist_ok=True)
        shutil.copy2(target, day)
        for old in sorted(day.parent.glob("*.json"))[:-KEEP_DAYS]:
            old.unlink(missing_ok=True)
    tmp = where / "film.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(kept, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(target)


async def body(request: Request, most: int) -> bytes:
    got = bytearray()
    async for piece in request.stream():
        got += piece
        if len(got) > most:
            raise HTTPException(413, "That’s too big to send in one go.")
    return bytes(got)


async def said(request: Request) -> dict:
    try:
        data = json.loads(await body(request, MAX_FILM))
    except ValueError:
        raise HTTPException(400, "That didn’t arrive in one piece.")
    if not isinstance(data, dict):
        raise HTTPException(400, "That isn’t a film.")
    return data


def number(x: object) -> int:
    return x if isinstance(x, int) and not isinstance(x, bool) else -1


def moved(kept: dict) -> JSONResponse:
    return JSONResponse({"detail": "The film changed since then.", "current": {**kept["film"], "rev": kept["rev"]}}, status_code=409)


def tell_composer(code: str) -> None:
    """One alert for everything new; vault.py says how it gets there."""
    if not vault:
        return
    try:
        kept = read(code)
    except HTTPException:
        return  # turned off meanwhile
    now = tell.heard(kept["film"])
    if what := tell.news(kept["film"], kept.get("heard") or now):
        vault.alert(code, what)
    with _lock:
        kept = read(code)
        kept["heard"] = now
        write(code, kept)
        vault.save_soon(code, kept)


teller = tell.Teller(tell_composer)


# ---- the composer's side ----
@app.get("/api/hello")
def hello(request: Request) -> dict:
    composer(request)
    DATA.mkdir(parents=True, exist_ok=True)
    if vault and (wrong := vault.check()):
        raise HTTPException(503, wrong)
    return {"cueback": "online", "free": shutil.disk_usage(DATA).free, "lasting": bool(vault) or os.path.ismount(DATA)}


@app.post("/api/films/{code}/have")
async def have(code: str, request: Request) -> dict:
    """How much of each file is here already, so a broken send carries on."""
    composer(request)
    files = folder(code) / "files"
    out = {}
    for name in (await said(request)).get("names") or []:
        if not NAME.fullmatch(str(name)):
            raise HTTPException(400, "That file name isn’t one of CueBack’s.")
        part = files / f"{name}.part"
        out[name] = {"done": await run_in_threadpool(here, code, name), "size": part.stat().st_size if part.is_file() else 0}
    return out


@app.put("/api/films/{code}/files/{name}")
async def put_file(code: str, name: str, request: Request, at: int, last: bool = False) -> dict:
    composer(request)
    if not NAME.fullmatch(name):
        raise HTTPException(400, "That file name isn’t one of CueBack’s.")
    piece = await body(request, MAX_PIECE)
    files = folder(code) / "files"
    files.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(files).free < len(piece) + KEEP_FREE:
        raise HTTPException(507, "The site is out of room. Turn off a link you don’t need, or give the site a bigger disk.")
    part = files / f"{name}.part"
    size = part.stat().st_size if part.is_file() else 0
    if at not in (0, size):
        raise HTTPException(409, "That piece is out of order.")
    with open(part, "wb" if at == 0 else "ab") as fh:
        fh.write(piece)
    if last:
        with open(part, "rb") as fh:
            sum_ = hashlib.file_digest(fh, "sha256").hexdigest()
        # stills are named after the picture they come from, so only whole files are checked
        if "-" not in name and not name.startswith(sum_[:24]) and not name.endswith(".json"):
            part.unlink()
            raise HTTPException(422, "A file was damaged on the way. Send it again.")
        if vault:
            await run_in_threadpool(vault.put, code, part, name)
        part.replace(files / name)
    return {"size": at + len(piece)}


@app.put("/api/films/{code}")
async def publish(code: str, request: Request) -> JSONResponse:
    composer(request)
    data = await said(request)
    film, page, names = data.get("film"), str(data.get("page")), data.get("files") or []
    if not isinstance(film, dict) or not isinstance(names, list):
        raise HTTPException(400, "That isn’t a film.")
    return await run_in_threadpool(_publish, code, film, page, sorted({str(n) for n in [*names, page]}), number(data.get("base_rev")))


def _publish(code: str, film: dict, page: str, names: list[str], base: int) -> JSONResponse:
    where = folder(code)
    with _lock:
        if any(not NAME.fullmatch(n) or not here(code, n) for n in names):
            raise HTTPException(400, "Some of the film’s files didn’t arrive. Send it again.")
        try:
            was = read(code)
        except HTTPException:
            was = None
        if was and base != was["rev"]:
            return moved(was)
        rev = (was["rev"] if was else 0) + 1
        kept = {"rev": rev, "film": film, "page": page, "files": names, "heard": tell.heard(film), "at": dt.datetime.now(dt.timezone.utc).isoformat()}
        if vault:
            vault.save(code, kept)
        write(code, kept)
        # a client may still have the last version open, so its files go one send later
        keep = {*names, *(was or {}).get("files", [])}
        for f in (where / "files").iterdir():
            if f.name not in keep and not f.name.endswith(".jpg"):
                f.unlink(missing_ok=True)
        if vault:
            vault.tidy(code, keep)
    return JSONResponse({"rev": rev})


@app.post("/api/revs")
async def revs(request: Request) -> dict:
    """Which of these films have changed; codes the site doesn't know are left out."""
    composer(request)
    out = {}
    for code in (await said(request)).get("codes") or []:
        try:
            out[code] = (await run_in_threadpool(read, str(code)))["rev"]
        except HTTPException:
            continue
    return out


@app.delete("/api/films/{code}")
def take_down(code: str, request: Request) -> dict:
    composer(request)
    where = folder(code)
    with _lock:
        if vault:
            vault.remove(code)
        if where.is_dir():
            shutil.rmtree(where)
    return {"ok": True}


# ---- the client's side: the code in the link is the way in ----
@app.get("/api/f/{code}")
def film(code: str) -> dict:
    kept = read(code)
    return {**kept["film"], "rev": kept["rev"]}


@app.get("/api/f/{code}/rev")
def film_rev(code: str) -> dict:
    return {"rev": read(code)["rev"]}


@app.put("/api/f/{code}")
async def client_saves(code: str, request: Request) -> JSONResponse:
    """The composer's CueBack takes only what a client may change from this."""
    origin = request.headers.get("origin")
    if origin and origin.split("://", 1)[-1] != request.headers.get("host"):
        raise HTTPException(403, "Notes are only taken from the link itself.")
    data = await said(request)
    new = data.get("project")
    if not isinstance(new, dict) or not isinstance(new.get("marks"), list) or not isinstance(new.get("cues"), list):
        raise HTTPException(400, "That isn’t a film.")
    return await run_in_threadpool(_client_saves, code, new, number(data.get("base_rev")))


def _client_saves(code: str, new: dict, base: int) -> JSONResponse:
    if vault and vault.behind():
        # their browser holds on to the notes until this works again
        raise HTTPException(503, "The site can’t keep notes just now. Yours are safe on this page, and save themselves when it can.")
    with _lock:
        kept = read(code)
        if base != kept["rev"]:
            return moved(kept)
        new.pop("rev", None)
        before = kept["film"]
        kept.setdefault("heard", tell.heard(before))
        kept.update(film=new, rev=kept["rev"] + 1)
        write(code, kept)
        if vault:
            vault.save_soon(code, kept)
            if (now := tell.heard(new)) != tell.heard(before):
                teller.soon(code, now["sent"] != kept["heard"].get("sent"))
    return JSONResponse({"rev": kept["rev"]})


@app.get("/api/f/{code}/files/{name}")
def get_file(code: str, name: str) -> FileResponse:
    if not NAME.fullmatch(name) or name.endswith(".html") or not (target := bring(code, name)):
        raise HTTPException(404, "There’s no such file.")
    return FileResponse(target, media_type=TYPES[name.rsplit(".", 1)[-1]], headers={"Cache-Control": "private, max-age=31536000, immutable"})


# ---- pages ----
def note(title: str, text: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'><title>CueBack</title>"
        "<style>body{margin:0;min-height:100vh;display:grid;place-content:center;padding:24px;box-sizing:border-box;font:17px/1.5 system-ui,sans-serif;"
        "background:#17181b;color:#e9e7e2}h1{font-size:26px;margin:0 0 8px}p{margin:0;max-width:32em;color:#b4b1aa}</style>"
        f"<main><h1>{title}</h1><p>{text}</p></main></html>", status)


@app.get("/")
def front() -> HTMLResponse:
    return note("CueBack", "Films here open from a private link. If you’re expecting one, ask your composer for it.")


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.get("/robots.txt")
def robots() -> PlainTextResponse:
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


@app.get("/{title}/{code}")
def page(title: str, code: str) -> HTMLResponse:
    try:
        kept = read(code)
        html = (bring(code, kept["page"]) or Path("missing")).read_text(encoding="utf-8")
    except VaultTrouble:
        return note("The film isn’t opening just now", "Try again in a few minutes.", 503)
    except (HTTPException, FileNotFoundError):
        return note("This link isn’t open any more", "It may have been turned off, or part of it may be missing. Ask your composer for a new one.", 404)
    if vault:  # have the film on its way before the player asks for it
        threading.Thread(target=bring_all, args=(code, [n for n in kept["files"] if not n.endswith(".html")]), daemon=True).start()
    boot = json.dumps({"online": code})
    return HTMLResponse(html.replace(SLOT, f'<script id="cueback-film" type="application/json">{boot}</script>'))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8787")), access_log=False)
