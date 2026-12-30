"""Tiny JSON-file storage for stories and app config."""
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import tracker
from .characters import DEFAULT_SETS

DATA = Path(os.environ.get("STORYTELLER_DATA") or Path(__file__).resolve().parent.parent / "data")   # override to test on separate data
STORIES = DATA / "stories"
PORTRAITS = DATA / "portraits"
IMAGES = DATA / "images"        # generated scene illustrations
IMAGES.mkdir(parents=True, exist_ok=True)
PORTRAITS.mkdir(parents=True, exist_ok=True)
STORIES.mkdir(parents=True, exist_ok=True)
CONFIG = DATA / "config.json"

DEFAULT_CONFIG = {
    "providers": [
        {
            "id": "ollama",
            "type": "ollama",
            "name": "Ollama (local)",
            "base_url": "http://localhost:11434",
            "api_key": "",
            "models": [],
        },
        {
            "id": "claude",
            "type": "anthropic",
            "name": "Claude",
            "base_url": "https://api.anthropic.com",
            "api_key": "",
            "models": ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"],
        },
        {"id": "openai", "type": "openai", "name": "ChatGPT (OpenAI)", "base_url": "https://api.openai.com/v1", "api_key": "", "models": []},
        {"id": "gemini", "type": "openai", "name": "Gemini (Google)", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
         "api_key": "", "models": []},
        {"id": "xai", "type": "openai", "name": "Grok (xAI)", "base_url": "https://api.x.ai/v1", "api_key": "", "models": []},
    ],
    "setup_done": False,        # the first-run "choose your key settings" pop-up has been answered (or skipped). Installs that already have a config are treated as done
    "budget_daily": 0,          # spending limit per day in dollars (0 = none); estimates from the usage log
    "budget_monthly": 0,        # ...per month
    "budget_action": "warn",    # "warn" = show a warning; "stop" = stop paid calls once a limit is reached (you can still override)
    "backup_auto_days": 0,      # automatic whole-app backup every N days (0 = off)
    "backup_dir": "",           # where automatic backups go ("" = data/backups/full)
    "backup_keep": 5,           # how many automatic backups to keep
    "ui_bg": "",                # appearance: background colour of the reading area ("" = default theme)
    "ui_text": "",              # appearance: text colour
    "image_nsfw": {"on": False, "maker": "", "words": "", "types": "", "face": 0.85},   # a different picture maker for explicit pictures in adult stories ("provider|model"), plus its extra prompt words
    "image_bg": {"on": False, "model": "flux-2-klein-4b-fp8.safetensors", "workflow": ""},   # a separate (local, ComfyUI) picture maker for backgrounds and places, e.g. FLUX.2 klein
    "ui_size": 100,             # story text size in percent (the reading area only)
    "ui_font": "",              # story text font: "" = book (serif), "sans" = plain
    "ui_twotone": False,        # two-tone story text: dimmer narration, bright dialogue
    "ui_narr_dim": 38,          # how much the narration is dimmed in two-tone mode (percent toward the background)
    "ui_backdrop": False,       # show the story's generated backdrop on the sides of the screen
    "ui_backdrop_dim": 55,      # how much to darken the backdrop (percent)
    "sidebar_tabs": None,               # the side panel's tabs for stories without their own layout (see tracker.clean_tabs); None = the usual tabs
    "sidebar_default_mode": "prompt",   # side panel for new stories: "prompt" (the story prompt decides), "player" (you pick fields), "ai" (the AI decides)
    "rt_text": False,           # Home settings: load the story's local text model when selected, unload ones nothing uses
    "rt_comfy": False,          # ...and start ComfyUI when needed, stop (or free) it after it has been idle
    "rt_comfy_idle_min": 15,    # minutes of no picture-drawing before ComfyUI stops
    "rt_comfy_mode": "stop",    # "stop" = quit ComfyUI; "free" = keep it running but release its video memory
    "rt_comfy_cmd": "",         # how to start ComfyUI ("" = ~/ComfyUI/start.sh)
    "rt_swap": True,            # unload the text model before drawing a local picture when video memory is short
    "avatar_library": False,    # Home settings: several player avatars you can reuse across stories (one selected per story)
    "reuse_art": False,         # Home settings: use a character's pictures from another story as references
    "prices": [],               # your own price overrides for the usage report (see usage.py)
    "default_models": {},       # the choice offered first for each new story: {"story": {provider, model}, "recaps": {...}, "images": {...}}
    "active": {"provider": "claude", "model": "claude-sonnet-5-5"},
    "temperature": 0.9,
    "max_tokens": 2048,
    "num_ctx": 8192,
    "claude_effort": "low",     # how hard Claude thinks before replying: low / medium / high (low = shorter hidden thinking)
    "thinking_headroom": 4096,  # extra token ceiling so hidden thinking cannot cut the visible reply short (only used tokens are billed)
    "claude_thinking": False,  # let Claude "think" before replying (costs extra output tokens)
    "events_mode": "every",     # key events: "every" = after each reply a small text-model call logs important moments per character; "off"
    "char_memory_size": "medium",   # how much of each present character's history the narrator is reminded of: small / medium / large
    "char_memory": True,        # each character's key events are sent to the narrator only while they are in the scene; the shared summary stays short; long logs are condensed
    "turn_digests": True,       # the per-reply helper call also writes a one-line digest of the exchange; the memory summary reads these instead of the full replies
    "memory_pull": True,        # each turn, older digests that match the scene (names, places, items) are added to the newest message; lets the summary stay smaller
    "events_model": "",         # "provider|model" for that bookkeeping call ("" = the story's own model; a cheaper or local one is fine)
    "default_art_direction": "",   # art style new stories start with (chosen under 🖼 Art → Style & options)
    "image_categories": [],   # the groups of picture types (Moods, Actions, Positions, Finishes by default): see moods.py; empty = the defaults
    "mood_defs": {},    # picture types you edited or made (see moods.py): {"blushing": {"look": "...", "framing": "...", "tags": "...", "kind": "expression", "nsfw": false, "note": "when the narrator uses it"}}
    "mood_looks": {},   # what to draw for moods you add yourself: {"blushing": "embarrassed, red cheeks, hand over mouth"}
    "mood_sets": DEFAULT_SETS,  # which extra pictures to draw for a new character: basic / extended (editable in Settings)
    "image_active": "gemini",   # which image provider makes pictures (Claude cannot)
    "image_max_refs": 3,        # reference portraits sent with a scene so faces stay consistent
    "image_providers": [
        {"id": "gemini", "type": "gemini", "name": "Gemini", "base_url": "https://generativelanguage.googleapis.com",
         "api_key": "", "model": "gemini-2.5-flash-image"},
        {"id": "openai", "type": "openai", "name": "OpenAI", "base_url": "https://api.openai.com/v1",
         "api_key": "", "model": "gpt-image-2", "send_size": True, "allow_refs": True},
        {"id": "xai", "type": "openai", "name": "xAI Grok Imagine", "base_url": "https://api.x.ai/v1",
         "api_key": "", "model": "grok-imagine-image", "send_size": False, "allow_refs": False},
        {"id": "comfyui", "type": "comfyui", "name": "ComfyUI (local)", "base_url": "http://127.0.0.1:8188",
         "api_key": "", "model": "", "workflow": "", "workflow_ref": "", "prompt_style": "tags"},
    ],
    "prompt_cache": True,      # Claude prompt caching on/off
    "cache_ttl": "5m",         # how long Claude keeps the cached prompt: "5m" (cheaper writes) or "1h"
    "keep_warm": False,        # re-send the story shortly before the Claude cache expires, so it stays cached while you are away
    "keep_warm_hours": 2,      # ...but stop this many hours after your last real turn
    "local_mode": False,       # one switch for local-only play: context guard, JSON-forced helpers, steadier sampling, one helper at a time
    "ctx_auto": True,          # local models: use the context size measured for each model on this computer (localai.py); off = always num_ctx
    "local_layout": "layered", # Ollama narrator with local mode on: "layered" (the compact layered prompt, see layered.py) or "classic" (the usual prompt)
    "memory_pick": "ai",       # layered prompt: the helper AI picks the 3 long-term memories ("ai") or they are matched by words ("words", no extra call)
    "keep_alive": "30m",       # how long Ollama keeps the model + its KV cache loaded between turns
    "summarize_when": 24,      # fold older turns into the memory summary once history exceeds this many messages
    "keep_recent": 10,         # ...leaving this many recent messages verbatim
}


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# ---------- config ----------
def load_config() -> dict:
    if CONFIG.exists():
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    else:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG.exists() and "setup_done" not in cfg:
        cfg["setup_done"] = True          # an existing install is not a first run
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    if isinstance(cfg.get("mood_sets"), dict):      # sets added after the config was saved (for example "action") are filled in; the player's own lists stay as written
        for k, v in DEFAULT_SETS.items():
            cfg["mood_sets"].setdefault(k, list(v))
        cfg["mood_sets"].pop("full", None)      # the Extended Full Set (1.8.0) was merged into the Expressions category
    have = {p["id"] for p in cfg["providers"]}
    cfg["providers"] += [json.loads(json.dumps(p)) for p in DEFAULT_CONFIG["providers"] if p["id"] not in have]   # new built-in providers
    # one key serves both the text and the picture side of the same company
    img = {p["id"]: p for p in cfg.get("image_providers", [])}
    for p in cfg["providers"]:
        q = img.get(p["id"])
        if q and p["type"] != "ollama":
            key = p.get("api_key") or q.get("api_key", "")
            p["api_key"], q["api_key"] = key, key
    # Allow the key to come from the environment so it never has to be saved to disk.
    for p in cfg["providers"]:
        if p["type"] == "anthropic" and not p.get("api_key"):
            p["api_key"] = os.environ.get("ANTHROPIC_API_KEY", "")
    return cfg


