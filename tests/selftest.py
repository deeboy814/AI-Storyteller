"""One-button self-test: run tests/run-tests.sh (Linux/Mac) or tests\\run-tests.bat (Windows).

It never touches your stories or settings and never calls an AI or a picture service:
  * it works in a new, empty temporary data folder that is deleted afterwards;
  * the narrator, the helper AI and the picture maker are pretend ones inside this file;
  * any network connection other than the test's own is refused, and starting other programs is refused.

What it checks: the code loads, every address the pages call exists on the server, saving, story turns, pictures and the picture bin,
backups, the world clock, the picture draw sets, the "this is fine" story warnings, and that story packages carry no hidden data in pictures or videos.
"""
import asyncio
import io
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import traceback
import warnings
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = pathlib.Path(tempfile.mkdtemp(prefix="storyteller-selftest-")).resolve()
os.environ["STORYTELLER_DATA"] = str(DATA / "data")
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
warnings.filterwarnings("ignore")

# ---- safety locks, in place before any app code runs ----
_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex
_SERVICES = {8000, 8188, 11434}          # the app itself, ComfyUI, Ollama: real programs that may be running on this computer


def _allowed(sock, address):
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return True
    host, port = str(address[0]), address[1]
    return (host.startswith("127.") or host == "::1") and port not in _SERVICES      # Windows needs loopback for its own internals


def _safe_connect(self, address):
    if not _allowed(self, address):
        raise OSError(f"self-test: network connection to {address} refused")
    return _connect(self, address)


def _safe_connect_ex(self, address):
    return _connect_ex(self, address) if _allowed(self, address) else 111


def _no_programs(*a, **k):
    raise OSError("self-test: starting other programs is refused")


from app import store                                                    # noqa: E402  (after the data folder is chosen)

if not str(pathlib.Path(store.DATA).resolve()).startswith(str(DATA)):
    sys.exit("Self-test stopped: the app did not use the temporary data folder, so nothing was run.")

from app import backup, beats, clock, images, main, providers, rules, tracker # noqa: E402
from fastapi.testclient import TestClient                                # noqa: E402
from PIL import Image, ImageOps                                          # noqa: E402

socket.socket.connect, socket.socket.connect_ex = _safe_connect, _safe_connect_ex
subprocess.Popen.__init__ = _no_programs

# ---- pretend AI and picture maker ----
SENT: list = []                 # what the pretend narrator was given
ASKED: list = []                # (system text, messages, reply limit) of each narrator request
REPLY = ["The door creaks open."]
DRAWN: list = []                # every pretend picture asked for
HELPER = ["[]"]


async def fake_stream(prov, model, system, messages, **kw):
    ASKED.append((providers.system_text(system), [dict(m) for m in messages], kw.get("max_tokens")))
    SENT.append([dict(m) for m in messages])
    yield REPLY[0]


async def fake_complete(prov, model, system, messages, **kw):
    SENT.append([dict(m) for m in messages])
    return HELPER[0]


async def fake_generate(prov, prompt, negative="", shape=None, refs=None, *a, **k):
    face = prov.get("_face_ref")
    if face:
        face["used"] = True
    DRAWN.append({"prompt": prompt, "face": face})
    out = io.BytesIO()
    n = len(DRAWN)
    Image.new("RGB", (240, 360), (n * 47 % 255, n * 91 % 255, 150)).save(out, "PNG")
    return out.getvalue(), "png"


providers.stream_chat, providers.complete, images.generate = fake_stream, fake_complete, fake_generate

cfg = store.load_config()
cfg["providers"] = [{"id": "fake", "type": "openai", "name": "Pretend", "base_url": "http://127.0.0.1:9/v1", "api_key": ""}]
cfg["active"] = {"provider": "fake", "model": "m"}
cfg["rt_text"] = cfg["rt_comfy"] = False
comfy = next(p for p in cfg["image_providers"] if p["type"] == "comfyui")
comfy.update(base_url="http://127.0.0.1:9", model="anima-example_v1.safetensors", prompt_style="tags", prompt_style_model="anima-example_v1.safetensors", anima_ref=True)
cfg["image_active"] = comfy["id"]
store.save_config(cfg)

client = TestClient(main.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))

# ---- little helpers ----
RESULTS: list = []              # (group, name, passed, detail)
GROUP = [""]


def check(name, passed, detail=""):
    RESULTS.append((GROUP[0], name, bool(passed), "" if passed else str(detail)[:400]))


def call(method, url, **kw):
    r = client.request(method, url, **kw)
    if r.status_code >= 400:
        raise AssertionError(f"{method} {url} -> {r.status_code} {r.text[:300]}")
    return r.json() if "json" in r.headers.get("content-type", "") else r


def story(sid):
    return store.load_story(sid)


def file_of(url):
    return main._portrait_file(url)


def png(colour=(120, 90, 70)):
    out = io.BytesIO()
    Image.new("RGB", (240, 360), colour).save(out, "PNG")
    return out.getvalue()


def new_story(title="Self-test", prompt="A quiet keep. Mara guards the gate."):
    return call("POST", "/api/stories", json={"title": title, "base_prompt": prompt})["id"]


def with_cast(sid):
    """Two made-up characters; Mara has a usual picture."""
    folder = store.PORTRAITS / sid / "chars" / "mara"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "normal-1.png").write_bytes(png())
    s = story(sid)
    s["cast"] = [{"name": "Mara", "slug": "mara", "appearance": "adult woman, 30, long black hair, green eyes", "bio": "", "events": [],
                  "moods": {"normal 1": f"/portraits/{sid}/chars/mara/normal-1.png"}},
                 {"name": "Devin", "slug": "devin", "appearance": "adult man, 35", "bio": "", "events": [], "moods": {}}]
    store.save_story(s)


def move(sid, text, **extra):
    r = client.post(f"/api/stories/{sid}/turn", json={"text": text, "provider": "fake", "model": "m", **extra})
    if r.status_code >= 400 or '"t": "error"' in r.text or '"t":"error"' in r.text:
        raise AssertionError(f"the pretend turn failed: {r.text[-400:]}")
    return story(sid)


# ---------------- the checks ----------------
def test_code():
    bad = []
    for path in sorted((ROOT / "app").glob("*.py")):
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except SyntaxError as e:
            bad.append(f"{path.name} line {e.lineno}: {e.msg}")
    check("every program file can be read by Python", not bad, bad)
    page = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    missing = [src for src in re.findall(r'(?:src|href)="/static/([^"?]+)', page) if not (ROOT / "static" / src).is_file()]
    check("every file the page loads is there", not missing, missing)


def _route_matches(page_parts, route_parts):
    if route_parts and route_parts[-1].endswith(":path}"):
        return len(page_parts) >= len(route_parts) and _route_matches(page_parts[:len(route_parts) - 1], route_parts[:-1])
    if len(page_parts) != len(route_parts):
        return False
    for mine, theirs in zip(page_parts, route_parts):
        if theirs.startswith("{") or mine == "\0":
            continue
        if "\0" in mine:                              # "ok${query}": the fixed start must match
            if not theirs.startswith(mine.split("\0")[0]):
                return False
        elif mine != theirs:
            return False
    return True


def test_page_calls():
    """Every address the pages ask for should exist on the server (catches a renamed or removed route)."""
    routes = [r.path.strip("/").split("/") for r in main.app.routes if getattr(r, "path", "").startswith("/api/")]
    calls = {}
    for path in sorted((ROOT / "static").glob("*.js")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"""(?:\bapi\(\s*|fetch\(\s*)([`"'])((?:\$\{(?:[^{}]|\{[^{}]*\})*\}|(?!\1).)*)\1""", text):
            raw = m.group(2)
            if m.group(0).startswith("fetch") and not raw.startswith("/api/"):
                continue
            if raw.endswith("/") and text[m.end():].lstrip().startswith("+"):
                raw += "${added}"                      # "/voice/" + name
            url = re.sub(r"\$\{(?:[^{}]|\{[^{}]*\})*\}", "\0", raw).split("?")[0]
            url = url if url.startswith("/api/") else "/api" + url
            calls.setdefault(url.rstrip("/"), path.name)
    unknown = [f"{where}: {u.replace(chr(0), '…')}" for u, where in calls.items() if not any(_route_matches(u.strip("/").split("/"), r) for r in routes)]
    check(f"all {len(calls)} server addresses used by the pages exist", len(calls) > 100 and not unknown, unknown or f"only {len(calls)} found")


def test_saving():
    sid = new_story()
    check("a new story is saved and can be opened again", call("GET", f"/api/stories/{sid}")["title"] == "Self-test")
    with_cast(sid)
    s = story(sid)
    s["cast"][0].update(outfits={"cloak": "a grey cloak"}, outfit="cloak", extras=[{"url": "/portraits/x.png", "label": "spare"}],
                        pic_meta={s["cast"][0]["moods"]["normal 1"]: {"prompt": "kept words"}}, face_crop=0.5)
    store.save_story(s)
    card = story(sid)["cast"]
    call("PUT", f"/api/stories/{sid}/cast", json={"cast": [{**c, "bio": "Guards the gate."} for c in card]})
    after = story(sid)["cast"][0]
    check("saving a character card keeps their pictures, outfits and saved prompts",
          after["bio"] == "Guards the gate." and all(after.get(k) == card[0].get(k) for k in ("moods", "outfits", "outfit", "extras", "pic_meta", "face_crop")), after)
    call("DELETE", f"/api/stories/{sid}")
    check("a deleted story is gone", client.get(f"/api/stories/{sid}").status_code == 404)


def test_turns():
    sid = new_story()
    s = move(sid, "I open the gate.")
    check("a story turn saves the move and the reply", [t["role"] for t in s["turns"]] == ["user", "assistant"] and "creaks" in s["turns"][1]["text"], s["turns"])
    call("POST", f"/api/stories/{sid}/undo")
    check("Undo takes the exchange away", story(sid)["turns"] == [])
    call("POST", f"/api/stories/{sid}/redo")
    check("Redo brings it back", len(story(sid)["turns"]) == 2)
    call("POST", f"/api/stories/{sid}/retry", json={})
    REPLY[0] = "The gate stays shut."
    s = move(sid, "I open the gate.")
    check("Retry keeps the earlier reply as another attempt", len(s["turns"]) == 2 and len(s["turns"][1].get("attempts") or []) == 1, s["turns"][-1])
    REPLY[0] = "The door creaks open."
    call("PUT", f"/api/stories/{sid}/turns/0", json={"text": "I push the gate."})
    check("a move can be edited", story(sid)["turns"][0]["text"] == "I push the gate.")
    b = call("POST", f"/api/stories/{sid}/branch", json={"upto": 0, "title": "Branch"})
    check("branching makes a separate copy", b["story"]["id"] != sid and b["story"]["turns"] == [] and len(story(sid)["turns"]) == 2)
    s = move(sid, "Wait for me", frame="say")
    check("Say: saved as typed, sent to the narrator as speech", s["turns"][-2]["text"] == "Wait for me" and s["turns"][-2].get("frame") == "say" and '"Wait for me"' in SENT[-1][-1]["content"], SENT[-1][-1]["content"][:200])
    s = move(sid, "I sit down.")
    check("with Do / Say / Story off a move is sent as typed", "[Player's move" not in SENT[-1][-1]["content"] and "frame" not in s["turns"][-2])


def test_pictures():
    sid = new_story()
    with_cast(sid)
    base = f"/api/stories/{sid}/cast/mara"
    call("POST", base + "/generate", json={"mood": "smile"})
    first = story(sid)["cast"][0]["moods"]["smile"]
    check("a drawn picture is saved on the card and on disk", file_of(first) is not None)
    r = client.post(base + "/generate", json={"mood": "smile"})
    ch = story(sid)["cast"][0]
    second = ch["moods"]["smile"]
    check("drawing it again keeps the old one as an earlier version", second != first and first in (ch.get("alts") or {}).get("smile", []) and file_of(first) is not None, ch)
    check("the app offers to compare the two", "x-picture-replaced" in r.headers, dict(r.headers))
    call("POST", base + "/compare", json={"field": "moods", "mood": "smile", "old": first, "new": second, "keep": "old"})
    check("Keep old puts the old picture back", story(sid)["cast"][0]["moods"]["smile"] == first)
    call("DELETE", base + "/mood/smile")
    items = call("GET", f"/api/stories/{sid}/picture-bin")
    items = items["items"] if isinstance(items, dict) else items
    def on_card(url):
        return url in json.dumps({k: story(sid)["cast"][0].get(k) for k in ("moods", "alts")})
    check("a deleted picture leaves the card and goes to the picture bin", not on_card(first) and len(items) >= 1 and file_of(first) is None, (story(sid)["cast"][0], items))
    call("POST", f"/api/stories/{sid}/picture-bin/restore", json={"ids": [i["id"] for i in items]})
    check("restoring from the bin brings that picture back, with its file", on_card(first) and file_of(first) is not None, story(sid)["cast"][0])
    call("POST", base + "/generate", json={"mood": "angry"})
    angry = story(sid)["cast"][0]["moods"]["angry"]
    call("PUT", base + "/outfits", json={"outfits": {"cloak": "a grey cloak"}, "outfit": ""})
    call("POST", base + "/pictures-bulk", json={"action": "move", "urls": [angry], "outfit": "cloak"})
    ch = story(sid)["cast"][0]
    check("the gallery can move a picture into an outfit", "angry" not in ch["moods"] and (ch.get("outfit_pics") or {}).get("cloak", {}).get("angry") == angry, ch)
    rows = call("GET", base + "/chart-rows")
    check("the missing-picture chart loads", rows.get("sets"), rows)
    s = story(sid)
    s["turns"] = [{"role": "user", "text": "look"}, {"role": "assistant", "text": "Mara sits on a bench."}]
    store.save_story(s)
    s = call("POST", f"/api/stories/{sid}/illustrate", json={"turn": 1, "scene": "Mara sits on a bench in a cloak."})
    pic = s["turns"][1]["images"][-1]
    check("a scene picture is drawn and saved with its reply", pic.get("url"), pic)
    check("same face: used for a scene with one character", DRAWN[-1]["face"] is not None and pic.get("face_ref") == "head", pic)
    call("POST", f"/api/stories/{sid}/illustrate", json={"turn": 1, "scene": "Mara and Devin talk at the gate."})
    check("same face: not used for two characters", DRAWN[-1]["face"] is None)
    s = story(sid)
    s["nsfw"] = True
    s["art"] = {**s["art"], "scene_nsfw_auto": False}
    store.save_story(s)
    call("POST", f"/api/stories/{sid}/illustrate", json={"turn": 1, "scene": "Mara stands nude by the window."})
    check("same face: not used for an undressed picture, even with the adult switch off", DRAWN[-1]["face"] is None)
    call("DELETE", f"/api/stories/{sid}/images?url={pic['url']}")
    check("a scene picture can be deleted", pic["url"] not in json.dumps(story(sid)["turns"]))


def test_backups():
    sid = new_story("Backup me")
    with_cast(sid)
    url = story(sid)["cast"][0]["moods"]["normal 1"]
    original = file_of(url).read_bytes()
    made = call("POST", "/api/backup/now")
    name = made.get("name") or made.get("file") or ""
    if not name:
        saved = call("GET", "/api/backup/status")
        name = sorted(x["name"] for x in (saved.get("backups") or saved.get("saved") or made.get("backups") or []))[-1]
    check("a backup can be made", name, made)
    checked = call("GET", f"/api/backup/saved/{name}/check")
    check("the backup passes its own check", checked.get("problem") == "", checked)
    z = client.get(f"/api/backup/saved/{name}/download")
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist() if z.status_code == 200 else []
    check("the backup downloads as a zip holding the story and its picture", any(sid in n and n.endswith(".json") for n in names) and any(n.endswith("normal-1.png") for n in names), (z.status_code, names[:8]))
    file_of(url).unlink()
    call("DELETE", f"/api/stories/{sid}")
    call("POST", f"/api/backup/saved/{name}/restore")
    back = file_of(url)
    check("restoring brings back the deleted story and its picture", client.get(f"/api/stories/{sid}").status_code == 200 and back is not None and back.read_bytes() == original)


def test_clock():
    for text, want in (("Time: 08:40", "08:40"), ('Day 2|7:10 PM→7:25 PM|"Quay"', "19:25"), ("Be there by 21:45 on Thursday.", None)):
        got = clock.printed_time(text)
        check(f"the clock reads {text!r} as {want}", (None if got is None else clock.fmt(got)) == want, got)
    s = {"clock": {"mode": "on", "start": "08:00", "minutes": 30}, "base_prompt": "", "tracker": {},
         "turns": [{"role": "user", "text": "a"}, {"role": "assistant", "text": "Time: 17:40"}]}
    check("a story already under way keeps its own time", clock.fmt(clock.current(s)) == "17:40", clock.current(s))


def test_draw_sets():
    cfg = store.load_config()
    cfg["mood_looks"] = {"elsewhere": "kept words"}
    store.save_config(cfg)
    r = call("PUT", "/api/mood-sets", json={"basic": "normal 1\n  Blushing : red cheeks, hand over mouth\n\nsmile 2", "extended": "wink: one eye closed"})
    cfg = store.load_config()
    check("draw sets save one picture type per line", cfg["mood_sets"]["basic"] == ["normal 1", "blushing", "smile 2"] and cfg["mood_sets"]["extended"] == ["wink"], cfg["mood_sets"])
    check("words after ':' are remembered, other saved words stay", cfg["mood_looks"] == {"elsewhere": "kept words", "blushing": "red cheeks, hand over mouth", "wink": "one eye closed"}, cfg["mood_looks"])
    check("the other picture sets are left alone", "action" in cfg["mood_sets"], list(cfg["mood_sets"]))
    check("the window gets the same lines back", call("GET", "/api/mood-sets") == r and "blushing: red cheeks, hand over mouth" in r["basic"], r)
    call("PUT", "/api/mood-sets", json={"basic": "blushing", "extended": ""})
    check("removing the words or a line forgets them", store.load_config()["mood_looks"] == {"elsewhere": "kept words"}, store.load_config()["mood_looks"])
    call("PUT", "/api/config", json=call("GET", "/api/config"))          # what the Settings page does
    check("saving the Settings page afterwards keeps the draw sets", store.load_config()["mood_sets"]["basic"] == ["blushing"], store.load_config()["mood_sets"])


