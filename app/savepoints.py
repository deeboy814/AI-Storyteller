"""Kept saves ("save points"): a frozen copy of an imported story, so new stories can be forked from it later without any AI work.

data/savepoints/<id>/
    meta.json             what the list shows
    story.json            the story as the import left it (its picture links still use the original story's id, meta["source_id"])
    portraits/, images/   its own copies of the story's pictures and clips
    videos.json           which of those pictures have a clip, which show the still, and saved video prompts

Nothing in here is ever shown or edited by playing. The original story and every fork have their own files, so none of them can change another
or the save point. The save point stays when the original story is deleted. It changes only through update() (the story it came from, before its
first move), add_pictures() (a button), remember_*() (AI results worked out from the same point, so a fork never pays for them again)
and delete()."""
import filecmp
import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import beats, store

INDEXES = ("videos.json", "videos_hidden.json")     # app-wide files keyed by picture address
KINDS = ("portraits", "images")
_lock = threading.RLock()


def root() -> Path:
    return store.DATA / "savepoints"


def _dir(spid: str) -> Path:
    d = root() / str(spid)
    if not re.fullmatch(r"[a-z0-9]+", str(spid)) or not (d / "meta.json").is_file() or not (d / "story.json").is_file():
        raise KeyError(spid)
    return d


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def _folder(kind: str, sid: str) -> Path:
    return (store.PORTRAITS if kind == "portraits" else store.IMAGES) / sid


def load(spid: str) -> tuple[dict, dict]:
    """(meta, story) of a kept save."""
    d = _dir(spid)
    return json.loads((d / "meta.json").read_text(encoding="utf-8")), json.loads((d / "story.json").read_text(encoding="utf-8"))


def items() -> list[dict]:
    """Every kept save, newest first."""
    out = []
    for d in root().iterdir() if root().exists() else []:
        if d.name.startswith("."):
            continue
        try:
            _dir(d.name)
        except KeyError:
            continue
        meta = _read(d / "meta.json")
        if meta.get("id") == d.name:
            out.append(meta)
    return sorted(out, key=lambda m: -m.get("created", 0))


def for_story(sid: str) -> list[dict]:
    return [m for m in items() if m.get("source_id") == sid]


def unplayed(s: dict) -> bool:
    """Nothing has been played since the import: every message came with the save (a summary-only import has no messages at all)."""
    turns = s.get("turns") or []
    return all(t.get("imported") for t in turns) if turns else bool((s.get("summary") or "").strip())


# ---------- writing ----------
def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def _inside(base: Path, rel: str) -> Path | None:
    f = (base / rel).resolve()
    return f if rel and f.is_relative_to(base.resolve()) else None


def _referenced(story: dict, sid: str) -> list[tuple[str, str]]:
    """(kind, path inside the story's folder) of every picture the story data points at."""
    found = []
    for text in _strings(story):
        for kind in KINDS:
            for rel in re.findall(rf"/{kind}/{re.escape(sid)}/([^\"'?()\n]+)", text):
                found.append((kind, rel))
    return list(dict.fromkeys(found))


def _clips(f: Path) -> list[Path]:
    """A picture's clips: the shown one and the earlier ones (same folder, same name)."""
    pat = re.compile(re.escape(f.stem) + r"(\.earlier-\d+)?\.(mp4|webm)$")
    return [c for c in f.parent.iterdir() if c.is_file() and pat.match(c.name)] if f.parent.is_dir() else []


def _copy_files(story: dict, sid: str, dest: Path, everything: bool) -> int:
    """Copy the story's pictures into dest/portraits and dest/images. everything=False takes only what this version of the story points at
    (used when the save point is made from an older automatic backup, so pictures from later play stay out)."""
    n = 0
    for kind in KINDS:
        src = _folder(kind, sid)
        if not src.is_dir():
            continue
        if everything:
            files = [f for f in src.rglob("*") if f.is_file() and not store.is_scratch(f.relative_to(src))]
        else:
            files = []
            for k, rel in _referenced(story, sid):
                f = _inside(src, rel) if k == kind else None
                if f and f.is_file():
                    files += [f, *_clips(f)]
            files = list(dict.fromkeys(files))
        for f in files:
            target = dest / kind / f.resolve().relative_to(src.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)          # a real copy, never a link: some saves rewrite a picture file in place
            n += 1
    return n


