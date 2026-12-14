"""The layered prompt for local models (Local-only play).

A small local model reads its whole request every turn and pays most attention to the start and the end of it. So instead of one big
system prompt with the memory in the middle, the request is laid out in layers, each with its own size cap, with what matters right now
at the end, next to where the model starts writing:

  system prompt
    1. the story prompt and the app's rules and guardrails (content setting, picture tags, status line...)
    2. knowledge base: the story's lore entries that are always on (kept unchanged from move to move, so the model can reuse its reading of it)
    3. the player's character, in about 200 characters
  messages
    4. the recent turns, back and forth (since the memory summary; the oldest go first when the window is full)
  the newest message, in this order
    5. a note from the app: it is the narrator's turn now (with this move's dice result, due story beats, commands)
    6. the player's move
    7. [Previous History]: [Story So Far], [Recent Events Timeline] (from the characters' key events), [Character Relationships],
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

from . import inventory, localfix, lore, prompting, store, tracker

AVATAR_SHORT = 200         # what the Avatar's short version aims at (the box takes a little more)
AVATAR_SHORT_MAX = 300
PICKS = 3                  # long-term memory entries per move
SHORTLIST = 12             # candidates the helper AI chooses from

# Size of each layer in characters for an 8192-token window; a bigger Context size gets more, up to twice as much.
CAPS = {"story_so_far": 1200, "timeline": 1400, "relationships": 900, "goal": 700, "state": 1800, "memory_entry": 450, "lore_repeat": 3000, "lore": 3500}

# Reply length (Local only window). Small models stop early unless they are given a concrete target, so the layered prompt always names one.
LENGTHS = {"medium": (350, "3 to 4"), "long": (600, "5 to 7"), "very_long": (900, "8 to 10")}
STYLE_TO_LENGTH = {"medium": "medium", "long": "long"}          # the story's own Narration → Reply length, when the Local only window leaves it to the story


def length_target(story: dict) -> tuple[int, str] | None:
    """(words, paragraphs) the narrator should aim for, or None when the story's narration style asks for short replies."""
    k = story.get("local_length") or ""
    if k not in LENGTHS:
        style = (story.get("style") or {}).get("length", "")
        if style == "short":
            return None
        k = STYLE_TO_LENGTH.get(style, "long")
    return LENGTHS[k]


def length_rule(story: dict) -> str:
    t = length_target(story)
    if not t:
        return ""
    return (f"Length: write about {t[0]} words of story ({t[1]} paragraphs), besides any status block the story asks for. Give the scene room: what the place looks, "
            "sounds and smells like, what the other characters do, say and seem to feel, and how things change because of the move. Do not stop early or rush to a summary; "
            "end on a moment that invites the player's next move.")


def reply_tokens(story: dict) -> int:
    """Tokens to keep free for a reply of the target length (a word is about 1.4 tokens, plus room for tags and a status block)."""
    t = length_target(story)
    return int(t[0] * 1.5) + 300 if t else 0


MOVE_HEAD = "=== THE PLAYER'S MOVE (this is what your reply answers) ==="
APP_NOTES_HEAD = ("[Notes from the app for this move. They are background, not the player's move: follow them while you narrate what the player's move "
                  "above leads to; do not make the reply about them.]")
REMINDER = "[Now write the narrator's reply to the player's move: \"{move}\"{length}]"

TURN_NOTE = ("[Narrator's turn. The player's move comes next. Write the next part of the story now, in the format the story prompt asks for. "
             "Continue from the last reply; do not repeat it, and do not decide the player character's actions or words beyond what the move says.]")


def caps(cfg: dict) -> dict:
    k = max(0.6, min(2.0, int(cfg.get("num_ctx", 8192) or 8192) / 8192))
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
    head, _ = _summary_parts(story)
    tl = timeline(story, c["timeline"])
    secs = []
    if head:
        secs.append("[Story So Far]\n" + _cut(head, c["story_so_far"]))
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
    for n in nums:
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
          steady: bool = False) -> tuple[list[dict], list[dict]]:
    """(system blocks, messages) for a provider, laid out as described at the top. `turn_notes` are the app's notes for this move only
    (due beats, lore, dice, commands, a rewrite request). `picks` are pool indexes chosen for long-term memory (None: matched by words)."""
    cfg = cfg if cfg is not None else store.load_config()
    c = caps(cfg)
    rules, drawn = prompting.engine_rules(story)
    name = prompting.player_name(story)
    head = [story.get("base_prompt", "").strip()]
    if (story.get("prologue") or "").strip():
        head.append("=== PROLOGUE (events before the story begins; established background the narrator knows) ===\n" + story["prologue"].strip())
    head += [prompting.cast_block(story), prompting.species_block(story), prompting.names_block(story), prompting.endings_block(story),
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
    pics = [x for x in (prompting.pictures_available(story), prompting.picture_reminder(story)) if x]
    move = last["content"].strip()
    app_notes = "\n\n".join(x for x in (turn_notes.strip(), *steady_notes) if x)
    lt = length_target(story)
    final = [
        "\n".join(x for x in (TURN_NOTE, length_rule(story)) if x),                    # 5
        MOVE_HEAD + "\n" + (move or "(no move)"),                                       # 6, labelled so a small model cannot mistake an app note for it
        (APP_NOTES_HEAD + "\n" + app_notes) if app_notes else "",                       # this move's dice, beats, points, commands and style notes
        hist, *pics,                                                                    # 7 (and the pictures the narrator may show)
        memory_layer(pool, picks, c["memory_entry"]),                                   # 8
        notes_layer(story),                                                             # 9
        lore_repeat(story, c["lore_repeat"]),                                           # 10
        (REMINDER.format(move=_cut(" ".join(move.split()), 400), length=f". About {lt[0]} words, {lt[1]} paragraphs." if lt else "") if move and not move.startswith("(") else ""),   # a last line, so the reply answers the move
    ]
    messages.append({"role": "user", "content": "\n\n".join(p for p in final if p)})
    sub = lambda t: t.replace("{{user}}", name).replace("{user}", name)
    return [{"text": sub(system), "cache": True}], [{**m, "content": sub(m["content"])} for m in messages]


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
