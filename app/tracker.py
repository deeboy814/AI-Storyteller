"""The side panel's data: what the story's narrative has established about the scene, the player and each character.

Three ways to decide what is tracked (set per story in Settings):
  prompt - whatever the story prompt's own status panel (```Info block) or state block provides;
  player - the fields the player ticked (read from the panel when there is one, otherwise extracted by the AI);
  ai     - the AI decides the fields from the story prompt, and extracts them each turn.
Values only change when a reply causes it; every turn's changes (before -> after) are kept so the panel can show them.
The visible data is also given to the narrator before each reply, so it stays consistent."""
import copy
import json
import re

# Every field the app knows how to show. id = section.key. kind: text | number | status | slider
# In "player" mode the player can also type their own trackers (sidebar["custom"]): a name, where it lives (scene / you / each character),
# a type (text, number, slider, status) and optionally a note saying what it means. The AI reads each reply and keeps them up to date.
DEFAULT_FIELDS = [
    {"id": "scene.day", "label": "Day", "kind": "text"},
    {"id": "scene.time", "label": "Time", "kind": "text"},
    {"id": "scene.place", "label": "Place", "kind": "text"},
    {"id": "scene.situation", "label": "Situation", "kind": "text"},
    # "legacy": offered only by a story that already uses them (ticked, or filled in by the story prompt's own status panel or state block)
    {"id": "me.status", "label": "Your status", "kind": "status", "legacy": True},
    {"id": "me.alignment", "label": "Alignment", "kind": "text", "legacy": True},
    {"id": "me.bonds", "label": "Your bonds", "kind": "text", "legacy": True},
    {"id": "me.stats", "label": "Stats (food, items…)", "kind": "text", "legacy": True},
    {"id": "chars.status", "label": "Status", "kind": "status", "legacy": True},
    {"id": "chars.affection", "label": "Affection", "kind": "slider", "min": -50, "max": 200, "legacy": True},
    {"id": "chars.bonds", "label": "Bonds", "kind": "text", "legacy": True},
    {"id": "chars.location", "label": "Location", "kind": "text", "legacy": True},
    {"id": "chars.thought", "label": "Thought", "kind": "text", "legacy": True},
]
SECTIONS = ("scene", "me", "chars")
FIELD_ID = re.compile(r"^(scene|me|chars)\.[a-z][a-z0-9_]{0,23}$")


def blank() -> dict:
    return {"scene": {}, "me": {}, "chars": {}, "changes": [], "turn": 0}


def default_sidebar() -> dict:
    return {"mode": "prompt", "fields": [f["id"] for f in DEFAULT_FIELDS if not f.get("legacy")], "schema": None, "custom": []}


# ---------------- the tabs of the side panel ----------------
# A layout is a list of tabs in the order they are shown: {"id", "name" ("" = its usual name), "on", "show": [...]}. "show" holds blocks (everything of that sort, also trackers
# added later) and single trackers ("f:me.gold"). Five tabs are built in; the player's own have an id that starts with own_ and may carry a "text". No layout = the usual tabs.
# The layout only decides what the player sees: the narrator and the trackers never depend on it. (Drawn by static/paneltabs.js, which has the same lists.)
PANEL_TABS = ("status", "rel", "cast", "items", "quests")
TAB_BLOCKS = ("you", "clock", "scene", "stats", "rel", "cast", "sheets", "inventory", "items", "quests", "journal")
_OWN_TAB = re.compile(r"^own_[a-z0-9]{1,16}$")


def clean_tabs(raw) -> list[dict] | None:
    """A tab layout made safe, or None when there is none. Built-in tabs that are missing are added switched off."""
    out, seen = [], set()
    for t in raw if isinstance(raw, list) else []:
        tid = t.get("id") if isinstance(t, dict) else None
        if not isinstance(tid, str) or tid in seen or not (tid in PANEL_TABS or _OWN_TAB.match(tid)) or len(out) >= 20:
            continue
        seen.add(tid)
        own = tid not in PANEL_TABS
        show = [k for k in (t.get("show") if isinstance(t.get("show"), list) else []) if isinstance(k, str) and (k in TAB_BLOCKS or (k.startswith("f:") and FIELD_ID.match(k[2:])))]
        d = {"id": tid, "name": re.sub(r"\s+", " ", str(t.get("name") or "")).strip()[:24] or ("My tab" if own else ""), "on": t.get("on") is not False, "show": list(dict.fromkeys(show))[:80]}
        if own and str(t.get("text") or "").strip():
            d["text"] = str(t["text"]).strip()[:2000]
        out.append(d)
    if not out:
        return None
    return out + [{"id": x, "name": "", "on": False, "show": []} for x in PANEL_TABS if x not in seen]


def effective_mode(sb: dict) -> str:
    """A story that comes with its own trackers (an author's package) shows and updates them even if the mode says 'leave it to the prompt':
    otherwise choosing that option would silently switch the author's trackers off."""
    mode = (sb or {}).get("mode", "prompt")
    return "player" if mode == "prompt" and (sb or {}).get("custom") else mode


def _has_value(story: dict, fid: str) -> bool:
    tr, (sec, k) = story.get("tracker") or {}, fid.split(".", 1)
    rows = (tr.get("chars") or {}).values() if sec == "chars" else [tr.get(sec) or {}]
    return any(r.get(k) not in (None, "") for r in rows)


def active_fields(story: dict) -> list[dict]:
    sb = story.get("sidebar") or default_sidebar()
    if sb["mode"] == "ai" and sb.get("schema"):
        return sb["schema"]
    if effective_mode(sb) == "player":
        return [f for f in DEFAULT_FIELDS if f["id"] in (sb.get("fields") or [])] + list(sb.get("custom") or [])
    return [f for f in DEFAULT_FIELDS if not f.get("legacy") or _has_value(story, f["id"])]


def custom_fields(story: dict) -> list[dict]:
    sb = story.get("sidebar") or {}
    return list(sb.get("custom") or []) if effective_mode(sb) == "player" else []


# ---------------- the player's own trackers ----------------
KINDS = ("text", "number", "slider", "status", "quests", "history", "pair")
# history: the app keeps the last few values of another tracker (e.g. the last 3 "Forecasts"); pair: a character's chosen partner, cross-checked so a pair only counts when both agree
DONE_STATES = ("completed", "failed")
SCOPES = ("scene", "me", "chars")


def _num(v):
    """A number from a value or from text like '40%', '12 / 100', '-3'. None if there isn't one."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        n = float(v)
    else:
        m = re.search(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!\d)", str(v))     # 12,400 is twelve thousand four hundred (thousands comma), not 12.4
        if m:
            n = float(m.group(0).replace(",", ""))
        else:
            m = re.search(r"-?\d+(?:[.,]\d+)?", str(v))
            if not m:
                return None
            n = float(m.group(0).replace(",", "."))
    return int(n) if n == int(n) else round(n, 2)


def clean_quests(v):
    """A quest log: [{name, objectives: [{text, done}], reward, status}]. Accepts the loose forms an AI may write (a ' | ' string, plain strings, a single reward list). None if it isn't a list of quests."""
    if isinstance(v, str):
        v = [{"name": x.strip()} for x in v.split(" | ") if x.strip()] if v.strip() else []
    if not isinstance(v, list):
        return None
    out = []
    for q in v:
        if isinstance(q, str):
            q = {"name": q}
        if not isinstance(q, dict) or not str(q.get("name") or q.get("title") or "").strip():
            continue
        objs = []
        for o in q.get("objectives") if isinstance(q.get("objectives"), list) else ([q["objective"]] if q.get("objective") else []):
            if isinstance(o, str):
                o = {"text": o}
            if isinstance(o, dict) and str(o.get("text") or "").strip():
                objs.append({"text": str(o["text"]).strip()[:140], "done": bool(o.get("done"))})
        rw = q.get("reward") or q.get("rewards") or ""
        if isinstance(rw, list):
            rw = ", ".join(str(x) for x in rw)
        st = str(q.get("status") or "active").strip().lower()
        st = "completed" if st.startswith(("complet", "done", "finish")) else "failed" if st.startswith("fail") else "active"
        out.append({"name": str(q.get("name") or q.get("title")).strip()[:60], "objectives": objs[:8], "reward": str(rw).strip()[:160], "status": st})
    return out[:12]


def coerce(field: dict, v):
    """The value in the form its field needs, or None when it doesn't fit (the caller can then ask the AI to fix it)."""
    kind = field.get("kind", "text")
    if kind == "quests":
        return clean_quests(v)
    if kind in ("number", "slider"):
        n = _num(v)
        if n is None:
            return None
        if kind == "slider":
            n = max(field.get("min", 0), min(field.get("max", 100), n))
        return n
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        return None
    s = str(v).strip()[:400]
    if kind == "status" and field.get("options"):
        low = {o.lower(): o for o in field["options"]}
        if s.lower() in low:
            return low[s.lower()]
        hit = next((o for k, o in low.items() if k in s.lower() or s.lower() in k), None)
        return hit
    return s


def read_labeled(fields: list[dict], text: str) -> tuple[dict, list[dict]]:
    """Free pass before asking the AI: a tracker whose label the narrator already prints as "Label: value" (a status line such as
    "Health: 80   Gold: 12   Mood: calm") is read straight from the reply. Only single values for the player or the scene; character rows, quest logs
    and anything that does not fit its field are left for the AI. Returns (patch, fields still to ask the AI about)."""
    patch: dict = {"scene": {}, "me": {}, "chars": {}}
    rest = []
    for f in fields:
        sec, _, key = f["id"].partition(".")
        if sec not in ("scene", "me") or f.get("kind", "text") not in ("text", "number", "slider", "status") or not f.get("label"):
            rest.append(f)
            continue
        m = None
        for m in re.finditer(r"(?:^|\n|\]|\s{2,}|\|)\s*" + re.escape(f["label"]) + r"\s*[:=]\s*([^\n|]+?)(?=\s{2,}|\s*\||\n|$)", text, re.IGNORECASE):
            pass       # the last one in the reply (the status line is at the end)
        v = m.group(1).strip() if m else ""
        if v and coerce(f, v) is not None:
            patch[sec][key] = v
        else:
            rest.append(f)
    return patch, rest