def _copied(folder: Path, sid: str, url: str) -> bool:
    for kind in KINDS:
        prefix = f"/{kind}/{sid}/"
        if url.startswith(prefix):
            f = _inside(folder / kind, url[len(prefix):].split("?")[0])
            return bool(f and f.is_file())
    return False


def _video_entries(folder: Path, sid: str) -> dict:
    out = {}
    for name in INDEXES:
        live = _read(store.DATA / name)
        out[name] = {k: v for k, v in live.items() if _copied(folder, sid, k) and (name == "video_prompts.json" or _copied(folder, sid, str(v)))}
    return out


def _size(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def _summary_of(meta: dict, story: dict, folder: Path) -> dict:
    pics = sum(1 for k in KINDS for f in (folder / k).rglob("*") if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif"))
    meta.update(title=story.get("title", "Untitled story"), turns=len(story.get("turns") or []) // 2,
                characters=sum(1 for c in story.get("cast") or [] if not c.get("player")),
                player=(story.get("avatar") or {}).get("name") or story.get("player_name") or "", pictures=pics)
    return meta


def _publish(tmp: Path, spid: str) -> None:
    """Swap a fully written folder into place, so a save point is never half written."""
    dest, old = root() / spid, root() / f".old-{spid}"
    if dest.exists():
        shutil.rmtree(old, ignore_errors=True)
        dest.rename(old)
    tmp.rename(dest)
    shutil.rmtree(old, ignore_errors=True)


def _write_whole(meta: dict, story: dict, sid: str, everything: bool) -> dict:
    story = json.loads(json.dumps(story))
    story.pop("undone", None)
    spid = meta["id"]
    tmp = root() / f".new-{spid}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        _copy_files(story, sid, tmp, everything)
        store._write(tmp / "videos.json", _video_entries(tmp, sid))
        store._write(tmp / "story.json", story)
        _summary_of(meta, story, tmp)
        meta["bytes"] = _size(tmp)
        store._write(tmp / "meta.json", meta)
        _publish(tmp, spid)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return meta


def create(story: dict, how: str, everything: bool = True, saved_at: float | None = None) -> dict:
    """Keep a copy of this story. how: "import" (made when a save was imported), "later" (the player asked, before playing),
    "backup" (made from an automatic backup taken before the first move)."""
    with _lock:
        meta = {"id": uuid.uuid4().hex[:12], "source_id": story["id"], "how": how, "created": time.time(), "saved_at": saved_at or time.time()}
        return _write_whole(meta, story, story["id"], everything)


def update(spid: str, story: dict) -> dict:
    """Replace a save point with the story it came from as it is now. Only for a story that has not been played."""
    with _lock:
        meta, _ = load(spid)
        if story.get("id") != meta["source_id"] or not unplayed(story):
            raise ValueError("Only the story this save was kept from can update it, and only before its first move.")
        meta["saved_at"] = time.time()
        return _write_whole(meta, story, meta["source_id"], True)


def _save_story(spid: str, story: dict) -> None:
    """Rewrite only the story part of a save point (its files stay)."""
    d = _dir(spid)
    meta = _read(d / "meta.json")
    store._write(d / "story.json", story)
    _summary_of(meta, story, d)
    meta["bytes"] = _size(d)
    store._write(d / "meta.json", meta)


def merge_cards(spid: str, current: dict, slugs: list[str]) -> None:
    """The cards an import builds can finish after the player has already moved on. Put just those cards into the save point, without
    anything play added to them (key events logged by a reply carry its turn number; the import's do not)."""
    with _lock:
        meta, story = load(spid)
        cast = story.setdefault("cast", [])
        added_outfits = False
        for c in current.get("cast") or []:
            if c.get("slug") not in slugs:
                continue
            card = json.loads(json.dumps(c))
            card["events"] = [e for e in card.get("events") or [] if e.get("turn") is None]
            i = next((i for i, x in enumerate(cast) if x.get("slug") == card["slug"]), None)
            if i is None:
                cast.append(card)
            else:
                for k, v in card.items():          # the card builder only fills empty fields and adds events
                    if k == "events":
                        have = {e.get("text", "").lower() for e in cast[i].get("events") or []}
                        cast[i]["events"] = (cast[i].get("events") or []) + [e for e in v if e.get("text", "").lower() not in have]
                    elif v and (not cast[i].get(k) or (k == "appearance" and cast[i].get("look_from_panel"))):
                        cast[i][k] = v
                        if k == "appearance":
                            cast[i].pop("look_from_panel", None)
                        added_outfits = added_outfits or k == "outfits"
        if added_outfits:
            story.setdefault("art", {})["outfits"] = True
        _save_story(spid, story)


def _matching(story: dict) -> list[str]:
    """The save points that belong to this story: the ones kept from it, and the one it was forked from."""
    return [m["id"] for m in items() if m["source_id"] == story.get("id") or m["id"] == story.get("savepoint")]


def remember_beats(story: dict, events: list) -> None:
    """The story prompt was just read for scheduled events (an AI call). Save points with the same prompt that were never read get the result."""
    if not events:
        return
    with _lock:
        for spid in _matching(story):
            _, kept = load(spid)
            if kept.get("base_prompt") == story.get("base_prompt") and not beats.get(kept)["extracted"]:
                beats.merge(kept, events)
                _save_story(spid, kept)


def remember_replies(story: dict) -> None:
    """Suggested replies written for the moment a save point was kept at are kept with it (until the story moves on)."""
    turns = story.get("turns") or []
    if not unplayed(story):
        return
    with _lock:
        for spid in _matching(story):
            _, kept = load(spid)
            same = [(t.get("role"), t.get("text")) for t in kept.get("turns") or []] == [(t.get("role"), t.get("text")) for t in turns]
            if same and kept.get("summary") == story.get("summary") and not (kept.get("reply_options") or {}).get("options"):
                kept["reply_options"] = json.loads(json.dumps(story["reply_options"]))
                _save_story(spid, kept)


# ---------- adding pictures drawn after the import ----------
FILL_LOOK = ("appearance", "species", "face", "tags", "face_crop")


def _slots(card: dict):
    """(slot, picture address) of every named or extra picture on a card. slot = (list, outfit or place, picture type)."""
    for mood, url in (card.get("moods") or {}).items():
        yield ("moods", "", mood), url
    for mood, urls in (card.get("alts") or {}).items():
        for url in urls:
            yield ("alts", "", mood), url
    for field in ("outfit_pics", "place_pics"):
        for key, pics in (card.get(field) or {}).items():
            for mood, url in (pics or {}).items():
                yield (field, key, mood), url
    for x in card.get("extras") or []:
        yield ("extras", "", x.get("mood") or ""), x.get("url")


def _bare(url) -> str:
    return str(url or "").split("?")[0]


def _free(card: dict, slot: tuple) -> bool:
    field, key, mood = slot
    if field in ("alts", "extras"):
        return True
    return mood not in ((card.get(field) or {}) if field == "moods" else (card.get(field) or {}).get(key) or {})


def _take_off(card: dict, slot: tuple, url: str) -> None:
    field, key, mood = slot
    if field == "moods":
        card["moods"].pop(mood, None)
    elif field == "alts":
        card["alts"][mood] = [u for u in card["alts"][mood] if u != url]
        if not card["alts"][mood]:
            del card["alts"][mood]
    elif field == "extras":
        card["extras"] = [x for x in card["extras"] if x.get("url") != url]
    else:
        card[field][key].pop(mood, None)
        if not card[field][key]:
            del card[field][key]


def _put_on(card: dict, slot: tuple, url: str, extra: dict | None = None) -> None:
    field, key, mood = slot
    if field == "moods":
        card.setdefault("moods", {})[mood] = url
    elif field == "alts":
        card.setdefault("alts", {}).setdefault(mood, []).append(url)
    elif field == "extras":
        card.setdefault("extras", []).append({**(extra or {"label": "", "mood": mood}), "url": url})
    else:
        card.setdefault(field, {}).setdefault(key, {})[mood] = url


def _follow_moves(card: dict, now: dict, same) -> int:
    """Pictures the save point already has that the original story has since renamed or moved (into an outfit, say) move the same way,
    so one picture is never listed in two places and the place it left is free. A picture whose new place is taken stays where it is."""
    there: dict[str, list] = {}
    for slot, url in _slots(now):
        there.setdefault(_bare(url), []).append(slot)
    moving = []
    for slot, url in list(_slots(card)):
        targets = there.get(_bare(url))
        if targets and slot not in targets and same(url):
            moving.append((slot, url, targets[0], next((x for x in card.get("extras") or [] if x.get("url") == url), None)))
    for slot, url, _, _ in moving:           # all off first, so two pictures can swap places
        _take_off(card, slot, url)
    moved = 0
    for slot, url, target, extra in moving:
        if _free(card, target):
            if target[0] == "extras":
                extra = extra or next((dict(x) for x in now.get("extras") or [] if _bare(x.get("url")) == _bare(url)), None)
            _put_on(card, target, url, extra)
            moved += 1
        elif _free(card, slot):
            _put_on(card, slot, url, extra)
        else:                                # its old place was taken by a picture that moved in: keep it as a spare, not lost
            _put_on(card, ("extras", "", slot[2]), url, extra)
    if card.get("cover") and card["cover"] not in (card.get("moods") or {}):
        card.pop("cover")
    return moved


def add_pictures(spid: str, source: dict) -> int:
    """Copy into the save point the pictures its characters have gained in the original story since: only into empty places, never replacing
    anything (a picture it already has that was renamed or moved since moves the same way), and only for characters the save point already has. Nothing that tells what happened (bio, personality, events, memory, turns)
    comes over. Returns how many pictures were added."""
    with _lock:
        meta, story = load(spid)
        d, sid = _dir(spid), meta["source_id"]
        live_idx = {name: _read(store.DATA / name) for name in INDEXES}
        kept_idx = _read(d / "videos.json")
        added = 0

        def take(url: str) -> str:
            """Copy one picture (with its clips) into the save point; returns the address to store there ("" = no such file)."""
            clean = str(url or "").split("?")[0]
            for kind in KINDS:
                prefix = f"/{kind}/{sid}/"
                if not clean.startswith(prefix):
                    continue
                f = _inside(_folder(kind, sid), clean[len(prefix):])
                if not f or not f.is_file():
                    return ""
                rel = Path(clean[len(prefix):])
                target = d / kind / rel
                if target.exists() and not filecmp.cmp(f, target, shallow=False):     # the name now holds a different picture in the original
                    rel = rel.with_name(f"{rel.stem}-{uuid.uuid4().hex[:6]}{rel.suffix}")
                    target = d / kind / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
                new = prefix + rel.as_posix()
                names = {}
                for c in _clips(f):
                    cname = target.stem + c.name[len(f.stem):]
                    shutil.copy2(c, target.with_name(cname))
                    names[c.name] = new.rsplit("/", 1)[0] + "/" + cname
                for name in INDEXES:
                    v = live_idx[name].get(clean)
                    if v is None:
                        continue
                    if name != "video_prompts.json":
                        base, _, query = str(v).partition("?")
                        if base.rsplit("/", 1)[-1] not in names:
                            continue
                        v = names[base.rsplit("/", 1)[-1]] + (f"?{query}" if query else "")
                    kept_idx.setdefault(name, {})[new] = v
                return new + ("?" + url.split("?", 1)[1] if "?" in url else "")
            return ""

        by_slug = {c.get("slug"): c for c in source.get("cast") or []}
        for card in story.get("cast") or []:
            now = by_slug.get(card.get("slug"))
            if not now or str(now.get("name", "")).lower() != str(card.get("name", "")).lower():
                continue

            def same(url: str) -> bool:
                """The save point's picture and the original's file of that name are one and the same picture."""
                for kind in KINDS:
                    prefix = f"/{kind}/{sid}/"
                    if _bare(url).startswith(prefix):
                        a, b = _inside(d / kind, _bare(url)[len(prefix):]), _inside(_folder(kind, sid), _bare(url)[len(prefix):])
                        return bool(a and b and a.is_file() and b.is_file() and filecmp.cmp(a, b, shallow=False))
                return False

            for oname, desc in (now.get("outfits") or {}).items():
                if oname not in (card.get("outfits") or {}):
                    card.setdefault("outfits", {})[oname] = desc
            if _follow_moves(card, now, same) and card.get("outfit_pics"):
                story.setdefault("art", {})["outfits"] = True
            held = {_bare(u) for _, u in _slots(card) if same(u)}

            def move(url: str) -> str:
                nonlocal added
                if _bare(url) in held:          # already on this card
                    return ""
                new = take(url)
                if new:
                    added += 1
                    m = (now.get("pic_meta") or {}).get(url)
                    if m is not None:
                        card.setdefault("pic_meta", {})[new] = m
                return new

            for mood, url in (now.get("moods") or {}).items():
                if mood not in (card.get("moods") or {}) and (new := move(url)):
                    card.setdefault("moods", {})[mood] = new
                    alts = [a for a in (move(u) for u in (now.get("alts") or {}).get(mood, [])) if a]
                    if alts:
                        card.setdefault("alts", {})[mood] = alts
            for field in ("outfit_pics", "place_pics"):
                for key, pics in (now.get(field) or {}).items():
                    for mood, url in (pics or {}).items():
                        if mood not in ((card.get(field) or {}).get(key) or {}) and (new := move(url)):
                            card.setdefault(field, {}).setdefault(key, {})[mood] = new
                            if field == "outfit_pics":
                                story.setdefault("art", {})["outfits"] = True
            have = {str(x.get("url", "")).split("?")[0] for x in card.get("extras") or []}
            for x in now.get("extras") or []:
                if str(x.get("url", "")).split("?")[0] not in have and (new := move(x.get("url"))):
                    card.setdefault("extras", []).append({**x, "url": new})
            if now.get("cover") and not card.get("cover") and now["cover"] in (card.get("moods") or {}):
                card["cover"] = now["cover"]
            for k in FILL_LOOK:
                if now.get(k) and not card.get(k):
                    card[k] = now[k]
        for k in ("cover", "avatar_image"):
            if source.get(k) and not story.get(k) and (new := take(source[k])):
                story[k] = new
                added += 1
        store._write(d / "videos.json", kept_idx)
        _save_story(spid, story)
        return added


# ---------- forking and deleting ----------
def fork(spid: str, title: str = "") -> dict:
    """A new story that starts exactly at the kept point, with its own copies of the pictures. No AI is used."""
    with _lock:
        meta, story = load(spid)
        d, old, new = _dir(spid), meta["source_id"], uuid.uuid4().hex[:12]
        swap = lambda text: text.replace(f"/portraits/{old}/", f"/portraits/{new}/").replace(f"/images/{old}/", f"/images/{new}/")
        s = json.loads(swap(json.dumps(story, ensure_ascii=False)))
        now = time.time()
        s.update(id=new, title=(title or "").strip()[:120] or f"{s.get('title', 'Story')} (fork)", created=now, updated=now, savepoint=spid)
        try:
            for kind in KINDS:
                if (d / kind).is_dir():
                    shutil.copytree(d / kind, _folder(kind, new))
            kept_idx = _read(d / "videos.json")
            for name in INDEXES:
                extra = json.loads(swap(json.dumps(kept_idx.get(name) or {}, ensure_ascii=False)))
                if extra:
                    store._write(store.DATA / name, {**_read(store.DATA / name), **extra})
            store.save_story(s)
        except Exception:
            for kind in KINDS:
                shutil.rmtree(_folder(kind, new), ignore_errors=True)
            raise
        return s


def delete(spid: str) -> None:
    with _lock:
        shutil.rmtree(_dir(spid))


def total_bytes() -> int:
    return _size(root()) if root().exists() else 0