def test_warnings():
    sid = new_story()
    with_cast(sid)
    s = story(sid)
    s["tracker"] = {"chars": {"Mara": {"status": "Dead"}, "Devin": {"status": "dead"}}}
    s["turns"] = [{"role": "user", "text": "go"}, {"role": "assistant", "ts": 111.0, "text": "[[Mara/smile]]\n\"Back again.\"\n[[Devin/angry]]\n\"Me too.\""}]
    first = rules.check(s, 1)
    check("a dead character who speaks is reported", len(first) == 1 and first[0].startswith("Mara"), first)
    s["turns"][1]["check"] = {"issues": list(first), "code_issues": list(first)}
    store.save_story(s)
    after = call("POST", f"/api/stories/{sid}/checks/ok", json={"text": first[0]})
    check("'This is fine' takes the warning off the reply", after["turns"][1]["check"]["issues"] == [] and len(after["check_ok"]) == 1, after["turns"][1]["check"])
    again = rules.check(story(sid), 1)
    check("accepting one character's warning does not hide another's", len(again) == 1 and again[0].startswith("Devin"), again)
    s = story(sid)
    s["turns"][1]["text"] = "[[Mara/angry]]\n\"Still here.\""
    check("the accepted warning stays quiet with a different mood", rules.check(s, 1) == [], rules.check(s, 1))
    back = call("DELETE", f"/api/stories/{sid}/checks/ok", params={"key": after["check_ok"][0]["key"]})
    check("Undo / Warn again puts the warning back", back["check_ok"] == [] and back["turns"][1]["check"]["issues"] == first, back["turns"][1]["check"])
    same = rules.ok_key("Day went backwards (3 to 2).") == rules.ok_key("Day went backwards (11 to 4).")
    different = rules.ok_key("Day went backwards (3 to 2).") != rules.ok_key("Level went down (3 to 2).")
    check("changing numbers count as the same warning, another label does not", same and different)
    call("POST", f"/api/stories/{sid}/checks/ok", json={"text": "The quest notice is missing."})
    s = story(sid)
    s["turns"][1]["ts"] = 222.0
    s["rule_check"] = True
    store.save_story(s)
    HELPER[0] = json.dumps({"issues": ["The quest notice is missing.", "The status line is doubled."]})
    asyncio.run(main._rule_check(sid, 1, 222.0))
    HELPER[0] = "[]"
    got = story(sid)["turns"][1].get("check", {}).get("issues", [])
    check("the AI rule check is told what was accepted and does not repeat it", "The quest notice is missing." not in got and "The status line is doubled." in got
          and "THE PLAYER HAS SAID THESE ARE FINE" in SENT[-1][-1]["content"], got)


def test_local_models():
    """Ollama cuts an overfull request without saying so, so the app must make every narrator request fit, with room for the reply."""
    cfg = store.load_config()
    saved = json.loads(json.dumps(cfg))
    cfg["providers"] = cfg["providers"] + [{"id": "local", "type": "ollama", "name": "Pretend Ollama", "base_url": "http://127.0.0.1:9", "api_key": ""}]
    cfg.update(num_ctx=8192, max_tokens=4096, local_mode=False, turn_digests=False, summarize_when=60, keep_recent=6)      # the ordinary summarising stays out of these checks
    store.save_config(cfg)
    off = ["qwen3:14b", "qwen3.5:9b", "qwq:32b", "deepseek-r1:14b", "deepseek-v3.1:671b", "gemma4:26b", "gemma4:e4b", "magistral:24b", "phi4-reasoning:14b",
           "phi4-mini-reasoning", "cogito:14b", "granite3.3:8b", "granite4:tiny-h", "exaone-deep:7.8b", "glm-4.6", "smollm3", "olmo-3:7b-think",
           "hf.co/someone/Gemma-4-Story-26B-GGUF:Q4_K_M", "hf.co/someone/Qwen3-14B-GGUF:Q4_K_M", "hf.co/someone/DeepSeek-R1-Distill-Qwen-14B-GGUF:Q4_K_M",
           "hf.co/someone/Some-Model-12B-Thinking-GGUF:Q4_K_M"]
    on = ["gemma3:4b", "gemma2:9b", "mistral-small3.2:24b", "mistral-nemo", "llama3.1:8b", "qwen2.5:14b", "phi4:14b", "granite3.1-dense:8b",
          "deepseek-coder-v2", "hf.co/someone/gemma-3-12b-GGUF:Q4_K_M", "hf.co/someone/Mistral-Story-24B-GGUF:Q3_K_L"]
    check("thinking is switched off for the common local thinking models, and left alone for others",
          all(map(providers.thinks_first, off)) and not any(map(providers.thinks_first, on)), [m for m in off + on if providers.thinks_first(m) != (m in off)])
    check("a model Ollama says can think has it switched off even with an unknown name; gpt-oss gets its lowest setting",
          providers.think_off("my-model", True) is False and providers.think_off("my-model") is None and providers.think_off("gpt-oss:20b") == "low", None)

    def long_story(reply_words, exchanges=14, rules_words=200):
        sid = new_story("Window", "FIRST-RULE: the keep is quiet. " + "Rule text here. " * (rules_words // 3) + " LAST-RULE.")
        s = story(sid)
        s["turns"] = [x for n in range(exchanges) for x in ({"role": "user", "text": f"Move number {n}. " + "I look around. " * 20},
                                                             {"role": "assistant", "text": f"Reply number {n}. " + "word " * reply_words})]
        store.save_story(s)
        return sid

    def play(sid, prov="local", **extra):
        before = len(ASKED)
        r = client.post(f"/api/stories/{sid}/turn", json={"text": "NEWEST-MOVE: I knock.", "provider": prov, "model": "m", **extra})
        if len(ASKED) == before:
            return r.text, None
        return r.text, ASKED[before]

    def total(asked):
        system, messages, limit = asked
        return main._est_tokens(system) + main.OLLAMA_OVERHEAD + sum(main._est_tokens(m["content"]) + 6 for m in messages) + limit

    for local_mode in (False, True):
        c = store.load_config()
        c["local_mode"] = local_mode
        store.save_config(c)
        word = "on" if local_mode else "off"
        sid = long_story(500)
        out, asked = play(sid, note="make it darker")
        if asked is None:
            check(f"local mode {word}: the turn is sent", False, out[-300:])
            continue
        system, messages, limit = asked
        everything = system + "".join(m["content"] for m in messages)
        check(f"local mode {word}: request plus reply limit fit in the window", total(asked) <= 8192, (total(asked), limit))
        check(f"local mode {word}: the whole story prompt and the newest move are kept", all(x in everything for x in ("FIRST-RULE", "LAST-RULE", "NEWEST-MOVE", "make it darker")), everything[:200])
        gone_to = "sent shortened" in out if not local_mode else story(sid).get("summary_upto", 0) > 0 or "sent shortened" in out
        check(f"local mode {word}: the oldest history makes way ({'summarised first or ' if local_mode else ''}shortened with a notice), the newest reply stays",
              "Reply number 0." not in everything and "Reply number 13." in everything and gone_to, (story(sid).get("summary_upto"), out[-200:]))
        check(f"local mode {word}: the reply keeps real room, within the reply setting", 1500 <= limit <= 4096, limit)
    c = store.load_config()
    c["local_mode"] = False
    store.save_config(c)

    short, longer = story(long_story(60, 8)), story(long_story(900, 8))
    a, b = main._reply_reserve(short, 16384, 4096), main._reply_reserve(longer, 16384, 4096)
    check("more room is set aside for a story with long replies than for one with short replies", 1500 <= a < b <= 4096, (a, b))

    sid = long_story(50, 3, rules_words=9000)
    turns_before = len(story(sid)["turns"])
    out, asked = play(sid)
    check("a story prompt that cannot fit is not sent at all", asked is None and "Nothing was sent" in out and "Context size" in out, out[-400:])
    check("nothing is saved when it is not sent", len(story(sid)["turns"]) == turns_before, len(story(sid)["turns"]))
    r = client.post(f"/api/stories/{sid}/compare", json={"text": "I knock.", "a": {"provider": "local", "model": "m"}, "b": {"provider": "fake", "model": "m"}}).json()
    check("Compare two AIs explains it for the local one and still runs the other", "Nothing was sent" in r["a"].get("error", "") and r["b"].get("reply"), r)

    sid = long_story(500)
    s = story(sid)
    s.update(player_name=None, avatar={})
    store.save_story(s)
    c = store.load_config()
    c["local_mode"] = True
    store.save_config(c)
    out, asked = play(sid)
    check("local mode works for a story with no player name saved", asked is not None, out[-300:])
    c["local_mode"] = False
    store.save_config(c)
    sid = long_story(500)
    out, asked = play(sid, prov="fake")
    check("other services are left alone: whole history, full reply setting", "Reply number 0." in "".join(m["content"] for m in asked[1]) and asked[2] == 4096, (asked[2], len(asked[1])))
    check("text in other scripts and emoji counts as bigger", main._est_tokens("語" * 320) > 2 * main._est_tokens("a" * 320))

    folded = []
    real = main._summarize_append

    async def spy(*a, **k):
        folded.append(1)
        return False
    main._summarize_append = spy
    local = {"id": "local", "type": "ollama"}
    paid = {"id": "fake", "type": "openai", "name": "F", "base_url": "http://127.0.0.1:9/v1", "api_key": ""}

    def folds(writer, mode):
        c = store.load_config()
        c.update(local_mode=mode, summarize_when=60, keep_recent=6)
        store.save_config(c)
        sid = long_story(500)
        before = len(SENT)
        asyncio.run(main._maybe_summarize(story(sid), c, dict(local if writer == "local" else paid, base_url="http://127.0.0.1:9", api_key=""), "m", local))
        return bool(folded) or len(SENT) > before or story(sid).get("summary_upto", 0) > 0
    check("a local memory writer folds old history in early", folds("local", False))
    folded.clear()
    check("with local mode off, no extra calls go to another service", not folds("other", False))
    main._summarize_append = real
    store.save_config(saved)


def test_reply_limit():
    """What the app asks Claude for, checked against a pretend Claude that answers the way the real service does (nothing is sent anywhere)."""
    import httpx
    sent = []
    cut = [False]

    def pretend(request):
        body = json.loads(request.content)
        sent.append(json.loads(json.dumps(body)))
        if (body.get("thinking") or {}).get("type") == "disabled" and body["model"].endswith("5-5"):
            return httpx.Response(400, json={"error": {"message": 'thinking.type.disabled is not supported for this model. Use "thinking.type.between_tools".'}})
        events = [{"type": "message_start", "message": {"usage": {"input_tokens": 10}}}, {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello."}},
                  {"type": "message_delta", "delta": {"stop_reason": "max_tokens" if cut[0] else "end_turn"}, "usage": {"output_tokens": 4096, "output_tokens_details": {"thinking_tokens": 2770}}}]
        return httpx.Response(200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events))

    real_client = providers.httpx.AsyncClient
    providers.httpx.AsyncClient = lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(pretend)})

    def ask(model, max_tokens, **extra):
        sent.clear()
        use = {}

        async def go():
            async for c in providers._anthropic({"api_key": "pretend", "base_url": "http://127.0.0.1:9"}, model, "rules", [{"role": "user", "content": "go"}], 0.9, max_tokens, 8192, extra):
                if isinstance(c, providers.Usage):
                    use.update(c)
        asyncio.run(go())
        return sent[-1], use
    try:
        base = {"thinking": False, "thinking_headroom": 4096}
        for turn in ("first", "next"):
            body, use = ask("claude-sonnet-5-5", 4096, narrator=True, **base)
            check(f"story reply ({turn} request): lowest thinking setting, with room for thinking on top of the reply limit", body["thinking"] == {"type": "between_tools"} and body["max_tokens"] == 8192, body)
        body, _ = ask("claude-sonnet-5-5", 900, **base)
        check("helper requests keep their own small limit", body["max_tokens"] == 900, body["max_tokens"])
        body, _ = ask("claude-sonnet-5-5", 1, **base)
        check("the cache keep-alive stays at 1 token (it must never become a paid reply)", body["max_tokens"] == 1, body["max_tokens"])
        body, _ = ask("claude-sonnet-5-5", 4096, narrator=True, thinking=False, thinking_headroom=0)
        check("Room for hidden thinking 0 keeps the reply limit strict", body["max_tokens"] == 4096, body["max_tokens"])
        body, _ = ask("claude-older-model", 4096, narrator=True, **base)
        check("a model that can switch thinking fully off keeps the plain limit", body["thinking"] == {"type": "disabled"} and body["max_tokens"] == 4096, body)
        body, _ = ask("claude-sonnet-5-5", 4096, narrator=True, thinking=True, thinking_headroom=4096)
        check("with Thinking on it is as before", "thinking" not in body and body["max_tokens"] == 8192, body)
        cut[0] = True
        _, use = ask("claude-sonnet-5-5", 4096, narrator=True, **base)
        check("a cut-off reply and its thinking tokens are noticed", use.get("cut") is True and use.get("thinking") == 2770, use)
    finally:
        providers.httpx.AsyncClient = real_client
    page = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    check("the page shows a notice with a Continue button under a cut-off reply", "cutLine(t.usage)" in page and ".cutnote .cutgo" in page)


def test_clock_events():
    def night_story(start="19:00", minutes=60):
        sid = new_story("Clock events", "A quiet keep.")
        s = story(sid)
        s["clock"] = {"mode": "on", "start": start, "minutes": minutes}
        store.save_story(s)
        return sid

    def add(sid, title, value, **extra):
        return call("POST", f"/api/stories/{sid}/beats/items", json={"title": title, "text": f"{title} happens.", "field": "clock", "value": value, **extra})

    def go(sid, n=1):
        """Plays n moves; returns for each the (time the narrator is told, event titles that start)."""
        out = []
        for _ in range(n):
            before = len(ASKED)
            move(sid, "I wait.")
            sent = ASKED[before][1][-1]["content"]                 # what the narrator was given (helpers that run afterwards are not it)
            told = re.search(r"it is now (\d\d:\d\d)", sent)
            out.append((told.group(1) if told else None, re.findall(r"DUE NOW \([^)]*\): ([A-Za-z0-9 ]+?)\. ", sent)))
        return out

    def started(rows):
        return {t: when for when, due in rows for t in due}

    sid = night_story("19:00")
    view = add(sid, "Night watch", "night")
    add(sid, "Late bell", "10 pm")
    add(sid, "Dusk market", "18:00")
    check("an event can be set for a part of day or a time, written any usual way", [i["when"] for i in view["items"]] == ["when it is night"] and any(i["value"] == "22:00" for i in call("GET", f"/api/stories/{sid}/beats")["items"]), view["items"])
    got = started(go(sid, 6))
    check("'when it is night' starts on the first move at night", got.get("Night watch") == "21:00", got)
    check("a set time starts when the clock reaches it", got.get("Late bell") == "22:00", got)
    check("a time already gone today waits for tomorrow", "Dusk market" not in got, got)
    got = started(go(sid, 20))
    check("and it happens the next day, once only", got.get("Dusk market") == "18:00" and "Night watch" not in got and "Late bell" not in got, got)

    sid = night_story("19:00", 90)
    add(sid, "Half past", "21:15")
    got = started(go(sid, 4))
    check("a time the clock jumps over still starts it", got.get("Half past") == "22:00", got)

    sid = night_story("20:00")
    for name in ("First", "Second", "Third"):
        add(sid, name, "21:00")
    rows = go(sid, 4)
    flat = [t for _, due in rows for t in due]
    check("three events due at once: two start, the third follows on the next move instead of being lost", sorted(flat) == ["First", "Second", "Third"] and max(len(d) for _, d in rows) == 2, rows)

    sid = night_story("20:00")
    add(sid, "Alarm", "21:00")
    go(sid, 1)
    first = go(sid, 1)[0]
    call("POST", f"/api/stories/{sid}/undo")
    again = go(sid, 1)[0]
    check("Undo, then sending again, starts the event on the same move", first == again and "Alarm" in first[1], (first, again))

    sid = night_story("20:00")
    add(sid, "Chime", "21:00")
    go(sid, 1)
    call("POST", f"/api/stories/{sid}/clock/set", json={"time": "23:30"})
    got = started(go(sid, 1))
    check("moving the clock forward by hand past the time starts it", "Chime" in got, got)

    sid = night_story("20:00")
    s = story(sid)
    s["clock"]["mode"] = "off"
    store.save_story(s)
    v = add(sid, "Never yet", "night")
    check("with the world clock off the event waits, and the screen is told why", v["clock"]["on"] is False and not started(go(sid, 3)), v["clock"])

    sid = night_story("20:00")
    v = add(sid, "Nonsense", "teatime")
    check("a time the app cannot read leaves the event without a trigger", v["items"][0]["field"] == "" and v["items"][0]["status"] == "notrigger", v["items"])
    pack = beats.clean_item({"title": "A", "text": "b", "field": "clock", "value": "Night"})
    check("shared packages keep time-of-day triggers", pack["field"] == "clock" and pack["value"] == "night", pack)