def clean_custom(raw, old: list[dict] | None = None) -> list[dict]:
    """The player's typed trackers, made safe: unique ids (section.slug), a known type, sane limits. Existing ids are kept when the label is unchanged."""
    out, seen = [], {d["id"] for d in DEFAULT_FIELDS}
    keep = {(f["id"]): f for f in (old or [])}
    for f in raw if isinstance(raw, list) else []:
        if not isinstance(f, dict):
            continue
        label = re.sub(r"\s+", " ", str(f.get("label") or "")).strip()[:30]
        scope = f.get("scope") if f.get("scope") in SCOPES else (str(f.get("id", "")).split(".")[0] if str(f.get("id", "")).split(".")[0] in SCOPES else "me")
        if not label:
            continue
        kind = f.get("kind") if f.get("kind") in KINDS else "text"
        if kind == "quests":
            scope = "me"
        if kind == "pair":
            scope = "chars"
        if kind == "history" and scope == "chars":
            scope = "me"
        fid = f.get("id") if isinstance(f.get("id"), str) and f["id"] in keep and keep[f["id"]]["label"] == label and f["id"].startswith(scope + ".") else None
        if not fid:
            slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:20] or "tracker"
            if not slug[0].isalpha():
                slug = "t_" + slug
            fid, n = f"{scope}.{slug}", 2
            while fid in seen:
                fid, n = f"{scope}.{slug[:20]}_{n}", n + 1
        if fid in seen or not FIELD_ID.match(fid):
            continue
        d = {"id": fid, "label": label, "kind": kind, "custom": True}
        if f.get("note"):
            d["note"] = str(f["note"]).strip()[:350]
        if f.get("hidden") in (True, "true", "1", 1, "on"):
            d["hidden"] = True          # narrator-only: the narrator reads and updates it, the side panel never shows it
        if kind == "history":
            kp = _num(f.get("keep"))
            d["keep"] = int(min(10, max(1, kp))) if kp else 3
            if str(f.get("of") or "").strip():
                d["of"] = str(f["of"]).strip()[:30]
        if f.get("start") not in (None, "") and kind in ("slider", "number", "status", "text"):
            d["start"] = str(f["start"]).strip()[:40]        # the value it has before anything is written (an author's starting number or label)
        if kind == "slider":
            lo, hi = _num(f.get("min")), _num(f.get("max"))
            lo, hi = (0 if lo is None else lo), (100 if hi is None else hi)
            if hi <= lo:
                lo, hi = 0, 100
            d["min"], d["max"] = lo, hi
        if kind == "status":
            opts = f.get("options")
            if isinstance(opts, str):
                opts = [o for o in re.split(r"[,/|]", opts)]
            d["options"] = [str(o).strip()[:20] for o in (opts or []) if str(o).strip()][:8]
            if not d["options"]:
                d.pop("options")
        if kind == "number":
            d["unit"] = str(f.get("unit") or "").strip()[:12]
            lv = f.get("levels")      # an XP-style counter: the totals at which the next levels are reached; the app then works out the "Level" tracker itself
            if isinstance(lv, str):
                lv = re.findall(r"\d[\d,]*", lv)
            lv = sorted({int(str(x).replace(",", "")) for x in (lv or []) if str(x).replace(",", "").isdigit() and int(str(x).replace(",", "")) > 0})[:60]
            if lv:
                d["levels"] = lv
                cap = _num(f.get("max_level"))
                if cap and cap >= 2:
                    d["max_level"] = int(cap)
            so = f.get("spend_on")        # a points tracker: the stats and skills the player spends them on (labels or ids); the app does the spending
            if isinstance(so, str):
                so = [x for x in re.split(r"[,;|]", so)]
            so = [str(x).strip()[:30] for x in (so or []) if str(x).strip()][:24]
            if so:
                d["spend_on"] = so
                cap = _num(f.get("spend_cap"))
                if cap and cap >= 1:
                    d["spend_cap"] = int(cap)
            if str(f.get("counts") or "").strip():      # counts the narrator's replies since another tracker (e.g. Day) last changed; the app works it out, the narrator never does
                d["counts"] = str(f["counts"]).strip()[:30]
                if f.get("counts_unit") == "days":      # ...or the in-world days since it last changed ("three days alone and unreassured")
                    d["counts_unit"] = "days"
        seen.add(fid)
        out.append(d)
    by_label = {d["label"].lower(): d["id"] for d in out}
    for d in out:        # "spend_on" names its trackers by label (the editor) or by id
        if d.get("spend_on"):
            ids = {x["id"] for x in out}
            res = [x if x in ids else by_label.get(x.lower(), "") for x in d["spend_on"]]
            res = [x for x in dict.fromkeys(res) if x and x != d["id"] and x.split(".")[0] in ("scene", "me")]
            if res:
                d["spend_on"] = res
            else:
                d.pop("spend_on", None); d.pop("spend_cap", None)
    for d in out:        # "counts" may name the other tracker by label (the editor) or by id
        if d.get("counts"):
            c = d["counts"]
            c = c if c in {x["id"] for x in out} or c in {x["id"] for x in DEFAULT_FIELDS} else by_label.get(c.lower(), "")
            if c and c != d["id"] and (c.split(".")[0] in ("scene", "me", "chars")):
                d["counts"] = c
            else:
                d.pop("counts", None); d.pop("counts_unit", None)
    for d in out:        # "of" (history) names the tracker whose values are remembered
        if d["kind"] == "history":
            c = d.get("of", "")
            c = c if c in {x["id"] for x in out} or c in {x["id"] for x in DEFAULT_FIELDS} else by_label.get(c.lower(), "")
            if c and c != d["id"] and c.split(".")[0] in ("scene", "me"):
                d["of"] = c
            else:
                d["kind"] = "text"; d.pop("of", None); d.pop("keep", None)
    return out[:40]


# ---------------- a story package's own XP and level scaling ("leveling" in story.json) ----------------
_XP_LABELS = ("xp", "experience")


def clean_leveling(raw) -> dict | None:
    """A package's optional "leveling" block as tracker settings {"levels": [...], "max_level": n}, or None if it sets no usable scale.
    Either "levels" (the XP totals for level 2, 3, ...) or "first" (XP for level 2) with an optional "increase" (how much more each later level costs than the one
    before); "max_level" is optional with both."""
    if not isinstance(raw, dict):
        return None

    def whole(v):
        try:
            n = _num(v) if v is not None else None
        except (OverflowError, ValueError):
            return None
        return int(n) if n is not None and 0 <= n <= 10**9 else None

    lv = raw.get("levels")
    if isinstance(lv, str):
        lv = re.findall(r"\d[\d,]*", lv)
    if isinstance(lv, list) and lv:
        lv = sorted({n for n in map(whole, lv) if n})[:60]
    else:
        first, inc = whole(raw.get("first")), whole(raw.get("increase", 0))
        # three totals are enough: level_for carries the same growth on for every later level
        lv = [first, 2 * first + inc, 3 * first + 3 * inc] if first and inc is not None else []
    if not lv:
        return None
    out = {"levels": lv}
    cap = whole(raw.get("max_level"))
    if cap and cap >= 2:
        out["max_level"] = cap
    return out


def apply_leveling(custom: list[dict], leveling: dict) -> list[dict] | None:
    """The trackers with a package's scale (from clean_leveling) on the XP tracker: the one called XP or Experience, else the first that already has level totals.
    A missing XP or "Level" tracker is added. The scale replaces any the tracker had. None if there is no room for the trackers (40 is the limit)."""
    out = [dict(f) for f in custom]
    usable = [f for f in out if f.get("kind") == "number" and f["id"].split(".")[0] in ("scene", "me")]
    xp = next((f for f in usable if f["label"].strip().lower() in _XP_LABELS), None) or next((f for f in usable if f.get("levels")), None)
    ids = {f["id"] for f in out} | {f["id"] for f in DEFAULT_FIELDS}

    def add(sec: str, label: str, start: str) -> dict:
        fid, n = f"{sec}.{label.lower()}", 2
        while fid in ids:
            fid, n = f"{sec}.{label.lower()}_{n}", n + 1
        ids.add(fid)
        f = {"id": fid, "label": label, "kind": "number", "custom": True, "unit": "", "start": start}
        out.append(f)
        return f

    xp = xp or add("me", "XP", "0")
    sec = xp["id"].split(".")[0]
    if not any(f["id"].startswith(sec + ".") and f["label"].strip().lower() == "level" and f is not xp for f in out):
        add(sec, "Level", "1")
    xp.pop("max_level", None)
    xp.update(leveling)
    return out if len(out) <= 40 else None


# ---------------- reading the narrator's own status panel ----------------
def _status_of(s: str) -> str:
    if re.search(r"🪦|dead", s, re.I):
        return "dead"
    if "🧟" in s or re.search(r"zombie", s, re.I):
        return "zombie"
    if "🧬" in s or re.search(r"immune", s, re.I):
        return "immune"
    return "normal"


