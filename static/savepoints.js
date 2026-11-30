// Kept saves: copies of imported saves that new stories can be forked from, with no AI work (server: app/savepoints.py).
// only = { sid, title }: just the kept saves belonging to one story (opened from its ⋯ menu on Home).
async function showSavePoints(only = null, note = "") {
  let list, mine = null;
  try {
    if (only) { mine = await api(`/stories/${only.sid}/save-point`); list = mine.items; }
    else list = (await api("/save-points")).items;
  } catch (e) { alert(e.message); return; }
  const when = (t) => new Date(t * 1000).toLocaleString();
  const how = (m) => m.how === "backup" ? `made from the automatic backup of ${when(m.saved_at)}, taken before your first move: check it is what you expect`
    : m.saved_at - m.created > 60 ? `updated ${when(m.saved_at)}` : "";
  const from = (m) => m.source === "deleted" ? "the original story has been deleted" : `original story: “${esc(m.source_title)}”${m.source === "played" ? "" : " (not played yet)"}`;
  const row = (m) => `<div class="aiBox" data-sp="${esc(m.id)}"><b>${esc(m.title)}</b>
    <div class="muted"><small>Kept ${when(m.created)} · ${m.turns ? `${m.turns} turn${m.turns === 1 ? "" : "s"} carried over · ` : ""}${m.characters} character${m.characters === 1 ? "" : "s"} · ${m.pictures} picture${m.pictures === 1 ? "" : "s"} · ${fmtBytes(m.bytes || 0)}${m.player ? " · " + esc(m.player) : ""}<br>${from(m)}${how(m) ? " · " + how(m) : ""}</small></div>
    <div class="actions" style="justify-content:flex-start;flex-wrap:wrap;margin-top:6px"><button class="primary spFork">▶ New story from this save…</button>
      ${m.source === "unplayed" ? '<button class="spUpdate" title="Replace this kept save with the original story as it is now: cards, pictures and edits you made before your first move">⟳ Update with my changes</button>' : ""}
      ${m.source === "played" ? '<button class="spPics" title="Copy in the pictures and outfits these characters have gained in the original story. Only empty places are filled. Story events, memory and bios are not copied.">🖼 Add new pictures</button>' : ""}
      <button class="danger spDel">Delete</button></div>
    <div class="spForkBox hidden"><label>Name for the new story</label><input class="spName" maxlength="120" value="${esc(m.title)} (fork)">
      <div class="actions" style="justify-content:flex-start"><button class="primary spGo">Create and open</button></div></div></div>`;
  let offer = "";
  if (mine && !list.length) {
    if (mine.can === "now") offer = `<p class="hint">This story has not been played yet, so it can be kept exactly as it is now.</p><div class="actions" style="justify-content:flex-start"><button class="primary" id="spKeep">💾 Keep this save</button></div>`;
    else if (mine.can === "backup") offer = `<p class="hint">This story was imported and then played. An automatic backup from <b>${when(mine.when)}</b>, taken before your first move, is still there, so a kept save can be made from it. It holds the story as that backup had it. Pictures deleted since then are left out.</p><div class="actions" style="justify-content:flex-start"><button class="primary" id="spKeep">💾 Keep a save from that backup</button></div>`;
    else offer = `<p class="hint">No kept save can be made for this story: it has been played, and no copy from before its first move is left. To get one, import the save again with <b>Keep a copy of this save</b> ticked.</p>`;
  }
  modal(`<h2>💾 Kept saves${only ? `: ${esc(only.title)}` : ""}</h2>
    <p class="hint">A kept save is a copy of an imported save as the import left it. Start as many new stories from it as you like: no AI is used, so there is nothing to pay. Playing or editing a story never changes the kept save or your other stories, and it stays here if the original story is deleted.</p>
    <p class="hint" id="spNote">${esc(note)}</p>
    ${list.length ? list.map(row).join("") : offer || '<p class="hint">None yet. When you import a save (Home → Import a save), leave <b>Keep a copy of this save</b> ticked. For a story you imported earlier, use its ⋯ menu on Home → <b>💾 Kept save…</b></p>'}
    <div class="actions"><button id="mClose">Close</button></div>`);
  $("mClose").onclick = closeModal;
  const again = (msg) => showSavePoints(only, msg);
  if ($("spKeep")) $("spKeep").onclick = async () => {
    $("spKeep").disabled = true;
    try { await api(`/stories/${only.sid}/save-point`, { method: "POST" }); again("Kept."); } catch (e) { $("spKeep").disabled = false; alert(e.message); }
  };
  $("modalCard").querySelectorAll("[data-sp]").forEach((box) => {
    const id = box.dataset.sp, m = list.find((x) => x.id === id), q = (c) => box.querySelector(c);
    const act = async (btn, work) => { btn.disabled = true; try { await work(); } catch (e) { btn.disabled = false; alert(e.message); } };
    q(".spFork").onclick = () => { q(".spForkBox").classList.toggle("hidden"); if (!q(".spForkBox").classList.contains("hidden")) q(".spName").select(); };
    const go = () => act(q(".spGo"), async () => {
      const s = await api(`/save-points/${id}/fork`, { method: "POST", body: { title: q(".spName").value } });
      closeModal(); await openStory(s.id);
    });
    q(".spGo").onclick = go;
    q(".spName").onkeydown = (e) => { if (e.key === "Enter") go(); };
    if (q(".spUpdate")) q(".spUpdate").onclick = (e) => {
      if (!confirm("Replace this kept save with the original story as it is now? What the kept save held before is not kept.")) return;
      act(e.target, async () => { await api(`/save-points/${id}/update`, { method: "POST" }); again("Updated."); });
    };
    if (q(".spPics")) q(".spPics").onclick = (e) => act(e.target, async () => {
      const r = await api(`/save-points/${id}/add-pictures`, { method: "POST" });
      again(r.added ? `${r.added} picture${r.added === 1 ? " was" : "s were"} added to the kept save.` : "There are no new pictures to add.");
    });
    q(".spDel").onclick = (e) => {
      if (!confirm(`Delete the kept save “${m.title}” for good? Stories already made from it stay as they are. This cannot be undone.`)) return;
      act(e.target, async () => { await api(`/save-points/${id}`, { method: "DELETE" }); again("Deleted."); });
    };
  });
}
