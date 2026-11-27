"""Aurral-backed, single-card-at-a-time USB sync service."""
import contextlib
import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen, Request
from urllib.error import HTTPError

from sync import AUDIO, digest

STORE = Path(os.getenv("STATE_PATH", "/state"))
CARDS = Path(os.getenv("CARDS_DIR", "/cards"))
SERVER = os.getenv("SUBSONIC_URL", "").strip().rstrip("/")
setup_lock = threading.Lock()
sessions = {}
work = threading.Lock()


activity = threading.local()


def phase(name, title="", index=None, count=None):
    job = getattr(activity, "job", None)
    if job is not None:
        job.update(phase=name, title=title, index=index, count=count, file_bytes=0)


def measure(size):
    job = getattr(activity, "job", None)
    if job is not None:
        job["bytes"] += size
        job["file_bytes"] += size
        if job.get("phase") == "Copying to SD":
            job["written"] += size


def card_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
            measure(len(block))
    return h.hexdigest()


def signature(song):
    return [song.get(k) for k in ("size", "suffix", "created", "changed", "duration", "bitRate")]


def source_hash(api, song, cache):
    stamp = signature(song)
    entry = cache.get(song["id"])
    if entry and entry[0] == stamp:
        return entry[1]
    checksum = api.download(song)
    cache[song["id"]] = [stamp, checksum]
    return checksum


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


@contextlib.contextmanager
def database():
    with contextlib.closing(sqlite3.connect(STORE / "web.sqlite", timeout=30)) as db, db:
        yield db


def get(card, user, key, default=None):
    with database() as db:
        row = db.execute("SELECT data FROM records WHERE card=? AND user=? AND key=?",
                         (card, user, key)).fetchone()
    return json.loads(row[0]) if row else default


def save(card, user, key, value):
    with database() as db:
        db.execute("INSERT OR REPLACE INTO records VALUES(?,?,?,?)",
                   (card, user, key, json.dumps(value)))


def devices():
    result = {}
    for p in CARDS.iterdir():
        if p.is_symlink() or not p.is_mount() or not re.fullmatch(r"[a-zA-Z0-9_-]+", p.name):
            continue
        result[p.name] = p
    return result


class Aurral:
    def __init__(self, user, password, server=None):
        self.server = server or SERVER
        self.user = user
        salt = secrets.token_hex(16)
        self.auth = dict(u=user, s=salt, t=hashlib.md5((password + salt).encode()).hexdigest(),
                         c="disc-sync", v="1.16.1", f="json")

    def open(self, method, **params):
        req = Request(f"{self.server}/rest/{method}.view",
                      data=urlencode({**self.auth, **params}).encode())
        try:
            return urlopen(req, timeout=90)
        except HTTPError as exc:
            raise ValueError(f"Aurral returned HTTP {exc.code} for {method}") from None

    def call(self, method, **params):
        with self.open(method, **params) as r:
            data = json.load(r)["subsonic-response"]
        if data["status"] != "ok":
            raise ValueError(data.get("error", {}).get("message", "Aurral request failed"))
        return data

    def catalog(self):
        albums = []
        while True:
            page = self.call("getAlbumList2", type="alphabeticalByName", size=100,
                             offset=len(albums))["albumList2"].get("album", [])
            if not page:
                break
            albums.extend(page)
        playlists = self.call("getPlaylists")["playlists"].get("playlist", [])
        return [dict(key=f"{kind}/{x['id']}", name=x["name"], artist=x.get("artist", ""),
                     cover=x.get("coverArt"), count=x.get("songCount"), kind=kind) for kind, items in [("album", albums), ("playlist", playlists)]
                for x in items]

    def groups(self, keys):
        groups = []
        for key in keys:
            kind, ident = key.split("/", 1)
            method, entries = {"album": ("getAlbum", "song"),
                               "playlist": ("getPlaylist", "entry")}[kind]
            obj = self.call(method, id=ident)[kind]
            groups.append(dict(key=key, name=obj["name"], songs=obj.get(entries, [])))
        return groups

    def download(self, song, out=None):
        h = hashlib.sha256()
        total = 0
        with self.open("download", id=song["id"]) as r:
            if r.headers.get_content_type() in {"application/json", "text/xml", "application/xml", "text/html"}:
                raise ValueError(f"Aurral could not download {song['title']}")
            for block in iter(lambda: r.read(1024 * 1024), b""):
                h.update(block)
                total += len(block)
                if out:
                    out.write(block)
                measure(len(block))
            if not total or any(int(size) != total for size in
                                [song.get("size"), r.headers.get("Content-Length")] if size):
                raise ValueError(f"Incomplete download: {song['title']}")
        return h.hexdigest()


