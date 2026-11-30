"""Character cards in the common format (SillyTavern, Chub and others): a JSON object, or a PNG picture with that object hidden inside it.

Formats: V1 (flat), V2 ("chara_card_v2") and V3 ("chara_card_v3"). In a PNG the JSON sits in a text chunk named "chara" (V2) or "ccv3" (V3), written
as base64 of UTF-8; "ccv3" wins when both are there.

A card comes from a stranger, so only its descriptive text is used (name, description, personality). Everything else is kept untouched so that exporting
loses nothing, and none of it (in particular "system_prompt" and "post_history_instructions", which are orders for another app) is ever sent to a model."""
import base64
import copy
import io
import json
import re
import struct
import zlib

PNG = b"\x89PNG\r\n\x1a\n"
MAX_FILE = 20 * 1024 * 1024       # the whole upload
MAX_JSON = 3 * 1024 * 1024        # the card's own data
MAX_PIXELS = 40_000_000
MAX_SIDE = 2048                   # a bigger card picture is scaled down
OURS = "ai_storyteller"           # our corner of data.extensions
TEXT_FIELDS = ("description", "personality", "scenario", "first_mes", "mes_example")
V2_DEFAULTS = {"name": "", "description": "", "personality": "", "scenario": "", "first_mes": "", "mes_example": "", "creator_notes": "", "system_prompt": "",
               "post_history_instructions": "", "alternate_greetings": [], "tags": [], "creator": "", "character_version": "", "extensions": {}}


class CardError(ValueError):
    """The file is not a card the app can read; the message is for the player."""


# ---------------- reading ----------------
def _chunks(data: bytes):
    pos = len(PNG)
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        if length > len(data) - pos - 12:
            raise CardError("That picture file is damaged.")
        yield kind, data[pos + 8:pos + 8 + length]
        if kind == b"IEND":
            return
        pos += 12 + length


def _text_chunks(data: bytes) -> dict[str, bytes]:
    out = {}
    for kind, body in _chunks(data):
        if kind == b"tEXt":
            key, _, value = body.partition(b"\x00")
        elif kind == b"iTXt":                   # a few tools use the international chunk; only the uncompressed form
            key, _, rest = body.partition(b"\x00")
            if len(rest) < 2 or rest[0] != 0:
                continue
            value = rest[2:].split(b"\x00", 2)[-1]
        else:
            continue
        name = key.decode("latin-1").lower()
        if name in ("chara", "ccv3"):
            out[name] = value
    return out


def _load_json(raw: bytes) -> dict:
    if len(raw) > MAX_JSON:
        raise CardError("The character data in that file is too big to be a normal card.")
    try:
        card = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError):
        raise CardError("That file's character data cannot be read.")
    if not isinstance(card, dict):
        raise CardError("That file is not a character card.")
    return card


def data_of(card: dict) -> dict:
    """The character's fields: inside "data" for V2 and V3, the card itself for V1."""
    if str(card.get("spec", "")).startswith("chara_card_v") and isinstance(card.get("data"), dict):
        return card["data"]
    return card


def _check(card: dict) -> dict:
    d = data_of(card)
    if not str(d.get("name") or "").strip() or not any(isinstance(d.get(k), str) for k in TEXT_FIELDS):
        raise CardError("That file is not a character card: it has no character name and description. (A lorebook or a story package is not a character card.)")
    return card


def read(data: bytes) -> tuple[dict, bytes | None]:
    """(card, picture or None) from an uploaded PNG or JSON file."""
    if not data:
        raise CardError("That file is empty.")
    if len(data) > MAX_FILE:
        raise CardError("That file is over 20 MB, too big for a character card.")
    if data.startswith(PNG):
        found = _text_chunks(data)
        raw = found.get("ccv3") or found.get("chara")
        if raw is None:
            raise CardError("That picture has no character card inside it. Download the card file itself (not a screenshot or a re-saved copy of its picture).")
        if len(raw) > MAX_JSON * 2:
            raise CardError("The character data in that file is too big to be a normal card.")
        try:
            decoded = base64.b64decode(raw, validate=False)
        except ValueError:
            raise CardError("That file's character data cannot be read.")
        return _check(_load_json(decoded)), clean_picture(data)
    if data[:2] == b"PK":
        raise CardError("That looks like a .charx or .zip file, which the app cannot read yet. Use the PNG or JSON form of the card.")
    if data[:1] not in (b"{", b"\xef", b" ", b"\n", b"\r", b"\t"):
        raise CardError("Use a character card as a PNG picture or a JSON file.")
    return _check(_load_json(data)), None


