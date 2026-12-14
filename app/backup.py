"""Whole-app backup: everything the app keeps in its data folder (stories, pictures, avatars, libraries, usage log, settings).

Two forms:
- A download is one complete .zip.
- A backup saved into the backup folder is a small list (storyteller-backup-<time>.json) of every file it holds; the file contents sit in
  storyteller-files/ beside it, named by their SHA-256, one copy of each. So only new or changed files take new space, every backup can
  still restore everything, and deleting one never breaks another. Any of them can be downloaded as a complete .zip.
  (Zips saved into the folder by 1.8.4 and older are still listed and can be restored.)

API keys are left out unless asked for. Restoring puts the files back (a safety copy of the current data is made first) and keeps
the API keys you already have saved. Automatic backups can be switched on in Settings -> Backup."""
import hashlib
import json
import os
import re
import threading
import time
import zipfile
import zlib
from pathlib import Path

from . import store

FORMAT = "storyteller-backup-1"
DIRS = ("stories", "portraits", "images", "video_templates", "savepoints")
FILES = ("avatars.json", "cast_library.json", "species_library.json", "usage.jsonl", "config.json", "videos.json", "videos_hidden.json",
         "video_prompts.json", "video_lora_strengths.json")
NO_COMPRESS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm"}
ALLOWED = re.compile(r"^(" + "|".join(DIRS) + r")/.+|^(" + "|".join(map(re.escape, FILES)) + r"|backup-info\.json)$")

LIST_FORMAT = "storyteller-backup-list-1"      # a backup saved in the folder
STORE = "storyteller-files"                    # where those backups keep the file contents
NAME = re.compile(r"^storyteller-backup-[0-9A-Za-z-]+\.(json|zip)$")
BLOB = re.compile(r"^[0-9a-f]{64}(\.z)?$")
CHUNK = 1 << 20
_lock = threading.RLock()      # one backup / clean-up / restore at a time, so tidying never removes files another one is using


def default_dir() -> Path:
    return store.DATA / "backups" / "full"


def backup_dir(cfg: dict) -> Path:
    return Path(cfg.get("backup_dir") or default_dir()).expanduser()


def _config_text(keys: bool) -> str:
    cfg = json.loads(store.CONFIG.read_text(encoding="utf-8")) if store.CONFIG.exists() else store.load_config()
    if not keys:
        for p in cfg.get("providers", []) + cfg.get("image_providers", []):
            p["api_key"] = ""
    return json.dumps(cfg, indent=2, ensure_ascii=False)


def _sources(keys: bool):
    """Everything that goes into a backup: (name inside the backup, file on disk or None, content when there is no file)."""
    for d in DIRS:
        root = store.DATA / d
        if not root.exists():
            continue
        for f in sorted(root.rglob("*")):
            if f.is_file() and not store.is_scratch(f.relative_to(root)):
                yield f.relative_to(store.DATA).as_posix(), f, None
    for name in FILES:
        f = store.DATA / name
        if name == "config.json":
            yield name, None, _config_text(keys).encode("utf-8")
        elif f.exists():
            yield name, f, None


def _stored(name: str) -> bool:
    return Path(name).suffix.lower() in NO_COMPRESS      # pictures and videos do not shrink: kept as they are


def _info_text(created: float, keys: bool) -> str:
    return json.dumps({"format": FORMAT, "created": created, "keys_included": keys})


