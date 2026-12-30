// The side panel's tabs: which ones there are, what each shows, and the editor for them (📝 Story → ⚙ Story settings → Side panel, and ⚙ Settings → Story
// defaults for every story). A tab is { id, name, on, show, text }: "show" holds blocks (everything of that sort) and single trackers ("f:me.gold").
// Built-in tabs can be renamed, moved, refilled or switched off; tabs you make (id own_…) can also hold a text and be removed. Same lists in app/tracker.py.
const PANEL_TABS = [["status", "Status", ["you", "clock", "scene", "stats"]], ["rel", "Relations", ["rel"]], ["cast", "Cast", ["cast", "sheets"]], ["items", "Items", ["inventory", "items"]], ["quests", "Quests", ["quests", "journal"]]];
const TAB_BLOCKS = [   // key, name, what it is
  ["you", "Your card", "your picture, name and where you are"],
  ["clock", "World clock", "the in-world time and weekday, when the story has a clock"],
  ["scene", "Scene", "the scene's trackers, such as day, time, place and situation"],
  ["stats", "Your stats", "the trackers about you, with the points you can spend"],
  ["rel", "Relationship bars", "each character's gauges, such as trust or affection"],
  ["cast", "Character details", "each character's other trackers, such as mood or job"],
  ["sheets", "Character sheets", "stats and notes, for stories that use character sheets"],
  ["inventory", "Inventory", "what you carry, with Use and Equip"],
  ["items", "Item trackers", "your own trackers about gear, supplies or belongings"],
  ["quests", "Quest log", "active quests with objectives, rewards and deadlines"],
  ["journal", "Finished quests", "the journal of quests that are over"],
];
const defaultTabs = () => PANEL_TABS.map(([id, , show]) => ({ id, name: "", on: true, show: [...show] }));
const isOwnTab = (t) => t.id.startsWith("own_");
const tabName = (t) => t.name || (PANEL_TABS.find(([id]) => id === t.id) || [])[1] || "My tab";
const tabLayout = () => ((story && story.sidebar) || {}).tabs || (typeof config === "object" && config && config.sidebar_tabs) || defaultTabs();
const isItemField = (f) => f.kind !== "slider" && /\b(items?|inventory|gear|equipment|loot|bag|belongings|possessions|weapons?|supplies)\b/i.test(f.label || "");
function fieldBlock(f) {   // the block a tracker belongs to
  const sec = f.scope || (f.id || "").split(".")[0];
  if (f.kind === "quests") return "quests";
  return sec === "scene" ? "scene" : sec === "chars" ? (f.kind === "slider" ? "rel" : "cast") : isItemField(f) ? "items" : "stats";
}
// A tracker added in the window but not saved yet has no id: until then it is known by its name ("n:scope:name"); savedTabs() turns that into its id.
const fieldKey = (f) => (f.id ? "f:" + f.id : `n:${f.scope || "me"}:${String(f.label || "").trim().toLowerCase()}`);
function savedTabs(tabs, before, after) {   // before = the trackers as edited in the window, after = as the server saved them (a renamed one gets a new id)
  const to = {};
  for (const f of before || []) {
    const label = String(f.label || "").trim().replace(/\s+/g, " ").toLowerCase(), sec = f.scope || (f.id || "").split(".")[0], same = (after || []).filter((g) => g.label.toLowerCase() === label);
    const hit = same.find((g) => g.id === f.id) || same.find((g) => g.id.startsWith(sec + ".")) || same[0];
    if (hit) to[fieldKey(f)] = "f:" + hit.id;
  }
  return tabs.map((t) => ({ ...t, show: [...new Set(t.show.map((k) => to[k] || k))].filter((k) => !k.startsWith("n:")) }));
}

