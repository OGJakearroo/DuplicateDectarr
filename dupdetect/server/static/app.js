"use strict";
/* All text goes in as text nodes, never as HTML: file names can contain anything. */

const app = document.getElementById("app");
const PAGES = { duplicates: "Duplicates", folders: "Folders", untracked: "Untracked", silent: "No sound", quarantine: "Quarantine", activity: "Activity",
  problems: "Problems", settings: "Settings" };
let status = null, shownView, pollTimer = 0, renderNo = 0;      // shownView: null = no results yet, undefined = not asked yet
const picked = new Map();       // copy id -> {size, name, scope}
const query = { q: "", kind: "", only: "", sort: "reclaimable" };
const look = { q: "", kind: "", known: "", by: "", sort: "new", open: new Set(), picked: new Set() };    // the same for the Untracked page

// --- small helpers -----------------------------------------------------------------------

function h(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "value" || k === "checked" || k === "disabled" || k === "hidden") e[k] = v;
    else e.setAttribute(k === "cls" ? "class" : k, v === true ? "" : v);
  }
  e.append(...kids.flat(9).filter(x => x !== null && x !== undefined && x !== false));
  return e;
}

/** Goes along with the cookie, because browsers also send that to other apps on the same server. */
const pageKey = { get value() { try { return localStorage.getItem("page-key") || ""; } catch { return this.kept || ""; } },
  set value(v) { this.kept = v; try { localStorage.setItem("page-key", v); } catch { /* only for this page, then */ } } };

