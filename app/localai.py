"""What the app has learned about each local (Ollama) model on this computer, kept in data/local_models.json:

  window  the biggest context size the model runs at without slowing down much here (measured once, see measure()); used instead of the app-wide
          Context size while Settings say "automatic" (config ctx_auto)
  tps     how fast it writes at that size (tokens per second)
  ratio   how many tokens the model really makes of a request, compared with the app's careful guess (learned from every reply)

Also loads_loose(), which reads the slightly broken JSON small models sometimes write."""
import json
import re
import threading
import time

import httpx

from . import store

SIZES = (8192, 16384, 24576, 32768)     # the sizes tried; more than this rarely helps a small model and makes each reply slower to start
KEEP_SPEED = 0.7                        # a bigger window is worth it while the model still writes at least this fast compared with its best...
ALWAYS_OK = (16384, 15.0)               # ...and up to this size as long as it writes at least this many tokens per second
_lock = threading.Lock()
_cache: dict = {"at": None, "d": {}}
_stretch: dict[str, int] = {}           # model -> a bigger window the story being played needs just to fit at all (see stretch())


def _path():
    return store.DATA / "local_models.json"


def _all() -> dict:
    p = _path()
    try:
        at = (str(p), p.stat().st_mtime_ns)
    except OSError:
        return {}
    if _cache["at"] != at:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        _cache.update(at=at, d=d if isinstance(d, dict) else {})
    return _cache["d"]


def facts(model: str) -> dict:
    v = _all().get(model or "")
    return v if isinstance(v, dict) else {}


def learn(model: str, **kw) -> None:
    with _lock:
        d = {**_all(), model: {**facts(model), **kw}}
        try:
            tmp = _path().with_suffix(".tmp")
            tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
            tmp.replace(_path())
        except OSError:
            pass


def whole(model: str, ctx: int) -> dict:
    """The extra Ollama option for a model that was found to fit on the card completely at this window although Ollama itself would leave a part out (localrt)."""
    return {"num_gpu": 99} if ctx and facts(model).get("whole") == ctx else {}


def window(cfg: dict, prov: dict | None, model: str, default: int | None = None) -> int:
    """The context size to use for this model: its measured one when Context size is automatic, else the app-wide setting."""
    base = int(default or cfg.get("num_ctx") or 8192)
    if (prov or {}).get("type") != "ollama" or not cfg.get("ctx_auto", True):
        return base
    try:
        return max(int(facts(model).get("window") or base), _stretch.get(model, 0))
    except (TypeError, ValueError):
        return base


def bigger(model: str) -> list[int]:
    """The window sizes above this model's measured one that it can still take."""
    f = facts(model)
    return [n for n in SIZES if n > int(f.get("window") or SIZES[-1]) and n <= int(f.get("top") or SIZES[-1])]


def stretch(model: str, size: int) -> None:
    """For a story whose instructions are too long for the fast window: every call to this model uses the bigger one while that story is played (slower, but it
    plays, and the model is not loaded again between calls). 0 = back to the measured one."""
    if size:
        _stretch[model] = size
    else:
        _stretch.pop(model, None)


def for_model(cfg: dict, prov: dict | None, model: str) -> dict:
    """The settings as they apply to one narrator model (its own window and token ratio). A copy for reading: never saved."""
    if (prov or {}).get("type") != "ollama":
        return cfg
    out = {**cfg, "num_ctx": window(cfg, prov, model)}
    r = facts(model).get("ratio")
    if isinstance(r, (int, float)) and 0.4 <= r <= 2.5:
        out["_tok_ratio"] = r
    o = facts(model).get("obeys")
    if isinstance(o, (int, float)):
        out["_obeys"] = max(0.7, min(1.25, o))
    return out


def note_usage(model: str, guess: int, real: int) -> None:
    """After a reply: compare the app's guess for the whole request with what the model counted. The highest recent ratio is kept (it sinks slowly), so
    the app errs on the side of leaving room."""
    if guess < 1500 or real < 1000:
        return
    r, old = real / guess, facts(model).get("ratio")
    if not 0.4 <= r <= 2.5:
        return
    new = round(r if not isinstance(old, (int, float)) or r > old else old * 0.8 + r * 0.2, 3)
    if new != old:
        learn(model, ratio=new)