def save_config(cfg: dict) -> None:
    _write(CONFIG, cfg)


def public_config(cfg: dict) -> dict:
    """Config safe to send to the browser: API keys are never sent back."""
    out = json.loads(json.dumps(cfg))
    from . import moods
    out["image_categories"] = moods.categories(cfg)      # the player's image categories (or the defaults), so the pages always have them
    for p in out["providers"] + out["image_providers"]:
        p["has_key"] = bool(p.get("api_key"))
        p["api_key"] = ""
    return out


# ---------- a story's own settings ----------
# App-wide settings one story may set differently (📝 Story → ⚙ Story settings). A story keeps only what it changes, in story["prefs"];
# everything else follows the app's own setting, also when that changes later.
_PREF_CHOICES = {"claude_effort": ("low", "medium", "high"), "events_mode": ("every", "off"), "char_memory_size": ("small", "medium", "large"), "ui_font": ("serif", "sans")}
_PREF_NUMBERS = {"temperature": (0.0, 2.0), "max_tokens": (256, 64000), "summarize_when": (6, 400), "keep_recent": (2, 200), "ui_size": (70, 180)}
_PREF_SWITCHES = ("claude_thinking", "ui_twotone", "ui_backdrop")
_PREF_COLOURS = ("ui_bg", "ui_text")


