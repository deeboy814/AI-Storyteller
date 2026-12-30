"""Small jobs the app does itself in code, mainly to steady local models (Settings -> Local models -> Local-model mode). No AI calls.

 - trim_unfinished: a reply cut off by the length limit loses its unfinished last sentence.
 - fix_format: unclosed *italic* / **bold** and unclosed picture tags are closed.
 - repeat_note: phrases and paragraph openers the narrator keeps reusing become a "say it differently" note for the next reply.
 - length_note: when a reply drifts far from the story's usual length, a one-line nudge.
 - guess_mood: a character's mood read from the words around their name (for the "right now" card when the narrator wrote no portrait tag).
"""
import re
import statistics

from . import rules

_DONE = re.compile(r"[.!?…][*_\"”’)\]]*(?=\s|$)")
_TAIL_TAG = re.compile(r"(?:!?\[\[?[^\]\n]*|!\[\]\([^)\n]*)$")
_TAG = re.compile(r"!\[\]\([^)\n]*\)|\[\[[^\]\n]*\]\]")
_STOP = set("a an the and or but of to in on at for with from by as is was were be been it its he she they his her their him them you your i me my we our this that these those there then than so if not no yes do did does had has have will would could should can may might just still into over under out up down off about like".split())


def _plain(text: str) -> str:
    return _TAG.sub(" ", text)


# ---------------- 1. unfinished replies ----------------
def trim_unfinished(text: str) -> tuple[str, bool]:
    """(text, changed). Cuts back to the last finished sentence; a reply with no sentence end at all is left as it is."""
    t = _TAIL_TAG.sub("", text.rstrip()).rstrip()
    if not t or _DONE.search(t[-6:]):
        return (t, t != text.rstrip())
    last = None
    for m in _DONE.finditer(t):
        last = m
    if not last or last.end() < len(t) * 0.3:
        return text, False
    return t[:last.end()].rstrip(), True


# ---------------- 3. broken formatting ----------------
def _fix_line(ln: str) -> str:
    m = re.match(r"^(\s*[*+-]\s+)(.*)$", ln)
    lead, body = (m.group(1), m.group(2)) if m else ("", ln)
    runs = re.findall(r"\*+", re.sub(r"(?<=\w)\*+(?=\w)", "", body))        # "f**king" is a censored word, not emphasis
    if not runs or any(len(r) > 2 for r in runs) or not body.strip("* "):
        return ln
    it = bd = False
    for r in runs:
        if len(r) == 1:
            it = not it
        else:
            bd = not bd
    if it == bd:        # balanced, or so tangled (both open) that guessing would make it worse
        return ln
    return lead + body.rstrip() + ("*" if it else "**")


_TICKED_TAG = re.compile(r"`{1,2}\s*(!\[\]\((?:portrait|place):[^)\n]*\)|\[\[[^\]\n]+/[^\]\n]+\]\])\s*`{1,2}")


_QTAG = re.compile(r"<(quest|item|status|market)>\s*([^<\n]{4,400}?)\s*</\1>", re.IGNORECASE)      # a made-up tag around a printed line


_LOOSE_TAG = re.compile(r"`?(?<!\[)\[([A-Z][^\[\]/\n|:`]{0,39})/([A-Za-z][^\[\]\n|:`/]{0,59})\](?![\](])`?[ \t]*")      # [Kesh/sad] or `[Kesh/sad]`: a picture tag in the wrong brackets
_TICKED_SPEECH = re.compile(r"`(\"[^\"`\n]{2,600}\"|\u201c[^\u201d`\n]{2,600}\u201d)`")                        # a spoken line in code quotes


def fix_format(text: str, names: list[str] | None = None) -> tuple[str, int]:
    """(text, lines changed): unclosed italic or bold closed at the end of their line, and an unclosed picture tag closed."""
    known = {n.lower(): n for full in names or [] for n in (full, full.split()[0])}

    def tag(m):
        who = m.group(1).strip()
        return f"![](portrait:{who}/{m.group(2).strip()})\n" if who.lower() in known else ("" if known and len(who.split()) <= 4 and m.group(0).startswith("`") else m.group(0))
    if known:
        text = _LOOSE_TAG.sub(tag, text)
    text = _TICKED_SPEECH.sub(r"\1", text)
    text = _QTAG.sub(lambda m: m.group(2) if m.group(2).startswith("[") else f"`[{m.group(1).upper()}] {m.group(2)}`", text)
    text, n = _TICKED_TAG.subn(r"\1", text)             # a picture tag copied with the code quotes around it would show as text instead of a picture
    out, fenced = [], False
    for ln in text.split("\n"):
        if ln.strip().startswith("```"):
            fenced = not fenced
            out.append(ln)
            continue
        new = ln
        if not fenced:
            new = re.sub(r"(!\[\]\((?:portrait|place):[^)\n]*)$", r"\1)", new)
            new = _fix_line(new)
        n += new != ln
        out.append(new)
    return "\n".join(out), n