def clean_picture(data: bytes) -> bytes:
    """The picture alone, as a new PNG: nothing hidden in the old file comes along (no card data, no picture maker's prompt or workflow, no camera details)."""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > MAX_PIXELS:
                raise CardError("That picture is far too large.")
            im.load()
            out = im.convert("RGBA" if ("A" in im.getbands() or "transparency" in im.info) else "RGB")
        if max(out.size) > MAX_SIDE:
            out.thumbnail((MAX_SIDE, MAX_SIDE))
        clean = Image.new(out.mode, out.size)
        clean.paste(out)
        buf = io.BytesIO()
        clean.save(buf, "PNG")
        return buf.getvalue()
    except CardError:
        raise
    except Exception:
        raise CardError("That picture cannot be read.")


# ---------------- card -> the app's character ----------------
def macros(text: str, name: str) -> str:
    """Card placeholders in the app's terms: {{char}} / <BOT> become the name, {{user}} / <USER> stay as {{user}} (the app fills it with your character's name)."""
    t = re.sub(r"\{\{\s*(?://|comment\s*:|hidden_key\s*:)(?:[^{}]|\{\{[^{}]*\}\})*\}\}", "", str(text or ""))
    t = re.sub(r"\{\{\s*char\s*\}\}|<\s*(?:bot|char)\s*>", lambda m: name, t, flags=re.IGNORECASE)
    t = re.sub(r"\{\{\s*user\s*\}\}|<\s*user\s*>", "{{user}}", t, flags=re.IGNORECASE)
    return t.replace("\r\n", "\n").strip()


_LOOKS = re.compile(r"(?im)^[^\w\n]*(?:physical[ \t]+)?(?:appearance|looks|physical description)[\"'\]\*_]*[ \t]*[:=][ \t]*(.*)$")      # [ \t]: never swallows the next line


def find_looks(description: str) -> str:
    """A card has no separate "how they look" box. Take its Appearance section when it has a clearly marked one; otherwise nothing (no guessing)."""
    wpp = re.search(r"(?is)\bappearance\s*\(([^()]{3,900})\)", description or "")        # the W++ list style: Appearance("tall" + "red hair")
    if wpp:
        return ", ".join(x for x in re.findall(r"\"([^\"]+)\"", wpp.group(1)))[:800]
    m = _LOOKS.search(description or "")
    if not m:
        return ""
    parts = [m.group(1).strip(" \t*_")]
    if not parts[0]:
        for line in description[m.end():].lstrip("\n").split("\n"):
            if not line.strip() or re.match(r"^[\W_]*[A-Z][A-Za-z ]{2,30}[\"'\]\*_]*\s*:\s*$|^(?:personality|background|likes|dislikes|history|backstory|speech|occupation|relationships?)\b", line.strip(), re.IGNORECASE):
                break
            parts.append(line.strip(" -*•\t"))
    return " ".join(p for p in parts if p).strip(" []\"*")[:800]


def to_character(card: dict) -> dict:
    """The fields the app uses: name, appearance, face, personality, bio."""
    d = data_of(card)
    name = " ".join(str(d.get("name") or "").split())[:60]
    nick = " ".join(str(d.get("nickname") or "").split())[:60] or name
    text = lambda k: macros(d.get(k), nick) if isinstance(d.get(k), str) else ""
    out = {"name": name, "appearance": "", "face": "", "personality": text("personality")[:4000], "bio": text("description")[:30000]}
    ext = (d.get("extensions") or {}) if isinstance(d.get("extensions"), dict) else {}
    mine = ext.get(OURS)
    if isinstance(mine, dict) and mine.get("description") == d.get("description"):      # our own export, not edited elsewhere: put the boxes back exactly
        for k in ("appearance", "face", "bio"):
            if isinstance(mine.get(k), str):
                out[k] = mine[k][:30000]
    else:
        out["appearance"] = find_looks(out["bio"])
    return out