def clean_prefs(raw) -> dict:
    """Only known settings with valid values; anything else (also None and "") means "the same as the app"."""
    out = {}
    for k, v in (raw if isinstance(raw, dict) else {}).items():
        if k in _PREF_CHOICES and v in _PREF_CHOICES[k]:
            out[k] = v
        elif k in _PREF_NUMBERS and isinstance(v, (int, float)) and not isinstance(v, bool) and v == v:
            lo, hi = _PREF_NUMBERS[k]
            out[k] = round(max(lo, min(hi, v)), 2) if k == "temperature" else int(max(lo, min(hi, v)))
        elif k in _PREF_SWITCHES and isinstance(v, bool):
            out[k] = v
        elif k in _PREF_COLOURS and isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v.strip()):
            out[k] = v.strip()
    return out


def story_config(cfg: dict, story: dict | None) -> dict:
    """The app's settings with this story's own on top. For reading only: never pass the result to save_config."""
    own = clean_prefs((story or {}).get("prefs"))
    return {**cfg, **own} if own else cfg


# ---------- stories ----------
def _path(sid: str) -> Path:
    if not re.fullmatch(r"[a-z0-9]+", sid):
        raise KeyError(sid)
    return STORIES / f"{sid}.json"


def new_story(title: str, subtitle: str, base_prompt: str, player_name: str = "") -> dict:
    story = {
        "id": uuid.uuid4().hex[:12],
        "player_name": player_name,
        "avatar": {},          # the player's character sheet: name, gender, age, appearance, ...
        "avatar_id": "",       # the avatar-library entry this story uses (when the avatar library is on)
        "avatar_image": "",    # URL of the uploaded avatar picture
        "nsfw": False,         # adult content: off = sexual content stays non-explicit; on = explicit content between adults is allowed (text only)
        "sidebar": tracker.default_sidebar(),   # what the side panel tracks: mode prompt / player / ai (+ chosen fields)
        "tracker": tracker.blank(),             # the side panel's data, with each turn's changes
        "backdrop": {},        # generated backdrop picture for the screen sides: {"url", "source"}
        "prologue": "",        # events leading up to the story (shown at the start; the narrator knows them)
        "opening_options": [], # suggested first moves shown before the first turn
        "endings": [],         # author's possible endings [{"title", "text"}]; hidden notes for the narrator
        "target_ending": -1,   # index of the ending the player asked the story to work toward (-1 = none)
        "models": {},          # this story's AI choices: story / recaps / images -> {"provider", "model"} (empty = use app defaults)
        "user_notes": "",      # standing instructions from the player, sent every turn
        "art": {"direction": "", "negative": "low quality, blurry, deformed hands, watermark, text",
                "size": "portrait", "auto": False, "portraits": True, "portrait_size": "medium", "portrait_shape": "landscape", "suggest": True, "newchar": False, "invent": False, "exact_moods": False, "action_moods": True, "extended_moods": False, "scene_often": False, "scene_gap": 1, "scene_display": "normal", "scene_scale": "normal", "scene_where": "reply", "auto_backdrop": False, "dynamic_backdrop": False, "now_card": False, "now_pic": "portrait"},
        "art_dismissed": [],   # names the player said never to ask about
        "cast": [],            # characters: name, appearance (for image prompts), moods {mood: portrait url}
        "opening": "",         # the story's first scene (markdown), shown before the first move; ![](intro:It1) shows an intro panel
        "opening_in_context": True,   # also show the opening to the narrator as the story's first message
        "intro_images": [],    # intro/webtoon panels: [{"name": "It1", "url": ...}], in order
        "title": title or "Untitled story",
        "subtitle": subtitle or "",
        "base_prompt": base_prompt or "",
        "created": time.time(),
        "updated": time.time(),
        "turns": [],
        "state": {},
        "suggestions": [],
        "summary": "",
        "summary_upto": 0,
    }
    save_story(story)
    return story


