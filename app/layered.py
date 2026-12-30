"""The layered prompt for local models (Local-only play).

A small local model reads its whole request every turn and pays most attention to the start and the end of it. So instead of one big
system prompt with the memory in the middle, the request is laid out in layers, each with its own size cap, with what matters right now
at the end, next to where the model starts writing:

  system prompt
    1. the story prompt and the app's rules and guardrails (content setting, picture tags, status line...)
    2. knowledge base: the story's lore entries that are always on (kept unchanged from move to move, so the model can reuse its reading of it)
    3. the player's character, in about 200 characters
  messages
    4. the recent turns, back and forth (since the memory summary). When they do not all fit the window, the oldest are sent as one short line
       each at the start ("Earlier in this scene"), the last reply keeps its end if even it does not fit, and they are folded into the memory
       summary once a few have piled up (main._fit_ollama, main._maybe_summarize)
  the newest message, in this order
    5. a note from the app: it is the narrator's turn now (with this move's dice result, due story beats, commands)
    6. the player's move
    7. [Previous History]: [Story So Far] (with the summary's newest events), [Recent Events Timeline] (from the characters' key events), [Character Relationships],
       [Current Goal] and [Current State] (the side panel, inventory, levels...)
    8. three entries from long-term memory, picked for this moment by the narrator's model in a short question that starts exactly like the
       reply request, so the model reuses its reading (or by matching words, when it is off or fails)
    9. <system_note> the player's own notes and pinned facts </system_note>
   10. the knowledge base entries the recent turns call up
  11. the reply

Most of what happens in a story is kept with the characters (their key events), so the timeline and the long-term memory are built from
those, from the memory summary's numbered events and from the one-line digests of older turns."""
import math
import re

from . import clock, inventory, localfix, lore, menus, prompting, steward, store, tracker

AVATAR_SHORT = 200         # what the Avatar's short version aims at (the box takes a little more)
AVATAR_SHORT_MAX = 300
PICKS = 3                  # long-term memory entries per move
SHORTLIST = 12             # candidates the helper AI chooses from

# Size of each layer in characters for an 8192-token window; a bigger Context size gets more, up to twice as much.
CAPS = {"story_so_far": 1200, "latest_events": 800, "bridge": 1800, "timeline": 1400, "relationships": 900, "goal": 700, "state": 1800, "memory_entry": 450, "lore_repeat": 3000, "lore": 3500}

# Reply length (Local only window). Small models stop early unless they are given a concrete target, so the layered prompt always names one.
LENGTHS = {"medium": (350, "3 to 4"), "long": (600, "5 to 7"), "very_long": (900, "8 to 10")}
STYLE_TO_LENGTH = {"medium": "medium", "long": "long"}          # the story's own Narration → Reply length, when the Local only window leaves it to the story


# ---------------- the story prompt, without its author's notes ----------------
_NOTE_LINES = re.compile(r"""lines?\s+(?:that|which)?\s*(?:start|begin)(?:s|ning)?\s+with\s+["'“‘`]?([A-Z][A-Z _-]{1,24}:)["'”’`]?[^\n]{0,200}?\b(?:ignore|skip|not (?:for|part of))""", re.IGNORECASE)


def story_prompt(story: dict) -> str:
    """The story prompt as a local model gets it. Some prompts carry notes for their author and tell the narrator to ignore them ("lines that start with
    GUIDE: are notes ... ignore them"); those lines are left out, since they can take up most of a small window."""
    text = (story.get("base_prompt") or "").strip()
    m = _NOTE_LINES.search(text[:1500])
    if not m:
        return text
    mark = m.group(1).upper()
    said = text[text.rfind("\n", 0, m.start()) + 1:(text.find("\n", m.end()) + 1 or len(text)) - 1]
    kept = [ln for ln in text.split("\n") if not ln.lstrip(" >*-").upper().startswith(mark) and ln != said]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return out if len(out) > 200 else text


_WORDS = re.compile(r"(\d{2,4}|\d,\d{3})\s*(?:-|\u2013|\u2014|to)\s*(\d{2,4}|\d,\d{3})\s+words", re.IGNORECASE)
_ABOUT_REPLIES = re.compile(r"\b(?:repl(?:y|ies)|responses?|answers?|narration|each turn|every turn|per turn|turns? (?:are|is|should)|length)\b", re.IGNORECASE)


def prompt_length(story: dict) -> tuple[int, str] | None:
    """The reply length the story prompt itself asks for ("Replies of 250 to 450 words"), or None."""
    for ln in story_prompt(story).split("\n"):
        m = _WORDS.search(ln)
        if m and _ABOUT_REPLIES.search(ln):
            lo, hi = sorted(int(m.group(k).replace(",", "")) for k in (1, 2))
            if 60 <= lo and hi <= 1800:
                n = int(round((lo + 2 * hi) / 3 / 10) * 10)         # toward the upper end: local models tend to stop early
                p = max(2, round(n / 110))
                return n, f"{p} to {p + 2}"
    return None


