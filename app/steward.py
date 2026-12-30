"""Bookkeeping the app does for a local narrator, with plain rules and no AI call.

A local model writes well but keeps books badly: it prints "17:20 PM", lets the clock stand still, announces the same quest again in every reply, finds a crossbow
in a closet because the player asked for one, and gives everyone in the room a line each time. What can be worked out is worked out here:
 - notes(): short notes for the next reply (things the player does not have, whom this move is about, whose words are whose).
 - fix_reply(): the date line, clock times, quest lines, doubled pictures and hidden numbers in a finished reply.
 - read_quests(), drift_needs(), seed_chars(): side-panel values that need no reading by a model.
Every function returns its input unchanged when it is not sure."""
import re

from . import clock, inventory, localfix, rules, tracker

_MONTH_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_TAG = re.compile(r"!\[\]\((portrait|place):([^)\n]*)\)")


def _replies(story: dict) -> list[str]:
    return [t.get("text") or "" for t in story.get("turns") or [] if t.get("role") == "assistant" and not t.get("quiet")]        # an answer to a menu command is no part of the story


def _move(story: dict) -> str:
    t = (story.get("turns") or [{}])[-1]
    return (t.get("text") or "") if t.get("role") == "user" else ""


# ---------------- the date line ("Monday, October 12 · 2:15 PM · Kitchen") ----------------
_DATELINE = re.compile(r"^(?P<pre>[ \t>*_`]*)(?P<day>(?:mon|tues|wednes|thurs|fri|satur|sun)day\b[^·|\n]{0,30}?|day[ \t]*\d+)[ \t]*(?P<sep>[·|])[ \t]*(?P<time>\d{1,2}:\d{2}(?:[ \t]*[ap]\.?m\.?)?)[ \t]*(?:[·|][ \t]*(?P<place>[^\n]*?))?[ \t*_`]*$",
                       re.IGNORECASE)
_WANTED = re.compile(r"(?:begin|start|open)s?\s+(?:each|every)\s+(?:reply|response|turn)[^\n`]{0,60}`[^`\n]*(?:weekday|month|day)[^`\n]*[·|][^`\n]*\bh{1,2}:mm\b[^`\n]*`", re.IGNORECASE)
_SKIP = re.compile(r"\b(?:sleep|slept|go to bed|next (?:day|morning|week)|tomorrow|overnight|until|wake|skip|days?|weeks?|hours?)\b", re.IGNORECASE)


def _first_line(text: str) -> tuple[int, str]:
    lines = text.split("\n")
    i = next((k for k, ln in enumerate(lines) if ln.strip()), 0)
    return i, lines[i]