STORY_DEFAULTS = {
    "prologue": "", "opening_options": [], "endings": [], "target_ending": -1,
    "inventory": {"on": False, "items": []},
    "statsheets": {"on": False, "auto": True, "items": {}},     # optional NPC character sheets (statsheet.py)
    "backdrop": {},
    "sidebar": tracker.default_sidebar(), "tracker": tracker.blank(),
    "avatar_id": "",
    "nsfw": False,
    "prefs": {},                # this story's own values for app-wide settings (see clean_prefs)
    "pinned_facts": [],
    "cover": "", "description": "",
    "auto_replies": False, "reply_options": {}, "group_cast": True, "models": {}, "avatar": {}, "avatar_image": "", "user_notes": "", "cast": [], "opening": "", "opening_in_context": True, "intro_images": [],
    "art": {"direction": "", "negative": "low quality, blurry, deformed hands, watermark, text",
            "size": "portrait", "auto": False, "portraits": True, "portrait_size": "medium", "portrait_shape": "landscape", "suggest": True, "newchar": False, "invent": False, "exact_moods": False, "action_moods": True, "extended_moods": False, "scene_often": False, "scene_gap": 1, "scene_display": "normal", "scene_scale": "normal", "scene_where": "reply", "auto_backdrop": False, "dynamic_backdrop": False, "now_card": False, "now_pic": "portrait"},
    "art_dismissed": [],
}