// The editor. fields() gives the trackers that can be picked one by one ([] = only whole blocks). Returns { get() }.
function tabsEditor(el, initial, fields) {
  let list = JSON.parse(JSON.stringify(initial)); const open = new Set(), some = new Set();   // some: "tab|block" set to "Only some"
  const changed = () => { modalDirty = true; };
  const picksOf = (block) => fields().filter((f) => fieldBlock(f) === block && !f.hidden && (f.label || "").trim());
  const modeOf = (t, block, fs) => (t.show.includes(block) ? "all" : some.has(t.id + "|" + block) || fs.some((f) => t.show.includes(fieldKey(f))) ? "some" : "none");
  const summary = (t) => {
    const parts = TAB_BLOCKS.flatMap(([k, name]) => { const fs = picksOf(k), m = modeOf(t, k, fs); return m === "all" ? [name] : m === "some" ? fs.filter((f) => t.show.includes(fieldKey(f))).map((f) => f.label.trim()) : []; });
    if ((t.text || "").trim()) parts.push("your text");
    return parts.length ? "Shows: " + parts.join(", ") : "Shows nothing yet. Press What it shows.";
  };
  const draw = () => {
    el.innerHTML = list.map((t, i) => {
      const own = isOwnTab(t), o = open.has(t.id);
      return `<div class="tabrow${t.on ? "" : " off"}" data-i="${i}"><div class="tabhead"><input type="checkbox" class="tbOn" ${t.on ? "checked" : ""} title="Show this tab" aria-label="Show the tab ${esc(tabName(t))}">
        <input class="tbName" maxlength="24" value="${esc(t.name)}" placeholder="${esc(own ? "Name of the tab" : tabName({ id: t.id }))}" aria-label="Name of the tab">
        <button class="tbUp" title="Move earlier" aria-label="Move earlier" ${i ? "" : "disabled"}>↑</button><button class="tbDown" title="Move later" aria-label="Move later" ${i < list.length - 1 ? "" : "disabled"}>↓</button>
        <button class="tbOpen" aria-expanded="${o}">What it shows ${o ? "▴" : "▾"}</button>${own ? `<button class="x tbDel" title="Remove this tab">×</button>` : ""}</div>
        <div class="hint tbSum">${esc(summary(t))}</div>
        ${o ? `<div class="tabbody">${TAB_BLOCKS.map(([k, name, what]) => {
          const fs = picksOf(k), m = modeOf(t, k, fs);
          return `<div class="tabblock"><label><span><b>${name}</b><small>${what}</small></span><select data-b="${k}"><option value="all" ${m === "all" ? "selected" : ""}>${fs.length ? "All of it" : "Show"}</option>${fs.length ? `<option value="some" ${m === "some" ? "selected" : ""}>Only some</option>` : ""}<option value="none" ${m === "none" ? "selected" : ""}>${fs.length ? "None" : "Hide"}</option></select></label>
            ${m === "some" ? `<div class="tabpicks">${fs.map((f) => `<label class="chk"><input type="checkbox" data-f="${esc(fieldKey(f))}" ${t.show.includes(fieldKey(f)) ? "checked" : ""}> ${esc(f.label)}</label>`).join("")}</div>` : ""}</div>`;
        }).join("")}${own ? `<label class="tabtext"><b>Your own text</b><textarea class="short tbText" rows="2" maxlength="2000" placeholder="Optional: notes, house rules, a map key… The narrator does not see it; a story package you export does carry it.">${esc(t.text || "")}</textarea></label>` : ""}</div>` : ""}</div>`;
    }).join("") + `<div class="actions left"><button class="tbAdd">＋ Make a tab</button><button class="tbReset" title="Puts back Status, Relations, Cast, Items and Quests, and removes the tabs you made">Back to the usual tabs</button></div>`;
    el.querySelectorAll(".tabrow").forEach((r) => {
      const i = +r.dataset.i, t = list[i], q = (c) => r.querySelector(c), sum = () => { q(".tbSum").textContent = summary(t); };
      const move = (d) => { [list[i], list[i + d]] = [list[i + d], list[i]]; changed(); draw(); const b = el.querySelectorAll(".tabrow")[i + d].querySelector(d < 0 ? ".tbUp" : ".tbDown"); if (!b.disabled) b.focus(); };
      q(".tbOn").onchange = (e) => { t.on = e.target.checked; r.classList.toggle("off", !t.on); };
      q(".tbName").oninput = (e) => { t.name = e.target.value; };
      q(".tbUp").onclick = () => move(-1); q(".tbDown").onclick = () => move(1);
      q(".tbOpen").onclick = () => { if (open.has(t.id)) open.delete(t.id); else open.add(t.id); draw(); el.querySelectorAll(".tbOpen")[i].focus(); };
      if (q(".tbDel")) q(".tbDel").onclick = () => { list.splice(i, 1); changed(); draw(); };
      if (q(".tbText")) q(".tbText").oninput = (e) => { t.text = e.target.value; sum(); };
      r.querySelectorAll("[data-b]").forEach((s) => s.onchange = () => {
        const b = s.dataset.b, keys = picksOf(b).map(fieldKey), had = t.show.includes(b);
        t.show = t.show.filter((k) => k !== b && !keys.includes(k)); some.delete(t.id + "|" + b);
        if (s.value === "all") t.show.push(b);
        if (s.value === "some") { some.add(t.id + "|" + b); if (had) t.show.push(...keys); }      // start from what was shown, then untick
        draw(); el.querySelector(`.tabrow[data-i="${i}"] [data-b="${b}"]`).focus();
      });
      r.querySelectorAll("[data-f]").forEach((c) => c.onchange = () => { t.show = t.show.filter((k) => k !== c.dataset.f); if (c.checked) t.show.push(c.dataset.f); sum(); });
    });
    el.querySelector(".tbAdd").onclick = () => {
      if (list.length >= 20) return;
      const id = "own_" + Date.now().toString(36) + Math.floor(Math.random() * 1296).toString(36);
      list.push({ id, name: "", on: true, show: [] }); open.add(id); changed(); draw();
      const n = el.querySelectorAll(".tbName"); n[n.length - 1].focus();
    };
    el.querySelector(".tbReset").onclick = () => { list = defaultTabs(); open.clear(); some.clear(); changed(); draw(); };
  };
  draw();
  return { redraw: draw, get: () => list.map((t) => ({ id: t.id, name: t.name.trim(), on: t.on, show: [...t.show], ...(t.text ? { text: t.text } : {}) })) };
}
const sameTabs = (a, b) => JSON.stringify((a || []).map((t) => [t.id, t.name, t.on, [...t.show].sort(), t.text || ""])) === JSON.stringify((b || []).map((t) => [t.id, t.name, t.on, [...t.show].sort(), t.text || ""]));
