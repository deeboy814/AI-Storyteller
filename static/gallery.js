// The character gallery: all of one character's pictures in one place, with filters, picking several, and move / copy / delete.
// Opened from the Images tab (🗂 Gallery & select). Picking is a plain tap, so it works the same with a mouse and on a phone.
(function () {
  const flat = (s) => String(s || "").toLowerCase().replace(/\s+/g, " ").trim();
  const base = (m) => flat(m).replace(/\s*\d+$/, "");

  // Every picture on the card with where it sits.
  function allPictures(c) {
    const out = [], seen = new Set();
    const add = (url, name, where, outfit, place) => { if (url && !seen.has(url)) { seen.add(url); out.push({ url, name: name || "", where, outfit, place }); } };
    Object.entries(c.moods || {}).forEach(([m, u]) => add(u, m, "current", "", ""));
    Object.entries(c.outfit_pics || {}).forEach(([o, d]) => Object.entries(d || {}).forEach(([m, u]) => add(u, m, "outfit", o, "")));
    Object.entries(c.place_pics || {}).forEach(([k, d]) => { const [p, o] = k.split("@"); Object.entries(d || {}).forEach(([m, u]) => add(u, m, "place", o || "", p)); });
    Object.entries(c.alts || {}).forEach(([m, us]) => us.forEach((u) => add(u, m, "earlier", "", "")));
    (c.extras || []).forEach((x) => add(x.url, x.mood, "extra", "", ""));
    return out;
  }
  const hasVideo = (u) => { const k = u.split("?")[0]; return !!((window.VIDEOS || {})[k] || ((window.VIDEO_EXTRA || {}).hidden || {})[k]); };

  window.showGallery = (slug) => {
    const sid = story.id;
    const picked = new Set();
    const filter = { outfit: "*", place: "*", pic: "*", kind: "*", video: false };
    const who = () => (story.cast || []).find((x) => x.slug === slug);
    if (!who()) return;
    const placeName = (k) => ((story.places || []).find((p) => flat(p.name) === k) || {}).name || k;
    const opt = (v, label, cur) => `<option value="${esc(v)}"${v === cur ? " selected" : ""}>${esc(label)}</option>`;

    modal(`<div class="glhead"><h2>🗂 ${esc(who().name)}<span class="glsub">: all pictures</span></h2><button type="button" id="glBin" title="Pictures and videos you removed or replaced">🗑 Bin</button><button type="button" id="glBack">Back</button><button type="button" id="glClose" aria-label="Close this window" title="Close">✕</button></div>
      <p class="hint glhint">Tap pictures to pick them, then move, copy or delete them together. Nothing is ever replaced: a name that is already taken gets a number. Deleted pictures go to the picture bin.</p>
      <div class="glbar"><button type="button" id="glFilterBtn" class="glfilterbtn" aria-expanded="false">Filters</button><b id="glCount" role="status"></b><span class="glspace"></span><button type="button" id="glAll">Select all</button><button type="button" id="glNone">Clear</button></div>
      <div class="glfilters" id="glFilters"></div>
      <div class="glgrid" id="glGrid" tabindex="0" aria-label="Pictures"></div>
      <div class="glstatus hint" id="glStatus" role="status"></div>
      <div class="glactions hidden" id="glActions">
        <label class="glto">To outfit <select id="glToOutfit"></select></label><label class="glto">At place <select id="glToPlace"></select></label>
        <div class="glbtns"><button type="button" id="glMove" class="primary">Move</button><button type="button" id="glCopy" title="The copy keeps the saved prompt. Videos are not copied.">Copy</button><button type="button" id="glDelete" class="danger">Delete</button></div>
      </div>`);
    $("modalCard").classList.add("wide", "glcard");
    $("glFilterBtn").onclick = () => $("glFilterBtn").setAttribute("aria-expanded", $("glFilters").classList.toggle("open"));

    const shownList = () => allPictures(who()).filter((p) =>
      (filter.outfit === "*" || (filter.outfit === "" ? !p.outfit : p.outfit === filter.outfit)) &&
      (filter.place === "*" || (filter.place === "" ? !p.place : p.place === filter.place)) &&
      (filter.pic === "*" || (filter.pic.startsWith("cat:") ? !!p.name && moodCategoryId(p.name) === filter.pic.slice(4) : base(p.name) === filter.pic)) &&
      (filter.kind === "*" || (filter.kind === "main" ? ["current", "outfit", "place"].includes(p.where) : p.where === filter.kind)) &&
      (!filter.video || hasVideo(p.url)));

    // The choices offered follow what the character has now (they change after a move or delete).
    function drawFilters() {
      const c = who(), all = allPictures(c);
      const outfits = [...new Set([...Object.keys(c.outfits || {}), ...all.map((p) => p.outfit).filter(Boolean)])].sort();
      const places = [...new Set(all.map((p) => p.place).filter(Boolean))].sort();
      const names = [...new Set(all.map((p) => base(p.name)).filter(Boolean))].sort();
      const cats = ((config && config.image_categories) || []).filter((k) => all.some((p) => p.name && moodCategoryId(p.name) === k.id));
      const keep = (key, ok) => { if (!ok.includes(filter[key])) filter[key] = "*"; };
      keep("outfit", ["*", "", ...outfits]); keep("place", ["*", "", ...places]); keep("pic", ["*", ...cats.map((k) => "cat:" + k.id), ...names]);
      $("glFilters").innerHTML = `<label>Outfit <select data-f="outfit">${opt("*", "All", filter.outfit)}${opt("", "Usual clothes", filter.outfit)}${outfits.map((o) => opt(o, o, filter.outfit)).join("")}</select></label>
        <label>Place <select data-f="place">${opt("*", "All", filter.place)}${opt("", "No place", filter.place)}${places.map((p) => opt(p, placeName(p), filter.place)).join("")}</select></label>
        <label>Expression or action <select data-f="pic">${opt("*", "All", filter.pic)}${cats.length ? `<optgroup label="Categories">${cats.map((k) => opt("cat:" + k.id, k.name, filter.pic)).join("")}</optgroup>` : ""}<optgroup label="Names">${names.map((n) => opt(n, n, filter.pic)).join("")}</optgroup></select></label>
        <label>Show <select data-f="kind">${opt("*", "Everything", filter.kind)}${opt("main", "In use (no earlier or extra)", filter.kind)}${opt("earlier", "Earlier versions", filter.kind)}${opt("extra", "Extra pictures", filter.kind)}</select></label>
        <label class="chk"><input type="checkbox" data-f="video"${filter.video ? " checked" : ""}> With video only</label>`;
      // destinations
      const to = $("glToOutfit").value, at = $("glToPlace").value;
      $("glToOutfit").innerHTML = opt("", "Usual clothes", to) + Object.keys(c.outfits || {}).sort().map((o) => opt(o, o, to)).join("");
      $("glToPlace").innerHTML = opt("", "No place", at) + (story.places || []).map((p) => opt(flat(p.name), p.name, at)).join("");
    }

    function drawCount() {
      const shown = shownList(), hidden = [...picked].filter((u) => !shown.some((p) => p.url === u)).length;
      $("glCount").textContent = `${shown.length} of ${allPictures(who()).length} · ${picked.size} selected${hidden ? ` (${hidden} hidden by filters)` : ""}`;
      ["glMove", "glCopy", "glDelete"].forEach((id) => ($(id).disabled = !picked.size));
      $("glNone").disabled = !picked.size;
      $("glActions").classList.toggle("hidden", !picked.size);
      const on = ["outfit", "place", "pic", "kind"].filter((k) => filter[k] !== "*").length + (filter.video ? 1 : 0);
      $("glFilterBtn").textContent = on ? `Filters (${on} on)` : "Filters";
      $("glFilterBtn").classList.toggle("on", !!on);
    }

    function drawGrid() {
      const have = new Set(allPictures(who()).map((p) => p.url));
      [...picked].forEach((u) => { if (!have.has(u)) picked.delete(u); });
      const list = shownList();
      $("glGrid").innerHTML = list.length ? list.map((p) => {
        const labels = [p.outfit, p.place ? "📍 " + placeName(p.place) : "", p.where === "earlier" ? "earlier version" : p.where === "extra" ? "extra" : "", hasVideo(p.url) ? "🎞 video" : ""].filter(Boolean);
        const tags = labels.join(" · ");
        return `<figure class="glitem${picked.has(p.url) ? " on" : ""}" data-url="${esc(p.url)}"><button type="button" class="glpick" aria-pressed="${picked.has(p.url)}" aria-label="Select ${esc(p.name || "unnamed picture")} ${esc(tags)}"><img loading="lazy" src="${thumbUrl(p.url, 220)}" alt=""><span class="gltick">✓</span></button>
          <figcaption><b>${esc(p.name || "no name yet")}</b><small>${labels.map((l) => `<span class="gltag">${esc(l)}</span>`).join(" · ")}</small><a href="${esc(p.url)}" target="_blank" title="Open the full picture">🔍</a></figcaption></figure>`;
      }).join("") : '<p class="hint glempty">No pictures match these filters.</p>';
      drawCount();
    }

    const redraw = () => { if (!$("glGrid") || story.id !== sid) return; if (!who()) return; const at = $("glGrid").scrollTop; drawFilters(); drawGrid(); $("glGrid").scrollTop = at; };
    window.galleryRefresh = redraw;

    $("glFilters").onchange = (e) => { const f = e.target.dataset.f; if (!f) return; filter[f] = f === "video" ? e.target.checked : e.target.value; drawGrid(); $("glGrid").scrollTop = 0; };
    $("glGrid").onclick = (e) => {
      if (e.target.closest("a")) return;
      const fig = e.target.closest(".glitem"); if (!fig) return;
      const u = fig.dataset.url, on = !picked.has(u);
      $("glStatus").textContent = "";
      if (on) picked.add(u); else picked.delete(u);
      fig.classList.toggle("on", on); fig.querySelector(".glpick").setAttribute("aria-pressed", on); drawCount();
    };
    // redrawing keeps the pictures where the player scrolled to
    const redrawKeepingPlace = () => { const at = $("glGrid").scrollTop; drawGrid(); $("glGrid").scrollTop = at; };
    $("glAll").onclick = () => { shownList().forEach((p) => picked.add(p.url)); redrawKeepingPlace(); };
    $("glNone").onclick = () => { picked.clear(); redrawKeepingPlace(); };

    async function act(action) {
      const urls = [...picked], n = urls.length, outfit = $("glToOutfit").value, place = $("glToPlace").value;
      if (!n) return;
      const shown = new Set(shownList().map((p) => p.url)), hidden = urls.filter((u) => !shown.has(u)).length;
      const extra = hidden ? `\n\n${hidden} of them are not shown by the current filters.` : "";
      const dest = [outfit ? `outfit “${outfit}”` : "usual clothes", place ? `at ${placeName(place)}` : ""].filter(Boolean).join(" ");
      const ask = action === "delete" ? `Delete ${n} picture${n > 1 ? "s" : ""}? They go to the picture bin for 30 days.` : `${action === "move" ? "Move" : "Copy"} ${n} picture${n > 1 ? "s" : ""} to ${dest}?`;
      if (!confirm(ask + extra)) return;
      const buttons = ["glMove", "glCopy", "glDelete"].map($); buttons.forEach((b) => (b.disabled = true)); $("glStatus").textContent = "Working…";
      try {
        const r = await api(`/stories/${sid}/cast/${encodeURIComponent(slug)}/pictures-bulk`, { method: "POST", body: { action, urls, outfit: action === "delete" ? "" : outfit, place: action === "delete" ? "" : place } });
        story = r.story; if (window.refreshVideos) await refreshVideos(); renderAll();
        picked.clear(); redraw();
        const why = {};
        r.skipped.forEach((x) => (why[x.reason] = [...(why[x.reason] || []), x.label]));
        const verb = { move: "Moved", copy: "Copied", delete: "Deleted" }[action];
        const left = Object.entries(why).map(([w, l]) => `${l.slice(0, 4).join(", ")}${l.length > 4 ? ` and ${l.length - 4} more` : ""}: ${w}`).join("; ");
        if ($("glStatus")) $("glStatus").textContent = !r.done && r.skipped.length ? `Nothing was ${verb.toLowerCase()}. ${left}.` + (r.skipped.some((x) => x.reason === "it is already there") ? " Choose a different outfit or place." : "")
          : `✔ ${verb} ${r.done} picture${r.done === 1 ? "" : "s"}.` + (r.skipped.length ? ` ${r.skipped.length} left as they were: ${left}.` : "");
        if (!r.done) { urls.forEach((u) => picked.add(u)); redraw(); }      // keep the picks so another destination can be chosen
      } catch (err) { if ($("glStatus")) $("glStatus").textContent = err.message; drawCount(); }
    }
    $("glMove").onclick = () => act("move");
    $("glCopy").onclick = () => act("copy");
    $("glDelete").onclick = () => act("delete");
    $("glBin").onclick = () => showPictureBin(() => showGallery(slug));
    $("glBack").onclick = () => showCharacter(slug, "Images");
    $("glClose").onclick = () => { closeModal(); renderAll(); };
    redraw();
  };
})();