def _next_date(day: str, n: int = 1) -> str:
    """"Monday, October 12" n days on; the wording is kept."""
    wd = clock.weekday_index(day)
    if wd is not None:
        day = re.sub(r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b", clock.WEEKDAYS[(wd + n) % 7], day, count=1, flags=re.IGNORECASE)
    m = clock._DATE.search(day)
    if m and clock.date_of(day):
        y, mon = clock.date_of(day) + n, 0
        y = (y - 1) % 365 + 1
        while y > _MONTH_DAYS[mon]:
            y -= _MONTH_DAYS[mon]
            mon += 1
        name = clock._MONTHS[mon].title()
        day = day[:m.start()] + (f"{name} {y}" if m.group(1) else f"{y} {name}") + day[m.end():]
    return re.sub(r"^(day\s*)(\d+)$", lambda d: d.group(1) + str(int(d.group(2)) + n), day.strip(), flags=re.IGNORECASE) if wd is None and not m else day


def fmt12(minutes: int) -> str:
    minutes %= 1440
    return f"{(minutes // 60 - 1) % 12 + 1}:{minutes % 60:02d} {'AM' if minutes < 720 else 'PM'}"


_T = r"\d{1,2}:\d{2}(?:[ \t]*[ap]\.?m\.?)?"
_SPAN = re.compile(rf"^(?P<pre>[ \t>*_`]*)(?P<day>[^·|\n→]{{3,40}}?)[ \t]*(?P<sep>[·|])[ \t]*{_T}[ \t]*(?:→|->|–|—|-|to)[ \t]*(?:(?P<day2>[^·|\n]{{3,40}}?)[ \t]*[·|][ \t]*)?(?P<time>{_T})(?P<rest>[^\n]*)$", re.IGNORECASE)


def _one_time(line: str, last: str) -> str:
    """"Monday evening · 6:45 PM → Tuesday morning · 7:30 AM · Bedroom" is where the story is now: "Tuesday, October 13 · 7:30 AM · Bedroom". `last` is the day of the line before."""
    if m := _SPAN.match(line):
        line = f"{m['pre']}{(m['day2'] or m['day']).strip()} {m['sep']} {m['time']}{m['rest']}"
    m = _DATELINE.match(line)
    if m and clock.date_of(last) and not clock.date_of(m["day"]):                                  # only "Tuesday morning": the date is known
        a, b = clock.weekday_index(last), clock.weekday_index(m["day"])
        if a is not None and b is not None:
            line = line[:m.start("day")] + _next_date(last.strip(), (b - a) % 7) + " " + line[m.end("day"):].lstrip()
    return line


def fix_dateline(story: dict, text: str) -> str:
    """The first line of a reply that shows the day, time and place: the place by name (a picture tag goes on its own line), a clock that moves on, a weekday
    that fits the date. A story whose prompt asks for the line gets it when the narrator left it out."""
    old = next((m for m in (_DATELINE.match(_first_line(r)[1]) for r in reversed([str(story.get("opening") or "")] + _replies(story)[-6:])) if m), None)
    i, line = _first_line(text)
    lines = text.split("\n")
    if (one := _one_time(line, old["day"] if old else "")) != line:
        lines[i] = line = one
        text = "\n".join(lines)
    m = _DATELINE.match(line)
    if not m:
        if not old or not _WANTED.search(story.get("base_prompt") or "") or _SKIP.search(_move(story)):
            return text
        now = (clock.parse_time(old["time"]) or 0) + clock.settings(story)["minutes"]
        day = _next_date(old["day"]) if now >= 1440 else old["day"]
        tag = next((t.group(2) for t in _TAG.finditer(text) if t.group(1) == "place"), "")
        went = re.search(r"\b(?:go|walk|head|step|move|return|run|carry [^.!?]{1,30}?)\s+(?:back\s+|over\s+|out\s+)?(?:in)?to\s+(?:the|my|our)\s+((?:living |dining |laundry |bath|bed|class|store|bal)?(?:room|kitchen|hallway|bathroom|bedroom|balcony|cony|garage|garden|porch|yard|office|lobby|roof|basement|attic|street))\b", _move(story), re.IGNORECASE)
        place = tag.strip() or (went.group(1).title() if went else (old["place"] or "").strip())
        time = fmt12(now) if re.search(r"[ap]\.?m", old["time"], re.I) else clock.fmt(now)
        return ("> " if ">" in old["pre"] else "") + f"{day} {old['sep']} {time}" + (f" {old['sep']} {place}" if place else "") + "\n\n" + text.lstrip()
    day, time, sep, place = m["day"].strip(), m["time"].strip(), m["sep"], (m["place"] or "").strip()
    tag = _TAG.search(place)
    after = ""
    if tag:
        after = tag.group(0)
        place = _TAG.sub("", place).strip(" ·|") or tag.group(2).split("@")[0].strip()
    now = clock.parse_time(time)
    if old and now is not None and (was := clock.parse_time(old["time"])) is not None:
        same = day.lower() == old["day"].strip().lower()
        if same and was - now > 240:                      # 8:00 AM after 11:30 PM: the night has passed
            day = _next_date(old["day"].strip())
        elif same and now <= was:                         # the clock stood still, or went back a little
            now = min(was + max(5, clock.settings(story)["minutes"]), 1439)
            time = fmt12(now) if re.search(r"[ap]\.?m", time, re.I) else clock.fmt(now)
        a, b, wd = clock.date_of(old["day"]), clock.date_of(day), clock.weekday_index(old["day"])
        if a and b and wd is not None and clock.weekday_index(day) is not None:
            right = clock.WEEKDAYS[(wd + (b - a) % 365) % 7]
            day = re.sub(r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b", right, day, count=1, flags=re.IGNORECASE)
    new = f"{day} {sep} {time}" + (f" {sep} {place}" if place else "")
    if new != line.strip(" \t*_`>"):
        lines[i] = ("> " if ">" in m["pre"] else "") + new
    if after and old and tag.group(1) == "place" and (old["place"] or "").strip().lower() == place.lower():
        after = ""                                        # still in the same place: its picture was shown when the scene got there
    if after:
        rest = "\n".join(lines[i + 1:])
        lines[i + 1:] = ([] if after in rest[:len(after) + 40] else ["", after]) + rest.split("\n")
    return "\n".join(lines)


_PM24 = re.compile(r"(?<![\d:])(1[3-9]|2[0-3]):([0-5]\d)[ \t]*([PA])\.?M\b\.?", re.IGNORECASE)


def fix_times(text: str) -> str:
    """"17:20 PM" is 5:20 PM."""
    return _PM24.sub(lambda m: f"{int(m.group(1)) - 12}:{m.group(2)} PM", text)


# ---------------- quest lines ----------------
def _quest_name(rest: str) -> str:
    return re.split(r"\s*(?:\(|\.\s|\.$|Objectives|Reward|Deadline)", rest)[0].strip(" .:*_`")


def _quest_core(rest: str) -> str:
    return tracker._qkey(rest)


def fix_quests(story: dict, text: str) -> str:
    """A quest line that only repeats what was announced before goes; so does a "Completed" for a quest the same reply goes on to list with its goals still open."""
    found = [(m, m.group(1).lower(), _quest_name(m.group(2)), _quest_core(m.group(2))) for m in tracker._QUEST_LINE.finditer(text)]
    if not found:
        return text
    last: dict[str, str] = {}
    for r in _replies(story)[-12:]:
        for m in tracker._QUEST_LINE.finditer(r):
            last[tracker._qkey(_quest_name(m.group(2)))] = _quest_core(m.group(2))
    drop = []
    for i, (m, verb, name, core) in enumerate(found):
        key = tracker._qkey(name)
        if verb in ("completed", "failed"):
            if any(tracker._qkey(n) == key and v == "updated" and "objectives" in c for _, v, n, c in found[i + 1:]):
                drop.append(m)
        elif last.get(key) == core:
            drop.append(m)
    for m in reversed(drop):
        text = text[:m.start()] + text[m.end():]
    return re.sub(r"\n{3,}", "\n\n", text).rstrip() if drop else text


def close_quests(story: dict, text: str) -> str:
    """"Quest updated: Morning Chores. Objectives: 1) Feed the hens (done)." with nothing left to do IS the completed line; and a quest that is over is not updated any more."""
    tr, over = story.get("tracker") or {}, {tracker._qkey(n) for n in (story.get("tracker") or {}).get("qdone") or []}
    said = {tracker._qkey(_quest_name(m.group(2))) for m in tracker._QUEST_LINE.finditer(text) if m.group(1).lower() in ("completed", "failed")}
    f = next((f for f in tracker.active_fields(story) if f["kind"] == "quests" and not f["id"].startswith("chars.")), None)
    log = ((tr.get(f["id"].split(".", 1)[0]) or {}).get(f["id"].split(".", 1)[1]) or []) if f else []

    def one(m: re.Match) -> str:
        name, line = _quest_name(m.group(2)), m.group(0)
        key = tracker._qkey(name)
        if m.group(1).lower() != "updated" or not name:
            return line
        if key in over:
            return ""
        goals = re.search(r"\s*Objectives?\s*:\s*(.+?)(?=\s*(?:Rewards?|Deadline|Due|Penalty|Failure)\b[^:]{0,20}:|$)", m.group(2), re.IGNORECASE)
        each = [t for t in (_OBJ.findall(goals.group(1)) or [goals.group(1)])] if goals else []
        here = {tracker._qkey(_DONE_MARK.sub(" ", t)) for t in each}
        left = [o for q in log if isinstance(q, dict) and tracker._same_quest(q.get("name", ""), name) for o in q.get("objectives") or [] if not o.get("done") and tracker._qkey(o.get("text", "")) not in here]
        if key in said or not each or left or not all(_DONE_MARK.search(t) for t in each):
            return line
        rest = m.group(2)[:goals.start()] + " " + m.group(2)[goals.end():]
        rest = re.sub(r"\s*\b(?:Deadline|Due)\s*:.*$", "", rest, flags=re.IGNORECASE)
        a, b = m.start(1) - m.start(), m.end(2) - m.start()
        return line[:a] + ("Completed" if m.group(1)[0].isupper() else "completed") + line[m.end(1) - m.start():m.start(2) - m.start()] + re.sub(r"\s{2,}", " ", rest).strip() + line[b:]
    new = tracker._QUEST_LINE.sub(one, text)
    return re.sub(r"\n{3,}", "\n\n", new).rstrip() if new != text else text


def fix_scraps(text: str) -> str:
    """Broken ends a small model leaves: half a closing tag, one lonely backtick, a picture tag that was never closed or that nothing follows, the app's notes copied out as raw data."""
    text = re.sub(r"^[^\n\"“{]{0,40}\{[^\n]*\"\s*:[^\n]*\"\s*:[^\n]*$\n?", "", text, flags=re.MULTILINE)                  # [SIDE PANEL] {"me": {"crew": ...
    text = re.sub(r"^[^\n]*\"(?:hp|inventory|sheet|suggestions|quests)\"\s*:\s*[\[{\"][^\n]*$\n?", "", text, flags=re.MULTILINE)
    text = re.sub(r"(?<!!)\[\]\((?=(?:portrait|place):)", "![](", text)
    text = re.sub(r"^[ \t>*_`]*\[(?:SYSTEM )?NOTIFICATION\][ \t]*Quest (?:active|reminder|in progress|ongoing)\b[^\n]*$\n?", "", text, flags=re.MULTILINE | re.IGNORECASE)       # it is in the log already
    text = re.sub(r"\s*</?[a-z_]*>?\s*$", "", text)
    text = re.sub(r"^[ \t]*!+[ \t]*$\n?", "", re.sub(r"!+(?=!\[\]\()", "", text), flags=re.MULTILINE)
    text = re.sub(r"(!\[\]\((?:portrait|place):[^)\n*]*?)[ \t]*\*+[ \t]*$", r"\1)", text, flags=re.MULTILINE)
    text = re.sub(r"(?:\s*!\[\]\(portrait:[^)\n]*\))+\s*$", "", text)
    text = re.sub(r"^[ \t]*!\[[^\]\n]*\](?!\()[ \t]*\n+", "", text, flags=re.MULTILINE)                     # "![Harbour Road]" is no picture
    text = re.sub(r"^([ \t]*)`(\[[^`\n]*?)[ \t]*$", r"\1`\2`", text, flags=re.MULTILINE)                 # "`[SYSTEM NOTIFICATION] ..." without its closing backtick
    if text.count("`") % 2:
        text = re.sub(r"(?<=\S)`(?=\s*$)", "", text, flags=re.MULTILINE) if re.search(r"\S`\s*$", text, re.MULTILINE) else re.sub(r"^`(?=\S)", "", text, flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n")


_OBJ = re.compile(r"(?:^|\s)(?:\d+[.)]|[-•])\s*(.+?)(?=\s+\d+[.)]\s|\s+[-•]\s|$)")
_DONE_MARK = re.compile(r"\s*[\[(](?:done|complete[d]?|finished|✓|x)[\])]\s*|^\s*✓\s*", re.IGNORECASE)


def quest_field(story: dict) -> dict | None:
    return next((f for f in tracker.active_fields(story) if f["kind"] == "quests" and not f["id"].startswith("chars.")), None)


def quest_log(story: dict) -> list[dict]:
    """The active quests. A log that was never filled in is read once more from the replies so far (nothing is saved here)."""
    f = quest_field(story)
    if not f:
        return []
    sec, k = f["id"].split(".", 1)
    now = ((story.get("tracker") or {}).get(sec) or {}).get(k)
    if now is None:
        now = []
        for r in _replies(story):
            got = read_quests(story, r, now)
            now = [q for q in got[1] if q["status"] == "active"] if got else now
        over = (story.get("tracker") or {}).get("qdone") or []
        now = [q for q in now if not any(tracker._same_quest(q["name"], d) for d in over)]
    return [dict(q) for q in now if isinstance(q, dict) and q.get("status", "active") == "active"]


# Quests printed as a small window instead of one line: "[QUEST UPDATE]" or "[QUEST COMPLETED: Name]" with its goals below.
_QBLOCK = re.compile(r"^[ \t>*_`]*\[(?:SYSTEM[ _-]*)?(?:NOTIFICATION[ \t]*[:\-][ \t]*)?(?:(NEW|DAILY|MAIN|SIDE|BONUS|ACTIVE)[ \t]+){0,2}QUESTS?[ \t]*(UPDATED?|PROGRESS|STARTED|NEW|ACCEPTED|GIVEN|ADDED|COMPLETED?|FAILED)?"
                     r"[ \t]*(?:[:\-][ \t]*([^\]\n]+))?\][ \t*_`]*$", re.IGNORECASE)
_QSTATE = r"(?:active|in progress|ongoing|started|new|completed?|done|failed)"
_QTAIL = re.compile(r"\s*(?:[✓✔]|[(\[]\s*(?:" + _QSTATE + r"|optional|\d+\s*/\s*\d+)\s*[)\]])\s*$", re.IGNORECASE)


def _goal(text: str) -> dict | None:
    """One goal of a quest window: "Wash yourself (100/100) ✓" is done, "(0/1)" is not."""
    done, text = False, re.sub(r"^\[optional\]\s*", "", text.strip(" *_`"), flags=re.IGNORECASE)
    while (m := _QTAIL.search(text)):
        n = re.search(r"(\d+)\s*/\s*(\d+)", m.group(0))
        done = done or bool(re.search(r"[✓✔]|complete|done", m.group(0), re.IGNORECASE)) or bool(n and int(n.group(2)) and int(n.group(1)) >= int(n.group(2)))
        text = text[:m.start()]
    text = text.strip(" .;,*_`")
    return {"text": text[:200], "done": done} if len(text) > 2 else None


def _read_blocks(log: list[dict], reply: str) -> tuple[list[dict], bool]:
    """The quest log after the quest windows of a reply, and whether there were any. A window without a name belongs to the quest that has its goals, else to the newest one."""
    lines, seen = reply.split("\n"), False
    for i, head in enumerate(lines):
        h = _QBLOCK.match(head)
        if not h:
            continue
        verb, name, goals, reward = (h.group(2) or "").lower(), (h.group(3) or "").strip(" *_`"), [], ""
        for raw in lines[i + 1:i + 18]:
            ln = raw.strip(" \t>*_`")
            if not ln:
                continue
            if _QBLOCK.match(raw) or raw.strip().startswith(("```", "</", "![")):
                break
            if m := re.match(r"\[?([^:\[\]]{3,80}):\s*\d+\s*/\s*\d+\s*[-–—]\s*(.+?)\]?$", ln):              # [First Day: 1/5 - Arrive at the gates (COMPLETED)]
                name = name or m.group(1)
                goals.append(_goal(m.group(2)))
            elif m := re.match(r"(?:(?:new|bonus|optional|current)\s+)*objective\b(?:\s+added)?(?:\s*\d+(?:\s*/\s*\d+)?)?\s*:\s*(.+)$", ln, re.IGNORECASE):
                goals.append(_goal(m.group(1)))
            elif m := re.match(r"(?:(?:daily|main|side|bonus)\s+)?(?:quest|name|title)\s*:\s*(.+)$", ln, re.IGNORECASE):
                name = name or m.group(1).strip(" *_`")
            elif m := re.match(r"(?:\w+\s+)?rewards?\s*:\s*(.+)$", ln, re.IGNORECASE):
                reward = reward or m.group(1).strip(" *_`.")
            elif m := re.match(r"([^:]{3,80}):\s*" + _QSTATE + r"$", ln, re.IGNORECASE):
                name = name or m.group(1)
            elif m := re.match(r"\s*(?:[•\-–]|\*(?!\*)|\d+[.)])\s+(.+)$", raw):
                goals.append(_goal(m.group(1)))
            elif not re.match(r"(?:progress|status|time|deadline|due|current time|time remaining|bonus objectives?|objectives?)\b[^.]{0,60}$", ln, re.IGNORECASE):
                break                                      # the story goes on, or another window begins
        goals = [g for g in goals if g]
        keys = {tracker._qkey(g["text"]) for g in goals}
        hit = next((q for q in log if name and tracker._same_quest(q["name"], name)), None)
        if not name:
            hit = next((q for q in reversed(log) if keys & {tracker._qkey(o.get("text", "")) for o in q.get("objectives") or []}), None) or (log[-1] if log and verb not in ("new", "started") else None)
        if not hit and (not name or verb.startswith(("complete", "failed"))):
            continue
        new = dict(hit or {"name": name[:80], "objectives": [], "reward": "", "status": "active"})
        objs = [dict(o) for o in new.get("objectives") or []]
        for g in goals:
            old = next((o for o in objs if tracker._qkey(o.get("text", "")) == tracker._qkey(g["text"])), None)
            if old:
                old["done"] = bool(old.get("done") or g["done"])
            else:
                objs.append(g)
        new["reward"] = reward or new.get("reward", "")
        if verb.startswith("complete"):
            new["status"], objs = "completed", [{**o, "done": True} for o in objs]
        elif verb == "failed":
            new["status"] = "failed"
        new["objectives"] = objs
        if hit:
            log[log.index(hit)] = new
        else:
            log.append(new)
        seen = True
    return log, seen


def read_quests(story: dict, reply: str, log: list | None = None) -> tuple[str, list] | None:
    """(field id, the quest log) read from the reply's own quest lines, so no model has to copy them; None when it has none that say what the goals are."""
    f = quest_field(story)
    if not f:
        return None
    log, seen = quest_log(story) if log is None else [dict(q) for q in log], False
    for m in tracker._QUEST_LINE.finditer(reply):
        verb, rest = m.group(1).lower(), m.group(2).strip(" `*_")
        name = _quest_name(rest)
        if not name:
            continue
        hit = next((q for q in log if tracker._same_quest(q["name"], name)), None)
        if verb in ("completed", "failed"):
            if not hit:
                continue
            log[log.index(hit)] = hit = dict(hit)
            hit["status"] = verb
            if verb == "completed":
                hit["objectives"] = [{**o, "done": True} for o in hit.get("objectives") or []]
            seen = True
            continue
        goals = re.search(r"Objectives?\s*:\s*(.+?)(?=\s*(?:Rewards?|Deadline|Due|Penalty|Failure)\b[^:]{0,20}:|$)", rest, re.IGNORECASE)
        if not goals:
            return None                                # announced in some other wording: leave it to the reader
        was = {tracker._qkey(o.get("text", "")): o.get("done") for o in (hit or {}).get("objectives") or []}
        objs = []
        for t in (_OBJ.findall(goals.group(1)) or [goals.group(1)]):
            done = bool(_DONE_MARK.search(t))
            t = _DONE_MARK.sub(" ", t).strip(" .;,")
            if t:
                objs.append({"text": t, "done": done or bool(was.get(tracker._qkey(t)))})
        rw = re.search(r"\bRewards?\b[^:]{0,20}:\s*(.+?)(?=\s*(?:Deadline|Due|Penalty|Failure)\b[^:]{0,20}:|$)", rest, re.IGNORECASE)
        q = {"name": name, "objectives": objs, "reward": rw.group(1).strip(" .") if rw else re.sub(r"^\s*deadline\b.*$", "", (hit or {}).get("reward", ""), flags=re.IGNORECASE), "status": "active"}
        if hit:
            log[log.index(hit)] = q
        else:
            log.append(q)
        seen = True
    if not seen:
        log, seen = _read_blocks(log, reply)
    return (f["id"], log) if seen else None


# ---------------- numbers the story keeps hidden ----------------
_LIST_HEAD = re.compile(r"^(?:\[\s*(?:inventory|status|clock|time|stats?|current status)\s*\]|(?:my |your |current )?(?:inventory|status)\s*:?)\s*(?P<rest>.*)$", re.IGNORECASE)


def hide_numbers(story: dict, text: str) -> str:
    """Lists at the end of a reply that print the app's inventory, clock or needs, when the story asks for no status line (the side panel shows them)."""
    prompt = story.get("base_prompt") or ""
    if rules.expected_labels(story):
        return text
    kept = [f["label"] for f in tracker.active_fields(story) if f["kind"] == "slider" and f["id"].startswith("me.")]
    secret = bool(re.search(r"never\s+(?:be\s+)?(?:shown|written|printed|displayed)?\s*as\s+(?:a\s+)?numbers?", prompt, re.IGNORECASE))
    bare = lambda ln: re.sub(r"[*_`]", "", ln).strip()
    lines = text.rstrip().split("\n")

    def listy(b: str) -> bool:                      # a line of a printed list, not a sentence of the story
        return (not b or bool(_LIST_HEAD.match(b)) or bool(re.search(r"[×x]\s?\d+\b", b)) or bool(re.match(r"(?:day\s*\d+\b[^.!?]*|[A-Z][\w' ]{0,22}:\s*[^.!?]{1,80}|[^.!?\"“]{1,60}(?:\([^)]*\))?)$", b, re.IGNORECASE)))
    start = len(lines)
    while start > 0 and (listy(bare(lines[start - 1])) or tracker._QUEST_LINE.match(lines[start - 1].replace("*", "")) or rules._NOTE.match(lines[start - 1])) and not _TAG.search(lines[start - 1]):
        start -= 1
    out, inside, cut = lines[:start], False, False
    for ln in lines[start:]:
        b = bare(ln)
        if tracker._QUEST_LINE.match(ln.replace("*", "")):
            inside = False
            out.append(ln)
            continue
        head = _LIST_HEAD.match(b)
        is_inv = head and re.search(r"inventory", b, re.IGNORECASE)
        numbers = secret and any(re.search(rf"\b{re.escape(l)}\s*:\s*\d", b, re.IGNORECASE) for l in kept)
        if head and ((is_inv and inventory.is_on(story)) or (not is_inv and (secret or inventory.is_on(story)))):
            inside, cut = True, True
            continue
        if numbers or (inside and b) or (cut and not b):
            cut = True
            continue
        out.append(ln)
    if not cut:
        return text
    while out and re.fullmatch(r"[\s*_\-—]*", out[-1]):
        out.pop()
    new = "\n".join(out)
    return re.sub(r"\n[ \t]*(?:\*{3,}|-{3,}|_{3,})[ \t]*\n(\s*[*_]*\[QUEST)", r"\n\n\1", new).rstrip()


# ---------------- pictures ----------------
def fix_pictures(text: str) -> str:
    """Two pictures of the same person with nothing between them: the second one (the mood they end on) stays."""
    pat = re.compile(r"!\[\]\(portrait:([^/)\n]+)/[^)\n]*\)[ \t]*\n\s*(?=!\[\]\(portrait:\1/)")
    return pat.sub("", text)


_SAID = re.compile(r"[\"“]([^\"”\n]{25,})[\"”]")


def drop_said(story: dict, text: str) -> str:
    """A line of speech that a recent reply already had, word for word, goes (with the picture that announced it) when it stands on its own."""
    before = {tracker._qkey(m.group(1)) for r in _replies(story)[-4:] for m in _SAID.finditer(r)}
    out = []
    for ln in text.split("\n"):
        rest = _TAG.sub("", ln).strip(" \t*_")
        m = _SAID.fullmatch(rest)
        if m and tracker._qkey(m.group(1)) in before:
            while out and (not out[-1].strip() or (_TAG.search(out[-1]) and not _TAG.sub("", out[-1]).strip())):
                gone = out.pop()
                if gone.strip():
                    break
            continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() if len(out) != len(text.split("\n")) else text


def drop_echoes(story: dict, text: str) -> str:
    """"I breathe hard." four times in one reply, or "Joren grins, a cocky half-smile." in reply after reply: sentences of narration that were just there go. Speech, lead-ins to
    speech ("Her voice is flat:") and very short beats stay, and never more than a third of the reply goes."""
    grams = lambda w: {tuple(w[i:i + 4]) for i in range(len(w) - 3)}
    split = lambda s: re.findall(r"[^.!?]+(?:[.!?]+[\"”'’)]*\s*|$)", s)
    seen, runs = set(), set()
    for r in _replies(story)[-2:]:
        for ln in r.split("\n"):
            if ln.strip() and not re.search(r"[\"“”]", ln) and not _TAG.search(ln) and not rules._NOTE.match(ln):
                for s in split(ln):
                    key = tracker._qkey(s)
                    seen.add(key)
                    runs |= grams(key.split())
    out, gone = [], 0
    for ln in text.split("\n"):
        whole = re.fullmatch(r"\s*\*([^*\n]+)\*\s*", ln)
        body = whole.group(1) if whole else ln
        if not body.strip() or re.search(r"[\"“”*`\[\]|]", body) or rules._NOTE.match(ln) or body.lstrip().startswith((">", "#", "-", "•")):
            out.append(ln)
            continue
        keep = []
        for s in split(body):
            key = tracker._qkey(s)
            w = key.split()
            g = grams(w)
            if len(w) >= 3 and not s.rstrip().endswith(":") and (key in seen or (len(w) >= 7 and g and len(g & runs) >= 0.75 * len(g))):
                gone += len(s)
                continue
            seen.add(key)
            runs |= g
            keep.append(s)
        rest = "".join(keep).strip()
        if rest:
            out.append((f"*{rest}*" if whole else rest) if len(keep) < len(split(body)) else ln)
    if not gone or gone > len(text) / 3:
        return text
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


_MENU = re.compile(r"^(?:And |But |Now,? |So,? )*(?:the (?:only |real )?question (?:now )?(?:is|was)\b|(?:two|three|four|too many) (?:choices|options)\b|(?:my|your|the) (?:choices|options)\b|what (?:do|did|will|would|should) (?:I|you) (?:do|say|answer|choose)\b|time to (?:decide|choose|move)\b|"
                   r"(?:either way|whatever (?:I|you) (?:do|did|choose|chose|decide|decided))\b|(?:I|you) (?:have to|need to|must|could) (?:decide|choose|move (?:soon|now)|answer|act (?:soon|now))\b|or (?:I|you) could\b|(?:I|you) could \w+ (?:it|him|her|them)\b|(?:the )?(?:choice|decision) is (?:mine|yours)\b|do (?:I|you)\b[^.!?]*\?)", re.IGNORECASE)


_CHOICES = re.compile(r"(?:(?<=[.!?] )|(?<![^\n*_]))(?:And |So |Now )?(?:I|you) (?:just |still )?(?:stand|stood|sit|sat|wait(?:ed)?|paused?|hesitated?|linger(?:ed)?)\b[^.!?:\n]{0,40}\b(?:my|your|the|two|three|four) (?:choices?|options?|decisions?)\b[^.!?\n]*[.!?]+[ ]?", re.IGNORECASE)
_COULD = re.compile(r"(?:(?:Or |And |But )?(?:maybe )?(?:I|you) could\b[^.!?\n]*[.!?]+\s*)+", re.IGNORECASE)


def drop_menu(text: str) -> str:
    """The last paragraphs of a reply when all they do is ask what to do next and list the choices: the player knows it is their turn. Never more than a fifth of the reply."""
    whole = text
    head, at = text[:len(text) // 2], len(text) // 2
    text = (head + _CHOICES.sub("", text[at:])).rstrip()                    # "I stand there with my choices: go home, stay, or run."
    text = re.sub(r"\n[*_ ]*(?=\n)", "\n", text)
    if len(text) < 0.8 * len(whole):
        return whole
    lines, cut = text.split("\n"), 0
    end = len(lines)
    while end and (not lines[end - 1].strip() or cut < 5):
        ln = lines[end - 1].strip()
        if ln:
            bare = re.sub(r"[\"“]([\w' ]{1,24})[\"”]", r"\1", re.sub(r"^[*_]+|[*_]+$", "", ln)) if not ln.startswith(("\"", "“")) else ln        # what "need" means is no speech
            if not bare or re.search(r"[\"“”\[\]]", bare) or not (_MENU.match(bare) or _COULD.fullmatch(bare)):
                break
            cut += 1
        end -= 1
    kept = "\n".join(lines[:end]).rstrip()
    return re.sub(r"\n{3,}", "\n\n", kept) if (cut or text != whole.rstrip()) and len(kept) >= 0.75 * len(whole) else text if text != whole.rstrip() else whole


def add_portraits(story: dict, text: str) -> str:
    """A reply without a single portrait tag, though people with pictures speak in it: the tag goes above their first line of each exchange. Only when it is clear who speaks."""
    if not (story.get("art") or {}).get("portraits", True) or "](portrait:" in text or "[[" in text:
        return text
    who = []
    for c in story.get("cast") or []:
        if c.get("player") or not c.get("moods") or not c.get("name"):
            continue
        if c.get("generic"):
            who.append((c, re.compile(rf"\b{re.escape(c['name'].split()[-1])}\b", re.IGNORECASE)))
        else:
            who.append((c, re.compile("|".join(rf"\b{re.escape(n)}\b" for n in dict.fromkeys([c["name"], c["name"].split()[0], *[a for a in c.get("aka") or [] if isinstance(a, str) and len(a) > 2]])))))
    lines = text.split("\n")
    paras = [i for i, ln in enumerate(lines) if ln.strip()]

    def names(ln: str) -> list[dict]:
        bare = re.sub(r"\"[^\"]*\"|“[^”]*”", " ", ln)
        hits = [c for c, p in who if p.search(bare)]
        return [c for c in hits if not any(o is not c and o["name"].startswith(c["name"] + " ") for o in hits)]
    out, last = {}, None
    for n, i in enumerate(paras):
        ln = lines[i]
        if not re.search(r"[\"“][^\"”]{3,}", ln) or rules._NOTE.match(ln) or ln.lstrip().startswith((">", "|", "`")):
            continue
        here = names(ln)
        if not here and not re.sub(r"\"[^\"]*\"|“[^”]*”|[\s*_]", "", ln):                    # only speech: the next paragraph, or the one before, says whose
            for k in (n + 1, n - 1):
                if 0 <= k < len(paras) and not re.search(r"[\"“]", lines[paras[k]]):
                    here = names(lines[paras[k]])
                    if here:
                        break
        if len(here) != 1:
            continue
        c = here[0]
        if c["name"] != last:
            moods = list(c["moods"])
            near = " ".join(lines[p] for p in paras[max(0, n - 1):n + 2])
            mood = localfix.guess_mood(near, c["name"].split()[-1] if c.get("generic") else c["name"], moods) or next((m for m in moods if re.match(r"(?:normal|neutral|calm|default)\b", m, re.IGNORECASE)), "")
            if mood:
                out[i] = f"![](portrait:{c['name']}/{mood})"
        last = c["name"]
    if not out:
        return text
    return "\n".join((out[i] + "\n" + ln) if i in out else ln for i, ln in enumerate(lines))


def _plain_paragraphs(text: str) -> list[str]:
    return [ln.strip() for ln in text.split("\n") if len(ln.split()) >= 8 and not _TAG.search(ln) and not rules._NOTE.match(ln) and not re.match(r"\s*(?:[\"“#>|`\[]|\*\*|[-•\d]+[.)]?\s)", ln)]


def fix_italics(story: dict, text: str) -> str:
    """A story whose narration is set in italics keeps them: a small model drops the asterisks for a reply or two and then mixes both."""
    seen = [p for r in ([str(story.get("opening") or "")] + _replies(story)[-6:]) for p in _plain_paragraphs(r)]
    if len(seen) < 6 or sum(p.startswith("*") for p in seen) < 0.6 * len(seen):
        return text
    out = []
    for ln in text.split("\n"):
        s = ln.strip()
        if s in _plain_paragraphs(ln) and not s.startswith("*") and not re.search(r"[\"“”]", s):
            ln = "*" + s.replace("*", "") + "*"
        out.append(ln)
    return "\n".join(out)


def drop_move(story: dict, text: str) -> str:
    """A first line that only writes the player's move out again, word for word."""
    move, lines = tracker._qkey(_move(story)), text.split("\n")
    i = next((k for k, ln in enumerate(lines) if ln.strip() and not _TAG.fullmatch(ln.strip())), None)
    if i is None or not move or sum(1 for ln in lines if ln.strip()) < 4:
        return text
    key = tracker._qkey(lines[i])
    if len(key.split()) >= 3 and (key == move or (len(key.split()) >= 6 and key in move)):
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines[:i] + lines[i + 1:])).strip("\n")
    return text


def end_at_question(story: dict, text: str) -> str:
    """Someone asks the player's character something and the narrator answers for them ("Is it enough?" I ask.): when the story forbids that and most of the reply is written by then,
    the reply ends on the question, and the player answers it. Nothing is cut when a notification would go with it."""
    if not forbids_player_voice(story):
        return text
    who = "you" if re.search(r'is "you"', person_note(story)) else "I"
    says = re.compile(rf"[\"”][,]?[ *_]*(?:{who})\s+(?:finally |quietly |just )?(?:(?:say|ask|reply|answer|tell|mutter|whisper|call|shout|admit|agree|respond|murmur)s?|said|told|replied|(?:ask|answer|mutter|whisper|call|shout|admitt|agree|respond|murmur)e?d)\b", re.IGNORECASE if who == "you" else 0)
    move, lines = tracker._qkey(_move(story)), text.split("\n")
    total, seen, asked = len(text.split()), 0, None
    for i, ln in enumerate(lines):
        if says.search(ln):
            said = [tracker._qkey(q) for q in re.findall(r"[\"“]([^\"”]+)[\"”]", ln)]
            if any(q and q not in move for q in said) and asked is not None:
                rest = lines[i:]
                if asked[1] >= max(220, 0.5 * total) and not any(rules._NOTE.match(x) or tracker._QUEST_LINE.match(x) for x in rest):
                    return "\n".join(lines[:asked[0] + 1]).rstrip()
        seen += len(ln.split())
        if re.search(r"\?[*_]*[\"”]", ln) and not says.search(ln):
            asked = (i, seen)
        elif ln.strip() and asked is not None and i - asked[0] > 4:
            asked = None
    return text


def fix_reply(story: dict, text: str) -> str:
    """All the repairs above, for a finished reply to the newest move."""
    if not text.strip():
        return text
    for f in (fix_scraps, drop_asides, lambda t: drop_move(story, t), lambda t: fix_dateline(story, t), fix_times, lambda t: fix_quests(story, t), lambda t: close_quests(story, t), lambda t: hide_numbers(story, t), lambda t: drop_said(story, t), lambda t: drop_echoes(story, t), lambda t: end_at_question(story, t), drop_menu, fix_pictures, lambda t: add_portraits(story, t), lambda t: fix_italics(story, t)):
        new = f(text)
        text = new if new.strip() else text
    return text


# ---------------- notes for the next reply ----------------
_REACH = re.compile(r"\b(?:my|the)\s+((?:[a-z][a-z'-]+\s+){0,2}?[a-z][a-z'-]{2,})\s+(?:out of|from|off|out)\b"
                    r"|\b(?:draw|load|fire|aim|unsheathe|raise|use|grab|take out|pull out|get out|put on|light|open|drink|eat|throw|swing|for|with|unlock\b[^.]{0,30}\bwith)\s+my\s+((?:[a-z][a-z'-]+\s+){0,2}[a-z][a-z'-]{2,})", re.IGNORECASE)
_BODY = set("""hand hands arm arms leg legs foot feet head face eyes eye mouth voice breath back shoulder shoulders finger fingers fist fists hair knee knees chest stomach ears ear nose lips tongue skin body heart mind
 thumb palm elbow way time turn seat place chair room bed house home car door desk side weight attention gaze attack skill skills ability power magic mana stats points spell clothes shirt pants jacket coat shoes boots
 socks dress underwear jeans hat belt pocket pockets own best first last next friend friends team squad partner family mother father sister brother name question questions story window eyes teeth throat neck""".split())


def _stem(w: str) -> str:
    return re.sub(r"(?:es|s)$", "", w.lower())


def missing(story: dict, move: str) -> list[str]:
    """Things the move reaches for as the player's own that are not in the app's inventory and that the story has never mentioned."""
    if not inventory.is_on(story):
        return []
    have = " ".join(i["name"] + " " + (i.get("effect") or "") for i in inventory.get(story)["items"]).lower()
    turns = story.get("turns") or []
    told = " ".join([story.get("opening_text") or "", str(story.get("opening") or ""), story.get("base_prompt") or ""] + [t.get("text") or "" for t in turns[:-1]]).lower()
    out = []
    for m in _REACH.finditer(move):
        thing = re.split(r"\s+(?:and|or|from|to|at|in|on|into|onto|with|for|out|of|off|until|while|before|after|as|so|then|but|against|over|under|by|toward|towards|again|now|back|up|down|away)\b", (m.group(1) or m.group(2) or "").lower())[0].strip()
        w = _stem(thing.split()[-1]) if thing else ""
        if len(w) < 3 or w in {_stem(b) for b in _BODY} or re.search(rf"\b{re.escape(w)}", have) or re.search(rf"\b{re.escape(w)}", told):
            continue
        if thing not in out:
            out.append(thing)
    return out[:3]


def reach_note(story: dict, move: str) -> str:
    gone = missing(story, move)
    if not gone:
        return ""
    what = " or ".join(gone)
    return (f"[CHECKED BY THE APP: the player has no {what}. It is not in the inventory and the story has never shown one. Do not let it turn up: show the player's character "
            "reaching for it and not finding it, and go on from there with what they really have.]")


_LOCKED = re.compile(r"^[ \t`*_]*\[[^\]\n]{2,40}\][ \t]*([A-Z][\w' ]{2,24}?)\s*:\s*(locked|sealed|closed|disabled|unlocked|open(?:ed)?|enabled|available|active)\b([^\n`]*)", re.MULTILINE | re.IGNORECASE)


def lock_note(story: dict, move: str) -> str:
    """"[SYSTEM NOTIFICATION] Cellar: locked by the innkeeper." holds until a later line opens it again."""
    state = {}
    for r in _replies(story):
        for m in _LOCKED.finditer(r):
            state[m.group(1).strip().lower()] = (m.group(2).lower() in ("locked", "sealed", "closed", "disabled"), (m.group(2) + m.group(3)).strip(" .*_"))
    shut = [(k, why) for k, (is_shut, why) in state.items() if is_shut and re.search(rf"\b{re.escape(k)}\b", move, re.IGNORECASE)]
    if not shut:
        return ""
    k, why = shut[0]
    return (f"[CHECKED BY THE APP: {k} is still {why}. It does not open for the player and nothing comes out of it: show it refusing, and what follows from that.]")


def award_note(story: dict) -> str:
    """The same small award in reply after reply is worth nothing: hold it back."""
    recent = _replies(story)[-4:]
    if len(recent) < 4:
        return ""
    seen: dict[str, int] = {}
    for r in recent:
        for l in {m.group(1).strip() for ln in r.split("\n") if rules._NOTE.match(ln) for m in re.finditer(r"\]\s*([A-Z][a-z]+(?: [a-z]+)?)\s*\+\s*\d", ln)}:
            seen[l] = seen.get(l, 0) + 1
    much = [l for l, n in seen.items() if n >= 3]
    return f"[AWARDS: {' and '.join(much)} went up in nearly every recent reply. Award none this time, unless someone in the story who can give it does so for something out of the ordinary.]" if much else ""


def _people(story: dict) -> list[str]:
    return [c["name"] for c in story.get("cast") or [] if c.get("name") and not c.get("player")]


def _named(text: str, names: list[str]) -> list[str]:
    return [n for n in names if re.search(rf"\b{re.escape(n.split()[0])}\b", text)]


def focus_note(story: dict, move: str) -> str:
    """When the last replies gave everybody a line in turn: whom this one is about."""
    names = _people(story)
    recent, who = _replies(story)[-2:], _named(move, names)
    crowd = lambda r: len({t.group(2).split("/")[0] for t in _TAG.finditer(r) if t.group(1) == "portrait"}) >= 3
    if len(names) < 3 or not any(map(crowd, recent)) or (not who and sum(map(crowd, _replies(story)[-4:])) < 2):
        return ""
    if re.search(r"\b(?:every(?:one|body)|all of (?:them|you)|the (?:group|others|girls|guys|team))\b", move, re.IGNORECASE):
        return ""
    first = lambda n: n.split()[0]
    seen = list(dict.fromkeys(first(t.group(2).split("/")[0]) for r in recent for t in _TAG.finditer(r) if t.group(1) == "portrait"))
    out = [n for n in seen if n not in [first(w) for w in who]]
    if who:
        return (f" This reply belongs to {' and '.join(first(w) for w in who[:3])} alone" + (f": {', '.join(out[:5])} do not speak, step in or get a picture in it." if out else "."))
    return (" Recent replies went round the room and gave everyone a line. In this one only one or two people speak or get a picture, in a real exchange that goes somewhere; the others stay out of it.")


def short_place(story: dict, patch: dict) -> None:
    """"Inside the mill, in dusty light with a sleeping miller in the middle of the floor while ..." is a scene, not a place: the panel keeps the place."""
    for f in (clock._field(story, ("place", "location", "where")),):
        sec, k = f["id"].split(".", 1) if f else ("", "")
        v = (patch.get(sec) or {}).get(k) if f else None
        if not isinstance(v, str) or len(v) <= 40:
            continue
        v = re.split(r"\s*[;(]\s*|(?<=[a-z]{4})\.\s*|,?\s+(?:with|while|where|being|as|which|after|before)\s+", v.strip())[0]
        while len(v) > 48 and "," in v:
            v = v.rsplit(",", 1)[0]
        patch[sec][k] = v.strip(" ,") if len(v) <= 70 else v[:70].rsplit(" ", 1)[0]


_FORBIDS = re.compile(r"\bnever\s+(?:writes?|decides?|speaks?|narrates?|says?|puts?|controls?)\b[^.\n]{0,40}(?:\{user\}|\bmy\b|\bplayer\b|\bme\b)[^.\n]{0,60}\b(?:words?|actions?|thoughts?|feelings?|dialogue|speech|decisions?)\b", re.IGNORECASE)


def forbids_player_voice(story: dict) -> bool:
    return bool(_FORBIDS.search(story.get("base_prompt") or ""))


VOICE_NOTE = ("[WHOSE WORDS: the player has already said and done what the move says. Do not retell it or quote it again in other words: at most one short sentence shows it happening, "
              "then write what the others and the world do about it. Give the player's character no new speech, thoughts, feelings or decisions that the move does not have.]")
ENDING = (" Go only as far as this move leads: when the player's character would have to act, choose or answer next, the reply is over. Open on something concrete that happens or is said, not on how the mood of the room changes, and stop while something is happening (a move, a sound, something seen, or a new spoken line; not the same kind of ending as last time): no closing sentence about the mood, the tension or what it all means.")


_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "noon": 12, "midnight": 0}
_DUE = re.compile(r"\b(curfew|deadline|lockdown|meeting|appointment|interview|exam|class|shift|formation|roll call|lights out|ceremony|concert|party|dinner|ferry|train|bus|flight)\b[^.!?\n\"“”]{0,40}?\b(?:at|by)\s+"
                  r"(\d{1,2}(?::\d{2})?|" + "|".join(_NUM) + r")\b(?:\s*o['’]clock)?\s*([ap]\.?m\b)?([^.!?\n\"“”]{0,30})", re.IGNORECASE)


def due_note(story: dict) -> str:
    """How far off the things with a fixed hour are ("curfew at eight"): a small model lets them stay "five minutes away" for an hour."""
    now = clock.current(story) if clock.is_on(story) else None
    if now is None:
        return ""
    found, day = {}, str(clock._day(story))
    turns = (story.get("turns") or [])[-20:]
    for t in turns:
        if t.get("role") != "assistant" or not t.get("text"):
            continue
        b = t.get("before") or {}
        then = (((b.get("tracker") or {}).get("_clock")) or {}).get("day")
        for m in _DUE.finditer(t["text"]):
            if then not in (None, "") and str(then) != day or re.search(r"\b(?:tomorrow|yesterday|next|last|every)\b", m.group(0), re.IGNORECASE):
                continue
            w, half = m.group(2).lower(), (m.group(3) or "").lower()
            at = clock.parse_time(w if ":" in w else f"{_NUM.get(w, w)}:00")
            if at is None:
                continue
            tail = m.group(4).lower()
            if half.startswith("p") or "tonight" in tail or "evening" in tail or "afternoon" in tail:
                at += 720 if at < 720 else 0
            elif not half and w not in ("noon", "midnight") and at < 720 and "morning" not in tail:
                said = (((b.get("tracker") or {}).get("_clock")) or {}).get("min", now)
                at += 720 if at < said else 0                              # "at eight", said in the afternoon
            found[m.group(1).lower()] = at
    bits = []
    for what, at in list(found.items())[-3:]:
        gap = at - now
        if -60 <= gap <= 240:
            n = abs(gap)
            span = f"{n} minutes" if n < 90 else f"about {round(n / 60)} hours"
            bits.append(f"{what} ({fmt12(at)}) is " + (f"in {span}" if gap > 4 else "now" if gap > -5 else f"past: it began {span} ago"))
    return " Counted from there, " + "; ".join(bits) + "." if bits else ""


def worn_note(story: dict) -> str:
    """The turns of phrase that open sentences in reply after reply ("The kettle whistles in the kitchen"): asked not to be used this time."""
    last = _replies(story)[-6:]
    if len(last) < 3:
        return ""
    count: dict[str, int] = {}
    for r in last:
        mine = set()
        for ln in r.split("\n"):
            if _TAG.search(ln) or rules._NOTE.match(ln) or _DATELINE.match(ln):
                continue
            for s in re.findall(r"[^.!?]+", re.sub(r"[\"“][^\"”]*[\"”]", " . ", ln)):
                w = tracker._qkey(s).split()
                if len(w) >= 4:
                    mine.add(" ".join(w[:4]))
        for x in mine:
            count[x] = count.get(x, 0) + 1
    worn = [k for k, n in sorted(count.items(), key=lambda x: -x[1]) if n >= 3 and k in tracker._qkey(" ".join(last[-2:]))][:3]
    return " These have been used in too many replies already, so leave them out this time and let something else happen: " + "; ".join(f"“{x}…”" for x in worn) + "." if worn else ""


def notes(story: dict) -> str:
    """The app's notes for the reply to the newest move ("" when there is nothing to say)."""
    move = _move(story)
    if not move:
        return ""
    return "\n".join(x for x in (reach_note(story, move), lock_note(story, move), award_note(story), VOICE_NOTE if forbids_player_voice(story) else "") if x)


_WHEN = {"dawn": 360, "sunrise": 360, "daybreak": 360, "first light": 360, "morning": 450, "breakfast": 450, "noon": 720, "midday": 720, "lunch": 720, "afternoon": 840, "evening": 1080, "dinner": 1110,
         "sunset": 1140, "dusk": 1140, "nightfall": 1200, "dark": 1200, "midnight": 0}
_COUNT = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "half an": 0.5, "a couple of": 2, "a few": 3, "several": 4}
_UNTIL = re.compile(r"\b(?:until|till|til)\s+(?:the\s+|about\s+|around\s+|next\s+|it(?:'s| is| gets)\s+)*(?:(\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?|" + "|".join(sorted(_WHEN, key=len, reverse=True)) + r")(?![\w:]))", re.IGNORECASE)
_FOR = re.compile(r"\b(?:sleep|rest|nap|wait|watch|stay|work|train|walk|drive|march|read|study|search|practi[cs]e|guard|hide|skip|spend)\w*\b[^.!?]{0,60}?\b(" + "|".join(sorted(_COUNT, key=len, reverse=True)) + r"|\d{1,2})\s+(hour|minute)s?\b", re.IGNORECASE)


