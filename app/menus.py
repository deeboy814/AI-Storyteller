"""Menu commands in local play: "Quests", "Status", "Skills", "Map" and whatever else a story's prompt lists under its player commands (often sent by a story's own command buttons).

An online narrator reads "commands cost no game time" in the story prompt and prints the list. A small local model is told with every move to carry the story on, so it takes "Quests" for
something the player does and writes a whole chapter. So for a local narrator the app looks first:
  * a list it keeps itself (quests, status, skills, relationships, map, inventory) is shown by the app: at once, with no AI call, and the story does not move;
  * any other command ("Shop", "Crew") still goes to the narrator, with a request that asks for that list only (see NOTE), and no time passes.
"""
import re

from . import inventory, steward, tracker

MENU = "menu"                    # the mark a turn carries (turn["cmds"]) when the narrator answers a menu command
_WORDS = {"quests": "quests|quest|quest log|quests log|questlog|active quests|missions|mission log", "status": "status|stats|character sheet|sheet|my sheet|status screen",
          "skills": "skills|skill list|abilities", "relationships": "relationships|relationship|bonds", "map": "map|places", "inventory": "inventory|items"}
KINDS = {w: k for k, ws in _WORDS.items() for w in ws.split("|")}
TITLES = {"quests": "Quests", "status": "Status", "skills": "Skills", "relationships": "Relationships", "map": "Map", "inventory": "Inventory"}
_ASK = re.compile(r"^(?:please\s+)?(?:(?:show|open|view|check|list|display|see)\s+(?:me\s+)?)?(?:(?:my|the)\s+)?", re.IGNORECASE)
_HEAD = re.compile(r"^(?=.{0,140}$)[\s#=*_]*(?:chapter\s+\w+\s*[:.\-]\s*)?(?:(?:player|menu|system|game|quick)\s+)?commands?\b\s*(?:\([^)]*\))?\s*:?[\s*_=]*$", re.IGNORECASE)
_NEXT = re.compile(r"^\s*(?:#{1,6}\s|=+[^=\n]*[A-Za-z]|\*{0,2}chapter\s+\w+\s*[:.\-])", re.IGNORECASE)
_ITEM = re.compile(r"^\s*(?:[•*\-–]\s+|\d+[.)]\s+)[*_\"“`/]*([A-Za-z][A-Za-z' &/]{1,28}?)[*_\"”`]*\s*(?:\(([^)]*)\))?[*_]*\s*(?::|\s[–—-]\s)[*_]*\s*(\S.*)$")


def _key(text: str) -> str:
    return " ".join(re.sub(r"[^\w' &/-]+", " ", text.lower()).split())


def defined(story: dict) -> dict[str, str]:
    """{command: what the story prompt says it shows}, from the list under a "Player Commands" heading."""
    out, on = {}, False
    for ln in (story.get("base_prompt") or "").split("\n"):
        if _HEAD.match(ln):
            on = True
        elif on and _NEXT.match(ln):
            on = False
        elif on and (m := _ITEM.match(ln)):
            for name in [m.group(1), *re.findall(r"[\"“]([^\"”]{2,28})[\"”]", m.group(2) or "")]:
                out.setdefault(_key(name), m.group(3).strip()[:500])
    return out


def find(story: dict, text: str, frame: str = "") -> dict | None:
    """{"name", "kind", "about"} when the whole move is a menu command, else None. `kind` is one of TITLES, or "" for a list only the narrator can write;
    `own` is True when the story itself has this command (in its prompt or its buttons)."""
    raw = " ".join((text or "").split())
    if not raw or len(raw) > 48 or frame in ("say", "story") or re.search(r"[\"“”«»()]", raw):
        return None
    full = _key(raw)
    short = _key(_ASK.sub("", raw))
    cmds = defined(story)
    buttons = {_key(c.get("text") or "") for c in story.get("commands") or [] if c.get("kind", "send") == "send" and len((c.get("text") or "").split()) == 1}
    for name in dict.fromkeys((full, short)):
        if name and (name in cmds or name in KINDS or (name in buttons and name == full and name in {_key(c.get("label") or "") for c in story["commands"]})):
            return {"name": name, "kind": KINDS.get(name, ""), "about": cmds.get(name, ""), "own": name in cmds or name in buttons}
    return None