# ---------------- lines the story wants printed ----------------
_FORMAT = re.compile(r"`(\[[A-Z][^\]\n`]{1,30}\][^`\n]{6,400})`")


def formats(story: dict) -> list[str]:
    """The story's own printed lines, as its prompt shows them in code quotes: `[QUEST] Started: ...`, `[MARKET] Night: 1 ...`."""
    out = []
    for m in _FORMAT.finditer(story_prompt(story)):
        if not m.group(1).startswith("[[") and m.group(1) not in out:
            out.append(m.group(1))
    return out[:5]


def quest_reminder(story: dict) -> str:
    """For a story with a quest line format: a nudge at the very end of the request. Rules far back in a long prompt are the first thing a small model drops."""
    lines = [f for f in formats(story) if re.search(r"quest|mission|objective", f, re.IGNORECASE)]
    new = next((f for f in lines if re.search(r"start|new|accept|given|update", f, re.IGNORECASE)), "")
    end = next((f for f in lines if f != new and re.search(r"complet|finish|done", f, re.IGNORECASE)), "")
    if not (new or end):
        return ""
    log = [q.get("name", "") for f in tracker.active_fields(story) if f["kind"] == "quests" and not f["id"].startswith("chars.")
           for q in ((story.get("tracker") or {}).get(f["id"].split(".", 1)[0]) or {}).get(f["id"].split(".", 1)[1]) or [] if isinstance(q, dict) and q.get("status", "active") == "active"]
    bits = []
    if new:
        bits.append(f"the moment someone asks the player for help or a goal becomes clear that is not in the quest log yet, print its line on its own, in this form: {_cut(new, 260)}")
    if end and log:
        bits.append(f"only when the last open objective of a quest ({'; '.join(log[:4])}) has really been done in the story, print: {_cut(end, 160)}")
    return ("[QUEST LINES: " + "; ".join(bits) + ". These are only examples of the form: use this story's real names and numbers, never repeat a quest that is already in the log"
            + (" (" + "; ".join(log[:4]) + ")" if log else "") + ", and print none when nothing like that happens.]") if bits else ""


def length_target(story: dict) -> tuple[int, str] | None:
    """(words, paragraphs) the narrator should aim for: the Local only window's choice, else the story's narration style, else what the story prompt says,
    else long. None when the narration style asks for short replies."""
    k = story.get("local_length") or ""
    if k not in LENGTHS:
        style = (story.get("style") or {}).get("length", "")
        own = prompt_length(story)
        if own and (not style or (style == "long" and own[0] > LENGTHS["long"][0])):        # "long" never cuts a story that asks for more
            return own
        if style == "short":
            return None
        k = STYLE_TO_LENGTH.get(style, "long")
    return LENGTHS[k]


def asked_length(story: dict, cfg: dict | None = None) -> tuple[int, str] | None:
    """The length to ask for so that the reply comes out near the target: a model that has been writing 60% of what it is asked for is asked for more
    (localai learns this from its replies)."""
    t = length_target(story)
    k = (cfg or {}).get("_obeys")
    if not t or not k:
        return t
    n = int(round(min(t[0] / k, t[0] * 2.2, 2400) / 50) * 50)
    p = max(2, round(n / 110))
    return n, f"{p} to {p + 2}"


def length_rule(story: dict, cfg: dict | None = None) -> str:
    t = asked_length(story, cfg)
    if not t:
        return ""
    return (f"Length: write about {t[0]} words of story ({t[1]} paragraphs), besides any status block the story asks for. Give the scene room: what the place looks, "
            "sounds and smells like, what the other characters do, say and seem to feel, and how things change because of the move. Do not stop early or rush to a summary; "
            "end on a moment that invites the player's next move." + _overrun(story))


def _overrun(story: dict) -> str:
    """Small models copy the length of what they last wrote, so one long reply makes the next ones longer still. Say so when it starts."""
    want = length_target(story)
    last = next((x for x in reversed(story.get("turns") or []) if x.get("role") == "assistant" and not x.get("quiet")), None)
    n = localfix.story_words(last["text"]) if last and want else 0
    return f" Your last reply ran to {round(n, -1)} words, which is too long for this story: stop after about {want[0]}, without padding or going over old ground." if want and n > 1.5 * want[0] else ""


def reply_tokens(story: dict) -> int:
    """Tokens to keep free for a reply of the target length (a word is about 1.4 tokens, plus room for tags and a status block)."""
    t = length_target(story)
    return int(t[0] * 1.5) + 300 if t else 0


MOVE_HEAD = "=== THE PLAYER'S MOVE (this is what your reply answers) ==="
APP_NOTES_HEAD = ("[Notes from the app for this move. They are background, not the player's move: follow them while you narrate what the player's move "
                  "above leads to; do not make the reply about them.]")