def skip_to(story: dict, move: str) -> int | None:
    """The time of day the player's own move jumps to ("I sleep until dawn", "I wait two hours"), in minutes; None when it names none."""
    now = clock.current(story) if clock.is_on(story) else None
    if now is None or "\"" in move or "“" in move or move.rstrip().endswith("?"):
        return None
    m = _UNTIL.search(move)
    if m:
        w = m.group(1).lower().strip()
        if w in _WHEN:
            return _WHEN[w]
        at = clock.parse_time(w if ":" in w or re.search(r"[ap]", w) else w + ":00")
        if at is None:
            return None
        if not re.search(r"[ap]\.?m", w) and at < 720 and (at + 720 - now) % 1440 < (at - now) % 1440 and not re.search(r"morning|sleep|bed", move, re.IGNORECASE):
            at += 720                                 # "until 9" said at seven in the evening
        return at
    m = _FOR.search(move)
    if m:
        n = float(m.group(1)) if m.group(1).isdigit() else _COUNT[m.group(1).lower()]
        mins = n * (60 if m.group(2).lower() == "hour" else 1)
        return int(now + mins) % 1440 if 0 < mins <= 960 else None
    return None


def keep_time(story: dict, move: str, before: dict | None, text: str) -> None:
    """After a reply: the clock goes where the move sent it, and the Day goes on at midnight, when the reply printed no time or day of its own."""
    if not clock.is_on(story):
        return
    tr = story.setdefault("tracker", tracker.blank())
    st, was = tr.get("_clock"), ((before or {}).get("_clock") or {}).get("min")
    if not isinstance(st, dict):
        return
    if was is None:
        was = clock.parse_time(clock.settings(story)["start"])
    then = {**story, "tracker": {**tr, "_clock": {**st, "min": was}}}
    goal = skip_to(then, move)
    said = clock.printed_time(text)
    if said is not None and abs(said - st["min"]) > 1:                      # the reply shows the time itself: the side panel's clock says the same
        goal = said
    elif said is not None:
        goal = None
    if goal is not None:
        st["min"] = goal
        f = clock._field(story, ("time", "clock", "time of day"))
        if f:
            sec, k = f["id"].split(".", 1)
            tr.setdefault(sec, {})[k] = st["shown"] = clock.fmt(goal)
    f = clock._field(story, ("day",))
    if not f:
        return
    sec, k = f["id"].split(".", 1)
    old, now = ((before or {}).get(sec) or {}).get(k), tr.setdefault(sec, {}).get(k)
    if old in (None, "") and now in (None, ""):
        if len(_replies(story)) <= 1 or (goal is None and st["min"] >= was):
            new = 1
        else:
            new = 2 if st["min"] < was else 1
    elif str(now) == str(old) and st["min"] < was - 120:                     # past midnight, and the day stood still
        s, n = str(now), clock.plain_day(now)
        new = re.sub(r"\d+", str(n + 1), s, count=1) if n is not None else _next_date(s)
        if new == s:
            return
    else:
        return
    tr[sec][k] = st["day"] = int(new) if f.get("kind") == "number" and str(new).isdigit() else str(new)
    if isinstance(tr.get("_wd"), dict):
        tr["_wd"]["day"] = str(new)
    st["day"] = str(new)