def parse_panel(text: str) -> dict | None:
    """{"scene", "me", "chars"} from a ```Info panel with a Characters── section, or None if the reply has no such panel."""
    m = re.search(r"```info\b(.*?)```", text, re.I | re.S)
    if not m:
        return None
    lines = [l.strip() for l in m.group(1).split("\n") if l.strip()]
    ci = next((i for i, l in enumerate(lines) if l.startswith("Characters──")), -1)
    if ci < 0:
        return None
    head, out = lines[:ci], {"scene": {}, "me": {}, "chars": {}}
    sc = (head[1] if len(head) > 1 else "").split("|")
    if len(sc) >= 3:
        out["scene"].update(day=sc[0].strip(), time=sc[1].strip(), place=sc[2].replace('"', "").strip())
    for l in head:
        if l.startswith("Situation:"):
            out["scene"]["situation"] = l[len("Situation:"):].strip()
    pi = next((i for i, l in enumerate(head) if l.endswith("──")), -1)
    if pi >= 0:
        out["me"]["name"] = head[pi][:-2]
    for l in head:
        x = re.match(r'^Alignment:(.*?)\|"([^"]*)"', l)
        if x:
            al = re.sub(r"\[(\d+)(?:\([^)]*\))?\]", r" \1", x.group(1)).replace("/", " · ").strip()
            out["me"]["alignment"] = f"{al} ({x.group(2)})" if x.group(2) else al
        x = re.search(r"Status:([^|]*)", l)
        if x:
            out["me"]["status"] = _status_of(x.group(1))
        x = re.match(r"^Bonds:\s*(.*)$", l)
        if x:
            out["me"]["bonds"] = re.sub(r"\[(\d+)(?:\(([^)]*)\))?\]", lambda k: f" {k.group(1)}" + (f" ({k.group(2).lower()})" if k.group(2) else ""), x.group(1)).replace("/", " · ").replace("  ", " ").strip()
        x = re.search(r"Food:(-?\d+)", l)
        if x:
            out["me"]["stats"] = f"Food {x.group(1)}"
    for l in lines[ci + 1:]:
        if l == "──":
            break
        r = re.match(r"^([A-Z][^:/|(]{0,28}?):(.*)$", l)
        if not r:
            continue
        heart = re.search(r"❤️?\s*(-?\d+)", r.group(2))
        if not heart:
            continue
        parts = r.group(2).split("/")
        kiss = re.search(r"💋\s*:?\s*(\d+)(?:\(([^)]*)\))?", r.group(2))
        c = {"status": _status_of(parts[0]), "affection": int(heart.group(1)), "location": (parts[2].strip() if len(parts) > 2 else "")}
        q = next((p.strip().strip('"') for p in parts if p.strip().startswith('"')), "")
        if q:
            c["thought"] = q
        if kiss and (int(kiss.group(1)) or kiss.group(2)):
            c["bonds"] = f"💋 {kiss.group(1)}" + (f" · {kiss.group(2)}" if kiss.group(2) else "")
        out["chars"][r.group(1).strip()] = c
    return out


def from_state(story: dict) -> dict:
    st = story.get("state") or {}
    out = {"scene": {}, "me": {}, "chars": {}}
    if st.get("when"):
        out["scene"]["time"] = st["when"]
    if st.get("location"):
        out["scene"]["place"] = st["location"]
    bits = [st["sheet"]] if st.get("sheet") else []
    if st.get("hp"):
        bits.append(f"HP {st['hp'][0]}/{st['hp'][1]}")
    if st.get("inventory"):
        bits.append("Items: " + ", ".join(st["inventory"]))
    if bits:
        out["me"]["stats"] = " · ".join(bits)
    for n, v in (st.get("affinity") or {}).items():
        out["chars"][n] = {"affection": v}
    return out


# ---------------- the player's hand edits (Edit the side panel) must stick ----------------
# The narrator still sees its own earlier status lines (or the AI re-reads them) and keeps printing the old value, which would undo the edit on the next reply. So an edit is
# remembered as a guard {"v": new value, "old": [the values it replaced], "turn": n}: a later reading that is just one of the old values is ignored, and the narrator is told
# about the correction. Any other value (the story really changed it) is accepted and ends the guard, as does the narrator printing the new value, or 10 turns passing.
EDIT_TURNS = 10


def _norm(v) -> str:
    n = _num(v)
    return (str(int(n)) if float(n).is_integer() else str(n)) if n is not None else " ".join(str(v if v is not None else "").split()).lower()


def edit_key(sec: str, k: str, name: str | None = None) -> str:
    return f"chars.{k}@{name}" if sec == "chars" else f"{sec}.{k}"