async function download(path, name) {
  const r = await fetch("api/v1/" + path, { credentials: "same-origin", headers: { "X-Page-Key": pageKey.value } });
  if (!r.ok) throw new Error(`Error ${r.status}`);
  const url = URL.createObjectURL(await r.blob());
  h("a", { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

async function api(path, method = "GET", body) {
  let r;
  try {
    r = await fetch("api/v1/" + path, { method, credentials: "same-origin",
      headers: { "X-Requested-With": "dupdetect", "X-Page-Key": pageKey.value, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined });
  } catch {
    throw Object.assign(new Error("The app can't be reached"), { status: 0 });
  }
  const d = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== "login") { loginPage(false); throw Object.assign(new Error("Please log in"), { status: 401 }); }
  if (!r.ok) throw Object.assign(new Error(d.error || `Error ${r.status}`), { status: r.status, data: d });
  return d;
}

function size(n) {
  const units = ["B", "kB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return `${n >= 100 || i === 0 ? n.toFixed(0) : n.toFixed(n >= 10 ? 1 : 2)} ${units[i]}`;
}
const count = (n, one, many = one + "s") => `${n.toLocaleString()} ${n === 1 ? one : many}`;
const baseName = p => p.slice(p.lastIndexOf("/") + 1);
const dirName = p => p.slice(0, p.lastIndexOf("/")) || "/";
const when = t => new Date(typeof t === "number" ? t * 1000 : t).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
const day = t => new Date(typeof t === "number" ? t * 1000 : t).toLocaleDateString([], { dateStyle: "medium" });
function duration(s) {
  s = Math.max(0, Math.round(s));
  return s < 90 ? `${s} s` : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${Math.round(s / 3600)} h` : `${Math.round(s / 86400)} days`;
}
const tag = (text, cls = "", title) => h("span", { cls: "tag " + cls, title }, text);
const button = (text, onclick, cls = "", more = {}) => h("button", { type: "button", cls, onclick, ...more }, text);
/** Table cells. On a narrow screen each row becomes a block: ``main`` gets a line of its own, the others go under it with their label. */
const cell = (label, ...kids) => h("td", { "data-l": label }, kids);
const numCell = (label, ...kids) => h("td", { cls: "num", "data-l": label }, kids);
const mainCell = (...kids) => h("td", { cls: "main" }, kids);
const pickAll = box => h("th", { cls: "pick" }, h("label", {}, box, h("span", { cls: "narrow" }, "Select all")));
const pickCell = box => h("td", { cls: "pick" }, h("label", {}, box));

function toast(text, bad = false) {
  const t = h("div", { cls: "toast" + (bad ? " bad" : "") }, text);
  const all = document.getElementById("toasts");
  all.append(t);
  while (all.children.length > 2) all.firstChild.remove();
  setTimeout(() => t.remove(), bad ? 9000 : 5000);
}
const oops = e => { if (e.status !== 401) toast(e.message, true); };
/** Runs an action; the button can't be pressed twice, and errors are shown. */
async function busy(btn, fn) {
  btn.disabled = true;
  try { return await fn(); } catch (e) { oops(e); } finally { btn.disabled = false; }
}

/** A dialog; resolves when it closes. ``body`` may be changed while it is open. */
function dialog(title, body, buttons) {
  const d = h("dialog", { "aria-label": title }, h("form", { method: "dialog", onsubmit: e => e.preventDefault() },
    h("header", {}, h("h2", {}, title)), h("div", { cls: "body" }, body), h("footer", {}, buttons)));
  document.body.append(d);
  d.addEventListener("close", () => d.remove());
  d.showModal();
  return d;
}

// --- login --------------------------------------------------------------------------------------

function loginPage(setup) {
  clearTimeout(pollTimer);
  renderNo++;
  document.querySelectorAll("dialog").forEach(d => d.close());
  const user = h("input", { id: "user", autocomplete: "username", required: true, maxlength: 100 });
  const pass = h("input", { id: "pass", type: "password", required: true, minlength: setup ? 8 : 1,
    autocomplete: setup ? "new-password" : "current-password" });
  const again = h("input", { id: "again", type: "password", required: true, autocomplete: "new-password" });
  const code = h("input", { id: "code", required: true, autocomplete: "off", placeholder: "1a2b-3c4d" });
  const error = h("p", { cls: "notice bad", role: "alert", hidden: true });
  const go = h("button", { cls: "primary" }, setup ? "Create login" : "Log in");
  const fail = text => { error.textContent = text; error.hidden = false; };
  async function submit(e) {
    e.preventDefault();
    error.hidden = true;
    if (setup && pass.value !== again.value) return fail("The passwords are not the same");
    go.disabled = true;
    try {
      pageKey.value = (await api(setup ? "setup" : "login", "POST", { username: user.value, password: pass.value, ...(setup && { code: code.value }) })).key;
      start();
    } catch (err) { fail(err.message); } finally { go.disabled = false; }
  }
  app.replaceChildren(h("div", { cls: "login" }, h("form", { cls: "panel", onsubmit: submit },
    h("div", { cls: "row" }, h("img", { src: "static/icon.svg", alt: "", width: 34, height: 34 }), h("h1", {}, "DuplicateDectarr")),
    setup && [h("p", { cls: "dim" }, "Choose the user name and password for this app."),
      h("label", { for: "code" }, "Set-up code"), code,
      h("p", { cls: "dim small" }, "It is in the log of the container: ", h("code", {}, "docker logs duplicatedectarr"))],
    h("label", { for: "user" }, "User name"), user,
    h("label", { for: "pass" }, "Password"), pass,
    setup && [h("label", { for: "again" }, "Password again"), again],
    error, go)));
  (setup ? code : user).focus();
}

// --- frame ----------------------------------------------------------------------------------------

const ui = {};
function frame() {
  ui.links = {};
  for (const [k, name] of Object.entries(PAGES))
    ui.links[k] = h("a", { href: "#/" + k }, name, h("span", { cls: "count" }));
  ui.version = h("div", { cls: "dim" });
  ui.top = h("div");
  ui.page = h("div");
  app.replaceChildren(h("div", { cls: "frame" },
    h("nav", { "aria-label": "Pages" },
      h("div", { cls: "brand" }, h("img", { src: "static/icon.svg", alt: "" }), h("span", {}, "DuplicateDectarr")),
      Object.values(ui.links),
      h("div", { cls: "foot" }, ui.version,
        button("Log out", async () => { await api("logout", "POST").catch(() => {}); loginPage(false); }, "plain"))),
    h("main", {}, ui.top, ui.page)));
}

async function poll() {
  clearTimeout(pollTimer);
  const no = ++poll.no;
  let wait = 15000;
  try {
    const s = await api("status");
    if (no !== poll.no) return;
    status = s;
    showStatus();
    wait = s.jobs.length ? 1200 : 15000;
    if (s.view !== shownView && !s.jobs.some(j => j.kind !== "check")) {
      const first = shownView === undefined;
      if (!first && page() === "duplicates" && picked.size) ui.stale.hidden = false;     // don't move things under the mouse
      else if (!first && ["duplicates", "folders", "untracked", "silent", "problems"].includes(page())) render();
      shownView = s.view;
    }
  } catch (e) {
    if (e.status === 401 || no !== poll.no) return;
    ui.top.replaceChildren(h("p", { cls: "notice bad" }, e.message + ". Trying again..."));
    wait = 5000;
  }
  pollTimer = setTimeout(poll, wait);
}
poll.no = 0;

function showStatus() {
  const s = status;
  ui.version.textContent = "Version " + s.version;
  ui.links.duplicates.lastChild.textContent = s.groups || "";
  ui.links.folders.lastChild.textContent = s.folder_pairs || "";
  ui.links.silent.lastChild.textContent = s.silent || "";
  ui.links.problems.lastChild.textContent = s.problems.length || "";
  const parts = s.problems.map(p => h("p", { cls: "notice" }, p));
  if (!s.configured) parts.push(h("p", { cls: "notice info" }, "There is nothing to scan yet. List your folders in ",
    h("code", {}, "SCAN_FOLDERS"), " in the compose file and deploy it again."));
  const j = s.jobs[0];
  if (j) {
    const p = j.progress || {};
    const bar = h("progress", p.total ? { max: p.total, value: p.done } : {});
    parts.push(h("div", { cls: "job" },
      h("div", { cls: "row" }, h("strong", { cls: "grow" }, j.state === "queued" ? `${j.title} (waiting)` : p.phase || j.title),
        h("span", { cls: "dim small" }, p.total ? `${p.done.toLocaleString()} of ${p.total.toLocaleString()}` : p.done ? p.done.toLocaleString() : "",
          p.eta ? `, about ${duration(p.eta)} left` : "", s.jobs.length > 1 ? `, ${s.jobs.length - 1} more waiting` : ""),
        button("Stop", e => busy(e.target, () => api(`jobs/${j.id}/cancel`, "POST")))),
      bar, h("span", { cls: "path dim" }, p.current || "")));
  }
  ui.top.replaceChildren(...parts);
  if (ui.note) ui.note.textContent = note();
}

function note() {
  const s = status;
  if (!s) return "";
  const out = [];
  if (s.last_check) out.push(`Checked ${duration(Date.now() / 1000 - s.last_check)} ago`);
  if (s.next_check) out.push(`next check in ${duration(s.next_check - Date.now() / 1000)}`);
  if (s.waiting) out.push(`${count(s.waiting, "file")} still changing`);
  return out.join(", ");
}

/** Waits for a job and tells how it went. */
async function follow(job, trouble = "not done") {
  poll();
  for (;;) {
    await new Promise(r => setTimeout(r, 900));
    let j;
    try { j = await api("jobs/" + job.id); } catch (e) { if (e.status === 0) continue; return oops(e); }
    if (j.state === "queued" || j.state === "running") continue;
    const failed = j.results.filter(r => !r.ok);
    toast(j.message || j.state, j.state === "failed" || failed.length > 0);
    if (failed.length) {
      const d = dialog(`${count(failed.length, "item")} ${trouble}`, h("ul", {}, failed.map(r => h("li", {},
        h("span", { cls: "path" }, r.path), h("br"), r.message))), [button("Close", () => d.close(), "primary")]);
    }
    poll();
    return j;
  }
}

const page = () => { const p = location.hash.replace(/^#\/?/, "").split("?")[0]; return p in PAGES ? p : "duplicates"; };
async function render() {
  const no = ++renderNo, name = page();
  for (const [k, a] of Object.entries(ui.links)) k === name ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current");
  const here = ui.links[name], menu = here.parentElement;      // on a phone the menu is a strip that scrolls sideways
  menu.scrollLeft += here.getBoundingClientRect().left - menu.getBoundingClientRect().left - (menu.clientWidth - here.offsetWidth) / 2;
  document.title = `${PAGES[name]} - DuplicateDectarr`;
  ui.note = null;
  try {
    const kids = await VIEWS[name]();
    if (no === renderNo) ui.page.replaceChildren(...kids.flat(9).filter(Boolean));
  } catch (e) {
    if (no === renderNo && e.status !== 401) ui.page.replaceChildren(h("p", { cls: "notice bad" }, e.message));
  }
}

function heading(text, ...right) {
  return h("div", { cls: "bar" }, h("h1", {}, text), h("div", { cls: "row" }, right));
}

// --- moving to quarantine --------------------------------------------------------------------------------

/** Shows exactly what will happen, and does it if the user agrees. ``what``: {copies: [...]} or {folders: [...]} */
async function askMove(what, done) {
  const opts = {};
  const body = h("div", {}, h("p", { cls: "dim" }, "Checking..."));
  const go = button("Move to quarantine", () => busy(go, async () => {
    const job = await api("quarantine", "POST", { ...what, ...opts });
    d.close();
    done();
    await follow(job);
    render();
  }), "primary", { disabled: true });
  const d = dialog("Move to quarantine", body, [button("Cancel", () => d.close()), go]);
  const LABELS = { allow_all: "Allow removing every copy of a group", allow_unique: "Allow removing videos that have no other copy",
    allow_tracked: "Allow removing files that Radarr or Sonarr track" };
  const offered = new Set();
  async function look() {
    let p;
    try { p = await api("plan", "POST", { ...what, ...opts }); } catch (e) {
      body.replaceChildren(h("p", { cls: "notice bad" }, e.message));
      return;
    }
    const text = [...p.problems, ...p.notes].join(" ");
    for (const [k, label] of Object.entries(LABELS)) if (text.includes(label)) offered.add(k);
    if (p.notes.some(n => n.includes("nothing is moved"))) offered.add("allow_tracked");
    const files = p.items.flatMap(i => i.entries.map((e, n) => h("li", {}, h("span", { cls: "path" }, e.path),
      h("span", { cls: "dim small" }, ` ${size(e.size)}${e.kind === "folder" ? ", the whole folder" : ""}`),
      n === 0 && i.keeps.length > 0 && h("div", { cls: "small dim" }, "Stays: ", h("span", { cls: "path" }, i.keeps[0]),
        i.keeps.length > 1 ? ` and ${i.keeps.length - 1} more` : ""))));
    body.replaceChildren(...[
      p.problems.map(x => h("p", { cls: "notice bad" }, x)),
      p.notes.map(x => h("p", { cls: "notice" }, x)),
      [...offered].map(k => h("label", { cls: "check" }, h("input", { type: "checkbox", checked: !!opts[k],
        onchange: e => { opts[k] = e.target.checked; go.disabled = true; look(); } }), LABELS[k])),
      p.items.length > 0 && [
        h("p", {}, `${count(p.files, "file or folder", "files and folders")}, ${size(p.size)}. `,
          p.destinations.length > 0 && ["They go to ", h("code", {}, p.destinations.join(", ")), "."]),
        h("p", { cls: "dim small" }, "You can put them back at any time. The space is freed only when you delete them from quarantine."),
        h("ul", { cls: "small" }, files.slice(0, 200)),
        files.length > 200 && h("p", { cls: "dim" }, `and ${files.length - 200} more`)],
    ].flat(9).filter(Boolean));
    go.disabled = p.problems.length > 0 || !p.items.length;
  }
  await look();
}

// --- duplicates -----------------------------------------------------------------------------------------------

function params(more = {}) {
  return new URLSearchParams(Object.entries({ ...query, ...more }).filter(([, v]) => v !== "")).toString();
}

async function duplicatesView() {
  const list = h("div"), summary = h("p", { cls: "dim" }), more = button("Show more", () => busy(more, () => load(false)));
  let offset = 0;
  ui.note = h("span", { cls: "dim small" }, note());
  ui.stale = h("p", { cls: "notice info", hidden: true }, "There are new results. ",
    button("Show them", () => { picked.clear(); render(); }));
  ui.selection = h("div", { cls: "selection", hidden: true });
  async function load(fresh) {
    if (fresh) offset = 0;
    const mine = load.no = (load.no || 0) + 1;
    const d = await api("groups?" + params({ offset, limit: 50 }));
    if (mine !== load.no) return;
    offset += d.groups.length;
    const cards = d.groups.map(g => groupCard(g));
    fresh ? list.replaceChildren(...cards) : list.append(...cards);
    if (!d.total) list.replaceChildren(h("p", { cls: "empty" }, !status || !status.ready ? "The first check is still running, or hasn't started yet."
      : query.q || query.kind || query.only ? "Nothing matches these filters." : "No duplicates found."));
    summary.textContent = d.total ? `${count(d.total, "group")}, ${size(d.reclaimable)} could be freed` : "";
    more.hidden = offset >= d.total;
  }
  const reload = () => load(true).catch(oops);
  let typing;
  const search = h("input", { type: "search", placeholder: "Search titles and paths", "aria-label": "Search", value: query.q, cls: "grow",
    oninput: e => { query.q = e.target.value.trim(); clearTimeout(typing); typing = setTimeout(reload, 250); } });
  const choice = (key, label, options) => h("select", { "aria-label": label, onchange: e => { query[key] = e.target.value; reload(); } },
    Object.entries(options).map(([v, t]) => h("option", { value: v, selected: query[key] === v }, t)));
  const suggested = button("Select all suggested", () => busy(suggested, async () => {
    const d = await api("groups/suggested?" + params());
    for (const c of d.copies) if (!picked.has(c.id)) picked.set(c.id, { size: c.size, scope: "file" });
    if (!d.copies.length) toast("There are no suggestions in this list");
    list.querySelectorAll("[data-copy]").forEach(x => x.sync());
    showSelection();
  }));
  await load(true);
  showSelection();
  return [heading("Duplicates", ui.note, checkButton()), ui.stale,
    h("div", { cls: "filters" }, search,
      choice("kind", "Type", { "": "Movies and TV", movie: "Movies", episode: "TV episodes" }),
      choice("only", "Filter", { "": "All groups", suggested: "With a suggestion", check: "For me to decide", exact: "Exact copies",
        edition: "Different editions", same_folder: "In the same folder", hidden: "Hidden" }),
      choice("sort", "Sort by", { reclaimable: "Most space first", size: "Largest first", copies: "Most copies first", title: "By title" })),
    h("div", { cls: "bar" }, summary, h("div", { cls: "row" }, suggested, button("Export CSV", ev => busy(ev.target, () => download("export.csv", "duplicates.csv"))))),
    list, more, ui.selection];
}

const checkButton = () => {
  const b = button("Check now", () => busy(b, async () => { await api("check", "POST"); poll(); }));
  return b;
};

function groupCard(g) {
  const hidden = query.only === "hidden";
  const hide = button(hidden ? "Show again" : "Hide", () => busy(hide, async () => {
    await api(`groups/${g.id}/${hidden ? "show" : "hide"}`, "POST");
    g.copies.forEach(c => picked.delete(c.id));
    showSelection();
    card.remove();
    poll();
  }), "plain", { title: hidden ? "" : "Don't list this group any more. Nothing happens to the files" });
  const card = h("section", { cls: "group" },
    h("header", {}, h("h3", {}, g.title), g.badges.map(b => tag(b, b === "Exact copy" || b === "Hard link" ? "" : "warn")),
      h("span", { cls: "right dim small" }, g.reclaimable ? `${size(g.reclaimable)} could be freed` : ""), hide),
    g.notes.length > 0 && h("p", { cls: "notes small dim" }, g.notes.join(" ")),
    g.copies.map(copyRow));
  return card;
}

function copyRow(c) {
  const name = baseName(c.path);
  const box = h("input", { type: "checkbox", "aria-label": `Select ${name}`, disabled: c.protected, onchange: () => {
    box.checked ? picked.set(c.id, { size: c.size, scope: "file" }) : picked.delete(c.id);
    row.sync();
    showSelection();
  } });
  const whole = c.whole_folder && h("label", { cls: "check small", title: "Take the folder this file is in, with everything in it" },
    h("input", { type: "checkbox", onchange: e => { picked.get(c.id).scope = e.target.checked ? "folder" : "file"; } }), "The whole folder");
  const quality = [[c.resolution, c.codec, c.hdr].filter(Boolean).join(" "), c.bitrate && `${(c.bitrate / 1e6).toFixed(1)} Mbps`,
    c.runtime_s && `${Math.round(c.runtime_s / 60)} min`].filter(Boolean).join(", ");
  const tracks = [c.audio, c.sub_tracks ? count(c.sub_tracks, "subtitle") : ""].filter(Boolean).join(", ");
  const row = h("div", { cls: "copy", "data-copy": c.id }, box,
    h("div", { cls: "verdict" }, c.suggestion === "KEEP" ? tag("Keep", "keep") : c.suggestion === "DELETE" ? tag("Remove", "remove") : tag("Your call")),
    h("div", { cls: "what" }, h("div", { cls: "file" }, name), h("div", { cls: "path dim" }, dirName(c.path)),
      h("div", { cls: "small dim" }, c.reason.replace(/^(Keep|Delete): (.)/, (_, w, x) => x.toUpperCase())),
      h("div", { cls: "extra" }, c.tracked && tag(c.tracked.app, "app", `${c.tracked.app} tracks this file: ${c.tracked.title}`),
        c.protected && tag("Protected", "", "In a protected folder: nothing is removed from it"),
        c.badges.map(b => tag(b)),
        c.extras.length > 0 && h("span", { cls: "small dim", title: c.extras.map(e => e.name).join("\n") }, `with ${count(c.extras.length, "extra file")}`),
        whole)),
    h("div", { cls: "quality small" }, c.error ? h("span", { cls: "tag bad" }, c.error) : quality, h("div", { cls: "dim" }, tracks)),
    h("div", { cls: "size right nowrap" }, size(c.size)));
  row.sync = () => {
    const p = picked.get(c.id);
    box.checked = !!p;
    row.classList.toggle("picked", !!p);
    if (whole) { whole.hidden = !p; whole.firstChild.checked = !!p && p.scope === "folder"; }
  };
  row.sync();
  return row;
}

function showSelection() {
  if (!ui.selection) return;
  ui.selection.hidden = !picked.size;
  if (!picked.size) return;
  const total = [...picked.values()].reduce((n, p) => n + p.size, 0);
  ui.selection.replaceChildren(h("span", { cls: "grow" }, `${count(picked.size, "file")} selected, ${size(total)}`),
    button("Clear", () => { picked.clear(); document.querySelectorAll("[data-copy]").forEach(x => x.sync()); showSelection(); }),
    button("Move to quarantine...", () => askMove({ copies: [...picked].map(([copy, p]) => ({ copy, scope: p.scope })) },
      () => { picked.clear(); showSelection(); }), "primary"));
}

// --- folders ------------------------------------------------------------------------------------------------------

async function foldersView() {
  const { pairs } = await api("folders");
  const card = p => {
    const rows = h("details", {}, h("summary", {}, count(p.rows.length, "video")), h("div", { cls: "scroll" }, h("table", { cls: "small" },
      h("thead", {}, h("tr", {}, ["Title", "Result", p.other ? "Here" : "Best copy", p.other ? "There" : "Other copy"].map(t => h("th", {}, t)))),
      h("tbody", {}, p.rows.slice(0, 300).map(r => h("tr", {}, mainCell(r.title), h("td", {}, r.verdict),
        h("td", { cls: "path wide", "data-l": p.other ? "Here" : "Best copy" }, r.here ? baseName(r.here) : "-"),
        h("td", { cls: "path wide", "data-l": p.other ? "There" : "Other copy" }, r.there ? baseName(r.there) : "-")))))));
    const side = (path, which, info) => h("div", { cls: "side" }, h("div", { cls: "path" }, path), h("div", { cls: "small dim" }, info),
      p.other && h("div", { cls: "row" }, which === "folder" && p.suggest && tag("Remove", "remove"),
        button("Move this folder to quarantine...", () => askMove({ folders: [{ pair: p.id, side: which }] }, () => {}),
          which === "folder" && p.suggest ? "primary" : "")));
    const show = button("Show on the Duplicates page", () => { Object.assign(query, { q: p.folder, kind: "", only: "" }); location.hash = "#/duplicates"; });
    return h("section", { cls: "panel" },
      h("div", { cls: "row" }, tag(p.relation, p.suggest ? "remove" : ""), h("span", { cls: "grow" }, p.reason), !p.other && show),
      p.other ? h("div", { cls: "sides" },
        side(p.folder, "folder", `${count(p.files, "file")}, ${size(p.size)}. ${p.only_here ? p.only_here + " only here" : "Nothing that isn't in the other folder"}`),
        side(p.other, "other", p.only_there ? `${p.only_there} only here` : "Nothing that isn't in the other folder"))
        : h("div", { cls: "sides" }, side(p.folder, "folder", `${count(p.files, "file")}, ${size(p.size)}`)),
      rows);
  };
  const two = pairs.filter(p => p.other), one = pairs.filter(p => !p.other);
  return [heading("Folders", checkButton()), h("p", { cls: "dim" }, "Whole folders that hold the same movies or episodes."),
    !pairs.length && h("p", { cls: "empty" }, "No duplicate folders found."), two.map(card),
    one.length > 0 && [h("h2", {}, "Doubles inside one folder"), one.map(card)]];
}

// --- untracked ----------------------------------------------------------------------------------------------------

async function untrackedView() {
  const { apps, items } = await api("untracked");
  const settings = () => h("a", { href: "#/settings" }, "Settings");
  if (!apps.radarr && !apps.sonarr) return [heading("Untracked", checkButton()),
    h("p", { cls: "notice info" }, "This page shows what Radarr and Sonarr don't know about. Add them in ", settings(), " first.")];
  const unknown = apps.seerr ? "Unknown" : "-";
  const people = x => x.length ? x.join(", ") : h("span", { cls: "dim" }, unknown);

  const files = i => h("table", { cls: "small" }, h("thead", {}, h("tr", {}, h("th", {}, "File"), h("th", {}, "Downloaded"), h("th", {}, "Requested by"),
    h("th", { cls: "num" }, "Size"))), h("tbody", {}, i.files.slice(0, 2000).map(f => h("tr", {},
      h("td", { cls: "path main" }, f.path.startsWith(i.folder + "/") ? f.path.slice(i.folder.length + 1) : f.path, " ", f.silent && noSound("No sound")),
      h("td", { cls: "nowrap", "data-l": "Downloaded" }, day(f.added)), cell("Requested by", people(f.by)), numCell("Size", size(f.size))))));
  look.picked.forEach(id => items.some(i => i.id === id && canFix(i)) || look.picked.delete(id));
  const bar = h("div", { cls: "selection", hidden: true });
  let shown = [];
  const all = h("input", { type: "checkbox", "aria-label": "Select everything shown", onchange: () => {
    shown.filter(canFix).forEach(i => all.checked ? look.picked.add(i.id) : look.picked.delete(i.id));
    draw();
  } });
  const picked = h("span", { cls: "grow" });
  const fix = button("Fix...", () => busy(fix, () => {
    const ids = [...look.picked];
    return askFix(ids, () => { ids.forEach(id => look.picked.delete(id)); render(); });
  }), "primary");
  bar.append(picked, button("Clear", () => { look.picked.clear(); draw(); }), fix);
  const sync = () => {
    const n = look.picked.size, there = shown.filter(canFix);
    all.disabled = !there.length;
    all.checked = there.length > 0 && there.every(i => look.picked.has(i.id));
    bar.hidden = !n;
    picked.textContent = `${count(n, "title")} selected`;
  };
  const row = i => {
    const inside = h("td", { colspan: 6 }), more = h("tr", { cls: "more", hidden: true }, inside);
    const box = h("input", { type: "checkbox", "aria-label": `Select ${i.title}`, checked: look.picked.has(i.id), disabled: !canFix(i),
      title: canFix(i) ? null : mute(i) ? "It has no sound. The No sound page can ask for a new copy" : "It can't be added from here, because its ID isn't known",
      onchange: e => { e.target.checked ? look.picked.add(i.id) : look.picked.delete(i.id); sync(); } });
    const show = open => {
      more.hidden = !open;
      title.setAttribute("aria-expanded", open);
      open ? look.open.add(i.id) : look.open.delete(i.id);
      if (open && !inside.firstChild) inside.append(files(i));
    };
    const title = button(i.title, () => show(more.hidden), "show", { title: "Show the files" });
    show(look.open.has(i.id));
    const from = day(i.first), to = day(i.last);
    return [h("tr", { cls: "pickable" }, pickCell(box), mainCell(title, " ", i.known && tag(`In ${i.known}, not linked`, "warn", `${i.known} has this title, but doesn't track these files`), " ",
      i.silent > 0 && noSound(mute(i) ? "No sound" : `${i.silent} without sound`),
      h("div", { cls: "path dim" }, i.folder)),
      numCell("Files", i.files.length.toLocaleString()), numCell("Size", size(i.size)),
      cell("Downloaded", from === to ? to : `${from} to ${to}`),
      cell("Requested by", i.by.length ? i.by.map(b => h("div", {}, b.name, b.when && h("span", { cls: "dim small" }, `, ${day(b.when)}`))) : people([]))), more];
  };

  const ORDER = { new: (a, b) => b.last - a.last, old: (a, b) => a.first - b.first, size: (a, b) => b.size - a.size,
    title: (a, b) => a.title.localeCompare(b.title) };
  const body = h("tbody"), total = h("p", { cls: "dim", "aria-live": "polite" });
  const draw = () => {
    const q = look.q.toLowerCase();
    const found = items.filter(i => (!look.kind || i.kind === look.kind) && (!look.known || (look.known === "silent" ? i.silent > 0 : (look.known === "yes") === !!i.known))
      && (!look.by || (look.by === "?" ? i.files.some(f => !f.by.length) : i.by.some(b => "=" + b.name === look.by)))
      && (!q || i.title.toLowerCase().includes(q) || i.files.some(f => f.path.toLowerCase().includes(q)))).sort(ORDER[look.sort]);
    shown = found;
    body.replaceChildren(...found.flatMap(row));
    sync();
    const n = found.reduce((x, i) => x + i.files.length, 0);
    total.textContent = found.length ? `${count(n, "file")}, ${size(found.reduce((x, i) => x + i.size, 0))}, of ${count(found.length, "title")}`
      : items.length ? "Nothing matches." : "Radarr and Sonarr know about everything.";
  };
  const choose = (label, k, options) => {
    if (!options.some(([v]) => v === look[k])) look[k] = options[0][0];
    return h("select", { "aria-label": label, onchange: e => { look[k] = e.target.value; draw(); } },
      options.map(([v, text]) => h("option", { value: v, selected: v === look[k] }, text)));
  };
  const names = [...new Set(items.flatMap(i => i.by.map(b => b.name)))].sort((a, b) => a.localeCompare(b));
  const filters = h("div", { cls: "filters" },
    h("input", { type: "search", value: look.q, placeholder: "Search", "aria-label": "Search", oninput: e => { look.q = e.target.value; draw(); } }),
    choose("Kind", "kind", [["", "Movies and shows"], ["movie", "Movies"], ["episode", "Shows"]]),
    choose("Known", "known", [["", "Known or not"], ["yes", "Known, but not linked"], ["no", "Not known at all"], ["silent", "Without sound"]]),
    apps.seerr && choose("Requested by", "by", [["", "Requested by anyone"], ...names.map(n => ["=" + n, n]), ["?", "Requester unknown"]]),
    choose("Order", "sort", [["new", "Newest first"], ["old", "Oldest first"], ["size", "Largest first"], ["title", "By title"]]));
  draw();       // after the filters: a choice that no longer exists has been reset by now
  return [heading("Untracked", checkButton()),
    h("p", { cls: "dim" }, "Lost videos: they are in your library, but Radarr and Sonarr don't track them. Tick titles to see what each one needs, and to fix them."),
    !apps.sonarr && h("p", { cls: "notice info" }, "Shows are left out, because Sonarr isn't connected."),
    !apps.radarr && h("p", { cls: "notice info" }, "Movies are left out, because Radarr isn't connected."),
    !apps.seerr && h("p", { cls: "notice info" }, "To see who requested them, add Seerr in ", settings(), "."),
    filters, total,
    h("div", { cls: "panel" }, h("div", { cls: "scroll" }, h("table", { cls: "untracked" }, h("thead", {}, h("tr", {}, pickAll(all), h("th", {}, "Title"), h("th", { cls: "num" }, "Files"),
      h("th", { cls: "num" }, "Size"), h("th", {}, "Downloaded"), h("th", {}, "Requested by"))), body))),
    h("p", { cls: "dim small" }, "Downloaded is the earliest date known: that of the video, or the one in its .nfo file. ",
      "If a video was re-encoded and has no date in an .nfo file, this is the date of the re-encode."), bar];
}
const mute = i => i.silent === i.files.length;
const canFix = i => !mute(i) && (!!i.known || !!i.add_id);
const noSound = text => tag(text, "bad", "Radarr and Sonarr refuse videos without sound. The No sound page can ask for a new copy");

