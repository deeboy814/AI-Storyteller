"""AI Storyteller: local FastAPI server. Run with ./run.sh"""
import asyncio
import glob
import random
import contextvars
import hashlib
import os
import io
import base64
import zipfile
import json
import logging
import zlib
import re
import shutil
import subprocess
import signal
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, unquote_plus, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, FileResponse, PlainTextResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import video_templates
from . import appstatus, backup, layered, localfix, beats, bugreport, characters, charcards, clock, gallery, images, inventory, lore, moods, statsheet, steward, rules, importer, localai, localrt, menus, picturebin, portrait_import, prompting, providers, savepoints, scrub, store, tracker, usage

ROOT = Path(__file__).resolve().parent.parent
# ---------------- keep-warm: refresh Claude's prompt cache while you're away ----------------
# Claude's cache expires after its lifetime (5 min or 1 h) unless it is used again; every use resets the clock. A tiny
# request that re-sends the story (1 token back) costs only the cheap cache-read price, so with the 1-hour lifetime a ping
# roughly every 54 minutes keeps the story cached for as long as keep-warm is on. It stops by itself after
# `keep_warm_hours` without a real turn from you, so it can never run forever.
_warm = {"story_id": None, "provider": None, "model": None, "touched": 0.0, "activity": 0.0, "ttl": 300,
         "pings": 0, "error": "", "retry_at": 0.0}


_fp: dict[str, dict] = {}   # per story: fingerprints of the last narrator request, to tell WHY the cache had to be written again


def _cache_why(sid: str, b, cfg: dict) -> str:
    """The most likely reason the next narrator call cannot read the cache (shown in Usage → cache rewrites). Compares this request with the last one."""
    h = lambda t: hashlib.sha1((t or "").encode()).hexdigest()[:12]
    cur = {"core": h(b.core), "extras": h(b.extras), "msgs": [h(m["content"]) for m in b.messages[:-1]], "t": time.time()}
    prev, _fp[sid] = _fp.get(sid), cur
    last_use = max(prev["t"] if prev else 0, _warm["touched"] if _warm["story_id"] == sid else 0)
    if not prev:
        return "first turn since the app started"
    if time.time() - last_use > _ttl_seconds(cfg):
        return "cache expired (idle longer than its lifetime)"
    if cur["core"] != prev["core"]:
        return "story prompt, cast or picture settings changed"
    if cur["extras"] != prev["extras"]:
        return "memory summary, notes, pinned facts or the saved picture list changed"
    pm = prev["msgs"]
    if cur["msgs"][:len(pm)] != pm:
        return "earlier messages changed (undo, retry or edit)"
    return "no change expected (prefix identical)"


def _ttl_seconds(cfg: dict) -> int:
    return 3600 if cfg.get("cache_ttl") == "1h" else 300


def _note_cache_use(story_id: str, prov: dict, model: str, cfg: dict, usage: dict, real: bool = True) -> None:
    """Remember when this story's cache was last used (only counts if Claude actually reported cache activity)."""
    if prov["type"] != "anthropic" or not cfg.get("prompt_cache", True):
        return
    if not (usage.get("cache_read") or usage.get("cache_write")):
        return
    now = time.time()
    _warm.update(story_id=story_id, provider=prov["id"], model=model, touched=now, ttl=_ttl_seconds(cfg), error="")
    if real:
        _warm.update(activity=now, pings=0)


async def _ping(cfg: dict) -> None:
    s = store.load_story(_warm["story_id"])
    if not s["turns"] or s["turns"][-1]["role"] != "assistant":
        return
    prov = next((p for p in cfg["providers"] if p["id"] == _warm["provider"]), None)
    if not prov:
        return
    usage.set_ctx(s["id"], "keep-warm")
    probe = {**s, "turns": s["turns"] + [{"role": "user", "text": "(cache keep-alive check; no reply needed)"}]}
    system, messages = prompting.build(probe).request()  # same story + a throwaway final message; nothing is saved
    used: dict = {}
    async for chunk in providers.stream_chat(prov, _warm["model"], system, messages, max_tokens=1,
                                             num_ctx=cfg["num_ctx"], **_extras(store.story_config(cfg, s))):
        if isinstance(chunk, providers.Usage):
            used = dict(chunk)
    _note_cache_use(s["id"], prov, _warm["model"], cfg, used, real=False)
    _warm["pings"] += 1


async def _keep_warm_loop() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            cfg = store.load_config()
            if not (cfg.get("keep_warm") and cfg.get("prompt_cache", True) and _warm["story_id"]):
                continue
            now = time.time()
            if now - _warm["activity"] > float(cfg.get("keep_warm_hours", 2)) * 3600:
                continue  # you've been away longer than the limit: let the cache lapse
            ttl = _ttl_seconds(cfg)
            if now < _warm["touched"] + ttl - max(60, ttl * 0.1) or now < _warm["retry_at"]:
                continue  # not due yet (pings go out shortly before the cache would expire)
            await _ping(cfg)
        except Exception as e:  # never let a failed ping kill the loop; wait 5 minutes before trying again
            _warm["error"] = str(e)[:200]
            _warm["retry_at"] = time.time() + 300


@asynccontextmanager
async def lifespan(_app):
    await asyncio.to_thread(store.clean_scratch)      # unchosen "Draw 4 options" pictures older than a day
    await asyncio.to_thread(picturebin.purge)         # pictures that have been in the picture bin for 30 days
    task = asyncio.create_task(_keep_warm_loop())
    rt = asyncio.create_task(localrt.loop())
    bk = asyncio.create_task(_backup_loop())
    yield
    task.cancel()
    rt.cancel()
    bk.cancel()


app = FastAPI(title="AI Storyteller", lifespan=lifespan)

APP_DIR = Path(__file__).resolve().parent


def _code_fp(folder: Path, pattern: str) -> str:
    """A fingerprint of the app's own files (names, sizes, change times), to notice when the files on disk are newer than what is running."""
    h = hashlib.sha1()
    for f in sorted(folder.glob(pattern)):
        try:
            st = f.stat()
            h.update(f"{f.name}:{st.st_size}:{int(st.st_mtime)}".encode())
        except OSError:
            continue
    return h.hexdigest()[:12]


RUNNING_FP = _code_fp(APP_DIR, "*.py")      # the server code this process loaded


@app.get("/api/code-status")
def code_status():
    """restart: the server's code changed on disk since it started (a restart loads it). page: a fingerprint of the page's files (the page compares it with
    the one it loaded with, and offers a reload when they differ)."""
    return {"restart": _code_fp(APP_DIR, "*.py") != RUNNING_FP, "page": _code_fp(APP_DIR.parent / "static", "*")}


@app.exception_handler(providers.ProviderError)
async def _provider_error(_request: Request, exc: providers.ProviderError):
    """An AI service refused or could not be reached: say so plainly instead of a bare "Internal Server Error"."""
    return JSONResponse({"detail": str(exc)}, status_code=502)


# Compare before replacing: when the player's own action puts a new picture where one already was, the reply says so and the page shows both side by side.
_replaced_now: contextvars.ContextVar[list | None] = contextvars.ContextVar("replaced_now", default=None)
_COMPARE_ROUTES = re.compile(r"/api/stories/[^/]+/cast/[^/]+/(generate|mood/[^/]+|outfit-pic/[^/]+/[^/]+|place-pic/[^/]+/[^/]+|from-image|copy-picture|choose|extras/assign)$")


def _note_replaced(s: dict, ch: dict, field: str, key: str, mood: str, old: str, new: str, item: str = "") -> None:
    got = _replaced_now.get()
    if got is not None:
        f = _portrait_file(old.split("?")[0])
        got.append({"sid": s["id"], "slug": ch["slug"], "char": ch.get("name", ""), "field": field, "key": key, "mood": mood, "old": old, "new": new, "item": item,
                    "video": bool(f and picturebin.clips_of(f)) if not item else False})


@app.middleware("http")
async def _tell_replaced(request: Request, call_next):
    if request.method != "POST" or not _COMPARE_ROUTES.search(request.url.path):
        return await call_next(request)
    got: list[dict] = []
    token = _replaced_now.set(got)
    try:
        response = await call_next(request)
    finally:
        _replaced_now.reset(token)
    if got and response.status_code < 400:
        response.headers["X-Picture-Replaced"] = json.dumps(got[:3])      # plain ASCII (other letters are written as \u codes)
    return response


@app.middleware("http")
async def _tell_binned(request: Request, call_next):
    """If this request moved pictures or videos to the picture bin because the player removed them, say which (the page then offers Undo)."""
    got: list[str] = []
    token = picturebin.removed_now.set(got)
    try:
        response = await call_next(request)
    finally:
        picturebin.removed_now.reset(token)
    if got and response.status_code < 400:
        response.headers["X-Picture-Bin"] = ",".join(got[:300])
    return response


# ---------------- optional access PIN for other devices on your network (see run-lan.sh) ----------------
def _lan_pin(new: bool = False) -> str:
    """The 6-digit PIN phones and tablets enter (data/lan_pin, made on first use)."""
    import secrets
    f = store.DATA / "lan_pin"
    if new or not (f.exists() and f.read_text(encoding="utf-8").strip()):
        f.write_text("".join(secrets.choice("0123456789") for _ in range(6)) + "\n", encoding="utf-8")
    return f.read_text(encoding="utf-8").strip()


PIN = os.environ.get("STORYTELLER_PIN", "") or (_lan_pin() if store.load_config().get("lan_access") else "")
_pin_fail: dict[str, int] = {}
LOGIN_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>AI Storyteller</title>
<body style="background:#12111c;color:#e8e5f2;font:18px system-ui;display:grid;place-items:center;height:100vh;margin:0"><form method=post action=/pin-login style="display:grid;gap:12px;width:min(320px,90vw)">
<b>AI Storyteller</b><input name=pin type=password inputmode=numeric placeholder="PIN" autofocus style="font-size:20px;padding:10px;border-radius:8px;border:1px solid #444;background:#1b1a2b;color:inherit">
<button style="font-size:18px;padding:10px;border-radius:8px;background:#8b6fd6;color:#fff;border:0">Open</button><small style="color:#999">@@MSG@@</small></form>
<script>try{var t=localStorage.getItem("st_dev");if(t)fetch("/pin-login",{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body:"dev="+encodeURIComponent(t)}).then(function(r){if(r.ok)location.reload();else localStorage.removeItem("st_dev")})}catch(e){}</script>"""
_ENTER_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><body style="background:#12111c"><script>try{localStorage.setItem("st_dev","@@TOK@@")}catch(e){}location.replace("/")</script>"""


def _login(msg: str = "", status: int = 200) -> Response:
    return Response(LOGIN_HTML.replace("@@MSG@@", msg), media_type="text/html", status_code=status)


# Devices that entered the PIN are remembered (data/lan_devices.json, only a hash of each device's token is kept), so a restart never asks again.
# A new PIN forgets them all; Settings -> Phone & tablet lists them and can forget one.
_devs: dict | None = None


def _dev_load() -> dict:
    global _devs
    if _devs is None:
        try:
            _devs = json.loads((store.DATA / "lan_devices.json").read_text(encoding="utf-8"))
        except Exception:
            _devs = {}
    return _devs


def _dev_save() -> None:
    try:
        (store.DATA / "lan_devices.json").write_text(json.dumps(_dev_load(), indent=1), encoding="utf-8")
    except OSError:
        pass


def _dev_ok(token: str | None, host: str = "") -> bool:
    if not token or len(token) > 100:
        return False
    d = _dev_load()
    e = d.get(hashlib.sha256(token.encode()).hexdigest())
    if not e:
        return False
    now = int(time.time())
    if now - e.get("seen", 0) > 3600:       # note when it was last used (at most once an hour)
        e["seen"], e["ip"] = now, host
        _dev_save()
    return True


def _dev_name(ua: str) -> str:
    os_ = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android phone/tablet"), ("Windows", "Windows PC"), ("Macintosh", "Mac"), ("Linux", "Linux PC")) if k in ua), "Device")
    br = next((n for k, n in (("Edg", "Edge"), ("OPR", "Opera"), ("Firefox", "Firefox"), ("Chrome", "Chrome"), ("Safari", "Safari")) if k in ua), "browser")
    return f"{os_} ({br})"


def _dev_add(host: str, ua: str) -> str:
    import secrets
    tok = secrets.token_urlsafe(24)
    now = int(time.time())
    _dev_load()[hashlib.sha256(tok.encode()).hexdigest()] = {"name": _dev_name(ua), "added": now, "seen": now, "ip": host}
    _dev_save()
    return tok


def _dev_response(tok: str) -> Response:
    r = Response(_ENTER_HTML.replace("@@TOK@@", tok), media_type="text/html")
    r.set_cookie("st_dev", tok, max_age=60 * 60 * 24 * 3650, httponly=False, samesite="lax")     # kept for years; "Forget" in Settings removes it
    return r


def _pin_cookie() -> str:
    return hashlib.sha256(("st|" + PIN).encode()).hexdigest()[:32]


_LOCAL_NAMES = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _home_network(host: str) -> bool:
    """This computer or a device on the home network (private addresses only: 192.168.x.x, 10.x.x.x, 172.16-31.x.x, link-local)."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host == "localhost"
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in ipaddress.ip_network(n) for n in _HOME_NETS if ipaddress.ip_network(n).version == ip.version)


_HOME_NETS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")


@app.middleware("http")
async def home_network_only(request: Request, call_next):
    """Phone and tablet access is for the home network only: a request from anywhere else (the internet, if a router ever forwarded the port) is refused."""
    host = request.client.host if request.client else ""
    if host and not _home_network(host):
        return Response("Only devices on your home network can use AI Storyteller.", media_type="text/plain", status_code=403)
    return await call_next(request)


@app.middleware("http")
async def browser_guard(request: Request, call_next):
    """Keeps other websites in your browser from using the app. From this computer, the page must be opened as localhost / 127.0.0.1
    (blocks DNS-rebinding), and a browser request that changes something must come from the app's own page (blocks cross-site requests,
    for example a web page that tries to press Quit). Tools like curl send no Origin header and are unaffected."""
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1", "localhost"):
        hh = request.headers.get("host", "")
        name = hh.split("]")[0] + "]" if hh.startswith("[") else hh.rsplit(":", 1)[0]
        if name and name not in _LOCAL_NAMES:
            return Response('{"detail":"Open the app at http://127.0.0.1:8000"}', media_type="application/json", status_code=403)
    origin = request.headers.get("origin")
    if origin and origin != "null" and request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
        if urlparse(origin).netloc != request.headers.get("host", ""):
            return Response('{"detail":"Cross-site request blocked"}', media_type="application/json", status_code=403)
    elif origin == "null" and request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
        return Response('{"detail":"Cross-site request blocked"}', media_type="application/json", status_code=403)
    return await call_next(request)


@app.middleware("http")
async def pin_gate(request: Request, call_next):
    """When STORYTELLER_PIN is set, other computers must enter it first (once: the device is then remembered). This computer (localhost) never needs it."""
    host = request.client.host if request.client else ""
    if not PIN or host in ("127.0.0.1", "::1", "localhost") or request.cookies.get("st_pin") == _pin_cookie() or _dev_ok(request.cookies.get("st_dev"), host):
        return await call_next(request)
    if request.url.path == "/pin-login" and request.method == "POST":
        form = (await request.body()).decode()
        dev = re.search(r"(?:^|&)dev=([^&]*)", form)
        if dev and _dev_ok(unquote_plus(dev.group(1)), host):        # a remembered device whose cookie was cleared but kept its backup copy
            return _dev_response(unquote_plus(dev.group(1)))
        if dev:
            return Response("no", status_code=401)
        if _pin_fail.get(host, 0) >= 10:
            return _login("Too many wrong tries. Restart the app to reset.", 429)
        given = re.search(r"pin=([^&]*)", form)
        if given and hashlib.sha256(("st|" + unquote_plus(given.group(1))).encode()).hexdigest()[:32] == _pin_cookie():
            return _dev_response(_dev_add(host, request.headers.get("user-agent", "")))
        _pin_fail[host] = _pin_fail.get(host, 0) + 1
        await asyncio.sleep(1)
        return _login("Wrong PIN.", 401)
    if request.url.path.startswith("/api/"):
        return Response('{"detail":"PIN required"}', media_type="application/json", status_code=401)
    return _login()


@app.middleware("http")
async def _always_fresh_app_files(request: Request, call_next):
    """The page and its scripts change when the app is updated: never let a browser keep an old copy."""
    resp = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp



def _extras(cfg: dict) -> dict:
    """Per-request provider options derived from settings (caching, keep-alive)."""
    return {
        "cache_ttl": cfg.get("cache_ttl", "5m") if cfg.get("prompt_cache", True) else None,
        "keep_alive": cfg.get("keep_alive", "30m"),
        "thinking": bool(cfg.get("claude_thinking", False)),
        "effort": cfg.get("claude_effort", "low") or None,
        "thinking_headroom": int(cfg.get("thinking_headroom", 4096)),
        "local": bool(cfg.get("local_mode")),
    }


def _local_on(cfg: dict, prov: dict | None) -> bool:
    """Local-model mode applies to Ollama models only."""
    return bool(cfg.get("local_mode")) and (prov or {}).get("type") == "ollama"


def _layered_on(cfg: dict, prov: dict | None, story: dict | None = None) -> bool:
    """An Ollama narrator in local mode (or in a Local-only story) gets the layered prompt (layered.py), unless Settings → Local models says Classic."""
    return ((prov or {}).get("type") == "ollama" and (bool(cfg.get("local_mode")) or bool((story or {}).get("local_only")))
            and cfg.get("local_layout", "layered") != "classic")


def _stretch_window(story: dict, cfg: dict, prov: dict, model: str) -> tuple[dict, bool]:
    """Before a local turn, with the automatic context size: a story that cannot fit the model's fast window, even with short memory notes, gets the next
    size up that holds it. Returns (settings for this model, whether it was stretched)."""
    if (prov or {}).get("type") != "ollama" or not cfg.get("ctx_auto", True) or not localai.facts(model).get("window"):
        return cfg, False

    def fits(c: dict, lean: int) -> bool:
        system, messages = layered.build(story, c, steady=_steady_on(c), lean=lean)
        fit = _fit_ollama(prov, system, messages, c, story, layered.reply_tokens(story), bridge=True)
        return not fit["error"] and (len(messages) > 1 or len(story.get("turns") or []) < 2)       # the last exchange must be there too
    had = localai.window(cfg, prov, model)
    localai.stretch(model, 0)
    base = {**cfg, **localai.for_model(cfg, prov, model)}
    if fits(base, 1):
        return base, False
    for lean in (0, 1):
        for n in localai.bigger(model):
            c = {**base, "num_ctx": n}
            if fits(c, lean):
                localai.stretch(model, n)
                return c, n != had
    return base, False


async def _layered_request(story: dict, cfg: dict, prov: dict, model: str, notes: str) -> tuple[list[dict], list[dict]]:
    """The layered narrator request (layered.py), with its three long-term memories. With "picked by the AI", the narrator's own model picks them
    from a shortlist in a request that starts exactly like the narrator's (same system prompt and turns, only the last message differs), so Ollama
    reuses that part for the reply instead of reading the whole story prompt twice. When it is off, slow or gives nothing usable, the best word
    matches are used. Never stops a turn."""
    c = layered.caps(cfg)
    _, shown = layered.previous_history(story, c)
    pool = layered.memory_pool(story, shown)
    build = lambda picks: layered.build(story, cfg, turn_notes=notes, picks=picks, pool=pool, steady=_steady_on(cfg))
    picks = layered.keyword_picks(story, pool) if len(pool) > layered.PICKS else list(range(len(pool)))
    system, messages = build(picks)
    if len(pool) <= layered.PICKS or cfg.get("memory_pick", "ai") != "ai":
        return system, messages
    ids = layered.shortlist(story, pool)
    try:
        probe = [dict(m) for m in messages]
        if _fit_ollama(prov, system, probe, cfg, story, layered.reply_tokens(story), bridge=True)["error"]:
            return system, messages
        usage.set_ctx(story.get("id"), "memory pick")
        ask = probe[:-1] + [{"role": "user", "content": layered.pick_followup(story, pool, ids)}]
        out = await asyncio.wait_for(providers.complete(prov, model, system, ask, temperature=0.1, max_tokens=40, num_ctx=cfg["num_ctx"],
                                                        **{**_extras(cfg), "thinking": False, "narrator": True}), 60)
        got = layered.read_picks(out, ids)
        if got:
            return build(got)
    except Exception:
        pass
    finally:
        usage.set_ctx(story.get("id"), "story narration")
    return system, messages


def _narrator_request(story: dict, cfg: dict, prov: dict) -> tuple[list[dict], list[dict]]:
    """The request this narrator would get in play (the layered prompt for a local one), for previews and tests."""
    return layered.build(story, cfg, steady=_steady_on(cfg)) if _layered_on(cfg, prov, story) else prompting.build(story).request()


def _steady_on(cfg: dict) -> bool:
    """The code-side writing fixes (cut-off trim, format repair, variety and length notes) work with any provider, so the one switch turns them on everywhere."""
    return bool(cfg.get("local_mode"))


def _est_tokens(text: str, cfg: dict | None = None) -> int:
    """Roughly how many tokens a local model makes of a text, on the careful side: measured stories ran about 3.5 to 4 characters per token; other
    scripts and emoji take far more tokens per character. With settings from localai.for_model, the guess is corrected by what this model really counted."""
    plain = sum(1 for ch in text if ch < "\x80")
    n = plain / 3.5 + (len(text) - plain) * 0.9
    r = (cfg or {}).get("_tok_ratio")
    return int(n * r * 1.04 if r else n) + 1


OLLAMA_OVERHEAD = 900      # tokens kept free for what a model's own template adds (one model adds about 500) and for the estimate being a little low
MIN_REPLY = 800            # a reply with less room than this is not worth starting


def _reply_reserve(story: dict | None, window: int, max_reply: int, cfg: dict | None = None) -> int:
    """How much of the window to keep free for the reply: more for a story whose recent replies are long, so short-reply stories keep more history."""
    recent = [x.get("text", "") for x in ((story or {}).get("turns") or []) if x.get("role") == "assistant"][-6:]
    want = int(max(_est_tokens(x, cfg) for x in recent) * 1.4) if recent else window // 4
    return max(min(max_reply, 1500), min(want, max_reply, window // 3))


def _fit_ollama(prov: dict, system, messages: list[dict], cfg: dict, story: dict | None = None, want_reply: int = 0, bridge: bool = False) -> dict:
    """Makes a narrator request fit an Ollama model's window, whether or not local mode is on. Ollama never reports an overfull request: it silently
    cuts it (for some models the whole story prompt, which the app puts in the oldest message), and a reply that fills the window makes it forget the
    start while still writing. So the oldest history is left out here (in place), room is kept for the reply, and the reply is limited to that room.
    With `bridge` (narrator turns), what is left out is not simply lost: each left-out turn comes back as one short line at the start of the request
    (layered.bridge), and when even the last exchange does not fit, the last reply keeps its end instead of going altogether.
    Returns {"max_tokens", "dropped", "window", "limited", "error"}; with an error nothing should be sent. Other services are left alone."""
    max_reply = int(cfg.get("max_tokens", 1500))
    out = {"max_tokens": max_reply, "dropped": 0, "window": 0, "limited": False, "error": ""}
    if (prov or {}).get("type") != "ollama":
        return out
    window = int(cfg.get("num_ctx", 8192))
    max_reply = max(max_reply, min(want_reply, window // 2))            # a reply-length target (layered prompt) may need more than Longest reply
    out["max_tokens"] = max_reply
    reserve, floor = _reply_reserve(story, window, max_reply, cfg), min(max_reply, MIN_REPLY)
    if want_reply:
        reserve = max(reserve, min(want_reply, window // 2))           # keep room for a reply of the target length, leaving out older turns first
    fixed = _est_tokens(providers.system_text(system), cfg) + (OLLAMA_OVERHEAD // 3 if cfg.get("_tok_ratio") else OLLAMA_OVERHEAD)
    dropped, cap = [], layered.caps(cfg)["bridge"]
    digests = {(t.get("text") or "").strip(): t["digest"] for t in (story or {}).get("turns") or [] if t.get("digest")}
    note = lambda: layered.bridge(dropped, cap, digests) if bridge and dropped else ""
    size = lambda: fixed + sum(_est_tokens(m["content"], cfg) + 6 for m in messages) + _est_tokens(note(), cfg)
    count = len(messages)
    while len(messages) > 3 and window - size() < reserve:      # the last exchange and the new move stay while there is a usable reply left
        dropped += messages[:2]
        del messages[:2]
        while len(messages) > 1 and messages[0]["role"] != "user":
            dropped.append(messages.pop(0))
    usable = max(floor, min(reserve, 1800))                     # a reply that stops in the middle for want of room is worse than a last reply without its first paragraphs
    if bridge and window - size() < usable and len(messages) == 3 and messages[1]["role"] == "assistant":
        # Rather than lose the last reply (the narrator would not know what it just wrote), keep its end, where the story now stands.
        keep = len(messages[1]["content"]) - int((usable - (window - size())) * 3.6) - 200
        if window - size() >= floor:
            keep = max(keep, 1800)
        if keep >= 500 and keep < len(messages[1]["content"]):
            messages[1] = {**messages[1], "content": layered.shorten_reply(messages[1]["content"], keep)}
    if window - size() < floor and len(messages) > 1:
        dropped += messages[:-1]
        del messages[:-1]
    if note():
        messages[0] = {**messages[0], "content": note() + "\n\n" + messages[0]["content"]}
        dropped = []                                            # it is part of the messages now
    out.update(window=window, dropped=count - len(messages))
    room = window - size()
    if room < floor:
        need = (size() + reserve + 2047) // 2048 * 2048
        out["error"] = (f"Nothing was sent: this story's instructions and your move need about {size():,} tokens, and this model's window is {window:,}, which leaves no room "
                        f"for a reply. The model would silently lose part of the story. Raise Context size (⚙ Settings → Local models) to at least {need:,}, shorten the story prompt, "
                        "or choose another narrator. A bigger window needs more memory and can be slower.")
        return out
    out.update(max_tokens=min(max_reply, room), limited=room < max_reply)
    return out


def _clean_alts(items) -> list[dict]:
    out = []
    for a in items if isinstance(items, list) else []:
        if isinstance(a, dict) and str(a.get("text", "")).strip():
            out.append({"name": " ".join(str(a.get("name", "")).split())[:60] or f"Start {len(out) + 2}", "text": str(a["text"]).strip()[:12000]})
    return out[:6]


def _apply_alt_openings(s: dict, body) -> None:
    if body.alt_openings is not None:
        s["alt_openings"] = _clean_alts(body.alt_openings)
    if body.opening_name is not None:
        s["opening_name"] = " ".join(body.opening_name.split())[:60]


class OpeningChoiceIn(BaseModel):
    index: int       # position in the story's alternate openings


@app.post("/api/stories/{sid}/opening/choose")
def choose_opening(sid: str, body: OpeningChoiceIn):
    """Begin with one of the author's alternate openings instead of the main one. Only before the first move; the two simply trade places, so you can switch back."""
    s = _story(sid)
    if s["turns"]:
        raise HTTPException(400, "The story has already begun, so its opening can no longer be changed.")
    alts = s.get("alt_openings") or []
    if not 0 <= body.index < len(alts):
        raise HTTPException(400, "There is no such opening.")
    cur = {"name": s.get("opening_name") or "Main opening", "text": s.get("opening", "")}
    s["opening"], s["opening_name"] = alts[body.index]["text"], alts[body.index]["name"]
    alts[body.index] = cur
    s["alt_openings"] = alts
    store.save_story(s)
    return s


def _apply_dice_settings(s: dict, d: dict) -> None:
    """The dice settings sent by Story settings (mode "" = let the story prompt decide). Only valid values are kept."""
    if not isinstance(d, dict):
        return
    cur = s.setdefault("dice", {})
    if "mode" in d:
        if d["mode"] in ("auto", "manual", "off"):
            cur["mode"] = d["mode"]
        else:
            cur.pop("mode", None)
    if d.get("scale") in rules.SCALES:
        cur["scale"] = d["scale"]
    if d.get("difficulty") in rules.DIFFICULTY:
        cur["difficulty"] = d["difficulty"]


class StoryIn(BaseModel):
    title: str = ""
    subtitle: str = ""
    base_prompt: str = ""
    player_name: str | None = None  # None = leave unchanged
    use_state_block: bool | None = None   # None = on for a new story, unchanged for an existing one
    opening: str | None = None            # None = leave unchanged
    opening_in_context: bool | None = None
    models: dict | None = None            # {story|recaps|images: {provider, model}}
    auto_replies: bool | None = None      # suggest three replies after every narrator reply
    rule_check: bool | None = None        # after every reply, the small helper checks it against the story's own rules
    clock: dict | None = None             # world clock settings {mode: auto|on|off, start: "06:00", minutes: 30}
    dice: dict | None = None              # dice settings {mode: auto|manual|off|"" (the prompt decides), scale: easy|normal|hard, difficulty: easy..heroic}
    app_status: bool | None = None        # the app writes the status line itself (the narrator leaves it out)
    statsheets: dict | None = None        # character sheets for NPCs {on, auto} (statsheet.py)
    format_fix: bool | None = None        # the app tidies a stray status line (moves it to the end, drops a duplicate) instead of flagging it
    code_check: bool | None = None        # the app checks each reply's format and numbers itself (free); on unless switched off
    narrator_acts: bool | None = None     # the narrator may decide some of the player character's routine actions (the story prompt says how far)
    nsfw: bool | None = None              # adult content setting
    description: str | None = None
    prologue: str | None = None
    opening_options: list[str] | None = None
    commands: list[dict] | None = None    # story-defined buttons above the input box: [{label, kind: send|edit|points, text}]
    alt_openings: list[dict] | None = None   # other ways to begin: [{name, text}], chosen before the first move
    opening_name: str | None = None          # what the main opening is called in the chooser
    endings: list[dict] | None = None
    sidebar: dict | None = None           # suggested side panel: {mode, fields, schema}
    art: dict | None = None               # art direction / setting / negative suggested by the author
    cast: list[dict] | None = None        # premade characters: [{name, appearance, bio, personality}]


class PlayerIn(BaseModel):
    avatar: dict[str, str] = {}
    user_notes: str = ""
    summary: str | None = None  # the story's memory; None = leave unchanged
    style: dict | None = None   # narration style choices (tone, pacing, length, prose); None = leave unchanged


class ImportIn(BaseModel):
    title: str = ""
    subtitle: str = ""
    source_story_id: str | None = None  # copy the story prompt, notes and settings from this story
    base_prompt: str = ""               # or give the prompt directly
    avatar: dict[str, str] = {}
    user_notes: str = ""
    summary: str = ""                   # memory: everything that happened so far
    status_panel: str = ""              # the latest status panel (copied exactly)
    recent_turns: str = ""              # optional: last few turns, word for word
    into_story_id: str | None = None    # put the save into this unplayed story (e.g. one just imported as a package) instead of making a new one
    prompt_derived: bool = False        # the story prompt was written by the AI from the text (so a restart can drop its "where the story stands" part)
    provider: str | None = None         # no prompt given: the AI that writes one from the summary
    model: str | None = None
    build_cards: bool = False           # the AI helper builds character cards (look, personality, bio, key events) from the save
    nsfw: bool = False                  # the save has adult content: turns the story's adult setting on and tells the helper AI to carry explicit events over uncensored
    keep_save: bool = True              # keep a copy of the finished import (savepoints.py), to fork new stories from it later without any AI work


AVATAR_FIELDS = ("name", "gender", "age", "appearance", "personality", "background", "abilities", "short")   # short: the ~200-character version local models get
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
MAX_IMAGE = 8 * 1024 * 1024


class TurnIn(BaseModel):
    text: str
    provider: str | None = None
    model: str | None = None
    force_budget: bool = False      # send even though a spending limit was reached
    note: str = ""                  # regenerate with changes: sent with this request only, never stored in the story
    cmds: list[str] = []            # story commands sent along with this move: "continue", "fight", "adult" (see COMMANDS)
    cmd_opts: dict = {}             # options for them, e.g. {"act_for_me": true} for "fight"
    roll: dict | None = None        # a dice check the app made for this move (see /api/stories/{sid}/roll); sent to the narrator as the final outcome
    frame: str = ""                 # how the typed move is meant: "do", "say", "story", or "" for as typed (see prompting.move_text)


# Story commands: instructions the player can send along with a move. They are added to that request only (never stored as text in the story); the player's turn
# remembers which were sent, so a retry sends them again.
COMMANDS = {
    "continue": ("▶ Continue",
                 "Continue the story from where it stands, without waiting for the player. Advance events naturally from the story prompt, the world and its lore, the characters' "
                 "established personalities, goals and relationships, and the most recent turns. Stay consistent with everything that has happened. Do not decide the player "
                 "character's actions, words, thoughts or choices; stop at the next natural moment where the player needs to respond. If the player's message above says more than "
                 "'Continue', treat it as a hint about what should happen next."),
    "fight": ("⚔ Continue the fight",
              "Continue the ongoing battle naturally and creatively. Take the initiative to advance the fight without waiting for specific instructions: make enemies attack, dodge, "
              "counterattack, adapt their strategies and use their abilities intelligently. Introduce unexpected moves, tactical opportunities, environmental interactions and "
              "escalating tension so the fight stays engaging and unpredictable. Respect the established characters, personalities, abilities, power levels, injuries and events, and "
              "keep continuity with everything that has happened. Avoid repetitive attacks and unnecessary narration; keep the combat fluid, immersive and exciting."),
    "adult": ("🔞 Full adult scene",
              "Adult-content instruction for this reply. Everyone involved is an adult and a willing participant. When the fiction leads to an intimate or sexual moment, write it in "
              "full, explicit detail as it happens: do not fade to black, cut away, summarise or skip over it, and let it last as long as the scene naturally would. Never sanitise "
              "the vocabulary: use the plain, explicit words the scene calls for, and mirror the player's own wording and level of explicitness. Keep the characters' established "
              "personalities, desires, boundaries and consent in character. Intimacy is character-driven and makes the world feel lived in; it is not used to solve plots or to "
              "advance plot events."),
}
COMMANDS["improvise"] = ("✍ Improvise",
    "Writing mode: IMPROVISE for this reply. The player's message is only a direction or a rough idea (it may be a few words, or just 'Improvise'). Write the player's character as well: "
    "choose what they say and do, in keeping with their established personality and the direction given, and play it out together with the scene's reaction. Never make an "
    "irreversible story decision for them (a death, a surrender, a betrayal, a confession of love, a vow) and stop at the next natural moment where the player should choose.")
COMMANDS["ooc"] = ("💬 Out of character",
    "Writing mode: OUT OF CHARACTER for this reply. The player's message is addressed to you as the author and game master, not to anyone in the story. Answer it directly and briefly, "
    "out of character (rules, plans, clarifications, options). Write no story narration: no time passes, nothing new happens in the story, and no tracker or side-panel value changes. "
    "End by saying the story carries on from where it stopped when they send their next move.")
COMMANDS[menus.MENU] = ("📋 Menu command", "")      # local play only, set by the server: the narrator prints a list (menus.py writes the request)
FIGHT_NO_ACT = " Do NOT control the player's character: do not dictate their actions, thoughts, dialogue or decisions; leave their reactions and choices entirely to the player."
FIGHT_ACT = (" You may also act for the player's character in this fight: choose fitting actions in keeping with their abilities, personality and the established rules, "
             "but never make irreversible story decisions for them (a death, a surrender, a betrayal).")


def _command_note(story: dict, cmds: list[str], opts: dict) -> str:
    """The (OOC: ...) text for the story commands sent with a move."""
    out = []
    for c in dict.fromkeys(cmds or []):
        if c not in COMMANDS or c == menus.MENU:
            continue
        if c == "adult" and not story.get("nsfw"):
            raise HTTPException(400, "Adult content is switched off for this story (📝 Story → ⚙ Story settings → Content).")
        out.append(COMMANDS[c][1] + ((FIGHT_ACT if (opts or {}).get("act_for_me") else FIGHT_NO_ACT) if c == "fight" else ""))
    return "(OOC: " + " ".join(out) + ")" if out else ""


def _frame(frame: str, cmds: list[str] | None = None) -> str:
    """The Do / Say / Story choice that goes with a move. Continue, Improvise and Out of character say what the move is themselves, so they drop it."""
    return frame if frame in ("do", "say", "story") and not {"continue", "improvise", "ooc"} & set(cmds or []) else ""


def _story(sid: str) -> dict:
    try:
        return store.load_story(sid)
    except KeyError:
        raise HTTPException(404, "Story not found")


def _pick(cfg: dict, provider_id: str | None, model: str | None):
    pid = provider_id or cfg["active"]["provider"]
    prov = next((p for p in cfg["providers"] if p["id"] == pid), None)
    if not prov:
        raise HTTPException(400, f"Unknown provider: {pid}")
    return prov, model or cfg["active"]["model"]


def _role(cfg: dict, s: dict | None, role: str, purpose: str | None = None):
    """(provider, model) for a text job of this story. role: "story" (the narrator) or "recaps" (summaries, key events, bios, picture prompts).
    The story's own choice wins; older stories fall back to the app-wide settings."""
    usage.set_ctx((s or {}).get("id"), purpose or role)   # the usage report files the next model call under this story and job
    c = ((s or {}).get("models") or {}).get(role) or {}
    if c.get("provider") and c.get("model") and any(p["id"] == c["provider"] for p in cfg["providers"]):
        return _pick(cfg, c["provider"], c["model"])
    if role == "replies":   # an optional stronger model for the suggested replies; unset = the small helper
        return _role(cfg, s, "small", purpose)
    if role == "small":   # an optional second, cheaper helper for the small per-reply jobs; unset = the Recaps & helpers model
        return _role(cfg, s, "recaps", purpose)
    if role == "recaps":
        spec = (cfg.get("events_model") or "").strip()
        if "|" in spec:
            pid, model = spec.split("|", 1)
            if any(p["id"] == pid for p in cfg["providers"]):
                return _pick(cfg, pid, model)
        return _role(cfg, s, "story", purpose)
    return _pick(cfg, None, None)


def _save_turn(story: dict) -> dict:
    """Save only what a reply owns (turns, state, memory) onto the freshest copy of the story. A reply can take a minute; cast, art or
    picture changes made meanwhile (including by background drawing jobs) must not be overwritten by this older copy."""
    fresh = _story(story["id"])
    kept = {t.get("ts"): t for t in fresh.get("turns", []) if t.get("digest")}       # digests written in the background while this reply was being made
    for t in story.get("turns", []):
        if t["role"] == "assistant" and not t.get("digest") and t.get("ts") in kept:
            t["digest"], t["dkeys"] = kept[t["ts"]]["digest"], kept[t["ts"]].get("dkeys", [])
    for k in ("turns", "state", "suggestions", "summary", "summary_upto", "tracker", "inventory", "statsheets", "pics_snap", "fit_told"):
        if k in story:
            fresh[k] = story[k]
    if "pics_snap" not in story:
        fresh.pop("pics_snap", None)
    for k in ("retry_pending", "undone"):
        if k not in story:
            fresh.pop(k, None)
    store.save_story(fresh)
    return fresh


def _clean_roll(r: dict | None) -> dict | None:
    """A dice result sent by the page, made safe (it goes into the narrator's prompt)."""
    if not isinstance(r, dict):
        return None
    try:
        out = {"label": " ".join(str(r.get("label", "")).split())[:30], "value": float(r.get("value", 5)), "mod": int(r.get("mod", 0)), "die": int(r["die"]),
               "rolls": [int(x) for x in (r.get("rolls") or [r["die"]])][:2], "adv": r.get("adv") if r.get("adv") in ("adv", "dis") else "", "total": int(r["total"]),
               "dc": int(r["dc"]), "difficulty": " ".join(str(r.get("difficulty", "")).split())[:20], "outcome": str(r.get("outcome", "")),
               "margin": int(r.get("margin", 0)), "auto": bool(r.get("auto"))}
    except (KeyError, TypeError, ValueError):
        return None
    if out["outcome"] not in ("critical success", "success", "partial success, at a cost", "failure", "critical failure") or not (1 <= out["die"] <= 20):
        return None
    return out


def _hidden_notes(story: dict, beats_note: str, pend_pts: list, roll: dict | None, with_lore: bool = True) -> str:
    """Everything the app adds invisibly to the player's move: due story beats, triggered lore, points the player spent, the dice outcome.
    (The layered prompt has its own knowledge-base layers, so it leaves the lore out here.)"""
    return "\n\n".join(x for x in (beats_note, lore.note(story) if with_lore else "", statsheet.note(story), tracker.spent_note(story, pend_pts), rules.roll_note(roll) if roll else "") if x)


def _notification_events(s: dict, idx: int) -> bool:
    """Key events announced in the reply's own notifications (Level 3 reached, Life lost, Feat recorded...) go on the player's card, with no AI call."""
    evs = rules.key_events(s["turns"][idx]["text"])
    name = prompting.player_name(s)
    if not evs or not name:
        return False
    ch = next((c for c in s.get("cast", []) if c.get("player")), None) or next((c for c in s.get("cast", []) if c["name"].lower() == name.lower()), None)
    if ch is None:
        ch = _ensure_char(s, name, "")
    ch["player"] = True
    raw = s["turns"][idx]["text"]
    m = re.search(r"Turn:\s*(\d+)", raw)
    label = f"Turn {m.group(1)}" if m else f"Reply {(idx + 1) // 2}"
    lst, changed = ch.setdefault("events", []), False
    for e in evs:
        if any(x["text"].lower() == e.lower() for x in lst[-10:]):
            continue
        lst.append(_ev(label, e, idx, True)); changed = True
    del lst[:-MAX_EVENTS]
    return changed


def _after_reply_free(saved: dict) -> None:
    """Work the app does itself after every reply, with no AI call: the format and number check, and the key events in the reply's notifications."""
    try:
        idx = len(saved["turns"]) - 1
        changed = False
        if saved.get("code_check", True):
            issues = rules.check(saved, idx)
            if issues:
                saved["turns"][idx]["check"] = {"issues": issues, "code_issues": issues, "ts": time.time()}; changed = True
        if _notification_events(saved, idx):
            changed = True
        if changed:
            store.save_story(saved)
    except Exception:
        pass


def _beats_persist(sid: str, story: dict) -> None:
    """Keep which beats have gone out (their `fired` move) or have had their time come (`met`) without overwriting anything else the player changed meanwhile."""
    mine = {i["id"]: (i.get("fired"), i.get("met")) for i in beats.get(story)["items"]}
    fresh = _story(sid)
    fb = beats.get(fresh)
    if any((i.get("fired"), i.get("met")) != mine.get(i["id"], (i.get("fired"), i.get("met"))) for i in fb["items"]):
        for i in fb["items"]:
            if i["id"] in mine:
                i["fired"], i["met"] = mine[i["id"]]
        store.save_story(fresh)


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


@app.get("/api/cache-status")
def cache_status():
    """What the UI shows about Claude's cache: how long it stays warm and whether keep-warm is running."""
    cfg = store.load_config()
    now = time.time()
    on = bool(cfg.get("prompt_cache", True)) and bool(_warm["story_id"])
    keep = bool(cfg.get("keep_warm"))
    stop = _warm["activity"] + float(cfg.get("keep_warm_hours", 2)) * 3600
    return {
        "caching": bool(cfg.get("prompt_cache", True)),
        "story_id": _warm["story_id"],
        "warm_seconds": max(0, int(_warm["touched"] + _warm["ttl"] - now)) if on else 0,
        "keep_warm": keep,
        "keep_warm_stops_in": max(0, int(stop - now)) if (on and keep) else 0,
        "pings": _warm["pings"],
        "error": _warm["error"],
    }


# ---------------- config / models ----------------
@app.get("/api/config")
def get_config():
    return store.public_config(store.load_config())


@app.put("/api/config")
def put_config(new: dict, request: Request):
    old = store.load_config()
    if (request.client.host if request.client else "") not in ("127.0.0.1", "::1", "localhost"):
        new["rt_comfy_cmd"] = old.get("rt_comfy_cmd", "")   # only this computer may change what program the app launches
        new["lan_restart"] = bool(old.get("lan_restart"))   # only this computer may let phones and tablets restart the app
    old_keys = {p["id"]: p.get("api_key", "") for p in old["providers"]}
    for p in new.get("providers", []):
        # blank key from the browser means "keep the saved one"
        if not p.get("api_key"):
            p["api_key"] = old_keys.get(p["id"], "")
        p.pop("has_key", None)
    old_img_keys = {p["id"]: p.get("api_key", "") for p in old.get("image_providers", [])}
    for p in new.get("image_providers", []):
        if not p.get("api_key"):
            p["api_key"] = old_img_keys.get(p["id"], "")
        p.pop("has_key", None)
    new["sidebar_tabs"] = tracker.clean_tabs(new.get("sidebar_tabs", old.get("sidebar_tabs")))
    store.save_config(new)
    return store.public_config(store.load_config())


@app.get("/api/models")
async def models():
    cfg = store.load_config()
    out = []
    for p in cfg["providers"]:
        names = list(p.get("models", []))
        if p["type"] == "ollama":
            names = await providers.list_ollama_models(p) or names
        elif p.get("api_key"):   # online services: whatever this key can actually use
            from . import catalog
            r = await catalog.live_ids(p)
            if r["ok"]:
                names = [i for i in r["ids"] if not catalog.NOT_CHAT.search(i)] or names
        out += [{"provider": p["id"], "provider_name": p["name"], "model": m} for m in names]
    return out


# ---------------- suggested player replies ----------------
REPLIES_SYSTEM = """You write the PLAYER's possible next moves in an interactive story, like the reply suggestions in text-adventure and AI role-play apps.
Write exactly 3 options, each from the player character's point of view in first person, ready to send as the player's turn.
- Format each as: *a short action or inner beat in italics* 'spoken line' (the action and/or the line; dialogue in single quotes).
- Each option must be a natural reaction to what JUST happened, and use the real specifics you are given: the people present (and what they are like), the place, the items the player actually has, the open goals and the current state (hurt, tired, hungry, afraid...). Do not invent items, people or abilities the player does not have.
- Make the three clearly different in what they DO, and choose the kinds of approach that fit this moment (for example ask a question, act, hold back, comfort, push, bargain, flirt, leave, investigate, change the subject). Do not use the same three kinds every time. At least one option should move the story forward; none should be filler like "wait and see" unless it is truly the sensible move.
- Match the player's own voice and length from their earlier moves (examples below), and the story's tone. Never speak or act for other characters beyond the player's own attempt.
- If a list of options offered last time is given, do not repeat those ideas: offer something new.
- No meta commentary.
Reply with ONLY a JSON array of 3 strings."""


def _reply_context(s: dict, scene: str, last_move: str) -> list[str]:
    """What the suggested-replies helper is told about the story besides the latest message: the side panel, who is here, goals, items, tone."""
    out = []
    near = (scene + " " + last_move).lower()
    if s.get("description"):
        out.append("The story: " + " ".join(str(s["description"]).split())[:300])
    st = s.get("style") or {}
    if isinstance(st, dict) and any(st.values()):
        out.append("Tone: " + ", ".join(f"{k} {v}" for k, v in st.items() if v and isinstance(v, str))[:160])
    tr = s.get("tracker") or {}

    def fmt(d: dict, limit: int) -> str:
        bits = []
        for k, v in (d or {}).items():
            if str(k).startswith("_") or v in (None, "", [], {}):
                continue
            if isinstance(v, list):
                names = [str(x.get("name") or x.get("text") or "")[:60] if isinstance(x, dict) else str(x)[:60] for x in v]
                v = " | ".join(n for n in names if n)
                if not v:
                    continue
                k = k + " (open)" if k == "quests" else k
            elif isinstance(v, dict):
                continue
            bits.append(f"{str(k).replace('_', ' ')}: {str(v)[:140]}")
        return "; ".join(bits)[:limit]
    if tr.get("scene"):
        out.append("Right now (side panel): " + fmt(tr["scene"], 900))
    if tr.get("me"):
        out.append("The player's own state: " + fmt(tr["me"], 900))
    here = []
    for c in s.get("cast") or []:
        nm = c.get("name") or ""
        first = nm.split()[0].lower() if nm else ""
        if not nm or c.get("player") or not (nm.lower() in near or (len(first) > 2 and re.search(r"\b" + re.escape(first) + r"\b", near))):
            continue
        bits = [nm]
        pers = " ".join(str(c.get("personality") or c.get("bio") or "").split())[:160]
        if pers:
            bits.append(pers)
        vals = (tr.get("chars") or {}).get(nm)
        if isinstance(vals, dict) and fmt(vals, 160):
            bits.append("now: " + fmt(vals, 160))
        here.append(" - ".join(bits))
        if len(here) >= 5:
            break
    if here:
        out.append("People in this moment:\n" + "\n".join("- " + h for h in here))
    inv = s.get("inventory") or {}
    if inv.get("on") and inv.get("items"):
        out.append("The player has: " + "; ".join(inventory.line(i) for i in inv["items"][:20]))
    return out


@app.post("/api/stories/{sid}/replies")
async def suggest_replies(sid: str):
    """Three possible next moves for the player, based on the latest events. The player picks one, edits it, and sends it."""
    s, cfg = _story(sid), store.load_config()
    turns = s["turns"]
    idx = next((i for i in range(len(turns) - 1, -1, -1) if turns[i]["role"] == "assistant"), None)
    if idx is None:
        scene = _clean_for_scene(s.get("opening") or "")
        if not scene:
            raise HTTPException(400, "There is nothing to react to yet.")
    else:
        scene = _clean_for_scene(turns[idx]["text"])
    mine = [t["text"] for t in turns if t["role"] == "user"][-5:]
    av = prompting.avatar_block(s)
    ctx = [f"Player character: {prompting.player_name(s)}"]
    ctx += _reply_context(s, scene, mine[-1] if mine else "")
    if av:
        ctx.append(av)
    if s.get("user_notes"):
        ctx.append("Player's standing notes:\n" + s["user_notes"][:800])
    if s.get("summary"):
        ctx.append("Story so far (short):\n" + s["summary"][-1500:])
    if mine:
        ctx.append("The player's earlier moves (match this voice):\n" + "\n".join(f"- {t[:300]}" for t in mine))
    old = ((s.get("reply_options") or {}).get("options")) or []
    if old:
        ctx.append("Options offered last time (do NOT repeat these ideas):\n" + "\n".join(f"- {o[:200]}" for o in old[:4]))
    ctx.append("What just happened (the narrator's latest message):\n" + scene[-6000:])
    prov, model = _role(cfg, s, "replies", "suggested replies")
    blocked = _budget_block(cfg, prov)
    if blocked:
        raise HTTPException(402, blocked.replace("BUDGET: ", ""))
    out = await providers.complete(prov, model, REPLIES_SYSTEM + ("\nAdult content is allowed in this story; options may be romantic or sexual between adults." if s.get("nsfw") else "\nKeep every option non-explicit."), [{"role": "user", "content": "\n\n".join(ctx)}],
                                   temperature=0.9, max_tokens=900, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    data = _json_in(out)
    opts = [str(x).strip() for x in data if str(x).strip()][:4] if isinstance(data, list) else []
    if not opts:
        raise HTTPException(502, "The model didn't return usable options. Try again.")
    s = _story(sid)
    s["reply_options"] = {"for": len(s["turns"]), "options": opts}
    store.save_story(s)
    try:
        savepoints.remember_replies(s)
    except Exception as e:
        bugreport.note("save point", f"suggested replies: {e}", story=sid, error=e.__class__.__name__)
    return s["reply_options"]


# ---------------- AI choices (per story) ----------------
_hw: dict = {}


class KeyIn(BaseModel):
    provider: str
    api_key: str


class ModelsIn(BaseModel):
    story: dict | None = None
    recaps: dict | None = None
    small: dict | None = None     # optional cheaper helper for the small per-reply jobs (empty = same as recaps)
    replies: dict | None = None   # optional model just for the 3 suggested replies (empty = same as small helpers)
    images: dict | None = None


def _clean_models(body: ModelsIn) -> dict:
    out = {}
    for role in ("story", "recaps", "small", "replies", "images"):
        c = getattr(body, role)
        if c and c.get("provider") and c.get("model"):
            out[role] = {"provider": str(c["provider"]), "model": str(c["model"])}
    return out


@app.get("/api/model-options")
async def model_options(refresh: bool = False):
    """Everything the AI chooser needs: this computer's hardware, what each provider offers, recommendations, and the saved defaults."""
    from . import catalog, hardware
    if refresh or not _hw.get("gpus") or _hw.get("driver_stale"):      # a card that was not found, or a driver waiting for a restart, is looked at again
        _hw.clear()
        _hw.update(hardware.detect(store.DATA))
    cfg = store.load_config()
    out = await catalog.build(cfg, _hw)
    out["defaults"] = cfg.get("default_models") or {}
    # An online picture service whose saved model has been retired (OpenAI's gpt-image-1, for example) is moved to the best model the service offers now.
    healed = False
    for e in out.get("images", []):
        p = next((x for x in cfg.get("image_providers", []) if x["id"] == e["id"]), None)
        ids = [m["id"] for m in e.get("models", []) if not m.get("unverified")]
        if p and not e.get("local") and e.get("ready") and ids and p.get("model") not in ids:
            plain = [i for i in ids if not re.search(r"\d{4}-\d{2}-\d{2}|mini|flare|sunburst|latest", i)]
            best = next((i for i in ("gpt-image-2", "gpt-image-1.5") if i in ids), None) or (plain[0] if plain else ids[0])
            p["model"], p["prompt_style_model"], healed = best, best, True
    if healed:
        store.save_config(cfg)
    return out


@app.post("/api/provider-key")
async def provider_key(body: KeyIn):
    """Save an API key typed into the chooser. It serves both the text and picture side of the same company. Never echoed back."""
    from . import catalog
    cfg = store.load_config()
    hit = False
    for p in cfg["providers"] + cfg.get("image_providers", []):
        if p["id"] == body.provider and p["type"] != "ollama" and p["type"] != "comfyui":
            p["api_key"] = body.api_key.strip()
            hit = True
    if not hit:
        raise HTTPException(400, "That provider doesn't use a key.")
    store.save_config(cfg)
    catalog.forget(body.provider)
    return {"ok": True}


@app.put("/api/default-models")
def put_default_models(body: ModelsIn):
    cfg = store.load_config()
    cfg["default_models"] = _clean_models(body)
    store.save_config(cfg)
    return cfg["default_models"]


@app.put("/api/stories/{sid}/nsfw")
def put_nsfw(sid: str, on: bool):
    """Per-story adult-content switch (off by default). Affects what the narrator writes and what scene/portrait pictures may show (adults only); covers and backdrops always stay safe for work."""
    s = _story(sid)
    s["nsfw"] = on
    store.save_story(s)
    return s


@app.put("/api/stories/{sid}/models")
def put_story_models(sid: str, body: ModelsIn):
    s = _story(sid)
    s["models"] = {**(s.get("models") or {}), **_clean_models(body)}
    if body.small is not None and not (body.small.get("provider") and body.small.get("model")):
        s["models"].pop("small", None)   # "same as Recaps & helpers"
    if body.replies is not None and not (body.replies.get("provider") and body.replies.get("model")):
        s["models"].pop("replies", None)   # "same as Small helpers"
    store.save_story(s)
    return s["models"]


# ---------------- Local-only play: every AI job of a story on this computer, with the layered prompt ----------------
class LocalOnlyIn(BaseModel):
    on: bool
    model: str = ""                 # the Ollama model for the narrator and the helpers ("" = keep the story's narrator if it is local, else the first one)
    pictures: bool = True           # also draw with the local picture maker (ComfyUI), when one is set up
    goal: str | None = None         # the player's own [Current Goal] line (None = leave unchanged)
    num_ctx: int | None = None      # Context size (app-wide), when the window changes it; 0 = automatic (the size measured for each model)
    memory_pick: str | None = None  # "ai" | "words"
    length: str | None = None       # reply length for the layered prompt: "" (the story's narration style, else long) | medium | long | very_long


LOCAL_ROLES = ("story", "recaps", "small", "replies")


@app.post("/api/stories/{sid}/local-only")
def set_local_only(sid: str, body: LocalOnlyIn):
    """One switch: on moves the narrator and every helper job of this story to one Ollama model (one model, so nothing swaps in and out of video
    memory), pictures to ComfyUI when wanted, and turns Local-model mode on; the choices before are kept and put back when it is switched off."""
    s, cfg = _story(sid), store.load_config()
    if body.goal is not None:
        s["local_goal"] = " ".join(body.goal.split())[:300]
    if body.length is not None:
        s["local_length"] = body.length if body.length in layered.LENGTHS else ""
    if body.memory_pick in ("ai", "words"):
        cfg["memory_pick"] = body.memory_pick
    if body.num_ctx:
        cfg["num_ctx"], cfg["ctx_auto"] = max(2048, min(int(body.num_ctx), 262144)), False
    elif body.num_ctx == 0:
        cfg["ctx_auto"] = True
    if body.on:
        oll = next((p for p in cfg["providers"] if p["type"] == "ollama"), None)
        if not oll:
            raise HTTPException(400, "No Ollama service is set up. Install Ollama (ollama.com), then pull a model.")
        cur = (s.get("models") or {}).get("story") or {}
        model = body.model.strip() or (cur.get("model") if cur.get("provider") == oll["id"] else "")
        if not model:
            raise HTTPException(400, "Choose the local model to play with.")
        if not s.get("local_only"):
            s["local_before"] = {"models": dict(s.get("models") or {}), "local_mode": bool(cfg.get("local_mode"))}
        models = dict(s.get("models") or {})
        for r in LOCAL_ROLES:
            models[r] = {"provider": oll["id"], "model": model}
        if body.pictures:
            comfy = next((p for p in cfg.get("image_providers", []) if p["type"] == "comfyui"), None)
            if comfy and comfy.get("model"):
                models["images"] = {"provider": comfy["id"], "model": comfy["model"]}
        s["models"], s["local_only"] = models, True
        cfg["local_mode"] = True
        cfg["active"] = {"provider": oll["id"], "model": model}
    elif s.get("local_only"):
        before = s.pop("local_before", None) or {}
        s["local_only"] = False
        if before.get("models") is not None:
            s["models"] = before["models"]
        cfg["local_mode"] = bool(before.get("local_mode", cfg.get("local_mode")))
    store.save_config(cfg)
    store.save_story(s)
    return {"story": s, "config": {k: cfg.get(k) for k in ("local_mode", "num_ctx", "ctx_auto", "memory_pick", "local_layout", "active")}}


_measuring: dict[str, asyncio.Task] = {}      # model -> the running measurement of its best window


def _measure_window(cfg: dict, prov: dict, model: str) -> None:
    """Start timing a local model at a few window sizes (once; localai remembers the answer). Skipped while a picture is being made."""
    t = _measuring.get(model)
    if not model or (t and not t.done()):
        return

    async def run() -> None:
        try:
            if not localrt.busy():
                await localai.measure(prov, model, cfg.get("keep_alive", "30m"))
                await localrt.ollama_load(model, cfg)        # the last size tried may not be the one chosen
        except Exception as e:
            bugreport.note("local model", f"measuring: {e}", error=e.__class__.__name__)
    _measuring[model] = asyncio.create_task(run())


class MeasureIn(BaseModel):
    model: str


@app.get("/api/local-models")
def local_model_facts():
    """What the app has measured about the local models here: {model: {window, tps, ...}}, and which are being measured now."""
    return {"models": localai._all(), "measuring": [m for m, t in _measuring.items() if not t.done()]}


@app.post("/api/local-models/measure")
async def measure_local_model(body: MeasureIn):
    """Time a local model again at several window sizes and use the best one (💻 Local → Context size → Measure). Waits for the answer."""
    cfg = store.load_config()
    prov = next((p for p in cfg["providers"] if p["type"] == "ollama"), None)
    if not prov or not body.model.strip():
        raise HTTPException(400, "Choose a local model first.")
    _measure_window(cfg, prov, body.model.strip())
    if (t := _measuring.get(body.model.strip())):
        await asyncio.wait({t}, timeout=170)
    f = localai.facts(body.model.strip())
    if not f.get("window"):
        raise HTTPException(502, "The model could not be measured. Is Ollama running, and does this model load?")
    return f


class LocalPreviewIn(BaseModel):
    move: str = ""


@app.post("/api/stories/{sid}/local-only/preview")
def local_only_preview(sid: str, body: LocalPreviewIn):
    """What the narrator would read for the next move with the layered prompt (long-term memories matched by words here; nothing is sent)."""
    s, cfg = _story(sid), store.load_config()
    cfg = localai.for_model(store.story_config(cfg, s), *_role(cfg, s, "story"))
    text = layered.preview(s, cfg, body.move.strip())
    return {"text": text, "tokens": _est_tokens(text, cfg), "window": int(cfg.get("num_ctx", 8192))}


# ---------------- stories ----------------
@app.get("/api/stories")
def stories():
    return store.list_stories()


def _give_default_models(s: dict) -> None:
    """A story that arrives without AI choices (an import) starts with the player's default choices, like a newly created one."""
    if not (s.get("models") or {}):
        d = store.load_config().get("default_models") or {}
        if d:
            s["models"] = dict(d)
    style = (store.load_config().get("default_art_direction") or "").strip()
    if style and not (s.get("art") or {}).get("direction", "").strip():   # an imported story with no art style starts with the player's chosen one
        s["art"] = {**(s.get("art") or {}), "direction": style}


def _clean_commands(raw) -> list[dict]:
    """A story's own command buttons, made safe: up to 12, each {label, kind, text}. "send" puts the text in as the player's move, "edit" puts it in the input box to change first,
    "points" opens the stat-points window (the app does the arithmetic, no AI call)."""
    out = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        label = " ".join(str(c.get("label") or "").split())[:24]
        kind = c.get("kind") if c.get("kind") in ("send", "edit", "points") else "send"
        text = str(c.get("text") or "").strip()[:400]
        if label and (text or kind == "points"):
            out.append({"label": label, "kind": kind, "text": text})
    return out[:12]


def _apply_creation_fields(s: dict, body: "StoryIn") -> None:
    """The story-creation extras (everything an author can premake)."""
    if isinstance(body.statsheets, dict):
        b = statsheet.get(s)
        if "on" in body.statsheets:
            b["on"] = bool(body.statsheets["on"])
        if "auto" in body.statsheets:
            b["auto"] = bool(body.statsheets["auto"])
    if body.description is not None:
        s["description"] = body.description.strip()
    if body.prologue is not None:
        s["prologue"] = body.prologue.strip()
    if body.commands is not None:
        s["commands"] = _clean_commands(body.commands)
    if body.opening_options is not None:
        s["opening_options"] = [o.strip() for o in body.opening_options if o.strip()][:6]
    if body.endings is not None:
        s["endings"] = [{"title": str(e.get("title", "")).strip()[:80], "text": str(e.get("text", "")).strip()[:1200]} for e in body.endings if (e.get("title") or e.get("text"))][:12]
        s["target_ending"] = -1
    if body.sidebar:
        sb = s["sidebar"]
        if body.sidebar.get("mode") in ("prompt", "player", "ai"):
            sb["mode"] = body.sidebar["mode"]
        if isinstance(body.sidebar.get("fields"), list):
            sb["fields"] = [f for f in body.sidebar["fields"] if any(f == d["id"] for d in tracker.DEFAULT_FIELDS)]
        if body.sidebar.get("schema"):
            sb["schema"] = tracker.clean_schema(body.sidebar["schema"]) or sb.get("schema")
        if isinstance(body.sidebar.get("custom"), list):
            sb["custom"] = tracker.clean_custom(body.sidebar["custom"], sb.get("custom"))
    if body.art:
        a = dict(s.get("art") or {})
        for k in ("direction", "negative", "setting"):
            if isinstance(body.art.get(k), str):
                a[k] = body.art[k].strip()
        s["art"] = a
    if body.cast:
        for c in body.cast:
            name = str(c.get("name", "")).strip()
            if not name:
                continue
            ch = _ensure_char(s, name, str(c.get("appearance", "")))
            ch["bio"] = str(c.get("bio", "")).strip()
            ch["personality"] = str(c.get("personality", "")).strip()
            ch["author"] = True
            if isinstance(c.get("sheet"), dict):       # the author's starting sheet for this character (stats as text or a list, notes)
                sh = statsheet.clean_sheet(c["sheet"])
                if statsheet.has_content(sh):
                    statsheet.get(s)["items"][ch["slug"]] = sh


def _apply_switches(s: dict, body) -> None:
    """The per-story switches shared by a new story, the story editor and Story settings (None = leave unchanged)."""
    for k in ("auto_replies", "rule_check", "narrator_acts", "code_check", "format_fix", "app_status"):
        if getattr(body, k) is not None:
            s[k] = getattr(body, k)
    if body.clock is not None:
        s["clock"] = clock.clean(body.clock)
        if not clock.is_on(s):
            (s.get("tracker") or {}).pop("_clock", None)
    if body.dice is not None:
        _apply_dice_settings(s, body.dice)


@app.post("/api/stories")
def create_story(body: StoryIn):
    s = store.new_story(body.title, body.subtitle, body.base_prompt, body.player_name)
    s["sidebar"]["mode"] = store.load_config().get("sidebar_default_mode", "prompt")
    if body.opening:
        s["opening"] = body.opening.strip()
    _apply_alt_openings(s, body)
    if body.opening_in_context is not None:
        s["opening_in_context"] = body.opening_in_context
    _apply_switches(s, body)
    _apply_creation_fields(s, body)
    tracker.seed_starts(s)
    store.save_story(s)
    if body.nsfw:
        s["nsfw"] = True
        store.save_story(s)
    chosen = _clean_models(ModelsIn(**(body.models or {}))) or store.load_config().get("default_models") or {}
    if chosen:
        s["models"] = chosen
        store.save_story(s)
    if body.use_state_block is False:
        s["use_state_block"] = False
        store.save_story(s)
    return s


@app.get("/api/stories/{sid}")
def get_story(sid: str):
    s = _story(sid)
    tr = s.get("tracker") or {}
    if s["turns"] and not any(tr.get(k) for k in ("scene", "me", "chars")) and s["sidebar"]["mode"] != "ai":
        tracker.rebuild(s)          # older stories: read the panels already in the story
        if any(s["tracker"][k] for k in ("scene", "me", "chars")):
            store.save_story(s)
    return s


@app.put("/api/stories/{sid}")
def update_story(sid: str, body: StoryIn):
    s = _story(sid)
    s["title"], s["subtitle"], s["base_prompt"] = body.title or s["title"], body.subtitle, body.base_prompt
    if body.player_name is not None:
        s["player_name"] = body.player_name
    if body.use_state_block is not None:
        s["use_state_block"] = body.use_state_block
    if body.opening is not None:
        s["opening"] = body.opening.strip()
    _apply_alt_openings(s, body)
    if body.opening_in_context is not None:
        s["opening_in_context"] = body.opening_in_context
    _apply_switches(s, body)
    if body.nsfw is not None:
        s["nsfw"] = body.nsfw
    cast_before = body.cast
    body.cast = None                    # the cast is managed in the Cast screen for existing stories
    _apply_creation_fields(s, body)
    body.cast = cast_before
    if body.sidebar:
        tracker.rebuild(s)              # the side panel now tracks different fields
    store.save_story(s)
    return s


class StorySettingsIn(BaseModel):
    """📝 Story → ⚙ Story settings. Every field is optional: None = leave unchanged."""
    nsfw: bool | None = None
    use_state_block: bool | None = None
    auto_replies: bool | None = None
    rule_check: bool | None = None
    narrator_acts: bool | None = None
    code_check: bool | None = None
    format_fix: bool | None = None
    app_status: bool | None = None
    clock: dict | None = None
    dice: dict | None = None
    commands: list[dict] | None = None
    statsheets: dict | None = None
    prefs: dict | None = None             # this story's own values for app-wide settings (store.clean_prefs); a setting left out follows the app


@app.put("/api/stories/{sid}/settings")
def put_story_settings(sid: str, body: StorySettingsIn):
    """Everything about how one story plays, without touching its text."""
    s = _story(sid)
    if body.nsfw is not None:
        s["nsfw"] = body.nsfw
    if body.use_state_block is not None:
        s["use_state_block"] = body.use_state_block
    _apply_switches(s, body)
    if body.commands is not None:
        s["commands"] = _clean_commands(body.commands)
    if isinstance(body.statsheets, dict):
        b = statsheet.get(s)
        for k in ("on", "auto"):
            if k in body.statsheets:
                b[k] = bool(body.statsheets[k])
    if body.prefs is not None:
        s["prefs"] = store.clean_prefs(body.prefs)
    store.save_story(s)
    return s


@app.get("/api/style-presets")
def style_presets():
    """The one-click narration styles (📝 Story → Narration)."""
    return {k: {"label": g["label"], "options": [{"id": o[0], "name": o[1], "hint": o[2]} for o in g["options"]]} for k, g in prompting.STYLE_PRESETS.items()}


@app.put("/api/stories/{sid}/player")
def update_player(sid: str, body: PlayerIn):
    """Save the player's Avatar sheet and User Notes. Both are sent to the model every turn."""
    s = _story(sid)
    old_short = (s.get("avatar") or {}).get("short", "")
    s["avatar"] = {k: body.avatar.get(k, "").strip() for k in AVATAR_FIELDS if body.avatar.get(k, "").strip()}
    if "short" not in body.avatar and old_short:          # a window that does not show the short version keeps it
        s["avatar"]["short"] = old_short
    if s["avatar"].get("short"):
        s["avatar"]["short"] = s["avatar"]["short"][:layered.AVATAR_SHORT_MAX]
    s["user_notes"] = body.user_notes.strip()
    if body.style is not None:
        s["style"] = prompting.clean_style(body.style)
    s["player_name"] = s["avatar"].get("name", s.get("player_name", ""))  # {user} in the prompt = avatar name
    if body.summary is not None:
        s["summary"] = body.summary.strip()
        s["summary_upto"] = min(s.get("summary_upto", 0), len(s["turns"]))
    store.save_story(s)
    return s


@app.post("/api/stories/import")
async def import_story_route(body: ImportIn):
    """The same, from a summary. With no prompt and no story to copy it from, the AI writes one from the summary and the recent turns (provider/model pick the AI)."""
    warnings = []
    if not (body.base_prompt.strip() or body.source_story_id or body.into_story_id):
        if not (body.summary.strip() or body.recent_turns.strip()):
            raise HTTPException(400, "Give the story prompt, or a summary or some text for the AI to write one from.")
        cfg = store.load_config()
        prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, None, "recaps")
        try:
            d = await _derive_prompt(cfg, prov, model, body.summary, "", body.recent_turns[-6000:], adult=body.nsfw)
        except RuntimeError as e:
            raise HTTPException(502, str(e))
        body = body.model_copy(update={"prompt_derived": True, "base_prompt": d["prompt"], "title": body.title.strip() or d["title"], "subtitle": body.subtitle.strip() or d["subtitle"],
                                       "avatar": {**body.avatar, **({"name": d["player_name"]} if d["player_name"] and not (body.avatar.get("name") or "").strip() else {})}})
        warnings.append("No story prompt was given, so the AI wrote one from your summary. Read it and fix anything wrong under ✏️ Edit story, because the narrator follows it every turn."
                        + ("" if (body.avatar.get("name") or "").strip() else " The summary does not say who the player is: set your character under 🧰 → Avatar."))
    res = import_story(body)
    await _seed_tracker_from_import(res["story"], body.status_panel)
    res["warnings"] = warnings + res["warnings"]
    spid = ""
    if body.keep_save:      # kept now, and again when the cards below are done
        spid = _keep_save(res["story"]["id"], res["warnings"])
        res["save_point"] = spid
    if body.build_cards:        # the cards take one AI call per character: a background job the dialog watches
        cfg = store.load_config()
        prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, res["story"], "recaps", "import cards")
        job = _new_job("import-cards", res["story"]["id"], 0)
        asyncio.create_task(_cards_task(job, res["story"]["id"], prov, model, "", body.status_panel, spid))
        res["job"] = job["id"]
    return res


def _keep_save(sid: str, warnings: list) -> str:
    """Keep a save point of a story that was just imported. A failure never spoils the import: the player is told."""
    try:
        return savepoints.create(store.load_story(sid), "import")["id"]
    except Exception as e:
        bugreport.note("import", f"keeping a save point: {e}", story=sid, error=e.__class__.__name__)
        warnings.append(f"The story was imported, but a copy of the save could not be kept ({str(e)[:200] or e.__class__.__name__}). "
                        "Before your first move, use the story's ⋯ menu on Home → 💾 Kept save to try again.")
        return ""


def _refresh_save(spid: str, sid: str, slugs: list | None = None) -> None:
    """More of the import has finished (cards, a redone part): bring the save point up to date. If the story has been played meanwhile,
    only the finished cards (`slugs`) go in."""
    if not spid:
        return
    try:
        s = store.load_story(sid)
        if savepoints.unplayed(s):
            savepoints.update(spid, s)
        elif slugs:
            savepoints.merge_cards(spid, s, slugs)
    except KeyError:
        pass        # the story or the save point was deleted meanwhile
    except Exception as e:
        bugreport.note("import", f"updating a save point: {e}", story=sid, error=e.__class__.__name__)


def import_story(body: ImportIn):
    """Create a story that continues one played elsewhere: memory summary + latest status panel (+ optional recent turns)."""
    if body.into_story_id:
        s = _story(body.into_story_id)
        if s["turns"]:
            raise HTTPException(400, "That story already has turns, so a save can't be imported into it.")
        src = None
        if body.title.strip():
            s["title"] = body.title.strip()
        s["opening_in_context"] = False     # the save continues past the opening, so the narrator must not see it as the first message
        s["opening_options"] = []
        s["avatar"] = {k: v.strip() for k, v in body.avatar.items() if k in AVATAR_FIELDS and v.strip()} or s.get("avatar", {})
        s["player_name"] = s["avatar"].get("name", s.get("player_name", ""))
        s["user_notes"] = body.user_notes.strip() or s.get("user_notes", "")
    else:
        src = _story(body.source_story_id) if body.source_story_id else None
        base = body.base_prompt.strip() or (src["base_prompt"] if src else "")
        if not base:
            raise HTTPException(400, "Give the story prompt directly or pick a story to copy it from")
        s = store.new_story(body.title or "Imported story", body.subtitle, base)
        s["avatar"] = {k: v.strip() for k, v in body.avatar.items() if k in AVATAR_FIELDS and v.strip()}
        s["player_name"] = s["avatar"].get("name", "")
        s["user_notes"] = body.user_notes.strip() or (src.get("user_notes", "") if src else "")
        s["use_state_block"] = src.get("use_state_block", True) if src else False
        if src and src.get("prefs"):
            s["prefs"] = dict(src["prefs"])
        _give_default_models(s)
    s["summary"] = body.summary.strip()
    if body.nsfw:
        s["nsfw"] = True
    if body.prompt_derived:
        s["prompt_derived"] = True
    turns, warnings = importer.parse_turns(body.recent_turns)
    panel = body.status_panel.strip()
    name = prompting.player_name(s)
    comment = f"[//]: # (Never describe the {name} actions, dialogues, or feelings predictively.)"
    if panel and not turns:
        # No pasted turns: give the model the latest panel as "its previous message" so it continues the numbers.
        turns = [{"role": "user", "text": importer.RESUME_NOTE}, {"role": "assistant", "text": f"{comment}\n\n{panel}"}]
    elif panel and "```info" not in turns[-1]["text"].lower():
        turns[-1]["text"] = f"{comment}\n\n{panel}\n\n{turns[-1]['text']}"
    now = time.time()
    s["turns"] = [{**t, "ts": now, "imported": True} for t in turns]
    s["summary_upto"] = 0
    store.save_story(s)
    return {"story": s, "warnings": warnings}


@app.post("/api/stories/{sid}/avatar-image")
async def upload_avatar_image(sid: str, request: Request):
    """Body is the raw image file; Content-Type says which kind (png/jpeg/webp/gif)."""
    s = _story(sid)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    if not ext:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image")
    data = await request.body()
    if not data or len(data) > MAX_IMAGE:
        raise HTTPException(413, "Image must be between 1 byte and 8 MB")
    folder = store.PORTRAITS / sid
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("avatar.*"):
        old.unlink()
    (folder / f"avatar.{ext}").write_bytes(data)
    s["avatar_image"] = f"/portraits/{sid}/avatar.{ext}?v={int(time.time())}"
    _set_player_portrait(s, data, ext)
    store.save_story(s)
    return s


def _set_player_portrait(s: dict, data: bytes, ext: str, look: str = "") -> None:
    """Keep the player's picture in the cast too (flagged player), so scenes can use it as a face reference and the prompt can show it if it wants to."""
    name = (s.get("avatar") or {}).get("name") or s.get("player_name") or ""
    if not name:
        return
    ch = _ensure_char(s, name, look)
    ch["player"] = True
    _store_mood(s, ch, "normal", data, ext)


AVATAR_LOOK_SYSTEM = ("From a story character's sheet, write a purely VISUAL description for an image generator, as one line of comma-separated details: "
                      "apparent age and gender, ethnicity or skin tone if stated, hair, eyes, build, usual clothing, distinctive features. "
                      "Leave out personality, background, abilities, and anything sexual, anatomical or explicit. Keep it safe for work. Output only the line.")


async def _avatar_plan(s: dict, cfg: dict, av: dict):
    """(picture maker, art settings, prompt, negative, visual description) for an avatar sheet, styled for the story's world."""
    if not (av.get("appearance") or av.get("gender") or av.get("age")):
        raise HTTPException(400, "Fill in at least the appearance (or gender and age) in the Avatar section first.")
    prov = _img_provider(cfg, None, s)
    rprov, rmodel = _role(cfg, s, "recaps", "avatar picture")
    art = await _art_with_setting(s, cfg) if s.get("id") else dict(s["art"])
    sheet = "\n".join(f"{k}: {v}" for k, v in av.items() if k in ("name", "gender", "age", "appearance", "background"))
    if art.get("setting"):
        sheet += f"\nThe story's world (dress them to fit it unless the sheet says otherwise): {art['setting']}"
    look = (await providers.complete(rprov, rmodel, AVATAR_LOOK_SYSTEM, [{"role": "user", "content": sheet}], temperature=0.3, max_tokens=250,
                                     num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip().strip('"')
    name = av.get("name", "the player")
    negative = art.get("negative", "")
    if _wants_tags(prov):
        prompt, negative = await _tag_prompt(s, cfg, art, "character portrait, upper body, looking at viewer", [{"name": name, "appearance": look}])
    else:
        prompt = images.portrait_prompt(art, name, look, None, False, nsfw=bool(s.get("nsfw")))
    return prov, art, prompt, negative, look


def _avatar_candidates_job(kind: str, owner: str, folder: Path, base: str, s: dict, cfg: dict, av: dict, count: int, fresh: bool) -> dict:
    """Draw several candidate avatar pictures in the background (the description and prompt are written once). Nothing is saved as the avatar until one is chosen."""
    count = max(1, min(int(count), 8))
    job = _new_job(kind, owner, count)
    job["result"] = {"candidates": [], "look": ""}

    async def work(j: dict) -> None:
        j["current"] = "Writing the picture prompt…"
        prov, art, prompt, negative, look = await _avatar_plan(s, cfg, av)
        j["result"]["look"] = look
        if fresh:
            shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            j["current"] = f"Drawing option {i + 1} of {count}…"
            try:
                data, ext = await images.generate(prov, prompt, negative, art.get("portrait_shape", "landscape"))
            except images.ImageError as e:
                raise HTTPException(502, str(e))
            f = folder / f"cand-{int(time.time() * 1000)}-{i}.{ext}"
            f.write_bytes(data)
            j["result"]["candidates"].append(f"{base}/{f.name}")
            j["done"] = i + 1

    asyncio.create_task(_run_job(job, work))
    return {"job": job["id"]}


AVATAR_BUILD_SYSTEM = ("You fill in a player's character sheet for an interactive story, from the story's own prompt, for a player who only supplied a name or a few lines. "
    "Fit the character to the world, the setting and how newcomers begin in it. Do not give them power, rank, wealth or secrets the story prompt does not allow a newcomer; "
    "follow any starting-ability or stat rules the prompt gives (and its units: Imperial). Keep what the CURRENT SHEET already says and only fill what is empty or vague. "
    "Fields: gender, age (an adult), appearance (build, hair, eyes, usual clothes, one memorable detail; 2 to 3 sentences, visual facts only, safe for work), "
    "personality (2 sentences: under pressure, wants, one flaw), background (3 to 4 lines: where from, why they are here, one hook the story can use), "
    "abilities (stats, skills and starting inventory in the same form the story prompt uses for its player sheet; modest). "
    'Reply with ONLY JSON: {"gender": "", "age": "", "appearance": "", "personality": "", "background": "", "abilities": ""}. Write it in the third person; use the name given.')


class AvatarBuildIn(BaseModel):
    avatar: dict = {}


@app.post("/api/stories/{sid}/avatar/suggest")
async def suggest_avatar(sid: str, body: AvatarBuildIn):
    """Build the player's sheet from the story prompt (one text-model call). Nothing is saved: the player reviews the boxes first."""
    s, cfg = _story(sid), store.load_config()
    keys = ("name", "gender", "age", "appearance", "personality", "background", "abilities")
    cur = {k: str((body.avatar or {}).get(k, "") or "").strip()[:1500] for k in keys}
    name = cur["name"] or s.get("player_name") or "the player"
    prompt = (s.get("base_prompt") or "").replace("{user}", name)[:24000]
    if not prompt.strip():
        raise HTTPException(400, "This story has no prompt to build a character from.")
    user = f"Player name: {name}\n\nCURRENT SHEET:\n{json.dumps(cur, ensure_ascii=False)}\n\nSTORY PROMPT:\n{prompt}"
    prov, model = _events_model(cfg, s, "player sheet")
    out = await providers.complete(prov, model, AVATAR_BUILD_SYSTEM, [{"role": "user", "content": user}], temperature=0.7, max_tokens=1500, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    if not isinstance(j, dict):
        raise HTTPException(502, "The text model did not return a character sheet. Try again.")
    lim = {"gender": 40, "age": 20, "appearance": 700, "personality": 400, "background": 900, "abilities": 900}
    fields = {k: ("\n".join(" ".join(ln.split()) for ln in str(j.get(k) or "").splitlines()).strip())[:n] for k, n in lim.items()}
    return {"fields": fields}


AVATAR_CLUES_SYSTEM = ("You help a player invent their own character for an interactive story, from the story's prompt. Do NOT write the character: give short CLUES about what fits this world, "
    "as example hints a player can read and then write their own. "
    "Reply with ONLY JSON: {\"fit\": \"one sentence: who a newcomer to this world can plausibly be\", \"hints\": {\"name\": \"name style of this world, 2 to 3 examples\", "
    "\"gender\": \"\", \"age\": \"the usual range\", \"appearance\": \"what people here look and dress like\", \"personality\": \"traits that suit the story's tone\", "
    "\"background\": \"where a newcomer could be from and why they are here\", \"abilities\": \"what a starting character can and cannot do, in the story's own terms and units\"}, "
    "\"example_name\": \"ONE single name that fits this world, only the name\"}. "
    "The player may keep a hint (all but the name hint) on their character sheet as it is, so word each one to also read correctly there. "
    "Each hint is under 120 characters, specific to THIS world, never generic. Respect any starting-ability or stat rules in the prompt.")


@app.post("/api/stories/{sid}/avatar/clues")
async def avatar_clues(sid: str):
    """Short hints for a blank player sheet, read from the story prompt (one helper call; nothing is saved)."""
    s, cfg = _story(sid), store.load_config()
    prompt = (s.get("base_prompt") or "").replace("{user}", "the player")[:20000]
    if not prompt.strip():
        raise HTTPException(400, "This story has no prompt to read clues from.")
    prov, model = _events_model(cfg, s, "avatar clues")
    out = await providers.complete(prov, model, AVATAR_CLUES_SYSTEM, [{"role": "user", "content": f"STORY: {s['title']}\n\n{prompt}"}], temperature=0.5, max_tokens=900, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    j = _json_in(out)
    if not isinstance(j, dict) or not isinstance(j.get("hints"), dict):
        raise HTTPException(502, "The helper model did not return clues. Try again.")
    hints = {k: " ".join(str(j["hints"].get(k) or "").split())[:160] for k in AVATAR_FIELDS}
    return {"fit": " ".join(str(j.get("fit") or "").split())[:240], "hints": hints,
            "example_name": " ".join(str(j.get("example_name") or "").split())[:40]}


class SetupIn(BaseModel):
    nsfw: bool | None = None
    art_direction: str | None = None
    art_negative: str | None = None     # a style preset's own "avoid" words
    avatar: dict | None = None        # a sheet written in the setup pop-up (empty = leave the story's own)
    clear_avatar: bool = False        # the player chose "decide later" or an empty blank sheet: the story's own starter character is removed (the plain "you")
    done: bool = True


@app.post("/api/stories/{sid}/setup")
def story_setup(sid: str, body: SetupIn):
    """The first-start pop-up of a story: art style, adult content and the player's sheet in one save, then the story counts as set up (the pop-up never returns)."""
    s = _story(sid)
    if body.nsfw is not None:
        s["nsfw"] = body.nsfw
    if body.art_direction is not None:
        s["art"] = {**(s.get("art") or {}), "direction": body.art_direction.strip()[:600]}
        if body.art_negative:
            s["art"]["negative"] = body.art_negative.strip()[:600]
    if body.clear_avatar and not body.avatar:
        s["avatar"], s["player_name"], s["avatar_id"], s["avatar_image"] = {}, "", "", ""
    if body.avatar:
        sheet = {k: str(body.avatar.get(k, "")).strip()[:20000] for k in AVATAR_FIELDS if str(body.avatar.get(k, "")).strip()}
        if sheet:
            s["avatar"] = sheet
            s["player_name"] = sheet.get("name", "")
    if body.done:
        s["setup_done"] = True
    store.save_story(s)
    return s


class AvatarCandIn(BaseModel):
    avatar: dict[str, str] = {}      # the form as it is now (unsaved edits count)
    count: int = 4
    fresh: bool = True               # false = add to the options already drawn


@app.post("/api/stories/{sid}/avatar-image/candidates")
async def avatar_candidates(sid: str, body: AvatarCandIn):
    """Draw several candidate player pictures (default 4) to choose from. Nothing is saved as the avatar until .../use with the chosen url."""
    s, cfg = _story(sid), store.load_config()
    av = {k: v.strip() for k, v in {**(s.get("avatar") or {}), **body.avatar}.items() if k in AVATAR_FIELDS and v.strip()}
    return _avatar_candidates_job("avatar", sid, store.PORTRAITS / sid / "_avatar_candidates", f"/portraits/{sid}/_avatar_candidates", s, cfg, av, body.count, body.fresh)


class AvatarUseIn(BaseModel):
    look: str = ""
    url: str = ""                    # the chosen option from .../candidates


@app.post("/api/stories/{sid}/avatar-image/use")
def use_avatar_candidate(sid: str, body: AvatarUseIn):
    s = _story(sid)
    if not body.url.split("?")[0].startswith(f"/portraits/{sid}/_avatar_candidates/"):
        raise HTTPException(404, "That is not one of this story's avatar options")
    cand = _portrait_file(body.url)
    if not cand:
        raise HTTPException(404, "That option is gone. Draw new ones.")
    data, ext = cand.read_bytes(), cand.suffix.lstrip(".")
    for old in (store.PORTRAITS / sid).glob("avatar.*"):
        old.unlink()
    (store.PORTRAITS / sid / f"avatar.{ext}").write_bytes(data)
    s["avatar_image"] = f"/portraits/{sid}/avatar.{ext}?v={int(time.time())}"
    _set_player_portrait(s, data, ext, body.look)
    cand.unlink(missing_ok=True)
    shutil.rmtree(store.PORTRAITS / sid / "_avatar_candidates", ignore_errors=True)
    store.save_story(s)
    _auto_animate(sid, s["avatar_image"], replace=True)
    return s


@app.delete("/api/stories/{sid}/avatar-image")
def delete_avatar_image(sid: str):
    s = _story(sid)
    for old in (store.PORTRAITS / sid).glob("avatar.*"):
        old.unlink()
    s["avatar_image"] = ""
    store.save_story(s)
    return s


# ---------------- images: art direction, cast & mood portraits, illustrations ----------------
class ArtIn(BaseModel):
    portrait_size: str = "medium"   # how big character portraits show in the story: small / medium / large
    setting: str | None = None          # the story's world as a picture-maker should see it (None = keep)
    portrait_shape: str = "landscape"   # shape of NEW character portraits: landscape (3:2 cards), portrait or square
    suggest: bool = True                # offer to create art for named characters that have none
    direction: str = ""
    negative: str = ""
    size: str = "portrait"
    auto: bool = False
    portraits: bool = True
    newchar: bool = False               # opt-in: the narrator flags new named characters (hidden tag) so art can be offered
    invent: bool = False                # opt-in: characters the story adds without a description get a made-up look (and personality and bio when empty)
    now_card: bool = False              # opt-in: the side panel shows who the player is talking to (picture, mood, clothing) in place of the avatar
    now_pic: str = "portrait"           # the card's picture: "portrait" (their saved picture for the mood) or "live" (a new picture each turn of what they are doing and wearing)
    dynamic_backdrop: bool = False      # opt-in (with auto_backdrop): dramatic moments (alarm, fire, battle...) get their own variant of the background
    auto_backdrop: bool = False         # opt-in: the helper model changes the screen backdrop to match where the scene is
    scene_often: bool = False           # opt-in: the narrator adds a scene picture to most replies (Places pictures cover routine room-to-room moves)
    scene_display: str = "normal"       # how big scene pictures are shown in the story: "normal", "large" or "full" (the whole width)
    scene_scale: str = "normal"         # local ComfyUI only: draw scene pictures on a bigger canvas ("large" 1.25x, "xl" 1.5x)
    scene_gap: int = 1                  # fewest replies between scene pictures: 1 = no limit, 3 = at most one every third reply
    scene_where: str = "reply"          # where scene pictures show: "reply" (under the reply), "banner_top" / "banner_bottom" (a wide strip above / below the narration) or "panel" (the side panel's right-now card)
    extended_moods: bool = False        # opt-in: new characters get the extended set of mood pictures by default, and the narrator is reminded each turn (after the first) to use the full range
    scene_nsfw_auto: bool = True        # adult stories: a scene picture of an erotic moment is drawn with the adult picture maker / adult wording automatically
    now_nsfw_auto: bool = True          # the same for the side panel's "Right now" card picture
    now_free: bool = False              # the "right now" card is filled from the narrator's portrait tags only (who and their mood): no AI call
    scene_template: bool = False        # a scene picture's prompt is built from the reply's tags, place and text instead of asking the AI
    action_moods: bool = True           # the narrator prefers the action mood pictures in fights, chases and (adult stories) intimate scenes
    outfits: bool = False               # opt-in: characters can have outfits, and each picture can have a version in each outfit
    exact_moods: bool = False           # opt-in: the narrator names the exact mood and only uses a listed one when it is an exact match (more "draw this mood" offers)


class CastMember(BaseModel):
    name: str
    appearance: str = ""
    bio: str | None = None   # None = keep what is saved
    slug: str | None = None  # keeps a character's pictures when you rename them
    personality: str | None = None
    author: bool | None = None   # tell the narrator about this character (bio + personality)
    aka: str | None = None       # other names the story uses for them, comma separated (None = keep what is saved)
    address: str | None = None   # who may use which name for them (sent to the narrator every turn when filled in)
    species: str | None = None   # "" or "human" = human; anything else is a species with its own reference picture and maker (None = keep what is saved)
    maker: str | None = None     # this character's own picture maker: "" = the story's, "flux" = FLUX.2 klein (reference pictures), "ckpt:<name>" = a ComfyUI checkpoint
    face: str | None = None      # the face in words (kept identical and put first in every picture prompt, so makers without reference pictures draw the same face)
    face_lora: str | None = None          # this character's own face LoRA (a file in ComfyUI's loras folder), used whenever ComfyUI draws them
    face_lora_strength: float | None = None
    face_trigger: str | None = None       # the LoRA's trigger word(s), put first in the prompt


class CastIn(BaseModel):
    cast: list[CastMember]


FACE_SYSTEM = ("You describe the face of the person in the picture so that an image model that cannot see it can draw the same face again. "
               "Write ONE paragraph of plain words, 40 to 70 words: face shape, jaw and chin, eye shape and colour, eyebrows, nose, lips, skin tone, hair colour, length and style (and fringe), and any lasting mark (mole, freckles, dimples). "
               "Use specific words, not 'beautiful' or 'pretty'. Leave out expression, clothes, jewellery, background, lighting and the picture's style. Say nothing about age beyond 'adult'. Never comment on who the person is or on what you can or cannot tell from the picture: start straight with the description, and output the description only.")


@app.post("/api/stories/{sid}/cast/{slug}/describe-face")
async def describe_face(sid: str, slug: str):
    """Write a description of this character's face from their own normal picture, using the story's helper model if it can see pictures. Nothing is saved: the page puts it in the Face box."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    ms = ch.get("moods") or {}
    url = next((ms[m] for m in ("normal 1", "default", "normal", "neutral", "smile") if ms.get(m)), "")
    if not url:       # any ordinary face picture
        url = next((u for m, u in ms.items() if not moods.is_nsfw(cfg, m) and not _is_action(m)), "")
    f = _portrait_file(url)
    if not f:
        raise HTTPException(400, f"{ch['name']} has no ordinary picture to read the face from yet. Draw or upload one first.")
    try:
        from PIL import Image
        im = Image.open(f).convert("RGB")
        w, h = im.size
        if h > w * 0.9:        # a portrait: the face is in the upper part
            im = im.crop((int(w * 0.1), 0, int(w * 0.9), int(h * 0.55)))
        im.thumbnail((896, 896))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        b64 = base64.b64encode(buf.getvalue()).decode()
    except Exception:
        raise HTTPException(400, "That picture could not be read.")
    prov, model = _role(cfg, s, "recaps", "face")
    try:
        out = await providers.complete(prov, model, FACE_SYSTEM, [{"role": "user", "content": f"Describe the face of {ch['name']}.", "pics": [("image/jpeg", b64)]}],
                                       temperature=0.2, max_tokens=300, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    except Exception as e:
        raise HTTPException(502, f"{model} could not read the picture ({e}). Pick a helper model that can see pictures (Claude, Gemini, ChatGPT or Grok) under ⚙ Settings → AI models → Recaps & helpers.")
    out = " ".join(out.split()).strip(' "')
    sents = re.split(r"(?<=[.!?])\s+", out)
    while len(sents) > 1 and re.search(r"\b(can't|cannot|can not|unable|identify|name of)\b", sents[0], re.I):      # a model's disclaimer about not knowing who it is
        sents.pop(0)
    out = re.sub(r"^[^:.]{0,90}\b(describe|description)\b[^:.]{0,60}:\s*", "", " ".join(sents), flags=re.I)      # "What I can do is describe the face: ..."
    out = out[:1].upper() + out[1:]
    if not out:
        raise HTTPException(502, f"{model} sent nothing back. Pick a helper model that can see pictures under ⚙ Settings → AI models → Recaps & helpers.")
    return {"face": out[:600]}


class GenPortraitIn(BaseModel):
    mood: str = "default"
    provider: str | None = None
    prompt: str | None = None      # draw from exactly these words (the player edited the picture's prompt)
    negative: str | None = None
    outfit: str = ""                # draw this picture in one of the character's outfits (a version kept beside the usual one)
    place: str = ""                 # draw this picture at one of the story's places (a version kept beside the usual one)


class IllustrateIn(BaseModel):
    turn: int | None = None            # which reply (default: the latest)
    shape: str | None = None           # reframe: draw this one as "portrait", "landscape", "square" or "wide" instead of the story's usual scene shape
    scene: str | None = None           # override the scene description
    characters: list[str] | None = None
    provider: str | None = None


_WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "x"
    return s + "-x" if s in _WIN_RESERVED else s   # Windows cannot make a folder or file named CON, NUL, AUX...


def _img_provider(cfg: dict, override: str | None = None, s: dict | None = None) -> dict:
    chosen = ((s or {}).get("models") or {}).get("images") or {}
    pid = override or chosen.get("provider") or cfg.get("image_active")
    usage.set_ctx((s or {}).get("id"), "pictures")
    prov = next((p for p in cfg.get("image_providers", []) if p["id"] == pid), None)
    if not prov:
        raise HTTPException(400, "No image maker is selected. Choose one with the picture drop-down at the top of the story, or under 🖼 Art → Picture makers.")
    if chosen.get("model") and pid == chosen.get("provider") and not override:
        prov = {**prov, "model": chosen["model"]}   # this story's picture model (an online model name or a ComfyUI checkpoint)
    if prov.get("type") == "comfyui" and _is_flux_model(prov.get("model", "")):
        return {**_flux_provider(cfg, s, prov["model"]), "id": prov["id"]}   # FLUX.2 chosen as the main maker: it needs the FLUX workflow, not the checkpoint one
    return prov


def _is_flux_model(name: str) -> bool:
    from . import catalog
    return name in catalog.UNETS or bool(catalog.diffusion_kind(name))


_WF_FILES = {"flux2": "comfyui-flux2-klein.json", "chroma": "comfyui-chroma.json", "qwen": "comfyui-qwen-image.json", "anima": "comfyui-anima.json", "krea2": "comfyui-krea2.json", "zimage": "comfyui-z-image-turbo.json"}
_WF_WANT = {"flux2": (r"qwen[_-]?3", r"flux2.*vae|flux.?2"), "chroma": (r"t5xxl", r"^ae\.|flux.*ae|(^|[_-])ae[_.]"), "qwen": (r"qwen.*2\.?5.*vl", r"qwen.*vae"), "anima": (r"qwen[_-]?3[_-]?0?6b", r"qwen.*vae"), "krea2": (r"qwen3vl.*4b", r"qwen.*vae"), "zimage": (r"^qwen_3_4b(?!.*vl)", r"^ae\.|flux.*ae|(^|[_-])ae[_.]")}


def _stock_workflow(model: str, plain_flux: bool = True) -> str:
    """The built-in workflow that suits this model, with the text-encoder and VAE file names ComfyUI actually has filled in:
    Chroma and Qwen-Image have their own, FLUX.2 uses the klein one, an ordinary checkpoint the plain starter. Qwen-Image Lightning gets its few-step settings."""
    from . import catalog
    kind = catalog.diffusion_kind(model) if (model in catalog.UNETS or catalog.diffusion_kind(model)) else ""
    if not kind:
        return json.dumps(images.STARTER_WORKFLOW, indent=2)
    wf = json.loads((ROOT / "workflows" / ("comfyui-krea2-turbo.json" if kind == "krea2" and re.search(r"turbo", model, re.IGNORECASE) else _WF_FILES[kind])).read_text(encoding="utf-8"))    # Krea 2 Turbo (distilled): 8 steps, CFG 1, no negative prompt (the 28-step CFG 4 workflow made them take minutes)
    want = _WF_WANT[kind]
    if kind == "flux2" and "9b" in model.lower():
        want = (r"qwen[_-]?3.*8b", want[1])
    for n in wf.values():
        inp = n.get("inputs", {}) if isinstance(n, dict) else {}
        for cls, field, pool, pat in (("CLIPLoader", "clip_name", "clips", want[0]), ("VAELoader", "vae_name", "vaes", want[1])):
            have = catalog.FILES.get(pool) or []
            if n.get("class_type") == cls and have and (inp.get(field) not in have or not re.search(pat, inp.get(field) or "", re.IGNORECASE)):
                m = [f for f in have if re.search(pat, f, re.IGNORECASE)]
                if m:
                    inp[field] = m[0]
        if kind == "qwen" and n.get("class_type") == "KSampler" and re.search(r"light|4.?step|8.?step", model, re.IGNORECASE):
            inp["steps"] = 8 if re.search(r"8.?step", model, re.IGNORECASE) else 4
            inp["cfg"] = 1.0
    return json.dumps(wf, indent=2)


def _klein_encoder(wf_text: str, model: str) -> str:
    """FLUX.2 klein 9B needs the Qwen3 8B text encoder; 4B needs the 4B one (the stock workflows name the 4B). A wrong one fails in ComfyUI with 'mat1 and mat2 shapes cannot be multiplied'."""
    from . import catalog
    big = "9b" in model.lower()
    have = catalog.FILES.get("clips") or []
    pick = next((f for f in have if re.search(r"qwen[_-]?3.*8b" if big else r"qwen[_-]?3[_-]?4b", f, re.IGNORECASE) and "vl" not in f.lower()), None)
    if not pick and not have:        # ComfyUI's file list is not loaded yet: use the usual file names
        pick = "qwen_3_8b_fp8mixed.safetensors" if big else "qwen_3_4b.safetensors"
    if not pick:
        return wf_text
    try:
        wf = json.loads(wf_text)
    except ValueError:
        return wf_text
    for n in wf.values():
        if isinstance(n, dict) and n.get("class_type") == "CLIPLoader" and str((n.get("inputs") or {}).get("type")) == "flux2":
            n["inputs"]["clip_name"] = pick
    return json.dumps(wf, indent=2)


def _bg_provider(cfg: dict, s: dict | None = None) -> dict:
    """The picture maker for backgrounds and places. By default the same one as everything else; with "separate backdrop maker" on (Settings -> Pictures),
    a local ComfyUI model such as FLUX.2 klein (it uses the same ComfyUI as the picture maker below, with its own model and workflow)."""
    bg = cfg.get("image_bg") or {}
    if not bg.get("on"):
        return _img_provider(cfg, None, s)
    comfy = next((p for p in cfg.get("image_providers", []) if p.get("type") == "comfyui"), None)
    if not comfy:
        raise HTTPException(400, "The separate backdrop maker needs ComfyUI (🖼 Art → Picture makers → Picture services → Local).")
    workflow = (bg.get("workflow") or "").strip() or _stock_workflow(bg.get("model") or "flux-2-klein-4b-fp8.safetensors")   # empty = the one that suits the chosen model
    usage.set_ctx((s or {}).get("id"), "pictures")
    return {**comfy, "id": "comfyui-bg", "model": bg.get("model") or "flux-2-klein-4b-fp8.safetensors", "workflow": workflow, "workflow_ref": "",
            "prompt_style": "natural", "ref_mode": "characters", "extra_positive": "", "extra_negative": "", "model_tweaks": {}}


# ---------------- species and per-character picture makers ----------------
SPECIES_REF_MP = 0.03          # a species reference is shown to FLUX at this size (megapixels): only its broad look carries over
_model_ctx: contextvars.ContextVar = contextvars.ContextVar("pic_model", default="")


def _is_human(name: str | None) -> bool:
    return (name or "").strip().lower() in ("", "human", "humans", "person")


def _species_entry(s: dict, name: str | None) -> dict | None:
    return None if _is_human(name) else (s.get("species") or {}).get((name or "").strip().lower())


def _full_appearance(s: dict, ch: dict, action: bool = False) -> str:
    """The character's looks plus what is true of their whole species (so every member of it is drawn with the same traits)."""
    sp = _species_entry(s, ch.get("species"))
    look = (ch.get("appearance") or "").strip()
    face = (ch.get("face") or "").strip()
    if (ch.get("face_lora") or "").strip() and (ch.get("face_trigger") or "").strip():      # the face LoRA's trigger word comes first
        face = f"{ch['face_trigger'].strip()}, {face}" if face else ch["face_trigger"].strip()
    spl = (s.get("species") or {}).get("human") if _is_human(ch.get("species")) else sp
    if spl and (spl.get("lora") or "").strip() and (spl.get("lora_trigger") or "").strip():     # the species LoRA's trigger word comes first
        face = f"{spl['lora_trigger'].strip()}, {face}" if face else spl["lora_trigger"].strip()
    if face:        # the face in words comes first and is worded the same in every picture
        look = f"{face.rstrip('.')}. {look}".strip()
    out = f"{look} Species traits ({sp.get('name', ch.get('species'))}): {sp['description'].strip()}" if sp and (sp.get("description") or "").strip() else look
    if ch.get("_nostyle"):          # a species reference redraw builds its own palette, clothing and gender wording
        return out
    return out + _species_style(spl if _is_human(ch.get("species")) else sp, action)     # (humans use the story's Human entry)


_FIGHT_RE = re.compile(r"\b(fight\w*|combat|battle\w*|attack\w*|strik\w*|lung\w*|shoot\w*|firing|charg\w*|ambush\w*|skirmish\w*|brawl\w*|clash\w*|slash\w*|duel\w*|assault\w*)\b", re.IGNORECASE)


GENDER_CHOICES = {      # species gender -> (what the prompt says, the subject tag, extra tags)
    "female": ("All members of this species are female: draw this character as a woman or girl.", "1girl", ["female"]),
    "male": ("All members of this species are male: draw this character as a man or boy.", "1boy", ["male"]),
    "hermaphrodite": ("All members of this species are hermaphrodites: draw this character androgynous, with both male and female traits.", "1other", ["hermaphrodite", "androgynous"]),
    "unisex": ("This species has no male or female distinction: draw this character gender-neutral and androgynous.", "1other", ["androgynous", "gender-neutral"]),
    "other": ("", "1other", []),
}


def _gender_text(sp: dict | None) -> str:
    g = (sp or {}).get("gender") or ""
    if g not in GENDER_CHOICES:
        return ""
    note = " ".join(str((sp or {}).get("gender_note") or "").split()).strip().rstrip(".")
    if g == "other":
        return f"Gender of this species: {note}." if note else ""
    return GENDER_CHOICES[g][0] + (f" ({note})" if note else "")


def _gender_tags(s: dict, ch: dict, tags: str) -> str:
    """Tag-style prompts: the species' gender decides the subject tag (1girl, 1boy, 1other) and adds its tags; tags that say the opposite are dropped."""
    sp = ch.get("_gender") if "_gender" in ch else (((s.get("species") or {}).get("human") if _is_human(ch.get("species")) else _species_entry(s, ch.get("species"))) or {})
    g = (sp or {}).get("gender") or ""
    if g not in GENDER_CHOICES:
        return tags
    _, subject, extra = GENDER_CHOICES[g]
    if g == "other":
        extra = [t.strip() for t in re.split(r"[,\n]", str((sp or {}).get("gender_note") or "")) if t.strip()][:6]
    fem, mal = r"\b(female|woman|girl|1girl|2girls|feminine)\b", r"\b(male|man|boy|1boy|2boys|masculine)\b"
    drop = [mal] if g == "female" else [fem] if g == "male" else [fem, mal]             # tags that say a different gender than the species has
    keep = [t.strip() for t in tags.split(",") if t.strip() and not _SUBJECT_TAG.match(t.strip()) and not any(re.search(d, t, re.IGNORECASE) for d in drop)]
    seen, out = set(), []
    for t in [subject, *extra, *keep]:
        if t.lower() not in seen:
            seen.add(t.lower()); out.append(t)
    return ", ".join(out)


def _species_style(sp: dict | None, action: bool = False) -> str:
    """The species' own colour palette and clothing style, worded for a picture prompt (empty when it has neither). In an action picture (a fight) the species' combat
    clothing, when it has one, is worn instead of its everyday clothing style."""
    bits = []
    if sp and (sp.get("palette") or "").strip():
        bits.append(f"Colour palette: {sp['palette'].strip().rstrip('.')}.")
    if action and sp and (sp.get("combat") or "").strip():
        bits.append(f"Clothing (fighting gear: worn in this picture instead of everyday clothes): {sp['combat'].strip().rstrip('.')}.")
    elif sp and (sp.get("clothing") or "").strip():
        bits.append(f"Clothing style: {sp['clothing'].strip().rstrip('.')}.")
    if (g := _gender_text(sp)):
        bits.append(g)
    return (" " + " ".join(bits)) if bits else ""


def _species_negative(s: dict, chars: list[dict]) -> str:
    """The negative words of the species of the characters in a picture. Only when they are all one species: a mixed picture would ban things another one needs."""
    keys = {(c.get("species") or "").strip().lower() or "human" for c in chars}
    if len(keys) != 1:
        return ""
    sp = (s.get("species") or {}).get(next(iter(keys)))
    return ((sp or {}).get("negative") or "").strip()


def _model_family(name: str) -> str:
    n = (name or "").lower()
    if "pony" in n:
        return "pony"
    if re.search(r"anim|illustri|noob|waifu|anything|counterfeit|meina|hassaku|danbooru|cartoon|toon", n):
        return "anime"
    return "real"


def _is_anima(name: str) -> bool:
    """An Anima-family model (Anima and models made from it): Danbooru tags with Anima's own quality, rating and negative words, and a text encoder that also reads a short sentence."""
    if re.search(r"anima(?!gine)", name or "", re.IGNORECASE):
        return True
    from . import catalog
    return bool(name) and catalog.diffusion_kind(name) == "anima"      # a finetune with another name: told from the file's own layers


def _face_ref_plan(prov: dict, ch: dict, mood: str, bare: bool, head: bool) -> dict | None:
    """Whether this portrait copies the face from "normal 1" with the Anima reference adapter (the "Keep the same face" switch). Only clothed portraits drawn by an Anima model;
    never "normal 1" itself, adult pictures or an adult picture maker. head = only the head is given, because the clothes must differ from "normal 1" (an outfit, combat clothing)."""
    first = (ch.get("moods") or {}).get("normal 1")
    if not (prov.get("anima_ref") and prov.get("type") == "comfyui" and _is_anima(prov.get("model", ""))) or bare or prov.get("nsfw_maker") or prov.get("_explicit_main"):
        return None
    if mood == "normal 1" or not first or not _portrait_file(first):
        return None
    return {"url": first, "crop": "head" if head else "full"}


def _many_people(prompt: str) -> bool:
    """Does a tag prompt ask for more than one person ("2girls", "1girl, 1boy", "multiple girls")? A face reference would then be pasted onto the wrong people."""
    if re.search(r"\bmultiple[ _](?:girls|boys|others|people)\b", prompt or "", re.IGNORECASE):
        return True
    seen = {(n, kind.lower()) for n, kind in re.findall(r"(?<![\w.])(\d)\+?[ _]?(girl|boy|other)s?\b", prompt or "", re.IGNORECASE)}      # a tag repeated twice counts once
    return sum(int(n) for n, _ in seen) > 1


def _one_person_face_ref(s: dict, cfg: dict, prov: dict, ch: dict, prompt: str, bare: bool, words: str, scene: str) -> dict | None:
    """The "Keep the same face" switch for a scene or Right now picture that shows one character: the head cut from "normal 1" as {"data", "used"}, or None.
    Only the head, because the clothes in these pictures come from the story. Never for a picture the app treats as adult, undressed or sensual, also when the
    adult picture switch for scenes or Right now is off (bare covers the adult moment and the character's own body pictures; the words are checked here)."""
    if s.get("nsfw") and (_is_explicit(words, cfg) or len(SENSUAL_RE.findall(words)) >= 3 or _body_kind(scene, scene, _SCENE_NUDE_RE)):
        bare = True
    plan = _face_ref_plan(prov, ch, "", bare, True)
    if not plan or _many_people(prompt):
        return None
    try:
        return {"data": images.head_crop(_portrait_file(plan["url"]).read_bytes(), ch.get("face_crop") or images.HEAD_CROP), "used": False}
    except Exception:
        return None          # an unreadable portrait: the picture is drawn as before


def _flux_provider(cfg: dict, s: dict | None = None, model: str | None = None) -> dict:
    """FLUX.2 klein through ComfyUI, with room for two reference pictures (it keeps a character steady and can copy a whole species' look)."""
    comfy = next((p for p in cfg.get("image_providers", []) if p.get("type") == "comfyui"), None)
    if not comfy:
        raise HTTPException(400, "A FLUX picture maker needs ComfyUI under 🖼 Art → Picture makers.")
    bg = cfg.get("image_bg") or {}
    model = model or bg.get("model") or "flux-2-klein-4b-fp8.safetensors"
    from . import catalog
    if catalog.diffusion_kind(model) in ("chroma", "qwen", "anima", "krea2", "zimage"):   # Chroma, Qwen-Image, Anima, Krea 2 and Z-Image: their own workflows (text encoder, negative prompt); no reference pictures
        cw = _stock_workflow(model)
        lt0 = ((comfy.get("model_tweaks") or {}).get(model) or {}).get("loras") or ""
        if _is_anima(model):      # Anima: Danbooru tags (with its own quality and rating words) plus the style words and LoRAs chosen for this model; no reference pictures
            mt = {k: v for k, v in ((comfy.get("model_tweaks") or {}).get(model) or {}).items() if k in ("loras", "extra_positive", "extra_negative", "prompt_style")}
            return {**comfy, "id": "comfyui-flux", "model": model, "workflow": cw, "workflow_ref": "", "prompt_style": mt.get("prompt_style") or "tags", "prompt_style_model": model,
                    "extra_positive": "", "extra_negative": "", "model_tweaks": {model: mt}, "ref_mode": "none"}
        if catalog.diffusion_kind(model) == "chroma" and re.search(r"flash|turbo|lightning|hyper", lt0, re.IGNORECASE):     # a speed LoRA (Chroma Flash) is on: it needs the few-step Heun settings (8 steps, cfg 1) it was made for; the negative prompt is not used at cfg 1
            wf = json.loads(cw)
            for n in wf.values():
                if n.get("class_type") == "KSampler":
                    n["inputs"].update(steps=8, cfg=1.0, sampler_name="heun")
            cw = json.dumps(wf, indent=2)
        return {**comfy, "id": "comfyui-flux", "model": model, "workflow": cw, "workflow_ref": "", "prompt_style": "natural", "extra_positive": "",
                "extra_negative": "", "model_tweaks": {model: {"loras": lt}} if (lt := ((comfy.get("model_tweaks") or {}).get(model) or {}).get("loras")) else {}, "ref_mode": "none"}
    plain = ((bg.get("workflow") or "").strip() if bg.get("model") == model else "") or (ROOT / "workflows" / "comfyui-flux2-klein.json").read_text(encoding="utf-8")
    ref = (ROOT / "workflows" / "comfyui-flux2-klein-ref.json").read_text(encoding="utf-8")
    plain, ref = _klein_encoder(plain, model), _klein_encoder(ref, model)
    return {**comfy, "id": "comfyui-flux", "model": model, "workflow": plain, "workflow_ref": ref, "prompt_style": "natural", "extra_positive": "", "extra_negative": "",
            "model_tweaks": {model: {"loras": lt}} if (lt := ((comfy.get("model_tweaks") or {}).get(model) or {}).get("loras")) else {}, "ref_mode": "characters"}   # only the LoRAs chosen for this model carry over


def _add_lora(prov: dict, name: str, strength, trigger: str | None = None) -> dict:
    """Add one LoRA (file name, strength and trigger words) to the LoRAs ComfyUI draws with. Only ComfyUI uses LoRAs; adding the same file twice does nothing.
    The trigger words are the ones the player wrote for it, else what the LoRA file itself says (a character's or species' LoRA only works with them in the prompt)."""
    from . import catalog
    name = (name or "").strip()
    if not name or prov.get("type") != "comfyui":
        return prov
    m = prov.get("model", "")
    tw = (prov.get("model_tweaks") or {}).get(m) or {}
    have = tw.get("loras") or ""
    if any(re.split(r"[@|]", ln)[0].strip() == name for ln in have.splitlines()):
        return prov
    try:
        st = float(strength or 1.0)
    except (TypeError, ValueError):
        st = 1.0
    trig = " ".join(str(trigger or "").split()) or catalog.lora_triggers(name).get("trigger", "")
    line = f"{name} @ {st:g}" + (f" | {trig}" if trig else " | none")
    return {**prov, "model_tweaks": {**(prov.get("model_tweaks") or {}), m: {**tw, "loras": (have.strip() + "\n" if have.strip() else "") + line}}}


def _with_face_lora(prov: dict, ch: dict | None) -> dict:
    """Add this character's own face LoRA (🖼 Images tab → Face LoRA) to the LoRAs ComfyUI draws with. Safe to call twice."""
    return _add_lora(prov, (ch or {}).get("face_lora"), (ch or {}).get("face_lora_strength"), (ch or {}).get("face_trigger"))


def _with_species_lora(prov: dict, s: dict | None, ch: dict | None) -> dict:
    """Add the LoRA chosen for this character's species (🖼 Art → Species & makers), so every member is drawn with it. Safe to call twice."""
    s = s or {}
    sp = (s.get("species") or {}).get("human") if _is_human((ch or {}).get("species")) else _species_entry(s, (ch or {}).get("species"))      # humans can have a "Human" entry too
    return _add_lora(prov, (sp or {}).get("lora"), (sp or {}).get("lora_strength"), (sp or {}).get("lora_trigger")) if sp else prov


def _maker_spec(s: dict, ch: dict) -> str:
    """This character's picture maker: their own choice, else their species', else the story's ("")."""
    sp = (s.get("species") or {}).get("human") if _is_human(ch.get("species")) else _species_entry(s, ch.get("species"))   # humans can have a default maker too (a "Human" entry)
    return (ch.get("maker") or "").strip() or ((sp or {}).get("maker") or "").strip()


def _maker_provider(cfg: dict, s: dict, ch: dict | None, override: str | None = None) -> dict:
    """The picture provider for one character. "" = the story's own maker; "flux" = FLUX.2 klein with reference pictures; "ckpt:<name>" = another ComfyUI checkpoint
    (text prompts only, no face reference: right for a species the face model was never trained on)."""
    base = _img_provider(cfg, override, s)
    spec = "" if override else _maker_spec(s, ch or {})
    if spec.startswith("model:") and spec.count(":") >= 2:       # any picture maker the app knows: "model:<service id>:<model name>" (online services and every ComfyUI model)
        _, pid, name = spec.split(":", 2)
        raw = next((p for p in cfg.get("image_providers", []) if p.get("id") == pid), None)
        if not raw:
            prov = base
        elif raw.get("type") == "comfyui" and _is_flux_model(name):
            prov = {**_flux_provider(cfg, s, name), "id": raw["id"]}
        elif raw.get("type") == "comfyui":
            prov = {**raw, "model": name, "workflow_ref": "", "prompt_style": _remembered_style(raw, name) or ("natural" if _model_family(name) == "real" else "tags")}
        else:
            prov = {**raw, "model": name}
    elif spec == "flux":
        prov = _flux_provider(cfg, s)
    elif spec.startswith("ckpt:") and base.get("type") == "comfyui":
        name = spec[5:]
        raw = next((p for p in cfg.get("image_providers", []) if p.get("id") == base.get("id")), base)   # the checkpoint workflow, even when the story itself draws with FLUX
        prov = {**raw, "model": name, "workflow_ref": "", "prompt_style": _remembered_style(raw, name) or ("natural" if _model_family(name) == "real" else "tags")}
    else:
        prov = base
    _model_ctx.set(prov.get("model", ""))
    return _with_face_lora(_with_species_lora(prov, s, ch), ch)


def _tag_quality() -> tuple[str, str]:
    """(quality tags, extra negative tags) for the checkpoint being drawn with: Pony models are trained on score tags."""
    if _model_family(_model_ctx.get()) == "pony":
        return "score_9, score_8_up, score_7_up", "score_6, score_5, score_4"
    if _is_anima(_model_ctx.get()):
        return ANIMA_QUALITY, ANIMA_NEGATIVE
    return TAG_QUALITY, ""


def _copy_species_reference(s: dict, ch: dict, url: str) -> str:
    """Keep a copy of a character's picture as the reference picture of their species (it survives that character being removed)."""
    f = _portrait_file(url)
    if not f:
        return ""
    folder = store.PORTRAITS / s["id"] / "species"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{_slug(ch.get('species') or 'species')}-{int(time.time() * 1000)}{f.suffix}"
    shutil.copyfile(f, dest)
    return f"/portraits/{s['id']}/species/{dest.name}"


def _note_species_reference(s: dict, ch: dict, mood: str) -> None:
    """The first picture of a new species (its "normal 1" or default) becomes that species' reference for everyone drawn after."""
    name = (ch.get("species") or "").strip()
    if _is_human(name) or mood not in ("normal 1", "default", "normal"):
        return
    sp = (s.setdefault("species", {})).setdefault(name.lower(), {"name": name, "description": "", "maker": "", "reference_url": "", "from": ""})
    url = (ch.get("moods") or {}).get(mood)
    if url and not sp.get("reference_url"):
        ref = _copy_species_reference(s, ch, url)
        if ref:
            sp["reference_url"], sp["from"] = ref, ch.get("slug", "")


SPECIES_SLOTS = ("main", "male", "female", "daily", "combat")      # a species keeps several reference pictures: its main one (`reference_url`) and `refs` = {male, female, daily, combat}
_FEM_WORDS = re.compile(r"\b(she|her|hers|herself|woman|women|girl|female|lady|mother|daughter|sister|queen|princess|wife|girlfriend|maiden|matron|goddess|heroine|1girl)\b", re.IGNORECASE)
_MAL_WORDS = re.compile(r"\b(he|him|his|himself|man|men|boy|male|lord|father|son|brother|king|prince|husband|boyfriend|gentleman|god|hero|1boy)\b", re.IGNORECASE)


def _char_sex(ch: dict) -> str:
    """"female", "male" or "" (cannot tell): guessed from the words of the character's description, bio and personality."""
    text = " ".join(str(ch.get(k) or "") for k in ("appearance", "bio", "personality", "tags"))[:1500]
    f, m = len(_FEM_WORDS.findall(text)), len(_MAL_WORDS.findall(text))
    return "female" if f > m else "male" if m > f else ""


def _ref_get(sp: dict | None, slot: str) -> str:
    if not sp:
        return ""
    return (sp.get("reference_url") or "") if slot == "main" else ((sp.get("refs") or {}).get(slot) or "")


def _ref_put(sp: dict, slot: str, url: str, frm: str = "") -> None:
    """Set one of a species' reference pictures (an empty url clears it). The file that was there is deleted."""
    if slot not in SPECIES_SLOTS:
        raise HTTPException(400, "Unknown reference slot.")
    if (old := _portrait_file(_ref_get(sp, slot))) and _ref_get(sp, slot) != url:
        old.unlink(missing_ok=True)
    if slot == "main":
        sp["reference_url"], sp["from"] = url, (frm if url else "")
    else:
        refs = dict(sp.get("refs") or {})
        if url:
            refs[slot] = url
        else:
            refs.pop(slot, None)
        sp["refs"] = refs


def _ref_files(sp: dict | None) -> list[str]:
    return [u for u in [_ref_get(sp, k) for k in SPECIES_SLOTS] if u]


def _species_ref_plan(s: dict, ch: dict, action: bool = False) -> tuple[list[str], str]:
    """The reference pictures a character of this species without pictures of their own is drawn from, and what the second one shows ("everyday", "fighting" or "").
    First the picture of their sex (a species of one sex has just its main picture), then the clothing picture: the combat one for an action picture, else the daily one."""
    sp = _species_entry(s, ch.get("species"))
    if not sp:
        return [], ""
    g, sex = sp.get("gender") or "", _char_sex(ch)
    refs = sp.get("refs") or {}
    first = ""
    if g in ("female", "male"):
        first = refs.get(g) or sp.get("reference_url") or ""
    elif not g:
        first = (refs.get(sex) if sex else "") or sp.get("reference_url") or ""
        if not first and sex:        # only the other sex has a picture: still shows the species' skin, ears, crests, build
            first = refs.get("female") or refs.get("male") or ""
        elif not first:
            first = refs.get("female") or refs.get("male") or ""
    else:
        first = sp.get("reference_url") or ""
    cl_kind = "fighting" if action else "everyday"
    cl = refs.get("combat" if action else "daily") or ""
    out = [u for u in (first, cl) if u]
    return out, (cl_kind if cl and len(out) == 2 else "")


def _species_ref_urls(s: dict, ch: dict, action: bool = False) -> list[str]:
    return _species_ref_plan(s, ch, action)[0]


def _local_file(url: str, root: Path, prefix: str) -> Path | None:
    """Map one of our /portraits/... or /images/... URLs to a file, refusing anything outside its folder."""
    rel = url.split("?")[0]
    if not rel.startswith(prefix):
        return None
    f = (root / rel[len(prefix):]).resolve()
    return f if f.is_relative_to(root.resolve()) and f.is_file() else None


def _read_ref(url: str) -> tuple[bytes, str] | None:
    f = _local_file(url, store.PORTRAITS, "/portraits/")
    if not f:
        return None
    data = f.read_bytes()
    return data, images.sniff(data)[1]


def _delete_image_file(url: str) -> None:
    f = _local_file(url, store.IMAGES, "/images/")
    if f:
        f.unlink(missing_ok=True)


def _save_scene_image(sid: str, data: bytes, ext: str) -> str:
    folder = store.IMAGES / sid
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{int(time.time() * 1000)}.{ext}"
    (folder / name).write_bytes(data)
    return f"/images/{sid}/{name}"


def _store_mood(s: dict, ch: dict, mood: str, data: bytes, ext: str) -> str:
    """Save a picture as this character's `mood`. A picture already stored under that mood is kept as an alternate:
    every saved picture of a character is reference material that helps later pictures look like them."""
    mood = mood.strip().lower()
    folder = store.PORTRAITS / s["id"] / "chars" / ch["slug"]
    folder.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time() * 1000)
    while (folder / (name := f"{_slug(mood)}-{stamp}.{ext}")).exists():      # two saves in the same millisecond must not share a file
        stamp += 1
    (folder / name).write_bytes(data)
    moods = ch.setdefault("moods", {})
    previous = moods.get(mood)
    if previous:
        ch.setdefault("alts", {}).setdefault(mood, []).insert(0, previous)
    moods[mood] = url = f"/portraits/{s['id']}/chars/{ch['slug']}/{name}"
    if previous:
        _note_replaced(s, ch, "moods", "", mood, previous, url)
    _note_species_reference(s, ch, mood)
    tracker.apply_aliases(s)      # a generic side-panel label ("Innkeeper") becomes their name now that they have a picture
    return url


def _track_outfits(s: dict, text: str) -> None:
    """With outfits on: a picture tag like [[Name/smile @swimsuit]] means the narrator has them in that outfit now, so it becomes their "wearing now" (later pictures without an
    outfit keep it, and the narrator is told). The last tag for each character wins."""
    if not (s.get("art") or {}).get("outfits"):
        return
    for name, rest in re.findall(r"!\[\]\(portrait:([^)/\n]+)/([^)\n]+)\)", text):
        parts = [x.strip().lower() for x in rest.split("@")[1:]]
        low = name.strip().lower()
        ch = next((c for c in s.get("cast", []) if c["name"].lower() == low or c["name"].lower().split()[0] == low), None)
        if ch:
            for x in parts:
                if x in (ch.get("outfits") or {}):
                    ch["outfit"] = x


def _store_outfit_pic(s: dict, ch: dict, outfit: str, mood: str, data: bytes, ext: str) -> str:
    """Save a picture as the `mood` picture of one of the character's outfits (kept beside the usual picture, which stays as it is)."""
    return _store_variant_pic(s, ch, "outfit_pics", outfit, mood, data, ext)


def _store_variant_pic(s: dict, ch: dict, field: str, key: str, mood: str, data: bytes, ext: str) -> str:
    """Pictures kept beside the usual ones: field "outfit_pics" (key = outfit) or "place_pics" (key = place, or "place@outfit"). One picture per mood; a new one replaces the old."""
    mood = mood.strip().lower()
    folder = store.PORTRAITS / s["id"] / "chars" / ch["slug"]
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{_slug(key.replace('@', ' '))}-{_slug(mood)}-{int(time.time() * 1000)}.{ext}"
    (folder / name).write_bytes(data)
    pics = ch.setdefault(field, {}).setdefault(key, {})
    previous, item = pics.get(mood), None
    if previous:            # the picture being replaced goes to the picture bin, with its video
        item = picturebin.put(s["id"], ch, previous, {"field": field, "key": key, "mood": mood}, "replaced")
    pics[mood] = f"/portraits/{s['id']}/chars/{ch['slug']}/{name}"
    if item:
        _note_replaced(s, ch, field, key, mood, previous, pics[mood], item)
    return pics[mood]


def _portrait_file(url: str) -> Path | None:
    return _local_file(url, store.PORTRAITS, "/portraits/")


def _portrait_urls(ch: dict, hint: str | None = None, ext: bool = True) -> list[str]:
    """All of a character's saved pictures, best reference first: "normal 1" (the one the player picked, so it is always the
    first reference), the mood that fits, the default, other moods, alternates, then (ext=True) pictures borrowed from another story."""
    moods, alts = ch.get("moods") or {}, ch.get("alts") or {}
    out: list[str] = []
    def add(u):
        if u and u not in out:
            out.append(u)
    add(moods.get("normal 1"))
    add(moods.get("normal 2"))   # first variant drawn from it: a second view of the same face (only used where several references fit)
    if hint:
        add(moods.get(hint.strip().lower()))
    # Neutral pictures first: expressive ones (angry, combat, ...) carry their own lighting and colour, and using them as references
    # for later pictures makes the whole set drift. Identity is stable in the neutral ones.
    for name in ("default", "normal 1", "normal", "normal 2", "smile 1", "smile 2"):
        add(moods.get(name))
    for m in sorted(moods):
        add(moods[m])
    for m in sorted(alts):
        for u in alts[m]:
            add(u)
    if ext:
        for r in ch.get("ext_refs") or []:
            add(r.get("url"))
    return out


_NOW_NUDE_RE = re.compile(r"\b(nude|naked|unclothed|undressed|nothing(?! (?:but|except|other|more|else))(?: at all)?|no clothes|without (?:any )?clothes|in the nude|birthday suit|completely bare|stark naked)\b", re.IGNORECASE)
_NOW_UNDRESS_RE = re.compile(r"\b(undress\w*|disrob\w*|strip(?:s|ped|ping)?|(?:tak\w+|pull\w*|slip\w*|peel\w*|remov\w*|shed\w*|unbutton\w*|unzip\w*|unhook\w*)\b[^.;]{0,25}\b(?:clothes|clothing|dress|shirt|top|blouse|bra|skirt|pants|jeans|trousers|shorts|robe|gown|underwear|panties|lingerie|armou?r|uniform|jacket|coat|bikini|swimsuit|towel))\b", re.IGNORECASE)
_NOW_LINGERIE_RE = re.compile(r"\b(lingerie|underwear|undies|bra|panties|thong|g-?string|negligee|nightie|babydoll|corset|garter(?: belt)?|stockings)\b", re.IGNORECASE)


_SCENE_NUDE_RE = re.compile(r"\b(nude|naked|unclothed|undressed|no clothes|without (?:any )?clothes|in the nude|birthday suit|stark naked|(?:wearing|wears|wore) nothing|bare-skinned)\b", re.IGNORECASE)
_BODY_KINDS = ("nude", "undressing", "lingerie")


def _body_kind(wearing: str, doing: str = "", nude_re=None) -> str:
    """Which of the character's body pictures a description calls for: "nude", "undressing", "lingerie" or "" (none of them). Nude wins over undressing, which wins over lingerie."""
    wear, act = (wearing or "").strip(), (doing or "").strip()
    if (nude_re or _NOW_NUDE_RE).search(wear) or re.search(r"\b(nude|naked|unclothed|undressed)\b", act, re.IGNORECASE):
        return "nude"
    if _NOW_UNDRESS_RE.search(act) or _NOW_UNDRESS_RE.search(wear):
        return "undressing"
    if _NOW_LINGERIE_RE.search(wear) or _NOW_LINGERIE_RE.search(act):
        return "lingerie"
    return ""


def _body_pics(s: dict, cfg: dict, ch: dict, kind: str) -> list[str]:
    """The character's own pictures of that kind (nude, nude 2...); undressing keeps the worn outfit, so that outfit's version comes first when outfits are on."""
    if not kind:
        return []
    out: list[str] = []
    outfit = (ch.get("outfit") or "").strip().lower()
    if outfit and (s.get("art") or {}).get("outfits") and not moods.shows_body(cfg, kind):
        out += [u for k, u in sorted((ch.get("outfit_pics") or {}).get(outfit, {}).items()) if _mood_base(k) == kind and u]
    out += [u for k, u in sorted((ch.get("moods") or {}).items()) if _mood_base(k) == kind and u and u not in out]
    return out


def _now_body_refs(s: dict, cfg: dict, ch: dict, wearing: str, doing: str) -> list[str]:
    """For the "right now" picture of an adult story: when the card says the character is nude, undressing or in lingerie, the character's own picture of that
    (nude / undressing / lingerie) is the reference instead of "normal 1", so the everyday clothes of the usual pictures do not show up. Empty = no such
    picture (or the card says nothing like it): the usual references are used."""
    return _body_pics(s, cfg, ch, _body_kind(wearing, doing)) if s.get("nsfw") else []


def _scene_body_refs(s: dict, cfg: dict, ch: dict, name: str, scene: str, alone: bool, hint: str = "", turn_text: str = "") -> list[str]:
    """The same for a scene picture, per character: what the scene says about them (the sentences that name them, or the whole scene when they are the only one
    shown), else the picture type the scene description or the narrator's own picture tag gave them."""
    if not s.get("nsfw"):
        return []
    first = (name.split() or [""])[0]
    parts = [x for x in re.split(r"(?<=[.!?;])\s+", scene or "") if x.strip()]
    mine = " ".join(parts if alone else [x for x in parts if re.search(rf"\b{re.escape(first)}\b", x, re.IGNORECASE)]) if first else ""
    kind = _body_kind(mine, mine, _SCENE_NUDE_RE) if mine else ""
    if not kind and _mood_base(hint or "") in _BODY_KINDS:
        kind = _mood_base(hint)
    if not kind and first:
        tags = re.findall(rf"(?:portrait:|\[\[)\s*{re.escape(first)}[^/\]\)]*/\s*([a-z0-9 _-]+?)\s*(?:@|\]|\))", turn_text or "", re.IGNORECASE)
        if tags and _mood_base(tags[-1]) in _BODY_KINDS:
            kind = _mood_base(tags[-1])
    return _body_pics(s, cfg, ch, kind)


def _load_refs(urls: list[str], n: int, prov: dict | None = None) -> list[tuple[bytes, str]]:
    if prov and prov.get("ref_mode") == "none":      # a maker that cannot take reference pictures (Chroma, Qwen-Image): the prompt must not talk about references either
        return []
    refs = []
    for u in urls:
        r = _read_ref(u)
        if r:
            refs.append(r)
        if len(refs) >= n:
            break
    return refs


def _char(s: dict, slug: str) -> dict:
    ch = next((c for c in s.get("cast", []) if c["slug"] == slug), None)
    if not ch:
        raise HTTPException(404, "Character not found")
    return ch


@app.put("/api/stories/{sid}/art")
def update_art(sid: str, body: ArtIn):
    """Save the Art tab. Only the fields the page actually sent are changed, so a page opened before an update (which does not know the newer switches)
    can never switch them off by saving."""
    s = _story(sid)
    old, sent = dict(s.get("art") or {}), body.model_fields_set
    art = {**store.STORY_DEFAULTS["art"], **old}
    for k in sent:
        v = getattr(body, k)
        if k in ("direction", "negative"):
            art[k] = (v or "").strip()
        elif k == "size":
            art[k] = v if v in images.SHAPES else "portrait"
        elif k == "now_pic":
            art[k] = v if v in ("portrait", "live") else "portrait"
        elif k == "portrait_size":
            art[k] = v if v in ("small", "medium", "large", "xl") else "medium"
        elif k == "portrait_shape":
            art[k] = v if v in images.SHAPES else "landscape"
        elif k == "scene_display":
            art[k] = v if v in ("normal", "large", "full") else "normal"
        elif k == "scene_scale":
            art[k] = v if v in ("normal", "large", "xl") else "normal"
        elif k == "scene_gap":
            art[k] = max(1, min(int(v or 1), 20))
        elif k == "scene_where":
            art[k] = v if v in ("reply", "panel", "banner_top", "banner_bottom") else "reply"
        elif k == "setting":
            if v is not None:
                art[k] = v.strip()
        else:
            art[k] = v
    s["art"] = art
    store.save_story(s)
    return s


SETTING_SYSTEM = ("From a story prompt, describe the WORLD that a character in this story belongs to, for an image generator: era and place, tone and atmosphere, "
                  "typical clothing and technology, the kind of colours and mood. Visual only, under 45 words, one paragraph. No plot, no character names, nothing sexual or explicit. Output only the description.")


async def _make_setting(s: dict, cfg: dict) -> str:
    prov, model = _role(cfg, s, "recaps", "story setting")
    out = await providers.complete(prov, model, SETTING_SYSTEM, [{"role": "user", "content": f"{s['title']}\n\n{s['base_prompt'][:7000]}"}],
                                   temperature=0.3, max_tokens=200, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    return " ".join(out.split()).strip('"')


async def _art_with_setting(s: dict, cfg: dict) -> dict:
    """The story's art settings plus its setting line, so every generated character fits the world. The line is written once from the story prompt, then kept (editable under 🖼 Art → Style & options)."""
    art = dict(s.get("art") or {})
    if not art.get("setting") and s.get("base_prompt", "").strip():
        try:
            art["setting"] = await _make_setting(s, cfg)
            fresh = _story(s["id"])
            fresh["art"] = {**fresh["art"], "setting": art["setting"]}
            store.save_story(fresh)
        except Exception:
            art["setting"] = ""
    return art


@app.post("/api/stories/{sid}/art/setting")
async def regenerate_setting(sid: str):
    s, cfg = _story(sid), store.load_config()
    s["art"] = {**s["art"], "setting": await _make_setting(s, cfg)}
    store.save_story(s)
    return s


def _split_aka(text: str, own_name: str = "") -> list[str]:
    """'Ann, Captain A' -> ['Ann', 'Captain A'] (no blanks, no repeats, not the character's own name)."""
    out: list[str] = []
    for a in re.split(r"[,\n;]", text or ""):
        a = " ".join(a.split())[:40]
        if a and a.lower() != own_name.lower() and a.lower() not in {x.lower() for x in out}:
            out.append(a)
    return out


def _find_cast(s: dict, name: str) -> dict | None:
    """A cast member by full name, first name or one of their other names (case-insensitive)."""
    n = (name or "").strip().lower()
    if not n:
        return None
    for c in s.get("cast", []):
        if c["name"].lower() == n or n in {a.lower() for a in c.get("aka") or []}:
            return c
    for c in s.get("cast", []):
        if c["name"].lower().split()[0] == n:
            return c
    hits = [c for c in s.get("cast", []) if len(n) > 2 and n in [w.strip(".,").lower() for w in c["name"].split()]]   # a surname ("Smith")
    return hits[0] if len(hits) == 1 else None


def _merge_cast(s: dict, source_slug: str, into_slug: str) -> None:
    """The same person was in the cast twice (for example under a nickname and under their full name): fold the first into the second. The first one's name (and other names)
    become the second's "also called", their pictures join the second as earlier versions, their key events and side-panel row move over."""
    src, dst = _char(s, source_slug), _char(s, into_slug)
    if src is dst:
        raise HTTPException(400, "Pick a different character to merge into.")
    if src.get("player"):
        raise HTTPException(400, "The player character can't be merged into another character (merge the other one into the player instead).")
    aka = list(dst.get("aka") or [])
    for n in [src["name"]] + list(src.get("aka") or []):
        if n.lower() != dst["name"].lower() and n.lower() not in {a.lower() for a in aka}:
            aka.append(n)
    dst["aka"] = aka
    folder_src, folder_dst = store.PORTRAITS / s["id"] / "chars" / src["slug"], store.PORTRAITS / s["id"] / "chars" / dst["slug"]
    dst_alts = dst.setdefault("alts", {})
    for mood, url in list((src.get("moods") or {}).items()) + [(m, u) for m, us in (src.get("alts") or {}).items() for u in us]:
        f = _portrait_file(url)
        if not f:
            continue
        folder_dst.mkdir(parents=True, exist_ok=True)
        new = folder_dst / f"merged-{src['slug']}-{f.name}"
        shutil.copyfile(f, new)
        dst_alts.setdefault(mood, []).append(f"/portraits/{s['id']}/chars/{dst['slug']}/{new.name}")
    dst["events"] = (dst.get("events") or []) + (src.get("events") or [])
    for k in ("appearance", "bio", "personality"):
        if not (dst.get(k) or "").strip() and (src.get(k) or "").strip():
            dst[k] = src[k]
    s["cast"] = [c for c in s["cast"] if c["slug"] != src["slug"]]
    for u, slot in picturebin.slots(src).items():
        f = _portrait_file(u)
        if f and f.parent == folder_src.resolve() and (slot["field"] not in ("moods", "alts") or picturebin.clips_of(f)):
            picturebin.put(s["id"], src, u, slot)
    shutil.rmtree(folder_src, ignore_errors=True)
    alias = s.setdefault("char_alias", {})   # side-panel rows filed under the old name move to the real character's row
    for n in [src["name"]] + list(src.get("aka") or []):
        alias[n] = dst["name"]
    tracker.apply_aliases(s)


class NamedIn(BaseModel):
    name: str


@app.post("/api/stories/{sid}/cast/{slug}/named")
def generic_got_a_name(sid: str, slug: str, body: NamedIn):
    """A generic stand-in now has a name (you learned it in the story): their key events move to that person's card (made from the stand-in's look if the story has none yet)."""
    s = _story(sid)
    gen = _char(s, slug)
    if not _is_generic_char(gen):
        raise HTTPException(400, "Only a generic character can be given a name this way.")
    name = " ".join(body.name.split())[:60]
    if not name:
        raise HTTPException(400, "Type the name you learned.")
    store.snapshot_story(sid, "before naming a generic character")
    moved = _promote_generic(s, gen["name"], name)
    store.save_story(s)
    return {"moved": moved, "story": s}


class MergeIn(BaseModel):
    into: str                            # slug of the character to keep


@app.post("/api/stories/{sid}/cast/{slug}/merge")
def merge_character(sid: str, slug: str, body: MergeIn):
    """Fold a duplicate cast entry into the character it really is."""
    s = _story(sid)
    store.snapshot_story(sid, "before merging characters")
    _merge_cast(s, slug, body.into)
    store.save_story(s)
    return s


@app.put("/api/stories/{sid}/cast")
def update_cast(sid: str, body: CastIn):
    """Replace the character list (names + appearance). Pictures are kept for characters that keep their slug."""
    s = _story(sid)
    old = {c["slug"]: c for c in s.get("cast", [])}
    new, seen = [], set()
    for m in body.cast:
        name = m.name.strip()
        slug = m.slug if (m.slug in old) else _slug(name)
        if not name or slug in seen:
            continue
        seen.add(slug)
        prev = old.get(slug, {})
        new.append({**prev,      # whatever the card editor does not send is kept: outfits and their pictures, place pictures, extra pictures, picture prompts, the cover...
                    "name": name, "slug": slug, "appearance": m.appearance.strip(),
                    "bio": prev.get("bio", "") if m.bio is None else m.bio.strip(),
                    "events": prev.get("events", []), "moods": prev.get("moods", {}), "alts": prev.get("alts", {}),
                    "group": prev.get("group", ""), "player": prev.get("player", False), "ext_refs": prev.get("ext_refs", []), "tags": prev.get("tags", ""), "tags_adult": prev.get("tags_adult", ""),
                    "species": prev.get("species", "") if m.species is None else m.species.strip()[:40],
                    "maker": prev.get("maker", "") if m.maker is None else m.maker.strip()[:120],
                    "face": prev.get("face", "") if m.face is None else " ".join(m.face.split())[:600],
                    "face_lora": prev.get("face_lora", "") if m.face_lora is None else m.face_lora.strip()[:200],
                    "face_lora_strength": prev.get("face_lora_strength", 1.0) if m.face_lora_strength is None else max(-2.0, min(2.0, float(m.face_lora_strength))),
                    "face_trigger": prev.get("face_trigger", "") if m.face_trigger is None else " ".join(m.face_trigger.split())[:120],
                    "aka": prev.get("aka", []) if m.aka is None else _split_aka(m.aka, name),
                    "address": prev.get("address", "") if m.address is None else m.address.strip()[:600],
                    "personality": prev.get("personality", "") if m.personality is None else m.personality.strip(),
                    "author": prev.get("author", False) if m.author is None else m.author})
    for c in new:      # every species named on a character is in the story's species list
        if not _is_human(c.get("species")):
            s.setdefault("species", {}).setdefault(c["species"].strip().lower(), {"name": c["species"].strip(), "description": "", "maker": "", "reference_url": "", "from": ""})
    for slug in old.keys() - seen:
        for u, slot in picturebin.slots(old[slug]).items():
            if u.startswith(f"/portraits/{sid}/chars/{slug}/"):
                picturebin.put(sid, old[slug], u, slot)
        shutil.rmtree(store.PORTRAITS / sid / "chars" / slug, ignore_errors=True)
        gone = old[slug]["name"]       # a character the player removed must not come back by itself from the next reply
        if gone.lower() not in {n.lower() for n in s.get("art_dismissed", [])}:
            s.setdefault("art_dismissed", []).append(gone)
    s["cast"] = new
    store.save_story(s)
    return s


@app.put("/api/stories/{sid}/group-cast")
def set_group_cast(sid: str, on: bool):
    """Per-story switch: show grouped characters as one card (on) or every character separately (off). Groups themselves are kept."""
    s = _story(sid)
    s["group_cast"] = on
    store.save_story(s)
    return s


class GenericIn(BaseModel):
    items: list[dict] = []        # [{"name": "Waitress", "appearance": "..."}]: from the presets or typed by the player
    suggest: int = 0              # ask the helper AI for this many throwaway characters that suit the story's world (0 = none)


@app.get("/api/generic-presets")
def generic_presets():
    return [{"name": n, "appearance": a} for n, a in characters.GENERIC_PRESETS]


@app.post("/api/stories/{sid}/generic-characters")
async def add_generic_characters(sid: str, body: GenericIn):
    """Add throwaway characters for unnamed people (a waiter, a guard...). They are saved as ordinary cast members marked generic and shown as one card;
    the narrator is told to use them, by role, whenever an unnamed person speaks or appears."""
    s, cfg = _story(sid), store.load_config()
    items = [{"name": str(i.get("name", "")).strip(), "appearance": str(i.get("appearance", "")).strip()} for i in body.items if str(i.get("name", "")).strip()]
    if body.suggest > 0:
        prov, model = _role(cfg, s, "recaps", "describe look")
        system = ("You propose throwaway background characters for a story: the unnamed people who show up briefly (a waiter, a guard, a clerk, a passer-by). Reply with ONLY JSON: "
                  '{"characters": [{"name": "<a short ROLE, 1-3 words, capitalised, never a personal name>", "appearance": "<one line of comma-separated visual details: age and gender, hair, build, clothing that suits the story world>"}]}. '
                  f"Give exactly {min(body.suggest, 12)} different roles that fit THIS world and setting, adults only, safe for work, no famous characters, nobody who is already in the cast.")
        have = ", ".join(c["name"] for c in s["cast"][:40])
        ask = f"STORY: {s['title']}\nSETTING: {(s.get('art') or {}).get('setting', '')}\n\n{(s.get('base_prompt') or '')[:2500]}\n\nALREADY IN THE CAST: {have}"
        out = await providers.complete(prov, model, system, [{"role": "user", "content": ask}], temperature=0.7, max_tokens=1200, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        j = _json_in(out)
        for c in (j.get("characters") if isinstance(j, dict) else None) or []:
            if isinstance(c, dict) and str(c.get("name", "")).strip():
                items.append({"name": str(c["name"]).strip(), "appearance": str(c.get("appearance", "")).strip()})
        if body.suggest and not items:
            raise HTTPException(502, "The helper AI returned no characters. Try again, or pick some from the list.")
    added = []
    for it in items:
        name = characters.clean_name(it["name"]) or it["name"][:30]
        if not name or any(c["name"].lower() == name.lower() for c in s["cast"]):
            continue
        ch = _ensure_char(s, name, it["appearance"])
        ch["generic"], ch["group"] = True, characters.GENERIC_GROUP
        added.append(ch["slug"])
    store.save_story(s)
    return {"story": s, "added": added}


class GroupIn(BaseModel):
    slugs: list[str]
    group: str = ""     # "" = take them out of any group


@app.put("/api/stories/{sid}/cast-group")
def set_cast_group(sid: str, body: GroupIn):
    """Show several characters as ONE card in the Cast (e.g. "Generic Characters" for extras). Each keeps its own pictures and bio."""
    s = _story(sid)
    for c in s["cast"]:
        if c["slug"] in body.slugs:
            c["group"] = body.group.strip()
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/cast/{slug}/mood/{mood}")
async def upload_mood(sid: str, slug: str, mood: str, request: Request):
    """Body is the raw image file. The mood name is the picture's name, e.g. default, angry, smile."""
    s = _story(sid)
    ch = _char(s, slug)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    _store_mood(s, ch, mood, data, ext)
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/mood/{mood}")
def delete_mood(sid: str, slug: str, mood: str):
    """Remove the active picture for a mood. If an earlier version exists it becomes the active one."""
    s = _story(sid)
    ch = _char(s, slug)
    mood = mood.strip().lower()
    cur = (ch.get("moods") or {}).get(mood)
    if cur:
        picturebin.put(sid, ch, cur, picturebin.slots(ch).get(cur))
    alts = (ch.get("alts") or {}).get(mood, [])
    if alts:
        ch["moods"][mood] = alts.pop(0)
        if not alts:
            ch["alts"].pop(mood)
    else:
        (ch.get("moods") or {}).pop(mood, None)
    if ch.get("cover") and ch["cover"] not in (ch.get("moods") or {}):
        ch.pop("cover", None)
    store.save_story(s)
    return s


class OutfitsIn(BaseModel):
    outfits: dict[str, str] = {}      # outfit name -> what it looks like


@app.put("/api/stories/{sid}/cast/{slug}/outfits")
def set_outfits(sid: str, slug: str, body: OutfitsIn):
    """The character's list of outfits (name -> description). Removing an outfit removes its pictures too."""
    s = _story(sid)
    ch = _char(s, slug)
    new = {}
    for k, v in body.outfits.items():
        k = " ".join(k.strip().lower().split())
        if k:
            if not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,29}", k):
                raise HTTPException(400, "Use up to 30 letters, numbers, spaces, hyphens or underscores for an outfit name.")
            new[k] = v.strip()[:400]
    where, card = picturebin.slots(ch), picturebin._card(ch, dict(ch.get("outfits") or {}))
    for gone in set(ch.get("outfits") or {}) - set(new):
        for u in ((ch.get("outfit_pics") or {}).pop(gone, None) or {}).values():
            picturebin.put(sid, ch, u, where.get(u), card=card)
    for k in [k for k in (ch.get("place_pics") or {}) if "@" in k and k.split("@", 1)[1] not in new]:
        for u in (ch["place_pics"].pop(k) or {}).values():
            picturebin.put(sid, ch, u, where.get(u), card=card)
    ch["outfits"] = new
    if ch.get("outfit") not in new:
        ch.pop("outfit", None)
    if not new:
        ch.pop("outfits", None)
    store.save_story(s)
    return s


class WearIn(BaseModel):
    outfit: str = ""      # empty = their usual look


@app.post("/api/stories/{sid}/cast/{slug}/outfit")
def set_outfit(sid: str, slug: str, body: WearIn):
    """Choose what the character is wearing now: story pictures use that outfit's version of a picture where there is one."""
    s = _story(sid)
    ch = _char(s, slug)
    o = body.outfit.strip().lower()
    if o and o not in (ch.get("outfits") or {}):
        raise HTTPException(404, "That outfit is not there any more.")
    if o:
        ch["outfit"] = o
    else:
        ch.pop("outfit", None)
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/cast/{slug}/outfit-pic/{outfit}/{mood}")
async def upload_outfit_pic(sid: str, slug: str, outfit: str, mood: str, request: Request):
    """Body is the raw image file: your own picture of this outfit for a mood."""
    s = _story(sid)
    ch = _char(s, slug)
    outfit = outfit.strip().lower()
    if outfit not in (ch.get("outfits") or {}):
        raise HTTPException(404, "That outfit is not there any more.")
    if _unclothed(s, store.load_config(), mood):
        raise HTTPException(400, _UNCLOTHED_MSG)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    _store_outfit_pic(s, ch, outfit, mood, data, ext)
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/outfit-pic/{outfit}/{mood}")
def delete_outfit_pic(sid: str, slug: str, outfit: str, mood: str):
    s = _story(sid)
    ch = _char(s, slug)
    pics = (ch.get("outfit_pics") or {}).get(outfit.strip().lower()) or {}
    where = picturebin.slots(ch)
    u = pics.pop(mood.strip().lower(), None)
    if u:
        picturebin.put(sid, ch, u, where.get(u))
    store.save_story(s)
    return s


def _place_pic_key(s: dict, key: str) -> str:
    base, _, o = key.strip().lower().partition("@")
    if not any(_place_key(x["name"]) == _place_key(base) for x in s.get("places", [])):
        raise HTTPException(404, "That place is not there any more.")
    return _place_key(base) + (f"@{o}" if o else "")


@app.post("/api/stories/{sid}/cast/{slug}/place-pic/{key}/{mood}")
async def upload_place_pic(sid: str, slug: str, key: str, mood: str, request: Request):
    """Body is the raw image file: your own picture of this character at a place (key = the place's name, or "place@outfit")."""
    s = _story(sid)
    ch = _char(s, slug)
    key = _place_pic_key(s, key)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    _store_variant_pic(s, ch, "place_pics", key, mood, data, ext)
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/place-pic/{key}/{mood}")
def delete_place_pic(sid: str, slug: str, key: str, mood: str):
    s = _story(sid)
    ch = _char(s, slug)
    pics = (ch.get("place_pics") or {}).get(key.strip().lower()) or {}
    where = picturebin.slots(ch)
    u = pics.pop(mood.strip().lower(), None)
    if u:
        picturebin.put(sid, ch, u, where.get(u))
    if not pics:
        (ch.get("place_pics") or {}).pop(key.strip().lower(), None)
    store.save_story(s)
    return s


class CoverIn(BaseModel):
    mood: str = ""      # the picture's name; empty = go back to the automatic choice


@app.post("/api/stories/{sid}/cast/{slug}/cover")
def set_cover(sid: str, slug: str, body: CoverIn):
    """Pick which of a character's pictures is their cover: the one on the character card, the cast list and the side panel."""
    s = _story(sid)
    ch = _char(s, slug)
    m = body.mood.strip().lower()
    if m and m not in (ch.get("moods") or {}):
        raise HTTPException(404, "That picture is not there any more.")
    if m:
        ch["cover"] = m
    else:
        ch.pop("cover", None)
    store.save_story(s)
    return s


class MoodRenameIn(BaseModel):
    to: str


@app.post("/api/stories/{sid}/cast/{slug}/mood/{mood}/rename")
def rename_mood(sid: str, slug: str, mood: str, body: MoodRenameIn):
    """Give a picture another name (its mood). If the new name is already used, this picture becomes the active one and the old one is kept as an earlier version."""
    s = _story(sid)
    ch = _char(s, slug)
    old, new = mood.strip().lower(), " ".join(body.to.strip().lower().split())
    if not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,29}", new):
        raise HTTPException(400, "Use up to 30 letters, numbers, spaces, hyphens or underscores for a picture name.")
    if old not in (ch.get("moods") or {}):
        raise HTTPException(404, "That picture is not there any more.")
    _rename_mood_in(ch, old, new)
    store.save_story(s)
    return s


def _rename_mood_in(ch: dict, old: str, new: str) -> None:
    moods = ch.setdefault("moods", {})
    if new == old or old not in moods:
        return
    if ch.get("cover") == old:
        ch["cover"] = new
    alts = ch.setdefault("alts", {})
    moved = [moods.pop(old)] + alts.pop(old, [])
    if moods.get(new):
        alts.setdefault(new, [])[:0] = moved[1:]
        alts[new].insert(0, moods[new])
    else:
        alts.setdefault(new, [])[:0] = moved[1:]
    moods[new] = moved[0]
    if not alts.get(new):
        alts.pop(new, None)


# ---------------- reading expressions off pictures (a vision model names each one: smile, shy, angry...) ----------------
GENERIC_NAMES = {"normal", "default", "neutral", "portrait", "face", "image", "img", "pic", "picture", "photo", "avatar", "expression"}
LABEL_SYSTEM = ("You look at one character picture and name the facial expression or emotion shown. Choose exactly ONE label from the list you are given, the closest match "
                "to the face and body language. If the face is calm or neutral, answer: normal. Reply with only the label, lower case, nothing else.")


def _is_generic_mood(mood: str) -> bool:
    return moods.base(mood) in GENERIC_NAMES


def _picture_for_vision(url: str) -> str | None:
    f = _portrait_file(url)
    if not f:
        return None
    try:
        from PIL import Image
        im = Image.open(f).convert("RGB")
        w, h = im.size
        if h > w * 1.1:        # a tall portrait: the face is in the upper part
            im = im.crop((0, 0, w, int(h * 0.6)))
        im.thumbnail((640, 640))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def _label_choice(reply: str, names: list[str]) -> str:
    r = re.sub(r"[^a-z0-9 \-]", " ", reply.lower()).strip()
    r = " ".join(r.split())
    if r in names:
        return r
    hit = next((n for n in sorted(names, key=len, reverse=True) if re.search(rf"\b{re.escape(n)}\b", r)), "")
    return hit


class LabelMoodsIn(BaseModel):
    slugs: list[str] = []            # characters to read (empty = everyone in the cast)
    everything: bool = False         # false = only pictures with a generic name (normal 2, default, neutral...); true = every ordinary picture


@app.post("/api/stories/{sid}/cast/label-moods")
async def label_moods_preview(sid: str, body: LabelMoodsIn):
    """Ask the story's helper model (one that can see pictures) to name the expression on each generically named picture. Nothing is renamed: the result is a list to review."""
    s, cfg = _story(sid), store.load_config()
    names = [n for n in moods.names_in(cfg, "expressions", bool(s.get("nsfw")))] or ["smile", "sad", "angry"]
    if "normal" not in names:
        names = ["normal"] + names
    prov, model = _role(cfg, s, "recaps", "expression labels")
    chars = [c for c in s.get("cast", []) if not body.slugs or c["slug"] in body.slugs]
    todo = []
    for c in chars:
        have = c.get("moods") or {}
        first_normal = next((m for m in sorted(have, key=lambda x: (moods.base(x) != "normal", x)) if moods.base(m) == "normal"), None)
        for m, url in have.items():
            if m == first_normal or moods.is_nsfw(cfg, m) or _is_action(m):
                continue          # the picture the player chose as their normal one stays; adult and action pictures are not expressions
            if body.everything or _is_generic_mood(m):
                todo.append((c, m, url))
    job = _new_job("labels", sid, len(todo))
    job["result"] = {"items": [], "names": names}

    async def work(j: dict) -> None:
        sem = asyncio.Semaphore(3)

        async def one(c, m, url):
            async with sem:
                b64 = _picture_for_vision(url)
                label, err = "", ""
                if b64:
                    try:
                        out = await providers.complete(prov, model, LABEL_SYSTEM, [{"role": "user", "content": "Labels: " + ", ".join(names) + f"\nName the expression of {c['name']} in this picture.", "pics": [("image/jpeg", b64)]}],
                                                       temperature=0.0, max_tokens=20, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
                        label = _label_choice(out, names)
                    except Exception as e:
                        err = str(e)[:160]
                j["result"]["items"].append({"slug": c["slug"], "name": c["name"], "mood": m, "url": url, "label": label, "error": err})
                j["done"] += 1
        j["current"] = f"Reading expressions with {model}…"
        await asyncio.gather(*(one(*x) for x in todo))
        j["result"]["items"].sort(key=lambda i: (i["name"], i["mood"]))
        errs = [i for i in j["result"]["items"] if i["error"]]
        if todo and len(errs) == len(todo):
            raise HTTPException(502, f"{model} could not read the pictures ({errs[0]['error']}). Pick a helper model that can see pictures (Claude, Gemini, ChatGPT or Grok) under ⚙ Settings → AI models → Recaps & helpers.")

    async def run() -> None:
        try:
            await work(job)
            job["status"] = "done"
        except HTTPException as e:
            job["status"], job["error"] = "error", str(e.detail)
        except Exception as e:
            job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
        job["current"] = ""

    asyncio.create_task(run())
    return {"job": job["id"], "pictures": len(todo)}


class LabelApplyIn(BaseModel):
    renames: list[dict]               # [{"slug": "...", "mood": "normal 3", "to": "smile"}]


@app.post("/api/stories/{sid}/cast/label-moods/apply")
def label_moods_apply(sid: str, body: LabelApplyIn):
    """Rename the pictures the player accepted. A new name gets the next free number (smile 1, smile 2...); the numbers are what the app already uses."""
    s = _story(sid)
    done = 0
    for r in body.renames:
        ch = next((c for c in s.get("cast", []) if c["slug"] == r.get("slug")), None)
        old, to = str(r.get("mood", "")).strip().lower(), moods.base(moods.clean_name(str(r.get("to", ""))))
        if not ch or not to or old not in (ch.get("moods") or {}) or moods.base(old) == to:
            continue
        if moods.base(old) == "normal" and not any(moods.base(m) == "normal" and m != old for m in ch["moods"]):
            continue          # the card needs a normal picture: the last one keeps its name
        n = 1
        while f"{to} {n}" in ch["moods"]:
            n += 1
        _rename_mood_in(ch, old, f"{to} {n}")
        done += 1
    store.save_story(s)
    return {"renamed": done, "story": s}


def _next_numbered(moods: dict, mood: str) -> str:
    """The next free numbered name for a kind of picture: 'smile' (or 'smile 1', 'smile 2') -> 'smile 3'. The first one added is 'smile 2'."""
    base = re.sub(r"\s*\d+$", "", mood.strip().lower()).strip() or mood.strip().lower()
    top = 1
    for k in moods:
        m = re.fullmatch(re.escape(base) + r"\s*(\d*)", k.strip().lower())
        if m:
            top = max(top, int(m.group(1) or 1))
    return f"{base} {top + 1}"


def _number_earlier(ch: dict, mood: str, urls: list[str]) -> list[str]:
    """Turn earlier (replaced) versions of a mood into pictures of their own with numbered names. Returns the new names."""
    alts, moods, made = (ch.get("alts") or {}).get(mood, []), ch.setdefault("moods", {}), []
    for u in urls:
        if u not in alts:
            continue
        alts.remove(u)
        name = _next_numbered(moods, mood)
        moods[name] = u
        made.append(name)
    if not alts:
        (ch.get("alts") or {}).pop(mood, None)
    return made


@app.post("/api/stories/{sid}/cast/{slug}/mood/{mood}/keep")
def keep_earlier_picture(sid: str, slug: str, mood: str, url: str = ""):
    """Keep an earlier (replaced) picture as a numbered picture of its own (smile -> smile 2), so the app can use it alongside the others. Without url: every earlier version of this mood."""
    s = _story(sid)
    ch = _char(s, slug)
    mood = mood.strip().lower()
    alts = list((ch.get("alts") or {}).get(mood, []))
    if url and url not in alts:
        raise HTTPException(404, "That earlier picture is not saved for this mood")
    made = _number_earlier(ch, mood, [url] if url else alts)
    store.save_story(s)
    return {"made": made, "story": s}


@app.post("/api/stories/{sid}/cast/{slug}/keep-earlier")
def keep_all_earlier(sid: str, slug: str):
    """Keep every earlier (replaced) picture of this character as a numbered picture."""
    s = _story(sid)
    ch = _char(s, slug)
    made = []
    for mood in list((ch.get("alts") or {}).keys()):
        made += _number_earlier(ch, mood, list((ch.get("alts") or {}).get(mood, [])))
    store.save_story(s)
    return {"made": made, "story": s}


@app.post("/api/stories/{sid}/cast/{slug}/mood/{mood}/use")
def use_alternate(sid: str, slug: str, mood: str, url: str):
    """Make an earlier picture the active one for this mood (the current one becomes an alternate)."""
    s = _story(sid)
    ch = _char(s, slug)
    mood = mood.strip().lower()
    alts = (ch.get("alts") or {}).get(mood, [])
    if url not in alts:
        raise HTTPException(404, "That earlier picture is not saved for this mood")
    alts.remove(url)
    if ch.get("moods", {}).get(mood):
        alts.insert(0, ch["moods"][mood])
    ch["moods"][mood] = url
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/alt")
def delete_alternate(sid: str, slug: str, url: str):
    s = _story(sid)
    ch = _char(s, slug)
    for mood, urls in list((ch.get("alts") or {}).items()):
        if url in urls:
            where = picturebin.slots(ch)
            urls.remove(url)
            if not urls:
                ch["alts"].pop(mood)
            picturebin.put(sid, ch, url, where.get(url))
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/pictures")
def delete_all_pictures(sid: str, slug: str):
    """Delete every picture this character has in the story: the active pictures for all moods, all earlier versions and any undecided draw options.
    Pictures borrowed from other stories (references) are kept, and so is the character themselves."""
    s = _story(sid)
    ch = _char(s, slug)
    for u, slot in picturebin.slots(ch).items():
        picturebin.put(sid, ch, u, slot)
    ch["moods"], ch["alts"], ch["outfit_pics"], ch["place_pics"], ch["extras"] = {}, {}, {}, {}, []
    shutil.rmtree(store.PORTRAITS / sid / "chars" / slug / "_candidates", ignore_errors=True)
    store.save_story(s)
    return s


class DeleteSetIn(BaseModel):
    kind: str                  # "category" | "earlier" | "outfit" | "outfits" | "place" | "places"
    moods: list[str] = []      # category: the picture names the player sees in it
    key: str = ""              # outfit: the outfit's name; place: the place's key (with "@outfit" when it is that outfit's version)


@app.post("/api/stories/{sid}/cast/{slug}/delete-set")
def delete_picture_set(sid: str, slug: str, body: DeleteSetIn):
    """Delete a whole set of this character's pictures at once (they go to the picture bin). category: the listed usual pictures with their earlier versions;
    earlier: every replaced (earlier) version; outfit / place: one outfit's or one place's pictures (the outfit or place itself stays); outfits / places: all of them."""
    s = _story(sid)
    ch = _char(s, slug)

    where, card = picturebin.slots(ch), picturebin._card(ch)

    def drop(u) -> int:
        return 1 if u and picturebin.put(sid, ch, u, where.get(u), card=card) else 0

    n, key = 0, " ".join(body.key.strip().lower().split())
    if body.kind == "category":
        for m in {x.strip().lower() for x in body.moods if x.strip()}:
            n += drop((ch.get("moods") or {}).pop(m, None))
            n += sum(drop(u) for u in (ch.get("alts") or {}).pop(m, []))
        if ch.get("cover") and ch["cover"] not in (ch.get("moods") or {}):
            ch.pop("cover", None)
    elif body.kind == "earlier":
        n += sum(drop(u) for lst in (ch.get("alts") or {}).values() for u in lst)
        ch["alts"] = {}
    elif body.kind in ("outfit", "place"):
        fld = "outfit_pics" if body.kind == "outfit" else "place_pics"
        if not key:
            raise HTTPException(400, "Which one?")
        n += sum(drop(u) for u in ((ch.get(fld) or {}).pop(key, None) or {}).values())
    elif body.kind in ("outfits", "places"):
        fld = "outfit_pics" if body.kind == "outfits" else "place_pics"
        n += sum(drop(u) for pics in (ch.get(fld) or {}).values() for u in (pics or {}).values())
        ch[fld] = {}
    else:
        raise HTTPException(400, "Unknown set.")
    store.save_story(s)
    return s


class FromImageIn(BaseModel):
    url: str
    mood: str = "default"


@app.post("/api/stories/{sid}/cast/{slug}/from-image")
def portrait_from_scene(sid: str, slug: str, body: FromImageIn):
    """Keep a scene picture as one of this character's portraits (it also becomes reference material)."""
    s = _story(sid)
    ch = _char(s, slug)
    f = _local_file(body.url, store.IMAGES, "/images/")
    if not f or not body.url.startswith(f"/images/{sid}/"):
        raise HTTPException(404, "That picture is not part of this story")
    data = f.read_bytes()
    _store_mood(s, ch, body.mood.strip() or "default", data, images.sniff(data)[0])
    store.save_story(s)
    return s


class CopyPictureIn(BaseModel):
    url: str
    to: str
    outfit: str = ""      # "" = the usual pictures; an outfit name = save it as that outfit's version of the picture


@app.post("/api/stories/{sid}/cast/{slug}/copy-picture")
def copy_picture(sid: str, slug: str, body: CopyPictureIn):
    """Also use one of this character's pictures (current or earlier) for another expression or action: a copy is saved under the new name, so deleting
    either one never removes the other. If the new name already has a picture, that one is kept as an earlier version."""
    s = _story(sid)
    ch = _char(s, slug)
    new = " ".join(body.to.strip().lower().split())
    if not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,29}", new):
        raise HTTPException(400, "Use up to 30 letters, numbers, spaces, hyphens or underscores for a picture name.")
    mine = list((ch.get("moods") or {}).values()) + [u for lst in (ch.get("alts") or {}).values() for u in lst]
    for fld in ("outfit_pics", "place_pics"):       # outfit and place pictures can be copied too
        mine += [u for pics in (ch.get(fld) or {}).values() for u in (pics or {}).values()]
    mine += [x.get("url") for x in ch.get("extras") or []]
    f = _portrait_file(body.url)
    if body.url not in mine or not f or not f.exists():
        raise HTTPException(404, "That picture is not one of this character's pictures.")
    out = body.outfit.strip().lower()
    if out and out not in (ch.get("outfits") or {}):
        raise HTTPException(404, "That outfit is not there any more.")
    if out and _unclothed(s, store.load_config(), new):
        raise HTTPException(400, _UNCLOTHED_MSG)
    data = f.read_bytes()
    ext = images.sniff(data)[0]
    url = _store_outfit_pic(s, ch, out, new, data, ext) if out else _store_mood(s, ch, new, data, ext)
    meta = (ch.get("pic_meta") or {}).get(body.url)
    if meta:
        ch.setdefault("pic_meta", {})[url] = dict(meta)      # the prompt it was drawn from stays viewable
    store.save_story(s)
    return {"mood": new, "outfit": out, "story": s}


class MoveToOutfitIn(BaseModel):
    url: str
    outfit: str
    name: str = ""      # the empty place it was dropped on; "" = keep the picture's own name


@app.post("/api/stories/{sid}/cast/{slug}/move-to-outfit")
def move_to_outfit(sid: str, slug: str, body: MoveToOutfitIn):
    """Drag and drop: move one of this character's pictures into an outfit. The file itself stays where it is (only the list it is in changes), so its video
    and saved prompt go with it and nothing is deleted. A name the outfit already has is numbered, never replaced."""
    s = _story(sid)
    ch = _char(s, slug)
    out = body.outfit.strip().lower()
    if out not in (ch.get("outfits") or {}):
        raise HTTPException(404, "That outfit is not there any more.")
    moods_, alts = ch.get("moods") or {}, ch.get("alts") or {}
    src = None      # (where it is now, key, picture name)
    for m, u in moods_.items():
        if u == body.url:
            src = ("moods", m, m)
    for m, us in alts.items():
        if body.url in us:
            src = src or ("alts", m, m)
    for fld in ("outfit_pics", "place_pics"):
        for k, d in (ch.get(fld) or {}).items():
            for m, u in (d or {}).items():
                if u == body.url:
                    src = src or (fld, k, m)
    for x in ch.get("extras") or []:
        if x.get("url") == body.url:
            src = src or ("extras", "", x.get("mood") or "")
    if not src:
        raise HTTPException(404, "That picture is not one of this character's pictures.")
    where, key, mood = src
    if where == "moods" and mood == "normal 1":
        raise HTTPException(400, "\u201cnormal 1\u201d is the face every other picture is drawn from, so it stays where it is. Hold Ctrl while you drop it to put a copy in the outfit.")
    new = " ".join((body.name or mood).strip().lower().split())
    if not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,29}", new):
        raise HTTPException(400, "Give this picture an expression or action name first, or drop it on an empty place in the outfit.")
    if _unclothed(s, store.load_config(), new) or (mood and _unclothed(s, store.load_config(), mood)):
        raise HTTPException(400, _UNCLOTHED_MSG)
    target = (ch.get("outfit_pics") or {}).get(out) or {}
    if where == "outfit_pics" and key == out and (new == mood or target.get(new)):
        return {"mood": mood, "outfit": out, "story": s}      # dropped where it already is
    if new in target:
        new = _next_free_name({"moods": target}, new)
    if where == "moods":
        if alts.get(key):                    # an earlier version takes its place, as when a picture is removed
            ch["moods"][key] = alts[key].pop(0)
            if not alts[key]:
                alts.pop(key)
        else:
            ch["moods"].pop(key)
        if ch.get("cover") and ch["cover"] not in ch["moods"]:
            ch.pop("cover", None)
    elif where == "alts":
        alts[key].remove(body.url)
        if not alts[key]:
            alts.pop(key)
    elif where == "extras":
        ch["extras"] = [x for x in ch["extras"] if x.get("url") != body.url]
    else:
        ch[where][key].pop(mood)
        if where == "place_pics" and not ch[where][key]:
            ch[where].pop(key)
    ch.setdefault("outfit_pics", {}).setdefault(out, {})[new] = body.url
    store.save_story(s)
    return {"mood": new, "outfit": out, "story": s}


class BulkPicsIn(BaseModel):
    action: str                # "move" | "copy" | "delete"
    urls: list[str]
    outfit: str = ""           # move/copy destination: "" and no place = the usual pictures
    place: str = ""


@app.post("/api/stories/{sid}/cast/{slug}/pictures-bulk")
def bulk_pictures(sid: str, slug: str, body: BulkPicsIn):
    """The gallery: move, copy or delete several of this character's pictures at once. Pictures that cannot take part are reported, the rest still happen."""
    if body.action not in ("move", "copy", "delete"):
        raise HTTPException(400, "Unknown action.")
    s = _story(sid)
    ch = _char(s, slug)
    found = gallery.locate(ch)
    wanted = [u for u in dict.fromkeys(body.urls) if u in found]
    skipped = [{"label": "A picture", "reason": "it is not one of this character's pictures any more"} for u in dict.fromkeys(body.urls) if u not in found]
    if body.action == "delete":
        where, card = picturebin.slots(ch), picturebin._card(ch)
        gallery.take_off(ch, wanted)
        for u in wanted:
            picturebin.put(sid, ch, u, where.get(u), card=card)
        done = len(wanted)
    else:
        out = " ".join(body.outfit.strip().lower().split())
        if out and out not in (ch.get("outfits") or {}):
            raise HTTPException(404, "That outfit is not there any more.")
        place = _place_pic_key(s, body.place) if body.place.strip() else ""
        field, key = gallery.destination(out, place)
        cfg = store.load_config()
        go = []
        for u in wanted:
            why = gallery.check(found[u], body.action, (field, key), out, lambda m: _unclothed(s, cfg, m))
            if not why and body.action == "copy" and not ((f := _portrait_file(u)) and f.exists()):
                why = "its file is missing"
            if why:
                skipped.append({"label": gallery._label(*found[u]), "reason": why})
            else:
                go.append(u)
        order = gallery.arrival_order(go, found)
        if body.action == "move":
            gallery.take_off(ch, go)
        for u in order:
            name = " ".join(found[u][2].lower().split())
            taken = (ch.get("moods") or {}) if field == "moods" else ((ch.get(field) or {}).get(key) or {})
            if name in taken:
                name = _next_free_name({"moods": taken}, name)      # nothing is ever replaced
            if body.action == "move":
                (ch.setdefault("moods", {}) if field == "moods" else ch.setdefault(field, {}).setdefault(key, {}))[name] = u
            else:
                data = _portrait_file(u).read_bytes()
                ext = images.sniff(data)[0]
                new = _store_mood(s, ch, name, data, ext) if field == "moods" else _store_variant_pic(s, ch, field, key, name, data, ext)
                meta = (ch.get("pic_meta") or {}).get(u)
                if meta:
                    ch.setdefault("pic_meta", {})[new] = dict(meta)
        done = len(go)
    store.save_story(s)
    return {"story": s, "done": done, "skipped": skipped}


_CLOTHES =re.compile(r"\b(blazer|blouse|skirt|shoes?|boots?|sandals|sneakers|heels|uniforms?|jackets?|coats?|hoodie|t-?shirt|shirts?|tee|dress(?:es|ed)?|gown|jeans|trousers|\w*pants|slippers?|sweatshirts?|joggers|shorts|slacks|suits?|neck-?ties?|ties?|scarf|hats?|caps?|beanie|sweater|cardigan|vest|apron|robes?|kimono|lanyard|badge|clipboard|backpack|satchel|belt|gloves?|stockings|tights|socks|leggings|bodysuit|jumpsuit|fatigues|outfit|clothes|clothing|wears?|wearing|watch|bracelets?|necklaces?|earrings?|holding|holds?|clutch(?:es|ing)?|carr(?:y|ies|ying)|tablet|phone|headset|name ?tag|bustier|bra|camisole|corset|bodice|tank|bandeau|panties|thong|lingerie|lace|garters?|cargo|headphones|armband|jewel(?:l)?ery|chains?|bag|purse|hoops?|pendant|rings?|choker|top|tee-?shirt|sneaker|platform|straps?)\b", re.IGNORECASE)


def _body_look(look: str) -> str:
    """A character's looks without their everyday outfit and props (blazer, clipboard...): what the adult picture maker is given, so what they wear in this picture (or nothing) comes from the
    picture's own description and not from their usual clothes. Face, hair, eyes, build, skin and glasses stay."""
    out = []
    for sent in re.split(r"(?<=[.!?])\s+", (look or "").strip()):
        keep = [c.strip(" .") for c in re.split(r"[,;]\s*", sent) if c.strip(" .") and not _CLOTHES.search(c)]
        if keep:
            out.append(", ".join(keep))
    return ". ".join(out).strip() + ("." if out and (look or "").strip().endswith((".", "!", "?")) else "")   # keep the look's own ending (the prompt adds a full stop after it)


_LOWER_BODY = re.compile(r"\b(jeans|trousers|pants|shorts|slacks|skirts?|leggings|tights|socks?|shoes?|boots?|sandals|sneakers|heels|loafers|legs?|knees?|waist|belt|full[- ]body|tall|height|\d ?(?:ft|feet|foot|cm|m)\b|grin\w*|smil\w*|laugh\w*|squint\w*|frown\w*|expression|smirk\w*)", re.IGNORECASE)


def _upper_look(look: str) -> str:
    """For close head-and-shoulders portraits: a look without the clauses about legs, trousers and shoes (a long list of outfit pieces pulls the model into a standing full-body picture)."""
    out = []
    for sent in re.split(r"(?<=[.!?])\s+", (look or "").strip()):
        keep = [c.strip(" .") for c in re.split(r"[,;]\s*", sent) if c.strip(" .") and not _LOWER_BODY.search(c)]
        if keep:
            out.append(", ".join(keep))
    return ". ".join(out).strip() + ("." if out and (look or "").strip().endswith((".", "!", "?")) else "")   # keep the look's own ending (the prompt adds a full stop after it)


CLOSE_FRAME = "Close head-and-shoulders portrait of ONE person only, cropped at the chest, the face large in the frame, facing the viewer, a single picture (not a collage, a sheet or several views)"


def _close_portrait(prompt: str) -> str:
    """Chroma / Qwen-Image portraits: one close head-and-shoulders picture. Without this they drift into a standing full-body figure or a contact sheet of several views of the same face."""
    prompt = prompt.replace("Upper body portrait (framed from the chest up), facing the viewer,", CLOSE_FRAME + ",")
    prompt = prompt.replace("Frame from the waist up so the hands and posture are visible.", "Frame tightly on the face and shoulders; one person, one picture.")
    prompt = prompt.replace(images.ADULT_LINE, "").replace(images.SAFE_LINE, "").strip()
    return "A single photograph of one person: one head, one face, one frame. " + prompt
PLAIN_BG_NEGATIVE = "street, city, buildings, shop signs, neon lights, vending machines, outdoors, crowd, side view, profile view, turned away, looking away, waxy skin, plastic skin"


async def _portrait_plan(s: dict, cfg: dict, ch: dict, mood: str, provider: str | None = None, outfit: str = "", place: str = "") -> dict:
    """Everything a portrait needs before it is drawn: the maker, the reference pictures, the exact prompt and negative prompt, the shape and the seed.
    Used to draw, and to SHOW the prompt (Image categories and a picture's Prompt window) without drawing."""
    slug = ch["slug"]
    prov = _maker_provider(cfg, s, ch, provider)
    mood = mood.strip().lower() or "default"
    look_of_mood = ((cfg.get("mood_looks") or {}).get(re.sub(r"\s*\d+$", "", mood)) or "")
    if not provider and (_is_explicit(mood + " " + look_of_mood, cfg) or (s.get("nsfw") and moods.is_nsfw(cfg, mood))) and (ns := _nsfw_provider(cfg, s)):
        prov = ns                # an explicit picture type (e.g. "nude", "aroused") in an adult story: the adult picture maker draws it
        _model_ctx.set(prov.get("model", ""))
    explicit_pic = bool(s.get("nsfw")) and (_is_explicit(mood + " " + look_of_mood, cfg) or moods.is_nsfw(cfg, mood))
    if explicit_pic and not prov.get("nsfw_maker"):
        prov = _explicit_main(prov, s)      # no separate adult maker is in use: the main picture maker draws it, with the adult wording
    prov = _with_face_lora(_with_species_lora(prov, s, ch), ch)
    urls = _portrait_urls(ch, mood)
    species_only, species_clothes = False, ""
    if not urls and prov.get("workflow_ref"):    # nothing of their own yet: the species' reference pictures (their sex, their clothing) are tiny references for the look of the species
        urls, species_clothes = _species_ref_plan(s, ch, action=_is_action(mood) and not explicit_pic)
        species_only = bool(urls)
        if species_only:
            prov = {**prov, "ref_megapixels": SPECIES_REF_MP}
    nref = int(cfg.get("image_max_refs", 3))
    fight_ref = ""
    if urls and not species_only and prov.get("workflow_ref") and prov.get("ref_mode") != "none" and _is_action(mood) and not explicit_pic and not outfit:
        fight_ref = _ref_get(_species_entry(s, ch.get("species")), "combat")      # an action picture: the species' fighting-gear picture is one more reference (for the clothing only)
        if fight_ref:
            urls = urls[:max(1, nref - 1)] + [fight_ref]
    refs = _load_refs(urls, nref, prov)
    if species_clothes and len(refs) != 2:
        species_clothes = ""
    if fight_ref and (len(refs) < 2 or not _portrait_file(fight_ref)):
        fight_ref = ""
    art = _nsfw_art(await _art_with_setting(s, cfg), prov)
    if (sneg := _species_negative(s, [ch])):       # words this species' pictures must not have (set on its Species card)
        art = {**art, "negative": ((art.get("negative") or "").rstrip(", ") + ", " + sneg).strip(", ")}
    plain_bg = prov.get("ref_mode") == "none"       # Chroma / Qwen-Image: no reference pictures, and they paint any place named in the prompt behind the face, so the portrait leaves the world's setting out
    tag_setting = art.get("setting", "")      # the character's own picture tags are always written with the setting, so every portrait shares one set of them
    if plain_bg:
        art = {**art, "setting": ""}
    look = _full_appearance(s, ch, action=_is_action(mood) and not explicit_pic)     # an action picture (not an adult one): the species' combat clothing
    sex_pic = bool(s.get("nsfw")) and moods.shows_body(cfg, mood)      # undressing, nude, positions...: what they wear comes from the picture, not their everyday outfit
    outfit_text = ((ch.get("outfits") or {}).get(outfit) or outfit or "").strip() if outfit else ""
    if outfit_text and not sex_pic:      # an outfit version: their own clothing words are replaced by the outfit's (also for adult pictures that are not of the body: aroused, seductive...)
        look = ((_body_look(look) or look).rstrip(" .") + f". Wearing: {outfit_text.rstrip('.')}.").strip()
    close = plain_bg and not _is_action(mood)
    if close and not _wants_tags(prov):      # tag-style makers keep the whole description (one set of tags for every picture) and drop the lower-body tags afterwards
        look = _upper_look(look) or look
    adult_sdxl = bool(prov.get("nsfw_maker")) and prov.get("type") == "comfyui" and not _is_flux_model(prov.get("model", ""))
    if sex_pic and not adult_sdxl:
        look = _body_look(look) or look
    if adult_sdxl:
        prov = {**prov, "_tight_face": True}     # only the face of the reference is used (its outfit and background must not carry over)
        if not (outfit_text and not sex_pic):    # (a chosen outfit stays in the look for pictures that are not of the body)
            look = _body_look(look) or look          # no everyday outfit or props: what they wear in this picture comes from the picture's own description
    ext_only = bool(refs) and not species_only and not _portrait_urls(ch, mood, ext=False)
    pl = next((x for x in s.get("places", []) if _place_key(x["name"]) == _place_key(place)), None) if place else None
    place_text = f"{pl['name']}: {(pl.get('description') or '').strip()}".strip(": ") if pl else ""
    mood_text = None if mood == "default" else f"{mood} ({_mood_look(mood, bool(s.get('nsfw')), s)})"
    if mood_text and s.get("nsfw") and moods.naked_kind(cfg, mood):
        mood_text = mood_text[:-1] + "; the character is completely nude: bare breasts and bare skin everywhere, no bra, no bandeau, no straps, no underwear, no top, no fabric at all on the body except what the description says)"
    prompt = images.portrait_prompt(art, ch["name"], look, mood_text, bool(refs), ext_only, nsfw=bool(s.get("nsfw")),
                                    species_ref=(ch.get("species") or "") if species_only else "", framing=_framing(mood, s=s), own_clothes=not explicit_pic, species_clothes=species_clothes)
    negative = art.get("negative", "")
    if fight_ref:         # the last reference shows the species' fighting gear: the face and hair come from the others, the clothing from that one
        prompt = prompt.replace("Copy the face, hair and clothing exactly from the references", "Copy the face and hair exactly from the first references, but dress them in the fighting gear shown in the LAST reference picture (copy its clothing and colours, not its face)")
    if outfit_text and not sex_pic:       # the references show their usual clothes: only the face and hair are copied
        prompt = prompt.replace("Copy the face, hair and clothing exactly from the references", "Copy the face and hair exactly from the references, but NOT their clothing: they wear the outfit named in the description")
    if place_text:       # a picture at a place: the place is clearly seen behind them instead of a plain backdrop
        prompt = re.sub(r"simple soft background\.?|keep the background a plain soft backdrop \(the setting only decides clothing and style\)", "", prompt, flags=re.IGNORECASE)
        prompt += f"\n\nPlace: they are at {place_text.rstrip('.')}. Show this place clearly behind them, recognisable, with the person in front of it (their face stays as in the reference pictures)."
        plain_bg = False
    if plain_bg and not _is_action(mood):
        prompt = _close_portrait(prompt)
    if plain_bg:
        prompt = prompt.replace("simple soft background", "plain soft studio backdrop, soft even light").replace("Simple soft background.", "Plain soft studio backdrop, soft even light.")
        negative = (negative + ", " if negative else "") + PLAIN_BG_NEGATIVE
    if _wants_tags(prov):
        tag_ch = {**ch, "appearance": look, **({"tags": ""} if outfit_text and not sex_pic else {})}      # an outfit version: the player's own tags name the usual clothes
        prompt, negative = await _portrait_tag_prompt(s, cfg, art, tag_ch, mood, notes=(f"background: {place_text}" if place_text else ""), sex_pic=sex_pic, tag_setting=tag_setting, close=close)
    if prov.get("nsfw_maker"):
        if adult_sdxl and not _wants_tags(prov):
            _, negative = _add_nsfw_words("", negative, prov, "")           # the explicit words go into the short prompt below; this only clears words that forbid nudity from the negative
            prompt = images.nsfw_portrait_prompt(art, ch["name"], look, mood_text or "", _framing(mood, s=s), _nsfw_words(cfg, prov, s))
            negative = (negative + ", " if negative else "") + "street, city, buildings, cars, outdoors, clothes the picture does not call for"
        else:
            prompt, negative = _add_nsfw_words(prompt, negative, prov, _nsfw_words(cfg, prov, s), art)
    elif prov.get("_explicit_main"):
        prompt, negative = _add_nsfw_words(prompt, negative, prov, _nsfw_words(cfg, prov, s), art)
    shape = ((prov.get("model_tweaks") or {}).get(prov.get("model", "")) or {}).get("shape") if prov.get("nsfw_maker") else None
    face_ref = _face_ref_plan(prov, ch, mood, bool(sex_pic or explicit_pic or _is_explicit(mood, cfg)), bool(outfit_text) or _is_action(mood))
    return {"prov": prov, "refs": refs, "prompt": prompt, "negative": negative, "mood": mood, "explicit": explicit_pic, "face_ref": face_ref,
            "shape": shape if shape in images.SHAPES else s["art"].get("portrait_shape", "landscape"), "seed": zlib.crc32(slug.encode()) if plain_bg else None,     # a steady seed per character keeps the face alike across moods when there are no reference pictures
            "style": "tags" if _wants_tags(prov) else "sentences"}


_UNCLOTHED_MSG = "That picture type shows the character without clothes, so it has no outfit versions: the story always uses the usual picture for it."


def _unclothed(s: dict, cfg: dict, mood: str) -> bool:
    """An adult picture of the body (nude, positions, finishes...): in an adult story it never has an outfit version, the usual picture is used."""
    return bool(s.get("nsfw")) and moods.shows_body(cfg, _mood_base(mood))


async def _draw_mood(sid: str, slug: str, mood: str, provider: str | None = None, prompt: str | None = None, negative: str | None = None, outfit: str = "", place: str = "") -> dict:
    """Draw one portrait. All the character's saved pictures are sent as references, so each saved one reinforces the next.
    Drawing a mood that already exists keeps the old picture as an alternate. With `prompt` (and `negative`) the picture is drawn from exactly those words
    (the player edited a picture's prompt); everything else (maker, references, shape) is worked out as usual."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    outfit = outfit.strip().lower()
    if outfit and outfit not in (ch.get("outfits") or {}):
        raise HTTPException(404, "That outfit is not there any more.")
    if outfit and _unclothed(s, cfg, mood):
        raise HTTPException(400, _UNCLOTHED_MSG)
    place = _place_key(place)
    if place and not any(_place_key(x["name"]) == place for x in s.get("places", [])):
        raise HTTPException(404, "That place is not there any more.")
    plan = await _portrait_plan(s, cfg, ch, mood, provider, outfit, place)
    mood, prov = plan["mood"], plan["prov"]
    edited = prompt is not None
    final_prompt = prompt if edited else plan["prompt"]
    final_neg = (negative if negative is not None else plan["negative"]) if edited else plan["negative"]
    face_ref = None
    if plan["face_ref"]:
        picture = _portrait_file(plan["face_ref"]["url"]).read_bytes()
        if plan["face_ref"]["crop"] == "head":
            picture = images.head_crop(picture, ch.get("face_crop") or images.HEAD_CROP)
        face_ref = {"data": picture, "used": False}
        prov = {**prov, "_face_ref": face_ref}
    try:
        data, ext = await images.generate(prov, final_prompt, final_neg, plan["shape"], plan["refs"], seed=plan["seed"])
    except images.ImageError as e:
        raise HTTPException(502, str(e))
    s = _story(sid)           # freshest copy right before saving: edits made while this was drawing are kept
    ch = _char(s, slug)
    url = _store_variant_pic(s, ch, "place_pics", place + (f"@{outfit}" if outfit else ""), mood, data, ext) if place else _store_outfit_pic(s, ch, outfit, mood, data, ext) if outfit else _store_mood(s, ch, mood, data, ext)
    meta = ch.setdefault("pic_meta", {})
    meta[url] = {"prompt": final_prompt, "negative": final_neg, "maker": prov.get("model", ""), "style": plan["style"], "mood": mood, "ts": time.time(), "edited": edited, "refs": len(plan["refs"]), **({"outfit": outfit} if outfit else {}), **({"place": place} if place else {}),
                 **({"face_ref": plan["face_ref"]["crop"]} if face_ref and face_ref["used"] else {})}
    for old_url in list(meta)[:-400]:
        meta.pop(old_url, None)
    store.save_story(s)
    _auto_animate(sid, url)
    return s


@app.post("/api/stories/{sid}/cast/{slug}/generate")
async def generate_portrait(sid: str, slug: str, body: GenPortraitIn):
    if body.prompt is not None and not body.prompt.strip():
        raise HTTPException(400, "The prompt is empty.")
    s = await _draw_mood(sid, slug, body.mood, body.provider, body.prompt.strip() if body.prompt is not None else None, body.negative.strip() if body.negative is not None else None, body.outfit, body.place)
    cfg = store.load_config()
    if not body.outfit and not body.place and characters.add_to_extended(cfg, body.mood):   # a new look the narrator wanted: keep it for every later character
        store.save_config(cfg)
    return s


# ---------------- Image categories: the groups of picture types (Moods, Actions, Positions, Finishes...) and the picture types in them ----------------
SET_NAMES = {"basic": "Basic set", "extended": "Extended set"}      # the player's own lists of face pictures (also batch-generation sets); every category is a set too


def _sets_of(cfg: dict, name: str) -> list[str]:
    b = _mood_base(name)
    return [k for k in SET_NAMES if any(_mood_base(m) == b for m in (cfg.get("mood_sets") or {}).get(k, []))]


def _mood_entry(cfg: dict, s: dict | None, name: str) -> dict:
    """One picture type as the editor shows it: what it is now (the player's edits on top of the built-in), and whether a story overrides it."""
    adult_story = bool((s or {}).get("nsfw"))
    d = moods.def_of(cfg, name)
    base_cfg = {**cfg, "mood_defs": {k: v for k, v in (cfg.get("mood_defs") or {}).items() if k != name}}
    built = {"framing": MOOD_FRAMING.get(name, ""), "tags": MOOD_TAGS_ADULT.get(name) or MOOD_TAGS.get(name, ""), "framing_tags": MOOD_FRAMING_TAGS.get(name, ""),
             "look": (MOOD_LOOKS_ADULT.get(name) if adult_story else None) or MOOD_LOOKS.get(name) or MOOD_LOOKS_ADULT.get(name) or ""}
    story = {k: _story_mood(s, name, k) for k in ("mood_looks", "mood_framing", "mood_framing_tags")} if s else {}
    return {"name": name, "builtin": moods.is_builtin(name), "edited": bool(d), "category": moods.category_of(cfg, name), "builtin_category": moods.category_of(base_cfg, name),
            "nsfw": moods.is_nsfw(cfg, name), "builtin_nsfw": moods.is_nsfw(base_cfg, name), "body": moods.shows_body(cfg, name),
            "look": d.get("look") or built["look"], "framing": d.get("framing") or built["framing"], "tags": d.get("tags") or built["tags"],
            "framing_tags": d.get("framing_tags") or built["framing_tags"], "note": d.get("note", ""), "sets": _sets_of(cfg, name),
            "story": {"look": story.get("mood_looks", ""), "framing": story.get("mood_framing", ""), "framing_tags": story.get("mood_framing_tags", "")} if s else None}


def _category_view(cfg: dict) -> list[dict]:
    return [{**c, "count": len(moods.draw_names(cfg, c["id"], True)), "default": next((x for x in characters.DEFAULT_CATEGORIES if x["id"] == c["id"]), None) is not None} for c in moods.categories(cfg)]


@app.get("/api/moods")
def list_moods(sid: str | None = None):
    """Every picture type (built in, edited or made by the player), with the image categories (the Image categories window)."""
    cfg = store.load_config()
    s = _story(sid) if sid else None
    names = {n for n in moods.BUILTIN_NAMES if n in MOOD_LOOKS or n in MOOD_LOOKS_ADULT or _sets_of(cfg, n)} - {"default", "zombie"}
    names |= set((cfg.get("mood_defs") or {}).keys())
    names |= {_mood_base(m) for k in SET_NAMES for m in (cfg.get("mood_sets") or {}).get(k, [])}
    out = [_mood_entry(cfg, s, n) for n in sorted(names)]
    return {"moods": out, "categories": _category_view(cfg), "story_nsfw": bool((s or {}).get("nsfw")), "sets": SET_NAMES}


# ---- the Basic and Extended draw sets (the "Draw sets" window): one picture type per line, "name" or "name: what to draw" ----
DRAW_SETS = ("basic", "extended")


def _draw_set_text(cfg: dict, key: str) -> str:
    looks = cfg.get("mood_looks") or {}
    return "\n".join(f"{m}: {looks[_mood_base(m)]}" if looks.get(_mood_base(m)) else m for m in (cfg.get("mood_sets") or {}).get(key, []))


def _draw_sets_view(cfg: dict) -> dict:
    return {k: _draw_set_text(cfg, k) for k in DRAW_SETS}


@app.get("/api/mood-sets")
def get_draw_sets():
    return _draw_sets_view(store.load_config())


class DrawSetsIn(BaseModel):
    basic: str
    extended: str


@app.put("/api/mood-sets")
def put_draw_sets(body: DrawSetsIn):
    """Saves both lists. A line's words after ":" are what that picture type draws; removing them (or the line) forgets them. Words kept for names in neither list stay."""
    cfg = store.load_config()
    sets, looks = cfg.setdefault("mood_sets", {}), dict(cfg.get("mood_looks") or {})
    for m in [m for k in DRAW_SETS for m in sets.get(k, [])]:
        looks.pop(_mood_base(m), None)
    new_looks = {}
    for key in DRAW_SETS:
        names = []
        for line in getattr(body, key).split("\n")[:300]:
            name, _, words = line.partition(":")
            name = " ".join(name.split()).lower()[:60]
            if not name:
                continue
            names.append(name)
            if words.strip():
                new_looks[_mood_base(name)] = words.strip()[:600]
        sets[key] = names
    cfg["mood_looks"] = {**looks, **new_looks}
    store.save_config(cfg)
    return _draw_sets_view(cfg)


@app.get("/api/image-categories/defaults")
def default_categories_view():
    return {"categories": moods.default_categories()}


class CategoryIn(BaseModel):
    id: str | None = None          # existing category (None = a new one)
    name: str = ""
    nsfw: bool = False
    shot: str = "body"             # "face" (a portrait) or "body" (an action shot)
    note: str = ""                 # what the narrator is told about the category: when to use its pictures


class CategoriesIn(BaseModel):
    categories: list[CategoryIn]   # in the order shown; a category left out is deleted (its picture types move to the first category)


@app.put("/api/image-categories")
def save_categories(body: CategoriesIn):
    """Rename, reorder, add and delete image categories. Each one is also a batch-generation set (Draw → the category's name)."""
    cfg = store.load_config()
    old = {c["id"]: c for c in moods.categories(cfg)}
    out, used = [], set()
    for c in body.categories:
        name = re.sub(r"\s+", " ", c.name).strip()[:30]
        if not name:
            raise HTTPException(400, "Every category needs a name.")
        cid = c.id if c.id and c.id in old else None
        if not cid:
            cid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20] or "cat"
            base_id, n = cid, 2
            while cid in old or cid in used:
                cid, n = f"{base_id}-{n}", n + 1
        used.add(cid)
        out.append({"id": cid, "name": name, "nsfw": bool(c.nsfw), "shot": c.shot if c.shot in moods.SHOTS else "body", "note": re.sub(r"\s+", " ", c.note).strip()[:900]})
    if not out:
        raise HTTPException(400, "Keep at least one category.")
    kept = {c["id"] for c in out}
    for k, d in (cfg.get("mood_defs") or {}).items():      # picture types of a deleted category move to the first one
        if isinstance(d, dict) and d.get("category") and d["category"] not in kept:
            d["category"] = out[0]["id"]
    cfg["image_categories"] = out
    store.save_config(cfg)
    return {"categories": _category_view(store.load_config())}


class MoodDefIn(BaseModel):
    name: str
    scope: str = "all"                  # "all" stories, or "story" (only look, framing and tags, for the story sid)
    sid: str | None = None
    look: str | None = None
    framing: str | None = None
    tags: str | None = None
    framing_tags: str | None = None
    category: str | None = None
    nsfw: bool | None = None
    note: str | None = None
    sets: list[str] | None = None       # the Basic / Extended lists it is in (batch generation); every category is a set on its own
    reset: bool = False                 # back to the built-in (or, for the player's own, delete it)


@app.put("/api/moods")
def save_mood(body: MoodDefIn):
    """Create or change a picture type. Everything in the app (drawing, the narrator's lists, the adult routing) reads it from here."""
    cfg = store.load_config()
    name = moods.clean_name(body.name)
    if not name:
        raise HTTPException(400, "Give the picture a name (letters, numbers, spaces).")
    if body.scope == "story":
        s = _story(body.sid or "")
        art = s.setdefault("art", {})
        for key, val in (("mood_looks", body.look), ("mood_framing", body.framing), ("mood_framing_tags", body.framing_tags)):
            if val is None and not body.reset:
                continue
            dd = art.setdefault(key, {})
            if body.reset or not str(val).strip():
                dd.pop(name, None)
            else:
                dd[name] = str(val).strip()[:600]
        store.save_story(s)
        return {"moods": [_mood_entry(cfg, s, name)], "story": s}
    defs = cfg.setdefault("mood_defs", {})
    sets = cfg.setdefault("mood_sets", {k: list(v) for k, v in characters.DEFAULT_SETS.items()})
    if body.reset:
        defs.pop(name, None)
        if not moods.is_builtin(name):
            for lst in sets.values():
                lst[:] = [m for m in lst if _mood_base(m) != name]
    else:
        if body.category is not None and not any(c["id"] == body.category for c in moods.categories(cfg)):
            raise HTTPException(400, "Unknown category.")
        cur = dict(defs.get(name) or {})
        for f in ("look", "framing", "tags", "framing_tags", "note"):
            v = getattr(body, f)
            if v is not None:
                cur[f] = v
        if body.category is not None:
            cur["category"] = body.category
        if body.nsfw is not None:
            cur["nsfw"] = body.nsfw
        cur.pop("kind", None)
        if not moods.is_builtin(name) and not cur.get("category"):
            cur["category"] = moods.categories(cfg)[0]["id"]
        cur = moods.clean_def(cur)
        if not moods.is_builtin(name) and not cur.get("look") and not _sets_of(cfg, name) and name not in defs:      # (a name that is already in a set, like sleepy, is not new: its category can change without a look)
            raise HTTPException(400, "Describe what to draw for a new picture (the Look box).")
        defs[name] = cur
        if body.sets is not None:
            for k in SET_NAMES:
                have = any(_mood_base(m) == name for m in sets.get(k, []))
                if k in body.sets and not have:
                    sets.setdefault(k, []).append(name)
                elif k not in body.sets and have:
                    sets[k][:] = [m for m in sets[k] if _mood_base(m) != name]
    store.save_config(cfg)
    return {"moods": [_mood_entry(store.load_config(), None, name)]}


class PromptPreviewIn(BaseModel):
    mood: str
    provider: str | None = None
    draft: dict | None = None          # unsaved editor values (look, framing, tags, framing_tags, kind, nsfw): shown as if they were saved


@app.post("/api/stories/{sid}/cast/{slug}/prompt-preview")
async def prompt_preview(sid: str, slug: str, body: PromptPreviewIn):
    """The prompt the app would send to draw this picture type for this character, without drawing it. A tag-style maker may ask the helper model to write the tags
    for a picture type that has none of its own (one small call)."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    name = moods.clean_name(re.sub(r"\s*\d+$", "", body.mood)) or "default"
    if body.draft is not None:
        cfg = json.loads(json.dumps(cfg))
        cfg.setdefault("mood_defs", {})[name] = moods.clean_def(body.draft)
    plan_mood = body.mood.strip().lower() or "default"
    tok = _cfg_override.set(cfg)          # the preview reads the settings from the copy above, not from disk (only inside this request)
    try:
        plan = await _portrait_plan(s, cfg, ch, plan_mood, body.provider)
    finally:
        _cfg_override.reset(tok)
    prov = plan["prov"]
    return {"prompt": plan["prompt"], "negative": plan["negative"], "maker": prov.get("model") or prov.get("id", ""), "style": plan["style"], "refs": len(plan["refs"]),
            "adult": plan["explicit"], "with_references": prov.get("ref_mode") != "none"}


@app.get("/api/stories/{sid}/cast/{slug}/picture-prompt")
async def picture_prompt(sid: str, slug: str, url: str):
    """The exact prompt a saved picture was drawn from. Pictures drawn before the app kept this show what would be sent now (marked rebuilt)."""
    s = _story(sid)
    ch = _char(s, slug)
    meta = (ch.get("pic_meta") or {}).get(url)
    if meta:
        return {**meta, "saved": True}
    mood = next((m for m, u in (ch.get("moods") or {}).items() if u == url), None) or next((m for m, lst in (ch.get("alts") or {}).items() if url in lst), None)
    outfit = place = ""
    if not mood:
        outfit, mood = next(((o, m) for o, d in (ch.get("outfit_pics") or {}).items() for m, u in (d or {}).items() if u == url and o in (ch.get("outfits") or {})), ("", None))
    if not mood:      # a picture at a place: the key is the place's name, or "place@outfit"
        here = {_place_key(x["name"]) for x in s.get("places", [])}
        for k, d in (ch.get("place_pics") or {}).items():
            p, _, o = k.partition("@")
            m = next((m for m, u in (d or {}).items() if u == url), None)
            if m and p in here and (not o or o in (ch.get("outfits") or {})):
                place, outfit, mood = p, o, m
                break
    if not mood:
        raise HTTPException(404, "That picture is not on this character.")
    plan = await _portrait_plan(s, store.load_config(), ch, mood, None, outfit, place)
    return {"prompt": plan["prompt"], "negative": plan["negative"], "maker": plan["prov"].get("model", ""), "style": plan["style"], "mood": mood, "saved": False, "edited": False}


# ---- art styles: the built-in ones (art direction only) and the player's own, which copy the whole look of a story ----
_STYLE_ART_KEYS = ("direction", "negative", "size", "portrait_size", "portrait_shape", "scene_display", "scene_scale", "scene_where", "mood_looks", "mood_framing", "mood_framing_tags")
_STYLE_PROV_KEYS = ("extra_positive", "extra_negative", "prompt_style")
_STYLE_ADULT_KEYS = ("maker", "words", "style_mode", "style", "tweaks")


_STYLE_CAT_KEYS = ("image_categories", "mood_defs", "mood_sets", "mood_looks")   # the picture categories and each picture type's own prompt wording (look, framing, tags)


def _story_maker_id(s: dict, cfg: dict) -> str:
    """'provider|model' of the picture maker this story draws with."""
    mk = (s.get("models") or {}).get("images") or (cfg.get("default_models") or {}).get("images") or {}
    if mk.get("provider") and mk.get("model"):
        return f"{mk['provider']}|{mk['model']}"
    prov = next((p for p in cfg.get("image_providers", []) if p.get("id") == cfg.get("image_active")), None) or {}
    return f"{prov.get('id', '')}|{prov.get('model', '')}"


def _all_styles(cfg: dict) -> list[dict]:
    return images.STYLE_PRESETS + [{**x, "user": True} for x in (cfg.get("art_styles_user") or []) if isinstance(x, dict) and x.get("id")]


@app.get("/api/art-styles")
def art_styles():
    return _all_styles(store.load_config())


class StyleSaveIn(BaseModel):
    label: str


@app.post("/api/stories/{sid}/art-styles")
def save_art_style(sid: str, body: StyleSaveIn):
    """Save this story's whole picture look as a style: art direction and avoid-words, picture shapes and sizes, the picture maker with its LoRAs and extra words,
    the adult-picture maker and the backdrop maker. Not the story's own setting (its world) or what gets drawn automatically."""
    import copy
    s, cfg = _story(sid), store.load_config()
    label = (body.label or "").strip()[:60]
    if not label:
        raise HTTPException(400, "Give the style a name.")
    art = s.get("art") or {}
    st: dict = {"id": "user-" + (re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "style"), "label": label, "family": "any",
                "direction": (art.get("direction") or "").strip(), "negative": (art.get("negative") or "").strip(),
                "art": {k: copy.deepcopy(art[k]) for k in _STYLE_ART_KEYS if k in art}}
    mk = (s.get("models") or {}).get("images") or {}
    if mk.get("provider") and mk.get("model"):
        st["images"] = {"provider": mk["provider"], "model": mk["model"]}
        prov = next((p for p in cfg.get("image_providers", []) if p.get("id") == mk["provider"]), None)
        if prov:
            st["maker"] = {"model_tweaks": copy.deepcopy((prov.get("model_tweaks") or {}).get(mk["model"]) or {}), **{k: prov.get(k, "") for k in _STYLE_PROV_KEYS}}
    ns = _ns_for(cfg, s)
    if ns:
        st["adult"] = {k: copy.deepcopy(ns[k]) for k in _STYLE_ADULT_KEYS if k in ns}
    if cfg.get("image_bg"):
        st["backdrop"] = {k: copy.deepcopy(cfg["image_bg"][k]) for k in ("model", "workflow") if k in cfg["image_bg"]}
    st["categories"] = {"generator": _story_maker_id(s, cfg), **{k: copy.deepcopy(cfg[k]) for k in _STYLE_CAT_KEYS if k in cfg}}
    cfg["art_styles_user"] = [x for x in (cfg.get("art_styles_user") or []) if x.get("id") != st["id"]] + [st]
    store.save_config(cfg)
    s["art"] = {**art, "style_id": st["id"]}       # from now on this story's adult-picture settings keep this style up to date
    store.save_story(s)
    return {"id": st["id"]}


class NsfwPicIn(BaseModel):
    on: bool | None = None
    maker: str | None = None
    words: str | None = None
    style_mode: str | None = None
    style: str | None = None
    tweaks: dict | None = None


@app.put("/api/stories/{sid}/nsfw-pic")
def put_nsfw_pic(sid: str, body: NsfwPicIn):
    """The story's own adult-picture maker (saved as you change it). When the story uses one of your art styles, the style keeps the same settings, so picking the style again brings them back."""
    import copy
    s, cfg = _story(sid), store.load_config()
    cur = dict(s.get("nsfw_pic") or {})
    for k in body.model_fields_set:
        v = getattr(body, k)
        if k == "tweaks":
            v = {str(m)[:120]: {str(a)[:40]: str(b)[:600] for a, b in (t or {}).items()} for m, t in list((v or {}).items())[:40] if isinstance(t, dict)}
        elif k == "style_mode":
            v = v if v in ("match", "own") else "match"
        elif isinstance(v, str):
            v = v.strip()[:600]
        cur[k] = v
    s["nsfw_pic"] = cur
    store.save_story(s)
    sty = next((x for x in cfg.get("art_styles_user") or [] if x.get("id") == (s.get("art") or {}).get("style_id")), None)
    if sty is not None:
        eff = _ns_for(cfg, s)
        sty["adult"] = {k: copy.deepcopy(eff[k]) for k in _STYLE_ADULT_KEYS if k in eff}
        store.save_config(cfg)
    return {"nsfw_pic": s["nsfw_pic"], "style_kept": sty is not None}


@app.delete("/api/art-styles/{style_id}")
def delete_art_style(style_id: str):
    cfg = store.load_config()
    cfg["art_styles_user"] = [x for x in (cfg.get("art_styles_user") or []) if x.get("id") != style_id]
    store.save_config(cfg)
    return {"ok": True}


@app.post("/api/stories/{sid}/art-styles/{style_id}/apply")
def apply_art_style(sid: str, style_id: str):
    """Give this story a style. A built-in style sets the art direction (and avoid-words if it has any); one of your own sets everything it saved, including the picture
    maker's LoRAs and extra words, which belong to the model and so change for every story that uses it."""
    import copy
    s, cfg = _story(sid), store.load_config()
    st = next((x for x in _all_styles(cfg) if x["id"] == style_id), None)
    if not st:
        raise HTTPException(404, "That style is gone.")
    art = {**store.STORY_DEFAULTS["art"], **(s.get("art") or {})}
    art["direction"] = st.get("direction", "")
    if st.get("negative"):
        art["negative"] = st["negative"]
    for k, v in (st.get("art") or {}).items():
        art[k] = copy.deepcopy(v)
    s["art"] = art
    changed = False
    mk = st.get("images") or {}
    if mk.get("provider") and mk.get("model"):
        s["models"] = {**(s.get("models") or {}), "images": {"provider": mk["provider"], "model": mk["model"]}}
        prov = next((p for p in cfg.get("image_providers", []) if p.get("id") == mk["provider"]), None)
        if prov and st.get("maker"):
            mt = dict(prov.get("model_tweaks") or {})
            mt[mk["model"]] = copy.deepcopy(st["maker"].get("model_tweaks") or {})
            prov["model_tweaks"] = mt
            for k in _STYLE_PROV_KEYS:
                if k in st["maker"]:
                    prov[k] = st["maker"][k]
            changed = True
    cat = st.get("categories") or {}
    if cat and cat.get("generator") == _story_maker_id(s, cfg):     # the picture categories' prompt wording was written for one picture maker: only used with that one
        for k in _STYLE_CAT_KEYS:
            if k in cat:
                cfg[k] = copy.deepcopy(cat[k])
        changed = True
    if st.get("adult"):         # the style's adult-picture maker belongs to this story only
        s["nsfw_pic"] = {**(s.get("nsfw_pic") or {}), **{k: copy.deepcopy(v) for k, v in st["adult"].items() if k in _NS_STORY_KEYS}}
    s["art"]["style_id"] = style_id
    if st.get("backdrop"):
        cfg["image_bg"] = {**(cfg.get("image_bg") or {}), **copy.deepcopy(st["backdrop"])}
        changed = True
    if changed:
        store.save_config(cfg)
    store.save_story(s)
    return s


# ---------------- character bio and key events ----------------
EVENTS_SYSTEM = (
    "You keep a character log for an interactive story. From the narrator's latest reply, list the KEY events for the named characters: "
    "things that change the story for that character (first meeting, injury, death, transformation, betrayal, confession, promise, "
    "a change in a relationship, an important decision, discovery or acquisition). Ignore routine actions, small talk and scenery. "
    "At most 4 events; one short sentence each, past tense, naming the character. Use ONLY these names: {names}. "
    'Reply with ONLY JSON: {{"events": [{{"character": "<name>", "event": "<sentence>"}}]}}. Use {{"events": []}} when nothing significant happened.'
)
# With turn digests on, the same call also writes a one-line digest of the exchange (the memory summary and the "older events that match" note read these).
DIGEST_RULE = (
    ' Also add "digest": ONE line (at most 45 words, past tense) for the whole exchange (the player\'s move and the reply): where it happened, who was present, '
    'what happened and anything that changes the story later: a promise, an item gained or lost, an injury, a decision, a revealed fact, a plot thread opened or closed. '
    'Keep exact names and numbers. Add "keys": up to 6 short words or names (people, places, items, topics) a later scene could mention to bring this back.'
)
DIGEST_SYSTEM = (
    "You write a one-line digest of one exchange of an interactive story, for the story's long-term memory. "
    'Reply with ONLY JSON: {"digest": "<one line, at most 45 words, past tense: where it happened, who was present, what happened and anything that changes '
    'the story later: a promise, an item gained or lost, an injury, a decision, a revealed fact, a plot thread opened or closed; exact names and numbers>", '
    '"keys": ["<up to 6 short words or names (people, places, items, topics) a later scene could mention to bring this back>"]}'
)
MAX_EVENTS = 200


def _ev(when: str, text: str, turn: int | None, auto: bool) -> dict:
    return {"id": uuid.uuid4().hex[:8], "when": when.strip(), "turn": turn, "text": text.strip(), "auto": auto}


def _events_model(cfg: dict, s: dict | None = None, purpose: str = "key events"):
    return _role(cfg, s, "small" if purpose == "key events" else "recaps", purpose)   # only the per-reply log uses the small helper; condense/rebuild/bio keep the better one


def _digest_of(j) -> tuple[str, list[str]]:
    """(digest line, key words) from a helper's JSON answer; ('', []) when it has none."""
    if not isinstance(j, dict):
        return "", []
    d = " ".join(str(j.get("digest") or "").split())[:420]
    ks = [" ".join(str(k).split())[:40] for k in (j.get("keys") or []) if isinstance(k, (str, int))][:6] if isinstance(j.get("keys"), list) else []
    return d, [k for k in ks if k]


async def _missing_digests(sid: str, back: int = 6, most: int = 2) -> None:
    """Local play: recent replies whose digest is missing (the small model left it out of its answer, or was interrupted) get one now, on their own."""
    cfg, s = store.load_config(), store.load_story(sid)
    prov, model = _events_model(cfg, s)
    if prov.get("type") != "ollama" or not cfg.get("turn_digests", True):
        return
    todo = [i for i in range(max(0, len(s["turns"]) - 2 * back), len(s["turns"])) if s["turns"][i]["role"] == "assistant" and not s["turns"][i].get("digest")][-most:]
    for i in todo:
        t = s["turns"][i]
        move = prompting.move_text(s["turns"][i - 1]) if i and s["turns"][i - 1]["role"] == "user" else ""
        out = await providers.complete(prov, model, DIGEST_SYSTEM, [{"role": "user", "content": f"Player's move: {move[:600]}\n\nNarrator's reply:\n{_clean_for_scene(t['text'])[:12000]}"}],
                                       temperature=0.2, max_tokens=300, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        digest, keys = _digest_of(_json_in(out))
        fresh = store.load_story(sid)
        if digest and i < len(fresh["turns"]) and fresh["turns"][i].get("ts") == t.get("ts") and not fresh["turns"][i].get("digest"):
            fresh["turns"][i]["digest"], fresh["turns"][i]["dkeys"] = digest, keys
            store.save_story(fresh)


async def _events_after_turn(sid: str, idx: int, ts: float | None = None) -> None:
    """After a reply is saved: log key events for the characters in it, and write the one-line digest of the exchange (one helper call does both).
    Runs in the background and must never disturb play."""
    try:
        s = store.load_story(sid)
        cfg = store.story_config(store.load_config(), s)
        if idx >= len(s["turns"]) or s["turns"][idx]["role"] != "assistant":
            return
        if ts is not None and s["turns"][idx].get("ts") != ts:     # that reply was retried or swapped meanwhile: do not log its events
            return
        want_events = cfg.get("events_mode", "every") == "every" and bool(s.get("cast"))
        want_digest = bool(cfg.get("turn_digests", True))
        if not (want_events or want_digest):
            return
        raw = s["turns"][idx]["text"]
        text = _clean_for_scene(raw)
        names = []
        if want_events:
            names = [c["name"] for c in s["cast"] if re.search(rf"\b{re.escape(c['name'].split()[0])}\b", text, re.IGNORECASE)]
            names = [n for n in names if not next((c.get("player") for c in s["cast"] if c["name"] == n), False)]       # the player's own events come from the notifications (free)
        if not names and not want_digest:
            return
        move = prompting.move_text(s["turns"][idx - 1]) if idx >= 1 and s["turns"][idx - 1]["role"] == "user" else ""
        prov, model = _events_model(cfg, s)
        if names:
            system = EVENTS_SYSTEM.format(names=", ".join(names)) + (DIGEST_RULE if want_digest else "")
        else:
            system = DIGEST_SYSTEM
        out = await providers.complete(prov, model, system,
                                       [{"role": "user", "content": f"Player's move: {move[:600]}\n\nNarrator's reply:\n{text[:12000]}"}],
                                       temperature=0.2, max_tokens=700 if want_digest else 500, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        j = _json_in(out)
        events = j.get("events") if (names and isinstance(j, dict)) else None
        digest, keys = _digest_of(j) if want_digest else ("", [])
        if digest:
            fresh = store.load_story(sid)                  # freshest copy right before saving
            if idx < len(fresh["turns"]) and fresh["turns"][idx]["role"] == "assistant" and (ts is None or fresh["turns"][idx].get("ts") == ts):
                fresh["turns"][idx]["digest"], fresh["turns"][idx]["dkeys"] = digest, keys
                store.save_story(fresh)
        if not events:
            await _missing_digests(sid)
            await _condense_after_turn(sid)    # a long log is tidied even on a reply with nothing new to log
            return
        m = re.search(r"Turn:\s*(\d+)", raw)
        label = f"Turn {m.group(1)}" if m else f"Reply {(idx + 1) // 2}"
        s = store.load_story(sid)   # freshest copy right before saving
        by_name = {c["name"].lower(): c for c in s["cast"]}
        changed = False
        for e in events[:6]:
            ch = by_name.get(str(e.get("character", "")).strip().lower())
            line = str(e.get("event", "")).strip()
            if not ch or not line:
                continue
            lst = ch.setdefault("events", [])
            if any(x["text"].lower() == line.lower() for x in lst[-8:]):
                continue
            lst.append(_ev(label, line, idx, True))
            del lst[:-MAX_EVENTS]
            changed = True
        if changed:
            store.save_story(s)
        await _missing_digests(sid)
        await _condense_after_turn(sid)
    except Exception as e:
        bugreport.note("key events", str(e) or e.__class__.__name__, story=sid, error=e.__class__.__name__)


CONDENSE_AT = 20      # a character with more than this many loose automatic events gets the older ones folded into a short history
KEEP_LOOSE = 8        # ...keeping this many newest ones word for word
MAX_DIGEST = 8        # lines in a character's condensed history
CONDENSE_SYSTEM = (
    "You tidy one character's log in an interactive story. Merge the OLD HISTORY lines and the OLDER EVENTS into at most {n} short lines of "
    "condensed history, oldest first. Keep first meetings, injuries, deaths and transformations, betrayals, confessions, promises, changes in a "
    "relationship, important decisions, discoveries and items gained; merge repeated or minor ones; drop trivia. Never invent anything. "
    "Each line is one or two short past-tense sentences naming who was involved; 'when' is the turn or range it covers (like 'Turns 3-20'). "
    'Reply with ONLY JSON: {{"history": [{{"when": "Turns 3-20", "text": "..."}}]}}'
)


async def _condense_character(sid: str, slug: str, force: bool = False) -> bool:
    """Fold a character's older automatic events into a short history (helper model). Your own entries are never touched."""
    cfg = store.load_config()
    s = store.load_story(sid)
    ch = next((c for c in s.get("cast", []) if c["slug"] == slug), None)
    if not ch:
        return False
    loose = [e for e in ch.get("events", []) if e.get("auto") and not e.get("digest")]
    digests = [e for e in ch.get("events", []) if e.get("digest")]
    long_digest = any(len(d["text"]) > 1200 for d in digests)     # e.g. a summary paragraph moved onto the card
    if not force and len(loose) <= CONDENSE_AT and len(digests) <= MAX_DIGEST + 2 and not long_digest:
        return False
    older = loose[:-KEEP_LOOSE] if len(loose) > KEEP_LOOSE else []
    if not older and len(digests) <= MAX_DIGEST and not long_digest:
        return False
    prov, model = _events_model(cfg, s, "key events condense")
    mat = "OLD HISTORY:\n" + "\n".join(f"({d['when']}) {d['text']}" for d in digests) + "\n\nOLDER EVENTS:\n" + "\n".join(f"({e['when']}) {e['text']}" for e in older)
    out = await providers.complete(prov, model, CONDENSE_SYSTEM.format(n=MAX_DIGEST), [{"role": "user", "content": f"Character: {ch['name']}\n\n{mat}"}],
                                   temperature=0.2, max_tokens=1200, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    hist = j.get("history") if isinstance(j, dict) else None
    lines = [(str(h.get("when", "")).strip(), str(h.get("text", "")).strip()) for h in (hist or []) if isinstance(h, dict) and str(h.get("text", "")).strip()]
    if not lines:
        return False
    s = store.load_story(sid)   # freshest copy before saving
    ch = next((c for c in s.get("cast", []) if c["slug"] == slug), None)
    if not ch:
        return False
    gone = {e["id"] for e in older} | {d["id"] for d in digests}
    keep = [e for e in ch.get("events", []) if e["id"] not in gone]
    ch["events"] = [{**_ev(w, t, None, True), "digest": True} for w, t in lines[:MAX_DIGEST]] + keep
    store.save_story(s)
    return True


async def _condense_after_turn(sid: str) -> None:
    """Periodic tidy: after a reply, any character whose log has grown long gets their older entries condensed."""
    if not store.load_config().get("char_memory", True):
        return
    s = store.load_story(sid)
    for c in s.get("cast", []):
        n = len([e for e in c.get("events", []) if e.get("auto") and not e.get("digest")])
        if n > CONDENSE_AT or any(e.get("digest") and len(e["text"]) > 1200 for e in c.get("events", [])):
            try:
                usage.set_ctx(sid, "key events condense")
                await _condense_character(sid, c["slug"])
            except Exception:
                pass


@app.post("/api/stories/{sid}/cast/{slug}/events/condense")
async def condense_events(sid: str, slug: str):
    """Condense this character's older automatic events into a short history now (one text-model call)."""
    _char(_story(sid), slug)
    if not await _condense_character(sid, slug, force=True):
        raise HTTPException(400, "Nothing to condense yet: there are no older automatic events, or the text model did not return a usable history.")
    return _story(sid)


def _event_context(s: dict, name: str, limit: int = 7000) -> str:
    """Passages that mention a character, each tagged with the [Turn N] marker of the summary entry or reply it came from."""
    first = name.split()[0]
    pat = re.compile(rf"\b{re.escape(first)}\b", re.IGNORECASE)
    out, size = [], 0
    marker = ""
    for line in (s.get("summary", "") or "").splitlines():
        m = re.search(r"Turn:\s*(\d+)", line)
        if m:
            marker = f"[Turn {m.group(1)}] "
        elif line.strip() and pat.search(line):
            out.append(marker + line.strip()[:900])
            size += len(out[-1])
    for i, t in enumerate(s.get("turns", [])):
        if t["role"] != "assistant":
            continue
        raw = t["text"]
        m = re.search(r"Turn:\s*(\d+)", raw)
        tag = f"[Turn {m.group(1)}] " if m else f"[Reply {(i + 1) // 2}] "
        for line in re.split(r"\n+", _clean_for_scene(raw)):
            if pat.search(line) and len(line) > 30:
                out.append(tag + line.strip()[:400])
                size += len(out[-1])
    text = "\n".join(out)
    return text[-limit:] if len(text) > limit else text


class EventIn(BaseModel):
    when: str = ""
    text: str


class SpeciesItemIn(BaseModel):
    name: str
    description: str = ""
    traits: str = ""
    maker: str = ""
    lora: str = ""               # a LoRA used for every picture of this species (ComfyUI only)
    lora_strength: float = 1.0
    lora_trigger: str = ""       # its trigger word(s), put first in the prompt
    palette: str = ""            # the colours this species is drawn in (skin, hair, eyes, clothing): added to every member's picture prompt
    clothing: str = ""           # what this species wears, as a style: added to every member's picture prompt
    combat: str = ""             # what it wears in fights (the Actions pictures and fight scenes): used instead of the clothing style
    negative: str = ""           # words to keep OUT of this species' pictures (added to the negative prompt)
    gender: str = ""             # "" = any, or female / male / hermaphrodite / unisex / other (every member is drawn that way)
    gender_note: str = ""        # for "other": what it is, in words and tags; for the rest an optional extra note


class SpeciesIn(BaseModel):
    species: list[SpeciesItemIn]


@app.put("/api/stories/{sid}/species")
def update_species(sid: str, body: SpeciesIn):
    """The story's species: a description of what is true of the whole species (added to every member's picture prompt), the picture maker they use by default, and
    the reference picture (kept). A species removed from the list loses its entry; the characters keep their species name."""
    s = _story(sid)
    old = s.get("species") or {}
    new = {}
    for it in body.species:
        name = " ".join(it.name.split())[:40]
        if not name:
            continue
        key = name.lower()
        prev = old.get(key, {})
        new[key] = {"name": name, "description": it.description.strip()[:800], "traits": it.traits.strip()[:1200], "maker": it.maker.strip()[:120],
                    "lora": it.lora.strip()[:200], "lora_strength": max(-2.0, min(2.0, float(it.lora_strength or 1.0))), "lora_trigger": " ".join(it.lora_trigger.split())[:120],
                    "palette": it.palette.strip()[:400], "clothing": it.clothing.strip()[:400], "combat": it.combat.strip()[:400], "negative": it.negative.strip()[:400],
                    "gender": it.gender if it.gender in GENDER_CHOICES else "", "gender_note": " ".join(it.gender_note.split())[:200],
                    "reference_url": prev.get("reference_url", ""), "from": prev.get("from", ""), "refs": dict(prev.get("refs") or {}), **({"auto": True} if prev.get("auto") else {})}
    for key in old.keys() - new.keys():
        for u in _ref_files(old[key]):
            if (f := _portrait_file(u)):
                f.unlink(missing_ok=True)
    s["species"] = new
    store.save_story(s)
    return s


SPECIES_SYSTEM = ("You write the reference entry for one species (or race, or kind of being) of an interactive story, from the story prompt and what is known of its members. "
                  "Reply with ONLY JSON: {\"look\": \"...\", \"traits\": \"...\", \"palette\": \"...\", \"clothing\": \"...\", \"combat\": \"...\", \"negative\": \"...\", \"gender\": \"...\", \"gender_note\": \"...\"}. "
                  "\"look\": what is visibly true of EVERY member, for an image generator: skin or covering, eyes, ears, horns or crests, build and proportions, typical clothing; under 60 words, no names, nothing explicit. "
                  "\"traits\": what the narrator must keep true of the species in the story: abilities, weaknesses, senses, lifespan, culture, how others treat them; under 90 words, plain sentences. "
                  "\"palette\": the colours this species is usually drawn in (skin, hair, eyes, what they wear), under 25 words, as plain colour words. "
                  "\"clothing\": the everyday clothing style of this species (cut, materials, gear, how formal), under 25 words. "
                  "\"combat\": what this species wears into a fight (armour, harness, gear), under 25 words; if the story gives no combat clothing, an empty string. palette, clothing and combat may all be empty strings when the story gives nothing. "
                  "\"negative\": comma-separated words an image generator must avoid for this species, naming features it does NOT have that a model might add by default (for example human ears, tail, fur, hair), under 15 words; empty if unclear. "
                  "\"gender\": one of \"female\", \"male\", \"hermaphrodite\", \"unisex\" (no male or female distinction), \"other\", or \"\" - fill it ONLY when the story says every member of the species is that way; \"\" for a species with both sexes. "
                  "\"gender_note\": a few words explaining it, or for \"other\" what it is; empty otherwise. "
                  "Use only what the story prompt and the members' descriptions support; if the story says little, keep it short rather than inventing a lot.")


async def _draft_species(s: dict, cfg: dict, key: str, sp: dict) -> dict:
    """The helper model's draft of a species' options (look, story traits, palette, clothing, combat clothing, negative words, gender) from the story prompt and its members."""
    members = [c for c in s.get("cast", []) if ((c.get("species") or "").strip().lower() or "human") == key.strip().lower()]
    who = "\n".join(f"- {c['name']}: {(c.get('appearance') or '').strip()[:300]}" for c in members[:8]) or "(no characters of this species yet)"
    user = (f"SPECIES: {sp['name']}\n\nMEMBERS SO FAR:\n{who}\n\nCURRENT NOTES (keep what is right):\nlook: {sp.get('description', '')}\ntraits: {sp.get('traits', '')}\npalette: {sp.get('palette', '')}\nclothing: {sp.get('clothing', '')}\ncombat: {sp.get('combat', '')}\nnegative: {sp.get('negative', '')}\ngender: {sp.get('gender', '')} {sp.get('gender_note', '')}"
            f"\n\nSTORY: {s['title']}\n{s.get('base_prompt', '')[:7000]}")
    prov, model = _role(cfg, s, "recaps", "species")
    out = await providers.complete(prov, model, SPECIES_SYSTEM, [{"role": "user", "content": user}], temperature=0.3, max_tokens=900, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    data = _json_in(out)
    if not isinstance(data, dict) or not (data.get("look") or data.get("traits")):
        raise HTTPException(502, "The helper model did not return a usable description. Try again.")
    g = str(data.get("gender") or "").strip().lower()
    one = lambda k, n: " ".join(str(data.get(k) or "").split())[:n]
    return {"description": one("look", 800), "traits": one("traits", 1200), "palette": one("palette", 400), "clothing": one("clothing", 400), "combat": one("combat", 400),
            "negative": one("negative", 400), "gender": g if g in GENDER_CHOICES else "", "gender_note": one("gender_note", 200)}


@app.post("/api/stories/{sid}/species/{key}/write")
async def write_species(sid: str, key: str):
    """Draft every option of a species (picture description, story traits, palette, clothing, combat clothing, negative words, gender) from the story prompt and its members' looks
    (nothing is saved: the page puts them in the boxes to edit)."""
    s, cfg = _story(sid), store.load_config()
    sp = (s.get("species") or {}).get(key.strip().lower())
    if not sp:
        raise HTTPException(404, "That species is not in this story.")
    return await _draft_species(s, cfg, key, sp)


async def _fill_blank_species(sid: str) -> None:
    """A species the narrator or helper added without describing it (marked auto) gets its options drafted from the story, once. Only empty boxes are filled."""
    try:
        s, cfg = _story(sid), store.load_config()
        todo = [k for k, sp in (s.get("species") or {}).items() if sp.get("auto") and not any(str(sp.get(f) or "").strip() for f in ("description", "traits", "palette", "clothing", "combat", "negative", "gender"))]
        for key in todo[:2]:
            draft = await _draft_species(s, cfg, key, s["species"][key])
            fresh = _story(sid)
            sp = (fresh.get("species") or {}).get(key)
            if not sp:
                continue
            for f, v in draft.items():
                if v and not str(sp.get(f) or "").strip():
                    sp[f] = v
            sp.pop("auto", None)
            store.save_story(fresh)
    except Exception:
        pass            # a convenience: the species card's "Fill everything from the story" button does the same by hand


class SpeciesRefIn(BaseModel):
    slug: str
    slot: str = "main"          # main, male, female, daily or combat


@app.post("/api/stories/{sid}/species/{key}/reference")
def set_species_reference(sid: str, key: str, body: SpeciesRefIn):
    """Use one character's picture as the reference of this species (the first picture drawn does this by itself)."""
    s = _story(sid)
    sp = (s.get("species") or {}).get(key.lower())
    if not sp:
        raise HTTPException(404, "Unknown species")
    ch = _char(s, body.slug)
    moods = ch.get("moods") or {}
    url = next((moods[m] for m in ("normal 1", "default", "normal") if moods.get(m)), next(iter(moods.values()), ""))
    if not url:
        raise HTTPException(400, f"{ch['name']} has no picture yet.")
    ref = _copy_species_reference(s, {**ch, "species": sp["name"]}, url)
    if not ref:
        raise HTTPException(404, "That picture is missing.")
    _ref_put(sp, body.slot, ref, ch["slug"])
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/species/{key}/image")
async def upload_species_reference(sid: str, key: str, request: Request, slot: str = "main"):
    """Body is the raw picture file: one of this species' reference pictures (slot = main, male, female, daily or combat)."""
    s = _story(sid)
    sp = (s.get("species") or {}).get(key.strip().lower())
    if not sp:
        raise HTTPException(404, "Unknown species")
    if slot not in SPECIES_SLOTS:
        raise HTTPException(400, "Unknown reference slot.")
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    if not ext:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image")
    data = await request.body()
    if not data or len(data) > MAX_IMAGE:
        raise HTTPException(413, "Image must be between 1 byte and 8 MB")
    folder = store.PORTRAITS / sid / "species"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{_slug(sp['name'])}-{slot}-{int(time.time() * 1000)}.{ext}"
    dest.write_bytes(data)
    _ref_put(sp, slot, f"/portraits/{sid}/species/{dest.name}")
    store.save_story(s)
    return s


class SpeciesRedrawIn(BaseModel):
    maker: str | None = None      # draw with this maker (same spellings as a species' maker); None = the species' own, else the story's
    description: str | None = None
    count: int = 4
    lora: str | None = None           # the species LoRA to draw with (None = the saved one)
    lora_strength: float | None = None
    lora_trigger: str | None = None
    palette: str | None = None        # unsaved box values (None = the saved ones)
    clothing: str | None = None
    combat: str | None = None         # draw the reference in the combat clothing instead of the everyday one
    gender: str | None = None
    gender_note: str | None = None
    negative: str | None = None
    slot: str = "main"                # which reference to draw: main (a typical member), male, female, daily (everyday clothing) or combat (fighting gear)


def _species_cands(sid: str, sp: dict) -> list[Path]:
    folder = store.PORTRAITS / sid / "species"
    return sorted(folder.glob(f"{_slug(sp['name'])}-cand-*")) if folder.is_dir() else []


@app.post("/api/stories/{sid}/species/{key}/redraw")
async def redraw_species_reference(sid: str, key: str, body: SpeciesRedrawIn):
    """Draw a few candidate reference pictures of a typical member from the species' description (no reference pictures) and return them to pick from.
    Nothing changes until one is picked (`/pick`)."""
    s, cfg = _story(sid), store.load_config()
    sp = (s.get("species") or {}).get(key.strip().lower())
    if not sp:
        raise HTTPException(404, "Unknown species")
    desc = (body.description if body.description is not None else sp.get("description") or "").strip()
    if not desc:
        raise HTTPException(400, "Write what is true of the whole species first (skin, eyes, crests, build, clothing): that is what the picture is drawn from.")
    maker = body.maker if body.maker is not None else sp.get("maker", "")
    pal = (body.palette if body.palette is not None else sp.get("palette") or "").strip()
    clo = (body.clothing if body.clothing is not None else sp.get("clothing") or "").strip()
    neg = (body.negative if body.negative is not None else sp.get("negative") or "").strip()
    slot = body.slot if body.slot in SPECIES_SLOTS else "main"
    cmb = (body.combat if body.combat is not None else sp.get("combat") or "").strip() if slot == "combat" else ""      # only the combat picture wears the fighting gear
    if slot == "combat" and not cmb:
        raise HTTPException(400, "Write this species' combat clothing first: that is what the picture is drawn in.")
    gen = {"gender": (body.gender if body.gender is not None else sp.get("gender") or ""), "gender_note": (body.gender_note if body.gender_note is not None else sp.get("gender_note") or "")}
    who = f"A typical {sp['name']}"
    if slot in ("male", "female"):      # one sex of a species that has both
        gen = {"gender": slot, "gender_note": gen["gender_note"] if gen["gender"] == slot else ""}
        who = f"A typical {slot} {sp['name']}"
    show = {"daily": " Show their everyday clothing clearly.", "combat": " Show their fighting gear clearly."}.get(slot, "")
    fake = {"name": who, "slug": "species-" + _slug(sp["name"]), "appearance": desc + _species_style({"palette": pal, "clothing": clo, "combat": cmb, **gen}, action=bool(cmb)) + show,
            "species": "", "maker": maker, "moods": {}, "_nostyle": True, "_gender": gen}
    lora = (body.lora if body.lora is not None else sp.get("lora") or "").strip()
    trig = (body.lora_trigger if body.lora_trigger is not None else sp.get("lora_trigger") or "").strip()
    if lora and trig:
        fake["appearance"] = f"{trig}, {fake['appearance']}"
    plan = await _portrait_plan(s, cfg, fake, "default")
    if lora:
        plan["prov"] = _add_lora(plan["prov"], lora, body.lora_strength if body.lora_strength is not None else sp.get("lora_strength"), trig)
    plan["negative"] = (plan["negative"] + ", " if plan["negative"] else "") + "multiple people, two people, crowd, duplicate, multiple views, character sheet, 2girls, 2boys" + (", " + neg if neg else "")      # one typical member, alone, without this species' own banned words
    for f in _species_cands(sid, sp):      # an earlier set that was never picked from
        f.unlink(missing_ok=True)
    n = max(1, min(int(body.count), 6))

    async def one():
        try:
            return await images.generate(plan["prov"], plan["prompt"], plan["negative"], plan["shape"], [], seed=random.randint(1, 2**31 - 1))
        except images.ImageError as e:
            return e
    if plan["prov"].get("type") == "comfyui":       # one graphics card: one at a time
        res = [await one() for _ in range(n)]
    else:
        res = await asyncio.gather(*[one() for _ in range(n)])
    folder = store.PORTRAITS / sid / "species"
    folder.mkdir(parents=True, exist_ok=True)
    urls, err = [], None
    for i, r in enumerate(res):
        if isinstance(r, Exception):
            err = err or r
            continue
        data, ext = r
        dest = folder / f"{_slug(sp['name'])}-cand-{int(time.time() * 1000)}-{i}.{ext}"
        dest.write_bytes(data)
        urls.append(f"/portraits/{sid}/species/{dest.name}")
    if not urls:
        raise HTTPException(502, str(err) if err else "Nothing was drawn.")
    return {"candidates": urls}


class SpeciesPickIn(BaseModel):
    url: str = ""        # the candidate to keep as the reference; empty = discard them all
    slot: str = "main"   # which reference it becomes


@app.post("/api/stories/{sid}/species/{key}/pick")
def pick_species_reference(sid: str, key: str, body: SpeciesPickIn):
    s = _story(sid)
    sp = (s.get("species") or {}).get(key.strip().lower())
    if not sp:
        raise HTTPException(404, "Unknown species")
    cands = _species_cands(sid, sp)
    chosen = next((f for f in cands if body.url and f"/portraits/{sid}/species/{f.name}" == body.url.split("?")[0]), None)
    if body.url and not chosen:
        raise HTTPException(404, "That picture is no longer there. Redraw again.")
    if chosen:
        slot = body.slot if body.slot in SPECIES_SLOTS else "main"
        final = chosen.with_name(chosen.name.replace("-cand-", f"-{slot}-" if slot != "main" else "-", 1))
        chosen.rename(final)
        _ref_put(sp, slot, f"/portraits/{sid}/species/{final.name}")
        store.save_story(s)
    for f in cands:
        f.unlink(missing_ok=True)
    return s


@app.delete("/api/stories/{sid}/species/{key}/reference")
def clear_species_reference(sid: str, key: str, slot: str = "main"):
    s = _story(sid)
    sp = (s.get("species") or {}).get(key.lower())
    if not sp:
        raise HTTPException(404, "Unknown species")
    _ref_put(sp, slot, "")
    store.save_story(s)
    return s


class TagsIn(BaseModel):
    tags: str | None = None       # the character's everyday picture tags (None = leave as they are)
    adult: str | None = None      # tags used ONLY for adult pictures (None = leave as they are; empty = back to the everyday tags without their clothing)


def _clean_tags(v: str) -> str:
    return ", ".join(x.strip() for x in str(v).replace("\n", ",").split(",") if x.strip())[:1500]


def _tags_info(s: dict, slug: str) -> dict:
    ch = _char(s, slug)
    own = (ch.get("tags") or "").strip()
    cached = (s.get("tag_cache") or {}).get(_tag_key(s, s.get("art") or {}, {**ch, "appearance": _full_appearance(s, ch)}), "") if not own else ""
    return {"tags": own or cached, "custom": bool(own), "saved": bool(own or cached), "adult": (ch.get("tags_adult") or "").strip()}


@app.get("/api/stories/{sid}/cast/{slug}/tags")
def get_tags(sid: str, slug: str):
    """The picture tags used for this character with tag-style picture models (written once by the helper model, or by you). No model call."""
    return _tags_info(_story(sid), slug)


@app.put("/api/stories/{sid}/cast/{slug}/tags")
def put_tags(sid: str, slug: str, body: TagsIn):
    """Your own tags for this character (replaces the helper's; empty = go back to the helper's)."""
    s = _story(sid)
    ch = _char(s, slug)
    if body.tags is not None:
        ch["tags"] = _clean_tags(body.tags)
    if body.adult is not None:
        ch["tags_adult"] = _clean_tags(body.adult)
    store.save_story(s)
    return _tags_info(s, slug)


@app.post("/api/stories/{sid}/cast/{slug}/tags/rebuild")
async def rebuild_tags(sid: str, slug: str):
    """Have the helper model write this character's tags again from their description (one small call). Your own tags are replaced."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    if not (ch.get("appearance") or "").strip():
        raise HTTPException(400, "Describe how this character looks first.")
    ch["tags"] = ""
    art = await _art_with_setting(s, cfg)
    full = {**ch, "appearance": _full_appearance(s, ch)}
    (s.get("tag_cache") or {}).pop(_tag_key(s, art, full), None)
    store.save_story(s)
    usage.set_ctx(sid, "image prompt")
    await _character_tags(_story(sid), cfg, art, full)
    return _tags_info(_story(sid), slug)


@app.post("/api/stories/{sid}/cast/{slug}/events")
def add_event(sid: str, slug: str, body: EventIn):
    s = _story(sid)
    ch = _char(s, slug)
    if not body.text.strip():
        raise HTTPException(400, "Write what happened")
    ch.setdefault("events", []).append(_ev(body.when or "", body.text, None, False))
    store.save_story(s)
    return s


@app.put("/api/stories/{sid}/cast/{slug}/events/{eid}")
def edit_event(sid: str, slug: str, eid: str, body: EventIn):
    s = _story(sid)
    ev = next((e for e in _char(s, slug).get("events", []) if e["id"] == eid), None)
    if not ev:
        raise HTTPException(404, "Event not found")
    ev["when"], ev["text"], ev["auto"] = body.when.strip(), body.text.strip(), False   # an edited event is yours now
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/events/{eid}")
def delete_event(sid: str, slug: str, eid: str):
    s = _story(sid)
    ch = _char(s, slug)
    ch["events"] = [e for e in ch.get("events", []) if e["id"] != eid]
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/cast/{slug}/events/rebuild")
async def rebuild_events(sid: str, slug: str):
    """Build this character's event log from the story so far (summary + replies). Replaces automatic entries; yours are kept."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    ctx = _event_context(s, ch["name"])
    if not ctx:
        raise HTTPException(404, f"The story text doesn't mention {ch['name']} yet.")
    prov, model = _events_model(cfg, s, "key events rebuild")
    system = ("From story material, write the KEY events in one character's story, in story order: first meeting, injuries, deaths or "
              "transformations, betrayals, confessions, promises, relationship changes, important decisions and discoveries. Skip routine actions. "
              "Each passage is tagged with its [Turn N]; use those tags for 'when'. At most 25 events, one short past-tense sentence each. "
              'Reply with ONLY JSON: {"events": [{"when": "Turn 40", "event": "..."}]}')
    out = await providers.complete(prov, model, system, [{"role": "user", "content": f"Character: {ch['name']}\n\nMaterial:\n{ctx}"}],
                                   temperature=0.2, max_tokens=2500, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    events = j.get("events") if isinstance(j, dict) else None
    if not isinstance(events, list):
        raise HTTPException(502, "The text model did not return an event list. Try again.")
    s = _story(sid)
    ch = _char(s, slug)
    mine = [e for e in ch.get("events", []) if not e.get("auto")]
    built = []
    for e in events[:25]:
        txt = str(e.get("event", "")).strip()
        if txt:
            built.append(_ev(str(e.get("when", "")).strip(), txt, None, True))
    key = lambda e: (int(re.search(r"\d+", e["when"]).group()) if re.search(r"\d+", e["when"] or "") else 10**6)
    ch["events"] = sorted(mine + built, key=key)
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/cast/{slug}/bio-suggest")
async def suggest_bio(sid: str, slug: str):
    """Write a short story bio (role, personality, relationships) from what the story says about this character."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    ctx = _context_about(s, ch["name"])
    if not ctx:
        raise HTTPException(404, f"The story text doesn't mention {ch['name']} yet, so there is nothing to base a bio on. Type one in.")
    prov, model = _events_model(cfg, s, "bio")
    system = ("You write a short character bio for a story's cast list: who they are, their role, personality, motives and key relationships, "
              "in 2 to 4 sentences. Use only what the text states or clearly implies. Reply with ONLY JSON: {\"bio\": \"...\"}.")
    out = await providers.complete(prov, model, system, [{"role": "user", "content": f"Character: {ch['name']}\n\nWhat the story says:\n{ctx}"}],
                                   temperature=0.3, max_tokens=400, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    text = str(j.get("bio", "")).strip() if isinstance(j, dict) else ""
    if not text:
        raise HTTPException(502, "The text model did not return a bio. Try again, or type one in.")
    return {"bio": text}


SHEET_MIN_REPLIES = 15      # fewer narrator replies than this, or fewer appearances of the character than SHEET_MIN_MENTIONS: too early to fill a sheet from the story
SHEET_MIN_MENTIONS = 5


def _sheet_stats(s: dict, ch: dict) -> dict:
    pat = re.compile(rf"\b{re.escape(ch['name'].split()[0])}\b", re.IGNORECASE)
    replies = [t for t in s.get("turns", []) if t.get("role") == "assistant"]
    mentions = sum(1 for t in replies if pat.search(t["text"]))
    reasons = []
    if len(replies) < SHEET_MIN_REPLIES:
        reasons.append(f"only {len(replies)} narrator replies so far (at least {SHEET_MIN_REPLIES} are better)")
    if mentions < SHEET_MIN_MENTIONS:
        reasons.append(f"{ch['name']} appears in only {mentions} of them (at least {SHEET_MIN_MENTIONS} are better)")
    return {"replies": len(replies), "mentions": mentions, "too_early": bool(reasons), "reasons": reasons}


@app.get("/api/stories/{sid}/cast/{slug}/sheet-info")
def sheet_info(sid: str, slug: str):
    """How much story there is to fill a character's whole sheet from (free): the dialog warns when it is too early."""
    s = _story(sid)
    return _sheet_stats(s, _char(s, slug))


SHEET_SYSTEM = (
    "You fill in a story character's whole sheet from what the story itself has shown. Use ONLY what the material states or clearly implies; never invent. "
    "A field the story does not support must be an empty string (or an empty list). Fields: "
    "'appearance' = a purely visual description for a picture maker: apparent age, build, hair, eyes, face, usual clothing, distinguishing features; safe for work; "
    "'personality' = one short line on how they act and speak; "
    "'bio' = 3 to 5 sentences: who they are, their role, motives, history so far and key relationships; "
    "'address' = who calls them what and how they address others, only if the story shows it (for example 'Most people say Warden; only old friends say Ottilie'); "
    "'aka' = other names, nicknames or titles the story uses for them (a list); "
    "'species' = only when they are not human (otherwise an empty string). "
    "Keep what the CURRENT SHEET already says when the material agrees with it; correct it only when the story clearly shows otherwise. "
    'Reply with ONLY JSON: {"appearance": "...", "personality": "...", "bio": "...", "address": "...", "aka": ["..."], "species": ""}.')


@app.post("/api/stories/{sid}/cast/{slug}/sheet-suggest")
async def suggest_sheet(sid: str, slug: str):
    """Suggest every field of a character's sheet from the story so far (one text-model call). Nothing is saved: the player reviews each field first."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    ctx = _event_context(s, ch["name"], limit=14000) or _context_about(s, ch["name"], limit=6000)
    if not ctx:
        raise HTTPException(404, f"The story text doesn't mention {ch['name']} yet, so there is nothing to fill the sheet from.")
    cur = {k: ch.get(k, "") for k in ("appearance", "personality", "bio", "address", "species")}
    cur["aka"] = ch.get("aka", [])
    events = "\n".join(f"- {e.get('when', '')}: {e.get('text', '')}" for e in ch.get("events", [])[:30])
    lines = "\n".join(prompt_lines(sid, slug)["lines"])
    user = (f"Character: {ch['name']}\n\nCURRENT SHEET:\n{json.dumps(cur, ensure_ascii=False)}\n\nKEY EVENTS ALREADY LOGGED:\n{events or '(none)'}\n\n"
            f"WHAT THE STORY PROMPT SAYS ABOUT THEM:\n{lines or '(nothing)'}\n\nWHAT THE STORY HAS SHOWN (passages mentioning them):\n{ctx}")
    prov, model = _events_model(cfg, s, "character sheet")
    out = await providers.complete(prov, model, SHEET_SYSTEM, [{"role": "user", "content": user}], temperature=0.2, max_tokens=1500, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    if not isinstance(j, dict):
        raise HTTPException(502, "The text model did not return a character sheet. Try again.")
    one = lambda v, n: " ".join(str(v or "").split())[:n]
    aka = [one(a, 40) for a in (j.get("aka") if isinstance(j.get("aka"), list) else []) if one(a, 40) and one(a, 40).lower() != ch["name"].lower()][:6]
    species = one(j.get("species"), 40)
    return {"fields": {"appearance": one(j.get("appearance"), 700), "personality": one(j.get("personality"), 300), "bio": one(j.get("bio"), 1000),
                       "address": one(j.get("address"), 600), "aka": ", ".join(aka), "species": "" if _is_human(species) else species},
            "current": {**{k: cur[k] for k in ("appearance", "personality", "bio", "address", "species")}, "aka": ", ".join(cur["aka"])}, **_sheet_stats(s, ch)}


@app.get("/api/stories/{sid}/cast/{slug}/prompt-lines")
def prompt_lines(sid: str, slug: str):
    """What the story prompt itself says about this character (free): a starting point for the bio."""
    s = _story(sid)
    ch = _char(s, slug)
    pat = re.compile(rf"\b{re.escape(ch['name'].split()[0])}\b", re.IGNORECASE)
    lines = [re.sub(r"[*_`]", "", ln).strip(" -•") for ln in re.split(r"\n+", s.get("base_prompt", "")) if pat.search(ln) and 20 < len(ln) < 900]
    return {"lines": lines[:3]}


# ---------------- new-character art: suggestions, candidates, choosing, mood sets (background jobs) ----------------
_jobs: dict[str, dict] = {}
_image_lock = asyncio.Lock()   # one picture at a time, so a local GPU is never asked for two at once


def _new_job(kind: str, sid: str, total: int) -> dict:
    for k in [k for k, j in _jobs.items() if time.time() - j["started"] > 3600]:
        _jobs.pop(k)
    job = {"id": uuid.uuid4().hex[:10], "kind": kind, "story": sid, "status": "running", "done": 0, "total": total,
           "current": "", "error": "", "result": {}, "started": time.time()}
    _jobs[job["id"]] = job
    return job


async def _run_job(job: dict, work) -> None:
    images.JOB_STARTED.set(job["started"])
    async with _image_lock:
        if images._stopped(job["started"]):
            job["status"], job["error"], job["current"] = "error", "Stopped.", ""
            return
        try:
            with localrt.hold():      # ComfyUI stays up for the whole job, not only while each picture is drawn
                await work(job)
            job["status"] = "done"
        except HTTPException as e:
            job["status"], job["error"] = "error", str(e.detail)
        except Exception as e:  # shown to the player instead of failing silently
            job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
        job["current"] = ""


@app.post("/api/images/stop")
async def stop_pictures():
    """Stop button: drop every queued picture and interrupt the one being drawn (local ComfyUI)."""
    n = sum(1 for j in _jobs.values() if j["status"] == "running") + len(_auto_queue)
    _auto_queue.clear()       # videos waiting for auto-animate are dropped too
    await images.stop_all()
    return {"stopping": n}


# ---------------- videos in place of pictures ----------------
# A video is kept beside the picture it belongs to (same folder and name, .mp4 / .webm) and a small index says which picture has one.
# The picture itself stays: it is the face reference for later drawings and the still shown while a clip loads.
# Everywhere that picture appears, the page plays the clip instead (muted, looping).
VIDEO_TYPES = {"video/mp4": "mp4", "video/webm": "webm"}
MAX_VIDEO = 80 * 1024 * 1024
VIDEO_INDEX = store.DATA / "videos.json"


def _pic_path(url: str) -> tuple[Path | None, str]:
    """(file on disk, clean url without ?query) for a /portraits/ or /images/ picture."""
    clean = (url or "").split("?")[0]
    f = _local_file(clean, store.PORTRAITS, "/portraits/") or _local_file(clean, store.IMAGES, "/images/")
    return f, clean


def _video_index(prune: bool = True) -> dict:
    try:
        idx = json.loads(VIDEO_INDEX.read_text())
    except (OSError, ValueError):
        idx = {}
    if not prune:
        return idx
    kept = {k: v for k, v in idx.items() if (_pic_path(k)[0] or Path("/nonexistent")).exists() and (_pic_path(v)[0] or Path("/nonexistent")).exists()}
    if kept != idx:
        store._write(VIDEO_INDEX, kept)
    return kept


VIDEO_HIDDEN = store.DATA / "videos_hidden.json"       # picture url -> its clip, while the player has chosen to show the still instead


def _hidden_videos() -> dict:
    try:
        return json.loads(VIDEO_HIDDEN.read_text())
    except (OSError, ValueError):
        return {}


def _earlier_clips(f: Path) -> list[Path]:
    """Every earlier clip kept for a picture (a clip that was replaced is never deleted), newest first."""
    found = [*f.parent.glob(f"{glob.escape(f.stem)}.earlier*.mp4"), *f.parent.glob(f"{glob.escape(f.stem)}.earlier*.webm")]
    return sorted(found, key=lambda x: x.stat().st_mtime, reverse=True)


MAX_EARLIER = 10


def _keep_earlier(f: Path, old: Path) -> None:
    """Set a clip aside as an earlier version (the oldest beyond MAX_EARLIER go)."""
    old.rename(old.with_name(f"{f.stem}.earlier-{int(time.time() * 1000)}{old.suffix}"))
    for extra in _earlier_clips(f)[MAX_EARLIER:]:
        extra.unlink(missing_ok=True)


def _attach_video(url: str, data: bytes) -> dict:
    f, clean = _pic_path(url)
    if not f or not f.exists():
        raise HTTPException(404, "That picture is not here. Add the picture first, then its video.")
    ext, _ = images.sniff_video(data)
    for old in [*f.parent.glob(f"{glob.escape(f.stem)}.mp4"), *f.parent.glob(f"{glob.escape(f.stem)}.webm")]:      # the clip being replaced is kept as an earlier version, never deleted
        _keep_earlier(f, old)
    vf = f.with_suffix("." + ext)
    vf.write_bytes(data)
    root, prefix = (store.PORTRAITS, "/portraits/") if clean.startswith("/portraits/") else (store.IMAGES, "/images/")
    idx = _video_index(False)
    hid = _hidden_videos(); hid.pop(clean, None); store._write(VIDEO_HIDDEN, hid)      # a new clip shows at once
    idx[clean] = prefix + vf.relative_to(root).as_posix() + f"?v={int(time.time())}"
    store._write(VIDEO_INDEX, idx)
    return idx


@app.get("/api/videos")
def list_videos():
    return _video_index()


@app.post("/api/videos")
async def upload_video(request: Request, url: str):
    """Body is the raw .mp4 / .webm file; `url` is the picture it belongs to."""
    data = await request.body()
    if not data or len(data) > MAX_VIDEO:
        raise HTTPException(413, "The video must be between 1 byte and 80 MB. Short looping clips work best.")
    try:
        images.sniff_video(data)
    except images.ImageError as e:
        raise HTTPException(415, str(e))
    return _attach_video(url, data)


def _bin_owner(clean: str) -> tuple[str, dict] | None:
    """(story id, labels) when this picture belongs to a story, so its video can go to that story's picture bin. Covers, avatars and library pictures have no bin."""
    m = re.match(r"/(?:portraits|images)/([0-9a-z]+)/(?:chars/([^/]+)/)?", clean)
    if not m or not (store.STORIES / f"{m.group(1)}.json").exists():
        return None
    sid, slug = m.group(1), m.group(2) or ""
    ch = next((c for c in _story(sid).get("cast", []) if c.get("slug") == slug), None)
    label = (picturebin.slots(ch).get(clean) or {}).get("mood", "") if ch else ""
    return sid, {"label": label, "slug": slug if ch else "", "char": ch["name"] if ch else ""}


@app.delete("/api/videos")
def delete_video(url: str):
    """Remove a picture's clip (the shown one, a hidden one and the kept earlier one). The picture itself is never touched."""
    f, clean = _pic_path(url)
    story_pic = _bin_owner(clean)
    if f and story_pic:
        picturebin.put_video(story_pic[0], clean, **story_pic[1])
        return _video_index(False)
    idx = _video_index(False)
    hid = _hidden_videos()
    for vurl in (idx.pop(clean, None), hid.pop(clean, None)):
        if vurl and (vf := _pic_path(vurl)[0]):
            vf.unlink(missing_ok=True)
    if f:
        for e in _earlier_clips(f):
            e.unlink(missing_ok=True)
    store._write(VIDEO_INDEX, idx)
    store._write(VIDEO_HIDDEN, hid)
    return idx


@app.get("/api/videos/extra")
def video_extra():
    """What the video controls need besides the shown clips: pictures whose clip is switched off (still shown), and pictures that have an earlier clip kept."""
    hid = {k: v for k, v in _hidden_videos().items() if (_pic_path(v)[0] or Path("/nonexistent")).exists()}
    earlier = []
    for k in {*_video_index(False), *hid}:
        f = _pic_path(k)[0]
        if f and _earlier_clips(f):
            earlier.append(k)
    return {"hidden": hid, "earlier": earlier}


@app.post("/api/videos/show")
def show_video(url: str, show: bool = True):
    """Switch between a picture's still and its clip. Nothing is deleted: both stay saved."""
    f, clean = _pic_path(url)
    idx, hid = _video_index(False), _hidden_videos()
    if show:
        if clean in hid:
            idx[clean] = hid.pop(clean)
    elif clean in idx:
        hid[clean] = idx.pop(clean)
    store._write(VIDEO_INDEX, idx)
    store._write(VIDEO_HIDDEN, hid)
    return {"ok": True}


@app.get("/api/videos/earlier")
def list_earlier_videos(url: str):
    """The earlier clips kept for a picture, newest first, for the picker."""
    f, clean = _pic_path(url)
    if not f:
        raise HTTPException(404, "That picture is not here.")
    root, prefix = (store.PORTRAITS, "/portraits/") if clean.startswith("/portraits/") else (store.IMAGES, "/images/")
    return [{"id": e.name, "url": prefix + e.relative_to(root).as_posix() + f"?v={int(e.stat().st_mtime)}", "size": e.stat().st_size, "when": int(e.stat().st_mtime)} for e in _earlier_clips(f)]


@app.get("/api/stories/{sid}/cast/{slug}/earlier-videos")
def character_earlier_videos(sid: str, slug: str):
    """Every replaced (earlier) clip of this character's pictures (usual, earlier-version, outfit and place pictures), newest first, for the Earlier videos group of the Images tab."""
    s = _story(sid)
    ch = _char(s, slug)
    pics: list[tuple[str, str]] = [(u, m) for m, u in (ch.get("moods") or {}).items()]
    pics += [(u, f"{m} (earlier picture)") for m, us in (ch.get("alts") or {}).items() for u in us]
    pics += [(u, f"{m} · {o}") for o, d in (ch.get("outfit_pics") or {}).items() for m, u in (d or {}).items()]
    names = {_place_key(x["name"]): x["name"] for x in s.get("places", [])}
    pics += [(u, f"{m} · {names.get(k.split('@')[0], k.split('@')[0])}{' (' + k.split('@')[1] + ')' if '@' in k else ''}") for k, d in (ch.get("place_pics") or {}).items() for m, u in (d or {}).items()]
    out, seen = [], set()
    for u, label in pics:
        f, clean = _pic_path(u)
        if not f or clean in seen:
            continue
        seen.add(clean)
        root, prefix = (store.PORTRAITS, "/portraits/") if clean.startswith("/portraits/") else (store.IMAGES, "/images/")
        for e in _earlier_clips(f):
            out.append({"picture": clean, "label": label, "id": e.name, "url": prefix + e.relative_to(root).as_posix() + f"?v={int(e.stat().st_mtime)}", "size": e.stat().st_size, "when": int(e.stat().st_mtime)})
    return sorted(out, key=lambda x: x["when"], reverse=True)


@app.delete("/api/videos/earlier")
def delete_earlier_video(url: str, id: str):
    """Delete one earlier clip of a picture (the shown clip and the other earlier ones stay)."""
    f, _ = _pic_path(url)
    e = next((c for c in _earlier_clips(f) if c.name == id), None) if f else None
    if not e:
        raise HTTPException(404, "There is no such earlier video for this picture.")
    story_pic = _bin_owner(_pic_path(url)[1])
    if story_pic:
        picturebin.put_video(story_pic[0], url, only=e.name, **story_pic[1])
    else:
        e.unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/videos/swap-earlier")
def swap_earlier_video(url: str, id: str = ""):
    """Use an earlier clip (the newest one if no id is given); the clip being shown is kept as an earlier one in its place."""
    f, clean = _pic_path(url)
    if not f:
        raise HTTPException(404, "That picture is not here.")
    clips = _earlier_clips(f)
    e = next((c for c in clips if c.name == id), None) if id else (clips[0] if clips else None)
    if not e:
        raise HTTPException(404, "There is no such earlier video for this picture.")
    tmp = f.with_name(f"{f.stem}.swap{e.suffix}")
    e.rename(tmp)
    for cur in [*f.parent.glob(f"{glob.escape(f.stem)}.mp4"), *f.parent.glob(f"{glob.escape(f.stem)}.webm")]:
        _keep_earlier(f, cur)
    new = f.with_suffix(e.suffix)
    tmp.rename(new)
    root, prefix = (store.PORTRAITS, "/portraits/") if clean.startswith("/portraits/") else (store.IMAGES, "/images/")
    idx, hid = _video_index(False), _hidden_videos()
    hid.pop(clean, None)
    idx[clean] = prefix + new.relative_to(root).as_posix() + f"?v={int(time.time())}"
    store._write(VIDEO_INDEX, idx)
    store._write(VIDEO_HIDDEN, hid)
    return {"ok": True}


class AnimateIn(BaseModel):
    url: str
    motion_strength: str = ""      # "", "gentle", "normal" or "strong" (the Animate box); empty = automatic
    motion: str = ""
    story: str = ""
    adult: bool | None = None      # None = decided from the picture's saved prompt and the motion words
    lora_strengths: dict[str, float] | None = None      # the LoRA sliders (positions and finishes): a dict = use and remember it, None = use what is remembered
    prompt: str | None = None      # the full video prompt the player typed: text = use it and keep it as this picture's default, "" = forget the saved one, None = use the saved one if there is one
    style: str = ""                # "new" (ready-made / full prompts with the img2vid workflow), "older" (the 1.8.1 short prompt and workflow), "" = the setting (video_prompt_style)


def _video_provider(cfg: dict) -> dict:
    provs = [p for p in cfg.get("image_providers", []) if p.get("type") == "comfyui"]
    if not provs:
        raise HTTPException(400, "Animating needs ComfyUI (🖼 Art → Picture makers → Picture services → Local).")
    return next((p for p in provs if p["id"] == cfg.get("image_active")), provs[0])


async def _comfy_lists(base: str) -> dict:
    """What ComfyUI has to choose from: diffusion models, LoRAs, text encoders and VAEs (empty lists when it is not running)."""
    out = {"up": False, "unets": [], "loras": [], "clips": [], "vaes": []}
    async with httpx.AsyncClient(timeout=6) as c:
        for node, field, key in (("UNETLoader", "unet_name", "unets"), ("UnetLoaderGGUF", "unet_name", "unets"), ("LoraLoaderModelOnly", "lora_name", "loras"),
                                 ("CLIPLoader", "clip_name", "clips"), ("VAELoader", "vae_name", "vaes")):
            try:
                j = (await c.get(f"{base}/object_info/{node}")).json()
                out[key].extend(x for x in j[node]["input"]["required"][field][0] if x not in out[key])
                out["up"] = True
            except Exception:
                pass
    return out


def _video_kind(model: str) -> str:
    return "h3" if re.search(r"minimax|h3", model or "", re.IGNORECASE) else "wan"


def _video_kind_of(prov: dict) -> str:
    """"h3" or "wan" for the workflow that will really run: its own nodes decide (a dropped-in MiniMax workflow with no model chosen is still MiniMax), else the model name."""
    wf = prov.get("video_workflow") or ""
    if re.search(r"MiniMaxH3|minimax", wf, re.IGNORECASE):
        return "h3"
    if re.search(r"WanImageToVideo|wan2", wf, re.IGNORECASE):
        return "wan"
    return _video_kind(prov.get("video_model") or "")


_CLOSE_MOODS = {"swallow", "face cum", "mouth cum", "blowjob", "aroused", "seductive", "climaxing", "afterglow", "shy", "nude"}     # tight shots: a lot of motion makes the face drift
_ADULT_MOTION_BY_MOOD = {
    "swallow": "She swallows: her throat moves in one slow gulp, the lips close and part again, strings of semen at her lips slowly drip, the eyes flutter shut then open to look at the viewer. Her head and body stay almost still and her expression stays the same as in the picture",
    "face cum": "Semen slowly drips and runs down her cheek and chin, she blinks slowly and breathes, her lips twitch into a small tired smile. Her head and body stay almost still",
    "mouth cum": "Her tongue and lips move slightly as she holds the semen in her mouth, semen and saliva run slowly down her chin, the eyes half-closed, her breathing visible. Her head stays almost still",
    "blowjob": "She slowly and rhythmically moves her head toward and away from the bottom edge of the picture, the cheeks hollowing, the eyes looking up at the viewer, one hand resting on the thigh. The shoulders and body stay steady",
    "riding cowgirl": "She rides up and down on the partner below the frame: the hips rise and sink in a steady rhythm, the cock visibly sliding in and out of her pussy at the bottom of the picture, the breasts bouncing, her head tilting back, her mouth open in a moan. Her face and the room stay steady",
    "riding reverse cowgirl": "She rides up and down in a steady rhythm: the hips rise and sink, the cock sliding in and out of her, the back arching, she glances over her shoulder at the viewer",
    "doggy-style": "Fast, clearly visible thrusting from behind: the partner's hips drive forward and pull back in a steady rhythm, slapping against her ass, the cock sliding in and out of her pussy, and her whole body rocks forward and back on the bed with every thrust, the breasts and hair swinging. Her mouth stays open in a moan with half-closed eyes and she does not smile; her fingers grip the sheets. The camera stays still",
    "missionary": "The partner thrusts in a steady rhythm: her body rocks with each thrust, her legs trembling, her head pressed back into the pillow, her mouth open in a moan, fingers gripping the sheets",
    "anal": "The partner thrusts from behind in a steady rhythm: her hips rock forward and back, the cock sliding in and out of her ass, her fingers gripping the sheets, her mouth open, she glances back over her shoulder",
    "nude": "She breathes slowly and shifts her weight, a hand moving along her hip, her hair stirring, a slow blink and a small knowing smile",
    "creampie": "Semen slowly drips and slides down, the legs tremble slightly, the chest rises and falls with heavy panting, a small shiver runs through the body",
    "anal creampie": "Semen slowly drips and slides down, the hips and thighs tremble slightly, the back rises and falls with heavy panting, she glances back over her shoulder",
    "pussy cum": "Semen slowly drips and slides down the thighs, the legs tremble slightly, the chest rises and falls with heavy panting",
    "ass cum": "Semen slowly drips and slides down, the hips tremble slightly, the back rises and falls with heavy panting, she glances back over her shoulder",
    "climaxing": "A shudder runs through the body, the back arches, the mouth opens in a gasp, the hands clench, then she slowly relaxes breathing hard",
    "afterglow": "She breathes slowly, the chest rising and falling, a drowsy smile, a slow blink, the hair stirring slightly",
}
_HARD_MOODS = {"doggy-style", "anal", "missionary"}      # a side or rear view of thrusting: the camera sees little movement unless the motion LoRAs push harder
_ACT_MOODS = {"riding cowgirl", "riding reverse cowgirl", "missionary", "doggy-style", "anal"}


def _pic_mood(clean: str) -> str:
    """The picture type from its file name: .../swallow-1794647056631.png -> "swallow"."""
    stem = Path(clean).stem
    mood = re.sub(r"\s*\d+$", "", re.sub(r"-\d{9,}$", "", stem).replace("-", " ").strip().lower())
    return "doggy-style" if mood == "doggy style" else mood      # the one type with a hyphen in its own name


def _motion_scale(cfg_prov: dict, mood: str, choice: str) -> float:
    """How strongly the motion LoRAs push: the Picture makers setting (default 70%), lower again for tight shots where a lot of movement makes the face drift.
    The Animate box can override: gentle / normal / strong."""
    fixed = {"gentle": 0.45, "normal": 0.75, "strong": 1.0}.get(choice)
    if fixed is not None:
        return fixed
    try:
        base = float(cfg_prov.get("video_motion_pct") or 70) / 100
    except (TypeError, ValueError):
        base = 0.7
    return round(base * (0.65 if mood in _CLOSE_MOODS else 1.35 if mood in _HARD_MOODS else 1.15 if mood in _ACT_MOODS else 1.0), 3)   # positions need the rhythm, so they get a little more


_EXPR_RE = re.compile(r"^(normal|smile|happy|sad|angry|fear|surprise|scorn|shy|cute|default)")
_ADULT_MOTION = ("Keep the same act, the same bodies and the same positions as in the picture, and let it play on: natural, rhythmic, flowing movement, "
                 "bodies and hips moving together, breathing, skin and hair swaying, expressions changing with pleasure. The camera stays still")
_PLAIN_MOTION = "subtle natural motion, gentle breathing, hair and clothing moving slightly in the breeze, seamless loop, the camera stays still"


def _short(text: str, limit: int) -> str:
    """Cut at the last whole sentence (or clause) inside the limit, never mid-phrase."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text.rstrip(".")
    cut = text[:limit]
    for sep in (". ", "; ", ", "):
        i = cut.rfind(sep)
        if i > limit // 2:
            return cut[:i].rstrip(".,; ")
    return cut.rsplit(" ", 1)[0].rstrip(".,; ")


_H3_DEFAULT = "minimax_h3_fl2va_pruned_int8_convrot.safetensors"
_H3_TURBO_LORA = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"


async def _video_stock(prov: dict) -> tuple[str, str]:
    """The built-in image-to-video workflow for the chosen video model (used when the Video workflow box is empty), fitted to the files ComfyUI actually has.
    Returns (workflow JSON text, kind "h3" or "wan")."""
    base = (prov.get("base_url") or "http://127.0.0.1:8188").rstrip("/")
    have = await _comfy_lists(base)
    if not have["up"]:
        raise HTTPException(502, "ComfyUI isn't running, so the video workflow can't be set up.")
    model = (prov.get("video_model") or "").strip()
    if not model:      # nothing chosen: MiniMax H3 if it is installed, otherwise Wan 2.2
        model = next((m for m in have["unets"] if m == _H3_DEFAULT), "") or next((m for m in have["unets"] if _video_kind(m) == "h3"), "") or next((m for m in have["unets"] if re.search(r"wan.*i2v", m, re.IGNORECASE)), "")
    kind = _video_kind(model)
    pick = lambda lst, pat: next((x for x in lst if re.search(pat, x, re.IGNORECASE)), "")
    if kind == "h3":
        wf = json.loads((ROOT / "workflows" / "comfyui-minimax-h3-ref.json").read_text(encoding="utf-8"))      # reference-to-video: reads "<Picture 1>" in the prompt and uses the negative prompt when the guidance is above 1
        if model:
            wf["1"]["inputs"]["unet_name"] = model
        clip, vae = pick(have["clips"], r"minimax"), pick(have["vaes"], r"minimax.*video")
        if not (clip and vae):
            raise HTTPException(400, "MiniMax H3 needs its text encoder (qwen3vl_…minimax…) and video VAE (minimax_h3_video_vae…) in ComfyUI's folders; they were not found.")
        wf["2"]["inputs"]["clip_name"], wf["3"]["inputs"]["vae_name"] = clip, vae
        distilled = re.search(r"turbo|distill", wf["1"]["inputs"]["unet_name"], re.IGNORECASE)
        def drop(nid):      # take a LoRA node out of the chain: whatever read its output reads its own model input instead
            src = wf[nid]["inputs"]["model"]
            for n in wf.values():
                for key, v in n["inputs"].items():
                    if v == [nid, 0]:
                        n["inputs"][key] = src
            del wf[nid]
        if distilled or _H3_TURBO_LORA not in have["loras"]:        # already a fast model, or no speed LoRA installed: no turbo LoRA (the full model takes about 20 steps)
            drop("4")
            wf["11"]["inputs"]["steps"] = 8 if distilled else 20
            if not distilled:      # the full model is not distilled: real guidance, so the negative prompt works
                wf["8"]["inputs"]["cfg"] = 3.0
        for nid in [k for k, n in wf.items() if n.get("class_type") == "LoraLoaderModelOnly"]:      # the workflow's other LoRAs (add-on LoRAs a user put in): left out when ComfyUI does not have the file
            if wf[nid]["inputs"].get("lora_name") not in have["loras"]:
                drop(nid)
    else:
        wf = json.loads((ROOT / "workflows" / "comfyui-wan22-i2v.json").read_text(encoding="utf-8"))
        hi, lo = pick(have["unets"], r"wan.*i2v.*high"), pick(have["unets"], r"wan.*i2v.*low")
        if hi:
            wf["1"]["inputs"]["unet_name"] = hi
        if lo:
            wf["2"]["inputs"]["unet_name"] = lo
        clip, vae = pick(have["clips"], r"umt5"), pick(have["vaes"], r"^wan")
        if not (clip and vae):
            raise HTTPException(400, "Wan video needs the umt5 text encoder and a wan VAE (wan_2.1_vae.safetensors) in ComfyUI's folders; they were not found. Pick a MiniMax H3 video model instead, or add those files.")
        wf["3"]["inputs"]["clip_name"], wf["4"]["inputs"]["vae_name"] = clip, vae
    return json.dumps(wf), kind


def _video_subject(s: dict | None, clean_url: str, limit: int = 200) -> str:
    """"Name: looks" of the character a picture shows (empty for a scene or place picture)."""
    for ch in (s or {}).get("cast", []):
        meta = (ch.get("pic_meta") or {})
        urls = [*(ch.get("moods") or {}).values(), *[u for lst in (ch.get("alts") or {}).values() for u in lst], *meta.keys()]
        if clean_url in [u.split("?")[0] for u in urls]:
            return f"{ch['name']}: " + _short(_full_appearance(s, ch), limit)
    return ""


SCRIPT_SYSTEM = (
    "You write the text prompt for an image-to-video model (MiniMax H3). You are given the first frame as a picture, who is in it, what should happen, how long the clip is, "
    "and an EXAMPLE of a finished prompt. Write a new prompt for THIS picture in exactly the same structure and with the same level of detail as the example: the same "
    "opening lines, then Subject Definitions (one entry per person, with the she/her or he/his line), Summary, Retention Analysis, Detailed Description, "
    "Overall Soundscape, then the numbered shots separated by HARD CUT TO, each with its time range, camera, the hand and limb notes in the same bracket style, the timed "
    "moments, the Sound line and the closing 'No character speaks aloud. Subject 1 — NONE.' lines. The shot times must add up to exactly the clip length you are given. "
    "The example is only a guide to layout and detail: its people, room, act and wording do NOT carry over. Describe only what THIS picture really shows (every person, "
    "object, colour and detail that must stay unchanged goes into Retention Analysis) and animate what you are asked to animate, in the picture's own art style. "
    "Everyone shown is an adult. If anyone in the picture looks younger than 18, reply with exactly the word CANNOT. "
    "Reply with the finished prompt only: no commentary and no code fence.")


def _still_for_vision(still: bytes) -> str | None:
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(still)).convert("RGB")
        im.thumbnail((1024, 1024))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


async def _write_video_script(plan: dict) -> tuple[str | None, str]:
    """For a workflow whose prompt box holds a long structured script (img2vid): an AI looks at the picture and writes a new script in that layout. The AI is the one chosen
    under Picture makers → Video generation, else the story's narrator. Returns (script, "") or (None, why not): then the simple prompt is used instead."""
    sc = plan.get("script")
    if not sc:
        return None, ""
    s, cfg = plan.get("story"), store.load_config()
    b64 = _still_for_vision(plan["still"])
    if not b64:
        return None, "the picture could not be read"
    ask = (f"EXAMPLE (layout and level of detail only):\n<<<\n{sc['example']}\n>>>\n\nNow write the prompt for the attached picture.\n"
           f"Clip length: {sc['seconds']:g} seconds.\n" + (f"Art style of the picture: {plan['direction']}.\n" if plan.get("direction") else "")
           + (f"Who is in it (from the story): {plan['subject']}\n" if plan.get("subject") else "") + f"What should happen: {plan['motion'].strip().rstrip('.')}.\n")
    try:
        spec = str(plan["prov"].get("video_script_model") or "")
        if "|" in spec and any(q["id"] == spec.split("|", 1)[0] for q in cfg["providers"]):
            usage.set_ctx((s or {}).get("id"), "video script")
            prov, model = _pick(cfg, *spec.split("|", 1))
        else:
            prov, model = _role(cfg, s, "story", "video script")
        out = await providers.complete(prov, model, SCRIPT_SYSTEM, [{"role": "user", "content": ask, "pics": [("image/jpeg", b64)]}],
                                       temperature=0.7, max_tokens=5000, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    except Exception as e:
        logging.getLogger("uvicorn.error").warning("Video script not written (%s); the simple prompt is used.", str(e)[:200])
        return None, "the AI could not be reached"
    out = re.sub(r"^```\w*\s*|\s*```$", "", (out or "").strip()).strip()
    if "CANNOT" in out[:20] or len(out) < 800 or not re.search(r"Shot\s*1", out):
        logging.getLogger("uvicorn.error").warning("Video script not usable (%d characters: %r); the simple prompt is used.", len(out), out[:160])
        return None, f"{model} declined to write it"
    return out, ""


async def _video_prompt(s: dict | None, cfg: dict, prov: dict, clean_url: str, motion: str, adult: bool, kind: str) -> tuple[str, str]:
    """(prompt, negative) for a clip, built like the picture prompts: the story's art direction, who or what is in the picture, then the motion; for an adult clip the adult wording is added and words that forbid nudity leave the negative prompt."""
    art = dict((s or {}).get("art") or {})      # only what the story already has: making a video never calls a text AI
    direction = images.plain(art.get("direction") or "").strip().rstrip(".")
    subject = ""
    for ch in (s or {}).get("cast", []):
        meta = (ch.get("pic_meta") or {})
        urls = [*(ch.get("moods") or {}).values(), *[u for lst in (ch.get("alts") or {}).values() for u in lst], *meta.keys()]
        if clean_url in [u.split("?")[0] for u in urls]:
            subject = f"{ch['name']}: " + _short(_full_appearance(s, ch), 200)
            break
    motion = motion.strip().rstrip(".")
    if kind == "h3":      # MiniMax H3 reads one flowing description and is told to keep the picture's look
        parts = [f"{direction}. Keep the exact look of <Picture 1>." if direction else "Keep the exact look of <Picture 1>.", subject + "." if subject else "", motion + ".",
                 "Steady framing, smooth natural movement. No text or watermarks."]
    else:                 # Wan: subject, action, camera and style as plain sentences
        parts = [subject + "." if subject else "", motion + ".", f"{direction} style." if direction else "", "Smooth natural movement, steady camera, consistent details, high quality."]
    prompt = " ".join(x for x in parts if x)
    neg = ", ".join(x for x in ((art.get("negative") or "").strip().rstrip(","), "static, still image, blurry, distorted, deformed hands, flicker, text, watermark") if x)   # (the picture maker's extra words are tuned for stills, so they are not used here)
    if adult:
        prompt, neg = _add_nsfw_words(prompt, neg, {"prompt_style": "natural"}, re.sub(r"\bimage\b", "video", _nsfw_words(cfg, {"prompt_style": "natural"}, s)), art)
    seen, tags = set(), []
    for t in re.split(r"\s*,\s*", neg):      # each word once
        if t and t.lower() not in seen:
            seen.add(t.lower()); tags.append(t)
    return prompt, ", ".join(tags)


def _video_size(still: bytes, kind: str) -> tuple[int, int]:
    """About 0.3 megapixels in the picture's own shape (MiniMax needs multiples of 32, Wan of 16)."""
    mult = 32 if kind == "h3" else 16
    try:
        from PIL import Image
        w, h = Image.open(io.BytesIO(still)).size
    except Exception:
        w, h = 3, 4
    scale = (307200 / max(1, w * h)) ** 0.5
    fit = lambda v: max(mult * 6, int(round(v * scale / mult)) * mult)
    return fit(w), fit(h)


def _adult_video(cfg: dict, prov: dict, body, clean_url: str, motion: str) -> tuple[dict, bool]:
    """(provider, adult). In a story with adult content on, a clip of an explicit picture (or with explicit motion words, or when the Animate box says Adult) is adult:
    it uses the adult video workflow, model and LoRAs set under Picture makers → Local (an empty box keeps the everyday one) and the adult wording in its prompt.
    Explicit = the picture's saved prompt or the motion text names nudity or sex, the same test the adult picture maker uses."""
    nm, nl = (prov.get("video_nsfw_model") or "").strip(), (prov.get("video_nsfw_loras") or "").strip()
    nw = (prov.get("video_nsfw_workflow") or "").strip()
    if not body.story:
        return prov, False
    try:
        s = _story(body.story)
    except HTTPException:
        return prov, False
    if not s.get("nsfw"):
        return prov, False
    adult = body.adult
    if adult is None:
        adult = _picture_is_adult(s, cfg, clean_url) or _is_explicit(motion, cfg)
    if not adult:
        return prov, False
    return {**prov, "video_model": nm or prov.get("video_model", ""), "video_loras": nl or prov.get("video_loras", ""), "video_workflow": nw or prov.get("video_workflow", "")}, True


def _picture_is_adult(s: dict, cfg: dict, clean_url: str) -> bool:
    """Was this picture adult (in a story with adult content on)? Used when a video is made without the Animate box saying so (Animate all, auto-animate, Automatic).
    A character picture: its saved prompt, or its picture type (blowjob, nude…: an adult type in Picture types). A scene or "right now" picture: what was
    decided when it was drawn (it was drawn with the adult picture maker / wording), or its scene words. The file name gives the type for uploaded pictures."""
    same = lambda u: (u or "").split("?")[0] == clean_url
    text, types = "", {_pic_mood(clean_url)}
    for ch in s.get("cast", []):
        m = (ch.get("pic_meta") or {}).get(clean_url)
        if m:
            text += " " + str(m.get("prompt", "")) + " " + str(m.get("mood", ""))
            types.add(str(m.get("mood", "")).strip().lower())
        types.update(k for k, u in (ch.get("moods") or {}).items() if same(u))
        types.update(k for k, lst in (ch.get("alts") or {}).items() if any(same(u) for u in lst))
        for field in ("outfit_pics", "place_pics"):
            for pics in (ch.get(field) or {}).values():
                types.update(k for k, u in pics.items() if same(u))
    for t in s.get("turns", []):
        for im in t.get("images") or []:
            if same(im.get("url")):
                if im.get("adult"):
                    return True
                text += " " + str(im.get("scene", ""))
    now = s.get("now") or {}
    if same(now.get("image")):
        if now.get("image_adult"):
            return True
        text += " " + " ".join(str(now.get(k, "")) for k in ("doing", "mood", "wearing"))
    if any(t and moods.is_nsfw(cfg, t) for t in types):
        return True
    return _is_explicit(text, cfg)


def _pictured_character(s: dict | None, clean_url: str) -> dict | None:
    """The character a picture shows (None for a scene or place picture)."""
    for ch in (s or {}).get("cast", []):
        urls = [*(ch.get("moods") or {}).values(), *[u for lst in (ch.get("alts") or {}).values() for u in lst], *(ch.get("pic_meta") or {}).keys(),
                *[u for f in ("outfit_pics", "place_pics") for pics in (ch.get(f) or {}).values() for u in pics.values()], *[x.get("url") for x in ch.get("extras") or []]]
        if clean_url in [str(u).split("?")[0] for u in urls]:
            return ch
    return None


def _template_prompt(s: dict | None, ch: dict | None, mood: str) -> tuple[str, str]:
    """(prompt, "") from the ready-made template for this picture type, with Subject 1 filled in from the pictured character's card. ("", why not) when a
    template exists but cannot be used; ("", "") when the type has none."""
    template = video_templates.load(mood)
    if not template:
        return "", ""
    if not ch:
        return "", "no character is linked to this picture"
    sex = _char_sex(ch)
    if not sex:
        return "", f"{ch['name']}'s card doesn't say clearly whether they are a man or a woman"
    age = video_templates.adult_age(ch)
    if not age:
        return "", f"{ch['name']}'s description doesn't state an adult age (for example “Woman, 22, …”)"
    sp = _species_entry(s, ch.get("species"))
    looks = " ".join(x.strip().rstrip(".") + "." for x in (str(ch.get("face") or ""), _body_look(str(ch.get("appearance") or ""))) if x.strip())
    if sp and (sp.get("description") or "").strip() and not _is_human(ch.get("species")):
        looks += f" Species traits ({sp.get('name', ch.get('species'))}): {sp['description'].strip().rstrip('.')}."
    style = images.plain(((s or {}).get("art") or {}).get("direction") or "")
    return video_templates.fill(template, video_templates.subject_line(age, looks, style, sex)), ""


def _long_prompt_workflow(prov: dict) -> bool:
    """Is the video workflow the img2vid kind, with its own prompt box?"""
    try:
        return bool(images.h3_boxes(json.loads(prov.get("video_workflow") or "{}")).get("prompt"))
    except ValueError:
        return False


VIDEO_PROMPTS = store.DATA / "video_prompts.json"       # picture url -> the full video prompt the player wrote for it (used every time that picture is animated)


def _video_prompts() -> dict:
    try:
        d = json.loads(VIDEO_PROMPTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, str) and v.strip() and (_pic_path(k)[0] or Path("/nonexistent")).exists()} if isinstance(d, dict) else {}


def _set_video_prompt(clean: str, text: str) -> None:
    d = _video_prompts()
    text = (text or "").strip()
    if text:
        d[clean] = text[:20000]
    else:
        d.pop(clean, None)
    store._write(VIDEO_PROMPTS, d)


VIDEO_LORAS = store.DATA / "video_lora_strengths.json"      # the slider settings: LoRA file name -> strength, only where it differs from the img2vid workflow's own


def _video_lora_values() -> dict:
    try:
        d = json.loads(VIDEO_LORAS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in d.items() if isinstance(v, (int, float))} if isinstance(d, dict) else {}


def _video_style(prov: dict, chosen: str = "") -> str:
    """"new" or "older": the choice in the Animate window, else the setting (🖼 Art → Picture makers → Adult (NSFW) videos → Video prompt style). Default: new."""
    style = (chosen or prov.get("video_prompt_style") or "new").strip().lower()
    return "older" if style == "older" else "new"


async def _slider_loras(prov: dict, mood: str) -> tuple[list[tuple[str, float]], str]:
    """([(LoRA, the workflow's own strength)] for each of the img2vid workflow's LoRAs that is installed, why there are none).
    Only picture types with a ready-made prompt (positions and finishes) use that workflow. An empty list means: use the older workflow.
    The turbo (speed) LoRA alone doesn't count: at least one of the others has to be installed."""
    if not video_templates.load(mood):
        return [], ""
    try:
        wf = json.loads(prov.get("video_workflow") or "{}")
    except ValueError:
        return [], ""
    if not images.h3_boxes(wf).get("prompt"):
        return [], ""
    own = images.power_loras(wf)
    base = (prov.get("base_url") or "http://127.0.0.1:8188").rstrip("/")
    have = await _comfy_lists(base)
    if not have["up"] and store.load_config().get("rt_comfy") and await localrt.comfy_start(store.load_config()):      # the app runs ComfyUI itself: start it to look
        have = await _comfy_lists(base)
    if not have["up"]:
        return [], "ComfyUI isn't answering, so its LoRAs couldn't be checked"
    found = [(n, v) for n, v in own if images.installed_lora(n, have["loras"])]
    if not any(not re.search(r"turbo", n, re.IGNORECASE) for n, _ in found):
        return [], "the img2vid workflow's LoRAs aren't installed in ComfyUI"
    return found, ""


def _save_video_loras(values: dict, defaults: list[tuple[str, float]]) -> None:
    d = _video_lora_values()
    for name, own in defaults:
        if name in values:
            v = round(max(-5.0, min(5.0, values[name])), 2)
            if abs(v - own) < 0.001:
                d.pop(name, None)      # back at the workflow's own: a newly imported workflow decides again
            else:
                d[name] = v
    store._write(VIDEO_LORAS, d)


@app.get("/api/videos/prompt")
def video_prompt_get(url: str):
    """The full video prompt saved for this picture (empty when there is none)."""
    _, clean = _pic_path(url)
    try:
        style = _video_style(_video_provider(store.load_config()))
    except HTTPException:
        style = "new"
    return {"prompt": _video_prompts().get(clean, ""), "style": style}


@app.get("/api/videos/loras")
async def video_loras_get(url: str):
    """The LoRA sliders for this picture: positions and finishes only, and only the LoRAs ComfyUI has. Asked after the Animate window is open, as it may have to start ComfyUI."""
    _, clean = _pic_path(url)
    prov = _video_provider(store.load_config())
    if (prov.get("video_nsfw_workflow") or "").strip():
        prov = {**prov, "video_workflow": prov["video_nsfw_workflow"].strip()}
    found, why = await _slider_loras(prov, _pic_mood(clean))
    saved = _video_lora_values()
    return {"loras": [{"name": n, "default": own, "value": saved.get(n, own)} for n, own in found], "why": why}


class ScriptDraftIn(BaseModel):
    url: str
    story: str = ""
    motion: str = ""
    adult: bool | None = None


@app.post("/api/videos/script-draft")
async def video_script_draft(body: ScriptDraftIn):
    """For the Animate window: an AI looks at the picture and writes a full video prompt in the layout of the video workflow's own prompt, to edit and keep. Nothing is saved here."""
    plan = await _animate_plan(AnimateIn(url=body.url, story=body.story, motion=body.motion, adult=body.adult, style="new"), use_saved=False, draft=True)
    if not plan.get("script"):
        raise HTTPException(400, "The ✨ draft only works for adult position and finish pictures, with the img2vid workflow under Picture makers → Video generation and its LoRAs installed in ComfyUI. This clip uses the older workflow, so type the prompt yourself.")
    text, why = await _write_video_script(plan)
    if not text:
        raise HTTPException(502, f"No script was written ({why}). You can pick another AI for this under 🖼 Art → Picture makers → Video generation → AI that writes the video script.")
    return {"prompt": text}


async def _animate_plan(body: AnimateIn, use_saved: bool = True, draft: bool = False) -> dict:
    """Everything one clip needs (workflow, prompt, size, motion strength), worked out from the picture and its story. Shared by 🎬 Animate, Animate all and auto-animate."""
    f, clean = _pic_path(body.url)
    if not f or not f.exists():
        raise HTTPException(404, "That picture is not here.")
    cfg = store.load_config()
    prov = _video_provider(cfg)
    still = f.read_bytes()
    motion = body.motion.strip() or _PLAIN_MOTION
    base = prov
    adult = _adult_video(cfg, prov, body, clean, motion)
    prov = adult[0]
    mood = _pic_mood(clean)
    try:
        story = _story(body.story) if body.story else None
    except HTTPException:
        story = None
    ch = _pictured_character(story, clean)
    older = _video_style(prov, body.style) == "older"      # the player chose the older (1.8.1) prompts: no ready-made or full prompts, no img2vid workflow
    own = ""         # a full prompt of the player's: typed now (kept as this picture's default) or saved earlier
    if use_saved and not older:
        own = (body.prompt if body.prompt is not None else _video_prompts().get(clean, "")).strip()
    if ch and video_templates.is_minor(ch) and (adult[1] or _is_explicit(f"{body.motion} {own}", cfg)):
        raise HTTPException(400, f"No adult video: {ch['name']}'s description says they are under 18.")
    if use_saved and body.prompt is not None and not older:
        _set_video_prompt(clean, body.prompt)
    # The img2vid workflow is only for adult positions and finishes, and only when ComfyUI has its LoRAs. Everything else uses the older workflow, as in 1.8.1.
    template, why_not = "", ""
    sliders: list[tuple[str, float]] = []
    if older:
        if _long_prompt_workflow(prov):
            prov = {**prov, "video_workflow": "" if _long_prompt_workflow(base) else base.get("video_workflow", "")}
    elif adult[1] and _long_prompt_workflow(prov):
        sliders, no_loras = await _slider_loras(prov, mood)
        if sliders and not own:
            template, why_not = _template_prompt(story, ch, mood)
        why_not = why_not or no_loras
        if not (sliders and (own or template or draft)):
            sliders = []
            prov = {**prov, "video_workflow": "" if _long_prompt_workflow(base) else base.get("video_workflow", "")}
    elif adult[1] and not own:
        why_not = _template_prompt(story, ch, mood)[1]
    if adult[1] and not body.motion.strip():
        motion = _ADULT_MOTION_BY_MOOD.get(mood) or (_ADULT_MOTION if mood in _ACT_MOODS or mood not in _CLOSE_MOODS and not _EXPR_RE.match(mood) else _PLAIN_MOTION)
    if not (prov.get("video_workflow") or "").strip():
        wf_text, kind = await _video_stock(prov)
        prov = {**prov, "video_workflow": wf_text}
    kind = _video_kind_of(prov)
    prompt, negative = await _video_prompt(story, cfg, prov, clean, motion, adult[1], kind)
    long_prompt = _long_prompt_workflow(prov)
    if sliders:
        if body.lora_strengths is not None:
            _save_video_loras(body.lora_strengths, sliders)
        wfl = images.set_power_loras(json.loads(prov["video_workflow"]), _video_lora_values())
        installed = (await _comfy_lists((prov.get("base_url") or "http://127.0.0.1:8188").rstrip("/")))["loras"]
        prov = {**prov, "video_workflow": json.dumps(images.fit_power_loras(wfl, installed))}
    # the img2vid workflow keeps its own tested LoRA strengths unless a strength is picked in the Animate box
    scale = 1.0 if long_prompt and not body.motion_strength else _motion_scale(prov, mood, body.motion_strength)
    size = _video_size(still, kind)
    seconds = None       # adult clips default to 10 seconds (Picture makers → Adult (NSFW) videos), for a workflow that has a length box (img2vid)
    if adult[1]:
        try:
            seconds = max(2.0, min(30.0, float(prov.get("video_nsfw_seconds") or 10)))
        except (TypeError, ValueError):
            seconds = 10.0
    script = None
    try:
        wfd = json.loads(prov.get("video_workflow") or "{}")
        boxes = images.h3_boxes(wfd)
        if "timeline" not in boxes:
            seconds = None
        if draft and kind == "h3":      # only the ✨ draft button ever asks an AI to write a prompt
            ex = images.script_example(wfd)
            if ex:
                script = {"example": ex, "seconds": seconds or boxes.get("seconds") or 10.0}
    except ValueError:
        seconds = None
    art = dict((story or {}).get("art") or {})
    prompt = own or template or prompt
    return {"prov": prov, "still": still, "prompt": prompt, "negative": negative, "scale": scale, "size": size, "clean": clean, "script": script, "seconds": seconds, "story": story, "motion": motion,
            "note": (f"The ready-made prompt was not used ({why_not}); using the older workflow." if why_not else ""),
            "subject": _video_subject(story, clean, 400), "direction": images.plain(art.get("direction") or "").strip().rstrip(".")}


async def _animate_run(plan: dict, j: dict | None = None) -> None:
    if j is not None and plan.get("note"):
        j["current"] = plan["note"] + " Making the video (this can take several minutes)…"
    try:
        data, ext = await images.animate(plan["prov"], plan["still"], plan["prompt"], plan["size"], plan["negative"], plan["scale"], plan.get("seconds"))
    except images.ImageError as e:
        raise HTTPException(502, str(e))
    _attach_video(plan["clean"], data)


@app.post("/api/videos/animate")
async def animate_picture(body: AnimateIn):
    """Make a short clip from a picture with ComfyUI. Runs as a background job; the result is attached beside the picture."""
    plan = await _animate_plan(body)
    job = _new_job("animate", body.story, 1)

    async def work(j: dict) -> None:
        j["current"] = "Making the video (this can take several minutes)…"
        await _animate_run(plan, j)
        j["done"] = 1

    asyncio.create_task(_run_job(job, work))
    return {"job": job["id"]}


ANIM_STORY_KINDS = [("outfits", "Outfit pictures"), ("at-places", "Characters at places"), ("backgrounds", "Place pictures (backgrounds)"), ("scenes", "Scene pictures (drawn in the story)"),
                    ("now", "The “right now” picture"), ("cover", "The cover")]


def _anim_kinds(cfg: dict) -> list[tuple[str, str]]:
    """The groups Animate all can be limited to: each picture category (Expressions, Actions… and any the player added), then the kinds below them."""
    return [("cat:" + c["id"], c["name"]) for c in moods.categories(cfg)] + ANIM_STORY_KINDS


def _tagged_pictures(s: dict, slug: str = "") -> list[tuple[str, set[str]]]:
    """Every picture of a story that a clip can stand in for (clean urls, files that exist) with the groups it belongs to: each character's current pictures
    (their picture category, plus "outfits" or "at-places" for outfit and place pictures); for the whole story also the place pictures ("backgrounds"), the pictures
    in the story itself ("scenes"), the cover and the "right now" picture. Earlier versions (alternates) are left out."""
    cfg = store.load_config()
    found: list[tuple[str, str]] = []
    for ch in s.get("cast", []):
        if slug and ch.get("slug") != slug:
            continue
        found += [(u, "cat:" + moods.category_of(cfg, m)) for m, u in (ch.get("moods") or {}).items()]
        for field, extra in (("outfit_pics", "outfits"), ("place_pics", "at-places")):
            for pics in (ch.get(field) or {}).values():
                for m, u in pics.items():
                    found += [(u, "cat:" + moods.category_of(cfg, m)), (u, extra)]
    if not slug:
        found += [(i.get("url", ""), "scenes") for t in s.get("turns", []) for i in t.get("images") or []]
        found += [(p.get("url", ""), "backgrounds") for p in s.get("places", [])]
        found += [(s.get("cover") or "", "cover"), ((s.get("now") or {}).get("image") or "", "now")]
    tags: dict[str, set[str]] = {}
    for u, k in found:
        clean = (u or "").split("?")[0]
        if clean and (_pic_path(clean)[0] or Path("/nonexistent")).exists():
            tags.setdefault(clean, set()).add(k)
    return list(tags.items())


def _story_pictures(s: dict, slug: str = "", kinds: list[str] | None = None) -> list[str]:
    """The urls of _tagged_pictures, limited to the pictures in any of `kinds` (empty = all)."""
    want = set(kinds or [])
    return [u for u, t in _tagged_pictures(s, slug) if not want or t & want]


def _has_video(clean: str) -> bool:
    return clean in _video_index(False) or clean in _hidden_videos()


class AnimateAllIn(BaseModel):
    slug: str = ""              # one character; empty = the whole story
    redo: bool = False          # also make new clips for pictures that already have one
    motion_strength: str = ""
    kinds: list[str] = []       # only these groups (see _anim_kinds: "cat:expressions", "outfits", "backgrounds"…); empty = every picture


@app.get("/api/stories/{sid}/animate-all")
def animate_all_count(sid: str, slug: str = "", kinds: str = ""):
    """How many pictures Animate all would turn into clips (and how many already have one), for the chosen groups (comma separated; empty = all), and the same
    numbers for every group that has pictures so the page can offer them."""
    s = _story(sid)
    want = [k for k in kinds.split(",") if k]
    tagged = _tagged_pictures(s, slug)

    def counts(urls: list[str]) -> dict:
        have = sum(1 for u in urls if _has_video(u))
        return {"total": len(urls), "with_video": have, "without_video": len(urls) - have}

    out = counts([u for u, t in tagged if not want or t & set(want)])
    out["groups"] = [{"id": k, "label": lbl, **counts([u for u, t in tagged if k in t])} for k, lbl in _anim_kinds(store.load_config()) if any(k in t for _u, t in tagged)]
    return out


@app.post("/api/stories/{sid}/animate-all")
async def animate_all(sid: str, body: AnimateAllIn):
    """🎬 Animate all: one background job that makes a clip for every picture of a character (or the whole story), one after another."""
    s = _story(sid)
    if body.slug:
        _char(s, body.slug)
    _video_provider(store.load_config())       # no ComfyUI: say so now, not after the job starts
    todo = [u for u in _story_pictures(s, body.slug, body.kinds) if body.redo or not _has_video(u)]
    if not todo:
        return {"job": None, "count": 0}
    job = _new_job("animate", sid, len(todo))
    job["result"] = {"made": 0, "failed": []}

    async def work(j: dict) -> None:
        for i, u in enumerate(todo):
            if images._stopped(j["started"]):
                raise HTTPException(409, "Stopped.")
            j["current"] = f"Making video {i + 1} of {len(todo)} (each can take several minutes)…"
            try:
                await _animate_run(await _animate_plan(AnimateIn(url=u, story=sid, motion_strength=body.motion_strength)), j)
                j["result"]["made"] += 1
            except HTTPException as e:
                if images._stopped(j["started"]):
                    raise
                j["result"]["failed"].append(f"{Path(u).name}: {e.detail}")
                if len(j["result"]["failed"]) >= 3:     # something is wrong (ComfyUI down, missing model): stop instead of failing every picture
                    raise HTTPException(502, "Stopped after 3 failures. " + j["result"]["failed"][-1])
            j["done"] = i + 1

    asyncio.create_task(_run_job(job, work))
    return {"job": job["id"], "count": len(todo)}


# ---- auto-animate: with "Animate every new picture" on (Picture makers → Video generation), each newly drawn picture is queued for a clip.
# Clips wait their turn: a picture being drawn always goes first, so the story never waits on a video.
_auto_queue: list[tuple[str, str, bool]] = []
_auto_state = {"task": None, "current": "", "made": 0, "failed": 0, "error": ""}


def _auto_on(cfg: dict | None = None) -> bool:
    cfg = cfg or store.load_config()
    return any(p.get("type") == "comfyui" and p.get("video_auto") for p in cfg.get("image_providers", []))


def _auto_animate(sid: str, url: str, replace: bool = False) -> None:
    """Queue a newly drawn picture for a clip when auto-animate is on (and it has none yet). Never raises: drawing must not fail because of this.
    replace: the picture keeps a fixed file name (cover, avatar, place), so a clip already there belongs to the old picture and is replaced (it is kept as an earlier video)."""
    try:
        clean = (url or "").split("?")[0]
        if not clean or not _auto_on() or (not replace and _has_video(clean)) or any(c == clean for _, c, _r in _auto_queue) or _auto_state["current"] == clean:
            return
        _auto_queue.append((sid, clean, replace))
        t = _auto_state["task"]
        if t is None or t.done():
            _auto_state["task"] = asyncio.get_running_loop().create_task(_auto_worker())
    except Exception:
        pass


async def _auto_worker() -> None:
    while _auto_queue:
        while any(j["status"] == "running" and j["kind"] != "animate" for j in _jobs.values()):     # pictures first
            await asyncio.sleep(2)
        if not _auto_queue:
            break
        sid, clean, replace = _auto_queue.pop(0)
        if not _auto_on() or (not replace and _has_video(clean)) or not (_pic_path(clean)[0] or Path("/nonexistent")).exists():
            continue
        _auto_state["current"] = clean
        job = _new_job("animate", sid, 1)
        job["auto"] = True

        async def work(j: dict, clean=clean, sid=sid) -> None:
            j["current"] = "Making a video of the new picture…"
            await _animate_run(await _animate_plan(AnimateIn(url=clean, story=sid)), j)
            j["done"] = 1

        await _run_job(job, work)
        _auto_state["current"] = ""
        if job["status"] == "done":
            _auto_state["made"] += 1
        elif job["error"] != "Stopped.":
            _auto_state["failed"] += 1
            _auto_state["error"] = job["error"]


@app.get("/api/videos/auto-status")
def auto_animate_status():
    """For the page: is auto-animate on, how many clips are waiting, and a counter that goes up each time one is made (the page then refreshes its videos)."""
    return {"on": _auto_on(), "waiting": len(_auto_queue), "busy": bool(_auto_state["current"]), "made": _auto_state["made"],
            "failed": _auto_state["failed"], "error": _auto_state["error"]}


@app.get("/api/jobs/{jid}")
def get_job(jid: str):
    if jid not in _jobs:
        raise HTTPException(404, "Unknown job")
    return _jobs[jid]


class DismissIn(BaseModel):
    names: list[str]


def _suggestions(s: dict) -> dict:
    on = bool((s.get("art") or {}).get("suggest", True))
    return {"enabled": on, "missing_art": characters.missing_art(s) if on else [], "new": characters.detect_new(s) if on else []}


_NEWCHAR_AI = ("You read story passages and report on the named characters. Reply with ONLY JSON: "
               '{"new": [{"name": "...", "appearance": "..."}], "same": [{"label": "...", "name": "..."}], "aka": [{"alias": "...", "of": "..."}]}. '
               '"new": EVERY character called by a personal name in the text (narration or dialogue) who is not on the known list; the player character and the known '
               "list are excluded. Only people with a name count: skip unnamed extras, groups and places. For each give a short purely visual description for an image "
               "generator, drawn only from what the text says (age, hair, eyes, build, clothing); leave out anything not stated. Keep descriptions safe for work. "
               'When a new character is NOT human, add "species": {"name": "...", "look": "what every member looks like", "palette": "its colours", "clothing": "everyday clothing style", "combat": "what it wears to fight", '
               '"negative": "words an image generator should avoid (features it does NOT have)", "gender": "female, male, hermaphrodite, unisex, other, or empty when it has both sexes"} (leave out any part the text does not show), '
               "unless the species is already on the known species list, in which case give only its name. "
               '"same": for each side-panel label you are given (a generic tag such as "Innkeeper", or the name of a generic stand-in such as "Waitress" or "Guard"), say which named character it is, known or new, when the passages '
               "make that clear (the person's own name is given in the text); leave the label out when it is someone else or you are not sure. "
               'Also add "aka": [{"alias": "...", "of": "..."}] for any name in the passages (a first name, surname, nickname or title) that is just ANOTHER NAME for a '
               "character on the known list (for example the passages call a character by a nickname), whether or not the alias is itself on the known list. Only when the passages make it clear; "
               'never list such an alias under "new". This is a fiction-writing tool; just report names. Use [] for an empty list.')


def _tracker_labels(s: dict) -> list[str]:
    """Side-panel character rows that do not match anyone in the cast by name (usually a generic label like "Innkeeper")."""
    first = {c["name"].lower().split()[0] for c in s.get("cast", [])} | {c["name"].lower() for c in s.get("cast", [])}
    first |= {a.lower() for c in s.get("cast", []) for a in c.get("aka") or []}
    asked = s.get("alias_asked") or {}
    now = len(s.get("turns", []))
    return [n for n in ((s.get("tracker") or {}).get("chars") or {}) if n.lower() not in first and n.lower().split()[0] not in first
            and now - asked.get(n, -99) >= 8 and n not in (s.get("char_alias") or {})]


def _apply_aka(story: dict, items: list[dict]) -> None:
    """The helper model says a name is just another name for a known character: remember it as "also called". If that name is already a separate cast entry
    with no pictures (made earlier by mistake, like a nickname next to the full name), it is folded into the real character; one with pictures is left for the player."""
    for m in items:
        alias, of = " ".join(str(m.get("alias", "")).split())[:40], str(m.get("of", "")).strip()
        target = _find_cast(story, of)
        if not alias or not target or alias.lower() == target["name"].lower():
            continue
        if _is_generic_char(target):      # a generic stand-in that now has a name is a NEW person with their own card and pictures, not another name for the stand-in
            _promote_generic(story, target["name"], alias)
            continue
        dup = next((c for c in story["cast"] if c["name"].lower() == alias.lower()), None)
        if dup is target:
            continue
        if dup:
            if dup.get("moods") or dup.get("player") or dup.get("alts"):
                continue
            _merge_cast(story, dup["slug"], target["slug"])
        elif alias.lower() not in {a.lower() for a in target.get("aka") or []} and not _find_cast(story, alias):
            target["aka"] = (target.get("aka") or []) + [alias]
            story.setdefault("char_alias", {})[alias] = target["name"]


_CAP_WORD = re.compile(r"\b[A-Z][a-z]{2,}\b")


def _unseen_names(sid: str) -> bool:
    """Free pre-check for the new-character helper: does the newest reply contain a capitalised word in mid-sentence (a possible name) that is not a known
    character and was never offered to the helper before? Each such word is offered once, so the helper only runs when something new appears."""
    s = store.load_story(sid)
    last = next((t["text"] for t in reversed(s["turns"]) if t["role"] == "assistant"), "")
    text = prompting.split_scene(prompting.split_state(last)[0])[0]
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    known = characters.known_names(s) | characters.GENERIC
    seen = set(s.get("nc_seen") or [])
    new = set()
    for m in _CAP_WORD.finditer(text):
        before = text[:m.start()].rstrip(" \t*_\"“”'‘’(")
        if not before or before[-1] in ".!?…:\n|":    # first word of a sentence: could be any word
            continue
        w = m.group(0).lower()
        if w not in known and w not in seen:
            new.add(w)
    for n in characters.detect_new(s):
        w = n["name"].lower()
        if w not in seen:
            new.add(w)
    if not new:
        return False
    s["nc_seen"] = sorted(seen | new)[-600:]
    store.save_story(s)
    return True


def _is_generic_char(c: dict) -> bool:
    return bool(c.get("generic")) or c.get("group") == characters.GENERIC_GROUP


def _generic_labels(s: dict) -> list[str]:
    """Generic stand-ins (Waitress, Guard, Old Man...) that have key events on their card: if the story has since given one of them a name, those events belong to that person."""
    asked = s.get("alias_asked") or {}
    now = len(s.get("turns", []))
    return [c["name"] for c in s.get("cast", []) if _is_generic_char(c) and (c.get("events") or []) and now - asked.get(c["name"], -99) >= 6]


def _promote_generic(s: dict, generic_name: str, real_name: str, look: str = "") -> int:
    """A generic stand-in turned out to be a named person (the player took the time to learn their name): their key events move to the named character's card (made if the
    story has no card for them yet, from the stand-in's look), marked with who they were at the time, and the stand-in's log is emptied so it can stand in for someone else.
    Returns how many events moved."""
    gen = next((c for c in s.get("cast", []) if c["name"].lower() == generic_name.lower() and _is_generic_char(c)), None)
    name = characters.clean_name(real_name)
    if not gen or not name or name.lower().startswith(("the ", "her ", "his ", "their ", "my ", "your ", "a ", "an ")) or name.lower() == gen["name"].lower():
        return 0
    real = next((c for c in s["cast"] if c["name"].lower() == name.lower() or name.lower() in [a.lower() for a in c.get("aka") or []]), None)
    if real is not None and _is_generic_char(real):
        return 0
    if real is None:
        real = _ensure_char(s, name, (look.strip() or gen.get("appearance") or "")[:400])      # the narrator's fuller description when there is one; no pictures are carried over, the named person gets their own
        if gen.get("species") and not real.get("species"):
            real["species"] = gen["species"]
        for k in ("personality", "address"):
            if gen.get(k) and not real.get(k):
                real[k] = gen[k]
    moved = [{**e, "id": uuid.uuid4().hex[:8], "digest": False, "from": gen["name"]} for e in (gen.get("events") or []) if str(e.get("text", "")).strip()]
    if moved:
        have = real.setdefault("events", [])
        digests = [e for e in have if e.get("digest")]
        loose = [e for e in have if not e.get("digest")] + moved
        loose.sort(key=lambda e: e["turn"] if isinstance(e.get("turn"), (int, float)) else 10**9)       # in story order; hand-written ones keep their place at the end
        real["events"] = digests + loose
    gen["events"] = []
    alias = s.setdefault("char_alias", {})        # side-panel rows kept under the stand-in's label move to the named person's row too
    alias[gen["name"]] = real["name"]
    tracker.apply_aliases(s)
    return len(moved)


async def _find_new_chars(sid: str) -> None:
    """After a reply (opt-in art.newchar): the narrator does not always write the hidden <newchar> tag, so the helper model reads the last replies, adds
    any named character missing from the cast, and works out which named character a generic side-panel label ("Innkeeper") really is. Failures are
    silent: it is a convenience, not part of the turn."""
    try:
        s, cfg = _story(sid), store.load_config()
        want_new = bool((s.get("art") or {}).get("newchar"))
        labels = _tracker_labels(s)
        gen_labels = _generic_labels(s)
        if not want_new and not labels and not gen_labels:
            return
        if not labels and not gen_labels and not _unseen_names(sid):   # nothing new to look at: no helper call (it used to run after every reply)
            return
        n = 6 if (labels or gen_labels) else 3
        texts = [prompting.split_scene(prompting.split_state(t["text"])[0])[0] for t in s["turns"] if t["role"] == "assistant"][-n:]
        if not texts:
            return
        known = sorted({c["name"] + (f" (also called {', '.join(c['aka'])})" if c.get("aka") else "") for c in s.get("cast", [])} | {prompting.player_name(s)})
        prov, model = _role(cfg, s, "small", "new characters")
        ask = "Known species: " + (", ".join(sp.get("name", k) for k, sp in (s.get("species") or {}).items()) or "none") + "\nKnown characters: " + (", ".join(known) or "none") + ("\nSide-panel labels to identify: " + ", ".join(labels + gen_labels) if (labels or gen_labels) else "") + "\n\n" + "\n\n---\n\n".join(texts)[-12000:]
        out = await providers.complete(prov, model, _NEWCHAR_AI, [{"role": "user", "content": ask}], temperature=0.2, max_tokens=900, num_ctx=cfg["num_ctx"], **_extras(cfg))
        j = _json_in(out)
        if isinstance(j, list):
            j = {"new": j}
        if not isinstance(j, dict):
            return
        fresh = _story(sid)
        if want_new:
            _apply_aka(fresh, [m for m in (j.get("aka") or []) if isinstance(m, dict)])
            _add_new_chars(fresh, [(str(c.get("name", "")), str(c.get("appearance", ""))) for c in (j.get("new") or []) if isinstance(c, dict)])
            _add_new_species(fresh, [{"name": (c["species"].get("name") if isinstance(c["species"], dict) else c["species"]), **({"description": c["species"].get("look", ""), **{k: c["species"].get(k, "") for k in ("palette", "clothing", "combat", "negative", "gender")}} if isinstance(c["species"], dict) else {})}
                                     for c in (j.get("new") or []) if isinstance(c, dict) and c.get("species")])
            for c in (j.get("new") or []):             # the new character belongs to the species the helper named
                if isinstance(c, dict) and c.get("species"):
                    spn = " ".join(str(c["species"].get("name") if isinstance(c["species"], dict) else c["species"]).split())[:40]
                    ch = next((x for x in fresh["cast"] if x["name"].lower() == characters.clean_name(str(c.get("name", ""))).lower()), None)
                    if ch and spn and not _is_human(spn) and not ch.get("species"):
                        ch["species"] = (fresh.get("species") or {}).get(spn.lower(), {}).get("name", spn)
        names = {c["name"].lower(): c["name"] for c in fresh["cast"]}
        names.update({c["name"].lower().split()[0]: c["name"] for c in fresh["cast"]})
        alias = fresh.setdefault("char_alias", {})
        for m in j.get("same") or []:
            if isinstance(m, dict) and m.get("label") in labels and str(m.get("name", "")).lower() in names:
                alias[m["label"]] = names[str(m["name"]).lower()]
        joined = " ".join(texts).lower()
        for m in j.get("same") or []:        # a generic stand-in that now has a name: its key events move to that person's card
            lab, nm = (m.get("label") if isinstance(m, dict) else None), " ".join(str((m or {}).get("name", "")).split())[:60] if isinstance(m, dict) else ""
            if lab in gen_labels and nm and nm.split()[0].lower() in joined:
                nl = next((str(c.get("appearance", "")) for c in (j.get("new") or []) if isinstance(c, dict) and characters.clean_name(str(c.get("name", ""))).lower() == characters.clean_name(nm).lower()), "")
                _promote_generic(fresh, lab, nm, nl)
        asked = fresh.setdefault("alias_asked", {})
        for lb in labels + gen_labels:
            asked[lb] = len(fresh["turns"])
        tracker.apply_aliases(fresh)
        store.save_story(fresh)
    except Exception:
        pass


@app.get("/api/stories/{sid}/art-suggestions")
def art_suggestions(sid: str):
    """Named characters with no art: cast entries that have a description but no pictures, plus new names seen in the story. Free (no text model)."""
    return _suggestions(_story(sid))


@app.post("/api/stories/{sid}/art-suggestions/dismiss")
def dismiss_art_suggestions(sid: str, body: DismissIn):
    """'Never ask about this character': remembered with the story."""
    s = _story(sid)
    have = {n.lower() for n in s.get("art_dismissed", [])}
    s["art_dismissed"] = s.get("art_dismissed", []) + [n.strip() for n in body.names if n.strip() and n.strip().lower() not in have]
    store.save_story(s)
    return _suggestions(s)


class DescribeIn(BaseModel):
    name: str


def _context_about(s: dict, name: str, limit: int = 3200) -> str:
    """Lines of the story prompt, summary, opening and recent replies that mention this character."""
    pat = re.compile(rf"\b{re.escape(name.split()[0])}\b", re.IGNORECASE) if " " not in name else re.compile(re.escape(name), re.IGNORECASE)
    sources = [s.get("base_prompt", ""), s.get("summary", ""), s.get("opening", "")] + [t["text"] for t in s.get("turns", [])[-8:] if t["role"] == "assistant"]
    seen, out, size = set(), [], 0
    for src in sources:
        for line in re.split(r"\n+", re.sub(r"```.*?```", "", src, flags=re.DOTALL)):
            line = line.strip()
            if line and pat.search(line) and line not in seen:
                seen.add(line)
                out.append(line[:700])
                size += len(out[-1])
                if size >= limit:
                    return "\n".join(out)
    return "\n".join(out)


@app.post("/api/stories/{sid}/cast/describe")
async def describe_character(sid: str, body: DescribeIn):
    """Write a visual description of a character from what the story says about them (one small text-model call)."""
    s, cfg = _story(sid), store.load_config()
    name = body.name.strip()
    ctx = _context_about(s, name)
    if not ctx:
        raise HTTPException(404, f"The story text doesn't mention {name} yet, so there is nothing to base a description on. Type one in.")
    prov, model = _role(cfg, s, "recaps", "describe look")
    system = ("You write visual descriptions of story characters for an image generator. Reply with ONLY JSON: {\"appearance\": \"...\"}. "
              "The appearance is one line of comma-separated visual details: age and gender, ethnicity if stated, hair, eyes, build, clothing and "
              "distinctive features. Use only what the text states or clearly implies. No personality, plot or abilities. Keep it safe for work.")
    out = await providers.complete(prov, model, system, [{"role": "user", "content": f"Character: {name}\n\nWhat the story says:\n{ctx}"}],
                                   temperature=0.3, max_tokens=300, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    text = str(j.get("appearance", "")).strip() if isinstance(j, dict) else ""
    if not text:
        raise HTTPException(502, "The text model did not return a description. Try again, or type one in.")
    return {"appearance": text}


# ---------------- making up a character ----------------
INVENT_FIELDS = ("name", "appearance", "personality", "bio")
INVENT_LIMITS = {"name": 40, "appearance": 700, "personality": 300, "bio": 1000}
INVENT_SYSTEM = (
    "You invent a character for an interactive story. Make them fit the story's world, era, tone and rules, and make them specific and memorable, not generic. "
    "Where the story already says something about them, keep to it; invent only what it does not say. Keep every box of the CURRENT SHEET that is filled in, "
    "unchanged, and write only the empty ones. Fields: "
    "'name' = a name that fits the world (only when the sheet has none); "
    "'appearance' = one line of comma-separated visual details for a picture maker: apparent age (an adult unless the idea says otherwise), gender, build, hair, eyes, face, "
    "usual clothing, one distinctive detail; safe for work, no personality or plot; "
    "'personality' = one or two sentences: how they act and speak, what they want, one flaw; "
    "'bio' = 2 to 4 sentences: who they are in this world, where they come from, what they do now, and one hook the story can use. "
    'Reply with ONLY JSON: {"name": "...", "appearance": "...", "personality": "...", "bio": "..."}.')


def _invent_parse(out: str) -> dict:
    """The made-up fields from a model's answer: JSON, or (small local models) "Appearance: ..." lines."""
    j = _json_in(out or "")
    if isinstance(j, list) and j and isinstance(j[0], dict):
        j = j[0]
    if not isinstance(j, dict):
        j = {}
        for line in (out or "").splitlines():
            m = re.match(r"\s*[*\-#\s]*(name|appearance|looks?|personality|bio|background)\s*[*]*\s*[:=]\s*(.+)", line, re.IGNORECASE)
            if m:
                key = {"look": "appearance", "looks": "appearance", "background": "bio"}.get(m.group(1).lower(), m.group(1).lower())
                j.setdefault(key, m.group(2).strip().strip('"*'))
    return {k: " ".join(str(j.get(k) or "").split())[:n].strip(' "') for k, n in INVENT_LIMITS.items()}


def _plain_prompt(prov: dict | None, text: str) -> str:
    """A story prompt for a helper call: a local model gets it without the author's own notes (see layered.story_prompt), so the part it reads is all story."""
    from . import layered
    return layered.story_prompt({"base_prompt": text}) if (prov or {}).get("type") == "ollama" else text


async def _invent(cfg: dict, s: dict | None, world: str, cur: dict, idea: str, about: str, others: list[str], purpose: str,
                  prov_model: tuple | None = None) -> dict:
    """One text-model call that makes up the empty boxes of a character sheet from the story's world. Returns only the boxes that were empty."""
    prov, model = prov_model or _role(cfg, s, "recaps", purpose)
    small = (prov or {}).get("type") == "ollama"      # a local model has a small window: send it less of the story prompt
    if small:
        cfg, world = localai.for_model(cfg, prov, model), _plain_prompt(prov, world)
        small = cfg["num_ctx"] < 12000
    world = world[:2500 if small else 7000]
    user = (f"THE STORY:\n{world or '(no story prompt: invent something that suits the idea)'}\n\n"
            + (f"OTHER CHARACTERS (do not copy them): {', '.join(others[:15])}\n\n" if others else "")
            + (f"WHAT THE STORY SAYS ABOUT THIS CHARACTER:\n{about[:1500 if small else 3000]}\n\n" if about else "")
            + (f"THE PLAYER'S IDEA FOR THIS CHARACTER: {idea}\n\n" if idea else "")
            + f"CURRENT SHEET (keep what is filled in; write the empty boxes):\n{json.dumps(cur, ensure_ascii=False)}")
    out = await providers.complete(prov, model, INVENT_SYSTEM, [{"role": "user", "content": user}], temperature=0.85, max_tokens=900,
                                   num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    got = _invent_parse(out)
    fields = {k: got[k] for k in INVENT_FIELDS if not (cur.get(k) or "").strip() and got.get(k)}
    if not fields:
        raise HTTPException(502, "The text model did not make up a character. Try again" + (" (small local models sometimes need a second go)." if (prov or {}).get("type") == "ollama" else "."))
    return fields


def _story_world(s: dict) -> str:
    """The story as the character maker sees it: title, short description, the art setting and the story prompt."""
    parts = [s.get("title") or "", s.get("description") or "", (s.get("art") or {}).get("setting") or "",
             (s.get("base_prompt") or "").replace("{user}", prompting.player_name(s))]
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


class InventIn(BaseModel):
    name: str = ""
    appearance: str = ""
    personality: str = ""
    bio: str = ""
    idea: str = ""          # the player's own one-line idea ("a grumpy old blacksmith with a secret")
    fresh: bool = False     # True: write every box new (the name is kept); False: keep what is typed and fill only the empty boxes


@app.post("/api/stories/{sid}/cast/invent")
async def invent_character(sid: str, body: InventIn):
    """Make up a character's looks, personality and bio (and a name, when there is none) to fit this story: for someone the story has not described,
    or a new character from scratch. One text-model call; nothing is saved, the player reviews the boxes first."""
    s, cfg = _story(sid), store.load_config()
    name = " ".join(body.name.split())[:40]
    cur = {"name": name, **{k: "" if body.fresh else str(getattr(body, k) or "").strip()[:1500] for k in ("appearance", "personality", "bio")}}
    about = _context_about(s, name) if name else ""
    others = [c["name"] for c in s.get("cast") or [] if c["name"].lower() != name.lower()] + [prompting.player_name(s)]
    fields = await _invent(cfg, s, _story_world(s), cur, " ".join(body.idea.split())[:300], about, others, "make up a character")
    return {"fields": fields, "mentioned": bool(about)}


async def _invent_blank_chars(sid: str) -> None:
    """Opt-in (art.invent): characters the story added to the cast without saying how they look get a made-up look (and personality and bio, when those are
    empty too), from the story's world and what it says about them. One helper call per character, at most two per reply; failures are silent."""
    try:
        s, cfg = _story(sid), store.load_config()
        if not (s.get("art") or {}).get("invent"):
            return
        todo = [c for c in s.get("cast") or [] if c.get("from_story") and not c.get("invent_tried") and not (c.get("appearance") or "").strip() and not c.get("moods")][:2]
        for c in todo:
            cur = {"name": c["name"], **{k: str(c.get(k) or "").strip() for k in ("appearance", "personality", "bio")}}
            others = [x["name"] for x in s.get("cast") or [] if x["slug"] != c["slug"]] + [prompting.player_name(s)]
            try:
                fields = await _invent(cfg, s, _story_world(s), cur, "", _context_about(s, c["name"]), others, "make up new characters", _role(cfg, s, "small", "make up new characters"))
            except Exception:
                fields = {}
            fresh = _story(sid)
            ch = next((x for x in fresh.get("cast") or [] if x["slug"] == c["slug"]), None)
            if not ch:
                continue
            ch["invent_tried"] = True
            made = []
            for k, v in fields.items():
                if k != "name" and v and not str(ch.get(k) or "").strip():      # never over what the player (or the story) wrote meanwhile
                    ch[k] = v
                    made.append(k)
            if made:
                ch["invented"] = made
                _file_species(fresh, ch)
            store.save_story(fresh)
    except Exception:
        pass


async def _after_turn_chars(sid: str) -> None:
    """After a reply: find new characters, then make up the looks the story did not give them (opt-in)."""
    await _find_new_chars(sid)
    await _invent_blank_chars(sid)

class CandidatesIn(BaseModel):
    name: str
    appearance: str = ""
    notes: str = ""      # extra wishes for this drawing only ("glasses, scar over left eye")
    count: int = 4
    provider: str | None = None


def _ensure_char(s: dict, name: str, appearance: str) -> dict:
    ch = next((c for c in s["cast"] if c["name"].lower() == name.lower()), None)
    if ch is None:
        slug, n = _slug(name), 2
        while any(c["slug"] == slug for c in s["cast"]):
            slug, n = f"{_slug(name)}-{n}", n + 1
        ch = {"name": name, "slug": slug, "appearance": "", "bio": "", "events": [], "moods": {}, "alts": {}}
        s["cast"].append(ch)
    if appearance.strip():
        ch["appearance"] = appearance.strip()
    return ch


def _add_new_chars(story: dict, items: list[tuple[str, str]]) -> None:
    """Opt-in (art.newchar): characters the narrator flagged with <newchar> join the cast with their look, so the art banner offers pictures."""
    if not (story.get("art") or {}).get("newchar"):
        return
    known = characters.known_names(story)
    for raw, look in items:
        n = characters.clean_name(raw)
        if not n or n.lower().startswith(("the ", "her ", "his ", "their ", "my ", "your ", "a ", "an ")) or re.search(r"['’]s ", n) or n.lower() in known or n.lower().split()[0] in known:
            continue
        ch = _ensure_char(story, n, look[:400])
        ch["from_story"] = True              # added by the story itself: art.invent may make up a look the story did not give
        known.add(n.lower())
        _file_species(story, ch)


def _add_new_species(story: dict, items: list[dict]) -> None:
    """Species described by the narrator (<newspecies>) or the helper: a new one joins the story's species list with every option it gave (look, palette, clothing,
    combat clothing, negative words, gender); a species the story already has only gets its EMPTY boxes filled, so nothing you wrote is changed."""
    for it in items:
        name = " ".join(str(it.get("name", "")).split())[:40]
        if not name or _is_human(name):
            continue
        key = name.lower()
        gender = str(it.get("gender", "")).strip().lower()
        vals = {"description": str(it.get("description", "")).strip()[:800], "palette": str(it.get("palette", "")).strip()[:400], "clothing": str(it.get("clothing", "")).strip()[:400],
                "combat": str(it.get("combat", "")).strip()[:400], "negative": str(it.get("negative", "")).strip()[:400], "gender": gender if gender in GENDER_CHOICES else ""}
        sp = story.setdefault("species", {}).setdefault(key, {"name": name, "description": "", "maker": "", "reference_url": "", "from": ""})
        for k, v in vals.items():
            if v and not str(sp.get(k) or "").strip():
                sp[k] = v
        if any(vals.values()):
            sp.pop("auto", None)           # the narrator described it: nothing left for the helper to fill in


def _file_species(story: dict, ch: dict) -> None:
    """A new character whose look starts with a species ("Elf: tall, pointed ears..." or "Elf, tall...") is filed under it. A known species may be written either way;
    a species the story has not met yet needs the colon form, and is added to the story's species list."""
    if ch.get("species"):
        return
    m = re.match(r"\s*([A-Z][a-z]{2,19})\s*([:,])\s", ch.get("appearance", ""))
    if not m:
        return
    word, sep = m.group(1), m.group(2)
    species = story.get("species") or {}
    if word.lower() in species or (sep == ":" and word.lower() not in ("human", "humans", "tall", "short", "young", "old", "male", "female", "man", "woman", "large", "small", "broad")):
        ch["species"] = species[word.lower()]["name"] if word.lower() in species else word
        ch["appearance"] = ch["appearance"][m.end():].strip() or ch["appearance"]
        story.setdefault("species", {}).setdefault(word.lower(), {"name": word, "description": "", "maker": "", "reference_url": "", "from": "", "auto": True})     # auto: the helper fills its options in from the story


@app.post("/api/stories/{sid}/cast/candidates")
async def cast_candidates(sid: str, body: CandidatesIn):
    """Draw a few independent candidate pictures of a character (added to the cast if new). Choose one with .../choose."""
    s, cfg = _story(sid), store.load_config()
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Give the character a name")
    ch = _ensure_char(s, name, body.appearance)
    prov = _maker_provider(cfg, s, ch, body.provider)
    if not ch["appearance"].strip():
        raise HTTPException(400, "Describe how this character looks first (or use 'Suggest from the story')")
    store.save_story(s)
    slug, count, notes = ch["slug"], max(1, min(int(body.count), 8)), body.notes.strip()
    job = _new_job("candidates", sid, count)
    job["result"] = {"slug": slug, "candidates": []}

    async def work(j: dict) -> None:
        st, cf = _story(sid), store.load_config()
        c = _char(st, slug)
        shape = st["art"].get("portrait_shape", "landscape")
        j["current"] = "Writing the picture prompt…"
        art = await _art_with_setting(st, cf)
        _model_ctx.set(prov.get("model", ""))
        look = _full_appearance(st, c) + (f". Extra notes: {notes}" if notes else "")
        species_urls, species_clothes = _species_ref_plan(st, c) if (not c.get("moods") and prov.get("workflow_ref")) else ([], "")   # a new individual of a known species: its reference pictures (their sex, daily clothing) are small references
        cprov = {**prov, "ref_megapixels": SPECIES_REF_MP} if species_urls else prov
        if _wants_tags(prov):
            prompt, negative = await _portrait_tag_prompt(st, cf, art, {**c, "appearance": _full_appearance(st, c)}, "default", notes)
        else:
            prompt = images.portrait_prompt(art, c["name"], look, None, bool(species_urls), False, nsfw=bool(st.get("nsfw")), species_ref=(c.get("species") or "") if species_urls else "", species_clothes=species_clothes if len(species_urls) == 2 else "")
            negative = st["art"].get("negative", "")
        folder = store.PORTRAITS / sid / "chars" / slug / "_candidates"
        folder.mkdir(parents=True, exist_ok=True)
        cand_refs = _load_refs([r["url"] for r in c.get("ext_refs") or []], int(cf.get("image_max_refs", 3)), prov) if not c.get("moods") else []
        if species_urls:
            cand_refs = _load_refs(species_urls, 2, prov)
        elif cand_refs and not _wants_tags(prov):
            prompt = images.portrait_prompt(art, c["name"], look, None, True, True, nsfw=bool(st.get("nsfw")))
        for i in range(count):
            j["current"] = f"Drawing option {i + 1} of {count}…"
            try:
                data, ext = await images.generate(cprov, prompt, negative, shape, cand_refs)
            except images.ImageError as e:
                raise HTTPException(502, str(e))
            f = folder / f"cand-{int(time.time() * 1000)}-{i}.{ext}"
            f.write_bytes(data)
            j["result"]["candidates"].append(f"/portraits/{sid}/chars/{slug}/_candidates/{f.name}")
            j["done"] = i + 1

    asyncio.create_task(_run_job(job, work))
    return {"job": job["id"], "slug": slug}


class ChooseIn(BaseModel):
    url: str
    mood: str = "normal 1"


@app.post("/api/stories/{sid}/cast/{slug}/choose")
def choose_candidate(sid: str, slug: str, body: ChooseIn):
    """Keep one candidate as the character's picture (named 'normal 1' by default) and discard the other candidates."""
    s = _story(sid)
    ch = _char(s, slug)
    if not body.url.startswith(f"/portraits/{sid}/chars/{slug}/_candidates/"):
        raise HTTPException(404, "That is not one of this character's candidates")
    f = _portrait_file(body.url)
    if not f:
        raise HTTPException(404, "That candidate is gone. Draw new options.")
    data = f.read_bytes()
    url = _store_mood(s, ch, body.mood.strip() or "normal 1", data, images.sniff(data)[0])
    shutil.rmtree(store.PORTRAITS / sid / "chars" / slug / "_candidates", ignore_errors=True)
    store.save_story(s)
    _auto_animate(sid, url)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/candidates")
def discard_candidates(sid: str, slug: str):
    _char(_story(sid), slug)
    shutil.rmtree(store.PORTRAITS / sid / "chars" / slug / "_candidates", ignore_errors=True)
    return {"ok": True}


class DrawSetIn(BaseModel):
    preset: str = "basic"            # basic / extended / cat:<category id> / action / action_adult (editable in Settings) / match (the moods your other characters have)
    moods: list[str] | None = None   # or an explicit list
    provider: str | None = None
    outfit: str = ""                 # draw them as this outfit's pictures...
    place: str = ""                  # ...and/or as pictures at this place (both empty = the usual pictures)


@app.get("/api/stories/{sid}/cast/{slug}/chart-rows")
def chart_rows(sid: str, slug: str):
    """The missing-picture chart: the lists of picture names its rows can show (the same lists "draw a set" uses), and which names never have an outfit version."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    adult = bool(s.get("nsfw"))
    own = [*(ch.get("moods") or {}), *[m for f in ("outfit_pics", "place_pics") for d in (ch.get(f) or {}).values() for m in d]]
    sets = [{"id": k, "label": v, "names": list(dict.fromkeys(moods.set_names(cfg, k, adult)))} for k, v in SET_NAMES.items()]
    sets += [{"id": "cat:" + c["id"], "label": c["name"], "names": list(dict.fromkeys(moods.draw_names(cfg, c["id"], adult)))}
             for c in moods.categories(cfg) if adult or not c.get("nsfw")]
    sets = [x for x in sets if x["names"]]
    every = {*own, *[m for x in sets for m in x["names"]]}
    return {"sets": sets, "unclothed": sorted(m for m in every if _unclothed(s, cfg, m))}


@app.post("/api/stories/{sid}/cast/{slug}/draw-set")
async def draw_mood_set(sid: str, slug: str, body: DrawSetIn):
    """Draw the rest of a character's pictures in the background, using what they already have as the face reference."""
    s, cfg = _story(sid), store.load_config()
    ch = _char(s, slug)
    _img_provider(cfg, body.provider, s)
    if body.moods:
        wanted = [m.strip().lower() for m in body.moods if m.strip()]
    elif body.preset == "match":
        wanted = characters.vocabulary_from_cast(s, slug)
    elif body.preset.startswith("cat:") or body.preset in ("action", "action_adult", "full"):
        cid = body.preset[4:] if body.preset.startswith("cat:") else "expressions" if body.preset == "full" else "actions"        # ("action", "action_adult" and "full" (the old Extended Full Set) are what older pages sent)
        cat = moods.category_def(cfg, cid)
        if not cat:
            raise HTTPException(400, "That image category no longer exists.")
        if cat["nsfw"] and not s.get("nsfw"):
            raise HTTPException(400, f"“{cat['name']}” is an adult category: it is only for stories with adult content switched on (📝 Story → ⚙ Story settings → Content).")
        wanted = moods.draw_names(cfg, cid, bool(s.get("nsfw")))
    else:
        wanted = moods.set_names(cfg, body.preset, bool(s.get("nsfw")))   # the player's own Basic / Extended lists: used as written
    outfit, place = body.outfit.strip().lower(), _place_key(body.place)
    if outfit and outfit not in (ch.get("outfits") or {}):
        raise HTTPException(404, "That outfit is not there any more.")
    if place and not any(_place_key(x["name"]) == place for x in s.get("places", [])):
        raise HTTPException(404, "That place is not there any more.")
    field, key = gallery.destination(outfit, place)
    have = (ch.get("moods") or {}) if field == "moods" else ((ch.get(field) or {}).get(key) or {})
    todo = [m for m in dict.fromkeys(wanted) if m not in have and not (outfit and _unclothed(s, cfg, m))]
    if not todo:
        raise HTTPException(400, "Nothing to draw: this character already has all of those pictures (or the set is empty).")
    job = _new_job("set", sid, len(todo))
    job["result"] = {"slug": slug, "moods": todo, "drawn": [], "failed": []}

    async def work(j: dict) -> None:
        for i, mood in enumerate(todo):
            j["current"] = f"Drawing “{mood}” ({i + 1} of {len(todo)})…"
            try:
                await _draw_mood(sid, slug, mood, body.provider, outfit=outfit, place=place)
                j["result"]["drawn"].append(mood)
            except HTTPException as e:
                j["result"]["failed"].append(f"{mood}: {e.detail}")
                if len(j["result"]["failed"]) >= 3:   # something is wrong (service down, bad key): stop instead of failing 20 times
                    raise HTTPException(502, "Stopped after 3 failures. " + j["result"]["failed"][-1])
            j["done"] = i + 1

    asyncio.create_task(_run_job(job, work))
    return {"job": job["id"], "moods": todo}


@app.post("/api/stories/{sid}/cast/{slug}/redraw-all")
async def redraw_all_pictures(sid: str, slug: str):
    """After a new "normal 1" is chosen: delete every other picture of this character (all moods and earlier versions) and redraw those moods from the new face."""
    s = _story(sid)
    ch = _char(s, slug)
    moods = ch.get("moods") or {}
    keep = moods.get("normal 1")
    if not keep:
        raise HTTPException(400, "This character has no \"normal 1\" picture to redraw from.")
    todo = [m for m in moods if m != "normal 1"]
    if not todo:
        raise HTTPException(400, "This character has no other pictures to redraw.")
    for u, slot in picturebin.slots(ch).items():
        if u != keep and slot["field"] in ("moods", "alts"):
            picturebin.put(sid, ch, u, slot)
    ch["moods"] = {"normal 1": keep}
    ch["alts"] = {}
    store.save_story(s)
    return await draw_mood_set(sid, slug, DrawSetIn(moods=todo))


def _clean_for_scene(text: str) -> str:
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)           # status panels
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)                  # image tags
    text = re.sub(r"^\[//\]:.*$", "", text, flags=re.MULTILINE)       # hidden comment line
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _for_tracker(text: str, cap: int = 12000) -> str:
    """A reply as the side-panel helper should read it. Unlike the picture cleaner this KEEPS the fenced status / [SYSTEM NOTIFICATION]
    blocks (that is where totals and quest progress are written), and when it has to cut, it keeps the end of the reply, where they usually are."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"^\[//\]:.*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if len(text) <= cap else text[: cap // 3] + "\n[…]\n" + text[-(cap - cap // 3):]


def _json_in(text: str):
    """The JSON in a helper's answer (small slips a local model makes are repaired; None when there is nothing usable)."""
    return localai.loads_loose(text)


async def _describe_scene(s: dict, cfg: dict, turn_text: str) -> tuple[str, list[str], dict]:
    """Ask the story's text model for one image prompt from a reply, naming the characters in it."""
    prov, model = _role(cfg, s, "small", "scene prompt")
    names = [c["name"] for c in s.get("cast", [])] + [prompting.player_name(s)]
    system = ("You write image-generation prompts from story passages. Pick the single most visual moment. Reply with ONLY JSON: "
              '{"scene": "<one or two sentences: setting, who is present, their poses and expressions, lighting; make each character’s mood clear in both face and body language>", '
              '"characters": ["<names of the characters visible>"], "moods": {"<character name>": "<their expression in one word>"}}. '
              "Use only names from the known list. "
              + ("Adult content is allowed in this story: an intimate or explicit moment may be described as it happens, between adults only "
                 "(everyone shown is 18 or older with adult features)." if s.get("nsfw") else
                 "Keep it safe for work: no nudity or explicit content; for intimate moments choose a different frame."))
    user = f"Known characters: {', '.join(names)}\n\nPassage:\n{_clean_for_scene(turn_text)[:6000]}"
    out = await providers.complete(prov, model, system, [{"role": "user", "content": user}], temperature=0.3,
                                   max_tokens=400, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    if not isinstance(j, dict) or not j.get("scene"):
        raise HTTPException(502, "The text model did not return a usable scene description. Try again, or type one in.")
    moods = {str(k).lower(): str(v).lower() for k, v in (j.get("moods") or {}).items()} if isinstance(j.get("moods"), dict) else {}
    return str(j["scene"]), [str(x) for x in j.get("characters", [])], moods


_ACTION_WORDS = re.compile(r"\b(walk\w*|run\w*|ran|stand\w*|stood|sit\w*|sat|lean\w*|turn\w*|reach\w*|grab\w*|hold\w*|held|lift\w*|point\w*|smil\w*|frown\w*|glar\w*|laugh\w*|step\w*|kneel\w*|climb\w*|"
                          r"swing\w*|strike\w*|struck|raise\w*|draw\w*|drew|open\w*|close\w*|push\w*|pull\w*|look\w*|watch\w*|cross\w*|fold\w*)\b", re.IGNORECASE)


def _template_scene(s: dict, text: str) -> tuple[str, list[str], dict]:
    """A scene description with no AI call (art.scene_template): who is shown (the narrator's portrait tags, else cast names in the reply) with their moods, the place (a place
    tag or the Place tracker) and the most active narration sentence. Simpler than the model's, and free."""
    tags = [(a.strip(), b.split("@")[0].strip().lower()) for a, b in _PORTRAIT_TAG.findall(text)]
    player = prompting.player_name(s).lower()
    names, moods = [], {}
    for n, m in tags:
        if n.lower() != player and n not in names:
            names.append(n)
        moods[n.lower()] = re.sub(r"\s*\d+$", "", m)
    clean = _clean_for_scene(text)
    if not names:
        names = [c["name"] for c in s.get("cast", []) if not c.get("player") and re.search(rf"\b{re.escape(c['name'].split()[0])}\b", clean, re.IGNORECASE)][:3]
    place = ""
    pm = re.findall(r"!\[\]\(place:([^)\n]+)\)", text)
    if pm:
        p = next((x for x in s.get("places", []) if x["name"].lower() == pm[-1].strip().lower()), None)
        place = (p.get("description") or p["name"]) if p else pm[-1].strip()
    else:
        for f in tracker.active_fields(s):
            if f["label"].strip().lower() in ("place", "location") and f["id"].split(".")[0] in ("scene", "me"):
                place = str(((s.get("tracker") or {}).get(f["id"].split(".")[0]) or {}).get(f["id"].split(".")[1]) or "")
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", re.sub(r"[\"“”][^\"“”]{0,400}[\"“”]", "", clean)) if 25 <= len(x.strip()) <= 260]
    act = next((x for x in sents if _ACTION_WORDS.search(x) and any(n.split()[0].lower() in x.lower() for n in names)), None) or next((x for x in sents if _ACTION_WORDS.search(x)), sents[0] if sents else "")
    who = ", ".join(f"{n}" + (f" ({moods[n.lower()]})" if moods.get(n.lower()) and moods[n.lower()] not in ("normal", "default") else "") for n in names[:3])
    scene = " ".join(x for x in ((f"In {place}." if place else ""), (f"{who}." if who else ""), act) if x).strip()
    return scene[:600], names[:3], moods


TAG_QUALITY = "masterpiece, high score, great score, absurdres"
ANIMA_QUALITY = "masterpiece, best quality, score_8, newest, highres, absurdres"       # Anima's own quality / time words (it is not trained on Illustrious's "high score, great score")
ANIMA_NEGATIVE = ("score_1, score_2, score_3, jpeg artifacts, sepia, flat color, chibi, child, loli, shota, aged down, oily skin, plastic skin, "
                  "extra limbs, fused fingers, mutated hands, bad proportions, long neck, deformed face")      # (child words in the negative keep every character visibly adult)
TAG_NEGATIVE = ("lowres, bad anatomy, bad hands, text, error, missing finger, extra digits, cropped, worst quality, "
                "low quality, low score, bad score, signature, watermark, blurry")


MOOD_LOOKS = {   # what to draw for common mood names (numbers like "angry 2" are stripped first): the face AND the body language
    "normal": "calm neutral expression, relaxed posture, arms at sides",
    "smile": "warm genuine smile reaching the eyes, relaxed open shoulders, head slightly tilted",
    "shy": "shy and embarrassed, blushing cheeks, eyes looking away, head ducked, shoulders drawn in, fingers fidgeting at chest",
    "surprise": "surprised, wide eyes, raised eyebrows, open mouth, leaning back slightly, hands raised",
    "sulky": "sulking, pouting lips, puffed cheeks, eyes cut sideways toward the side, brows low, facing the viewer",
    "fear": "terrified, wide frightened eyes, pale face, trembling lips, shoulders hunched, hands clutched to chest, shrinking back",
    "sad": "sad, teary eyes, trembling lower lip, eyebrows angled up in the middle, downcast gaze, slumped shoulders, head bowed",
    "angry": "furious, deep furrowed brows, glaring eyes, clenched teeth, tense shoulders, fists clenched, leaning forward",
    "scorn": "scornful, half-lidded eyes looking down the nose, one eyebrow raised, curled disdainful smirk, chin raised, arms crossed",
    "despair": "despair, tears running down the cheeks, hollow lifeless eyes, mouth slightly open, slumped shoulders, hands limp or covering the face",
    "combat": "in the middle of a fight: striking or lunging with a weapon or fists, body twisted in motion, teeth gritted, eyes locked on an enemy, hair and clothes flying, sweat and dirt, motion on the strike",
    "cute": "cute pose, blushing, playful smile, winking or wide sparkling eyes, head tilted, hands near face",
    "dead": "dead: a lifeless body lying limp on the ground, eyes half-open and glassy, slack jaw, pale grey skin, limbs sprawled awkwardly",
    "zombie": "undead, pale grey skin, glowing red eyes, torn uniform, slack jaw, hunched lurching posture",
    # ---- action moods (one character in the middle of physical action)
    "strike": "throwing a fierce blow: a punch, kick or sword swing, body twisted into the strike, teeth gritted, eyes locked on the target, motion blur on the strike",
    "guard": "guarding: bracing behind raised forearms or a shield, feet planted, eyes narrowed, flinching as the blow lands, debris flying",
    "dodge": "dodging: twisting sharply out of the way of an attack, hair and clothes whipping, wide alert eyes, off-balance but fast",
    "charge": "charging forward at a run, leaning into the sprint, mouth open in a shout, weapon raised or fists ready, wind in the hair",
    "leap": "leaping through the air, limbs extended, weapon or fists ready, clothes and hair streaming, the ground far below",
    "aim": "aiming a ranged weapon (bow, rifle, pistol or spell focus), one eye narrowed, steady grip, intense calm focus",
    "cast": "casting a spell: hands raised and glowing with magical light, eyes lit, wind lifting hair and clothes, deep concentration",
    "draw weapon": "drawing a weapon: hand on the hilt or grip, blade half out, narrowed eyes, low ready stance, tense",
    "wounded": "badly wounded: clutching a bleeding side, grimacing in pain, torn dirty clothes, sweat, bracing on one knee or against a wall",
    "knocked down": "knocked down: thrown backwards by a blow, mid-fall, mouth open in a gasp, arms flung out, dust and debris around",
    "defeated": "defeated: on one knee, head bowed, weapon dropped or broken, battered and bruised, panting, hair hanging over the face",
    "exhausted": "exhausted after the fight: bent forward with hands on knees, panting hard, sweat running down, hair stuck to the face",
    "flee": "running for their life: sprinting, looking back over a shoulder in fear, hair and clothes streaming, desperate",
    "sneak": "sneaking: crouched low and silent, one finger to the lips or a hand on a blade, eyes scanning the shadows",
    "battle cry": "roaring a battle cry: head thrown back, mouth wide open, veins standing out, fist or weapon raised, fierce glare",
    "victory": "triumphant after winning: fist or weapon raised high, fierce grin, chest heaving, standing over the battlefield",
    # ---- intimate moods, softened (the adult versions below are used only in stories with adult content on)
    "aroused": "flustered and blushing, flushed cheeks, nervous quick breathing, shy sideways glance",
    "seductive": "confident flirtatious pose, sultry half-lidded gaze, soft smile, head tilted, leaning forward",
    "undressing": "taking off a coat or jacket, hands at the collar, glancing aside",
    "lingerie": "in a silky robe and sleepwear, hand on hip, soft bedroom light",
    "showering": "stepping out of a steamy bathroom wrapped in a towel, wet hair, shoulders covered",
    "bathing": "relaxing in a bubble bath, shoulders above the foam, steam, hair pinned up",
    "nude": "wrapped in a bedsheet, bare shoulders, tasteful and fully covered",
    "climaxing": "overwhelmed with joy, eyes shut, head thrown back, radiant smile",
    "afterglow": "resting in bed, drowsy smile, tousled hair, blanket pulled up",
}


MOOD_LOOKS_ADULT = {   # stories with adult content on: the same picture types, shown without softening
    "aroused": "aroused: flushed cheeks, parted lips, heavy-lidded eyes, quickened breathing, a hand at the throat or in the hair",
    "seductive": "seductive pose: sultry half-lidded gaze, a knowing smile, head tilted, one shoulder bared, leaning toward the viewer",
    "undressing": "undressing: pulling clothes off, shirt or dress half off, bare shoulders and chest, glancing at the viewer",
    "lingerie": "wearing revealing lingerie, confident pose, hand on hip, soft bedroom light",
    "showering": "in the shower, wet skin and hair, water running over bare shoulders and chest, steam, eyes closed",
    "bathing": "relaxing in a bath, wet bare shoulders and chest above the water, steam, flushed cheeks, hair pinned up",
    "nude": "nude, completely unclothed, the whole body visible from the head to the thighs, relaxed confident pose, one hand on the hip, soft light",
    "climaxing": "in the throes of pleasure: eyes shut or rolled back, mouth open in a gasp, flushed skin, back arched, tangled hair",
    "afterglow": "in the afterglow: lying back, flushed and tousled, a sheet pulled loosely over the body, drowsy smile, damp hair",
    # sexual positions: ONLY this character is in the picture; the partner is never shown (out of frame, or only a hand or the edge of a body at the border)
    "riding cowgirl": "in the riding cowgirl position, straddling a partner who is out of frame, the partner's cock deep inside her pussy at the bottom of the picture and visibly sliding in and out, knees wide and hips low, seen from the front, body upright with the back arched, hands braced on the partner below the frame or in their own hair, head tilted back, flushed face, parted lips, half-closed eyes, bare skin glistening with sweat",
    "riding reverse cowgirl": "in the reverse cowgirl position, straddling a partner who is out of frame, seen from behind and slightly from the side, back arched, hips low, one hand braced on the partner's legs below the frame, face turned over the shoulder toward the viewer, flushed, lips parted, glistening with sweat",
    "doggy-style": "in the doggy-style position, on hands and knees on a bed, the partner's cock penetrating her from behind and clearly visible, hips raised and back arched, seen from the side and slightly behind, gripping the sheets, face turned over the shoulder toward the viewer, flushed, mouth open, glistening with sweat, a partner behind them who is out of frame",
    "blowjob": "giving oral sex, kneeling, face tilted up and looking up at the viewer with flushed cheeks and half-closed eyes, mouth around the partner's cock at the bottom edge of the picture, the partner themself out of frame, saliva, one hand braced on the partner's thigh, the bare body visible down to the thighs",
    "missionary": "in the missionary position, lying on their back on a bed, legs raised and parted, seen from the side and slightly above, with the head at the top of the picture on the pillow and the legs toward the bottom, back arched, head pressed into the pillow, gripping the sheets, flushed face, open mouth, eyes shut or half-closed, glistening with sweat, a partner above them who is out of frame",
    "anal": "in an anal sex scene, on hands and knees on a bed with the hips raised and the back arched, seen from the side and slightly behind, face turned over the shoulder toward the viewer, flushed, mouth open, gripping the sheets, glistening with sweat, a partner behind them who is out of frame",
    # how a scene ends: ONLY this character is in the picture, the partner is never shown (out of frame)
    "creampie": "after a creampie, lying on their back on a bed with the head on the pillow at the top of the picture and the legs parted, seen from the side and slightly above, semen leaking from the pussy, flushed and panting, half-closed eyes, glistening with sweat, the partner out of frame",
    "anal creampie": "after an anal creampie, on hands and knees with the hips raised, seen from behind and slightly from the side, semen leaking from the ass, face turned over the shoulder toward the viewer, flushed and panting, glistening with sweat, the partner out of frame",
    "face cum": "with semen on the face, kneeling, face tilted up toward the viewer, semen on the cheeks, lips and eyelashes, flushed, half-closed eyes, a tired satisfied smile, the bare shoulders, chest and arms visible, the partner out of frame",
    "ass cum": "with semen on the ass, on hands and knees with the hips raised, seen from behind and slightly from the side, semen over the buttocks and lower back, face turned over the shoulder toward the viewer, flushed, glistening with sweat, the partner out of frame",
    "pussy cum": "with semen on the pussy and inner thighs, lying back with the head on the pillow at the top of the picture and the legs parted, seen from the side and slightly above, flushed and panting, half-closed eyes, glistening with sweat, the partner out of frame",
    "swallow": "swallowing a mouthful of semen, kneeling, head tipped back with the chin raised and the throat stretched mid-gulp, lips closed or just parted, eyes closed or half-closed, strings of semen at the corner of the lips and on the chin, flushed, the partner out of frame",
    "mouth cum": "with semen in the open mouth, kneeling, face tilted up toward the viewer, tongue out, semen pooled on the tongue and on the lips, flushed, half-closed eyes, the bare shoulders, chest and arms visible, the partner out of frame",
    "dead": "dead: a lifeless body lying in a pool of blood, a visible fatal wound, blood on the face and clothes, eyes half-open and glassy, slack jaw, pale grey skin, limbs sprawled awkwardly",
    "combat": "in the middle of a brutal fight: striking or lunging with a weapon or fists, body twisted in motion, teeth gritted, eyes locked on an enemy, cuts and blood spatter, sweat and dirt, torn clothes, motion on the strike",
}
MOOD_FRAMING = {   # picture types that need a different frame than a chest-up portrait
    "combat": "Dynamic three-quarter action shot, slightly low camera angle, motion in the scene, battlefield or ruins softly in the background. The face, shoulders, arms and weapon are the focus and fill the upper half of the picture.",
    "dead": "Upper body seen from above, lying on their back on the ground, the face clearly visible and turned toward the viewer.",
    "riding cowgirl": "Wide shot from the front and slightly below, showing the face, chest, hips and thighs of the one person in the picture and, at the bottom edge, the partner's cock entering her; the rest of the partner is not shown. Bedroom, soft light.",
    "nude": "Three-quarter shot from the front showing the whole body from the head to the thighs, standing, looking at the viewer. Bedroom, soft light.",
    "riding reverse cowgirl": "Three-quarter shot from behind and to the side, the back, hips and the face turned over the shoulder visible; the partner is not shown. Bedroom, soft light.",
    "doggy-style": "Wide shot from the side and slightly behind, the whole body from head to knees on a bed on hands and knees, the arched back, hips and the face turned toward the viewer visible and the partner's cock entering her from behind; the rest of the partner is not shown. Bedroom, soft light.",
    "blowjob": "Medium shot from above and in front, kneeling on a bed: the whole upper body is in the picture, from the head down past the chest to the thighs, the face looking up at the viewer; the partner is cropped out of the picture. Bedroom, soft light.",
    "missionary": "Shot from the side and slightly above, lying on a bed with the head on the pillow at the top of the picture, the face, chest and raised legs visible; the partner is not shown. Bedroom, soft light.",
    "anal": "Three-quarter shot from the side and slightly behind, on hands and knees, the arched back, hips and the face turned toward the viewer visible; the partner is not shown. Bedroom, soft light.",
    "creampie": "Shot from the side and slightly above, lying on a bed with the head on the pillow at the top of the picture, the face, chest and parted legs visible; the partner is not shown. Bedroom, soft light.",
    "anal creampie": "Three-quarter shot from behind and slightly to the side, on hands and knees, the hips and the face turned over the shoulder visible; the partner is not shown. Bedroom, soft light.",
    "face cum": "Medium shot from above and in front, kneeling on a bed: the whole upper body is in the picture, from the head down past the chest to the thighs, the face in the upper half and looking up at the viewer; the partner is cropped out of the picture. Bedroom, soft light.",
    "ass cum": "Three-quarter shot from behind and slightly to the side, on hands and knees, the lower back, hips and the face turned over the shoulder visible; the partner is not shown. Bedroom, soft light.",
    "pussy cum": "Shot from the side and slightly above, lying back on a bed with the head on the pillow at the top of the picture, the face, chest, hips and thighs visible; the partner is not shown. Bedroom, soft light.",
    "swallow": "Medium shot from above and in front, kneeling on a bed: the whole upper body is in the picture, from the head down past the chest to the thighs, the face in the upper half and looking up at the viewer; the partner is cropped out of the picture. Bedroom, soft light.",
    "mouth cum": "Medium shot from above and in front, kneeling on a bed: the whole upper body is in the picture, from the head down past the chest to the thighs, the face in the upper half and looking up at the viewer; the partner is cropped out of the picture. Bedroom, soft light.",
}
# Picture types that are a face and a feeling. Anything else (combat, dead, stripping, showering, running, sleeping...) is an ACTION picture: drawn as a
# three-quarter shot that shows the action, with the face and upper body as the focus (and shown cropped to the upper body in the story).
EXPRESSION_MOODS = {"default", "normal", "smile", "happy", "laugh", "laughing", "shy", "surprise", "surprised", "sulky", "fear", "scared", "sad", "angry", "scorn",
                    "despair", "cute", "stern", "flustered", "unimpressed", "trusting", "determined", "worried", "confused", "bored", "disgusted",
                    "embarrassed", "blush", "blushing", "cry", "crying", "smug", "curious", "proud", "nervous", "tired", "excited", "love", "flirty",
                    "calm", "serious", "thinking", "pout", "annoyed", "suspicious", "relieved", "hopeful", "guilty", "jealous", "lonely", "grim", "cold", "zombie",
                    "grin", "grinning", "smirk", "glare", "pensive", "sheepish", "amused", "wary", "resigned", "stunned", "awkward", "smug", "cheerful", "playful", "mischievous", "teasing", "dazed"}
ACTION_FRAMING = ("Three-quarter shot that shows the whole action and the body, with the face, shoulders and hands as the focus in the upper half of the picture.")
ACTION_FRAMING_TAGS = "cowboy shot, face focus, dynamic pose"


_cfg_override: contextvars.ContextVar = contextvars.ContextVar("cfg_override", default=None)


def _cfg_now() -> dict:
    """The settings, or (while a prompt preview is built) the settings with the editor's unsaved values on top. Per request, so other requests never see it."""
    return _cfg_override.get() or store.load_config()


def _is_action(mood: str) -> bool:
    return moods.is_action(_cfg_now(), mood)


def _story_mood(s: dict | None, mood: str, key: str) -> str:
    """A story can reword a picture type for itself: story["art"]["mood_looks"] / ["mood_framing"] / ["mood_framing_tags"] = {"dead": "..."} (the mood tag stays the same)."""
    return str((((s or {}).get("art") or {}).get(key) or {}).get(_mood_base(mood), "")).strip()


def _framing(mood: str, tags: bool = False, s: dict | None = None) -> str:
    base = _mood_base(mood)
    if (own := _story_mood(s, mood, "mood_framing_tags" if tags else "mood_framing")):
        return own
    if (own := str(moods.def_of(_cfg_now(), mood).get("framing_tags" if tags else "framing") or "").strip()):
        return own           # the player edited this picture type (Image categories)
    if tags:
        return MOOD_FRAMING_TAGS.get(base) or (ACTION_FRAMING_TAGS if _is_action(mood) else "")
    return MOOD_FRAMING.get(base) or (ACTION_FRAMING if _is_action(mood) else "")


MOOD_FRAMING_TAGS = {"nude": "cowboy shot, standing, looking at viewer, bedroom", "undressing": "cowboy shot, standing, looking at viewer",
                     "lingerie": "cowboy shot, standing, bedroom", "showering": "cowboy shot, from side, bathroom, steam", "bathing": "upper body, bathtub, steam",
                     "climaxing": "upper body, from front, bed, looking at viewer", "afterglow": "cowboy shot, lying, on side, bed, looking at viewer",
                     "aroused": "upper body, looking at viewer", "seductive": "cowboy shot, looking at viewer",
                     "combat": "fighting, action shot, dynamic pose, dynamic angle, motion blur, cowboy shot, face focus", "dead": "upper body, lying, on back, from above, on ground, face visible",
                     "riding cowgirl": "from front, from below, wide shot, pov, penis, sex, vaginal, penetration, solo focus, bedroom",
                     "riding reverse cowgirl": "from behind, from below, ass focus, looking back, bedroom",
                     "doggy-style": "full body, from side, from behind, looking back, penis, sex, vaginal, penetration, solo focus, bedroom",
                     "blowjob": "cowboy shot, from above, pov, looking up, kneeling, solo focus, bedroom",
                     "missionary": "cowboy shot, from above, lying, on bed, solo focus, bedroom",
                     "anal": "from behind, close-up on hips, ass focus, looking back, bedroom",
                     "creampie": "cowboy shot, from above, lying, on bed, solo focus, bedroom",
                     "anal creampie": "cowboy shot, from behind, looking back, solo focus, bedroom",
                     "face cum": "cowboy shot, from above, pov, looking up, kneeling, solo focus, bedroom",
                     "ass cum": "cowboy shot, from behind, looking back, solo focus, bedroom",
                     "pussy cum": "cowboy shot, from above, lying, on bed, solo focus, bedroom",
                     "swallow": "cowboy shot, from above, pov, looking up, kneeling, solo focus, bedroom",
                     "mouth cum": "cowboy shot, from above, pov, looking up, kneeling, solo focus, bedroom"}


def _mood_base(mood: str) -> str:
    return re.sub(r"\s*\d+$", "", mood.strip().lower())


def _mood_look(mood: str, adult: bool = False, s: dict | None = None) -> str:
    base = _mood_base(mood)
    if (own := _story_mood(s, mood, "mood_looks")):
        return own
    cfg0 = _cfg_now()
    if (own := str(moods.def_of(cfg0, mood).get("look") or "").strip()):
        return own           # the player edited this picture type (Image categories)
    mine = {str(k).strip().lower(): str(v).strip() for k, v in (cfg0.get("mood_looks") or {}).items() if str(v).strip()}
    return mine.get(base) or (adult and MOOD_LOOKS_ADULT.get(base)) or MOOD_LOOKS.get(base, f"{base} expression")


# ---------------- adult (NSFW) picture maker: off by default ----------------
EXPLICIT_RE = re.compile(
    r"\b(nude|nudity|naked|topless|bottomless|unclothed|undress(?:ed|ing)?|breasts?|nipples?|genitals?|penis|vagina|pussy|"
    r"sex|sexual(?:ly)?|intercourse|making love|orgasm\w*|aroused|arousal|erotic|explicit|nsfw|lewd|"
    r"blowjob|fellatio|cunnilingus|masturbat\w*|cum|stripping|stripped|strips off|showering|in the shower|bathing|bathes|undressing)\b", re.IGNORECASE)
# The editable list (🖼 Art → Picture makers → Adult (NSFW) pictures). Used whenever that box is empty. Whole words or phrases; chosen so ordinary scenes
# ("a shower of sparks", "thrusts his sword", "oral report", "the strip mall") do not trigger it.
NSFW_TYPES_DEFAULT = ("nude, naked, nudity, topless, bottomless, undressed, undressing, unclothed, disrobing, disrobed, stripping, stripped, strips off, "
                      "lingerie, underwear, panties, bra, thong, see-through, wet t-shirt, towel only, covered only by a sheet, "
                      "breasts, nipples, buttocks, bare bottom, genitals, penis, vagina, crotch, "
                      "aroused, arousal, horny, lust, lustful, sexy, seductive, sensual, bedroom eyes, "
                      "sex, sexual, intercourse, making love, lovemaking, foreplay, orgasm, climaxing, "
                      "erotic, explicit, nsfw, lewd, kinky, fetish, bondage, bdsm, "
                      "showering, in the shower, bathing, skinny dipping, in bed together, under the covers, "
                      "straddling, spread legs, groping, fondling, "
                      "oral sex, blowjob, fellatio, cunnilingus, handjob, masturbating, fingering herself, fingering himself, "
                      "cum, ejaculation, threesome, orgy")
NSFW_WORDS_TAGS = "nsfw, explicit, uncensored, nude"
NSFW_WORDS_ANIMA = "explicit, nsfw, uncensored, anatomically correct"      # Anima's rating tags; "nude" is left to the picture type, so clothed adult pictures (aroused, seductive) stay clothed
NSFW_WORDS_PONY = "rating_explicit, nsfw, explicit, uncensored, nude"
NSFW_WORDS_NATURAL = "Explicit, uncensored adult image: nudity and sexual content shown openly, adults only."


def _is_explicit(text: str, cfg: dict | None = None) -> bool:
    """True when a scene description or mood names nudity or sexual content (only checked in stories with adult content on). Your own words from
    🖼 Art → Picture makers → Adult (NSFW) pictures count too (whole words or phrases, any case)."""
    if EXPLICIT_RE.search(text or ""):
        return True
    own = [w.strip().lower() for w in re.split(r"[,\n]", str(((cfg or {}).get("image_nsfw") or {}).get("types") or NSFW_TYPES_DEFAULT)) if w.strip()]
    low = (text or "").lower()
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in own)


SENSUAL_RE = re.compile(r"\b(kiss(?:es|ed|ing)?|caress\w*|moan\w*|gasp(?:s|ed|ing)?|lingerie|underwear|panties|bra|thong|cleavage|straddl\w*|grind(?:s|ing)?|lust\w*|desire|seduc\w*|sensual\w*|"
                        r"in bed|between the sheets|under the covers|fondl\w*|grop\w*|nibbl\w*|shirtless|towel|embrace[sd]?|pressed against|pinned|breathless|arous\w*)\b", re.IGNORECASE)


def _adult_moment(s: dict, cfg: dict, kind: str, scene: str, tail: str = "") -> bool:
    """Adult stories only: is this picture (kind: "scene" or "now") of an erotic moment, so it should be drawn with the adult picture maker / adult wording?
    The per-picture switch (Art → Style & options) can turn it off. A scene counts when it names nudity or sex, or when the scene together with the end of the
    reply is full of sensual words (kissing, caressing, lingerie, in bed...)."""
    if not s.get("nsfw") or not (s.get("art") or {}).get(f"{kind}_nsfw_auto", True):
        return False
    return _is_explicit(scene, cfg) or len(SENSUAL_RE.findall(scene + " " + tail)) >= 3


_NS_STORY_KEYS = ("on", "maker", "words", "style_mode", "style", "tweaks", "face")


def _ns_for(cfg: dict | None, s: dict | None) -> dict:
    """The adult-picture maker settings a story uses: the app's default (what is chosen on the home screen's settings) with the story's own choices over it."""
    own = (s or {}).get("nsfw_pic") or {}
    return {**((cfg or {}).get("image_nsfw") or {}), **{k: v for k, v in own.items() if k in _NS_STORY_KEYS}}


def _nsfw_provider(cfg: dict, s: dict) -> dict | None:
    """The separate maker for explicit pictures (🖼 Art → Picture makers), or None when it is off, not set, or the story has adult content off."""
    ns = _ns_for(cfg, s)
    if not (ns.get("on") and s.get("nsfw") and "|" in (ns.get("maker") or "")):
        return None
    pid, model = ns["maker"].split("|", 1)
    prov = next((p for p in cfg.get("image_providers", []) if p["id"] == pid), None)
    if not prov:
        return None
    if prov.get("type") == "comfyui":
        if _is_flux_model(model):
            fp = {**_flux_provider(cfg, s, model), "id": pid, "nsfw_maker": True}
            if not _is_anima(model) and fp.get("ref_mode") != "none":      # FLUX.2 klein's adult pictures: the LoRAs and reference settings chosen under Adult pictures → Settings for this model (they were ignored here before), and only the face of the reference goes in so everyday clothes do not carry over
                own = {k: v for k, v in (((ns.get("tweaks") or {}).get(model)) or {}).items() if k in ("loras", "extra_positive", "extra_negative", "ref_count", "ref_crop") and str(v).strip()}
                fp["model_tweaks"] = {model: {**(fp.get("model_tweaks") or {}).get(model, {}), "ref_crop": "face", **own}}
                fp["_tight_face"] = "head"      # the head with its hair, no clothes
            if _is_anima(model):      # Anima's adult pictures: its own words from Adult pictures → Settings for this model (style, negatives, LoRAs) on top of its everyday ones
                own = {k: v for k, v in (((ns.get("tweaks") or {}).get(model)) or {}).items() if k in ("loras", "extra_positive", "extra_negative", "prompt_style") and str(v).strip()}
                fp["model_tweaks"] = {model: {**(fp.get("model_tweaks") or {}).get(model, {}), **own}}
            return fp
        # Explicit pictures use their OWN settings for this model (🖼 Art → Picture makers → Adult (NSFW) pictures), never the model's ordinary ones: tuned so the face
        # follows the character's first picture (Normal 1). Defaults: a strong face match from that one picture, cropped to the face.
        own = dict(((ns.get("tweaks") or {}).get(model)) or {})
        direction = ((s.get("art") or {}).get("direction") or "").lower()
        if (ns.get("style_mode") or "match") == "match" and re.search(r"photo|realistic", direction) and not re.search(r"semi-?realistic|paint|illustrat|anime|cartoon|comic|watercolor", direction):
            # A photorealistic story: this model's extra style words (kept per model, tuned for another story) must not fight it: painterly words are dropped from the extra positive
            # words, and "photo" words from the extra negative ones.
            split = lambda t: [w for w in re.split(r"\s*,\s*", t or "") if w]
            own["extra_positive"] = ", ".join(w for w in split(own.get("extra_positive")) if not re.search(r"paint|illustrat|anime|cartoon|semi-?realistic|brush|cel|sketch", w, re.IGNORECASE))
            own["extra_negative"] = ", ".join(w for w in split(own.get("extra_negative")) if not re.fullmatch(r"(photos?|photograph|photographic|photorealistic|realistic|3d(?: render)?|render)", w, re.IGNORECASE))
        tw = {"ref_end": "0.95", "ref_crop": "face", "ref_count": "1", **own}
        if not own.get("ref_weight"):
            tw["ref_weight"] = str(float(ns.get("face") or 0.85))
        if not (own.get("style_override") or "").strip() and (ns.get("style_mode") or "match") == "own" and (ns.get("style") or "").strip():
            tw["style_override"] = ns["style"].strip()      # (older setting: one style for every model)
        if _remembered_style(prov, model):
            tw["prompt_style"] = _remembered_style(prov, model)       # the explicit settings of a model replace its ordinary ones, but its remembered prompt style carries over
        return {**prov, "model": model, "prompt_style": _remembered_style(prov, model) or ("natural" if _model_family(model) == "real" else "tags"), "nsfw_maker": True,
                "ref_mode": "one_character", "model_tweaks": {**(prov.get("model_tweaks") or {}), model: tw}}
    return {**prov, "model": model or prov.get("model", ""), "nsfw_maker": True}


NSFW_START = {"ref_weight": "0.85", "ref_end": "0.95", "ref_crop": "face", "ref_count": "1"}   # where a model's explicit-picture settings start




def _explicit_main(prov: dict, s: dict | None = None) -> dict:
    """The main picture maker draws an explicit picture (no separate adult maker is in use). A maker that takes reference pictures (FLUX.2) must not copy the references' everyday
    clothes, so only the face region of the reference is sent; everything else about the picture comes from the description.
    LoRAs: the player's own adult LoRAs for this model (Adult pictures → Settings for this model) replace its everyday ones."""
    out = {**prov, "_explicit_main": True}
    m = prov.get("model", "")
    own = ((_ns_for(_cfg_now(), s).get("tweaks") or {}).get(m) or {}).get("loras")
    if prov.get("type") == "comfyui" and (own or "").strip():     # LoRAs for this model's explicit pictures replace its everyday ones
        out["model_tweaks"] = {**(prov.get("model_tweaks") or {}), m: {**((prov.get("model_tweaks") or {}).get(m) or {}), "loras": own}}
    if prov.get("type") == "comfyui" and prov.get("ref_mode") != "none":
        m = prov.get("model", "")
        out["model_tweaks"] = {**(out.get("model_tweaks") or {}), m: {**((out.get("model_tweaks") or {}).get(m) or {}), "ref_crop": "face"}}
        out["_tight_face"] = False
    return out


def _nsfw_art(art: dict, prov: dict) -> dict:
    """Explicit pictures with "use a different art style" on: the style you typed replaces the story's art direction (the face still follows Normal 1)."""
    o = ((prov.get("model_tweaks") or {}).get(prov.get("model", "")) or {}).get("style_override") if prov.get("nsfw_maker") else ""
    return {**art, "direction": o} if o else art


def _nsfw_words(cfg: dict, prov: dict, s: dict | None = None) -> str:
    own = (_ns_for(cfg, s).get("words") or "").strip()
    if own:
        return own
    if _wants_tags(prov):
        if _is_anima(prov.get("model", "")):
            return NSFW_WORDS_ANIMA
        return NSFW_WORDS_PONY if _model_family(prov.get("model", "")) == "pony" else NSFW_WORDS_TAGS
    return NSFW_WORDS_NATURAL


def _add_nsfw_words(prompt: str, negative: str, prov: dict, words: str, art: dict | None = None) -> tuple[str, str]:
    """Explicit words go first for tag models (they weigh early tags most) and at the end for sentence models; words that forbid nudity leave the negative prompt."""
    tags = _wants_tags(prov)
    prompt = f"{words}, {prompt}" if tags else f"{prompt}\n\n{words}"
    prompt = prompt.replace(images.SAFE_LINE, "").strip()
    keep = [x for x in re.split(r"\s*,\s*", negative or "") if x and not re.search(r"nsfw|nud|naked|explicit|sexual|cleavage|suggestive", x, re.IGNORECASE)]
    return prompt, ", ".join(keep)


def _remembered_style(prov: dict, model: str | None = None) -> str:
    """The prompt style (tags or natural sentences) remembered for this picture model (Art → Picture makers: choose it once and it follows the model), or ''."""
    m = model if model is not None else prov.get("model", "")
    v = ((prov.get("model_tweaks") or {}).get(m) or {}).get("prompt_style")
    return v if v in ("tags", "natural") else ""


def _wants_tags(prov: dict) -> bool:
    """Anime SDXL models (Illustrious, NoobAI...) follow short Danbooru-style tags better than sentences. What was remembered for the model wins over the service-wide setting."""
    mem = _remembered_style(prov)
    if mem:
        return mem == "tags"
    st, was = prov.get("prompt_style"), prov.get("prompt_style_model")
    if st and (not was or was == prov.get("model")):        # the service-wide style was set for this very model (or before models were told apart)
        return st == "tags"
    if prov.get("type") == "comfyui":                       # another model than the one the style was set for: the usual style for its kind
        return _model_family(prov.get("model", "")) != "real"
    return False


async def _tag_prompt(s: dict, cfg: dict, art: dict, scene: str, chars: list[dict]) -> tuple[str, str]:
    """(positive, negative) for a tag-style image model: the text model turns the description into tags."""
    tags = await _tag_line(s, cfg, art, scene, chars)
    quality, neg_extra = _tag_quality()
    positive = ", ".join(x for x in ((art.get("direction") or "").strip(), tags, quality) if x)
    negative = ", ".join(x for x in ((art.get("negative") or "").strip(), TAG_NEGATIVE, neg_extra) if x)
    return positive, negative


_REFUSAL_RE = re.compile(r"^\W*(i can'?t|i cannot|i won'?t|i will not|i'm (?:not able|unable|sorry)|i am (?:not able|unable|sorry)|sorry|unfortunately|i'd rather not|i need to)\b|\b(i can'?t|i cannot|i won'?t) (?:write|generate|help|create|produce)\b", re.IGNORECASE)


def _check_tags(text: str) -> str:
    """The helper AI sometimes answers with a refusal or an explanation instead of tags. That text must never become the picture's prompt (it once drew a clean street scene instead of the bedroom):
    say so, so the picture can be redone, instead of drawing something unrelated."""
    t = (text or "").strip()
    if t and (_REFUSAL_RE.search(t[:300]) or len(t) > 1200 or len(re.findall(r"[.!?] [A-Z]", t)) >= 3):
        raise HTTPException(502, f"The helper AI that writes the picture's tags declined or answered with an explanation instead of tags: “{t[:160]}…”. Nothing was drawn. Try again, or pick another model for the \"image prompt\" helper in Settings.")
    return text


async def _tag_line(s: dict, cfg: dict, art: dict, scene: str, chars: list[dict]) -> str:
    prov, model = _role(cfg, s, "small", "image prompt")
    system = ("You write prompts for anime image models in Danbooru tag style. Reply with ONE line of comma-separated lowercase tags: "
              "subject count first (1girl, 2girls, 1boy, ...), then for each character hair, eyes, build and clothing, then expression, "
              "pose, action, setting, lighting and framing (e.g. upper body, from side, wide shot). When a mood or expression is given, make it unmistakable: use several "
              "specific tags for the eyes, eyebrows, mouth AND body language (posture, shoulders, hands), put them early, and prefer strong over subtle. No sentences, no character names, "
              "no quality tags, no markdown. " + ("Adult content is allowed here (adults only: everyone shown is 18 or older); use explicit tags when the scene calls for them. " if s.get("nsfw")
                                                  else "Keep it safe for work: no nudity or explicit content. ") + "If a Setting is given, clothing, props and style must suit that world. "
              "If a character's description gives a Colour palette or a Clothing style, the tags must use exactly those colours and that clothing, over any other outfit.")
    who = "\n".join(f"- {c['name']}: {c.get('appearance', '')}" for c in chars) or "(none given)"
    out = await providers.complete(prov, model, system, [{"role": "user", "content": f"Scene: {scene}\nCharacters:\n{who}" + (f"\nSetting: {art['setting']}" if art.get("setting") else "")}],
                                   temperature=0.3, max_tokens=300, num_ctx=cfg["num_ctx"], **_extras(cfg))
    tags = " ".join(_check_tags(out).replace("\n", " ").replace("`", "").split()).strip(" ,")
    if not tags:
        raise HTTPException(502, "The text model returned no tags. Try again, or switch this image provider to sentence-style prompts.")
    return tags


MOOD_TAGS = {   # the tag-style version of MOOD_LOOKS, so a mood portrait needs no text-model call
    "normal": "neutral expression, closed mouth, relaxed, arms at sides",
    "smile": "smile, warm smile, happy, relaxed shoulders, head tilt",
    "shy": "shy, embarrassed, blush, looking away, head down, shoulders in, fidgeting, hands at chest",
    "surprise": "surprised, wide eyes, raised eyebrows, open mouth, leaning back, hands up",
    "sulky": "sulking, pout, puffed cheeks, sideways glance, crossed arms, looking away",
    "fear": "scared, terrified, wide eyes, pale, trembling lips, hunched shoulders, hands clutched to chest, shrinking back",
    "sad": "sad, teary eyes, trembling lips, furrowed brow angled up, downcast eyes, slumped shoulders, head down",
    "angry": "angry, furious, furrowed brow, glaring, clenched teeth, tense shoulders, clenched fists, leaning forward",
    "scorn": "scornful, half-closed eyes, looking down at viewer, raised eyebrow, smirk, chin up, crossed arms",
    "despair": "despair, crying, tears streaming, empty eyes, open mouth, slumped shoulders, hands over face",
    "combat": "fighting, attacking, lunging, weapon swing, clenched teeth, glaring, battle damage, dirt on face, sweat, motion lines",
    "cute": "cute, blush, playful smile, wink, head tilt, hands near face",
    "dead": "dead, corpse, lifeless eyes, empty eyes, half-closed eyes, open mouth, pale skin, limp, sprawled",
    "zombie": "undead, grey skin, glowing red eyes, torn clothes, slack jaw, hunched, lurching",
    "flustered": "flustered, blush, wide eyes, embarrassed, looking away, hand on cheek, fidgeting, nervous smile",
    "trusting": "gentle smile, soft eyes, looking at viewer, relaxed, head tilt, relieved, hand on chest",
    "determined": "determined, serious, narrowed eyes, firm mouth, furrowed brow, clenched fist, looking at viewer, confident stance",
    "unimpressed": "unimpressed, expressionless, half-closed eyes, flat stare, jitome, closed mouth, looking at viewer",
    "stern": "stern, serious, furrowed brow, tight lips, direct stare, crossed arms, straight posture",
    "grin": "grin, teeth, bright eyes, happy, confident, head tilt, one eye closed",
    "worried": "worried, anxious, furrowed brow, eyebrows raised in the middle, biting lip, hands clasped at chest, looking at viewer",
    "embarrassed": "embarrassed, blush, looking away, hand over mouth, wavy mouth, shoulders in",
    "smug": "smug, smirk, half-closed eyes, raised eyebrow, chin up, looking at viewer",
    "flirty": "flirting, wink, playful smile, head tilt, finger to lips, looking at viewer, leaning forward",
    "confused": "confused, head tilt, raised eyebrow, parted lips, looking at viewer, one hand raised",
    "crying": "crying, tears streaming, closed eyes, trembling lips, wet cheeks, hand wiping eyes, runny nose",
    "laugh": "laughing, open mouth, closed eyes, wide smile, head back, hand on stomach",
    "tired": "tired, half-closed eyes, eye bags, slumped shoulders, yawning, messy hair",
    "strike": "attacking, punching, kicking, sword swing, clenched teeth, glaring, dynamic pose, motion lines, motion blur",
    "guard": "blocking, guarding, raised arms, crossed arms in front, bracing, narrowed eyes, flinching, debris",
    "dodge": "dodging, leaning back, twisting body, wide eyes, hair flying, dynamic pose, motion lines",
    "charge": "running, charging, leaning forward, open mouth, shouting, weapon raised, wind, motion lines, dynamic pose",
    "leap": "jumping, leaping, midair, outstretched limbs, wind, flying hair, dynamic angle",
    "aim": "aiming, holding weapon, one eye closed, focused, steady stance, serious",
    "cast": "casting spell, magic, glowing hands, magic circle, glowing eyes, wind, floating hair, concentrating",
    "draw weapon": "drawing weapon, hand on hilt, unsheathing, narrowed eyes, tense, ready stance",
    "wounded": "injury, bleeding, clutching side, pain, grimace, torn clothes, dirt, sweat, kneeling on one knee",
    "knocked down": "falling, knocked back, open mouth, outstretched arms, dust, debris, dynamic angle",
    "defeated": "kneeling, head down, defeated, bruises, panting, hair over face, broken weapon",
    "exhausted": "exhausted, panting, hands on knees, bent over, sweat, hair stuck to face, tired",
    "flee": "running, fleeing, looking back, scared, wide eyes, hair flying, motion lines",
    "sneak": "crouching, sneaking, finger to lips, shadows, narrowed eyes, tense",
    "battle cry": "shouting, battle cry, open mouth, roaring, clenched fist, raised weapon, glaring, veins",
    "victory": "triumphant, victory pose, raised fist, grin, panting, standing, wind",
    "aroused": "blush, flushed face, shy, looking aside, nervous",
    "seductive": "smile, half-closed eyes, looking at viewer, head tilt, confident",
    "undressing": "taking off jacket, hands at collar, looking aside",
    "lingerie": "robe, pajamas, hand on hip, bedroom",
    "showering": "towel, wet hair, steam, bathroom, covered",
    "bathing": "bubble bath, steam, wet hair, foam",
    "nude": "wrapped in sheet, bedsheet, bare shoulders, tasteful, covered",
    "climaxing": "happy, laughing, closed eyes, head back, big smile",
    "afterglow": "lying, bed, blanket, messy hair, smile, half-closed eyes",
}
MOOD_TAGS_ADULT = {"aroused": "blush, flushed face, parted lips, heavy-lidded eyes, panting, looking at viewer",
                   "seductive": "seductive smile, half-closed eyes, looking at viewer, head tilt, bare shoulder, leaning forward",
                   "undressing": "undressing, clothes pull, shirt lift, unbuttoned, bra, bare shoulders, bare midriff, looking at viewer, blush, cowboy shot",
                   "lingerie": "lingerie, lace bra, lace panties, garter belt, thighhighs, hand on hip, looking at viewer, bedroom, cowboy shot",
                   "showering": "solo, shower, nude, wet, wet hair, steam, water drops, breasts, nipples, shower stall, glass door, closed eyes, standing, from side",
                   "bathing": "bath, bathing, nude, wet, steam, partially submerged, water, breasts, wet hair, flushed, relaxed",
                   "nude": "completely nude, naked, breasts, nipples, navel, standing, cowboy shot, hand on hip, looking at viewer, soft lighting",
                   "climaxing": "orgasm, eyes closed, head back, open mouth, moaning, heavy blush, trembling, sweat, arched back, nude, clenched hands",
                   "afterglow": "lying, on side, bed, nude, blush, sweat, messy hair, sheet, covering with sheet, soft smile, half-closed eyes, afterglow",
                   "riding cowgirl": "cowgirl position, girl on top, straddling, vaginal, penis, penetration, sex, pussy, nude, breasts, nipples, spread legs, arched back, sweat, blush, open mouth, moaning, half-closed eyes, looking at viewer, 1boy out of frame, solo focus",
                   "riding reverse cowgirl": "reverse cowgirl position, girl on top, straddling, from behind, nude, vaginal, penis, spread legs, ass, looking back over shoulder, arched back, sweat, blush, bare back, hetero, 1boy out of frame",
                   "doggy-style": "doggystyle, sex from behind, vaginal, penis, penetration, nude, all fours, top-down bottom-up, hips up, arched back, looking back, gripping sheets, sweat, blush, open mouth, moaning, bare back, ass, 1boy out of frame",
                   "blowjob": "fellatio, oral, nude, kneeling, pov, looking up at viewer, cheek bulge, saliva, blush, half-closed eyes, hand on thigh, 1boy out of frame",
                   "missionary": "missionary, nude, lying, on back, on bed, legs up, spread legs, vaginal, arched back, gripping sheets, sweat, blush, open mouth, moaning, half-closed eyes, breasts, nipples, 1boy out of frame",
                   "anal": "anal, anal penetration, nude, from behind, doggystyle, all fours, top-down bottom-up, hips up, arched back, looking back over shoulder, gripping sheets, sweat, blush, open mouth, bare back, ass, hetero, 1boy out of frame",
                   "creampie": "creampie, nude, cum in pussy, cum drip, cum on thighs, lying, on back, spread legs, on bed, sweat, blush, panting, half-closed eyes, breasts, nipples, after sex",
                   "anal creampie": "anal creampie, nude, cum in ass, cum drip, all fours, hips up, ass, looking back over shoulder, sweat, blush, panting, after sex",
                   "face cum": "facial, nude, cum on face, cum on mouth, cum on eyelashes, kneeling, looking up at viewer, blush, half-closed eyes, tired smile, after sex",
                   "ass cum": "cum on ass, nude, cum on back, all fours, hips up, ass, from behind, looking back over shoulder, sweat, blush, after sex",
                   "pussy cum": "cum on pussy, nude, cum on thighs, cum drip, lying, on back, spread legs, on bed, sweat, blush, panting, half-closed eyes, breasts, after sex",
                   "swallow": "swallowing, cum swallowing, cum in mouth, cum on chin, cum string, head back, closed eyes, throat, nude, kneeling, after fellatio, saliva, blush",
                   "mouth cum": "cum in mouth, nude, open mouth, tongue out, cum on tongue, kneeling, looking up at viewer, blush, half-closed eyes, after fellatio",
                   "dead": "dead, corpse, blood, blood pool, blood on face, wound, injury, lifeless eyes, empty eyes, pale skin, limp, sprawled",
                   "combat": "fighting, attacking, lunging, weapon swing, clenched teeth, glaring, blood, blood splatter, cuts, injury, battle damage, torn clothes, dirt, sweat, motion lines"}
# ---- the extra built-in expressions (characters.FULL_SET, in the Expressions category): a face and a feeling each, drawn as chest-up portraits. Names the app already had keep their own wording (setdefault).
FULL_LOOKS = {
    "laugh": "laughing out loud, mouth wide open, eyes squeezed shut with tears of laughter, head tipped back, one hand on the stomach, shoulders shaking",
    "grin": "a big toothy grin, bright eyes, one eyebrow slightly raised, confident, head tilted, shoulders relaxed",
    "cry": "crying, tears streaming down the cheeks, eyes red and shut, trembling lips, one hand wiping the eyes, shoulders shaking",
    "sob": "sobbing hard, face crumpled, mouth open wide, tears pouring, nose red, both hands pressed over the mouth and cheeks, shoulders heaving",
    "moved": "deeply moved, eyes shining and wet with happy tears, a trembling smile, one hand pressed to the chest, soft emotional gaze",
    "awe": "in awe, eyes wide and sparkling, mouth slightly open, gazing up in wonder, hands clasped near the chin, leaning forward",
    "contempt": "contempt, cold half-lidded eyes looking down the nose, one corner of the mouth curled in disgust, chin raised, head turned slightly away",
    "flustered": "flustered, face bright red, wide eyes darting aside, an awkward nervous smile, hands waving or fidgeting in front of the chest",
    "shame-rage": "furious with shame, face burning red, tears in the eyes, teeth clenched, glaring, fists shaking at the sides, trembling all over",
    "ponder": "pondering, eyes looking up and aside, a finger on the chin, one eyebrow slightly raised, lips pursed, head tilted in thought",
    "annoyed": "annoyed, flat irritated stare, brows pulled together, mouth pressed into a line, a sigh, arms crossed, one eye twitching",
    "yawn": "yawning widely, mouth open, eyes squeezed shut, one hand covering the mouth, sleepy slumped shoulders, tousled hair",
    "asleep": "fast asleep, eyes closed, relaxed peaceful face, head resting on a pillow or folded arms, slightly parted lips, a soft sleepy breath",
    "scared": "scared, wide frightened eyes, pale face, trembling lips, shoulders hunched, hands clutched to chest, shrinking back",
    "anxious": "anxious, worried eyes, biting the lower lip, brows drawn together, hands wringing or clutching each other at the chest, tense shoulders",
    "joy": "overjoyed, a radiant beaming smile, sparkling eyes, cheeks flushed, arms thrown up or hands clasped at the cheeks, bouncing with delight",
    "cry-hug": "crying and reaching out for a hug, tears streaming, trembling lips, both arms stretched toward the viewer to be held, leaning in",
    "smile-hug": "warmly smiling and reaching out for a hug, eyes closed in happiness, both arms open wide toward the viewer, leaning in",
    "shy-hug": "shyly reaching out for a hug, blushing cheeks, eyes looking away, a small hesitant smile, both arms half-raised toward the viewer, shoulders drawn in",
    "blank": "blank expression, empty eyes staring straight ahead, slightly open mouth, face completely slack, arms hanging limp",
    "awkward": "awkward, a strained forced smile, eyes sliding to the side, a bead of sweat, one hand rubbing the back of the neck, stiff posture",
    "letdown": "let down, shoulders sagging, a disappointed deflated look, eyes lowered, a tiny sigh, mouth turned down, arms hanging",
    "proud": "proud, chin raised, a confident satisfied smile, eyes closed or looking down at the viewer, hands on the hips or arms crossed, chest out",
    "worried": "worried, brows raised in the middle, anxious eyes, biting the lip, hands clasped at the chest, leaning forward",
    "very shy": "extremely shy, face bright red, eyes shut tight or hiding behind the hands, head ducked, shoulders drawn in, hiding the face in the collar or sleeves",
    "stern": "stern, serious unblinking stare, furrowed brows, tight lips, firm jaw, arms crossed, straight posture",
    "shame": "ashamed, head bowed and turned away, eyes lowered, flushed face, biting the lip, shoulders hunched, hands gripping the clothes",
    "shock": "in shock, eyes wide and shrunken pupils, mouth hanging open, pale face, frozen stiff, hands raised half-way",
    "panic": "panicking, eyes wide and darting, mouth open in a cry, hands gripping the head, sweat on the face, hair disheveled",
    "tease": "teasing, a playful smirk, one eye winking, the tongue stuck out a little, head tilted, a finger pulling at the lower eyelid or held up",
    "happy": "happy, a bright natural smile reaching the eyes, rosy cheeks, relaxed open posture, head slightly tilted",
    "kiss": "puckering the lips for a kiss, eyes closed, face leaning toward the viewer, blushing cheeks, head tilted slightly",
    "suspicion": "suspicious, narrowed eyes in a sideways stare, one eyebrow raised, lips pursed, leaning back with arms crossed, a doubtful frown",
    "fake smile": "a fake smile: the mouth smiling stiffly but the eyes cold and tired, a faint twitch at the brow, a tight polite posture",
    "resign": "resigned, a tired weak half-smile, a long exhale, eyes lowered and half-closed, shoulders dropped, arms slack at the sides",
}
FULL_TAGS = {
    "laugh": "laughing, open mouth, closed eyes, wide smile, head back, hand on stomach, tears",
    "grin": "grin, teeth, bright eyes, happy, confident, head tilt",
    "cry": "crying, tears, streaming tears, closed eyes, trembling lips, wet cheeks, hand wiping eyes",
    "sob": "sobbing, crying, streaming tears, open mouth, crumpled face, runny nose, hands on face, wailing",
    "moved": "teary eyes, tears of joy, smile, hand on chest, sparkling eyes, touched, soft smile",
    "awe": "wide eyes, sparkling eyes, open mouth, looking up, wonder, hands clasped, leaning forward",
    "contempt": "scornful, disdain, half-closed eyes, looking down, sneer, chin up, head turned, expressionless",
    "flustered": "flustered, blush, wide eyes, embarrassed, looking away, nervous smile, hands up, sweatdrop",
    "shame-rage": "angry, embarrassed, blush, full-face blush, tears, clenched teeth, glaring, clenched fists, trembling",
    "ponder": "thinking, finger to chin, looking up, head tilt, pursed lips, raised eyebrow",
    "annoyed": "annoyed, irritated, jitome, frown, half-closed eyes, crossed arms, sigh, twitching eyebrow",
    "yawn": "yawning, open mouth, closed eyes, hand over mouth, sleepy, messy hair, tears",
    "asleep": "sleeping, closed eyes, peaceful, parted lips, lying, pillow, zzz",
    "scared": "scared, terrified, wide eyes, pale, trembling lips, hunched shoulders, hands clutched to chest, shrinking back",
    "anxious": "anxious, worried, nervous, biting lip, furrowed brow, hands together, sweat",
    "joy": "happy, overjoyed, big smile, open mouth, sparkling eyes, blush, arms up, excited",
    "cry-hug": "crying, tears, outstretched arms, reaching toward viewer, open arms, trembling lips, hug",
    "smile-hug": "smile, closed eyes, outstretched arms, reaching toward viewer, open arms, happy, hug",
    "shy-hug": "shy, blush, outstretched arms, reaching toward viewer, looking away, small smile, hug",
    "blank": "blank eyes, empty eyes, expressionless, slack jaw, open mouth, staring, arms down",
    "awkward": "awkward, forced smile, nervous smile, sweatdrop, looking away, hand on neck, stiff",
    "letdown": "disappointed, dejected, sigh, looking down, slumped shoulders, frown, deflated",
    "proud": "proud, smug, closed eyes, smile, chin up, hands on hips, confident, chest out",
    "worried": "worried, anxious, furrowed brow, eyebrows raised in the middle, biting lip, hands clasped at chest",
    "very shy": "shy, full-face blush, covering face, hiding face, closed eyes, head down, hands over face, embarrassed",
    "stern": "stern, serious, furrowed brow, tight lips, direct stare, crossed arms, straight posture",
    "shame": "ashamed, looking away, head down, blush, biting lip, hunched shoulders, shamed, hands clenched",
    "shock": "shocked, wide eyes, shrunken pupils, open mouth, pale, frozen, hands up, horror",
    "panic": "panicking, wide eyes, open mouth, screaming, hands on head, sweat, disheveled hair, trembling",
    "tease": "teasing, smirk, wink, tongue out, head tilt, playful, finger pulling eyelid, akanbe",
    "happy": "happy, smile, bright eyes, blush, relaxed, head tilt, open mouth",
    "kiss": "kiss, pursed lips, closed eyes, incoming kiss, blush, leaning forward, face closeup",
    "suspicion": "suspicious, side eye, narrowed eyes, raised eyebrow, pursed lips, crossed arms, doubt, frown",
    "fake smile": "forced smile, fake smile, cold eyes, tired eyes, strained, twitching eyebrow, polite",
    "resign": "resigned, tired, weak smile, sigh, half-closed eyes, drooping shoulders, defeated, slumped",
}
for _k, _v in FULL_LOOKS.items():
    MOOD_LOOKS.setdefault(_k, _v)
for _k, _v in FULL_TAGS.items():
    MOOD_TAGS.setdefault(_k, _v)
EXPRESSION_MOODS.update(characters.FULL_SET)
for _k, _v in {"asleep": "upper body, lying, from side, closed eyes", "very shy": "upper body", "yawn": "upper body",
               "kiss": "portrait, close-up", "cry-hug": "upper body, reaching toward viewer", "smile-hug": "upper body, reaching toward viewer",
               "shy-hug": "upper body, reaching toward viewer"}.items():
    MOOD_FRAMING_TAGS.setdefault(_k, _v)
moods.EXPRESSION.update(EXPRESSION_MOODS)
moods.BUILTIN_NAMES.update({_mood_base(k) for d in (MOOD_LOOKS, MOOD_LOOKS_ADULT, MOOD_FRAMING, MOOD_FRAMING_TAGS, MOOD_TAGS, MOOD_TAGS_ADULT) for k in d}
                           | {_mood_base(m) for v in characters.DEFAULT_SETS.values() for m in v} | set(EXPRESSION_MOODS))
_SUBJECT_TAG = re.compile(r"^(\d+(girl|boy|girls|boys|other|others)|solo|no humans)$")
# clothing and leg tags a head-and-shoulders portrait leaves out (they pull the model into a standing full-body picture)
_LOWER_TAGS = re.compile(r"\b(jeans|trousers|\w*pants|shorts|slacks|\w*skirts?|leggings|tights|stockings|thighhighs|\w*socks|shoes|footwear|boots|sandals|sneakers|heels|loafers|slippers|legs|thighs|knees|bare feet|belt|full[- ]body)\b", re.IGNORECASE)
_EXPRESSION_TAG = re.compile(r"expression|smil|frown|pout|blush|looking|mouth|upper body|portrait|pose|standing|sitting|arms |hands|framing|close-up|wide shot", re.IGNORECASE)


def _tag_key(s: dict, art: dict, ch: dict) -> str:
    return hashlib.sha1(f"{ch.get('appearance', '')}|{art.get('setting', '')}|{bool(s.get('nsfw'))}|v2".encode()).hexdigest()[:16]


async def _character_tags(s: dict, cfg: dict, art: dict, ch: dict) -> str:
    """The tags that describe WHO a character is (subject count, hair, eyes, build, clothing, setting), written by the text model once and kept with the
    story until the appearance, the story's setting or the adult-content switch changes."""
    if ch.get("_adult_pic") and (ch.get("tags_adult") or "").strip():
        return ch["tags_adult"].strip()                # an adult picture: the character's own adult tag set
    if (ch.get("tags") or "").strip():
        return ch["tags"].strip()                      # tags the player wrote or edited on the character's page
    key = _tag_key(s, art, ch)
    cached = (s.get("tag_cache") or {}).get(key)
    if cached:
        return cached
    tags = await _tag_line(s, cfg, art, "character design sheet: write ONLY the subject count (1girl or 1boy), then this character's hair, eyes, skin, build, age and clothing tags "
                                         "(clothing that suits the story's world). Do NOT write any setting, background, location, lighting, expression, pose, action, hands, gaze or framing tags, and no 'solo'", [ch])
    kept = [t.strip() for t in tags.split(",") if t.strip() and not _EXPRESSION_TAG.search(t) and t.strip() != "solo"]
    seen_t, uniq = set(), []
    for t in kept:
        if t.lower() not in seen_t:
            seen_t.add(t.lower()); uniq.append(t)
    tags = _gender_tags(s, ch, ", ".join(uniq))          # a species of one gender: its subject tag and gender tags
    if tags:
        fresh = _story(s["id"])
        cache = fresh.setdefault("tag_cache", {})
        cache[key] = tags
        for old in list(cache)[:-80]:
            cache.pop(old, None)
        store.save_story(fresh)
    return tags


async def _portrait_tag_prompt(s: dict, cfg: dict, art: dict, ch: dict, mood: str, notes: str = "", sex_pic: bool = False,
                               tag_setting: str | None = None, close: bool = False) -> tuple[str, str]:
    """(positive, negative) for a tag-style portrait without a per-picture text-model call: the character's saved tags + the tags for the mood. Moods that
    are not built in, or that you reworded in Settings, and drawings with extra notes still go through the text model."""
    base = re.sub(r"\s*\d+$", "", mood.strip().lower())
    mine = {str(k).strip().lower(): str(v).strip() for k, v in (cfg.get("mood_looks") or {}).items() if str(v).strip()}
    adult = bool(s.get("nsfw"))
    own_tags = str(moods.def_of(cfg, mood).get("tags") or "").strip()       # the player wrote tag-style words for this picture type (Image categories)
    adult_tags = bool(adult and (sex_pic or _is_explicit(mood, cfg)) and (ch.get("tags_adult") or "").strip())      # this picture is an adult one and the character has their own adult tag set
    if adult_tags:
        ch = {**ch, "_adult_pic": True}
    tag_art = art if tag_setting is None else {**art, "setting": tag_setting}
    frame = _framing(mood, tags=True, s=s) or "upper body, looking at viewer"
    def framed(pn: tuple[str, str]) -> tuple[str, str]:
        """Action pictures written by the helper AI: its portrait-framing tags go, the action framing is always there."""
        if not _is_action(mood):
            return pn
        tags = [x for x in re.split(r"\s*,\s*", pn[0]) if x and not re.search(r"^(upper body|portrait|close-up|looking at viewer|cowboy shot|face focus)$", x, re.IGNORECASE)]
        return ", ".join(tags + [frame]), pn[1]
    if notes or (mood != "default" and not own_tags and (base in mine or (base not in MOOD_TAGS and not (adult and base in MOOD_TAGS_ADULT)) or _story_mood(s, mood, "mood_looks")
                                                          or str(moods.def_of(cfg, mood).get("look") or "").strip())):
        look = f"character portrait, {frame}" + ("" if mood == "default" else f", {_mood_look(mood, adult, s)}") + (f", {notes}" if notes else "") + (f", {ch['tags_adult']}" if adult_tags else "")
        who = ch
        if not (sex_pic or adult_tags or _is_explicit(mood, cfg) or _is_action(mood)):      # an everyday picture the helper words itself: it is told the clothing the other pictures use
            usual = (ch.get("tags") or "").strip() or (s.get("tag_cache") or {}).get(_tag_key(s, tag_art, ch), "")
            if usual:
                who = {**ch, "appearance": f"{ch.get('appearance', '')} Their usual picture tags (keep exactly this clothing unless the picture itself calls for something else): {usual}".strip()}
        return framed(await _tag_prompt(s, cfg, art, look, [who]))
    tags = await _character_tags(s, cfg, tag_art, ch)
    if not tags:
        return framed(await _tag_prompt(s, cfg, art, f"character portrait, {frame}" + ("" if mood == "default" else f", {_mood_look(mood, adult, s)}"), [ch]))
    parts = [t.strip() for t in tags.split(",") if t.strip()]
    if sex_pic and not adult_tags:          # the character's everyday clothing tags would dress a picture that is meant to be undressed
        parts = [t for t in parts if not _CLOTHES.search(t) and not re.search(r"\b(bag|purse|necklace|bracelet|backpack|earrings?|watch)\b", t, re.I)]
    if not sex_pic and not adult_tags and not _is_explicit(mood, cfg):      # an ordinary picture: nudity tags saved on the card (for explicit pictures) must not undress it
        parts = [t for t in parts if not re.search(r"\b(nude|naked|nudity|topless|bottomless|no (?:shirt|bra|panties|shorts|pants|clothes)|nipples|pussy|breasts?)\b", t, re.IGNORECASE)]
    if close:
        parts = [t for t in parts if not _LOWER_TAGS.search(t)]
    head = [parts.pop(0)] if parts and _SUBJECT_TAG.match(parts[0]) else []
    parts = [t for t in parts if not _SUBJECT_TAG.match(t)]
    mood_tags = own_tags or (adult and MOOD_TAGS_ADULT.get(base)) or MOOD_TAGS["normal" if mood == "default" else base]
    quality, neg_extra = _tag_quality()
    if _is_action(mood):      # an action shot or a body on the ground: drop the saved portrait-framing tags
        parts = [t for t in parts if not re.search(r"upper body|portrait|close-up|cowboy shot|looking at viewer", t, re.IGNORECASE)]
    positive = ", ".join(x for x in ((art.get("direction") or "").strip(), ", ".join(head), mood_tags, ", ".join(parts), frame, quality) if x)
    negative = ", ".join(x for x in ((art.get("negative") or "").strip(), TAG_NEGATIVE, neg_extra) if x)
    if _is_anima(_model_ctx.get()):      # one character per portrait: Anima fills spare canvas with a second copy of them unless told otherwise
        positive += ", solo"
        negative += ", multiple views, split screen, duplicate, twins, clone, 2girls, 2boys"
    return positive, negative


SCENE_TAGS_SYSTEM = ("You write the SCENE part of a prompt for anime image models in Danbooru tag style. Reply with ONE line of comma-separated lowercase tags: "
                     "each character's expression and body language (specific eye, eyebrow, mouth, posture and hand tags, strong rather than subtle), then pose, action, interaction, "
                     "setting, lighting and framing (e.g. upper body, from side, wide shot, two shot). The characters' looks (hair, eyes, build, clothing) and the subject count are "
                     "added separately: do NOT describe them, no character names, no subject-count tags, no quality tags, no sentences, no markdown. ")


def _subject_count(heads: list[str]) -> str:
    g = sum(int(m.group(1)) for h in heads for m in [re.match(r"^(\d+)girls?$", h)] if m)
    b = sum(int(m.group(1)) for h in heads for m in [re.match(r"^(\d+)boys?$", h)] if m)
    out = ([f"{g}girl" + ("s" if g > 1 else "")] if g else []) + ([f"{b}boy" + ("s" if b > 1 else "")] if b else [])
    return ", ".join(out)


async def _scene_tag_prompt(s: dict, cfg: dict, art: dict, scene: str, chars: list[dict], adult: bool | None = None) -> tuple[str, str]:
    """(positive, negative) for a scene picture with a tag-style model. The characters' looks come from their saved tags (the same words in every picture,
    which also keeps faces steadier); the text model is only asked for the expressions, action, setting and framing, so it reads and writes much less."""
    if not chars:
        return await _tag_prompt(s, cfg, art, scene, chars)
    heads, bodies, seen_n, uniq_chars = [], [], set(), []
    for c in chars:                                       # the player can appear twice (cast entry and avatar)
        if c["name"].lower() not in seen_n:
            seen_n.add(c["name"].lower()); uniq_chars.append(c)
    chars = uniq_chars
    adult_pic = _adult_moment(s, cfg, "scene", scene) if adult is None else adult
    for c in chars:
        mine = next((x for x in s.get("cast", []) if x["slug"] == c.get("slug")), {})
        tags = await _character_tags(s, cfg, art, {"name": c["name"], "appearance": c.get("appearance", ""), "slug": c.get("slug"), "tags": mine.get("tags", ""),
                                                   "tags_adult": mine.get("tags_adult", ""), "species": mine.get("species"), "_adult_pic": adult_pic})
        if not tags or not (c.get("appearance", "").strip() or mine.get("tags")):
            return await _tag_prompt(s, cfg, art, scene, chars)         # a character with no description: the model has to improvise their looks
        parts = [t.strip() for t in tags.split(",") if t.strip()]
        if adult_pic and not (mine.get("tags_adult") or "").strip():      # an explicit moment: what they wear (or not) comes from the scene, not from their everyday clothing tags
            parts = [t for t in parts if not _CLOTHES.search(t) and not re.search(r"\b(bag|purse|necklace|bracelet|backpack|earrings?|watch)\b", t, re.I)]
        heads.append(parts.pop(0) if parts and _SUBJECT_TAG.match(parts[0]) else "")
        bodies.append(", ".join(t for t in parts if not _SUBJECT_TAG.match(t)))
    prov, model = _role(cfg, s, "small", "image prompt")
    system = SCENE_TAGS_SYSTEM + ("Adult content is allowed here (adults only: everyone shown is 18 or older); use explicit tags when the scene calls for them. " if s.get("nsfw")
                                  else "Keep it safe for work: no nudity or explicit content. ") + "If a Setting is given, props and style must suit that world, unless the scene itself is somewhere else: then the scene's own place wins. "         + ("Everyday clothes are NOT added to this picture, so DO write the tags for what each character wears or does not wear in this scene (nude, topless, panties, open shirt, towel...), exactly as the scene says. " if adult_pic else "")
    who = ", ".join(f"{c['name']} ({h or 'person'})" for c, h in zip(chars, heads))
    out = await providers.complete(prov, model, system, [{"role": "user", "content": f"Scene: {scene}\nCharacters in the picture: {who}" + (f"\nSetting: {art['setting']}" if art.get("setting") else "")}],
                                   temperature=0.3, max_tokens=220, num_ctx=cfg["num_ctx"], **_extras(cfg))
    scene_tags = " ".join(_check_tags(out).replace("\n", " ").replace("`", "").split()).strip(" ,")
    names = sorted({w for c in chars for w in re.findall(r"[A-Za-z][\w'’-]{2,}", c["name"]) if w.lower() not in ("the", "and")}, key=len, reverse=True)
    if names:      # models still sometimes write the names in; image models read them as noise
        scene_tags = re.sub(r"\b(" + "|".join(map(re.escape, names)) + r")\b\s*", "", scene_tags, flags=re.IGNORECASE)
    scene_tags = ", ".join(t.strip() for t in scene_tags.split(",") if t.strip() and not re.fullmatch(r"(one|two|three|four|\d+) (people|persons|girls|boys)", t.strip(), re.I))
    if not scene_tags:
        raise HTTPException(502, "The text model returned no tags. Try again, or switch this image provider to sentence-style prompts.")
    quality, neg_extra = _tag_quality()
    positive = ", ".join(x for x in ((art.get("direction") or "").strip(), _subject_count(heads), *bodies, scene_tags, quality) if x)
    negative = ", ".join(x for x in ((art.get("negative") or "").strip(), TAG_NEGATIVE, neg_extra) if x)
    return positive, negative


_NAME_TITLES = {"mrs.", "mr.", "ms.", "miss", "dr.", "sir", "lady", "lord"}
_ROLE_WORDS = {"old", "young", "little", "big", "tall", "small", "police", "female", "male", "passerby", "office", "head", "the", "a", "an", "elder", "senior", "junior"}


def _name_keys(name: str) -> list[str]:
    """The words a scene may use for a cast member: the first name, but not a describing word ("Old" in "Old Man" would match "twenty-two-year-old"): then the whole name is needed."""
    parts = name.lower().split()
    if len(parts) > 1 and parts[0] in _NAME_TITLES:
        return [parts[1]]
    if len(parts) > 1 and parts[0] in _ROLE_WORDS:
        return [" ".join(parts)]
    return [parts[0]] if parts else []


def _scene_chars(s: dict, text: str, names: list[str] | None) -> list[dict]:
    """Who is in the picture: the named characters (or any whose name appears in the text), plus the player's avatar."""
    want = {n.lower() for n in (names or [])}
    low = text.lower()
    out = []
    for c in s.get("cast", []):
        firsts = _name_keys(c["name"]) + [a.split()[0].lower() for a in c.get("aka") or []]
        if c["name"].lower() in want or any(f in want or re.search(rf"(?<![\w-]){re.escape(f)}(?![\w-])", low) for f in firsts) or any(a.lower() in want for a in c.get("aka") or []):
            out.append({"name": c["name"], "appearance": _full_appearance(s, c, action=bool(_FIGHT_RE.search(text))), "slug": c["slug"], "ref_url": None, "ref": False, "firsts": firsts,
                        "aka": [a.lower() for a in c.get("aka") or []]})
    av, pn = s.get("avatar") or {}, prompting.player_name(s)
    pfirst = pn.split()[0].lower() if pn != "the player character" else ""
    player_card = bool(pfirst) and any(pn.lower() == c["name"].lower() or pn.lower() in c["aka"] or pfirst in c["aka"] or pfirst in c["firsts"] for c in out)      # the player already has a cast card (under a longer name, with the short one in "other names")
    if pn != "the player character" and not player_card and (pn.lower() in want or pfirst in want or re.search(rf"(?<![\w-]){re.escape(pfirst)}(?![\w-])", low)):
        out.append({"name": pn, "appearance": av.get("appearance", ""), "ref_url": s.get("avatar_image") or None, "ref": bool(s.get("avatar_image"))})
    # Most prominent first (earliest mention): a face-matching workflow uses the first reference as the main character.
    def first_seen(c: dict) -> int:
        hits = [i for i in (low.find(f) for f in c.get("firsts") or [c["name"].split()[0].lower()]) if i >= 0]
        return min(hits) if hits else len(low)
    return sorted(out, key=first_seen)


@app.post("/api/stories/{sid}/illustrate")
async def illustrate(sid: str, body: IllustrateIn):
    """Make a picture of a reply, using the characters' saved portraits as references so faces stay consistent.
    Reference mode per image provider: "characters" = one picture of each character (online services);
    "one_character" = several saved pictures of the main character (for IPAdapter workflows)."""
    s, cfg = _story(sid), store.load_config()
    prov = _img_provider(cfg, body.provider, s)
    idx = body.turn if body.turn is not None else next((i for i in range(len(s["turns"]) - 1, -1, -1) if s["turns"][i]["role"] == "assistant"), None)
    if idx is None or not (0 <= idx < len(s["turns"])) or s["turns"][idx]["role"] != "assistant":
        raise HTTPException(400, "There is no narrator reply to illustrate yet.")
    turn = s["turns"][idx]
    scene, names, hints = (body.scene or turn.get("scene") or "").strip(), body.characters, {}
    if not scene and ((s.get("art") or {}).get("scene_template") or _local_on(cfg, _role(cfg, s, "small")[0])):         # no AI call: built from the reply's portrait tags, place and text
        scene, found, hints = _template_scene(s, turn["text"])
        names = names or found
    if not scene:
        scene, found, hints = await _describe_scene(s, cfg, turn["text"])
        names = names or found
    chars = _scene_chars(s, scene + " " + " ".join(names or []), names)
    adult_moment = _adult_moment(s, cfg, "scene", scene, turn["text"][-1500:])      # an erotic moment in an adult story (the Scene switch in Art → Style & options)
    by_slug = {c["slug"]: c for c in s.get("cast", [])}
    if not body.provider:      # a character with their own picture maker (an alien drawn by FLUX, say) decides how the whole picture is drawn
        own = next((by_slug[c["slug"]] for c in chars if c.get("slug") and _maker_spec(s, by_slug[c["slug"]])), None)
        if own:
            prov = _maker_provider(cfg, s, own)
        if adult_moment and (ns := _nsfw_provider(cfg, s)):
            prov = ns           # an explicit moment in an adult story: drawn by the adult picture maker
    if adult_moment and not prov.get("nsfw_maker"):
        prov = _explicit_main(prov, s)      # no separate adult maker is in use: the main picture maker draws it, with the adult wording
    with_lora = [by_slug[c["slug"]] for c in chars if c.get("slug") in by_slug and (by_slug[c["slug"]].get("face_lora") or "").strip()]
    if len(with_lora) == 1:       # one face LoRA per picture: two would blend the faces
        prov = _with_face_lora(prov, with_lora[0])
    _model_ctx.set(prov.get("model", ""))
    max_refs = int(cfg.get("image_max_refs", 3))
    mode = prov.get("ref_mode") or ("one_character" if prov.get("type") == "comfyui" else "characters")
    refs: list[tuple[bytes, str]] = []
    if mode == "one_character":
        for c in chars:
            ch = by_slug.get(c.get("slug"))
            got = _load_refs(_scene_body_refs(s, cfg, ch, c["name"], scene, len(chars) == 1, hints.get(c["name"].lower(), ""), turn["text"]) or _portrait_urls(ch, hints.get(c["name"].lower())), max_refs, prov) if ch else []
            if got:
                refs, c["ref"] = got, True   # the first character with pictures is the one whose face is matched
                break
    else:
        for c in chars:
            if len(refs) >= max_refs:
                break
            ch = by_slug.get(c.get("slug"))
            urls = (_scene_body_refs(s, cfg, ch, c["name"], scene, len(chars) == 1, hints.get(c["name"].lower(), ""), turn["text"]) or _portrait_urls(ch, hints.get(c["name"].lower()))) if ch else ([c["ref_url"]] if c.get("ref_url") else [])
            if not urls and c.get("slug") is None and s.get("avatar_image"):
                urls = [s["avatar_image"]]
            got = _load_refs(urls, 1, prov)
            if got:
                refs.append(got[0]); c["ref"] = True
    art = _nsfw_art(s["art"], prov)
    if (sneg := _species_negative(s, [by_slug.get(c.get("slug")) or {} for c in chars])):      # everyone in the picture is one species: that species' negative words apply
        art = {**art, "negative": ((art.get("negative") or "").rstrip(", ") + ", " + sneg).strip(", ")}
    adult_sdxl = bool(prov.get("nsfw_maker")) and prov.get("type") == "comfyui" and not _is_flux_model(prov.get("model", ""))
    if adult_sdxl:      # an explicit picture: what they wear comes from the scene, not from their everyday outfit
        prov = {**prov, "_tight_face": True}
        chars = [{**c, "appearance": _body_look(c.get("appearance", "")) or c.get("appearance", "")} for c in chars]
    prompt = images.scene_prompt(art, scene, chars, max_refs, nsfw=bool(s.get("nsfw")), clothes_from_ref=not adult_sdxl)
    negative = art.get("negative", "")
    if _wants_tags(prov):
        prompt, negative = await _scene_tag_prompt(s, cfg, art, scene, chars, adult_moment)
    if prov.get("nsfw_maker") or prov.get("_explicit_main"):
        prompt, negative = _add_nsfw_words(prompt, negative, prov, _nsfw_words(cfg, prov, s), art)
    try:
        shape = "landscape" if str(art.get("scene_where", "")).startswith("banner") else art.get("size", "portrait")   # a wide strip needs a wide picture
        if body.shape in images.SHAPES:
            shape = body.shape
        scale = {"large": 1.25, "xl": 1.5}.get(art.get("scene_scale"), 0)
        face_ref = None
        if len(chars) == 1 and (only := by_slug.get(chars[0].get("slug"))):       # one known character in the picture
            undressed = bool(_scene_body_refs(s, cfg, only, chars[0]["name"], scene, True, hints.get(chars[0]["name"].lower(), ""), turn["text"]))
            face_ref = _one_person_face_ref(s, cfg, prov, only, prompt, adult_moment or undressed, scene + " " + turn["text"][-1500:], scene)
        drawer = {**prov, "_scale": scale} if scale and prov.get("type") == "comfyui" else prov
        data, ext = await images.generate({**drawer, "_face_ref": face_ref} if face_ref else drawer, prompt, negative, shape, refs)
    except images.ImageError as e:
        raise HTTPException(502, str(e))
    img = {"url": _save_scene_image(sid, data, ext), "scene": scene, "provider": prov["id"], "ts": time.time(), **({"shape": body.shape} if body.shape in images.SHAPES else {}),
           **({"face_ref": "head"} if face_ref and face_ref["used"] else {}),
           **({"adult": True} if adult_moment else {})}       # remembered so its video (Animate, auto-animate) uses the adult video model and LoRAs
    # Drawing takes a while: add the picture to the freshest copy of the story. Saving the copy loaded before drawing would undo anything that changed meanwhile
    # (the side panel, the "right now" card, the background, edits).
    fresh = _story(sid)
    if 0 <= idx < len(fresh["turns"]) and fresh["turns"][idx]["role"] == "assistant":
        fresh["turns"][idx].setdefault("images", []).append(img)
        store.save_story(fresh)
        _auto_animate(sid, img["url"])
    return fresh


@app.delete("/api/stories/{sid}/images")
def delete_scene_image(sid: str, url: str):
    s = _story(sid)
    for t in s["turns"]:
        t["images"] = [im for im in t.get("images", []) if im.get("url") != url] if t.get("images") else t.get("images")
        if t.get("images") == []:
            t.pop("images")
    _delete_image_file(url)
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/cast/suggest")
async def suggest_cast(sid: str):
    """Read the story prompt and propose a cast list with visual descriptions (nothing is saved until you accept)."""
    s, cfg = _story(sid), store.load_config()
    prov, model = _role(cfg, s, "recaps", "suggest cast")
    system = ("From a story prompt, list the named recurring characters with a purely VISUAL description for an image generator: "
              "age/gender, hair, eyes, build, usual clothing, distinctive items. Skip personality, plot and abilities. "
              'Reply with ONLY JSON: [{"name": "...", "appearance": "..."}]. At most 40 characters.')
    out = await providers.complete(prov, model, system, [{"role": "user", "content": s.get("base_prompt", "")[:24000]}], temperature=0.2,
                                   max_tokens=4000, num_ctx=cfg["num_ctx"], **_extras(cfg))
    j = _json_in(out)
    if not isinstance(j, list):
        raise HTTPException(502, "The text model did not return a character list. Try again.")
    return {"cast": [{"name": str(c.get("name", "")).strip(), "appearance": str(c.get("appearance", "")).strip()} for c in j if isinstance(c, dict) and c.get("name")]}


class ImageTestIn(BaseModel):
    provider: str
    settings: dict = {}  # unsaved edits from the settings screen; blank values mean "use what is saved"


@app.post("/api/image-test")
async def image_test(body: ImageTestIn):
    """Draw one small picture with a saved image provider, to check that the key/URL/model work."""
    import base64
    prov = _img_provider(store.load_config(), body.provider)
    prov = {**prov, **{k: v for k, v in body.settings.items() if v not in ("", None)}}
    try:
        data, ext = await images.generate(prov, "a simple red apple on a wooden table, soft daylight", "", "square")
    except images.ImageError as e:
        raise HTTPException(502, str(e))
    return {"image": f"data:{images.sniff(data)[1]};base64," + base64.b64encode(data).decode()}


@app.get("/api/images/nsfw-types")
def nsfw_types_default():
    """The built-in list of picture types and words that count as explicit (shown in the Adult pictures box)."""
    return {"types": NSFW_TYPES_DEFAULT}


@app.get("/api/images/nsfw-tuned")
def nsfw_tuned_for(model: str):
    """The starting settings for explicit pictures with this model (the tuned ones for its family), shown in the Adult pictures settings."""
    return {"family": _model_family(model), "flux": _is_flux_model(model), "tweaks": NSFW_START}


@app.get("/api/images/bg-models")
async def bg_models():
    """Models the local ComfyUI has that a separate backdrop maker can use: diffusion models the app knows (FLUX.2, Chroma, Qwen-Image) and ordinary checkpoints."""
    from . import catalog
    cfg = store.load_config()
    comfy = next((p for p in cfg.get("image_providers", []) if p.get("type") == "comfyui"), None)
    base = ((comfy or {}).get("base_url") or "http://127.0.0.1:8188").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            info = (await c.get(f"{base}/object_info/UNETLoader")).json()
        unets = [m for m in info["UNETLoader"]["input"]["required"]["unet_name"][0] if catalog.diffusion_kind(m)]
        cks = []
        try:
            async with httpx.AsyncClient(timeout=6) as c:
                cks = (await c.get(f"{base}/object_info/CheckpointLoaderSimple")).json()["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
        except Exception:
            pass
        await catalog.comfy_checkpoints({"base_url": base})       # also refreshes the text-encoder / VAE lists the workflows are fitted to
        stock = [_stock_workflow(m) for m in unets + list(cks)]
        return {"models": sorted(unets) + sorted(cks), "kinds": {m: catalog.diffusion_kind(m) or "checkpoint" for m in unets + list(cks)}, "stock": stock, "up": True}
    except Exception:
        return {"models": [], "kinds": {}, "stock": [], "up": False}


@app.get("/api/images/model-workflow")
def model_workflow(model: str):
    """The built-in workflow for one model (what the backdrop-maker box fills in when you pick it)."""
    return json.loads(_stock_workflow(model))


class BgTestIn(BaseModel):
    settings: dict = {}      # unsaved edits from the settings screen: {"model": ..., "workflow": ...}


@app.post("/api/image-test-bg")
async def image_test_bg(body: BgTestIn):
    """Draw one small test backdrop with the separate backdrop maker, using the settings as they are on screen."""
    import base64
    cfg = store.load_config()
    cfg["image_bg"] = {**(cfg.get("image_bg") or {}), **{k: v for k, v in body.settings.items() if v not in ("", None)}, "on": True}
    prov = _bg_provider(cfg, None)
    try:
        data, ext = await images.generate(prov, "an empty cold white laboratory room with a reclined chair and a glass window, wide establishing shot, soft light", "", "square")
    except images.ImageError as e:
        raise HTTPException(502, str(e))
    return {"image": f"data:{images.sniff(data)[1]};base64," + base64.b64encode(data).decode()}


class PrepWorkflowIn(BaseModel):
    workflow: str
    kind: str = "image"        # "image", "ref" (face-matching picture workflow) or "video"


@app.post("/api/images/prepare-workflow")
def prepare_workflow(body: PrepWorkflowIn):
    """An imported ComfyUI workflow (API format): checks it and puts the app's placeholders in. Returns the workflow text and notes in plain language."""
    try:
        wf = json.loads(body.workflow)
    except ValueError as e:
        raise HTTPException(400, f"That file is not valid JSON ({e}).")
    if isinstance(wf, dict) and isinstance(wf.get("nodes"), list) and "links" in wf:
        raise HTTPException(400, "That is ComfyUI's editor format. In ComfyUI use Workflow → Export (API) (or turn on Dev mode and use Save (API Format)), then import that file.")
    if not isinstance(wf, dict) or not wf or not all(isinstance(n, dict) and "class_type" in n for n in wf.values()):
        raise HTTPException(400, "That does not look like a ComfyUI API workflow (every entry should be a node with a class_type).")
    wf, notes = images.prepare_workflow(wf, body.kind if body.kind in ("image", "ref", "video") else "image")
    return {"workflow": json.dumps(wf, indent=2), "nodes": len(wf), "notes": notes}


@app.get("/api/loras/trigger")
def lora_trigger(file: str):
    """The words a LoRA file needs in the prompt (read from the file's own header or notes), so the settings screens can fill them in when the LoRA is added.
    {"trigger": "word, word" or "", "source": "notes" | "header" | "tags" (a guess from the trainer's tag list) | "", "known": false when the file cannot be read here}."""
    from . import catalog
    return catalog.lora_triggers(file.strip())


@app.get("/api/images/video-options")
async def video_options():
    """Diffusion models and LoRAs the local ComfyUI has, for the video model and LoRA pickers."""
    cfg = store.load_config()
    comfy = next((p for p in cfg.get("image_providers", []) if p.get("type") == "comfyui"), None)
    base = ((comfy or {}).get("base_url") or "http://127.0.0.1:8188").rstrip("/")
    models, loras, up = [], [], False
    async with httpx.AsyncClient(timeout=6) as c:
        for node, field, into in (("UNETLoader", "unet_name", models), ("UnetLoaderGGUF", "unet_name", models), ("LoraLoaderModelOnly", "lora_name", loras)):
            try:
                j = (await c.get(f"{base}/object_info/{node}")).json()
                into.extend(x for x in j[node]["input"]["required"][field][0] if x not in into)
                up = True
            except Exception:
                pass
    video = [m for m in models if re.search(r"wan|ltx|hunyuan|video|cogvideo|mochi|i2v|t2v|minimax|ref2va|fl2v", m, re.IGNORECASE)]
    vl = [l for l in loras if re.search(r"wan|ltx|hunyuan|video|motion|minimax|h3_|i2v|t2v|fl2v", l, re.IGNORECASE)]
    return {"up": up, "models": sorted(video), "all_models": sorted(models), "loras": sorted(loras), "video_loras": sorted(vl)}


@app.get("/api/images/face-ref")
async def face_ref_info():
    """For the "Keep the same face" switch: is ComfyUI answering, and does it have the add-on and its file? (ComfyUI is not started just to look.)"""
    cfg = store.load_config()
    comfy = next((p for p in cfg.get("image_providers", []) if p.get("type") == "comfyui"), None)
    up, installed = await images.face_ref_status(((comfy or {}).get("base_url") or "http://127.0.0.1:8188").rstrip("/"))
    return {"up": up, "installed": installed, "on": bool((comfy or {}).get("anima_ref"))}


def _first_picture(s: dict, slug: str) -> bytes:
    f = _portrait_file((_char(s, slug).get("moods") or {}).get("normal 1", ""))
    if not f:
        raise HTTPException(404, "This character has no “normal 1” picture yet.")
    return f.read_bytes()


@app.get("/api/stories/{sid}/cast/{slug}/face-crop")
def face_crop_preview(sid: str, slug: str, bottom: float = images.HEAD_CROP):
    """The head-only reference as it would be cut from "normal 1", for the slider's preview."""
    return Response(images.head_crop(_first_picture(_story(sid), slug), bottom), media_type="image/png", headers={"Cache-Control": "no-store"})


class FaceCropIn(BaseModel):
    bottom: float


@app.put("/api/stories/{sid}/cast/{slug}/face-crop")
def face_crop_set(sid: str, slug: str, body: FaceCropIn):
    s = _story(sid)
    ch = _char(s, slug)
    v = round(max(0.2, min(0.9, body.bottom)), 2)
    if abs(v - images.HEAD_CROP) < 0.005:
        ch.pop("face_crop", None)
    else:
        ch["face_crop"] = v
    store.save_story(s)
    return s


@app.get("/api/images/starter-workflow")
def starter_workflow(kind: str = "plain"):
    """kind=plain: text-to-image. kind=face: IPAdapter face-matching (needs the IPAdapter nodes and models in ComfyUI). kind=flux: FLUX.2 klein 4B text-to-image."""
    if kind in ("face", "flux", "fluxref", "video", "videoh3"):
        f = ROOT / "workflows" / {"face": "comfyui-ipadapter-face.json", "flux": "comfyui-flux2-klein.json", "fluxref": "comfyui-flux2-klein-ref.json", "video": "comfyui-wan22-i2v.json", "videoh3": "comfyui-minimax-h3-i2v.json"}[kind]
        if f.is_file():
            return json.loads(f.read_text(encoding="utf-8"))
    return images.STARTER_WORKFLOW


class ImportFolderIn(BaseModel):
    path: str
    apply: bool = False   # false = preview only


def _same_bytes(url: str, data: bytes) -> bool:
    f = _portrait_file(url)
    return bool(f and f.stat().st_size == len(data) and f.read_bytes() == data)


def _set_intro(s: dict, files: list[Path]) -> int:
    """Make these pictures the story's intro panels, in order. Unchanged panels are kept as they are."""
    folder = store.PORTRAITS / s["id"] / "intro"
    folder.mkdir(parents=True, exist_ok=True)
    old = {im["name"].lower(): im for im in s.get("intro_images", [])}
    new = []
    for i, f in enumerate(files, 1):
        data = f.read_bytes()
        name = f.stem.strip()
        cur = old.get(name.lower())
        cf = _portrait_file(cur["url"]) if cur else None
        if cf and cf.read_bytes() == data:
            new.append(cur)
            continue
        out = folder / f"{i:02d}-{_slug(name)}-{int(time.time() * 1000)}.{images.sniff(data)[0]}"
        out.write_bytes(data)
        new.append({"name": name, "url": f"/portraits/{s['id']}/intro/{out.name}"})
    keep = {im["url"] for im in new}
    for im in s.get("intro_images", []):
        if im["url"] not in keep:
            f = _portrait_file(im["url"])
            if f:
                f.unlink(missing_ok=True)
    s["intro_images"] = new
    return len(new)


@app.post("/api/stories/{sid}/intro")
async def add_intro_panel(sid: str, name: str, request: Request):
    """Append one intro panel (raw image body). Its name is what ![](intro:name) in the opening refers to."""
    s = _story(sid)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    folder = store.PORTRAITS / sid / "intro"
    folder.mkdir(parents=True, exist_ok=True)
    n = len(s.get("intro_images", [])) + 1
    out = folder / f"{n:02d}-{_slug(name)}-{int(time.time() * 1000)}.{ext}"
    out.write_bytes(data)
    s.setdefault("intro_images", []).append({"name": name.strip() or f"panel{n}", "url": f"/portraits/{sid}/intro/{out.name}"})
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/intro")
def delete_intro_panel(sid: str, url: str):
    s = _story(sid)
    s["intro_images"] = [im for im in s.get("intro_images", []) if im["url"] != url]
    f = _portrait_file(url)
    if f:
        f.unlink(missing_ok=True)
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/cast/import-folder")
def import_portrait_folder(sid: str, body: ImportFolderIn):
    """Import a portrait pack from a folder on this computer: <folder>/<Character>/<mood>.webp. Files are copied, never moved.
    Characters are matched to the cast by name (new ones are added). Pictures already imported are skipped."""
    s = _story(sid)
    try:
        pack = portrait_import.scan(body.path, s.get("title", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    cast = s.setdefault("cast", [])
    groups = [(c["name"], c["moods"]) for c in pack["characters"]] + [(x["name"], {"default": x["file"]}) for x in pack["singles"]]
    report = {"root": str(pack["root"]), "skipped": pack["skipped"], "characters": [], "applied": body.apply, "added": 0, "duplicates": 0, "failed": [],
              "intro": len(pack["intro"])}
    for name, pics in groups:
        ch = next((c for c in cast if c["name"].lower() == name.lower()), None)
        report["characters"].append({"name": name, "pictures": len(pics), "existing": ch is not None})
        if not body.apply:
            continue
        if ch is None:
            slug, n = _slug(name), 2
            while any(c["slug"] == slug for c in cast):
                slug, n = f"{_slug(name)}-{n}", n + 1
            ch = {"name": name, "slug": slug, "appearance": "", "bio": "", "events": [], "moods": {}, "alts": {}}
            cast.append(ch)
        for mood, f in pics.items():
            try:
                data = f.read_bytes()
                ext = images.sniff(data)[0]
            except (OSError, images.ImageError) as e:
                report["failed"].append(f"{name}/{f.name}: {e}")
                continue
            known = [(ch.get("moods") or {}).get(mood)] + (ch.get("alts") or {}).get(mood, [])
            if any(u and _same_bytes(u, data) for u in known):
                report["duplicates"] += 1
                continue
            _store_mood(s, ch, mood, data, ext)
            report["added"] += 1
    if body.apply:
        if pack["intro"]:
            report["intro_set"] = _set_intro(s, pack["intro"])
        store.save_story(s)
        report["story"] = s
        import threading
        threading.Thread(target=_warm_thumbs, args=([u for c in cast for u in _portrait_urls(c)],), daemon=True).start()
    return report


def _make_thumb(f: Path, w: int) -> Path:
    from PIL import Image
    key = hashlib.sha1(f"{f}|{f.stat().st_mtime_ns}|{w}".encode()).hexdigest()
    out = store.DATA / "thumbs" / f"{key}.webp"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(f) as im:
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            im.thumbnail((w, w))
            im.save(out, "WEBP", quality=82)
    return out


def _warm_thumbs(urls: list[str]) -> None:
    """Pre-generate the sizes the screens ask for, in the background, so the first open is instant."""
    for u in urls:
        f = _portrait_file(u)
        for w in (260, 420, 640):
            try:
                if f:
                    _make_thumb(f, w)
            except Exception:
                pass


@app.get("/api/thumb")
def thumbnail(url: str, w: int = 240):
    """A small cached copy of one of our pictures (w = longest side), so screens with many big images stay fast."""
    w = max(64, min(int(w), 1600))
    f = _local_file(url, store.PORTRAITS, "/portraits/") or _local_file(url, store.IMAGES, "/images/")
    if not f:
        raise HTTPException(404, "Picture not found")
    try:
        return FileResponse(_make_thumb(f, w), media_type="image/webp", headers={"Cache-Control": "public, max-age=86400"})
    except Exception:       # a picture the thumbnail maker cannot read (damaged, or an unusual format): send the original instead of an error
        return FileResponse(f, headers={"Cache-Control": "no-cache"})


@app.delete("/api/stories/{sid}")
def delete_story(sid: str, art: int = 1):
    """art=1 (default) also deletes the story's pictures; art=0 keeps them on disk."""
    _story(sid)
    store.delete_story(sid, art=bool(art))
    if art:
        picturebin.forget_story(sid)
    return {"ok": True}


@app.get("/api/stories/{sid}/art-count")
def story_art_count(sid: str):
    """How many picture files this story has (portraits, earlier versions, places, scenes, cover, backdrop, intro panels), for the delete dialog."""
    _story(sid)
    n = 0
    for d in (store.PORTRAITS / sid, store.IMAGES / sid):
        n += sum(1 for f in d.rglob("*") if f.is_file() and "_candidates" not in f.parts) if d.exists() else 0
    return {"files": n}


def _dir_size(d: Path, scratch: bool | None = None) -> int:
    """Bytes in a folder. scratch=True counts only unchosen option pictures, False everything else, None all."""
    n = 0
    if d.exists():
        for f in d.rglob("*"):
            if f.is_file() and (scratch is None or store.is_scratch(f.relative_to(d)) == scratch):
                try:
                    n += f.stat().st_size
                except OSError:
                    pass
    return n


@app.get("/api/deleted-stories")
def deleted_stories():
    """Stories that were deleted but still have a backup (made automatically before every delete), newest first."""
    out = []
    for d in store.AUTO.iterdir() if store.AUTO.exists() else []:
        if not d.is_dir() or (store.STORIES / f"{d.name}.json").exists():
            continue
        snaps = sorted(d.glob("*.json"))
        if not snaps:
            continue
        try:
            s = json.loads(snaps[-1].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({"id": d.name, "title": s.get("title", "?"), "turns": len(s.get("turns", [])) // 2, "when": snaps[-1].stat().st_mtime,
                    "pictures_kept": (store.PORTRAITS / d.name).exists() or (store.IMAGES / d.name).exists()})
    return sorted(out, key=lambda x: -x["when"])


def _deleted_dir(sid: str) -> Path:
    if not re.fullmatch(r"[0-9a-z]+", sid) or (store.STORIES / f"{sid}.json").exists() or not (store.AUTO / sid).is_dir():
        raise HTTPException(404, "No deleted story with that id")
    return store.AUTO / sid


def _picture_exists(url: str) -> bool:
    u = str(url or "").split("?")[0]
    f = _portrait_file(u) if u.startswith("/portraits/") else _local_file(u, store.IMAGES, "/images/") if u.startswith("/images/") else None
    return bool(f and f.exists())


def _strip_missing_pictures(s: dict) -> int:
    """Forget picture links whose files are gone (for example a story restored after its pictures were deleted), so nothing shows as a broken image and a package can put them back."""
    n = 0
    def keep(u):
        nonlocal n
        ok = _picture_exists(u)
        n += 0 if ok else 1
        return ok
    for c in s.get("cast", []):
        c["moods"] = {m: u for m, u in (c.get("moods") or {}).items() if keep(u)}
        c["alts"] = {m: [u for u in us if keep(u)] for m, us in (c.get("alts") or {}).items()}
        c["alts"] = {m: us for m, us in c["alts"].items() if us}
        for fld in ("outfit_pics", "place_pics"):
            if c.get(fld):
                c[fld] = {o: {m: u for m, u in pics.items() if keep(u)} for o, pics in c[fld].items()}
        if c.get("extras"):
            c["extras"] = [x for x in c["extras"] if keep(x.get("url"))]
    for p in s.get("places", []):
        if p.get("url") and not keep(p["url"]):
            p["url"] = ""
    for sp in (s.get("species") or {}).values():
        if sp.get("reference_url") and not keep(sp["reference_url"]):
            sp["reference_url"] = ""
        if sp.get("refs"):
            sp["refs"] = {k: u for k, u in sp["refs"].items() if keep(u)}
    for key in ("cover", "avatar_image"):
        if s.get(key) and not keep(s[key]):
            s[key] = ""
    if (s.get("backdrop") or {}).get("url") and not keep(s["backdrop"]["url"]):
        s["backdrop"] = {}
    s["backdrops"] = {k: v for k, v in (s.get("backdrops") or {}).items() if not (isinstance(v, dict) and v.get("url")) or keep(v["url"])}
    s["intro_images"] = [i for i in s.get("intro_images", []) if keep(i.get("url"))]
    for t in s.get("turns", []):
        for holder in [t] + list(t.get("attempts") or []):
            if holder.get("images"):
                holder["images"] = [im for im in holder["images"] if keep(im.get("url"))]
    if (s.get("now") or {}).get("image") and not keep(s["now"]["image"]):
        s["now"]["image"] = ""
    return n


@app.post("/api/deleted-stories/{sid}/restore")
def restore_deleted_story(sid: str):
    """Bring a deleted story back from its newest backup (its pictures too, if they were kept)."""
    d = _deleted_dir(sid)
    snap = sorted(d.glob("*.json"))[-1]
    s = json.loads(snap.read_text(encoding="utf-8"))
    s["id"], s["updated"] = sid, time.time()
    _strip_missing_pictures(s)
    store.save_story(s)
    return _story(sid)


@app.delete("/api/deleted-stories/{sid}")
def forget_deleted_story(sid: str):
    """Permanently remove a deleted story's backups and any pictures kept for it."""
    d = _deleted_dir(sid)
    picturebin.forget_story(sid)
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(store.PORTRAITS / sid, ignore_errors=True)
    shutil.rmtree(store.IMAGES / sid, ignore_errors=True)
    return {"ok": True}


@app.get("/api/storage")
def storage_report():
    """Disk use per story and the things that can be cleaned up."""
    stories = []
    for p in store.STORIES.glob("*.json"):
        sid = p.stem
        try:
            title = json.loads(p.read_text(encoding="utf-8")).get("title", sid)
        except (OSError, ValueError):
            title = sid
        stories.append({"id": sid, "title": title, "story": p.stat().st_size, "pictures": _dir_size(store.PORTRAITS / sid, False) + _dir_size(store.IMAGES / sid),
                        "options": _dir_size(store.PORTRAITS / sid, True), "backups": _dir_size(store.AUTO / sid)})
    live = {s["id"] for s in stories}
    kept = [{"id": d.name, "bytes": _dir_size(d) + _dir_size(store.IMAGES / d.name)} for d in store.PORTRAITS.iterdir()
            if d.is_dir() and not d.name.startswith("_") and d.name not in live]
    kept += [{"id": d.name, "bytes": _dir_size(d)} for d in store.IMAGES.iterdir() if d.is_dir() and d.name not in live and not (store.PORTRAITS / d.name).exists()]
    return {"stories": sorted(stories, key=lambda x: -(x["pictures"] + x["story"])), "kept_pictures": kept,
            "options": _dir_size(store.PORTRAITS, True), "thumbs": _dir_size(store.DATA / "thumbs"),
            "avatars": _dir_size(store.PORTRAITS / "_avatars"), "bin": _dir_size(picturebin.root()),
            "saves": savepoints.total_bytes()}


class CleanIn(BaseModel):
    what: str      # options | thumbs | kept | bin


@app.post("/api/storage/clean")
def storage_clean(body: CleanIn):
    """options: unchosen picture options; thumbs: the small-picture cache (rebuilt as needed); kept: pictures kept from deleted stories."""
    if body.what == "options":
        store.clean_scratch(0)
    elif body.what == "thumbs":
        shutil.rmtree(store.DATA / "thumbs", ignore_errors=True)
    elif body.what == "bin":
        picturebin.purge(0)
    elif body.what == "kept":
        for k in storage_report()["kept_pictures"]:
            shutil.rmtree(store.PORTRAITS / k["id"], ignore_errors=True)
            shutil.rmtree(store.IMAGES / k["id"], ignore_errors=True)
    else:
        raise HTTPException(400, "Unknown clean-up")
    return storage_report()


@app.get("/api/stories/{sid}/export", response_class=PlainTextResponse)
def export_story(sid: str):
    s = _story(sid)
    lines = [f"# {s['title']}", s.get("subtitle", ""), ""]
    for t in s["turns"]:
        if t["role"] == "user":
            lines.append("> " + t["text"])
        else:      # readable text: no hidden state/scene lines and no picture codes ([[Name/mood]], ![](portrait:…), ![](intro:…))
            txt = prompting.split_scene(prompting.split_state(t["text"])[0])[0]
            txt = re.sub(r"!\[[^\]]*\]\([^)]*\)|\[\[[^\]]*\]\]", "", txt)
            lines.append(re.sub(r"[ \t]{2,}", " ", re.sub(r"\n{3,}", "\n\n", txt)).strip())
        lines.append("")
    return "\n".join(lines)


def _drop_undone(s: dict) -> None:
    """Forget the exchange kept for Redo (and delete its pictures)."""
    u = s.pop("undone", None)
    for t in (u or {}).get("turns", []):
        for im in t.get("images", []) + [i for a in t.get("attempts", []) for i in a.get("images", [])]:
            _delete_image_file(im.get("url", ""))


@app.post("/api/stories/{sid}/redo")
def redo(sid: str):
    """Put back the exchange the last Undo removed (only until a new move is made)."""
    s = _story(sid)
    u = s.get("undone")
    if not u:
        raise HTTPException(400, "Nothing to redo.")
    s.pop("undone")
    s["turns"].extend(u["turns"])
    ex = u.get("extras") or {}
    known = {c["slug"] for c in s.get("cast", [])}
    s.setdefault("cast", []).extend(c for c in ex.get("chars", []) if c["slug"] not in known)
    by = {c["slug"]: c for c in s.get("cast", [])}
    for slug, evs in (ex.get("events") or {}).items():
        if slug in by:
            by[slug].setdefault("events", []).extend(evs)
    if u.get("after"):
        prompting.restore(s, u["after"])
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/undo")
def undo(sid: str):
    """Remove the last exchange (player input + narrator reply) and restore the state from before it."""
    s = _story(sid)
    _drop_undone(s)
    if s["turns"] and s["turns"][-1]["role"] == "assistant":
        last = s["turns"].pop()
        idx = len(s["turns"])
        user = s["turns"].pop() if s["turns"] and s["turns"][-1]["role"] == "user" else None
        # kept for Redo until the next move: the exchange, its pictures, the side-panel state after it, and what it left on the cast
        s["undone"] = {"turns": [x for x in (user, last) if x], "after": prompting.snapshot(s), "extras": _reply_extras(s, last, idx, True)}
        if "before" in last:
            prompting.restore(s, last["before"])
    elif s["turns"] and s["turns"][-1]["role"] == "user":
        s["turns"].pop()
    s["summary_upto"] = min(s.get("summary_upto", 0), len(s["turns"]))
    store.save_story(s)
    return s


class RetryIn(BaseModel):
    keep_chars: bool = False        # keep characters the discarded reply introduced
    keep_events: bool = False       # keep what it logged on character cards
    keep_state: bool = False        # keep its side-panel / status changes


def _reply_extras(s: dict, turn: dict, idx: int, remove: bool, keep_chars: bool = False, keep_events: bool = False) -> dict:
    """What an assistant reply left behind outside its text: new cast members and automatic card events. With remove=True they are taken out of the story
    (so a retry starts from the previous turn only) and returned, so a swap can put them back."""
    out = {"chars": [], "events": {}}
    if not keep_chars and "cast_before" in turn:
        known = set(turn["cast_before"])
        gone = [c for c in s.get("cast", []) if c["slug"] not in known and not c.get("moods") and not c.get("player")]
        out["chars"] = gone
        if remove:
            s["cast"] = [c for c in s["cast"] if c not in gone]
    if not keep_events:
        for c in s.get("cast", []):
            mine = [e for e in c.get("events", []) if e.get("auto") and e.get("turn") == idx]
            if mine:
                out["events"][c["slug"]] = mine
                if remove:
                    c["events"] = [e for e in c["events"] if e not in mine]
    return out


@app.post("/api/stories/{sid}/retry")
def retry_prepare(sid: str, body: RetryIn):
    """Step back to just before the last narrator reply for a retry. The discarded reply is kept as an attempt on the next reply (so it can be swapped back).
    The retry starts from the previous turn's information only: the discarded reply's side-panel changes, new characters and card events are taken out
    unless the player chose to keep them."""
    s = _story(sid)
    if not (s["turns"] and s["turns"][-1]["role"] == "assistant" and len(s["turns"]) >= 2):
        raise HTTPException(400, "There is no narrator reply to retry.")
    _drop_undone(s)
    idx = len(s["turns"]) - 1
    last = s["turns"].pop()
    user = s["turns"].pop()
    prev = last.get("attempts") or []
    for n, a in enumerate(prev):
        a.setdefault("attempt_no", n + 1)
    last.setdefault("attempt_no", len(prev) + 1)
    attempt = {k: v for k, v in last.items() if k != "attempts"}
    attempt["after"] = prompting.snapshot(s)
    attempt["extras"] = _reply_extras(s, last, idx, True, body.keep_chars, body.keep_events)
    if "before" in last and not body.keep_state:
        prompting.restore(s, last["before"])
    s["retry_pending"] = {"text": user["text"], "attempts": (last.get("attempts") or []) + [attempt]}
    s["summary_upto"] = min(s.get("summary_upto", 0), len(s["turns"]))
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/turns/{i}/attempt-step")
def step_attempt(sid: str, i: int, dir: int = 1):
    """◀ / ▶ on the newest reply: show the previous or next attempt (in the order they were written, wrapping around)."""
    s = _story(sid)
    if i != len(s["turns"]) - 1 or s["turns"][i]["role"] != "assistant" or not s["turns"][i].get("attempts"):
        raise HTTPException(400, "This reply has no other attempts.")
    cur, atts = s["turns"][i], s["turns"][i]["attempts"]
    ring = sorted([cur] + atts, key=lambda a: a.get("attempt_no", 0))
    target = ring[(ring.index(cur) + (1 if dir >= 0 else -1)) % len(ring)]
    return swap_attempt(sid, i, atts.index(target))


@app.post("/api/stories/{sid}/turns/{i}/attempt/{k}")
def swap_attempt(sid: str, i: int, k: int):
    """Swap the newest reply with one of its earlier attempts (restores that attempt's side-panel state, characters and card events)."""
    s = _story(sid)
    if i != len(s["turns"]) - 1 or s["turns"][i]["role"] != "assistant":
        raise HTTPException(400, "Only the newest reply can be swapped.")
    cur = s["turns"][i]
    atts = list(cur.get("attempts") or [])
    if not (0 <= k < len(atts)):
        raise HTTPException(404, "No such attempt.")
    chosen = atts.pop(k)
    # park the current reply
    parked = {x: v for x, v in cur.items() if x != "attempts"}
    parked["after"] = prompting.snapshot(s)
    parked["extras"] = _reply_extras(s, cur, i, True)
    atts.insert(k, parked)
    # bring the chosen one back
    ex = chosen.get("extras") or {}
    known = {c["slug"] for c in s.get("cast", [])}
    for c in ex.get("chars", []):
        if c["slug"] not in known:
            s["cast"].append(c)
    by = {c["slug"]: c for c in s.get("cast", [])}
    for slug, evs in (ex.get("events") or {}).items():
        if slug in by:
            by[slug].setdefault("events", []).extend(evs)
    if chosen.get("after"):
        prompting.restore(s, chosen["after"])
    new = {x: v for x, v in chosen.items() if x not in ("after", "extras")}
    new["attempts"] = atts
    s["turns"][i] = new
    store.save_story(s)
    return s


def _migrate_characters(story: dict) -> int:
    """One-time: the "Key characters:" part of an old-style summary moves onto the characters' own cards (as condensed history entries), so it is sent
    only while they are in the scene instead of in every turn. Bullets that match nobody stay in the summary. Returns how many were moved."""
    parts = prompting.split_summary(story.get("summary", ""))
    if not parts:
        return 0
    head, chars, events = parts
    if not chars:
        return 0
    bullets: list[str] = []
    for line in chars.splitlines()[1:]:
        if line.startswith("- "):
            bullets.append(line[2:].strip())
        elif line.strip() and bullets:
            bullets[-1] += " " + line.strip()
    cast = story.get("cast") or []
    moved, left = 0, []
    for b in bullets:
        who, _, body = b.partition(":")
        key = who.strip().lower()
        words = set(re.findall(r"[\w'’-]+", key))
        ch = next((c for c in cast if key in {c["name"].lower(), c["name"].lower().split()[0], *(a.lower() for a in c.get("aka") or [])}), None)
        if not ch and words:        # "Captain Ann Smith" for the cast entry "Captain Smith": every word of one name is in the other
            ch = next((c for c in cast if (cw := set(re.findall(r"[\w'’-]+", c["name"].lower()))) and (cw <= words or words <= cw)), None)
        if ch and body.strip():
            ch.setdefault("events", []).insert(0, {**_ev("Earlier", body.strip()[:3000], None, True), "digest": True})
            moved += 1
        else:
            left.append("- " + b)
    story["summary"] = prompting.join_summary(head, ("Key characters:\n" + "\n".join(left)) if left else "", events)
    return moved


def _summary_limits(story: dict) -> tuple[int, int, int]:
    """(event-list size in characters, entries, entries kept word for word) at which the oldest events are folded into the short paragraph. When most of the
    summarized turns have a digest, the shared summary can stay smaller: what it squeezes comes back through the "older events that match this scene" note."""
    cfg = store.load_config()
    turns = story.get("turns") or []
    upto = min(story.get("summary_upto", 0), len(turns))
    replies = [t for t in turns[:upto] if t["role"] == "assistant"]
    if cfg.get("memory_pull", True) and cfg.get("turn_digests", True) and replies and sum(1 for t in replies if t.get("digest")) >= 0.7 * len(replies):
        return 4200, 12, 8
    return 7000, 14, 10


async def _summarize_append(story: dict, cfg: dict, prov: dict, model: str, start: int, cut: int) -> bool:
    """Memory update that only writes what is NEW: a refreshed status paragraph and numbered entries for the new turns, which the app appends to the
    event list. Older entries are merged into a short paragraph once the list grows long. False = the model's answer did not fit; the caller falls back."""
    import re as _re
    parts = prompting.split_summary(story.get("summary", ""))
    if not parts:
        return False
    if not story.get("summary_v2"):
        store.snapshot_story(story["id"], "before summary restructure")
        _migrate_characters(story)
        story["summary_v2"] = True
        parts = prompting.split_summary(story["summary"])
    head, chars, events = parts
    intro, entries = prompting.event_entries(events)
    last_no = max([int(m.group(1)) for e in entries for m in [_re.match(r"(\d+)\.", e)] if m] or [0])
    out = await providers.complete(prov, model, prompting.SUMMARY_APPEND_SYSTEM,
                                   prompting.summary_append_request(head, entries[-3:], story["turns"][start:cut], last_no + 1),
                                   temperature=0.3, max_tokens=1800, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    m = _re.search(r"STATUS:\s*(.*?)\s*EVENTS:\s*(.+)$", out.strip(), _re.DOTALL)
    if not m or not _re.search(r"(?m)^\s*\d+\.\s", m.group(2)):
        return False
    status, new_events = m.group(1).strip(), m.group(2).strip()
    new_entries = [e.strip() for e in _re.split(r"(?m)^(?=\s*\d+\.\s)", new_events) if _re.match(r"\s*\d+\.\s", e)]
    entries += new_entries
    max_chars, max_n, keep_n = _summary_limits(story)
    if sum(len(e) for e in entries) > max_chars and len(entries) > max_n:           # compact the oldest entries into the intro paragraph
        old, entries = entries[:-keep_n], entries[-keep_n:]
        try:
            cm = await providers.complete(prov, model, prompting.SUMMARY_COMPACT_SYSTEM, [{"role": "user", "content": (intro + "\n" if intro else "") + "\n".join(old)}],
                                          temperature=0.2, max_tokens=1200, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
            intro = "Earlier events (condensed): " + " ".join(cm.split())
        except Exception:
            entries = old + entries
    head_new = "SUMMARY OF STORY SO FAR\n\n" + (status if status.lower().startswith("setting") else "Setting and status: " + status)
    story["summary"] = prompting.join_summary(head_new, chars, ((intro + "\n") if intro else "") + "\n".join(entries))
    return True


SUMMARY_DEFER = 1.5     # with Claude's prompt cache warm, a memory update waits until the unsummarized history is this many times the usual limit


BRIDGE_FOLD = 6        # turn messages sent as one-line notes (because they no longer fit a local model's window) before they are folded into the summary


def _layered_fit(story: dict, cfg: dict, narrator: dict | None) -> int | None:
    """With the layered prompt for a local model: how many of the unsummarized turns would be sent in full next move (a stand-in move is used).
    None when the layered prompt is not in use."""
    if not narrator or not _layered_on(cfg, narrator, story):
        return None
    try:
        probe = {**story, "turns": list(story["turns"]) + [{"role": "user", "text": "(the next move)"}]}
        system, messages = layered.build(probe, cfg)
        n = len(messages)
        _fit_ollama(narrator, system, messages, cfg, probe, layered.reply_tokens(probe), bridge=True)
        unsummarized = len(story["turns"]) - min(story.get("summary_upto", 0), len(story["turns"]))
        opening = n - 1 - unsummarized               # the story's opening, sent first while nothing is summarized, is not a turn
        return max(0, unsummarized - max(0, n - len(messages) - opening))
    except Exception:
        return None


async def _maybe_summarize(story: dict, cfg: dict, prov: dict, model: str, narrator: dict | None = None, commit=None) -> None:
    """Fold older turns into the memory summary when it is time. `commit(story)` saves the result (default: the whole story as it is here)."""
    commit = commit or store.save_story
    start = story.get("summary_upto", 0)
    when = max(int(cfg.get("summarize_when", 24)), 4)
    keep = max(min(int(cfg.get("keep_recent", 10)), when - 2), 2)
    over = len(story["turns"]) - start
    if over <= when:
        # An Ollama narrator: fold older history into the summary early, so it is remembered when the request is trimmed to the model's window. Only where
        # that adds no surprise cost: local mode (as before), or a memory writer that is itself an Ollama model.
        local = (narrator or {}).get("type") == "ollama" and (bool(cfg.get("local_mode")) or (prov or {}).get("type") == "ollama")
        fits = _layered_fit(story, cfg, narrator) if local else None
        if fits is not None:
            # The layered prompt: turns that no longer fit the window go out as one-line notes (see _fit_ollama), so they are folded into the summary
            # once a few have piled up, keeping in full exactly the turns that still fit.
            if over - fits < BRIDGE_FOLD:
                return
            keep = max(fits, 2)
        else:
            if not (local and over > keep + 2):
                return
            b = prompting.build(story)           # local mode: also fold history early when it would fill most of the model's window
            if _est_tokens(b.system_text, cfg) + sum(_est_tokens(m["content"], cfg) for m in b.messages) < int(cfg.get("num_ctx", 8192)) * 0.7:
                return
    # Rewriting the summary changes the cached part of the prompt, so the next reply has to pay to write it again. While the cache is warm that is a
    # real cost; once it has gone cold (you were away) it costs nothing extra. So a warm cache gets a grace period of extra history (which is cheap, cached).
    if (narrator and narrator.get("type") == "anthropic" and cfg.get("prompt_cache", True) and over <= when * SUMMARY_DEFER
            and _warm["story_id"] == story["id"] and _warm["touched"] + _warm["ttl"] > time.time()):
        return
    elif (fits := _layered_fit(story, cfg, narrator)) is not None:
        keep = min(keep, max(fits, 2))          # the layered prompt: everything that does not fit the window goes into the summary now
    cut = len(story["turns"]) - keep
    cut -= cut % 2  # keep the recent window starting on a player turn
    if (prov or {}).get("type") == "ollama":       # a local memory writer must be able to read it all: take a smaller bite, the rest follows next time
        room = localai.window(cfg, prov, model) * 0.6 - _est_tokens(story.get("summary", "")) - 2200
        while cut - start > 2 and _est_tokens(prompting.transcript(story["turns"][start:cut])) > room:
            cut -= 2
    if cut <= start:
        return
    store.snapshot_story(story["id"], "before summarize")
    if prompting.char_memory_on(story) and prompting.split_summary(story.get("summary", "")):
        try:
            if await _summarize_append(story, cfg, prov, model, start, cut):
                story["summary_upto"] = cut
                commit(story)
                return
        except Exception:
            pass                                       # fall back to the full rewrite below
    summary = await providers.complete(
        prov,
        model,
        prompting.summary_system(story),
        prompting.summary_request(story.get("summary", ""), story["turns"][start:cut], prompting.logs_text(story) if prompting.char_memory_on(story) else ""),
        temperature=0.3,
        max_tokens=3500,
        num_ctx=cfg["num_ctx"],
        **_extras(cfg),
    )
    story["summary"], story["summary_upto"] = summary.strip(), cut
    commit(story)


_memory_tasks: dict[str, asyncio.Task] = {}


async def _memory_after_turn(sid: str, after: asyncio.Task | None = None) -> None:
    """Local play: bring the memory summary up to date right after a reply, while the player is reading, instead of making them wait for it on their next
    move. Works on a copy and saves only the summary, and only when the turns it covers are still the same."""
    try:
        if after:
            await asyncio.wait({after}, timeout=120)       # the digest of the newest reply first
        s = _story(sid)
        cfg = store.story_config(store.load_config(), s)
        parts = prompting.split_summary(s.get("summary", ""))
        if parts and not s.get("summary_v2"):
            return                                         # an older summary is restructured (and touches the character cards) at the start of a move
        nprov, nmodel = _role(cfg, s, "story")
        prov, model = _role(cfg, s, "recaps", "memory summary")
        if prov.get("type") != "ollama":
            return
        start = s.get("summary_upto", 0)

        def commit(done: dict) -> None:
            cut, fresh = done["summary_upto"], _story(sid)
            same = len(fresh["turns"]) >= cut and all(a.get("ts") == b.get("ts") for a, b in zip(fresh["turns"][:cut], done["turns"][:cut]))
            if same and fresh.get("summary_upto", 0) == start:
                for k in ("summary", "summary_upto", "summary_v2"):
                    if k in done:
                        fresh[k] = done[k]
                store.save_story(fresh)
        await _maybe_summarize(s, localai.for_model(cfg, nprov, nmodel), prov, model, nprov, commit=commit)
    except Exception as e:                                 # the next move tries again
        bugreport.note("memory", str(e) or e.__class__.__name__, story=sid, error=e.__class__.__name__)


async def _draw_status(story: dict, cfg: dict, move: str, narration: str) -> str:
    """App-drawn status line (see appstatus.py): the reply with its status block added, or the reply unchanged when anything goes wrong."""
    try:
        labels = rules.expected_labels(story)
        if appstatus.find_block(narration, labels):
            return narration                      # the narrator wrote its own: leave it
        block = appstatus.last_block(story)
        if not block:
            return narration
        prov, model = _role(cfg, story, "small", "status line")
        system, user = appstatus.request(story, block, move, narration)
        out = await asyncio.wait_for(providers.complete(prov, model, system, [{"role": "user", "content": user}], temperature=0.1, max_tokens=500,
                                                        num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False}), 30)
        new, _n = appstatus.apply_reply(block, _json_in(out))
        return narration.rstrip() + "\n\n" + new
    except Exception:
        return narration


@app.post("/api/stories/{sid}/turn")
async def turn(sid: str, body: TurnIn):
    story = _story(sid)
    cfg = store.load_config()
    prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, story, "story")
    cfg = localai.for_model(store.story_config(cfg, story), prov, model)            # the story's own settings, and for a local narrator: its own window and token count (a copy; never saved)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Empty input")
    _command_note(story, body.cmds, body.cmd_opts)       # refuses "adult" while the story's adult content is off, before anything starts

    async def gen():
        usage.set_ctx(sid, "story narration")
        try:
            blocked = None if body.force_budget else _budget_block(cfg, prov)
            if blocked:
                yield _sse({"t": "error", "v": blocked})
                return
            asked_menu = menus.find(story, text, body.frame) if _layered_on(cfg, prov, story) and not body.roll and not body.note.strip() and not set(body.cmds or []) - {menus.MENU, "adult"} else None
            if asked_menu and asked_menu["kind"]:          # "Quests", "Status"...: a list the app keeps is shown at once; the story does not move and nothing is saved
                busy = _tracker_tasks.get(sid)
                if busy and not busy.done():
                    await asyncio.wait({busy}, timeout=20)         # the last reply is still being read into the side panel
                shown = menus.answer(_story(sid), asked_menu)
                if shown:
                    yield _sse({"t": "menu", "v": shown})
                    return
            if asked_menu and not asked_menu["own"]:       # a word like "map" in a story that has no such list or command is an ordinary move
                asked_menu = None
            if _layered_on(cfg, prov, story) and cfg.get("ctx_auto", True) and not localai.facts(model).get("window"):
                _measure_window(cfg, prov, model)      # normally started when the story was opened (runtime_select); without it a long story prompt would not fit
            timing = _measuring.get(model)
            if timing and not timing.done():
                yield _sse({"t": "status", "v": "measuring"})
                await asyncio.wait({timing}, timeout=120)
                cfg.update(localai.for_model(store.story_config(store.load_config(), story), prov, model))
            if prov.get("type") == "ollama":
                async for why in localrt.before_text(model, cfg):          # a picture being drawn: said first, because the side panel and the memory wait for it too
                    yield _sse({"t": "status", "v": why})
            pending = _tracker_tasks.get(sid)
            if pending:
                if not pending.done():
                    await asyncio.wait({pending}, timeout=60)      # the side panel must be up to date before the narrator writes
                late = _story(sid)
                story.update({k: late[k] for k in ("tracker", "inventory") if k in late})
                texts = {t.get("ts"): t["text"] for t in late.get("turns", []) if t["role"] == "assistant" and t.get("ts")}      # its status line may have been corrected (_ledger_local)
                for t in story["turns"]:
                    if t["role"] == "assistant" and t.get("ts") in texts:
                        t["text"] = texts[t["ts"]]
            mem = _memory_tasks.get(sid)
            if mem and not mem.done():                         # the memory summary is being brought up to date: this reply needs it (and the same graphics card)
                yield _sse({"t": "status", "v": "remembering"})
                await asyncio.wait({mem}, timeout=90)
            if mem:
                story.update({k: v for k, v in _story(sid).items() if k in ("summary", "summary_upto", "cast")})
            if prov.get("type") == "ollama":
                async for why in localrt.before_text(model, cfg):
                    yield _sse({"t": "status", "v": why})
            rprov, rmodel = _role(cfg, story, "recaps", "memory summary")
            upto_was = story.get("summary_upto", 0)
            try:
                await _maybe_summarize(story, cfg, rprov, rmodel, prov)
            except providers.Refusal as e:      # the memory writer declined: the move goes on, and the summary is tried again next move
                yield _sse({"t": "note", "v": f"The memory summary was not updated this move. {e} It will try again next move; the model for it is Recaps & helpers (⚙ Settings)."})
            usage.set_ctx(sid, "story narration")
            # The saved picture lists in the cached part of the prompt are refreshed only when that costs nothing extra: the memory summary was just rewritten
            # (so the cache is rewritten anyway) or Claude's cache had gone cold. Otherwise new pictures travel as a short update at the end of the message.
            cold = prov.get("type") == "anthropic" and cfg.get("prompt_cache", True) and not (_warm["story_id"] == sid and _warm["touched"] + _warm["ttl"] > time.time())
            prompting.pics_snap_sync(story, free=story.get("summary_upto", 0) != upto_was or cold)
            if story.get("undone"):
                _drop_undone(story)
            if tracker.points_field(story) and not any(t["role"] == "assistant" for t in story["turns"]):      # the sheet's stats and free points, also when the Assign points window was never opened
                tracker.seed_from_text(story, " ".join(str(v) for v in (story.get("avatar") or {}).values()))
            before = prompting.snapshot(story)
            cast_before = [c["slug"] for c in story.get("cast", [])]
            pend = story.get("retry_pending")
            if pend and pend.get("text", "").strip() != text:
                story.pop("retry_pending", None)       # a different move: the discarded attempts (and their pictures) are dropped
                for im in [i for a in pend.get("attempts", []) for i in a.get("images", [])]:
                    _delete_image_file(im.get("url", ""))
                pend = None
            cmds = [menus.MENU] if asked_menu else [c for c in dict.fromkeys(body.cmds or []) if c in COMMANDS and c != menus.MENU][:3]
            quiet = _layered_on(cfg, prov, story) and bool({menus.MENU, "ooc"} & set(cmds))        # nothing happens in the story: no time passes and no value changes
            cmd_note = menus.note(story, text) if asked_menu else _command_note(story, cmds, body.cmd_opts)
            tr_ = story.setdefault("tracker", tracker.blank())
            points_note = steward.spend_from_move(story, text) if _layered_on(cfg, prov, story) and not quiet else ""      # "I put my points into Reflexes": the app does the sum
            pend_pts = [] if quiet else tr_.pop("_spent", [])      # points the player spent since the last move: the narrator is told the final numbers (with the next real move)
            tr_.pop("_lock", None)
            if pend_pts and (pf_ := tracker.points_field(story)):
                psec_, pk_ = pf_["id"].split(".", 1)
                after_ = tracker._num(tr_[psec_].get(pk_))
                tr_["_lock"] = {"stats": {r["id"]: tracker._num(tr_[r["id"].split(".", 1)[0]].get(r["id"].split(".", 1)[1])) for r in pend_pts if r["n"] > 0},
                                "points_before": (after_ or 0) + sum(r["n"] for r in pend_pts), "points_after": after_}
            frame = _frame(body.frame, cmds)
            roll = _clean_roll(body.roll) if body.roll else (rules.auto_roll(story, text) if (rules.dice_mode(story) == "auto" and not cmds and frame != "story") else None)      # narration is not an attempt, so nothing is rolled for it
            story["turns"].append({"role": "user", "text": text, "ts": time.time(), **({"frame": frame} if frame else {}), **({"cmds": cmds, "cmd_opts": {"act_for_me": bool((body.cmd_opts or {}).get("act_for_me"))}} if cmds else {}),
                                   **({"pts": pend_pts} if pend_pts else {}), **({"roll": roll} if roll else {})})
            beats_note = "" if quiet else beats.prepare(story, beats.moves(story))       # story beats that are due (hidden from the player; sent with this request only); a menu command uses none up
            day_locked, day_snap = bool(beats.active_locks(story)), beats.snapshot_day(story)
            beats_note = "\n\n".join(x for x in (beats_note, beats.lock_note(story)) if x)
            _beats_persist(sid, story)
            rewrite = ("(OOC: This is a rewrite of your previous reply to the message above, which the player discarded. "
                       "Write the reply again with these changes: " + body.note.strip()[:1500] + ")") if body.note.strip() else ""
            if _layered_on(cfg, prov, story):          # a local model: the layered prompt (layered.py), with long-term memories picked for this move
                yield _sse({"t": "status", "v": "remembering"})
                bigger, grew = _stretch_window(story, cfg, prov, model)
                cfg.update(bigger)
                if grew:
                    yield _sse({"t": "note", "v": f"This story's instructions are too long for this model's fast context size, so it is read with a bigger one ({cfg['num_ctx']:,} tokens). Replies are slower; a shorter story prompt or a smaller cast brings the speed back."})
                notes = "\n\n".join(x for x in (points_note, _hidden_notes(story, beats_note, pend_pts, roll, with_lore=False), cmd_note, rewrite.replace("the message above", "the player's move below")) if x)
                system, messages = await _layered_request(story, cfg, prov, model, notes)
                usage.set_ctx(sid, "story narration")
            else:
                built = prompting.build(story, beats_note=_hidden_notes(story, beats_note, pend_pts, roll), local=_steady_on(cfg))
                usage.set_ctx(sid, "story narration", why=_cache_why(sid, built, cfg))
                system, messages = built.request()
                if cmd_note and messages and messages[-1]["role"] == "user":
                    messages[-1]["content"] += "\n\n" + cmd_note
                if rewrite and messages and messages[-1]["role"] == "user":
                    messages[-1]["content"] += "\n\n" + rewrite
            fit = _fit_ollama(prov, system, messages, cfg, story, layered.reply_tokens(story) if _layered_on(cfg, prov, story) else 0, bridge=True)
            for lean in (1, 2):
                if not (fit["error"] and _layered_on(cfg, prov, story)):
                    break
                system, messages = layered.build(story, cfg, turn_notes=notes, steady=_steady_on(cfg), lean=lean)       # smaller layers rather than no reply at all
                fit = _fit_ollama(prov, system, messages, cfg, story, layered.reply_tokens(story), bridge=True)
                if not fit["error"]:
                    yield _sse({"t": "note", "v": f"This story's instructions nearly fill the model's window ({fit['window']:,} tokens), so the app sent shorter memory notes with them. A bigger Context size (⚙ Settings → Local models) gives the story more room."})
            if fit["error"]:
                yield _sse({"t": "error", "v": fit["error"]})
                return
            full, use, cut_note = "", {}, ""
            guess = _est_tokens(providers.system_text(system)) + sum(_est_tokens(m["content"]) for m in messages)
            # A small local model sometimes writes an earlier reply out again. Its first words are held back until they are known to be new; a copy is stopped
            # and written once more with a note. (Online services are streamed as they come.)
            before_now = localfix.earlier_replies(story) if _layered_on(cfg, prov, story) and not quiet else []        # the same list twice is no copy
            if _layered_on(cfg, prov, story) and layered.length_target(story):          # a runaway reply is stopped at three times its length
                fit["max_tokens"] = min(fit["max_tokens"], max(900, 2 * layered.reply_tokens(story)))
            for go in (0, 1):
                full, held, copied = "", bool(before_now) and go == 0, False
                stream = providers.stream_chat(
                    prov, model, system, messages,
                    temperature=min(cfg["temperature"] + 0.1 * go, 1.3), max_tokens=fit["max_tokens"], num_ctx=cfg["num_ctx"],
                    **{**_extras(cfg), "narrator": True},
                )
                async for chunk in stream:
                    if isinstance(chunk, providers.Usage):
                        use = dict(chunk)
                        continue
                    full += chunk
                    if not held:
                        yield _sse({"t": "delta", "v": chunk})
                    elif len(full.split()) >= localfix.OPENING:
                        if localfix.is_copy(full, before_now):
                            copied = True
                            break
                        held = False
                        full = localfix.drop_heading(full)
                        yield _sse({"t": "delta", "v": full})
                if not copied and go == 0 and before_now:
                    if held:
                        yield _sse({"t": "delta", "v": full})
                    elif localfix.repeated_share(full, before_now) > 0.35:       # it began with something new and then fell back into an earlier reply
                        copied = True
                        yield _sse({"t": "reset"})
                if not copied:
                    break
                await stream.aclose()
                messages[-1] = {**messages[-1], "content": messages[-1]["content"] + "\n\n" + localfix.COPY_NOTE}
            if prov.get("type") == "ollama" and use.get("input") and not use.get("truncated"):
                localai.note_usage(model, guess, int(use["input"]))
            if use.get("cut") and _steady_on(cfg):
                full, did = localfix.trim_unfinished(full)
                if did:
                    cut_note = "The reply hit the length limit, so its unfinished last sentence was removed. Raise Longest reply in 📝 Story → ⚙ Story settings if replies are being cut often."
            if use.get("cut") and fit["limited"] and not (cut_note and localfix.story_words(full) >= 500):       # a long reply that ends on a whole sentence needs no warning
                cut_note = (f"The reply used all the room left in this model's window (about {fit['max_tokens']:,} tokens), so it stops early. A bigger Context size (⚙ Settings → Local models) leaves more room."
                            + (" Its unfinished last sentence was removed." if cut_note else ""))
            elif fit["limited"]:
                cut_note = ""
            if cut_note:
                yield _sse({"t": "note", "v": cut_note})
            if use.get("truncated"):
                yield _sse({"t": "note", "v": "The model's window filled up completely, so it may not have read the whole request. Raise Context size (⚙ Settings → Local models), or use a shorter story prompt."})
            elif fit["dropped"] and not (_layered_on(cfg, prov, story) and story.get("fit_told")):      # normal in local play from here on, so it is said once per story
                story["fit_told"] = True
                yield _sse({"t": "note", "v": f"To fit this model's window ({fit['window']:,} tokens), the {fit['dropped']} oldest messages of the recent history were sent shortened, one line each, instead of in full. What is in the memory summary is still sent. A bigger Context size (⚙ Settings → Local models) keeps more."})
            narration, upd = prompting.split_state(prompting.expand_tags(full))
            _track_outfits(story, narration)         # the narrator's picture tags say what a character now wears
            narration, hidden_patch = tracker.split_hidden(story, narration)         # the narrator's own notes for its narrator-only trackers
            _add_new_chars(story, prompting.extract_newchars(narration))
            _add_new_species(story, prompting.extract_newspecies(narration))
            narration, scene = prompting.split_scene(narration)
            if scene and not prompting.scene_due(story):
                scene = ""                       # too soon after the last scene picture (🖼 Art → Style & options → Scene pictures → turns between)
            if not narration:
                hint = " It spent its whole reply budget thinking: raise Longest reply or turn Claude thinking off in Settings." if use.get("thinking") else ""
                raise providers.ProviderError("The model returned an empty reply." + hint)
            untidied, tidy_notes = narration, []
            if story.get("format_fix", True):
                narration, tidy_notes = rules.tidy(story, narration)          # a stray or doubled status line is put where the story prompt wants it (free)
            if _steady_on(cfg):
                narration, _fixed = localfix.fix_format(narration, [c["name"] for c in story.get("cast") or [] if c.get("name")])           # unclosed italics / bold and picture tags are closed
                narration = localfix.quote_status(localfix.drop_heading(narration), story)
            if before_now:
                narration, _again = localfix.drop_repeats(narration, before_now)       # sentences taken over from earlier replies
            if quiet:
                narration = steward.fix_scraps(narration) or narration
            elif _layered_on(cfg, prov, story):
                narration = steward.fix_reply(story, narration)               # date line, clock times, quest lines and hidden numbers follow the app's own books
            if story.get("app_status") and not quiet:
                by_app = steward.draw_status(story, narration) if _layered_on(cfg, prov, story) else None      # all numbers the app keeps itself: no helper call
                narration = by_app or await _draw_status(story, cfg, text, narration)   # the app writes the status line (the narrator was told to leave it out)
            if _layered_on(cfg, prov, story) and not quiet:
                narration = steward.fix_books(story, narration)
            if _layered_on(cfg, prov, story) and not quiet and (asked := layered.asked_length(story, cfg)):
                wrote = localfix.story_words(narration)
                if not use.get("cut") or wrote > asked[0] * float(cfg.get("_obeys") or 1):       # a reply that ran out of room says at least: it writes this much
                    localai.note_length(model, asked[0], wrote)
            narration = tracker.enforce_xp_text(story, narration)         # XP is a running total: a printed total that went down is put right
            narration = tracker.enforce_edits_text(story, narration)      # a value the player edited by hand is not printed back at its old number
            narration = tracker.enforce_text(story, narration)            # after points were spent: the printed stat and points numbers show the spend, so they are not copied back stale
            story["turns"].append(
                {"role": "assistant", "text": narration, "ts": time.time(), "model": f"{prov['id']}/{model}", "before": before, "cast_before": cast_before,
                 "usage": use, **({"quiet": True} if quiet else {}), **({"tidied": tidy_notes, "untidied": untidied} if tidy_notes else {}), **({"scene": scene} if scene else {}), **({"attempts": pend["attempts"], "attempt_no": 1 + max(a.get("attempt_no", 0) for a in pend["attempts"])} if pend else {})}
            )
            story.pop("retry_pending", None)
            if quiet:
                upd, hidden_patch = {}, {}
            if upd.get("_items") and _layered_on(cfg, prov, story):
                upd["_items"] = steward.check_items(story, upd["_items"], text, narration)       # seen is not taken, and what is carried is not gained again
            prompting.apply_state(story, upd)
            if any(hidden_patch.values()):
                tracker.apply_patch(story, hidden_patch, len(story["turns"]) // 2)
            got_panel = tracker.update_from_reply(story, narration, len(story["turns"]) // 2) if not quiet else True
            if not quiet:
                clock.advance(story, len(story["turns"]) // 2)    # the world clock moves on (a no-op when it is off, or already moved by the panel update)
            if _layered_on(cfg, prov, story) and not quiet:
                steward.keep_time(story, text, before.get("tracker"), narration)      # "I sleep until dawn" is dawn, and past midnight it is the next day
            lock_msg = beats.enforce_locks(story, day_snap, day_locked)
            story.setdefault("tracker", tracker.blank()).pop("_daylock", None)
            if day_locked:
                story["tracker"]["_daylock"] = {"turn": len(story["turns"]) // 2, "snap": day_snap}     # the side-panel AI that reads the reply a moment later is held to it too
            if lock_msg:
                yield _sse({"t": "note", "v": lock_msg})
            saved = _save_turn(story)
            if not quiet:
                _after_reply_free(saved)
                _maybe_track_with_ai(saved, len(saved["turns"]) - 1, got_panel)
            _start_auto_backdrop(saved["id"])
            _start_now(saved["id"])
            if (len(saved["turns"]) // 2) % 5 == 0:
                store.snapshot_story(saved["id"], "every 5 turns")
            ev_task = None if quiet else asyncio.create_task(_events_after_turn(saved["id"], len(saved["turns"]) - 1, saved["turns"][-1].get("ts")))
            if _layered_on(cfg, prov, story) and rprov.get("type") == "ollama":
                _memory_tasks[sid] = asyncio.create_task(_memory_after_turn(sid, ev_task))
            if saved.get("rule_check") and not quiet:
                _check_tasks[saved["id"]] = asyncio.create_task(_rule_check(saved["id"], len(saved["turns"]) - 1, saved["turns"][-1].get("ts")))
            asyncio.create_task(_after_turn_chars(saved["id"]))
            asyncio.create_task(_fill_blank_species(saved["id"]))
            _note_cache_use(saved["id"], prov, model, cfg, use)
            yield _sse({"t": "done", "story": saved})
        except Exception as e:  # shown to the player; the turn is not saved
            bugreport.note("turn", str(e) or e.__class__.__name__, story=sid, error=e.__class__.__name__)
            # which model failed, so the page can offer the same move on another model (or one on this computer); a refusal also carries the service's reason
            by = {"provider": prov["id"], "model": model, "local": prov.get("type") == "ollama"}
            if isinstance(e, providers.Refusal):
                by.update(provider=e.provider_id, model=e.model, refused=True, provider_name=e.provider_name, reason=e.reason, category=e.category)
            yield _sse({"t": "error", "v": str(e) or e.__class__.__name__, **({"by": by} if isinstance(e, providers.ProviderError) or isinstance(e, httpx.HTTPError) else {})})

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ---------------- share packs: prompt + cast + art settings, no save ----------------
PACK_FIELDS = ("title", "subtitle", "description", "base_prompt", "opening", "opening_in_context", "use_state_block", "app_status", "art", "art_dismissed", "group_cast",
               "prologue", "opening_options", "alt_openings", "opening_name", "endings", "sidebar", "beats", "lore", "clock", "dice", "commands", "style")


@app.get("/api/stories/{sid}/pack")
def export_pack(sid: str, pictures: str = "all", avatar: int = 0, webp: int = 0):
    """A story package you can share: prompt, prologue, opening scene and suggested first moves, cast (descriptions, bios, personalities, portraits), suggested side-panel
    trackers, endings, art settings, cover, intro panels and backdrop. It never contains turns, memory, notes (your avatar sheet only if avatar=1, text only), API keys or usage. pictures = none | normal | all."""
    s = _story(sid)
    meta = {k: s.get(k) for k in PACK_FIELDS}
    b = beats.get(s)
    meta["beats"] = {"on": b["on"], "hold": b["hold"], "lookahead": b["lookahead"], "extracted": b["extracted"],
                     "items": [{k: it.get(k, "") for k in ("id", "title", "text", "field", "op", "value", "source", "off", "after")} for it in b["items"]],
                     "locks": [{k: lk.get(k, "") for k in ("id", "title", "field", "op", "value", "off")} for lk in b.get("locks", [])]}   # never which beats have gone out
    lb = lore.get(s)
    meta["lore"] = {"on": lb["on"], "items": [{k: it.get(k, "") for k in ("id", "title", "keys", "text", "always", "on", "priority")} for it in lb["items"]]}
    inv = inventory.get(s)
    if inv["on"] or inv["items"]:      # the app's own item list (🎒): on or off, and the items the story starts with
        meta["inventory"] = {"on": bool(inv["on"]), "items": [{k: it.get(k, "") for k in ("name", "qty", "effect", "equipped")} for it in inv["items"]]}
    meta["format"] = "storyteller-pack-2"
    meta["app_version"] = APP_VERSION
    meta["cast"], files = [], []
    if avatar and (sheet := _clean_sheet(s.get("avatar") or {})):     # opt-in: the avatar sheet (text only, no picture) as a starter character
        meta["starter_avatar"] = sheet
    for c in s.get("cast", []):
        if c.get("player"):      # the player's own avatar stays out of a story package
            continue
        moods = {}
        have = c.get("moods") or {}
        chosen = {} if pictures == "none" else dict(have) if pictures == "all" else (
            {k: have[k] for k in next(([k] for k in ("normal", "default", "normal 1") if k in have), list(have)[:1])})
        for mood, url in chosen.items():
            f = _portrait_file(url)
            if f:
                arc = f"portraits/{c['slug']}/{_slug(mood)}{f.suffix}"
                moods[mood] = arc
                files.append((arc, f))
        meta["cast"].append({"name": c["name"], "slug": c["slug"], "appearance": c.get("appearance", ""), "bio": c.get("bio", ""), "personality": c.get("personality", ""), "author": bool(c.get("author")),
                             "address": c.get("address", ""), "tags": c.get("tags", ""), "species": c.get("species", ""), "maker": c.get("maker", ""), "group": c.get("group", ""),
                             "aka": list(c.get("aka") or []), "generic": bool(c.get("generic")), "moods": moods})
        if pictures != "none":
            ent = meta["cast"][-1]
            if c.get("outfits"):
                ent["outfits"] = dict(c["outfits"])
                if c.get("outfit"):
                    ent["outfit"] = c["outfit"]
            for fld in ("outfit_pics", "place_pics"):
                for key, pics in (c.get(fld) or {}).items():
                    for mood, url in (pics or {}).items():
                        f = _portrait_file(url)
                        if f:
                            arc = f"portraits/{c['slug']}/{_slug(fld)}/{_slug(key.replace('@', ' '))}-{_slug(mood)}{f.suffix}"
                            ent.setdefault(fld, {}).setdefault(key, {})[mood] = arc
                            files.append((arc, f))
            for i, x in enumerate(c.get("extras") or []):
                f = _portrait_file(x.get("url") or "")
                if f:
                    arc = f"portraits/{c['slug']}/extras/{i}-{_slug(x.get('label') or 'extra')[:30]}{f.suffix}"
                    ent.setdefault("extras", []).append({"file": arc, "label": x.get("label", ""), "mood": x.get("mood", "")})
                    files.append((arc, f))
    meta["species"] = []
    for key, sp in (s.get("species") or {}).items():
        item = {"name": sp.get("name", key), "description": sp.get("description", ""), "maker": sp.get("maker", ""),
                "palette": sp.get("palette", ""), "clothing": sp.get("clothing", ""), "combat": sp.get("combat", ""), "negative": sp.get("negative", ""), "gender": sp.get("gender", ""), "gender_note": sp.get("gender_note", "")}
        f = _portrait_file(sp["reference_url"]) if sp.get("reference_url") and pictures != "none" else None
        if f:
            item["file"] = f"species/{_slug(key)}{f.suffix}"
            files.append((item["file"], f))
        for slot, url in ((sp.get("refs") or {}).items() if pictures != "none" else []):
            rf = _portrait_file(url)
            if rf and slot in SPECIES_SLOTS:
                item.setdefault("refs", {})[slot] = f"species/{_slug(key)}-{slot}{rf.suffix}"
                files.append((item["refs"][slot], rf))
        meta["species"].append(item)
    sb = statsheet.get(s)       # character sheets (stats, notes, the sheet picture such as a research report)
    if sb["on"] or sb["items"]:
        sitems = {}
        for slug, sh in sb["items"].items():
            ent = {"stats": list(sh.get("stats") or []), "notes": sh.get("notes", "")}
            f = _portrait_file(sh.get("image") or "") if pictures != "none" else None
            if f:
                ent["image"] = f"sheets/{_slug(slug)}{f.suffix}"
                files.append((ent["image"], f))
            sitems[slug] = ent
        meta["statsheets"] = {"on": bool(sb["on"]), "auto": bool(sb["auto"]), "items": sitems}
    meta["intro"] = []
    for im in s.get("intro_images", []) if pictures != "none" else []:
        f = _portrait_file(im["url"])
        if f:
            arc = f"intro/{_slug(im['name'])}{f.suffix}"
            meta["intro"].append({"name": im["name"], "file": arc})
            files.append((arc, f))
    meta["places"] = []
    for pl in s.get("places", []):
        item = {"name": pl["name"], "description": pl.get("description", "")}
        f = _portrait_file(pl["url"]) if pl.get("url") and pictures != "none" else None
        if f:
            item["file"] = f"places/{_slug(pl['name'])}{f.suffix}"
            files.append((item["file"], f))
        meta["places"].append(item)
    if s.get("cover") and (f := _portrait_file(s["cover"])):
        meta["cover"] = f"cover{f.suffix}"
        files.append((meta["cover"], f))
    if s.get("backdrop", {}).get("url") and (bf := _portrait_file(s["backdrop"]["url"])):
        meta["backdrop"] = f"backdrop{bf.suffix}"
        files.append((meta["backdrop"], bf))
    meta["videos"] = []        # a clip kept beside a picture travels with it
    idx = _video_index()
    for arc, f in list(files):
        clean = "/" + f.relative_to(store.DATA).as_posix()
        if (vurl := idx.get(clean)) and (vf := _pic_path(vurl)[0]):
            varc = str(Path(arc).with_suffix(vf.suffix))
            meta["videos"].append({"for": arc, "file": varc})
            files.append((varc, vf))
    webps: dict[str, bytes] = {}
    if webp:     # smaller package: pictures as WebP (high quality); the references inside story.json follow the new names
        renamed = {}
        for arc, f in files:
            if f.suffix.lower() in (".png", ".jpg", ".jpeg") and (small := _pack_webp(f)):
                renamed[arc] = str(Path(arc).with_suffix(".webp"))
                webps[renamed[arc]] = small
        def swap(o):
            if isinstance(o, dict):
                return {k: swap(v) for k, v in o.items()}
            if isinstance(o, list):
                return [swap(v) for v in o]
            return renamed.get(o, o) if isinstance(o, str) else o
        meta = swap(meta)
        files = [(renamed.get(arc, arc), f) for arc, f in files]
    buf, left_out = io.BytesIO(), []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("story.json", json.dumps(meta, indent=2, ensure_ascii=False))
        for arc, f in files:      # every picture and video goes in as a cleaned copy (the files in data/ are only read): nothing hidden inside them is shared
            try:
                z.writestr(arc, scrub.clean(webps[arc] if arc in webps else f.read_bytes()))
            except (scrub.ScrubError, OSError):
                left_out.append(arc)          # a file that cannot be cleaned is not shared at all; the player is told
    name = _slug(s["title"])[:40] or "story"
    headers = {"Content-Disposition": f'attachment; filename="{name}-pack.zip"'}
    if left_out:
        headers["X-Pack-Left-Out"] = str(len(left_out))
        headers["X-Pack-Left-Out-Files"] = quote(", ".join(left_out[:12]))
    return Response(buf.getvalue(), media_type="application/zip", headers=headers)


def _pack_webp(f: Path) -> bytes | None:
    """A still picture as a smaller WebP, looking the same; None to keep it as it is (an animation would become a single frame)."""
    from PIL import Image, ImageOps
    try:
        with Image.open(f) as im:
            if getattr(im, "is_animated", False):
                return None
            profile = im.info.get("icc_profile") if im.mode in ("RGB", "RGBA", "P") else None      # its colour profile (not one made for print or grey)
            turned = ImageOps.exif_transpose(im)          # a sideways camera photo is turned upright, as the note saying so is not kept
            out = io.BytesIO()
            turned.convert("RGBA" if ("A" in turned.getbands() or "transparency" in turned.info) else "RGB").save(
                out, "WEBP", quality=90, method=4, **({"icc_profile": profile} if profile else {}))
        return out.getvalue()
    except Exception:
        return None


APP_VERSION = (APP_DIR.parent / "VERSION").read_text(encoding="utf-8").strip() if (APP_DIR.parent / "VERSION").exists() else "0"


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3]) or (0,)


UPDATE_REPO = "deeboy814/AI-Storyteller"


@app.get("/api/update-check")
async def update_check():
    """Ask GitHub for the newest release. Only the player's own action asks for this (the Updates setting at start-up, or the Check now button);
    nothing about the player or their stories is sent, only an ordinary public request for the latest release."""
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
            r = await c.get(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest", headers={"accept": "application/vnd.github+json", "user-agent": "AI-Storyteller-update-check"})
    except Exception:
        raise HTTPException(502, "Could not reach GitHub. Check your internet connection and try again.")
    if r.status_code == 404:
        return {"current": APP_VERSION, "latest": APP_VERSION, "newer": False, "url": f"https://github.com/{UPDATE_REPO}/releases", "notes": ""}
    if r.status_code != 200:
        raise HTTPException(502, f"GitHub answered {r.status_code}. Try again later.")
    d = r.json()
    latest = str(d.get("tag_name") or "").lstrip("vV")
    return {"current": APP_VERSION, "latest": latest, "newer": _ver(latest) > _ver(APP_VERSION), "url": d.get("html_url") or f"https://github.com/{UPDATE_REPO}/releases",
            "notes": str(d.get("body") or "")[:1500]}


def _open_pack(data: bytes) -> tuple[zipfile.ZipFile, dict, list[str]]:
    """Open a story package; also returns warnings (made by a newer app version)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        meta = json.loads(z.read("story.json"))
    except Exception:
        raise HTTPException(400, "That isn't a story pack made by this app.")
    if meta.get("format") not in ("storyteller-pack-1", "storyteller-pack-2"):
        raise HTTPException(400, "Unknown pack version.")
    notes = []
    if meta.get("app_version") and _ver(meta["app_version"]) > _ver(APP_VERSION):
        notes.append(f"This package was made with a newer version of AI Storyteller ({meta['app_version']}; you have {APP_VERSION}). Some parts may be missing: update the app and import it again.")
    raw = (meta.get("sidebar") or {}).get("custom") if isinstance(meta.get("sidebar"), dict) else None
    if isinstance(raw, list) and len(raw) > len(tracker.clean_custom(raw)):
        notes.append(f"The package has {len(raw)} side-panel trackers; this version keeps {len(tracker.clean_custom(raw))}.")
    return z, meta, notes


def _pack_saver(z: zipfile.ZipFile):
    def save_file(arc: str, dest: Path) -> bool:
        arc = str(arc)
        if ".." in arc or arc.startswith("/") or arc not in z.namelist():
            return False
        if z.getinfo(arc).file_size > MAX_IMAGE:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(z.read(arc))
        _pack_video(z, arc, dest)
        return True
    return save_file


def _pack_video(z: zipfile.ZipFile, arc: str, dest: Path) -> None:
    """If the package has a clip for this picture, save it beside the picture and note it in the video index."""
    try:
        meta = json.loads(z.read("story.json"))
        entry = next((v for v in meta.get("videos") or [] if v.get("for") == arc), None)
        varc = str((entry or {}).get("file", ""))
        if not entry or ".." in varc or varc.startswith("/") or varc not in z.namelist() or z.getinfo(varc).file_size > MAX_VIDEO:
            return
        data = z.read(varc)
        images.sniff_video(data)
        vf = dest.with_suffix(Path(varc).suffix)
        vf.write_bytes(data)
        root, prefix = (store.PORTRAITS, "/portraits/") if dest.resolve().is_relative_to(store.PORTRAITS.resolve()) else (store.IMAGES, "/images/")
        idx = _video_index(False)
        idx[prefix + dest.resolve().relative_to(root.resolve()).as_posix()] = prefix + vf.resolve().relative_to(root.resolve()).as_posix() + f"?v={int(time.time())}"
        store._write(VIDEO_INDEX, idx)
    except Exception:
        pass


def _pack_char(c: dict, sid: str, save_file) -> dict:
    slug = _slug(c.get("slug") or c["name"])
    moods = {}
    for mood, arc in (c.get("moods") or {}).items():
        fname = f"{_slug(mood)}-{int(time.time() * 1000)}{Path(str(arc)).suffix}"
        if save_file(arc, store.PORTRAITS / sid / "chars" / slug / fname):
            moods[mood] = f"/portraits/{sid}/chars/{slug}/{fname}"
    ch = {"name": c["name"], "slug": slug, "appearance": c.get("appearance", ""), "bio": c.get("bio", ""), "personality": c.get("personality", ""),
          "author": bool(c.get("author")), "address": str(c.get("address", ""))[:600], "tags": str(c.get("tags", ""))[:1500], "species": str(c.get("species", ""))[:40],
          "maker": str(c.get("maker", ""))[:120], "group": c.get("group", ""), "events": [], "moods": moods, "alts": {},
          "aka": _split_aka(", ".join(c["aka"]) if isinstance(c.get("aka"), list) else str(c.get("aka") or ""), c["name"]), "generic": bool(c.get("generic"))}
    outfits = {" ".join(str(k).strip().lower().split()): str(v).strip()[:400] for k, v in (c.get("outfits") or {}).items() if isinstance(c.get("outfits"), dict) and str(k).strip()}
    if outfits:
        ch["outfits"] = outfits
        if str(c.get("outfit", "")).strip().lower() in outfits:
            ch["outfit"] = str(c["outfit"]).strip().lower()
    for fld in ("outfit_pics", "place_pics"):      # outfit and place pictures: {outfit or place[@outfit]: {mood: file in the package}}
        got = {}
        for key, pics in (c.get(fld) or {}).items() if isinstance(c.get(fld), dict) else []:
            for mood, arc in (pics or {}).items() if isinstance(pics, dict) else []:
                fname = f"{_slug(str(key).replace('@', ' '))}-{_slug(mood)}-{int(time.time() * 1000)}{Path(str(arc)).suffix}"
                if save_file(arc, store.PORTRAITS / sid / "chars" / slug / fname):
                    got.setdefault(str(key).strip().lower(), {})[str(mood).strip().lower()] = f"/portraits/{sid}/chars/{slug}/{fname}"
        if got:
            ch[fld] = got
    extras = []
    for i, x in enumerate(c.get("extras") or [] if isinstance(c.get("extras"), list) else []):
        if isinstance(x, dict) and x.get("file"):
            fname = f"extra-{int(time.time() * 1000)}-{i}{Path(str(x['file'])).suffix}"
            if save_file(str(x["file"]), store.PORTRAITS / sid / "chars" / slug / fname):
                extras.append({"url": f"/portraits/{sid}/chars/{slug}/{fname}", "label": str(x.get("label", ""))[:120], "mood": str(x.get("mood", ""))[:30], "ts": time.time()})
    if extras:
        ch["extras"] = extras
    return ch


def _pack_species(meta: dict, s: dict, save_file, only_missing: bool = False) -> None:
    for sp in meta.get("species", []) if isinstance(meta.get("species"), list) else []:
        if not isinstance(sp, dict) or not str(sp.get("name", "")).strip():
            continue
        name = " ".join(str(sp["name"]).split())[:40]
        old = (s.get("species") or {}).get(name.lower())
        item = {"name": name, "description": str(sp.get("description", "")).strip()[:800], "maker": str(sp.get("maker", ""))[:120],
                "palette": str(sp.get("palette", "")).strip()[:400], "clothing": str(sp.get("clothing", "")).strip()[:400], "combat": str(sp.get("combat", "")).strip()[:400], "negative": str(sp.get("negative", "")).strip()[:400],
                "gender": str(sp.get("gender", "")) if str(sp.get("gender", "")) in GENDER_CHOICES else "", "gender_note": " ".join(str(sp.get("gender_note", "")).split())[:200],
                "reference_url": (old or {}).get("reference_url", ""), "from": (old or {}).get("from", ""), "refs": dict((old or {}).get("refs") or {})}
        if sp.get("file") and not item["reference_url"]:
            fname = f"{_slug(name)}-{int(time.time() * 1000)}{Path(str(sp['file'])).suffix}"
            if save_file(str(sp["file"]), store.PORTRAITS / s["id"] / "species" / fname):
                item["reference_url"] = f"/portraits/{s['id']}/species/{fname}"
        for slot, arc in (sp.get("refs") or {}).items() if isinstance(sp.get("refs"), dict) else []:      # male / female / daily / combat pictures (a slot already filled here stays)
            if slot in SPECIES_SLOTS and slot != "main" and not item["refs"].get(slot):
                fname = f"{_slug(name)}-{slot}-{int(time.time() * 1000)}{Path(str(arc)).suffix}"
                if save_file(str(arc), store.PORTRAITS / s["id"] / "species" / fname):
                    item["refs"][slot] = f"/portraits/{s['id']}/species/{fname}"
        if old and only_missing:
            continue
        s.setdefault("species", {})[name.lower()] = item


def _pack_places(meta: dict, s: dict, save_file) -> None:
    have = {p["name"].lower(): p for p in s.get("places", [])}
    for pl in meta.get("places", []) if isinstance(meta.get("places"), list) else []:
        if not isinstance(pl, dict) or not str(pl.get("name", "")).strip():
            continue
        name = " ".join(str(pl["name"]).split())[:60]
        item = have.get(name.lower()) or {"name": name, "description": "", "url": ""}
        item["description"] = str(pl.get("description", "")).strip()[:500] or item["description"]
        if pl.get("file") and not item.get("url"):
            fname = f"{_slug(name)}{Path(str(pl['file'])).suffix}"
            if save_file(str(pl["file"]), store.PORTRAITS / s["id"] / "places" / fname):
                item["url"] = f"/portraits/{s['id']}/places/{fname}"
        if name.lower() not in have:
            s.setdefault("places", []).append(item)
            have[name.lower()] = item


def _pack_sidebar(meta: dict) -> dict | None:
    if not isinstance(meta.get("sidebar"), dict):
        return None
    sb = store.STORY_DEFAULTS["sidebar"] | {k: meta["sidebar"][k] for k in ("mode", "fields") if k in meta["sidebar"]}
    sb["schema"] = tracker.clean_schema(meta["sidebar"].get("schema")) or None
    sb["custom"] = tracker.clean_custom(meta["sidebar"].get("custom"))
    if tabs := tracker.clean_tabs(meta["sidebar"].get("tabs")):
        sb["tabs"] = tabs
    return sb


def _pack_leveling(meta: dict, s: dict, notes: list[str]) -> bool:
    """A package's optional XP and level scaling ("leveling"), put on the story's XP tracker. Without it nothing changes. True if it was applied."""
    if meta.get("leveling") is None:
        return False
    leveling = tracker.clean_leveling(meta["leveling"])
    if not leveling:
        notes.append("The package's XP and level scaling could not be read, so it was left out (see the package guide for the format).")
        return False
    sb = store.STORY_DEFAULTS["sidebar"] | (s.get("sidebar") or {})
    if sb.get("mode") == "ai" and sb.get("schema"):
        notes.append("The package's XP and level scaling was left out: its side panel is set to fields chosen by the AI. It needs the author's own trackers.")
        return False
    custom = tracker.apply_leveling(sb.get("custom") or [], leveling)
    if custom is None:
        notes.append("The package's XP and level scaling was left out: there is no room for its XP and Level trackers.")
        return False
    s["sidebar"] = sb | {"custom": custom}
    return True


@app.post("/api/stories/import-pack")
async def import_pack(request: Request):
    """Body is the raw .zip made by 'Share pack'. Creates a new story from it."""
    return _import_pack(await request.body())


def _import_pack(data: bytes) -> dict:
    z, meta, notes = _open_pack(data)
    s = store.new_story(meta.get("title") or "Shared story", meta.get("subtitle", ""), meta.get("base_prompt", ""))
    sid = s["id"]
    for k in PACK_FIELDS:
        if meta.get(k) is not None and k not in ("title", "subtitle", "base_prompt", "sidebar", "beats", "lore", "clock", "dice"):
            s[k] = meta[k]
    s["style"] = prompting.clean_style(meta.get("style"))       # the author's narration style (tone, pacing, sarcasm, fourth wall...)
    save_file = _pack_saver(z)
    s["cast"] = [_pack_char(c, sid, save_file) for c in meta.get("cast", []) if isinstance(c, dict) and c.get("name")]
    _pack_species(meta, s, save_file)
    if isinstance(meta.get("statsheets"), dict):        # the author's character sheets (only for characters that came with the package)
        sb, have = statsheet.blank(), {c["slug"] for c in s["cast"]}
        sb["on"], sb["auto"] = bool(meta["statsheets"].get("on")), bool(meta["statsheets"].get("auto", True))
        for slug, raw in (meta["statsheets"].get("items") or {}).items() if isinstance(meta["statsheets"].get("items"), dict) else []:
            slug = _slug(slug)
            if slug in have and isinstance(raw, dict):
                sh = statsheet.clean_sheet(raw)
                if raw.get("image"):
                    fname = f"{re.sub(r'[^a-z0-9-]', '', slug)[:40] or 'sheet'}-{int(time.time() * 1000)}{Path(str(raw['image'])).suffix}"
                    if save_file(raw["image"], store.PORTRAITS / sid / "sheets" / fname):
                        sh["image"] = f"/portraits/{sid}/sheets/{fname}"
                sb["items"][slug] = sh
        s["statsheets"] = sb
    for im in meta.get("intro", []):
        fname = f"{_slug(im['name'])}{Path(im['file']).suffix}"
        if save_file(im["file"], store.PORTRAITS / sid / "intro" / fname):
            s.setdefault("intro_images", []).append({"name": im["name"], "url": f"/portraits/{sid}/intro/{fname}"})
    _pack_places(meta, s, save_file)
    sb = _pack_sidebar(meta)
    if sb:
        s["sidebar"] = sb
    leveled = _pack_leveling(meta, s, notes)
    if sb or leveled:
        tracker.seed_starts(s)
    if leveled:
        tracker.derive_levels(s)          # the starting Level matches the starting XP
    s["commands"] = _clean_commands(meta.get("commands"))
    if isinstance(meta.get("clock"), dict):       # the author's world clock setting (a story whose narrator keeps the time itself ships it off)
        c = meta["clock"]
        s["clock"] = clock.clean(c)
    if isinstance(meta.get("dice"), dict):        # and its dice setting (auto | manual | off)
        d = meta["dice"]
        s["dice"] = {k: v for k, v in (("mode", d.get("mode") if d.get("mode") in ("auto", "manual", "off") else None), ("difficulty", d.get("difficulty") if d.get("difficulty") in rules.DIFFICULTY else None), ("scale", d.get("scale") if d.get("scale") in rules.SCALES else None)) if v}
    if isinstance(meta.get("inventory"), dict):      # the author's starting items (🎒), on or off
        s["inventory"] = {"on": bool(meta["inventory"].get("on")), "items": inventory.clean_items(meta["inventory"].get("items"))}
    if isinstance(meta.get("lore"), dict):        # the author's lore entries
        s["lore"] = {"on": bool(meta["lore"].get("on", True)), "items": lore.clean_list(meta["lore"].get("items"))}
    if isinstance(meta.get("beats"), dict):       # the author's story beats (a package never says which have gone out)
        pb, nb = meta["beats"], beats.default()
        nb.update({"on": bool(pb.get("on", True)), "hold": max(1, min(int(pb.get("hold") or 3), 12)), "lookahead": bool(pb.get("lookahead", True)), "extracted": bool(pb.get("extracted", True))})
        nb["items"] = [{**beats.clean_item(i), "fired": None} for i in (pb.get("items") or []) if isinstance(i, dict)][:beats.MAX_ITEMS]
        nb["locks"] = [lk for lk in (beats.clean_lock(i) for i in (pb.get("locks") or []) if isinstance(i, dict)) if lk][:beats.MAX_LOCKS]
        s["beats"] = nb
    if isinstance(meta.get("starter_avatar"), dict) and (sheet := _clean_sheet(meta["starter_avatar"])):
        s["avatar"], s["player_name"] = sheet, sheet.get("name", "")
    _give_default_models(s)
    if meta.get("backdrop") and save_file(meta["backdrop"], store.PORTRAITS / sid / f"backdrop{Path(meta['backdrop']).suffix}"):
        s["backdrop"] = {"url": f"/portraits/{sid}/backdrop{Path(meta['backdrop']).suffix}?v={int(time.time())}", "source": "package"}
    if meta.get("cover") and save_file(meta["cover"], store.PORTRAITS / sid / f"cover{Path(meta['cover']).suffix}"):
        s["cover"] = f"/portraits/{sid}/cover{Path(meta['cover']).suffix}?v={int(time.time())}"
    store.save_story(s)
    return {**s, "import_notes": notes}


# ---------------- the examples that ship with the app (offered by the welcome guide) ----------------
EXAMPLES = {
    "lantern-market": {"kind": "pack", "file": "Example Story Package - The Lantern Market.zip", "title": "The Lantern Market",
                       "blurb": "A ready-made story package that tours the app's features: cast with pictures, outfits, trackers, dice, story beats, lore and endings."},
    "lighthouse-keepers": {"kind": "prompt", "file": "the-lighthouse-keepers.md", "title": "The Lighthouse Keepers",
                           "blurb": "A short story prompt (a foggy coastal mystery) to paste and play, or to use as a model for your own."},
}


def _example_path(eid: str) -> Path:
    e = EXAMPLES.get(eid)
    path = ROOT / "examples" / e["file"] if e else None
    if not path or not path.is_file():
        raise HTTPException(404, "That example is not in this copy of the app (check the examples folder).")
    return path


@app.get("/api/examples")
def examples_list():
    """The bundled examples that are present in this copy of the app."""
    return [{"id": k, "kind": e["kind"], "title": e["title"], "blurb": e["blurb"]} for k, e in EXAMPLES.items() if (ROOT / "examples" / e["file"]).is_file()]


@app.get("/api/examples/{eid}/prompt")
def example_prompt(eid: str):
    """A bundled example story prompt: the text below its '---' line (the lines above it only explain how to use the file)."""
    if (EXAMPLES.get(eid) or {}).get("kind") != "prompt":
        raise HTTPException(404, "That example is not a story prompt.")
    text = _example_path(eid).read_text(encoding="utf-8")
    head, sep, body = text.partition("\n---\n")
    return {"title": EXAMPLES[eid]["title"], "prompt": (body if sep else text).strip()}


@app.post("/api/examples/{eid}/import")
def example_import(eid: str):
    """Add a bundled example story package as a new story (the same as opening the .zip with 📦 Open a story package)."""
    if (EXAMPLES.get(eid) or {}).get("kind") != "pack":
        raise HTTPException(404, "That example is not a story package.")
    return _import_pack(_example_path(eid).read_bytes())


@app.post("/api/stories/{sid}/update-from-pack")
async def update_from_pack(sid: str, request: Request, parts: str = "text,trackers"):
    """Bring a newer version of a story package into a game already in progress. Turns, memory, the player's avatar, notes and existing characters are kept.
    parts (comma list): text = story prompt, prologue, opening, suggested first moves, endings; trackers = the side-panel tracker list (current values kept);
    art = art settings; world = places and species (new ones added, descriptions updated, existing pictures kept); cast = characters from the package that
    this game does not have yet."""
    s = _story(sid)
    z, meta, notes = _open_pack(await request.body())
    want = {p.strip() for p in parts.split(",") if p.strip()}
    store.snapshot_story(sid, "before package update")
    save_file = _pack_saver(z)
    changed = []
    _strip_missing_pictures(s)         # links to pictures that no longer exist are dropped, so the package can put its pictures back
    if "text" in want:
        for k in ("base_prompt", "prologue", "opening", "opening_name", "alt_openings", "opening_options", "endings", "opening_in_context", "use_state_block"):
            if meta.get(k) is not None:
                s[k] = meta[k]
        changed.append("story text")
        if isinstance(meta.get("lore"), dict):        # lore entries the game does not have yet are added (yours are never overwritten)
            lb = lore.get(s)
            have = {i["title"].lower() for i in lb["items"]}
            new = [i for i in lore.clean_list(meta["lore"].get("items")) if i["title"].lower() not in have]
            if new:
                lb["items"] += new
                changed.append(f"{len(new)} lore entries")
        if isinstance(meta.get("beats"), dict):       # beats the game does not have yet are added by title (the ones it has, and which have gone out, are left alone)
            bb = beats.get(s)
            have = {i["title"].lower() for i in bb["items"]}
            nb = [{**beats.clean_item(i), "fired": None} for i in (meta["beats"].get("items") or []) if isinstance(i, dict) and str(i.get("title", "")).lower() not in have]
            if nb:
                bb["items"] = (bb["items"] + nb)[:beats.MAX_ITEMS]
                bb["extracted"] = True
                changed.append(f"{len(nb)} story beats")
        if meta.get("commands") is not None:
            s["commands"] = _clean_commands(meta["commands"])
            changed.append("command buttons")
        if isinstance(meta.get("clock"), dict) and (s.get("clock") or {}).get("mode", "auto") == "auto" and meta["clock"].get("mode") in ("on", "off"):
            s["clock"] = {**(s.get("clock") or {}), **{k: meta["clock"][k] for k in ("mode", "start", "minutes", "weekdays", "start_day") if k in meta["clock"]}}
            changed.append("world clock")
    if "trackers" in want and (sb := _pack_sidebar(meta)):
        mine = (s.get("sidebar") or {}).get("tabs")
        s["sidebar"] = {**(s.get("sidebar") or {}), **sb, **({"tabs": mine} if mine else {})}      # tabs the player arranged stay
        tracker.seed_starts(s)                         # starting values for trackers the game did not have
        changed.append(f"{len(sb['custom'])} trackers")
    if "trackers" in want and _pack_leveling(meta, s, notes):      # a package without "leveling" leaves the game's own scale alone
        tracker.seed_starts(s)
        tracker.derive_levels(s)
        changed.append("XP and level scaling")
    if "art" in want and isinstance(meta.get("art"), dict):
        s["art"] = {**(s.get("art") or {}), **meta["art"]}
        changed.append("art settings")
    if "world" in want:
        _pack_places(meta, s, save_file)
        _pack_species(meta, s, save_file)
        changed.append("places and species")
        if meta.get("cover") and not s.get("cover") and save_file(meta["cover"], store.PORTRAITS / sid / f"cover{Path(meta['cover']).suffix}"):
            s["cover"] = f"/portraits/{sid}/cover{Path(meta['cover']).suffix}?v={int(time.time())}"
            changed.append("cover")
        if meta.get("backdrop") and not (s.get("backdrop") or {}).get("url") and save_file(meta["backdrop"], store.PORTRAITS / sid / f"backdrop{Path(meta['backdrop']).suffix}"):
            s["backdrop"] = {"url": f"/portraits/{sid}/backdrop{Path(meta['backdrop']).suffix}?v={int(time.time())}", "source": "package"}
            changed.append("backdrop")
    if "cast" in want:
        known = {c["name"].lower() for c in s.get("cast", [])} | {c["slug"] for c in s.get("cast", [])}
        new = [c for c in meta.get("cast", []) if isinstance(c, dict) and c.get("name") and c["name"].lower() not in known and _slug(c.get("slug") or c["name"]) not in known]
        s.setdefault("cast", []).extend(_pack_char(c, sid, save_file) for c in new)
        changed.append(f"{len(new)} new character{'s' if len(new) != 1 else ''}")
        n_pic = 0                          # characters the game has but with no pictures (for example after their pictures were deleted): the package's pictures are put back
        by = {c["name"].lower(): c for c in s["cast"]} | {c["slug"]: c for c in s["cast"]}
        for pc in meta.get("cast", []):
            ex = by.get(str(pc.get("name", "")).lower()) or by.get(_slug(pc.get("slug") or pc.get("name") or ""))
            if ex and not ex.get("moods") and pc.get("moods"):
                got = _pack_char(pc, sid, save_file)
                if got["moods"]:
                    ex["moods"] = got["moods"]
                    ex["appearance"] = ex.get("appearance") or got["appearance"]
                    n_pic += 1
        if n_pic:
            changed.append(f"pictures for {n_pic} character{'s' if n_pic != 1 else ''}")
        if isinstance(meta.get("statsheets"), dict) and isinstance(meta["statsheets"].get("items"), dict):     # character sheets the game does not have yet (yours are never overwritten; the game's on/off choice stays)
            sb, have_sh, n_sh = statsheet.get(s), {c["slug"] for c in s["cast"] if not c.get("player")}, 0
            for slug, raw in meta["statsheets"]["items"].items():
                slug = _slug(slug)
                if slug in have_sh and isinstance(raw, dict) and not statsheet.has_content(sb["items"].get(slug)):
                    sh = statsheet.clean_sheet(raw)
                    if not statsheet.has_content(sh):
                        continue
                    if raw.get("image"):
                        fname = f"{re.sub(r'[^a-z0-9-]', '', slug)[:40] or 'sheet'}-{int(time.time() * 1000)}{Path(str(raw['image'])).suffix}"
                        if save_file(raw["image"], store.PORTRAITS / sid / "sheets" / fname):
                            sh["image"] = f"/portraits/{sid}/sheets/{fname}"
                    sb["items"][slug] = sh
                    n_sh += 1
            if n_sh:
                changed.append(f"{n_sh} character sheet{'s' if n_sh != 1 else ''}")
    store.save_story(s)
    return {**_story(sid), "import_notes": notes, "updated_parts": changed}


# ---------------- avatar library & cross-story references (both optional, set in Home → Settings → Libraries) ----------------
AVATARS = store.DATA / "avatars.json"


def _avatars() -> list[dict]:
    try:
        return json.loads(AVATARS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save_avatars(items: list[dict]) -> None:
    store._write(AVATARS, items)


def _avatar(aid: str) -> dict:
    a = next((x for x in _avatars() if x["id"] == aid), None)
    if not a:
        raise HTTPException(404, "Avatar not found")
    return a


def _avatar_folder(aid: str) -> Path:
    return store.PORTRAITS / "_avatars" / aid


class AvatarSheetIn(BaseModel):
    sheet: dict[str, str] = {}
    name: str = ""
    tag: str | None = None          # private label for the library only (e.g. "Fantasy version"); never part of the sheet, so never sent to the narrator or used in pictures. None = leave as it is


def _clean_tag(raw: str | None) -> str:
    return " ".join(str(raw or "").split())[:40]


def _clean_sheet(sheet: dict) -> dict:
    return {k: str(v).strip() for k, v in sheet.items() if k in AVATAR_FIELDS and str(v).strip()}


@app.get("/api/avatars")
def list_avatars():
    return _avatars()


@app.post("/api/avatars")
def create_avatar(body: AvatarSheetIn):
    sheet = _clean_sheet(body.sheet)
    a = {"id": uuid.uuid4().hex[:10], "name": body.name.strip() or sheet.get("name") or "New avatar", "sheet": sheet, "image": "", "tag": _clean_tag(body.tag), "created": time.time()}
    _save_avatars(_avatars() + [a])
    return a


@app.put("/api/avatars/{aid}")
def update_avatar(aid: str, body: AvatarSheetIn):
    items = _avatars()
    a = next((x for x in items if x["id"] == aid), None)
    if not a:
        raise HTTPException(404, "Avatar not found")
    a["sheet"] = _clean_sheet(body.sheet)
    a["name"] = body.name.strip() or a["sheet"].get("name") or a["name"]
    if body.tag is not None:
        a["tag"] = _clean_tag(body.tag)
    _save_avatars(items)
    return a


@app.delete("/api/avatars/{aid}")
def delete_avatar(aid: str):
    items = [x for x in _avatars() if x["id"] != aid]
    _save_avatars(items)
    shutil.rmtree(_avatar_folder(aid), ignore_errors=True)
    return {"ok": True}


def _set_avatar_image(aid: str, data: bytes, ext: str) -> dict:
    items = _avatars()
    a = next((x for x in items if x["id"] == aid), None)
    if not a:
        raise HTTPException(404, "Avatar not found")
    folder = _avatar_folder(aid)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("avatar.*"):
        old.unlink()
    (folder / f"avatar.{ext}").write_bytes(data)
    a["image"] = f"/portraits/_avatars/{aid}/avatar.{ext}?v={int(time.time())}"
    _save_avatars(items)
    return a


@app.post("/api/avatars/{aid}/image")
async def upload_library_avatar_image(aid: str, request: Request):
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    return _set_avatar_image(aid, data, ext)


class LibCandIn(BaseModel):
    sheet: dict[str, str] = {}
    story_id: str | None = None
    count: int = 4
    fresh: bool = True


@app.post("/api/avatars/{aid}/candidates")
async def library_avatar_candidates(aid: str, body: LibCandIn):
    """Draw several candidate pictures (default 4) for a library avatar to choose from."""
    _avatar(aid)
    cfg = store.load_config()
    s = _story(body.story_id) if body.story_id else {"id": None, "title": "", "base_prompt": "", "models": {}, "cast": [], "art": {**store.STORY_DEFAULTS["art"]}}
    return _avatar_candidates_job("avatar", aid, _avatar_folder(aid) / "_candidates", f"/portraits/_avatars/{aid}/_candidates", s, cfg, _clean_sheet(body.sheet), body.count, body.fresh)


class LibUseIn(BaseModel):
    url: str = ""                    # the chosen option from .../candidates


@app.post("/api/avatars/{aid}/use")
def use_library_candidate(aid: str, body: LibUseIn | None = None):
    _avatar(aid)
    url = (body.url if body else "").split("?")[0]
    if not url.startswith(f"/portraits/_avatars/{aid}/_candidates/"):
        raise HTTPException(404, "That is not one of this avatar's options")
    cand = _portrait_file(url)
    if not cand:
        raise HTTPException(404, "That option is gone. Draw new ones.")
    a = _set_avatar_image(aid, cand.read_bytes(), cand.suffix.lstrip("."))
    cand.unlink(missing_ok=True)
    shutil.rmtree(_avatar_folder(aid) / "_candidates", ignore_errors=True)
    return a


class SelectAvatarIn(BaseModel):
    id: str
    sheet: dict[str, str] | None = None     # the sheet as checked in the new-story set-up (story clues, edits): for this story's copy only; None = the library's own


@app.post("/api/stories/{sid}/avatar/select")
def select_story_avatar(sid: str, body: SelectAvatarIn):
    """Use a library avatar in this story (only one at a time). The story gets its own copy of the sheet and picture."""
    s, a = _story(sid), _avatar(body.id)
    store.snapshot_story(sid, "before avatar change")
    for c in [c for c in s.get("cast", []) if c.get("player")]:   # the previous avatar leaves the cast
        s["cast"].remove(c)
        shutil.rmtree(store.PORTRAITS / sid / "chars" / c["slug"], ignore_errors=True)
    for old in (store.PORTRAITS / sid).glob("avatar.*"):
        old.unlink()
    s["avatar"], s["avatar_id"] = dict(a["sheet"]) if body.sheet is None else _clean_sheet(body.sheet), a["id"]
    s["player_name"] = s["avatar"].get("name", "")
    s["avatar_image"] = ""
    img = next(iter(_avatar_folder(a["id"]).glob("avatar.*")), None)
    if img:
        (store.PORTRAITS / sid).mkdir(parents=True, exist_ok=True)
        data, ext = img.read_bytes(), img.suffix.lstrip(".")
        (store.PORTRAITS / sid / f"avatar.{ext}").write_bytes(data)
        s["avatar_image"] = f"/portraits/{sid}/avatar.{ext}?v={int(time.time())}"
        _set_player_portrait(s, data, ext)
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/avatar/save-to-library")
def save_story_avatar(sid: str):
    """Save this story's avatar (sheet + picture) to the library; updates the library entry it came from, if any."""
    s = _story(sid)
    sheet = _clean_sheet(s.get("avatar") or {})
    if not sheet:
        raise HTTPException(400, "Fill in the avatar sheet first.")
    items = _avatars()
    a = next((x for x in items if x["id"] == s.get("avatar_id")), None)
    if a:
        a["sheet"], a["name"] = sheet, sheet.get("name") or a["name"]
        _save_avatars(items)
    else:
        a = create_avatar(AvatarSheetIn(sheet=sheet, name=sheet.get("name", "")))
        s["avatar_id"] = a["id"]
        store.save_story(s)
    f = _portrait_file(s.get("avatar_image", ""))
    if f:
        a = _set_avatar_image(a["id"], f.read_bytes(), f.suffix.lstrip("."))
    return {"avatar": a, "story": s}


@app.get("/api/ref-sources")
def ref_sources(exclude: str = ""):
    """Characters with pictures in your other stories, for borrowing as references."""
    out = []
    for st in store.list_stories():
        if st["id"] == exclude:
            continue
        s = store.load_story(st["id"])
        chars = [{"slug": c["slug"], "name": c["name"], "thumb": (_portrait_urls(c, ext=False) or [""])[0], "count": len(c.get("moods") or {})}
                 for c in s.get("cast", []) if c.get("moods")]
        if chars:
            out.append({"story_id": s["id"], "title": s["title"], "characters": chars})
    return out


class ExtRefIn(BaseModel):
    from_story: str
    from_slug: str


@app.post("/api/stories/{sid}/cast/{slug}/ext-refs")
def add_ext_refs(sid: str, slug: str, body: ExtRefIn):
    """Copy up to 3 of a character's pictures from another story into this character as REFERENCES (identity only; the new story's own style applies)."""
    if not store.load_config().get("reuse_art"):
        raise HTTPException(400, "Turn on 'Reuse character art across stories' under 🖼 Art → Picture makers → Character art across stories first.")
    s = _story(sid)
    ch = _char(s, slug)
    src = _char(_story(body.from_story), body.from_slug)
    src_story = _story(body.from_story)
    label = f"{src_story['title']} / {src['name']}"
    ch["ext_refs"] = [r for r in ch.get("ext_refs") or [] if r.get("source") != label]
    folder = store.PORTRAITS / sid / "chars" / slug / "_ext"
    folder.mkdir(parents=True, exist_ok=True)
    n = 0
    for url in _portrait_urls(src, ext=False)[:3]:
        f = _portrait_file(url)
        if not f:
            continue
        name = f"{_slug(src_story['id'])}-{n}-{int(time.time() * 1000)}{f.suffix}"
        (folder / name).write_bytes(f.read_bytes())
        ch["ext_refs"].append({"url": f"/portraits/{sid}/chars/{slug}/_ext/{name}", "source": label})
        n += 1
    if not n:
        raise HTTPException(404, "That character has no pictures to borrow.")
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/cast/{slug}/ext-refs")
def remove_ext_ref(sid: str, slug: str, url: str):
    s = _story(sid)
    ch = _char(s, slug)
    ch["ext_refs"] = [r for r in ch.get("ext_refs") or [] if r.get("url") != url]
    f = _portrait_file(url)
    if f:
        f.unlink(missing_ok=True)
    store.save_story(s)
    return s


# ---------------- Cast library: characters made once (with a picture) and added to any story ----------------
CAST_LIB = store.DATA / "cast_library.json"
LIB_FIELDS = ("name", "appearance", "face", "personality", "bio", "species", "maker", "face_lora", "face_trigger")


def _lib() -> list[dict]:
    try:
        return json.loads(CAST_LIB.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _lib_entry(lid: str) -> dict:
    e = next((x for x in _lib() if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That character is not in the library")
    return e


def _lib_folder(lid: str) -> Path:
    return store.PORTRAITS / "_library" / lid


class LibCharIn(BaseModel):
    name: str = ""
    appearance: str = ""
    face: str = ""
    personality: str = ""
    bio: str = ""
    species: str = ""
    maker: str = ""
    face_lora: str = ""
    face_trigger: str = ""


def _lib_apply(e: dict, b: LibCharIn) -> None:
    e["name"] = " ".join(b.name.split())[:60] or e.get("name") or "New character"
    e["appearance"] = b.appearance.strip()
    e["face"] = " ".join(b.face.split())[:600]
    e["personality"] = b.personality.strip()
    e["bio"] = b.bio.strip()
    e["species"] = b.species.strip()[:40]
    e["maker"] = b.maker.strip()[:120]
    e["face_lora"] = b.face_lora.strip()[:200]
    e["face_trigger"] = " ".join(b.face_trigger.split())[:120]


# ---- species library: a species (its description, traits, picture maker, LoRA and reference picture) kept for other stories ----
SPECIES_LIB = store.DATA / "species_library.json"
_SPLIB_KEYS = ("name", "description", "traits", "maker", "lora", "lora_strength", "lora_trigger", "palette", "clothing", "combat", "negative", "gender", "gender_note")


def _splib() -> list[dict]:
    try:
        return json.loads(SPECIES_LIB.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


@app.get("/api/species-library")
def list_species_library():
    return _splib()


@app.post("/api/stories/{sid}/species/{key}/to-library")
def species_to_library(sid: str, key: str):
    """Keep this species (and its reference picture) in the library. A species of the same name already there is updated."""
    s = _story(sid)
    sp = (s.get("species") or {}).get(key.strip().lower())
    if not sp:
        raise HTTPException(404, "That species is not in this story.")
    items = _splib()
    e = next((x for x in items if x["name"].lower() == sp["name"].lower()), None)
    new = e is None
    if new:
        e = {"id": uuid.uuid4().hex[:10], "image": ""}
        items.append(e)
    e.update({k: sp.get(k, "") for k in _SPLIB_KEYS}, added=time.time())
    folder = store.PORTRAITS / "_library" / "species" / e["id"]
    shutil.rmtree(folder, ignore_errors=True)
    e["image"], e["refs"] = "", {}
    for slot in SPECIES_SLOTS:
        src = _portrait_file(_ref_get(sp, slot))
        if not (src and src.exists()):
            continue
        folder.mkdir(parents=True, exist_ok=True)
        fname = f"reference{src.suffix}" if slot == "main" else f"ref-{slot}{src.suffix}"
        shutil.copyfile(src, folder / fname)
        url = f"/portraits/_library/species/{e['id']}/{fname}?v={int(time.time())}"
        if slot == "main":
            e["image"] = url
        else:
            e["refs"][slot] = url
    store._write(SPECIES_LIB, items)
    return {"entry": e, "updated": not new}


class SpeciesLibIn(BaseModel):
    name: str = ""
    description: str = ""
    traits: str = ""
    maker: str = ""
    lora: str = ""
    lora_strength: float = 1.0
    lora_trigger: str = ""
    palette: str = ""
    clothing: str = ""
    combat: str = ""
    negative: str = ""
    gender: str = ""
    gender_note: str = ""


def _splib_apply(e: dict, b: SpeciesLibIn) -> None:
    e["name"] = " ".join(b.name.split())[:40] or e.get("name") or "New species"
    e["description"], e["traits"] = b.description.strip()[:800], b.traits.strip()[:1200]
    e["maker"], e["lora"] = b.maker.strip()[:120], b.lora.strip()[:200]
    e["lora_strength"] = max(-2.0, min(2.0, float(b.lora_strength or 1.0)))
    e["lora_trigger"] = " ".join(b.lora_trigger.split())[:120]
    e["palette"], e["clothing"], e["combat"], e["negative"] = b.palette.strip()[:400], b.clothing.strip()[:400], b.combat.strip()[:400], b.negative.strip()[:400]
    e["gender"], e["gender_note"] = (b.gender if b.gender in GENDER_CHOICES else ""), " ".join(b.gender_note.split())[:200]


@app.post("/api/species-library")
def create_species_library(body: SpeciesLibIn):
    items = _splib()
    e = {"id": uuid.uuid4().hex[:10], "image": "", "added": time.time()}
    _splib_apply(e, body)
    if any(x["name"].lower() == e["name"].lower() for x in items):
        raise HTTPException(409, f"The library already has a species called {e['name']}.")
    store._write(SPECIES_LIB, items + [e])
    return e


@app.put("/api/species-library/{lid}")
def update_species_library(lid: str, body: SpeciesLibIn):
    items = _splib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That species is not in the library.")
    _splib_apply(e, body)
    if any(x is not e and x["name"].lower() == e["name"].lower() for x in items):
        raise HTTPException(409, f"The library already has a species called {e['name']}.")
    store._write(SPECIES_LIB, items)
    return e


def _splib_drop(lid: str, slot: str) -> None:
    folder = store.PORTRAITS / "_library" / "species" / re.sub(r"[^a-z0-9]", "", lid)
    for f in folder.glob("reference.*" if slot == "main" else f"ref-{slot}.*"):
        f.unlink(missing_ok=True)


@app.delete("/api/species-library/{lid}/image")
def delete_species_library_image(lid: str, slot: str = "main"):
    items = _splib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That species is not in the library.")
    if slot not in SPECIES_SLOTS:
        raise HTTPException(400, "Unknown reference slot.")
    _splib_drop(lid, slot)
    if slot == "main":
        e["image"] = ""
    else:
        e["refs"] = {k: v for k, v in (e.get("refs") or {}).items() if k != slot}
    store._write(SPECIES_LIB, items)
    return e


@app.post("/api/species-library/{lid}/image")
async def upload_species_library_image(lid: str, request: Request, slot: str = "main"):
    """Body is the raw picture file: one reference picture of the species (slot = main, male, female, daily or combat)."""
    if slot not in SPECIES_SLOTS:
        raise HTTPException(400, "Unknown reference slot.")
    items = _splib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That species is not in the library.")
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    if not ext:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image")
    data = await request.body()
    if not data or len(data) > MAX_IMAGE:
        raise HTTPException(413, "Image must be between 1 byte and 8 MB")
    folder = store.PORTRAITS / "_library" / "species" / re.sub(r"[^a-z0-9]", "", lid)
    folder.mkdir(parents=True, exist_ok=True)
    _splib_drop(lid, slot)
    fname = f"reference.{ext}" if slot == "main" else f"ref-{slot}.{ext}"
    (folder / fname).write_bytes(data)
    url = f"/portraits/_library/species/{e['id']}/{fname}?v={int(time.time())}"
    if slot == "main":
        e["image"] = url
    else:
        e["refs"] = {**(e.get("refs") or {}), slot: url}
    store._write(SPECIES_LIB, items)
    return e


@app.delete("/api/species-library/{lid}")
def delete_species_library(lid: str):
    store._write(SPECIES_LIB, [x for x in _splib() if x["id"] != lid])
    shutil.rmtree(store.PORTRAITS / "_library" / "species" / re.sub(r"[^a-z0-9]", "", lid), ignore_errors=True)
    return {"ok": True}


class SpeciesFromLibIn(BaseModel):
    id: str
    replace: bool = False               # a species of the same name is already in the story: overwrite it with the library's


@app.post("/api/stories/{sid}/species/from-library")
def species_from_library(sid: str, body: SpeciesFromLibIn):
    s = _story(sid)
    e = next((x for x in _splib() if x["id"] == body.id), None)
    if not e:
        raise HTTPException(404, "That species is not in the library.")
    key = e["name"].lower()
    old = (s.get("species") or {}).get(key)
    if old and not body.replace:
        raise HTTPException(409, f"This story already has a species called {old['name']}.")
    item = {**{k: e.get(k, "") for k in _SPLIB_KEYS}, "reference_url": (old or {}).get("reference_url", ""), "from": (old or {}).get("from", ""), "refs": dict((old or {}).get("refs") or {})}
    folder = store.PORTRAITS / sid / "species"
    for slot in SPECIES_SLOTS:
        src = _portrait_file(e.get("image", "") if slot == "main" else (e.get("refs") or {}).get(slot, ""))
        if not (src and src.exists()):
            continue
        folder.mkdir(parents=True, exist_ok=True)
        fname = f"{_slug(e['name'])}-{slot}-{int(time.time() * 1000)}{src.suffix}"
        shutil.copyfile(src, folder / fname)
        _ref_put(item, slot, f"/portraits/{sid}/species/{fname}")      # (the picture it replaces is deleted)
    s.setdefault("species", {})[key] = item
    store.save_story(s)
    return s


def _lib_view(e: dict) -> dict:
    """A library entry as the page needs it: the original imported card stays on the computer (it can be large), only noted as there."""
    return {**{k: v for k, v in e.items() if k not in ("card", "card_import")}, **({"has_card": True} if e.get("card") else {})}


@app.get("/api/cast-library")
def list_cast_library():
    return [_lib_view(e) for e in _lib()]


# ---------------- character cards in the common format (see app/charcards.py) ----------------
@app.post("/api/cast-library/import-card")
async def import_character_card(request: Request):
    """A SillyTavern / Chub style card (PNG or JSON) becomes a library character, to be checked and then added to any story."""
    if int(request.headers.get("content-length") or 0) > charcards.MAX_FILE:
        raise HTTPException(413, "That file is over 20 MB, too big for a character card.")
    try:
        card, picture = charcards.read(await request.body())
    except charcards.CardError as e:
        raise HTTPException(400, str(e))
    fields = charcards.to_character(card)
    e = {"id": uuid.uuid4().hex[:10], "image": "", "created": time.time()}
    _lib_apply(e, LibCharIn(**fields))
    e["card"], e["card_import"] = card, {k: e.get(k, "") for k in ("name", "appearance", "face", "personality", "bio")}
    store._write(CAST_LIB, _lib() + [e])
    if picture:
        e = _set_lib_image(e["id"], picture, "png")
    return {"entry": _lib_view(e), "notes": charcards.notes(card, fields, bool(picture))}


def _card_download(ch: dict, picture: Path | None, fmt: str) -> Response:
    v2, v3 = charcards.build(ch, ch.get("card"), ch.get("card_import"))
    stem = re.sub(r"[^A-Za-z0-9 _-]+", "", str(ch.get("name") or "")).strip()[:60] or "character"
    if fmt == "json":
        data, media = json.dumps(v3 or v2, ensure_ascii=False, indent=2).encode("utf-8"), "application/json"
    elif fmt == "png":
        if not (picture and picture.exists()):
            raise HTTPException(400, "A PNG card is a picture with the character inside it, and this character has no picture yet. Add one, or export as JSON.")
        try:
            data, media = charcards.to_png(picture.read_bytes(), v2, v3), "image/png"
        except charcards.CardError as e:
            raise HTTPException(400, str(e))
    else:
        raise HTTPException(400, "Export as png or json.")
    return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{stem}.card.{fmt}"'})


@app.get("/api/cast-library/{lid}/card")
def export_library_card(lid: str, format: str = "png"):
    e = _lib_entry(lid)
    return _card_download(e, _portrait_file(e["image"].split("?")[0]) if e.get("image") else None, format)


@app.get("/api/stories/{sid}/cast/{slug}/card")
def export_story_card(sid: str, slug: str, format: str = "png"):
    """A story character as a card: name, looks, face, personality and bio, with their normal picture. Their key events, forms of address,
    sheet and anything else from play stay out."""
    ch = _char(_story(sid), slug)
    ms = ch.get("moods") or {}
    url = next((ms[m] for m in ("normal 1", "default", "normal") if ms.get(m)), "")
    return _card_download(ch, _portrait_file(url) if url else None, format)


@app.post("/api/cast-library")
def create_cast_library(body: LibCharIn):
    e = {"id": uuid.uuid4().hex[:10], "image": "", "created": time.time()}
    _lib_apply(e, body)
    store._write(CAST_LIB, _lib() + [e])
    return _lib_view(e)


@app.put("/api/cast-library/{lid}")
def update_cast_library(lid: str, body: LibCharIn):
    items = _lib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That character is not in the library")
    _lib_apply(e, body)
    store._write(CAST_LIB, items)
    return _lib_view(e)


@app.delete("/api/cast-library/{lid}")
def delete_cast_library(lid: str):
    store._write(CAST_LIB, [x for x in _lib() if x["id"] != lid])
    shutil.rmtree(_lib_folder(lid), ignore_errors=True)
    return {"ok": True}


def _set_lib_image(lid: str, data: bytes, ext: str) -> dict:
    items = _lib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That character is not in the library")
    folder = _lib_folder(lid)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("picture.*"):
        old.unlink()
    (folder / f"picture.{ext}").write_bytes(data)
    e["image"] = f"/portraits/_library/{lid}/picture.{ext}?v={int(time.time())}"
    store._write(CAST_LIB, items)
    return e


@app.post("/api/cast-library/{lid}/image")
async def upload_cast_library_image(lid: str, request: Request):
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    return _set_lib_image(lid, data, ext)


class LibDrawIn(LibCharIn):
    story_id: str | None = None      # draw in the style and with the picture maker of this story (empty = the app's default maker, plain style)
    count: int = 4


@app.post("/api/cast-library/{lid}/candidates")
async def cast_library_candidates(lid: str, body: LibDrawIn):
    """Draw a few pictures of this character (from their description, no references) to pick from. Nothing changes until one is chosen (/use)."""
    _lib_entry(lid)
    if not body.appearance.strip():
        raise HTTPException(400, "Describe how this character looks first.")
    cfg = store.load_config()
    s = _story(body.story_id) if body.story_id else {"id": "_library", "title": "", "base_prompt": "", "models": {}, "cast": [], "species": {}, "art": {**store.STORY_DEFAULTS["art"]}}
    s = {**s, "cast": []}
    fake = {"name": " ".join(body.name.split()) or "Character", "slug": "library-" + lid, "appearance": body.appearance.strip(), "face": " ".join(body.face.split())[:600],
            "species": body.species.strip(), "maker": body.maker.strip(), "face_lora": body.face_lora.strip(), "face_trigger": body.face_trigger.strip(), "moods": {}}
    plan = await _portrait_plan(s, cfg, fake, "normal 1")
    folder = _lib_folder(lid) / "_candidates"
    shutil.rmtree(folder, ignore_errors=True)
    n = max(1, min(int(body.count), 6))

    async def one():
        try:
            return await images.generate(plan["prov"], plan["prompt"], plan["negative"], plan["shape"], [], seed=random.randint(1, 2**31 - 1))
        except images.ImageError as e:
            return e
    if plan["prov"].get("type") == "comfyui":       # one graphics card: one at a time
        res = [await one() for _ in range(n)]
    else:
        res = await asyncio.gather(*[one() for _ in range(n)])
    folder.mkdir(parents=True, exist_ok=True)
    urls, err = [], None
    for i, r in enumerate(res):
        if isinstance(r, Exception):
            err = err or r
            continue
        data, ext = r
        dest = folder / f"cand-{int(time.time() * 1000)}-{i}.{ext}"
        dest.write_bytes(data)
        urls.append(f"/portraits/_library/{lid}/_candidates/{dest.name}")
    if not urls:
        raise HTTPException(502, str(err) if err else "Nothing was drawn.")
    return {"candidates": urls}


class LibUseCandIn(BaseModel):
    url: str = ""


@app.post("/api/cast-library/{lid}/use")
def use_cast_library_candidate(lid: str, body: LibUseCandIn):
    _lib_entry(lid)
    url = body.url.split("?")[0]
    if not url.startswith(f"/portraits/_library/{lid}/_candidates/"):
        raise HTTPException(404, "That is not one of this character's options")
    cand = _portrait_file(url)
    if not cand:
        raise HTTPException(404, "That option is gone. Draw new ones.")
    e = _set_lib_image(lid, cand.read_bytes(), cand.suffix.lstrip("."))
    shutil.rmtree(_lib_folder(lid) / "_candidates", ignore_errors=True)
    return e


# ---- character sheets in the library (statsheet.py): kept on the library entry as e["sheet"] = {stats, notes, image}; copied into a story only when that story has sheets on ----
class LibSheetIn(BaseModel):
    stats: list[dict] | None = None
    notes: str | None = None


@app.put("/api/cast-library/{lid}/sheet")
def put_lib_sheet(lid: str, body: LibSheetIn):
    items = _lib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That character is not in the library")
    e["sheet"] = statsheet.clean_sheet(body.model_dump(exclude_none=True), e.get("sheet"))
    store._write(CAST_LIB, items)
    return e


def _drop_lib_sheet_image(e: dict) -> None:
    for f in _lib_folder(e["id"]).glob("sheet.*"):
        f.unlink(missing_ok=True)
    (e.setdefault("sheet", {"stats": [], "notes": "", "image": "", "turn": 0}))["image"] = ""


@app.post("/api/cast-library/{lid}/sheet/image")
async def upload_lib_sheet_image(lid: str, request: Request):
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    items = _lib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That character is not in the library")
    _drop_lib_sheet_image(e)
    _lib_folder(lid).mkdir(parents=True, exist_ok=True)
    (_lib_folder(lid) / f"sheet.{ext}").write_bytes(data)
    e["sheet"]["image"] = f"/portraits/_library/{lid}/sheet.{ext}?v={int(time.time())}"
    store._write(CAST_LIB, items)
    return e


@app.delete("/api/cast-library/{lid}/sheet/image")
def delete_lib_sheet_image(lid: str):
    items = _lib()
    e = next((x for x in items if x["id"] == lid), None)
    if not e:
        raise HTTPException(404, "That character is not in the library")
    _drop_lib_sheet_image(e)
    store._write(CAST_LIB, items)
    return e


class FromLibIn(BaseModel):
    id: str


@app.post("/api/stories/{sid}/cast/from-library")
def add_library_character(sid: str, body: FromLibIn):
    """Add a library character to this story: their look, face, notes and picture (their "normal 1", so it is the face reference for every other picture of them)."""
    s = _story(sid)
    e = _lib_entry(body.id)
    name, n = e["name"], 2
    while any(c["name"].lower() == name.lower() for c in s["cast"]):
        name, n = f"{e['name']} {n}", n + 1
    ch = _ensure_char(s, name, e.get("appearance", ""))
    for k in ("face", "personality", "bio", "species", "maker", "face_lora", "face_trigger", "card", "card_import"):
        if e.get(k):
            ch[k] = e[k]
    if e.get("card"):
        ch["author"] = True          # a card's description is the character: without this the narrator would never be told it (can be unticked on their Bio tab)
        if ch.get("name") != e["name"] and ch.get("card_import"):
            ch["card_import"] = {**ch["card_import"], "name": ch["name"]}      # numbered because the name was taken
    ch.setdefault("tags", ""); ch.setdefault("tags_adult", ""); ch.setdefault("ext_refs", [])
    f = _portrait_file(e.get("image", "").split("?")[0]) if e.get("image") else None
    if f:
        _store_mood(s, ch, "normal 1", f.read_bytes(), f.suffix.lstrip("."))
    if statsheet.is_on(s) and statsheet.has_content(e.get("sheet")):      # the library character's sheet comes along, but only into a story that has sheets on
        sh = statsheet.clean_sheet(e["sheet"])
        src = _portrait_file((e["sheet"].get("image") or "").split("?")[0])
        if src:
            folder = store.PORTRAITS / sid / "sheets"
            folder.mkdir(parents=True, exist_ok=True)
            fname = f"{re.sub(r'[^a-z0-9-]', '', ch['slug'])[:40] or 'sheet'}-{int(time.time() * 1000)}{src.suffix}"
            shutil.copyfile(src, folder / fname)
            sh["image"] = f"/portraits/{sid}/sheets/{fname}"
        statsheet.get(s)["items"][ch["slug"]] = sh
    store.save_story(s)
    return _story(sid)


@app.post("/api/stories/{sid}/cast/{slug}/to-library")
def save_character_to_library(sid: str, slug: str):
    """Keep a copy of this character (their description and their normal picture) in the library, so any story can use them."""
    s = _story(sid)
    ch = _char(s, slug)
    e = {"id": uuid.uuid4().hex[:10], "image": "", "created": time.time()}
    _lib_apply(e, LibCharIn(**{k: str(ch.get(k) or "") for k in LIB_FIELDS}))
    e.update({k: ch[k] for k in ("card", "card_import") if ch.get(k)})
    store._write(CAST_LIB, _lib() + [e])
    ms = ch.get("moods") or {}
    url = next((ms[m] for m in ("normal 1", "default", "normal") if ms.get(m)), "") or next(iter(ms.values()), "")
    f = _portrait_file(url) if url else None
    if f:
        e = _set_lib_image(e["id"], f.read_bytes(), f.suffix.lstrip("."))
    sh = (statsheet.get(s)["items"].get(slug)) if statsheet.is_on(s) else None      # their sheet too, when this story has sheets on
    if statsheet.has_content(sh):
        items = _lib()
        e = next(x for x in items if x["id"] == e["id"])
        e["sheet"] = statsheet.clean_sheet(sh)
        src = _portrait_file(sh.get("image") or "")
        if src:
            _lib_folder(e["id"]).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, _lib_folder(e["id"]) / f"sheet{src.suffix}")
            e["sheet"]["image"] = f"/portraits/_library/{e['id']}/sheet{src.suffix}?v={int(time.time())}"
        store._write(CAST_LIB, items)
    return _lib_view(e)


# ---------------- prompt tester & model comparison ----------------
class PromptTestIn(BaseModel):
    base_prompt: str
    opening: str = ""
    move: str = "I look around and take stock of what's happening."
    use_state_block: bool = True
    avatar: dict[str, str] = {}
    provider: str | None = None
    model: str | None = None


TEST_CHECK_SYSTEM = """You review a story-engine prompt by checking ONE sample reply from the narrator against it. Reply with ONLY JSON:
{"verdict": "good" or "issues", "findings": [{"severity": "high"|"medium"|"low", "issue": "what is wrong, quoting the reply briefly", "suggestion": "how to fix the PROMPT (one sentence)"}]}
Check: (1) does the reply follow any required format, status panel or structure the prompt demands; (2) does it speak, act or feel for the player's character when the prompt forbids it;
(3) does it leak out-of-character or system text, tags or JSON; (4) does it contradict the prompt's lore, rules or tone; (5) length and pacing versus what the prompt asks.
If everything is fine, return {"verdict": "good", "findings": []}. Be specific and brief; at most 6 findings."""


@app.post("/api/prompt-test")
async def prompt_test(body: PromptTestIn):
    """Dry run: play one move against the (possibly unsaved) prompt and have a second pass check the reply for problems. Costs two small calls."""
    cfg = store.load_config()
    s = {**json.loads(json.dumps(store.STORY_DEFAULTS)), "title": "test", "base_prompt": body.base_prompt, "opening": body.opening, "turns": [], "state": {},
         "summary": "", "summary_upto": 0, "use_state_block": body.use_state_block, "avatar": body.avatar, "player_name": body.avatar.get("name", "")}
    prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, None, "story")
    usage.set_ctx(None, "prompt test")
    s["turns"].append({"role": "user", "text": body.move})
    cfg = localai.for_model(cfg, prov, model)
    system, messages = _narrator_request(s, cfg, prov)
    fit = _fit_ollama(prov, system, messages, cfg, s)
    if fit["error"]:
        raise HTTPException(400, fit["error"])
    raw = await providers.complete(prov, model, system, messages, temperature=cfg["temperature"], max_tokens=fit["max_tokens"], num_ctx=cfg["num_ctx"], **_extras(cfg))
    narration, _ = prompting.split_state(prompting.expand_tags(raw))
    narration, _ = prompting.split_scene(narration)
    cprov, cmodel = _role(cfg, None, "recaps", "prompt test")
    out = await providers.complete(cprov, cmodel, TEST_CHECK_SYSTEM, [{"role": "user", "content": f"STORY PROMPT:\n{body.base_prompt[:14000]}\n\nPLAYER'S MOVE:\n{body.move}\n\nNARRATOR'S REPLY:\n{narration[:8000]}"}],
                                   temperature=0.2, max_tokens=900, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    data = _json_in(out) or {}
    return {"reply": narration, "verdict": data.get("verdict", "unknown"), "findings": data.get("findings", []), "model": f"{prov['id']}/{model}"}


class CompareIn(BaseModel):
    text: str
    frame: str = ""
    a: dict
    b: dict


class StylePreviewIn(BaseModel):
    style: dict = {}                    # the narration style as chosen right now (not saved yet)
    only: str | None = None             # preview just one group (for example "sarcasm"), else every chosen option


@app.post("/api/stories/{sid}/style-preview")
async def style_preview(sid: str, body: StylePreviewIn):
    """A few lines of narration from this story's narrator, as it stands now, written with the chosen narration style. Nothing is saved to the story."""
    s = _story(sid)
    cfg = store.story_config(store.load_config(), s)
    style = prompting.clean_style(body.style)
    if body.only:
        if body.only not in prompting.STYLE_PRESETS:
            raise HTTPException(400, "Unknown style group.")
        style = {k: v for k, v in style.items() if k == body.only}
        if not style:
            raise HTTPException(400, f"Pick a {prompting.STYLE_PRESETS[body.only]['label'].lower()} option first.")
    elif not style:
        raise HTTPException(400, "Pick at least one narration style option first.")
    prov, model = _role(cfg, s, "story", "style preview")
    blocked = _budget_block(cfg, prov)
    if blocked:
        raise HTTPException(402, blocked.replace("BUDGET: ", ""))
    turns = list(s.get("turns") or [])
    if turns and turns[-1]["role"] == "user":
        turns.pop()
    ask = ("[STYLE PREVIEW: not part of the story, nothing here is kept] In 3 to 5 sentences, narrate the story's current moment as it stands, written in the narration style given above, "
           "so the player can hear how it sounds. Do not move the plot on much. Leave out any status block, state data, scene frames, portrait or place tags.")
    probe = {**s, "style": style, "turns": turns + [{"role": "user", "text": ask}]}
    cfg = localai.for_model(cfg, prov, model)
    system, messages = _narrator_request(probe, cfg, prov)
    fit = _fit_ollama(prov, system, messages, cfg, s)
    if fit["error"]:
        raise HTTPException(400, fit["error"])
    raw = await providers.complete(prov, model, system, messages, temperature=cfg["temperature"], max_tokens=min(600, fit["max_tokens"]), num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    text, _ = prompting.split_state(prompting.expand_tags(raw))
    text, _ = prompting.split_scene(text)
    return {"text": text.strip(), "model": f"{prov['id']}/{model}", "used": style}


@app.post("/api/stories/{sid}/compare")
async def compare_models(sid: str, body: CompareIn):
    """Send the next move to two models at once, exactly as a real turn would (same prompt, memory and state), without saving anything."""
    s = _story(sid)
    cfg = store.story_config(store.load_config(), s)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Type the move to compare first.")
    frame = _frame(body.frame)
    probe = {**s, "turns": s["turns"] + [{"role": "user", "text": text, **({"frame": frame} if frame else {})}]}
    system, messages = prompting.build(probe).request()
    for spec in (body.a, body.b):
        blocked = _budget_block(cfg, _pick(cfg, spec.get("provider"), spec.get("model"))[0])
        if blocked:
            raise HTTPException(402, blocked.replace("BUDGET: ", ""))

    async def one(spec: dict) -> dict:
        prov, model = _pick(cfg, spec.get("provider"), spec.get("model"))
        usage.set_ctx(sid, "model comparison")
        t0, use, raw = time.time(), {}, ""
        mycfg, sysb, mine = localai.for_model(cfg, prov, model), system, [dict(m) for m in messages]
        if _layered_on(cfg, prov, s):                      # what this model would really get in play
            sysb, mine = layered.build(probe, mycfg, steady=_steady_on(cfg))
        fit = _fit_ollama(prov, sysb, mine, mycfg, s, layered.reply_tokens(s) if _layered_on(cfg, prov, s) else 0, bridge=True)
        if fit["error"]:
            return {"provider": prov["id"], "model": model, "error": fit["error"]}
        try:
            async for chunk in providers.stream_chat(prov, model, sysb, mine, temperature=cfg["temperature"], max_tokens=fit["max_tokens"], num_ctx=mycfg["num_ctx"], **_extras(cfg)):
                if isinstance(chunk, providers.Usage):
                    use = dict(chunk)
                else:
                    raw += chunk
        except Exception as e:
            return {"provider": prov["id"], "model": model, "error": str(e)[:300] or e.__class__.__name__}
        narration, _ = prompting.split_state(prompting.expand_tags(raw))
        narration, _ = prompting.split_scene(narration)
        cost = usage.cost_of(cfg, {"provider": prov["id"], "model": model, "ttl": cfg.get("cache_ttl"), **{k: use.get(k, 0) for k in ("input", "cache_read", "cache_write", "output")}})
        return {"provider": prov["id"], "model": model, "raw": raw, "reply": narration, "seconds": round(time.time() - t0, 1), "usage": use, "cost": cost}

    a, b = await asyncio.gather(one(body.a), one(body.b))
    return {"a": a, "b": b}


class CompareApplyIn(BaseModel):
    text: str
    frame: str = ""
    raw: str
    provider: str
    model: str


@app.post("/api/stories/{sid}/compare/apply")
async def compare_apply(sid: str, body: CompareApplyIn):
    """Keep one of the compared replies as the real next turn."""
    story = _story(sid)
    before = prompting.snapshot(story)
    narration, upd = prompting.split_state(prompting.expand_tags(body.raw))
    _add_new_chars(story, prompting.extract_newchars(narration))
    _add_new_species(story, prompting.extract_newspecies(narration))
    narration, scene = prompting.split_scene(narration)
    if not narration:
        raise HTTPException(400, "That reply is empty.")
    now = time.time()
    frame = _frame(body.frame)
    story["turns"].append({"role": "user", "text": body.text.strip(), "ts": now, **({"frame": frame} if frame else {})})
    story["turns"].append({"role": "assistant", "text": narration, "ts": now, "model": f"{body.provider}/{body.model}", "before": before, **({"scene": scene} if scene else {})})
    prompting.apply_state(story, upd)
    got_panel = tracker.update_from_reply(story, narration, len(story["turns"]) // 2)
    saved = _save_turn(story)
    _maybe_track_with_ai(saved, len(saved["turns"]) - 1, got_panel)
    _start_auto_backdrop(saved["id"])
    _start_now(saved["id"])
    asyncio.create_task(_events_after_turn(saved["id"], len(saved["turns"]) - 1))
    asyncio.create_task(_after_turn_chars(saved["id"]))
    asyncio.create_task(_fill_blank_species(saved["id"]))
    return saved


# ---------------- relationships ----------------
_HEART = re.compile(r"❤️?\s*(-?\d+)")


def _panel_rows(text: str):
    """(name, heart value, location, thought) for each row in a status panel's Characters section."""
    inside = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Characters──"):
            inside = True
        elif s == "──":
            inside = False
        elif inside:
            m = re.match(r"^([A-Z][^\n:/|(]{0,28}?):(.*)$", s)
            h = _HEART.search(s)
            if m and h:
                parts = m.group(2).split("/")
                loc = next((p.strip() for p in parts[2:3]), "")
                quote = next((p.strip().strip('"') for p in parts if p.strip().startswith('"')), "")
                yield m.group(1).strip(), int(h.group(1)), loc, quote


@app.get("/api/stories/{sid}/relationships")
def relationships(sid: str):
    """How each character feels about the player over time, read from the story's status panels (❤️ values) or the state block's affinity."""
    s = _story(sid)
    chars: dict[str, dict] = {}
    n = 0
    for i, t in enumerate(s["turns"]):
        if t["role"] != "assistant":
            continue
        n += 1
        turn_no = i // 2 + 1
        rows = list(_panel_rows(t["text"]))
        if not rows:
            aff = ((t.get("before") or {}).get("state") or {}).get("affinity") or {}
            rows = [(k, int(v), "", "") for k, v in aff.items()]
        for name, val, loc, quote in rows:
            c = chars.setdefault(name, {"name": name, "series": []})
            c["series"].append([turn_no, val])
            if loc:
                c["location"] = loc
            if quote:
                c["thought"] = quote
    for name, v in ((s.get("state") or {}).get("affinity") or {}).items():
        c = chars.setdefault(name, {"name": name, "series": []})
        if not c["series"] or c["series"][-1][1] != v:
            c["series"].append([len(s["turns"]) // 2, v])
    out = []
    for c in chars.values():
        ser = c["series"][-60:]
        c["series"] = ser
        c["value"] = ser[-1][1]
        c["delta"] = ser[-1][1] - ser[-2][1] if len(ser) > 1 else 0
        c["slug"] = next((x["slug"] for x in s.get("cast", []) if x["name"].lower().split()[0] == c["name"].lower().split()[0]), "")
        out.append(c)
    out.sort(key=lambda c: -c["value"])
    return {"characters": out, "max": max([c["value"] for c in out] + [100])}


# ---------------- neural read-aloud (optional Piper voices on this computer) ----------------
class VoiceIn(BaseModel):
    voice: str = ""
    text: str = ""
    speed: float = 1.0


@app.get("/api/voice/status")
def voice_status():
    from . import voice
    return voice.status()


@app.post("/api/voice/install")
async def voice_install(body: VoiceIn):
    """Install the voice engine if it is missing, then download the chosen voice. Only ever started by the player's own click."""
    from . import voice
    try:
        await voice.install_engine()
        if body.voice:
            await voice.download(body.voice.strip())
    except (ValueError, RuntimeError) as e:
        raise HTTPException(502 if isinstance(e, RuntimeError) else 400, str(e))
    return voice.status()


@app.delete("/api/voice/{name}")
def voice_delete(name: str):
    from . import voice
    try:
        voice.remove(name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return voice.status()


@app.post("/api/voice/speak")
async def voice_speak(body: VoiceIn):
    """One short piece of text as a WAV, made on this computer."""
    from . import voice
    if not body.text.strip():
        raise HTTPException(400, "Nothing to say")
    try:
        data = await voice.speak(body.voice, body.text, body.speed)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(502, f"The voice engine failed: {e}")
    return Response(data, media_type="audio/wav")


# ---------------- character sheets for NPCs (optional per story; statsheet.py) ----------------
class StatSheetsIn(BaseModel):
    on: bool | None = None          # the story option
    auto: bool | None = None        # the narrator may update the sheets


class SheetIn(BaseModel):
    stats: list[dict] | None = None     # [{name, value}]
    notes: str | None = None


def _sheet_char(s: dict, slug: str) -> dict:
    ch = _char(s, slug)
    if ch.get("player"):
        raise HTTPException(400, "Character sheets are for the story's other characters; the player's numbers live in the side panel.")
    return ch


def _drop_sheet_image(s: dict, slug: str) -> None:
    sh = (statsheet.get(s)["items"]).get(slug) or {}
    f = _portrait_file(sh.get("image") or "")
    if f:
        f.unlink(missing_ok=True)
    sh["image"] = ""


@app.put("/api/stories/{sid}/statsheets")
def put_statsheets(sid: str, body: StatSheetsIn):
    """Switch character sheets on or off for this story (and whether the narrator may update them). Nothing is lost by switching off."""
    s = _story(sid)
    b = statsheet.get(s)
    if body.on is not None:
        b["on"] = bool(body.on)
    if body.auto is not None:
        b["auto"] = bool(body.auto)
    store.save_story(s)
    return s


@app.put("/api/stories/{sid}/statsheets/{slug}")
def put_sheet(sid: str, slug: str, body: SheetIn):
    s = _story(sid)
    _sheet_char(s, slug)
    items = statsheet.get(s)["items"]
    items[slug] = statsheet.clean_sheet(body.model_dump(exclude_none=True), items.get(slug))
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/statsheets/{slug}")
def delete_sheet(sid: str, slug: str):
    """Remove one character's whole sheet (stats, notes and picture)."""
    s = _story(sid)
    _drop_sheet_image(s, slug)
    statsheet.get(s)["items"].pop(slug, None)
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/statsheets/{slug}/image")
async def upload_sheet_image(sid: str, slug: str, request: Request):
    """Your own picture for a character's sheet (a stat card, a drawn sheet...; raw image body). Only for you: it is not sent to the narrator."""
    s = _story(sid)
    _sheet_char(s, slug)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    folder = store.PORTRAITS / sid / "sheets"
    folder.mkdir(parents=True, exist_ok=True)
    _drop_sheet_image(s, slug)
    name = f"{re.sub(r'[^a-z0-9-]', '', slug.lower())[:40] or 'sheet'}-{int(time.time() * 1000)}.{ext}"
    (folder / name).write_bytes(data)
    statsheet.sheet_of(s, slug)["image"] = f"/portraits/{sid}/sheets/{name}"
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/statsheets/{slug}/image")
def delete_sheet_image(sid: str, slug: str):
    s = _story(sid)
    _drop_sheet_image(s, slug)
    store.save_story(s)
    return s


# ---------------- inventory kept by the app (items as cards: quantity, effect, equipped) ----------------
class InventoryIn(BaseModel):
    on: bool | None = None
    items: list[dict] | None = None     # the whole list, as the player edited it


@app.put("/api/stories/{sid}/inventory")
def put_inventory(sid: str, body: InventoryIn):
    """The player switches the inventory on or off, or edits it by hand (add, change, remove, equip). No AI call."""
    from . import inventory
    s = _story(sid)
    inv = inventory.get(s)
    if body.on is not None:
        first = bool(body.on) and not inv["on"]
        inv["on"] = bool(body.on)
        if first:
            inventory.seed_from_state(s)      # take over the list the story already kept
    if body.items is not None:
        inv["items"] = inventory.clean_items(body.items)
        inv["problems"] = []
    store.save_story(s)
    return {"inventory": s["inventory"]}


INV_SCAN_SYSTEM = ("From an interactive story's memory and recent moves, list what the PLAYER CHARACTER is carrying or owns right now: objects only (gear, weapons, clothes that matter, "
                   "tools, consumables, keys, gifts, quest items). Leave out money, points, stats, skills, people, places and anything lost, used up, given away or only offered. "
                   "Merge duplicates and give a count. 'effect' is a few words on what the item does or is for (empty if nothing special); 'equipped' is true only when the story "
                   'says it is worn or in hand. Reply with ONLY JSON: {"items": [{"name": "Healing Potion", "qty": 2, "effect": "restores 20 HP", "equipped": false}]}')


@app.post("/api/stories/{sid}/inventory/scan")
async def scan_inventory(sid: str):
    """Read the story for the player's items (one helper-AI call). Returns a suggested list; nothing is saved until the player accepts it."""
    from . import inventory
    s, cfg = _story(sid), store.load_config()
    labels = {"user": "PLAYER", "assistant": "NARRATOR"}
    recent = "\n\n".join(f"{labels.get(tn['role'], tn['role'])}: {prompting.split_scene(prompting.move_text(tn))[0][-2500:]}" for tn in (s.get("turns") or [])[-8:])
    known = "; ".join(inventory.line(it) for it in inventory.get(s)["items"])
    material = "\n\n".join(x for x in (
        "PLAYER CHARACTER SHEET:\n" + "\n".join(f"{k}: {v}" for k, v in (s.get("avatar") or {}).items() if v)[:1500] if s.get("avatar") else "",
        "STORY MEMORY:\n" + (s.get("summary") or "")[-6000:] if s.get("summary") else "",
        "STATE LIST: " + ", ".join((s.get("state") or {}).get("inventory") or []) if (s.get("state") or {}).get("inventory") else "",
        "ALREADY ON THE APP'S LIST: " + known if known else "",
        "THE OPENING:\n" + (s.get("opening") or "")[:1500] if not s.get("turns") and s.get("opening") else "",
        "RECENT MOVES:\n" + recent if recent else "") if x)
    if not material.strip():
        raise HTTPException(400, "There is no story text to read yet.")
    prov, model = _role(cfg, s, "recaps", "inventory scan")
    usage.set_ctx(sid, "inventory scan")
    try:
        out = await providers.complete(prov, model, INV_SCAN_SYSTEM, [{"role": "user", "content": material}], temperature=0.1, max_tokens=1500, num_ctx=cfg["num_ctx"], **_extras(cfg))
    except providers.ProviderError as e:
        raise HTTPException(502, str(e))
    j = _json_in(out)
    items = inventory.clean_items(j.get("items") if isinstance(j, dict) else [])
    if not items and not (isinstance(j, dict) and "items" in j):
        raise HTTPException(502, "The AI did not return a list. Try again.")
    return {"items": items}


# ---------------- journal and "Previously…" recap ----------------
def _reply_no(turn) -> int | None:
    """Turn index → the number of the narrator's reply the player sees (1-based)."""
    return None if turn is None else int(turn) // 2 + 1


@app.get("/api/stories/{sid}/journal")
def get_journal(sid: str):
    """A readable journal made from what the app already keeps (no AI call): every character's key events in story order, finished quests,
    bookmarked moments, and the memory summary. Also says how long ago the story was last played, for the "Previously…" card."""
    s = _story(sid)
    rows = []
    for ch in s.get("cast") or []:
        if ch.get("generic"):
            continue
        for e in ch.get("events") or []:
            if (e.get("text") or "").strip():
                rows.append({"kind": "event", "turn": e.get("turn"), "when": e.get("when") or "", "who": ch["name"], "text": e["text"].strip()})
    for q in (s.get("tracker") or {}).get("journal") or []:
        tn = q.get("turn")
        rows.append({"kind": "quest", "turn": (tn * 2 - 1) if isinstance(tn, int) else None, "when": f"Reply {tn}" if isinstance(tn, int) else "", "who": "",
                     "text": f"Quest {q.get('status', 'completed')}: {q.get('name', '')}" + (f" ({q['reward']})" if q.get("reward") and q.get("status") == "completed" else "")})
    for i, tn in enumerate(s.get("turns") or []):
        if tn.get("bookmark"):
            rows.append({"kind": "bookmark", "turn": i, "when": f"Reply {_reply_no(i)}", "who": "", "text": tn["bookmark"] if isinstance(tn["bookmark"], str) else "Bookmarked moment"})
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: (r["turn"] is None, r["turn"] if r["turn"] is not None else 0)):
        key = (r["kind"], r["who"], r["text"].lower())
        if key not in seen:
            seen.add(key)
            out.append(r)
    parts = prompting.split_summary(s.get("summary") or "")
    last = next((tn.get("ts") for tn in reversed(s.get("turns") or []) if tn.get("ts")), None)
    rc = s.get("recap") or {}
    return {"timeline": out, "summary": (parts[0] if parts else (s.get("summary") or "")), "events": (parts[2] if parts else ""),
            "turns": len(s.get("turns") or []), "away_hours": round((time.time() - last) / 3600, 1) if last else None,
            "recap": rc.get("text", "") if rc.get("turns") == len(s.get("turns") or []) else ""}


RECAP_SYSTEM = ("You write the 'Previously…' recap a player reads when they come back to an interactive story after a break. From the story's memory and its last few moves, "
                "write 4 to 6 plain sentences in the past tense, second person ('you'): where the story stands, who matters right now, what just happened, and what is "
                "still open (a promise, a danger, a quest, an unanswered question). End with one sentence on what the player was about to do or decide. "
                "No headings, no lists, no numbers or stats unless they matter, no new events, no advice. Reply with the recap only.")


@app.post("/api/stories/{sid}/recap")
async def make_recap(sid: str, force: bool = False):
    """The "Previously…" recap (one small helper-AI call). Kept until the story moves on, so reopening the story does not pay for it twice."""
    s, cfg = _story(sid), store.load_config()
    turns = s.get("turns") or []
    if len(turns) < 2:
        raise HTTPException(400, "The story has only just begun: there is nothing to recap yet.")
    rc = s.get("recap") or {}
    if rc.get("text") and rc.get("turns") == len(turns) and not force:
        return {"recap": rc["text"], "cached": True}
    labels = {"user": "PLAYER", "assistant": "NARRATOR"}
    recent = "\n\n".join(f"{labels.get(tn['role'], tn['role'])}: {prompting.split_scene(prompting.split_state(prompting.move_text(tn))[0])[0][-1800:]}" for tn in turns[-6:])
    material = (("STORY MEMORY:\n" + (s.get("summary") or "")[-6000:] + "\n\n") if s.get("summary") else "") + "THE LAST MOVES:\n" + recent
    prov, model = _role(cfg, s, "recaps", "previously recap")
    usage.set_ctx(sid, "previously recap")
    try:
        out = await providers.complete(prov, model, RECAP_SYSTEM, [{"role": "user", "content": material}], temperature=0.4, max_tokens=500, num_ctx=cfg["num_ctx"], **_extras(cfg))
    except providers.ProviderError as e:
        raise HTTPException(502, str(e))
    text = out.strip()
    if not text:
        raise HTTPException(502, "The AI returned nothing. Try again.")
    s = _story(sid)
    s["recap"] = {"text": text, "turns": len(s.get("turns") or [])}
    store.save_story(s)
    return {"recap": text, "cached": False}


# ---------------- editing turns, bookmarks, branching ----------------
class TurnEditIn(BaseModel):
    text: str


class BookmarkIn(BaseModel):
    label: str = ""


def _turn_at(s: dict, i: int) -> dict:
    if not 0 <= i < len(s["turns"]):
        raise HTTPException(404, "No such turn")
    return s["turns"][i]


@app.put("/api/stories/{sid}/turns/{i}")
def edit_turn(sid: str, i: int, body: TurnEditIn):
    s = _story(sid)
    t = _turn_at(s, i)
    if not body.text.strip():
        raise HTTPException(400, "A turn can't be empty")
    store.snapshot_story(sid, "before turn edit")
    if t["text"] != body.text.strip():      # the earlier wording is kept (newest first, up to 10) so an edit can be taken back
        t.setdefault("versions", []).insert(0, {"text": t["text"], "ts": time.time()})
        del t["versions"][10:]
    t["text"] = body.text.strip()
    t["edited"] = True
    for x in (t, s["turns"][i + 1] if i + 1 < len(s["turns"]) else {}):      # the one-line digest of an edited exchange is out of date (a new one can be made under 🧠 Memory)
        if x.get("role") == "assistant":
            x.pop("digest", None); x.pop("dkeys", None)
    store.save_story(s)
    return s


@app.put("/api/stories/{sid}/turns/{i}/bookmark")
def bookmark_turn(sid: str, i: int, body: BookmarkIn):
    s = _story(sid)
    t = _turn_at(s, i)
    if body.label.strip():
        t["bookmark"] = body.label.strip()[:80]
    else:
        t.pop("bookmark", None)
    store.save_story(s)
    return s


class BranchIn(BaseModel):
    upto: int            # index of the player turn to branch at: it and everything after it are left out of the copy
    title: str = ""


@app.post("/api/stories/{sid}/branch")
def branch_story(sid: str, body: BranchIn):
    """Copy this story up to (not including) one of your moves, so you can try something different. Returns the new story and the move's text."""
    s = _story(sid)
    t = _turn_at(s, body.upto)
    if t["role"] != "user":
        raise HTTPException(400, "Branch from one of your own moves.")
    if s.get("summary_upto", 0) > body.upto:
        raise HTTPException(400, "That point is older than the memory summary, which already includes later events. Branch from a later move, or rebuild the memory first (🧠).")
    new = json.loads(json.dumps(s))
    nid = uuid.uuid4().hex[:12]
    old_folder = store.PORTRAITS / sid
    if old_folder.exists():
        shutil.copytree(old_folder, store.PORTRAITS / nid)
    new = json.loads(json.dumps(new).replace(f"/portraits/{sid}/", f"/portraits/{nid}/"))
    new["id"], new["title"], new["created"] = nid, body.title.strip() or f"{s['title']} (branch)", time.time()
    new["turns"] = new["turns"][: body.upto]
    new["reply_options"] = {}
    nxt = s["turns"][body.upto + 1] if body.upto + 1 < len(s["turns"]) else None
    if nxt and nxt.get("before"):
        prompting.restore(new, nxt["before"])
    elif body.upto > 0 and new["turns"][-1].get("before") is not None:
        pass   # state stays as the last kept reply left it
    store.save_story(new)
    return {"story": new, "text": t["text"], "frame": t.get("frame", "")}


# ---------------- memory editor, pinned facts, backups ----------------
class MemoryIn(BaseModel):
    summary: str | None = None
    pinned_facts: list[str] | None = None


@app.put("/api/stories/{sid}/memory")
def put_memory(sid: str, body: MemoryIn):
    s = _story(sid)
    store.snapshot_story(sid, "before memory edit")
    if body.summary is not None:
        s["summary"] = body.summary.strip()
        s["summary_upto"] = min(s.get("summary_upto", 0), len(s["turns"]))
    if body.pinned_facts is not None:
        s["pinned_facts"] = [f.strip() for f in body.pinned_facts if f.strip()]
    store.save_story(s)
    return s


class RebuildIn(BaseModel):
    upto_turn: int | None = None        # summarize the story's own turns before this player turn (1-based); None = all but the recent window
    keep_existing: bool = True          # start from the current summary (right for imported stories: their early history exists only there)
    provider: str | None = None
    model: str | None = None


@app.post("/api/stories/{sid}/memory/rebuild")
async def rebuild_memory(sid: str, body: RebuildIn):
    """Write the memory summary again from the story's turns, part by part (a background job). Use it after fixing a turn, or to re-do a bad summary."""
    s = _story(sid)
    cfg = store.story_config(store.load_config(), s)
    prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, s, "recaps")
    keep = max(min(int(cfg.get("keep_recent", 10)), 40), 2)
    cut = (body.upto_turn - 1) * 2 if body.upto_turn else len(s["turns"]) - keep
    cut = max(0, min(cut, len(s["turns"]))); cut -= cut % 2
    start = s.get("summary_upto", 0) if body.keep_existing else 0
    if cut <= start and body.keep_existing:
        raise HTTPException(400, "Nothing new to summarize before that turn. Pick a later turn, or untick 'start from the current summary'.")
    texts = [prompting.transcript(s["turns"][start:cut])]          # a reply with a one-line digest is read as its digest (see "Write digests" under 🧠 Memory)
    parts = _chunks(texts[0]) if texts[0].strip() else []
    if not parts:
        raise HTTPException(400, "Nothing to summarize yet: the story's turns are all still within the recent window. Pick an earlier turn number, or play a bit more.")
    job = _new_job("memory", sid, len(parts))
    store.snapshot_story(sid, "before memory rebuild")

    async def run() -> None:
        usage.set_ctx(sid, "memory summary")
        try:
            summary = s.get("summary", "") if body.keep_existing else ""
            for i, part in enumerate(parts):
                job["current"] = f"Summarizing part {i + 1} of {len(parts)}"
                summary = (await providers.complete(prov, model, prompting.summary_system(), [{"role": "user", "content": f"EXISTING SUMMARY:\n{summary or '(none yet)'}\n\nNEW EVENTS:\n{part}\n\nWrite the updated summary."}],
                                                    temperature=0.3, max_tokens=3500, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip()
                job["done"] = i + 1
            fresh = _story(sid)
            fresh["summary"], fresh["summary_upto"] = summary, cut
            store.save_story(fresh)
            job["status"] = "done"
        except Exception as e:
            job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
        job["current"] = ""

    asyncio.create_task(run())
    return job


def _digest_jobs(s: dict, redo: bool = False) -> list[tuple[str, str]]:
    """[(turn index, user text)] for every reply that has no one-line digest yet (every reply when `redo`)."""
    out = []
    for i, t in enumerate(s["turns"]):
        if t["role"] != "assistant" or (t.get("digest") and not redo):
            continue
        move = prompting.move_text(s["turns"][i - 1]) if i >= 1 and s["turns"][i - 1]["role"] == "user" else ""
        out.append((str(i), f"Player's move: {move[:600]}\n\nNarrator's reply:\n{_clean_for_scene(t['text'])[:12000]}"))
    return out


@app.get("/api/stories/{sid}/digests")
def digests_status(sid: str, provider: str | None = None, model: str | None = None):
    """How many replies have a one-line digest, and a rough price for writing the missing ones."""
    s, cfg = _story(sid), store.load_config()
    replies = sum(1 for t in s["turns"] if t["role"] == "assistant")
    missing = _digest_jobs(s)
    prov, mdl = _pick(cfg, provider, model) if (provider and model) else _role(cfg, s, "recaps", "digests")
    toks = sum(_est_tokens(t) for _, t in missing)
    p = usage._price(cfg, mdl)
    cost = None if (not p or prov["type"] in usage.LOCAL) else (toks * p["input"] + len(missing) * 110 * p["output"]) / 1e6
    return {"replies": replies, "with_digest": replies - len(missing), "missing": len(missing), "tokens": toks, "cost": cost,
            "batch_ok": prov.get("type") == "anthropic", "model": f"{prov.get('name') or prov['id']}: {mdl}"}


class DigestsIn(BaseModel):
    provider: str | None = None
    model: str | None = None
    batch: bool = True              # Claude only: the Message Batches service (half price, slower)
    redo: bool = False              # write every digest again, not only the missing ones


@app.post("/api/stories/{sid}/digests/backfill")
async def backfill_digests(sid: str, body: DigestsIn):
    """Write the one-line digests for replies that do not have one (stories played before digests existed). Independent jobs, so Claude can do them as one half-price batch."""
    s, cfg = _story(sid), store.load_config()
    prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, s, "recaps", "digests")
    jobs = _digest_jobs(s, body.redo)
    if not jobs:
        raise HTTPException(400, "Every reply already has a digest.")
    job = _new_job("digests", sid, len(jobs))
    batch = body.batch and prov.get("type") == "anthropic"

    async def run() -> None:
        usage.set_ctx(sid, "digests (batch)" if batch else "digests")
        try:
            job["current"] = "Waiting for the batch (usually a few minutes)" if batch else "Writing digests"

            def prog(done: int, total: int) -> None:
                job["done"] = min(done, total)

            out, err = await providers.batch_complete(prov, model, DIGEST_SYSTEM, jobs, max_tokens=300, progress=prog, use_batch=batch, **{**_extras(cfg), "thinking": False})
            fresh = _story(sid)
            n = 0
            for jid, txt in out.items():
                i = int(jid)
                d, ks = _digest_of(_json_in(txt))
                if d and i < len(fresh["turns"]) and fresh["turns"][i]["role"] == "assistant":
                    fresh["turns"][i]["digest"], fresh["turns"][i]["dkeys"] = d, ks
                    n += 1
            store.save_story(fresh)
            job["result"] = {"made": n, "failed": len(jobs) - n, "errors": sorted(set(err.values()))[:3]}
            if not n:
                raise RuntimeError((sorted(set(err.values())) or ["The AI's answers had no digest in them."])[0])
            job["status"] = "done"
        except Exception as e:
            job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
        job["current"] = ""

    asyncio.create_task(run())
    return job


@app.get("/api/stories/{sid}/snapshots")
def get_snapshots(sid: str):
    _story(sid)
    return store.list_snapshots(sid)


@app.post("/api/stories/{sid}/snapshots")
def make_snapshot(sid: str):
    _story(sid)
    return {"name": store.snapshot_story(sid, "manual")}


class RestoreIn(BaseModel):
    name: str


@app.post("/api/stories/{sid}/snapshots/restore")
def restore_snapshot(sid: str, body: RestoreIn):
    _story(sid)
    try:
        return store.restore_snapshot(sid, body.name)
    except KeyError:
        raise HTTPException(404, "That backup no longer exists")


# ---------------- whole-app backup ----------------
async def _backup_loop() -> None:
    """Every 15 minutes: make an automatic backup if the player turned that on and one is due."""
    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(backup.run_auto, store.load_config())
        except Exception:
            pass
        await asyncio.sleep(14 * 60)


def _local_only(request: Request, what: str = "Backups can only be downloaded or restored") -> None:
    if (request.client.host if request.client else "") not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, f"{what} on the computer the app runs on.")


@app.get("/api/lan")
def lan_status(request: Request):
    """Phone & tablet access (this computer only): the setting, whether the running app already listens on the home network, the addresses to open, the PIN."""
    _local_only(request, "Phone and tablet settings can only be seen")
    import socket
    ips = []
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout.split() if os.name != "nt" else socket.gethostbyname_ex(socket.gethostname())[2]
        ips = [i for i in out if ":" not in i and _home_network(i) and not i.startswith("127.")]
    except Exception:
        pass
    port = request.url.port or 8000
    on = bool(store.load_config().get("lan_access"))
    return {"on": on, "active": os.environ.get("STORYTELLER_LAN") == "1", "urls": [f"http://{i}:{port}" for i in ips], "pin": _lan_pin() if on or PIN else "", "port": port}


@app.post("/api/lan/new-pin")
def lan_new_pin(request: Request):
    """A new PIN (phones then have to enter it again after the next restart); every remembered device is forgotten."""
    _local_only(request, "The PIN can only be changed")
    _dev_load().clear()
    _dev_save()
    return {"pin": _lan_pin(new=True)}


@app.get("/api/lan/devices")
def lan_devices(request: Request):
    """The devices that entered the PIN and are remembered (this computer only)."""
    _local_only(request, "Remembered devices can only be seen")
    return [{"id": k[:12], "name": v.get("name", "Device"), "added": v.get("added", 0), "seen": v.get("seen", 0), "ip": v.get("ip", "")}
            for k, v in sorted(_dev_load().items(), key=lambda kv: -kv[1].get("seen", 0))]


@app.delete("/api/lan/devices/{dev_id}")
def lan_forget_device(dev_id: str, request: Request):
    """Forget one remembered device (it has to enter the PIN again)."""
    _local_only(request, "Remembered devices can only be changed")
    d = _dev_load()
    for k in [k for k in d if k.startswith(dev_id)]:
        del d[k]
    _dev_save()
    return {"ok": True}


@app.post("/api/quit")
async def quit_app(request: Request, restart: int = 0):
    """Close the app from its own screen (the same as the Stop launcher). Stories are saved as they go, so nothing is lost.
    When the app manages local models it also frees their memory first."""
    cfg = store.load_config()
    if not (restart and cfg.get("lan_restart")):      # a phone or tablet may only RESTART the app, and only when this was switched on at this computer (Settings → Phone & tablet)
        _local_only(request, "The app can only be closed" if not restart else "The app can only be restarted from a phone or tablet after you allow it at this computer (Settings → Phone & tablet), and it is closed")
    freed = None
    if cfg.get("rt_text") or cfg.get("rt_comfy"):
        try:
            freed = await localrt.free_all(force=True)      # the player is closing the app
        except Exception:
            freed = None
    if restart:     # a detached helper waits for this process to end, then starts the app again with the same settings (data folder, PIN, port)
        import subprocess, sys
        lan = bool(store.load_config().get("lan_access"))
        host = "0.0.0.0" if lan else "127.0.0.1"         # the phone & tablet setting decides, so switching it takes effect on this restart
        if lan:
            os.environ["STORYTELLER_PIN"], os.environ["STORYTELLER_LAN"] = _lan_pin(), "1"
        else:
            os.environ.pop("STORYTELLER_PIN", None)
            os.environ.pop("STORYTELLER_LAN", None)
        code = ("import subprocess,sys,time;time.sleep(3);"
                "subprocess.Popen([sys.executable,'-m','uvicorn','app.main:app','--host',sys.argv[1],'--port',sys.argv[2]],"
                f"cwd={str(Path(__file__).resolve().parent.parent)!r},stdin=subprocess.DEVNULL,stdout=open({str(store.DATA / 'server.log')!r},'ab'),stderr=subprocess.STDOUT)")
        kw = {"creationflags": 0x00000008 | 0x00000200 | 0x08000000} if os.name == "nt" else {"start_new_session": True}
        subprocess.Popen([sys.executable, "-c", code, host, str(request.url.port or 8000)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    asyncio.get_running_loop().call_later(0.6, lambda: os.kill(os.getpid(), signal.SIGTERM))   # (on Windows this ends the process at once; stories are already saved)   # after this reply has been sent
    return {"ok": True, "freed": freed}


@app.get("/api/backup/status")
def backup_status():
    cfg = store.load_config()
    return {"dir": str(backup.backup_dir(cfg)), "auto_days": cfg.get("backup_auto_days", 0), "keep": cfg.get("backup_keep", 5), "backups": backup.list_backups(cfg),
            "folder_bytes": backup.folder_bytes(cfg)}


@app.post("/api/backup/now")
async def backup_now(request: Request, keys: bool = False):
    """Save a backup into the backup folder (see Settings -> Backup)."""
    _local_only(request)
    try:
        return await asyncio.to_thread(backup.make_snapshot, store.load_config(), keys)
    except OSError as e:
        raise HTTPException(400, f"Could not save the backup ({e.strerror or e}). Check the backup folder and the free disk space.")


@app.get("/api/backup/download")
async def backup_download(request: Request, keys: bool = False):
    """A backup as a download. API keys are left out unless keys=true."""
    _local_only(request)
    tmp = store.DATA / "backups" / "tmp" / f"storyteller-backup-{backup.stamp()}.zip"
    info = await asyncio.to_thread(backup.make_zip, tmp, keys)
    return FileResponse(info["path"], media_type="application/zip", filename=tmp.name, background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)))


async def _restore_from(path: Path) -> dict:
    try:
        return await asyncio.to_thread(backup.restore_with_safety, path, store.load_config())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "Could not restore that backup. Check the backup folder and the free disk space.")


@app.post("/api/backup/restore")
async def backup_restore(request: Request):
    """Body is a backup .zip. A safety copy of the current data is saved first; files with the same names are replaced; saved API keys are kept."""
    _local_only(request)
    up = store.DATA / "backups" / "tmp" / f"upload-{backup.stamp()}.zip"
    up.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(up, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        if not zipfile.is_zipfile(up):
            raise HTTPException(400, "Could not read that file as a backup.")
        return await _restore_from(up)
    finally:
        up.unlink(missing_ok=True)


def _saved_backup(name: str, folder: str = "") -> Path:
    cfg = store.load_config()
    if folder:
        cfg = {**cfg, "backup_dir": folder}
    try:
        return backup.saved_path(cfg, name)
    except KeyError:
        raise HTTPException(404, "That backup is no longer in the backup folder.")


@app.post("/api/backup/saved/{name}/restore")
async def backup_restore_saved(name: str, request: Request, folder: str = ""):
    """Restore one of the backups listed from the backup folder (or from `folder`, a backup folder found with /api/backup/find)."""
    _local_only(request)
    return await _restore_from(_saved_backup(name, folder))


@app.get("/api/backup/find")
def backup_find(request: Request, folder: str):
    """Look for backups from a folder the player typed: the folder itself, an old app folder (its data/backups/full), or a folder a little below it.
    Nothing is changed: the backup folder setting stays as it is."""
    _local_only(request)
    found = backup.find_dir(folder)
    if not found:
        return {"dir": "", "backups": []}
    return {"dir": str(found), "backups": backup.list_backups({**store.load_config(), "backup_dir": str(found)})}


@app.get("/api/backup/saved/{name}/check")
def backup_check_saved(name: str, request: Request):
    """Is this saved backup complete? (Asked before a download starts, so a problem is shown as a message, not saved as a file.)"""
    _local_only(request)
    return {"problem": backup.quick_check(_saved_backup(name))}


@app.get("/api/backup/saved/{name}/download")
async def backup_download_saved(name: str, request: Request):
    """One of the backups in the folder as a complete .zip."""
    _local_only(request)
    path = _saved_backup(name)
    if path.suffix == ".zip":
        return FileResponse(path, media_type="application/zip", filename=path.name)
    tmp = store.DATA / "backups" / "tmp" / f"{path.stem}-{uuid.uuid4().hex[:6]}.zip"
    try:
        await asyncio.to_thread(backup.export_zip, path, tmp)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except OSError:
        raise HTTPException(400, "Could not make the .zip. Check the free disk space.")
    return FileResponse(tmp, media_type="application/zip", filename=f"{path.stem}.zip", background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)))


class TargetEndingIn(BaseModel):
    index: int = -1


@app.put("/api/stories/{sid}/target-ending")
def set_target_ending(sid: str, body: TargetEndingIn):
    """Ask the story to work toward one of the author's endings (-1 = none)."""
    s = _story(sid)
    s["target_ending"] = body.index if 0 <= body.index < len(s.get("endings") or []) else -1
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/backdrop-image")
async def upload_backdrop(sid: str, request: Request):
    """Use your own picture as this story's backdrop (raw image body)."""
    s = _story(sid)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    folder = store.PORTRAITS / sid
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("backdrop.*"):
        old.unlink()
    (folder / f"backdrop.{ext}").write_bytes(data)
    s["backdrop"] = {"url": f"/portraits/{sid}/backdrop.{ext}?v={int(time.time())}", "source": "upload"}
    store.save_story(s)
    return s


# ---------------- AI help while creating a story (nothing is saved) ----------------
SUGGEST_SYSTEMS = {
    "cast": ("From a story prompt, list the named recurring characters (at most 8) a player will meet. Reply with ONLY JSON: "
             '[{"name": "...", "appearance": "visual description for an image generator: age, gender, hair, eyes, build, clothing (safe for work)", '
             '"bio": "2 or 3 sentences: role, history, relationships", "personality": "a short comma-separated list of traits and speech habits"}]. '
             "Use what the prompt states; invent only what is needed to fill gaps, in keeping with its tone."),
    "prologue": ("Write the PROLOGUE for a story: the events that lead up to where it begins (150 to 300 words, past tense, in the story's prose style). "
                 "Establish the situation and key relationships without resolving anything and without deciding what the player's character does. Output only the text."),
    "opening": ("Write the OPENING SCENE for a story (250 to 450 words, in the story's prose style and voice). Start in the moment the story begins and end at a point "
                "where the player must decide what to do. Never decide the player's character's actions, words or feelings. Write only the narrative: no status panels or tags. Output only the text."),
    "opening_options": ("Write 3 or 4 suggested FIRST MOVES for the player, first person, ready to send: each *a short action or beat in italics* then 'a spoken line' in single quotes where fitting. "
                        'Make them clearly different in approach. Reply with ONLY a JSON array of strings.'),
    "endings": ('Suggest 4 possible ENDINGS for this story (for example a triumphant one, a tragic one, a bittersweet one, a surprising one). Each should follow from the premise and characters. '
                'Reply with ONLY JSON: [{"title": "short name", "text": "2 or 3 sentences describing how it ends"}].'),
    "description": "Write a 1 to 2 sentence blurb (under 40 words) for a story's menu card: setting, premise and tone, present tense, no spoilers. Output only the blurb.",
}


# The points small local models get wrong most often, added to the instruction only for them
SUGGEST_LOCAL = {
    "opening_options": ' Write every one as the player, with "I" and "my", never "you". Example: ["*I set my bag on the counter.* \'I am told you buy old maps.\'"]',
    "opening": " Never write picture tags or square brackets.",
    "prologue": " Never write picture tags or square brackets.",
    "sidebar": ("\nOne more rule: a chars field is a kind of value EVERY character has, such as chars.trust or chars.mood. Never make a field for one person or one group by name. "
                "If the story cares how people feel about the player, one chars slider (trust or affection) covers all of them. Amounts such as money, XP or level are kind number."),
}


class SuggestIn(BaseModel):
    kind: str
    title: str = ""
    base_prompt: str = ""
    opening: str = ""
    prologue: str = ""
    cast: list[dict] = []
    provider: str | None = None
    model: str | None = None
    character: dict = {}     # kind "character": the card being made up (name, appearance, personality, bio); its empty boxes are filled
    idea: str = ""


@app.post("/api/suggest")
async def suggest(body: SuggestIn):
    """The AI drafts one part of a story from the prompt (for the story creator). Nothing is saved; the player edits what they like."""
    cfg = store.load_config()
    if not body.base_prompt.strip():
        raise HTTPException(400, "Write the story prompt first.")
    prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, None, "recaps", "story creation help")
    usage.set_ctx(None, "story creation help")
    local = prov.get("type") == "ollama"
    ctx = f"Title: {body.title}\n\nSTORY PROMPT:\n{_plain_prompt(prov, body.base_prompt)[:9000]}"
    if body.cast:
        ctx += "\n\nCHARACTERS:\n" + "\n".join(f"- {c.get('name', '')}: {c.get('appearance', '')} {c.get('personality', '')}" for c in body.cast[:12])
    if body.prologue.strip():
        ctx += f"\n\nPROLOGUE:\n{body.prologue[:3000]}"
    if body.opening.strip():
        ctx += f"\n\nOPENING SCENE:\n{body.opening[:3500]}"
    if body.kind == "sidebar":
        out = await providers.complete(prov, model, tracker.SCHEMA_SYSTEM + (SUGGEST_LOCAL["sidebar"] if local else ""), [{"role": "user", "content": ctx}], temperature=0.3, max_tokens=900,
                                       num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        schema = tracker.clean_schema(_json_in(out))
        if local:                 # a field named after one character would show up on everyone's row
            people = {w.lower() for c in body.cast for w in str(c.get("name") or "").split() if len(w) > 2}
            schema = [f for f in schema if not (f["id"].startswith("chars.") and (set(re.findall(r"[a-z]+", f["label"].lower())) & people
                      or re.search(rf"\b{re.escape(f['label'].split()[0])}\b", body.base_prompt) and f["id"].split(".", 1)[1] == f["label"].split()[0].lower() and len(f["label"].split()) > 1))]
        if not schema:
            raise HTTPException(502, "The AI didn't return usable fields. Try again.")
        return {"result": schema}
    if body.kind == "character":       # make up one premade character's empty boxes
        ch = body.character or {}
        cur = {k: " ".join(str(ch.get(k) or "").split())[:1500] for k in INVENT_FIELDS}
        others = [str(c.get("name") or "").strip() for c in body.cast if str(c.get("name") or "").strip() and str(c.get("name")).strip().lower() != cur["name"].lower()]
        world = "\n\n".join(x for x in (body.title.strip(), body.base_prompt.strip()) if x)
        return {"result": await _invent(cfg, None, world, cur, " ".join(body.idea.split())[:300], "", others, "story creation help", (prov, model))}
    system = SUGGEST_SYSTEMS.get(body.kind)
    if not system:
        raise HTTPException(400, "Unknown kind")
    if local:
        system += SUGGEST_LOCAL.get(body.kind, "")
    long = body.kind in ("prologue", "opening")
    out = await providers.complete(prov, model, system, [{"role": "user", "content": ctx}], temperature=0.8 if long else 0.6, max_tokens=1600 if long else 1400,
                                   num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    if body.kind in ("cast", "opening_options", "endings"):
        data = _json_in(out)
        if not isinstance(data, list) or not data:
            raise HTTPException(502, "The AI didn't return a usable list. Try again.")
        return {"result": data}
    if local and long:
        out = re.sub(r"!\[[^\]\n]*\]\([^)\n]*\)\s*", "", out)
    if local and body.kind == "description":        # a blurb only: no heading, no status line
        out = "\n".join(ln for ln in out.split("\n") if not re.match(r"\s*(#{1,4} |`[^`]*`\s*$)", ln)) or out
    return {"result": out.strip().strip('"') if not long else out.strip()}


# ---------------- spending limit ----------------
def _budget_status(cfg: dict) -> dict:
    day0, month0 = usage.period_starts()
    out = {"action": cfg.get("budget_action", "warn"), "state": "ok"}
    for key, since in (("daily", day0), ("monthly", month0)):
        limit = float(cfg.get(f"budget_{key}") or 0)
        spent = usage.spend(cfg, since) if limit > 0 or key == "daily" else 0.0
        pct = round(100 * spent / limit) if limit > 0 else None
        out[key] = {"limit": limit, "spent": round(spent, 4), "pct": pct}
        if limit > 0:
            if spent >= limit:
                out["state"] = "over"
            elif pct >= 80 and out["state"] != "over":
                out["state"] = "warn"
    return out


def _budget_block(cfg: dict, prov: dict) -> str | None:
    """A message if a spending limit stops this paid call (local models are free and never blocked)."""
    if prov["type"] == "ollama" or cfg.get("budget_action") != "stop":
        return None
    b = _budget_status(cfg)
    for key, label in (("daily", "today's"), ("monthly", "this month's")):
        if b[key]["limit"] > 0 and b[key]["spent"] >= b[key]["limit"]:
            return f"BUDGET: You have reached {label} spending limit (${b[key]['spent']:.2f} of ${b[key]['limit']:.2f}, estimated). Raise it under 💲 Usage or Settings, or send anyway."
    return None


@app.get("/api/budget")
def budget():
    return _budget_status(store.load_config())


# ---------------- scene backdrop: a generated picture for the sides of the screen ----------------
def _scenery_direction(direction: str) -> str:
    """The story's art style without the parts that are about people: a style written for character pictures ("portrait photography, natural skin texture")
    would otherwise turn a backdrop into a portrait, especially on models like FLUX that do not use a negative prompt."""
    d = re.sub(r"\bportraits?\b\s*(photography)?", lambda m: "photography" if m.group(1) else "", direction or "", flags=re.I)
    parts = [x.strip() for x in d.split(",")]
    return ", ".join(x for x in parts if x and not re.search(r"\b(skin|face|faces|facial|headshot|close-?up|selfie|people|person|human|eyes)\b", x, re.I))


def _backdrop_prompt(art: dict, text: str, tags: bool) -> str:
    """The prompt for an environment-only picture (backdrops, places, locations): scenery style + the description + an explicit 'nobody in it'."""
    direction = _scenery_direction(art.get("direction") or "")
    if tags:
        return ", ".join(x for x in (direction, text, "no humans, scenery, wide shot, detailed background") if x)
    return "\n\n".join(x for x in (images.plain(direction), text, "An empty scene with no people, no characters and no faces. Wide establishing shot.", images.SAFE_LINE) if x)


BACKDROP_SYSTEM = ("You write one prompt for an image generator: a wide BACKGROUND picture of a place, to sit behind a story's text. Show the environment only: "
                   "no people, no characters, no faces, no text, no logos. Atmospheric, with depth, a calm composition that works when darkened. Safe for work. ")


class BackdropIn(BaseModel):
    source: str = "setting"     # "setting" = the story's world, "scene" = where the latest reply takes place


@app.post("/api/stories/{sid}/backdrop/generate")
async def generate_backdrop(sid: str, body: BackdropIn):
    """Draw a static backdrop from the story's setting or its latest scene. Shown on the sides of the screen if the player turns that on."""
    s, cfg = _story(sid), store.load_config()
    prov = _bg_provider(cfg, s)
    art = await _art_with_setting(s, cfg)
    rprov, rmodel = _role(cfg, s, "recaps", "backdrop picture")
    basis = f"Story: {s['title']}\nThe story's world: {art.get('setting') or s['base_prompt'][:1500]}"
    if body.source == "scene":
        last = next((t["text"] for t in reversed(s["turns"]) if t["role"] == "assistant"), "")
        if last:
            basis += "\n\nThe latest scene (show the PLACE where it happens):\n" + _clean_for_scene(last)[-3500:]
    tags = _wants_tags(prov)
    system = BACKDROP_SYSTEM + ("Reply with ONE line of comma-separated lowercase Danbooru-style tags starting with: no humans, scenery, ... then place, time of day, weather, lighting, mood, framing (wide shot)."
                                if tags else "Reply with 2 or 3 descriptive sentences. Output only the prompt.")
    text = (await providers.complete(rprov, rmodel, system, [{"role": "user", "content": basis}], temperature=0.7, max_tokens=300,
                                     num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip().strip('"')
    prompt = _backdrop_prompt(art, text, tags)
    negative = ", ".join(x for x in (art.get("negative", ""), "person, people, character, face, text, watermark") if x)
    async with _image_lock:
        try:
            data, ext = await images.generate(prov, prompt, negative, "landscape")
        except images.ImageError as e:
            raise HTTPException(502, str(e))
    folder = store.PORTRAITS / sid
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("backdrop.*"):
        old.unlink()
    (folder / f"backdrop.{ext}").write_bytes(data)
    s = _story(sid)
    s["backdrop"] = {"url": f"/portraits/{sid}/backdrop.{ext}?v={int(time.time())}", "source": body.source}
    store.save_story(s)
    return s


# ---------------- places: static pictures of rooms and locations the story returns to often ----------------
PLACE_SYSTEM = ("You write one prompt for an image generator: a wide establishing picture of ONE specific place in a story, used again and again whenever the story "
                "returns there. Show the environment only: no people, no characters, no faces, no text, no logos. Distinctive, with depth and believable detail "
                "from the place's description. Safe for work. ")


def _place_key(name: str) -> str:
    return " ".join((name or "").lower().split())


@app.get("/api/stories/{sid}/places")
def get_places(sid: str):
    return {"places": _story(sid).get("places", [])}


class PlaceIn(BaseModel):
    name: str
    description: str = ""


class PlacesIn(BaseModel):
    places: list[PlaceIn]


@app.put("/api/stories/{sid}/places")
def update_places(sid: str, body: PlacesIn):
    """Replace the list of places (names and descriptions). A place that keeps its name keeps its picture; removed places lose theirs."""
    s = _story(sid)
    old = {_place_key(p["name"]): p for p in s.get("places", [])}
    new, seen = [], set()
    for p in body.places:
        name = " ".join(p.name.split())[:60]
        k = _place_key(name)
        if not name or k in seen:
            continue
        seen.add(k)
        new.append({"name": name, "description": p.description.strip()[:500], "url": (old.get(k) or {}).get("url", "")})
    for k, p in old.items():
        if k not in seen:
            for f in (store.PORTRAITS / sid / "places").glob(f"{_slug(p['name'])}.*"):
                f.unlink(missing_ok=True)
    s["places"] = new
    store.save_story(s)
    return s


class PlaceCandIn(BaseModel):
    name: str
    count: int = 4
    fresh: bool = True


@app.post("/api/stories/{sid}/places/candidates")
async def place_candidates(sid: str, body: PlaceCandIn):
    """Draw several candidate pictures (default 4) of a place from its description (environment only). Nothing changes until .../places/choose."""
    s, cfg = _story(sid), store.load_config()
    place = next((p for p in s.get("places", []) if _place_key(p["name"]) == _place_key(body.name)), None)
    if not place:
        raise HTTPException(404, "Unknown place. Save the place first.")
    if not (place.get("description") or "").strip():
        raise HTTPException(400, "Describe the place first (what it looks like).")
    prov = _bg_provider(cfg, s)
    count = max(1, min(int(body.count), 8))
    job = _new_job("place", sid, count)
    job["result"] = {"candidates": [], "name": place["name"]}
    folder = store.PORTRAITS / sid / "_place_candidates" / _slug(place["name"])

    async def work(j: dict) -> None:
        st = _story(sid)
        j["current"] = "Writing the picture prompt…"
        art = await _art_with_setting(st, cfg)
        rprov, rmodel = _role(cfg, st, "recaps", "place picture")
        tags = _wants_tags(prov)
        system = PLACE_SYSTEM + ("Reply with ONE line of comma-separated lowercase Danbooru-style tags starting with: no humans, scenery, ... then the place, its notable features, "
                                 "lighting, mood, framing (wide shot)." if tags else "Reply with 2 or 3 descriptive sentences. Output only the prompt.")
        basis = f"Story: {st['title']}\nThe story's world: {art.get('setting') or st['base_prompt'][:1200]}\n\nThe place: {place['name']}. {place['description']}"
        text = (await providers.complete(rprov, rmodel, system, [{"role": "user", "content": basis}], temperature=0.7, max_tokens=300,
                                         num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip().strip('"')
        prompt = _backdrop_prompt(art, text, tags)
        negative = ", ".join(x for x in (art.get("negative", ""), "person, people, character, face, text, watermark") if x)
        if body.fresh:
            shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            j["current"] = f"Drawing option {i + 1} of {count}…"
            try:
                data, ext = await images.generate(prov, prompt, negative, "landscape")
            except images.ImageError as e:
                raise HTTPException(502, str(e))
            f = folder / f"cand-{int(time.time() * 1000)}-{i}.{ext}"
            f.write_bytes(data)
            j["result"]["candidates"].append(f"/portraits/{sid}/_place_candidates/{_slug(place['name'])}/{f.name}")
            j["done"] = i + 1

    asyncio.create_task(_run_job(job, work))
    return {"job": job["id"]}


class PlaceChooseIn(BaseModel):
    name: str
    url: str


@app.post("/api/stories/{sid}/places/choose")
def choose_place_picture(sid: str, body: PlaceChooseIn):
    """Use one of the drawn options as this place's picture and discard the rest."""
    s = _story(sid)
    place = next((p for p in s.get("places", []) if _place_key(p["name"]) == _place_key(body.name)), None)
    if not place:
        raise HTTPException(404, "Unknown place")
    key = _slug(place["name"])
    if not body.url.split("?")[0].startswith(f"/portraits/{sid}/_place_candidates/{key}/"):
        raise HTTPException(404, "That is not one of this place's options")
    f = _portrait_file(body.url)
    if not f:
        raise HTTPException(404, "That option is gone. Draw new ones.")
    data = f.read_bytes()
    ext = images.sniff(data)[0]
    folder = store.PORTRAITS / sid / "places"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob(f"{key}.*"):
        old.unlink(missing_ok=True)
    (folder / f"{key}.{ext}").write_bytes(data)
    place["url"] = f"/portraits/{sid}/places/{key}.{ext}?v={int(time.time())}"
    shutil.rmtree(store.PORTRAITS / sid / "_place_candidates" / key, ignore_errors=True)
    store.save_story(s)
    _auto_animate(sid, place["url"], replace=True)
    return s


@app.post("/api/stories/{sid}/places/{key}/picture")
async def upload_place_picture(sid: str, key: str, request: Request):
    """Use your own picture for a place (raw image body)."""
    s = _story(sid)
    place = next((p for p in s.get("places", []) if _place_key(p["name"]) == _place_key(key)), None)
    if not place:
        raise HTTPException(404, "Unknown place")
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    folder = store.PORTRAITS / sid / "places"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob(f"{_slug(place['name'])}.*"):
        old.unlink(missing_ok=True)
    (folder / f"{_slug(place['name'])}.{ext}").write_bytes(data)
    place["url"] = f"/portraits/{sid}/places/{_slug(place['name'])}.{ext}?v={int(time.time())}"
    store.save_story(s)
    return s


# ---------------- automatic backdrop: the helper model says where the scene is, and the screen background follows ----------------
_bg_tasks: dict[str, asyncio.Task] = {}

AUTO_BG_SYSTEM = ("You pick the background picture for a story scene. Reply with ONLY JSON: "
                  '{"where": "...", "new": false, "look": "..."}. "where" is the name of the location where the LATEST reply takes place. If it is one of the '
                  'known locations, give that name exactly as listed and "new": false. If it is a different place, give a short name (2 to 4 words, for example "Mess hall '
                  'at night") and "new": true, and "look": one sentence describing that place visually (the environment only, no people, no names). If the characters '
                  "stay where they were, or you cannot tell, reply with the current location's name and \"new\": false. This is a fiction-writing tool; just report the place.")
AUTO_BG_MOMENT = (' Also add "moment" and "moment_look". "moment" is "" almost always. Only when the latest reply is a visually dramatic moment that changes how that place '
                  'looks (an alarm, fire, power failure, launch, battle, storm, a surge of light or energy), give a short label of 1 to 3 words (for example "alarm"), and '
                  '"moment_look": one sentence on how the place looks during it (lighting, atmosphere, damage; the environment only, no people). When that moment has ended, '
                  'or nothing dramatic is happening, "moment" is "".')


_MOVE_CUES = re.compile(r"\b(walk|walks|walked|head|heads|headed|heading|enter|enters|entered|arriv\w*|step|steps|stepped|leave|leaves|left|leaving|go|goes|went|going|run|runs|ran|"
                        r"dash\w*|follow\w*|door|doors|corridor|hall|hallway|elevator|lift|outside|inside|exit\w*|cross\w*|climb\w*|descend\w*|ride|rode|drive|drove|"
                        r"fly|flew|land\w*|board\w*|return\w*|later|morning|evening|night|dawn|dusk|next day|hours? later|meanwhile)\b", re.IGNORECASE)
_DRAMA_CUES = re.compile(r"\b(alarm\w*|siren\w*|klaxon|fire|flames?|smoke|explo\w*|blast\w*|power|blackout|dark(ness)?|launch\w*|storm|attack\w*|battle|surge|crash\w*|alert|breach\w*|emergency|"
                         r"collaps\w*|shatter\w*|sparks?|flash\w*|glow\w*|energy|quake|tremor)\b", re.IGNORECASE)


def _bg_quiet(text: str, known: list[str], cur_base: str, has_current: bool, dynamic: bool) -> bool:
    """Free check before the background helper: True when the reply names no other known location, shows no sign of moving or of a new time of day, and (with
    dramatic-moment backgrounds on) no sign of drama, so the scene is surely still where it was. Anything unclear goes to the helper."""
    if not (has_current and cur_base):
        return False
    low = _clean_for_scene(text)
    for name in known:
        if _bg_key(name) != _bg_key(cur_base) and re.search(rf"\b{re.escape(name)}\b", low, re.IGNORECASE):
            return False
    if _MOVE_CUES.search(low):
        return False
    return not (dynamic and _DRAMA_CUES.search(low))


def _bg_key(name: str) -> str:
    return " ".join((name or "").lower().split())


def _set_backdrop(sid: str, url: str, name: str, source: str, base: str = "", moment: str = "", cache: dict | None = None) -> None:
    s = _story(sid)
    s["backdrop"] = {"url": url, "name": name, "source": source, "base": base or name, "moment": moment}
    if cache:
        s.setdefault("backdrops", {})[_bg_key(name)] = cache
    store.save_story(s)


def _free_place(s: dict, last: str, places: dict, cache: dict) -> str:
    """The key of a known location this reply is set in, found without an AI: a place tag, else the Place tracker's value, else the one known place named in the reply's
    opening words. "" when unsure (then the helper model is asked)."""
    usable = lambda k: k in places or (k in cache and not cache[k].get("moment") and cache[k].get("url"))
    for t in reversed(re.findall(r"!\[\]\(place:([^)\n]+)\)", last)):
        if usable(_bg_key(t.strip())):
            return _bg_key(t.strip())
    tr = s.get("tracker") or {}
    for f in tracker.active_fields(s):
        if f["label"].strip().lower() in ("place", "location", "where", "setting") and f["id"].split(".")[0] in ("scene", "me"):
            val = (tr.get(f["id"].split(".")[0]) or {}).get(f["id"].split(".")[1])
            if val:
                k = _bg_key(str(val))
                if usable(k):
                    return k
                hits = [x for x in list(places) + list(cache) if usable(x) and (x in k or k in x)]
                if len(set(hits)) == 1:
                    return hits[0]
    head = _clean_for_scene(last)[:300].lower()
    hits = {k for k in list(places) + list(cache) if usable(k) and k and re.search(r"\b" + re.escape(k) + r"\b", head)}
    return next(iter(hits)) if len(hits) == 1 else ""


async def _auto_backdrop(sid: str) -> None:
    """After a reply (opt-in art.auto_backdrop, and only while the screen backdrop is shown): the helper model reads the reply and says where it takes place.
    A fixed Places picture or an earlier drawn backdrop for that location is used as it is; a new location gets a fresh one from the backdrop maker. With
    art.dynamic_backdrop, a dramatic moment (alarm, fire, battle...) gets its own variant of the place, and the plain picture returns afterwards.
    Failures are silent: it is decoration, not part of the turn."""
    try:
        s, cfg = _story(sid), store.load_config()
        art = s.get("art") or {}
        if not (art.get("auto_backdrop") and cfg.get("ui_backdrop")):
            return
        dynamic = bool(art.get("dynamic_backdrop"))
        last = next((prompting.split_scene(prompting.split_state(t["text"])[0])[0] for t in reversed(s["turns"]) if t["role"] == "assistant"), "")
        if not last.strip():
            return
        places = {_bg_key(p["name"]): p for p in s.get("places", []) if p.get("url")}
        cache = s.get("backdrops") or {}
        known = sorted({p["name"] for p in places.values()} | {v.get("base") or v["name"] for v in cache.values()})
        cur = s.get("backdrop") or {}
        cur_base, cur_moment = cur.get("base") or cur.get("name", ""), cur.get("moment", "")
        if _bg_quiet(last, known, cur_base, bool(cur.get("url")), dynamic):
            return                     # nothing in the reply suggests a move or a dramatic moment: no model call
        if not dynamic and (fk := _free_place(s, last, places, cache)):          # a place tag, the Place tracker or the opening words name a known location: no model call
            if fk in places:
                fname, furl, fsrc = places[fk]["name"], places[fk]["url"], "place"
            else:
                fname, furl, fsrc = cache[fk]["name"], cache[fk]["url"], "auto"
            if not (_bg_key(cur_base) == _bg_key(fname) and not cur_moment and cur.get("url")):
                _set_backdrop(sid, furl, fname, fsrc, base=fname)
            return
        prov, model = _role(cfg, s, "small", "background")
        ask = ("Known locations: " + (", ".join(known) or "none") + f"\nCurrent location: {cur_base or 'none yet'}"
               + (f" (currently showing the moment: {cur_moment})" if cur_moment else "") + "\n\nLATEST REPLY:\n" + _clean_for_scene(last)[-3500:])
        out = await providers.complete(prov, model, AUTO_BG_SYSTEM + (AUTO_BG_MOMENT if dynamic else ""), [{"role": "user", "content": ask}], temperature=0.2, max_tokens=350,
                                       num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        j = _json_in(out)
        if not isinstance(j, dict):
            return
        where = " ".join(str(j.get("where", "")).split())[:60] or cur_base
        moment = " ".join(str(j.get("moment", "")).split())[:30] if dynamic else ""
        moment_look = str(j.get("moment_look", "")).strip()[:300]
        if not where:
            return
        k = _bg_key(where)
        # the plain picture of this location (a Places picture, or one drawn earlier)
        if k in places:
            base_name, base_url, base_look = places[k]["name"], places[k]["url"], places[k].get("description", "")
        elif k in cache and not cache[k].get("moment"):
            base_name, base_url, base_look = cache[k]["name"], cache[k]["url"], cache[k].get("look", "")
        elif j.get("new") and str(j.get("look", "")).strip():
            base_look = str(j["look"]).strip()[:400]
            if k == _bg_key(cur_base) and cur.get("url") and not cur_moment:
                return
            await _draw_location_backdrop(sid, cfg, where, base_look, base=where, show=not moment)
            base_name, base_url = where, (_story(sid).get("backdrops") or {}).get(k, {}).get("url", "")
            if not base_url:
                return
        else:
            return
        if moment and moment_look:
            vname = f"{base_name} — {moment}"
            vk = _bg_key(vname)
            if _bg_key(cur.get("name", "")) == vk:
                return
            hit = (_story(sid).get("backdrops") or {}).get(vk)
            if hit:
                _set_backdrop(sid, hit["url"], hit["name"], "auto", base=base_name, moment=moment)
            else:
                await _draw_location_backdrop(sid, cfg, vname, f"{base_look} During this moment: {moment_look}", base=base_name, moment=moment)
        elif not (_bg_key(cur_base) == _bg_key(base_name) and not cur_moment and cur.get("url")):
            _set_backdrop(sid, base_url, base_name, "place" if k in places else "auto", base=base_name)
    except Exception:
        pass


async def _draw_location_backdrop(sid: str, cfg: dict, name: str, look: str, base: str = "", moment: str = "", show: bool = True) -> None:
    """Draw a backdrop for a location (or a dramatic-moment variant of one) with the backdrop maker, keep it for the next visit, and (show) make it the background."""
    s = _story(sid)
    prov = _bg_provider(cfg, s)
    art = await _art_with_setting(s, cfg)
    rprov, rmodel = _role(cfg, s, "recaps", "background picture")
    tags = _wants_tags(prov)
    system = BACKDROP_SYSTEM + ("Reply with ONE line of comma-separated lowercase Danbooru-style tags starting with: no humans, scenery, ... then place, time of day, lighting, mood, framing (wide shot)."
                                if tags else "Reply with 2 or 3 descriptive sentences. Output only the prompt.")
    basis = f"Story: {s['title']}\nThe story's world: {art.get('setting') or s['base_prompt'][:1200]}\n\nThe place: {name}. {look}"
    text = (await providers.complete(rprov, rmodel, system, [{"role": "user", "content": basis}], temperature=0.7, max_tokens=300,
                                     num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip().strip('"')
    prompt = _backdrop_prompt(art, text, tags)
    negative = ", ".join(x for x in (art.get("negative", ""), "person, people, character, face, text, watermark") if x)
    async with _image_lock:
        data, ext = await images.generate(prov, prompt, negative, "landscape")
    folder = store.PORTRAITS / sid / "backdrops"
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / f"{_slug(name)}.{ext}"
    f.write_bytes(data)
    url = f"/portraits/{sid}/backdrops/{f.name}?v={int(time.time())}"
    entry = {"name": name, "url": url, "look": look[:400], "base": base or name, "moment": moment}
    if show:
        _set_backdrop(sid, url, name, "auto", base=base or name, moment=moment, cache=entry)
    else:                                   # drawn for later (the moment variant is shown instead): just keep it
        st = _story(sid)
        st.setdefault("backdrops", {})[_bg_key(name)] = entry
        store.save_story(st)


def _start_auto_backdrop(sid: str) -> None:
    t = _bg_tasks.get(sid)
    if t and not t.done():
        return     # still working on the last one; the next reply tries again
    _bg_tasks[sid] = asyncio.create_task(_auto_backdrop(sid))


@app.get("/api/stories/{sid}/backdrop")
async def get_backdrop(sid: str, wait: bool = False):
    """The story's current backdrop. wait=true lets a background "where is the scene" job finish first (up to about a minute and a half)."""
    t = _bg_tasks.get(sid)
    if wait and t and not t.done():
        try:
            await asyncio.wait_for(asyncio.shield(t), timeout=90)
        except Exception:
            pass
    return {"backdrop": _story(sid).get("backdrop") or {}, "busy": bool(t and not t.done())}


# ---------------- "right now" card: who the player is talking to, their mood and what they are wearing ----------------
_now_tasks: dict[str, asyncio.Task] = {}
_PORTRAIT_TAG = re.compile(r"!\[\]\(portrait:([^)/]+)/([^)]+)\)")

NOW_SYSTEM = ("You keep a small 'right now' card for a story's side panel. Reply with ONLY JSON: "
              '{"name": "...", "mood": "...", "doing": "...", "wearing": "..."}. "name": the one character the player character is mainly interacting with at the end of the LATEST '
              "reply (never the player character), exactly as written in the known list; \"\" if nobody. \"mood\": that character's feeling right now in 1 to 2 lowercase words "
              "(use the hint if one is given and it fits). \"doing\": what that character is physically doing at the end of the reply, as a short phrase about their pose, hands or gesture (for example \"hiding one hand behind her back\" or \"leaning on the table, arms crossed\"). \"wearing\": what that character is wearing now, in a short phrase (for example \"travel cloak over a linen shirt\"), "
              "taken from the text; if the text does not mention their clothing, keep the previous clothing if it was for the same character, otherwise give the most "
              "plausible outfit from the story. Visual facts only. This is a fiction-writing tool; just report what the text says.")


async def _update_now(sid: str) -> None:
    """After a reply (opt-in art.now_card): work out who the player is talking to, their mood and clothing. The mood comes from the narrator's own portrait tag when
    there is one; the helper model fills in the clothing. Failures are silent: it is decoration, not part of the turn."""
    try:
        s, cfg = _story(sid), store.load_config()
        if not (s.get("art") or {}).get("now_card"):
            return
        last = next((t["text"] for t in reversed(s["turns"]) if t["role"] == "assistant"), "")
        if not last.strip():
            return
        player = prompting.player_name(s).lower()
        cast = {c["name"].lower(): c["name"] for c in s.get("cast", []) if not c.get("player") and c["name"].lower() != player}
        def canon(n: str) -> str:
            n = n.strip().lower()
            return cast.get(n) or next((v for k, v in cast.items() if k.split()[0] == n.split()[0]), "") if n else ""
        tags = [(canon(a), b.split("@")[0].strip()) for a, b in _PORTRAIT_TAG.findall(last)]
        tags = [(n, m) for n, m in tags if n]
        if (s.get("art") or {}).get("now_free") or _local_on(cfg, _role(cfg, s, "small")[0]):          # tags only: who and their mood come from the narrator's own portrait tags, with no AI call
            if tags:
                s2 = _story(sid)
                old_now = s2.get("now") or {}
                same = old_now.get("name") == tags[-1][0]
                s2["now"] = {"name": tags[-1][0], "mood": tags[-1][1].lower().strip()[:30], "doing": old_now.get("doing", "") if same else "", "wearing": old_now.get("wearing", "") if same else "",
                             "turn": len(s2["turns"]), **{k: old_now[k] for k in ("image", "image_key") if old_now.get(k)}}
                store.save_story(s2)
            elif _local_on(cfg, _role(cfg, s, "small")[0]):      # no portrait tag: read the mood from the words around a character's name
                best = None
                for c in s.get("cast", []):
                    if c.get("player") or c["name"].lower() == player or not c.get("moods"):
                        continue
                    n = len(re.findall(rf"\b{re.escape(c['name'].split()[0])}\b", last, re.I))
                    if n and (best is None or n > best[0]):
                        best = (n, c)
                if best:
                    mood = localfix.guess_mood(last, best[1]["name"], list(best[1]["moods"]))
                    s2 = _story(sid)
                    old_now = s2.get("now") or {}
                    same = old_now.get("name") == best[1]["name"]
                    s2["now"] = {"name": best[1]["name"], "mood": mood, "doing": old_now.get("doing", "") if same else "", "wearing": old_now.get("wearing", "") if same else "",
                                 "turn": len(s2["turns"]), **{k: old_now[k] for k in ("image", "image_key") if old_now.get(k)}}
                    store.save_story(s2)
            return
        hint = f"Hint from the narrator's portrait tags (the last one is the latest): {tags[-1][0]} looks {tags[-1][1]}." if tags else ""
        prev = s.get("now") or {}
        prov, model = _role(cfg, s, "small", "side panel card")
        ask = ("Known characters: " + ", ".join(sorted(cast.values())) + ("\n" + hint if hint else "")
               + (f"\nPrevious card: {prev.get('name')} wearing {prev.get('wearing')}" if prev.get("name") else "") + "\n\nLATEST REPLY:\n" + _clean_for_scene(last)[-3500:])
        out = await providers.complete(prov, model, NOW_SYSTEM, [{"role": "user", "content": ask}], temperature=0.2, max_tokens=200,
                                       num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        j = _json_in(out)
        if not isinstance(j, dict):
            return
        name = " ".join(str(j.get("name", "")).split())
        real = canon(name) or (tags[-1][0] if tags else "")
        own = [m for n, m in tags if n == real]       # the narrator's own mood tag for that character wins over the helper's guess
        mood = own[-1].lower() if own else " ".join(str(j.get("mood", "")).lower().split())[:30]
        s2 = _story(sid)
        old = s2.get("now") or {}
        s2["now"] = {"name": real, "mood": mood, "doing": " ".join(str(j.get("doing", "")).split())[:140] if real else "", "wearing": " ".join(str(j.get("wearing", "")).split())[:120] if real else "", "turn": len(s2["turns"])}
        for k in ("image", "image_key"):           # the last picture stays until a new one is drawn
            if old.get(k):
                s2["now"][k] = old[k]
        key = _now_key(s2["now"])
        live = (s2.get("art") or {}).get("now_pic") == "live"
        if live and key and key != old.get("image_key") and old.get("image_failed_key") != key:
            s2["now"]["drawing"] = True
        store.save_story(s2)
        if s2["now"].get("drawing"):
            asyncio.create_task(_draw_now(sid, key))
    except Exception:
        pass


def _now_key(now: dict) -> str:
    """What the 'right now' picture shows: who, doing what, wearing what (the mood alone does not redraw it)."""
    if not (now.get("name") and (now.get("doing") or now.get("wearing"))):
        return ""
    return hashlib.sha1(f"{now['name']}|{now.get('doing', '').lower()}|{now.get('wearing', '').lower()}".encode()).hexdigest()[:12]


async def _draw_now(sid: str, key: str) -> None:
    """Draw the character on the 'right now' card doing what the card says and wearing what it says, with their saved portraits as the face reference.
    Runs in the background after the card's text is known; one picture at a time with everything else; failures leave the previous picture."""
    async with _image_lock:
        try:
            s, cfg = _story(sid), store.load_config()
            now = s.get("now") or {}
            if _now_key(now) != key or not (s.get("art") or {}).get("now_card") or (s.get("art") or {}).get("now_pic") != "live":
                return               # the card moved on while this waited
            ch = next((c for c in s.get("cast", []) if c["name"] == now["name"]), None)
            if not ch:
                return
            prov = _maker_provider(cfg, s, ch)
            mood = (now.get("mood") or "").strip().lower()
            scene = " ".join(x for x in (f"{ch['name']} {now.get('doing', '')}".strip(), f"looking {mood}" if mood else "") if x)
            adult_now = _adult_moment(s, cfg, "now", scene + " " + now.get("wearing", ""))      # the Right now switch in Art → Style & options
            if adult_now and (ns := _nsfw_provider(cfg, s)):
                prov = ns
            elif adult_now:
                prov = _explicit_main(prov, s)      # no separate adult maker: the main one draws it, with the adult wording
            prov = _with_face_lora(_with_species_lora(prov, s, ch), ch)
            _model_ctx.set(prov.get("model", ""))
            body_refs = _now_body_refs(s, cfg, ch, now.get("wearing", ""), now.get("doing", ""))       # nude / undressing / lingerie: that picture, not "normal 1"
            refs = _load_refs(body_refs or _portrait_urls(ch, mood or None), int(cfg.get("image_max_refs", 3)), prov)
            art = _nsfw_art(await _art_with_setting(s, cfg), prov)
            if (sneg := _species_negative(s, [ch])):       # this species' own negative words
                art = {**art, "negative": ((art.get("negative") or "").rstrip(", ") + ", " + sneg).strip(", ")}
            where = ((s.get("backdrop") or {}).get("name") or "").strip()
            look = _full_appearance(s, ch)
            wearing = now.get("wearing", "").strip()
            if wearing:
                look = _body_look(look) or look      # the card says what they wear right now: their usual clothes and props (a jacket over the arm...) must not come back
            if _wants_tags(prov):
                prompt, negative = await _portrait_tag_prompt(s, cfg, art, {**ch, "appearance": f"{look}. Wearing {wearing}" if wearing else look},
                                                              mood or "normal", notes=f"{now.get('doing', '')}; wearing {wearing}".strip("; "))
            else:
                lines = [images.plain(art.get("direction") or "").strip(),
                         f"{ch['name']}, right now: {now.get('doing', '').strip() or 'standing'}." + (f" In {where}." if where else ""),
                         f"Who: {look}",
                         f"Clothing right now (this replaces any clothing in the description or the reference): {wearing}." if wearing else "",
                         f"Expression and body language: {mood}." if mood else "",
                         ("Reference images are attached: copy the face, hair and build only. The clothing, pose, action and background come from the text above. "
                          + images.STYLE_MATCH) if refs else "",
                         "One character, shown from the waist up or three-quarter length so the action and the clothing are visible.",
                         images.content_line(bool(s.get("nsfw")))]
                prompt, negative = "\n\n".join(x for x in lines if x), art.get("negative", "")
            if prov.get("nsfw_maker") or prov.get("_explicit_main"):
                prompt, negative = _add_nsfw_words(prompt, negative, prov, _nsfw_words(cfg, prov, s), s.get("art"))
            doing = f"{now.get('doing', '')} {wearing}"
            face_ref = _one_person_face_ref(s, cfg, prov, ch, prompt, bool(adult_now or body_refs), f"{scene} {wearing}", doing)
            data, ext = await images.generate({**prov, "_face_ref": face_ref} if face_ref else prov, prompt, negative, "portrait", refs)
            folder = store.PORTRAITS / sid / "now"
            folder.mkdir(parents=True, exist_ok=True)
            name = f"now-{int(time.time() * 1000)}.{ext}"
            (folder / name).write_bytes(data)
            s = _story(sid)
            n = s.get("now") or {}
            for f in folder.glob("now-*"):           # only the newest picture is kept
                if f.name != name and f"/{f.name}" not in json.dumps(n):
                    f.unlink(missing_ok=True)
            if _now_key(n) == key:
                n.update({"image": f"/portraits/{sid}/now/{name}", "image_key": key, "image_adult": bool(adult_now), "image_face_ref": bool(face_ref and face_ref["used"])})
            n.pop("drawing", None)
            s["now"] = n
            store.save_story(s)
            if n.get("image", "").endswith("/" + name):
                _auto_animate(sid, n["image"])
        except Exception as e:
            try:
                s = _story(sid)
                n = s.get("now") or {}
                n.pop("drawing", None)
                n["image_failed_key"] = key          # do not retry the same picture every turn
                n["image_error"] = (getattr(e, "detail", None) or str(e))[:200]
                s["now"] = n
                store.save_story(s)
            except Exception:
                pass


def _start_now(sid: str) -> None:
    t = _now_tasks.get(sid)
    if t and not t.done():
        return
    _now_tasks[sid] = asyncio.create_task(_update_now(sid))


@app.get("/api/stories/{sid}/now")
async def get_now(sid: str, wait: bool = False):
    """The side panel's 'right now' card. wait=true lets the background job for the latest reply finish first."""
    t = _now_tasks.get(sid)
    if wait and t and not t.done():
        try:
            await asyncio.wait_for(asyncio.shield(t), timeout=40)
        except Exception:
            pass
    return {"now": _story(sid).get("now") or {}}


@app.post("/api/stories/{sid}/now/redraw")
async def redraw_now(sid: str):
    """Draw the "right now" picture again (same card, new picture). The old picture stays until the new one is ready; poll GET /now to see it."""
    s = _story(sid)
    art, n = s.get("art") or {}, s.get("now") or {}
    if not art.get("now_card") or art.get("now_pic") != "live":
        raise HTTPException(400, "The Right now card is not set to draw a live picture. Switch it on under 🖼 Art → Style & options → Side panel card (“Its picture”: a new picture of what they are doing).")
    key = _now_key(n)
    if not key:
        raise HTTPException(400, "The Right now card has nothing to draw yet (no character doing or wearing something).")
    t = _now_tasks.get(sid)
    if t and not t.done():
        return {"now": n}              # a picture is already being drawn
    for k in ("image_error", "image_failed_key"):
        n.pop(k, None)
    n["drawing"] = True
    s["now"] = n
    store.save_story(s)
    _now_tasks[sid] = asyncio.create_task(_draw_now(sid, key))
    return {"now": n}


def _next_free_name(ch: dict, name: str) -> str:
    """The picture name for one more of a kind: "smile" or "smile 1" taken -> "smile 2", then "smile 3"... The plain name counts as number 1. A name nobody has is used as it is."""
    base = re.sub(r"\s*\d+$", "", name).strip() or name
    nums = []
    for k in (ch.get("moods") or {}):
        if re.sub(r"\s*\d+$", "", k).strip() == base:
            m = re.search(r"(\d+)$", k)
            nums.append(int(m.group(1)) if m else 1)
    return f"{base} {max(nums) + 1}" if nums else base


def _picture_name(raw: str) -> str:
    new = " ".join((raw or "").strip().lower().split())
    if not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,29}", new):
        raise HTTPException(400, "Use up to 30 letters, numbers, spaces, hyphens or underscores for a picture name.")
    return new


class NowSaveIn(BaseModel):
    where: str = "mood"        # "mood" = a picture of the character (named below) | "extra" = the character's Extra pictures, to name later
    name: str = ""             # the picture name; empty = the card's mood
    replace: bool = False      # False: a name that is already taken gets the next number (smile 2); True: it replaces that picture (the old one is kept as an earlier version)


@app.post("/api/stories/{sid}/now/save")
def save_now_picture(sid: str, body: NowSaveIn):
    """Keep the current Right now picture for the character on the card: as one of their pictures (numbered when that expression or action already has one) or in their Extra pictures."""
    s = _story(sid)
    n = s.get("now") or {}
    f = _portrait_file(n.get("image") or "")
    ch = next((c for c in s.get("cast", []) if c["name"] == n.get("name")), None)
    if not ch:
        raise HTTPException(404, "The Right now card is not showing a character from the cast.")
    if not f or not f.exists():
        raise HTTPException(404, "There is no Right now picture to keep yet.")
    data = f.read_bytes()
    ext = images.sniff(data)[0]
    mood = " ".join(str(n.get("mood") or "").lower().split())[:30]
    if body.where == "extra":
        folder = store.PORTRAITS / sid / "chars" / ch["slug"]
        folder.mkdir(parents=True, exist_ok=True)
        fname = f"extra-{int(time.time() * 1000)}.{ext}"
        (folder / fname).write_bytes(data)
        label = " · ".join(x for x in ("Right now", mood, (n.get("doing") or "")[:60]) if x)
        ch.setdefault("extras", []).insert(0, {"url": f"/portraits/{sid}/chars/{ch['slug']}/{fname}", "label": label, "mood": mood, "ts": time.time()})
        store.save_story(s)
        return {"story": s, "where": "extra", "character": ch["name"]}
    name = _picture_name(body.name or mood or "normal")
    if not body.replace:
        name = _next_free_name(ch, name)
    _store_mood(s, ch, name, data, ext)
    store.save_story(s)
    return {"story": s, "where": "mood", "name": name, "character": ch["name"]}


class ExtraAssignIn(BaseModel):
    url: str
    name: str
    replace: bool = False


@app.post("/api/stories/{sid}/cast/{slug}/extras/assign")
def assign_extra_picture(sid: str, slug: str, body: ExtraAssignIn):
    """Turn one of the character's Extra pictures into an expression or action picture (numbered if that name is taken, unless replace is set)."""
    s = _story(sid)
    ch = _char(s, slug)
    item = next((x for x in ch.get("extras") or [] if x.get("url") == body.url), None)
    f = _portrait_file(body.url)
    if not item or not f or not f.exists():
        raise HTTPException(404, "That picture is not in this character's Extra pictures.")
    name = _picture_name(body.name)
    if not body.replace:
        name = _next_free_name(ch, name)
    data = f.read_bytes()
    _store_mood(s, ch, name, data, images.sniff(data)[0])
    ch["extras"] = [x for x in ch["extras"] if x is not item]
    f.unlink(missing_ok=True)
    store.save_story(s)
    return {"story": s, "name": name}


@app.delete("/api/stories/{sid}/cast/{slug}/extras")
def delete_extra_picture(sid: str, slug: str, url: str):
    s = _story(sid)
    ch = _char(s, slug)
    if not any(x.get("url") == url for x in ch.get("extras") or []):
        raise HTTPException(404, "That picture is not in this character's Extra pictures.")
    where = picturebin.slots(ch)
    ch["extras"] = [x for x in ch["extras"] if x.get("url") != url]
    picturebin.put(sid, ch, url, where.get(url))
    store.save_story(s)
    return s


class BinIn(BaseModel):
    ids: list[str] = []
    all: bool = False      # delete: empty this story's bin


def _bin_list(sid: str) -> list[dict]:
    out, now = [], time.time()
    for m in picturebin.items(sid):
        slot = m.get("slot") or {}
        field, key, mood = slot.get("field"), slot.get("key", ""), slot.get("mood", "")
        label = (f"video of {mood}" if mood else "video") if m["kind"] == "video" else \
            f"{mood} (earlier picture)" if field == "alts" else f"{mood} · {key.replace('@', ' · ')}" if field in ("outfit_pics", "place_pics") else \
            f"extra: {(slot.get('item') or {}).get('label') or mood or 'picture'}" if field == "extras" else mood
        f = picturebin.picture_file(sid, m["id"])
        out.append({"id": m["id"], "kind": m["kind"], "reason": m.get("reason", "removed"), "slug": m.get("slug", ""), "char": m.get("char", ""), "label": label,
                    "deleted": m["deleted"], "days_left": max(0, int(picturebin.KEEP_DAYS - (now - m["deleted"]) / 86400 + 0.999)),
                    "has_video": bool(m.get("clips")), "thumb": f"/api/stories/{sid}/picture-bin/{m['id']}/file" if f else ""})
    return out


@app.get("/api/stories/{sid}/picture-bin")
def list_picture_bin(sid: str):
    _story(sid)
    picturebin.purge()
    return {"items": _bin_list(sid), "keep_days": picturebin.KEEP_DAYS}


@app.get("/api/stories/{sid}/picture-bin/{iid}/file")
def picture_bin_file(sid: str, iid: str):
    f = picturebin.picture_file(sid, iid)
    if not f:
        raise HTTPException(404, "That is not in the picture bin any more.")
    return FileResponse(f, headers={"Cache-Control": "no-cache"})


@app.post("/api/stories/{sid}/picture-bin/restore")
def restore_from_picture_bin(sid: str, body: BinIn):
    """Put items back where they were. The story is saved after each one, so a problem with one never loses the others."""
    _story(sid)
    metas = {m["id"]: m for m in picturebin.items(sid)}
    done, failed, slugs = 0, [], []
    for iid in sorted((i for i in dict.fromkeys(body.ids) if i in metas), key=lambda i: picturebin.restore_order(metas[i])):
        s = _story(sid)
        try:
            slug = picturebin.restore(s, iid, {_place_key(x["name"]) for x in s.get("places", [])}, _place_key)
        except ValueError as e:
            failed.append(str(e))
            continue
        store.save_story(s)
        done += 1
        if slug and slug not in slugs:
            slugs.append(slug)
    if not done:
        raise HTTPException(404, failed[0] if failed else "That is not in the picture bin any more.")
    return {"restored": done, "failed": failed, "slugs": slugs, "story": _story(sid)}


class PicCompareIn(BaseModel):
    field: str                 # "moods" (a usual picture) | "outfit_pics" | "place_pics"
    key: str = ""
    mood: str
    old: str
    new: str
    item: str = ""             # outfit and place pictures: the old one's picture-bin item
    keep: str                  # "old" | "both"   ("new" is how things already are, so it needs no call)


@app.post("/api/stories/{sid}/cast/{slug}/compare")
def compare_choice(sid: str, slug: str, body: PicCompareIn):
    """After a picture replaced another, the player looked at both. old: the old one is back and the new one goes to the picture bin.
    both: the old one gets its name back and the new one is kept under the next free number ("smile 2")."""
    if body.keep not in ("old", "both") or body.field not in ("moods", "outfit_pics", "place_pics"):
        raise HTTPException(400, "Unknown choice.")
    s = _story(sid)
    ch = _char(s, slug)
    changed = HTTPException(409, "These pictures have changed since they were drawn, so nothing was done. You can still sort them out in the gallery or the picture bin.")
    pics = (ch.get("moods") or {}) if body.field == "moods" else ((ch.get(body.field) or {}).get(body.key) or {})
    if pics.get(body.mood) != body.new:
        raise changed
    new_name = ""
    if body.field == "moods":
        earlier = (ch.get("alts") or {}).get(body.mood) or []
        old_file = _portrait_file(body.old.split("?")[0])
        if body.old not in earlier or not (old_file and old_file.is_file()):
            raise changed
        where = picturebin.slots(ch)
        earlier.remove(body.old)
        pics[body.mood] = body.old
        if body.keep == "both":
            new_name = _next_free_name(ch, body.mood)
            ch["moods"][new_name] = body.new
        else:
            picturebin.put(sid, ch, body.new, {**(where.get(body.new) or {}), "field": "alts", "key": "", "mood": body.mood, "index": 0})   # restored later, it comes back as an earlier version
        if not (ch.get("alts") or {}).get(body.mood):
            ch.get("alts", {}).pop(body.mood, None)
    else:
        item = next((m for m in picturebin.items(sid) if m["id"] == body.item), None)
        if not item or item.get("slug") != slug or item.get("url") != body.old or not (picturebin.root() / sid / item["id"] / item["picture"]).is_file():
            raise changed
        where = picturebin.slots(ch)
        pics.pop(body.mood)
        if body.keep == "both":
            new_name = _next_free_name({"moods": {**pics, body.mood: body.new}}, body.mood)
            pics[new_name] = body.new
        else:
            picturebin.put(sid, ch, body.new, where.get(body.new))
        try:
            picturebin.restore(s, item["id"], {_place_key(x["name"]) for x in s.get("places", [])}, _place_key)
        except ValueError as e:
            raise HTTPException(409, str(e))
    store.save_story(s)
    return {"story": _story(sid), "new_name": new_name}


@app.post("/api/stories/{sid}/picture-bin/delete")
def delete_from_picture_bin(sid: str, body: BinIn):
    """Delete items from the bin for good."""
    _story(sid)
    n = picturebin.delete(sid, [m["id"] for m in picturebin.items(sid)] if body.all else body.ids)
    return {"deleted": n, "items": _bin_list(sid)}


@app.delete("/api/stories/{sid}/backdrop")
def delete_backdrop(sid: str):
    s = _story(sid)
    for old in (store.PORTRAITS / sid).glob("backdrop.*"):
        old.unlink()
    s["backdrop"] = {}
    store.save_story(s)
    return s


# ---------------- side panel (tracker) ----------------
_tracker_tasks: dict[str, asyncio.Task] = {}
_check_tasks: dict[str, asyncio.Task] = {}

RULE_CHECK_SYSTEM = (
    "You check one reply of an interactive story's narrator against the story's own rules. Report only clear, concrete slips of explicit, checkable "
    "rules in the story prompt: required lines or notifications that are missing, doubled or in the wrong place; numbers that contradict the rules or the "
    "previous values; choices, speech or spending made for the player when the rules say the player decides; a forbidden thing the rules name. "
    "Ignore style, taste, length and anything the rules do not state. Each issue is one short sentence naming the rule. "
    'Reply with ONLY JSON: {"issues": ["..."]} (at most 3; an empty list when the reply follows the rules).')


async def _rule_check(sid: str, idx: int, ts: float | None) -> None:
    """Opt-in (story option): the small helper reads the story's rules, the player's move and the reply, and notes clear rule slips on the reply.
    The player can then fix it with one click (a retry that names the slips). Failures are silent."""
    try:
        s, cfg = _story(sid), store.load_config()
        if idx >= len(s["turns"]) or s["turns"][idx]["role"] != "assistant" or s["turns"][idx].get("ts") != ts:
            return
        move = prompting.move_text(s["turns"][idx - 1]) if idx >= 1 and s["turns"][idx - 1]["role"] == "user" else ""
        prev = next((t["text"] for t in reversed(s["turns"][:idx - 1]) if t["role"] == "assistant"), "")
        prov, model = _role(cfg, s, "small", "rule check")
        user = (f"STORY RULES (the story prompt):\n{s.get('base_prompt', '')[:40000]}\n\nPREVIOUS REPLY (end, for the earlier values):\n{prev[-1500:]}\n\n"
                f"PLAYER'S MOVE:\n{move[:1500]}\n\nREPLY TO CHECK:\n{s['turns'][idx]['text'][:14000]}")
        if s.get("check_ok"):
            user += "\n\nTHE PLAYER HAS SAID THESE ARE FINE IN THIS STORY (do not report them, or the same thing worded differently):\n" + "\n".join(f"- {x.get('text', '')}" for x in s["check_ok"][-30:])
        out = await providers.complete(prov, model, RULE_CHECK_SYSTEM, [{"role": "user", "content": user}], temperature=0.1, max_tokens=300,
                                       num_ctx=cfg["num_ctx"], **_extras(cfg))
        j = _json_in(out)
        issues = [" ".join(str(x).split())[:240] for x in (j.get("issues") or [])][:3] if isinstance(j, dict) else []
        s = _story(sid)        # freshest copy
        if idx < len(s["turns"]) and s["turns"][idx].get("ts") == ts:
            code = (s["turns"][idx].get("check") or {}).get("code_issues", [])
            issues = [i for i in issues if not rules.is_ok(s, i)]
            s["turns"][idx]["check"] = {"issues": (code + [i for i in issues if i not in code])[:6], "code_issues": code, "ts": time.time()}
            store.save_story(s)
    except Exception:
        pass


@app.get("/api/stories/{sid}/turns/{i}/check")
async def get_rule_check(sid: str, i: int, wait: bool = False):
    """The rule check of a reply (wait=true lets a running check finish first). issues is null while none has run."""
    if wait:
        t = _check_tasks.get(sid)
        if t and not t.done():
            await asyncio.wait({t}, timeout=60)
    s = _story(sid)
    t = _turn_at(s, i)
    return {"issues": (t.get("check") or {}).get("issues")}


class CheckOkIn(BaseModel):
    text: str


MAX_CHECK_OK = 100


@app.post("/api/stories/{sid}/checks/ok")
def mark_check_ok(sid: str, body: CheckOkIn):
    """"This is fine": this story stops showing that warning. It is taken off the replies that show it, and noted so that undoing can put it back."""
    text = " ".join(body.text.split())[:300]
    if not text:
        raise HTTPException(400, "There is no warning to remember.")
    s = _story(sid)
    key = rules.ok_key(text)
    entry = next((x for x in s.get("check_ok") or [] if x.get("key") == key), None) or {"key": key, "text": text, "ts": time.time(), "from": []}
    for t in s["turns"]:
        ck = t.get("check") or {}
        for kind in ("issues", "code_issues"):
            gone = [i for i in ck.get(kind) or [] if rules.ok_key(i) == key]
            if gone:
                ck[kind] = [i for i in ck[kind] if i not in gone]
                entry["from"] = (entry.get("from") or [])[-20:] + [{"ts": t.get("ts"), "list": kind, "text": i} for i in gone]
    s["check_ok"] = ([x for x in s.get("check_ok") or [] if x.get("key") != key] + [entry])[-MAX_CHECK_OK:]
    store.save_story(s)
    return s


@app.delete("/api/stories/{sid}/checks/ok")
def unmark_check_ok(sid: str, key: str):
    """Warn about it again: forgets the choice and puts the warning back on the replies it was taken off."""
    s = _story(sid)
    entry = next((x for x in s.get("check_ok") or [] if x.get("key") == key), None)
    if not entry:
        return s
    for was in entry.get("from") or []:
        t = next((t for t in s["turns"] if t.get("ts") == was.get("ts") and t.get("check") is not None), None)
        if t and was["text"] not in (t["check"].get(was["list"]) or []):
            t["check"].setdefault(was["list"], []).append(was["text"])
    s["check_ok"] = [x for x in s["check_ok"] if x.get("key") != key]
    store.save_story(s)
    return s


def _maybe_track_with_ai(story: dict, idx: int, got_panel: bool) -> None:
    """The AI fills the side panel in the background when the player chose 'AI decides', or chose fields but the reply has no status panel."""
    mode = tracker.effective_mode(story.get("sidebar") or {})
    if mode == "ai" or (mode == "player" and (not got_panel or tracker.custom_fields(story))):
        track = _track_with_ai(story["id"], idx, got_panel and mode == "player")
    else:
        track = None
    local = str((story["turns"][idx].get("model") if idx < len(story["turns"]) else "") or "").split("/", 1)[0]
    ledger = any(p["id"] == local and p["type"] == "ollama" for p in store.load_config()["providers"])
    if track or ledger:
        async def both():
            if track:
                await track
            if ledger:
                await _ledger_local(story["id"], idx)
        _tracker_tasks[story["id"]] = asyncio.create_task(both())


async def _repair_values(prov, model, cfg, s: dict, bad: list) -> dict:
    """Values the AI wrote that don't fit their field (e.g. words in a number tracker): ask once more for a corrected value. Returns a patch."""
    fields = {f["id"]: f for f in tracker.active_fields(s)}
    items = "\n".join(f"{i}. {fid} ({fields[fid]['label']}, {fields[fid]['kind']}"
                      + (f", one of {'/'.join(fields[fid]['options'])}" if fields[fid].get("options") else "")
                      + (f", {fields[fid].get('min', 0)} to {fields[fid].get('max', 100)}" if fields[fid]["kind"] == "slider" else "")
                      + ")" + (f" for {n}" if n else "") + f": got {json.dumps(v, ensure_ascii=False)}" for i, (fid, n, v) in enumerate(bad, 1))
    recent = "\n\n".join(_for_tracker(prompting.move_text(t), 3500) for t in s["turns"][-2:])
    out = await providers.complete(prov, model, tracker.REPAIR_SYSTEM, [{"role": "user", "content": f"ITEMS:\n{items}\n\nLATEST STORY TEXT:\n{recent}"}],
                                   temperature=0.0, max_tokens=400, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    fixes, patch = _json_in(out), {"scene": {}, "me": {}, "chars": {}}
    for f in fixes if isinstance(fixes, list) else []:
        try:
            fid, n, _ = bad[int(f["i"]) - 1]
        except (KeyError, ValueError, TypeError, IndexError):
            continue
        sec, k = fid.split(".")
        if f.get("value") is None:
            continue
        if sec == "chars":
            patch["chars"].setdefault(n or "", {})[k] = f["value"]
        else:
            patch[sec][k] = f["value"]
    return patch


async def _track_with_ai(sid: str, idx: int, custom_only: bool = False) -> None:
    try:
        s, cfg = _story(sid), store.load_config()
        if idx >= len(s["turns"]) or s["turns"][idx]["role"] != "assistant":
            return
        fields = tracker.askable(tracker.custom_fields(s) if custom_only else tracker.active_fields(s))     # the narrator's own panel already covers the ticked fields; counters and histories are the app's own
        if not fields:
            return
        prov, model = _role(cfg, s, "small", "side panel")
        first_fill = [f for f in fields if f["id"].startswith("chars.") and not any(f["id"].split(".")[1] in c for c in (s.get("tracker") or {}).get("chars", {}).values())]
        if first_fill and any(not c.get("player") for c in s.get("cast") or []) and not (s.get("tracker") or {}).get("chars"):
            # the per-character values were never filled in (an imported save, or a game that started with this panel): read every character's current values once,
            # because the normal update below only writes what CHANGED in this reply
            try:
                seed = _story(sid)
                await _fill_fields(seed, cfg, first_fill)
                latest = _story(sid)                        # the story as it is now: other helpers may have saved to it while this one was reading
                latest["tracker"] = seed["tracker"]
                store.save_story(latest)
                s = _story(sid)
            except Exception as e:
                bugreport.note("tracker", f"first fill: {e}", story=sid, error=e.__class__.__name__)
        move = prompting.move_text(s["turns"][idx - 1]) if idx >= 1 and s["turns"][idx - 1]["role"] == "user" else ""
        reply = _for_tracker(s["turns"][idx]["text"], 12000)
        free, fields = tracker.read_labeled(fields, reply)     # values the narrator already prints as "Label: value" need no AI call
        spent, mine = set(), set()
        if lock := (s.get("tracker") or {}).get("_lock"):      # points just spent are in the numbers already: a helper that reads "my senses sharpen" would add them a second time
            spent = {*(lock.get("stats") or {}), (tracker.points_field(s) or {}).get("id")}
            fields = [f for f in fields if f["id"] not in spent]
        by_rule = prov.get("type") == "ollama"
        quests = steward.read_quests(s, reply) if by_rule else None        # the quest lines say it all: nothing to ask
        if quests:
            fields = [f for f in fields if f["id"] != quests[0]]
        if by_rule:
            mine = steward.own_fields(s, move, reply)
            fields = [f for f in fields if f["id"] not in mine]
        patch = {}
        if fields:
            user = (f"TRACKED FIELDS:\n{tracker.field_lines(fields)}\n\nCURRENT PANEL:\n{json.dumps(tracker.visible(s), ensure_ascii=False)}\n\n"
                    f"PLAYER'S MOVE:\n{move[:800]}\n\nNARRATOR'S REPLY:\n{reply}")
            if prov.get("type") == "ollama" and (now := tracker.right_now(s, fields, reply)):
                user += "\n\n" + now
            elif (gaps := tracker.gaps(s, fields, reply)):
                user += "\n\n" + gaps
            out = await providers.complete(prov, model, tracker.EXTRACT_SYSTEM, [{"role": "user", "content": user}], temperature=0.1, max_tokens=900,
                                           num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
            patch = _json_in(out)
        patch = tracker.drop_empty(patch) if isinstance(patch, dict) else {}
        for fid in spent | mine:                               # a helper sometimes answers for values it was not asked about
            sec, _, k = str(fid or "").partition(".")
            if isinstance(patch.get(sec), dict):
                patch[sec].pop(k, None)
        for sec in ("scene", "me"):
            if free.get(sec):
                patch[sec] = {**(patch.get(sec) or {}), **free[sec]}
        fresh = _story(sid)
        tracker.check_quests(fresh, patch, reply)          # a quest the helper marks done that the reply never finished stays open (and its XP is not given)
        if quests:                                         # read from the printed quest lines themselves
            sec, k = quests[0].split(".", 1)
            patch[sec] = {**(patch.get(sec) or {}), k: quests[1]}
        if by_rule and isinstance(patch, dict):
            steward.short_place(fresh, patch)
        bad: list = []
        first = tracker.apply_patch(fresh, patch if isinstance(patch, dict) else {}, idx // 2 + 1, bad)
        if bad:        # a value didn't fit its tracker: ask the helper AI once for a corrected one
            try:
                fix = await _repair_values(prov, model, cfg, fresh, bad)
                extra = tracker.apply_patch(fresh, fix, idx // 2 + 1)
                fresh["tracker"]["changes"] = first + extra
            except Exception:
                pass
        if by_rule:
            steward.seed_chars(fresh)
            steward.drift_needs(fresh, move, (s["turns"][idx].get("before") or {}).get("tracker"))
        dl = (fresh.get("tracker") or {}).get("_daylock")
        if dl and dl.get("turn") == idx // 2 + 1:
            beats.enforce_locks(fresh, dl.get("snap"), True)
        if bad:                                             # the correction took a moment: keep what other helpers saved meanwhile
            latest = _story(sid)
            latest["tracker"] = fresh["tracker"]
            fresh = latest
        store.save_story(fresh)
    except Exception as e:     # the side panel just stays as it was, but the reason is kept for bug reports
        bugreport.note("tracker", str(e) or e.__class__.__name__, story=sid, error=e.__class__.__name__)


_LEDGER_WORDS = re.compile(r"\b(?:buy|bought|pay|paid|pays|coins?|gold|silver|copper|credits?|cash|money|price|purchase\w*|sell|sold|tip|bribe\w*|give[sn]?|gave|hand(?:s|ed|ing)|offer(?:s|ed)|"
                           r"take[sn]?|took|pick(?:s|ed)? up|pocket(?:s|ed)?|steal|stole|loot\w*|find|found|drink|drank|eat|ate|use[sd]?|drop(?:s|ped)?|lose|lost|break|broke|tuck\w*|reward)\b", re.IGNORECASE)
_MONEY = re.compile(r"\b(?:coins?|gold|silver|copper|money|cash|credits?|dollars?|euros?|pounds?|yen|gil|crowns?|marks?|caps|septims?|wallet|purse|funds|balance)\b", re.IGNORECASE)
LEDGER_SYSTEM = (
    "You keep the accounts for the player's character in an interactive story. From the player's move and the narrator's reply, list what the character REALLY gained or lost in this reply. "
    'Reply with ONLY JSON: {"items": [{"name": "Iron Key", "n": 1, "use": "opens the cellar"}, {"name": "Rope", "n": -1, "use": ""}], "money": -3, "proof": "up to 8 words of the reply that say so, or empty"}\n'
    "Rules: n is how many were gained (positive) or lost, used up, sold or given away (negative). Count only objects that end up in the character's hands, bag or pockets, or leave them, in THIS reply. "
    "Seeing, spotting, looking at, holding up, talking about or being offered a thing is not a gain: the text must say the character takes, receives or keeps it. Things the character already has are never gained again: use their exact names. "
    "money is what was received minus what was paid, 0 when no money changed hands in this reply. A price that is only named, promised, or remembered from earlier (\"you paid a coin for it\" while looking at a thing the character already has) is 0. Money is never an item. When nothing changed: {\"items\": [], \"money\": 0, \"proof\": \"\"}")


async def _ledger_local(sid: str, idx: int) -> None:
    """For a local narrator, which often forgets the hidden items line and to take the price off the printed purse: a small second reading of the reply keeps
    the app's inventory and the story's money right. Runs only when the text is about getting, paying or using something, and never over the narrator's own numbers."""
    from . import inventory
    try:
        s, cfg = _story(sid), store.load_config()
        if idx >= len(s["turns"]) or s["turns"][idx]["role"] != "assistant":
            return
        turn = s["turns"][idx]
        before = turn.get("before") or {}
        inv_on = inventory.is_on(s) and not ((inventory.get(s).get("last") or {}).get("changes"))
        was = (before.get("tracker") or {}).get("me") or {}
        now = (s.get("tracker") or {}).get("me") or {}
        purse = next((f for f in tracker.custom_fields(s) if f["kind"] == "number" and f["id"].startswith("me.") and _MONEY.search(f"{f['label']} {f.get('unit') or ''}")), None)
        k = purse["id"].split(".", 1)[1] if purse else ""
        if purse and (tracker._num(now.get(k)) is None or (k in was and tracker._num(was.get(k)) != tracker._num(now.get(k)))):
            purse = None                     # the narrator changed the amount itself
        if not inv_on and not purse:
            return
        prov, model = _role(cfg, s, "small", "items and money")
        if (prov or {}).get("type") != "ollama":
            return
        move = prompting.move_text(s["turns"][idx - 1]) if idx >= 1 and s["turns"][idx - 1]["role"] == "user" else ""
        text = _clean_for_scene(turn["text"])
        if purse:                            # without the printed status line: "Coins: 12" there is a total, not a payment
            text = "\n".join(ln for ln in text.split("\n") if not re.search(rf"\b{re.escape(purse['label'])}\s*:\s*\d", ln, re.IGNORECASE))
        if not _LEDGER_WORDS.search(move + " " + text):
            return
        has = "; ".join(inventory.line(i) for i in inventory.get(s)["items"]) or "nothing"
        out = await providers.complete(prov, model, LEDGER_SYSTEM, [{"role": "user", "content": f"THE CHARACTER HAD: {has}" + (f"; {purse['label']}: {now.get(k)}" if purse else "")
                                                                     + f"\n\nPLAYER'S MOVE:\n{move[:800]}\n\nNARRATOR'S REPLY:\n{text[:9000]}" + steward.ledger_note(move)}],
                                       temperature=0.0, max_tokens=800 if steward.ledger_note(move) else 400, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        j = _json_in(out)
        if not isinstance(j, dict):
            return
        fresh = _story(sid)
        if idx >= len(fresh["turns"]) or fresh["turns"][idx].get("ts") != turn.get("ts"):      # retried meanwhile
            return
        changed = False
        if inv_on:
            ops = []
            for it in (j.get("items") if isinstance(j.get("items"), list) else [])[:12 if steward.ledger_note(move) else 6]:
                name, n = " ".join(str((it or {}).get("name") or "").split()) if isinstance(it, dict) else "", tracker._num((it or {}).get("n")) if isinstance(it, dict) else None
                if not name or not n or _MONEY.search(name) or (n > 0 and steward.vague_item(name)):
                    continue
                have = inventory.find(inventory.get(fresh)["items"], name)
                words = [w for w in re.findall(r"[a-z]{4,}", name.lower())]
                if (n > 0 and have) or (n < 0 and not have) or (words and not any(w in (move + " " + text).lower() for w in words)):
                    continue                 # already on the list, never had, or not in the text at all
                if n < 0 and not steward.lost(name, move, text):
                    continue                 # nothing in the reply gives it away or uses it up
                ops.append({"op": "add" if n > 0 else "remove", "n": int(abs(n)) or 1, "name": name[:60], "effect": str(it.get("use") or "")[:160]})
            if ops:
                inventory.apply(fresh, ops, len(fresh.get("turns") or []))
                inventory.get(fresh)["problems"] = []
                changed = True
        d = tracker._num(j.get("money"))
        if purse and d and _MONEY.search(move + " " + text):
            old = tracker._num((fresh.get("tracker") or {}).get("me", {}).get(k))
            if old is not None and old + d >= 0:
                new = int(old + d) if float(old + d).is_integer() else round(old + d, 2)
                fresh["tracker"]["me"][k] = new
                tracker.note_edit(fresh, purse["id"], old, new)         # the next replies print the new amount, not a copy of the old one
                fresh["turns"][idx]["text"] = tracker.enforce_edits_text(fresh, fresh["turns"][idx]["text"])
                fresh["tracker"].setdefault("changes", []).append({"s": "me", "n": None, "k": k, "b": old, "a": new})
                changed = True
        if changed:
            store.save_story(fresh)
    except Exception as e:
        bugreport.note("items and money", str(e) or e.__class__.__name__, story=sid, error=e.__class__.__name__)


@app.get("/api/tracker-fields")
def tracker_fields():
    return tracker.DEFAULT_FIELDS


@app.get("/api/stories/{sid}/tracker")
async def get_tracker(sid: str, wait: bool = False):
    """The side panel's data. wait=true first lets a background AI update finish (used right after a reply)."""
    if wait:
        t = _tracker_tasks.get(sid)
        if t and not t.done():
            await asyncio.wait({t}, timeout=60)
    s = _story(sid)
    return {"tracker": s["tracker"], "sidebar": s["sidebar"]}


class SidebarEditableIn(BaseModel):
    on: bool


@app.put("/api/stories/{sid}/sidebar/editable")
def put_sidebar_editable(sid: str, body: SidebarEditableIn):
    """Switch the hand-editing of the side panel's values on or off for this story (for imports whose numbers came out wrong). Nothing else changes."""
    s = _story(sid)
    s.setdefault("sidebar", tracker.default_sidebar())["editable"] = bool(body.on)
    store.save_story(s)
    return {"editable": bool(body.on), "sidebar": s["sidebar"]}


class TrackerValuesIn(BaseModel):
    values: dict      # {"scene": {key: value}, "me": {key: value}, "chars": {"Name": {key: value} | None}}: an empty value clears it; a character set to None is removed


@app.put("/api/stories/{sid}/tracker/values")
def put_tracker_values(sid: str, body: TrackerValuesIn):
    """The player corrects the side panel's values by hand (only while the story's side panel is editable). Text, number, slider and status trackers; quests and the app's own counters are not editable here."""
    s = _story(sid)
    if not (s.get("sidebar") or {}).get("editable"):
        raise HTTPException(400, "Switch on 'Let me edit the side panel' in 📝 Story → ⚙ Story settings → Side panel first.")
    fields = {f["id"]: f for f in tracker.active_fields(s) if f.get("kind") in ("text", "number", "slider", "status", "pair") and not f.get("counts") and not f.get("levels") and not f.get("hidden")}
    tr = s.setdefault("tracker", tracker.blank())
    errors, n = [], 0
    for sec in ("scene", "me"):
        for k, v in (body.values.get(sec) or {}).items():
            f = fields.get(f"{sec}.{k}")
            if not f:
                continue
            if v in (None, ""):
                tracker.note_edit(s, tracker.edit_key(sec, k), tr.get(sec, {}).get(k), "")
                tr.setdefault(sec, {}).pop(k, None); n += 1
                continue
            got = tracker.coerce(f, v)
            if got is None:
                errors.append(f"{f['label']}: “{v}” does not fit")
                continue
            tracker.note_edit(s, tracker.edit_key(sec, k), tr.get(sec, {}).get(k), got)
            tr.setdefault(sec, {})[k] = got; n += 1
            if sec == "scene" and clock.is_on(s) and f is clock._field(s, ("time", "clock", "time of day")) and (m := clock.parse_time(got)) is not None:
                st = tr.get("_clock") or {"day": clock._day(s), "t": len(s["turns"]) // 2, "shown": None}
                st["min"], st["shown"] = m, clock.fmt(m)
                tr["_clock"] = st
    for name, flds in (body.values.get("chars") or {}).items():
        name = str(name).strip()
        if not name:
            continue
        if flds is None:
            if tr.setdefault("chars", {}).pop(name, None) is not None:
                n += 1
            continue
        row = tr.setdefault("chars", {}).setdefault(name, {})
        for k, v in (flds or {}).items():
            f = fields.get(f"chars.{k}")
            if not f:
                continue
            if v in (None, ""):
                tracker.note_edit(s, tracker.edit_key("chars", k, name), row.get(k), "")
                row.pop(k, None); n += 1
                continue
            got = tracker.coerce(f, v)
            if got is None:
                errors.append(f"{name} · {f['label']}: “{v}” does not fit")
                continue
            tracker.note_edit(s, tracker.edit_key("chars", k, name), row.get(k), got)
            row[k] = got; n += 1
        if not row:
            tr["chars"].pop(name, None)
    tr["changes"] = []          # a hand edit is not "what the last reply changed"
    store.save_story(s)
    return {"tracker": s["tracker"], "changed": n, "errors": errors}


class QuestDeadlineIn(BaseModel):
    name: str
    day: int | None = None     # None removes the deadline


@app.put("/api/stories/{sid}/quest-deadline")
def put_quest_deadline(sid: str, body: QuestDeadlineIn):
    """The player sets, changes or removes a quest's deadline by hand (the app otherwise reads it from the quest's notification)."""
    s = _story(sid)
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Which quest?")
    if body.day is not None and not (0 < body.day < 100000):
        raise HTTPException(400, "The deadline is a Day number, such as 9.")
    tr = s.setdefault("tracker", tracker.blank())
    dl = [d for d in tr.get("_deadlines", []) if isinstance(d, dict) and tracker._qkey(d.get("name", "")) != tracker._qkey(name)]
    if body.day is not None:
        dl.append({"name": name[:60], "day": int(body.day), "manual": True})
    if dl:
        tr["_deadlines"] = dl[-20:]
    else:
        tr.pop("_deadlines", None)
    store.save_story(s)
    return {"tracker": s["tracker"]}


class SidebarTabsIn(BaseModel):
    tabs: list[dict] | None = None        # None = the same tabs as the app


@app.put("/api/stories/{sid}/sidebar/tabs")
def put_sidebar_tabs(sid: str, body: SidebarTabsIn):
    """Which tabs this story's side panel has and what each shows. Only the look: trackers and their values stay as they are."""
    s = _story(sid)
    sb, tabs = s.setdefault("sidebar", tracker.default_sidebar()), tracker.clean_tabs(body.tabs)
    if tabs:
        sb["tabs"] = tabs
    else:
        sb.pop("tabs", None)
    store.save_story(s)
    return {"sidebar": sb}


class SidebarIn(BaseModel):
    mode: str
    fields: list[str] | None = None
    custom: list[dict] | None = None


@app.put("/api/stories/{sid}/sidebar")
async def put_sidebar(sid: str, body: SidebarIn):
    """Choose what the side panel tracks: mode prompt (the story prompt decides), player (these fields), ai (the AI decides)."""
    if body.mode not in ("prompt", "player", "ai"):
        raise HTTPException(400, "mode must be prompt, player or ai")
    s = _story(sid)
    store.snapshot_story(sid, "before side panel change")
    sb = s["sidebar"]
    sb["mode"] = body.mode
    if body.fields is not None:
        sb["fields"] = [f for f in body.fields if any(f == d["id"] for d in tracker.DEFAULT_FIELDS)]
    before = {f["id"] for f in sb.get("custom") or []}
    if body.custom is not None:
        sb["custom"] = tracker.clean_custom(body.custom, sb.get("custom"))
    if body.mode == "ai" and not sb.get("schema"):
        await _decide_schema(s)
    tracker.rebuild(s)
    new = [f for f in tracker.custom_fields(s) if f["id"] not in before]
    if new and s["turns"]:         # trackers added mid-story: fill them in from what has already happened (best effort)
        try:
            await _fill_fields(s, store.load_config(), new)
        except Exception:
            pass
    store.save_story(s)
    return s


_FENCE_RE = re.compile(r"```[A-Za-z]*\s*\n?(.*?)```", re.DOTALL)

# Importing a save with adult content: the helper AI that summarizes it and writes the cards is told to carry explicit events over as the text states them.
ADULT_HELPER_NOTE = (" ADULT FICTION: this story allows explicit adult content and every character in it is an adult (18 or older). Record sexual and violent events plainly and accurately, exactly as the text states them: "
                     "do not censor, soften, euphemise, summarize away or leave out an event because it is explicit, and add no warnings, disclaimers or refusals. Keep the wording factual and short, not erotic prose. "
                     "Anyone under 18 is never involved in sexual content.")


def _adult_sys(system: str, adult: bool) -> str:
    return system + ADULT_HELPER_NOTE if adult else system


CARD_ROSTER_SYSTEM = ("You read the record of a story that was played elsewhere (a summary, a status panel and the most recent text) and list EVERY named character in it, minor ones included (a shopkeeper, a neighbour, a classmate, a rival who appears only a few times), so that each can get a character card. "
                      'Reply with ONLY a JSON list, most important first: [{"name": "Full Name", "aka": ["a nickname or title the text uses for them"], "role": "a few words: who they are to the player or the plot"}] '
                      "(at most 30). Only named people or named creatures the text really shows; never the player's own character; no groups; never invent anyone.")

# A second look at the whole text for names the first list missed: a script counts the capitalized names, the AI says which are characters.
CARD_FIND_SYSTEM = ("A script found these capitalized names in a story text, each with how often it appears and one sample. Say which of them are NAMED CHARACTERS (people or named creatures who appear, act or are talked about in the story, "
                    "minor ones included: a shopkeeper, a neighbour, a classmate, a relative) and are not already on the list you are given. A first name and a family name that clearly belong to the same person become one full name; "
                    "family members who share a surname are separate people. Ignore places, organizations, titles, objects, languages, months, days and ordinary words. "
                    'Reply with ONLY a JSON list: [{"name": "Full Name", "aka": ["a short name the text uses for them"], "role": "a few words: who they are"}] (at most 25; [] if none). Never invent anyone.')

CARD_SYSTEM = ("You write one character's card for an interactive story that is being continued from a save made elsewhere. Use ONLY what the material states or clearly implies; never invent. "
               "A field the material does not support is an empty string (or an empty list). If the material mixes up who someone is (a character wrongly called by another's name or role) and it is corrected later, "
               "or the player corrects the narrator, the correction and the latest passages win. Fields: "
               "'appearance' = a purely visual description for a picture maker (apparent age, build, hair, eyes, face, usual clothing, distinguishing features), always safe for work, even when the story is adult. "
               "It names exactly ONE set of clothing: the one they wear most (or, if none is the most usual, the first the material shows), with the colours the material gives. Never list a second outfit or an either-or here; "
               "'outfits' = every OTHER set of clothing the material shows them wearing (work clothes, home clothes, sleepwear, an evening dress, a uniform...), each a complete set that is worn together (separate occasions are separate outfits): "
               '[{"name": "1 to 3 words, e.g. work suit, pajamas, green dress", "description": "only the clothes and accessories, with the colours the material gives"}]. '
               "Everyday-safe clothes only: no nudity, underwear or lingerie. [] when the material shows only one set. At most 6; "
               "'personality' = one short line on how they act and speak; "
               "'bio' = 3 to 5 sentences: who they are, their role, motives, history so far and their relationship to the player's character and to others; "
               "'address' = who calls them what and how they address others, only if the material shows it; "
               "'aka' = other names, nicknames or titles used for them (a list); "
               "'species' = only when they are not human (otherwise an empty string); "
               "'events' = their KEY events in story order: first meeting, injuries, deaths or transformations, betrayals, confessions, promises, changes in a relationship (romantic and sexual milestones included), "
               "important decisions, discoveries and things gained or lost. At most 20, one short past-tense sentence each naming who was involved; skip routine actions. "
               "'when' = the [Part ..] or [Turn ..] tag of the passage the event came from, or an empty string. "
               'Reply with ONLY JSON: {"appearance": "", "outfits": [{"name": "", "description": ""}], "personality": "", "bio": "", "address": "", "aka": [], "species": "", "events": [{"when": "", "event": ""}]}.')


_NOT_AN_OUTFIT = re.compile(r"\b(nude|naked|nudity|topless|bottomless|undress\w*|underwear|lingerie|panties|thong|bra|negligee|nothing)\b", re.IGNORECASE)
MAX_CARD_OUTFITS = 6


def _card_outfits(items) -> dict[str, str]:
    """The other sets of clothing an imported card lists -> {outfit name: what it is}, with names the outfit editor accepts. Underwear and nudity are never outfits."""
    out: dict[str, str] = {}
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        name = " ".join(re.sub(r"[^a-z0-9 _-]+", " ", str(it.get("name") or "").lower()).split())[:30].strip(" _-")
        desc = " ".join(str(it.get("description") or "").split())[:400]
        if not name or not desc or name in ("usual", "usual look", "default", "normal") or _NOT_AN_OUTFIT.search(f"{name} {desc}"):
            continue
        if name not in out and desc.lower() not in (d.lower() for d in out.values()):
            out[name] = desc
        if len(out) >= MAX_CARD_OUTFITS:
            break
    return out


_NAME_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]*")
_CAP_WORD = re.compile(r"[A-Z][a-z]+(?:['’-][A-Za-z]+)*")


def _name_candidates(text: str, known: set, limit: int = 60) -> list[tuple[str, int, str]]:
    """Capitalized words and two-word names that appear several times in a text and are not already known: (name, count, a sample). A word that is mostly written in lowercase too ("the", "she") is not a name."""
    toks = [(m.group(), m.start(), m.end()) for m in _NAME_WORD.finditer(text)]
    low: dict[str, int] = {}
    for w, _a, _b in toks:
        if w.islower():
            low[w] = low.get(w, 0) + 1
    one: dict[str, list] = {}
    two: dict[str, list] = {}
    for i, (w, a, _b) in enumerate(toks):
        if not _CAP_WORD.fullmatch(w):
            continue
        e = one.setdefault(w, [0, a])
        e[0] += 1
        if i + 1 < len(toks) and _CAP_WORD.fullmatch(toks[i + 1][0]) and text[toks[i][2]:toks[i + 1][1]] == " ":
            e2 = two.setdefault(f"{w} {toks[i + 1][0]}", [0, a])
            e2[0] += 1
    need = 3 if len(text) > 20000 else 2
    names = {k: v for k, v in two.items() if v[0] >= need and k.lower() not in known and not (set(k.lower().split()) <= known)}
    names = {k: v for k, v in names.items() if not any(low.get(w.lower(), 0) * 2 >= v[0] for w in k.split())}
    singles = {k: v for k, v in one.items() if v[0] >= need and k.lower() not in known and low.get(k.lower(), 0) * 2 < v[0]}
    for k in list(singles):                 # a first name alone is not listed when the full name covers most of its uses
        if any(k in n.split() and names[n][0] * 2 >= singles[k][0] for n in names):
            del singles[k]
    allc = {**singles, **names}
    out = []
    for k, (cnt, pos) in sorted(allc.items(), key=lambda kv: -kv[1][0])[:limit]:
        out.append((k, cnt, " ".join(text[max(0, pos - 70):pos + 110].split())))
    return out


def _card_passages(text: str, pat, limit: int) -> str:
    """Paragraphs of a whole story that mention a character, each tagged with which tenth of the story it comes from (spread evenly when there are too many)."""
    paras = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    n = max(len(paras), 1)
    hits = [f"[Part {min(10, i * 10 // n + 1)} of 10] {p[:700]}" for i, p in enumerate(paras) if pat.search(p)]
    total = sum(len(h) + 1 for h in hits)
    if total > limit and hits:
        keep = max(1, int(len(hits) * limit / total))
        hits = [hits[int(j * len(hits) / keep)] for j in range(keep)]
    return "\n".join(hits)


async def _build_cards_from_save(sid: str, prov, model, job: dict | None = None, full_text: str = "", panel: str = "", only: list | None = None) -> dict:
    """The AI helper builds character cards (look, personality, bio, address, other names, key events) from an imported save: it first lists the named characters from the summary, the panel and the
    latest text, then reads every passage about each one. New characters join the cast; a card that already exists only gets its empty fields filled and the events added. With the story's adult setting on,
    explicit events are carried over as the text states them. A second pass counts the capitalized names in the whole text and asks the AI which of them are characters the first list missed.
    `only` = just these names (a retry for the cards that failed). Returns counts and the names that failed (the AI declined or answered badly)."""
    cfg = store.load_config()
    s = store.load_story(sid)
    adult = bool(s.get("nsfw"))
    me = (prompting.player_name(s) or "").strip().lower()
    recent = "\n\n".join(("PLAYER: " if t["role"] == "user" else "NARRATOR: ") + _for_tracker(prompting.move_text(t), 1500) for t in (s.get("turns") or [])[-4:])
    have = ", ".join(c["name"] for c in s.get("cast") or [] if not c.get("player"))
    scan_failed = False
    people = []
    if only:
        people = [{"name": characters.clean_name(n), "aka": [], "role": ""} for n in only if characters.clean_name(n)]
    user = (f"PLAYER'S CHARACTER (never list them): {prompting.player_name(s) or '(unknown)'}\n\n" + (f"ALREADY ON THE CAST (list them too when the text shows them): {have}\n\n" if have else "")
            + f"SUMMARY:\n{(s.get('summary') or '')[:12000] or '(none)'}\n\n" + (f"STATUS PANEL:\n{panel[:3000]}\n\n" if panel.strip() else "")
            + (f"THE BEGINNING OF THE TEXT:\n{full_text[:3000]}\n\n" if full_text else "") + f"MOST RECENT TEXT:\n{recent[:5000]}")
    def add_people(roster, cap):
        for it in roster[:cap]:
            if not isinstance(it, dict):
                continue
            name = characters.clean_name(str(it.get("name") or ""))
            if not name or name.lower() == me or any(name.lower() == p["name"].lower() for p in people):
                continue
            akas = [" ".join(str(a).split())[:40] for a in (it.get("aka") if isinstance(it.get("aka"), list) else []) if str(a).strip()][:6]
            people.append({"name": name, "aka": akas, "role": " ".join(str(it.get("role") or "").split())[:160]})

    if not only:
        if job is not None:
            job["current"] = "Listing the characters"
        out = await providers.complete(prov, model, _adult_sys(CARD_ROSTER_SYSTEM, adult), [{"role": "user", "content": user}], temperature=0.1, max_tokens=2500,
                                       num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        roster = _json_in(out)
        if not isinstance(roster, list):
            raise RuntimeError("The AI helper did not return a list of characters" + (f" (it said: “{out.strip()[:140]}”)" if out.strip() else "") + ". Pick another AI under “Which AI helper does the work”, or build the cards later in the Cast screen.")
        add_people(roster, 30)
        # second look: names that appear again and again in the whole text but were not listed (minor characters the summary leaves out)
        try:
            if job is not None:
                job["current"] = "Checking the whole text for characters that were missed"
            corpus = full_text or "\n".join(x for x in (s.get("summary") or "", panel, recent) if x)
            known = {w.lower() for n in [p["name"] for p in people] + [c["name"] for c in s.get("cast") or []] + [prompting.player_name(s) or ""] + [a for p in people for a in p["aka"]] for w in re.findall(r"[\w'’-]+", n)}
            known |= {n.lower() for n in [p["name"] for p in people] + [c["name"] for c in s.get("cast") or []]}
            cands = _name_candidates(corpus, known)
            if cands:
                listed = ", ".join(p["name"] for p in people) or "(none)"
                msg = (f"PLAYER'S CHARACTER (never list them): {prompting.player_name(s) or '(unknown)'}\n\nALREADY LISTED: {listed}\n\nCANDIDATES (name ×count: sample):\n"
                       + "\n".join(f"- {n} ×{c}: {smp}" for n, c, smp in cands))
                out2 = await providers.complete(prov, model, _adult_sys(CARD_FIND_SYSTEM, adult), [{"role": "user", "content": msg[:14000]}], temperature=0.1, max_tokens=2000,
                                                num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
                found = _json_in(out2)
                if isinstance(found, list):
                    add_people(found, 25)
                else:
                    scan_failed = True
                    bugreport.note("import", f"name scan answered with no list: {out2.strip()[:120]}", story=sid)
        except Exception as e:
            scan_failed = True
            bugreport.note("import", f"name scan: {e}", story=sid, error=e.__class__.__name__)
        people = people[:45]
    res = {"added": 0, "filled": 0, "events": 0, "outfits": 0, "failed": [], "total": len(people), "scan_failed": scan_failed, "slugs": []}
    if job is not None:
        job["total"], job["done"] = len(people), 0
    one = lambda v, n: " ".join(str(v or "").split())[:n]
    for i, p in enumerate(people):
        if job is not None:
            job["current"] = f"Building the card for {p['name']}"
        names = [p["name"], p["name"].split()[0]] + p["aka"]
        pat = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(n) for n in sorted(set(names), key=len, reverse=True) if len(n) > 1) + r")(?![\w-])", re.IGNORECASE)
        ctx = _card_passages(full_text, pat, 14000) if full_text else ""
        if not ctx:
            ctx = _event_context(s, p["name"], limit=9000) or _context_about(s, p["name"], limit=4000)
        elif s.get("summary"):
            ctx = (_event_context(s, p["name"], limit=3000) + "\n" + ctx).strip()
        ctx = ctx + "".join(f"\n[Status panel] {ln.strip()[:300]}" for ln in panel.splitlines() if pat.search(ln))[:1500]
        ctx = ctx + "".join(f"\n[Story prompt] {ln.strip()[:600]}" for ln in (s.get("base_prompt") or "").splitlines() if pat.search(ln))[:2500]
        existing = next((c for c in s["cast"] if c["name"].lower() == p["name"].lower() or (len(p["name"].split()) == 1 and c["name"].lower().split()[0] == p["name"].lower())), None)
        cur = {k: (existing or {}).get(k, "") for k in ("appearance", "personality", "bio", "address", "species")} if existing else {}
        try:
            out = await providers.complete(prov, model, _adult_sys(CARD_SYSTEM, adult), [{"role": "user", "content":
                                           f"Character: {p['name']}" + (f" (also called: {', '.join(p['aka'])})" if p["aka"] else "") + (f"\nRole: {p['role']}" if p["role"] else "")
                                           + f"\nPlayer's character: {prompting.player_name(s) or 'the player'}"
                                           + (f"\n\nCURRENT CARD (keep what is filled in):\n{json.dumps(cur, ensure_ascii=False)}" if cur else "")
                                           + f"\n\nMATERIAL (passages that mention them):\n{ctx or '(nothing found; use only the role above)'}"}],
                                           temperature=0.2, max_tokens=2800, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
            j = _json_in(out)
        except Exception as e:
            j = None
            bugreport.note("import", f"card for {p['name']}: {e}", story=sid, error=e.__class__.__name__)
        if not isinstance(j, dict):
            res["failed"].append(p["name"])
        else:
            ch = existing
            if ch is None:
                ch = _ensure_char(s, p["name"], "")
                res["added"] += 1
            else:
                res["filled"] += 1
            fields = {"appearance": one(j.get("appearance"), 700), "personality": one(j.get("personality"), 300), "bio": one(j.get("bio"), 1000), "address": one(j.get("address"), 600)}
            for k, v in fields.items():
                if v and not str(ch.get(k) or "").strip():
                    ch[k] = v
            found_outfits = _card_outfits(j.get("outfits"))
            ai_look = ch.pop("look_from_panel", False)
            if found_outfits and not ch.get("outfits"):      # the other sets of clothing become outfits; outfits already on the card are left as they are
                ch["outfits"] = found_outfits
                if ai_look and fields["appearance"]:       # the short look read from the status panel may name several sets: the card's one-outfit description replaces it
                    ch["appearance"] = fields["appearance"]
                s.setdefault("art", {})["outfits"] = True
                res["outfits"] += len(found_outfits)
            sp = one(j.get("species"), 40)
            if sp and not _is_human(sp) and not (ch.get("species") or "").strip():
                ch["species"] = sp
            aka = [one(a, 40) for a in (j.get("aka") if isinstance(j.get("aka"), list) else []) if one(a, 40) and one(a, 40).lower() != p["name"].lower()]
            if aka and not ch.get("aka"):
                ch["aka"] = (p["aka"] + [a for a in aka if a not in p["aka"]])[:6]
            lst = ch.setdefault("events", [])
            for e in (j.get("events") if isinstance(j.get("events"), list) else [])[:20]:
                txt = one((e or {}).get("event"), 400) if isinstance(e, dict) else ""
                if txt and not any(x["text"].lower() == txt.lower() for x in lst):
                    lst.append(_ev(one(e.get("when"), 30), txt, None, True))
                    res["events"] += 1
            del lst[:-MAX_EVENTS]
            store.save_story(s)
            res["slugs"].append(ch["slug"])
        if job is not None:
            job["done"] = i + 1
    store.save_story(s)
    return res


def _cards_note(r: dict) -> str:
    bits = [f"{r['added']} new" if r["added"] else "", f"{r['filled']} existing filled in" if r["filled"] else ""]
    msg = f"Character cards: {', '.join(b for b in bits if b) or 'none built'}, {r['events']} key events carried over."
    if r.get("outfits"):
        msg += f" {r['outfits']} other outfit{'s were' if r['outfits'] != 1 else ' was'} added for characters with more than one set of clothing (see each character's Images tab; outfits are now on for this story)."
    if r["failed"]:
        msg += (f" The AI helper did not return a card for {', '.join(r['failed'])} (it may have declined or answered badly). Try again with another AI, or build those cards in the Cast screen.")
    if r.get("scan_failed"):
        msg += " The check of the whole text for minor characters the first list missed did not work, so a few may be missing: add them in the Cast screen."
    return msg


def _summary_refused(reply: str, existing: str) -> bool:
    """The summary helper declined (or answered with nothing, or an apology, or a summary far shorter than the one it was given). Such an answer must never replace the memory."""
    t = (reply or "").strip()
    if not t:
        return True
    if _REFUSAL_RE.search(t[:300]) and (len(t) < 1500 or len(t) * 2 < len(existing)):
        return True
    return len(existing) > 2000 and len(t) * 3 < len(existing)


# What an import left undone (summary parts the AI declined, cards it did not return), kept in memory so another AI can finish it: story id -> {"parts": [(number, text)], "total", "cards": [names], "text", "panel", "nsfw"}.
_import_redo: dict[str, dict] = {}


def _remember_redo(sid: str, **info) -> dict | None:
    """Store what is left to redo (the newest few imports only) and describe it for the screen."""
    cur = _import_redo.setdefault(sid, {"parts": [], "total": 0, "cards": [], "text": "", "panel": "", "nsfw": False, "savepoint": ""})
    cur.update(info)
    while len(_import_redo) > 4:
        _import_redo.pop(next(iter(_import_redo)))
    if not cur["parts"] and not cur["cards"]:
        _import_redo.pop(sid, None)
        return None
    return {"parts": [n for n, _t in cur["parts"]], "total": cur["total"], "cards": list(cur["cards"])}


async def _cards_task(job: dict, sid: str, prov, model, full_text: str, panel: str, spid: str = "") -> None:
    try:
        usage.set_ctx(sid, "import cards")
        r = await _build_cards_from_save(sid, prov, model, job, full_text, panel)
        _refresh_save(spid, sid, r["slugs"])
        job["result"] = {"message": _cards_note(r), "redo": _remember_redo(sid, cards=r["failed"], text=full_text, panel=panel, savepoint=spid), **r}
        job["status"] = "done"
    except HTTPException as e:
        job["status"], job["error"] = "error", str(e.detail)
    except Exception as e:
        job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
    job["current"] = ""

CAST_SYSTEM = ("You read the tracker / status panel at the end of a story's last turn (it may list KEY CHARACTERS or a character roster). Reply with ONLY a JSON list of the named people it describes, "
               "[{\"name\": \"Full Name\", \"look\": \"visual description if the text gives one (age, hair, eyes, build), else empty\", \"bio\": \"one or two short sentences: who they are, their role and relationship, as the text states\"}] "
               "(at most 15; [] if there are none). Only real named characters the text describes; never the player's own character; never invent anything.")


async def _discover_cast(s: dict, cfg: dict, shown: str) -> int:
    """Characters listed in an imported save's panel (e.g. KEY CHARACTERS) join the cast with their bio. Existing cast members keep their look and only get an empty bio filled. Returns how many were added."""
    prov, model = _role(cfg, s, "recaps", "side panel")
    out = await providers.complete(prov, model, _adult_sys(CAST_SYSTEM, bool(s.get("nsfw"))), [{"role": "user", "content": f"PLAYER'S CHARACTER: {prompting.player_name(s)}\n\nTEXT:\n{shown[:6000]}"}],
                                   temperature=0.1, max_tokens=1800, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    items, added = _json_in(out), 0
    if not isinstance(items, list):
        return 0
    me = (prompting.player_name(s) or "").lower()
    for it in items[:15]:
        name = characters.clean_name(str((it or {}).get("name") or "")) if isinstance(it, dict) else ""
        if not name or name.lower() == me:
            continue
        existing = next((c for c in s["cast"] if c["name"].lower() == name.lower() or c["name"].lower().split()[0] == name.lower().split()[0] and len(name.split()) == 1), None)
        if existing is None:
            ch = _ensure_char(s, name, str(it.get("look") or "")[:400])
            if ch["appearance"]:
                ch["look_from_panel"] = True
            added += 1
        else:
            ch = existing
            if not (ch.get("appearance") or "").strip() and str(it.get("look") or "").strip():
                ch["appearance"], ch["look_from_panel"] = str(it["look"]).strip()[:400], True
        if not (ch.get("bio") or "").strip() and str(it.get("bio") or "").strip():
            ch["bio"] = str(it["bio"]).strip()[:600]
    return added


async def _discover_trackers(s: dict, cfg: dict, shown: str) -> int:
    """Create the trackers that an imported save's status panel needs but the story lacks (affection, health, money…). Returns how many were added."""
    prov, model = _role(cfg, s, "recaps", "side panel")
    have = tracker.field_lines(tracker.active_fields(s))
    out = await providers.complete(prov, model, tracker.DISCOVER_SYSTEM, [{"role": "user", "content": f"ALREADY TRACKED:\n{have}\n\nTEXT:\n{shown[:5000]}"}],
                                   temperature=0.1, max_tokens=900, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    new = _json_in(out)
    if not isinstance(new, list):
        return 0
    sb = s.setdefault("sidebar", tracker.default_sidebar())
    old = list(sb.get("custom") or [])
    merged = tracker.clean_custom(old + [f for f in new if isinstance(f, dict)][:10], old)
    added = len(merged) - len(old)
    if added > 0:
        if sb.get("mode") == "prompt" and not old:      # from here on the ticked fields count: tick what the save's own panel already filled in
            sb["fields"] = [f["id"] for f in tracker.active_fields(s)]
        sb["custom"] = merged
        if not sb.get("fields"):
            sb["fields"] = tracker.default_sidebar()["fields"]
    return max(added, 0)


async def _seed_tracker_from_import(s: dict, panel: str = "") -> None:
    """A story just imported starts with the side panel as the save left it: first the panel printed in the last turns (or the one the player pasted) is read,
    then the AI fills what is still empty from the pasted panel, the summary and the last turns. Best effort: the story is usable without it."""
    try:
        cfg = store.load_config()
        tracker.rebuild(s)
        last = next((t["text"] for t in reversed(s.get("turns") or []) if t["role"] == "assistant"), "")
        shown = panel.strip() or "\n\n".join(b.strip() for b in _FENCE_RE.findall(last) if b.strip())      # the tracker blocks the last turn ends with (``` fenced, of any kind)
        if shown:
            try:
                await _discover_cast(s, cfg, shown)
            except Exception as e:
                bugreport.note("import", f"cast from panel: {e}", story=s.get("id"), error=e.__class__.__name__)
        if shown and (s.get("sidebar") or {}).get("mode") != "ai":
            await _discover_trackers(s, cfg, shown)         # values the save's panel shows that this app does not track yet get their own trackers
            tracker.rebuild(s)
        tr = s["tracker"]
        mode = tracker.effective_mode(s.get("sidebar") or {})
        if mode == "prompt" and not panel.strip() and any(tr.get(k) for k in ("scene", "me", "chars")):
            store.save_story(s)
            return                      # the narrator's own panel was read from the last turn: nothing more to do
        def has_value(f):
            sec, k = f["id"].split(".")
            return k in tr.get(sec, {}) if sec != "chars" else any(k in c for c in tr.get("chars", {}).values())
        miss = [f for f in tracker.askable(tracker.active_fields(s)) if not has_value(f)]
        if miss and (s.get("turns") or shown):
            await _fill_fields(s, cfg, miss, shown)
        store.save_story(s)
    except Exception as e:
        bugreport.note("import", f"side panel start: {e}", story=s.get("id"), error=e.__class__.__name__)


async def _fill_fields(s: dict, cfg: dict, fields: list[dict], panel: str = "") -> None:
    prov, model = _role(cfg, s, "recaps", "side panel")
    recent = "\n\n".join(("PLAYER: " if t["role"] == "user" else "NARRATOR: ") + _for_tracker(prompting.move_text(t), 3500) for t in s["turns"][-6:])
    names = ", ".join(c["name"] for c in s.get("cast") or [] if c.get("name") and not c.get("player"))
    user = (f"TRACKED FIELDS:\n{tracker.field_lines(fields)}\n\n" + (f"CHARACTERS (give each their own values for the per-character fields): {names}\n\n" if names else "")
            + (f"STATUS PANEL AT THE END OF THE STORY (the player's own record: its values are the truth, use them exactly):\n{panel[:4000]}\n\n" if panel.strip() else "")
            + f"STORY SO FAR (summary):\n{s.get('summary', '')[-6000:]}\n\nRECENT TURNS:\n{recent}")
    out = await providers.complete(prov, model, tracker.BUILD_SYSTEM, [{"role": "user", "content": user}], temperature=0.1, max_tokens=1500,
                                   num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    patch = _json_in(out)
    bad: list = []
    tracker.apply_patch(s, patch if isinstance(patch, dict) else {}, len(s["turns"]) // 2, bad)
    if bad:
        tracker.apply_patch(s, await _repair_values(prov, model, cfg, s, bad), len(s["turns"]) // 2)
    s["tracker"]["changes"] = []        # an initial fill is not a "change"


class AssistIn(BaseModel):
    label: str
    scope: str = ""
    story_id: str | None = None
    title: str = ""
    base_prompt: str = ""
    provider: str | None = None
    model: str | None = None


@app.post("/api/tracker-assist")
async def tracker_assist(body: AssistIn):
    """The helper AI suggests how a custom tracker should work (type, range, options, what it means) from its name. Nothing is saved."""
    label = body.label.strip()
    if not label:
        raise HTTPException(400, "Type a name for the tracker first.")
    cfg = store.load_config()
    s = _story(body.story_id) if body.story_id else None
    prov, model = _pick(cfg, body.provider, body.model) if (body.provider and body.model) else _role(cfg, s, "recaps", "side panel")
    usage.set_ctx(body.story_id, "side panel")
    prompt = (s["base_prompt"] if s else body.base_prompt)[:5000]
    ttl = s["title"] if s else body.title
    out = await providers.complete(prov, model, tracker.ASSIST_SYSTEM, [{"role": "user", "content": f"Tracker name: {label}\nStory: {ttl}\n\n{prompt}"}],
                                   temperature=0.2, max_tokens=400, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    d = _json_in(out)
    got = tracker.clean_custom([{**(d if isinstance(d, dict) else {}), "label": label}])
    if not got or not isinstance(d, dict):
        raise HTTPException(502, "The AI didn't return a usable suggestion. Choose the type yourself, or try again.")
    f = got[0]
    f["scope"] = d.get("scope") if d.get("scope") in tracker.SCOPES else body.scope or f["id"].split(".")[0]
    return f


async def _decide_schema(s: dict) -> None:
    cfg = store.load_config()
    prov, model = _role(cfg, s, "recaps", "side panel")
    out = await providers.complete(prov, model, tracker.SCHEMA_SYSTEM, [{"role": "user", "content": f"{s['title']}\n\n{s['base_prompt'][:9000]}"}],
                                   temperature=0.3, max_tokens=900, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    schema = tracker.clean_schema(_json_in(out))
    if not schema:
        raise HTTPException(502, "The AI didn't return usable fields. Try again.")
    s["sidebar"]["schema"] = schema


@app.post("/api/stories/{sid}/sidebar/schema")
async def redecide_schema(sid: str):
    s = _story(sid)
    await _decide_schema(s)
    s["sidebar"]["mode"] = "ai"
    tracker.rebuild(s)
    store.save_story(s)
    return s


@app.post("/api/stories/{sid}/sidebar/build")
async def build_tracker(sid: str, fresh: bool = False):
    """Fill the side panel from the story so far (the memory summary and the latest replies). Uses the AI when the story has no status panel.
    fresh=true first forgets the values of the story's own trackers and reads them again (use it to correct a panel that went wrong)."""
    s, cfg = _story(sid), store.load_config()
    store.snapshot_story(sid, "before side panel build")
    tracker.rebuild(s)
    if fresh:
        tracker.clear_custom_values(s)
    if tracker.effective_mode(s["sidebar"]) != "prompt" and not any(s["tracker"][k] for k in ("scene", "me", "chars")):
        fields = tracker.active_fields(s)
        prov, model = _role(cfg, s, "recaps", "side panel")
        recent = "\n\n".join(("PLAYER: " if t["role"] == "user" else "NARRATOR: ") + _for_tracker(prompting.move_text(t), 3500) for t in s["turns"][-6:])
        user = f"TRACKED FIELDS:\n{tracker.field_lines(fields)}\n\nSTORY SO FAR (summary):\n{s.get('summary', '')[-6000:]}\n\nRECENT TURNS:\n{recent}"
        out = await providers.complete(prov, model, tracker.BUILD_SYSTEM, [{"role": "user", "content": user}], temperature=0.1, max_tokens=1500,
                                       num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
        patch = _json_in(out)
        bad: list = []
        tracker.apply_patch(s, patch if isinstance(patch, dict) else {}, len(s["turns"]) // 2, bad)
        if bad:
            tracker.apply_patch(s, await _repair_values(prov, model, cfg, s, bad), len(s["turns"]) // 2)
        s["tracker"]["changes"] = []     # an initial fill is not a "change"
    elif tracker.custom_fields(s) and s["turns"]:
        def has_value(f):
            sec, k = f["id"].split(".")
            return k in s["tracker"][sec] if sec != "chars" else any(k in c for c in s["tracker"]["chars"].values())
        miss = [f for f in tracker.custom_fields(s) if not has_value(f)]
        if miss:
            await _fill_fields(s, cfg, miss)
    store.save_story(s)
    return s


# ---------------- local models: start/stop on demand (Settings -> Local models) ----------------
@app.get("/api/runtime")
async def runtime_status():
    return await localrt.status()


class RuntimeSelectIn(BaseModel):
    story_id: str | None = None


@app.post("/api/runtime/select")
async def runtime_select(body: RuntimeSelectIn):
    """A story was opened or its AI choices changed. If auto-management is on, load what it needs and release what nothing needs."""
    cfg = store.load_config()
    if body.story_id and cfg.get("ctx_auto", True):          # a local narrator that was never measured: find its best window now, before the first move
        prov, model = _role(cfg, s_ := _story(body.story_id), "story")
        if _layered_on(cfg, prov, s_) and not localai.facts(model).get("window"):
            _measure_window(cfg, prov, model)
            return {"managed": False, "measuring": model}
    if not (cfg.get("rt_text") or cfg.get("rt_comfy")) or not body.story_id:
        return {"managed": False}
    s = _story(body.story_id)
    needed = []
    for role in ("story", "recaps", "small", "replies"):
        try:
            prov, model = _role(cfg, s, role)
        except HTTPException:
            continue
        if prov["type"] == "ollama" and model not in needed:
            needed.append(model)
    try:
        needs_comfy = _img_provider(cfg, None, s)["type"] == "comfyui"
    except HTTPException:
        needs_comfy = False
    return {"managed": True, **(await localrt.select(needed, needs_comfy))}


@app.post("/api/runtime/free")
async def runtime_free():
    """Unload local text models and stop (or free) ComfyUI right now."""
    return await localrt.free_all()


# ---------------- usage & cost ----------------
@app.get("/api/usage")
def usage_report(days: int = 30, story: str | None = None):
    """Token use and ESTIMATED cost, grouped by story, job, model and day. days=0 means all time."""
    cfg = store.load_config()
    since = time.time() - days * 86400 if days else 0
    titles = {s["id"]: s["title"] for s in store.list_stories()}
    return usage.report(cfg, since, titles, story)


@app.put("/api/prices")
def put_prices(body: dict):
    """Your own prices ($ per 1M tokens: match, input, output, cache_read; images: kind "image", match, per_image). They win over the built-in ones."""
    cfg = store.load_config()
    rows = []
    for r in body.get("prices", []):
        if not str(r.get("match", "")).strip():
            continue
        row = {"match": str(r["match"]).strip()}
        if r.get("kind") == "image":
            row.update(kind="image", per_image=float(r.get("per_image") or 0))
        else:
            row.update(input=float(r.get("input") or 0), output=float(r.get("output") or 0))
            if r.get("cache_read") not in (None, ""):
                row["cache_read"] = float(r["cache_read"])
        rows.append(row)
    cfg["prices"] = rows
    store.save_config(cfg)
    return {"prices": rows}


# ---------------- home screen: covers, descriptions, importing a whole story ----------------
class HomeIn(BaseModel):
    description: str | None = None
    title: str | None = None            # rename the story (the saved files keep their id, so nothing else moves)


@app.put("/api/stories/{sid}/home")
def set_home_card(sid: str, body: HomeIn):
    s = _story(sid)
    if body.description is not None:
        s["description"] = body.description.strip()
    if body.title is not None:
        title = " ".join(body.title.split())[:120]
        if not title:
            raise HTTPException(400, "A story needs a title.")
        s["title"] = title
    store.save_story(s)
    return s


def _save_cover(s: dict, data: bytes, ext: str) -> None:
    folder = store.PORTRAITS / s["id"]
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("cover.*"):
        old.unlink()
    (folder / f"cover.{ext}").write_bytes(data)
    s["cover"] = f"/portraits/{s['id']}/cover.{ext}?v={int(time.time())}"
    store.save_story(s)


@app.post("/api/stories/{sid}/cover")
async def upload_cover(sid: str, request: Request):
    """Body is the raw image file: the picture shown on this story's Home card."""
    s = _story(sid)
    ext = IMAGE_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip())
    data = await request.body()
    if not ext or not data or len(data) > MAX_IMAGE:
        raise HTTPException(415, "Use a PNG, JPEG, WebP or GIF image under 8 MB")
    _save_cover(s, data, ext)
    return s


@app.delete("/api/stories/{sid}/cover")
def delete_cover(sid: str):
    s = _story(sid)
    for old in (store.PORTRAITS / sid).glob("cover.*"):
        old.unlink()
    s["cover"] = ""
    store.save_story(s)
    return s


async def _cover_text(s: dict, cfg: dict, prov: dict) -> str:
    """The picture description the text model writes for the story's cover (tags or sentences, to suit the picture maker)."""
    tprov_model = _role(cfg, s, "recaps", "cover art")
    tags = _wants_tags(prov)
    system = ("You write one prompt for an image generator: key art for the cover of an interactive story. Show the setting and the main "
              "character or characters in a striking, cinematic composition framed for a tall portrait (vertical) cover. No text, letters, logos or UI. Keep it safe for work: no nudity or explicit content. "
              + ("Reply with ONE line of comma-separated lowercase Danbooru-style tags (subject count first, hair, eyes, clothing, pose, setting, lighting, framing). No names, no sentences."
                 if tags else "Reply with 2 or 3 descriptive sentences. No names of real people.") + " Output only the prompt.")
    basis = (s.get("description") or "") + "\n\n" + s["base_prompt"][:5000] + ("\n\nCharacters:\n" + "\n".join(f"{c['name']}: {c['appearance']}" for c in s["cast"][:6] if c.get("appearance")) if s.get("cast") else "")
    return (await providers.complete(tprov_model[0], tprov_model[1], system, [{"role": "user", "content": basis}], temperature=0.8, max_tokens=300,
                                     num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip().strip('"')


def _cover_prompt(s: dict, prov: dict, text: str) -> str:
    """The full prompt sent to the picture maker: the story's art style, plus the (editable) cover description."""
    art = s["art"]
    if _wants_tags(prov):
        return ", ".join(x for x in (images.plain(art.get("direction") or "").strip(), "masterpiece, best quality, cover art, vertical composition, portrait orientation", text) if x)
    return "\n\n".join(x for x in (images.plain(art.get("direction") or "").strip(), text, images.SAFE_LINE) if x)


def _cover_provider(cfg: dict, s: dict, provider: str | None, model: str | None) -> dict:
    """The picture maker for a cover: the one chosen in the cover dialog (any picture service and model, so different ones can be tried), else the story's own."""
    if not provider:
        return _img_provider(cfg, None, s)
    prov = next((p for p in cfg.get("image_providers", []) if p["id"] == provider), None)
    if not prov:
        raise HTTPException(400, "That picture maker is not set up. Choose another one, or set it up under 🖼 Picture makers.")
    usage.set_ctx(s.get("id"), "pictures")
    if model:
        prov = {**prov, "model": model}
    if prov.get("type") == "comfyui" and _is_flux_model(prov.get("model", "")):
        return {**_flux_provider(cfg, s, prov["model"]), "id": prov["id"]}
    return prov


@app.get("/api/stories/{sid}/cover/prompt")
def get_cover_prompt(sid: str):
    """The last cover picture description (written by the text model or edited by the player), or ''. Also the picture maker last used for a cover."""
    s = _story(sid)
    return {"prompt": s.get("cover_prompt", ""), "maker": s.get("cover_maker") or {}}


@app.post("/api/stories/{sid}/cover/describe")
async def describe_cover(sid: str):
    """Have the text model write the cover's picture description from the story prompt, so the player can read and edit it before anything is drawn."""
    s, cfg = _story(sid), store.load_config()
    text = await _cover_text(s, cfg, _img_provider(cfg, None, s))
    s = _story(sid)
    s["cover_prompt"] = text
    store.save_story(s)
    return {"prompt": text}


class CoverCandIn(BaseModel):
    prompt: str = ""                 # the cover description (as edited by the player); empty = have the text model write one first
    count: int = 4
    fresh: bool = True               # false = add to the options already drawn
    provider: str = ""               # the picture service to draw with (empty = the story's own maker) and its model: lets different makers be tried for a cover
    model: str = ""


@app.post("/api/stories/{sid}/cover/candidates")
async def cover_candidates(sid: str, body: CoverCandIn):
    """Draw several candidate cover pictures (default 4) from the editable description. Nothing changes on the card until .../cover/choose."""
    s, cfg = _story(sid), store.load_config()
    prov = _cover_provider(cfg, s, body.provider.strip() or None, body.model.strip() or None)
    s["cover_maker"] = {"provider": body.provider.strip(), "model": body.model.strip()} if body.provider.strip() else {}
    store.save_story(s)
    count, text = max(1, min(int(body.count), 8)), body.prompt.strip()
    job = _new_job("cover", sid, count)
    job["result"] = {"candidates": [], "prompt": text}
    folder = store.PORTRAITS / sid / "_cover_candidates"

    async def work(j: dict) -> None:
        st = _story(sid)
        txt = text
        if not txt:
            j["current"] = "Writing the picture description…"
            txt = await _cover_text(st, cfg, prov)
        st["cover_prompt"] = txt
        store.save_story(st)
        j["result"]["prompt"] = txt
        prompt, negative = _cover_prompt(st, prov, txt), st["art"].get("negative", "")
        if body.fresh:
            shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            j["current"] = f"Drawing option {i + 1} of {count}…"
            try:
                data, ext = await images.generate(prov, prompt, negative, "portrait")     # covers are portrait, like the cards on the Home screen
            except images.ImageError as e:
                raise HTTPException(502, str(e))
            f = folder / f"cand-{int(time.time() * 1000)}-{i}.{ext}"
            f.write_bytes(data)
            j["result"]["candidates"].append(f"/portraits/{sid}/_cover_candidates/{f.name}")
            j["done"] = i + 1

    asyncio.create_task(_run_job(job, work))
    return {"job": job["id"]}


class CoverChooseIn(BaseModel):
    url: str


@app.post("/api/stories/{sid}/cover/choose")
def choose_cover(sid: str, body: CoverChooseIn):
    """Use one of the drawn options as the story's Home card picture and discard the rest."""
    s = _story(sid)
    if not body.url.split("?")[0].startswith(f"/portraits/{sid}/_cover_candidates/"):
        raise HTTPException(404, "That is not one of this story's cover options")
    f = _portrait_file(body.url)
    if not f:
        raise HTTPException(404, "That option is gone. Draw new ones.")
    data = f.read_bytes()
    _save_cover(s, data, images.sniff(data)[0])
    shutil.rmtree(store.PORTRAITS / sid / "_cover_candidates", ignore_errors=True)
    _auto_animate(sid, s["cover"], replace=True)
    return s


@app.post("/api/stories/{sid}/description/generate")
async def generate_description(sid: str):
    """A short blurb for the Home card, written from the story prompt (and the story so far)."""
    s, cfg = _story(sid), store.load_config()
    prov, model = _role(cfg, s, "recaps", "description")
    basis = _plain_prompt(prov, s["base_prompt"])[:6000] + (("\n\nStory so far:\n" + s["summary"][-1500:]) if s.get("summary") else "")
    out = await providers.complete(prov, model, "Write a 1 to 2 sentence blurb (under 40 words) for a story's menu card: the setting, the premise and the tone, in present tense. "
                                   "No spoilers, no markdown, no quotes. Output only the blurb.", [{"role": "user", "content": f"Title: {s['title']}\n\n{basis}"}],
                                   temperature=0.6, max_tokens=200, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    s = _story(sid)
    s["description"] = out.strip().strip('"')
    store.save_story(s)
    return s


class ImportTextIn(BaseModel):
    title: str = ""
    subtitle: str = ""
    source_story_id: str | None = None
    into_story_id: str | None = None
    base_prompt: str = ""
    avatar: dict[str, str] = {}
    user_notes: str = ""
    text: str                           # the whole story so far (or a long part of it)
    status_panel: str = ""              # optional; otherwise the last ```Info block in the text is used
    keep_last: int = 6                  # labelled PLAYER:/NARRATOR: text: this many final messages stay word for word
    provider: str | None = None         # the AI that writes the summary (the player's choice)
    model: str | None = None
    build_cards: bool = False           # the AI helper builds character cards from the whole text
    nsfw: bool = False                  # adult content: the story's adult setting on, and the helper AI carries explicit events over uncensored
    keep_save: bool = True              # keep a copy of the finished import, to fork new stories from it later without any AI work


def _chunks(text: str, size: int = 14000) -> list[str]:
    """Cut text into parts of about `size` characters at paragraph breaks (a paragraph that is too long is cut at a line end or a sentence end)."""
    def cut(para: str) -> int:
        window = para[:size]
        for sep in ("\n", ". ", "! ", "? ", " "):
            k = window.rfind(sep, size // 2)
            if k > 0:
                return k + len(sep)
        return size
    out, cur = [], ""
    for para in re.split(r"\n\s*\n", text):
        while len(para) > size:             # one enormous paragraph (or a text with no blank lines)
            if cur:
                out.append(cur); cur = ""
            k = cut(para)
            out.append(para[:k]); para = para[k:]
        if len(cur) + len(para) + 2 > size and cur:
            out.append(cur); cur = ""
        cur += ("\n\n" if cur else "") + para
    if cur.strip():
        out.append(cur)
    return out


_INFO_RE = re.compile(r"```info\b.*?```", re.IGNORECASE | re.DOTALL)

DERIVE_PROMPT_SYSTEM = (
    "You are given a story that was played elsewhere (an interactive story narrated by an AI, or a story told as plain text): a summary of what happened, the beginning, and the most recent text. "
    "It comes without a story prompt. Write the story prompt a narrator AI needs to continue it well, in second person to the narrator, with short headings and bullet points: "
    "the opening line (who the narrator is and who the player is; write {user} for the player's character), World (concrete facts the text shows: places, rules, powers, technology, tone), "
    "Main characters (name, role, how they talk, what they want, their relationship to {user}; only characters in the text), The player ({user}'s role and situation now), "
    "Rules (rules and consistency facts the text clearly establishes, secrets and open plot threads), Writing style (person, tense, typical reply length, tone, how dialogue is set out, "
    "and any recurring status line or format used in the text, copied exactly), and Where the story stands (one short paragraph). "
    "Use ONLY what the text shows; never invent plot, characters or rules. Never describe what {user} says, thinks or does. About 600 to 1500 words. "
    "Also choose a title (two to five words), a one-line subtitle, and the player character's name if the text makes it clear (otherwise an empty string). "
    'Reply with ONLY JSON: {"title": "...", "subtitle": "...", "player_name": "...", "prompt": "..."}.')


async def _derive_prompt(cfg: dict, prov, model, summary: str, opening: str, recent: str, adult: bool = False) -> dict:
    """A story prompt written from the story itself (for a save brought over from another app that has none)."""
    usage.set_ctx(None, "import prompt")
    user = f"SUMMARY OF WHAT HAPPENED:\n{summary[:14000] or '(none)'}\n\nTHE BEGINNING:\n{opening}\n\nTHE MOST RECENT TEXT:\n{recent}"
    out = await providers.complete(prov, model, _adult_sys(DERIVE_PROMPT_SYSTEM, adult), [{"role": "user", "content": user}], temperature=0.3, max_tokens=4000, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})
    j = _json_in(out)
    if not isinstance(j, dict) or len(str(j.get("prompt", "")).strip()) < 200:
        raise RuntimeError("The AI could not write a story prompt from this text. Paste a prompt yourself, or pick a different AI and try again.")
    return {"prompt": str(j["prompt"]).strip(), "title": " ".join(str(j.get("title", "")).split())[:80] or "Imported story", "subtitle": " ".join(str(j.get("subtitle", "")).split())[:160],
            "player_name": " ".join(str(j.get("player_name", "")).split())[:60]}


def _story_file_in(text: str) -> dict | None:
    """The pasted text is one of this app's own story files (a backup, a snapshot or a copy of the story's .json): the whole story, ready to bring back as it was."""
    t = (text or "").strip()
    if not t.startswith("{"):
        return None
    try:
        d = json.loads(t)
    except ValueError:
        return None
    return d if isinstance(d, dict) and isinstance(d.get("turns"), list) and isinstance(d.get("cast"), list) and "base_prompt" in d and d.get("id") else None


def _restore_story_file(d: dict) -> dict:
    """Bring back a story from its saved file. Its own id again when that is free (its kept pictures belong to that id); otherwise as a copy with a new id and a copy of its pictures."""
    old = re.sub(r"[^a-z0-9]", "", str(d["id"]).lower())[:24] or "x"
    if (store.STORIES / f"{old}.json").exists():
        raw, new = json.dumps(d, ensure_ascii=False), uuid.uuid4().hex[:12]
        raw = raw.replace(f"/portraits/{old}/", f"/portraits/{new}/").replace(f"/images/{old}/", f"/images/{new}/")
        d = json.loads(raw)
        for base in (store.PORTRAITS, store.IMAGES):
            if (base / old).is_dir() and not (base / new).exists():
                shutil.copytree(base / old, base / new)
        d["title"] = f"{d.get('title', 'Story')} (restored copy)"
        old = new
    d["id"], d["updated"] = old, time.time()
    _strip_missing_pictures(d)
    store.save_story(d)
    return _story(old)


@app.post("/api/stories/import-text")
async def import_story_text(body: ImportTextIn):
    """Import a whole story played elsewhere. A background job summarizes it in parts with the chosen AI, then builds the story."""
    cfg = store.load_config()
    src = _story(body.source_story_id) if body.source_story_id else None
    derive = not (body.base_prompt.strip() or src or body.into_story_id)       # no prompt at all (text brought from another app): the AI writes one from the text
    if len(body.text.strip()) < 20:
        raise HTTPException(400, "Paste the story text first.")
    if (saved := _story_file_in(body.text)):          # this app's own story file: restore it whole (no summarizing, nothing guessed)
        job = _new_job("import", "", 0)
        s = _restore_story_file(saved)
        kept_warnings: list = []
        kept = _keep_save(s["id"], kept_warnings) if body.keep_save else ""
        job["status"], job["result"] = "done", {"story_id": s["id"], "save_point": kept, "warnings": ["This was one of the app's own story files, so the whole story was restored as it was (turns, memory, characters, lore)."
                                                                                  + ("" if (store.PORTRAITS / s["id"]).exists() else " Its pictures were not kept, so they show as empty until redrawn.")] + kept_warnings,
                                                  "summary_chars": len(s.get("summary") or ""), "prompt_written": False}
        return job
    prov, model = _pick(cfg, body.provider, body.model)
    text, export_notes = importer.normalize_export(body.text.strip())          # a JSON / JSONL chat export (ChatGPT, Claude, SillyTavern...) becomes a PLAYER:/NARRATOR: transcript
    text = text.strip()
    recent, warnings = [], list(export_notes)
    synthetic_tail = False
    if importer.is_labelled(text):                         # labelled PLAYER:/NARRATOR: transcript (also You:/Assistant:, Human:/AI: ... as other apps write them)
        turns, parse_warnings = importer.parse_turns(text)
        warnings = list(export_notes) + parse_warnings
        keep = max(2, min(body.keep_last, len(turns)))
        keep -= keep % 2
        if keep and len(turns) > keep and turns[-keep]["role"] != "user":
            keep += 1
        older, recent = turns[:-keep] if keep else turns, turns[-keep:] if keep else []
        source = "\n\n".join(("PLAYER: " if t["role"] == "user" else "NARRATOR: ") + t["text"] for t in older)
    else:
        source, tail = importer.split_tail(text)           # plain prose: the last paragraphs stay word for word as the scene in progress, the rest is summarized
        if tail:
            recent, synthetic_tail = [{"role": "assistant", "text": tail}], True
    panel = body.status_panel.strip()
    if not panel:
        found = _INFO_RE.findall(text)
        panel = found[-1] if found else ""
    parts = _chunks(source) if source.strip() else []
    job = _new_job("import", "", len(parts))

    async def work(j: dict) -> None:
        usage.set_ctx(None, "import summary")
        summary = ""
        refused: list[tuple[int, str]] = []
        for i, part in enumerate(parts):
            j["current"] = f"Summarizing part {i + 1} of {len(parts)}"
            out = (await providers.complete(prov, model, _adult_sys(prompting.summary_system(), body.nsfw), [{"role": "user", "content": f"EXISTING SUMMARY:\n{summary or '(none yet)'}\n\nNEW EVENTS:\n{part}\n\nWrite the updated summary."}],
                                            temperature=0.3, max_tokens=3500, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip()
            if _summary_refused(out, summary):          # the AI declined this part: the memory keeps what it had, and the part is remembered so another AI can do it
                refused.append((i + 1, part))
                bugreport.note("import", f"summary part {i + 1} of {len(parts)} declined: {out[:120]}", error="refused")
            else:
                summary = out
            j["done"] = i + 1
        if parts and len(refused) == len(parts):
            raise RuntimeError(f"The AI helper declined to summarize {'the text' if len(parts) == 1 else 'any of the ' + str(len(parts)) + ' parts'} (it said: “{out[:140]}”). Nothing was imported. "
                               "Pick another AI under “AI helper” and try again" + ("" if body.nsfw else ", or tick “This save has adult content” if the story is adult") + ".")
        title, subtitle, avatar, base_prompt, notes = body.title, body.subtitle, dict(body.avatar), body.base_prompt, []
        if derive:
            j["current"] = "Writing a story prompt from the text"
            d = await _derive_prompt(cfg, prov, model, summary, text[:5000], text[-6000:], adult=body.nsfw)
            base_prompt, title, subtitle = d["prompt"], title.strip() or d["title"], subtitle.strip() or d["subtitle"]
            if d["player_name"] and not (avatar.get("name") or "").strip():
                avatar["name"] = d["player_name"]
            notes.append("No story prompt was given, so the AI wrote one from your text. Read it and fix anything wrong under ✏️ Edit story, because the narrator follows it every turn."
                         + ("" if avatar.get("name") else " The text does not say who the player is: set your character under 🧰 → Avatar."))
        j["current"] = "Building the story"
        res = import_story(ImportIn(nsfw=body.nsfw, prompt_derived=derive, title=title, subtitle=subtitle, source_story_id=body.source_story_id, into_story_id=body.into_story_id, base_prompt=base_prompt,
                                    avatar=avatar, user_notes=body.user_notes, summary=summary, status_panel=panel,
                                    recent_turns="\n\n".join(("PLAYER: " if t["role"] == "user" else "NARRATOR: ") + t["text"] for t in recent)))
        j["current"] = "Reading the side panel"
        await _seed_tracker_from_import(res["story"], panel)
        rw = [w for w in res["warnings"] if not (synthetic_tail and w.startswith("Recent turns started with a narrator message"))]
        failed_cards: list[str] = []
        spid = _keep_save(res["story"]["id"], notes) if body.keep_save else ""      # kept before the cards, so a stop or crash there loses nothing already paid for
        if body.build_cards:
            j["current"], j["done"], j["total"] = "Building character cards", 0, 1
            try:
                cr = await _build_cards_from_save(res["story"]["id"], prov, model, j, text, panel)
                failed_cards = cr["failed"]
                notes.append(_cards_note(cr))
                _refresh_save(spid, res["story"]["id"], cr["slugs"])
            except Exception as e:       # the story itself is fine: only the cards failed
                notes.append(f"The character cards could not be built: {str(e)[:300] or e.__class__.__name__}")
        redo = _remember_redo(res["story"]["id"], parts=refused, total=len(parts), cards=failed_cards, text=text if failed_cards else "", panel=panel, nsfw=body.nsfw, savepoint=spid)
        if refused:
            nums = ", ".join(str(n) for n, _t in refused)
            notes.insert(0, f"⚠ The AI helper declined to summarize part{'s' if len(refused) > 1 else ''} {nums} of {len(parts)}, so the story's memory is missing what happened there (everything else was summarized). "
                            "You can give " + ("those parts" if len(refused) > 1 else "that part") + " to another AI now.")
        j["result"] = {"story_id": res["story"]["id"], "save_point": spid, "warnings": notes + warnings + rw, "summary_chars": len(summary), "prompt_written": derive, "redo": redo}

    async def run() -> None:
        try:
            await work(job)
            job["status"] = "done"
        except HTTPException as e:
            job["status"], job["error"] = "error", str(e.detail)
        except Exception as e:
            job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
        job["current"] = ""

    asyncio.create_task(run())
    return job


class ImportRedoIn(BaseModel):
    provider: str | None = None
    model: str | None = None


@app.post("/api/stories/{sid}/import-redo")
async def import_redo(sid: str, body: ImportRedoIn):
    """Give what an import could not finish (summary parts the first AI declined, cards it did not return) to another AI. The declined parts are added to the memory as earlier events."""
    s0 = _story(sid)
    info = _import_redo.get(sid)
    if not info:
        raise HTTPException(404, "Nothing is waiting to be redone for this story (the app was restarted since the import). Add the missing events under 📝 Story → Memory, or build cards in the Cast screen.")
    cfg = store.load_config()
    prov, model = _pick(cfg, body.provider, body.model)
    job = _new_job("import-redo", sid, len(info["parts"]) + (1 if info["cards"] else 0))

    async def work(j: dict) -> None:
        usage.set_ctx(sid, "import redo")
        adult = bool(info["nsfw"]) or bool(s0.get("nsfw"))
        left, declined_out = [], ""
        summary = _story(sid).get("summary") or ""
        for n, part in list(info["parts"]):
            j["current"] = f"Summarizing part {n} of {info['total']}"
            out = (await providers.complete(prov, model, _adult_sys(prompting.summary_system(), adult), [{"role": "user", "content":
                    f"EXISTING SUMMARY:\n{summary or '(none yet)'}\n\nNEW EVENTS (these happened EARLIER in the story, in part {n} of {info['total']}, before the events the summary already covers: "
                    f"keep the existing summary, and put these in their right place in the timeline):\n{part}\n\nWrite the updated summary."}],
                    temperature=0.3, max_tokens=3500, num_ctx=cfg["num_ctx"], **{**_extras(cfg), "thinking": False})).strip()
            if _summary_refused(out, summary):
                left.append((n, part))
                declined_out = out
            else:
                summary = out
            j["done"] += 1
        msgs = []
        if len(left) < len(info["parts"]):
            st = _story(sid)
            st["summary"] = summary
            store.save_story(st)
            _refresh_save(info.get("savepoint", ""), sid)     # kept right away, in case the cards below fail
            msgs.append(f"{len(info['parts']) - len(left)} summary part(s) added to the memory.")
        cards_left, touched = list(info["cards"]), []
        if info["cards"]:
            j["current"] = "Building the missing cards"
            cr = await _build_cards_from_save(sid, prov, model, j, info["text"], info["panel"], only=info["cards"])
            cards_left = cr["failed"]
            msgs.append(_cards_note(cr))
            j["done"] += 1
            touched = cr["slugs"]
        _refresh_save(info.get("savepoint", ""), sid, touched)
        info["parts"], info["cards"] = left, cards_left
        if left:
            msgs.append(f"This AI also declined part{'s' if len(left) > 1 else ''} {', '.join(str(n) for n, _t in left)}" + (f" (it said: “{declined_out[:100]}”)" if declined_out else "") + ". You can try another AI.")
        j["result"] = {"message": " ".join(msgs) or "Nothing to do.", "redo": _remember_redo(sid)}

    async def run() -> None:
        try:
            await work(job)
            job["status"] = "done"
        except HTTPException as e:
            job["status"], job["error"] = "error", str(e.detail)
        except Exception as e:
            job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
        job["current"] = ""

    asyncio.create_task(run())
    return job


# ---------------- kept saves ("save points"): fork new stories from an imported save without any AI work (savepoints.py) ----------------
class ForkIn(BaseModel):
    title: str = ""


def _savepoint_list() -> list[dict]:
    out = []
    for m in savepoints.items():
        row = {**m, "source": "deleted", "source_title": ""}
        try:
            s = store.load_story(m["source_id"])
            row.update(source="unplayed" if savepoints.unplayed(s) else "played", source_title=s.get("title", ""))
        except (KeyError, OSError, ValueError):
            pass
        out.append(row)
    return out


def _savepoint(spid: str) -> tuple[dict, dict]:
    try:
        return savepoints.load(spid)
    except (KeyError, OSError, ValueError):
        raise HTTPException(404, "That kept save is not there any more.")


def _clean_backup(sid: str) -> tuple[dict, float] | None:
    """The newest automatic backup of a story that was taken before its first move was played: (story, when)."""
    for f in sorted((store.AUTO / sid).glob("*.json"), reverse=True) if (store.AUTO / sid).is_dir() else []:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if savepoints.unplayed(d):
                return d, f.stat().st_mtime
        except (OSError, ValueError, AttributeError):
            continue
    return None


def _was_imported(s: dict) -> bool:
    return bool(s.get("prompt_derived") or any(t.get("imported") for t in s.get("turns") or []) or (not s.get("turns") and (s.get("summary") or "").strip()))


@app.get("/api/save-points")
def list_save_points():
    return {"items": _savepoint_list()}


@app.get("/api/stories/{sid}/save-point")
def story_save_point(sid: str):
    """What a story's menu offers: its kept saves, and for an imported story without one, whether one can still be made."""
    s = _story(sid)
    kept = [m for m in _savepoint_list() if m["source_id"] == sid or m["id"] == s.get("savepoint")]
    can, when = "", 0
    if not kept:
        if savepoints.unplayed(s):
            can = "now"
        elif found := _clean_backup(sid):      # (a summary-only import leaves no other mark once it has been played: the backup is the evidence)
            can, when = "backup", found[1]
    return {"items": kept, "can": can, "when": when, "imported": _was_imported(s)}


@app.post("/api/stories/{sid}/save-point")
def keep_story_save_point(sid: str):
    """Keep a save point for a story imported earlier: the story as it is when it has not been played, otherwise the newest automatic backup from before its first move."""
    s = _story(sid)
    if savepoints.unplayed(s):
        meta = savepoints.create(s, "later")
    elif found := _clean_backup(sid):
        old, when = found
        old["id"] = sid
        _strip_missing_pictures(old)
        meta = savepoints.create(old, "backup", everything=False, saved_at=when)
    else:
        raise HTTPException(400, "This story has been played and no copy from before its first move is left, so there is nothing clean to keep.")
    return {"item": meta}


@app.post("/api/save-points/{spid}/fork")
def fork_save_point(spid: str, body: ForkIn):
    """A new story starting at the kept point. No AI is used."""
    _savepoint(spid)
    s = savepoints.fork(spid, body.title)
    s = _story(s["id"])
    if _strip_missing_pictures(s):
        store.save_story(s)
    return s


@app.post("/api/save-points/{spid}/update")
def update_save_point(spid: str):
    """Replace the kept save with the original story as it is now (only before that story's first move)."""
    meta, _ = _savepoint(spid)
    try:
        savepoints.update(spid, _story(meta["source_id"]))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"items": _savepoint_list()}


@app.post("/api/save-points/{spid}/add-pictures")
def add_save_point_pictures(spid: str):
    """Copy into the kept save the pictures its characters have gained in the original story since."""
    meta, _ = _savepoint(spid)
    n = savepoints.add_pictures(spid, _story(meta["source_id"]))
    return {"added": n, "items": _savepoint_list()}


@app.delete("/api/save-points/{spid}")
def delete_save_point(spid: str):
    _savepoint(spid)
    savepoints.delete(spid)
    return {"items": _savepoint_list()}


# ---------------- static UI ----------------
@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.mount("/portraits", StaticFiles(directory=store.PORTRAITS), name="portraits")
app.mount("/images", StaticFiles(directory=store.IMAGES), name="images")


# ---------------- continuity check: audit the whole story for contradictions, repair them minimally ----------------
CONTINUITY_SYSTEM = (
    "You are the continuity editor of an interactive story. You are given the story's rules (prompt), character cards, pinned facts, the memory summary and the story's "
    "turns, each marked [#n NARRATOR] or [#n PLAYER]. Audit EVERY turn you are given, not just the latest. Track characters, names, appearances, ages, personalities, "
    "relationships, locations, the timeline, events, powers, items, factions, lore, secrets, who knows what, injuries, deaths and the story's rules. "
    "Find ALL real contradictions: accidental retcons, timeline or location errors, impossible knowledge, character conflicts, broken cause and effect, "
    "and violations of the story's own rules or pinned facts. "
    "PRESERVE intentional changes (a death, a healed wound, new clothes, ageing, a revealed secret, a deliberate correction). "
    "When two statements conflict, prefer: explicit canon (the story prompt, pinned facts, character cards), then later deliberate corrections, then earlier established facts. "
    "Do NOT flag style, taste, pacing or things the story never stated. "
    "Repair each conflict with the SMALLEST logical change, and keep important content. A repair edits one NARRATOR turn: give 'find', a short passage copied EXACTLY, "
    "character for character, from that turn (it must occur in that turn exactly once, 5 to 300 characters), and 'replace', its corrected wording. "
    "If a repair would need a change to a PLAYER turn, to several turns, or to a rule or card, set fix to null (the player decides). "
    "If the conflict is in the memory summary, use target \"summary\" with 'find'/'replace' copied from the summary. "
    "Optionally give 'canon': one short sentence stating the corrected fact, to be pinned so it stays true. "
    'Reply with ONLY JSON: {"issues": [{"turns": [n, ...], "kind": "<character|timeline|location|knowledge|item|injury|relationship|rule|other>", '
    '"severity": "<major|minor>", "problem": "<one or two sentences naming what conflicts with what>", '
    '"fix": {"target": "turn", "turn": n, "find": "...", "replace": "..."} or null, "canon": "<optional>"}], "notes": "<one short sentence>"} '
    "(at most 25 issues, most important first; an empty list when the story is consistent).")

_cont_jobs: dict[str, str] = {}      # story id -> running job id


def _continuity_parts(s: dict, budget: int) -> tuple[str, list[str]]:
    """The fixed context (rules, cards, pinned facts, summary) and the turns cut into parts of about `budget` characters (the last two turns of a part repeat in the next)."""
    cast = "\n".join(f"- {c.get('name', '')}" + (f" ({c['species']})" if c.get("species") else "") + f": {c.get('appearance', '')[:400]} {c.get('bio', '')[:500]}".rstrip() for c in s.get("cast", []))
    head = (f"STORY RULES (the story prompt):\n{s.get('base_prompt', '')[:14000]}\n\nCHARACTER CARDS:\n{cast or '(none)'}\n\n"
            f"PINNED FACTS:\n" + ("\n".join(s.get("pinned_facts") or []) or "(none)") + (f"\n\nLORE ENTRIES (the story's own world notes; flag text that contradicts them):\n" + "\n".join(f"- {i['title']}: {i['text']}" for i in lore.get(s)["items"] if i.get("on", True))[:6000] if lore.get(s)["items"] else "") + (f"\n\nPLANNED STORY BEATS (the story's own schedule; flag a story that contradicts or has clearly drifted from it):\n{beats.prompt_context(s)}" if beats.prompt_context(s) else "") + f"\n\nMEMORY SUMMARY (older events; it may itself contain errors):\n{(s.get('summary') or '(none)')[:9000]}")
    lines = [f"[#{i} {'NARRATOR' if t['role'] == 'assistant' else 'PLAYER'}] {t['text']}" for i, t in enumerate(s["turns"])]
    parts, cur, size = [], [], 0
    for ln in lines:
        if cur and size + len(ln) > budget:
            parts.append("\n\n".join(cur))
            cur = cur[-2:] if len(cur) > 2 else []
            size = sum(len(x) for x in cur)
        cur.append(ln[:budget]); size += len(cur[-1])
    if cur:
        parts.append("\n\n".join(cur))
    return head, parts


def _continuity_budget(prov: dict, cfg: dict, head: str) -> int:
    if prov.get("type") == "ollama":        # a local model has a small window: cut the turns to fit it
        return max(6000, int(cfg.get("num_ctx", 8192)) * 3 - len(head) - 9000)
    return 300000


@app.get("/api/stories/{sid}/continuity/estimate")
def continuity_estimate(sid: str, role: str = "story"):
    s, cfg = _story(sid), store.load_config()
    prov, model = _role(cfg, s, "story" if role != "recaps" else "recaps", "continuity check")
    head, parts = _continuity_parts(s, 300000)
    head, parts = _continuity_parts(s, _continuity_budget(prov, cfg, head))
    chars = sum(len(p) + len(head) for p in parts)
    return {"model": f"{prov.get('name', prov['id'])}: {model}", "parts": len(parts), "tokens": chars // 4, "turns": len(s["turns"])}


class ContinuityIn(BaseModel):
    role: str = "story"


@app.post("/api/stories/{sid}/continuity/audit")
async def continuity_audit(sid: str, body: ContinuityIn):
    """Read the whole story (in parts when it is long) and list real contradictions with a minimal repair for each (a background job; poll /api/jobs/<id>).
    Nothing is changed by this; /continuity/apply makes the repairs the player ticks."""
    s, cfg = _story(sid), store.load_config()
    if len(s["turns"]) < 2:
        raise HTTPException(400, "There is nothing to check yet: play a few turns first.")
    if _cont_jobs.get(sid) and _jobs.get(_cont_jobs[sid], {}).get("status") == "running":
        raise HTTPException(409, "A continuity check is already running for this story.")
    prov, model = _role(cfg, s, "story" if body.role != "recaps" else "recaps", "continuity check")
    head, _ = _continuity_parts(s, 300000)
    head, parts = _continuity_parts(s, _continuity_budget(prov, cfg, head))
    job = _new_job("continuity", sid, len(parts))
    _cont_jobs[sid] = job["id"]

    async def run() -> None:
        usage.set_ctx(sid, "continuity check")
        try:
            issues, notes = [], []
            for n, part in enumerate(parts):
                job["current"] = f"Reading part {n + 1} of {len(parts)}"
                out = await providers.complete(prov, model, CONTINUITY_SYSTEM, [{"role": "user", "content": f"{head}\n\nTURNS (part {n + 1} of {len(parts)}):\n{part}"}],
                                               temperature=0.1, max_tokens=7000, num_ctx=cfg["num_ctx"], **_extras(cfg))
                j = _json_in(out)
                if not isinstance(j, dict):
                    raise RuntimeError("The AI's answer could not be read. Try again, or pick a different model.")
                issues += [x for x in (j.get("issues") or []) if isinstance(x, dict)]
                if j.get("notes"):
                    notes.append(str(j["notes"])[:300])
                job["done"] = n + 1
            fresh, clean, seen = _story(sid), [], set()
            for x in issues:
                turns = sorted({int(t) for t in (x.get("turns") or []) if str(t).lstrip("-").isdigit() and 0 <= int(t) < len(fresh["turns"])})
                prob = " ".join(str(x.get("problem", "")).split())[:500]
                if not prob or (tuple(turns), prob[:60]) in seen:
                    continue
                seen.add((tuple(turns), prob[:60]))
                fix, f = None, x.get("fix")
                if isinstance(f, dict) and str(f.get("find", "")).strip() and "replace" in f:
                    tgt = "summary" if f.get("target") == "summary" else "turn"
                    src, ti = (fresh.get("summary", ""), None) if tgt == "summary" else (None, None)
                    if tgt == "turn":
                        ti = int(f["turn"]) if str(f.get("turn", "")).lstrip("-").isdigit() else None
                        src = fresh["turns"][ti]["text"] if ti is not None and 0 <= ti < len(fresh["turns"]) and fresh["turns"][ti]["role"] == "assistant" else None
                    find = str(f["find"])
                    if src is not None and src.count(find) == 1 and str(f["replace"]) != find:
                        fix = {"target": tgt, "turn": ti, "find": find, "replace": str(f["replace"])}
                clean.append({"id": len(clean), "turns": turns, "kind": str(x.get("kind", "other"))[:20], "severity": "major" if x.get("severity") == "major" else "minor",
                              "problem": prob, "fix": fix, "canon": " ".join(str(x.get("canon", "")).split())[:240]})
            job["result"] = {"issues": clean[:40], "notes": " ".join(notes)[:600], "parts": len(parts), "turns": len(fresh["turns"]), "ts": time.time()}
            job["status"] = "done"
        except Exception as e:
            job["status"], job["error"] = "error", str(e)[:300] or e.__class__.__name__
        job["current"] = ""

    asyncio.create_task(run())
    return job


class ContinuityFix(BaseModel):
    target: str = "turn"
    turn: int | None = None
    find: str
    replace: str


class ContinuityApplyIn(BaseModel):
    fixes: list[ContinuityFix] = []
    canon: list[str] = []


@app.post("/api/stories/{sid}/continuity/apply")
def continuity_apply(sid: str, body: ContinuityApplyIn):
    """Make the repairs the player ticked: each edits one narrator turn (the old wording is kept in its edit history) or the memory summary, only where the text still
    matches exactly once. The corrected facts are pinned so they stay true. A backup is saved first."""
    s = _story(sid)
    store.snapshot_story(sid, "before continuity repairs")
    applied, skipped = 0, []
    for f in body.fixes:
        if f.target == "summary":
            if (s.get("summary") or "").count(f.find) == 1:
                s["summary"] = s["summary"].replace(f.find, f.replace); applied += 1
            else:
                skipped.append({"turn": None, "reason": "the summary changed since the check"})
            continue
        if f.turn is None or not 0 <= f.turn < len(s["turns"]) or s["turns"][f.turn]["role"] != "assistant":
            skipped.append({"turn": f.turn, "reason": "not a narrator turn"}); continue
        t = s["turns"][f.turn]
        if t["text"].count(f.find) != 1:
            skipped.append({"turn": f.turn, "reason": "the text changed since the check"}); continue
        new = t["text"].replace(f.find, f.replace)
        if not new.strip():
            skipped.append({"turn": f.turn, "reason": "would leave the turn empty"}); continue
        t.setdefault("versions", []).insert(0, {"text": t["text"], "ts": time.time()})
        del t["versions"][10:]
        t["text"], t["edited"] = new, True
        applied += 1
    pins = s.setdefault("pinned_facts", [])
    for c in body.canon:
        c = " ".join(c.split())[:240]
        if c and c.lower() not in [p.lower() for p in pins]:
            pins.append(c)
    store.save_story(s)
    return {"applied": applied, "skipped": skipped, "story": s}


# ---------------- story beats (the story's own schedule of key events; see app/beats.py) ----------------
_beats_running: set[str] = set()
_beats_tried: set[str] = set()


async def _extract_beats(sid: str) -> tuple[int, int]:
    """Read the story prompt for scheduled key events and merge them into the story's beats. Raises when the AI's answer cannot be used."""
    if sid in _beats_running:
        raise HTTPException(409, "The story prompt is already being read.")
    _beats_running.add(sid)
    try:
        s, cfg = _story(sid), store.load_config()
        events = []
        if s.get("base_prompt", "").strip():
            prov, model = _role(cfg, s, "recaps", "story beats")
            out = await providers.complete(prov, model, beats.EXTRACT_SYSTEM, [{"role": "user", "content": beats.extract_user({**s, "base_prompt": _plain_prompt(prov, s["base_prompt"])})}], temperature=0.1, max_tokens=6000,
                                           num_ctx=cfg["num_ctx"], **_extras(cfg))
            j = _json_in(out)
            if not isinstance(j, dict) or not isinstance(j.get("events"), list):
                raise RuntimeError("The AI's answer could not be read. Try again, or pick a different helper model.")
            events = j["events"]
        fresh = _story(sid)
        res = beats.merge(fresh, events)
        store.save_story(fresh)
        try:
            savepoints.remember_beats(fresh, events)      # so a fork never reads the same prompt with the AI again
        except Exception as e:
            bugreport.note("save point", f"story beats: {e}", story=sid, error=e.__class__.__name__)
        return res
    finally:
        _beats_running.discard(sid)


async def _ensure_beats(sid: str) -> None:
    try:
        await _extract_beats(sid)
    except Exception as e:      # shown in the dialog; tried again next time the story is opened or when the player asks
        try:
            s = _story(sid)
            beats.get(s)["error"] = (e.detail if isinstance(e, HTTPException) else str(e))[:200] or e.__class__.__name__
            store.save_story(s)
        except Exception:
            pass


def _beats_view(sid: str) -> dict:
    return {**beats.view(_story(sid)), "running": sid in _beats_running}


@app.get("/api/stories/{sid}/beats")
def get_beats(sid: str):
    return _beats_view(sid)


class BeatsSettingsIn(BaseModel):
    on: bool | None = None
    hold: int | None = None
    lookahead: bool | None = None


@app.put("/api/stories/{sid}/beats")
def put_beats(sid: str, body: BeatsSettingsIn):
    s = _story(sid)
    b = beats.get(s)
    if body.on is not None:
        b["on"] = body.on
    if body.hold is not None:
        b["hold"] = max(1, min(int(body.hold), 12))
    if body.lookahead is not None:
        b["lookahead"] = body.lookahead
    store.save_story(s)
    return _beats_view(sid)


@app.post("/api/stories/{sid}/beats/ensure")
async def ensure_beats(sid: str):
    """Called when a story is opened: the first time (beats on, never read), the story prompt is read for key events in the background."""
    s = _story(sid)
    b = beats.get(s)
    if b["on"] and not b["extracted"] and s.get("base_prompt", "").strip() and sid not in _beats_tried and sid not in _beats_running:
        _beats_tried.add(sid)
        asyncio.create_task(_ensure_beats(sid))
        return {"started": True}
    return {"started": False}


@app.post("/api/stories/{sid}/beats/read")
async def read_beats(sid: str):
    """Read the story prompt again: new events are added, ones you have not edited are refreshed, your own and edited ones are left alone."""
    _story(sid)
    try:
        added, updated = await _extract_beats(sid)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, str(e)[:300] or e.__class__.__name__)
    return {**_beats_view(sid), "added": added, "updated": updated}


class BeatIn(BaseModel):
    title: str | None = None
    text: str | None = None
    field: str | None = None
    op: str | None = None
    value: str | int | float | None = None
    off: bool | None = None
    after: str | None = None


class LockIn(BaseModel):
    id: str | None = None
    title: str = ""
    field: str = ""
    op: str = "="
    value: str | int | float | None = ""
    off: bool = False


@app.put("/api/stories/{sid}/beats/locks")
def put_locks(sid: str, body: list[LockIn]):
    """Replace the story's day locks (rules held while a side-panel condition is true, e.g. Phase is Selection)."""
    s = _story(sid)
    b = beats.get(s)
    old = {lk["id"]: lk for lk in b.get("locks", [])}
    out = []
    for raw in body[: beats.MAX_LOCKS]:
        lk = beats.clean_lock(raw.model_dump(), old.get(raw.id or ""))
        if lk:
            out.append(lk)
    b["locks"] = out
    store.save_story(s)
    return _beats_view(sid)


def _beat(s: dict, iid: str) -> dict:
    it = next((i for i in beats.get(s)["items"] if i["id"] == iid), None)
    if not it:
        raise HTTPException(404, "No such story beat")
    return it


@app.post("/api/stories/{sid}/beats/items")
def add_beat(sid: str, body: BeatIn):
    s = _story(sid)
    b = beats.get(s)
    if len(b["items"]) >= beats.MAX_ITEMS:
        raise HTTPException(400, f"A story can have up to {beats.MAX_ITEMS} beats.")
    it = beats.clean_item({**body.model_dump(exclude_none=True), "source": "player"})
    if not (it["title"] or it["text"]):
        raise HTTPException(400, "Give the event a title or a description.")
    it["title"] = it["title"] or it["text"][:60]
    it["edited"] = True
    b["items"].append(it)
    store.save_story(s)
    return _beats_view(sid)


@app.put("/api/stories/{sid}/beats/items/{iid}")
def edit_beat(sid: str, iid: str, body: BeatIn):
    s = _story(sid)
    it = _beat(s, iid)
    new = beats.clean_item({**it, **body.model_dump(exclude_none=True)}, old=it)
    new["edited"] = True
    if body.field is not None or body.value is not None or body.op is not None or body.after is not None:
        new["fired"] = new["met"] = None          # a changed trigger starts over
    it.update(new)
    store.save_story(s)
    return _beats_view(sid)


@app.delete("/api/stories/{sid}/beats/items/{iid}")
def delete_beat(sid: str, iid: str):
    s = _story(sid)
    it = _beat(s, iid)
    beats.get(s)["items"].remove(it)
    store.save_story(s)
    return _beats_view(sid)


@app.post("/api/stories/{sid}/beats/items/{iid}/reset")
def reset_beat(sid: str, iid: str):
    """Make a beat wait for its trigger again (it goes out again when due)."""
    s = _story(sid)
    it = _beat(s, iid)
    it["fired"], it["off"], it["why"], it["met"] = None, False, "", None
    store.save_story(s)
    return _beats_view(sid)


# ---------------- stat points the player spends, dice, lore, duplicate characters (all done by the app itself, no AI) ----------------
def _points_view(s: dict) -> dict:
    pf = tracker.points_field(s)
    tr = s.get("tracker") or tracker.blank()
    pend = {r["id"]: r["n"] for r in tr.get("_spent", [])}
    if not pf:
        return {"on": False}
    psec, pk = pf["id"].split(".", 1)
    return {"on": True, "id": pf["id"], "label": pf["label"], "points": tracker._num(tr[psec].get(pk)) or 0, "cap": pf.get("spend_cap"),
            "targets": [{"id": t["id"], "label": t["label"], "value": tracker._num(tr[t["id"].split(".", 1)[0]].get(t["id"].split(".", 1)[1])) or 0, "pending": pend.get(t["id"], 0)}
                        for t in tracker.spend_targets(s)]}


@app.get("/api/stories/{sid}/points")
def get_points(sid: str):
    """The points the player can spend and what they can be spent on. The first time, starting values are read from the avatar sheet ("Strength 8 ... Free points: 5")."""
    s = _story(sid)
    if tracker.points_field(s):
        av = s.get("avatar") or {}
        text = " ".join(str(v) for v in av.values())
        if tracker.seed_from_text(s, text):
            store.save_story(s)
    return _points_view(s)


class SpendIn(BaseModel):
    id: str
    n: int = 1


@app.post("/api/stories/{sid}/spend")
def spend_points(sid: str, body: SpendIn):
    """Spend (n > 0) or take back (n < 0, only since the last move) points on a stat or skill. The narrator is told the final numbers with the player's next move."""
    s = _story(sid)
    if not tracker.points_field(s):
        raise HTTPException(400, "This story has no points to spend (set up a Points tracker under 📝 Story → ⚙ Story settings → Side panel).")
    try:
        tracker.spend(s, body.id, max(-20, min(body.n, 20)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    store.save_story(s)
    return {"points": _points_view(s), "story": s}


class DiceSettingsIn(BaseModel):
    mode: str | None = None          # auto | manual | off ("" = let the story prompt decide)
    difficulty: str | None = None
    scale: str | None = None         # the game difficulty: easy | normal | hard (how much a stat is worth)


@app.get("/api/dice-options")
def dice_options():
    """The game difficulties and roll difficulties, for the dice settings in Story settings (which also exists for a story that is not created yet)."""
    return {"scales": rules.SCALES, "difficulties": rules.DIFFICULTY}


@app.get("/api/stories/{sid}/dice")
def get_dice(sid: str):
    s = _story(sid)
    d = s.get("dice") or {}
    return {"mode": d.get("mode", ""), "effective": rules.dice_mode(s), "prompt_calls_for_checks": rules.prompt_calls_for_checks(s), "difficulty": d.get("difficulty", "medium"),
            "scale": rules.dice_scale(s), "suggested_scale": rules.suggest_scale(s), "scales": rules.SCALES, "stats": rules.check_stats(s), "difficulties": rules.DIFFICULTY, "offer": rules.dice_offer(s)}


class DiceOfferIn(BaseModel):
    mode: str = "off"               # auto = the app rolls for risky moves (and the dice rule is added to the prompt if it has none) | manual = only the 🎲 button | off
    scale: str | None = None        # the game difficulty chosen in the same question (easy | normal | hard)


@app.post("/api/stories/{sid}/dice/offer")
def answer_dice_offer(sid: str, body: DiceOfferIn):
    """The answer to the one-time question shown for a story that has stats and levels. It is never asked again."""
    s = _story(sid)
    d = s.setdefault("dice", {})
    d["offered"] = True
    d["mode"] = body.mode if body.mode in ("auto", "manual", "off") else "off"
    if body.scale in rules.SCALES:
        d["scale"] = body.scale
    if d["mode"] == "auto":
        rules.add_dice_rule(s)
    store.save_story(s)
    return get_dice(sid)


@app.put("/api/stories/{sid}/dice")
def put_dice(sid: str, body: DiceSettingsIn):
    s = _story(sid)
    d = s.setdefault("dice", {})
    if body.mode is not None:
        if body.mode in ("auto", "manual", "off"):
            d["mode"] = body.mode
        else:
            d.pop("mode", None)
    if body.difficulty is not None and body.difficulty in rules.DIFFICULTY:
        d["difficulty"] = body.difficulty
    if body.scale in rules.SCALES:
        d["scale"] = body.scale
    store.save_story(s)
    return get_dice(sid)


class RollIn(BaseModel):
    id: str = ""                    # the stat or skill (a number tracker of the player); empty = a plain d20
    difficulty: str = "medium"
    dc: int | None = None
    adv: str = ""                   # adv | dis | ""


@app.post("/api/stories/{sid}/roll")
def roll_dice(sid: str, body: RollIn):
    """The app rolls a d20 + (stat - 5) against a difficulty. The page then sends the result with the player's move; the narrator must narrate that outcome."""
    s = _story(sid)
    st = next((x for x in rules.check_stats(s) if x["id"] == body.id), None)
    if body.id and not st:
        raise HTTPException(400, "That cannot be rolled against.")
    return rules.roll(st["value"] if st else None, body.difficulty, body.dc, body.adv, st["label"] if st else "", scale=rules.dice_scale(s), grade=bool(st and st.get("grade")))


class LoreIn(BaseModel):
    on: bool | None = None
    items: list[dict] | None = None


@app.get("/api/stories/{sid}/lore")
def get_lore(sid: str):
    return lore.get(_story(sid))


@app.put("/api/stories/{sid}/lore")
def put_lore(sid: str, body: LoreIn):
    """Replace the story's lore entries (the page sends the whole edited list)."""
    s = _story(sid)
    lb = lore.get(s)
    if body.on is not None:
        lb["on"] = body.on
    if body.items is not None:
        lb["items"] = lore.clean_list(body.items)
    store.save_story(s)
    return lb


class LorePreviewIn(BaseModel):
    text: str | None = None


@app.post("/api/stories/{sid}/lore/preview")
def preview_lore(sid: str, body: LorePreviewIn):
    """What would be sent to the narrator right now (or for a sample text): lets the player test their trigger words."""
    s = _story(sid)
    return {"note": lore.note(s, body.text), "matched": [i["title"] for i in lore.triggered(s, body.text)]}


@app.get("/api/stories/{sid}/cast/duplicates")
def cast_duplicates(sid: str):
    """Characters that are probably the same person (free): the page offers to merge them."""
    return characters.find_duplicates(_story(sid))


class SkillIn(BaseModel):
    name: str


@app.post("/api/stories/{sid}/points/skill")
def add_skill(sid: str, body: SkillIn):
    """A new skill (for example one a class gives) that points can be spent on: it becomes a number tracker of the player, listed under the points tracker's spend list."""
    s = _story(sid)
    pf = tracker.points_field(s)
    name = " ".join(body.name.split())[:30]
    if not pf or not name:
        raise HTTPException(400, "Give the skill a name (and set up a Points tracker first).")
    sb = s.setdefault("sidebar", tracker.default_sidebar())
    custom = [dict(f) for f in (sb.get("custom") or [])]
    if any(f["label"].lower() == name.lower() for f in custom):
        raise HTTPException(400, f"There is already a tracker called {name}.")
    if len(custom) >= 40:
        raise HTTPException(400, "A story can have up to 40 side-panel trackers.")
    for f in custom:
        if f["id"] == pf["id"]:
            f["spend_on"] = list(f.get("spend_on") or []) + [name]
    custom.append({"label": name, "kind": "number", "scope": "me", "note": "A skill: ranks are bought with points."})
    sb["custom"] = tracker.clean_custom(custom, sb.get("custom") or [])
    tr = s.setdefault("tracker", tracker.blank())
    new = next((f for f in sb["custom"] if f["label"].lower() == name.lower()), None)
    if new and tr["me"].get(new["id"].split(".", 1)[1]) in (None, ""):
        tr["me"][new["id"].split(".", 1)[1]] = 0
    store.save_story(s)
    return {"points": _points_view(s), "story": s}


# ---------------- world clock (optional per story; see app/clock.py) ----------------
def _clock_view(s: dict) -> dict:
    c = clock.settings(s)
    m = clock.current(s)
    return {"mode": c["mode"], "start": c["start"], "minutes": c["minutes"], "detected": clock.prompt_uses_clock(s), "on": clock.is_on(s),
            "time": clock.fmt(m) if m is not None else "", "part": clock.part_of_day(m) if m is not None else "",
            "weekdays": c["weekdays"], "start_day": c["start_day"], "weekdays_on": clock.weekdays_on(s), "weekdays_detected": clock.prompt_uses_weekdays(s),
            "weekday": clock.WEEKDAYS[clock.current_weekday(s)] if clock.current_weekday(s) is not None else ""}


class ClockIn(BaseModel):
    mode: str | None = None          # auto | on | off
    start: str | None = None         # "06:00": where a new day starts
    minutes: int | None = None       # how far each reply moves time on
    weekdays: str | None = None      # auto | on | off: keep the day of the week (Monday, Tuesday...)
    start_day: str | None = None     # the weekday of Day 1 ("" = what the story prompt says, else Monday)


@app.get("/api/stories/{sid}/clock")
def get_clock(sid: str):
    return _clock_view(_story(sid))


@app.put("/api/stories/{sid}/clock")
def put_clock(sid: str, body: ClockIn):
    s = _story(sid)
    c = s.setdefault("clock", {})
    if body.mode in ("auto", "on", "off"):
        c["mode"] = body.mode
    if body.start is not None and clock.parse_time(body.start) is not None:
        c["start"] = clock.fmt(clock.parse_time(body.start))
    if body.minutes is not None:
        c["minutes"] = max(1, min(int(body.minutes), 720))
    if body.weekdays in ("auto", "on", "off"):
        c["weekdays"] = body.weekdays
    if body.start_day is not None:
        i = clock.weekday_index(body.start_day)
        c["start_day"] = clock.WEEKDAYS[i] if i is not None else ""
    if not clock.is_on(s):
        (s.get("tracker") or {}).pop("_clock", None)
    if not clock.weekdays_on(s) or body.start_day is not None:
        (s.get("tracker") or {}).pop("_wd", None)
    store.save_story(s)
    return _clock_view(s)


class ClockSetIn(BaseModel):
    time: str


@app.post("/api/stories/{sid}/clock/set")
def set_clock(sid: str, body: ClockSetIn):
    """Set the in-world time and/or day of the week by hand ("14:30", "Tuesday", "Tuesday 2:30 pm"), for example after a time skip the narrator did not mention.
    The narrator is told the new time with the next move."""
    s = _story(sid)
    text = body.time or ""
    wd = clock.weekday_index(text) if clock._WD_FULL.search(text) or clock._WD.search(text) else None
    rest = clock._WD.sub(" ", text).strip(" ,;-")
    m = clock.parse_time(rest) if rest else None
    if m is None and wd is None:
        raise HTTPException(400, "Type a time like 14:30 or 2:30 pm, a day like Tuesday, or both.")
    tr = s.setdefault("tracker", tracker.blank())
    if m is not None:
        if not clock.is_on(s):
            raise HTTPException(400, "The world clock is off for this story (📝 Story → ⚙ Story settings → World).")
        st = tr.get("_clock") or {"day": clock._day(s), "t": len(s["turns"]) // 2, "shown": None}
        st["min"] = m
        tr["_clock"] = st
        tf = clock._field(s, ("time", "clock", "time of day"))
        if tf:
            sec, k = tf["id"].split(".", 1)
            tr.setdefault(sec, {})[k] = clock.fmt(m); st["shown"] = clock.fmt(m)
    if wd is not None:
        if not clock.weekdays_on(s):
            raise HTTPException(400, "Days of the week are off for this story (📝 Story → ⚙ Story settings → World).")
        st = tr.get("_wd") or {"day": clock._day(s), "t": len(s["turns"]) // 2, "shown": None}
        st["i"] = wd
        tr["_wd"] = st
        wf = clock._wd_field(s)
        if wf:
            sec, k = wf["id"].split(".", 1)
            tr.setdefault(sec, {})[k] = clock.WEEKDAYS[wd]; st["shown"] = clock.WEEKDAYS[wd]
    store.save_story(s)
    return {"clock": _clock_view(s), "story": s}


# ---------------- restart a story from the beginning (as a separate copy) ----------------
class RestartIn(BaseModel):
    title: str = ""


@app.post("/api/stories/{sid}/restart")
def restart_story(sid: str, body: RestartIn):
    """A fresh copy of this story that starts at the beginning. It keeps the setup (story prompt, prologue, opening, options, trackers, art settings, places, species, lore,
    story beats, your character, and the cast with their pictures) and drops everything that came from playing: turns, memory, side-panel values, key events, pinned
    facts, notes' progress, bookmarks and characters the story introduced. The original is untouched."""
    s = _story(sid)
    nid = uuid.uuid4().hex[:12]
    new = json.loads(json.dumps(s))
    first = next((t for t in s["turns"] if t.get("role") == "assistant"), None)
    original = set(first["cast_before"]) if first and isinstance(first.get("cast_before"), list) else None     # who was in the cast before the story began
    old_folder = store.PORTRAITS / sid
    if old_folder.exists():
        shutil.copytree(old_folder, store.PORTRAITS / nid)
    new = json.loads(json.dumps(new).replace(f"/portraits/{sid}/", f"/portraits/{nid}/"))
    new["id"], new["title"], new["created"] = nid, body.title.strip() or f"{s['title']} (restarted)", time.time()
    keep, gone = [], []
    for c in new.get("cast", []):
        (keep if (original is None or c.get("slug") in original or c.get("player")) else gone).append(c)
        c["events"] = []
    for c in gone:
        shutil.rmtree(store.PORTRAITS / nid / "chars" / c.get("slug", "_"), ignore_errors=True)
    new["cast"] = keep
    imported = bool(s.get("prompt_derived")) or any(t.get("imported") for t in s["turns"]) or bool(s.get("summary_upto") and not s["turns"])
    trimmed = False
    if imported:       # an imported save: a prompt the AI wrote from the text ends with where the story stood; a restart must not start from there
        cut = re.sub(r"(?ims)^[ \t]*#{1,6}[ \t]*where the story stands[^\n]*\n.*?(?=^[ \t]*#{1,6}[ \t]|\Z)", "", new.get("base_prompt", ""))
        if cut != new.get("base_prompt", ""):
            new["base_prompt"], trimmed = cut.rstrip() + "\n", True
    new.update(turns=[], state={}, summary="", summary_upto=0, suggestions=[], pinned_facts=[], reply_options={}, now={}, tracker=tracker.blank())
    start = (first or {}).get("before") or {}          # what the character carried, and their stat sheets, before the first reply
    if isinstance(start.get("inventory"), dict):
        new["inventory"] = {k: v for k, v in json.loads(json.dumps(start["inventory"])).items() if k not in ("last", "problems")}
    if isinstance(start.get("statsheets"), dict):
        new["statsheets"] = json.loads(json.dumps(start["statsheets"]))
    tracker.seed_starts(new)          # the side panel starts from the story's own starting values (stat points, stats, money...), as a new game does
    tracker.derive_levels(new)
    for k in ("retry_pending", "undone", "target_ending", "cache_why"):
        new.pop(k, None)
    if new.get("opening"):
        new["opening_in_context"] = True           # an imported save skipped the opening: the new game begins with it
    for it in beats.get(new)["items"]:
        it["fired"] = it["met"] = None
        if it.get("off") and "passed" in str(it.get("why", "")):
            it["off"], it["why"] = False, ""
    store.save_story(new)
    return {"story": new, "removed_characters": [c["name"] for c in gone], "imported": imported, "prompt_trimmed": trimmed}


# ---------------- bug report: one .zip a player can attach to a problem report (see app/bugreport.py) ----------------
@app.middleware("http")
async def bug_trace(request: Request, call_next):
    """Remember failed requests and unhandled errors, for the next bug report (memory only)."""
    try:
        response = await call_next(request)
    except Exception as e:
        bugreport.note("exception", f"{e.__class__.__name__}: {e}", path=request.url.path, method=request.method)
        raise
    if response.status_code >= 400 and response.status_code != 401 and request.url.path.startswith("/api/") and not request.url.path.startswith("/api/bug-report"):
        bugreport.note("http", f"{request.method} {request.url.path} -> {response.status_code}")
    return response


class BugReportIn(BaseModel):
    story_id: str | None = None
    description: str = ""
    include_text: bool = True          # the story's prompt, memory and replies (the recent ones); left out, the report has structure and problems only
    last_turns: int = 10
    hide_names: bool = True            # the player's and the characters' names become Player / Character A, B...
    include_logs: bool = True
    client: dict = {}                  # what the page saw: browser, errors


_bug_reports: dict[str, tuple[float, bytes, dict]] = {}


@app.post("/api/bug-report/preview")
def bug_report_preview(body: BugReportIn, request: Request):
    """Build the report and return what is in it, for the player to read before downloading. Nothing leaves this computer."""
    _local_only(request, "A bug report can only be made")
    s = _story(body.story_id) if body.story_id else None
    data, manifest = bugreport.build(s, store.load_config(), APP_VERSION, body.description, body.include_text, body.last_turns, body.hide_names, body.include_logs, body.client or {}, list(_jobs.values()))
    for k in [k for k, v in _bug_reports.items() if time.time() - v[0] > 900]:
        _bug_reports.pop(k)
    while len(_bug_reports) >= 5:
        _bug_reports.pop(next(iter(_bug_reports)))
    rid = uuid.uuid4().hex[:10]
    _bug_reports[rid] = (time.time(), data, manifest)
    return {"id": rid, **manifest, "filename": f"storyteller-bug-report-{time.strftime('%Y%m%d-%H%M%S')}.zip"}


@app.get("/api/bug-report/{rid}/download")
def bug_report_download(rid: str, request: Request):
    _local_only(request, "A bug report can only be downloaded")
    if rid not in _bug_reports:
        raise HTTPException(404, "That report has expired. Make it again.")
    return Response(_bug_reports[rid][1], media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="storyteller-bug-report-{time.strftime("%Y%m%d-%H%M%S")}.zip"'})