VOICE_REMINDER = ("[Now write the narrator's reply to the player's move: \"{move}\". The player has said and done exactly that, all of it; it happens now, this turn. Show it in a sentence at most and "
                  "write what comes of it: what the others say and do, what changes. Add no speech, thoughts or decisions for the player's character: no \"I say\" or \"you ask\" beyond the move, and when someone puts a question to the player's character, leave it open for the player to answer.{clock} The notes, state and world notes in this "
                  "message are background: system windows, stats, quests and world notes may appear only around the action, never in place of it. Do not ask whether to go ahead.{length}]")
REMINDER = ("[Now write the narrator's reply to the player's move: \"{move}\". Show the player character actually doing it in the story, this turn, and what "
            "happens because of it. When the move has several parts, carry out all of them, through to the last.{clock} The notes, state and world notes in this message are background: system windows, stats, quests and world notes may appear only around the action, "
            "never in place of it, and do not stop just short of it or ask whether to go ahead.{length}]")
QUIET_END = "[Answer that message now, and only that, as the app's instructions above say. Do not continue the story.]"
AGAIN_NOTE = ("The player asked for this same action last turn, and the last reply did not carry it out (it led up to it, or talked about it instead). "
              "Do it now: narrate the action itself, start to finish, and its result.")
_STOPWORDS = set("a an the and or but of to in on at for with from by as is was were be been it its this that i me my you your we our so if not just "
                 "then some any all do did does have has had will would can could should might go going get got make".split())


def _content_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z']+", (text or "").lower()) if len(w) > 2 and w not in _STOPWORDS}


def repeat_move_note(story: dict) -> str:
    """A note when the player's move asks again for what their previous move asked (most often because the reply skipped it)."""
    moves = [t.get("text", "") for t in story.get("turns") or [] if t.get("role") == "user"]
    if len(moves) < 2:
        return ""
    now, before = _content_words(moves[-1]), _content_words(moves[-2])
    shared = now & before
    return AGAIN_NOTE if len(shared) >= 2 and len(shared) >= 0.4 * min(len(now), len(before)) else ""

TURN_NOTE = ("[Narrator's turn. The player's move comes next. Write the next part of the story now, in the format the story prompt asks for. "
             "Continue from the last reply; do not repeat it, and do not decide the player character's actions or words beyond what the move says. "
             "What the story prompt marks as secret stays secret: nobody names it or explains it before the player has found it out; show clues instead.]")


def _clock_now(story: dict) -> str:
    m = clock.current(story) if clock.is_on(story) else None
    t = clock.fmt(m) if m is not None else ""
    move = next((x.get("text") or "" for x in reversed(story.get("turns") or []) if x.get("role") == "user"), "") if (story.get("turns") or [{}])[-1].get("role") == "user" else ""
    goal = steward.skip_to(story, move)
    if goal is not None and t:
        return f" The story's clock says {t} now, and the move carries the story on to {steward.fmt12(goal)}{' the next day' if goal <= m else ''}: get there in this reply, and leave it there."
    light = steward.daylight(story)
    if light:
        t += f" and {light}"
    return f" The story's clock says {t} now; any time or bell you mention must agree with it.{steward.due_note(story)}" if t else ""


def caps(cfg: dict, lean: int = 0) -> dict:
    k = max(0.6, min(2.0, int(cfg.get("num_ctx", 8192) or 8192) / 8192)) * (1, 0.55, 0.3)[lean]
    return {n: int(v * k) for n, v in CAPS.items()}


def _cut(text: str, n: int) -> str:
    text = (text or "").strip()
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0].rstrip(",;:-")
    return cut + "…"