/** What will happen to one title, in words. */
function whatToDo(r, app) {
  const at = p => h("div", { cls: "path dim" }, p);
  if (r.action === "add") return ["Add it to ", app, " with this folder:", at(r.folder)];
  if (r.action === "link") return ["Point ", app, " to the right folder. It looks in the first one, but the files are in the second:", at(r.was), at(r.folder)];
  if (r.action === "move") return [`Move ${count(r.moves.length, "season folder")} to the folder ${app} uses:`, r.moves.map(at), h("div", { cls: "small" }, "to"), at(r.folder)];
  return ["The files are in the right folder. ", app, " will look there again:", at(r.folder)];
}

/** Shows what it takes for Sonarr and Radarr to track these titles, and does it if the user agrees. */
async function askFix(ids, done) {
  const plan = await api("untracked/plan", "POST", { ids });
  const good = plan.groups.flatMap(g => g.rows).filter(r => !r.problem);
  const names = plan.groups.map(g => g.name).join(" and ");
  const adding = rows => rows.some(r => r.action === "add" && !r.problem), moving = good.some(r => r.action === "move");
  const choice = (value, text, hint, checked) => h("label", { cls: "check" }, h("input", { type: "radio", name: "monitor", value, checked }),
    h("span", {}, text, h("span", { cls: "small dim" }, " " + hint)));
  const monitor = h("div", {}, h("h3", {}, "Titles that are added"),
    choice("no", "Only track them.", "Not monitored, so nothing is downloaded for them.", true),
    choice("yes", "Monitor them too.", "New episodes and better versions are downloaded when they come out. Missing older episodes are not.", false));
  const mark = h("input", { type: "checkbox", checked: true });
  const parts = plan.groups.map(g => {
    const profile = h("select", {}, g.profiles.map(p => h("option", { value: p.id, selected: p.id === g.profile }, p.name)));
    const boxes = g.tags.filter(t => t !== plan.mark).map(t => h("input", { type: "checkbox", value: t }));
    return { g, read: () => ({ profile: +profile.value, tags: boxes.filter(b => b.checked).map(b => b.value) }),
      view: h("section", {}, h("h3", {}, `${g.name}: ${count(g.rows.length, "title")}`),
        adding(g.rows) && h("div", { cls: "fields" }, field("Quality profile for added titles", profile)),
        boxes.length > 0 && h("details", {}, h("summary", {}, "More tags for all of these"), h("div", { cls: "picks" }, boxes.map(b => h("label", { cls: "check small" }, b, b.value)))),
        h("ul", {}, g.rows.map(r => h("li", {}, h("strong", {}, r.title), ` (${count(r.files, "file")}) `,
          r.problem ? h("div", { cls: "small" }, tag("Will be left out", "warn"), ` ${r.problem}.`)
            : [r.tags.length ? r.tags.map(t => [tag(t.label + (t.new ? " (new)" : ""), "app", `Requested by ${t.by}` + (t.new ? ". This tag will be created" : "")), " "])
              : r.action === "add" && h("span", { cls: "small dim" }, "requester unknown"), h("div", { cls: "small" }, whatToDo(r, g.name)),
              r.note && h("div", { cls: "small dim" }, `${r.note}.`)])))) };
  });
  const go = button(`Fix ${count(good.length, "title")}`, () => busy(go, async () => {
    const job = await api("untracked/fix", "POST", { plans: Object.fromEntries(good.map(r => [r.id, r.plan])), mark: mark.checked,
      monitor: monitor.querySelector("input:checked").value === "yes", ...Object.fromEntries(parts.map(p => [p.g.app, p.read()])) });
    d.close();
    done();
    follow(job, "to look at");
  }), "primary", { disabled: !good.length });
  const d = dialog("Fix lost titles", h("div", {},
    h("p", {}, `After this, ${names} should track these files. Nothing is deleted or searched for. `,
      moving ? "Only the season folders listed below are moved. What else is in their old folder, such as posters, stays there."
        : "No files are moved."), adding(good) && monitor,
    h("label", { cls: "check" }, mark, h("span", {}, "Also tag them ", tag(plan.mark, "app"), " so you can find them all again")),
    parts.map(p => p.view)), [button("Cancel", () => d.close()), go]);
}