_JUMP = re.compile(r"\b(?:hours?|days?|weeks?|minutes) (?:later|pass|passed|go by|crawl|slip)|\b(?:next|following|by|until|before) (?:the )?(?:morning|day|dawn|evening|nightfall|midnight)\b|\bmidnight\b|\bday \d+\b", re.IGNORECASE)


def own_fields(story: dict, move: str, reply: str) -> set[str]:
    """Side-panel fields the reader need not be asked about: the app keeps the time and the day itself, unless the reply tells of a jump."""
    if not clock.is_on(story) or (skip_to(story, move) is None and _JUMP.search(reply)):
        return set()
    return {f["id"] for f in (clock._field(story, ("time", "clock", "time of day")), clock._field(story, ("day",)), clock._wd_field(story)) if f}


def daylight(story: dict) -> str:
    """What the light outside is like at this hour, for a story on an ordinary Earth calendar (a small model lets the sun set at five every day)."""
    now = clock.current(story) if clock.is_on(story) else None
    if now is None:
        return ""
    day = clock.date_of(clock._day(story)) or 0
    down = 17 * 60 if day and (day < 45 or day > 310) else 20 * 60 + 15 if 130 < day < 235 else 18 * 60 + 45
    up = 7 * 60 if day and (day < 75 or day > 300) else 5 * 60 + 45 if 130 < day < 235 else 6 * 60 + 30
    if now < up - 40 or now > down + 40:
        return "it is dark outside"
    if now < up + 20:
        return "it is getting light outside"
    if now > down - 20:
        return "the sun is setting and the light is going"
    return "the sun is low but it is still daylight" if now > down - 90 else "it is full daylight, long before sunset"