def note_edit(story: dict, key: str, old, new) -> None:
    """Remember that the player set this value by hand (old = what it was, new = what it is now; None / "" = empty)."""
    if _norm(old) == _norm(new):
        return
    tr = story.setdefault("tracker", blank())
    g = (tr.setdefault("_edits", {})).get(key)
    olds = list(g["old"]) if g else []
    for x in ([g["v"]] if g else []) + [old]:          # an earlier edit's value is stale too once edited again
        if x not in olds and _norm(x) != _norm(new):
            olds.append(x)
    tr["_edits"][key] = {"v": new, "old": [o for o in olds if _norm(o)][-6:], "turn": len(story.get("turns") or []) // 2}


def _guarded(story: dict, key: str, incoming, turn: int) -> bool:
    """True when `incoming` is only a stale copy of a value the player edited away (so it must be ignored). Ends the guard when the reading agrees or really differs."""
    tr = story.get("tracker") or {}
    g = (tr.get("_edits") or {}).get(key)
    if not g:
        return False
    if turn - g.get("turn", 0) > EDIT_TURNS or _norm(incoming) == _norm(g["v"]) or not any(_norm(incoming) == _norm(o) for o in g["old"]):
        tr["_edits"].pop(key, None)
        return False
    return True


def _edit_note(story: dict) -> str:
    tr = story.get("tracker") or {}
    ed = tr.get("_edits") or {}
    if not ed:
        return ""
    turn = len(story.get("turns") or []) // 2
    labels = {f["id"]: f["label"] for f in active_fields(story)}
    bits = []
    for key, g in ed.items():
        if turn - g.get("turn", 0) > EDIT_TURNS:
            continue
        name = key.split("@", 1)[1] if "@" in key else ""
        fid = key.split("@", 1)[0]
        bits.append(f"{(name + ' ') if name else ''}{labels.get(fid, fid)} is now {g['v'] if _norm(g['v']) else '(empty)'} (was {', '.join(map(str, g['old'])) or 'empty'})")
    if not bits:
        return ""
    return ("[PLAYER CORRECTIONS to the side panel, made by hand: " + "; ".join(bits) + ". These values are true now and already applied. Do not go back to the old values from your earlier "
            "status lines: print the new ones, and change them only if events in the story cause it.]")


def enforce_edits_text(story: dict, text: str) -> str:
    """A reply that still prints a value the player edited away ("Gold: 50" after they set it to 80) gets the corrected value in its printed status line, so the next reply does not
    copy the stale number. Only the last matching "Label: value" (the status line is at the end) of the scene and player fields."""
    ed = (story.get("tracker") or {}).get("_edits") or {}
    if not ed or not text:
        return text
    turn = len(story.get("turns") or []) // 2
    labels = {f["id"]: f["label"] for f in active_fields(story)}
    for key, g in ed.items():
        if "@" in key or turn - g.get("turn", 0) > EDIT_TURNS or key not in labels or not _norm(g["v"]):
            continue
        for o in g["old"]:
            pat = re.compile(r"(?<![A-Za-z])(" + re.escape(labels[key]) + r")(\s*[:=]\s*\**\s*)(" + re.escape(str(o)) + r")(?![\w.])", re.IGNORECASE)
            ms = list(pat.finditer(text))
            if ms:
                m = ms[-1]
                text = text[:m.start(3)] + str(g["v"]) + text[m.end(3):]
                break
    return text


# ---------------- applying updates, remembering what changed ----------------
def _has_art(story: dict, name: str) -> bool:
    c = next((x for x in story.get("cast") or [] if x["name"].lower() == name.lower()), None)
    return bool(c and c.get("moods"))


def resolve_alias(story: dict, name: str) -> str:
    """A generic label the narrator or tracker used for someone ("Innkeeper") becomes their real name once that character has a name AND pictures."""
    real = (story.get("char_alias") or {}).get(name)
    if real and _has_art(story, real):
        return real
    return cast_name(story, name)


def cast_name(story: dict, name: str) -> str:
    """The full name on the cast list for a short form of it ("Joren" for Joren Vale), when it can only mean one of them; else the name as given."""
    low = " ".join(str(name).lower().split())
    cast = [c for c in story.get("cast") or [] if c.get("name")]
    if not low or any(c["name"].lower() == low for c in cast):
        return next((c["name"] for c in cast if c["name"].lower() == low), name)
    hits = [c["name"] for c in cast if low in [a.lower() for a in c.get("aka") or [] if isinstance(a, str)]
            or low in (c["name"].lower().split()[0], c["name"].lower().split()[-1])]
    return hits[0] if len(set(hits)) == 1 else name


def apply_aliases(story: dict) -> bool:
    """Move tracker rows filed under a generic label to the named character's row (their own values win). True if anything moved."""
    tr, moved = story.get("tracker") or {}, False
    for label, real in list((story.get("char_alias") or {}).items()):
        chars = tr.get("chars") or {}
        if label == real or label not in chars or not _has_art(story, real):
            continue
        row = chars.pop(label)
        dest = chars.setdefault(real, {})
        for k, v in row.items():
            dest.setdefault(k, v)
        for c in tr.get("changes") or []:
            if c.get("n") == label:
                c["n"] = real
        moved = True
    return moved


def _apply(story: dict, new: dict, turn: int) -> list[dict]:
    tr = story.setdefault("tracker", blank())
    changes = []
    for sec in ("scene", "me"):
        for k, v in (new.get(sec) or {}).items():
            if v not in (None, "") and _guarded(story, edit_key(sec, k), v, turn):
                continue
            if v in (None, "") or tr[sec].get(k) == v:
                continue
            changes.append({"s": sec, "n": None, "k": k, "b": tr[sec].get(k), "a": v})
            tr[sec][k] = v
    for name, fields in (new.get("chars") or {}).items():
        if not isinstance(fields, dict):
            continue
        name = resolve_alias(story, name)
        cur = tr["chars"].get(name)
        if cur is None:
            tr["chars"][name] = cur = {}
            changes.append({"s": "chars", "n": name, "k": "*", "b": None, "a": "new character"})
        for k, v in fields.items():
            if v not in (None, "") and _guarded(story, edit_key("chars", k, name), v, turn):
                continue
            if v in (None, "") or cur.get(k) == v:
                continue
            changes.append({"s": "chars", "n": name, "k": k, "b": cur.get(k), "a": v})
            cur[k] = v
    tr["changes"], tr["turn"] = changes, turn
    changes += derive_levels(story)
    changes += derive_counters(story, turn)
    changes += derive_history(story, turn)
    changes += enforce_spent(story)
    from . import clock
    changes += clock.advance(story, turn)
    return changes


def level_for(levels: list[int], xp, cap: int | None = None) -> tuple[int, int | None]:
    """(level, total needed for the next level) for an XP total. Levels after the typed list continue with the last gap growing by the last increase.
    cap: the highest level there is (no next goal once it is reached)."""
    lv, n = list(levels), _num(xp)
    if n is None or not lv:
        return 1, (lv[0] if lv else None)
    while lv[-1] <= n and len(lv) < (cap - 1 if cap else 500):         # past the typed table: keep going with gaps that grow like the last two
        gap = lv[-1] - (lv[-2] if len(lv) > 1 else 0)
        step = gap - ((lv[-2] - lv[-3]) if len(lv) > 2 else 0) if len(lv) > 2 else 0
        lv.append(lv[-1] + gap + max(step, 0))
    if cap:
        lv = lv[:cap - 1]          # level 2 is lv[0], so the cap's own total is lv[cap - 2]
    level = 1 + sum(1 for t in lv if t <= n)
    if cap and level >= cap:
        return cap, None
    return level, next((t for t in lv if t > n), None)


def derive_levels(story: dict) -> list[dict]:
    """For a number tracker with level totals (XP): set the "Level" tracker of the same section from it, so the level never depends on the narrator's arithmetic."""
    tr, out = story.setdefault("tracker", blank()), []
    fields = active_fields(story)
    for f in fields:
        if f.get("kind") != "number" or not f.get("levels"):
            continue
        sec, k = f["id"].split(".")
        if sec not in ("scene", "me") or tr[sec].get(k) is None:
            continue
        target = next((g for g in fields if g["id"].startswith(sec + ".") and g["label"].strip().lower() == "level" and g["id"] != f["id"]), None)
        if not target:
            continue
        lk = target["id"].split(".")[1]
        level, _ = level_for(f["levels"], tr[sec][k], f.get("max_level"))
        if tr[sec].get(lk) != level:
            out.append({"s": sec, "n": None, "k": lk, "b": tr[sec].get(lk), "a": level})
            tr[sec][lk] = level
    return out


def derive_counters(story: dict, turn: int) -> list[dict]:
    """A number tracker that "counts replies since [another tracker] last changed" (for example the turn of the day): the app keeps the count, so the narrator's own counting
    never matters. The first reply under a new value is 1. A second pass over the same reply (the AI's patch after the status line) never counts twice.
    A counter that lives on each character counts per person (the other tracker may be that character's own, e.g. "reassured", or a scene/you value); and with
    counts_unit = days it counts in-world days since the change instead (0 on the day it changed)."""
    tr, out = story.setdefault("tracker", blank()), []
    cnt = tr.setdefault("_cnt", {})
    day = _current_day(story)
    for f in active_fields(story):
        src = f.get("counts")
        if f.get("kind") != "number" or not src or "." not in f["id"] or "." not in src:
            continue
        sec, k = f["id"].split(".", 1)
        ssec, sk = src.split(".", 1)
        if sec not in ("scene", "me", "chars") or ssec not in ("scene", "me", "chars"):
            continue
        for name in (list(tr["chars"]) if sec == "chars" else [None]):
            if ssec == "chars":
                if name is None:
                    continue
                w = str((tr["chars"].get(name) or {}).get(sk))
            else:
                w = str(tr[ssec].get(sk))
            dest = tr["chars"][name] if name else tr[sec]
            key = f["id"] if name is None else f"{f['id']}|{name}"
            st = cnt.get(key)
            if st and st.get("t") == turn:
                if st["w"] != w:
                    st = {"w": w, "n": 1, "t": turn, "d": day}
            elif st is None or st["w"] != w:
                st = {"w": w, "n": 1, "t": turn, "d": day}
            else:
                st = {"w": w, "n": st["n"] + 1, "t": turn, "d": st.get("d", day)}
            cnt[key] = st
            n = st["n"]
            if f.get("counts_unit") == "days" and day is not None and st.get("d") is not None:
                n = max(0, int(day - st["d"]))
            if dest.get(k) != n:
                out.append({"s": sec, "n": name, "k": k, "b": dest.get(k), "a": n})
                dest[k] = n
    return out


def derive_history(story: dict, turn: int) -> list[dict]:
    """A "history" tracker keeps the last few values another tracker has had (newest first), so a rule like "the previous Breaker cannot repeat" can be checked."""
    tr, out = story.setdefault("tracker", blank()), []
    hist = tr.setdefault("_hist", {})
    for f in active_fields(story):
        if f.get("kind") != "history" or not f.get("of") or "." not in f["id"] or "." not in f["of"]:
            continue
        sec, k = f["id"].split(".", 1)
        ssec, sk = f["of"].split(".", 1)
        if sec not in ("scene", "me") or ssec not in ("scene", "me"):
            continue
        cur = tr[ssec].get(sk)
        if cur in (None, ""):
            continue
        cur = str(cur).strip()
        lst = hist.setdefault(f["id"], [])
        if not lst or lst[0].lower() != cur.lower():
            lst.insert(0, cur)
        del lst[int(f.get("keep") or 3):]
        val = " | ".join(lst)
        if tr[sec].get(k) != val:
            out.append({"s": sec, "n": None, "k": k, "b": tr[sec].get(k), "a": val})
            tr[sec][k] = val
    return out


def derived(f: dict) -> bool:
    """Fields the app works out itself (the AI is never asked for them)."""
    return bool(f.get("counts")) and f.get("kind") == "number" or f.get("kind") == "history"


def askable(fields: list[dict]) -> list[dict]:
    return [f for f in fields if not derived(f)]


def pairs(story: dict) -> list[dict]:
    """Every pair the characters have named, with whether BOTH sides name each other: [{"a", "b", "mutual", "field"}] (each pair once)."""
    tr, out, seen = story.get("tracker") or blank(), [], set()
    for f in active_fields(story):
        if f.get("kind") != "pair" or not f["id"].startswith("chars."):
            continue
        k = f["id"].split(".", 1)[1]
        low = {n.lower(): n for n in tr["chars"]}
        for name, flds in tr["chars"].items():
            raw = str(flds.get(k) or "").strip()
            if not raw or raw.lower() in ("none", "nobody", "no one", "n/a", "-", "?"):
                continue
            partner = low.get(resolve_alias(story, raw).lower()) or low.get(raw.lower()) or raw
            back = str((tr["chars"].get(partner) or {}).get(k) or "").strip()
            back = low.get(resolve_alias(story, back).lower()) or back
            mutual = back.lower() == name.lower()
            key = (f["id"], frozenset((name.lower(), partner.lower()))) if mutual else (f["id"], name.lower(), partner.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append({"a": name, "b": partner, "mutual": mutual, "field": f["label"]})
    return out


def _pair_note(story: dict) -> str:
    ps = pairs(story)
    if not ps:
        return ""
    m = [f"{p['a']} and {p['b']}" for p in ps if p["mutual"]]
    one = [f"{p['a']} chose {p['b']} but {p['b']} has not chosen {p['a']}" for p in ps if not p["mutual"]]
    return "[PAIRS (cross-checked by the app): " + ("mutual: " + "; ".join(m) + ". " if m else "") + ("NOT mutual yet (not a pair until both choose each other): " + "; ".join(one) + "." if one else "") + "]"


def _history_note(story: dict) -> str:
    tr, notes = story.get("tracker") or blank(), []
    for f in active_fields(story):
        if f.get("kind") == "history" and f["id"].split(".")[0] in ("scene", "me"):
            sec, k = f["id"].split(".")
            if tr[sec].get(k):
                src = next((g["label"] for g in active_fields(story) if g["id"] == f.get("of")), "its tracker")
                notes.append(f"{f['label']} (the last {f.get('keep', 3)} values of {src}, newest first): {tr[sec][k]}")
    return ("[HISTORY (kept by the app): " + "; ".join(notes) + ". Use it for any rule about not repeating or remembering earlier ones.]") if notes else ""


def hidden_fields(story: dict) -> list[dict]:
    return [f for f in active_fields(story) if f.get("hidden")]


def _hidden_note(story: dict) -> str:
    hf = hidden_fields(story)
    if not hf:
        return ""
    lines = []
    for f in hf:
        where = {"scene": "scene", "me": "player", "chars": "each character"}[f["id"].split(".")[0]]
        lines.append(f"- {f['label']} ({where}, {f['kind']})" + (f": {f['note']}" if f.get("note") else ""))
    return ("[NARRATOR-ONLY TRACKERS: state the story keeps for you that the player must never see. The current values are in the side-panel JSON above under their ids. "
            "Never print, quote, hint at or confirm these values in the story text or a status line. When one changes, end your reply with ONE hidden line "
            "<hidden>{\"scene\": {\"Label\": value}, \"me\": {\"Label\": value}, \"chars\": {\"Name\": {\"Label\": value}}}</hidden> listing only the changed ones (use the labels below as keys; leave out empty groups). "
            "The app removes that line before the player sees the reply.\n" + "\n".join(lines) + "]")


HIDDEN_RE = re.compile(r"<hidden>(.*?)(?:</hidden>|\Z)", re.DOTALL | re.IGNORECASE)


def split_hidden(story: dict, text: str) -> tuple[str, dict]:
    """Take the narrator's hidden update line out of the reply. Returns (the text without it, a patch for apply_patch). Only narrator-only trackers are accepted."""
    found = HIDDEN_RE.findall(text or "")
    if not found:
        return text, {}
    clean = HIDDEN_RE.sub("", text).rstrip()
    by = {}
    for f in hidden_fields(story):
        sec, k = f["id"].split(".", 1)
        by[f["label"].lower()] = (sec, k)
        by[f["id"].lower()] = (sec, k)
        by[k.lower()] = (sec, k)
    patch: dict = {"scene": {}, "me": {}, "chars": {}}
    for raw in found:
        try:
            d = json.loads(raw.strip())
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        for sec in ("scene", "me"):
            for lab, v in (d.get(sec) or {}).items() if isinstance(d.get(sec), dict) else []:
                hit = by.get(str(lab).lower())
                if hit and hit[0] == sec:
                    patch[sec][hit[1]] = v
        for name, flds in (d.get("chars") or {}).items() if isinstance(d.get("chars"), dict) else []:
            if isinstance(flds, dict):
                for lab, v in flds.items():
                    hit = by.get(str(lab).lower())
                    if hit and hit[0] == "chars":
                        patch["chars"].setdefault(str(name).strip(), {})[hit[1]] = v
    return clean, patch


def _counter_note(story: dict) -> str:
    tr, notes = story.get("tracker") or blank(), []
    day = _current_day(story)
    for f in active_fields(story):
        if f.get("kind") == "number" and f.get("counts") and f["id"].split(".")[0] in ("scene", "me", "chars"):
            sec, k = f["id"].split(".")
            src = next((g["label"] for g in active_fields(story) if g["id"] == f["counts"]), "its tracker")
            days = f.get("counts_unit") == "days" and day is not None
            if sec == "chars":
                vals = [f"{n} = {c[k]}" for n, c in tr["chars"].items() if c.get(k) is not None]
                if vals:
                    notes.append(f"{f['label']} per person ({'in-world days' if days else 'replies'} since their {src} last changed): " + ", ".join(vals))
            elif tr[sec].get(k) is not None:
                if days:
                    notes.append(f"{f['label']} = {tr[sec][k]} (in-world days since {src} last changed)")
                else:
                    notes.append(f"{f['label']} = {tr[sec][k]} (replies so far since {src} last changed; the reply you write now is number {int(tr[sec][k]) + 1} under the current {src})")
    return ("[COUNTERS (kept by the app; use these numbers and do not print them): " + "; ".join(notes) + ".]") if notes else ""


# ---------------- stat points the player spends with buttons (the app does the arithmetic; the narrator is told the result) ----------------
def points_field(story: dict) -> dict | None:
    return next((f for f in active_fields(story) if f.get("kind") == "number" and f.get("spend_on") and f["id"].split(".")[0] in ("scene", "me")), None)


def spend_targets(story: dict) -> list[dict]:
    pf = points_field(story)
    if not pf:
        return []
    by = {f["id"]: f for f in active_fields(story)}
    return [by[i] for i in pf["spend_on"] if i in by and by[i].get("kind") == "number"]


def seed_from_text(story: dict, text: str) -> int:
    """Starting values for the stats and the points left, read from the avatar sheet ("Strength 8, Reflexes 6 ... Free points to assign at the start: 5"), for the ones the
    side panel does not hold yet. Returns how many were set."""
    pf = points_field(story)
    if not pf or not text:
        return 0
    tr, n = story.setdefault("tracker", blank()), 0
    for f in [pf] + spend_targets(story):
        sec, k = f["id"].split(".", 1)
        if tr[sec].get(k) not in (None, ""):
            continue
        if f.get("start") not in (None, "") and f.get("kind") in ("slider", "number"):     # the author's own starting value wins over a guess from the sheet's words
            try:
                tr[sec][k] = int(float(f["start"])); n += 1
                continue
            except ValueError:
                pass
        if f is pf:       # "Points: 53" first, then "53 points" (a number before the label), and only then the loose "Free points to assign at the start: 5"
            lab = re.escape(f["label"])
            m = (re.search(r"(?i)(?<![\w])" + lab + r"\b[ \t]*[:=]?[ \t]*(-?\d+)", text)
                 or re.search(r"(?i)(?<![\w.])(-?\d+)[ \t]+(?:[a-z]+[ \t]+){0,2}?" + lab + r"\b", text)
                 or re.search(r"(?i)\b" + lab + r"\b[^0-9\n]{0,60}?(-?\d+)", text)
                 or re.search(r"(?i)(?<![\w.])(-?\d+)[ \t]+(?:[a-z]+[ \t]+){0,2}?points?\b", text)
                 or re.search(r"(?i)\bpoints?\b[^0-9\n]{0,60}?(-?\d+)", text))
        else:
            m = re.search(r"(?i)(?<![\w])" + re.escape(f["label"]) + r"\b[ \t]*[:=]?[ \t]*(-?\d+)", text)
        if m:
            tr[sec][k] = int(m.group(1)); n += 1
    return n


def spend(story: dict, target_id: str, n: int) -> dict:
    """Move n points (negative = take back a spend not yet sent to the narrator) from the points tracker to a stat or skill. Raises ValueError with a message for the player."""
    pf = points_field(story)
    tgt = next((t for t in spend_targets(story) if t["id"] == target_id), None)
    if not pf or not tgt or n == 0:
        raise ValueError("That cannot be spent on.")
    tr = story.setdefault("tracker", blank())
    psec, pk = pf["id"].split(".", 1)
    tsec, tk = tgt["id"].split(".", 1)
    points, cur = _num(tr[psec].get(pk)), _num(tr[tsec].get(tk)) or 0
    pend = tr.setdefault("_spent", [])
    row = next((r for r in pend if r["id"] == tgt["id"]), None)
    if n > 0:
        if points is None or points < n:
            raise ValueError("Not enough points left.")
        if pf.get("spend_cap") and cur + n > pf["spend_cap"]:
            raise ValueError(f"{tgt['label']} cannot go above {pf['spend_cap']} by spending points.")
    else:
        if not row or row["n"] + n < 0:
            raise ValueError("Only points spent since your last move can be taken back.")
    new_t, new_p = cur + n, (points or 0) - n
    tr["changes"] = [c for c in tr.get("changes", []) if not (c.get("s") == tsec and c.get("k") in (tk, pk) and c.get("spent"))]
    tr[tsec][tk], tr[psec][pk] = int(new_t) if float(new_t).is_integer() else new_t, int(new_p) if float(new_p).is_integer() else new_p
    if row:
        row["n"] += n
        if row["n"] == 0:
            pend.remove(row)
    else:
        pend.append({"id": tgt["id"], "label": tgt["label"], "n": n})
    tr["changes"] += [{"s": tsec, "n": None, "k": tk, "b": cur, "a": tr[tsec][tk], "spent": True}, {"s": psec, "n": None, "k": pk, "b": points, "a": tr[psec][pk], "spent": True}]
    return {"stat": tr[tsec][tk], "points": tr[psec][pk]}


def spent_note(story: dict, pending: list[dict]) -> str:
    """The hidden note for the move that follows a spend: the values are final, the narrator must not change them."""
    pf, tr = points_field(story), story.get("tracker") or blank()
    if not pending or not pf:
        return ""
    psec, pk = pf["id"].split(".", 1)
    bits = []
    for r in pending:
        tsec, tk = r["id"].split(".", 1)
        bits.append(f"{r['label']} {r['n']:+d} (now {tr[tsec].get(tk)})")
    return ("[POINTS SPENT BY THE PLAYER through the app since their last move: " + ", ".join(bits) + f". {pf['label']} left: {tr[psec].get(pk)}. These values are final and already applied: "
            f"print them in the status line exactly as given, narrate nothing that changes them, and never spend, assign or choose {pf['label'].lower()} yourself.]")


def enforce_spent(story: dict) -> list[dict]:
    """After a reply's numbers are read: stats the player spent points on keep at least the spent value, and the points left are not allowed to stay at the old total
    (a narrator that ignores the spend or prints the old numbers is put right). Awards the narrator gives on top (higher numbers) are kept."""
    tr = story.get("tracker") or {}
    lock = tr.get("_lock")
    pf = points_field(story)
    if not lock or not pf:
        return []
    out = []
    for tid, want in (lock.get("stats") or {}).items():
        sec, k = tid.split(".", 1)
        have = _num(tr.get(sec, {}).get(k))
        if have is None or have < want:
            out.append({"s": sec, "n": None, "k": k, "b": tr[sec].get(k), "a": want})
            tr[sec][k] = want
    psec, pk = pf["id"].split(".", 1)
    have = _num(tr.get(psec, {}).get(pk))
    if lock.get("points_before") is not None and have is not None and have == lock["points_before"] and lock["points_after"] != lock["points_before"]:
        out.append({"s": psec, "n": None, "k": pk, "b": tr[psec].get(pk), "a": lock["points_after"]})
        tr[psec][pk] = lock["points_after"]
    return out


def enforce_text(story: dict, text: str) -> str:
    """The reply right after the player spent points: its printed status line is put right the same way enforce_spent puts the tracker right. A stat the player spent on that
    the reply still prints at the old value gets the spent value, and the points left, printed at the old total, get the real total. Without this the stale numbers stay in the
    reply, the next status line copies them (or the next reply reads them back), and the spend is quietly lost."""
    tr = story.get("tracker") or {}
    lock, pf = tr.get("_lock"), points_field(story)
    if not lock or not pf or not text:
        return text

    def put(label: str, fix) -> None:
        nonlocal text
        pat = re.compile(r"(?<![A-Za-z])(" + re.escape(label) + r")(\s*[:=]\s*\**\s*)(-?\d+(?:\.\d+)?)(?!\d)", re.IGNORECASE)
        ms = list(pat.finditer(text))
        if not ms:
            return
        m = ms[-1]                                      # the status line is at the end of the reply
        new = fix(float(m.group(3)))
        if new is not None:
            text = text[:m.start(3)] + (str(int(new)) if float(new).is_integer() else str(new)) + text[m.end(3):]

    by = {t["id"]: t["label"] for t in spend_targets(story)}
    for tid, want in (lock.get("stats") or {}).items():
        if tid in by and want is not None:
            put(by[tid], lambda v, w=want: w if v < w else None)
    if lock.get("points_before") is not None and lock.get("points_after") is not None and lock["points_after"] != lock["points_before"]:
        put(pf["label"], lambda v: lock["points_after"] if v == lock["points_before"] else None)
    return text


_XP_PLUS = re.compile(r"\bXP\s*\+\s*(\d+)", re.IGNORECASE)
_XP_REWARD = re.compile(r"\b(\d+)\s*XP\b", re.IGNORECASE)


def xp_gain(reply: str) -> int:
    """XP the reply itself awards, read from its notifications: "XP +80: two dusk stalkers", and the reward of a quest that was COMPLETED (not one that was only started)."""
    total = 0
    for ln in reply.split("\n"):
        low = ln.lower()
        if _XP_PLUS.search(ln):
            total += sum(int(x) for x in _XP_PLUS.findall(ln))
        elif "quest completed" in low or "quest complete" in low or "completed:" in low:
            r = low.split("reward", 1)
            if len(r) == 2:
                m = _XP_REWARD.search(r[1])
                if m:
                    total += int(m.group(1))
    return total


def enforce_xp_text(story: dict, text: str) -> str:
    """XP is a running total that only goes up (unless the story takes it away). A reply whose printed status line shows LESS XP than the story had before it
    (a helper or narrator that reset it, or read a quest's "Reward: 20 XP" as the total) is put right: the old total plus what the reply itself awards, with the
    goal for the next level and the Level number worked out from the story's own level table."""
    tr = story.get("tracker") or {}
    fields = active_fields(story)
    for f in fields:
        if f.get("kind") != "number" or not f.get("levels"):
            continue
        sec, k = f["id"].split(".")
        prev = _num((tr.get(sec) or {}).get(k))
        if prev is None or sec not in ("scene", "me"):
            continue
        pat = re.compile(r"(?<![A-Za-z])" + re.escape(f["label"]) + r"(\s*[:=]\s*\**\s*)(\d+(?:\.\d+)?)(\s*/\s*)?(\d+)?", re.IGNORECASE)
        ms = list(pat.finditer(text))
        if not ms:
            continue
        m = ms[-1]
        printed = float(m.group(2))
        shrank = printed < prev
        xp = prev + xp_gain(text) if shrank else printed
        level, nxt = level_for(f["levels"], xp, f.get("max_level"))
        goal_bad = bool(m.group(3) and m.group(4) and nxt and int(m.group(4)) != nxt)        # "XP: 90/50": the goal and the Level are worked out from the story's own table
        if not shrank and not goal_bad:
            continue
        rep = (str(int(xp)) if float(xp).is_integer() else str(xp)) + ((m.group(3) or "") + str(nxt) if m.group(3) and nxt else "")
        text = text[:m.start(2)] + rep + text[m.end():]
        lv = next((g for g in fields if g["id"].startswith(sec + ".") and g["label"].strip().lower() == "level" and g["id"] != f["id"]), None)
        if lv:
            lp = re.compile(r"(?<![A-Za-z])" + re.escape(lv["label"]) + r"(\s*[:=]\s*\**\s*)(\d+)", re.IGNORECASE)
            lms = list(lp.finditer(text))
            if lms:
                text = text[:lms[-1].start(2)] + str(level) + text[lms[-1].end(2):]
    return text


def _clock_note(story: dict) -> str:
    from . import clock
    return clock.note(story)


# ---------------- quest deadlines ("Deadline: Day 9") read from the quest notification, checked against the Day tracker ----------------
_QUEST_LINE = re.compile(r"^[ \t>*_`]*\[(?:(?:SYSTEM[ _-]*)?NOTIFICATION|QUEST)\][ \t*_`]*(?:quest[ \t]*)?(started|updated|new|given|completed|failed)[ \t]*[:\-]?[ \t]*(.+?)[ \t*_`]*$", re.IGNORECASE | re.MULTILINE)
_DEADLINE = re.compile(r"(?:deadline|due|by|before|until)\s*[:\-]?\s*(?:the end of\s+|end of\s+)?day\s*(\d+)", re.IGNORECASE)


def _qkey(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()


def parse_deadlines(story: dict, reply: str) -> None:
    """Remember each quest's deadline day from its notification; forget it when the quest is completed or failed."""
    tr = story.setdefault("tracker", blank())
    dl = [d for d in tr.get("_deadlines", []) if isinstance(d, dict)]
    for m in _QUEST_LINE.finditer(reply):
        verb, line = m.group(1).lower(), m.group(2)
        name = re.split(r"\s*(?:\(|\.\s|Objectives|Reward|Deadline)", line)[0].strip(" .:*_")
        if not name:
            continue
        if verb in ("completed", "failed"):
            dl = [d for d in dl if _qkey(d["name"]) != _qkey(name) and _qkey(name) not in _qkey(d["name"])]
            continue
        dm = _DEADLINE.search(line)
        if dm:
            dl = [d for d in dl if _qkey(d["name"]) != _qkey(name)] + [{"name": name[:60], "day": int(dm.group(1))}]
    if dl:
        tr["_deadlines"] = dl[-20:]
    else:
        tr.pop("_deadlines", None)


def _current_day(story: dict):
    tr = story.get("tracker") or {}
    for f in active_fields(story):
        if f["label"].strip().lower() == "day" and f["id"].split(".")[0] in ("scene", "me"):
            sec, k = f["id"].split(".", 1)
            from . import clock
            return clock.day_number(story)
    return None


def _deadline_note(story: dict) -> str:
    dl = (story.get("tracker") or {}).get("_deadlines") or []
    day = _current_day(story)
    if not dl or day is None:
        return ""
    active = [q for sec in ("me", "scene") for v in (story.get("tracker") or {}).get(sec, {}).values() if isinstance(v, list) for q in v if isinstance(q, dict) and q.get("status", "active") == "active"]
    out = []
    for d in dl:
        if active and not any(_qkey(q["name"]) == _qkey(d["name"]) or _qkey(d["name"]) in _qkey(q["name"]) or _qkey(q["name"]) in _qkey(d["name"]) for q in active):
            continue                  # a quest the log no longer shows as active
        if day > d["day"]:
            out.append(f"'{d['name']}' is OVERDUE (deadline Day {d['day']}; it is now Day {int(day)}): resolve it now as failed unless the story shows it was done, with its Failed notification")
        elif day == d["day"]:
            out.append(f"'{d['name']}' is due TODAY (deadline Day {d['day']})")
        elif d["day"] - day == 1:
            out.append(f"'{d['name']}' is due TOMORROW (deadline Day {d['day']})")
    return ("[QUEST DEADLINES, kept by the app: " + "; ".join(out) + ".]") if out else ""


def update_from_reply(story: dict, reply: str, turn: int) -> bool:
    """Read the reply's own status panel (or the state block). Returns True if something was read."""
    parse_deadlines(story, reply)
    sb = story.get("sidebar") or default_sidebar()
    if sb["mode"] == "ai":      # the AI alone keeps this panel up to date (mixing in the narrator's own panel would make values flicker)
        story.setdefault("tracker", blank())["changes"] = []
        return False
    parsed = parse_panel(reply)
    if parsed is None and sb["mode"] == "prompt" and story.get("use_state_block", True) and story.get("state"):
        parsed = from_state(story)
    if parsed is None:
        story.setdefault("tracker", blank())["changes"] = []
        return False
    keep = {f["id"] for f in (DEFAULT_FIELDS if effective_mode(sb) == "prompt" else active_fields(story))}      # left to the prompt: whatever its panel prints
    parsed = {"scene": {k: v for k, v in (parsed.get("scene") or {}).items() if f"scene.{k}" in keep},
              "me": {k: v for k, v in (parsed.get("me") or {}).items() if f"me.{k}" in keep or k == "name"},
              "chars": {n: {k: v for k, v in f.items() if f"chars.{k}" in keep} for n, f in (parsed.get("chars") or {}).items()}}
    _apply(story, parsed, turn)
    return True


def seed_starts(story: dict) -> None:
    """Give the story's own trackers their starting values (a custom field's "start") where nothing has been written yet. Only your own and scene scopes; a person's value starts empty."""
    tr = story.setdefault("tracker", blank())
    for f in custom_fields(story):
        sec, k = f["id"].split(".", 1)
        if f.get("start") in (None, "") or sec not in ("me", "scene"):
            continue
        cur = (tr.setdefault(sec, {})).get(k)
        if cur in (None, ""):
            v = f["start"]
            if f["kind"] in ("slider", "number"):
                try:
                    v = float(v) if "." in str(v) else int(float(v))
                except ValueError:
                    continue
            tr[sec][k] = v


def rebuild(story: dict) -> None:
    """Start over and replay every narrator panel in order (so the last turn's changes are measured against the one before)."""
    old = story.get("tracker") or blank()
    story["tracker"] = blank()
    n = 0
    for i, t in enumerate(story.get("turns", [])):
        if t["role"] == "assistant":
            n += 1
            update_from_reply(story, t["text"], i // 2 + 1)
    for f in custom_fields(story):      # values the AI keeps for the player's own trackers can't be re-read from the narrator's panel: carry them over
        sec, k = f["id"].split(".")
        if sec == "chars":
            for name, flds in (old.get("chars") or {}).items():
                if k in flds:
                    story["tracker"]["chars"].setdefault(name, {})[k] = flds[k]
        elif k in (old.get(sec) or {}):
            story["tracker"][sec][k] = old[sec][k]
    story["tracker"]["turn"] = old.get("turn", story["tracker"]["turn"])
    seed_starts(story)
    for k in ("qprune", "qdone", "journal"):
        if k in old:
            story["tracker"][k] = old[k]


def _remember_done(story: dict, names) -> None:
    done = story.setdefault("tracker", blank()).setdefault("qdone", [])
    for n in names:
        if n and not any(d.lower() == str(n).lower() for d in done):
            done.append(str(n))
    del done[:-60]


def _to_journal(story: dict, quests: list[dict], turn: int) -> None:
    """Finished and failed quests leave the quest log a turn later; the journal keeps them (newest last, up to 100)."""
    j = story.setdefault("tracker", blank()).setdefault("journal", [])
    for q in quests:
        if not any(x["name"].lower() == q["name"].lower() and x.get("status") == q.get("status") for x in j[-30:]):
            j.append({**q, "turn": turn})
    del j[:-100]


def _same_quest(a: str, b: str) -> bool:
    a, b = a.strip().lower(), b.strip().lower()
    return bool(a and b and (a == b or a.startswith(b) or b.startswith(a)))


# A quest or objective is finished only when the reply says so in so many words ("QUEST COMPLETED: ...", "Objective complete!", "you completed the quest",
# a ticked box). A reward that is only offered ("Reward if completed: 10 XP") or a reply that only leads up to it ("waiting for you to mark it complete") is not.
_NOT_YET = re.compile(r"\b(?:if|when|once|until|upon|on|after|before|to)\s+(?:\w+\s+){0,2}?(?:complet\w*|finish\w*|clear\w*)", re.IGNORECASE)
_DONE_CUE = re.compile(r"\b(?:quest|objective|task|mission)s?\b\W*(?:\w+\W+){0,3}?(?:complete[d!]?|cleared|accomplished|fulfilled|finished|done)\b"
                       r"|\b(?:complete[d]?|cleared|accomplished|fulfilled|finished)\s*[:!\-\u2014]"
                       r"|\b(?:completed|finished|cleared|accomplished|fulfilled)\s+(?:the\s+|your\s+|an?\s+)?(?:\w+\s+){0,3}?(?:quest|objective|task|mission)"
                       r"|[\u2713\u2714\u2611\u2705]|\[x\]", re.IGNORECASE)
_QWORDS = set("quest objective task mission the a an and or of to in for with your you some".split())


def _qwords(text: str) -> set:
    return {w for w in re.findall(r"[a-z']{3,}", str(text).lower()) if w not in _QWORDS}


def _says_done(reply: str, name: str) -> bool:
    """Does the reply announce this quest or objective finished? A line with a completion cue that names it (or is a bare "objective complete" line)."""
    want = _qwords(name)
    lines = [_NOT_YET.sub(" ", ln) for ln in reply.split("\n")]
    for i, ln in enumerate(lines):
        if not _DONE_CUE.search(ln):
            continue
        near = " ".join(lines[max(0, i - 2):i + 3])
        if not want or want & _qwords(near) or not _qwords(_DONE_CUE.sub(" ", ln)):
            return True
    return False


def _reward_xp(reward: str) -> int:
    m = re.search(r"(\d+)\s*XP\b", reward or "", re.IGNORECASE)
    return int(m.group(1)) if m else 0


def check_quests(story: dict, patch: dict, reply: str) -> list[str]:
    """Before an AI-written patch is applied: a quest it marks completed, or an objective it ticks, that the reply does not actually announce as done is
    put back (status active, objective not done), and that quest's XP reward is taken back out of an XP increase in the same patch. Returns what was put back."""
    if not isinstance(patch, dict) or not reply:
        return []
    tr = story.get("tracker") or blank()
    undone, xp_back = [], 0
    for f in active_fields(story):
        if f["kind"] != "quests" or f["id"].startswith("chars."):
            continue
        sec, k = f["id"].split(".", 1)
        got = (patch.get(sec) or {}).get(k)
        quests = clean_quests(got) if got not in (None, "") else None
        if not quests:
            continue
        before = {q["name"].lower(): q for q in (tr.get(sec) or {}).get(k) or [] if isinstance(q, dict)}
        for q in quests:
            old = before.get(q["name"].lower()) or {}
            was_done = {o.get("text", "").lower() for o in old.get("objectives") or [] if o.get("done")}
            for o in q["objectives"]:
                if o.get("done") and o.get("text", "").lower() not in was_done and not _says_done(reply, o.get("text", "")) and not _says_done(reply, q["name"]):
                    o["done"] = False
                    undone.append(f"{q['name']}: {o.get('text', '')}")
            if q.get("status") == "completed" and old.get("status") != "completed" and not _says_done(reply, q["name"]):
                q["status"] = "active"
                undone.append(q["name"])
                xp_back += _reward_xp(q.get("reward", ""))
        patch[sec][k] = quests
    if xp_back:
        for f in active_fields(story):
            xp_field = f.get("levels") or re.fullmatch(r"\s*(?:xp|exp|experience(?: points)?)\s*", str(f.get("label", "")), re.IGNORECASE)
            if f.get("kind") not in ("number", "text") or not xp_field or f["id"].startswith("chars."):
                continue
            sec, k = f["id"].split(".", 1)
            new, cur = (patch.get(sec) or {}).get(k), _num((tr.get(sec) or {}).get(k))
            n = _num(new)
            if n is None or cur is None or n - cur < xp_back:
                continue
            fixed = n - xp_back
            fixed = int(fixed) if float(fixed).is_integer() else fixed
            patch[sec][k] = re.sub(r"-?[\d,]+(?:\.\d+)?", str(fixed), str(new), count=1) if isinstance(new, str) else fixed
    return undone


def apply_patch(story: dict, patch: dict, turn: int, bad: list | None = None) -> list[dict]:
    """Apply an AI-written patch. Values are converted to what each field needs; values that don't fit are left out and, when `bad` is a list, reported there as (field id, name or None, value)."""
    fields = {f["id"]: f for f in active_fields(story)}
    clean = {"scene": {}, "me": {}, "chars": {}}
    tr0 = story.get("tracker") or blank()
    gone = {}           # quest logs: quests finished or failed last turn have been shown for a turn; clear them now
    if tr0.get("qprune", 0) < turn:          # once per turn (the repair call and the narrator's own panel read share the turn number)
        if any(f["kind"] == "quests" for f in fields.values()):
            story.setdefault("tracker", blank())["qprune"] = turn
        for fid, f in fields.items():
            if f["kind"] == "quests":
                sec, k = fid.split(".")
                cur = tr0.get(sec, {}).get(k) or []
                gone[k] = {q["name"].lower() for q in cur if q.get("status") in DONE_STATES}
                _remember_done(story, gone[k])
                _to_journal(story, [q for q in cur if q.get("status") in DONE_STATES], turn)
                if gone[k]:
                    clean[sec][k] = [q for q in cur if q.get("status") not in DONE_STATES]

    def take(sec, name, k, v, dest):
        f = fields.get(f"{sec}.{k}")
        if not f or v in (None, ""):
            return
        got = coerce(f, v)
        if got is None:
            if bad is not None:
                bad.append((f["id"], name, v))
            return
        if f["kind"] == "quests":
            _remember_done(story, [q["name"] for q in got if q.get("status") in DONE_STATES])
            finished = (story.get("tracker") or {}).get("qdone") or []     # a quest that is over does not come back as active (the AI re-reading the story may list it again)
            got = [q for q in got if q["name"].lower() not in gone.get(k, set())
                   and not (q.get("status") not in DONE_STATES and any(_same_quest(q["name"], d) for d in finished))]
            old = [q for q in (tr0.get(sec, {}).get(k) or []) if q.get("reward")]
            for q in got:    # a reward that was announced stays, even if a later reading leaves it out or writes "unknown"
                if q["reward"].strip().lower() in ("", "unknown", "none", "n/a", "?", "tbd"):
                    n = q["name"].lower()
                    hit = next((o for o in old if o["name"].lower() == n or o["name"].lower().startswith(n) or n.startswith(o["name"].lower())), None)
                    q["reward"] = hit["reward"] if hit else ""
        dest[k] = got
    for sec in ("scene", "me"):
        for k, v in (patch.get(sec) or {}).items():
            take(sec, None, k, v, clean[sec])
    for name, flds in (patch.get("chars") or {}).items():
        if isinstance(flds, dict) and isinstance(name, str) and name.strip():
            d = clean["chars"].setdefault(name.strip(), {})
            for k, v in flds.items():
                take("chars", name.strip(), k, v, d)
    return _apply(story, clean, turn)


# ---------------- what the narrator sees, what the AI is asked ----------------
def visible(story: dict) -> dict:
    tr = story.get("tracker") or blank()
    keep = {f["id"] for f in active_fields(story)}
    out = {"scene": {}, "me": {}, "chars": {}}
    for sec in ("scene", "me"):
        out[sec] = {k: v for k, v in tr[sec].items() if f"{sec}.{k}" in keep}
    for name, fields in tr["chars"].items():
        f = {k: v for k, v in fields.items() if f"chars.{k}" in keep}
        if f:
            out["chars"][name] = f
    return {k: v for k, v in out.items() if v}


def _quest_note(story: dict) -> str:
    """A story with a quest log: say so when it holds no active quest. An empty log is left out of the panel, so without this the narrator is never
    reminded that the story has quests at all (a long prompt's quest rules then quietly drift out of use)."""
    tr = story.get("tracker") or blank()
    qf = [f for f in active_fields(story) if f["kind"] == "quests" and not f["id"].startswith("chars.")]
    if not qf:
        return ""
    for f in qf:
        sec, k = f["id"].split(".")
        if any(isinstance(q, dict) and q.get("status", "active") == "active" for q in (tr.get(sec) or {}).get(k) or []):
            return ""
    return ("[QUEST LOG: no active quest. This story keeps a quest log: when the story gives one (an order, a task, a goal, a lead), announce it in the story "
            "and print its quest notification as the story's rules describe, so the log can show it.]")


def _level_note(story: dict) -> str:
    tr, notes = story.get("tracker") or blank(), []
    for f in active_fields(story):
        if f.get("kind") == "number" and f.get("levels") and f["id"].split(".")[0] in ("scene", "me"):
            sec, k = f["id"].split(".")
            if tr[sec].get(k) is not None:
                level, nxt = level_for(f["levels"], tr[sec][k], f.get("max_level"))
                notes.append(f"{f['label']} {tr[sec][k]} = level {level}" + (f"; next level at {nxt}" if nxt else " (the highest level: no more level-ups)" if f.get("max_level") else ""))
    return ("[LEVELS (worked out by the app from the totals; use these numbers): " + "; ".join(notes) + ". When the total reaches the next level, announce the level-up.]") if notes else ""


def tail_text(story: dict) -> str:
    v, note = visible(story), "\n\n".join(x for x in (_quest_note(story), _level_note(story), _counter_note(story), _history_note(story), _pair_note(story), _hidden_note(story), _deadline_note(story), _clock_note(story), _edit_note(story)) if x)
    if not v:
        return note
    return ("[SIDE PANEL: the tracked state of the story as the player sees it. Keep it consistent: a value changes only when events in the story cause it, "
            "and only by the amount the story supports. A quest with status completed was finished last turn and its reward already given: do not give it again.]\n"
            + json.dumps(v, ensure_ascii=False) + ("\n\n" + note if note else ""))


def clear_custom_values(story: dict) -> None:
    """Forget the values of the story's own trackers (so they can be read again from the story)."""
    tr = story.setdefault("tracker", blank())
    for f in custom_fields(story):
        sec, k = f["id"].split(".")
        if sec == "chars":
            for flds in (tr.get("chars") or {}).values():
                flds.pop(k, None)
        else:
            (tr.get(sec) or {}).pop(k, None)
    tr["changes"] = []


def snapshot(story: dict) -> dict:
    return copy.deepcopy(story.get("tracker") or blank())


READ_RULES = """How to read the story:
- Facts come from what the narrator says HAPPENED, not from what the player asks, wonders about or proposes. The player's move is context only; a question about a reward is not a reward.
- A reward, price, bonus or amount that is only promised, offered, quoted, explained or asked about ("reward on completion", "you could earn", "costs 100 gold", shop lists) has NOT happened: never add it to a value and never mark a quest completed because of it.
- Prefer the narrator's structured status text (a [SYSTEM NOTIFICATION] or status block with "Total", "Current Status", levels and stats) over prose. When it states a total or current value, use exactly that number; do not add up amounts yourself.
- A number changes only when the narrator says it was gained, lost, spent or set. If the story does not state it, leave the field out. Number and slider fields take only numbers: words like "baseline" or "unchanged" are not numbers, so leave the field out.
- Quests: keep each quest's name, objectives and reward wording exactly as the narrator wrote them; do not rename quests or invent objectives. Tick an objective only when the narrator says it is done (a checked box, "completed"), never for partial progress (16/20 is not done). Set status completed only when the narrator announces the quest complete and grants its reward in that same reply. A reward that was announced earlier stays in the quest's reward text; if no reward has been stated yet, use an empty string."""

def gaps(story: dict, fields: list[dict], reply: str) -> str:
    """Named characters in this reply whose tracked values were never filled in: the update only writes what changed, so without this a value such as
    Trust would stay empty for the whole story."""
    ask = [f for f in fields if f["id"].startswith("chars.") and f.get("kind") in ("slider", "status", "number")]
    if not ask:
        return ""
    chars, rows = (story.get("tracker") or {}).get("chars") or {}, []
    for c in story.get("cast") or []:
        if c.get("player") or c.get("generic") or not re.search(rf"\b{re.escape(c['name'].split()[0])}\b", reply, re.IGNORECASE):
            continue
        miss = [f["id"].split(".", 1)[1] for f in ask if (chars.get(c["name"]) or {}).get(f["id"].split(".", 1)[1]) in (None, "")]
        if miss:
            rows.append(f"- {c['name']}: {', '.join(miss)}")
    return ("STILL EMPTY (never filled in; if the character is really in this reply, also give the value that fits how they behave toward the player now, and for a "
            "stranger a value near the neutral start of the range):\n" + "\n".join(rows[:6])) if rows else ""


_EMPTY = {"unknown", "n/a", "na", "none", "null", "not present", "unspecified", "not specified", "unclear", "?", "-"}


def right_now(story: dict, fields: list[dict], reply: str) -> str:
    """For a local helper: the values that go stale fastest, asked for by name. A small model told to write "only what changed" often answers {} for a reply
    that changed plenty, and then a status or a thought stays from an hour ago."""
    rows = []
    per = [f["id"].split(".", 1)[1] for f in fields if f["id"].startswith("chars.") and f.get("kind") in ("text", "status", "slider")]
    if per:
        # only the people who take part: they speak (their name on a picture tag) or are named more than once
        seen = []
        for c in story.get("cast") or []:
            if c.get("player") or c.get("generic") or not c.get("name"):
                continue
            n = len(re.findall(rf"\b{re.escape(c['name'].split()[0])}\b", reply, re.IGNORECASE))
            if n >= 2:
                seen.append((n, c["name"]))
        rows += [f"- chars, {n}: {', '.join(per[:5])}" for _, n in sorted(seen, reverse=True)[:4]]
    for sec in ("scene", "me"):
        ks = [f["id"].split(".", 1)[1] for f in fields if f["id"].startswith(sec + ".") and f.get("kind") == "text" and not f.get("custom")]
        if ks:
            rows.append(f"- {sec}: {', '.join(ks)}")
    return ("ALWAYS GIVE THESE, as they stand at the END of this reply (repeat the old value if it still fits; a feeling is a few words, a thought is one short sentence in "
            "that person's own voice; a number moves only a little, and only when this reply gives a reason; leave out anyone who is only talked about):\n" + "\n".join(rows)) if rows else ""


def drop_empty(patch: dict) -> dict:
    """Values that only say "not known" are left out, so they never replace a real value or fill a row for someone who isn't there."""
    def ok(v):
        return not (isinstance(v, str) and v.strip().strip(".").lower() in _EMPTY)
    for sec in ("scene", "me"):
        if isinstance(patch.get(sec), dict):
            patch[sec] = {k: v for k, v in patch[sec].items() if ok(v)}
    if isinstance(patch.get("chars"), dict):
        out = {}
        for n, vals in patch["chars"].items():
            if not isinstance(vals, dict):
                continue
            keep = {k: v for k, v in vals.items() if ok(v)}
            if keep and not (len(keep) < len(vals) and all(v in (0, "0") for v in keep.values())):
                out[n] = keep
        patch["chars"] = out
    return patch


EXTRACT_SYSTEM = """You keep the side panel for an interactive story. You are given the tracked fields, the current panel, the player's move and the narrator's reply.
Reply with ONLY a JSON patch: {"scene": {key: value}, "me": {key: value}, "chars": {"Character Name": {key: value}}} containing ONLY the fields whose values actually CHANGED because of events in this reply, plus any newly appearing character with their starting values.
Rules: use only the tracked fields (the part of each id after the dot is the key); never repeat unchanged values; never invent anything the reply does not support; slider and number fields are plain numbers (no units or words); status fields use one of the listed options when options are given; keep values short. A field's "meaning" note says what it is for: follow it.
If nothing changed, reply {}.
""" + READ_RULES

DISCOVER_SYSTEM = """You look at the status panel (or the status shown in the last story text) of a story that was just imported from another app, and find the tracked values that the app does not track yet.
You are given the ALREADY TRACKED fields and the TEXT. Reply with ONLY a JSON list of NEW fields to add (at most 10), [] if everything shown is already tracked:
[{"scope": "scene|me|chars", "label": "Affection", "kind": "text|number|slider|status", "min": 0, "max": 100, "options": ["a","b"], "note": "what it means, one short sentence"}]
Rules: scope "scene" = the current scene (day, time, place, weather), "me" = the player's own values (health, money, level, items), "chars" = a value every character has (affection, mood, relationship, location). kind slider = a number with a range (give min and max), number = a plain count, status = one of a few labels (give options), text otherwise. Only values the text actually shows; never invent; skip anything the already tracked fields cover (same meaning, even if named differently); skip pure decoration and the story's prose."""

BUILD_SYSTEM = """You build the side panel for an interactive story from what the story has established so far. Reply with ONLY JSON in the shape
{"scene": {key: value}, "me": {key: value}, "chars": {"Character Name": {key: value}}} giving the CURRENT value of every tracked field the story states or clearly implies (omit anything unknown; never invent).
Slider fields are numbers; status fields use one of the listed options when options are given; keep values short.
""" + READ_RULES

SCHEMA_SYSTEM = """You design the side panel for an interactive story, from its story prompt. Decide what is worth tracking in this particular story (at most 12 fields) so the player can follow it at a glance.
Reply with ONLY a JSON list of field definitions: [{"id": "chars.status", "label": "Status", "kind": "status", "options": ["..."]}, {"id": "chars.affection", "label": "Affection", "kind": "slider", "min": 0, "max": 100}, {"id": "me.stats", "label": "Stats", "kind": "text"}, ...]
Rules: id is section.key with section scene (the current scene: time, place), me (the player's character) or chars (one entry per named character), and key lowercase letters/digits/underscore. kind is text, status (a short label; give options) or slider (a number; give min and max).
Choose fields the story prompt itself cares about (its stats, relationships, conditions); include chars.status and a relationship slider only if they fit this story."""


def field_lines(fields: list[dict]) -> str:
    out = []
    for f in fields:
        s = f"- {f['id']} ({f['label']}, {f['kind']}"
        if f.get("options"):
            s += ", one of: " + "/".join(f["options"])
        if f["kind"] == "slider":
            s += f", a number from {f.get('min', 0)} to {f.get('max', 100)}"
        if f["kind"] == "number":
            s += ", a number" + (f" in {f['unit']}" if f.get("unit") else "")
        if f["kind"] == "quests":
            s += (", a list of quests: [{\"name\": str, \"objectives\": [{\"text\": str, \"done\": bool}], \"reward\": str, \"status\": \"active\" | \"completed\" | \"failed\"}]. "
                  "Always write the FULL current list. A quest the narrator finishes AND rewards in this reply stays in the list with status completed; "
                  "do not remove it yourself, the app clears it next turn. Add new quests when the story gives them; tick objectives when done")
        if f.get("note"):
            s += f"; meaning: {f['note']}"
        out.append(s + ")")
    return "\n".join(out)


def clean_schema(raw) -> list[dict]:
    out, seen = [], set()
    for f in raw if isinstance(raw, list) else []:
        if not isinstance(f, dict) or not FIELD_ID.match(str(f.get("id", ""))) or f["id"] in seen:
            continue
        kind = f.get("kind") if f.get("kind") in KINDS else "text"
        d = {"id": f["id"], "label": str(f.get("label") or f["id"].split(".")[1]).strip()[:30], "kind": kind}
        if kind == "status" and isinstance(f.get("options"), list):
            d["options"] = [str(o)[:20] for o in f["options"]][:8]
        if kind == "slider":
            try:
                d["min"], d["max"] = float(f.get("min", 0)), float(f.get("max", 100))
                d["min"], d["max"] = int(d["min"]), int(d["max"])
            except (TypeError, ValueError):
                d["min"], d["max"] = 0, 100
        seen.add(f["id"])
        out.append(d)
    return out[:12]


ASSIST_SYSTEM = """A player is adding a custom tracker to the side panel of an interactive story. From its name (and the story, if given), design it.
Reply with ONLY JSON: {"kind": "text|number|slider|status", "min": 0, "max": 100, "options": ["..."], "unit": "", "note": "one short sentence saying what it measures and what raises or lowers it", "scope": "scene|me|chars"}
kind guide: slider = a gauge with a known range (hunger, trust, stamina); number = an open-ended count (gold, days, ammo); status = one label from a short list (give options); text = free words. scope: scene = about the current scene, me = about the player's character, chars = tracked separately for each character.
Only include min/max for slider, options for status, unit for number."""

REPAIR_SYSTEM = """A side-panel update contained values that don't fit their field. For each item below, give the corrected value that fits the field's type from what the story says, or null if the story doesn't support one.
Reply with ONLY JSON: a list of {"i": item number, "value": corrected value or null}."""