// --- no sound -----------------------------------------------------------------------------------------------------------

const again = new Set();        // what is ticked on the No sound page

async function silentView() {
  const { items, ready, unread, unreadable } = await api("silent");
  const can = items.filter(i => !i.why);
  again.forEach(id => can.some(i => i.id === id) || again.delete(id));
  const boxes = [], picked = h("span", { cls: "grow" });
  const sync = () => {
    boxes.forEach(b => { b.checked = again.has(b.dataset.id); });
    all.checked = can.length > 0 && can.every(i => again.has(i.id));
    bar.hidden = !again.size;
    picked.textContent = `${count(again.size, "video")} selected`;
  };
  const all = h("input", { type: "checkbox", "aria-label": "Select everything", disabled: !can.length,
    onchange: () => { can.forEach(i => all.checked ? again.add(i.id) : again.delete(i.id)); sync(); } });
  const go = button("Download again...", () => busy(go, () => askAgain([...again], () => { again.clear(); sync(); })), "primary");
  const bar = h("div", { cls: "selection", hidden: true }, picked, button("Clear", () => { again.clear(); sync(); }), go);
  const news = a => !a ? h("span", { cls: "dim" }, "-") : a.found ? ["Download started", h("div", { cls: "small dim" }, day(a.when)), h("div", { cls: "path dim" }, a.found)]
    : ["Nothing found yet", h("div", { cls: "small dim" }, `Asked ${day(a.when)}`)];
  const rows = items.map(i => {
    const b = h("input", { type: "checkbox", "data-id": i.id, "aria-label": `Select ${i.title} ${i.episode}`.trim(), disabled: !!i.why, title: i.why,
      onchange: () => { b.checked ? again.add(i.id) : again.delete(i.id); sync(); } });
    boxes.push(b);
    return h("tr", { cls: "pickable" }, pickCell(b), mainCell(h("strong", {}, i.title), i.episode && ` ${i.episode}`, " ",
      i.tracked ? tag(`In ${i.tracked}`, "app") : tag("Untracked", "warn"), h("div", { cls: "path dim" }, i.path), i.why && h("div", { cls: "small" }, `${i.why}.`)),
      numCell("Size", size(i.size)), cell("Downloaded", day(i.added)), h("td", { cls: i.asked ? "wide" : null, "data-l": "New copy" }, news(i.asked)));
  });
  sync();
  return [heading("No sound", checkButton()),
    h("p", { cls: "dim" }, "Videos without any sound. The sound is gone from the file, so it can't be repaired. Tick them to have Radarr or Sonarr download a new copy."),
    !ready && h("p", { cls: "notice info" }, "The first library check hasn't finished yet."),
    unread > 0 && h("p", { cls: "notice info" }, `${count(unread, "video")} not looked at yet. That happens during a library check.`),
    unreadable > 0 && h("p", { cls: "notice info" }, `${count(unreadable, "video")} can't be read, so it isn't known whether there is sound. See Problems.`),
    items.length ? [h("p", { cls: "dim" }, `${count(items.length, "video")}, ${size(items.reduce((n, i) => n + i.size, 0))}`),
      h("div", { cls: "panel" }, h("div", { cls: "scroll" }, h("table", { cls: "untracked" }, h("thead", {}, h("tr", {}, pickAll(all), h("th", {}, "Video"),
        h("th", { cls: "num" }, "Size"), h("th", {}, "Downloaded"), h("th", {}, "New copy"))), h("tbody", {}, rows))))]
      : ready && !unread && !unreadable && h("p", { cls: "empty" }, "Every video has sound."), bar];
}