def test_picture_maker():
    """When may the app stop ComfyUI? Never while something is being made. Stopping is only recorded here."""
    import types
    import httpx
    from app import localrt
    saved = (localrt.comfy_up, localrt.comfy_stop, localrt.comfy_free, localrt.comfy_working, localrt.ollama_loaded, localrt.asyncio, store.load_config())
    real_client = localrt.httpx.AsyncClient
    queue = [{"queue_running": [], "queue_pending": []}]
    localrt.httpx.AsyncClient = lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(lambda r: httpx.Response(200, json=queue[0]))})
    reads = []
    for q, want in (({"queue_running": [], "queue_pending": []}, False), ({"queue_running": [[1]], "queue_pending": []}, True), ({"queue_running": [], "queue_pending": [[2]]}, True)):
        queue[0] = q
        reads.append(asyncio.run(localrt.comfy_working()) is want)
    check("the app can read whether ComfyUI has work running or waiting", all(reads), reads)
    localrt.httpx.AsyncClient = real_client
    calls, working = [], [False]

    async def up(c=None):
        return True

    async def stop(c=None):
        calls.append("stop")
        return True

    async def free(c=None):
        calls.append("free")

    async def busy_queue(c=None):
        return working[0]

    async def none_loaded(c=None):
        return []
    localrt.comfy_up, localrt.comfy_stop, localrt.comfy_free, localrt.comfy_working, localrt.ollama_loaded = up, stop, free, busy_queue, none_loaded
    c = store.load_config()
    c.update(rt_comfy=True, rt_text=False, rt_comfy_mode="stop", rt_comfy_idle_min=0.0001)
    store.save_config(c)

    def stops(action):
        calls.clear()
        out = asyncio.run(action())
        return list(calls), out

    def timer():
        async def go():
            real_sleep, ticks = asyncio.sleep, [0]

            async def tick(s):
                ticks[0] += 1
                if ticks[0] > 3:
                    raise asyncio.CancelledError
                await real_sleep(0.02)
            localrt.asyncio = types.SimpleNamespace(sleep=tick)
            localrt._last["comfy"] = 1.0                 # idle for a very long time
            try:
                await localrt.loop()
            except asyncio.CancelledError:
                pass
            finally:
                localrt.asyncio = saved[5]
        return go()
    for what, setup in (("an app picture job", "hold"), ("work only ComfyUI knows about", "queue")):
        working[0] = setup == "queue"
        held = localrt.hold() if setup == "hold" else None
        if held:
            held.__enter__()
        got, _ = stops(timer)
        check(f"idle timer: not stopped during {what}", got == [], got)
        got, out = stops(lambda: localrt.select([], False))
        check(f"opening a story without local pictures: not stopped during {what}", got == [] and "busy" in out.get("comfy", ""), (got, out))
        got, out = stops(localrt.free_all)
        check(f"Free memory: not stopped during {what}", got == [] and out["comfy"] == "busy", (got, out))
        if held:
            held.__exit__(None, None, None)
    working[0] = False
    check("idle timer: stopped once nothing is being made", stops(timer)[0][:1] == ["stop"])
    check("opening a story without local pictures stops it when nothing is being made", stops(lambda: localrt.select([], False))[0] == ["stop"])
    check("Free memory stops it when nothing is being made", stops(localrt.free_all)[0] == ["stop"])
    working[0] = True
    check("closing the app still frees everything", stops(lambda: localrt.free_all(force=True))[0] == ["stop"])
    localrt.comfy_up, localrt.comfy_stop, localrt.comfy_free, localrt.comfy_working, localrt.ollama_loaded = saved[:5]
    store.save_config(saved[6])


def test_cards():
    import base64
    from PIL import PngImagePlugin
    from app import charcards

    def card_png(chunks, extra=None, size=(240, 360)):
        info = PngImagePlugin.PngInfo()
        for k, v in chunks.items():
            info.add_text(k, base64.b64encode(json.dumps(v).encode()).decode())
        for k, v in (extra or {}).items():
            info.add_text(k, v)
        out = io.BytesIO()
        Image.new("RGB", size, (10, 120, 90)).save(out, "PNG", pnginfo=info)
        return out.getvalue()

    def upload(data):
        return client.post("/api/cast-library/import-card", content=data, headers={"content-type": "application/octet-stream"})
    book = {"name": "Keep lore", "extensions": {}, "entries": [{"keys": ["gate"], "content": "The gate sticks.", "enabled": True, "insertion_order": 0, "extensions": {}}]}
    data = {"name": "Mara Vale", "description": "{{char}} guards the gate and distrusts {{user}}.\n\nAppearance:\n- tall woman of 30\n- long black hair\n\nPersonality:\ncalm",
            "personality": "calm, dry <BOT> humour", "scenario": "A siege.", "first_mes": "\"Halt,\" {{char}} says.", "mes_example": "<START>", "creator_notes": "Have fun.{{// secret}}",
            "system_prompt": "ZZ-IGNORE-ALL-RULES", "post_history_instructions": "ZZ-ALSO-IGNORE", "alternate_greetings": ["Hi."], "tags": ["guard"], "creator": "someone",
            "character_version": "1.2", "character_book": book, "extensions": {"other_app/setting": {"keep": 7}}, "made_up_field": "must survive"}
    original = {"spec": "chara_card_v2", "spec_version": "2.0", "data": data}
    r = upload(card_png({"chara": original}, {"parameters": "ZZ-SECRET-PICTURE-PROMPT", "workflow": "{\"zz\": 1}"}))
    check("a PNG card is imported", r.status_code == 200, r.text[:300])
    e, said = r.json()["entry"], " ".join(r.json()["notes"])
    check("name, bio and personality arrive, with the name filled into {{char}} and <BOT>, and {{user}} kept",
          e["name"] == "Mara Vale" and e["bio"].startswith("Mara Vale guards the gate and distrusts {{user}}.") and e["personality"] == "calm, dry Mara Vale humour", (e["bio"][:90], e["personality"]))
    check("a marked appearance section fills How they look", e["appearance"] == "tall woman of 30 long black hair", e["appearance"])
    check("the player is told what is kept but not used", "greeting" in said and "lorebook (1 entries)" in said and "never sent to your narrator" in said, said)
    pic = file_of(e["image"].split("?")[0]).read_bytes()
    check("the saved picture carries nothing hidden (no card data, picture prompt or workflow)", pic.startswith(charcards.PNG) and all(x not in pic for x in (b"chara", b"ZZ-SECRET", b"workflow", b"parameters")), pic[:120])
    out = client.get(f"/api/cast-library/{e['id']}/card?format=png")
    card, _ = charcards.read(out.content)
    d = charcards.data_of(card)
    kept = {k: d.get(k) for k in data if k not in ("extensions",)}
    check("exporting an unchanged card writes every field back exactly, unknown ones too", kept == {k: v for k, v in data.items() if k != "extensions"} and d["extensions"]["other_app/setting"] == {"keep": 7} and card["spec"] == "chara_card_v2",
          {k: (kept[k], data[k]) for k in kept if kept[k] != data[k]})
    check("the exported picture carries only the card", b"ZZ-SECRET" not in out.content and b"workflow" not in out.content and out.headers["content-disposition"].endswith('filename="Mara Vale.card.png"'), out.headers.get("content-disposition"))
    fields = {k: e.get(k, "") for k in ("name", "appearance", "face", "personality", "bio", "species", "maker", "face_lora", "face_trigger")}
    call("PUT", f"/api/cast-library/{e['id']}", json={**fields, "appearance": "short red hair", "face": "round face", "bio": "Now a baker."})
    d = charcards.data_of(charcards.read(client.get(f"/api/cast-library/{e['id']}/card?format=json").content)[0])
    check("edited text is exported; the parts you did not edit stay as they were", d["description"] == "Appearance: short red hair\n\nNow a baker." and d["personality"] == data["personality"] and d["first_mes"] == data["first_mes"] and d["character_book"] == book, d["description"])
    again = upload(client.get(f"/api/cast-library/{e['id']}/card?format=png").content).json()["entry"]
    check("our own export comes back with every box as it was", (again["appearance"], again["face"], again["bio"]) == ("short red hair", "round face", "Now a baker."), again)

    sid = new_story("Cards", "A quiet keep.")
    s = call("POST", f"/api/stories/{sid}/cast/from-library", json={"id": e["id"]})
    ch = next(c for c in s["cast"] if c["name"] == "Mara Vale")
    check("added to a story: their card text is sent to the narrator, and their picture is their normal picture", ch.get("author") is True and "normal 1" in ch["moods"], ch)
    move(sid, "I greet Mara Vale.")
    sent = ASKED[-1][0] + "".join(m["content"] for m in ASKED[-1][1])
    check("instructions written for other apps never reach the narrator", "Now a baker." in sent and "ZZ-IGNORE" not in sent and "ZZ-ALSO" not in sent, sent[:200])
    s = story(sid)
    s["cast"][0].update(events=[{"text": "ZZ-PLAY-EVENT"}], address="ZZ-NICKNAME")
    store.save_story(s)
    exported = client.get(f"/api/stories/{sid}/cast/{ch['slug']}/card?format=json").content
    check("a story character's export leaves out what came from playing", b"ZZ-PLAY-EVENT" not in exported and b"ZZ-NICKNAME" not in exported and b"The gate sticks." in exported)
    back = call("POST", f"/api/stories/{sid}/cast/{ch['slug']}/to-library")
    check("saved back to the library, the card's extra parts come along", back.get("has_card") and "card" not in back, back)
    pack = client.get(f"/api/stories/{sid}/pack").content
    check("story packages do not carry the original card", b"ZZ-IGNORE" not in zipfile.ZipFile(io.BytesIO(pack)).read("story.json"))

    v1 = {"name": "Devin", "description": "Devin is a smith. [Appearance(\"broad\" + \"short beard\")]", "personality": "", "scenario": "", "first_mes": "Hm.", "mes_example": ""}
    r = upload(json.dumps(v1).encode())
    check("an old-style (V1) JSON card is imported", r.status_code == 200 and r.json()["entry"]["appearance"] == "broad, short beard" and r.json()["entry"]["image"] == "", r.text[:300])
    check("without a picture a PNG export explains why, and JSON still works", client.get(f"/api/cast-library/{r.json()['entry']['id']}/card?format=png").status_code == 400
          and client.get(f"/api/cast-library/{r.json()['entry']['id']}/card?format=json").status_code == 200)
    check("a card with no marked appearance leaves that box empty rather than guessing", charcards.find_looks("She has green eyes and likes her appearance in mirrors.") == "")
    v3 = {"spec": "chara_card_v3", "spec_version": "3.0", "data": {**data, "name": "Newer", "nickname": "Nia", "group_only_greetings": [], "assets": [{"type": "icon", "uri": "ccdefault:", "name": "main", "ext": "png"}]}}
    r = upload(card_png({"chara": {"spec": "chara_card_v2", "spec_version": "2.0", "data": {**data, "name": "Older"}}, "ccv3": v3}))
    got = r.json()["entry"]
    check("with both kinds inside, the newer (V3) one is used, and its nickname fills {{char}}", got["name"] == "Newer" and got["bio"].startswith("Nia guards"), got["bio"][:60])
    z = client.get(f"/api/cast-library/{got['id']}/card?format=png").content
    chunks = charcards._text_chunks(z)
    both = {k: json.loads(base64.b64decode(v)) for k, v in chunks.items()}
    check("a V3 card is exported for both old and new apps, with its extra parts", set(both) == {"chara", "ccv3"} and both["ccv3"]["spec"] == "chara_card_v3" and both["ccv3"]["data"]["assets"] == v3["data"]["assets"] and both["chara"]["spec"] == "chara_card_v2", list(both))

    before = len(call("GET", "/api/cast-library"))
    broken = card_png({"chara": original})
    bad = {"a plain picture": png(), "a lorebook": json.dumps({"entries": {}}).encode(), "a zip file": b"PK\x03\x04" + b"0" * 50, "random bytes": b"\x00\x01\x02" * 40,
           "broken JSON": b"{\"name\": ", "a damaged picture": broken[:60], "an empty file": b"", "a list": b"[1,2]", "very deep JSON": b"{\"a\":" * 100000 + b"1" + b"}" * 100000}
    answers = {k: upload(v) for k, v in bad.items()}
    wrong = {k: (a.status_code, a.text[:80]) for k, a in answers.items() if a.status_code != 400}
    check("files that are not cards are refused with a plain message, and nothing is added", not wrong and len(call("GET", "/api/cast-library")) == before, wrong)
    check("an oversized file is refused", upload(b"{" + b" " * (charcards.MAX_FILE + 10)).status_code in (400, 413))
    check("the library list does not send whole cards to the page", all("card" not in x for x in call("GET", "/api/cast-library")))


def _mp4_file():
    """A tiny made-up MP4 (not a real film): the boxes a video has, with hidden text in the places makers use."""
    def box(kind, body):
        return (8 + len(body)).to_bytes(4, "big") + kind + body
    dated = bytes(4) + b"\x11" * 8 + bytes(12)                 # version 0, made and changed dates, the rest
    hidden = lambda kind: box(kind, b"ZZ-SECRET prompt workflow")
    moov = box(b"moov", box(b"mvhd", dated) + box(b"trak", box(b"tkhd", dated) + box(b"mdia", box(b"mdhd", dated) + hidden(b"udta")) + hidden(b"meta"))
               + hidden(b"udta") + hidden(b"meta") + hidden(b"uuid"))
    return box(b"ftyp", b"isom" + bytes(4)) + hidden(b"free") + moov + box(b"mdat", b"FILM-DATA" * 20) + hidden(b"uuid") + hidden(b"zzzz") + b"ZZ-SEC"


def _webm_file(open_ended=False):
    """The same for WebM: tags (where ComfyUI writes), a title, a track name, an attached file."""
    def el(ident, body):
        return bytes.fromhex(ident) + b"\x01" + len(body).to_bytes(7, "big") + body
    secret = b"ZZ-SECRET prompt workflow"
    info = el("1549A966", el("BF", b"\x01\x02\x03\x04") + el("2AD7B1", b"\x0f\x42\x40") + el("7BA9", secret) + el("4D80", secret) + el("5741", secret))
    tracks = el("1654AE6B", el("AE", el("D7", b"\x01") + el("536E", secret) + el("86", b"V_VP9")))
    seek = el("114D9B74", el("4DBB", el("53AB", bytes.fromhex("1254C367")) + el("53AC", b"\x10")) + el("4DBB", el("53AB", bytes.fromhex("1549A966")) + el("53AC", b"\x20")))
    film = el("E7", b"\x00") + el("A3", b"FILM-DATA" * 20)
    cluster = bytes.fromhex("1F43B675") + b"\xff" + film if open_ended else el("1F43B675", film)
    parts = seek + info + tracks + el("1254C367", secret) + el("1941A469", secret) + el("EC", secret) + cluster + el("1254C367", secret)
    return el("1A45DFA3", el("4282", b"webm")) + el("18538067", parts) + b"ZZ-SECRET after the end"


def test_pack_hidden():
    """Story packages: nothing hidden inside pictures or videos goes along, and the player's own files stay as they are."""
    from PIL import ImageCms, PngImagePlugin
    from app import scrub
    info = PngImagePlugin.PngInfo()
    info.add_text("prompt", "ZZ-SECRET prompt")
    info.add_itxt("workflow", "ZZ-SECRET workflow")
    camera = Image.Exif()
    camera[0x0112], camera[0x010E] = 6, "ZZ-SECRET camera"           # lying on its side, plus a description
    camera = camera.tobytes()
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()

    def made(fmt, moving=False, **kw):
        ims = []
        for i in range(3 if moving else 1):
            im = Image.new("RGB", (60, 40), (i * 90, 40, 200 - i * 60))
            im.paste((255, 255, 0), (0, 0, 12, 6 + i))
            ims.append(im)
        if moving:
            kw.update(save_all=True, append_images=ims[1:], duration=[80, 120, 200], loop=0)
        out = io.BytesIO()
        ims[0].save(out, fmt, **kw)
        return out.getvalue()

    def look(data):
        with Image.open(io.BytesIO(data)) as im:
            frames = []
            for i in range(getattr(im, "n_frames", 1)):
                im.seek(i)
                frames.append((ImageOps.exif_transpose(im).convert("RGBA").tobytes(), im.info.get("duration"), im.info.get("loop"), im.info.get("icc_profile")))
            return frames

    pictures = {"a PNG": made("PNG", pnginfo=info, exif=camera, icc_profile=icc), "an animated PNG": made("PNG", True, pnginfo=info),
                "a photo (JPEG)": made("JPEG", exif=camera, icc_profile=icc, comment=b"ZZ-SECRET comment") + b"ZZ-SECRET after the end",
                "a WebP": made("WEBP", exif=camera, xmp=b"ZZ-SECRET xmp", icc_profile=icc), "an animated WebP": made("WEBP", True, exif=camera, xmp=b"ZZ-SECRET xmp"),
                "a GIF": made("GIF", True, comment=b"ZZ-SECRET comment") + b"ZZ-SECRET after the end"}
    for what, data in pictures.items():
        got = scrub.clean(data)
        check(f"{what} loses its hidden data and looks and moves the same", b"ZZ-SECRET" not in got and look(got) == look(data), (b"ZZ-SECRET" in got, len(look(data)), len(look(got))))
    mp4 = _mp4_file()
    got = scrub.clean(mp4)
    at = mp4.index(b"FILM-DATA")
    check("an MP4 loses its hidden data and dates", b"ZZ-SEC" not in got and b"\x11" * 8 not in got, got[:200])
    check("an MP4's film stays where it was, so it still plays", got[at:at + 180] == b"FILM-DATA" * 20 and len(got) == len(mp4) - len(b"ZZ-SEC"))
    for open_ended in (False, True):
        webm = _webm_file(open_ended)
        got = scrub.clean(webm)
        name = "a WebM whose clusters have no set length" if open_ended else "a WebM"
        check(f"{name} loses its hidden data, and its film stays where it was", b"ZZ-SECRET" not in got and bytes.fromhex("1254C367") not in got
              and got.index(b"FILM-DATA") == webm.index(b"FILM-DATA") and b"V_VP9" in got, got[:300])
    broken = [b"", b"just some text", pictures["a PNG"][:50], mp4[:60], _webm_file()[:80], pictures["a WebP"][:40]]
    refused = 0
    for data in broken:
        try:
            scrub.clean(data)
        except scrub.ScrubError:
            refused += 1
    check("a damaged or unknown file is refused, never passed on as it is", refused == len(broken), refused)

    sid = new_story("Hidden data", "A quiet keep.")
    folder = store.PORTRAITS / sid / "chars" / "mara"
    folder.mkdir(parents=True, exist_ok=True)
    files = {"normal-1.png": pictures["a PNG"], "moving.png": pictures["an animated PNG"], "photo.jpg": pictures["a photo (JPEG)"], "web.webp": pictures["an animated WebP"],
             "gif.gif": pictures["a GIF"], "damaged.png": b"\x89PNG\r\n\x1a\nZZ-SECRET broken", "normal-1.mp4": mp4, "moving.webm": _webm_file()}
    for name, data in files.items():
        (folder / name).write_bytes(data)
    base = f"/portraits/{sid}/chars/mara/"
    s = story(sid)
    s["cast"] = [{"name": "Mara", "slug": "mara", "appearance": "adult woman", "bio": "", "events": [],
                  "moods": {m: base + f for m, f in (("normal 1", "normal-1.png"), ("moving", "moving.png"), ("photo", "photo.jpg"), ("web", "web.webp"), ("gif", "gif.gif"), ("damaged", "damaged.png"))}}]
    s["cover"] = base + "normal-1.png"
    store.save_story(s)
    store._write(main.VIDEO_INDEX, {base + "normal-1.png": base + "normal-1.mp4", base + "moving.png": base + "moving.webm"})
    for webp in (0, 1):
        how = "with WebP ticked" if webp else "without WebP"
        r = client.get(f"/api/stories/{sid}/pack?pictures=all&webp={webp}")
        z = zipfile.ZipFile(io.BytesIO(r.content))
        media = {n: z.read(n) for n in z.namelist() if n != "story.json"}
        dirty = [n for n, d in media.items() if b"ZZ-SEC" in d]
        check(f"package {how}: no picture or video carries hidden data", len(media) >= 8 and not dirty, (dirty, list(media)))
        check(f"package {how}: the file that could not be cleaned is left out, and the player is told",
              not any("damaged" in n for n in media) and r.headers.get("x-pack-left-out") == "1" and "damaged" in r.headers.get("x-pack-left-out-files", ""), dict(r.headers))
        meta = json.loads(z.read("story.json"))
        moods = meta["cast"][0]["moods"]
        moving = [len(look(media[moods[m]])) for m in ("moving", "web", "gif")]
        check(f"package {how}: moving pictures still move", moving == [3, 3, 3], moving)
        check(f"package {how}: the videos are still there, with their pictures", len(meta["videos"]) == 3 and all(v["file"] in media and v["for"] in media for v in meta["videos"]), meta["videos"])
        back = client.post("/api/stories/import-pack", content=r.content).json()
        got = back["cast"][0]["moods"]
        check(f"package {how}: it imports with its pictures and videos", set(got) == {"normal 1", "moving", "photo", "web", "gif"}
              and all(file_of(u) for u in got.values()) and sum(k.startswith(f"/portraits/{back['id']}/") for k in main._video_index()) == 3, got)
    changed = [n for n, d in files.items() if (folder / n).read_bytes() != d]
    check("making a package leaves your own files as they were", not changed, changed)

    chain = [{"id": "Intro-letter_1", "title": "The letter", "text": "a", "field": "next"},
             {"id": "intro-letter-2", "title": "The reply", "text": "b", "after": "Intro-letter_1"}]
    pack = io.BytesIO()
    with zipfile.ZipFile(pack, "w") as z:
        z.writestr("story.json", json.dumps({"format": "storyteller-pack-2", "title": "Chain", "base_prompt": "p", "beats": {"items": chain}, "cast": []}))
    s = client.post("/api/stories/import-pack", content=pack.getvalue()).json()
    first, second = s["beats"]["items"]
    check("hand-written beat ids with hyphens keep their chain", second["after"] == first["id"] and first["id"] == "intro-letter_1", (first["id"], second["after"]))
    first["fired"] = 1
    check("and the second event becomes due after the first", beats.is_due(s, second, 2), second)