def _first_sentence(text: str, n: int = 120) -> str:
    text = " ".join((text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    return _cut(m.group(1) if m else text, n)


def avatar_short(story: dict) -> str:
    """The player's character in a line: the Avatar's own short version, or one made from its name, gender, age, look and personality."""
    av = story.get("avatar") or {}
    if (av.get("short") or "").strip():
        return _cut(av["short"], AVATAR_SHORT_MAX)
    name = av.get("name") or story.get("player_name") or ""
    who = ", ".join(x for x in (av.get("gender", ""), av.get("age", "")) if x)
    bits = [f"{name} ({who})" if name and who else name or who]
    for k, n in (("appearance", 90), ("personality", 70), ("background", 80)):
        if av.get(k):
            bits.append(_first_sentence(av[k], n))
    return _cut(". ".join(b.rstrip(".") for b in bits if b) + ".", AVATAR_SHORT) if any(bits) else ""


def avatar_layer(story: dict) -> str:
    blurb = avatar_short(story)
    if not blurb:
        return ""
    rule = ("The player decides what this character does, says or thinks; you may fill in routine, in-character actions as the story prompt allows."
            if story.get("narrator_acts") else "Only the player decides what this character does, says or thinks.")
    return "=== THE PLAYER'S CHARACTER ({user}) ===\n" + blurb + "\n" + rule


# ---------------- knowledge base (the story's lore entries) ----------------
def lore_layer(story: dict, cap: int) -> str:
    """Layer 2: the always-on entries, in full. Only those: this part of the prompt must not change from move to move, or a local model has to read
    the whole story prompt again every turn instead of reusing what it read last time (the entries a scene calls up are in layer 10)."""
    rows, size = [], 0
    for it in lore.triggered(story):
        if not it.get("always"):
            continue
        line = _lore_line(it)
        if size + len(line) > cap and rows:
            break
        rows.append(line); size += len(line)
    return ("=== KNOWLEDGE BASE (the story's own world notes; they are true) ===\n" + "\n".join(rows)) if rows else ""


def lore_repeat(story: dict, cap: int) -> str:
    """Layer 10: the entries the scene calls up (the always-on ones sit at the top), in full, right before the reply."""
    rows, size = [], 0
    for it in lore.triggered(story):
        if it.get("always"):
            continue
        line = _lore_line(it)
        if size + len(line) > cap and rows:
            break
        rows.append(line); size += len(line)
    return ("[Knowledge Base, for this scene: the story's own world notes; they are true]\n" + "\n".join(rows)) if rows else ""


def _lore_line(it: dict) -> str:
    return f"- {it['title']}: {it['text']}" if it.get("title") and not it["text"].lower().startswith(it["title"].lower()) else f"- {it['text']}"


# ---------------- [Previous History] ----------------
LATEST = 3       # the summary's newest numbered events, always shown: they lead straight into the recent turns, so they are not left to the memory picks


def latest_events(nums: list[str], cap: int) -> str:
    rows, size = [], 0
    for n in reversed(nums[-LATEST:]):
        line = "- " + _cut(re.sub(r"^\d+\.\s*", "", n), 300)
        if size + len(line) > cap:
            break
        rows.append(line); size += len(line)
    return "\n".join(rows[::-1])


def _summary_parts(story: dict) -> tuple[str, list[str]]:
    """(the summary's status paragraph, its numbered events). A summary in another layout is all status."""
    text = (story.get("summary") or "").strip()
    parts = prompting.split_summary(text)
    if not parts:
        return text, []
    head, chars, events = parts
    intro, nums = prompting.event_entries(events)
    head = re.sub(r"^SUMMARY OF STORY SO FAR\s*", "", head).strip()
    return "\n".join(x for x in (head, intro) if x), nums


def timeline(story: dict, cap: int) -> list[tuple[int, str, dict]]:
    """The newest single key events of the characters in this scene (the player's character first), oldest first: (turn, line, event)."""
    rows = []
    for c in prompting.scene_cast(story)[:7]:
        for e in [e for e in c.get("events") or [] if not e.get("digest")][-(4 if c.get("player") else 3):]:
            when = (e.get("when") or "").strip()
            rows.append((e.get("turn") if isinstance(e.get("turn"), int) else -1, f"- {'(' + when + ') ' if when else ''}{c['name']}: {_cut(e.get('text', ''), 240)}", e))
    rows.sort(key=lambda r: r[0])
    out, size = [], 0
    for r in reversed(rows):            # the newest are kept when there are too many
        if size + len(r[1]) > cap:
            break
        out.append(r); size += len(r[1])
    return out[::-1]


def _blank(v) -> bool:
    return str(v).strip().lower() in ("0", "unknown", "none", "n/a", "-", "?", "", "[]")


def relationships(story: dict, cap: int) -> str:
    """What the side panel tracks for each character in the scene (bond, mood, where they are...), and the state block's affinity."""
    vis = tracker.visible(story).get("chars") or {}
    aff = (story.get("state") or {}).get("affinity") or {}
    order = [c["name"] for c in prompting.scene_cast(story)] + [c["name"] for c in story.get("cast") or [] if not c.get("player")]
    low = {n.lower(): n for n in vis}
    names = list(dict.fromkeys([low[n.lower()] for n in order if n.lower() in low] + list(vis) + list(aff)))
    rows, size = [], 0
    for n in names:
        bits = [f"{k}: {v}" for k, v in (vis.get(n) or {}).items() if v not in (None, "", [])]
        if n in aff and not any(k.lower().startswith(("affin", "bond", "relation", "affection")) for k in (vis.get(n) or {})):
            bits.append(f"affinity: {aff[n]}")
        if not bits:
            continue
        if all(_blank(b.split(": ", 1)[-1]) for b in bits):
            continue                    # a character the story has not met yet (every value still the starting 0 / Unknown): only noise for a small model
        line = _cut(f"- {n}: " + "; ".join(str(b) for b in bits), 300)
        if size + len(line) > cap:
            break
        rows.append(line); size += len(line)
    pair = tracker._pair_note(story)
    if pair and size + len(pair) <= cap:
        rows.append(pair)
    return "\n".join(rows)


def current_goal(story: dict, cap: int) -> str:
    """The player's own goal line (Local-only settings), then the active quests and their open objectives, then quest deadlines."""
    rows = []
    if (story.get("local_goal") or "").strip():
        rows.append("- " + _cut(story["local_goal"], 300))
    tr = story.get("tracker") or tracker.blank()
    for f in tracker.active_fields(story):
        if f["kind"] != "quests" or f["id"].startswith("chars."):
            continue
        sec, k = f["id"].split(".", 1)
        for q in (tr.get(sec) or {}).get(k) or []:
            if not isinstance(q, dict) or q.get("status", "active") != "active":
                continue
            todo = [o.get("text", "") for o in q.get("objectives") or [] if isinstance(o, dict) and not o.get("done")]
            rows.append(f"- {q.get('name', '')}" + (": " + "; ".join(todo[:4]) if todo else "") + (f" (reward: {q['reward']})" if q.get("reward") else ""))
    dl = tracker._deadline_note(story)
    if dl:
        rows.append(dl)
    return _cut("\n".join(rows), cap)


def current_state(story: dict, cap: int) -> str:
    """The side panel and the app's own counts (inventory, levels, the status line), as in the classic prompt's tail."""
    parts = []
    if story.get("use_state_block", True) and story.get("state"):
        st = {k: v for k, v in story["state"].items() if k not in ("suggestions", "affinity")}
        if st:
            import json
            parts.append("[STATE] " + json.dumps(st, ensure_ascii=False))
    panel = tracker.tail_text(story)
    if panel:
        parts.append(panel)
    inv = inventory.tail_note(story)
    if inv:
        parts.append(inv)
    out = "\n".join(parts)
    return out if len(out) <= cap else _cut(out, cap)


def previous_history(story: dict, c: dict, drawn: str | None = None) -> tuple[str, set]:
    """Layer 7, and the ids of the events it already shows (so long-term memory does not pick them again)."""
    head, nums = _summary_parts(story)
    tl = timeline(story, c["timeline"])
    secs = []
    latest = latest_events(nums, c["latest_events"])
    if head or latest:
        secs.append("[Story So Far]\n" + "\n".join(x for x in (_cut(head, c["story_so_far"]), ("Latest events, just before the recent turns:\n" + latest) if latest else "") if x))
    if tl:
        secs.append("[Recent Events Timeline]\n" + "\n".join(r[1] for r in tl))
    rel = relationships(story, c["relationships"])
    if rel:
        secs.append("[Character Relationships]\n" + rel)
    goal = current_goal(story, c["goal"])
    if goal:
        secs.append("[Current Goal]\n" + goal)
    st = current_state(story, c["state"])
    if drawn:
        st = (st + "\n" if st else "") + "[CURRENT STATUS LINE, drawn by the app: never write it, but keep the story consistent with these values]\n" + drawn
    if st:
        secs.append("[Current State]\n" + st)
    if not secs:
        return "", set()
    return ("[Previous History, for the narrator only: keep the story consistent with it; do not recite it]\n" + "\n\n".join(secs)), {id(r[2]) for r in tl}


# ---------------- long-term memory ----------------
def memory_pool(story: dict, skip: set | None = None) -> list[dict]:
    """Everything older that could matter again: the summary's numbered events, each character's condensed history and older key events,
    and the one-line digests of turns the summary already covers. [{"text", "src"}]"""
    skip = skip or set()
    out = []
    _, nums = _summary_parts(story)
    for n in nums[:-LATEST]:                     # the newest are in [Story So Far] already
        out.append({"text": re.sub(r"^\d+\.\s*", "", n).strip(), "src": "story memory"})
    for c in story.get("cast") or []:
        evs = c.get("events") or []
        loose = [e for e in evs if not e.get("digest")]
        for e in [e for e in evs if e.get("digest")] + loose[:-3]:
            if id(e) in skip or not (e.get("text") or "").strip():
                continue
            when = (e.get("when") or "").strip()
            out.append({"text": f"{c['name']}: {'(' + when + ') ' if when else ''}{e['text'].strip()}", "src": c["name"]})
    turns = story.get("turns") or []
    upto = min(story.get("summary_upto", 0), len(turns))
    for i, t in enumerate(turns[:upto]):
        if t["role"] == "assistant" and t.get("digest"):
            out.append({"text": f"(Turn {i // 2 + 1}) {t['digest'].strip()}", "src": "turn digest", "keys": t.get("dkeys") or []})
    return [x for x in out if x["text"]]


def rank(story: dict, pool: list[dict]) -> list[tuple[float, int]]:
    """(score, index) of the pool entries that share rarer words with the player's move (counted six times) and the last reply, best first."""
    if not pool:
        return []
    turns = story.get("turns") or []
    move = turns[-1]["text"] if turns and turns[-1]["role"] == "user" else ""
    prev = next((t["text"][-3000:] for t in reversed(turns[:-1]) if t["role"] == "assistant"), "")
    docs = [prompting._words(p["text"] + " " + " ".join(p.get("keys") or [])) for p in pool]
    df: dict[str, int] = {}
    for ws in docs:
        for w in ws:
            df[w] = df.get(w, 0) + 1
    n = len(docs)
    q = {w: 0.5 for w in prompting._words(prev)}
    q.update({w: 3.0 for w in prompting._words(move)})
    scored = []
    for i, ws in enumerate(docs):
        s = sum(math.log(1 + n / df[w]) * q[w] for w in q if w in ws)
        if s > 0:
            scored.append((s, i))
    scored.sort(key=lambda x: (-x[0], -x[1]))           # ties: the newer entry
    return scored


def shortlist(story: dict, pool: list[dict]) -> list[int]:
    """Up to SHORTLIST pool indexes for the helper AI: the best word matches, topped up with the newest entries."""
    picked = [i for _, i in rank(story, pool)[:SHORTLIST]]
    for i in range(len(pool) - 1, -1, -1):
        if len(picked) >= SHORTLIST:
            break
        if i not in picked:
            picked.append(i)
    return picked


PICK_ASK = ("[Not a story turn: a question from the app. Nothing here is shown to the player.] The player's next move will be: \"{move}\"\n"
            "Before you write it, the app will remind you of {n} older memories. Which {n} of these matter most for what happens next (people, places, "
            "promises, items, injuries or secrets the scene and the move touch)? Prefer the ones the move or scene points to, not just the newest.\n\n"
            "{listing}\n\nAnswer with only the {n} numbers, separated by commas, for example: 4, 9, 2")


def pick_followup(story: dict, pool: list[dict], ids: list[int]) -> str:
    """The last message of the memory-pick request, which otherwise starts exactly like the narrator's (so the model's cache of it is reused)."""
    turns = story.get("turns") or []
    move = prompting.move_text(turns[-1]) if turns and turns[-1]["role"] == "user" else ""
    listing = "\n".join(f"{k + 1}. {_cut(pool[i]['text'], 300)}" for k, i in enumerate(ids))
    return PICK_ASK.format(move=_cut(" ".join(move.split()), 600), n=PICKS, listing=listing)


def read_picks(answer, ids: list[int]) -> list[int]:
    """Pool indexes from the model's answer: "4, 9, 2", or JSON {"pick": [...]} / [...] (numbers as listed, from 1); bad numbers are skipped."""
    if isinstance(answer, dict):
        raw = answer.get("pick")
    elif isinstance(answer, list):
        raw = answer
    else:
        txt = str(answer or "")
        m = re.search(r'"pick"\s*:\s*\[([^\]]*)\]', txt)
        raw = re.findall(r"\d+", m.group(1) if m else txt)
    out = []
    for x in raw if isinstance(raw, list) else []:
        try:
            k = int(x) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= k < len(ids) and ids[k] not in out:
            out.append(ids[k])
    return out[:PICKS]


def keyword_picks(story: dict, pool: list[dict]) -> list[int]:
    return [i for _, i in rank(story, pool)[:PICKS]]


def memory_layer(pool: list[dict], picks: list[int], cap: int) -> str:
    rows = [f"- {_cut(pool[i]['text'], cap)}" for i in sorted(picks) if 0 <= i < len(pool)]
    return ("[Long-term Memory: older events that matter to this moment; stay consistent with them, do not recite them]\n" + "\n".join(rows)) if rows else ""


# ---------------- turns that did not fit ----------------
BRIDGE_HEAD = ("[Earlier in this scene, shortened because the full turns do not fit the model's window. These are the turns right before the ones that "
               "follow; they happened, so stay consistent with them]")


def _sentences(text: str) -> list[str]:
    text = " ".join(re.sub(r"\[\[[^\]]*\]\]|<[^>]{0,80}>|[*_#]+", " ", text or "").split())
    return [x for x in re.split(r"(?<=[.!?\u201d\"])\s+", text) if x]


def _reply_gist(text: str, n: int) -> str:
    """A long reply in a few words: its opening sentence and its closing ones (where the scene was left), from the reply itself, with no AI call."""
    ss = _sentences(text)
    if len(" ".join(ss)) <= n:
        return " ".join(ss)
    tail, size = [], 0
    for x in reversed(ss[1:]):
        if size + len(x) > n * 0.6 and tail:
            break
        tail.insert(0, x); size += len(x) + 1
    return _cut(ss[0], max(60, n - size - 3)) + " … " + _cut(" ".join(tail), int(n * 0.65))


def bridge(dropped: list[dict], cap: int, digests: dict | None = None) -> str:
    """The recent turns left out to fit the window, one short line each, newest kept when they do not all fit (oldest first)."""
    rows = []
    for m in dropped:
        c = (m.get("content") or "").strip()
        if not c or c.startswith(BRIDGE_HEAD):
            continue
        if m["role"] == "user":
            rows.append("- Player: " + _cut(" ".join(c.split()), 180))
        else:
            rows.append("- Narrator: " + ((digests or {}).get(c) or _reply_gist(c, 340)))
    out, size = [], len(BRIDGE_HEAD)
    for r in reversed(rows):
        if size + len(r) > cap:
            break
        out.insert(0, r); size += len(r) + 1
    return (BRIDGE_HEAD + "\n" + "\n".join(out)) if out else ""


def shorten_reply(text: str, keep: int) -> str:
    """A narrator reply cut to about `keep` characters from its end (where the story now stands), on a paragraph or sentence edge."""
    text = (text or "").strip()
    if len(text) <= keep:
        return text
    tail = text[-keep:]
    m = re.search(r"\n\s*\n", tail) or re.search(r"(?<=[.!?])\s+", tail)
    return "(…the start of this reply is left out to fit the model's window…)\n\n" + (tail[m.end():] if m and m.end() < len(tail) // 2 else tail).lstrip()


PICS_SHORT = 2400       # characters: a picture list up to this size is sent as it is


def pictures_now(story: dict) -> str:
    """The list of pictures for this move. A big cast's full list (every mood and outfit of everyone) can be longer than the last three replies together, and a small
    window has to leave those out to fit it. So: the people who are in the scene with all they have, and everyone else by name."""
    full = prompting.pictures_available({**story, "pics_snap": None})
    if len(full) <= PICS_SHORT:
        return full
    recent = " ".join([t.get("text") or "" for t in (story.get("turns") or [])[-5:]] or [str(story.get("opening") or "")[-3000:]])

    def here(c: dict) -> bool:
        names = [c.get("name") or "", *[a for a in c.get("aka") or [] if isinstance(a, str)]]
        if not c.get("generic"):
            names += [w for w in names[0].split() if len(w) > 2 and w[0].isupper()]
        return any(n and re.search(rf"\b{re.escape(n)}\b", recent) for n in names)
    cast = story.get("cast") or []
    near = [c for c in cast if c.get("player") or here(c)]
    rest = [c for c in cast if c not in near and c.get("moods") and c.get("name")]
    short = prompting.pictures_available({**story, "pics_snap": None, "cast": near})
    groups: dict[tuple, list[str]] = {}
    for c in rest:
        groups.setdefault((bool(c.get("generic")), tuple(sorted(c["moods"])[:12])), []).append(c["name"])
    more = [("Unnamed people, by role (the role is the tag name): " if g else "Not in the scene now: ") + ", ".join(names) + ": " + ", ".join(moods) for (g, moods), names in groups.items()]
    new = "\n".join([short or "[PICTURES AVAILABLE NOW, for the narrator only]", *more])
    return new if len(new) < len(full) else full


# ---------------- the whole request ----------------
def notes_layer(story: dict) -> str:
    """Layer 9: the player's standing notes and pinned facts, in a <system_note> tag."""
    parts = []
    if (story.get("user_notes") or "").strip():
        parts.append(story["user_notes"].strip())
    if story.get("pinned_facts"):
        parts.append("Facts the player has pinned (true; they override anything else):\n" + "\n".join("- " + f for f in story["pinned_facts"]))
    return ("<system_note>\n" + "\n\n".join(parts) + "\n</system_note>") if parts else ""


def build(story: dict, cfg: dict | None = None, turn_notes: str = "", picks: list[int] | None = None, pool: list[dict] | None = None,
          steady: bool = False, lean: int = 0) -> tuple[list[dict], list[dict]]:
    """(system blocks, messages) for a provider, laid out as described at the top. `turn_notes` are the app's notes for this move only
    (due beats, lore, dice, commands, a rewrite request). `picks` are pool indexes chosen for long-term memory (None: matched by words).
    `lean` 1 or 2 sends smaller layers, for a story prompt that would otherwise not fit the window at all."""
    cfg = cfg if cfg is not None else store.load_config()
    c = caps(cfg, lean)
    if steady and story.get("narrator_acts") and steward.forbids_player_voice(story):
        story = {**story, "narrator_acts": False}          # "you may decide some of the character's words, as the story prompt allows", over a prompt that allows none, only confuses a small model
    rules, drawn = prompting.engine_rules(story)
    name = prompting.player_name(story)
    head = [story_prompt(story)]
    if (story.get("prologue") or "").strip():
        head.append("=== PROLOGUE (events before the story begins; established background the narrator knows) ===\n" + story["prologue"].strip())
    head += [_cut(prompting.cast_block(story), 1200) if lean > 1 else prompting.cast_block(story), "" if lean > 1 else prompting.species_block(story), prompting.names_block(story), prompting.endings_block(story),
             prompting.images_block(story), prompting.style_block(story), rules, prompting.content_block(story),
             lore_layer(story, c["lore"]), avatar_layer(story)]
    system = "\n\n".join(p for p in head if p)

    messages = prompting.recent_messages(story, drawn)
    last = messages.pop() if messages and messages[-1]["role"] == "user" else {"role": "user", "content": ""}
    hist, shown = previous_history(story, c, drawn)
    if pool is None:
        pool = memory_pool(story, shown)
    if picks is None:
        picks = keyword_picks(story, pool)
    steady_notes = [n for n in (localfix.repeat_note(story), "" if length_target(story) else localfix.length_note(story)) if n] if steady else []   # a length target replaces the drift note
    # The whole picture list every move: this prompt has no cached main list (the classic prompt's pics_snap copy), so an update alone would leave
    # the narrator not knowing who has which moods or which places have pictures, and it would write no picture tags at all.
    pics = [x for x in (pictures_now(story), prompting.picture_reminder(story)) if x]
    if lean:
        pics = [_near_pictures(story, x) if lean > 1 else x for x in pics]
    move = last["content"].strip()
    app_notes = "\n\n".join(x for x in (repeat_move_note(story), steward.notes(story) if steady else "", turn_notes.strip(), *steady_notes) if x)
    lt = asked_length(story, cfg)
    final = [
        "\n".join(x for x in (TURN_NOTE, length_rule(story, cfg)) if x),                    # 5
        MOVE_HEAD + "\n" + (move or "(no move)"),                                       # 6, labelled so a small model cannot mistake an app note for it
        (APP_NOTES_HEAD + "\n" + app_notes) if app_notes else "",                       # this move's dice, beats, points, commands and style notes
        hist, *pics,                                                                    # 7 (and the pictures the narrator may show)
        memory_layer(pool, picks, c["memory_entry"]),                                   # 8
        notes_layer(story),                                                             # 9
        lore_repeat(story, c["lore_repeat"]),                                           # 10
        quest_reminder(story),
        prompting.voice_reminder(story),
        ((VOICE_REMINDER if steady and steward.forbids_player_voice(story) else REMINDER).format(move=_cut(" ".join(move.split()), 400), clock=_clock_now(story), length=(steward.closing(story) if steady else "") + (f" About {lt[0]} words, {lt[1]} paragraphs." if lt else "")) if move and not move.startswith("(") else ""),   # a last line, so the reply answers the move
    ]
    if menus.quiet(story):                     # a menu command or a word to the author: the same knowledge, but nothing that asks for the next part of the story
        final = [hist, memory_layer(pool, picks, c["memory_entry"]), notes_layer(story), lore_repeat(story, c["lore_repeat"]),
                 "[The app's instructions for this message]\n" + turn_notes.strip(), "=== THE PLAYER'S MESSAGE ===\n" + (move or "(nothing)"), QUIET_END]
    messages.append({"role": "user", "content": "\n\n".join(p for p in final if p)})
    sub = lambda t: t.replace("{{user}}", name).replace("{user}", name)
    return [{"text": sub(system), "cache": True}], [{**m, "content": sub(m["content"])} for m in messages]


def _near_pictures(story: dict, text: str) -> str:
    """The picture list cut to the characters in this scene (the instructions around it stay)."""
    recent = " ".join(t.get("text", "") for t in (story.get("turns") or [])[-3:]).lower()
    away = [c["name"] for c in story.get("cast") or [] if c["name"].split()[0].lower() not in recent]
    return "\n".join(ln for ln in text.split("\n") if not any(re.match(r"\W*" + re.escape(n) + r"\b", ln) for n in away))


def preview(story: dict, cfg: dict | None = None, move: str = "") -> str:
    """The whole request as plain text, for the Local-only window's preview (memories picked by words; nothing is sent)."""
    probe = {**story, "turns": list(story.get("turns") or []) + [{"role": "user", "text": move or "(your next move goes here)"}]}
    system, messages = build(probe, cfg)
    out = ["##### SYSTEM PROMPT (layers 1 to 3)", system[0]["text"]]
    if len(messages) > 1:
        out.append(f"##### RECENT TURNS (layer 4): {len(messages) - 1} messages, the oldest left out first when the window is full")
        for m in messages[:-1]:
            out.append(f"--- {'PLAYER' if m['role'] == 'user' else 'NARRATOR'} ---\n{m['content']}")
    out.append("##### YOUR NEW MESSAGE (layers 5 to 10)")
    out.append(messages[-1]["content"])
    return "\n\n".join(out)