def make_zip(dest: Path, keys: bool = False) -> dict:
    """Write a complete backup zip to dest. Returns {"path", "bytes", "files"}."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    n = 0
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr("backup-info.json", _info_text(time.time(), keys), zipfile.ZIP_DEFLATED)
        for name, f, data in _sources(keys):
            if f is None:
                z.writestr(name, data, zipfile.ZIP_DEFLATED)
            elif f.exists():
                z.write(f, name, zipfile.ZIP_STORED if _stored(name) else zipfile.ZIP_DEFLATED)
            else:
                continue      # removed while the backup was running
            n += 1
    tmp.replace(dest)
    return {"path": str(dest), "bytes": dest.stat().st_size, "files": n}


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


# ---------------- backups saved in the folder ----------------
def _blob_path(files_dir: Path, blob: str) -> Path:
    return files_dir / blob[:2] / blob


def _chunks_of(f: Path | None, data: bytes | None):
    if f is None:
        yield data
        return
    with open(f, "rb") as src:
        while chunk := src.read(CHUNK):
            yield chunk


def _put(files_dir: Path, name: str, f: Path | None, data: bytes | None) -> tuple[str, int, int]:
    """Keep one copy of this content. Returns (blob name, size of the content, new bytes used on disk). The name is worked out from
    exactly the bytes that were written, so a file that changes while it is being read cannot end up under the wrong name."""
    files_dir.mkdir(parents=True, exist_ok=True)
    tmp = files_dir / f"incoming-{os.getpid()}-{threading.get_ident()}.part"
    digest, size = hashlib.sha256(), 0
    pack = None if _stored(name) else zlib.compressobj(6)
    try:
        with open(tmp, "wb") as out:
            for chunk in _chunks_of(f, data):
                digest.update(chunk)
                size += len(chunk)
                out.write(pack.compress(chunk) if pack else chunk)
            if pack:
                out.write(pack.flush())
        blob = digest.hexdigest() + (".z" if pack else "")
        final = _blob_path(files_dir, blob)
        final.parent.mkdir(exist_ok=True)
        new = 0 if final.exists() else tmp.stat().st_size
        tmp.replace(final)      # also repairs a damaged older copy of the same content
        return blob, size, new
    finally:
        tmp.unlink(missing_ok=True)


def _read_list(path: Path) -> dict:
    info = json.loads(path.read_text(encoding="utf-8"))
    if info.get("format") != LIST_FORMAT or not isinstance(info.get("files"), dict):
        raise ValueError("Unknown backup version.")
    return info


def _paths(cfg: dict) -> list[Path]:
    """Every backup in the folder (lists and older zips), newest first."""
    d = backup_dir(cfg)
    found = [f for f in d.glob("storyteller-backup-*") if f.is_file() and NAME.match(f.name)] if d.exists() else []
    return sorted(found, key=lambda f: f.stem, reverse=True)


def make_snapshot(cfg: dict, keys: bool = False, suffix: str = "") -> dict:
    """Save a backup into the backup folder. Only content the folder does not hold yet takes new space."""
    with _lock:
        d = backup_dir(cfg)
        d.mkdir(parents=True, exist_ok=True)
        files_dir = d / STORE
        previous: dict = {}
        for p in _paths(cfg):
            if p.suffix == ".json":
                try:
                    previous = _read_list(p)["files"]
                    break
                except (OSError, ValueError):
                    pass
        files, total, new = {}, 0, 0
        for name, f, data in _sources(keys):
            try:
                st = f.stat() if f else None
                old = previous.get(name)
                if st and old and old[1] == st.st_size and old[2] == st.st_mtime_ns:      # unchanged since the last backup
                    kept = _blob_path(files_dir, old[0])
                    if kept.is_file() and (old[0].endswith(".z") or kept.stat().st_size == old[1]):
                        files[name] = old
                        total += old[1]
                        continue
                blob, size, added = _put(files_dir, name, f, data)
            except FileNotFoundError:
                if f is None or f.exists():
                    raise
                continue      # removed while the backup was running
            files[name] = [blob, size, st.st_mtime_ns if st and st.st_size == size else 0]
            total += size
            new += added
        base, n = f"storyteller-backup-{stamp()}", 1
        while any((d / f"{base}{'' if n == 1 else f'-{n}'}{suffix}{ext}").exists() for ext in (".json", ".zip")):
            n += 1
        dest = d / f"{base}{'' if n == 1 else f'-{n}'}{suffix}.json"
        tmp = dest.with_suffix(".part")
        tmp.write_text(json.dumps({"format": LIST_FORMAT, "created": time.time(), "keys_included": keys, "bytes": total, "new_bytes": new, "files": files}), encoding="utf-8")
        tmp.replace(dest)
        return {"path": str(dest), "name": dest.name, "bytes": total, "new_bytes": new, "files": len(files)}


def list_backups(cfg: dict) -> list[dict]:
    out = []
    for f in _paths(cfg):
        row = {"name": f.name, "kind": "zip" if f.suffix == ".zip" else "folder", "bytes": 0, "new_bytes": 0, "when": f.stat().st_mtime, "damaged": False}
        if row["kind"] == "zip":
            row["bytes"] = row["new_bytes"] = f.stat().st_size
        else:
            try:
                info = _read_list(f)
                row.update(bytes=info.get("bytes", 0), new_bytes=info.get("new_bytes", 0), when=info.get("created", row["when"]))
            except (OSError, ValueError):
                row["damaged"] = True
        out.append(row)
    return out


def folder_bytes(cfg: dict) -> int:
    """Disk space the backups really use (shared files counted once)."""
    d = backup_dir(cfg)
    mine = [*_paths(cfg), *((d / STORE).rglob("*") if (d / STORE).exists() else [])]
    return sum(f.stat().st_size for f in mine if f.is_file())


def tidy(cfg: dict) -> int:
    """Delete stored file contents that no backup uses any more. Does nothing if any backup list cannot be read. Returns how many went."""
    with _lock:
        files_dir = backup_dir(cfg) / STORE
        if not files_dir.exists():
            return 0
        used = set()
        for p in _paths(cfg):
            if p.suffix == ".json":
                try:
                    used.update(entry[0] for entry in _read_list(p)["files"].values())
                except (OSError, ValueError):
                    return 0
        gone = 0
        for f in files_dir.glob("??/*"):
            if BLOB.match(f.name) and f.name not in used:
                f.unlink(missing_ok=True)
                gone += 1
        for f in files_dir.glob("incoming-*.part"):      # left over from a backup that was interrupted
            f.unlink(missing_ok=True)
        return gone


def run_auto(cfg: dict, force: bool = False) -> dict | None:
    """Make an automatic backup if one is due (or force), then trim old ones. Returns the info, or None if nothing was due."""
    days = float(cfg.get("backup_auto_days") or 0)
    with _lock:
        have = [b for b in list_backups(cfg) if not b["damaged"]]
        if not force and (days <= 0 or (have and time.time() - have[0]["when"] < days * 86400)):
            return None
        info = make_snapshot(cfg)
        keep = max(1, int(cfg.get("backup_keep") or 5))
        for old in _paths(cfg)[keep:]:
            old.unlink(missing_ok=True)
        tidy(cfg)
        return info


_SKIP = {STORE, "stories", "portraits", "images", "thumbs", "savepoints", "picture_bin", "videos", ".venv", ".git", "node_modules", "__pycache__"}


def _has_backups(d: Path) -> bool:
    try:
        return d.is_dir() and any(NAME.match(f.name) and f.is_file() for f in d.iterdir())
    except OSError:
        return False


def find_dir(start: str, depth: int = 4) -> Path | None:
    """The folder that holds backups, starting from what the player typed: the folder itself, the usual places inside an app folder
    (full/, backups/full/, data/backups/full/), then a short search of the folders below it."""
    root = Path(start.strip().strip('"').strip("'")).expanduser()
    if not root.is_dir():
        return None
    for d in (root, root / "full", root / "backups" / "full", root / "data" / "backups" / "full"):
        if _has_backups(d):
            return d
    for here, dirs, _files in os.walk(root):
        level = len(Path(here).relative_to(root).parts)
        dirs[:] = sorted(d for d in dirs if d not in _SKIP and not d.startswith(".")) if level < depth else []
        if _has_backups(Path(here)):
            return Path(here)
    return None


def saved_path(cfg: dict, name: str) -> Path:
    path = backup_dir(cfg) / name
    if not NAME.match(name) or not path.is_file():
        raise KeyError(name)
    return path


def _unpack(files_dir: Path, blob: str, dest: Path) -> None:
    """Write a stored content to dest and check it is exactly what was saved. Raises ValueError (and leaves nothing) when missing or damaged."""
    if not BLOB.match(blob):
        raise ValueError("bad entry")
    digest = hashlib.sha256()
    unpack = zlib.decompressobj() if blob.endswith(".z") else None
    ok = False
    try:
        with open(_blob_path(files_dir, blob), "rb") as src, open(dest, "wb") as out:
            while chunk := src.read(CHUNK):
                chunk = unpack.decompress(chunk) if unpack else chunk
                digest.update(chunk)
                out.write(chunk)
            if unpack:
                rest = unpack.flush()
                digest.update(rest)
                out.write(rest)
        ok = digest.hexdigest() == blob[:64]
    except (OSError, zlib.error) as e:
        if isinstance(e, OSError) and not isinstance(e, FileNotFoundError):
            dest.unlink(missing_ok=True)
            raise
    if not ok:
        dest.unlink(missing_ok=True)
        raise ValueError("missing or damaged")


def quick_check(path: Path) -> str:
    """A fast look before a download starts: "" when every file of a saved backup is there, else what is wrong."""
    if path.suffix == ".zip":
        return ""
    try:
        files = _read_list(path)["files"]
    except (OSError, ValueError):
        return "That backup's list cannot be read."
    files_dir, bad = path.parent / STORE, 0
    for entry in files.values():
        kept = _blob_path(files_dir, entry[0])
        if not kept.is_file() or (not entry[0].endswith(".z") and kept.stat().st_size != entry[1]):
            bad += 1
    return f"{bad} file(s) in this backup are missing or damaged, so a complete copy cannot be made. Restoring it still puts back all the others." if bad else ""


def export_zip(path: Path, dest: Path) -> None:
    """Turn a backup saved in the folder into a complete .zip. Refuses if any of its files is missing or damaged."""
    with _lock:
        info = _read_list(path)
        files_dir = path.parent / STORE
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp, one = dest.with_suffix(".part"), dest.with_suffix(".one")
        bad = []
        try:
            with zipfile.ZipFile(tmp, "w") as z:
                z.writestr("backup-info.json", _info_text(info.get("created", 0), bool(info.get("keys_included"))), zipfile.ZIP_DEFLATED)
                for name, entry in info["files"].items():
                    try:
                        _unpack(files_dir, entry[0], one)
                    except ValueError:
                        bad.append(name)
                        continue
                    z.write(one, name, zipfile.ZIP_STORED if _stored(name) else zipfile.ZIP_DEFLATED)
            if bad:
                raise ValueError(f"{len(bad)} file(s) in this backup are missing or damaged (first: {bad[0]}), so a complete copy cannot be made. Restoring it still puts back all the others.")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
            one.unlink(missing_ok=True)


def _target(name: str) -> Path | None:
    """Where a file from a backup goes, or None for anything that must not be written."""
    if name.endswith("/") or ".." in name.split("/") or name.startswith("/") or not ALLOWED.match(name) or name == "backup-info.json":
        return None
    target = (store.DATA / name).resolve()
    return target if target.is_relative_to(store.DATA.resolve()) else None


def _restore_config(raw: bytes, current_cfg: dict) -> None:
    new = json.loads(raw)
    old_keys = {p["id"]: p.get("api_key", "") for p in current_cfg.get("providers", []) + current_cfg.get("image_providers", [])}
    for p in new.get("providers", []) + new.get("image_providers", []):
        if not p.get("api_key"):
            p["api_key"] = old_keys.get(p["id"], "")
    new["rt_comfy_cmd"] = current_cfg.get("rt_comfy_cmd", "")
    # A backup made on another computer (or before a reinstall) may name a backup folder that is not here: keep the one this install uses,
    # so automatic backups do not start failing after a restore.
    old_dir = (new.get("backup_dir") or "").strip()
    if old_dir and not Path(old_dir).expanduser().is_dir():
        new["backup_dir"] = current_cfg.get("backup_dir", "")
    store.save_config(new)


def _count(counts: dict, name: str) -> None:
    counts["files"] += 1
    if name.startswith("stories/") and name.endswith(".json"):
        counts["stories"] += 1


def _restore_list(path: Path, current_cfg: dict) -> dict:
    try:
        info = _read_list(path)
    except (OSError, ValueError):
        raise ValueError("That backup's list cannot be read.")
    files_dir = path.parent / STORE
    counts = {"files": 0, "stories": 0, "damaged": 0}
    for name, entry in info["files"].items():
        target = _target(name)
        if target is None:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".restoring")
        try:
            _unpack(files_dir, entry[0], tmp)
        except ValueError:
            counts["damaged"] += 1      # the file you have now is left as it is
            continue
        try:
            if name == "config.json":
                _restore_config(tmp.read_bytes(), current_cfg)
            else:
                tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        _count(counts, name)
    return counts


def restore(zip_path: Path, current_cfg: dict) -> dict:
    """Put a backup zip back. Existing files with the same names are replaced; nothing else is deleted. API keys already saved are kept."""
    counts = {"files": 0, "stories": 0, "damaged": 0}
    with zipfile.ZipFile(zip_path) as z:
        try:
            info = json.loads(z.read("backup-info.json"))
        except Exception:
            raise ValueError("That is not a backup made by this app.")
        if info.get("format") != FORMAT:
            raise ValueError("Unknown backup version.")
        for item in z.infolist():
            name = item.filename
            target = None if item.is_dir() else _target(name)
            if target is None:
                continue
            if name == "config.json":
                _restore_config(z.read(name), current_cfg)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(item) as src, open(target, "wb") as out:
                    while chunk := src.read(CHUNK):
                        out.write(chunk)
            _count(counts, name)
    return counts


def restore_with_safety(path: Path, current_cfg: dict) -> dict:
    """Save the current data to the backup folder first, then restore `path` (a zip, or a backup saved in the folder)."""
    with _lock:
        safety = make_snapshot(current_cfg, suffix="-before-restore")
        counts = _restore_list(path, current_cfg) if path.suffix == ".json" else restore(path, current_cfg)
        return {**counts, "safety_copy": safety["path"]}
