// Side panel: the tracked data of the story (scene, you, characters), with this turn's changes marked and before/after on hover.
let TRACKER_FIELDS = [];
const STATUS_WORDS = { normal: "Normal", immune: "Immune", zombie: "Zombie", dead: "Dead" };

function activeFields() {
  const sb = (story && story.sidebar) || { mode: "prompt" };
  if (sb.mode === "ai" && sb.schema) return sb.schema;
  if (sb.mode === "player" || (sb.mode === "prompt" && (sb.custom || []).length)) return TRACKER_FIELDS.filter((f) => (sb.fields || []).includes(f.id)).concat(sb.custom || []);
  return TRACKER_FIELDS.filter((f) => !f.legacy || hasValue(f));
}
function hasValue(f) {   // the story has written something there (older kinds of values show only then, or when they are ticked)
  const tr = (story && story.tracker) || {}, [sec, k] = f.id.split("."), rows = sec === "chars" ? Object.values(tr.chars || {}) : [tr[sec] || {}];
  return rows.some((r) => r[k] != null && r[k] !== "");
}
const fmtVal = (v) => (v === null || v === undefined ? "(nothing yet)" : Array.isArray(v) ? (v.map((q) => q.name + (q.status && q.status !== "active" ? ` (${q.status})` : "")).join(", ") || "(none)") : STATUS_WORDS[v] || String(v));
let panelTab = (() => { try { return localStorage.getItem("panelTab") || ""; } catch (e) { return ""; } })();
let panelMin = (() => { try { return localStorage.getItem("panelMin") === "1"; } catch (e) { return false; } })();
const openSheets = new Set();   // character sheets opened in the Cast pane (kept across updates)
function sheetBlockHtml(c) {   // a character's sheet (stats, notes, picture) inside the side panel's Cast list; empty unless sheets are on for this story and they have one
  const sb = story.statsheets || {}; if (!sb.on || !c || c.player) return "";
  const sh = (sb.items || {})[c.slug]; if (!sh || !((sh.stats || []).length || (sh.notes || "").trim())) return "";
  const n = (sh.stats || []).length;
  return `<details class="pcsheet" data-slug="${esc(c.slug)}"${openSheets.has(c.slug) ? " open" : ""}><summary>📋 Sheet${n ? ` · ${n} stat${n > 1 ? "s" : ""}` : ""}</summary>`
    + (sh.stats || []).map((x) => `<div class="kv"><small>${esc(x.name)}</small> ${esc(x.value)}</div>`).join("")
    + ((sh.notes || "").trim() ? `<div class="kv sheetnotes"><small>Notes</small> ${esc(sh.notes)}</div>` : "")
    + (sh.image ? `<a href="${esc(sh.image)}" target="_blank"><img class="sheetimg" loading="lazy" src="${esc(sh.image)}" alt=""></a>` : "")
    + `<div class="qstat"><a href="#" class="sheetedit" data-slug="${esc(c.slug)}">✎ Edit sheet</a></div></details>`;
}
const openQuests = new Set();   // quest rows the player has opened (kept across updates)