# ---------------- 2. repeated phrases ----------------
def _names(story: dict) -> set[str]:
    out = set()
    for c in story.get("cast", []) or []:
        out |= {w.lower() for w in re.findall(r"[A-Za-z']+", c.get("name", ""))}
    out |= {w.lower() for w in re.findall(r"[A-Za-z']+", (story.get("avatar") or {}).get("name") or story.get("player_name") or "")}
    return out


def _prose(text: str) -> list[str]:
    """Paragraphs of narration: no tags, notifications, status lines or code fences."""
    text = _plain(text)
    out = []
    for p in re.split(r"\n\s*\n", text):
        p = p.strip()
        if not p or p.startswith("```") or rules._NOTE.match(p) or any(rules._pairs(l) for l in p.split("\n")):
            continue
        out.append(p)
    return out


def _words(p: str) -> list[str]:
    return re.findall(r"[a-z']+", p.lower().replace("*", " "))


def repeat_note(story: dict, replies: int = 5) -> str:
    """A note naming phrases used in at least 3 of the last replies, and paragraph openers used in at least 3; "" when nothing repeats (or too few replies)."""
    texts = [t["text"] for t in story.get("turns", []) if t["role"] == "assistant" and not t.get("quiet")][-replies:]
    if len(texts) < 4:
        return ""
    names = _names(story)
    grams, opens = {}, {}
    for t in texts:
        seen_g, seen_o = set(), set()
        for p in _prose(t):
            w = _words(p)
            for i in range(len(w) - 3):
                g = w[i:i + 4]
                if sum(x in _STOP or x in names for x in g) <= 1:
                    seen_g.add(" ".join(g))
            if len(w) >= 3 and not (set(w[:3]) & names):
                seen_o.add(" ".join(w[:3]))
        for g in seen_g:
            grams[g] = grams.get(g, 0) + 1
        for o in seen_o:
            opens[o] = opens.get(o, 0) + 1
    picks: list[str] = []
    for g, c in sorted(grams.items(), key=lambda kv: -kv[1]):
        if c >= 3 and not any(len(set(g.split()) & set(p.split())) >= 3 for p in picks):
            picks.append(g)
        if len(picks) >= 4:
            break
    starts = [o for o, c in sorted(opens.items(), key=lambda kv: -kv[1]) if c >= 3 and not any(o in p or p in o for p in picks)][:2]
    if not picks and not starts:
        return ""
    parts = []
    if picks:
        parts.append("phrases: " + "; ".join(f'"{p}"' for p in picks))
    if starts:
        parts.append("paragraph openings: " + "; ".join(f'"{s}..."' for s in starts))
    return "[VARIETY NOTE from the app, for the narrator only: your recent replies keep reusing these (" + " | ".join(parts) + "). Say it differently this time: new wording, new sentence shapes.]"


# ---------------- 5b. sentences copied from earlier replies ----------------
_SENT = re.compile(r"[^.!?\u2026]+(?:[.!?\u2026]+[\"'\u201d\u2019*_)]*|$)\s*")
_TAG_LINE = re.compile(r"^\s*`?(?:!\[[^\]]*\]\([^)]*\)|\[\[[^\]]*\]\])`?\s*$")
_ASK = re.compile(r"^[\W_]*what (?:do|will|would) you (?:do|say)(?: next| now)?\s*\?[\W_]*$", re.IGNORECASE)
OPENING = 30          # words of a new reply that are held back until it is clear they are not a copy


_STATUS = re.compile(r"^\W*(?:[A-Z][\w' ]{0,22}:\s*\S.{0,40}|(?:[A-Z][\w' ]{0,22}:\s*[^:]{1,40}){3,})$")