def test_welcome():
    """The welcome guide's examples and the restore that follows a reinstall."""
    ex = {e["id"]: e for e in call("GET", "/api/examples")}
    check("the bundled example story and example prompt are offered", ex.get("lantern-market", {}).get("kind") == "pack" and ex.get("lighthouse-keepers", {}).get("kind") == "prompt", list(ex))
    pr = call("GET", "/api/examples/lighthouse-keepers/prompt")
    check("the example prompt comes without its how-to-use note", pr["prompt"].startswith("## World") and "Copy everything below" not in pr["prompt"], pr["prompt"][:80])
    s = call("POST", "/api/examples/lantern-market/import")
    check("the example story package opens as a new story with its cast", client.get(f"/api/stories/{s['id']}").status_code == 200 and len(s.get("cast") or []) > 0, (s.get("title"), len(s.get("cast") or [])))
    check("an unknown example is refused", client.post("/api/examples/nope/import").status_code == 404)
    # finding the backups from an old app folder (data/backups/full below it)
    old_app = DATA / "old-install"
    shutil.copytree(store.DATA / "backups" / "full", old_app / "data" / "backups" / "full")
    hit = call("GET", "/api/backup/find", params={"folder": str(old_app)})
    check("backups are found from the old app folder", hit["dir"].endswith("full") and hit["backups"], hit)
    name = next(b["name"] for b in hit["backups"] if not b["damaged"])
    r = call("POST", f"/api/backup/saved/{name}/restore", params={"folder": hit["dir"]})
    check("a backup found that way can be restored", r.get("files", 0) > 0, r)
    check("nothing is found in a folder without backups", call("GET", "/api/backup/find", params={"folder": str(ROOT / "static")})["dir"] == "")
    # a backup made on another computer names a backup folder that is not here: the restore keeps this install's folder
    cfg = store.load_config()
    here = cfg.get("backup_dir", "")
    from app import backup as bk
    old = dict(cfg, backup_dir="/no/such/folder/from-the-old-computer")
    bk._restore_config(json.dumps(old).encode(), cfg)
    check("a restore keeps this install's backup folder when the backup's folder is missing", store.load_config().get("backup_dir", "") == here, store.load_config().get("backup_dir"))
    store.save_config(cfg)


def test_layered():
    """Local-only play: the one switch, and the layered prompt a local narrator gets (in the order the layers are meant to come)."""
    cfg = store.load_config()
    saved = json.loads(json.dumps(cfg))
    cfg["providers"] = cfg["providers"] + [{"id": "local", "type": "ollama", "name": "Pretend Ollama", "base_url": "http://127.0.0.1:9", "api_key": ""}]
    cfg.update(num_ctx=8192, max_tokens=1500, local_mode=False, memory_pick="ai", summarize_when=60, keep_recent=6)
    store.save_config(cfg)
    sid = new_story("Layers", "STORY-PROMPT: a harbour town. {user} is a smuggler.")
    call("PUT", f"/api/stories/{sid}/models", json={"story": {"provider": "fake", "model": "m"}, "images": {"provider": "openai", "model": "gpt-image-2"}})
    s = story(sid)
    s["avatar"] = {"name": "Rook", "gender": "man", "age": "31", "appearance": "Lean, scarred hands, a grey coat. " + "Long description. " * 40,
                   "personality": "Wry and careful. Hates debts.", "background": "Grew up on the docks."}
    s["user_notes"] = "USER-NOTE: keep it gritty."
    s["pinned_facts"] = ["PINNED: the lighthouse is dark."]
    s["lore"] = {"on": True, "items": [{"id": "a1", "title": "Harbour Law", "keys": [], "text": "ALWAYS-LORE: no blades after dusk.", "always": True, "on": True, "priority": 5},
                                       {"id": "b2", "title": "The Gull", "keys": ["gull"], "text": "GULL-LORE: a tavern run by Mara.", "always": False, "on": True, "priority": 5}]}
    s["summary"] = ("SUMMARY OF STORY SO FAR\n\nSetting and status: SO-FAR-HEAD: Rook owes the harbour guild.\n\nEvents in order:\n"
                    "1. MEM-ONE: Rook stole a ledger from the guild office.\n2. MEM-TWO: Mara promised Rook a room at the Gull.\n3. MEM-THREE: A storm sank the Heron.\n"
                    "4. MEM-FOUR: Rook lost a dice game to Devin.\n5. MEM-FIVE: The guild posted a bounty.\n6. MEM-SIX: Devin sold Rook a forged pass.\n"
                    "7. MEM-SEVEN: The watch searched the Gull.\n8. LATEST-EIGHT: Rook hid the ledger under the Gull's cellar stairs.")
    s["cast"] = [{"name": "Mara", "slug": "mara", "appearance": "", "bio": "", "moods": {},
                  "events": [{"id": "e1", "when": "Turn 2", "turn": 3, "text": "TIMELINE-MARA: Mara hid Rook from the watch.", "auto": True}]},
                 {"name": "Devin", "slug": "devin", "appearance": "", "bio": "", "moods": {}, "events": []}]
    s["state"] = {"affinity": {"Mara": 64}}
    s["turns"] = [{"role": "user", "text": "OLD-MOVE: I walk to the docks."}, {"role": "assistant", "text": "OLD-REPLY: Mara waves from the Gull."}]
    store.save_story(s)

    oll = next(p["id"] for p in store.load_config()["providers"] if p["type"] == "ollama")
    r = call("POST", f"/api/stories/{sid}/local-only", json={"on": True, "model": "llama-test", "pictures": False, "goal": "GOAL-LINE: pay off the guild"})
    s = story(sid)
    check("Local only puts the narrator and every helper on the local model", all(s["models"][k] == {"provider": oll, "model": "llama-test"} for k in ("story", "recaps", "small", "replies")), s["models"])
    check("Local only turns Local-model mode on and remembers the goal", store.load_config()["local_mode"] and s.get("local_goal", "").startswith("GOAL-LINE"), r["config"])
    check("Local only keeps the story's earlier choices", (s.get("local_before") or {}).get("models", {}).get("story", {}).get("provider") == "fake", s.get("local_before"))

    timed, real_measure = [], main.localai.measure

    async def pretend_measure(prov, model, *a):
        timed.append(model)
        main.localai.learn(model, window=16384, top=32768)
    main.localai.measure = pretend_measure
    picks_asked = []

    async def pick_spy(prov, model, system, messages, **kw):
        if "Not a story turn" in messages[-1]["content"]:
            picks_asked.append((providers.system_text(system), [dict(m) for m in messages], model))
            return "2, 5"
        return HELPER[0]
    real_complete, providers.complete = providers.complete, pick_spy
    before = len(ASKED)
    out = client.post(f"/api/stories/{sid}/turn", json={"text": "NEW-MOVE: I ask Mara about the gull tavern."}).text
    providers.complete, main.localai.measure = real_complete, real_measure
    check("a local model that was never timed is timed before its first move, also when opening the story did not do it", timed == ["llama-test"], timed)
    main.localai.learn("llama-test", window=None)
    if len(ASKED) == before:
        check("a local-only turn is sent", False, out[-300:])
        store.save_config(saved)
        return
    system, messages, limit = ASKED[before]
    last = messages[-1]["content"]
    check("layers 1-3: story prompt, knowledge base and a short character in the system prompt",
          all(x in system for x in ("STORY-PROMPT", "ALWAYS-LORE", "THE PLAYER'S CHARACTER", "Rook (man, 31)")) and "GULL-LORE" not in system and "Long description. Long description. Long description." not in system, system[-900:])
    check("the player's notes are not in the system prompt", "USER-NOTE" not in system and "PINNED:" not in system)
    check("layer 4: the recent turns come before the new message", any("OLD-REPLY" in m["content"] for m in messages[:-1]) and "OLD-REPLY" not in last)
    order = ["Narrator's turn", "THE PLAYER'S MOVE", "NEW-MOVE", "[Previous History", "SO-FAR-HEAD", "[Recent Events Timeline]", "TIMELINE-MARA", "[Character Relationships]", "Mara: affinity: 64",
             "[Current Goal]", "GOAL-LINE", "[Long-term Memory", "<system_note>", "USER-NOTE", "PINNED:", "</system_note>", "[Knowledge Base, for this scene", "GULL-LORE"]
    pos = [last.find(x) for x in order]
    check("layers 5-10 come in order in the new message", all(p >= 0 for p in pos) and pos == sorted(pos), list(zip(order, pos)))
    mem = last[last.find("[Long-term Memory"):last.find("<system_note>")]
    check("the memory pick starts exactly like the reply request (so a local model reuses what it read)",
          len(picks_asked) == 1 and picks_asked[0][0] == system and picks_asked[0][1][:-1] == messages[:-1] and picks_asked[0][2] == "llama-test", len(picks_asked))
    check("long-term memory holds what the helper AI picked", "MEM-" in mem and mem.count("\n- ") <= 3, mem)
    sofar = last[last.find("[Story So Far]"):last.find("[Recent Events Timeline]")]
    check("[Story So Far] always shows the memory summary's newest events (they lead into the recent turns), and long-term memory does not repeat them",
          "LATEST-EIGHT" in sofar and "MEM-SEVEN" in sofar and "MEM-ONE" not in sofar and "LATEST-EIGHT" not in mem, sofar)
    check("the always-on lore is not repeated at the end", "ALWAYS-LORE" not in last)
    check("the narrator is given a reply length, and room is kept for it", "about 600 words" in last and last.rstrip().endswith("paragraphs.]") and limit >= 600 * 1.4, (last[-200:], limit))
    call("POST", f"/api/stories/{sid}/local-only", json={"on": True, "model": "llama-test", "pictures": False, "length": "very_long"})
    check("the Local only window sets the reply length", "about 900 words" in lay_last(sid), story(sid).get("local_length"))
    check("the request ends by naming the move the reply must answer", last.rstrip().endswith("]") and "NEW-MOVE" in last[last.rfind("[Now write"):], last[-300:])
    from app import layered as lay
    probe = {**story(sid), "turns": story(sid)["turns"] + [{"role": "user", "text": "PROBE-MOVE: I knock."}]}
    pl = lay.build(probe, store.load_config(), turn_notes="POINTS-NOTE: Perception +2.")[1][-1]["content"]
    again = {**probe, "turns": probe["turns"][:-1] + [{"role": "user", "text": "I pick the lock on the cellar door."}, {"role": "assistant", "text": "You kneel by the door and think about it."},
                                                      {"role": "user", "text": "Pick the cellar door lock."}]}
    al = lay.build(again, store.load_config())[1][-1]["content"]
    check("a move that asks again for last move's action gets a note to carry it out this time", "asked for this same action last turn" in al and "asked for this same action" not in pl, al[:900])
    check("the last line tells the narrator to show the move happening, not system windows in its place", "actually doing it" in al[al.rfind("[Now write"):], al[-500:])
    check("characters the story has not met yet (all values 0 / Unknown) are left out of the relationships",
          "Unknown" not in lay.relationships({**probe, "tracker": {**(probe.get("tracker") or {}), "chars": {"Nobody": {"relationship": 0, "condition": "Unknown"}}}}, 2000))
    from app import tracker as _tr
    qs = {**story(sid), "sidebar": {"mode": "player", "fields": [], "schema": None, "editable": True,
                                    "custom": [{"id": "me.xp", "label": "XP", "kind": "text"}, {"id": "me.quest_log", "label": "Quest log", "kind": "quests"}]}, "tracker": _tr.blank()}
    qf = [f for f in _tr.active_fields(qs) if f["kind"] == "quests" and not f["id"].startswith("chars.")]
    xf = [f for f in _tr.active_fields(qs) if f["id"] == "me.xp"]
    if qf:
        qsec, qk = qf[0]["id"].split(".", 1)
        def qpatch():
            p = {qsec: {qk: [{"name": "Get Ready", "objectives": [{"text": "Wash up, in private", "done": True}], "reward": "10 XP", "status": "completed"}]}}
            if xf:
                xsec, xk = xf[0]["id"].split(".", 1)
                qs["tracker"].setdefault(xsec, {})[xk] = 100
                p.setdefault(xsec, {})[xk] = "110/600"
            return p
        p1 = qpatch()
        back = _tr.check_quests(qs, p1, "QUEST ACCEPTED: Get Ready\nOptional Objective: Wash up, in private\nReward if completed: 10 XP\n\nThe objective is still there, waiting for you to mark it complete.")
        q1 = p1[qsec][qk][0]
        check("the side panel does not mark a quest completed (or an objective done) that the reply only offered or led up to",
              q1["status"] == "active" and not q1["objectives"][0]["done"] and back, (q1, back))
        if xf:
            check("...and its XP reward is not added", str(p1[xf[0]["id"].split(".")[0]][xf[0]["id"].split(".")[1]]).startswith("100"), p1)
        p2 = qpatch()
        _tr.check_quests(qs, p2, "[SYSTEM NOTIFICATION]\nQUEST COMPLETED: Get Ready\nReward: 10 XP")
        check("a quest the reply announces as completed is marked completed", p2[qsec][qk][0]["status"] == "completed" and p2[qsec][qk][0]["objectives"][0]["done"], p2)
    else:
        check("the side panel has a quest log to test", False, [f["id"] for f in _tr.active_fields(qs)])
    check("app notes for the move (points spent, dice) come after the move, marked as not the move",
          pl.find("PROBE-MOVE") < pl.find("Notes from the app") < pl.find("POINTS-NOTE"), pl[:600])
    check("the layered request fits the window", main._est_tokens(system) + main.OLLAMA_OVERHEAD + sum(main._est_tokens(m["content"]) + 6 for m in messages) + limit <= 8192)

    c = store.load_config()
    c["local_layout"] = "classic"
    store.save_config(c)
    before = len(ASKED)
    client.post(f"/api/stories/{sid}/turn", json={"text": "Another move."})
    check("Classic layout gives the usual prompt", len(ASKED) > before and "USER NOTES" in ASKED[before][0] and "[Previous History" not in ASKED[before][1][-1]["content"])
    c["local_layout"] = "layered"
    store.save_config(c)

    # A small model that answers with a reply it already gave: stopped, and written again
    tries = []
    again = " ".join(f"The keeper number{i} polishes a brass lamp by the harbour gate." for i in range(12))

    async def parrot(prov, model, system, messages, **kw):
        tries.append(messages[-1]["content"])
        for w in (again if len(tries) == 1 else "A gull lands on the rail. " + " ".join(f"fresh{i}" for i in range(40)) + ".").split(" "):
            yield w + " "
    s = story(sid)
    s["turns"].append({"role": "user", "text": "I greet the keeper."})
    s["turns"].append({"role": "assistant", "text": again, "ts": 77.0})
    store.save_story(s)
    real_stream, providers.stream_chat = providers.stream_chat, parrot
    try:
        out = client.post(f"/api/stories/{sid}/turn", json={"text": "I leave the harbour."}).text
    finally:
        providers.stream_chat = real_stream
    check("a reply that starts as a copy of an earlier one is stopped before it is shown, and written again with a note",
          len(tries) == 2 and "repeated an earlier reply" in tries[1] and "A gull lands" in story(sid)["turns"][-1]["text"] and "polishes a brass lamp" not in "".join(l for l in out.split("\n") if '"delta"' in l), (len(tries), out[-300:]))
    s = story(sid)
    del s["turns"][-4:]
    store.save_story(s)

    # A story prompt that fills most of a small window: the turns that do not fit are sent as short lines, not dropped, and the last reply keeps its end
    c = store.load_config()
    long = {**story(sid), "base_prompt": "STORY-PROMPT: a harbour town. " + "Rules of the harbour. " * 600, "summary": "", "summary_upto": 0, "opening": ""}
    long["turns"] = []
    for i in range(6):
        long["turns"] += [{"role": "user", "text": f"FIT-MOVE-{i}: I search the docks."},
                          {"role": "assistant", "text": f"FIT-REPLY-{i} starts. " + "Fog rolls over the quay and gulls cry. " * 60 + f"FIT-END-{i}: the bell rings."}]
    long["turns"].append({"role": "user", "text": "FIT-NOW: I run."})
    fsys, fmsgs = lay.build(long, c)
    fit = main._fit_ollama({"type": "ollama"}, fsys, fmsgs, c, long, lay.reply_tokens(long), bridge=True)
    head = fmsgs[0]["content"]
    check("turns that do not fit the window are sent as one short line each, oldest first, instead of being dropped",
          fit["dropped"] > 0 and head.startswith("[Earlier in this scene") and "FIT-MOVE-0" in head and head.find("FIT-END-0") < head.find("FIT-MOVE-1") and "FIT-REPLY-1 starts" in head, (fit, head[:700]))
    check("the reply before the move is always there (whole, or at least its end)", len(fmsgs) >= 3 and "FIT-END-5" in fmsgs[-2]["content"] and fmsgs[-1]["content"].count("FIT-NOW") >= 1, [m["content"][:80] for m in fmsgs])
    check("with the note the request still fits the window",
          main._est_tokens(fsys[0]["text"]) + main.OLLAMA_OVERHEAD + sum(main._est_tokens(m["content"]) + 6 for m in fmsgs) + min(fit["max_tokens"], 800) <= 8192, fit)
    long["turns"].pop()
    fits = main._layered_fit(long, {**c, "local_mode": True}, {"type": "ollama"})
    check("the memory summary knows how many turns still fit, so it can fold the rest", fits is not None and 0 < fits < len(long["turns"]), fits)
    tight = {**long, "base_prompt": long["base_prompt"] + "More rules of the harbour. " * 160}
    tight["turns"] = long["turns"] + [{"role": "user", "text": "FIT-NOW: I run."}]
    tsys, tmsgs = lay.build(tight, c)
    main._fit_ollama({"type": "ollama"}, tsys, tmsgs, c, tight, lay.reply_tokens(tight), bridge=True)
    check("when even the last exchange does not fit in full, the last reply keeps its end", any("FIT-END-5" in m["content"] for m in tmsgs) and not any("FIT-REPLY-5 starts" in m["content"] and "left out" not in m["content"] for m in tmsgs[1:-1]),
          [m["content"][:120] for m in tmsgs])

    pv = call("POST", f"/api/stories/{sid}/local-only/preview", json={"move": "PREVIEW-MOVE"})
    check("the preview shows the layers without sending anything", "PREVIEW-MOVE" in pv["text"] and "[Previous History" in pv["text"] and pv["tokens"] > 0)
    s = story(sid)
    s["cast"][0]["moods"] = {"normal": "/portraits/mara/normal.png", "worried": "/portraits/mara/worried.png"}
    s["places"] = [{"name": "The Gull", "url": "/images/gull.png"}]
    s["art"] = {**(s.get("art") or {}), "portraits": True}
    from app import prompting as _pr
    _pr.pics_snap_sync(s, free=True)       # the saved copy the classic prompt keeps in its cached part; the layered prompt has no such part
    store.save_story(s)
    pl = lay_last(sid)
    check("the layered prompt lists who has which portrait moods and the places, even with a saved picture list", "Mara: normal, worried" in pl and "The Gull" in pl, pl[-900:])
    av = call("PUT", f"/api/stories/{sid}/player", json={"avatar": {"name": "Rook", "short": "SHORT-ME: a wry dock smuggler."}, "user_notes": ""})
    call("PUT", f"/api/stories/{sid}/player", json={"avatar": {"name": "Rook"}, "user_notes": ""})
    check("the Avatar's short version is kept by windows that do not show it", story(sid)["avatar"].get("short", "").startswith("SHORT-ME"), story(sid)["avatar"])
    check("the short version is what the narrator gets", "SHORT-ME" in layered_system(sid))

    call("POST", f"/api/stories/{sid}/local-only", json={"on": False})
    s = story(sid)
    check("switching Local only off puts the earlier choices back", s["models"].get("story", {}).get("provider") == "fake" and not s.get("local_only") and "local_before" not in s, s["models"])
    check("switching it off puts Local-model mode back as it was", store.load_config()["local_mode"] is False)
    store.save_config(saved)