def person_note(story: dict) -> str:
    """The point of view the story is told in, said again at the very end: with "the player's character" in the notes a small model slips into "Ann steps out"."""
    if (story.get("style") or {}).get("pov"):
        return ""                                      # chosen in the settings: prompting.voice_reminder says it
    text = story.get("base_prompt") or ""
    m = re.search(r"\b(first|second|third)[- ]person\b", text, re.IGNORECASE)
    if not m:
        return ""
    near = text[max(0, m.start() - 80):m.end() + 80]
    tense = re.search(r"\b(present|past)[- ]tense\b", near, re.IGNORECASE)
    who = {"first": 'the player\'s character is "I" and "me", never "he", "she" or a name', "second": 'the player\'s character is "you", never "I", "he", "she" or a name', "third": ""}[m.group(1).lower()]
    return f" Tell it in the {m.group(1).lower()} person" + (f", {tense.group(1).lower()} tense" if tense else "") + (f": {who}." if who else ".")


NO_LISTS = " Print no inventory, clock or status list: the app shows those to the player itself."


def closing(story: dict) -> str:
    """What the very last line of the request adds, where a small model heeds it most: whom the reply is about, how it opens and how it ends."""
    move = _move(story)
    return (focus_note(story, move) if move else "") + person_note(story) + worn_note(story) + ENDING + ("" if rules.expected_labels(story) or not (inventory.is_on(story) or clock.is_on(story)) else NO_LISTS)


