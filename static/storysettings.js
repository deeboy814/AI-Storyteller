// 📝 Story → ⚙ Story settings: everything about how ONE story plays, in one window: adult content, replies, its own writing limits, its look, the side
// panel, the world clock and dice, character sheets, checks, memory and command buttons. The same switches are offered while a new story is made (creator.js).
// Settings for every story live in ⚙ Settings; a story only keeps what it sets differently ("Same as the app" follows the app).

const chkRow = (id, on, title, help) => `<label class="chk top"><input type="checkbox" id="${id}" ${on ? "checked" : ""}><span><b>${title}</b><span class="hint">${help}</span></span></label>`;
const secHead = (title, what) => `<h3>${title} <small class="muted">${what}</small></h3>`;

// ---- the story's switches, shared with the New story window. D = the draft (see creator.js), st = the saved story (null while it is being made)
const storyOptions = {
  draft: (s) => ({
    use_state_block: !s || s.use_state_block !== false, auto_replies: !!(s && s.auto_replies), rule_check: !!(s && s.rule_check), narrator_acts: !!(s && s.narrator_acts),
    code_check: !s || s.code_check !== false, format_fix: !s || s.format_fix !== false, app_status: !!(s && s.app_status),
    clock: (s && s.clock) || { mode: "auto", start: "06:00", minutes: 30 }, commands: s ? (s.commands || []).map((c) => ({ ...c })) : [],
    sheets: { on: !!(s && s.statsheets && s.statsheets.on), auto: !s || !s.statsheets || s.statsheets.auto !== false },   // character sheets for NPCs
    dice: { mode: (s && s.dice && s.dice.mode) || "", scale: (s && s.dice && s.dice.scale) || "hard", difficulty: (s && s.dice && s.dice.difficulty) || "medium" },
  }),
  replies: (D) => `${secHead("Replies", "suggested replies, your character, the status line")}
    ${chkRow("fAutoRep", D.auto_replies, "Suggest three replies after every narrator reply", "Otherwise use the 💡 button. Costs one small call each time.")}
    ${chkRow("fActs", D.narrator_acts, "Let the narrator decide some of my character's routine actions", "Lets the narrator write routine, in-character actions, thoughts and short lines for your character (following an order, a habitual reaction), based on their backstory, stats, skills, quests and the story so far, which keeps replies long and scenes moving. It still follows exactly what you write, and the story prompt says how far it may go. Off: only you decide what your character does or says.")}
    ${chkRow("fAppSt", D.app_status, "Let the app draw the status line (saves the narrator about 100 to 250 words per reply)", "For stories whose replies end with a status line or block (Label: value pairs). The narrator leaves it out; the app writes it from the story's last status block, asking a small helper only which values changed. It switches on once the story has a status block in its recent replies (the first reply is still the narrator's), and does nothing for other formats such as ```Info panels or notification boxes. Untick to go back.")}`,
  world: (D, DICE) => `${secHead("World and dice", "clock, days of the week, dice rolls")}
    <label>World clock <small class="hint">(the app keeps the in-world time and tells the narrator each turn, so the time of day stops drifting)</small></label>
    <div class="grid2 g211"><select id="fClockMode"><option value="auto" ${D.clock.mode === "auto" ? "selected" : ""}>Let the story prompt decide (on when it talks about a clock or a Time value)</option><option value="on" ${D.clock.mode === "on" ? "selected" : ""}>On</option><option value="off" ${D.clock.mode === "off" ? "selected" : ""}>Off</option></select>
      <div><label class="flush">Day starts at</label><input id="fClockStart" type="time" value="${esc(D.clock.start || "06:00")}"></div><div><label class="flush">Minutes per reply</label><input id="fClockMin" type="number" min="1" max="720" value="${esc(String(D.clock.minutes || 30))}"></div></div>
    <label>Days of the week <small class="hint">(the app keeps Monday, Tuesday… and tells the narrator, moving on when a day ends: the Day number, or the clock passing midnight)</small></label>
    <div class="grid2 g21"><select id="fWdMode"><option value="auto" ${(D.clock.weekdays || "auto") === "auto" ? "selected" : ""}>Let the story prompt decide (on when it names days of the week or has a Weekday value)</option><option value="on" ${D.clock.weekdays === "on" ? "selected" : ""}>On</option><option value="off" ${D.clock.weekdays === "off" ? "selected" : ""}>Off</option></select>
      <select id="fWdStart"><option value="">Day 1 is: what the prompt says (else Monday)</option>${["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"].map((d) => `<option value="${d}" ${D.clock.start_day === d ? "selected" : ""}>Day 1 is a ${d}</option>`).join("")}</select></div>
    <label>Dice <small class="hint">(the app rolls a d20 plus your stat's bonus against a difficulty and the narrator must play out the result. The 🎲 Check… button in ⚡ always rolls on any move you type)</small></label>
    <div class="grid2 g21"><select id="fDiceMode"><option value="" ${!D.dice.mode ? "selected" : ""}>Automatic rolls: let the story prompt decide (on when it mentions rolls, checks or dice)</option><option value="auto" ${D.dice.mode === "auto" ? "selected" : ""}>Automatic rolls: the app rolls for risky actions</option><option value="manual" ${D.dice.mode === "manual" ? "selected" : ""}>Only when I press 🎲</option><option value="off" ${D.dice.mode === "off" ? "selected" : ""}>Never roll</option></select>
      <select id="fDiceDiff" title="How hard an automatic roll usually is (the number to beat)">${Object.entries(DICE.difficulties).map(([k, v]) => `<option value="${esc(k)}" ${D.dice.difficulty === k ? "selected" : ""}>Usual roll: ${esc(k)} (${v})</option>`).join("")}</select></div>
    <label>Game difficulty <small class="hint">(how much your stats are worth on a roll)</small></label>
    <select id="fDiceScale">${Object.entries(DICE.scales).map(([k, v]) => `<option value="${esc(k)}" ${D.dice.scale === k ? "selected" : ""}>${esc(v.label)}</option>`).join("")}</select>
    <div class="hint" id="fDiceHint"></div>`,
  sheets: (D, isNew) => `${secHead("Character sheets", "stats and notes for the people you meet")}
    ${chkRow("fSheets", D.sheets.on, "Character sheets for NPCs", "Gives each non-player character a sheet (stats, notes and a picture of your own). The narrator is sent a character's sheet whenever they are in the scene." + (isNew ? " Switch it on and the Cast tab gets a sheet box for each premade character." : " The sheets themselves are on each character's page in 🎭 Cast."))}
    ${chkRow("fSheetsAuto", D.sheets.auto, "Let the narrator keep the sheets up to date", "Only matters when character sheets are on: the narrator adds a hidden line when a stat changes.")}`,
  checks: (D, st) => `${secHead("Checks", "what the app looks for in every reply")}
    ${chkRow("fCode", D.code_check, "Check each reply's format and numbers in the app (free)", "The app itself (no AI, no cost) flags a status line printed twice or not last, labels missing, Day, XP or Lives moving the wrong way, XP past the next level's total, stat points changed without you spending them, and a number change with no status line. It only runs when the story prompt shows a status line. Flags appear under the reply with a one-click Fix.")}
    ${chkRow("fFix", D.format_fix, "Tidy each reply's status line (free)", "When the story prompt describes a status line: an earlier copy of it in the same reply is removed, and it is moved to the end when the prompt says it is the last line. What was done is noted under the reply (the original wording is kept in the turn's data). Lines inside a code block are left alone.")}
    ${chkRow("fRuleChk", D.rule_check, "Check each reply against this story's rules", "The small helper AI reads the story prompt and the reply and flags clear slips (a missing status line, a quest without its notice, points spent for you). A flagged reply gets a one-click fix. Costs one small call per reply (it reads the whole story prompt).")}
    <div id="fCheckOk">${storyOptions.checkOk(st)}</div>`,
  checkOk: (st) => !st || !(st.check_ok || []).length ? "" : `<details class="okchecks"><summary>Warnings you marked as fine (${st.check_ok.length})</summary>${st.check_ok.map((x, i) => `<div class="okrow"><span>${esc(x.text)}</span><button type="button" data-okn="${i}">Warn again</button></div>`).join("")}<div class="hint">“Fine” also covers the same warning with different numbers. “Warn again” works right away, without pressing Save.</div></details>`,
  commands: (D) => `${secHead("Command buttons", "your own row of buttons above the input box")}
    <div class="hint">One per line: <b>Label | what it sends</b>. Start the text with <b>@edit</b> to put it in the box instead of sending, or write just <b>@points</b> to open the stat-points window, which needs no AI call.</div>
    <textarea class="short" id="fCmds" rows="4" aria-label="Command buttons" placeholder="Status | Show my status&#10;Shop | Open the shop&#10;Assign points | @points">${esc(cmdsToText(D.commands))}</textarea>`,
  state: (D) => chkRow("fState", D.use_state_block, "Let the narrator fill the side panel with a hidden block", "The narrator adds a short block to each reply that only the app reads. Turn off if your prompt prints its own status panel."),
  bind(st, DICE) {
    const hint = () => { $("fDiceHint").textContent = (DICE.scales[$("fDiceScale").value] || {}).hint || ""; };
    $("fDiceScale").onchange = hint; hint();
    const okBind = () => document.querySelectorAll("#fCheckOk [data-okn]").forEach((b) => b.onclick = async () => {
      try {
        const fresh = await api(`/stories/${st.id}/checks/ok?key=${encodeURIComponent(st.check_ok[+b.dataset.okn].key)}`, { method: "DELETE" });
        st.check_ok = fresh.check_ok || [];
        if (story && story.id === st.id) { story = fresh; renderNarrativeKeepScroll(); }
        $("fCheckOk").innerHTML = storyOptions.checkOk(st); const d = $("fCheckOk").querySelector("details"); if (d) d.open = true; okBind();
      } catch (e) { alert(e.message); }
    });
    if (st) okBind();
  },
  collect: () => ({
    ...($("fState") ? { use_state_block: $("fState").checked } : {}), auto_replies: $("fAutoRep").checked, rule_check: $("fRuleChk").checked, narrator_acts: $("fActs").checked, code_check: $("fCode").checked,
    format_fix: $("fFix").checked, app_status: $("fAppSt").checked, commands: cmdsFromText($("fCmds").value),
    dice: { mode: $("fDiceMode").value, scale: $("fDiceScale").value, difficulty: $("fDiceDiff").value }, sheets: { on: $("fSheets").checked, auto: $("fSheetsAuto").checked },
    clock: { mode: $("fClockMode").value, start: $("fClockStart").value || "06:00", minutes: +$("fClockMin").value || 30, weekdays: $("fWdMode").value, start_day: $("fWdStart").value },
  }),
};

