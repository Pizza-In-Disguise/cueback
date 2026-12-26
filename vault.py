"""Where films and notes are kept when the site has no disk of its own.

A free host forgets everything when it goes to sleep. So each film also lives
in a private GitHub repository: its files as attachments of a release (they
can be big, and really go when they're deleted), and what's been said as one
small JSON file. The site's own folder is then only a copy, filled as needed.

  CUEBACK_GITHUB_REPO   owner/name of a PRIVATE repository
  CUEBACK_GITHUB_TOKEN  a token that can write to that one repository
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = os.environ.get("CUEBACK_GITHUB_API", "https://api.github.com")
GAP = 8.0  # seconds between saves of one film: GitHub allows about 500 an hour


class VaultTrouble(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Vault:
    def __init__(self, repo: str, token: str, api: str = API):
        self.repo, self.token, self.api = repo, token, api.rstrip("/")
        self.shas: dict[str, str | None] = {}
        self.rels: dict[str, dict] = {}
        self.dirty: dict[str, tuple[float, dict]] = {}
        self.last: dict[str, float] = {}
        self.lock, self.pushing = threading.RLock(), threading.RLock()
        self.wake, self.ending = threading.Event(), False
        self.thread = threading.Thread(target=self._keep_saving, daemon=True)
        self.thread.start()

    # ---- GitHub ----
    def _open(self, method: str, url: str, data=None, accept="application/vnd.github+json", **head):
        req = urllib.request.Request(url if "://" in url else f"{self.api}/repos/{self.repo}{url}", data, {
            "Accept": accept, "User-Agent": "cueback-online", "X-GitHub-Api-Version": "2022-11-28", **head}, method=method)
        # downloads are sent on to another address, which must not be given the token
        req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            return urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as e:
            e.read()
            raise VaultTrouble(e.code, f"GitHub said no ({e.code}).") from e
        except OSError as e:
            raise VaultTrouble(0, "GitHub can’t be reached just now.") from e

    def _ask(self, method: str, url: str, data: dict | None = None) -> dict | list:
        raw = json.dumps(data).encode() if data is not None else None
        with self._open(method, url, raw, **({"Content-Type": "application/json"} if raw else {})) as r:
            got = r.read()
        return json.loads(got) if got else {}

    def check(self) -> str | None:
        """What's wrong with the set-up, if anything."""
        try:
            repo = self._ask("GET", "")
        except VaultTrouble as e:
            return {401: "GitHub doesn’t accept the site’s token.", 404: "The site’s token can’t see that GitHub repository."}.get(e.status, str(e))
        if not repo.get("private"):
            return "The GitHub repository that keeps your films must be private."
        if repo.get("permissions") and not repo["permissions"].get("push"):
            return "The site’s token can only read that GitHub repository. It needs to write to it."
        return None

    # ---- files ----
    def _release(self, code: str, make: bool = False) -> dict | None:
        with self.lock:
            if code in self.rels:
                return self.rels[code]
            try:
                r = self._ask("GET", f"/releases/tags/film-{code}")
            except VaultTrouble as e:
                if e.status != 404:
                    raise
                if not make:
                    return None
                r = self._ask("POST", "/releases", {"tag_name": f"film-{code}", "name": "A film", "body": "Kept here by CueBack. Turn its link off in CueBack to remove it."})
            files, page = {}, 1
            while True:
                got = self._ask("GET", f"/releases/{r['id']}/assets?per_page=100&page={page}")
                files.update({a["name"]: a for a in got})
                if len(got) < 100:
                    break
                page += 1
            self.rels[code] = {"id": r["id"], "up": r["upload_url"].split("{")[0], "files": files}
            return self.rels[code]

    def has(self, code: str, name: str) -> bool:
        rel = self._release(code)
        return bool(rel and rel["files"].get(name, {}).get("state") == "uploaded")

    def put(self, code: str, path: Path, name: str) -> None:
        rel = self._release(code, make=True)
        if self.has(code, name):
            return
        if name in rel["files"]:  # half of one, from a send that broke
            self._drop(rel, name)
        url = f"{rel['up']}?{urllib.parse.urlencode({'name': name})}"
        for turn in (1, 2):
            try:
                with open(path, "rb") as fh:
                    with self._open("POST", url, fh, **{"Content-Type": "application/octet-stream", "Content-Length": str(path.stat().st_size)}) as r:
                        rel["files"][name] = json.loads(r.read())
                return
            except VaultTrouble as e:
                if turn == 2 or e.status not in (0, 422, 502):
                    raise
                with self.lock:
                    self.rels.pop(code, None)
                    rel = self._release(code, make=True)
                if self.has(code, name):
                    return
                if name in rel["files"]:
                    self._drop(rel, name)

    def get(self, code: str, name: str, to: Path) -> bool:
        if not self.has(code, name):
            return False
        asset = self._release(code)["files"][name]
        to.parent.mkdir(parents=True, exist_ok=True)
        tmp = to.with_name(f"{to.name}.{threading.get_ident()}.tmp")
        try:
            with self._open("GET", f"/releases/assets/{asset['id']}", accept="application/octet-stream") as r, open(tmp, "wb") as fh:
                shutil.copyfileobj(r, fh, 256 * 1024)
            if tmp.stat().st_size != asset["size"]:
                raise VaultTrouble(0, "A file didn’t arrive whole from GitHub.")
            tmp.replace(to)
        except OSError as e:
            raise VaultTrouble(0, "GitHub can’t be reached just now.") from e
        finally:
            tmp.unlink(missing_ok=True)
        return True

    def _drop(self, rel: dict, name: str) -> None:
        try:
            self._ask("DELETE", f"/releases/assets/{rel['files'][name]['id']}")
        except VaultTrouble as e:
            if e.status != 404:
                raise
        rel["files"].pop(name, None)

    def tidy(self, code: str, keep: set[str]) -> None:
        rel = self._release(code)
        for name in [n for n in (rel or {"files": {}})["files"] if n not in keep]:
            self._drop(rel, name)

    # ---- what's been said ----
    def _path(self, code: str) -> str:
        return f"/contents/films/{code}.json"

    def read(self, code: str) -> dict | None:
        try:
            got = self._ask("GET", self._path(code))
        except VaultTrouble as e:
            if e.status == 404:
                return None
            raise
        self.shas[code] = got["sha"]
        if got.get("encoding") == "base64":
            return json.loads(base64.b64decode(got["content"]))
        with self._open("GET", self._path(code), accept="application/vnd.github.raw+json") as r:
            return json.loads(r.read())

    def save(self, code: str, kept: dict) -> None:
        """Now, and only back when GitHub has it."""
        with self.pushing:
            for turn in (1, 2):
                if code not in self.shas:
                    self.read(code)
                sha = self.shas.get(code)
                body = {"message": "Film saved", "content": base64.b64encode(json.dumps(kept, ensure_ascii=False).encode()).decode(), **({"sha": sha} if sha else {})}
                try:
                    self.shas[code] = self._ask("PUT", self._path(code), body)["content"]["sha"]
                    self.last[code] = time.monotonic()
                    return
                except VaultTrouble as e:
                    self.shas.pop(code, None)
                    if turn == 2 or e.status not in (409, 422):
                        raise

    def save_soon(self, code: str, kept: dict) -> None:
        with self.lock:
            since = self.dirty.get(code, (time.monotonic(),))[0]
            self.dirty[code] = (since, kept)
        self.wake.set()

    def behind(self) -> bool:
        """Notes have been waiting so long that saying "saved" would be untrue."""
        with self.lock:
            return any(time.monotonic() - since > 60 for since, _ in self.dirty.values())

    def _push(self, code: str) -> None:
        with self.pushing:
            with self.lock:
                waiting = self.dirty.get(code)
            if not waiting:
                return
            self.save(code, waiting[1])
            with self.lock:
                if code in self.dirty:
                    if self.dirty[code][1] is waiting[1]:
                        del self.dirty[code]
                    else:
                        self.dirty[code] = (time.monotonic(), self.dirty[code][1])

    def _keep_saving(self) -> None:
        while not self.ending:
            self.wake.wait(timeout=None if not self.dirty else 1)
            self.wake.clear()
            for code in list(self.dirty):
                if self.ending or time.monotonic() - self.last.get(code, -GAP) < GAP:
                    continue
                try:
                    self._push(code)
                except Exception as e:  # tried again; behind() tells the client if it goes on
                    print(f"a save is waiting: {e}", flush=True)
                    self.last[code] = time.monotonic()

    def close(self) -> None:
        """The host is about to sleep: nothing may be left behind."""
        self.ending = True
        self.wake.set()
        for code in list(self.dirty):
            for _ in range(3):
                try:
                    self._push(code)
                    break
                except Exception as e:
                    print(f"couldn’t save before closing: {e}", flush=True)
                    time.sleep(1)

    def alert(self, code: str, what: dict) -> None:
        """Left where the repository's own workflow finds it and emails its owner."""
        with self.pushing:
            path = f"/contents/alerts/{code}.json"
            try:
                sha = self._ask("GET", path)["sha"]
            except VaultTrouble as e:
                if e.status != 404:
                    raise
                sha = None
            self._ask("PUT", path, {"message": "Something new", "content": base64.b64encode(json.dumps(what, ensure_ascii=False).encode()).decode(), **({"sha": sha} if sha else {})})

    def remove(self, code: str) -> None:
        with self.pushing:
            with self.lock:
                self.dirty.pop(code, None)
            rel = self._release(code)
            if rel:
                self._ask("DELETE", f"/releases/{rel['id']}")
                try:
                    self._ask("DELETE", f"/git/refs/tags/film-{code}")
                except VaultTrouble as e:
                    if e.status not in (404, 422):
                        raise
                self.rels.pop(code, None)
            if self.read(code) is not None:
                self._ask("DELETE", self._path(code), {"message": "Link turned off", "sha": self.shas[code]})
            try:
                old = self._ask("GET", f"/contents/alerts/{code}.json")["sha"]
                self._ask("DELETE", f"/contents/alerts/{code}.json", {"message": "Link turned off", "sha": old})
            except VaultTrouble as e:
                if e.status != 404:
                    raise
            self.shas.pop(code, None)
