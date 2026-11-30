// Compare before replacing: after a redraw, upload or copy puts a new picture where one already was, both are shown side by side:
// use the new one, keep the old one, or keep both. Closing the window leaves things as they are (the new one is in use; the old one is kept).
// The window sits above whatever is open, so the screen underneath can redraw itself freely.
(function () {
  const queue = [], settled = new Map();      // settled: "slug|mood" -> promise of the last choice for that usual picture
  let open = null;

  window.compareWanted = () => { try { return localStorage.getItem("compareOff") !== "1"; } catch (e) { return true; } };
  window.setCompareWanted = (on) => { try { localStorage.setItem("compareOff", on ? "" : "1"); } catch (e) { /* it is a convenience */ } };

  // `header` is the server's note about what was replaced (X-Picture-Replaced).
  window.offerCompare = (header) => {
    if (!header || !compareWanted()) return;
    let list; try { list = JSON.parse(header); } catch (e) { return; }
    for (const r of list) {
      let done; const p = new Promise((res) => (done = res));
      if (r.field === "moods") settled.set(`${r.slug}|${r.mood}`, p);
      queue.push({ ...r, done });
    }
    setTimeout(next, 0);
  };

  // For code that must wait for the choice: "new" (also when nothing was asked), "old" or "both".
  window.compareSettled = async (slug, mood) => {
    const p = settled.get(`${slug}|${mood}`);
    if (!p) return "new";
    const choice = await p; settled.delete(`${slug}|${mood}`);
    return choice;
  };

  async function redrawScreen(r, fresh) {
    if (typeof story === "undefined" || !story || story.id !== r.sid) return;
    story = fresh;
    if (window.refreshVideos) await refreshVideos();
    renderAll();
    if (window.galleryRefresh) galleryRefresh();
    const grid = document.getElementById("imGrid");
    if (grid && !document.getElementById("modal").classList.contains("hidden") && grid.dataset.slug === r.slug) {
      const at = []; for (let el = grid.parentElement; el; el = el.parentElement) if (el.scrollTop) at.push([el, el.className, el.scrollTop]);
      showCharacter(r.slug, "Images");
      at.forEach(([, cls, top]) => { const el = cls ? document.getElementsByClassName(cls.split(" ")[0])[0] : null; if (el) el.scrollTop = top; });
    }
  }

  function next() {
    if (open || !queue.length) return;
    const r = queue.shift();
    const where = r.field === "moods" ? "usual picture" : r.field === "outfit_pics" ? `outfit “${r.key}”` : `at ${r.key.replace("@", ", in ")}`;
    const oldSrc = r.item ? `/api/stories/${r.sid}/picture-bin/${r.item}/file` : thumbUrl(r.old, 700);
    const box = document.createElement("div");
    box.id = "pcmp"; box.setAttribute("role", "dialog"); box.setAttribute("aria-modal", "true"); box.setAttribute("aria-label", "Compare the old and new pictures");
    box.innerHTML = `<div class="pcmpcard">
      <div class="pcmphead"><h2>${esc(r.char)}: ${esc(r.mood)} <small>${esc(where)}</small></h2><button type="button" class="pcmpx" aria-label="Close and use the new picture" title="Close (the new picture stays in use)">✕</button></div>
      <div class="pcmppics">
        <figure><figcaption>Old${r.video ? " (has a video)" : ""}</figcaption><a href="${esc(r.item ? oldSrc : r.old)}" target="_blank" title="Open the full picture"><img src="${esc(oldSrc)}" alt="The old picture"></a></figure>
        <figure><figcaption>New</figcaption><a href="${esc(r.new)}" target="_blank" title="Open the full picture"><img src="${esc(thumbUrl(r.new, 700))}" alt="The new picture"></a></figure>
      </div>
      <div class="pcmpbtns">
        <button type="button" data-keep="old"><b>Keep old</b><small>The new one goes to the picture bin</small></button>
        <button type="button" data-keep="both"><b>Keep both</b><small>The new one gets a number</small></button>
        <button type="button" data-keep="new" class="primary"><b>Use new</b><small>${r.field === "moods" ? "The old one stays under Earlier versions" : "The old one stays in the picture bin for 30 days"}</small></button>
      </div>
      <div class="pcmpfoot"><label class="chk"><input type="checkbox" class="pcmpoff"> Don't ask on this device <small>(turn it back on from a character's Images tab)</small></label><span class="hint" role="status">${queue.length ? `${queue.length} more to compare` : ""}</span></div></div>`;
    document.body.appendChild(box);
    open = box;
    const status = box.querySelector('[role="status"]');
    const finish = (choice) => {
      if (box.querySelector(".pcmpoff").checked) { setCompareWanted(false); const c = document.getElementById("imCompare"); if (c) c.checked = false; queue.splice(0).forEach((q) => q.done("new")); }
      box.remove(); document.removeEventListener("keydown", onKey, true); open = null; r.done(choice); next();
    };
    const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); e.preventDefault(); finish("new"); } };
    document.addEventListener("keydown", onKey, true);
    box.querySelector(".pcmpx").onclick = () => finish("new");
    box.querySelector(".pcmpbtns").onclick = async (e) => {
      const b = e.target.closest("button"); if (!b) return;
      const keep = b.dataset.keep;
      if (keep === "new") { finish("new"); return; }
      const all = [...box.querySelectorAll("button")]; all.forEach((x) => (x.disabled = true)); status.textContent = "Saving…";
      try {
        const res = await api(`/stories/${r.sid}/cast/${encodeURIComponent(r.slug)}/compare`, { method: "POST", body: { field: r.field, key: r.key, mood: r.mood, old: r.old, new: r.new, item: r.item, keep } });
        finish(keep);
        await redrawScreen(r, res.story);
      } catch (err) { status.textContent = err.message; all.forEach((x) => (x.disabled = false)); }
    };
    box.querySelector('[data-keep="new"]').focus();
  }
})();
