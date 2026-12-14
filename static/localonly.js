// 💻 Local only: one switch in the story header that plays this story with models on this computer only (one Ollama model for the narrator and every
// helper job, ComfyUI for pictures when it is set up), with Local-model mode and the layered prompt made for small windows. Switching it off puts the
// story's earlier AI choices back.
function syncLocalOnly() {
  const b = $("btnLocal"); if (!b) return;
  b.classList.toggle("hidden", !story);
  const on = !!(story && story.local_only);
  b.classList.toggle("on", on); b.setAttribute("aria-pressed", on ? "true" : "false");
  b.title = on ? "Local only is on: every AI job of this story runs on this computer. Click for its settings or to switch it off."
    : "Local only: play this story with models on this computer only, using the layered prompt made for small windows";
}
const LO_CTX = [4096, 8192, 12288, 16384, 24576, 32768, 65536];
async function showLocalOnly() {
  if (!story) return;
  const on = !!story.local_only;
  modal(`<h2>💻 Local only</h2><div class="aiBox"><span class="hint">Looking for local models…</span></div>`);
  let opts;
  try { opts = await api("/model-options"); } catch (e) { opts = { text: [], images: [], hardware: {} }; }
  if (!$("modalCard") || !story) return;
  const oll = (opts.text || []).find((p) => p.local) || null;
  const comfy = (opts.images || []).find((p) => p.local) || null;
  const comfyModel = comfy && (comfy.default_model || (comfy.models[0] || {}).id);
  const cur = (story.models && story.models.story) || {};
  const ms = oll ? oll.models : [];
  const best = [...ms].filter((m) => ["fits", "partial", "cpu"].includes(m.fit)).sort((a, b) => (a.fit !== "fits") - (b.fit !== "fits") || b.size_gb - a.size_gb)[0];
  const pick = oll && cur.provider === oll.id && ms.some((m) => m.id === cur.model) ? cur.model : best ? best.id : (ms[0] || {}).id || "";
  const fitTxt = { fits: "fits in video memory", partial: "partly on the CPU (slower)", cpu: "CPU only (slow)", too_big: "too big for this computer" };
  const ctx = config.num_ctx || 8192;
  const ctxOpts = [...new Set([...LO_CTX, ctx])].sort((a, b) => a - b);
  const vram = (opts.hardware || {}).vram_gb || 0;
  modal(`<h2>💻 Local only ${on ? '<small class="hint">(on)</small>' : ""}</h2>
    <p class="hint">Plays <b>${esc(story.title || "this story")}</b> with models on this computer only: one Ollama model writes the story and does every helper job (so nothing swaps in and out of video memory), and Local-model mode is on. The narrator gets the <b>layered prompt</b> made for small windows: the story prompt and rules, the knowledge base, a short version of your character, the recent turns, then your move followed by the story's recent events, relationships and goal, three long-term memories picked for this moment, your notes, and the knowledge base again. ${on ? "Switching it off puts back the AI choices this story had before." : "The AI choices this story has now are kept and put back when you switch it off."}</p>
    ${!oll || !ms.length ? `<div class="aiBox"><b>No local text model found.</b> <span class="hint">${esc((oll && oll.error) || "Install Ollama from ollama.com, then pull a model, for example")} <code>ollama pull mistral-nemo</code>. Then open this window again.</span></div>` : `
    <label>Local model for the narrator and helpers</label>
    <select id="loModel">${ms.map((m) => `<option value="${esc(m.id)}" ${m.id === pick ? "selected" : ""}>${esc(m.id)}${m.size_gb ? ` · ${m.size_gb} GB` : ""}${fitTxt[m.fit] ? ` · ${fitTxt[m.fit]}` : ""}</option>`).join("")}</select>`}
    <div class="grid2" style="grid-template-columns:1fr 1fr">
      <div><label>Context size (how much the model reads at once)</label><select id="loCtx">${ctxOpts.map((n) => `<option value="${n}" ${n === ctx ? "selected" : ""}>${n.toLocaleString()} tokens</option>`).join("")}</select>
        <p class="hint">Bigger keeps more of the story in view but needs more video memory${vram ? ` (this computer has ${vram} GB)` : ""}. 8,192 is safe on 12 GB. App-wide.</p></div>
      <div><label>Long-term memories</label><select id="loPick"><option value="ai" ${(config.memory_pick || "ai") === "ai" ? "selected" : ""}>Picked by the local model</option><option value="words" ${config.memory_pick === "words" ? "selected" : ""}>Matched by words (faster)</option></select>
        <p class="hint">Each move the narrator is reminded of three older events. Picking them is one short question to the local model before each reply; it reuses what the model has already read, so it adds only a few seconds.</p></div>
    </div>
    <label>Narration length</label>
    <select id="loLen">${[["", "As this story's narration style says (long when it says nothing)"], ["medium", "Medium: about 350 words"], ["long", "Long: about 600 words"], ["very_long", "Very long: about 900 words"]].map(([v, t]) => `<option value="${v}" ${(story.local_length || "") === v ? "selected" : ""}>${t}</option>`).join("")}</select>
    <p class="hint">Small models stop early unless they are told how much to write, so the narrator is given this target every move, and room is kept in its window for a reply that long (older turns are left out first). Longer replies take longer to write.</p>
    <label class="chk top"><input type="checkbox" id="loPics" ${comfy && comfy.ready && comfyModel ? "checked" : "disabled"}><span><b>Draw pictures locally too</b><span class="hint">${comfy && comfy.ready && comfyModel ? "With your local picture maker (ComfyUI), using the model chosen under 🖼 Art → Picture makers. A local narrator and local pictures share the graphics card." : `ComfyUI is not ready${comfy && comfy.error ? ": " + esc(comfy.error.replace(/\.$/, "")) : ""}. Pictures keep using this story's picture maker${(story.models && story.models.images) ? ` (${esc(story.models.images.provider)})` : ""}; an online one sends picture prompts out. Pick one in the header's picture list.`}</span></span></label>
    <label>Current goal <small class="hint">(optional: shown to the narrator under [Current Goal], with the story's active quests)</small></label>
    <input id="loGoal" maxlength="300" value="${esc(story.local_goal || "")}" placeholder="e.g. Find out who burned the archive before the festival ends">
    <div class="actions" style="justify-content:flex-start"><button type="button" id="loPrev" title="Shows the whole request the narrator would read for your next move, layer by layer. Nothing is sent.">🔍 Show what the narrator reads</button><span class="hint" id="loPrevNote"></span></div>
    <pre id="loPrevOut" class="aiBox hidden" style="max-height:340px;overflow:auto;white-space:pre-wrap;font-size:12px"></pre>
    <p class="hint" id="loNote"></p>
    <div class="actions">${on ? '<button class="danger" id="loOff">Switch off</button>' : ""}<button id="mClose">Cancel</button><button class="primary" id="loOn" ${!oll || !ms.length ? "disabled" : ""}>${on ? "Save" : "Switch on"}</button></div>`);
  $("mClose").onclick = closeModal;
  const save = async (turnOn) => {
    $("loNote").textContent = "Saving…";
    try {
      const body = { on: turnOn, model: $("loModel") ? $("loModel").value : "", pictures: !!($("loPics") && $("loPics").checked), goal: $("loGoal").value,
        num_ctx: +$("loCtx").value, memory_pick: $("loPick").value, length: $("loLen").value };
      const r = await api(`/stories/${story.id}/local-only`, { method: "POST", body });
      story = r.story; Object.assign(config, r.config);
      closeModal(); await loadModels(); renderAll(); runtimeSelect();
    } catch (err) { $("loNote").textContent = err.message || String(err); }
  };
  $("loOn").onclick = () => save(true);
  if ($("loOff")) $("loOff").onclick = () => save(false);
  $("loPrev").onclick = async () => {
    const out = $("loPrevOut"), note = $("loPrevNote");
    note.textContent = "Building…";
    try {
      const typed = ($("input") && $("input").value.trim()) || "";
      const r = await api(`/stories/${story.id}/local-only/preview`, { method: "POST", body: { move: typed } });
      out.textContent = r.text; out.classList.remove("hidden");
      note.textContent = `About ${r.tokens.toLocaleString()} tokens in all, for a window of ${r.window.toLocaleString()}.` + (r.tokens > r.window * 0.8 ? " That leaves too little room, so the oldest turns are left out first; if the story prompt alone does not fit, raise Context size." : "")
        + ` Memories here are matched by words; in play ${config.memory_pick === "words" ? "they are too" : "the local model picks them"}.`;
    } catch (err) { note.textContent = err.message || String(err); }
  };
}
$("btnLocal").onclick = () => showLocalOnly();
syncLocalOnly();