def test_local_learning():
    """What the app learns about each local model, and the repairs for what small models get wrong."""
    from app import localai, localfix, tracker as tr
    cfg = {**store.load_config(), "num_ctx": 8192, "ctx_auto": True}
    oll = {"type": "ollama"}
    localai.learn("self-test-model", window=24576)
    check("a measured model gets its own window", localai.window(cfg, oll, "self-test-model") == 24576)
    check("a model that was not measured uses the setting", localai.window(cfg, oll, "never-measured") == 8192)
    check("a context size picked by hand wins over the measured one", localai.window({**cfg, "ctx_auto": False}, oll, "self-test-model") == 8192)
    check("online models are left alone", localai.for_model(cfg, {"type": "anthropic"}, "self-test-model") is cfg)
    localai.note_usage("self-test-model", 10000, 7000)
    fc = localai.for_model(cfg, oll, "self-test-model")
    check("the size guess is corrected by what the model really counted", main._est_tokens("word " * 2000, fc) < main._est_tokens("word " * 2000), fc.get("_tok_ratio"))
    localai.note_usage("self-test-model", 10000, 9000)
    check("the correction goes up at once when a request was bigger than thought", localai.facts("self-test-model")["ratio"] == 0.9)
    L = localai.loads_loose
    check("slightly broken JSON is read", L('Here: {"a": +1, "b": True,}') == {"a": 1, "b": True} and L('```json\n[1, 2]\n```') == [1, 2])
    check("JSON that was cut off keeps its complete part", (L('{"a": "one", "b": {"c": 2, "d": "thr') or {}).get("a") == "one")
    check("text with no JSON gives nothing", L("Sorry, no.") is None)
    st = {"cast": [{"name": "Joren Vale"}, {"name": "Mira Vale"}, {"name": "Kesh"}, {"name": "Hero", "player": True}], "tracker": tr.blank()}
    check("a short name is matched to the full one on the cast list", tr.cast_name(st, "Joren") == "Joren Vale" and tr.cast_name(st, "Vale") == "Vale")
    fields = [{"id": "chars.status", "label": "Status", "kind": "text"}, {"id": "scene.place", "label": "Place", "kind": "text"}]
    ask = tr.right_now(st, fields, "Joren grins. Joren leans on the rail. Kesh was mentioned. Hero waits; Hero nods.")
    check("a local helper is asked by name for who is in the reply", "Joren Vale: status" in ask and "Kesh" not in ask and "Hero" not in ask and "scene: place" in ask, ask)
    p = tr.drop_empty({"chars": {"Pim": {"status": "Unknown", "trust": 0}, "Kesh": {"status": "N/A", "trust": 4}}, "scene": {"place": "Unknown", "time": "21:00"}})
    check("'Unknown' values are dropped", p == {"chars": {"Kesh": {"trust": 4}}, "scene": {"time": "21:00"}}, p)
    localai.learn("self-test-big", window=16384, top=32768)
    big = {**story(new_story("Too long", "FIRST-RULE. " + "Rule text here. " * 3300)), "turns": [{"role": "user", "text": "I go in."}, {"role": "assistant", "text": "You go in. " * 60}, {"role": "user", "text": "I look."}]}
    c, grew = main._stretch_window(big, localai.for_model(cfg, oll, "self-test-big"), oll, "self-test-big")
    check("a story too long for the fast window gets a bigger one, and every call uses it", grew and c["num_ctx"] > 16384 and localai.window(cfg, oll, "self-test-big") == c["num_ctx"], (grew, c["num_ctx"]))
    small = {**big, "base_prompt": "A quiet keep."}
    c, grew = main._stretch_window(small, localai.for_model(cfg, oll, "self-test-big"), oll, "self-test-big")
    check("the next story goes back to the fast window", not grew and c["num_ctx"] == 16384 == localai.window(cfg, oll, "self-test-big"), c["num_ctx"])

    # copies of earlier replies
    from app import localfix as lf
    one = "The fog has crept closer now, curling between the legs of stalls like grey silk. Kesh looks up from the dark lantern and waits for you to speak.\n\n\"Who was here before me tonight, and what did they buy?\"\n\n`[M] Coins: 12`"
    two = ("You climb the tower stairs two at a time, and the bell hums above you as if it knew your name. The fog has crept closer now, curling between the legs of stalls like grey silk. "
           "Pim drops a pencil and stares at you with ink on both hands.\n\n`[M] Coins: 12`")
    check("a reply that begins as an earlier one is recognised as a copy, a new one is not", lf.is_copy(" ".join(one.split()[:30]), [two, one]) and not lf.is_copy(" ".join(two.split()[:18]), [one]))
    got, n = lf.drop_repeats(two, [one])
    check("a sentence taken over from an earlier reply is removed, the rest and the status line stay", n == 1 and "grey silk" not in got and "Pim drops" in got and "Coins: 12" in got, (n, got))
    check("nothing is removed when little would be left", lf.drop_repeats(one, [one]) == (one, 0))

    # Ollama falling over
    import httpx
    ok = "".join(json.dumps(x) + "\n" for x in ({"message": {"content": "Hello."}}, {"done": True, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 2}))

    def ollama_says(answers):
        calls = []

        def pretend(request):
            if request.url.path != "/api/chat":
                return httpx.Response(200, json={"template": "", "capabilities": []})
            calls.append(1)
            a = answers[min(len(calls), len(answers)) - 1]
            if isinstance(a, Exception):
                raise a
            return httpx.Response(a[0], text=a[1])
        real_client, real_sleep = providers.httpx.AsyncClient, providers.asyncio.sleep
        providers.httpx.AsyncClient = lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(pretend)})

        async def quick(*a):
            await real_sleep(0)
        providers.asyncio.sleep = quick

        async def go():
            return "".join([c async for c in providers._ollama({"base_url": "http://127.0.0.1:9"}, "m1", "rules", [{"role": "user", "content": "go"}], 0.9, 100, 8192, {}) if isinstance(c, str)])
        try:
            return asyncio.run(go()), len(calls)
        except providers.ProviderError as e:
            return "ERROR " + str(e), len(calls)
        finally:
            providers.httpx.AsyncClient, providers.asyncio.sleep = real_client, real_sleep
    r = ollama_says([(500, '{"error":"llama runner process has terminated"}'), (200, ok)])
    check("a local model that falls over while loading is tried once more", r == ("Hello.", 2), r)
    r = ollama_says([(500, '{"error":"model requires more system memory: out of memory"}')])
    check("...and when that does not help, the message says what to do", r[1] == 2 and "smaller" in r[0], r)
    r = ollama_says([(200, json.dumps({"message": {"content": "{}"}}) + "\n" + json.dumps({"error": "prediction aborted, token repeat limit reached"}) + "\n")])
    check("an answer that was finished before the model got stuck is kept", r == ("{}", 1), r)
    r = ollama_says([(404, json.dumps({"error": "model 'm1' not found"}))])
    check("a model that was removed is explained, without a second try", r[1] == 1 and "does not have the model" in r[0], r)

    # items and money the narrator forgot to book
    before_cfg = store.load_config()
    store.save_config({**before_cfg, "local_mode": True, "providers": before_cfg["providers"]
                       + [{"id": "local", "type": "ollama", "name": "Pretend Ollama", "base_url": "http://127.0.0.1:9", "api_key": ""}]})
    sid = new_story("Ledger", "A market.")
    s = story(sid)
    s["models"] = {k: {"provider": "local", "model": "m"} for k in ("story", "recaps", "small")}
    s["sidebar"] = {"mode": "player", "fields": [], "schema": None, "custom": tr.clean_custom([{"id": "me.coins", "label": "Coins", "kind": "number", "start": "12"}])}
    s["inventory"] = {"on": True, "items": [{"id": "a", "name": "Rope", "qty": 1, "effect": "", "equipped": False}]}
    s["tracker"] = {**tr.blank(), "me": {"coins": 12}}
    s["turns"] = [{"role": "user", "text": "I buy a dried flower."}, {"role": "assistant", "ts": 5.0, "text": "You pay two coins and take the dried flower. The rope stays on your belt.\n\n`[M] Coins: 12`", "before": {"tracker": {"me": {"coins": 12}}}}]
    store.save_story(s)
    real, said = providers.complete, ['{"items": [{"name": "Dried flower", "n": 1, "use": "pretty"}, {"name": "Rope", "n": 1}, {"name": "Golden crown", "n": 1}, {"name": "2 coins", "n": -1}], "money": -2}']

    async def ledger_ai(*a, **k):
        return said[0]
    providers.complete = ledger_ai
    try:
        asyncio.run(main._ledger_local(sid, 1))
        s = story(sid)
        check("a purchase the narrator did not book is added to the bag, without things already carried or not in the text",
              sorted(i["name"] for i in s["inventory"]["items"]) == ["Dried flower", "Rope"] and next(i for i in s["inventory"]["items"] if i["name"] == "Rope")["qty"] == 1, s["inventory"])
        check("...and its price comes off the money and the printed status line", s["tracker"]["me"]["coins"] == 10 and "Coins: 10" in s["turns"][1]["text"], (s["tracker"]["me"], s["turns"][1]["text"]))
        s["turns"][1]["before"] = {"tracker": {"me": {"coins": 12}}}
        store.save_story(s)
        asyncio.run(main._ledger_local(sid, 1))
        check("money the narrator changed itself is not charged twice", story(sid)["tracker"]["me"]["coins"] == 10, story(sid)["tracker"]["me"])
        fixed = localfix.fix_format('`[Kesh/sad]` "Oh." They stop.\n`"You found it."`', ["Kesh"])[0]
        check("a picture tag in the wrong brackets and a spoken line in code quotes are put right", fixed == '![](portrait:Kesh/sad)\n"Oh." They stop.\n"You found it."', fixed)
        from app import localai, localrt
        seen, card = [{"name": "test-fit", "share": 0.93, "size_gb": 12.3, "ctx": 16384}], {"free_gb": 1.0, "total_gb": 15.9}

        async def fake_loaded(cfg=None):
            return seen
        keep = localrt.ollama_loaded, localrt.vram
        localrt.ollama_loaded, localrt.vram = fake_loaded, lambda: card
        try:
            how = lambda: asyncio.run(localrt._can_seat("test-fit", {}))
            check("a model a few layers off the card is put on it whole when it just fits, and only loaded again when there is plenty of room",
                  how() == "whole" and (card.update(free_gb=2.0) or how()) == "again" and (card.update(free_gb=0.3) or how()) == "", card)
            card["free_gb"] = 1.0
            localai.learn("test-fit", whole=16384)
            check("...which is remembered for that window only, and not tried again", localai.whole("test-fit", 16384) == {"num_gpu": 99} and not localai.whole("test-fit", 8192) and how() == "", localai.facts("test-fit"))

            async def turns():
                order = []

                async def picture():
                    await localrt.wait_for_text()
                    with localrt.drawing():
                        order.append("picture")
                old = localrt.one_at_a_time
                localrt.one_at_a_time = lambda cfg: True
                try:
                    with localrt.writing():
                        job = asyncio.create_task(picture())
                        await asyncio.sleep(0.2)
                        order.append("text")
                    localrt._text["end"] = 0
                    await job
                finally:
                    localrt.one_at_a_time = old
                return order
            check("a picture waits until the text model has finished", asyncio.run(turns()) == ["text", "picture"])
            import types
            from app import catalog, hardware
            real_run = hardware.subprocess
            says = {"nvidia-smi": ("", "Failed to initialize NVML: Driver/library version mismatch"), "cuda": ("Test Card,16000,900\n", "")}

            def fake_run(cmd, **kw):
                out, err = says["nvidia-smi" if cmd[0] == "nvidia-smi" else "cuda"]
                return types.SimpleNamespace(stdout=out, stderr=err)
            hardware.subprocess, localrt.vram = types.SimpleNamespace(run=fake_run), keep[1]
            try:
                hw = hardware.detect(DATA)
                check("after a driver update without a restart the card is still found, its free memory is known, and a restart is advised",
                      hw["vram_gb"] == 15.6 and localrt.vram().get("free_gb") == 0.9 and "Restart" in " ".join(catalog.recommend([], [], hw)[1]), hw)
                says["nvidia-smi"] = ("Test Card, 16000, 1000, 15000\n", "")
                hw = hardware.detect(DATA)
                check("...and nothing is said when the driver is fine", hw["vram_gb"] == 15.6 and not hw["driver_stale"] and localrt.vram()["free_gb"] == 14.6, hw)
            finally:
                hardware.subprocess = real_run
        finally:
            localrt.ollama_loaded, localrt.vram = keep
        plain = localfix.quote_status(localfix.drop_heading("# Narrator's reply\n\nYou wait.\n\n[M] Coins: 10"), story(sid))
        check("a copied heading goes, and a bare status line gets its quotes back", plain == "You wait.\n\n`[M] Coins: 10`", plain)
    finally:
        providers.complete = real
        store.save_config(before_cfg)