// ---- the side panel of the open story
const sidePanelHtml = () => `
  <div class="field"><label>What the side panel shows</label><select id="sbMode"><option value="prompt">Leave it to the prompt author</option><option value="player">I choose the fields</option><option value="ai">Let the AI decide</option></select><div class="hint" id="sbHint"></div></div>
  <div id="sbFields"></div><div id="sbCustom"></div><div id="sbAi"></div>
  <div class="field"><label>Tabs</label><select id="sbTabsMode"><option value="">Same as the app</option><option value="own">This story's own tabs</option></select><div class="hint" id="sbTabsHint"></div></div>
  <div id="sbTabs"></div>
  <label class="chk top"><input type="checkbox" id="sbEditable"><span><b>Let me edit the side panel's values by hand</b><span class="hint">Adds a ✎ button to the side panel, for imports whose numbers came out wrong or any value you want to correct. Works right away, without pressing Save. The AI still updates the values after each reply.</span></span></label>`;
const sidePanelTail = () => `<div class="actions left"><button id="sbBuild" title="Forget the panel's values and read them again from the whole story (corrects a panel that went wrong)">Re-read the story and rebuild</button><span class="hint" id="sbNote"></span></div>`;
let sbTabsEd = null;
// The built-in fields that start ticked. The older kinds (your status, bonds, thoughts…) are ticked only where the player chose them or the story fills them in.
function panelTicks(sb) {
  if (sb.mode === "player" || (sb.mode === "prompt" && (sb.custom || []).length)) return sb.fields || [];
  return TRACKER_FIELDS.filter((f) => ((sb.fields || []).includes(f.id) && !f.legacy) || (f.legacy && hasValue(f))).map((f) => f.id);
}
function fieldTicksHtml(ticked) {      // the tick list; the older kinds are listed only when they are in use
  const offer = TRACKER_FIELDS.filter((f) => !f.legacy || ticked.includes(f.id));
  return [["scene", "Scene"], ["me", "You"], ["chars", "Characters"]].map(([g, t]) => [t, offer.filter((f) => f.id.startsWith(g + "."))]).filter(([, l]) => l.length)
    .map(([t, l]) => `<div class="sbgroup"><b>${t}</b>${l.map((f) => `<label class="chk"><input type="checkbox" data-f="${f.id}" ${ticked.includes(f.id) ? "checked" : ""}> ${esc(f.label)}</label>`).join("")}</div>`).join("");
}
function bindSidePanel() {
  const HINTS = { prompt: "Shows whatever the story prompt's own status panel or state block provides, and nothing extra.", player: "Shows only the fields you tick. Read from the story's status panel when it writes one; otherwise the AI reads each reply (one small background call).", ai: "The AI reads your story prompt, decides what is worth tracking, and updates it after each reply (one small background call)." };
  const sb = story.sidebar || { mode: "prompt", fields: [] }, note = (t) => { if ($("sbNote")) $("sbNote").textContent = t; };
  $("sbMode").value = sb.mode;
  $("sbEditable").checked = !!sb.editable;
  $("sbEditable").onchange = async (e) => { try { const r = await api(`/stories/${story.id}/sidebar/editable`, { method: "PUT", body: { on: e.target.checked } }); story.sidebar = r.sidebar; renderSidebar(); } catch (err) { e.target.checked = !e.target.checked; alert(err.message); } };
  $("sbFields").innerHTML = fieldTicksHtml(panelTicks(sb));
  sbTrk = trackerEditor($("sbCustom"), sb.custom || [], () => ({ storyId: story.id }));
  const drawAi = () => {
    $("sbAi").innerHTML = `${(sb.schema || []).length ? '<div class="hint">The AI decided to track:</div><ul class="sbl">' + sb.schema.map((f) => `<li><b>${esc(f.label)}</b> <small>${esc(f.id)} · ${esc(f.kind)}${f.options ? " · " + esc(f.options.join("/")) : ""}${f.kind === "slider" ? ` · ${f.min}–${f.max}` : ""}</small></li>`).join("") + "</ul>" : '<div class="hint">The AI will decide when you save.</div>'}<div class="actions left"><button id="sbRedo">Let the AI decide again</button></div>`;
    $("sbRedo").onclick = async (e) => {
      e.target.disabled = true; note("Reading your story prompt…");
      try { story = await api(`/stories/${story.id}/sidebar/schema`, { method: "POST" }); sb.schema = story.sidebar.schema; sb.mode = "ai"; if ($("sbMode")) { $("sbMode").value = "ai"; drawAi(); draw(); note("Decided."); } renderSidebar(); }
      catch (err) { note(err.message); if ($("sbRedo")) $("sbRedo").disabled = false; }
    };
  };
  const draw = () => {
    const m = $("sbMode").value, own = m === "player" || (m === "prompt" && sbTrk && sbTrk.get().length);   // a story that has its own trackers keeps showing them in "prompt" mode
    $("sbHint").textContent = HINTS[m] + (m === "prompt" && own ? " This story has its own trackers, so they still show and the AI keeps them updated." : "");
    $("sbFields").classList.toggle("hidden", !own); $("sbCustom").classList.toggle("hidden", !own); $("sbAi").classList.toggle("hidden", m !== "ai");
    if (sbTabsEd) sbTabsEd.redraw();
  };
  const shown = () => {      // the trackers as this window has them now, saved or not
    const m = $("sbMode").value, own = sbTrk ? sbTrk.get() : [];
    if (m === "ai") return sb.schema || [];
    return m === "player" || own.length ? TRACKER_FIELDS.filter((f) => document.querySelector(`#sbFields input[data-f="${f.id}"]:checked`)).concat(own) : TRACKER_FIELDS.filter((f) => !f.legacy || hasValue(f));
  };
  sbTabsEd = tabsEditor($("sbTabs"), sb.tabs || tabLayout(), shown);
  $("sbTabsMode").value = sb.tabs ? "own" : "";
  const tabsMode = () => {
    const own = $("sbTabsMode").value === "own"; $("sbTabs").classList.toggle("hidden", !own);
    $("sbTabsHint").textContent = own ? "Tick the tabs you want, rename or move them, and press What it shows to choose what is on each. ＋ Make a tab adds one of your own. A usual tab stays hidden while it has nothing to show. This changes only what you see; the narrator still knows every value."
      : "Uses the tabs set for every story in ⚙ Settings → Story defaults.";
  };
  $("sbTabsMode").onchange = tabsMode; tabsMode();
  $("sbFields").addEventListener("change", () => sbTabsEd.redraw()); $("sbCustom").addEventListener("change", () => sbTabsEd.redraw());
  drawAi(); $("sbMode").onchange = draw; draw();
  $("sbBuild").onclick = async (e) => { e.target.disabled = true; note("Building…"); try { story = await api(`/stories/${story.id}/sidebar/build?fresh=true`, { method: "POST" }); renderSidebar(); note("Done."); } catch (err) { note(err.message); } if ($("sbBuild")) $("sbBuild").disabled = false; };
}
// The side panel's choices as the server wants them, or null when nothing changed (a save rebuilds the panel).
function sidePanelChange() {
  const mode = $("sbMode").value, fields = [...document.querySelectorAll("#sbFields input:checked")].map((i) => i.dataset.f), was = panelTicks(story.sidebar || {}), old = story.sidebar || {}, custom = sbTrk ? sbTrk.get() : (old.custom || []);
  const strip = (l) => JSON.stringify((l || []).map((f) => [f.label, f.scope || f.id.split(".")[0], f.kind, String(f.min ?? ""), String(f.max ?? ""), String(Array.isArray(f.options) ? f.options.join(",") : f.options || "").replace(/\s*,\s*/g, ",").trim(), !!f.hidden, String(f.start ?? ""), f.counts && f.counts_unit === "days" ? "days" : "", f.unit || "", f.note || "", String(Array.isArray(f.levels) ? f.levels.join(",") : f.levels || "").replace(/\s+/g, ""), String(f.max_level ?? ""), String(((l || []).find((h) => h.id && h.id === f.counts) || {}).label || f.counts || "").toLowerCase(), (Array.isArray(f.spend_on) ? f.spend_on.map((x) => ((l || []).find((h) => h.id === x) || {}).label || x).join(",") : String(f.spend_on || "")).toLowerCase().replace(/\s+/g, ""), String(f.spend_cap ?? "")]));
  return mode !== old.mode || JSON.stringify([...fields].sort()) !== JSON.stringify([...was].sort()) || strip(custom) !== strip(old.custom) ? { mode, fields, custom } : null;
}