/** Shows how Radarr and Sonarr will get new copies, and starts that if the user agrees. */
async function askAgain(ids, done) {
  const plan = await api("silent/plan", "POST", { ids });
  const good = plan.groups.flatMap(g => g.rows).filter(r => !r.problem);
  const what = (r, app) => r.action === "replace"
    ? (r.was === r.quality ? `${app} already sees this file as ${r.quality}, so it can be replaced.` : `In ${app}, its quality changes from ${r.was} to ${r.quality}, so that it can be replaced.`)
    : `${app} first takes this file in as ${r.quality}. Otherwise it would block the new one, which gets the same name.`;
  const go = button(`Download ${count(good.length, "new copy", "new copies")}`, () => busy(go, async () => {
    const job = await api("silent/again", "POST", { plans: Object.fromEntries(good.map(r => [r.id, r.plan])) });
    d.close();
    done();
    follow(job, "to look at").then(() => { if (page() === "silent") render(); });
  }), "primary", { disabled: !good.length });
  const d = dialog("Download again", h("div", {},
    h("p", {}, "They are searched for now, and the best copy that fits the quality profile is downloaded. The silent file stays until the new one arrives. Then ",
      plan.groups.map(g => g.name).join(" or "), " replaces it, which deletes it unless a recycling bin is set there."),
    plan.groups.map(g => h("section", {}, h("h3", {}, `${g.name}: ${count(g.rows.length, "video")}`), h("ul", {}, g.rows.map(r => h("li", {}, h("strong", {}, r.title),
      h("div", { cls: "path dim" }, baseName(r.path)), r.problem ? h("div", { cls: "small" }, tag("Will be left out", "warn"), ` ${r.problem}.`)
        : [h("div", { cls: "small" }, what(r, g.name)), r.note && h("div", { cls: "small dim" }, `${r.note}.`)])))))), [button("Cancel", () => d.close()), go]);
}

