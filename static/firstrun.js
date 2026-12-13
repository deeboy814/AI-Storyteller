// Welcome guide (first-time setup). Shown once on a new install, again from ⚙ Settings → AI models, and after a whole-app restore.
// It is context sensitive: it looks at what this install already has (stories, backups in the backup folder, API keys, Ollama, ComfyUI, the graphics card)
// and at the story the player picks (its length, stats and dice, adult content, pictures), and suggests a narrator and, if wanted, a picture maker to match.
// Steps: 1 how to start (restore / example / prompt / package / save / later) → 2 the story itself (when there is one to give) → 3 narrator → 4 pictures →
// 5 spending and backups, then it opens the story. Every choice stays changeable in Settings, and the story's own set-up window still asks who you play.
const FR = { w: null };

async function maybeFirstRun(tries = 0) {
  if (!config) return;
  const restored = !!localStorage.getItem("frAfterRestore");
  if (!restored && config.setup_done) return;
  if (!$("modal").classList.contains("hidden")) {     // another window is open (a restored story's own set-up, for example): wait for it to close
    if (tries < 600) setTimeout(() => maybeFirstRun(tries + 1), 1000);
    return;
  }
  if (restored) { localStorage.removeItem("frAfterRestore"); return showWelcome({ reconnect: true }); }
  return showWelcome();
}

