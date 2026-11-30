"""The character gallery's bulk actions: move, copy or delete several of one character's pictures at once.

A picture's place on the card is one of: moods (current), alts (earlier versions), outfit_pics, place_pics (key = place, or
"place@outfit"), extras. A move only changes those lists: the file and its address stay, so its video and saved prompt go with
it. Nothing is ever replaced (a taken name gets a number) and a delete goes to the picture bin."""
import re

from . import picturebin

NAME_OK = re.compile(r"[a-z0-9][a-z0-9 _-]{0,29}")


def locate(ch: dict) -> dict:
    """picture address -> (list, key, picture name) for every picture the character has. The first list that holds an address wins."""
    return {u: (slot["field"], slot["key"], slot["mood"]) for u, slot in picturebin.slots(ch).items()}


def destination(outfit: str, place: str) -> tuple[str, str]:
    """(list, key) for "this outfit and/or this place"; both empty = the usual pictures."""
    if place:
        return "place_pics", f"{place}@{outfit}" if outfit else place
    return ("outfit_pics", outfit) if outfit else ("moods", "")


def _label(where: str, key: str, name: str) -> str:
    name = name or "unnamed picture"
    if where == "alts":
        return f"{name} (earlier)"
    if where == "extras":
        return f"{name} (extra)"
    return f"{name} · {key.replace('@', ' · ')}" if key else name


def _clean(name: str) -> str:
    return " ".join((name or "").lower().split())


def check(found: tuple[str, str, str], action: str, dest: tuple[str, str], outfit: str, unclothed) -> str:
    """Why this picture cannot be moved or copied there ("" = it can)."""
    where, key, name = found
    name = _clean(name)
    if action == "move":
        if (where, key) == dest:
            return "it is already there"
        if where == "moods" and name == "normal 1":
            return "“normal 1” is the face every other picture is drawn from, so it stays where it is (you can copy it)"
    if not NAME_OK.fullmatch(name):
        return "it has no expression or action name yet (give it one under Extra pictures first)"
    if outfit and unclothed(name):
        return "that picture type shows the character without clothes, so it has no outfit versions"
    return ""


def _remove(ch: dict, url: str, found: tuple[str, str, str]) -> None:
    """Take one picture off the card. An earlier version takes the place of a current picture that leaves."""
    where, key, name = found
    if where == "moods":
        alts = (ch.get("alts") or {}).get(name)
        if alts:
            ch["moods"][name] = alts.pop(0)
            if not alts:
                ch["alts"].pop(name)
        else:
            ch["moods"].pop(name, None)
    elif where == "alts":
        lst = ch["alts"][name]
        lst.remove(url)
        if not lst:
            ch["alts"].pop(name)
    elif where == "extras":
        ch["extras"] = [x for x in ch["extras"] if x.get("url") != url]
    else:
        ch[where][key].pop(name, None)
        if not ch[where][key]:
            ch[where].pop(key)


def take_off(ch: dict, urls: list[str]) -> None:
    """Take several pictures off the card. Earlier versions go first, so one that was also picked is never promoted to "current" on the way.
    The cover choice is dropped when the picture it named is no longer the one picked as cover."""
    cover = ch.get("cover")
    cover_url = (ch.get("moods") or {}).get(cover) if cover else None
    order = {"alts": 0}
    for url in sorted(urls, key=lambda u: order.get(locate(ch)[u][0], 1)):
        _remove(ch, url, locate(ch)[url])      # looked up again each time: removing one can change where another sits
    if cover and (ch.get("moods") or {}).get(cover) != cover_url:
        ch.pop("cover", None)


def arrival_order(urls: list[str], found: dict) -> list[str]:
    """The order pictures arrive in, so a current picture keeps the plain name and extras and earlier versions get the numbers."""
    def key(u):
        where, _, name = found[u]
        number = re.search(r"(\d+)$", name)
        return (1 if where == "extras" else 2 if where == "alts" else 0, re.sub(r"\s*\d+$", "", name), int(number.group(1)) if number else 1)
    return sorted(urls, key=key)