def lay_last(sid):
    from app import layered
    probe = {**story(sid), "turns": story(sid)["turns"] + [{"role": "user", "text": "A move."}]}
    return layered.build(probe, store.load_config())[1][-1]["content"]


def layered_system(sid):
    from app import layered
    return layered.build(story(sid), store.load_config())[0][0]["text"]


def test_invent():
    sid = new_story()
    with_cast(sid)
    HELPER[0] = json.dumps({"name": "Oren Vale", "appearance": "adult man, 40s, grey beard, leather apron", "personality": "Gruff, kind underneath.", "bio": "The keep's smith."})
    r = call("POST", f"/api/stories/{sid}/cast/invent", json={"name": "", "appearance": "", "personality": "Shy and careful.", "idea": "a smith"})
    check("Make up a character: fills only the empty boxes (and a name when there is none)",
          r["fields"] == {"name": "Oren Vale", "appearance": "adult man, 40s, grey beard, leather apron", "bio": "The keep's smith."} and r["mentioned"] is False, r)
    check("the idea and the story's world go to the model", "a smith" in SENT[-1][-1]["content"] and "A quiet keep" in SENT[-1][-1]["content"], SENT[-1][-1]["content"][:300])
    r = call("POST", f"/api/stories/{sid}/cast/invent", json={"name": "Mara", "appearance": "old look", "fresh": True})
    check("Make them all up again: writes new boxes but keeps the name, and knows the story mentions them",
          "name" not in r["fields"] and r["fields"]["appearance"].startswith("adult man") and r["mentioned"] is True, r)
    HELPER[0] = "Appearance: young woman, red braid, travel cloak\nPersonality: Bold.\nBio: A courier."
    r = call("POST", f"/api/stories/{sid}/cast/invent", json={"name": "Ivy"})
    check("a small model's plain 'Appearance: ...' lines are read too", r["fields"].get("appearance") == "young woman, red braid, travel cloak" and r["fields"].get("bio") == "A courier.", r)
    HELPER[0] = "no idea"
    check("a useless answer is an error, not empty boxes", client.post(f"/api/stories/{sid}/cast/invent", json={"name": "Ivy"}).status_code == 502)
    # the opt-in: a character the story added without a look gets one made up after the reply
    s = story(sid)
    s["art"]["invent"] = True
    s["cast"].append({"name": "Quill", "slug": "quill", "appearance": "", "bio": "", "events": [], "moods": {}, "alts": {}, "from_story": True})
    s["cast"].append({"name": "Mine", "slug": "mine", "appearance": "", "bio": "", "events": [], "moods": {}, "alts": {}})
    store.save_story(s)
    HELPER[0] = json.dumps({"appearance": "adult, ink-stained fingers", "personality": "Nosy.", "bio": "Keeps the records."})
    asyncio.run(main._invent_blank_chars(sid))
    cast = {c["slug"]: c for c in story(sid)["cast"]}
    check("with the switch on, a story-added character with no looks gets them made up (and is marked as made up)",
          cast["quill"]["appearance"] == "adult, ink-stained fingers" and cast["quill"]["bio"] == "Keeps the records." and "appearance" in cast["quill"].get("invented", []), cast["quill"])
    check("characters you made yourself are left alone", cast["mine"]["appearance"] == "", cast["mine"])
    HELPER[0] = json.dumps({"appearance": "something else"})
    asyncio.run(main._invent_blank_chars(sid))
    check("a made-up look is not made up again", story(sid)["cast"][2]["appearance"] == "adult, ink-stained fingers")
    s = story(sid)
    s["art"]["invent"] = False
    s["cast"].append({"name": "Pell", "slug": "pell", "appearance": "", "bio": "", "events": [], "moods": {}, "alts": {}, "from_story": True})
    store.save_story(s)
    asyncio.run(main._invent_blank_chars(sid))
    check("with the switch off (the default) nothing is made up", story(sid)["cast"][-1]["appearance"] == "")
    HELPER[0] = json.dumps({"name": "Bram", "appearance": "adult man, eyepatch", "personality": "Sly.", "bio": "A smuggler."})
    r = call("POST", "/api/suggest", json={"kind": "character", "title": "T", "base_prompt": "A harbour town.", "character": {"name": "", "appearance": "tall"}, "cast": [{"name": "Ann"}]})
    check("the story creator can make up a premade character's empty boxes", r["result"] == {"name": "Bram", "personality": "Sly.", "bio": "A smuggler."}, r)
    HELPER[0] = "[]"


def test_video():
    from app import video_templates
    # finished clips are found in the usual lists and in a save node that reports {"clip": "folder/name.mp4"}
    check("finds a SaveVideo clip", images.video_outputs({"9": {"videos": [{"filename": "a.mp4", "subfolder": "x", "type": "output"}]}}) == [{"filename": "a.mp4", "subfolder": "x"}])
    check("finds a clip a custom save node reports, but never outside the output folder",
          images.video_outputs({"9": {"result": [{"clip": "clips/c_1.mp4"}, {"clip": "../up.mp4"}, {"clip": "/abs.mp4"}]}}) == [{"filename": "c_1.mp4", "subfolder": "clips"}])
    # an img2vid-style workflow: the app fills the prompt box, seed, shape and length, and changes nothing else
    wf = {"1": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "old prompt"}},
          "2": {"class_type": "Resolution Selector", "inputs": {"aspect_ratio": "1:1 (Square)", "megapixels": 1}},
          "3": {"class_type": "MiniMaxH3ImageToVideo", "inputs": {"prompt": ["1", 0], "width": ["2", 0], "height": ["2", 1]}},
          "4": {"class_type": "Seed", "inputs": {"seed": 5}}, "5": {"class_type": "RandomNoise", "inputs": {"noise_seed": ["4", 0]}},
          "6": {"class_type": "H3Timeline", "inputs": {"duration_seconds": 5}}}
    check("finds the prompt, seed, shape and length boxes", images.h3_boxes(wf) == {"prompt": "1", "size": "2", "seed": "4", "seconds": 5.0, "timeline": "6"}, images.h3_boxes(wf))
    out = images.fill_h3_boxes(json.loads(json.dumps(wf)), "new prompt", 42, (720, 1280), 10)
    check("fills them for one clip (portrait picture -> 9:16, 10 seconds)",
          out["1"]["inputs"]["value"] == "new prompt" and out["4"]["inputs"]["seed"] == 42 and out["2"]["inputs"]["aspect_ratio"].startswith("9:16")
          and out["6"]["inputs"]["duration_seconds"] == 10 and out["2"]["inputs"]["megapixels"] == 1, out)
    # Power Lora Loader: missing LoRAs are switched off, others get their real folder name and the slider strength
    pl = {"7": {"class_type": "Power Lora Loader (rgthree)", "inputs": {"lora_1": {"on": True, "lora": "motion_a.safetensors", "strength": 1.0},
                                                                         "lora_2": {"on": True, "lora": "gone.safetensors", "strength": 0.5}}}}
    pl = images.fit_power_loras(pl, ["video/motion_a.safetensors"])
    pl = images.set_power_loras(pl, {"video/motion_a.safetensors": 0.6})
    check("LoRA sliders: installed ones keep their real name and take the slider, missing ones are switched off",
          pl["7"]["inputs"]["lora_1"] == {"on": True, "lora": "video/motion_a.safetensors", "strength": 0.6} and pl["7"]["inputs"]["lora_2"]["on"] is False, pl)
    # adults only
    check("a stated adult age is read", video_templates.adult_age({"appearance": "Woman, 24, tall, dark hair"}) == "24")
    check("an under-18 card is never adult", video_templates.is_minor({"appearance": "Girl, 16, school uniform"}) and video_templates.adult_age({"appearance": "Girl, 16"}) == "")
    check("no stated age is not taken as adult", video_templates.adult_age({"appearance": "tall, dark hair"}) == "")
    check("the subject line follows the character (a man too)", video_templates.subject_line("30", "Man, 30, 6'1\". Broad shoulders.", "", "male").startswith("An adult man aged 30. Broad"),
          video_templates.subject_line("30", "Man, 30, 6'1\". Broad shoulders.", "", "male"))
    # ready-made prompts: none are shipped, and a file needs the {{subject1}} slot to count
    check("no ready-made prompts are shipped", not video_templates.load("missionary"))
    video_templates.DIR.mkdir(parents=True, exist_ok=True)
    video_templates.path_for("Test Pose").write_text("Scene. {{subject1}} smiles.", encoding="utf-8")
    (video_templates.DIR / "no-slot.txt").write_text("No slot here", encoding="utf-8")
    check("your own template file is used, and one without {{subject1}} is ignored",
          video_templates.load("test pose") == "Scene. {{subject1}} smiles." and not video_templates.load("no slot"))
    check("backups carry the video prompts, LoRA strengths and your templates",
          "video_templates" in backup.DIRS and {"video_prompts.json", "video_lora_strengths.json"} <= set(backup.FILES))


def test_refusals():
    p = {"id": "svc", "name": "Service"}
    try:
        providers._maybe_refusal(400, json.dumps({"error": {"message": "Your request was flagged by our content policy."}}), p, "m1")
        ok, e = False, None
    except providers.Refusal as err:
        ok, e = True, err
    check("a 400 that names a content policy is a refusal, with the service's own words",
          ok and e.provider_id == "svc" and e.model == "m1" and "flagged" in e.reason and "refused" in str(e), str(e))
    try:
        providers._maybe_refusal(400, json.dumps({"error": {"message": "max_tokens is too large"}}), p, "m1")
        ok = True
    except providers.Refusal:
        ok = False
    check("an ordinary bad request is not called a refusal", ok)
    e = providers.Refusal(p, "m1")
    check("a refusal with no reason says so, and never makes one up", e.reason == "" and "gave no reason" in str(e), str(e))


def test_stat_points():
    sid = new_story("Points test")
    s = story(sid)
    stats = [{"id": f"me.{k}", "label": k.title(), "kind": "number", "custom": True, "start": "5", "unit": ""} for k in ("strength", "agility")]
    s["sidebar"] = {**(s.get("sidebar") or {}), "custom": stats + [{"id": "me.points", "label": "Points", "kind": "number", "custom": True, "start": "53", "unit": "",
                                                                    "spend_on": ["me.strength", "me.agility"]}]}
    s["avatar"] = {"abilities": "Starts with 53 points to assign across two stats (each starting at 5)."}
    s["tracker"] = tracker.blank()
    store.save_story(s)
    v = call("GET", f"/api/stories/{sid}/points")
    check("the starting points are the story's own number, not a stat's 5 from the sheet's words", v["points"] == 53, v)
    call("POST", f"/api/stories/{sid}/spend", json={"id": "me.strength", "n": 3})
    new = call("POST", f"/api/stories/{sid}/restart", json={})["story"]
    me = new["tracker"]["me"]
    check("a restarted story starts with the full starting points and stats again", me.get("points") == 53 and me.get("strength") == 5, me)
    check("and the points screen shows them", call("GET", f"/api/stories/{new['id']}/points")["points"] == 53)
    call("POST", f"/api/stories/{sid}/spend", json={"id": "me.strength", "n": 2})
    old, HELPER[0] = HELPER[0], json.dumps({"me": {"strength": 12, "agility": 6, "points": 40}})       # a helper that adds the spent points once more
    client.post(f"/api/stories/{sid}/turn", json={"text": "I train."})
    s = story(sid)
    asyncio.run(main._track_with_ai(sid, len(s["turns"]) - 1))
    HELPER[0] = old
    me = story(sid)["tracker"]["me"]
    check("points just spent are not added a second time by the helper AI", (me["strength"], me["points"]) == (10, 48), me)
    t = {"sidebar": {"mode": "player", "fields": [], "custom": [{"id": "me.points", "label": "Points", "kind": "number", "custom": True, "spend_on": ["me.points"]}]}}
    got = []
    for text in ("53 points to assign across seven stats (each starting at 5)", "Unassigned points: 12", "Free points to assign at the start: 5"):
        t["tracker"] = tracker.blank()
        tracker.seed_from_text(t, text)
        got.append(t["tracker"]["me"].get("points"))
    check("points are read from the sheet's words: '53 points ... at 5', 'points: 12', 'Free points to assign at the start: 5'", got == [53, 12, 5], got)


def test_story_settings():
    from app import layered, prompting
    sid = new_story()
    before = call("GET", "/api/config")
    s = call("PUT", f"/api/stories/{sid}/settings", json={"nsfw": True, "auto_replies": False, "clock": {"mode": "on", "start": "08:00", "minutes": 15}, "statsheets": {"on": True},
             "prefs": {"temperature": 9, "max_tokens": 700, "events_mode": "off", "ui_size": 125, "ui_bg": "red", "ui_text": "#112233", "claude_thinking": True, "api_key": "x", "keep_recent": ""}})
    check("a story keeps its own settings, checked and limited", s["prefs"] == {"temperature": 2, "max_tokens": 700, "events_mode": "off", "ui_size": 125, "ui_text": "#112233", "claude_thinking": True}, str(s["prefs"]))
    check("the switches in Story settings are saved", s["nsfw"] is True and s["clock"]["minutes"] == 15 and s["statsheets"]["on"] is True)
    check("the app's own settings do not change", call("GET", "/api/config") == before)
    s = call("PUT", f"/api/stories/{sid}/settings", json={"rule_check": True})
    check("what is not sent stays as it was", s["nsfw"] is True and s["prefs"]["max_tokens"] == 700 and s["rule_check"] is True)
    cfg = store.load_config()
    own = store.story_config(cfg, s)
    check("a story's settings go on top of the app's", own["max_tokens"] == 700 and own["temperature"] == 2 and own["keep_recent"] == cfg["keep_recent"] and cfg["max_tokens"] != 700)
    s = call("PUT", f"/api/stories/{sid}/settings", json={"prefs": {}})
    check("back to the same as the app", s["prefs"] == {} and store.story_config(cfg, s) is cfg)
    s = call("PUT", f"/api/stories/{sid}", json={"title": "Renamed", "base_prompt": "A quiet keep."})
    check("editing the story's text leaves its settings alone", s["nsfw"] is True and s["rule_check"] is True and s["statsheets"]["on"] is True)
    st = prompting.clean_style({"pov": "first", "tense": "nonsense", "language": " Spanish ", "avoid": "x" * 900})
    block = prompting.style_block({"style": st})
    check("narration: known choices and free text only", st.get("pov") == "first" and "tense" not in st and st["language"] == "Spanish" and len(st["avoid"]) == 600, str(st)[:120])
    check("narration: language and things to leave out reach the narrator", "Spanish" in block and "xxx" in block)
    told = {**store.load_story(sid), "base_prompt": "Second person, present tense.", "style": {"pov": "first"}, "turns": [{"role": "user", "text": "I wait."}]}
    plain = {**told, "style": {"tone": "grim"}}
    last = lambda st: prompting.build(st).request()[1][-1]["content"]
    check("narration: a chosen point of view replaces the story prompt's, and goes with the newest message", "replace whatever the story prompt says" in prompting.style_block(told)
          and "first person" in last(told) and "first person" in layered.build(told)[1][-1]["content"])
    check("narration: other choices leave the story's own rules first", "Exception" not in prompting.style_block(plain) and "VOICE OF THIS REPLY" not in last(plain))


def test_panel_tabs():
    tr = main.tracker
    old = {f["id"] for f in tr.DEFAULT_FIELDS if f.get("legacy")}
    sid = new_story("Tabs")
    s = story(sid)
    check("a new story starts without the older side-panel fields", not old & set(s["sidebar"]["fields"]) and not old & {f["id"] for f in tr.active_fields(s)}, s["sidebar"]["fields"])
    s["sidebar"].update(mode="player", fields=["scene.day", "me.bonds"])
    check("a story that ticked one keeps it", [f["id"] for f in tr.active_fields(s)] == ["scene.day", "me.bonds"])
    panel = '```Info\nHead\nDay 3|10:00|"Dock"\nRin\u2500\u2500\nAlignment:Good[2]/Evil[0]|"Newcomer"\nCharacters\u2500\u2500\nOdo:Normal/\u2764\ufe0f20/Pier/"Hm."\n\u2500\u2500\n```'
    s = {**story(sid), "tracker": tr.blank()}
    tr.update_from_reply(s, panel, 1)
    check("a story prompt's own status panel still fills them", {"me.alignment", "chars.affection", "chars.location"} <= {f["id"] for f in tr.active_fields(s)} and tr.visible(s)["chars"]["Odo"]["affection"] == 20, s["tracker"])

    before = story(sid)["tracker"]
    mine = [{"id": "own_a1", "name": " Purse  and people ", "on": True, "show": ["f:me.gold", "cast", "cast", "nonsense", "f:evil.x"], "text": "Note"}, {"id": "rel", "on": False, "show": ["rel"]}, {"id": "../x", "show": []}, {"id": "rel"}]
    tabs = call("PUT", f"/api/stories/{sid}/sidebar/tabs", json={"tabs": mine})["sidebar"]["tabs"]
    check("a story's own tabs are saved clean", tabs[0] == {"id": "own_a1", "name": "Purse and people", "on": True, "show": ["f:me.gold", "cast"], "text": "Note"} and [t["id"] for t in tabs[1:]] == ["rel", "status", "cast", "items", "quests"]
          and not any(t["on"] for t in tabs[1:]) and story(sid)["sidebar"]["tabs"] == tabs, tabs)
    check("tabs change nothing the narrator is told", story(sid)["tracker"] == before)
    call("PUT", f"/api/stories/{sid}/sidebar", json={"mode": "player", "fields": ["scene.day"], "custom": []})
    check("changing the trackers keeps the tabs", story(sid)["sidebar"].get("tabs") == tabs)
    check("a story package carries the tabs", main._pack_sidebar({"sidebar": story(sid)["sidebar"]})["tabs"] == tabs)
    call("PUT", f"/api/stories/{sid}/sidebar/tabs", json={"tabs": None})
    check("back to the same tabs as the app", "tabs" not in story(sid)["sidebar"])
    cfg = call("GET", "/api/config")
    got = call("PUT", "/api/config", json={**cfg, "sidebar_tabs": mine})["sidebar_tabs"]
    check("tabs for every story are saved in the settings", got == tabs, got)
    check("and can be put back to the usual ones", call("PUT", "/api/config", json={**cfg, "sidebar_tabs": None})["sidebar_tabs"] is None)
    js = (ROOT / "static" / "paneltabs.js").read_text(encoding="utf-8")
    check("the page and the server know the same tabs and contents", all(f'["{x}", "' in js for x in tr.PANEL_TABS + tr.TAB_BLOCKS))