// ---- this story's own values for app-wide settings ("" = the same as the app)
const PREF_WORDS = { low: "low", medium: "medium", high: "high", every: "after every reply", off: "off", small: "small", large: "large", true: "on", false: "off" };
function prefSelect(key, options, appValue) {
  const own = (story.prefs || {})[key], word = options.find(([v]) => String(v) === String(appValue));
  return `<select data-pref="${key}"><option value="">Same as the app (${esc(word ? word[1].toLowerCase() : PREF_WORDS[appValue] || appValue)})</option>${options.map(([v, l]) => `<option value="${esc(String(v))}" ${own !== undefined && String(own) === String(v) ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>`;
}
function prefNumber(key, appValue, attrs) {
  const own = (story.prefs || {})[key];
  return `<input type="number" data-pref="${key}" ${attrs} value="${own ?? ""}" placeholder="Same as the app (${esc(String(appValue))})">`;
}
const prefField = (label, control, help = "") => `<div class="field"><label>${label}</label>${control}${help ? `<div class="hint">${help}</div>` : ""}</div>`;
const LOOK_DEFAULT = { bg: "#12111c", text: "#e8e5f2" };       // the built-in colours, written out: a story can use them while the app has others
function lookHtml() {
  const p = story.prefs || {}, own = p.ui_bg || p.ui_text, same = (x) => (x.bg || LOOK_DEFAULT.bg) === (p.ui_bg || "") && (x.text || LOOK_DEFAULT.text) === (p.ui_text || "");
  const hit = own ? THEME_PRESETS.findIndex(same) : -1;
  return `${secHead("Look", "colours, text size, font, backdrop")}
    <div class="hint">Shown right away; Save keeps it. Leave a box on “Same as the app” to follow ⚙ Settings → Appearance.</div>
    <div class="grid2">${prefField("Colours", `<select id="lkPreset"><option value="">Same as the app</option>${THEME_PRESETS.map((x, i) => `<option value="${i}" ${hit === i ? "selected" : ""}>${esc(x.name)}</option>`).join("")}<option value="own" ${own && hit < 0 ? "selected" : ""}>My own colours…</option></select>`)}
      ${prefField("Text size", prefSelect("ui_size", TEXT_SIZES, config.ui_size || 100))}
      ${prefField("Story font", prefSelect("ui_font", STORY_FONTS, config.ui_font || "serif"))}</div>
    <div class="grid2 ${own && hit < 0 ? "" : "hidden"}" id="lkOwn">${prefField("Background", `<input type="color" id="lkBg" value="${p.ui_bg || LOOK_DEFAULT.bg}">`)}${prefField("Text", `<input type="color" id="lkText" value="${p.ui_text || LOOK_DEFAULT.text}">`)}<div class="hint" id="lkContrast"></div></div>
    <div class="grid2">${prefField("Two-tone text", prefSelect("ui_twotone", [["true", "On: dim narration, bright speech"], ["false", "Off"]], !!config.ui_twotone))}
      ${prefField("Backdrop on the sides", prefSelect("ui_backdrop", [["true", "Show"], ["false", "Hide"]], !!config.ui_backdrop), "The picture itself: 🖼 Art → Backgrounds.")}<div></div></div>`;
}
function collectPrefs() {
  const out = {};
  document.querySelectorAll("#modalCard [data-pref]").forEach((e) => { if (e.value === "") return; out[e.dataset.pref] = e.type === "number" || e.dataset.pref === "ui_size" ? +e.value : e.value === "true" ? true : e.value === "false" ? false : e.value; });
  const k = $("lkPreset").value;
  if (k === "own") { out.ui_bg = $("lkBg").value; out.ui_text = $("lkText").value; }
  else if (k !== "") { out.ui_bg = THEME_PRESETS[+k].bg || LOOK_DEFAULT.bg; out.ui_text = THEME_PRESETS[+k].text || LOOK_DEFAULT.text; }
  return out;
}
function bindLook() {
  const show = () => {
    const own = $("lkPreset").value === "own"; $("lkOwn").classList.toggle("hidden", !own);
    if (own) { const r = contrastRatio(hex2rgb($("lkBg").value), hex2rgb($("lkText").value)); $("lkContrast").innerHTML = r < 3 ? `<span class="bad">⚠ Low contrast (${r.toFixed(1)}:1): the text may be hard to read.</span>` : `Contrast ${r.toFixed(1)}:1`; }
    applyTheme(config, story, collectPrefs());
  };
  $("lkPreset").onchange = show; $("lkBg").oninput = show; $("lkText").oninput = show;
  document.querySelectorAll('#modalCard [data-pref^="ui_"]').forEach((e) => e.onchange = show);
  onModalClose = () => { onModalClose = null; applyTheme(config); };        // leaving without saving undoes the preview
  if ($("lkPreset").value === "own") show();
}

async function showStorySettings() {
  if (!story) return;
  if (!TRACKER_FIELDS.length) TRACKER_FIELDS = await api("/tracker-fields");
  let DICE = { scales: {}, difficulties: {} }; try { DICE = await api("/dice-options"); } catch (e) { /* the dice lists stay empty */ }
  config = await api("/config");
  const D = storyOptions.draft(story), sid = story.id;
  modal(`<h2>⚙ Story settings</h2>
    <p class="hint">For “${esc(story.title)}” only. Settings for every story are in ⚙ Settings.</p>
    <div class="stpane" id="ssPane">
      ${secHead("Content", "adult content")}
      ${chkRow("sNsfw", story.nsfw, "Adult (NSFW) content", "Allows explicit content between adult characters in the narration. Off by default and set per story. It also lets scene pictures and portraits show adult content between adults (covers and backdrops stay safe for work). Online picture services (Gemini, OpenAI, Grok) usually refuse explicit images; a local model in ComfyUI is what allows them. Your AI provider's own rules still apply.")}
      <div class="hint">Violence, challenge, point of view, language and things to leave out are under 🎙 Narration.</div>
      ${storyOptions.replies(D)}
      ${secHead("Writing", "creativity, longest reply, thinking")}
      <div class="hint">Leave a box empty, or on “Same as the app”, to follow ⚙ Settings.</div>
      <div class="grid2">${prefField("Creativity (temperature)", prefNumber("temperature", config.temperature, 'step="0.05" min="0" max="2"'), "Lower (0.5) = focused, higher (1.1) = more surprising. Claude's newer models and ChatGPT's reasoning models ignore it.")}
        ${prefField("Longest reply", prefNumber("max_tokens", config.max_tokens, 'step="128" min="256"'), "tokens (about ¾ of a word each). Replies stop here. For the length to aim for, see 🎙 Narration → Reply length.")}<div></div></div>
      <div class="grid2">${prefField("Claude's thinking", prefSelect("claude_thinking", [["false", "Lowest available"], ["true", "On (more tokens)"]], !!config.claude_thinking))}
        ${prefField("Claude's effort", prefSelect("claude_effort", [["low", "Low"], ["medium", "Medium"], ["high", "High"]], config.claude_effort || "low"))}<div></div></div>
      ${lookHtml()}
      ${secHead("Side panel", "what it shows and who fills it")}
      ${sidePanelHtml()}${storyOptions.state(D)}${sidePanelTail()}
      ${storyOptions.world(D, DICE)}
      ${storyOptions.sheets(D, false)}
      ${storyOptions.checks(D, story)}
      ${secHead("Memory", "when to summarize, key events")}
      <div class="hint">A long, slow story may need more kept word for word; a quick one can do with less. To read or edit what is remembered, open the 🧠 Memory tab.</div>
      <div class="grid2">${prefField("Summarize when history exceeds", prefNumber("summarize_when", config.summarize_when || 24, 'min="6" step="2"'), "messages")}
        ${prefField("…keeping this many recent", prefNumber("keep_recent", config.keep_recent || 10, 'min="2" step="2"'), "messages, word for word")}<div></div></div>
      <div class="grid2">${prefField("Key events log", prefSelect("events_mode", [["every", "After every reply"], ["off", "Off (only what you write)"]], config.events_mode || "every"))}
        ${prefField("Character history the narrator sees", prefSelect("char_memory_size", [["small", "Small (cheapest)"], ["medium", "Medium"], ["large", "Large (most detail)"]], config.char_memory_size || "medium"))}<div></div></div>
      ${storyOptions.commands(D)}
    </div>
    <div class="actions sticky"><span class="hint" id="ssNote"></span><span class="grow"></span><button id="mClose">Cancel</button><button class="primary" id="mSave">Save</button></div>`);
  $("modalCard").classList.add("tall");
  storyOptions.bind(story, DICE); bindSidePanel(); bindLook();
  collapsify($("ssPane"));
  $("mClose").onclick = closeModal;
  $("mSave").onclick = async () => {
    const o = storyOptions.collect(), bar = sidePanelChange(), prefs = collectPrefs(), tabs = $("sbTabsMode").value === "own" ? sbTabsEd.get() : null, edited = sbTrk ? sbTrk.get() : [];
    $("mSave").disabled = true; $("ssNote").textContent = "Saving…";
    try {
      const { sheets, ...rest } = o;
      let fresh = await api(`/stories/${sid}/settings`, { method: "PUT", body: { ...rest, statsheets: sheets, nsfw: $("sNsfw").checked, prefs } });
      if (bar) fresh = await api(`/stories/${sid}/sidebar`, { method: "PUT", body: bar });
      const had = (fresh.sidebar || {}).tabs || null, now = tabs && savedTabs(tabs, edited, (fresh.sidebar || {}).custom);
      if (now ? !had || !sameTabs(now, had) : had) fresh.sidebar = (await api(`/stories/${sid}/sidebar/tabs`, { method: "PUT", body: { tabs: now } })).sidebar;
      if (story && story.id === sid) story = fresh;
      closeModal(); renderAll(); applyTheme(config);
    } catch (err) { $("ssNote").textContent = err.message; $("mSave").disabled = false; }
  };
}