# ---------------- side-panel values that follow a rule ----------------
_EAT = re.compile(r"\b(?:eat|ate|eating|have (?:breakfast|lunch|dinner|a meal)|finish (?:the|my) (?:food|meal))\b", re.IGNORECASE)
_DRINK = re.compile(r"\b(?:drink|drank|drinking|sip|gulp)\b", re.IGNORECASE)


def drift_needs(story: dict, move: str, before: dict | None) -> bool:
    """Hunger and thirst, when their note says which way they go ("falls with hours; eating raises it"): time moves them, a meal or a drink puts them back.
    `before` is the side panel as it was before this reply. Returns True when a value was changed."""
    now, was = clock.current(story), ((before or {}).get("_clock") or {}).get("min")
    if now is None or was is None:
        return False
    hours, changed = ((now - was) % 1440) / 60, False
    if hours > 14:                    # the clock was put back, not carried round
        return False
    tr = story.setdefault("tracker", tracker.blank())
    for f in tracker.active_fields(story):
        label = f["label"].strip().lower()
        if f["kind"] != "slider" or not f["id"].startswith("me.") or label not in ("hunger", "thirst"):
            continue
        note = (f.get("note") or "").lower()
        falls = bool(re.search(r"\b(?:falls?|drops?|goes down|sinks?)\b[^.]{0,40}\b(?:hours?|time)\b", note))
        rises = bool(re.search(r"\b(?:rises?|climbs?|grows?|goes up)\b[^.]{0,40}\b(?:hours?|time)\b", note))
        if falls == rises:
            continue
        k = f["id"].split(".", 1)[1]
        old = tracker._num(((before or {}).get("me") or {}).get(k))
        if old is None:
            continue
        away = -1 if falls else 1
        val = old + away * hours * (3 if label == "thirst" else 2)
        if (_EAT if label == "hunger" else _DRINK).search(move):
            val = old - away * (20 if label == "hunger" else 25)
        frac = tr.setdefault("_needs", {})
        val += frac.pop(k, 0) if isinstance(frac.get(k), (int, float)) else 0
        new = max(0, min(100, int(val)))
        frac[k] = round(val - int(val), 3) if 0 < val < 100 else 0
        if tr.setdefault("me", {}).get(k) != new:
            tr["me"][k] = new
            changed = True
    return changed


def seed_chars(story: dict) -> bool:
    """A character the side panel follows for the first time starts at the author's own starting values, not at 0."""
    tr, changed = story.setdefault("tracker", tracker.blank()), False
    seeded = tr.setdefault("_seeded", [])
    for name, vals in (tr.get("chars") or {}).items():
        if name in seeded or not isinstance(vals, dict):
            continue
        seeded.append(name)
        for f in tracker.custom_fields(story):
            if not f["id"].startswith("chars.") or f.get("start") in (None, ""):
                continue
            k = f["id"].split(".", 1)[1]
            if f["kind"] == "slider" and vals.get(k) in (None, "", 0) or vals.get(k) in (None, ""):
                got = tracker.coerce(f, f["start"])
                if got is not None and vals.get(k) != got:
                    vals[k] = got
                    changed = True
    return changed


_GAIN = re.compile(r"\b(?:take|took|grab|pick|pocket|tuck|stuff|shove|slip|stow|pack|snatch|scoop|collect|gather|lift|pull|keep|receive|get|buy|bought|pay|paid|steal|stole|loot|claim|accept|add|carry|drop(?:s|ped)? (?:it|them) into|put|hand(?:s|ed|ing)?|give[sn]?|gave|giving|toss(?:es|ed)?|slides?|slid)", re.IGNORECASE)
_MORE = r"(?:another|second|third|more|extra|additional|spare|both|pair|few|several|some|\d+|two|three|four|five|six|ten|dozen)"


def check_items(story: dict, ops: list[dict], move: str, text: str) -> list[dict]:
    """The narrator's hidden "+1 Flashlight" lines, read with care: a thing that is only seen is not taken, and a thing the player carries already is not gained
    again when the next reply mentions it. What is used up or lost is left alone."""
    inv, out = inventory.get(story), []
    sents = re.split(r"(?<=[.!?])\s+|\n+", _TAG.sub(" ", text))
    for op in ops:
        if op.get("op") != "add":
            out.append(op)
            continue
        if vague_item(op["name"]):
            continue
        w = re.escape(_stem(re.sub(r"\s*\(.*", "", op["name"]).split()[-1]))
        about = [s for s in sents if re.search(rf"\b{w}", s, re.IGNORECASE)]
        if inventory.find(inv["items"], op["name"]) and not any(re.search(rf"\b{_MORE}\s+(?:[\w'-]+\s+){{0,3}}?{w}", s, re.IGNORECASE) for s in about + [move]):
            continue
        if about and not _GAIN.search(move) and not any(_GAIN.search(s) for s in about):
            continue
        out.append(op)
    return out