def notes(card: dict, fields: dict, has_picture: bool) -> list[str]:
    """What the player should know after an import, in plain words."""
    d = data_of(card)
    out = []
    if not fields["appearance"]:
        out.append("The card has no clearly marked appearance section, so “How they look” is empty. Write it before drawing new pictures of them (the card's text is in Bio).")
    else:
        out.append("“How they look” was filled from the card's appearance section; check it.")
    if not has_picture:
        out.append("This file has no picture. You can upload or draw one.")
    unused = []
    if str(d.get("first_mes") or "").strip():
        unused.append("a greeting" + (f" and {len(d['alternate_greetings'])} other greetings" if d.get("alternate_greetings") else ""))
    for key, what in (("scenario", "a scenario"), ("mes_example", "example dialogue"), ("creator_notes", "the maker's notes")):
        if str(d.get(key) or "").strip():
            unused.append(what)
    book = d.get("character_book")
    if isinstance(book, dict) and book.get("entries"):
        unused.append(f"a lorebook ({len(book['entries'])} entries)")
    if str(d.get("system_prompt") or "").strip() or str(d.get("post_history_instructions") or "").strip():
        unused.append("instructions written for another app (never sent to your narrator)")
    if unused:
        out.append("Kept with the character but not used by this app: " + ", ".join(unused) + ". They are written back out if you export the card.")
    if re.search(r"\{\{(?!user\}\})[^{}]+\}\}", fields["bio"] + fields["personality"]):
        out.append("Some {{…}} codes from other apps are still in the text; edit them out if they look odd.")
    return out


# ---------------- the app's character -> card ----------------
def build(ch: dict, original: dict | None = None, imported: dict | None = None) -> tuple[dict, dict | None]:
    """(V2 card, V3 card or None). `original` is the card the character came from, `imported` the fields it gave then: text you have not changed is written
    back exactly as it was, and every field the app does not use is kept."""
    original = original if isinstance(original, dict) else {}
    old = data_of(original) if original else {}
    data = {**copy.deepcopy(V2_DEFAULTS), **copy.deepcopy(old)}
    for key in ("spec", "spec_version", "data"):
        data.pop(key, None)
    imported = imported or {}
    now = {k: str(ch.get(k) or "").strip() for k in ("name", "appearance", "face", "personality", "bio")}
    same = lambda *keys: bool(old) and all(now[k] == str(imported.get(k) or "").strip() for k in keys)
    data["name"] = old["name"] if same("name") else now["name"]
    if not same("bio", "appearance"):
        parts = []
        if now["appearance"] and now["appearance"].lower() not in now["bio"].lower():
            parts.append(f"Appearance: {now['appearance']}")
        parts.append(now["bio"])
        data["description"] = "\n\n".join(p for p in parts if p)
    if not same("personality"):
        data["personality"] = now["personality"]
    ext = data.get("extensions") if isinstance(data.get("extensions"), dict) else {}
    data["extensions"] = {**ext, OURS: {"appearance": now["appearance"], "face": now["face"], "bio": now["bio"], "description": data["description"]}}
    extra = {k: v for k, v in original.items() if k not in ("spec", "spec_version", "data")} if original and old is not original else {}
    v2 = {**extra, "spec": "chara_card_v2", "spec_version": "2.0", "data": data}
    v3 = None
    if original.get("spec") == "chara_card_v3":
        v3 = {**extra, "spec": "chara_card_v3", "spec_version": str(original.get("spec_version") or "3.0"), "data": {**copy.deepcopy(data), "group_only_greetings": data.get("group_only_greetings") or []}}
    return v2, v3


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


def to_png(picture: bytes, v2: dict, v3: dict | None = None) -> bytes:
    """A card picture: the character's picture, cleaned, with the card written inside it."""
    base = clean_picture(picture)
    end = base.rindex(b"IEND") - 4
    add = b""
    for name, card in (("chara", v2), ("ccv3", v3)):
        if card is not None:
            add += _chunk(b"tEXt", name.encode() + b"\x00" + base64.b64encode(json.dumps(card, ensure_ascii=False).encode("utf-8")))
    return base[:end] + add + base[end:]
