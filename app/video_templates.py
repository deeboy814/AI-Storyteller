"""Ready-made video prompts for the picture types tested with the img2vid workflow, one text file per type in data/video_templates/
(the file name is the type with hyphens: riding-cowgirl.txt). The app only replaces {{subject1}} with the pictured character's own
description from their card. No AI is called. Adults only: the card must state an adult age."""
import re

from . import store

DIR = store.DATA / "video_templates"
SLOT = "{{subject1}}"

_AGE_RES = (re.compile(r"^\s*(?:an?\s+)?(?:adult\s+)?(?:woman|man|female|male|girl|boy)?\s*,\s*(\d{1,3})\b(?!\s*['’\"])", re.IGNORECASE),      # "Woman, 22, ..."
            re.compile(r"\b(\d{1,3})[\s-]*(?:years?[\s-]*old|year[\s-]*old|y/?o)\b", re.IGNORECASE),
            re.compile(r"\bage[ds]?\s*:?\s*(\d{1,3})\b", re.IGNORECASE))
_ADULT_WORDS = re.compile(r"\badult\b|\b(?:early|mid|late)[\s-]+(?:twenties|thirties|forties|fifties|[2-5]0s)\b|\bin (?:her|his|their) (?:twenties|thirties|forties|fifties)\b", re.IGNORECASE)
_MINOR_WORDS = re.compile(r"\b(?:child|children|childlike|kid|loli\w*|shota\w*|school[\s-]?(?:girl|boy)|pre[\s-]?teen\w*|under[\s-]?age\w*|toddler|kindergart\w*|little (?:girl|boy)|"
                          r"(?:elementary|middle|high)[\s-]school(?:er| student| girl| boy))\b", re.IGNORECASE)


def _ages(ch: dict) -> list[int]:
    text = str(ch.get("appearance") or "")
    return [int(m.group(1)) for rx in _AGE_RES for m in rx.finditer(text)]


def is_minor(ch: dict) -> bool:
    """The card's description says this character is under 18."""
    text = " ".join(str(ch.get(k) or "") for k in ("appearance", "face", "tags", "tags_adult"))
    return any(a < 18 for a in _ages(ch)) or bool(_MINOR_WORDS.search(text))


def adult_age(ch: dict) -> str:
    """"22" or "adult" when the card's description states an adult age and nothing in it says otherwise, else ""."""
    if is_minor(ch):
        return ""
    ages = _ages(ch)
    if ages:
        return str(ages[0])
    return "adult" if _ADULT_WORDS.search(str(ch.get("appearance") or "")) else ""


def path_for(mood: str):
    return DIR / (re.sub(r"[^a-z0-9]+", "-", mood.lower()).strip("-") + ".txt")


def load(mood: str) -> str:
    """The template for a picture type, or "" (that type has not been tested with the new workflow)."""
    try:
        text = path_for(mood).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text if SLOT in text else ""


def subject_line(age: str, looks: str, style: str, sex: str = "female") -> str:
    who = "man" if sex == "male" else "woman"
    years = f"An adult {who} aged {age}" if age.isdigit() else f"An adult {who}"
    looks = re.sub(r"^\s*(?:an?\s+)?(?:adult\s+)?(?:woman|female|man|male)\b[^.]{0,40}?(?:\"|”|cm|\d)\s*\.\s*", "", looks.strip(), flags=re.IGNORECASE)      # "Woman, 22, 5'11"." is said by the opening words
    out = years + (f", illustrated in this style: {style.strip().rstrip('.')}" if style.strip() else "") + "."
    return out + (f" {looks.strip().rstrip('.')}." if looks.strip() else "")


def fill(template: str, line: str) -> str:
    return template.replace(SLOT, line)