// ---------- reading a story prompt for the suggestions (no AI used) ----------
function frAnalyze(text, st = null) {
  const t = text || "", words = (t.match(/\S+/g) || []).length, tokens = Math.round(t.length / 4);
  const hits = (re) => (t.match(re) || []).length;
  const game = hits(/\b(HP|XP|mana|level(?:s|ed)? ?up|stat(?:s|istics)?|dice|d20|d6|roll(?:s|ed)?|strength|dexterity|agility|skill points?|inventory|quest(?:s)?|gold)\b/gi) >= 3
    || !!(st && (((st.sidebar || {}).custom || []).length || (st.dice && st.dice.mode && st.dice.mode !== "off")));
  const adultHint = hits(/\b(nsfw|explicit|18\+|adult content|erotic|smut)\b/gi) > 0;
  const pictured = !!(st && ((st.cast || []).some((c) => Object.keys(c.moods || {}).length) || st.cover)) || hits(/^#+\s*(images?|portraits?)\b/gim) > 0;
  return { words, tokens, game, adultHint, pictured };
}
// The Context size a local model needs for this prompt: room for the prompt, some history and the reply
function frCtxNeed(tokens) {
  const want = tokens + 3000;
  return [8192, 12288, 16384, 24576, 32768, 49152, 65536].find((n) => n >= want) || 65536;
}

// ---------- the guide ----------
async function showWelcome(opts = {}) {
  const w = FR.w = {
    step: opts.reconnect ? "ai" : "start", reconnect: !!opts.reconnect, mode: opts.reconnect ? "browse" : null,
    title: "", prompt: "", nsfw: false, story: null, wantPics: null, pick: null, picPick: null, adv: null,
    localMode: !!config.local_mode, raiseCtx: true, budget: config.budget_monthly || 0, backupDays: config.backup_auto_days || 3, backupDir: config.backup_dir || "",
    stories: [], backups: null, examples: [], opts: null,
  };
  try { w.stories = (await api("/stories")).sort((a, b) => b.updated - a.updated); } catch (e) { /* shown as no stories */ }
  try { w.backups = await api("/backup/status"); } catch (e) { /* the restore step can still take a .zip */ }
  try { w.examples = await api("/examples"); } catch (e) { /* examples are a convenience */ }
  frRender();
}

function frClose(markDone) {
  if (markDone) frMarkDone().catch(() => {});
  FR.w = null; closeModal();
}
async function frMarkDone(extra) {
  config.setup_done = true;
  if (extra) Object.assign(config, extra);
  config = await api("/config", { method: "PUT", body: config });
}
const frSteps = (w) => (w.reconnect ? ["ai", "pics"] : ["start", ...(["prompt", "pack", "restore"].includes(w.mode) ? ["story"] : []), "ai", "pics", "finish"]);
function frHeader(w, title, sub) {
  const all = frSteps(w), i = Math.max(0, all.indexOf(w.step === "prompt" || w.step === "pack" || w.step === "restore" ? "story" : w.step));
  return `<h2>${title}</h2><div class="frprog">${all.map((s, n) => `<span class="${n < i ? "done" : n === i ? "on" : ""}"></span>`).join("")}<small class="hint">Step ${i + 1}${w.step === "start" ? "" : ` of ${all.length}`}</small></div>${sub ? `<p class="hint">${sub}</p>` : ""}`;
}
function frNav(backTo, nextLabel, nextId = "frNext", extra = "") {
  return `<div class="actions sticky"><button id="frLater" title="Close the guide. It opens again next time until you finish or press “Don't show again”.">Later</button>${FR.w && !FR.w.reconnect ? '<button id="frNever" title="Close the guide for good. You can open it again from ⚙ Settings → AI models.">Don\'t show again</button>' : ""}<span style="flex:1"></span>${extra}${backTo ? `<button id="frBack">← Back</button>` : ""}${nextLabel ? `<button class="primary" id="${nextId}">${nextLabel}</button>` : ""}</div>`;
}
function frBindNav(backTo) {
  if ($("frLater")) $("frLater").onclick = () => frClose(false);
  if ($("frNever")) $("frNever").onclick = () => frClose(true);
  if ($("frBack")) $("frBack").onclick = () => { FR.w.step = backTo; frRender(); };
}
function frGo(step) { FR.w.step = step; frRender(); }

function frRender() {
  const w = FR.w; if (!w) return;
  ({ start: frStart, prompt: frPrompt, pack: frPack, restore: frRestore, ai: frAI, pics: frPics, finish: frFinish }[w.step] || frStart)();
}

// ---- 1. how do you want to start? ----
function frStart() {
  const w = FR.w, n = w.stories.length, bk = (w.backups && w.backups.backups || []).filter((b) => !b.damaged && !b.name.includes("before-restore"));
  const ex = (id) => w.examples.find((e) => e.id === id);
  const choice = (id, icon, title, sub, tag = "") => `<button type="button" class="frchoice" data-go="${id}"><span class="ic">${icon}</span><span><b>${title}</b>${tag ? ` <span class="frtag">${tag}</span>` : ""}<small>${sub}</small></span></button>`;
  const items = [];
  if (n) items.push(choice("continue", "▶", `Continue “${esc(w.stories[0].title)}”`, `You have ${n} stor${n === 1 ? "y" : "ies"}. Check the AI choices, then carry on where you left off.`));
  items.push(choice("restore", "♻", "Restore my stories from a backup", bk.length ? `Found ${bk.length} backup${bk.length === 1 ? "" : "s"} in the backup folder. Or pick a backup .zip, or point to a folder on another drive.` : "Pick a backup .zip, or point to the backup folder you copied from your old computer.", !n && bk.length ? "found" : ""));
  if (ex("lantern-market")) items.push(choice("example", "🏮", "Try the example story: The Lantern Market", esc(ex("lantern-market").blurb), n ? "" : "quickest"));
  items.push(choice("prompt", "📝", "Start from a story prompt", "Paste a prompt you already have (from this app or another one), write one, or start from the example prompt."));
  items.push(choice("pack", "📦", "Open a story package (.zip)", "A ready-made story someone shared, or one you exported."));
  items.push(choice("import", "📥", "Continue a story played somewhere else", "Bring over a summary or the whole text of a game from another app. You choose the AI first, because it reads the save."));
  items.push(choice("browse", "⚙", "Just set up the AI for now", "Choose the narrator and pictures, and pick a story later from the Home screen."));
  modal(`${frHeader(w, w.stories.length ? "Set up AI Storyteller" : "Welcome to AI Storyteller", "Pick how you want to begin. The guide then suggests an AI that suits that story and this computer. Nothing here is final: everything stays changeable in ⚙ Settings.")}
    <div class="frchoices">${items.join("")}</div>
    ${frNav(null, null)}`);
  frBindNav(null);
  document.querySelectorAll(".frchoice").forEach((b) => b.onclick = async () => {
    const go = b.dataset.go; w.mode = go;
    if (go === "continue") { w.story = await api("/stories/" + w.stories[0].id).catch(() => null); return frGo("ai"); }
    if (go === "example") {
      b.disabled = true; b.querySelector("small").textContent = "Adding the example story…";
      try { w.story = await api("/examples/lantern-market/import", { method: "POST" }); w.stories.unshift(w.story); } catch (err) { alert("Could not add the example: " + err.message); b.disabled = false; return; }
      return frGo("ai");
    }
    if (go === "import" || go === "browse") return frGo("ai");
    frGo(go);   // prompt, pack, restore
  });
}

// ---- 2a. a story prompt ----
function frPrompt() {
  const w = FR.w, hasEx = w.examples.some((e) => e.id === "lighthouse-keepers");
  modal(`${frHeader(w, "Your story prompt", "The prompt is what the narrator reads every turn: the world, the characters, the rules and the writing style. Paste one, or start from the example. You can add a cast, an opening scene, trackers and more later in 📝 Story.")}
    <label>Title</label><input id="frTitle" maxlength="120" value="${esc(w.title)}" placeholder="e.g. The Lighthouse Keepers">
    <label>Story prompt</label><textarea id="frPrompt" rows="12" placeholder="The world, the characters, the rules and the writing style. {{user}} or {user} stands for your character.">${esc(w.prompt)}</textarea>
    <div class="actions" style="justify-content:flex-start;flex-wrap:wrap">${hasEx ? '<button type="button" id="frEx">Use the example prompt</button>' : ""}<label class="btnlike" title="Load a .txt or .md file">Load a file…<input type="file" id="frFile" accept=".txt,.md,text/plain,text/markdown" hidden></label><span class="hint" id="frSeen"></span></div>
    <label class="chk top"><input type="checkbox" id="frNsfw" ${w.nsfw ? "checked" : ""}><span><b>This story has adult (18+) content</b><span class="hint">Only used to suggest an AI that allows it (many online services refuse explicit scenes). The story's own set-up window asks again, and it can be changed any time.</span></span></label>
    ${frNav("start", "Next: choose the narrator →")}`);
  frBindNav("start");
  const seen = () => {
    const a = frAnalyze($("frPrompt").value), bits = [];
    if (a.words) bits.push(`About ${a.words.toLocaleString()} words (≈${a.tokens.toLocaleString()} tokens)`);
    if (a.game) bits.push("uses stats, dice or items");
    if (a.pictured) bits.push("written with pictures in mind");
    if (a.adultHint && !$("frNsfw").checked) bits.push("mentions adult content: tick the box below if it applies");
    $("frSeen").textContent = bits.join(" · ");
  };
  $("frPrompt").oninput = seen; seen();
  if ($("frEx")) $("frEx").onclick = async () => {
    try { const e = await api("/examples/lighthouse-keepers/prompt"); $("frPrompt").value = e.prompt; if (!$("frTitle").value.trim()) $("frTitle").value = e.title; seen(); }
    catch (err) { alert(err.message); }
  };
  $("frFile").onchange = async (e) => {
    const f = e.target.files[0]; if (!f) return;
    $("frPrompt").value = await f.text();
    if (!$("frTitle").value.trim()) $("frTitle").value = f.name.replace(/\.[^.]+$/, "").replace(/[-_]+/g, " ");
    seen(); e.target.value = "";
  };
  $("frNext").onclick = () => {
    w.title = $("frTitle").value.trim(); w.prompt = $("frPrompt").value.trim(); w.nsfw = $("frNsfw").checked;
    if (!w.prompt) { alert("Paste or write a story prompt first (or press Back and pick another way to start)."); return; }
    if (!w.title) w.title = (w.prompt.match(/^#\s*(.+)$/m) || [])[1] || "My story";
    frGo("ai");
  };
}

// ---- 2b. a story package ----
function frPack() {
  const w = FR.w;
  modal(`${frHeader(w, "Open a story package", "Pick the package's .zip file. It is added as a new story with its cast, pictures, trackers and everything else it carries.")}
    <div class="actions" style="justify-content:flex-start"><label class="btnlike primary">Choose a .zip…<input type="file" id="frZip" accept=".zip,application/zip" hidden></label><span class="hint" id="frZipNote"></span></div>
    ${frNav("start", null)}`);
  frBindNav("start");
  $("frZip").onchange = async (e) => {
    const f = e.target.files[0]; if (!f) return;
    try {
      w.story = await uploadZip("/api/stories/import-pack", f, (pct) => { $("frZipNote").textContent = pct < 100 ? `Uploading ${pct}%…` : "Unpacking…"; });
      w.stories.unshift(w.story);
      (w.story.import_notes || []).forEach((n) => alert(n));
      frGo("ai");
    } catch (err) { $("frZipNote").textContent = "Could not import it: " + err.message; e.target.value = ""; }
  };
}

// ---- 2c. restore from a backup ----
function frRestore() {
  const w = FR.w, st = w.found || w.backups || { dir: "", backups: [] };
  const fmt = (n) => (n > 1e9 ? (n / 1e9).toFixed(2) + " GB" : n > 1e6 ? (n / 1e6).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1e3)) + " KB");
  const rows = (st.backups || []).filter((b) => !b.damaged);
  modal(`${frHeader(w, "Restore from a backup", "Brings back your stories, pictures, avatars, libraries and settings from a backup made by this app. Your settings come back too, so after the restore the guide only asks for anything missing (API keys are not in a backup unless you ticked “Include API keys”).")}
    <h3>A backup .zip</h3>
    <div class="hint">A file made with <b>Download a backup</b> (or <b>Download .zip</b> in the backup list). Automatic backups are <code>storyteller-backup-….json</code> files instead: use the folder box below for those.</div>
    <div class="actions" style="justify-content:flex-start"><label class="btnlike">Choose a backup .zip…<input type="file" id="frBkZip" accept=".zip,application/zip" hidden></label></div>
    <h3>A backup folder</h3>
    <div class="hint">Type where it is on this computer: the backup folder itself (copied whole, with its <code>storyteller-files</code> folder), or simply your old AI Storyteller folder. The app looks in its <code>data/backups/full</code> and a few folders below.</div>
    <div class="aiKey"><input id="frBkDir" value="${esc(w.bkTyped || st.dir || "")}" placeholder="/media/you/Backup/storyteller or D:\\Backups\\storyteller"><button type="button" id="frBkLook">Look for backups</button></div>
    <div id="frBkList">${rows.length ? `<div class="bklist">${rows.map((b) => `<div class="bkrow" data-name="${esc(b.name)}"><span><b>${esc(new Date(b.when * 1000).toLocaleString())}</b>${b.name.includes("before-restore") ? " · safety copy made before a restore" : ""}<small>${b.kind === "zip" ? "Full .zip" : "Restores"} ${fmt(b.bytes)}</small></span><button type="button" class="primary">Restore</button></div>`).join("")}</div>` : `<div class="hint">No backups found in <code>${esc(w.bkTyped || st.dir || "")}</code>${w.bkTyped ? " or the folders below it" : ""}.</div>`}${w.found && w.found.dir ? `<div class="hint">Found in <code>${esc(w.found.dir)}</code>.</div>` : ""}</div>
    <p class="hint" id="frBkNote"></p>
    ${frNav("start", null)}`);
  frBindNav("start");
  const done = (j) => {
    $("frBkNote").textContent = `Restored ${j.files} files (${j.stories} stories). Reloading…`;
    if (j.damaged) alert(`${j.damaged} file(s) in that backup were missing or damaged and were not restored.`);
    localStorage.setItem("frAfterRestore", "1");      // after the reload: check the AI the restored stories use still works here
    setTimeout(() => location.reload(), 1200);
  };
  const busy = (on) => document.querySelectorAll("#modalCard button, #modalCard input").forEach((x) => (x.disabled = on));
  $("frBkZip").onchange = async (e) => {
    const f = e.target.files[0]; if (!f) return;
    busy(true); $("frBkNote").textContent = "Restoring… (a safety copy of the current data is saved first)";
    try {
      const r = await fetch("/api/backup/restore", { method: "POST", headers: { "content-type": "application/zip" }, body: f });
      const j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(j.detail || "Restore failed");
      done(j);
    } catch (err) { $("frBkNote").textContent = err.message; busy(false); e.target.value = ""; }
  };
  $("frBkLook").onclick = async () => {
    const dir = $("frBkDir").value.trim(); if (!dir) return;
    $("frBkLook").disabled = true; $("frBkNote").textContent = "Looking…";
    try { w.found = await api("/backup/find?folder=" + encodeURIComponent(dir)); w.bkTyped = dir; }
    catch (err) { $("frBkNote").textContent = err.message; $("frBkLook").disabled = false; return; }
    frRestore();
  };
  $("frBkList").onclick = async (e) => {
    const btn = e.target.closest("button"), row = btn && btn.closest(".bkrow"); if (!row) return;
    if (!confirm("Restore this backup? A safety copy of the current data is saved first. Files with the same names are replaced; nothing else is deleted.")) return;
    busy(true); btn.textContent = "Restoring…"; $("frBkNote").textContent = "Restoring… (a safety copy is saved first)";
    const from = w.found && w.found.dir ? "?folder=" + encodeURIComponent(w.found.dir) : "";
    try { done(await api(`/backup/saved/${encodeURIComponent(row.dataset.name)}/restore${from}`, { method: "POST" })); }
    catch (err) { $("frBkNote").textContent = err.message; btn.textContent = "Restore"; busy(false); }
  };
}

// ---- 3. the narrator ----
function frTextProv(id) { return ((FR.w.opts || {}).text || []).find((p) => p.id === id); }
function frBest(p, tiers) { for (const t of tiers) { const m = p.models.find((x) => x.tier === t); if (m) return m; } return p.models[0]; }
function frLocalBest(p, small) {
  const ok = p.models.filter((m) => ["fits", "partial", "cpu"].includes(m.fit));
  ok.sort((a, b) => (a.fit !== "fits") - (b.fit !== "fits") || (small ? a.size_gb - b.size_gb : b.size_gb - a.size_gb));
  return ok[0] || null;
}
// What the guide knows about the story the player chose (nothing yet for "import" and "browse")
function frStoryInfo() {
  const w = FR.w, s = w.story;
  const text = w.mode === "prompt" ? w.prompt : s ? s.base_prompt || "" : "";
  return { text, nsfw: w.mode === "prompt" ? w.nsfw : !!(s && s.nsfw), a: frAnalyze(text, s), title: w.mode === "prompt" ? w.title : s ? s.title : "" };
}
function frNarratorIdeas() {
  const w = FR.w, o = w.opts, info = frStoryInfo(), ideas = [], seen = new Set();
  const add = (provider, model, label, why, tags = []) => {
    const k = provider + "|" + model; if (!model || seen.has(k)) return; seen.add(k);
    ideas.push({ provider, model, label, why, tags });
  };
  const online = o.text.filter((p) => !p.local && p.ready), local = o.text.find((p) => p.local && p.ready);
  const cur = (w.story && w.story.models && w.story.models.story) || (config.default_models || {}).story;
  const curP = cur && frTextProv(cur.provider);
  if (curP && curP.ready && curP.models.some((m) => m.id === cur.model)) add(cur.provider, cur.model, w.story && w.story.models && w.story.models.story ? "This story's current narrator" : "Your current choice", "Already set up and working.", ["current"]);
  const lb = local && frLocalBest(local, false);
  const adultFirst = info.nsfw;
  if (adultFirst) {   // explicit stories: the permissive and private options first
    if (lb) add(local.id, lb.id, "Local, private and uncensored by a service", `Runs on your own graphics card: free, nothing leaves this computer, no service rules. ${lb.size_gb} GB, ${FIT_LABEL[lb.fit] || ""}.`, ["adult ok", "free"]);
    const x = online.find((p) => p.id === "xai");
    if (x) add(x.id, frBest(x, ["top", "balanced", "budget"]).id, "Grok", "The online service most willing to write adult scenes (its own rules still apply).", ["adult ok"]);
  }
  const rec = o.recommended.story;
  if (rec) add(rec.provider, rec.model, "Recommended for this computer", rec.why, ["recommended"]);
  for (const p of online) {
    const m = frBest(p, info.a.game ? ["top", "balanced"] : ["balanced", "top", "budget"]);
    if (m) add(p.id, m.id, p.name + (m.tier === "top" ? " · flagship" : " · balanced"), m.tier === "top" ? "Best quality this service offers; costs more per turn." : "Good quality at a moderate cost per turn.");
  }
  if (lb) add(local.id, lb.id, "Free and private: on this computer", `The biggest installed local model that runs well here (${lb.size_gb} GB). Weaker than the big online models, but free.`, ["free"]);
  return ideas.slice(0, 5);
}
function frStoryNotes(pick) {
  const w = FR.w, info = frStoryInfo(), out = [], p = pick && frTextProv(pick.provider), local = p && p.local;
  if (info.nsfw && pick && !local && pick.provider !== "xai") out.push("This story has adult content. Claude, ChatGPT and Gemini often refuse or soften explicit scenes; a local model or Grok is the safer pick.");
  if (info.a.game && pick) {
    const m = p && p.models.find((x) => x.id === pick.model);
    if (m && m.tier === "budget") out.push("This story tracks stats and numbers. Budget models (Haiku, nano, Flash-Lite, fast) often get numbers such as XP wrong: a Balanced or Flagship narrator does better.");
    if (local && m && m.size_gb && m.size_gb < 8) out.push("This story tracks stats and numbers, which small local models often get wrong. A bigger model, or an online one, will keep the numbers straighter.");
  }
  if (local && info.a.tokens) {
    const need = frCtxNeed(info.a.tokens);
    if (need > (config.num_ctx || 8192)) out.push(`The story prompt is about ${info.a.tokens.toLocaleString()} tokens. A local model needs a Context size of about ${need.toLocaleString()} to read it with room for the story so far (now ${(config.num_ctx || 8192).toLocaleString()}). Bigger needs more video memory.`);
  }
  return out;
}
function frKeyBoxes(provs) {
  return provs.map((p) => `<div class="aiKey"><b style="min-width:80px">${esc(p.name)}</b><input type="password" data-frkey="${esc(p.id)}" placeholder="Paste your ${esc(p.name)} API key"><button type="button" data-frsave="${esc(p.id)}">Save key</button>${p.key_help ? `<small class="frkeyhelp">Get one: ${esc(p.key_help)}</small>` : ""}</div>`).join("");
}
function frBindKeys(reload) {
  document.querySelectorAll("[data-frsave]").forEach((b) => b.onclick = async () => {
    const v = document.querySelector(`[data-frkey="${b.dataset.frsave}"]`).value.trim(); if (!v) return;
    b.disabled = true; b.textContent = "Checking…";
    try { await api("/provider-key", { method: "POST", body: { provider: b.dataset.frsave, api_key: v } }); FR.w.opts = null; reload(); }
    catch (err) { alert(err.message); b.disabled = false; b.textContent = "Save key"; }
  });
}
async function frLoadOpts(refresh) {
  const w = FR.w;
  if (!w.opts || refresh) w.opts = await api("/model-options" + (refresh ? "?refresh=true" : ""));
  return w.opts;
}
async function frAI() {
  const w = FR.w;
  modal(`${frHeader(w, w.reconnect ? "Your stories are back" : "Who narrates?")}<div class="hint">Looking at this computer and the AI services you can use…</div>`);
  try { await frLoadOpts(); } catch (err) { modal(`<h2>Who narrates?</h2><p class="hint">Could not read the AI options: ${esc(err.message)}</p>${frNav(null, null)}`); frBindNav(null); return; }
  if (FR.w !== w || w.step !== "ai") return;
  const o = w.opts, info = frStoryInfo(), ideas = frNarratorIdeas();
  if (!w.pick || !ideas.some((i) => i.provider === w.pick.provider && i.model === w.pick.model)) w.pick = ideas[0] ? { provider: ideas[0].provider, model: ideas[0].model } : null;
  const noKey = o.text.filter((p) => !p.local && !p.has_key), ol = o.text.find((p) => p.local);
  const storyLine = info.title ? `For <b>${esc(info.title)}</b>${info.a.words ? ` (about ${info.a.words.toLocaleString()} words${info.a.game ? ", stats and dice" : ""}${info.nsfw ? ", adult content" : ""})` : ""}. ` : "";
  const back = w.reconnect ? null : w.mode === "prompt" ? "prompt" : "start";
  const pickedLocal = w.pick && (frTextProv(w.pick.provider) || {}).local;
  modal(`${frHeader(w, w.reconnect ? "Your stories are back" : "Who narrates?", w.reconnect
      ? `Restored ${w.stories.length} stor${w.stories.length === 1 ? "y" : "ies"}. Check that the narrator works on this computer. API keys are not part of a backup unless you ticked “Include API keys”, so paste any that are missing.`
      : `${storyLine}The narrator writes every turn, so it matters most for quality. These suggestions fit this story and this computer (<b>${esc(o.hardware.summary)}</b>).`)}
    ${o.notes.map((n) => `<div class="hint" style="color:var(--gold)">⚠ ${esc(n)}</div>`).join("")}
    ${ideas.length ? `<div class="suopts frsu">${ideas.map((i, n) => `<label class="suopt"><input type="radio" name="frNar" value="${n}" ${w.pick && i.provider === w.pick.provider && i.model === w.pick.model ? "checked" : ""}><span><b>${esc(i.label)}</b>${i.tags.map((t) => ` <span class="frtag">${esc(t)}</span>`).join("")}<br><small>${esc((frTextProv(i.provider) || {}).name || i.provider)} · ${esc(i.model)}</small><small class="hint" style="display:block">${esc(i.why)}</small></span></label>`).join("")}</div>`
      : `<div class="aiBox"><b>Connect an AI first.</b><div class="hint">Nothing can write the story yet. Paste an API key for an online service below (a few cents per turn, billed by the company), or install Ollama for free local models.</div></div>`}
    <div id="frNotes">${frStoryNotes(w.pick).map((n) => `<div class="budgetnote warn">⚠ ${esc(n)}</div>`).join("")}</div>
    ${pickedLocal ? `<label class="chk top"><input type="checkbox" id="frLocal" ${w.localMode || !config.setup_done ? "checked" : ""}><span><b>Turn on Local-model mode</b><span class="hint">Steadier writing from small local models: keeps each request inside the model's window, folds older history into the summary sooner and runs helper jobs one at a time. Settings → Local models.</span></span></label>` : ""}
    ${pickedLocal && info.a.tokens && frCtxNeed(info.a.tokens) > (config.num_ctx || 8192) ? `<label class="chk top"><input type="checkbox" id="frCtx" ${w.raiseCtx ? "checked" : ""}><span><b>Raise Context size to ${frCtxNeed(info.a.tokens).toLocaleString()}</b><span class="hint">Needs more video memory. Lower it later in ⚙ Settings → Story &amp; narration if replies get slow.</span></span></label>` : ""}
    <details class="fold" ${ideas.length ? "" : "open"}><summary>${ideas.length ? "Add another AI service" : "Connect an AI"}</summary>
      ${noKey.length ? frKeyBoxes(noKey) : '<div class="hint">Every online service already has a key.</div>'}
      ${ol && !ol.ready ? `<div class="hint" style="margin-top:8px"><b>Free local models (Ollama):</b> ${esc(ol.error || "no models installed yet.")} Install it from ollama.com${o.install.length ? `, then in a terminal run <code>${esc(o.install[0].command)}</code> (${o.install[0].size_gb} GB, ${esc(o.install[0].note)})` : ""}, and press Re-scan.</div>` : ""}
      <div class="actions" style="justify-content:flex-start"><button type="button" id="frRescan">Re-scan this computer</button></div>
    </details>
    <details class="fold" id="frAdvBox"><summary>Choose each job myself (narrator, helpers, suggested replies)</summary><div id="frAdv"></div></details>
    ${frNav(back, w.pick || w.adv ? "Next: pictures →" : null)}`);
  frBindNav(back);
  document.querySelectorAll('input[name="frNar"]').forEach((r) => r.onchange = () => {
    const i = ideas[+r.value]; w.pick = { provider: i.provider, model: i.model }; w.adv = null; keepTicks(); frAI();
  });
  const keepTicks = () => { if ($("frLocal")) w.localMode = $("frLocal").checked; if ($("frCtx")) w.raiseCtx = $("frCtx").checked; };
  frBindKeys(() => frAI());
  $("frRescan").onclick = async () => { $("frRescan").disabled = true; try { await frLoadOpts(true); } catch (e) { /* shown on the next render */ } frAI(); };
  $("frAdvBox").ontoggle = () => {
    if (!$("frAdvBox").open || w.adv) return;
    const init = { ...(config.default_models || {}), ...(w.story && w.story.models || {}) };
    if (w.pick) init.story = w.pick;
    w.adv = mountAIChooser($("frAdv"), { initial: init, roles: ["story", "recaps", "small", "replies"] });
  };
  if ($("frNext")) $("frNext").onclick = async () => {
    keepTicks();
    if (w.adv && $("frAdvBox").open) { await w.adv.ready; w.advChoice = w.adv.get(); } else w.advChoice = null;
    frGo("pics");
  };
}
// The helper AI that goes with the chosen narrator: the same service's budget model, or a small local model when the narrator is local
function frHelperFor(pick) {
  const o = FR.w.opts, p = pick && frTextProv(pick.provider);
  if (!p) return o.recommended.recaps || null;
  if (p.local) { const m = frLocalBest(p, true); return m ? { provider: p.id, model: m.id } : { ...pick }; }
  const m = frBest(p, ["budget", "balanced", "top"]);
  return m ? { provider: p.id, model: m.id } : { ...pick };
}

// ---- 4. pictures ----
async function frPics() {
  const w = FR.w;
  try { await frLoadOpts(); } catch (err) { alert("Could not read the AI options: " + err.message); return; }
  if (FR.w !== w || w.step !== "pics") return;
  const o = w.opts, info = frStoryInfo();
  if (w.wantPics === null) w.wantPics = info.a.pictured || !!(w.story && w.story.models && w.story.models.images);
  const ready = o.images.filter((p) => p.ready), comfy = o.images.find((p) => p.local);
  const ideas = [];
  const narLocal = w.pick && (frTextProv(w.pick.provider) || {}).local;
  const best = (p) => { const ids = p.models.map((m) => m.id); return (o.recommended.images && o.recommended.images.provider === p.id) ? o.recommended.images.model : (p.default_model && ids.includes(p.default_model) ? p.default_model : ids[0]); };
  const order = info.nsfw ? ready.sort((a, b) => (b.local - a.local)) : ready.sort((a, b) => ((o.recommended.images || {}).provider === b.id) - ((o.recommended.images || {}).provider === a.id));
  for (const p of order) {
    const why = p.local ? "Free and private: draws on your own graphics card, and the only kind that draws adult pictures." : `${p.name} draws online, billed per picture. Usually refuses explicit pictures.`;
    const tags = [...((o.recommended.images || {}).provider === p.id ? ["recommended"] : []), ...(p.local ? ["free"] : []), ...(info.nsfw && p.local ? ["adult ok"] : [])];
    ideas.push({ provider: p.id, model: best(p), label: p.name, why, tags });
  }
  if (!w.picPick || !ideas.some((i) => i.provider === w.picPick.provider)) w.picPick = ideas[0] ? { provider: ideas[0].provider, model: ideas[0].model } : null;
  const noKey = o.images.filter((p) => !p.local && !p.has_key);
  const vramNote = narLocal && w.picPick && (o.images.find((p) => p.id === w.picPick.provider) || {}).local
    ? (() => { const m = frTextProv(w.pick.provider).models.find((x) => x.id === w.pick.model); const sz = (m && m.size_gb) || 0; return sz + 7 > (o.hardware.vram_gb || 0) ? `A local narrator (~${sz} GB) and local pictures (~7 GB) won't both fit in ${o.hardware.vram_gb} GB of video memory, so they take turns, which is slower.` : ""; })() : "";
  modal(`${frHeader(w, "Pictures", "The app can draw character portraits and scene pictures. Stories play fine without them, and you can turn them on later in 🖼 Art.")}
    <div class="suopts frsu">
      <label class="suopt"><input type="radio" name="frPic" value="0" ${!w.wantPics ? "checked" : ""}><span><b>Text only for now</b><small class="hint" style="display:block">No picture maker. Portraits that come with a story package still show.</small></span></label>
      <label class="suopt"><input type="radio" name="frPic" value="1" ${w.wantPics ? "checked" : ""}><span><b>Yes, draw pictures</b>${info.a.pictured ? ' <span class="frtag">this story uses pictures</span>' : ""}<small class="hint" style="display:block">Portraits for the cast, and scene pictures when you ask (🎨) or automatically.</small></span></label>
    </div>
    <div id="frPicBox" class="${w.wantPics ? "" : "hidden"}">
      <h3>Which picture maker?</h3>
      ${ideas.length ? `<div class="suopts frsu">${ideas.map((i, n) => `<label class="suopt"><input type="radio" name="frPm" value="${n}" ${w.picPick && w.picPick.provider === i.provider ? "checked" : ""}><span><b>${esc(i.label)}</b>${i.tags.map((t) => ` <span class="frtag">${esc(t)}</span>`).join("")}<br><small>${esc(i.model)}</small><small class="hint" style="display:block">${esc(i.why)}</small></span></label>`).join("")}</div>`
        : '<div class="hint">No picture maker is ready yet. Paste a key below (Gemini, ChatGPT or Grok also draw pictures with the same key), or start ComfyUI.</div>'}
      ${info.nsfw && !ready.some((p) => p.local) ? '<div class="budgetnote warn">⚠ This story has adult content: online picture services refuse explicit pictures. Use ComfyUI on your own graphics card for those.</div>' : ""}
      ${vramNote ? `<div class="budgetnote warn">⚠ ${esc(vramNote)}</div><label class="chk top"><input type="checkbox" id="frRt" ${w.rtAuto !== false ? "checked" : ""}><span><b>Load and unload local models automatically</b><span class="hint">The app loads the narrator or the picture model when it is needed and frees the video memory for the other. ⚙ Settings → Local models.</span></span></label>` : ""}
      <details class="fold" ${ideas.length ? "" : "open"}><summary>Add another picture maker</summary>
        ${noKey.length ? frKeyBoxes(noKey) : ""}
        ${comfy && !comfy.ready ? `<div class="hint" style="margin-top:8px"><b>ComfyUI (free, local):</b> ${esc(comfy.error || "not ready.")} ${o.hardware.vram_gb >= 6 ? "Start it, then press Re-scan. 🖼 Picture makers on the Home screen can also start and stop it." : ""}</div>` : ""}
        <div class="actions" style="justify-content:flex-start"><button type="button" id="frRescan">Re-scan this computer</button></div>
      </details>
    </div>
    ${frNav("ai", w.reconnect ? "Save" : "Next →")}`);
  frBindNav("ai");
  document.querySelectorAll('input[name="frPic"]').forEach((r) => r.onchange = () => { w.wantPics = r.value === "1"; $("frPicBox").classList.toggle("hidden", !w.wantPics); });
  document.querySelectorAll('input[name="frPm"]').forEach((r) => r.onchange = () => { const i = ideas[+r.value]; w.picPick = { provider: i.provider, model: i.model }; frPics(); });
  frBindKeys(() => frPics());
  $("frRescan").onclick = async () => { $("frRescan").disabled = true; try { await frLoadOpts(true); } catch (e) { /* shown on the next render */ } frPics(); };
  $("frNext").onclick = () => { w.rtAuto = $("frRt") ? $("frRt").checked : null; return w.reconnect ? frSave() : frGo("finish"); };
}

// ---- 5. spending, backups, then start ----
function frModels() {
  const w = FR.w, m = w.advChoice ? { ...w.advChoice } : { story: w.pick, recaps: frHelperFor(w.pick) };
  const had = (config.default_models || {}).recaps, hadP = had && frTextProv(had.provider);
  if (!w.advChoice && w.reconnect && hadP && hadP.ready && hadP.models.some((x) => x.id === had.model)) m.recaps = had;   // after a restore: keep the helper the player had, if it works here
  if (w.wantPics && w.picPick) m.images = w.picPick;
  return Object.fromEntries(Object.entries(m).filter(([, v]) => v));
}
function frFinish() {
  const w = FR.w, m = frModels(), online = Object.values(m).some((c) => c.provider && !((frTextProv(c.provider) || (w.opts.images.find((p) => p.id === c.provider) || {})).local));
  const go = { prompt: "Create & play", example: "Open the story", pack: "Open the story", continue: "Open the story", import: "Next: import my save…", browse: "Finish" }[w.mode] || "Finish";
  modal(`${frHeader(w, "Almost done", "")}
    ${online ? `<h3>A spending warning</h3>
    <div class="hint">Online AI services charge by use, typically a few cents per turn. The app keeps an estimate in 💲 Usage and can warn you near a monthly limit. Leave it at 0 for no limit.</div>
    <div class="grid2" style="grid-template-columns:1fr 1fr"><div><label>Warn me at this much per month ($)</label><input id="frBud" type="number" min="0" step="1" value="${w.budget}"></div><div></div></div>` : `<div class="hint">Everything you picked runs on this computer, so there is nothing to pay.</div>`}
    <h3>Automatic backups</h3>
    <div class="hint">A copy of all your stories, pictures and settings every few days. Only new or changed files take new space. Point it at another drive if you can, so a broken disk or system does not take your stories with it.</div>
    <div class="grid2" style="grid-template-columns:1fr 2fr"><div><label>Back up every … days (0 = off)</label><input id="frBkDays" type="number" min="0" step="1" value="${w.backupDays}"></div>
      <div><label>Backup folder</label><input id="frBkDir2" value="${esc(w.backupDir)}" placeholder="(default: the app's data/backups/full folder)"></div></div>
    <p class="hint">Next${w.mode === "prompt" || w.story ? ", the story's own set-up window asks who you play, the art style and adult content" : ""}. Everything here can be changed later in ⚙ Settings.</p>
    <p class="hint" id="frSaveNote"></p>
    ${frNav("pics", go)}`);
  frBindNav("pics");
  $("frNext").onclick = () => {
    if ($("frBud")) w.budget = +$("frBud").value || 0;
    w.backupDays = Math.max(0, +$("frBkDays").value || 0); w.backupDir = $("frBkDir2").value.trim();
    frSave();
  };
}
async function frSave() {
  const w = FR.w, m = frModels(), btn = $("frNext");
  if (btn) btn.disabled = true;
  try {
    const defaults = { ...(config.default_models || {}), ...m };
    if (!w.wantPics) delete defaults.images;
    config.default_models = await api("/default-models", { method: "PUT", body: defaults });
    const extra = {};
    if (m.story) extra.active = m.story;
    if (!w.reconnect) {
      extra.budget_monthly = w.budget; if (w.budget) extra.budget_action = config.budget_action || "warn";
      extra.backup_auto_days = w.backupDays; extra.backup_dir = w.backupDir;
    }
    const narLocal = m.story && (frTextProv(m.story.provider) || {}).local;
    if (narLocal) extra.local_mode = !!w.localMode;
    if (w.wantPics && w.rtAuto) { extra.rt_text = true; extra.rt_comfy = true; }     // a local narrator and local pictures share the graphics card
    const info = frStoryInfo();
    if (narLocal && w.raiseCtx && info.a.tokens && frCtxNeed(info.a.tokens) > (config.num_ctx || 8192)) extra.num_ctx = frCtxNeed(info.a.tokens);
    await frMarkDone(extra);
    await loadModels();
    const mode = w.mode, st = w.story;
    FR.w = null; closeModal();
    if (mode === "prompt") {
      const s = await api("/stories", { method: "POST", body: { title: w.title, base_prompt: w.prompt, nsfw: w.nsfw, models: m } });
      await openStory(s.id);
    } else if (st && ["example", "pack", "continue"].includes(mode)) {
      if (mode !== "continue") await api(`/stories/${st.id}/models`, { method: "PUT", body: m });
      await openStory(st.id);
    } else if (mode === "import") {
      showImport(await api("/stories"));
    } else showHome();
  } catch (err) {
    if (btn) btn.disabled = false;
    if ($("frSaveNote")) $("frSaveNote").textContent = err.message || String(err); else alert(err.message || err);
  }
}