// --- quarantine --------------------------------------------------------------------------------------------------------

async function quarantineView() {
  const { items } = await api("quarantine");
  items.sort((a, b) => a.ts < b.ts ? 1 : -1);
  const chosen = new Set();
  const STATE = { ok: "", missing: tag("Missing", "bad", "It is no longer in the quarantine folder"),
    unmounted: tag("Share not mounted", "warn"), unknown: tag("Not checked", "warn", "The file server didn't answer in time") };
  const total = h("span", { cls: "grow" });
  const act = (path, extra = {}) => async () => { follow(await api("quarantine/" + path, "POST", { items: [...chosen], ...extra })).then(render); };
  const restore = button("Restore", () => busy(restore, act("restore")));
  const remove = button("Delete permanently...", () => {
    const sum = items.filter(i => chosen.has(i.id)).reduce((n, i) => n + i.size, 0);
    const sure = h("input", { type: "checkbox", onchange: () => { go.disabled = !sure.checked; } });
    const go = button("Delete permanently", () => busy(go, async () => { const f = act("delete", { confirm: "delete permanently" }); await f(); d.close(); }),
      "danger", { disabled: true });
    const d = dialog("Delete permanently", h("div", {}, h("p", {}, `${count(chosen.size, "item")}, ${size(sum)}, will be deleted from the share. This can't be undone.`),
      h("label", { cls: "check" }, sure, "I don't need these files any more")), [button("Cancel", () => d.close()), go]);
  }, "danger");
  const forget = button("Take missing ones off the list", () => busy(forget, act("forget-missing")));
  const boxes = [];
  const sync = () => {
    const sel = items.filter(i => chosen.has(i.id));
    total.textContent = chosen.size ? `${count(chosen.size, "item")} selected, ${size(sel.reduce((n, i) => n + i.size, 0))}` : "";
    restore.disabled = remove.disabled = !chosen.size;
    forget.hidden = !sel.some(i => i.state === "missing");
    all.checked = chosen.size > 0 && chosen.size === items.length;
    boxes.forEach(b => { b.checked = chosen.has(b.dataset.id); });
  };
  const all = h("input", { type: "checkbox", "aria-label": "Select everything", onchange: () => { items.forEach(i => all.checked ? chosen.add(i.id) : chosen.delete(i.id)); sync(); } });
  const rows = items.map(i => {
    const b = h("input", { type: "checkbox", "data-id": i.id, "aria-label": `Select ${baseName(i.original)}`,
      onchange: () => { b.checked ? chosen.add(i.id) : chosen.delete(i.id); sync(); } });
    boxes.push(b);
    return h("tr", { cls: "pickable" }, pickCell(b), mainCell(h("div", {}, baseName(i.original), " ", STATE[i.state].cloneNode ? STATE[i.state].cloneNode(true) : ""),
      h("div", { cls: "path dim" }, dirName(i.original)), h("div", { cls: "small dim" }, i.kind === "folder" ? "Whole folder" : "",
        i.extras ? `with ${count(i.extras, "extra file")}` : "")), h("td", { cls: "nowrap small", "data-l": "Moved" }, when(i.ts)), numCell("Size", size(i.size)));
  });
  sync();
  return [heading("Quarantine"), h("p", { cls: "dim" }, items.length
    ? `${count(items.length, "item")}, ${size(items.reduce((n, i) => n + i.size, 0))}. They still take up space until you delete them here.` : ""),
    items.length ? h("div", { cls: "panel" }, h("div", { cls: "row" }, total, forget, restore, remove),
      h("div", { cls: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, pickAll(all), h("th", {}, "Original place"), h("th", {}, "Moved"), h("th", { cls: "num" }, "Size"))),
        h("tbody", {}, rows)))) : h("p", { cls: "empty" }, "The quarantine is empty.")];
}