def clean(value):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value))[:45].strip(" .") or "Untitled"
    return "_" + name if re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", name, re.I) else name


def short(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def inventory(root, old, refresh):
    files = {}
    def fail(error):
        raise error

    for base, dirs, names in os.walk(root, onerror=fail):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in names:
            p = Path(base, name)
            if p.is_symlink() or not p.is_file() or p.suffix.lower() not in AUDIO:
                continue
            key = str(p.relative_to(root))
            stat = p.stat()
            stamp = [stat.st_size, stat.st_mtime_ns]
            prev = old.get(key)
            phase("Reading SD inventory", key, len(files)+1)
            checksum = prev[2] if not refresh and prev and prev[:2] == stamp else card_hash(p)
            files[key] = [*stamp, checksum]
    return files


def build_diff(api, groups, files, cache):
    by_hash = {record[2]: path for path, record in files.items()
               if not any(c in path for c in "\r\n") and not path.startswith("#")}
    sizes = {record[0] for record in files.values()}
    songs = {}
    lists = []
    for group in groups:
        ids = []
        for song in group["songs"]:
            ident = song["id"]
            ids.append(ident)
            if ident in songs:
                continue
            phase("Comparing with Aurral", song["title"], len(songs)+1)
            checksum = None
            if files and (not song.get("size") or song["size"] in sizes):
                checksum = source_hash(api, song, cache)
            songs[ident] = dict(song=song, path=by_hash.get(checksum))
        lists.append(dict(key=group["key"], name=group["name"], ids=ids))
    return dict(date=now(), songs=songs, groups=lists)


def path_on(root, rel):
    p = root / rel
    if p.resolve() != root.resolve() / rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise ValueError("Unsafe card path")
    return p


@contextlib.contextmanager
def staged(parent):
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=parent, prefix=".disc-", delete=False) as out:
        try:
            yield out
        finally:
            Path(out.name).unlink(missing_ok=True)


def manifest_path(root, user):
    return path_on(root, ".disc-sync/" + short(SERVER + "\n" + user) + ".sqlite")


def manifest_record(key):
    return key in {"files", "source_hashes", "last", "scan", "matches", "members"} or key.startswith("owned/")