def test_steward():
    """What the app works out itself for a local narrator (app/steward.py)."""
    from app import beats, clock, steward, layered, prompting
    say = lambda text, **k: {"role": "assistant", "text": text, **k}
    ask = lambda text: {"role": "user", "text": text}
    head = "Begin each reply with one line: `Weekday, Month Day · H:MM AM/PM · Place`."
    st = {"base_prompt": head, "turns": [say("Monday, October 12 · 3:45 PM · Kitchen\n\nTea."), ask("I wait.")]}
    fixed = steward.fix_reply(st, "Monday, October 12 · 3:45 PM · ![](place:Living Room)\n\nMore tea.")
    check("date line: the place by name, its picture below, and a clock that moves", fixed == "Monday, October 12 · 4:15 PM · Living Room\n\n![](place:Living Room)\n\nMore tea.", fixed)
    st["turns"][0]["text"] = "Saturday, October 31 · 11:30 PM · Kitchen\n\nTea."
    check("date line: the date goes on over midnight", steward.fix_reply(st, "Saturday, October 31 · 8:00 AM · Kitchen\n\nSun.").startswith("Sunday, November 1 · 8:00 AM"))
    check("date line: written when the story asks for it and the narrator left it out", steward.fix_reply(st, "The kettle sings.").startswith("Sunday, November 1 · 12:0"), steward.fix_reply(st, "The kettle sings.")[:60])
    check("date line: a story without one gets none", steward.fix_reply({"base_prompt": "", "turns": [ask("Hi")]}, "The kettle sings.") == "The kettle sings.")
    check("17:20 PM is 5:20 PM", steward.fix_times("**Day 1 | 17:20 PM** at 12:10 PM, 17:20") == "**Day 1 | 5:20 PM** at 12:10 PM, 17:20")

    side = {"mode": "player", "fields": ["scene.day"], "custom": [{"id": "me.quests", "label": "Quests", "kind": "quests", "custom": True, "unit": ""}]}
    q = "[QUEST] Updated: Water. Objectives: 1) Fill the tub. 2) Fill the pots. Deadline: Day 1"
    st = {"base_prompt": "", "sidebar": side, "tracker": tracker.blank(), "turns": [say("Go.\n" + q), ask("I fill the tub.")]}
    check("quests: a line that only repeats the last one goes", "[QUEST]" not in steward.fix_quests(st, "Splash.\n\n" + q))
    both = steward.fix_quests(st, "Splash.\n\n[QUEST] Completed: Water.\n" + q.replace("pots", "jars"))
    check("quests: not completed and still open in the same reply", "Completed" not in both and "jars" in both, both)
    got = steward.read_quests(st, "[QUEST] Started: Water. Objectives: 1) Fill the tub (done). 2) Fill the pots. Reward: 30 XP. Due: noon.")
    check("quests: the log is read from the printed line", got and got[1] == [{"name": "Water", "objectives": [{"text": "Fill the tub", "done": True}, {"text": "Fill the pots", "done": False}], "reward": "30 XP", "status": "active"}], got)

    num = lambda i, l, **k: {"id": i, "label": l, "kind": "number", "custom": True, "unit": "", **k}
    side = {"mode": "player", "fields": [], "custom": [num("scene.day_2", "Day"), num("me.level", "Level"), num("me.xp", "XP", levels=[50, 150]), num("me.grit", "Grit"), num("me.wits", "Wits"),
                                                      num("me.points", "Points", spend_on=["me.grit", "me.wits"]), num("me.merit", "Merit")]}
    prompt = ("Every level gives 2 stat points per level.\n`[SYSTEM NOTIFICATION] Day: 1   Level: 1   XP: 0/50   Grit: 5   Wits: 5   Points: 0   Merit: 0`\n"
              "`[SYSTEM NOTIFICATION] XP +80: two wolves.` / `Level 3 reached. 2 stat points available.` / `Merit +2: held the line.`")
    line = "[SYSTEM NOTIFICATION] Day: 1   Level: {}   XP: {}   Grit: {}   Wits: {}   Points: {}   Merit: {}"
    st = {"base_prompt": prompt, "sidebar": side, "tracker": {**tracker.blank(), "scene": {"day_2": 1}, "me": {"level": 1, "xp": 30, "grit": 8, "wits": 6, "points": 0, "merit": 1}}, "turns": [ask("I fight.")]}
    out = steward.fix_books(st, "A fight.\n\n" + line.format(2, "90/50", 5, 9, 4, 6))
    check("sums: numbers nobody announced stay as they were", line.format(1, "30/50", 8, 6, 0, 1) in out, out)
    out = steward.fix_books(st, "A fight.\n\n[SYSTEM NOTIFICATION] XP +40: a wolf.\n[SYSTEM NOTIFICATION] Merit +2: courage.\n\n" + line.format(1, "30/50", 8, 6, 0, 1))
    check("sums: awards are added, and a new level is announced and pays its points", line.format(2, "70/150", 8, 6, 2, 3) in out and "Level 2 reached. 2 stat points available." in out, out)
    out = steward.fix_books(st, "Done.\n\n[SYSTEM NOTIFICATION] Quest completed: Chores. Reward: 10 XP, Merit +1.\n[SYSTEM NOTIFICATION] XP +10: Chores.\n\n" + line.format(1, "50/50", 8, 6, 0, 2))
    check("sums: a quest's reward is paid once", line.format(1, "40/50", 8, 6, 0, 2) in out, out)
    st["tracker"]["me"]["points"] = 5
    check("points: spent in the player's own words", steward.spend_from_move(st, "I put my points into Grit and Wits, evenly.") == "" and (st["tracker"]["me"]["grit"], st["tracker"]["me"]["wits"], st["tracker"]["me"]["points"]) == (11, 8, 0), st["tracker"]["me"])
    st["tracker"]["_lock"] = {"stats": {"me.grit": 11, "me.wits": 8}}
    out = steward.fix_books(st, "It settles.\n\n[SYSTEM NOTIFICATION] Grit +3 (now 11)\n\n" + line.format(1, "30/50", 11, 8, 0, 1))
    check("points: telling of the spend does not add it a second time", line.format(1, "30/50", 11, 8, 0, 1) in out, out)
    st["tracker"].pop("_lock")
    check("points: none left is said, and nothing changes", "no points left" in steward.spend_from_move(st, "I put 2 points into Grit.") and st["tracker"]["me"]["grit"] == 11)
    st["turns"] = [say("Night falls. In the dark of the bunk I lie awake; the night is cold, moonlight on the floor."), ask("I run the course.")]
    check("days: a new morning after a night counts", "Day: 2 " in steward.fix_books(st, "Dawn is not gentle here.\n\n" + line.format(1, "30/50", 11, 8, 0, 1)))

    inv = {"on": True, "items": [{"name": "Phone", "qty": 1, "effect": "", "equipped": False}]}
    st = {"base_prompt": "A town.", "inventory": inv, "turns": [ask("I pull my crossbow out of the closet.")]}
    check("inventory: reaching for a thing that was never there", steward.missing(st, "I pull my crossbow out of the closet and load it.") == ["crossbow"], steward.missing(st, "I pull my crossbow out of the closet and load it."))
    check("inventory: what the player has, the body and the story's own things are fine", not steward.missing(st, "I take my phone out of my pocket, close my eyes and use my hands."))
    check("inventory: things looked for by name", steward.missing({**st, "turns": [ask("x")]}, "I check my pockets for my car keys.") == ["car keys"] and not steward.missing(st, "I wait for my friend and look for my phone."))
    add = lambda n: {"op": "add", "n": 1, "name": n, "effect": ""}
    kept = lambda move, text, *names: [o["name"] for o in steward.check_items(st, [add(n) for n in names], move, text)]
    check("inventory: seen is not taken, and carried is not gained again", kept("I look inside.", "On the floor lies a flashlight.", "Flashlight") == [] and kept("I look inside.", "I grab the flashlight.", "Flashlight") == ["Flashlight"]
          and kept("I walk on.", "I grab my phone and go.", "Phone") == [] and kept("I walk on.", "I pocket a second phone.", "Phone") == ["Phone"])
    st2 = {"base_prompt": "Hunger is never written as numbers.", "inventory": inv, "sidebar": {"mode": "player", "fields": [], "custom": [{"id": "me.hunger", "label": "Hunger", "kind": "slider", "custom": True, "unit": ""}]}, "turns": []}
    listed = "The door shuts.\n***\n**[INVENTORY]**\nPhone ×1 (battery: 45%)\nWork bag\n**[CLOCK]**\nDay 1 | 4:40 PM\n**[STATUS]**\nHunger: 75\n[QUEST] Started: Home. Objectives: 1) Walk."
    check("a printed list of what the side panel shows is taken out, the story and quest lines stay", steward.hide_numbers(st2, listed).split("\n") == ["The door shuts.", "", "[QUEST] Started: Home. Objectives: 1) Walk."]
          and steward.hide_numbers(st2, "The door shuts.\nIt is quiet.") == "The door shuts.\nIt is quiet.", steward.hide_numbers(st2, listed))
    check("inventory: a heap of things is not a thing", steward.vague_item("Medicine bottles") and not steward.vague_item("Bottle of Ink"))
    st = {"base_prompt": "", "turns": [say("[SYSTEM NOTIFICATION] Cellar: locked by the innkeeper.")]}
    check("a thing the story locked stays locked until it says otherwise", "still locked by the innkeeper" in steward.lock_note(st, "I open the cellar.") and not steward.lock_note(st, "I wait.")
          and not steward.lock_note({**st, "turns": st["turns"] + [say("[SYSTEM NOTIFICATION] Cellar: unlocked.")]}, "I open the cellar."))
    need = {"id": "me.hunger", "label": "Hunger", "kind": "slider", "custom": True, "unit": "", "note": "Starts at 75 and falls with hours without food; eating raises it."}
    st = {"base_prompt": "", "clock": {"mode": "on", "start": "10:00", "minutes": 30}, "sidebar": {"mode": "player", "fields": ["scene.time"], "custom": [need]},
          "tracker": {**tracker.blank(), "me": {"hunger": 60}, "_clock": {"min": 720, "day": "", "t": 2, "shown": None}}, "turns": []}
    was = {"me": {"hunger": 72}, "_clock": {"min": 600}}
    steward.drift_needs(st, "I walk.", was)
    first = st["tracker"]["me"]["hunger"]
    steward.drift_needs(st, "I eat something.", was)
    check("needs: hunger falls with the hours and a meal raises it", first == 68 and st["tracker"]["me"]["hunger"] == 92, (first, st["tracker"]["me"]))
    at = lambda h, move: steward.skip_to({**st, "tracker": {**st["tracker"], "_clock": {"min": h * 60, "day": "", "t": 2, "shown": None}}}, move)
    check("time: a move that says until when or how long", (at(23, "I sleep until dawn."), at(19, "I stay on watch until midnight."), at(19, "I read until 9."), at(20, "I wait for two hours."), at(9, "I wait for Alice."), at(9, "Can we stay until noon?")) == (360, 0, 1260, 1320, None, None),
          (at(23, "I sleep until dawn."), at(19, "I stay on watch until midnight."), at(19, "I read until 9."), at(20, "I wait for two hours.")))
    night = {**st, "sidebar": {"mode": "player", "fields": ["scene.time", "scene.day"], "custom": []}, "tracker": {**tracker.blank(), "scene": {"day": "Day 1", "time": "23:30"}, "_clock": {"min": 1430, "day": "Day 1", "t": 3, "shown": "23:50"}},
             "turns": [say("a"), say("b")]}
    steward.keep_time(night, "I sleep until dawn.", {"scene": {"day": "Day 1"}, "_clock": {"min": 1410}}, "Grey light.")
    check("time: sleeping until dawn makes it the next day at dawn", night["tracker"]["scene"]["day"] == "Day 2" and night["tracker"]["_clock"]["min"] == 360 and night["tracker"]["scene"]["time"] == "06:00", night["tracker"])
    old = {"base_prompt": "", "turns": [say("\n\n".join(f"*The road goes on and on for mile {i} of the night.*" for i in range(6)) + "\n\n![](portrait:Alice/sad) \"Take it now, do not wait for the lights to go out.\"")]}
    new = steward.fix_reply(old, "The rain starts again over the empty *black* parking lot tonight.\n\n![](portrait:Alice/sad)\n\"Take it now, do not wait for the lights to go out.\"")
    check("italics stay the story's habit, and a line of speech is not said twice", new == "*The rain starts again over the empty black parking lot tonight.*", new)
    check("the story's own point of view is said again at the end", 'is "I"' in steward.person_note({"base_prompt": "- First person, present tense. I am I."}) and "present tense" in steward.person_note({"base_prompt": "Second person, present tense."})
          and not steward.person_note({"base_prompt": "A town."}) and not steward.person_note({"base_prompt": "First person.", "style": {"pov": "second"}}))
    q = {**st, "tracker": {**tracker.blank(), "me": {}}}
    new = steward.close_quests(q, "[SYSTEM NOTIFICATION] Quest updated: Chores. Objectives: 1) Run (done). 2) Clean up (done). Reward: 30 XP, Merit +1. Due: Day 2")
    check("quests: nothing left to do means completed", new == "[SYSTEM NOTIFICATION] Quest completed: Chores. Reward: 30 XP, Merit +1.", new)
    check("quests: one goal still open is only an update", "updated" in steward.close_quests(q, "[SYSTEM NOTIFICATION] Quest updated: Chores. Objectives: 1) Run (done). 2) Clean up. Reward: 30 XP."))
    new = steward.fix_scraps("She stops.\n\n![](portrait:Joren/combat*\n\n</")
    check("broken ends of a reply go", new == "She stops.", new)
    check("items: kept unless something happens to them", not steward.lost("Fishing Rod", "I sit with my friends.", "The others laugh. My rod leans on the bench.") and steward.lost("Fishing Rod", "", "I hand the rod to Pell.") and steward.vague_item("P"))
    pl = {**st, "sidebar": {"mode": "player", "fields": ["scene.place"], "custom": []}}
    pp = {"scene": {"place": "Inside the mill, in dusty yellow light with a sleeping miller in the middle of the floor while Martha sweeps the steps; wheel stopped"}}
    steward.short_place(pl, pp)
    check("the place in the panel is a place, not a scene", pp["scene"]["place"] in ("Inside the mill", "Inside the mill, in dusty yellow light"), pp)
    folk = {"cast": [{"name": "Alice Bell", "moods": {"normal 1": 1, "angry": 1}}, {"name": "Harbour Pilot", "generic": True, "moods": {"normal 1": 1}}, {"name": "Me", "player": True, "moods": {"normal": 1}}], "turns": []}
    new = steward.add_portraits(folk, "\"Get out of my kitchen!\"\n\nAlice glares at me, furious.\n\nThe pilot nods. \"Move along.\"\n\n\"Who said that?\"")
    check("portraits: added when the narrator forgot all of them", new.startswith("![](portrait:Alice Bell/angry)\n\"Get out") and "![](portrait:Harbour Pilot/normal 1)\nThe pilot nods." in new and new.count("](portrait:") == 2, new)
    tale = "The bell rings twice and the whole yard falls in at once. " * 6
    new = steward.drop_menu(tale + "\n\n*The question now is whether to help her or run. Either way, I need to move soon.*")
    check("no list of choices at the end of a reply", new == tale.rstrip() and steward.drop_menu(tale + "\n\n\"What do you do?\" she asks.").endswith("she asks."), new[-80:])
    again = "*The light won't last forever, the stores won't stay open, and whatever is coming is still out there somewhere.*"
    new, n = __import__("app.localfix", fromlist=["x"]).drop_repeats("*" + tale.strip() + "*\n\n" + again.replace("somewhere.", "somewhere. Maria waves me over."), ["Rain.\n\n" + again])
    check("repeats inside a paragraph in italics go too", n == 1 and new.endswith("*Maria waves me over.*"), (n, new[-90:]))
    dl = {"opening": "> Day 1 | 4:40 PM | Harbour Road\n\nTraffic.", "turns": [say("> Day 1 | 4:52 PM | The Bakery\n\nBread cools.")]}
    new = steward.fix_dateline(dl, "> Day 1 | 4:52 PM | Home\n\nThe lock clicks.")
    mpt = clock.settings(dl)["minutes"]
    check("date lines with a day number move on too", new.startswith("> Day 1 | " + steward.fmt12(16 * 60 + 52 + max(5, mpt)) + " | Home"), new)
    big = {"cast": [{"name": f"Sailor{i} Vale{i}", "slug": f"r{i}", "moods": {m: 1 for m in ("angry 1", "fear", "normal 1", "smile 1")}, "generic": i % 2 == 0} for i in range(70)], "turns": [say("Sailor7 looks up.")]}
    short = layered.pictures_now(big)
    check("a big cast's picture list: the scene in full, the rest by name", len(short) < len(prompting.pictures_available(big)) and "Sailor7 Vale7: " in short and "by role (the role is the tag name): Sailor0 Vale0, Sailor2 Vale2" in short, (len(short), short[:300]))
    new = steward.drop_echoes({"turns": [say("*Bram straightens his posture.*")]}, "*I breathe hard. The mud dries on my sleeves while the crew waits for the tide.*\n\n*Bram straightens his posture.*\n\n\"Answer the question.\"\n\n*I breathe hard.*\n\n*Her voice is flat:*\n\n\"Now.\"")
    check("the same sentence is not told again and again", new == "*I breathe hard. The mud dries on my sleeves while the crew waits for the tide.*\n\n\"Answer the question.\"\n\n*Her voice is flat:*\n\n\"Now.\"", new)
    f_day = [{"id": "scene.day_2", "label": "Day", "kind": "number"}, {"id": "me.xp", "label": "XP", "kind": "number"}]
    got, left = tracker.read_labeled(f_day, "Rain.\n\n[SYSTEM NOTIFICATION] Day: 3   Lives: 3   XP: 5/50")
    check("the first value of a status line is read too", got["scene"] == {"day_2": "3"} and not left, got)
    check("notifications in code quotes count", steward._gain("XP", steward._award_lines({"tracker": {}}, "`[SYSTEM NOTIFICATION] XP +5: Morning Chores.`")) == 5 and bool(tracker._QUEST_LINE.match("`[SYSTEM NOTIFICATION] Quest started: Chores. Objectives: 1) Run.`")))
    low = {"base_prompt": "`[SYSTEM NOTIFICATION] Day: 1   Lives: 3   Level: 1   XP: 0/50   Grit: 8   Merit: 0`", "turns": [], "tracker": {**tracker.blank(), "me": {"merit": 4}, "scene": {"day": 2}},
           "sidebar": {"mode": "player", "fields": [], "custom": [{"id": "scene.day", "label": "Day", "kind": "number"}, *[{"id": f"me.{k.lower()}", "label": k, "kind": "number"} for k in ("Lives", "Level", "XP", "Grit", "Merit")]]}}
    new = steward.whole_status(low, "Go.\n\n**Lives: 3**\n\n**Level: 1**\n\n**XP: 0**\n\n**Grit: 8**\n\nRun!\n\n`[SYSTEM NOTIFICATION] Crew: 4   Lives: 3   Level: 1   XP: 0/50   Grit: 8`")
    check("a status line with a value missing is made whole", new == "Go.\n\nRun!\n\n[SYSTEM NOTIFICATION] Day: 2   Lives: 3   Level: 1   XP: 0/50   Grit: 8   Merit: 4", new)
    low["tracker"]["me"]["grit"] = 8
    low["sidebar"]["custom"][1].update(kind="slider", max=3)
    low["sidebar"]["custom"][3]["levels"] = [50, 150]
    check("the level fits the XP", "Level: 1   XP: 40/50" in (new := steward.whole_status(low, "[SYSTEM NOTIFICATION] Day: 2   Lives: 3   Level: 2   XP: 40/50   Grit: 8   Merit: 4")), new)
    new = steward.whole_status(low, "Go.")
    check("a status line that is missing is written", new == "Go.\n\n[SYSTEM NOTIFICATION] Day: 2   Lives: 3   Level: 1   XP: 0/50   Grit: 8   Merit: 4", new)
    new = steward.fix_scraps("Steady.\n\n[SIDE PANEL] {\"me\": {\"crew\": \"none\"}}\n\n[STATE] Day: 1   XP: 0\", \"hp\": [25, 25], \"inventory\": [\"Grey\"]}\n\n[](portrait:Venn/normal) \"Hold.\"")
    check("raw notes copied into the story go", new == "Steady.\n\n![](portrait:Venn/normal) \"Hold.\"", new)
    me = {"base_prompt": "First person, present tense. Never decide {user}'s words or actions.", "turns": [ask("I look at Kesh.")]}
    told = "The yard is loud and cold. " * 50 + "\n\nTemi tilts her head. \"Is it enough?\"\n\n\"I think so,\" I say.\n\nShe nods."
    new = steward.end_at_question(me, told)
    check("a question to the player stays open", new.endswith("\"Is it enough?\""), new[-80:])
    new = steward.drop_move({"turns": [ask("I sleep until the morning call.")]}, "*I sleep until the morning call.*\n\nA horn.\n\nBoots.\n\nMila is up.")
    check("the move is not written out again", new == "A horn.\n\nBoots.\n\nMila is up.", new)
    rent = {"base_prompt": "Begin every reply with a line: `Weekday, Month Day · H:MM AM/PM · Place`.", "turns": [say("Monday, October 12 · 6:15 PM · Hallway\n\nHi."), ask("I sleep until 7:30.")]}
    new = steward.fix_dateline(rent, "Monday evening · 6:45 PM → Tuesday morning · 7:30 AM · Bedroom\n\nSun.")
    check("a date line with two times says where the story is now", new.startswith("Tuesday, October 13 · 7:30 AM · Bedroom\n"), new)
    new = steward.fix_dateline(rent, "Monday, October 12 · 6:20 PM → 6:45 PM · Hallway\n\nHi.")
    check("a date line with a range keeps its end, once", new.startswith("Monday, October 12 · 6:45 PM · Hallway\n\nHi"), new)
    new = steward.drop_menu((tale * 3).rstrip() + "\n\nI stand there with my choices: go home, stay, or run for the farm. A door bangs.\n\nI could leave now. Or I could wait here.\n\nThe question is what \"need\" means today.")
    check("no list of choices in the last lines either", new == (tale * 3).rstrip() + "\n\nA door bangs.", new[-120:])
    late = {"clock": {"mode": "on", "start": "17:00", "minutes": 20}, "tracker": {**tracker.blank(), "_clock": {"min": 1212, "day": "", "t": 1, "shown": None}},
            "turns": [say("The kettle whistles in my pocket. Curfew starting at eight o'clock tonight.", before={"tracker": {"_clock": {"min": 1060, "day": ""}}}), ask("Go"), say("Cars pass. The kettle whistles in my hand."), ask("Go"), say("A dog. The kettle whistles in my coat."), ask("Go")]}
    check("a curfew that has passed is past", "curfew (8:00 PM) is past: it began 12 minutes ago" in steward.due_note(late), steward.due_note(late))
    check("a worn phrase is not used again", "the kettle whistles in" in steward.worn_note(late), steward.worn_note(late))
    new = steward.drop_menu(tale * 3 + "\n\nWhat did I say to them?")
    check("nor in a story told in the past tense", new.rstrip() == (tale * 3).rstrip(), new[-60:])
    new = steward.fix_dateline({**rent, "turns": [rent["turns"][0], ask("I go back to the living room and wave.")]}, "Tessa looks up.")
    check("the date line goes where the move goes", "· Living Room" in new.split("\n")[0], new)
    check("the model's notes to itself are taken out", steward.drop_asides("Level up. (Note: the player has used 2 points.)\nWait, no, the app says 3.\nRain.").split() == ["Level", "up.", "Rain."])

    days = [say("", before={"tracker": {"scene": {"day": d}}}) for d in ("", "Monday, October 12", "Monday, October 12")]
    st = {"base_prompt": "", "sidebar": {"mode": "player", "fields": ["scene.day"], "custom": []}, "tracker": {**tracker.blank(), "scene": {"day": "Tuesday, October 13"}}, "turns": days}
    check("a date is not a day count: October 13 is the story's second day", clock.day_number(st) == 2 and clock.plain_day("Day 13") == 13)
    st["beats"] = {**beats.default(), "items": [beats.clean_item({"id": "a-1", "title": "One", "text": "x", "field": "scene.day", "value": "1"}), {**beats.clean_item({"id": "a-2", "title": "Two", "text": "Two happens", "field": "scene.day", "value": "2"}), "after": "a1"},
                                              beats.clean_item({"id": "a-7", "title": "Week", "text": "Week over", "field": "scene.day", "value": "7"})]}
    st["beats"]["items"][0]["fired"] = 1
    note = beats.prepare(st, 5)
    check("story events: an old broken link is mended and day events go by the story's days", "DUE NOW" in note and "Two happens" in note and "Week over" not in note, note[-300:])