_VAGUE = re.compile(r"^(?:some |the |a |an |more |extra |various |a few )*(?:medicine bottles?|supplies|items?|things?|stuff|loot|goods|gear|groceries|provisions|belongings|(?:plastic|shopping|paper|grocery|medicine|pharmacy|trash) bags?|bag of [a-z ]+|containers?)$", re.IGNORECASE)


def vague_item(name: str) -> bool:
    """A name for a whole heap of things ("Medicine bottles", "Supplies"): the things in it are on the list already."""
    return bool(_VAGUE.match(name.strip())) or not re.search(r"[^\W\d_]{2}", name)          # ... or no name at all ("P")


_LOSE = re.compile(r"\b(?:giv(?:e|es|ing)|gave|hand(?:s|ed|ing)?|pass(?:es|ed)?|drop\w*|los[et]\w*|break\w*|broke\w*|use[sd]?|using|empt\w+|eat\w*|ate|drink\w*|drank|finish\w*|spen[dt]\w*|sell\w*|sold|pay\w*|paid|trad\w+|throw\w*|threw|"
                   r"toss\w*|leav\w+|left|return\w*|surrender\w*|confiscat\w*|tak(?:e|es|en|ing)|took|steal\w*|stole\w*|snatch\w*|tear\w*|tore|torn|burn\w*|shatter\w*|destroy\w*|fir(?:e|es|ed|ing)|sho[ot]t?\w*|load\w*|swallow\w*|appl(?:y|ies|ied)|consum\w*|gone|place[sd]?|put[s]?)\b", re.IGNORECASE)


_GET = re.compile(r"\b(?:take|grab|pick|buy|pay|get|collect|gather|loot|search|scavenge|pack|look for|steal|borrow|carry|pocket|fetch|find|trade|order|harvest|unpack)\b", re.IGNORECASE)
GET_NOTE = ("\n\n(The player's move is about getting things. Name each thing the reply says the character bought, was given, or put in a bag or pocket, also when the sentence is about paying for it "
            "or carrying it away. Name a thing by what it is, not by its packing (Antibiotics, not Bottles). If the reply shows that it did not work, list nothing.)")


def ledger_note(move: str) -> str:
    """For the helper that reads what was gained: without it "I pay for what I found" is read as money only."""
    return GET_NOTE if _GET.search(move) and not move.rstrip().endswith("?") else ""


def lost(name: str, move: str, text: str) -> bool:
    """Is there a sentence in which this thing is given away, used up, dropped or broken? Without one it stays on the list."""
    w = re.escape(_stem(re.sub(r"\s*\(.*", "", name).split()[-1]))
    return any(re.search(rf"\b{w}", s, re.IGNORECASE) and _LOSE.search(s) for s in re.split(r"(?<=[.!?])\s+|\n+", move + "\n" + _TAG.sub(" ", text)))


# ---------------- points spent in the player's own words ----------------
_SPEND = re.compile(r"\b(?:put|spend|assign|add|allocate|place|invest|distribute|split|use)\b[^.!?\n]{0,80}\bpoints?\b", re.IGNORECASE)


def _points(story: dict) -> tuple[dict | None, float | None]:
    pf = tracker.points_field(story)
    if not pf:
        return None, None
    sec, k = pf["id"].split(".", 1)
    return pf, tracker._num(((story.get("tracker") or {}).get(sec) or {}).get(k))


def spend_from_move(story: dict, move: str) -> str:
    """"I put my points into Reflexes and Stamina, evenly": the app does the sum itself, the same way as its Assign points button. Returns a note for the narrator
    when the move wants to spend points that are not there ("" otherwise)."""
    pf, left = _points(story)
    m = _SPEND.search(move or "")
    if not pf or not m:
        return ""
    part = move[m.start():]
    part = re.split(r"[.!?\n]", part)[0]
    want = [(part.lower().find(t["label"].lower()), t) for t in tracker.spend_targets(story) if re.search(rf"\b{re.escape(t['label'])}\b", part, re.IGNORECASE)]
    if not want:
        return ""
    if not left or left < 1:
        return (f"[CHECKED BY THE APP: the player has no {pf['label'].lower()} left to spend, so no stat changes. Say so in passing (the display shows 0) and go on with the scene.]")
    want = [t for _, t in sorted(want, key=lambda x: x[0])]
    left, plan = int(left), {}
    for t in want:
        n = re.search(rf"\b(\d+)\s*(?:points?\s*)?(?:in|into|to|on|for)?\s*(?:my\s+)?{re.escape(t['label'])}\b|\b{re.escape(t['label'])}\s*(?:by|\+|:)?\s*(\d+)\b", part, re.IGNORECASE)
        if n:
            plan[t["id"]] = int(n.group(1) or n.group(2))
    if plan and len(plan) < len(want):            # "2 points into Strength and Stamina": the number is for all of them together
        left, plan = min(left, sum(plan.values())), {}
    if not plan:
        base, extra = divmod(left, len(want))
        plan = {t["id"]: base + (1 if i < extra else 0) for i, t in enumerate(want)}
    for tid, n in plan.items():
        _, have = _points(story)
        n = min(n, int(have or 0))
        if n > 0:
            try:
                tracker.spend(story, tid, n)
            except ValueError:
                pass
    return ""


# ---------------- the sums in a status line ----------------
def _number_fields(story: dict) -> list[dict]:
    return [f for f in tracker.active_fields(story) if f.get("kind") == "number" and f["id"].startswith("me.")]


def _award_lines(story: dict, text: str) -> list[str]:
    """Lines that really pay something: notifications, without the status line, quests that only start, and quests that were paid before."""
    labels, out = rules.expected_labels(story), []
    paid = {tracker._qkey(n) for n in (story.get("tracker") or {}).get("qdone") or []}
    now = {tracker._qkey(_quest_name(m.group(2))) for m in tracker._QUEST_LINE.finditer(text) if m.group(1).lower() == "completed"} - paid
    done = False
    for ln in text.split("\n"):
        if not rules._NOTE.match(ln) or rules._line_is_status(ln, labels):
            continue
        q = tracker._QUEST_LINE.match(ln)
        if q:
            key = tracker._qkey(_quest_name(q.group(2)))
            if q.group(1).lower() == "failed" or (q.group(1).lower() == "completed" and key in now):
                now.discard(key)
                done = done or q.group(1).lower() == "completed"
                out.append(ln)
            continue
        key = tracker._qkey(ln)
        if done and any(tracker._qkey(_quest_name(m.group(2))) in key for m in tracker._QUEST_LINE.finditer(text)):      # "XP +30: Clear the Well" after its "Quest completed ... 30 XP"
            continue
        out.append(ln)
    return out


def _gain(label: str, lines: list[str]) -> int:
    total = 0
    for ln in lines:
        ln = re.sub(r"\bRewards?\s*:", ",", ln, flags=re.IGNORECASE)
        if re.search(r"\b(?:temporar\w+|boost|while (?:held|worn|equipped)|effective)\b", ln, re.IGNORECASE):
            continue                                   # "Aiming +1 (temporary boost from the rifle)" does not change the stat itself
        l = re.escape(label)
        hits = re.findall(rf"(?<![A-Za-z]){l}\s*([+\-−]\s*\d+)", ln, re.IGNORECASE) or re.findall(rf"(?<![:\d]) ([+\-−]?\d+) {l}\b(?!\s*:)", ln, re.IGNORECASE)
        total += sum(int(re.sub(r"\s", "", h).replace("−", "-")) for h in hits)
    return total