class StoryDict(dict):
    """A story as loaded. It remembers how it looked at that moment (_base), so a later save can keep the changes somebody else saved meanwhile."""
    _base: dict | None = None


_locks: dict[str, "threading.RLock"] = {}
_locks_guard = threading.Lock()


def _lock(sid: str):
    with _locks_guard:
        return _locks.setdefault(sid, threading.RLock())


def _merge_val(base, mine, cur):
    """Three-way merge of one value: what I changed wins, what I left alone takes the newest saved version. Dicts merge key by key; lists of
    characters merge character by character; anything else I changed is taken whole."""
    if isinstance(mine, dict) and isinstance(cur, dict) and isinstance(base, dict):
        out = {}
        for k in [*cur, *(k for k in mine if k not in cur)]:
            inm, inc, inb = k in mine, k in cur, k in base
            if inm and inb and mine[k] == base[k]:          # I did not touch it: keep whatever is saved now
                if inc:
                    out[k] = cur[k]
            elif inm:                                        # I changed or added it
                out[k] = _merge_val(base.get(k), mine[k], cur[k]) if (inc and inb) else mine[k]
            # not in mine but in base: I deleted it
        return out
    keyed = lambda l: isinstance(l, list) and l and all(isinstance(x, dict) and x.get("slug") for x in l)
    if keyed(mine) and keyed(cur) and keyed(base):
        b = {x["slug"]: x for x in base}
        out, seen = [], set()
        for x in cur:                                        # saved order first
            sl = x["slug"]
            mine_x = next((m for m in mine if m["slug"] == sl), None)
            seen.add(sl)
            if mine_x is None:                               # I deleted this one (or never had it)
                if sl not in b:
                    out.append(x)                            # added by somebody else meanwhile
                continue
            out.append(_merge_val(b.get(sl), mine_x, x) if sl in b else mine_x)
        out += [m for m in mine if m["slug"] not in seen and m["slug"] not in b]    # added by me (one somebody else deleted stays deleted)
        return out
    return mine


def load_story(sid: str) -> dict:
    p = _path(sid)
    if not p.exists():
        raise KeyError(sid)
    text = p.read_text(encoding="utf-8")
    s = StoryDict(json.loads(text))
    for k, v in STORY_DEFAULTS.items():   # stories made before a feature existed get its defaults
        s.setdefault(k, json.loads(json.dumps(v)))
    s._base = json.loads(json.dumps(s))
    return s


def save_story(story: dict) -> None:
    """Save a story. Several things save the same story file (your reply, background helpers, drawing jobs). A story that was loaded keeps what the
    others saved since: only the parts this save actually changed are written over the newest saved version."""
    story["updated"] = time.time()
    path = _path(story["id"])
    with _lock(story["id"]):
        base = getattr(story, "_base", None)
        if base is not None and path.exists():
            try:
                cur = json.loads(path.read_text(encoding="utf-8"))
                merged = _merge_val(base, dict(story), cur)
                for k, v in STORY_DEFAULTS.items():
                    merged.setdefault(k, json.loads(json.dumps(v)))
                story.clear()
                story.update(merged)
            except (OSError, ValueError):
                pass
        _write(path, story)
        if isinstance(story, StoryDict):
            story._base = json.loads(json.dumps(story))


# ---------- automatic backups ----------
AUTO = DATA / "backups" / "auto"
KEEP_SNAPSHOTS = 40