# ---------------- the lists the app keeps itself ----------------
def _fields(story: dict, sec: str) -> list[dict]:
    return [f for f in tracker.active_fields(story) if f["id"].startswith(sec + ".") and not f.get("hidden")]


def _text(v) -> str:
    if isinstance(v, list):
        return ", ".join(_text(x) for x in v if x not in (None, ""))
    if isinstance(v, dict):
        return ", ".join(f"{k} {_text(x)}" for k, x in v.items())
    return " ".join(str(v).split())


def _safe(v) -> str:
    return re.sub(r"[*_`<>#]+", "", _text(v)).strip()


def _value(story: dict, f: dict):
    sec, k = f["id"].split(".", 1)
    v = ((story.get("tracker") or {}).get(sec) or {}).get(k)
    return f.get("start") if v in (None, "") else v


def _quests(story: dict) -> str | None:
    if not steward.quest_field(story):
        return None
    out = []
    for q in steward.quest_log(story):
        out.append(f"**{_safe(q.get('name'))}**")
        out += [f"- {'✓' if o.get('done') else '○'} {_safe(o.get('text'))}" for o in q.get("objectives") or []]
        if _safe(q.get("reward") or ""):
            out.append(f"- Reward: {_safe(q['reward'])}")
        out.append("")
    return "\n".join(out).strip() or "No active quests right now."


_SKILL = re.compile(r"\b(?:skills?|spells?|abilit(?:y|ies)|powers?|techniques?|fighting style|masteries)\b", re.IGNORECASE)


def _status(story: dict) -> str | None:
    fields = [f for f in _fields(story, "me") if f["kind"] not in ("quests", "history")]
    rows = [(f, _safe(_value(story, f))) for f in fields if _value(story, f) not in (None, "", [], {})]
    if len(rows) < 3:
        return None
    small = [f"**{f['label']}** {v}" for f, v in rows if len(v) <= 12 and not _SKILL.search(f["label"])]
    lines = [" · ".join(small[i:i + 6]) for i in range(0, len(small), 6)]
    long = [f"- **{f['label']}:** {v}" for f, v in rows if not (len(v) <= 12 and not _SKILL.search(f["label"]))]
    return "\n\n".join(x for x in ("\n\n".join(lines), "\n".join(long)) if x)


def _rule_of(story: dict, name: str) -> str:
    """What the story's own notes say a skill does: the "- Observe: ..." line of the lore or the prompt."""
    texts = [str(x.get("text") or "") for x in ((story.get("lore") or {}).get("items") or []) if isinstance(x, dict) and x.get("on", True)] + [story.get("base_prompt") or ""]
    for t in texts:
        m = re.search(rf"^\s*[•*\-–]\s*{re.escape(name)}\s*(?:\([^)\n]*\))?\s*:\s*(\S.*)$", t, re.IGNORECASE | re.MULTILINE)
        if m:
            s = _safe(m.group(1))
            return s if len(s) <= 260 else s[:257].rsplit(" ", 1)[0] + "…"
    return ""


def _skills(story: dict) -> str | None:
    fields = [f for f in _fields(story, "me") if f["kind"] == "text" and _SKILL.search(f["label"])]
    if not fields:
        return None
    out = []
    for f in fields:
        v = _text(_value(story, f) or "")
        names = [x.strip() for x in re.split(r"\s*[|;\n]\s*", v) if x.strip()]
        if not names or all(re.fullmatch(r"none(?: yet)?|n/?a|-", x, re.IGNORECASE) for x in names):
            out += [f"**{f['label']}**: none yet", ""]
            continue
        out.append(f"**{f['label']}**")
        for x in names:
            about = _rule_of(story, re.sub(r"\s*(?:\*+|\(.*\)|\b(?:rank|lvl?|level)\b\.?|\d+)\s*", " ", x, flags=re.IGNORECASE).strip())
            out.append("- " + _safe(x) + (" (overcharged)" if x.endswith("*") and "overcharged" in (f.get("note") or "") else "") + (f": {about}" if about else ""))
        out.append("")
    return "\n".join(out).strip()


