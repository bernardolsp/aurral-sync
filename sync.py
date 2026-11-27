#!/usr/bin/env python3
"""Manual one-way music sync for a mounted Snowsky Disc card (Linux)."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import unicodedata
import uuid

AUDIO = set(".mp3 .flac .m4a .aac .ogg .opus .wav .aif .aiff .ape .dsf .dff .wma .alac".split())
MARKER = ".disc-sync-id"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def component(name):
    if (not name or name in (".", "..") or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or name.endswith((" ", ".")) or re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", name, re.I)):
        raise ValueError(f"Name incompatible with card filesystem: {name!r}")
    return name


def make_plan(root, label, selections):
    tracks = {}
    playlists = {}
    names = {}

    def register(path):
        for entry in (path, *path.parents):
            key = unicodedata.normalize("NFC", str(entry)).casefold()
            if names.setdefault(key, entry) != entry:
                raise ValueError(f"Case or Unicode collision at {entry}")

    def track(path):
        path = path.resolve(strict=True)
        relative = path.relative_to(root)
        if not path.is_file() or path.suffix.lower() not in AUDIO:
            raise ValueError(f"Invalid local audio track: {path}")
        for part in relative.parts:
            component(part)
        target = Path("DiscSync") / label / relative
        register(target)
        tracks[target] = path
        return target.as_posix()

    for selection in selections or ["."]:
        src = (root / selection).resolve(strict=True)
        rel = src.relative_to(root)
        if src.is_dir():
            entries = []
            def fail(error):
                raise error
            for base, dirs, files in os.walk(src, onerror=fail):
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                for name in sorted(files):
                    p = Path(base, name)
                    if not name.startswith(".") and p.suffix.lower() in AUDIO:
                        entries.append(track(p))
        elif src.suffix.lower() in {".m3u", ".m3u8"}:
            rel = rel.with_suffix("")
            entries = [track(src.parent / line.replace("\\", "/"))
                       for line in src.read_text(encoding="utf-8-sig").splitlines()
                       if line.strip() and not line.startswith("#")]
        else:
            entries = [track(src)]
        suffix = " - " + " - ".join(rel.parts) if rel.parts else ""
        playlist = Path(component(f"DiscSync - {label}{suffix}.m3u"))
        if playlist in playlists:
            raise ValueError(f"Duplicate playlist name: {playlist}")
        register(playlist)
        playlists[playlist] = ("#EXTM3U\n" + "".join(p + "\n" for p in entries)).encode()
    return tracks, playlists


def sync(args, card, card_id):
    root = args.library.resolve(strict=True)
    state = args.state.resolve()
    if not root.is_dir() or any(a.is_relative_to(b) for a, b in
                                [(root, card), (card, root), (state, card), (state, root)]):
        raise ValueError("Use separate library, card and state directories")
    tracks, playlists = make_plan(root, component(args.label), args.select)
    state.mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(state / "index.sqlite")
        db.execute("CREATE TABLE IF NOT EXISTS files(card, path, source, size, mtime, dest_size, dest_mtime, hash, PRIMARY KEY(card,path))")
        changes = 0
        for rel, item in (*tracks.items(), *playlists.items()):
            dst = card / rel
            if dst.resolve() != dst:
                raise ValueError(f"Symlink on card: {dst}")
            row = db.execute("SELECT source,size,mtime,dest_size,dest_mtime,hash FROM files WHERE card=? AND path=?",
                             (card_id, str(rel))).fetchone()
            source = isinstance(item, Path)
            stat = item.stat() if source else None
            fingerprint = (str(item), stat.st_size, stat.st_mtime_ns) if source else ("playlist", len(item), 0)
            dest = dst.stat() if dst.exists() else None
            cached = row and dest and row[3:5] == (dest.st_size, dest.st_mtime_ns)
            if source and cached and row[:3] == fingerprint and not args.verify:
                continue
            wanted = digest(item) if source else hashlib.sha256(item).hexdigest()
            actual = row[5] if cached and not args.verify else digest(dst) if dest else None
            if wanted != actual:
                if dest and (not row or row[5] != actual):
                    raise ValueError(f"Card file has independent content: {dst}")
                print(f"{'Update' if dest else 'Add'} {rel}")
                changes += 1
                if args.dry_run:
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as out:
                    tmp = Path(out.name)
                    try:
                        if source:
                            with item.open("rb") as stream:
                                shutil.copyfileobj(stream, out)
                        else:
                            out.write(item)
                        out.flush()
                        os.fsync(out.fileno())
                        if source and digest(tmp) != wanted:
                            raise ValueError(f"Copy verification failed: {item}")
                        os.replace(tmp, dst)
                    finally:
                        tmp.unlink(missing_ok=True)
            if not args.dry_run:
                dest = dst.stat()
                db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?)",
                           (card_id, str(rel), *fingerprint, dest.st_size, dest.st_mtime_ns, wanted))
                db.commit()
        print(f"{len(tracks)} tracks, {len(playlists)} playlists, {changes} file changes" +
              (" planned" if args.dry_run else ""))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("operation", choices=["init", "sync"])
    p.add_argument("--card", type=Path, default=Path("/card"))
    p.add_argument("--library", type=Path, default=Path("/music"))
    p.add_argument("--state", type=Path, default=Path.home() / ".local/state/disc-sync")
    p.add_argument("--label", default="Music", help="stable library name on card")
    p.add_argument("--select", action="append", help="folder, track or local M3U inside library (repeatable)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--verify", action="store_true", help="rehash both sides, including cached files")
    args = p.parse_args()
    card = args.card.resolve(strict=True)
    if card == Path("/") or not card.is_mount():
        p.error("Card must be a mounted filesystem root")
    marker = card / MARKER
    if args.operation == "init":
        if args.dry_run:
            p.error("Use dry-run with sync")
        with marker.open("x") as f:
            f.write(str(uuid.uuid4()) + "\n")
        print(f"Initialized {card}")
    else:
        if marker.is_symlink() or not marker.is_file():
            p.error("Card identity missing. Initialize the mounted card on the host first.")
        sync(args, card, str(uuid.UUID(marker.read_text().strip())))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f"disc-sync: {exc}")