// --- activity ----------------------------------------------------------------------------------------------------------------

async function activityView() {
  const [jobs, hist] = await Promise.all([api("jobs"), api("history")]);
  const NAMES = { quarantine: "Moved to quarantine", restore: "Restored", delete: "Permanently deleted", forget: "Taken off the list",
    move: "Moved to its show" };
  const state = s => s === "done" ? "" : tag(s === "failed" ? "Failed" : "Stopped", s === "failed" ? "bad" : "warn");
  return [heading("Activity", checkButton()),
    h("section", { cls: "panel" }, h("h2", {}, "File history"), hist.records.length ? h("div", { cls: "scroll" }, h("table", { cls: "small log" },
      h("tbody", {}, hist.records.map(r => h("tr", {}, h("td", { cls: "nowrap" }, when(r.ts)),
        h("td", {}, r.result === "ok" ? NAMES[r.action] || r.action : tag(`Not done: ${r.action}`, "bad")),
        mainCell(h("span", { cls: "path" }, r.original || r.src), r.action === "move" && h("div", { cls: "path dim" }, `to ${r.dest}`),
          (r.error || r.note) && h("div", { cls: "dim" }, r.error || r.note)),
        h("td", { cls: "num" }, r.size ? size(r.size) : "")))))) : h("p", { cls: "dim" }, "No file has been moved yet.")),
    h("section", { cls: "panel" }, h("h2", {}, "Tasks"), h("div", { cls: "scroll" }, h("table", { cls: "small log" },
      h("tbody", {}, jobs.finished.map(j => h("tr", {}, h("td", { cls: "nowrap" }, when(j.started)), h("td", {}, j.title, " ", state(j.state)),
        mainCell(j.message), h("td", { cls: "num" }, duration(j.finished - j.started))))))))];
}

// --- problems ------------------------------------------------------------------------------------------------------------------

async function problemsView() {
  const d = await api("issues");
  return [heading("Problems", checkButton()),
    h("section", { cls: "panel" }, h("h2", {}, "Files and folders with problems"), d.issues.length ? h("div", { cls: "scroll" }, h("table", { cls: "small" },
      h("tbody", {}, d.issues.slice(0, 1000).map(i => h("tr", {}, h("td", { cls: "path main" }, i.path), h("td", {}, i.problem)))))) : h("p", { cls: "dim" }, "None.")),
    h("section", { cls: "panel" }, h("h2", {}, "Videos that are not compared"),
      h("p", { cls: "dim small" }, "Samples, trailers and videos under the size limit in Settings."),
      d.ignored.length > 0 && h("details", {}, h("summary", {}, count(d.ignored.length, "video")), h("div", { cls: "scroll" }, h("table", { cls: "small" },
        h("tbody", {}, d.ignored.slice(0, 1000).map(i => h("tr", {}, h("td", { cls: "path main" }, i.path), h("td", {}, i.reason), h("td", { cls: "num" }, size(i.size))))))))),
  ];
}

// --- settings --------------------------------------------------------------------------------------------------------------------

function field(label, input, hint) {
  const id = "f" + (field.n = (field.n || 0) + 1);
  input.id = id;
  return [h("label", { for: id }, label), h("div", {}, input, hint && h("p", { cls: "hint" }, hint))];
}
const num = (value, min, max) => h("input", { type: "number", cls: "num", value, min, max, required: true, step: "any" });

async function settingsView() {
  const s = await api("settings"), e = s.engine;
  const save = async (btn, body) => busy(btn, async () => { await api("settings", "PUT", body); toast("Saved"); poll(); });
  const form = (title, fields, onsave, intro) => {
    const b = h("button", { cls: "primary" }, "Save");
    return h("form", { cls: "panel", onsubmit: ev => { ev.preventDefault(); onsave(b); } }, h("h2", {}, title), intro, h("div", { cls: "fields" }, fields), h("p", {}, b));
  };

  const every = num(s.schedule.interval_min, 5, 10080), settle = num(s.schedule.settle_min, 1, 1440);
  const minSize = num(e.min_video_mb, 0, 100000), runtime = num(e.runtime_tolerance_min, 0, 120), rate = num(e.bitrate_tolerance_pct, 0, 90),
    workers = num(e.workers, 1, 16), full = h("input", { type: "checkbox", checked: e.full_hash });
  const words = v => h("textarea", { rows: 3, value: v.join(", ") });
  const skip = words(e.skip_folders), ignore = words(e.ignore_keywords), extras = words(e.extras_folders), types = words(e.video_extensions);
  const split = t => t.value.split(",").map(x => x.trim()).filter(Boolean);
  const user = h("input", { value: s.username, autocomplete: "username", required: true }),
    now = h("input", { type: "password", autocomplete: "current-password", required: true }),
    next = h("input", { type: "password", autocomplete: "new-password", required: true, minlength: 8 });
  const key = h("code", { hidden: true }, s.api_key);

  return [heading("Settings"),
    h("section", { cls: "panel" }, h("h2", {}, "Folders"),
      h("p", { cls: "dim small" }, "These come from ", h("code", {}, "SCAN_FOLDERS"), " and ", h("code", {}, "PROTECTED_FOLDERS"),
        " in the compose file. To change them, edit the stack and deploy it again."),
      s.folders.length ? s.folders.map(f => h("div", { cls: "row" }, h("span", { cls: "path" }, f.path),
        f.protected && tag("Protected", "", "Compared with the others, but nothing is ever removed from it"))) : h("p", {}, "None yet.")),
    connections(s),
    form("Schedule", [
      field("Check every (minutes)", every, "A check lists all folders, but only reads files that are new or have changed."),
      field("Wait for files to settle (minutes)", settle, "A video is left alone until it hasn't changed for this long, so downloads and re-encodes can finish."),
    ], b => save(b, { schedule: { interval_min: +every.value, settle_min: +settle.value } })),
    form("Comparing", [
      field("Smallest video (MB)", minSize, "Smaller ones are not compared, except numbered episodes."),
      field("Runtime difference (minutes)", runtime, "With a larger difference you decide yourself: nothing is suggested."),
      field("Bitrate difference (%)", rate, "Up to this difference, two copies count as the same quality."),
      field("Files read at the same time", workers),
      field("Compare full content", full, "Reads files of the same size completely before calling them exact copies. Slow."),
      field("Folders to skip", skip, "Names, separated by commas."),
      field("Words that mark samples", ignore),
      field("Folders with extras", extras),
      field("Video file types", types, "Leave empty for the normal list."),
    ], b => save(b, { engine: { min_video_mb: +minSize.value, runtime_tolerance_min: +runtime.value, bitrate_tolerance_pct: +rate.value,
      workers: Math.round(+workers.value), full_hash: full.checked, skip_folders: split(skip), ignore_keywords: split(ignore), extras_folders: split(extras),
      video_extensions: split(types) } })),
    form("Login", [field("User name", user), field("Current password", now), field("New password", next, "At least 8 characters. Other browsers are logged out.")],
      b => busy(b, async () => { pageKey.value = (await api("password", "POST", { username: user.value, current: now.value, password: next.value })).key; now.value = next.value = ""; toast("Saved"); })),
    h("section", { cls: "panel" }, h("h2", {}, "API key"), h("p", { cls: "dim small" }, "For scripts, as the X-Api-Key header. Anyone who has it can use this app."),
      h("div", { cls: "row" }, key, button("Show", ev => { key.hidden = !key.hidden; ev.target.textContent = key.hidden ? "Show" : "Hide"; }),
        button("New key...", () => newKey(key)))),
  ];
}