def _relationships(story: dict) -> str | None:
    fields = [f for f in _fields(story, "chars") if f["kind"] != "history"]
    score = [f for f in fields if f["kind"] in ("slider", "number")]
    if not score:
        return None
    rows = []
    for name, vals in ((story.get("tracker") or {}).get("chars") or {}).items():
        nums = [(f, tracker._num(vals.get(f["id"].split(".", 1)[1]))) for f in score]
        seen = [(f, _safe(vals.get(f["id"].split(".", 1)[1]) or "")) for f in fields if f not in score and f["kind"] in ("text", "status")]
        seen = [(f, v) for f, v in seen if v and not re.fullmatch(r"unknown|none(?: yet)?|n/?a|\?+", v, re.IGNORECASE)]
        if not seen and not any(n for _, n in nums):
            continue                                       # in the cast, but the player has not met them yet
        head = " · ".join(f"{f['label']} {int(n) if float(n).is_integer() else n}" for f, n in nums if n is not None)
        rows.append((-max([abs(n) for _, n in nums if n is not None] or [0]), f"- **{_safe(name)}**" + (f": {head}" if head else "") + (". " + ". ".join(v.rstrip(".") for _, v in seen) if seen else "")))
    out = [r for _, r in sorted(rows, key=lambda r: r[0])] or ["Nobody yet."]
    for f in _fields(story, "me"):
        if re.search(r"\b(?:standing|factions?|reputation|groups?)\b", f["label"], re.IGNORECASE) and (v := _safe(_value(story, f) or "")):
            out += ["", f"**{f['label']}:** {v}"]
    return "\n".join(out)


def _map(story: dict) -> str | None:
    seen: dict[str, str] = {}

    def add(snap: dict) -> None:
        for p in (((snap.get("tracker") or {}).get("scene") or {}).get("place"), (snap.get("state") or {}).get("location")):
            p = re.sub(r",?\s+(?:near|outside|by|next to|in front of)\s.*$", "", _safe(p or ""), flags=re.IGNORECASE).strip(" .,;")
            if p and _key(p) not in ("unknown", "none"):
                seen.setdefault(_key(p), p)
                last[0] = _key(p)
    last = [""]
    for t in story.get("turns") or []:
        add(t.get("before") or {})
    add(story)
    if not seen:
        return None
    return "\n".join(f"- {p}" + (" (you are here)" if k == last[0] else "") for k, p in list(seen.items())[-40:])


def _inventory(story: dict) -> str | None:
    if not inventory.is_on(story):
        return None
    rows = [f"- {_safe(i.get('name'))}" + (f" ×{i['qty']}" if i.get("qty", 1) != 1 else "") + (f": {_safe(i['effect'])}" if i.get("effect") else "") + (" (equipped)" if i.get("equipped") else "")
            for i in (story.get("inventory") or {}).get("items") or [] if i.get("name")]
    return "\n".join(rows) or "You are carrying nothing."


_DRAW = {"quests": _quests, "status": _status, "skills": _skills, "relationships": _relationships, "map": _map, "inventory": _inventory}


def answer(story: dict, cmd: dict) -> dict | None:
    """{"title", "text"} for a list the app keeps, or None when this story does not keep it (the narrator is asked then)."""
    draw = _DRAW.get(cmd["kind"])
    text = draw(story) if draw else None
    return {"title": TITLES[cmd["kind"]], "text": text} if text else None


# ---------------- the lists only the narrator can write ----------------
def quiet(story: dict) -> bool:
    """The newest move is no move in the story: a menu command, or the player talking to the author. No time passes and no value changes."""
    t = next((t for t in reversed(story.get("turns") or []) if t.get("role") == "user"), {})
    return bool({MENU, "ooc"} & set(t.get("cmds") or []))


def note(story: dict, text: str) -> str:
    """The request that replaces the "write the next part of the story" one."""
    c = find(story, text) or {"about": ""}
    return ("This message is a MENU COMMAND, not something the player's character does or says. Print only the list or screen it asks for, as a short system window in the story's own format"
            + (f'. The story prompt says it shows: "{c["about"]}"' if c["about"] else "")
            + ". Take every entry from the story prompt, the side panel, the inventory and what has happened; when there is nothing to list, say so in one line. Write no story, no scene, no dialogue and "
              "no pictures. No time passes, nothing happens, and no value changes.")