def write_manifest(root, card, user):
    path = manifest_path(root, user)
    with database() as db:
        rows = [(k, v) for k, v in db.execute(
            "SELECT key,data FROM records WHERE card=? AND user=?", (card, user)) if manifest_record(k)]
    # Build locally. Only the closed, complete SQLite file is published on FAT.
    with tempfile.TemporaryDirectory(dir=STORE) as scratch:
        snapshot = Path(scratch) / "manifest.sqlite"
        with contextlib.closing(sqlite3.connect(snapshot)) as db, db:
            db.execute("CREATE TABLE manifest(key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.executemany("INSERT INTO manifest VALUES(?,?)", rows)
            revision = secrets.token_hex(16)
            db.execute("INSERT INTO manifest VALUES('identity',?)",
                       (json.dumps([1, card, user, SERVER, revision]),))
        with staged(path.parent) as out, snapshot.open("rb") as stream:
            shutil.copyfileobj(stream, out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    save(card, user, "revision", revision)


def restore_manifest(root, card, user):
    path = manifest_path(root, user)
    if not path.is_file():
        return
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        identity = json.loads(db.execute("SELECT data FROM manifest WHERE key='identity'").fetchone()[0])
        if (identity[0] != 1 or identity[2:4] != [user, SERVER] or
                (identity[1] != card and not re.fullmatch(r"browser-[0-9a-f-]{36}", identity[1]))):
            raise ValueError("Unrecognized card manifest")
        if get(card, user, "revision") == identity[4]:
            return
        rows = [(card, user, k, v) for k, v in db.execute("SELECT key,data FROM manifest") if manifest_record(k)]
    with database() as db:
        db.execute("DELETE FROM records WHERE card=? AND user=?", (card, user))
        db.executemany("INSERT INTO records VALUES(?,?,?,?)", rows)
        db.execute("INSERT INTO records VALUES(?,?,?,?)", (card, user, "revision", json.dumps(identity[4])))


def record_members(members, plan):
    for group in plan["groups"]:
        members[group["key"]] = {i: plan["songs"][i]["path"] for i in group["ids"]}
    for ident, row in plan["songs"].items():
        album = row["song"].get("albumId")
        if album:
            members.setdefault("album/" + album, {})[ident] = row["path"]


def seed_members(root, card, user):
    members = {}
    for group in get(card, user, "last", {}).get("groups", []):
        key = group["key"]
        name = f"DiscSync - {clean(group['name'])} - {short(user + key)}.m3u"
        playlist = path_on(root, name)
        if playlist.is_file() and digest(playlist) == get(card, user, "owned/" + name):
            paths = [p for p in playlist.read_text().splitlines() if p and not p.startswith("#")]
            members[key] = {p: p for p in paths}
    save(card, user, "members", members)


def on_card(root, card, user):
    files = get(card, user, "files", {})
    present = set()
    for p, stamp in files.items():
        try:
            stat = path_on(root, p).stat()
        except FileNotFoundError:
            continue
        if [stat.st_size, stat.st_mtime_ns] == stamp[:2]:
            present.add(p)
    return {key: len(set(tracks.values()) & present)
            for key, tracks in get(card, user, "members", {}).items()}


def apply(api, root, card, user, plan, files, cache):
    added = 0
    for i, row in enumerate(plan["songs"].values(), 1):
        song = row["song"]
        phase("Checking existing track" if row["path"] else "Copying to SD",
              song["title"], i, len(plan["songs"]))
        if row["path"]:
            p = path_on(root, row["path"])
            stat = p.stat()
            stamp = files[row["path"]]
            if [stat.st_size, stat.st_mtime_ns] != stamp[:2] and card_hash(p) != stamp[2]:
                raise ValueError("Card changed since the diff. Run a new diff.")
            continue
        # Stage on the pinned card, and include content identity in each track name.
        artist = clean(song.get("albumArtist") or (song.get("albumArtists") or [{}])[0].get("name") or song.get("artist") or "Unknown Artist")
        album = clean(song.get("album") or "Unknown Album")
        directory = f"Music/{artist}/{album}"
        folder = path_on(root, directory)
        with staged(folder) as out:
            checksum = api.download(song, out)
            ext = "." + str(song["suffix"]).lower()
            if ext not in AUDIO:
                raise ValueError(f"Unsupported audio format: {ext}")
            rel = f"{directory}/{clean(song['title'])} - {checksum[:20]}{ext}"
            p = path_on(root, rel)
            out.flush()
            os.fsync(out.fileno())
            if p.exists():
                if digest(p) != checksum:
                    raise ValueError(f"Card file conflict: {rel}")
            else:
                os.replace(out.name, p)
                added += 1
            row["path"] = rel
            stat = p.stat()
            files[rel] = [stat.st_size, stat.st_mtime_ns, checksum]
            cache[song["id"]] = [signature(song), checksum]
    for group in plan["groups"]:
        phase("Writing playlist", group["name"])
        name = f"DiscSync - {clean(group['name'])} - {short(user + group['key'])}.m3u"
        p = path_on(root, name)
        data = ("#EXTM3U\n" + "".join(plan["songs"][i]["path"] + "\n" for i in group["ids"])).encode()
        checksum = hashlib.sha256(data).hexdigest()
        if p.exists() and digest(p) not in {checksum, get(card, user, "owned/" + name)}:
            raise ValueError(f"Card playlist was edited independently: {name}")
        if not p.exists() or digest(p) != checksum:
            with staged(root) as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
                os.replace(out.name, p)
        save(card, user, "owned/" + name, checksum)
    return added


def summary(plan):
    return dict(date=plan["date"], groups=[dict(key=g["key"], name=g["name"]) for g in plan["groups"]],
                copy_bytes=sum((s["song"].get("size") or 0) for s in plan["songs"].values() if not s["path"]),
                matched=sum(bool(s["path"]) for s in plan["songs"].values()), total=len(plan["songs"]))


def eject_card(card):
    mount = devices().get(card)
    if mount is None:
        raise ValueError("Card is no longer mounted")
    device = mount.stat().st_dev
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(str(CARDS / ".eject.sock"))
        client.sendall(f"{card} {os.major(device)}:{os.minor(device)}\n".encode())
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as stream:
            result = json.loads(stream.readline(4096))
    if "error" in result:
        raise ValueError(result["error"])
    if card in devices():
        raise ValueError("The card is still visible as mounted. Keep it connected.")
    return result["message"]


def run(session, action, card, keys):
    api = session["api"]
    user = api.user
    job = dict(message="Working", phase="Preparing", title="", card=card, action=action,
               start=time.monotonic(), bytes=0, written=0, file_bytes=0)
    session["job"] = activity.job = job
    try:
        mount = devices().get(card)
        if mount is None:
            raise ValueError("Card disconnected")
        fd = os.open(mount, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Keep I/O attached to this filesystem even on removal/remount.
            root = Path(f"/proc/self/fd/{fd}")
            if os.fstat(fd).st_dev == CARDS.stat().st_dev or devices().get(card) != mount or mount.stat().st_dev != os.fstat(fd).st_dev:
                raise ValueError("Card mount changed")
            restore_manifest(root, card, user)
            old = get(card, user, "files", {})
            cache = {} if action == "scan" else get(card, user, "source_hashes", {})
            if action == "sync":
                plan = get(card, user, "plan")
                if not plan or keys != [g["key"] for g in plan["groups"]]:
                    raise ValueError("Review a diff for this selection first")
                report = summary(plan)
                job["target"] = report["copy_bytes"]
                added = apply(api, root, card, user, plan, old, cache)
                save(card, user, "files", old)
                save(card, user, "source_hashes", cache)
                os.fsync(fd)
                report.update(added=added, date=now(), written=job["written"], seconds=time.monotonic()-job["start"])
                members = get(card, user, "members", {})
                record_members(members, plan)
                save(card, user, "members", members)
                save(card, user, "last", report)
                save(card, user, "plan", None)
            else:
                files = inventory(root, old, action == "scan")
                if action == "scan":
                    sizes = {r[0] for r in files.values()}
                    offset = 0
                    matched = {}
                    by_hash = {r[2]: path for path, r in files.items()}
                    members = get(card, user, "members", {})
                    while files:
                        page = api.call("search3", query="", songOffset=offset, songCount=100,
                                        artistCount=0, albumCount=0)["searchResult3"].get("song", [])
                        if not page:
                            break
                        for position, song in enumerate(page, 1):
                            if song.get("size") in sizes or not song.get("size"):
                                phase("Matching Aurral audio", song["title"], offset + position)
                                checksum = source_hash(api, song, cache)
                                if checksum in by_hash:
                                    matched[checksum] = song["id"]
                                    if song.get("albumId"):
                                        members.setdefault("album/" + song["albumId"], {})[song["id"]] = by_hash[checksum]
                        offset += len(page)
                    save(card, user, "members", members)
                    save(card, user, "scan", dict(date=now(), count=len(files),
                         matched=sum(r[2] in matched for r in files.values())))
                    save(card, user, "matches", {path: matched[r[2]] for path, r in files.items() if r[2] in matched})
                    plan = None
                else:
                    phase("Loading selected collections")
                    plan = build_diff(api, api.groups(keys), files, cache)
                # Snapshot and plan must always describe the same scan.
                with database() as db:
                    db.executemany("INSERT OR REPLACE INTO records VALUES(?,?,?,?)",
                                   [(card, user, k, json.dumps(v)) for k, v in
                                    [("files", files), ("plan", plan), ("source_hashes", cache)]])
            if action in {"sync", "scan"}:
                write_manifest(root, card, user)
        finally:
            os.close(fd)
        job.update(message={"sync":"Sync complete", "scan":"Scan complete", "diff":"Diff ready"}[action], finished=True, seconds=time.monotonic()-job["start"])
    except Exception as exc:
        session["job"] = {"error": str(exc)}
    finally:
        work.release()


class Handler(BaseHTTPRequestHandler):
    def respond(self, value, code=200, cookie=None):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def session(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        key = cookie["session"].value if "session" in cookie else ""
        s = sessions.get(key)
        if key and not s:
            with database() as db:
                row = db.execute("SELECT user,auth,expires FROM remembered WHERE id=? AND server=? AND expires>?",
                                 (hashlib.sha256(key.encode()).hexdigest(), SERVER, time.time())).fetchone()
            if row:
                api = Aurral(row[0], "")
                api.auth = json.loads(row[1])
                s = sessions[key] = dict(api=api, job={}, expires=row[2])
        if not s or time.time() >= s["expires"]:
            sessions.pop(key, None)
            raise PermissionError("Sign in to Aurral")
        return s

    def do_GET(self):
        assets = {"/local-disc.js": "text/javascript", "/vendor/sql.js/sql-wasm.js": "text/javascript",
                  "/vendor/sql.js/sql-wasm.wasm": "application/wasm"}
        if self.path in assets:
            data = Path(__file__).with_name("index.html").parent.joinpath(self.path[1:]).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", assets[self.path])
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/api/connection":
            return self.respond({"url": SERVER})
        if urlsplit(self.path).path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(Path(__file__).with_name("index.html").read_bytes())
            return
        try:
            s = self.session()
            api = s["api"]
            if self.path == "/api/library":
                return self.respond(api.catalog())
            route = urlsplit(self.path)
            if route.path == "/api/local-audio":
                ident = parse_qs(route.query)["id"][0]
                with api.open("download", id=ident) as audio:
                    mime = audio.headers.get_content_type()
                    if not (mime.startswith("audio/") or mime in {"application/octet-stream", "application/ogg", "video/mp4", "video/x-ms-asf"}):
                        raise ValueError("Aurral did not return an audio file")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Cache-Control", "no-store")
                    if audio.headers.get("Content-Length"):
                        self.send_header("Content-Length", audio.headers["Content-Length"])
                    self.end_headers()
                    try:
                        shutil.copyfileobj(audio, self.wfile, 1024 * 1024)
                    except OSError:
                        self.close_connection = True
                return
            if route.path == "/api/album":
                ident = parse_qs(route.query)["id"][0]
                album = api.call("getAlbum", id=ident)["album"]
                return self.respond([dict(title=song["title"], duration=song.get("duration", 0))
                                     for song in album.get("song", [])])
            if route.path == "/api/cover":
                ident = parse_qs(route.query)["id"][0]
                with api.open("getCoverArt", id=ident, size=160) as image:
                    mime = image.headers.get_content_type()
                    if mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                        return self.respond({}, 404)
                    data = image.read(2_000_001)
                    if len(data) > 2_000_000:
                        return self.respond({}, 413)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "private, max-age=3600")
                self.end_headers()
                self.wfile.write(data)
                return
            if urlsplit(self.path).path == "/api/files":
                params = parse_qs(urlsplit(self.path).query)
                mount = devices().get(params.get("card", [""])[0])
                if mount is None:
                    raise ValueError("Card disconnected")
                rel = params.get("dir", [""])[0]
                fd = os.open(mount, os.O_DIRECTORY)
                try:
                    if os.fstat(fd).st_dev == CARDS.stat().st_dev:
                        raise ValueError("Card disconnected")
                    folder = path_on(Path(f"/proc/self/fd/{fd}"), rel)
                    items = []
                    for item in folder.iterdir():
                        if item.is_symlink() or item.name.startswith(".disc-"):
                            continue
                        folder_item = item.is_dir()
                        items.append(dict(name=item.name, folder=folder_item,
                                          size=None if folder_item else item.stat().st_size))
                    return self.respond(sorted(items, key=lambda x: (not x["folder"], x["name"].casefold())))
                finally:
                    os.close(fd)
            if self.path.startswith("/api/diff/"):
                card = self.path.removeprefix("/api/diff/")
                if card not in devices():
                    return self.respond({"error": "Card disconnected"}, 409)
                plan = get(card, api.user, "plan")
                return self.respond([dict(title=r["song"]["title"], artist=r["song"].get("artist"), path=r["path"])
                                     for r in plan["songs"].values()] if plan else [])
            if self.path != "/api/status":
                return self.respond({}, 404)
            cards = []
            for card, mount in devices().items():
                with contextlib.ExitStack() as stack:
                    fd = os.open(mount, os.O_DIRECTORY)
                    stack.callback(os.close, fd)
                    root = Path(f"/proc/self/fd/{fd}")
                    if os.fstat(fd).st_dev == CARDS.stat().st_dev:
                        continue
                    path = manifest_path(root, api.user)
                    stamp = path.stat() if path.is_file() else None
                    mount_id = Path(f"/proc/self/fdinfo/{fd}").read_text().split("mnt_id:")[1].split()[0]
                    version = (mount_id, stamp.st_mtime_ns if stamp else None, stamp.st_ino if stamp else None)
                    views = s.setdefault("views", {})
                    if views.get(card, (None,))[0] != version and work.acquire(blocking=False):
                        try:
                            restore_manifest(root, card, api.user)
                            views[card] = (version, on_card(root, card, api.user))
                        finally:
                            work.release()
                    owned = views.get(card, (None, {}))[1]
                plan = get(card, api.user, "plan")
                capacity = shutil.disk_usage(CARDS / card)
                cards.append(dict(id=card, can_eject=(CARDS / ".eject.sock").is_socket(), owned=owned, capacity=capacity.total, free=capacity.free, scan=get(card, api.user, "scan"),
                                  last=get(card, api.user, "last"), plan=summary(plan) if plan else None))
            job = s["job"].copy()
            if "start" in job and not job.get("finished"):
                job["seconds"] = time.monotonic() - job["start"]
            self.respond(dict(user=api.user, cards=cards, job=job, busy=work.locked()))
        except PermissionError as e:
            self.respond({"error": str(e)}, 401)
        except Exception as e:
            self.respond({"error": str(e)}, 400)

    def do_POST(self):
        global SERVER
        try:
            if (self.headers.get_content_type() != "application/json" or
                urlsplit(self.headers.get("Origin", "")).netloc != self.headers.get("Host")):
                raise ValueError("Same-origin JSON request required")
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 256000:
                raise ValueError("Invalid request length")
            data = json.loads(self.rfile.read(length))
            if self.path == "/api/login":
                server = (data.get("url") or SERVER).strip().rstrip("/")
                url = urlsplit(server)
                if url.scheme not in {"http","https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
                    raise ValueError("Enter the HTTP or HTTPS base URL of your Aurral server")
                with setup_lock:
                    if SERVER and server != SERVER:
                        raise ValueError("Use the Aurral URL configured for this installation")
                    api = Aurral(data["user"], data["password"], server)
                    api.call("ping")
                    if not SERVER:
                        save("", "", "server_url", server)
                        SERVER = server
                key = secrets.token_urlsafe(32)
                for old, session in list(sessions.items()):
                    if session["expires"] < time.time():
                        sessions.pop(old, None)
                lifetime = 180 * 86400 if data.get("remember") else 43200
                expires = time.time() + lifetime
                if data.get("remember"):
                    with database() as db:
                        db.execute("DELETE FROM remembered WHERE expires<=?", (time.time(),))
                        db.execute("INSERT INTO remembered VALUES(?,?,?,?,?)",
                                   (hashlib.sha256(key.encode()).hexdigest(), SERVER, api.user, json.dumps(api.auth), expires))
                sessions[key] = dict(api=api, job={}, expires=expires)
                return self.respond({}, cookie=f"session={key}; HttpOnly; SameSite=Strict; Path=/; Max-Age={lifetime}")
            if self.path == "/api/logout":
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
                key = cookie["session"].value if "session" in cookie else ""
                with database() as db:
                    db.execute("DELETE FROM remembered WHERE id=?", (hashlib.sha256(key.encode()).hexdigest(),))
                sessions.pop(key, None)
                return self.respond({}, cookie="session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            s = self.session()
            if self.path == "/api/local-groups":
                keys = data["keys"]
                if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k.startswith(("album/", "playlist/")) for k in keys):
                    raise ValueError("Select albums or playlists")
                return self.respond(s["api"].groups(keys))
            action = self.path.removeprefix("/api/")
            if action == "eject":
                if not work.acquire(blocking=False):
                    return self.respond({"error": "Wait for the current card operation to finish."}, 409)
                try:
                    s["job"] = {"message": "Flushing writes and unmounting the card…"}
                    message = eject_card(data["card"])
                    s["job"] = {"message": message}
                    return self.respond(s["job"])
                except Exception as error:
                    s["job"] = {"error": str(error)}
                    raise
                finally:
                    work.release()
            keys = data.get("keys", [])
            if action not in {"sync", "scan", "diff"} or data["card"] not in devices():
                raise ValueError("Choose a connected card")
            if action != "scan" and (not keys or not all(k.startswith(("album/", "playlist/")) for k in keys)):
                raise ValueError("Choose at least one album or playlist")
            if not work.acquire(blocking=False):
                return self.respond({"error": "A card operation is running"}, 409)
            s["job"] = {"message": f"Running {action}…"}
            threading.Thread(target=run, args=(s, action, data["card"], keys), daemon=True).start()
            self.respond({}, 202)
        except PermissionError as e:
            self.respond({"error": str(e)}, 401)
        except Exception as e:
            self.respond({"error": str(e)}, 400)


if __name__ == "__main__":
    STORE.mkdir(exist_ok=True, parents=True)
    with database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS records(card,user,key,data,PRIMARY KEY(card,user,key))")
        db.execute("CREATE TABLE IF NOT EXISTS remembered(id TEXT PRIMARY KEY, server TEXT, user TEXT, auth TEXT, expires REAL)")
    SERVER = SERVER or get("", "", "server_url", "")
    ThreadingHTTPServer(("0.0.0.0", 8787), Handler).serve_forever()
