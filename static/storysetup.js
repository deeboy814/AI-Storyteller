// First start of a story: one pop-up for the choices that shape it (art style, which AI draws, adult content, who you play). It opens before anything else
// that a new story asks (the stat points of a game-like story, the dice question), because those depend on who the player is. Shown once per story; every
// answer can be changed later (🖼 Art, ⚙ Settings, 👤 Player).
const SETUP_AV_FIELDS = [["name", "Name", 1], ["gender", "Gender", 1], ["age", "Age", 1], ["appearance", "Appearance", 2], ["personality", "Personality", 2], ["background", "Background", 3], ["abilities", "Abilities, stats and starting items", 3]];

const storyNeedsSetup = () => !!story && !story.setup_done && !(story.turns || []).length;

async function maybeStorySetup() {
  if (!storyNeedsSetup() || !$("modal").classList.contains("hidden")) return;
  const sid = story.id, st = story.art || {}, own = (st.direction || "").trim();
  let styles = [], lib = [];
  try { styles = await (await fetch("/api/art-styles")).json(); } catch (e) { /* the list is a convenience */ }
  try { lib = await api("/avatars"); } catch (e) { /* the library is optional */ }
  const ownSheet = story.avatar || {}, hasAv = SETUP_AV_FIELDS.some(([k]) => ownSheet[k]);
  const modeDefault = hasAv ? "story" : "blank";
  const curModels = { ...(config.default_models || {}), ...(story.models || {}) };
  const styleCards = [
    ...(own ? [{ id: "__own", label: "This story's own style", direction: own, note: oneLine(own, 90) }] : []),
    ...styles.map((x) => ({ id: x.id, label: x.label, direction: x.direction, negative: x.negative || "", user: !!x.user, note: "" })),
    { id: "__custom", label: "Write my own…", direction: "", note: "" },
  ];
  const startStyle = own ? "__own" : (styles.find((x) => x.direction === (config.default_art_direction || "").trim()) || {}).id || (styles[0] || {}).id || "__custom";
  modal(`<h2>Set up “${esc(story.title)}”</h2>
    <p class="hint">Four quick choices before you begin. Every one can be changed later (🖼 Art, ⚙ Settings, 👤 Player), so nothing here is final. Your character comes first because the story's stats and starting items are built around who you are.</p>
    <h3>1. Who are you?</h3>
    <div class="suopts">
      ${hasAv ? `<label class="suopt"><input type="radio" name="suAv" value="story" ${modeDefault === "story" ? "checked" : ""}><span><b>${esc(ownSheet.name || "The story's own character")}</b> <small class="hint">the character this story already has</small></span></label>` : ""}
      ${lib.length ? `<label class="suopt"><input type="radio" name="suAv" value="lib"><span><b>One of my saved avatars</b> <select id="suLib" style="margin-left:6px">${lib.map((a) => `<option value="${esc(a.id)}">${esc((a.name || "Unnamed") + (a.tag ? ` · ${a.tag}` : ""))}</option>`).join("")}</select></span></label>` : ""}
      <label class="suopt"><input type="radio" name="suAv" value="blank" ${modeDefault === "blank" ? "checked" : ""}><span><b>A blank character</b> <small class="hint">starts filled in with clues from the story about what fits its world; keep them or write your own</small></span></label>
      <label class="suopt"><input type="radio" name="suAv" value="skip"><span><b>Decide later</b> <small class="hint">uses the plain “you” until you fill in 👤 Player</small></span></label>
    </div>
    <div id="suSheet">
      <p class="hint"><b>Check your character before you start.</b> What is in the boxes is what the story gets: keep it or change any box. Your saved avatars are not changed by this.</p>
      <label class="chk top" id="suFillRow"><input type="checkbox" id="suFill"><span><b>Fill the blank sections with this story's clues</b><span class="hint">Sections the character already has keep their own text.</span></span></label>
      <div class="suclue" id="suFit"></div>
      <div class="actions" style="justify-content:flex-start"><button type="button" id="suBuild" title="The helper AI writes real details for the empty and clue-filled boxes from the story prompt. Text from your avatar or typed by you stays. You can edit the result.">✨ Fill it in for me</button><span class="hint" id="suBuildNote"></span></div>
      <img class="supic hidden" id="suPic" alt="Your character's picture">
      ${SETUP_AV_FIELDS.map(([k, l, r]) => `<div><label for="suav_${k}">${l} <small class="sutag" id="sutag_${k}"></small></label>${k === "name" ? `<input id="suav_${k}"><div class="hint" id="suNameHint"></div>` : `<textarea class="short${r === 1 ? " suone" : ""}" id="suav_${k}" rows="${r}"></textarea>`}</div>`).join("")}
    </div>
    <h3>2. Art style</h3>
    <div class="hint">How pictures of this story look. Your picture maker (below) follows it as well as it can.</div>
    <div class="sustyles" id="suStyles">${styleCards.map((c) => `<label class="sustyle"><input type="radio" name="suStyle" value="${esc(c.id)}" ${c.id === startStyle ? "checked" : ""}><span><b>${esc(c.label)}</b>${c.note ? `<small class="hint"> ${esc(c.note)}</small>` : ""}</span></label>`).join("")}</div>
    <textarea class="short ${startStyle === "__custom" ? "" : "hidden"}" id="suStyleOwn" rows="2" placeholder="e.g. moody watercolor, muted colors, soft light"></textarea>
    <h3>3. Which AI draws the pictures?</h3>
    <div id="suPick"></div>
    <h3>4. Adult content</h3>
    <label class="chk top"><input type="checkbox" id="suNsfw" ${story.nsfw ? "checked" : ""}><span><b>Allow adult (18+) content</b><span class="hint">Lets the story and its pictures show explicit content between adult characters. Off keeps everything safe for work. Characters are always adults.</span></span></label>
    <div class="actions sticky"><span class="hint" id="suNote"></span><span style="flex:1"></span><button id="suSkip">Skip setup</button><button class="primary" id="suGo">Start the story</button></div>`);

  const picker = mountAIChooser($("suPick"), { initial: curModels, roles: ["images"] });
  const radio = (n) => (document.querySelector(`input[name="${n}"]:checked`) || {}).value;
  // The character sheet on screen. A box shows, in this order: what the player typed, what the chosen character already has, then (if wanted) the story's clue.
  // Only the player's own typing is remembered, separately for each choice, so switching choices or ticking the clue box never loses or mixes text.
  const edits = {}, fillChoice = { lib: true, story: false };   // a saved avatar's blank sections take the clues unless unticked; the story's own character only if ticked
  let clues = null, cluesState = "loading", warnedEarly = false;
  const modeNow = () => radio("suAv");
  const keyNow = () => (modeNow() === "lib" ? "lib:" + $("suLib").value : modeNow());
  const libEntry = () => lib.find((a) => a.id === ($("suLib") || {}).value) || {};
  const baseNow = () => (modeNow() === "lib" ? libEntry().sheet || {} : modeNow() === "story" ? ownSheet : !hasAv && story.player_name ? { name: story.player_name } : {});
  const wantsClues = () => modeNow() === "blank" || (modeNow() !== "skip" && fillChoice[modeNow()]);
  const clueFor = (k) => (!clues ? "" : k === "name" ? clues.example_name || "" : clues.hints[k] || "");
  const boxNow = (k) => {
    const mine = edits[keyNow()] || {}, base = baseNow();
    if (k in mine) return { value: mine[k], from: "you" };
    if (String(base[k] || "").trim()) return { value: base[k], from: modeNow() === "blank" ? "story" : "base" };
    const clue = wantsClues() ? clueFor(k) : "";
    return { value: clue, from: clue ? "clue" : "" };
  };
  const sheetNow = () => Object.fromEntries(SETUP_AV_FIELDS.map(([k]) => [k, $("suav_" + k).value.trim()]));
  const grow = (el) => { if (el.tagName === "TEXTAREA" && el.offsetParent) { el.style.height = "auto"; el.style.height = el.scrollHeight + 2 + "px"; } };
  const tagFor = (k, from) => ({ you: "your edit", base: modeNow() === "lib" ? "from your avatar" : "from this character", clue: k === "name" ? "example name from the story" : "story clue" }[from] || "");
  const render = () => {
    const mode = modeNow();
    $("suSheet").classList.toggle("hidden", mode === "skip");
    if (mode === "skip") return;
    const base = baseNow(), pic = mode === "lib" ? libEntry().image : mode === "story" ? story.avatar_image : "";
    $("suFillRow").classList.toggle("hidden", mode === "blank" || SETUP_AV_FIELDS.every(([k]) => String(base[k] || "").trim()));
    $("suFill").checked = !!fillChoice[mode];
    $("suPic").classList.toggle("hidden", !pic);
    if (pic) $("suPic").src = pic; else $("suPic").removeAttribute("src");
    for (const [k] of SETUP_AV_FIELDS) {
      const el = $("suav_" + k), box = boxNow(k), hint = clues ? clues.hints[k] || "" : "";
      el.value = box.value;
      el.placeholder = cluesState === "loading" && wantsClues() ? "Reading the story for clues…" : hint ? "Hint only, not saved: " + hint : "";
      $("sutag_" + k).textContent = tagFor(k, box.from);
      grow(el);
    }
    $("suNameHint").textContent = clues && clues.hints.name ? "Names in this world: " + clues.hints.name : "";
  };
  for (const [k] of SETUP_AV_FIELDS) $("suav_" + k).oninput = (e) => {
    (edits[keyNow()] = edits[keyNow()] || {})[k] = e.target.value;
    $("sutag_" + k).textContent = tagFor(k, "you"); grow(e.target);
  };
  document.querySelectorAll('input[name="suAv"]').forEach((r) => r.onchange = () => { $("suBuildNote").textContent = ""; render(); });
  if ($("suLib")) $("suLib").onchange = () => { document.querySelector('input[name="suAv"][value="lib"]').checked = true; render(); };
  $("suFill").onchange = (e) => { fillChoice[modeNow()] = e.target.checked; render(); };
  document.querySelectorAll('input[name="suStyle"]').forEach((r) => r.onchange = () => $("suStyleOwn").classList.toggle("hidden", radio("suStyle") !== "__custom"));

  // clues from the story prompt: they fill the blank boxes (and one example name), and the player can keep or change them before starting
  const loadClues = () => {
    cluesState = "loading"; $("suFit").innerHTML = '<span class="hint">Reading the story for clues…</span>'; render();
    api(`/stories/${sid}/avatar/clues`, { method: "POST" }).then((r) => {
      if (!$("suFit")) return;
      clues = r; cluesState = "ready"; if (warnedEarly) $("suNote").textContent = "";
      $("suFit").innerHTML = r.fit ? `<b>What fits this world:</b> ${esc(r.fit)}` : '<span class="hint">Clues are in. Check the boxes below.</span>';
      render();
    }).catch(() => {
      if (!$("suFit")) return;
      cluesState = "failed";
      $("suFit").innerHTML = '<span class="hint">No clues could be read right now. Write what you like, use “Fill it in for me”, or </span><button type="button" id="suRetry">Try the clues again</button>';
      $("suRetry").onclick = loadClues;
      render();
    });
  };
  loadClues();

  $("suBuild").onclick = async (e) => {
    e.target.disabled = true; $("suBuildNote").textContent = "Writing…";
    const key = keyNow();
    try {
      // clue text is not something the player wrote: it is left out of the request so the AI replaces it with real details (the name stays)
      const send = Object.fromEntries(SETUP_AV_FIELDS.map(([k]) => [k, k !== "name" && boxNow(k).from === "clue" ? "" : $("suav_" + k).value.trim()]));
      const r = await api(`/stories/${sid}/avatar/suggest`, { method: "POST", body: { avatar: send } });
      if (!$("suBuild")) return;
      if (keyNow() !== key) $("suBuildNote").textContent = "You switched characters, so nothing was changed.";
      else {
        const fill = SETUP_AV_FIELDS.map(([k]) => k).filter((k) => k !== "name" && r.fields[k] && (!$("suav_" + k).value.trim() || boxNow(k).from === "clue"));
        for (const k of fill) (edits[key] = edits[key] || {})[k] = r.fields[k];
        render();
        for (const k of fill) $("sutag_" + k).textContent = "written by AI";
        $("suBuildNote").textContent = "Done. Edit anything you like.";
      }
    } catch (err) { if ($("suBuildNote")) $("suBuildNote").textContent = err.message; }
    e.target.disabled = false;
  };

  const finish = async (skip) => {
    if (!skip && !warnedEarly && cluesState === "loading" && wantsClues() && Object.values(sheetNow()).some((v) => !v)) {   // don't start with empty boxes by accident
      warnedEarly = true; $("suNote").textContent = "Still reading the story for clues. Wait a moment, or press Start again to begin without them."; return false;
    }
    $("suGo").disabled = $("suSkip").disabled = true; $("suNote").textContent = "Saving…";
    try {
      if (skip) { story = await api(`/stories/${sid}/setup`, { method: "POST", body: { done: true } }); }
      else {
        const mode = radio("suAv"), sid2 = radio("suStyle"), card = styleCards.find((c) => c.id === sid2);
        const sheet = mode === "skip" ? null : sheetNow(), filled = !!(sheet && Object.values(sheet).some(Boolean));
        const direction = sid2 === "__custom" ? $("suStyleOwn").value.trim() : card ? card.direction : own;
        if (mode === "lib" && $("suLib") && $("suLib").value) story = await api(`/stories/${sid}/avatar/select`, { method: "POST", body: { id: $("suLib").value, sheet } });   // the checked sheet goes into the story's copy only
        await picker.ready;
        const chosen = picker.get();
        if (chosen.images) story.models = await api(`/stories/${sid}/models`, { method: "PUT", body: { images: chosen.images } });
        const clear = mode === "skip" || (mode !== "lib" && !filled);      // "decide later", or a sheet left completely empty: no starter character, the plain "you"
        story = await api(`/stories/${sid}/setup`, { method: "POST", body: { nsfw: $("suNsfw").checked, art_direction: direction, art_negative: (card && card.negative) || "", avatar: filled ? sheet : null, clear_avatar: clear, done: true } });
        if (card && card.user) { story = await api(`/stories/${sid}/art-styles/${encodeURIComponent(card.id)}/apply`, { method: "POST" }); config = await api("/config"); }   // one of your own styles: everything it saved
      }
      closeModal(); renderAll(false); applyTheme(config); refreshArtSuggestions();
      return true;
    } catch (err) { $("suNote").textContent = err.message; $("suGo").disabled = $("suSkip").disabled = false; return false; }
  };
  return new Promise((resolve) => {
    const watch = setInterval(() => { if ($("modal").classList.contains("hidden")) { clearInterval(watch); resolve(false); } }, 400);   // closed without answering: it asks again next time
    $("suGo").onclick = async () => { if (await finish(false)) resolve(true); };
    $("suSkip").onclick = async () => { if (await finish(true)) resolve(true); };
  });
}