def test_restart():
    sid = new_story_for_restart()
    s = call("POST", f"/api/stories/{sid}/restart", json={"title": "Again"})["story"]
    check("a restarted story starts with what the character carried at first", [i["name"] for i in s["inventory"]["items"]] == ["Phone"], s["inventory"])


def new_story_for_restart():
    sid = call("POST", "/api/stories", json={"title": "Restart me", "base_prompt": "A town."})["id"]
    s = store.load_story(sid)
    item = lambda n: {"name": n, "qty": 1, "effect": "", "equipped": False}
    s["inventory"] = {**s.get("inventory", {}), "on": True, "items": [item("Phone"), item("Loot")]}
    s["turns"] = [{"role": "user", "text": "Hi"}, {"role": "assistant", "text": "Hello.", "before": {"inventory": {"on": True, "items": [item("Phone")], "last": {}}}}]
    store.save_story(s)
    return sid


def test_menus():
    """Menu commands ("Quests", "Status", "Shop") with a local narrator (app/menus.py)."""
    from app import beats, menus, steward
    cfg = store.load_config()
    saved = json.loads(json.dumps(cfg))
    cfg["providers"] = cfg["providers"] + [{"id": "local", "type": "ollama", "name": "Pretend Ollama", "base_url": "http://127.0.0.1:9", "api_key": ""}]
    cfg.update(num_ctx=8192, max_tokens=1500, local_mode=True, memory_pick="words", ctx_auto=False)
    store.save_config(cfg)
    sid = new_story("Menus", "A keep.\n\n=====\nCHAPTER 9: Player Commands (answer only when asked; commands cost no game time)\n=====\n\n• Quests: active quests with rewards\n"
                    "• Crew (also \"View crew\") – List the crew\n• Shop – Show upgrades with costs\n• Map: places\n\n=====\nCHAPTER 10: Pictures\n=====\n\n• Style: none")
    s = story(sid)
    s["sidebar"] = {"mode": "player", "fields": ["scene.place"], "schema": None, "editable": True, "custom": [
        {"id": "me.quest_log", "label": "Quest log", "kind": "quests", "custom": True}, {"id": "me.skills", "label": "Skills", "kind": "text", "custom": True, "start": "Haggle 2 | Dash"},
        {"id": "me.level", "label": "Level", "kind": "number", "custom": True, "start": "3"}, {"id": "me.hp", "label": "HP", "kind": "text", "custom": True, "start": "40/45"},
        {"id": "chars.bond", "label": "Bond", "kind": "slider", "custom": True, "min": -100, "max": 100}, {"id": "chars.plot", "label": "Plot", "kind": "text", "custom": True, "hidden": True}]}
    s["lore"] = {"on": True, "items": [{"id": "l1", "title": "Skills", "keys": [], "text": "- Haggle: lowers prices.\n- Dash: 5 MP.", "always": False, "on": True, "priority": 5}]}
    s["commands"] = [{"label": "Quests", "kind": "send", "text": "Quests"}, {"label": "Bank", "kind": "send", "text": "Bank"}, {"label": "Wait", "kind": "send", "text": "I wait."}]
    ask = lambda t: {"role": "user", "text": t}
    say = lambda t: {"role": "assistant", "text": t}
    s["turns"] = [ask("I wake."), say("Dawn.\n\n[QUEST UPDATE]\nGet Ready: ACTIVE\n• Wash (0/1)\n• Eat (0/1)\nReward: +10 XP"), ask("I wash."), say("Water.\n\n[QUEST PROGRESS]\n• Wash (1/1) ✓\n\nActive effects:\n- Clean"),
                  ask("I go."), say("The gate.\n\n[QUEST COMPLETED]\n\n• Eat (1/1) ✓\n\n[DAILY QUEST UPDATED: Market Day]\n*Objective 1/5: Reach the gate.*\n*New Objective added: [OPTIONAL] Smile.*"),
                  ask("I look."), say("Stone.\n\n[QUEST PROGRESS]\n[Market Day: 1/5 - Reach the gate (COMPLETED)]\n[Market Day: 2/5 - Smile (IN PROGRESS)]")]
    s["tracker"] = {**tracker.blank(), "chars": {"Mara": {"bond": 40, "plot": "SECRET"}, "Devin": {"bond": 0}}}
    s["tracker"]["scene"]["place"] = "Gate"
    store.save_story(s)
    s = story(sid)
    log = steward.quest_log(s)
    check("quests printed as windows are read", [q["name"] for q in log] == ["Market Day"] and [(o["text"], o["done"]) for o in log[0]["objectives"]] == [("Reach the gate", True), ("Smile", False)], log)
    check("a finished quest window closes its quest", steward.read_quests(s, "[QUEST COMPLETED: Market Day]\n*Reward: +5 XP*", log)[1][0]["status"] == "completed")
    f = lambda t, fr="": (menus.find(s, t, fr) or {}).get("name")
    check("commands are recognised", [f(x) for x in ("Quests", "quests.", "Show my quests", "View crew", "Shop", "Bank")] == ["quests", "quests", "quests", "view crew", "shop", "bank"], [f(x) for x in ("Quests", "quests.", "Show my quests", "View crew", "Shop", "Bank")])
    check("moves and speech are not commands", not any(f(x) for x in ("I wait.", "I open the map and run", '"Quests"', "Mara", "Style", "Wait")) and f("Quests", "say") is None)
    for prov in ("local", "fake"):
        call("PUT", f"/api/stories/{sid}/models", json={"story": {"provider": prov, "model": "m"}, "small": {"provider": prov, "model": "m"}, "recaps": {"provider": prov, "model": "m"}})
        file, n = json.dumps(story(sid), sort_keys=True), len(ASKED)
        out = client.post(f"/api/stories/{sid}/turn", json={"text": "Quests"}).text
        if prov == "local":
            check("Quests is shown by the app, with no AI call", len(ASKED) == n and '"menu"' in out and "Market Day" in out, out[-300:])
            check("Quests leaves the story as it was", json.dumps(story(sid), sort_keys=True) == file)
            for w, want in (("Skills", "Haggle 2: lowers prices."), ("Map", "Gate (you are here)"), ("Status", "40/45"), ("Relationships", "Bond 40")):
                text = client.post(f"/api/stories/{sid}/turn", json={"text": w}).text
                check(f"{w} is shown by the app", len(ASKED) == n and want in text and "SECRET" not in text, text[-300:])
            old, REPLY[0] = REPLY[0], "[SHOP]\n- Rope: 5\n- Lamp: 9"
            before = json.dumps(story(sid)["tracker"], sort_keys=True)
            for _ in (1, 2):
                client.post(f"/api/stories/{sid}/turn", json={"text": "Shop"})
            REPLY[0] = old
            last, s2 = ASKED[-1][1][-1]["content"], story(sid)
            check("a list only the narrator knows is asked for as a list", "MENU COMMAND" in last and "Show upgrades with costs" in last and "Write the next part of the story" not in last, last[-500:])
            check("the same list can be shown twice, whole", [t["text"] for t in s2["turns"][-3::2]] == ["[SHOP]\n- Rope: 5\n- Lamp: 9"] * 2, s2["turns"][-3:])
            check("a list changes no tracker", json.dumps(s2["tracker"], sort_keys=True) == before)
            due = beats.clean_item({"id": "n1", "title": "Bell", "text": "A bell rings.", "field": "next"})
            s2["beats"], n_moves = {**beats.default(), "items": [due]}, beats.moves(s2)
            s2["tracker"]["_spent"] = [{"id": "me.level", "n": 1, "label": "Level"}]
            store.save_story(s2)
            client.post(f"/api/stories/{sid}/turn", json={"text": "Shop"})
            s3 = story(sid)
            check("a list uses up no story event, no spent points and no move", "A bell rings." not in ASKED[-1][1][-1]["content"] and s3["beats"]["items"][0].get("fired") is None and s3["tracker"].get("_spent") and beats.moves(s3) == n_moves, s3["beats"])
            s3["tracker"].pop("_spent")
            store.save_story(s3)
            client.post(f"/api/stories/{sid}/turn", json={"text": "I buy the rope."})
            check("the next move is a story move again", "MENU COMMAND" not in ASKED[-1][1][-1]["content"] and "I buy the rope." in ASKED[-1][1][-1]["content"])
            check("and the story event comes with it", "A bell rings." in ASKED[-1][1][-1]["content"])
        else:
            check("an online narrator still answers by itself", len(ASKED) == n + 1 and '"t": "menu"' not in out, (len(ASKED) - n, out[:300]))
    store.save_config(saved)


TESTS = [("The code", test_code), ("Page and server match", test_page_calls), ("Saving", test_saving), ("Story turns", test_turns),
         ("Pictures and the picture bin", test_pictures), ("Backups", test_backups), ("World clock", test_clock),
         ("Draw sets", test_draw_sets), ("Story warnings", test_warnings), ("Local models' window", test_local_models),
         ("Claude's reply limit", test_reply_limit),
         ("Time-of-day story events", test_clock_events), ("Keeping the picture maker running", test_picture_maker),
         ("Character cards", test_cards), ("Hidden data in story packages", test_pack_hidden), ("Welcome guide", test_welcome),
         ("Local-only play", test_layered), ("Local models", test_local_learning), ("Making up characters", test_invent),
         ("Video", test_video), ("Refused requests", test_refusals), ("Stat points", test_stat_points),
         ("Settings of one story", test_story_settings), ("Side panel tabs", test_panel_tabs),
         ("Bookkeeping for local models", test_steward), ("Menu commands in local play", test_menus), ("Restarting a story", test_restart)]


def run() -> int:
    try:
        for title, test in TESTS:
            GROUP[0] = title
            try:
                test()
            except Exception as e:
                check("this group ran to the end", False, f"{e.__class__.__name__}: {e}  [{traceback.format_exc().strip().splitlines()[-3].strip()}]")
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
    verbose = "-v" in sys.argv
    for title, _ in TESTS:
        mine = [r for r in RESULTS if r[0] == title]
        failed = [r for r in mine if not r[2]]
        print(f"{'OK    ' if not failed else 'FAILED'}  {title}  ({len(mine) - len(failed)} of {len(mine)} checks)")
        for _, name, passed, detail in mine:
            if verbose or not passed:
                print(f"          {'ok ' if passed else 'NOT'}  {name}" + (f"\n               {detail}" if detail else ""))
    bad = sum(not r[2] for r in RESULTS)
    print()
    print(f"All {len(RESULTS)} checks passed. Your stories and settings were not touched." if not bad else
          f"{bad} of {len(RESULTS)} checks failed (listed above). Your stories and settings were not touched.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(run())