def snapshot_story(sid: str, reason: str) -> str | None:
    """Copy the story file into data/backups/auto/<id>/ before something risky. Keeps the newest 40 per story. Never raises."""
    try:
        src = _path(sid)
        if not src.exists():
            return None
        d = AUTO / sid
        d.mkdir(parents=True, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{re.sub(r'[^a-z0-9]+', '-', reason.lower()).strip('-')[:30]}.json"
        shutil.copy2(src, d / name)
        for old in sorted(d.glob("*.json"))[:-KEEP_SNAPSHOTS]:
            old.unlink(missing_ok=True)
        return name
    except Exception:
        return None


def list_snapshots(sid: str) -> list[dict]:
    d = AUTO / sid
    out = []
    for f in sorted(d.glob("*.json"), reverse=True) if d.exists() else []:
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
            out.append({"name": f.name, "when": f.stat().st_mtime, "turns": len(s.get("turns", [])) // 2, "reason": f.stem.split("-", 2)[-1].replace("-", " ")})
        except Exception:
            continue
    return out


def restore_snapshot(sid: str, name: str) -> dict:
    f = AUTO / sid / name
    if not re.fullmatch(r"[0-9a-z-]+\.json", name) or not f.exists():
        raise KeyError(name)
    snapshot_story(sid, "before restore")
    story = json.loads(f.read_text(encoding="utf-8"))
    story["updated"] = time.time()
    _write(_path(sid), story)
    return load_story(sid)


def delete_story(sid: str, art: bool = True) -> None:
    """Delete a story. art=False keeps its pictures on disk (data/portraits/<id>, data/images/<id>), so a restored backup of the story finds them again."""
    snapshot_story(sid, "before delete")
    p = _path(sid)
    if p.exists():
        p.unlink()
    if art:
        shutil.rmtree(PORTRAITS / sid, ignore_errors=True)
        shutil.rmtree(IMAGES / sid, ignore_errors=True)


def list_stories() -> list[dict]:
    out = []
    for p in STORIES.glob("*.json"):
        try:
            s = json.loads(p.read_text(encoding="utf-8"))
            out.append(
                {
                    "id": s["id"],
                    "title": s["title"],
                    "subtitle": s.get("subtitle", ""),
                    "turns": len(s.get("turns", [])) // 2,
                    "cover": s.get("cover", ""),
                    "description": s.get("description", ""),
                    "player": (s.get("avatar") or {}).get("name") or s.get("player_name") or "",
                    "cast": len(s.get("cast") or []),
                    "sheets": bool((s.get("statsheets") or {}).get("on")),      # character sheets switched on (the Library shows its Sheet tab only when some story has them)
                    "updated": s.get("updated", 0),
                }
            )
        except Exception:
            continue
    return sorted(out, key=lambda s: s["updated"], reverse=True)


# ---- scratch pictures: options drawn for the player to pick from ("Draw 4 options") that were never chosen ----
SCRATCH_DIRS = {"_candidates", "_cover_candidates", "_avatar_candidates", "_place_candidates"}
SCRATCH_FILES = ("_candidate.", "_avatar_candidate.")


def is_scratch(path) -> bool:
    """True for a picture that only exists as an unchosen option (never part of a story, never worth backing up)."""
    p = Path(path)
    return any(part in SCRATCH_DIRS for part in p.parts) or p.name.startswith(SCRATCH_FILES)


def clean_scratch(max_age_hours: float = 24) -> int:
    """Delete unchosen option pictures older than max_age_hours (run at startup, so abandoned options do not pile up on disk). Returns files removed."""
    cutoff, n = time.time() - max_age_hours * 3600, 0
    try:
        for f in list(PORTRAITS.rglob("*")):
            if f.is_file() and is_scratch(f.relative_to(PORTRAITS)) and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
                n += 1
        for d in sorted((d for d in PORTRAITS.rglob("*") if d.is_dir() and d.name in SCRATCH_DIRS), key=lambda d: len(d.parts), reverse=True):
            try:
                d.rmdir()          # only if empty now
            except OSError:
                pass
    except Exception:
        pass
    return n