def fix_sums(story: dict, text: str) -> str:
    """The app does the sums of a printed status line: XP, stats, points and scores change only by what the reply announces, levels follow the story's own table, and
    every level pays its points. The narrator's own total is kept for anything the app has no rule for."""
    labels, prompt = rules.expected_labels(story), story.get("base_prompt") or ""
    lines = text.split("\n")
    at = next((i for i in range(len(lines) - 1, -1, -1) if labels and rules._line_is_status(lines[i], labels)), None)
    if at is None:
        return text
    tr, fields = story.get("tracker") or {}, _number_fields(story)
    me = tr.get("me") or {}
    awards = _award_lines(story, "\n".join(lines[:at] + lines[at + 1:]))
    targets = {t["id"] for t in tracker.spend_targets(story)}
    pf = tracker.points_field(story)
    spent = set((tr.get("_lock") or {}).get("stats") or {})          # points just spent are in these numbers already: "Reflexes +3" in the reply only tells of it
    line, ups, lv_new = lines[at], 0, None

    def put(label: str, value, goal=None) -> None:
        nonlocal line
        pat = re.compile(rf"(?<![A-Za-z])({re.escape(label)}\s*:\s*\**\s*)-?\d+(?:\.\d+)?(\s*/\s*\d+)?", re.IGNORECASE)
        value = int(value) if float(value).is_integer() else value
        line = pat.sub(lambda m: f"{m.group(1)}{value}" + ((f"/{goal}" if goal else m.group(2)) if m.group(2) else ""), line, count=1)

    xpf = next((f for f in fields if f.get("levels")), None)
    if xpf and re.search(rf"\b{re.escape(xpf['label'])}\s*\+\s*\d", prompt, re.IGNORECASE):
        old = tracker._num(me.get(xpf["id"].split(".", 1)[1]))
        if old is not None:
            new = max(0, old + _gain(xpf["label"], awards))
            lv_old, _ = tracker.level_for(xpf["levels"], old, xpf.get("max_level"))
            lv_new, goal = tracker.level_for(xpf["levels"], new, xpf.get("max_level"))
            ups = max(0, lv_new - lv_old)
            put(xpf["label"], new, goal)
            put("Level", lv_new)
    for f in fields:
        k = f["id"].split(".", 1)[1]
        old = tracker._num(me.get(k))
        if old is None or f is xpf or (pf and f["id"] == pf["id"]) or f["label"].strip().lower() == "level":
            continue
        if f["id"] in targets or re.search(rf"(?<![A-Za-z]){re.escape(f['label'])}\s*[+\-−]\s*\d", prompt):
            put(f["label"], max(0, old + (0 if f["id"] in spent else _gain(f["label"], awards))))
    if pf and (old := tracker._num(me.get(pf["id"].split(".", 1)[1]))) is not None:
        per = re.search(r"\b(\d+)\s+(?:free\s+|stat\s+|skill\s+)*points?\s+(?:per|each|every|a)\s+level|\b(\d+) per level", prompt, re.IGNORECASE)
        given = [ln for ln in awards if not re.search(r"\blevel\b", ln, re.IGNORECASE)]
        extra = sum(int(n) for ln in given for n in re.findall(r"(\d+)\s+(?:free\s+)?stat\s+points?\b", ln, re.IGNORECASE))
        put(pf["label"], old + extra + ups * int((per.group(1) or per.group(2)) if per else 0))
    lines[at] = line
    if lv_new is not None and re.search(r"Level \d+ reached", prompt):
        said = [i for i, ln in enumerate(lines) if rules._NOTE.match(ln) and re.search(r"\bLevel \d+ reached", ln, re.IGNORECASE)]
        if said and not ups:
            for i in reversed(said):
                del lines[i]
        elif ups and not said:
            tag = re.match(r"^[ \t`*_]*(\[[^\]]+\])", line)
            per = re.search(r"\b(\d+)\s+(?:stat\s+)?points?\s+per level", prompt, re.IGNORECASE)
            lines[at:at] = [(tag.group(1) + " " if tag else "") + f"Level {lv_new} reached." + (f" {ups * int(per.group(1))} stat points available." if per else ""), ""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


_NIGHT = re.compile(r"\b(?:night|moonlight|moon|asleep|sleep|lights? (?:out|dim\w*)|dark(?:ness)?|bunk|midnight)\b", re.IGNORECASE)
_DAWN = re.compile(r"\b(?:dawn|sunrise|first light|morning (?:light|sun|air|bell)|(?:next|following) morning|wake[sn]?|woke)\b", re.IGNORECASE)
_TO_MORNING = re.compile(r"\b(?:sleep|slept|rest|bed)\b[^.!?]{0,60}\b(?:dawn|morning|sunrise|breakfast|\d{1,2}(?::\d\d)? ?am)\b|\bnext (?:day|morning)\b", re.IGNORECASE)


def day_turned(story: dict, move: str, text: str) -> bool:
    """Did the night pass in this reply? The move sleeps until morning, or the reply opens on a new morning after an evening."""
    if _TO_MORNING.search(move or ""):
        return True
    prev = next(iter(reversed(_replies(story))), "")
    start = re.sub(r"\"[^\"\n]*\"|“[^”\n]*”", " ", _TAG.sub(" ", text))[:450]
    return bool(prev and _DAWN.search(start) and len(_NIGHT.findall(prev[-2500:])) >= 3 and not _DAWN.search(_TAG.sub(" ", prev)[:450]))


def fix_day(story: dict, text: str) -> str:
    """A printed day count that stood still over a night goes one on (stories with a numeric Day and no date line)."""
    if clock.is_on(story) or not rules.expected_labels(story):
        return text
    f = clock._field(story, ("day",))
    if not f or f.get("kind") != "number":
        return text
    from . import beats
    if beats.active_locks(story):
        return text
    sec, k = f["id"].split(".", 1)
    old = tracker._num(((story.get("tracker") or {}).get(sec) or {}).get(k))
    if old is None:
        return text
    turned = day_turned(story, _move(story), text)
    pat = re.compile(rf"(?<![A-Za-z])({re.escape(f['label'])}\s*:\s*\**\s*)(\d+)", re.IGNORECASE)
    m = next(iter(reversed(list(pat.finditer(text)))), None)
    if not m or int(m.group(2)) > old or (int(m.group(2)) == old and not turned):      # days do not run backwards either
        return text
    return text[:m.start(2)] + str(int(old) + turned) + text[m.end():]


def draw_status(story: dict, text: str) -> str | None:
    """The story's status line written from the app's own numbers, when every value in it is a number the app keeps; None when a reader is needed for one of them."""
    from . import appstatus
    labels = rules.expected_labels(story)
    block = appstatus.last_block(story)
    if not block or len([ln for ln in block.split("\n") if ln.strip()]) != 1 or appstatus.find_block(text, labels):
        return None
    vals = appstatus.values(block)
    known = {f["label"].strip().lower() for f in tracker.active_fields(story) if f.get("kind") == "number"}
    if not vals or not all(k.lower() in known and re.fullmatch(r"\d+(?:\s*/\s*\d+)?", v.strip()) for k, v in vals.items()):
        return None
    return text.rstrip() + "\n\n" + block


# ---------------- the model talking to itself ----------------
_ASIDE = re.compile(r"[ \t]*\((?:Note|OOC|Correction)\s*:[^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)", re.IGNORECASE)
_DOUBT = re.compile(r"^[ \t*_]*(?:wait,? no\b|correction:|let me (?:correct|re-?check|redo))[^\n]*\b(?:app|player|system|status|stats?|prompt|rules?)\b[^\n]*$", re.IGNORECASE | re.MULTILINE)


def drop_asides(text: str) -> str:
    """"(Note: the player has used ...)" and "Wait, no, the app says ...": the model checking its own books in the middle of the story."""
    new = _DOUBT.sub("", _ASIDE.sub(lambda m: "" if re.search(r"\b(?:player|app|system|narrator|prompt|per level)\b", m.group(0), re.IGNORECASE) else m.group(0), text))
    return re.sub(r"\n{3,}", "\n\n", new) if new != text else text


def _level_fits(story: dict, vals: list[str]) -> list[str]:
    """"Level: 2   XP: 40/50" is level 1 when the story's own table says so: a total of 40 has not reached the 50 yet."""
    xp = next((f for f in tracker.active_fields(story) if f.get("levels") and f.get("kind") == "number"), None)
    at = {v.split(":", 1)[0].lower(): i for i, v in enumerate(vals)}
    if not xp or xp["label"].lower() not in at or "level" not in at:
        return vals
    m = re.search(r"(\d+)(?:\s*/\s*(\d+))?$", vals[at[xp["label"].lower()]])
    if m and m.group(2):
        level, goal = tracker.level_for(xp["levels"], int(m.group(1)), xp.get("max_level"))
        if goal == int(m.group(2)):
            vals[at["level"]] = re.sub(r"\d+$", str(level), vals[at["level"]])
    return vals


def _status_values(story: dict, got: dict[str, str]) -> list[str] | None:
    """["Day: 2", "Lives: 3", ...] for every label the story's status line has: from `got` where it is there, else from the app's own numbers; None when one is not a number the app keeps."""
    fields = {f["label"].strip().lower(): f for f in tracker.active_fields(story) if f.get("kind") in ("number", "slider")}
    tr, vals, text_on = story.get("tracker") or {}, [], bool(got)
    for l in rules.expected_labels(story):
        f, v = fields.get(l.lower()), got.get(l.lower())
        if v is not None and (not f or re.fullmatch(r"-?\d+(?:\.\d+)?(?:\s*/\s*\d+)?", v.strip())):
            vals.append(f"{l}: {v}")
            continue
        sec, k = f["id"].split(".", 1) if f else ("", "")
        n = tracker._num((tr.get(sec) or {}).get(k)) if f else None
        if n is None and f and f.get("start") not in (None, ""):
            n = tracker._num(f["start"])
        if n is None and l.lower() == "day":
            n = 1
        if n is None and f and len(_replies(story)) < 40:                                # nobody has said it yet: a story begins at level 1 with all its lives and no score
            if l.lower() in ("lives", "health", "hp") and f.get("max"):
                n = tracker._num(f["max"])
            elif l.lower() in ("level", "lv", "rank level"):
                n = 1
            elif re.fullmatch(r"xp|exp|experience|merits?|score|kills?|reputation|credits|quests done", l.lower()) or f["kind"] == "number" and text_on:
                n = 0
        if n is None:
            return None
        v = str(int(n) if float(n).is_integer() else n)
        if f and f.get("levels"):
            v += f"/{tracker.level_for(f['levels'], n, f.get('max_level'))[1]}"
        vals.append(f"{l}: {v}")
    return _level_fits(story, vals) if vals else None


def whole_status(story: dict, text: str) -> str:
    """A status line with a value left out ("Crew: 4   Lives: 3 ..." without Day and Merit) is written again with all the values the story's prompt lists, in its order;
    the missing ones come from the app's own numbers. One that is missing altogether is written. A second copy of the numbers as a list in the middle of the reply goes."""
    labels = rules.expected_labels(story)
    if not labels:
        return text
    lines = text.split("\n")
    at = next((i for i in range(len(lines) - 1, -1, -1) if rules._line_is_status(lines[i], labels)), None)
    if at is None:
        fields = {f["label"].strip().lower() for f in tracker.active_fields(story) if f.get("kind") in ("number", "slider")}
        form = next((ln for ln in (story.get("base_prompt") or "").split("\n") if rules._line_is_status(ln, labels)), "")
        vals = _status_values(story, {}) if form and "|" not in form and sum(l.lower() in fields for l in labels) == len(labels) else None
        tag = re.search(r"\[[A-Z][A-Z _-]{2,24}\]", form)
        return text.rstrip() + "\n\n" + (tag.group(0) + " " if tag else "") + "   ".join(vals) if vals else text
    if "|" in lines[at]:
        return text
    low = {l.lower() for l in labels}
    stat = lambda ln: (m := re.fullmatch(r"[\s*_`•-]*([A-Za-z][A-Za-z ]{0,24}?)\s*:[\s*_]*-?\d+(?:\s*/\s*\d+)?[\s*_`]*", ln)) and m.group(1).strip().lower() in low
    drop, run = set(), []
    for i in range(at + 1):
        if i < at and stat(lines[i]):
            run.append(i)
        elif i == at or lines[i].strip():
            if len(run) >= 4:
                drop |= set(range(run[0], run[-1] + 1))
            run = []
    vals = _status_values(story, {k.lower(): v for k, v in rules._pairs(lines[at])})
    if vals and [f"{k}: {v}" for k, v in rules._pairs(lines[at])] != vals:
        tag = re.match(r"^[ \t>*_`]*(\[[^\]]+\])", lines[at])
        lines[at] = (tag.group(1) + " " if tag else "") + "   ".join(vals)
    new = "\n".join(ln for i, ln in enumerate(lines) if i not in drop)
    return re.sub(r"\n{3,}", "\n\n", new) if new != text else text


def fix_books(story: dict, text: str) -> str:
    """The day count and the sums of a reply that has its status line. (A repeated line of speech is looked for again: a status line on the same line hid it before.)"""
    for f in (lambda s, t: re.sub(r"</?[a-z_]*>?\s*$", "", t), drop_said, whole_status, fix_day, fix_sums):
        new = f(story, text)
        text = new if new.strip() else text
    return text