// The latest dice roll the app made, at the top of the side panel. It belongs to the player's most recent move: the moment a later move has no roll, it is gone.
function rollCardHtml() {
  if (!story) return "";
  const last = [...(story.turns || [])].reverse().find((t) => t.role === "user");
  const r = last && last.roll; if (!r) return "";
  const kind = /critical success/.test(r.outcome) ? "crit" : /critical failure/.test(r.outcome) ? "fumble" : /partial/.test(r.outcome) ? "part" : /success/.test(r.outcome) ? "win" : "lose";
  const sign = (n) => (n >= 0 ? "+" : "−") + Math.abs(n);
  const dice = r.rolls && r.rolls.length > 1 ? `d20 ${r.die} <small>(${r.rolls.join(", ")})</small>` : `d20 ${r.die}`;
  return `<div class="rollcard ${kind}" title="Rolled by the app. The narrator had to play this outcome."><div class="rcl"><span>🎲 ${esc(r.label || "Plain d20")}${r.label ? ` <small>${sign(r.mod)}</small>` : ""}</span><span class="rcdc">vs ${r.dc} · ${esc(r.difficulty)}</span></div>
    <div class="rcm"><span class="rcn">${r.total}</span><span class="rcsum">${dice} ${sign(r.mod)}</span></div><div class="rco">${esc(r.outcome)}${r.margin ? ` <small>by ${Math.abs(r.margin)}</small>` : ""}</div></div>`;
}
function panelSidebarHtml() {
  const tr = story && story.tracker; if (!tr) return "";
  const F = activeFields().filter((f) => !f.hidden), byId = Object.fromEntries(F.map((f) => [f.id, f])), changes = tr.changes || [];
  const find = (s, n, k) => changes.find((c) => c.s === s && (c.n || null) === (n || null) && c.k === k);
  // stat points the player spends with buttons (a number tracker with a "spend on" list)
  const pf = F.find((f) => f.kind === "number" && (f.spend_on || []).length && /^(me|scene)\./.test(f.id));
  const spendIds = new Set(pf ? pf.spend_on : []), pointsNow = pf ? Number((tr[pf.id.split(".")[0]] || {})[pf.id.split(".")[1]]) || 0 : 0;
  const pendingOf = (id) => ((tr._spent || []).find((r) => r.id === id) || {}).n || 0;
  const tipOf = (c) => `Before: ${fmtVal(c.b)}  →  After: ${fmtVal(c.a)}`;
  const mark = (c) => (c ? ` chg" title="${esc(tipOf(c))}` : "");
  const chip = (v, c) => `<span class="stchip st-${STATUS_WORDS[v] ? v : "other"}${mark(c)}">${esc(STATUS_WORDS[v] || v)}</span>`;
  const bar = (f, v, lo, hi, ch) => {
    const span = hi - lo || 1, zero = Math.max(0, Math.min(100, (-lo / span) * 100)), pos = Math.max(0, Math.min(100, ((v - lo) / span) * 100));
    const fill = v >= 0 && lo < 0 ? `left:${zero}%;width:${pos - zero}%` : v < 0 ? `left:${pos}%;width:${zero - pos}%` : `left:0;width:${pos}%`;
    return `<div class="aff${mark(ch)}"><i class="${v < 0 ? "neg" : ""}" style="${fill}"></i>${lo < 0 ? `<b style="left:${zero}%"></b>` : ""}</div>`;
  };
  const kv = (sec, pick = () => true) => F.filter((f) => pick(f) && f.id.startsWith(sec + ".") && f.id !== "me.status" && f.kind !== "quests" && (tr[sec] || {})[f.id.split(".")[1]] != null && tr[sec][f.id.split(".")[1]] !== "")
    .map((f) => {
      const k = f.id.split(".")[1], c = find(sec, null, k), v = tr[sec][k];
      if (f.kind === "slider" && typeof v === "number") {
        const d = c && typeof c.b === "number" && typeof c.a === "number" ? c.a - c.b : 0;
        return `<div class="kv"><small>${esc(f.label)} ${v}${d ? ` <span class="${d > 0 ? "up" : "down"}">${d > 0 ? "+" : ""}${d}</span>` : ""}</small></div>${bar(f, v, f.min ?? 0, f.max ?? 100, c)}`;
      }
      if (f.custom && f.kind === "text" && String(v).includes(" | ")) return `<div class="kv${mark(c)}"><small>${esc(f.label)}</small>${String(v).split(" | ").map((x) => `<div>• ${esc(x)}</div>`).join("")}</div>`;
      const nxt = f.levels && f.levels.length ? nextLevelAt(f.levels, v, f.max_level) : null;
      // both buttons always take their place (hidden when they can't be used), so nothing in the row moves when a point is spent or taken back
      const spendBtns = spendIds.has(f.id) ? ` <span class="spendbtns"><button class="spend${pendingOf(f.id) > 0 ? "" : " ghost"}" data-id="${esc(f.id)}" data-n="-1" title="Take back a point you just spent">−</button><button class="spend${pointsNow > 0 && !(pf.spend_cap && Number(v) >= pf.spend_cap) ? "" : " ghost"}" data-id="${esc(f.id)}" data-n="1" title="Spend a point on ${esc(f.label)}">+</button></span>` : "";
      return `<div class="kv${mark(c)}"><small>${esc(f.label)}</small> ${spendIds.has(f.id) || f === pf ? `<span class="ptsnum">${esc(String(v))}</span>` : esc(String(v))}${nxt ? ` <span class="muted">/ ${nxt}</span>` : ""}${f.kind === "number" && f.unit ? " " + esc(f.unit) : ""}${spendBtns}</div>`;
    }).join("");
  const clk = tr._clock && Number.isFinite(tr._clock.min) ? tr._clock.min : null;
  const hhmm = (m) => `${String(Math.floor(m / 60) % 24).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
  const wdN = tr._wd && Number.isInteger(tr._wd.i) ? ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][tr._wd.i % 7] : "";
  const clockPill = clk == null && !wdN ? "" : clk == null ? `<div class="kv clockpill" title="The in-world day of the week, kept by the app. Click to set it."><small>Day</small> <b>${wdN}</b></div>` : `<div class="kv clockpill" title="The in-world time and day, kept by the app. Click to set it."><small>Clock</small> <b>${wdN ? wdN.slice(0, 3) + " " : ""}${hhmm(clk)}</b> <span class="muted">${["night", "dawn", "morning", "midday", "afternoon", "evening"][(() => { const h = clk / 60; return h < 5 || h >= 21 ? 0 : h < 7 ? 1 : h < 11 ? 2 : h < 14 ? 3 : h < 17 ? 4 : 5; })()]}</span></div>`;
  const placeF = F.find((f) => f.id.startsWith("scene.") && /\b(place|location|where)\b/i.test(f.label || "")), placeV = placeF && (tr.scene || {})[placeF.id.split(".")[1]];
  const myName = (tr.me && tr.me.name) || (story.avatar && story.avatar.name) || "You", myPic = story.avatar_image;
  const youCard = `<div class="youcard"><span class="pav">${myPic ? `<img src="${thumbUrl(myPic, 96)}" alt="">` : esc(myName.charAt(0).toUpperCase())}</span><div class="youtxt"><b>${esc(myName)}</b>${placeV ? `<small>📍 ${esc(String(placeV))}</small>` : ""}</div><button class="youedit" title="Edit your character (Player)">✎</button></div>`;
  const pointsBanner = pf && pointsNow > 0 ? `<div class="ptsbanner">⭐ <b>${pointsNow}</b> ${esc(pf.label.toLowerCase())} to spend <button class="ptsopen">Assign…</button></div>` : "";
  const meStatus = byId["me.status"] && tr.me && tr.me.status ? `<div>${chip(tr.me.status, find("me", null, "status"))}</div>` : "";
  const needsArt = new Set();     // characters without pictures (marked on the tab that shows the cast)
  const cf = F.filter((f) => f.id.startsWith("chars."));
  const names = Object.keys(tr.chars || {}).filter((n) => cf.some((f) => tr.chars[n][f.id.split(".")[1]] != null));
  const gauges = cf.filter((f) => f.kind === "slider"), sortKey = gauges[0] ? gauges[0].id.split(".")[1] : null;
  names.sort((a, b) => (sortKey ? (tr.chars[b][sortKey] ?? -1e9) - (tr.chars[a][sortKey] ?? -1e9) : a.localeCompare(b)));
  const peopleHtml = (wants, sheets) => {      // one card for each character, with the trackers this tab shows
    const sl = gauges.filter((f) => wants("rel", f)), sheetShown = new Set();   // cast members whose sheet is already in the list
    const build = (n) => {
      const c = tr.chars[n], cast = (story.cast || []).find((x) => x.name.toLowerCase().split(" ")[0] === n.toLowerCase().split(" ")[0]);
      const needArt = cast && !Object.keys(cast.moods || {}).length && !(story.art_dismissed || []).some((d) => d.toLowerCase() === cast.name.toLowerCase()) && (story.art || {}).suggest !== false;
      if (needArt) needsArt.add(n);
      const isNew = find("chars", n, "*"), st = cf.find((f) => f.kind === "status" && (wants("cast", f) || wants("rel", f))), stv = st && c[st.id.split(".")[1]];
      const sliders = sl.map((f) => {
        const k = f.id.split(".")[1], v = c[k]; if (v == null) return "";
        const vals = names.map((x) => tr.chars[x][k]).filter((x) => typeof x === "number"), lo = Math.min(f.min ?? 0, ...vals, 0), hi = Math.max(f.max ?? 100, ...vals), span = hi - lo || 1;
        const zero = (-lo / span) * 100, pos = ((v - lo) / span) * 100, fill = v >= 0 ? `left:${zero}%;width:${pos - zero}%` : `left:${pos}%;width:${zero - pos}%`, ch = find("chars", n, k);
        const d = ch && typeof ch.b === "number" && typeof ch.a === "number" ? ch.a - ch.b : 0;
        return `<div class="row"><small>${esc(f.label)} ${v}${d ? ` <span class="${d > 0 ? "up" : "down"}">${d > 0 ? "+" : ""}${d}</span>` : ""}</small></div><div class="aff${mark(ch)}"><i class="${v < 0 ? "neg" : ""}" style="${fill}"></i><b style="left:${zero}%"></b></div>`;
      }).join("");
      const pairOf = (k, v) => { const low = Object.keys(tr.chars || {}); const hit = low.find((x) => x.toLowerCase() === String(v).toLowerCase()) || low.find((x) => x.toLowerCase().split(" ")[0] === String(v).toLowerCase().split(" ")[0]); const back = hit && String((tr.chars[hit] || {})[k] || "").toLowerCase(); return { name: hit || v, mutual: !!back && (back === n.toLowerCase() || back === n.toLowerCase().split(" ")[0]) }; };
      const lines = cf.filter((f) => wants("cast", f)).filter((f) => f.kind === "text" || f.kind === "number" || f.kind === "pair" || (f.kind === "status" && f !== st)).map((f) => { const k = f.id.split(".")[1]; if (c[k] == null || c[k] === "") return "";
        if (f.kind === "pair") { if (/^(none|nobody|no one|n\/a|-)$/i.test(String(c[k]).trim())) return ""; const pr = pairOf(k, c[k]); const ch0 = find("chars", n, k); return `<div class="kv pairrow ${pr.mutual ? "mutual" : "oneside"}${mark(ch0)}" title="${pr.mutual ? "Both chose each other" : "Only " + esc(n) + " has chosen: " + esc(pr.name) + " has not chosen " + esc(n) + " back"}"><small>${esc(f.label)}</small> ${pr.mutual ? "💞" : "↗"} ${esc(pr.name)}${pr.mutual ? "" : " <span class=\"muted\">(not mutual)</span>"}</div>`; } const ch = find("chars", n, k); return `<div class="kv${mark(ch)}"><small>${esc(f.label)}</small> ${esc(String(c[k]))}${f.kind === "number" && f.unit ? " " + esc(f.unit) : ""}</div>`; }).join("");
      const pic = cast && normalUrl(cast) ? `<img src="${thumbUrl(normalUrl(cast), 96)}" alt="">` : esc(n.charAt(0).toUpperCase());
      const head = `<span class="pav sm">${pic}</span>`;
      const sheetH = sheets ? sheetBlockHtml(cast) : ""; if (sheetH) sheetShown.add(cast.slug);
      if (!(sliders || lines || sheetH || (stv && wants("", st)))) return "";
      return `<div class="pchar ${stv === "dead" ? "dead" : ""}"><div class="row">${head}<span class="pname" ${cast ? `data-slug="${esc(cast.slug)}"` : ""}>${esc(n)}${isNew ? ` <span class="newtag" title="First appeared this turn">new</span>` : ""}</span>${needArt ? `<button class="artneed" data-art="${esc(cast.name)}" title="${esc(cast.name)} has no pictures yet. Click to create some.">🎨</button>` : ""}${stv ? chip(stv, find("chars", n, st.id.split(".")[1])) : ""}</div>${sliders}${lines}${sheetH}</div>`;
    };
    let out = names.map(build).join("");
    for (const c of sheets && (story.statsheets || {}).on ? story.cast || [] : []) {      // characters with a sheet but no row of their own in the tracker
      if (sheetShown.has(c.slug)) continue;
      const blk = sheetBlockHtml(c); if (!blk) continue;
      out += `<div class="pchar"><div class="row"><span class="pav sm">${normalUrl(c) ? `<img src="${thumbUrl(normalUrl(c), 96)}" alt="">` : esc(c.name.charAt(0).toUpperCase())}</span><span class="pname" data-slug="${esc(c.slug)}">${esc(c.name)}</span></div>${blk}</div>`;
    }
    return out;
  };
  const questsHtml = (wants, journal) => {
    let qh = "";
    for (const f of F.filter((x) => x.kind === "quests" && wants("quests", x))) {
      const k = f.id.split(".")[1], list = (tr.me || {})[k]; if (!Array.isArray(list)) continue;
      const ch = find("me", null, k), before = Array.isArray(ch && ch.b) ? ch.b : [], same = (q) => before.find((x) => x.name === q.name);
      const act = list.filter((q) => q.status === "active").length;
      qh += `<div class="qhead"><b>${esc(f.label)}</b> <small>${act} active</small></div>` + (list.length ? list.map((q) => {
        const old = same(q), isNew = ch && !old, changed = ch && old && JSON.stringify(old) !== JSON.stringify(q), done = q.status === "completed", fail = q.status === "failed";
        const ob = q.objectives || [], dn = ob.filter((o) => o.done).length, open = openQuests.has(q.name) || done;
        const qk = (x) => String(x).toLowerCase().replace(/[^a-z0-9]+/g, " ").trim(), dlr = (tr._deadlines || []).find((d) => qk(d.name) === qk(q.name) || qk(q.name).includes(qk(d.name)) || qk(d.name).includes(qk(q.name)));
        const dayF = F.find((x) => /^day$/i.test(x.label) && /^(scene|me)\./.test(x.id)), dayRaw = dayF ? String((tr[dayF.id.split(".")[0]] || {})[dayF.id.split(".")[1]] ?? "") : "", dayNow = /\d/.test(dayRaw) ? parseInt(dayRaw.replace(/^\D+/, ""), 10) : NaN;   // "Day 2" or 2
        const left = dlr && !isNaN(dayNow) ? dlr.day - dayNow : NaN;
        const dlText = !dlr ? "" : isNaN(left) ? "Day " + dlr.day : left < 0 ? `overdue by ${-left} day${left === -1 ? "" : "s"}` : left === 0 ? "due today" : `${left} day${left === 1 ? "" : "s"} left`;
        const dlBadge = dlr && q.status === "active" ? ` <span class="dlbadge dledit${left < 0 ? " over" : left === 0 ? " today" : ""}" data-dl="${esc(q.name)}" data-day="${dlr.day}" title="Deadline: Day ${dlr.day}${isNaN(dayNow) ? "" : " (it is Day " + dayNow + ")"}. Click to change or remove it.">⏰ ${dlText}</span>` : "";
        const dlAdd = !dlr && q.status === "active" ? `<div class="qstat"><a href="#" class="dledit" data-dl="${esc(q.name)}" data-day="">⏰ Set a deadline</a></div>` : "";
        const tip = isNew ? "New this turn" : changed ? `Before: ${old.status}${old.objectives && old.objectives.length ? ", " + old.objectives.filter((o) => o.done).length + "/" + old.objectives.length + " objectives" : ""}  →  After: ${q.status}${ob.length ? ", " + dn + "/" + ob.length + " objectives" : ""}` : "";
        return `<details class="quest ${q.status}${isNew || changed ? " chg" : ""}" data-q="${esc(q.name)}"${open ? " open" : ""}${tip ? ` title="${esc(tip)}"` : ""}><summary><span class="qn">${esc(q.name)}${dlBadge}</span>${isNew ? ` <span class="newtag">new</span>` : ""}
          <span class="stchip ${done ? "st-immune" : fail ? "st-dead" : "st-other"}">${done ? "✓ Completed" : fail ? "Failed" : ob.length ? `${dn}/${ob.length}` : "Active"}</span></summary>
          <div class="qbody">${ob.length ? `<ul class="qobj">${ob.map((o) => `<li class="${o.done ? "done" : ""}">${o.done ? "✓" : "○"} ${esc(o.text)}</li>`).join("")}</ul>` : ""}
          ${q.reward ? `<div class="qrew"><small>${done ? "Reward granted" : "Reward"}</small> ${esc(q.reward)}</div>` : ""}<div class="qstat"><small>Status</small> ${esc(q.status)}</div>${dlAdd}</div></details>`;
      }).join("") : `<div class="side-empty">No quests right now.</div>`);
    }
    const jr = (tr.journal || []).slice().reverse();
    if (journal && F.some((x) => x.kind === "quests") && jr.length) {
      if (!qh && F.some((x) => x.kind === "quests" && wants("quests", x))) qh = `<div class="qhead"><b>Quests</b> <small>0 active</small></div><div class="side-empty">No quests right now.</div>`;
      qh += `<details class="qjournal"><summary>Journal · ${jr.length} finished</summary>${jr.map((q) => `<div class="qj ${q.status}"><span class="stchip ${q.status === "completed" ? "st-immune" : "st-dead"}">${q.status === "completed" ? "✓" : "✗"}</span> <b>${esc(q.name)}</b>${q.reward ? ` <small class="muted">${esc(q.reward)}</small>` : ""}${q.turn ? ` <small class="muted">· turn ${q.turn}</small>` : ""}</div>`).join("")}</details>`;
    }
    return qh;
  };
  const tabHtml = (t) => {
    const has = (b) => t.show.includes(b), wants = (b, f) => has(b) || t.show.includes("f:" + f.id);      // the whole block, or this one tracker
    const points = pf && [pf.id, ...pf.spend_on].some((id) => byId[id] && wants(isItemField(byId[id]) ? "items" : "stats", byId[id])) ? pointsBanner : "";
    const scene = (has("clock") ? clockPill : "") + kv("scene", (f) => wants("scene", f));
    const me = points + (byId["me.status"] && wants("stats", byId["me.status"]) ? meStatus : "") + kv("me", (f) => !isItemField(f) && wants("stats", f));
    return (t.text ? `<div class="tabnote">${esc(t.text)}</div>` : "") + (has("you") ? youCard : "") + (scene ? `<h4>Scene${tr.turn ? ` · turn ${tr.turn}` : ""}</h4>${scene}` : "") + (me ? `<h4>Stats</h4>${me}` : "")
      + peopleHtml(wants, has("sheets")) + (has("inventory") && typeof invCardsHtml === "function" ? invCardsHtml() : "") + kv("me", (f) => isItemField(f) && wants("items", f)) + questsHtml(wants, has("journal"));
  };
  const list = changes.map((c) => { const f = byId[`${c.s}.${c.k}`]; return `${c.n ? c.n + " · " : ""}${c.k === "*" ? "new character" : (f ? f.label : c.k) + ": " + fmtVal(c.b) + " → " + fmtVal(c.a)}`; });
  const qn = F.filter((f) => f.kind === "quests").reduce((n, f) => { const l = (tr.me || {})[f.id.split(".")[1]]; return n + (Array.isArray(l) ? l.filter((q) => q.status === "active").length : 0); }, 0);
  const panes = tabLayout().filter((t) => t.on).map((t) => {      // a built-in tab waits until it has something to show; one you made is always there
    const html = tabHtml(t) || (isOwnTab(t) ? `<div class="side-empty">Nothing here yet.</div>` : "");
    return [t.id, tabName(t) + (t.show.includes("cast") && needsArt.size ? " 🎨" : "") + (t.show.includes("quests") && qn ? ` · ${qn}` : ""), html];
  }).filter((x) => x[2]);
  const chgbar = `<div class="chgbar${changes.length ? "" : " none"}" title="${esc(list.join("\n") || "Nothing changed in the last reply")}">${changes.length ? `● ${changes.length} change${changes.length > 1 ? "s" : ""} this turn` : "No changes this turn"}<button class="ptabcfg" title="Choose the tabs and what they show" aria-label="Choose the tabs">⚙</button></div>`;
  if (!panes.length) return chgbar + `<div class="side-empty">No tabs to show. Press ⚙ to choose some.</div>`;
  const cur = panes.some((x) => x[0] === panelTab) ? panelTab : panes[0][0];       // the tab you were on comes back when it has something to show again
  const tabs = `<div class="ptabs">${panes.length > 1 ? `<button class="ptabgo hidden" data-go="-1" title="Earlier tabs" aria-label="Earlier tabs">‹</button><div class="ptabrow">` + panes.map((x) => `<button class="ptab${x[0] === cur ? " on" : ""}" data-tab="${x[0]}">${esc(x[1])}</button>`).join("") + `</div><button class="ptabgo hidden" data-go="1" title="More tabs" aria-label="More tabs">›</button>` : `<span class="ptitle">${esc(panes[0][1])}</span>`}${(story.sidebar || {}).editable ? `<button class="pedit" title="Edit the values by hand">✎</button>` : ""}<button class="pmin" title="${panelMin ? "Show the panel" : "Minimize the panel"}">${panelMin ? "▸" : "▾"}</button></div>`;
  return chgbar + tabs + (panelMin ? "" : panes.filter((x) => x[0] === cur).map((x) => `<div class="ppane">${x[2]}</div>`).join(""));
}

// The row of tabs stays on one line. When it is wider than the panel, small arrows at its ends move it. The place is kept when the panel is redrawn.
let stripAt = 0, stripTab = null, stripWatch = null;
function bindTabStrip(el) {
  if (stripWatch) { stripWatch.disconnect(); stripWatch = null; }
  const row = el.querySelector(".ptabrow"); if (!row) return;
  const [back, on] = el.querySelectorAll(".ptabgo"), cur = row.querySelector(".ptab.on"), key = (story && story.id) + "|" + (cur && cur.dataset.tab);
  const most = () => row.scrollWidth - row.clientWidth;
  const arrows = () => {      // both take their place as soon as one is needed, so the tabs do not jump while you move through them
    const wide = row.scrollWidth > row.parentElement.clientWidth - [...row.parentElement.children].reduce((n, x) => n + (x === row || x.classList.contains("ptabgo") ? 0 : x.offsetWidth), 0) - 12;
    back.classList.toggle("hidden", !wide); on.classList.toggle("hidden", !wide);
    back.disabled = row.scrollLeft <= 1; on.disabled = row.scrollLeft >= most() - 1;
  };
  const reveal = () => { const a = cur.getBoundingClientRect(), r = row.getBoundingClientRect(); if (a.left < r.left) row.scrollLeft -= r.left - a.left; else if (a.right > r.right) row.scrollLeft += a.right - r.right; };
  let placed = false;
  const fit = () => { if (!row.clientWidth) return; arrows(); if (!placed) { row.scrollLeft = stripAt; placed = true; } if (cur && stripTab !== key) { reveal(); stripTab = key; stripAt = row.scrollLeft; } arrows(); };      // (on a phone the panel has no width until it is opened)
  fit();
  row.onscroll = () => { if (!row.isConnected || !row.clientWidth) return; stripAt = row.scrollLeft; arrows(); };
  row.onwheel = (e) => { if (most() > 0 && !e.shiftKey && Math.abs(e.deltaY) > Math.abs(e.deltaX)) { e.preventDefault(); row.scrollLeft += e.deltaY; } };
  const go = (d) => {      // the first tab that is cut off on that side moves to the other end, so every tab is seen whole once
    const r = row.getBoundingClientRect(), all = [...row.querySelectorAll(".ptab")].map((t) => t.getBoundingClientRect()), was = row.scrollLeft;
    const t = d > 0 ? all.find((x) => x.right > r.right + 1) : all.reverse().find((x) => x.left < r.left - 1);
    if (t) row.scrollLeft += d > 0 ? t.left - r.left : t.right - r.right;
    if (Math.abs(row.scrollLeft - was) < 1 || (row.scrollLeft - was) * d < 0) row.scrollLeft = was + d * row.clientWidth;      // a tab wider than the whole row
    stripAt = row.scrollLeft; arrows();
  };
  back.onclick = () => go(-1); on.onclick = () => go(1);
  stripWatch = new ResizeObserver(fit); stripWatch.observe(row.parentElement);
}
function bindPanel(el) {   // tab clicks, minimize, quest rows (called after the sidebar is drawn)
  const keep = (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* not saved */ } };
  el.querySelectorAll(".ptab").forEach((b) => b.onclick = () => { panelTab = b.dataset.tab; panelMin = false; keep("panelTab", panelTab); keep("panelMin", "0"); renderSidebar(); });
  bindTabStrip(el);
  const tc = el.querySelector(".ptabcfg"); if (tc) tc.onclick = () => openSetting("sbTabsMode");
  const ye = el.querySelector(".youedit"); if (ye) ye.onclick = () => showPlayer();
  const pe = el.querySelector(".pedit"); if (pe) pe.onclick = () => showTrackerValues();
  const m = el.querySelector(".pmin"); if (m) m.onclick = () => { panelMin = !panelMin; keep("panelMin", panelMin ? "1" : "0"); renderSidebar(); };
  el.querySelectorAll(".spend:not(.ghost)").forEach((b) => b.onclick = () => spendPoint(b.dataset.id, +b.dataset.n));
  const cp = el.querySelector(".clockpill"); if (cp) cp.onclick = async () => { const t = prompt("Set the in-world time and/or day (for example 14:30, Tuesday, or Tuesday 2:30 pm):"); if (!t) return; try { const r = await api(`/stories/${story.id}/clock/set`, { method: "POST", body: { time: t } }); story = r.story; renderSidebar(); } catch (e) { alert(e.message); } };
  const po = el.querySelector(".ptsopen"); if (po) po.onclick = () => showPoints();
  if (typeof invBind === "function") invBind(el);
  el.querySelectorAll(".dledit").forEach((b) => b.onclick = async (ev) => {
    ev.preventDefault(); ev.stopPropagation();
    const v = prompt(`Deadline for "${b.dataset.dl}": type the Day number it is due (for example 9). Leave empty to remove the deadline.`, b.dataset.day || "");
    if (v === null) return;
    const day = v.trim() === "" ? null : parseInt(v.replace(/[^0-9]/g, ""), 10);
    if (day !== null && !(day > 0)) return alert("Type a Day number, such as 9.");
    try { const r = await api(`/stories/${story.id}/quest-deadline`, { method: "PUT", body: { name: b.dataset.dl, day } }); story.tracker = r.tracker; renderSidebar(); } catch (e) { alert(e.message); }
  });
  el.querySelectorAll("details.pcsheet").forEach((d) => d.addEventListener("toggle", () => { if (d.open) openSheets.add(d.dataset.slug); else openSheets.delete(d.dataset.slug); }));
  el.querySelectorAll(".sheetedit").forEach((a) => a.onclick = (ev) => { ev.preventDefault(); showCharacter(a.dataset.slug, "Sheet"); });
  el.querySelectorAll("details.quest").forEach((d) => d.addEventListener("toggle", () => { if (d.open) openQuests.add(d.dataset.q); else openQuests.delete(d.dataset.q); }));
}

async function refreshTracker() {   // after a reply: let a background AI update finish, then show it
  if (!story) return;
  const id = story.id;
  try { const r = await api(`/stories/${id}/tracker?wait=true`); if (story && story.id === id) { story.tracker = r.tracker; story.sidebar = r.sidebar; renderSidebar(); } } catch (e) { /* keep what is shown */ }
}


function nextLevelAt(levels, v, cap) {   // same rule as the server's tracker.level_for (null at the highest level)
  const n = parseFloat(String(v).replace(",", ".").match(/-?\d+(\.\d+)?/)?.[0]); if (isNaN(n)) return null;
  const lv = levels.slice(), max = cap ? cap - 1 : 500;
  while (lv[lv.length - 1] <= n && lv.length < max) {
    const L = lv.length, gap = lv[L - 1] - (L > 1 ? lv[L - 2] : 0), step = L > 2 ? gap - (lv[L - 2] - lv[L - 3]) : 0;
    lv.push(lv[L - 1] + gap + Math.max(step, 0));
  }
  return lv.slice(0, max).find((t) => t > n) ?? null;
}

// ---- the player's own trackers: type a name, say where it lives and how it looks (text / number / slider / status)
const TRK_SCOPES = [["me", "You"], ["scene", "Scene"], ["chars", "Each character"]];
const TRK_KINDS = [["slider", "Slider (gauge)"], ["number", "Number"], ["status", "Status (labels)"], ["text", "Text"], ["quests", "Quest log (tab)"], ["history", "History (last few values of another tracker)"], ["pair", "Pair (a character's partner; both sides must agree)"]];
function trackerEditor(el, initial, ctx) {
  // ctx: { storyId?, title?, base_prompt?, models? } for the "Suggest" helper. Returns { get() } giving the cleaned list.
  let list = JSON.parse(JSON.stringify(initial || []));
  const sync = () => {
    el.querySelectorAll(".trow").forEach((r, i) => {
      const f = list[i]; if (!f) return; const g = (k) => { const x = r.querySelector(`[data-k="${k}"]`); return x ? x.value : undefined; };
      f.label = g("label"); f.scope = g("scope"); f.kind = g("kind"); f.note = g("note");
      { const hx = r.querySelector('[data-k="hidden"]'); f.hidden = !!(hx && hx.checked); }
      if (f.kind === "history") { f.of = g("of"); f.keep = g("keep"); }
      if (f.kind === "slider") { f.min = g("min"); f.max = g("max"); }
      if (f.kind === "status") f.options = g("options");
      if (f.kind === "number") { f.unit = g("unit"); f.levels = g("levels"); f.max_level = g("max_level"); f.counts = g("counts"); f.counts_unit = g("counts_unit"); f.spend_on = g("spend_on"); f.spend_cap = g("spend_cap"); }
    });
  };
  const draw = () => {
    el.innerHTML = `<div class="hint" style="margin:6px 0">Your own trackers. Name it, choose where it lives and how it looks. The AI reads each reply and keeps it up to date; nothing else to set up.</div>` +
      list.map((f, i) => {
        const sc = f.scope || (f.id || "").split(".")[0] || "me", k = f.kind || "slider";
        const opt = (arr, v) => arr.map(([a, b]) => `<option value="${a}" ${a === v ? "selected" : ""}>${b}</option>`).join("");
        return `<div class="trow"><div class="trow1"><input data-k="label" maxlength="30" placeholder="Name, e.g. Hunger" value="${esc(f.label || "")}">
          <select data-k="scope" title="Where it lives">${opt(TRK_SCOPES, sc)}</select><select data-k="kind" title="How it looks">${opt(TRK_KINDS, k)}</select>
          <button class="aibtn tsug" title="Let the helper AI suggest the type, range and meaning from the name">✨</button><button class="x tdel" title="Remove">×</button></div>
          <div class="trow2">${k === "slider" ? `<label>from <input data-k="min" type="number" value="${f.min ?? 0}"></label><label>to <input data-k="max" type="number" value="${f.max ?? 100}"></label>` : ""}
          ${k === "status" ? `<input data-k="options" placeholder="Labels, separated by commas (e.g. calm, tense, panicked)" value="${esc(Array.isArray(f.options) ? f.options.join(", ") : f.options || "")}">` : ""}
          ${k === "number" ? `<label>unit <input data-k="unit" maxlength="12" placeholder="optional, e.g. gold" value="${esc(f.unit || "")}"></label>
            <label title="Optional, for an XP tracker: the XP totals where each level begins (level 2 at the first number, level 3 at the second…). The app then keeps a tracker named “Level” in step with the XP, shows the next goal (XP 160 / 300) and tells the narrator the level.">levels at <input data-k="levels" placeholder="optional, e.g. 50, 150, 300" value="${esc(Array.isArray(f.levels) ? f.levels.join(", ") : f.levels || "")}"></label>
            <label title="Optional: the highest level there is. At this level the XP shows no next goal and the narrator is told there are no more level-ups.">max level <input data-k="max_level" type="number" min="2" style="width:80px" placeholder="none" value="${esc(String(f.max_level ?? ""))}"></label>
            <label title="Optional: the app counts the narrator's replies since another tracker (for example Day) last changed, so you get a turn-of-the-day counter that never depends on the narrator counting. The narrator is told the number each turn.">counts replies since <select data-k="counts" style="max-width:150px"><option value="">(not a counter)</option>${list.filter((g, n) => n !== i && (g.label || "").trim() && ["number", "text", "status"].includes(g.kind || "")).map((g) => { const cur = (list.find((h) => h.id && h.id === f.counts) || {}).label || f.counts || ""; return `<option value="${esc(g.label)}" ${String(g.label).toLowerCase() === String(cur).toLowerCase() ? "selected" : ""}>${esc(g.label)}</option>`; }).join("")}</select> changes</label>
            <label title="Count the narrator's replies, or the in-world days (needs a tracker called Day)">in <select data-k="counts_unit"><option value="replies" ${f.counts_unit !== "days" ? "selected" : ""}>replies</option><option value="days" ${f.counts_unit === "days" ? "selected" : ""}>days</option></select></label>
            <label title="Optional, for a points tracker (unspent stat or skill points): the stats and skills the player may spend them on, separated by commas. The side panel then shows + buttons, the app does the arithmetic, and the narrator is told the final numbers and never assigns points itself.">spend points on <input data-k="spend_on" style="min-width:170px" placeholder="optional, e.g. Strength, Stamina" value="${esc(Array.isArray(f.spend_on) ? f.spend_on.map((x) => (list.find((h) => h.id === x) || {}).label || x).join(", ") : f.spend_on || "")}"></label>
            <label title="Optional: the most a stat can reach by spending points">max <input data-k="spend_cap" type="number" min="1" style="width:70px" placeholder="none" value="${esc(String(f.spend_cap ?? ""))}"></label>` : ""}
          ${k === "history" ? `<label title="The tracker whose earlier values are remembered, e.g. the current Breaker">remembers <select data-k="of" style="max-width:160px">${list.filter((g, n) => n !== i && (g.label || "").trim() && g.scope !== "chars" && ["text", "status", "number"].includes(g.kind || "")).map((g) => `<option value="${esc(g.label)}" ${String(g.label).toLowerCase() === String((list.find((h) => h.id && h.id === f.of) || {}).label || f.of || "").toLowerCase() ? "selected" : ""}>${esc(g.label)}</option>`).join("")}</select></label><label>keeps the last <input data-k="keep" type="number" min="1" max="10" style="width:60px" value="${esc(String(f.keep ?? 3))}"></label>` : ""}
          ${k === "pair" ? `<span class="hint">Put each character's partner's name here. The side panel shows 💞 when both name each other, and the narrator is told which pairs are mutual.</span>` : ""}
          <label class="chk" title="The narrator reads and updates it every reply, but the side panel never shows it to you"><input type="checkbox" data-k="hidden" ${f.hidden ? "checked" : ""}> narrator-only (hidden from the panel)</label>
          <input data-k="note" class="tnote" maxlength="350" placeholder="What it means / what changes it (helps the AI)" value="${esc(f.note || "")}"></div><div class="hint tmsg"></div></div>`;
      }).join("") + `<div class="actions left"><button class="tadd">＋ Add a tracker</button></div>`;
    el.querySelectorAll(".trow").forEach((r, i) => {
      r.querySelector('[data-k="kind"]').onchange = () => { sync(); draw(); };
      r.querySelector(".tdel").onclick = () => { sync(); list.splice(i, 1); draw(); };
      r.querySelector(".tsug").onclick = async (e) => {
        sync(); const f = list[i], msg = r.querySelector(".tmsg");
        if (!(f.label || "").trim()) { msg.textContent = "Type a name first."; return; }
        e.target.disabled = true; msg.textContent = "Asking the helper AI…";
        try {
          const c = ctx() || {}, s = await api("/tracker-assist", { method: "POST", body: { label: f.label, scope: f.scope, story_id: c.storyId || null, title: c.title || "", base_prompt: c.base_prompt || "", ...(c.models || {}) } });
          Object.assign(f, { scope: s.scope, kind: s.kind, min: s.min, max: s.max, options: s.options, unit: s.unit, note: s.note || f.note }); draw();
          el.querySelectorAll(".trow")[i].querySelector(".tmsg").textContent = "Suggested. Adjust anything you like.";
        } catch (err) { msg.textContent = err.message; e.target.disabled = false; }
      };
    });
    el.querySelector(".tadd").onclick = () => { sync(); if (list.length < 40) list.push({ label: "", scope: "me", kind: "slider", min: 0, max: 100 }); draw(); const ins = el.querySelectorAll('.trow [data-k="label"]'); if (ins.length) ins[ins.length - 1].focus(); };
  };
  draw();
  return { get: () => { sync(); return list.filter((f) => (f.label || "").trim()); } };
}


// "Right now" card: who the player is talking to (picture for their mood, mood, clothing). It takes the place of the player's avatar at the top of the
// side panel; a small button flips back to the avatar. Needs art.now_card (Art tab); the server fills story.now after each reply.
let nowShowAvatar = (() => { try { return localStorage.getItem("nowShowAvatar") === "1"; } catch (e) { return false; } })();
// Scene pictures shown in the side panel: the newest one, with arrows to look back through the older ones. sceneView.url is the older picture being
// looked at; "" follows the newest, so a new drawing shows up by itself unless you are looking back.
let sceneView = { story: null, url: "" };
function scenePictures() {      // every scene picture of the story, oldest first
  const list = [];
  ((story && story.turns) || []).forEach((t, i) => { if (t.role === "assistant") (t.images || []).forEach((im, k) => list.push({ turn: i, k, im })); });
  return list;
}
function viewScenePicture(url) {      // look at one picture; picking the newest goes back to following it
  const list = scenePictures(), last = list[list.length - 1];
  sceneView = { story: story.id, url: last && last.im.url === url ? "" : url || "" };
}
function shownScenePicture() {   // (while a new one is being drawn, the previous one stays up)
  if (!(story && story.art && story.art.scene_where === "panel")) return null;
  if (sceneView.story !== story.id) sceneView = { story: story.id, url: "" };
  const list = scenePictures(); if (!list.length) return null;
  let at = sceneView.url ? list.findIndex((x) => x.im.url === sceneView.url) : -1;
  if (at < 0) { at = list.length - 1; sceneView.url = ""; }
  return { ...list[at], at, total: list.length };
}
function sceneNavHtml(sc) {     // above the picture, so the arrows stay put when pictures of different shapes follow each other
  if (!sc || sc.total < 2) return "";
  const older = sc.at > 0, newer = sc.at < sc.total - 1;
  return `<div class="scnav"><button data-scn="older" ${older ? "" : "disabled"} title="Older scene picture" aria-label="Older scene picture">‹</button>
    <span>Scene ${sc.at + 1} of ${sc.total}<small> · turn ${Math.floor(sc.turn / 2) + 1}</small></span>
    <button data-scn="newer" ${newer ? "" : "disabled"} title="Newer scene picture" aria-label="Newer scene picture">›</button>
    ${newer ? '<button data-scn="latest" title="Go back to the newest scene picture">Latest</button>' : ""}</div>`;
}
function nowCardHtml() {
  const n = story && story.now, on = story && story.art && story.art.now_card, sc = shownScenePicture();
  const p = on && n && n.name ? portraitInfo(`${n.name}/${n.mood || "default"}`) : null;
  const drawing = typeof illustratingTurn !== "undefined" && illustratingTurn !== null;
  if (!p && !sc && !(drawing && story.art && story.art.scene_where === "panel")) return "";
  const scene = sc ? `${sceneNavHtml(sc)}<figure class="nowscene"><a href="${esc(sc.im.url)}" target="_blank"><img src="${thumbUrl(sc.im.url, 640)}" alt=""></a>
      <figcaption>${esc(oneLine(sc.im.scene || "", 160))}</figcaption>
      <span class="nowscbtn"><button data-act="redraw" data-turn="${sc.turn}" data-img="${sc.k}" title="Draw this scene again (the earlier picture stays)">↻</button><button data-act="save" data-turn="${sc.turn}" data-img="${sc.k}" title="Keep this picture as a portrait of a character">💾</button><button data-act="del" data-turn="${sc.turn}" data-img="${sc.k}" title="Delete this picture">×</button></span></figure>` : "";
  const drawingNote = drawing && story.art.scene_where === "panel" ? '<div class="drawing">🎨 Drawing the scene…</div>' : "";
  const live = story.art.now_pic === "live" && n && n.image, picUrl = live ? n.image : p && p.url;
  const liveNote = story.art.now_pic === "live" && n && n.drawing ? '<div class="drawing">🎨 Drawing what they are doing…</div>' : "";
  const liveBtns = live ? `<div class="nowlivebtn"><button data-nowact="redraw" ${n.drawing ? "disabled" : ""} title="Draw this picture again (the card stays the same; the old picture is replaced when the new one is ready)">↻ Redraw</button><button data-nowact="save" title="Keep this picture as one of ${esc(p.ch.name)}'s pictures (an expression or action, numbered if one already exists) or in their Extra pictures">💾 Save…</button></div>${n.image_error && !n.drawing ? `<div class="hint nowerr">⚠ ${esc(n.image_error)}</div>` : ""}` : "";
  const who = p ? `${liveNote}<div class="nowbody${live ? " live" : ""}">${picUrl ? `<a href="${esc(picUrl)}" target="_blank"><img class="nowpic${live ? " live" : ""}${!live && cropsToUpper(n.mood || "") ? " upper" : ""}" src="${live ? esc(picUrl) : thumbUrl(picUrl, 360)}" alt="" title="${live ? esc(`${p.ch.name}: ${n.doing || ""}${n.wearing ? " · wearing " + n.wearing : ""}`) : ""}"></a>` : ""}${liveBtns}<div class="nowtext"><b class="pname" data-slug="${esc(p.ch.slug)}">${esc(p.ch.name)}</b>
    ${n.mood ? `<div class="nowmood">${esc(n.mood)}</div>` : ""}${n.doing ? `<div class="nowdoing">${esc(n.doing)}</div>` : ""}${n.wearing ? `<div class="nowwear"><small>Wearing</small> ${esc(n.wearing)}</div>` : ""}</div></div>` : "";
  return `<div class="nowcard"><div class="nowhead"><small>Right now</small><button class="nowflip" title="Show my own avatar instead">me</button></div>${scene}${drawingNote}${who}</div>`;
}
async function watchNow() {
  if (!story || !(story.art && story.art.now_card)) return;
  const id = story.id;
  try {
    let r = await api(`/stories/${id}/now?wait=true`);
    if (!story || story.id !== id) return;
    story.now = r.now; renderSidebar();
    for (let i = 0; i < 60 && r.now && r.now.drawing; i++) {     // a new "right now" picture is being drawn: show it when it is ready
      await new Promise((ok) => setTimeout(ok, 4000));
      if (!story || story.id !== id) return;
      r = await api(`/stories/${id}/now`); story.now = r.now; renderSidebar();
    }
  } catch (e) { /* keep what is shown */ }
}


// ---- stat points: spend with buttons (the app does the arithmetic and tells the narrator the final numbers with your next move)
async function spendPoint(id, n) {
  if (!story || busy) return;
  try { const r = await api(`/stories/${story.id}/spend`, { method: "POST", body: { id, n } }); story = r.story; renderSidebar(); if ($("ptsList")) fillPoints(r.points); }
  catch (e) { alert(e.message); }
}
function fillPoints(p) {
  const box = $("ptsList"); if (!box) return;
  $("ptsLeft").textContent = `${p.points} ${p.label.toLowerCase()} left`;
  box.innerHTML = p.targets.map((t) => `<div class="ptsrow"><span class="ptsname">${esc(t.label)}</span><button data-id="${esc(t.id)}" data-n="-1" ${t.pending > 0 ? "" : "disabled"} title="Take back a point you just spent">−</button><b class="ptsval">${t.value}</b>
    <button data-id="${esc(t.id)}" data-n="1" ${p.points > 0 && !(p.cap && t.value >= p.cap) ? "" : "disabled"} title="Spend a point on ${esc(t.label)}">+</button><small class="hint ptsnow">${t.pending ? `+${t.pending} now` : ""}</small></div>`).join("");
  box.querySelectorAll("button").forEach((b) => b.onclick = () => spendPoint(b.dataset.id, +b.dataset.n));
}
async function showPoints() {
  if (!story) return;
  let p; try { p = await api(`/stories/${story.id}/points`); story = await api("/stories/" + story.id); renderSidebar(); } catch (e) { alert(e.message); return; }
  if (!p.on) { alert("This story has no points to spend. Set up a Points tracker with a “spend points on” list under 📝 Story → ⚙ Story settings → Side panel."); return; }
  modal(`<h2>⭐ Spend your ${esc(p.label.toLowerCase())}</h2>
    <p class="hint">Spend them on the stats and skills below. The narrator is told the final numbers with your next move and cannot assign points itself. You can take back points you spent since your last move.${p.cap ? ` A stat cannot go above ${p.cap} this way.` : ""}</p>
    <div class="ptsleft" id="ptsLeft"></div><div id="ptsList"></div>
    <div class="trow"><b>＋ A skill</b> <small class="hint">(for example one your class gives)</small><div class="actions left"><input id="ptsSkill" maxlength="30" placeholder="Skill name, e.g. Brace"><button id="ptsAddSkill">Add the skill</button></div><div class="hint" id="ptsMsg"></div></div>
    <div class="actions"><span class="grow"></span><button class="primary" id="ptsDone">Done</button></div>`);
  fillPoints(p);
  $("ptsDone").onclick = () => { try { localStorage.setItem("pointsAsked:" + story.id, "1"); } catch (e) { /* not saved */ } closeModal(); };
  $("ptsAddSkill").onclick = async () => {
    const name = $("ptsSkill").value.trim(); if (!name) return;
    try { const r = await api(`/stories/${story.id}/points/skill`, { method: "POST", body: { name } }); story = r.story; renderSidebar(); fillPoints(r.points); $("ptsSkill").value = ""; $("ptsMsg").textContent = `Added ${name}.`; }
    catch (e) { $("ptsMsg").textContent = e.message; }
  };
}
// when a story with points to spend is opened at its start, offer the dialog once
async function maybeAskPoints() {
  if (!story || (story.turns || []).length > 2) return;
  try { if (localStorage.getItem("pointsAsked:" + story.id)) return; } catch (e) { /* ask */ }
  if (!activeFields().some((f) => (f.spend_on || []).length)) return;
  try { const p = await api(`/stories/${story.id}/points`); if (p.on && p.points > 0) showPoints(); } catch (e) { /* optional */ }
}


// ---- hand-edit the side panel's values (only when the story's "Let me edit the side panel" is on; 📝 Story → ⚙ Story settings → Side panel)
function showTrackerValues() {
  const tr = story.tracker || {}, F = activeFields().filter((f) => ["text", "number", "slider", "status", "pair"].includes(f.kind) && !f.hidden && !f.counts && !f.levels);
  const cur = (sec, k, n) => (n ? ((tr.chars || {})[n] || {})[k] : (tr[sec] || {})[k]);
  const input = (f, val, attrs) => {
    const v = val == null ? "" : String(val);
    if (f.kind === "status" && (f.options || []).length) return `<select ${attrs}><option value=""></option>${f.options.map((o) => `<option ${o === v ? "selected" : ""}>${esc(o)}</option>`).join("")}${v && !f.options.includes(v) ? `<option selected>${esc(v)}</option>` : ""}</select>`;
    if (f.kind === "number" || f.kind === "slider") return `<input type="number" step="any" ${f.kind === "slider" ? `min="${f.min ?? 0}" max="${f.max ?? 100}"` : ""} value="${esc(v)}" ${attrs}>`;
    return v.length > 60 || v.includes("\n") ? `<textarea rows="3" ${attrs}>${esc(v)}</textarea>` : `<input value="${esc(v)}" ${attrs}>`;
  };
  const sect = (sec, title) => { const fs = F.filter((f) => f.id.startsWith(sec + ".")); return fs.length ? `<h3>${title}</h3>${fs.map((f) => `<div class="field"><label>${esc(f.label)}</label>${input(f, cur(sec, f.id.split(".")[1]), `data-s="${sec}" data-k="${f.id.split(".")[1]}"`)}</div>`).join("")}` : ""; };
  const cf = F.filter((f) => f.id.startsWith("chars.")), names = Object.keys(tr.chars || {});
  const charBlock = (n) => `<div class="tvchar" data-n="${esc(n)}"><div class="row"><b>${esc(n)}</b> <button class="x tvdel" title="Remove ${esc(n)} from the panel">×</button></div>${cf.map((f) => `<div class="field"><label>${esc(f.label)}</label>${input(f, cur("chars", f.id.split(".")[1], n), `data-s="chars" data-n="${esc(n)}" data-k="${f.id.split(".")[1]}"`)}</div>`).join("")}</div>`;
  modal(`<h2>✎ Edit the side panel</h2><p class="hint">Change any value, or empty it to clear it. Your edits stick: the narrator is told about them and an old value it repeats from earlier replies is ignored (it still changes them when the story really does). Quests and the app's own counters are not editable here.</p>
    <div class="stpane">${sect("scene", "Scene")}${sect("me", "You")}
    ${cf.length ? `<h3>Characters</h3><div id="tvChars">${names.map(charBlock).join("")}</div><div class="actions left"><input id="tvNew" placeholder="Add a character by name" style="max-width:240px"><button id="tvAdd">＋ Add</button></div>` : ""}
    <div id="tvMsg" class="hint"></div></div>
    <div class="actions sticky"><button id="mClose">Cancel</button><button class="primary" id="mGo">Save changes</button></div>`);
  $("modalCard").classList.add("tall");
  const removed = new Set();
  const bindDel = (root) => root.querySelectorAll(".tvdel").forEach((b) => b.onclick = () => { const bl = b.closest(".tvchar"); removed.add(bl.dataset.n); bl.remove(); });
  bindDel($("modal"));
  if ($("tvAdd")) $("tvAdd").onclick = () => { const n = $("tvNew").value.trim(); if (!n || document.querySelector(`.tvchar[data-n="${CSS.escape(n)}"]`)) return; removed.delete(n); $("tvChars").insertAdjacentHTML("beforeend", charBlock(n)); bindDel($("tvChars")); $("tvNew").value = ""; };
  $("mClose").onclick = () => closeModal();
  $("mGo").onclick = async () => {
    const values = { scene: {}, me: {}, chars: {} };
    document.querySelectorAll("#modal [data-s]").forEach((el) => {
      const sec = el.dataset.s, k = el.dataset.k, was = cur(sec, k, el.dataset.n), now = el.value.trim();
      if (String(was == null ? "" : was) === now) return;
      if (sec === "chars") (values.chars[el.dataset.n] = values.chars[el.dataset.n] || {})[k] = now; else values[sec][k] = now;
    });
    removed.forEach((n) => { if (names.includes(n)) values.chars[n] = null; });
    for (const n of names) if (!document.querySelector(`.tvchar[data-n="${CSS.escape(n)}"]`)) values.chars[n] = null;
    document.querySelectorAll(".tvchar").forEach((bl) => { const n = bl.dataset.n; if (!names.includes(n)) { const row = {}; bl.querySelectorAll("[data-k]").forEach((el) => { if (el.value.trim()) row[el.dataset.k] = el.value.trim(); }); values.chars[n] = row; } });
    $("mGo").disabled = true;
    try {
      const r = await api(`/stories/${story.id}/tracker/values`, { method: "PUT", body: { values } });
      story.tracker = r.tracker;
      if (r.errors && r.errors.length) { $("tvMsg").textContent = "Saved, but some values did not fit and were left as they were: " + r.errors.join("; "); renderSidebar(); $("mGo").disabled = false; return; }
      closeModal(); renderSidebar();
    } catch (e) { $("mGo").disabled = false; $("tvMsg").textContent = e.message; }
  };
}