def note_length(model: str, asked: int, wrote: int) -> None:
    """After a reply: how much of the length it was asked for did the model write? A slow average; the next replies are asked for more or less to match."""
    if asked < 100 or wrote < 40:
        return
    old = facts(model).get("obeys")
    r = max(0.3, min(1.5, wrote / asked))
    learn(model, obeys=round(r if not isinstance(old, (int, float)) else old * 0.75 + r * 0.25, 3))


async def measure(prov: dict, model: str, keep_alive: str = "30m", progress=None) -> dict:
    """Load the model at a few window sizes and time a short piece of writing at each. Takes under a minute. Returns the facts (also saved), or {}."""
    base = (prov.get("base_url") or "").rstrip("/")
    best, pick = 0.0, None
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=5)) as c:
        try:
            info = (await c.post(base + "/api/show", json={"model": model})).json().get("model_info") or {}
            top = max([int(v) for k, v in info.items() if k.endswith(".context_length") and isinstance(v, (int, float))] or [0])
        except Exception:
            return {}
        sizes = [n for n in SIZES if not top or n <= top] or [top]
        for n in sizes:
            if progress:
                progress(n, sizes)
            try:
                r = await c.post(base + "/api/generate", json={"model": model, "prompt": "Describe a harbour town at dusk in one long paragraph.", "stream": False,
                                                               "raw": True, "keep_alive": keep_alive, "options": {"num_ctx": n, "num_predict": 60, "temperature": 0.7}})
                d = r.json()
                tps = (d.get("eval_count") or 0) / ((d.get("eval_duration") or 0) / 1e9 or 1e9)
            except Exception:
                break
            if d.get("error") or tps <= 0:
                break
            best = max(best, tps)
            if pick is not None and tps < KEEP_SPEED * best and not (n <= ALWAYS_OK[0] and tps >= ALWAYS_OK[1]):
                break
            pick = (n, round(tps, 1))
    if not pick:
        return {}
    learn(model, window=pick[0], tps=pick[1], top=top, tight=None, whole=None, measured=int(time.time()))
    return facts(model)


# ---------------- slightly broken JSON ----------------
def _close(text: str) -> str:
    """Close the strings and brackets a cut-off answer left open."""
    stack, instr, esc = [], False, False
    for ch in text:
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
        elif ch == '"':
            instr = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack and stack[-1] == ch:
            stack.pop()
    out = text + ('"' if instr else "")
    out = re.sub(r"[,:\s]+$", "", out)
    return out + "".join(reversed(stack))


def loads_loose(text: str):
    """The JSON object or list in a model's answer. Strict first; then with the usual slips repaired: text around it, comments, trailing commas, + signs
    before numbers, Python's True/False/None, and an answer that was cut off. None when there is nothing usable."""
    text = re.sub(r"```(?:json)?", "", text or "")
    m = re.search(r"[\[{]", text)
    if not m:
        return None
    body = text[m.start():].strip()
    end = max(body.rfind("}"), body.rfind("]"))
    whole = body[:end + 1] if end > 0 else body
    try:
        return json.loads(whole)
    except ValueError:
        pass
    try:                                     # a complete value followed by more text
        return json.JSONDecoder().raw_decode(body)[0]
    except ValueError:
        pass

    def tidy(t: str) -> str:
        t = re.sub(r"(?m)^\s*//.*$", "", t)
        t = re.sub(r",(\s*[}\]])", r"\1", t)
        t = re.sub(r"(:\s*)\+(\d)", r"\1\2", t)
        return re.sub(r"(:\s*)(True|False|None)\b", lambda k: k.group(1) + {"True": "true", "False": "false", "None": "null"}[k.group(2)], t)
    for t in (tidy(whole), tidy(_close(whole)), tidy(_close(body))):
        try:
            return json.loads(t)
        except ValueError:
            continue
    cut = body                               # cut off in the middle of an entry: drop back to the last complete one
    for _ in range(40):
        k = max(cut.rfind("},"), cut.rfind("],"), cut.rfind('",'))
        if k <= 0:
            return None
        cut = cut[:k + 1]
        try:
            return json.loads(tidy(_close(cut)))
        except ValueError:
            continue
    return None