def _is_story(ln: str) -> bool:
    """A line of narration or speech, as against a status line, a tag, a heading or a notice. ("You have choices now: go on, or..." is narration.)"""
    s = ln.strip()
    return bool(s) and not s.startswith(("[", "<", "#", "|")) and not re.fullmatch(r"`[^`]*`?", s) and not _TAG_LINE.match(ln) and not rules._NOTE.match(ln) and not _STATUS.match(s)


def _tale(text: str) -> str:
    """Only the narration and speech of a reply (or of the first part of one)."""
    out, fenced = [], False
    for ln in (text or "").split("\n"):
        if ln.strip().startswith("```"):
            fenced = not fenced
        elif not fenced and _is_story(ln):
            out.append(ln)
    return "\n".join(out)


def _runs(words: list[str], n: int) -> set[tuple]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def earlier_replies(story: dict, n: int = 12) -> list[str]:
    return [t["text"] for t in story.get("turns", []) if t["role"] == "assistant" and not t.get("quiet")][-n:]


def is_copy(start: str, earlier: list[str]) -> bool:
    """Does a reply begin by writing out an earlier one again? (Small models sometimes answer a move with a reply they already gave.)"""
    w = _words(_tale(start))
    if len(w) < 16:
        return False
    runs = _runs(w, 8)
    return any(len(runs & _runs(_words(_tale(e)), 8)) >= 0.5 * len(runs) for e in earlier)


def repeated_share(text: str, earlier: list[str]) -> float:
    """How much of a reply's narration (0 to 1) is made of 8-word runs an earlier reply already had."""
    runs = _runs(_words(_tale(text)), 8)
    old = set()
    for e in earlier:
        old |= _runs(_words(_tale(e)), 8)
    return len(runs & old) / len(runs) if runs else 0.0


def drop_repeats(text: str, earlier: list[str]) -> tuple[str, int]:
    """A reply without the sentences it took over from earlier replies (the same bit of scenery every time). Status lines, tags and short lines are left alone, and
    nothing is removed when little would be left. Taking them out also keeps them out of the story the model reads next, which is what makes it repeat them again.
    Returns (text, sentences removed)."""
    if not earlier or not text:
        return text, 0
    old = set()
    for e in earlier:
        old |= _runs(_words(_tale(e)), 5)
    gone, lines = 0, text.split("\n")
    out: list[str] = []
    fenced = False
    for ln in lines:
        if ln.strip().startswith("```"):
            fenced = not fenced
        if fenced or not _is_story(ln):
            out.append(ln)
            continue
        keep, cut = [], 0
        italic = re.fullmatch(r"(\s*)\*([^*\n]+)\*(\s*)", ln)          # a paragraph set in italics as a whole: its sentences are looked at without the asterisks
        for s in _SENT.findall(italic.group(2) if italic else ln):
            w = _words(s)
            runs = _runs(w, 5)
            whole = s.count('"') % 2 == 0 and s.count("\u201c") == s.count("\u201d") and s.count("*") % 2 == 0      # never half of a quote or of italics
            if len(w) >= 8 and whole and len(runs & old) >= 0.7 * len(runs):
                cut += 1
            else:
                keep.append(s)
        if not cut:
            out.append(ln)
            continue
        gone += cut
        rest = "".join(keep).strip()
        if rest and italic:
            rest = f"*{rest}*"
        if rest:
            out.append(rest)
        elif out:                                   # the whole paragraph went: its picture tag goes with it
            k = len(out) - 1
            while k >= 0 and not out[k].strip():
                k -= 1
            if k >= 0 and _TAG_LINE.match(out[k]) and ("portrait:" in out[k] or "[[" in out[k]):
                del out[k:]
    last = next((i for i in range(len(out) - 1, -1, -1) if out[i].strip() and not out[i].lstrip().startswith(("`", "["))), None)
    if last is not None and _ASK.match(out[last]) and any(_ASK.match(p) for e in earlier[-2:] for p in e.split("\n")):
        del out[last]                               # "What do you do?" under every reply
        gone += 1
    new = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    if not gone or len(_words(_tale(new))) < max(25, 0.4 * len(_words(_tale(text)))):
        return text, 0
    return new, gone