function newKey(shown) {
  const now = h("input", { id: "now", type: "password", autocomplete: "current-password", required: true });
  const go = button("Make a new key", () => busy(go, async () => {
    const r = await api("apikey", "POST", { current: now.value });
    pageKey.value = r.key;
    shown.textContent = r.api_key;
    d.close();
    toast("There is a new API key");
  }), "primary");
  const d = dialog("New API key", h("div", {}, h("p", {}, "The old key stops working at once, so scripts and dashboards need the new one. Other browsers are logged out."),
    h("label", { for: "now" }, "Current password"), now), [button("Cancel", () => d.close()), go]);
}

function connections(s) {
  const NAMES = { radarr: "Radarr", sonarr: "Sonarr", seerr: "Seerr" };
  return h("section", { cls: "panel" }, h("h2", {}, "Radarr, Sonarr and Seerr"),
    h("p", { cls: "dim small" }, "Optional. The app asks Radarr and Sonarr which files they track, so it never suggests removing one of those. ",
      "Seerr (or Jellyseerr, Overseerr) tells who requested what. Nothing is changed in any of them, unless you use Fix on the Untracked page or Download again on the No sound page."),
    s.connections.map(c => h("div", { cls: "row" }, h("strong", {}, c.name), h("span", { cls: "path dim grow" }, c.url), !c.enabled && tag("Off", "warn"),
      button("Edit", () => editConnection(c)))),
    h("p", { cls: "row" }, Object.entries(NAMES).map(([type, name]) => button(`Add ${name}`, () => editConnection({ type, name, url: "", mappings: [], enabled: true })))));
}

function editConnection(c) {
  const seerr = c.type === "seerr", port = { radarr: 7878, sonarr: 8989, seerr: 5055 }[c.type];
  const name = h("input", { value: c.name, maxlength: 50, required: true }), url = h("input", { type: "url", value: c.url, required: true, placeholder: `http://192.168.1.10:${port}` }),
    key = h("input", { type: "password", autocomplete: "off", required: !c.has_key, placeholder: c.has_key ? "Leave empty to keep the current key" : "" }),
    on = h("input", { type: "checkbox", checked: c.enabled }), maps = h("div"), result = h("div", { "aria-live": "polite" });
  const addMap = (m = { remote: "", local: "" }) => {
    const row = h("div", { cls: "map" }, h("input", { value: m.remote, placeholder: "/movies", "aria-label": "Path in " + c.name }), h("span", {}, "is"),
      h("input", { value: m.local, placeholder: "/mnt/media/Movies", "aria-label": "Path in this app" }), button("Remove", () => row.remove(), "plain"));
    maps.append(row);
  };
  c.mappings.forEach(addMap);
  const read = () => ({ id: c.id, type: c.type, name: name.value, url: url.value, api_key: key.value, enabled: on.checked,
    mappings: [...maps.children].map(r => { const [a, b] = r.querySelectorAll("input"); return { remote: a.value.trim(), local: b.value.trim() }; }).filter(m => m.remote && m.local) });
  const valid = () => d.querySelector("form").reportValidity();
  const test = button("Test", () => valid() && busy(test, async () => {
    result.replaceChildren(h("p", { cls: "dim" }, "Asking..."));
    try {
      let r = await api("connections/test", "POST", read());
      if (r.suggested_matched > r.matched) {
        maps.replaceChildren();
        r.suggested.filter(m => m.remote !== m.local).forEach(addMap);
        r = { ...r, matched: r.suggested_matched, found: true };
      }
      if (seerr) return result.replaceChildren(h("p", { cls: "notice info" }, `Connected to Seerr ${r.version}. It has ${count(r.requests, "request")}.`));
      const all = r.files === 0 || r.matched >= r.files * 0.8;
      result.replaceChildren(h("p", { cls: "notice " + (all ? "info" : "") }, `Connected to ${r.app} ${r.version}. It tracks ${count(r.files, "file")}, `,
        `and ${r.matched.toLocaleString()} of them were found in your library. `, r.found && "The paths were filled in for you. ",
        !r.indexed ? "The library hasn't been checked yet, so test again after the first check." : !all && [`Check the paths. ${r.app} sees a file as `, h("code", {}, r.example), "."]));
    } catch (e) {
      result.replaceChildren(h("p", { cls: "notice bad" }, e.message));
      if (e.status === 401) throw e;
    }
  }));
  const saveIt = button("Save", () => valid() && busy(saveIt, async () => {
    await api(c.id ? "connections/" + c.id : "connections", c.id ? "PUT" : "POST", read());
    d.close();
    toast("Saved");
    poll();
    render();
  }), "primary");
  const drop = c.id && button("Remove", () => busy(drop, async () => { await api("connections/" + c.id, "DELETE"); d.close(); poll(); render(); }), "danger");
  const d = dialog(c.id ? c.name : `Add ${c.name}`, h("div", {}, h("div", { cls: "fields" }, field("Name", name), field("Address", url),
    field("API key", key, `In ${{ radarr: "Radarr", sonarr: "Sonarr", seerr: "Seerr" }[c.type]} under Settings, General.`), field("Use it", on)),
    !seerr && [h("h3", {}, "Paths"), h("p", { cls: "dim small" }, "Where the same folder has another name here. Test fills this in if it can."), maps,
      button("Add a path", () => addMap(), "plain")], result), [drop, button("Cancel", () => d.close()), test, saveIt]);
}

// --- start ------------------------------------------------------------------------------------------------------------------------

const VIEWS = { duplicates: duplicatesView, folders: foldersView, untracked: untrackedView, silent: silentView, quarantine: quarantineView, activity: activityView,
  problems: problemsView, settings: settingsView };

async function start() {
  let s;
  try { s = await api("session"); } catch (e) {
    app.replaceChildren(h("div", { cls: "login" }, h("p", { cls: "notice bad" }, e.message), button("Try again", start)));
    return;
  }
  if (s.setup || !s.user) return loginPage(s.setup);
  picked.clear();
  shownView = undefined;
  frame();
  await poll();
  if (shownView === undefined) shownView = status ? status.view : null;
  render();
}
window.addEventListener("hashchange", () => { if (ui.page && ui.page.isConnected) render(); });
start();
