// 🔎 Find a setting: type a word, press the result, and the right window opens at the right place with the setting marked.
// Each entry: [id of the control, its name, where it is, how to open that window, extra search words]. `story` entries need an open story.
const FIND_PLACES = {
  ai: ["⚙ Settings → AI models", () => showSettings("AI")], def: ["⚙ Settings → Story defaults", () => showSettings("Story")], mem: ["⚙ Settings → Memory & cost", () => showSettings("Memory")],
  look: ["⚙ Settings → Appearance", () => showSettings("Appearance")], phone: ["⚙ Settings → Phone & tablet", () => showSettings("Phone")], local: ["⚙ Settings → Local models", () => showSettings("Local")],
  backup: ["⚙ Settings → Backup & updates", () => showSettings("Backup")],
  ss: ["📝 Story → ⚙ Story settings", () => showStoryHub("Settings"), true], narr: ["📝 Story → 🎙 Narration", () => showStoryHub("Narration"), true], text: ["📝 Story → Story", () => showStoryHub("Story"), true],
  smem: ["📝 Story → 🧠 Memory", () => showStoryHub("Memory"), true], beats: ["📝 Story → 📅 Beats", () => showStoryHub("Beats"), true],
  art: ["🖼 Art → Style & options", () => showArtHub("Style"), true], back: ["🖼 Art → Backgrounds", () => showArtHub("Backgrounds"), true], makers: ["🖼 Art → Picture makers", () => showArtHub("Makers")],
  avatar: ["🧰 → Avatar", () => showPlayer(), true], notes: ["🧰 → Avatar → User notes", () => showPlayer("Notes"), true], voices: ["🧰 → Voices", () => showVoices(), true], exp: ["🧰 → Export", () => showExport(), true],
  cast: ["🧰 → Cast", () => showCast(), true], lonly: ["💻 Local (story header)", () => showLocalOnly(), true], use: ["💲 Usage", () => showUsage()],
};
const FIND_INDEX = [
  ["aiPick", "Which AI does what (narrator, recaps, small jobs, replies)", "ai", "model provider claude chatgpt gemini grok ollama narrator helper"], ["sGuide", "Welcome guide", "ai", "setup start restore"],
  ["sThink", "Claude's thinking", "ai", "reasoning effort"], ["sEffort", "Claude's effort", "ai", "thinking low high"], ["sHead", "Room for hidden thinking", "ai", "tokens headroom"], ["provs", "Providers and API keys", "ai", "key openrouter service url"],
  ["sTemp", "Creativity (temperature), all stories", "def", "random"], ["sMax", "Longest reply, all stories", "def", "length tokens cut off"], ["sbDefault", "Side panel for new stories", "def", "tracker default"], ["sTabsBox", "Side panel tabs, all stories", "def", "status relations cast items quests custom tab hide"], ["artStyleBox", "Art style for new stories", "def", "default picture look"], ["sAvLib", "Avatar library", "def", "reuse character player"],
  ["sBudD", "Spending limit", "mem", "budget cost money day month dollars"], ["sWhen", "Summarize when, all stories", "mem", "history memory recent"], ["sEvents", "Key events log, all stories", "mem", "character memory"], ["sCharMem", "Character memory", "mem", "key events cards"], ["sCharMemSize", "How much character history the narrator sees", "mem", "memory size"], ["sDigest", "Turn digests", "mem", "one-line summary"], ["sPull", "Bring back older events that match the scene", "mem", "recall memory"],
  ["sCache", "Claude prompt caching", "mem", "cost cheaper"], ["sTtl", "Cache lifetime", "mem", "caching hour"], ["sWarm", "Keep the cache warm", "mem", "caching away"],
  ["uiBg", "Colours, all stories", "look", "theme dark light background text sepia"], ["uiSize", "Text size, all stories", "look", "font bigger zoom"], ["uiFont", "Story font, all stories", "look", "serif sans"], ["uiTwo", "Two-tone story text", "look", "dialogue narration dim"], ["uiBackdrop", "Backdrop on the sides", "look", "background picture"], ["uiDim", "Darken the backdrop", "look", "dim"], ["uiSee", "Main screen see-through", "look", "transparent"],
  ["sLan", "Play from a phone or tablet", "phone", "network wifi lan pin"], ["sLanRestart", "Let phones restart the app", "phone", "lan"],
  ["rtStatus", "What is running now, free memory", "local", "vram video memory gpu"], ["sLocal", "Local-model mode", "local", "ollama steadier"], ["sCtxAuto", "Context size", "local", "window tokens ollama measure num_ctx"], ["sLayout", "Layered prompt", "local", "classic ollama"], ["sMemPick", "Long-term memories (local models)", "local", "recall words"], ["sRtText", "Load and unload local models automatically", "local", "ollama vram"], ["sKeep", "Unload an idle model after", "local", "keep alive"],
  ["bkDownload", "Back up everything", "backup", "save zip copy"], ["bkDays", "Automatic backups", "backup", "schedule days folder"], ["bkFile", "Restore a backup", "backup", "undo"], ["sStorage", "Storage and deleted stories", "backup", "disk clean space trash"], ["sUpd", "Check for updates", "backup", "version github"], ["sBugReport", "Report a bug", "backup", "problem error"],
  ["sNsfw", "Adult content", "ss", "nsfw explicit"], ["fAutoRep", "Suggest three replies after every reply", "ss", "suggestions"], ["fActs", "Let the narrator act for my character", "ss", "routine actions"], ["fAppSt", "App-drawn status line", "ss", "status panel"],
  ["pref:temperature", "Creativity, this story", "ss", "temperature"], ["pref:max_tokens", "Longest reply, this story", "ss", "length tokens"], ["pref:claude_thinking", "Claude's thinking, this story", "ss", "effort reasoning"], ["lkPreset", "Colours, this story", "ss", "look theme"], ["pref:ui_size", "Text size, this story", "ss", "font bigger look"], ["pref:ui_font", "Font, this story", "ss", "look serif"], ["pref:ui_backdrop", "Backdrop, this story", "ss", "look background"],
  ["sbMode", "Side panel: what it shows", "ss", "trackers fields stats"], ["sbTabsMode", "Side panel tabs of this story", "ss", "status relations cast items quests custom tab hide"], ["sbEditable", "Edit the side panel by hand", "ss", "values correct"], ["fState", "Hidden state block", "ss", "side panel"], ["fClockMode", "World clock", "ss", "time of day"], ["fWdMode", "Days of the week", "ss", "weekday monday"], ["fDiceMode", "Dice rolls", "ss", "check d20 random"], ["fDiceScale", "Game difficulty (dice)", "ss", "easy hard stats"],
  ["fSheets", "Character sheets for NPCs", "ss", "stats notes"], ["fCode", "Check each reply's format and numbers", "ss", "warnings"], ["fFix", "Tidy each reply's status line", "ss", "format"], ["fRuleChk", "Check replies against the story's rules", "ss", "warnings"], ["pref:summarize_when", "Summarize when, this story", "ss", "memory history"], ["pref:events_mode", "Key events log, this story", "ss", "memory"], ["fCmds", "Command buttons", "ss", "custom buttons shortcut"],
  ["style:pov", "Point of view", "narr", "first second third person you"], ["style:tense", "Tense", "narr", "past present"], ["style:language", "Language", "narr", "translate spanish french"], ["style:prose", "Writing style", "narr", "vivid plain literary"], ["style:length", "Reply length", "narr", "short long paragraphs"], ["style:tone", "Tone", "narr", "grim light comedy horror"], ["style:pacing", "Pacing", "narr", "slow fast"], ["style:challenge", "Challenge", "narr", "difficulty hard easy death stakes"], ["style:initiative", "Who moves the plot", "narr", "initiative events lead"], ["style:violence", "Violence", "narr", "gore blood"], ["style:sarcasm", "Sarcasm", "narr", "snark humour"], ["style:fourth_wall", "Fourth wall", "narr", "meta"], ["style:avoid", "Things to leave out", "narr", "avoid never lines ban"],
  ["uNotes", "User notes for the narrator", "notes", "instructions standing"], ["av_name", "Your character", "avatar", "player name appearance"], ["fPrompt", "Story prompt", "text", "world rules edit"], ["fTitle", "Title and description", "text", "rename"], ["mPins", "Pinned facts", "smem", "correct remember"], ["mSum", "Memory summary", "smem", "edit rebuild"], ["mBackups", "Backups of this story", "smem", "restore"], ["", "Story beats and day locks", "beats", "events schedule"],
  ["artDir", "Art direction", "art", "style picture look"], ["artNeg", "Negative prompt", "art", "avoid pictures"], ["artAuto", "Auto-illustrate", "art", "scene pictures draw automatically"], ["artPort", "Character portraits above lines", "art", "mood pictures"], ["artPsize", "Portrait size", "art", "picture"], ["artOutfits", "Outfits", "art", "clothes"], ["artSceneWhere", "Where scene pictures show", "art", "banner side panel"], ["artSceneGap", "Turns between scene pictures", "art", "how often"], ["artNow", "Who you are talking to, in the side panel", "art", "card portrait"], ["artInvent", "Make up looks for new characters", "art", "invent"],
  ["bdAuto", "Backgrounds that follow the scene", "back", "backdrop automatic"], ["mkPick", "Which AI draws pictures", "makers", "image model comfyui"], ["iprovs", "Picture services and API keys", "makers", "image key comfyui checkpoint lora"], ["sRtComfy", "Start and stop ComfyUI automatically", "makers", "vram"], ["sReuse", "Reuse character art across stories", "makers", "reference"], ["imgBgOn", "Separate picture maker for backgrounds", "makers", "places"], ["vidSecEvery", "Video settings", "makers", "animate"],
  ["vRate", "Read-aloud voices and speed", "voices", "speech tts sound"], ["xText", "Export the story", "exp", "text page package share print"], ["", "Characters, relationships and gallery", "cast", "npc people"], ["loModel", "Play this story on this computer only", "lonly", "local offline ollama"], ["", "Usage and prices", "use", "cost tokens money"],
];
function findControl(id) {
  const [kind, key] = id.includes(":") ? id.split(":") : ["", id];
  return kind ? document.querySelector(`#modalCard [data-${kind}="${key}"]`) : $(id);
}
// Open the window a setting is in, unfold the sections around it and mark it.
async function openSetting(id, place) {
  const hit = FIND_INDEX.find((x) => (id ? x[0] === id : x[2] === place)); if (!hit) return;
  if (modalDirty && !confirm("Leave without saving the changes on this page?")) return;
  modalDirty = false; storyNav = null; artBack = null;
  $("modalCard").innerHTML = "";            // else the window that was open before is searched, before the new one is there
  await FIND_PLACES[hit[2]][1]();
  if (!id) return;
  for (let i = 0; i < 40; i++) {            // some windows fill in after they open
    const el = findControl(id);
    if (el) {
      for (let d = el.closest("details"); d; d = d.parentElement.closest("details")) d.open = true;
      const box = el.closest(".field, label.chk") || el;
      box.scrollIntoView({ block: "center" }); box.classList.add("found"); setTimeout(() => box.classList.remove("found"), 2600);
      if (!el.disabled && el.focus) el.focus({ preventScroll: true });
      return;
    }
    await new Promise((r) => setTimeout(r, 100));
  }
}
function showFindSetting() {
  if (modalDirty && !confirm("Leave without saving the changes on this page?")) return;
  storyNav = null; artBack = null;
  if (onModalClose) onModalClose();
  modal(`<h2>🔎 Find a setting</h2><input id="fsQ" type="search" placeholder="Type a word: font, dice, budget, voice…" autocomplete="off" aria-label="Find a setting">
    <div id="fsList" class="fslist"></div><div class="actions"><button id="mClose">Close</button></div>`);
  const draw = () => {
    const words = $("fsQ").value.toLowerCase().split(/\s+/).filter(Boolean);
    const rows = FIND_INDEX.map((x, i) => [x, i]).filter(([x]) => story || !FIND_PLACES[x[2]][2]).map(([x, i]) => {
      const name = x[1].toLowerCase(), all = (name + " " + x[3] + " " + FIND_PLACES[x[2]][0]).toLowerCase();
      return [x, i, words.every((w) => all.includes(w)) ? words.filter((w) => name.includes(w)).length : -1];
    }).filter((r) => r[2] >= 0).sort((a, b) => b[2] - a[2] || a[1] - b[1]);
    $("fsList").innerHTML = rows.map(([x, i]) => `<button type="button" class="fsrow" data-i="${i}"><b>${esc(x[1])}</b><small>${esc(FIND_PLACES[x[2]][0])}</small></button>`).join("") || `<p class="hint">Nothing matches.${story ? "" : " Open a story to search its own settings too."}</p>`;
    document.querySelectorAll("#fsList .fsrow").forEach((b) => b.onclick = () => { modalDirty = false; const x = FIND_INDEX[+b.dataset.i]; openSetting(x[0], x[2]); });
  };
  $("modalCard").oninput = $("modalCard").onchange = null;       // typing here is not an unsaved change
  $("fsQ").oninput = draw;
  $("fsQ").onkeydown = (e) => { if (e.key === "Enter") { const b = document.querySelector("#fsList .fsrow"); if (b) b.click(); } };
  $("mClose").onclick = closeModal; draw(); $("fsQ").focus();
}