COPY_NOTE = ("[Your first try at this reply repeated an earlier reply almost word for word. The story has moved on since then: write a NEW reply to the player's move above, "
             "with new sentences, showing what happens now. Do not describe again what earlier replies already described.]")


# ---------------- 6. reply length ----------------
def _count(text: str) -> int:
    return sum(len(_words(p)) for p in _prose(text))


def length_note(story: dict) -> str:
    """A nudge when the last reply is far longer or shorter than the story's usual one (the median of its first replies); "" otherwise."""
    texts = [t["text"] for t in story.get("turns", []) if t["role"] == "assistant" and not t.get("quiet")]
    if len(texts) < 6:
        return ""
    usual = statistics.median(_count(t) for t in texts[:8])
    last = _count(texts[-1])
    if usual < 80 or not (last > usual * 1.5 or last < usual * 0.55):
        return ""
    r = lambda n: int(round(n / 50.0) * 50)
    return (f"[LENGTH NOTE from the app, for the narrator only: your last reply was about {r(last)} words; this story's replies usually run about {r(usual)}. "
            f"Aim for roughly {r(usual)} words this time, unless the scene truly needs otherwise.]")


# ---------------- 5. mood from words ----------------
MOOD_WORDS = {
    "smile": r"smil|grin|laugh|giggl|beam|chuckl|delight|cheer|bright",
    "surprise": r"gasp|startl|stun|widen|wide-eyed|blink|taken aback|shock|stare",
    "fear": r"afraid|tremb|flinch|pale|terrif|shak|frighten|panic|cower|dread",
    "sad": r"tear|cry|crying|sob|sigh|grief|mourn|hollow|quiet and low|downcast|sorrow",
    "angry": r"glare|snap|fury|furious|scowl|clench|growl|seeth|rage|anger|angry",
    "scorn": r"sneer|scoff|roll[s]? her eyes|roll[s]? his eyes|smirk|disdain|contempt|unimpressed",
    "shy": r"blush|fidget|look[s]? away|flush|stammer|bashful|embarrass|averts",
}


def guess_mood(text: str, name: str, available: list[str]) -> str:
    """The best of the character's own mood names for the sentences around their name in this reply, or ""."""
    if not available:
        return ""
    first = name.split()[0]
    sents = [s for s in re.split(r"(?<=[.!?])\s+", _plain(text).replace("*", "")) if re.search(rf"\b{re.escape(first)}\b", s, re.I)][-4:]
    if not sents:
        return ""
    score = {}
    for w, s in enumerate(sents, 1):                 # later sentences weigh more
        for mood, pat in MOOD_WORDS.items():
            score[mood] = score.get(mood, 0) + w * len(re.findall(pat, s, re.I))
    for mood, _ in sorted(score.items(), key=lambda kv: -kv[1]):
        if score[mood] <= 0:
            break
        hit = next((a for a in available if re.sub(r"\s*\d+$", "", a.lower()) == mood or a.lower().startswith(mood)), "")
        if hit:
            return hit
    return ""


def story_words(text: str) -> int:
    """Words of narration and speech in a reply, without tags and status lines."""
    return len(_words(_tale(text)))


_REPLY_HEAD = re.compile(r"^\s*(?:#{1,4}\s*|\*\*)?(?:the\s+)?narrator(?:['\u2019]s)?\s+(?:reply|response)\s*:?(?:\*\*)?\s*(?:\n+|$)", re.IGNORECASE)


def drop_heading(text: str) -> str:
    """The reply without a "# Narrator's reply" heading, which a small model sometimes takes over from the request."""
    return _REPLY_HEAD.sub("", text or "", count=1)


def quote_status(text: str, story: dict) -> str:
    """A status line printed bare ([MARKET] Night: 1 ...) gets its code quotes back when this story's status lines have had them."""
    tags = {m.group(1) for t in story.get("turns") or [] if t.get("role") == "assistant" for m in re.finditer(r"^`(\[[^\]\n/]{1,40}\]) [^`\n]+`\s*$", t.get("text", ""), re.M)}
    if not tags:
        return text
    return re.sub(r"^(\[[^\]\n/]{1,40}\]) ([^`\n]*\w: ?[^`\n]*?)[ \t]*$", lambda m: f"`{m.group(0).rstrip()}`" if m.group(1) in tags else m.group(0), text, flags=re.M)
