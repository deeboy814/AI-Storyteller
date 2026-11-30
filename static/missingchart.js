// The missing-picture chart: picture names down the side; usual clothes, outfits and places across the top. A gap is a button that draws that picture.
// Opened from the Images tab (📊 Missing pictures). Drawing runs as a background job on the server, so it keeps going if the window is closed.
(function () {
  const flat = (s) => String(s || "").toLowerCase().replace(/\s+/g, " ").trim();
  const waiting = new Set();      // "story|character|outfit|place|name" of pictures asked for and not drawn yet (kept while the page is open)
  let redrawOpen = null;          // redraws the chart that is open now
  const keep = { rows: "have", cols: "", wear: "", numbered: false };

  window.showMissingChart = async (slug) => {
    const sid = story.id;
    const who = () => (story.cast || []).find((x) => x.slug === slug);
    if (!who()) return;
    let info;
    try { info = await api(`/stories/${sid}/cast/${encodeURIComponent(slug)}/chart-rows`); } catch (e) { alert(e.message); return; }
    const unclothed = new Set(info.unclothed);
    const outfitsOn = () => !!(story.art && story.art.outfits);
    const outfits = () => (outfitsOn() ? Object.keys(who().outfits || {}) : []);
    const places = () => (story.places || []).map((p) => ({ key: flat(p.name), name: p.name }));
    if (!keep.cols) keep.cols = outfits().length ? "outfits" : places().length ? "places" : "outfits";
    if (keep.rows !== "have" && !info.sets.some((x) => x.id === keep.rows)) keep.rows = "have";
    const opt = (v, label, cur) => `<option value="${esc(v)}"${v === cur ? " selected" : ""}>${esc(label)}</option>`;

    modal(`<div class="glhead"><h2>📊 ${esc(who().name)}<span class="glsub">: missing pictures</span></h2><button type="button" id="mcBack">Back</button><button type="button" id="mcClose" aria-label="Close this window" title="Close">✕</button></div>
      <p class="hint glhint">Press <b>＋</b> to draw that picture with your picture maker. The button under a column's name draws all its gaps (it asks first). Paid picture services charge for each picture.</p>
      <div class="mcfilters">
        <label>Rows <select id="mcRows">${opt("have", "Pictures they have", keep.rows)}${info.sets.map((x) => opt(x.id, x.label, keep.rows)).join("")}</select></label>
        <label>Columns <select id="mcCols">${opt("outfits", "Outfits", keep.cols)}${opt("places", "Places", keep.cols)}${opt("both", "Outfits and places", keep.cols)}</select></label>
        <label id="mcWearWrap">At places, wearing <select id="mcWear"></select></label>
        <label class="chk"><input type="checkbox" id="mcNumbered"${keep.numbered ? " checked" : ""}> Show numbered extras (smile 2…)</label>
      </div>
      <div class="mcsum" id="mcSum" role="status"></div>
      <div class="mcwrap" id="mcWrap"></div>
      <div class="glstatus hint" id="mcStatus" role="status"></div>`);
    $("modalCard").classList.add("wide", "glcard", "mccard");
    foldWear();

    function foldWear() {
      if (!outfits().includes(keep.wear)) keep.wear = "";
      $("mcWear").innerHTML = opt("", "Usual clothes", keep.wear) + outfits().map((o) => opt(o, o, keep.wear)).join("");
    }

    function columns() {
      const cols = [{ outfit: "", place: "", title: "Usual", sub: "" }];
      if (keep.cols !== "places") outfits().forEach((o) => cols.push({ outfit: o, place: "", title: o, sub: "outfit" }));
      if (keep.cols !== "outfits") places().forEach((p) => cols.push({ outfit: keep.wear, place: p.key, title: p.name, sub: keep.wear ? `in ${keep.wear}` : "place" }));
      return cols;
    }
    const picsOf = (c, col) => col.place ? (c.place_pics || {})[col.outfit ? `${col.place}@${col.outfit}` : col.place] || {} : col.outfit ? (c.outfit_pics || {})[col.outfit] || {} : c.moods || {};

    function rowNames() {
      const c = who();
      let names = keep.rows === "have"
        ? [...new Set([...Object.keys(c.moods || {}), ...[c.outfit_pics, c.place_pics].flatMap((f) => Object.values(f || {}).flatMap((d) => Object.keys(d || {})))])]
        : [...info.sets.find((x) => x.id === keep.rows).names];
      // numbered extras of a kind (smile 2, smile 3) are further takes of the same picture, not gaps worth filling everywhere
      if (!keep.numbered) names = names.filter((m) => { const n = m.match(/^(.*?)\s*(\d+)$/); return !n || +n[2] === 1 || !names.some((x) => x === n[1] || x === `${n[1]} 1`); });
      return names;
    }

    const cellKey = (col, m) => [sid, slug, col.outfit, col.place, m].join("|");
    // "have", "no" (this picture type has no outfit version), "wait" (asked for) or "gap"
    const stateOf = (col, m) => (picsOf(who(), col)[m] ? "have" : col.outfit && unclothed.has(m) ? "no" : waiting.has(cellKey(col, m)) ? "wait" : "gap");

    function draw() {
      if (!$("mcWrap") || story.id !== sid || !who()) return;
      const wrap = $("mcWrap"), at = [wrap.scrollTop, wrap.scrollLeft], cols = columns(), names = rowNames();
      $("mcWearWrap").classList.toggle("hidden", keep.cols === "outfits" || !outfits().length);
      let have = 0, gaps = 0;
      const head = cols.map((col, i) => {
        const missing = names.filter((m) => stateOf(col, m) === "gap").length;
        return `<th scope="col"><span class="mctitle" title="${esc(col.title)}">${esc(col.title)}</span><small>${esc(col.sub)}</small>${missing ? `<button type="button" class="mcfill" data-c="${i}" title="Draw all ${missing} gaps in this column">Draw ${missing}</button>` : '<small class="mcdone">no gaps</small>'}</th>`;
      }).join("");
      const body = names.map((m) => `<tr><th scope="row">${esc(m)}</th>${cols.map((col, i) => {
        const st = stateOf(col, m), label = `${m}, ${col.title}`;
        if (st === "have") { have++; const u = picsOf(who(), col)[m]; return `<td><a href="${esc(u)}" target="_blank" title="${esc(label)}: open the picture"><img loading="lazy" src="${thumbUrl(u, 140)}" alt="${esc(label)}"></a></td>`; }
        if (st === "no") return `<td><span class="mcno" title="This picture shows the body without clothes, so it has no outfit version">—</span></td>`;
        if (st === "wait") return `<td><span class="mcwait" title="${esc(label)}: waiting to be drawn">⏳</span></td>`;
        gaps++; return `<td><button type="button" class="mcgap" data-c="${i}" data-m="${esc(m)}" title="Draw ${esc(label)}" aria-label="Draw ${esc(label)}">＋</button></td>`;
      }).join("")}</tr>`).join("");
      wrap.innerHTML = names.length ? `<table class="mctable"><thead><tr><td></td>${head}</tr></thead><tbody>${body}</tbody></table>` : '<p class="hint">They have no pictures yet. Choose a set under Rows to see what can be drawn.</p>';
      $("mcSum").textContent = `${have} drawn · ${gaps} missing` + (outfitsOn() ? "" : " · outfits are switched off (🖼 Art → Style & options)") + (keep.cols !== "outfits" && !places().length ? " · this story has no places yet" : "");
      wrap.scrollTop = at[0]; wrap.scrollLeft = at[1];
    }
    redrawOpen = draw;

    const say = (t) => { if ($("mcStatus") && story.id === sid) $("mcStatus").textContent = t; };

    async function fetchStory() {
      if (!story || story.id !== sid) return;
      const fresh = await api(`/stories/${sid}`);
      if (story.id === sid) story = fresh;
    }

    async function ask(col, moods) {
      const keys = moods.map((m) => cellKey(col, m));
      keys.forEach((k) => waiting.add(k)); redrawOpen && redrawOpen();
      try {
        const r = await api(`/stories/${sid}/cast/${encodeURIComponent(slug)}/draw-set`, { method: "POST", body: { moods, outfit: col.outfit, place: col.place } });
        say(`Queued ${r.moods.length} picture${r.moods.length === 1 ? "" : "s"}. It carries on if you close this window; ⏹ Stop pictures cancels.`);
        let seen = 0;
        const job = await watchJob(r.job, async (j) => {
          if (j.current) say(j.current);
          if (j.done > seen) { seen = j.done; await fetchStory(); redrawOpen && redrawOpen(); }
        });
        const failed = (job.result && job.result.failed) || [], drawn = ((job.result && job.result.drawn) || []).length;
        say(job.status === "error" ? `Drawing stopped: ${job.error}` : failed.length ? `Drew ${drawn}. Could not draw: ${failed.join("; ")}` : `✔ Drew ${drawn} picture${drawn === 1 ? "" : "s"}.`);
      } catch (err) { say(err.message); }
      keys.forEach((k) => waiting.delete(k));
      try { await fetchStory(); } catch (e) { /* the chart still shows what it had */ }
      if (story && story.id === sid) { renderAll(); if (window.refreshArtSuggestions) refreshArtSuggestions(); }
      redrawOpen && redrawOpen();
    }

    $("mcRows").onchange = (e) => { keep.rows = e.target.value; draw(); $("mcWrap").scrollTop = 0; };
    $("mcCols").onchange = (e) => { keep.cols = e.target.value; draw(); $("mcWrap").scrollLeft = 0; };
    $("mcWear").onchange = (e) => { keep.wear = e.target.value; draw(); };
    $("mcNumbered").onchange = (e) => { keep.numbered = e.target.checked; draw(); };
    $("mcWrap").onclick = (e) => {
      const b = e.target.closest("button"); if (!b) return;
      const col = columns()[+b.dataset.c]; if (!col) return;
      if (b.classList.contains("mcgap")) { ask(col, [b.dataset.m]); return; }
      const missing = rowNames().filter((m) => stateOf(col, m) === "gap");
      if (missing.length && confirm(`Draw ${missing.length} picture${missing.length === 1 ? "" : "s"} for “${col.title}”${col.sub && col.sub.startsWith("in ") ? ` (${col.sub})` : ""}? They are drawn one after another; paid picture services charge for each one.`)) ask(col, missing);
    };
    $("mcBack").onclick = () => showCharacter(slug, "Images");
    $("mcClose").onclick = () => { closeModal(); renderAll(); };
    draw();
  };
})();
