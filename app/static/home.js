/* Roofing Ledger — the client view: Home, Jobs, a job's page, Overheads, the "needs your decision" inbox, invoice lists
 * and search. Plain words only; every figure links to the invoices behind it. Data: /api/home, /api/home/job,
 * /api/home/inbox, /api/home/search, /api/documents (lists), PATCH /api/documents/{id} (an answer in the inbox).
 * Routing is by path (/, /jobs, /job/<C-number>, /overheads, /inbox, /invoices, /search); the server serves this
 * page for each. The full ledger (every tab) lives at /ledger; old deep links to /#job=… are sent there. */
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const state = { config: null, home: null, period: null, me: null };
  const GROUP_LABEL = { materials: "Materials", labour: "Subcontract labour", other_costs: "Other" };

  // ------------------------------------------------------------ helpers
  const fmt0 = new Intl.NumberFormat("en-IE", { style: "currency", currency: "EUR", maximumFractionDigits: 0 });
  const fmt2 = new Intl.NumberFormat("en-IE", { style: "currency", currency: "EUR", maximumFractionDigits: 2 });
  const eur = (v, dec = false) => (v == null || isNaN(v)) ? "—" : (dec ? fmt2 : fmt0).format(v);
  const compact = (v) => { if (v == null) return "—"; const a = Math.abs(v), s = v < 0 ? "-" : ""; if (a >= 1e6) return `${s}€${(a / 1e6).toFixed(a >= 1e7 ? 1 : 2)}M`; if (a >= 1e4) return `${s}€${Math.round(a / 1e3)}k`; return eur(v); };
  const pct = (v) => v == null ? "—" : `${Math.round(v)}%`;
  const day = (d) => d ? new Date(d.slice(0, 10) + "T00:00:00").toLocaleDateString("en-IE", { day: "numeric", month: "short", year: "numeric" }) : "—";
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const greeting = () => { const h = new Date().getHours(); return h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening"; };
  const today = () => new Date().toLocaleDateString("en-IE", { day: "numeric", month: "long", year: "numeric" });

  function toast(msg, undo) {
    const t = $("#toast"); t.hidden = false;
    t.innerHTML = esc(msg) + (undo ? ' <button type="button" id="toastUndo">Undo</button>' : "");
    if (undo) $("#toastUndo").addEventListener("click", async () => { t.hidden = true; try { await undo(); } catch (e) { toast(e.message); } });
    clearTimeout(t._h); t._h = setTimeout(() => { t.hidden = true; }, undo ? 9000 : 3000);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
    if (res.status === 401 && path !== "/api/auth/login") { showLogin(); throw new Error("Please sign in"); }
    if (!res.ok) { let d = res.statusText; try { d = (await res.json()).detail || d; } catch (_) { /* ignore */ } throw new Error(typeof d === "string" ? d : JSON.stringify(d)); }
    return res.json();
  }

  // ------------------------------------------------------------ sign in
  function showLogin() { $("#auth").hidden = false; $("#app").hidden = true; $("#signOut").hidden = true; ($("#authEmail").value ? $("#authPassword") : $("#authEmail")).focus(); }
  function hideLogin() { $("#auth").hidden = true; $("#app").hidden = false; }
  $("#authForm").addEventListener("submit", async (e) => {
    e.preventDefault(); $("#authError").textContent = "";
    try {
      await api("/api/auth/login", { method: "POST", body: JSON.stringify({ email: $("#authEmail").value.trim(), password: $("#authPassword").value }) });
      $("#authPassword").value = ""; hideLogin(); await boot();
    } catch (err) { $("#authError").textContent = err.message; }
  });
  $("#signOut").addEventListener("click", async () => { try { await api("/api/auth/logout", { method: "POST" }); } catch (_) { /* ignore */ } location.reload(); });

  // ------------------------------------------------------------ period (overheads and invoice lists; the jobs' figures are to date)
  function loadPeriod() {
    try { const p = JSON.parse(localStorage.getItem("home.period") || "null"); if (p && p.preset) return p; } catch (_) { /* ignore */ }
    return { preset: "last12" };
  }
  function periodRange(p) {
    const now = new Date();
    if (p.preset === "month") return { from: `${iso(now).slice(0, 7)}-01`, to: iso(now) };
    if (p.preset === "ytd") return { from: `${now.getFullYear()}-01-01`, to: iso(now) };
    if (p.preset === "lastyear") return { from: `${now.getFullYear() - 1}-01-01`, to: `${now.getFullYear() - 1}-12-31` };
    if (p.preset === "all") return { from: null, to: null };
    if (p.preset === "custom") return { from: p.from || null, to: p.to || null };
    const d = new Date(now); d.setDate(d.getDate() - 365); return { from: iso(d), to: iso(now) };
  }
  const startYear = () => (state.home && state.home.start_year) || (state.config && state.config.read_from_year) || 0;  // the costs begin at this year (Admin → Settings)
  const allTimeWords = () => startYear() ? `all time (from ${startYear()})` : "all time";
  const periodWords = () => ({ month: "this month", last12: "last 12 months", ytd: "this year", lastyear: "last year", all: allTimeWords(), custom: "the period chosen" })[state.period.preset];
  function periodHtml() {
    const r = periodRange(state.period);
    return `<div class="period"><span>Period</span>
      <select id="periodPreset" aria-label="Period">${["month|This month", "last12|Last 12 months", "ytd|This year", "lastyear|Last year", `all|All time${startYear() ? ` (from ${startYear()})` : ""}`, "custom|Choose dates"].map((o) => { const [v, l] = o.split("|"); return `<option value="${v}" ${state.period.preset === v ? "selected" : ""}>${l}</option>`; }).join("")}</select>
      <input type="date" id="periodFrom" value="${r.from || ""}" aria-label="From" ${state.period.preset === "custom" ? "" : "hidden"}>
      <input type="date" id="periodTo" value="${r.to || ""}" aria-label="To" ${state.period.preset === "custom" ? "" : "hidden"}></div>`;
  }
  function bindPeriod() {
    const sel = $("#periodPreset"); if (!sel) return;
    sel.addEventListener("change", () => { state.period = { preset: sel.value, from: $("#periodFrom").value, to: $("#periodTo").value }; savePeriod(); route(); });
    ["#periodFrom", "#periodTo"].forEach((id) => { const el = $(id); el && el.addEventListener("change", () => { state.period = { preset: "custom", from: $("#periodFrom").value, to: $("#periodTo").value }; savePeriod(); route(); }); });
  }
  function savePeriod() { try { localStorage.setItem("home.period", JSON.stringify(state.period)); } catch (_) { /* ignore */ } }
  function periodQuery() { const r = periodRange(state.period); const q = new URLSearchParams(); if (r.from) q.set("from", r.from); if (r.to) q.set("to", r.to); return q; }

  // ------------------------------------------------------------ pieces
  const pill = (j, lg) => `<span class="pill ${j.status} ${lg ? "lg" : ""}">${esc(j.label)}</span>`;
  const bar = (v, tone, lg) => `<div class="bar ${lg ? "lg" : ""}"><i class="${tone}" style="width:${Math.max(0, Math.min(100, v || 0))}%"></i></div>`;
  const jobHref = (j) => `/job/${encodeURIComponent(j.code || j.ref || j.full_name)}`;
  // the margin on a card: the forecast when there is one; else the quoted margin from the sheet, except on an over-budget job (it would read as reassurance), which shows the overrun instead
  const marginText = (j) => j.status === "check" ? `<span class="mute">${esc(j.sentence)}</span>`
    : j.margin != null ? `Forecast margin <b class="${j.status === "red" ? "neg" : ""}">${pct(j.margin)}</b>`
    : j.status === "red" ? (j.overrun ? `Over budget by <b class="neg">${eur(j.overrun)}</b>` : "")
    : j.quoted_margin != null ? `Quoted margin <b>${pct(j.quoted_margin)}</b>` : "";
  // "€768,674 of €1,397,435 · 55%": the cost against the cost budget
  const costText = (cost, budget, without) => `<b>${eur(cost)}</b>${budget ? ` of ${eur(budget)} · ${pct(cost / budget * 100)}` : ""}${without ? `<span class="mute"> · ${without === 1 ? "one job" : `${without} jobs`} without a budget</span>` : ""}`;
  function jobCard(j) {
    return `<a class="card job-card" href="${jobHref(j)}" data-link>
      <div class="head"><div><div class="name">${esc(j.name)}</div><div class="meta">${esc([j.client, j.code].filter(Boolean).join(" · "))}</div></div>${pill(j)}</div>
      <div class="bars">
        <div class="bar-block"><div class="bar-line"><span>Budget spent</span><b>${pct(j.spent_pct)}</b></div>${bar(j.spent_pct, j.status)}</div>
        <div class="bar-block"><div class="bar-line"><span>Work done</span><b>${pct(j.done_pct)}</b></div>${bar(j.done_pct, "")}</div>
      </div>
      <div class="job-foot"><span>Cost so far <b>${eur(j.cost)}</b>${j.budget ? ` of ${eur(j.budget)}` : " · no cost budget"}</span><span>${marginText(j)}</span></div>
    </a>`;
  }
  // the live jobs by client: the worst status first, then the biggest cost; a client with one live job is a link to that job
  const RANK = { red: 0, amber: 1, incomplete: 2, check: 3, green: 4, not_started: 5, none: 6 };
  const clientName = (c) => c || "No client";
  function byClient(live, finished) {
    const groups = new Map();
    const add = (name) => { if (!groups.has(name)) groups.set(name, { client: name, jobs: [], finished: [], cost: 0, budget: 0, budgeted: 0, worst: 3 }); return groups.get(name); };
    for (const j of live) { const g = add(clientName(j.client)); g.jobs.push(j); g.cost += j.cost || 0; g.budget += j.budget || 0; g.budgeted += j.budget ? 1 : 0; g.worst = Math.min(g.worst, RANK[j.status] ?? 3); }
    for (const j of (finished || [])) add(clientName(j.client)).finished.push(j);
    return [...groups.values()].sort((a, b) => (b.jobs.length > 0) - (a.jobs.length > 0) || a.worst - b.worst || b.cost - a.cost || a.client.localeCompare(b.client));
  }
  const dots = (jobs) => ["red", "amber", "incomplete", "check", "green", "not_started"].map((s) => { const n = jobs.filter((j) => j.status === s).length; return n ? `<span><i class="dot ${s}"></i>${n}</span>` : ""; }).join("");
  const arrow = `<svg class="arrow" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3l5 5-5 5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  // a client's row: one live job → a link to the job; else a collapsed row that opens to the job cards (and, on the Jobs page, the client's finished jobs behind a small arrow)
  function clientRow(g, o = {}) {
    const n = g.finished.length;
    const finished = o.finished && n ? `<details class="finished-inline"><summary>${arrow}${n} finished job${n === 1 ? "" : "s"}</summary><div class="card list">${g.finished.map(finishedItem).join("")}</div></details>` : "";
    if (g.jobs.length === 1) {  // one live job: the job's name on the row, the row opens the job
      const j = g.jobs[0];
      const row = `<a class="card client-row one" href="${jobHref(j)}" data-link>
        <span class="who"><b>${esc(g.client)}</b><span class="small">${esc(j.name)}${j.code ? ` · ${esc(j.code)}` : ""}</span></span>
        <span class="sum">${pill(j)}<span class="small">Cost so far ${costText(j.cost, j.budget, 0)}</span>${arrow}</span></a>`;
      return finished ? `<div class="client-block">${row}${finished}</div>` : row;
    }
    if (!g.jobs.length) {  // finished jobs only
      return `<details class="card client-row" ${o.open ? "open" : ""}>
        <summary><span class="who"><b>${esc(g.client)}</b><span class="small">no live job</span></span>
          <span class="sum"><span class="small">${n} finished job${n === 1 ? "" : "s"}</span>${arrow}</span></summary>
        <div class="client-jobs"><div class="card list">${g.finished.map(finishedItem).join("")}</div></div>
      </details>`;
    }
    return `<details class="card client-row" ${o.open ? "open" : ""}>
      <summary><span class="who"><b>${esc(g.client)}</b><span class="small">${g.jobs.length} live jobs</span></span>
        <span class="sum"><span class="dots">${dots(g.jobs)}</span><span class="small">Cost so far ${costText(g.cost, g.budget, g.jobs.length - g.budgeted)}</span>${arrow}</span></summary>
      <div class="client-jobs">${g.jobs.map(jobCard).join("")}${finished}</div>
    </details>`;
  }
  const finishedItem = (j) => `<a class="item" href="${jobHref(j)}" data-link><span><b>${esc(j.name)}</b> <span class="small">${esc([j.client, j.code].filter(Boolean).join(" · "))}</span></span><span>Cost ${eur(j.cost)}${j.contract ? ` · contract ${eur(j.contract)}` : ""}</span></a>`;
  function askCard(a) {
    const opts = a.options.map((o) => `<button type="button" class="btn" data-pick="${esc(o.job)}">${esc(o.name)}${o.code ? ` · ${esc(o.code)}` : ""}</button>`).join("");
    return `<div class="card ask-card" data-ask="${a.id}">
      <div class="ask-head"><span>${esc(a.supplier)}</span><span>${eur(a.amount, true)}</span></div>
      <p>${esc(a.question)}${a.ref ? ` <span class="mute">Ref: ${esc(a.ref)}.</span>` : ""}${a.what && a.what !== "—" ? ` <span class="mute">${esc(a.what)}.</span>` : ""} <button type="button" class="link-btn small" data-view="${a.id}">See the invoice</button></p>
      <div class="choices">${opts}<div class="other"><input type="search" data-other placeholder="Other job… type to search" aria-label="Other job" autocomplete="off"><div class="other-list" hidden></div></div><button type="button" class="btn" data-overhead>It's an overhead</button></div>
      <div class="done-line" hidden></div>
    </div>`;
  }
  // the "Other job…" box: type to search; the live jobs first, then this client's, then the rest (jobs finished over a year ago are not offered)
  function pickerMatches(q, client) {
    const ql = (q || "").trim().toLowerCase();
    const all = state.pickerJobs || [];
    const hit = (j) => !ql || `${j.name} ${j.code || ""} ${j.client || ""}`.toLowerCase().includes(ql) || `${j.name}${j.code || ""}`.toLowerCase().replace(/\s+/g, "").includes(ql.replace(/\s+/g, ""));
    const mine = (j) => client && j.client && j.client.toLowerCase() === client.toLowerCase();
    const groups = [["Live jobs", all.filter((j) => j.live && hit(j))], [client ? `${client}'s other jobs` : "This client's jobs", all.filter((j) => !j.live && mine(j) && hit(j))], ["Other jobs", all.filter((j) => !j.live && !mine(j) && hit(j))]];
    return groups.filter((g) => g[1].length);
  }
  function bindPicker(card, client, onPick) {
    const box = $("[data-other]", card), list = $(".other-list", card);
    if (!box) return;
    const show = () => {
      const groups = pickerMatches(box.value, client);
      list.innerHTML = groups.length ? groups.map(([title, js]) => `<div class="grp">${esc(title)}</div>${js.slice(0, 8).map((j) => `<button type="button" data-pick-other="${esc(j.full_name)}">${esc(j.name)}${j.code ? ` · ${esc(j.code)}` : ""}${j.client ? ` <span class="mute">${esc(j.client)}</span>` : ""}</button>`).join("")}`).join("") : `<div class="grp">No job matches</div>`;
      list.hidden = false;
    };
    box.addEventListener("input", show); box.addEventListener("focus", show);
    box.addEventListener("keydown", (e) => { if (e.key === "Escape") list.hidden = true; if (e.key === "Enter") { e.preventDefault(); const b = $("[data-pick-other]", list); b && b.dispatchEvent(new Event("mousedown")); } });
    box.addEventListener("blur", () => setTimeout(() => { list.hidden = true; }, 150));
    list.addEventListener("mousedown", (e) => { const b = e.target.closest("[data-pick-other]"); if (!b) return; e.preventDefault(); list.hidden = true; box.value = ""; onPick(b.dataset.pickOther, b.textContent.replace(/\s+/g, " ").trim()); });
  }
  function bindAsk(root, onDone) {
    $$("[data-ask]", root).forEach((card) => {
      const id = +card.dataset.ask;
      const item = (state.inboxItems || []).find((x) => x.id === id) || (state.home && state.home.inbox.find((x) => x.id === id));
      const answer = async (body, text) => {
        const prev = item ? item.previous : {};
        try {
          await api(`/api/documents/${id}`, { method: "PATCH", body: JSON.stringify(body) });
          $(".choices", card).hidden = true;
          const done = $(".done-line", card); done.hidden = false;
          done.innerHTML = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#1E8E5A" stroke-width="2.5" aria-hidden="true"><path d="M5 12l5 5 9-10"></path></svg><span>${esc(text)}</span><button type="button" class="link-btn" data-undo>Undo</button>`
            + (item && item.reusable_code && body.project && state.me && state.me.role === "admin" ? ` <button type="button" class="link-btn" data-reuse>Use this for all invoices with \u201c${esc(item.reusable_code)}\u201d</button>` : "");
          onDone && onDone(-1, item);
          $("[data-undo]", done).addEventListener("click", async () => {
            await api(`/api/documents/${id}`, { method: "PATCH", body: JSON.stringify({ project: prev.project || null, client: prev.client || null, category: prev.category || null }) });
            done.hidden = true; $(".choices", card).hidden = false; onDone && onDone(1, item); toast("Put back");
          });
          const reuse = $("[data-reuse]", done);
          reuse && reuse.addEventListener("click", async () => { const r = await api("/api/home/unit-map", { method: "POST", body: JSON.stringify({ code: item.reusable_code, job: body.project }) }); toast(`Every invoice with \u201c${item.reusable_code}\u201d goes to this job from the next sync (${r.rescan} to check again)`); reuse.remove(); });
          toast(text, async () => { await api(`/api/documents/${id}`, { method: "PATCH", body: JSON.stringify({ project: prev.project || null, client: prev.client || null, category: prev.category || null }) }); done.hidden = true; $(".choices", card).hidden = false; onDone && onDone(1, item); });
        } catch (e) { toast(e.message); }
      };
      $$("[data-pick]", card).forEach((b) => b.addEventListener("click", () => answer({ project: b.dataset.pick }, `Linked to ${b.textContent.trim()}`)));
      bindPicker(card, item ? item.client : null, (job, label) => answer({ project: job }, `Linked to ${label}`));
      $("[data-overhead]", card).addEventListener("click", () => answer({ category: "overhead", project: null, client: null }, "Filed as an overhead"));
      $(`[data-view="${id}"]`, card).addEventListener("click", () => openDoc(id, item ? `${item.supplier} · ${eur(item.amount, true)}` : "", item ? item.web_link : null));
    });
  }
  function invoiceRows(rows, { showJob } = {}) {
    if (!rows.length) return `<div class="empty">No invoices here.</div>`;
    return `<div class="scroll-x"><div class="grid-table">
      <div class="r h"><span>Date</span><span>Supplier</span><span>${showJob ? "Job" : "What for"}</span><span class="n">Amount</span></div>
      ${rows.map((r) => `<a class="r" href="#" data-doc="${r.id}" data-title="${esc(r.supplier)} · ${esc(eur(r.amount, true))}" data-link-out="${esc(r.web_link || "")}"><span class="d">${day(r.date)}</span><span>${esc(r.supplier)}</span><span class="w">${esc(showJob ? (r.job || "—") : r.what)}</span><span class="n">${eur(r.amount, true)}</span></a>`).join("")}
    </div></div>`;
  }
  function bindDocs(root) {
    $$("[data-doc]", root).forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); openDoc(+a.dataset.doc, a.dataset.title, a.dataset.linkOut || null); }));
  }
  function openDoc(id, title, webLink) {
    $("#overlayTitle").textContent = title || "Invoice";
    const open = $("#overlayOpen"); open.hidden = !webLink; if (webLink) open.href = webLink;
    $("#overlayFrame").src = `/api/documents/${id}/preview?embed=1`;
    $("#overlay").hidden = false;
  }
  $("#overlayClose").addEventListener("click", () => { $("#overlay").hidden = true; $("#overlayFrame").src = "about:blank"; });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("#overlay").hidden) $("#overlayClose").click(); });

  // ------------------------------------------------------------ pages
  async function loadHome() { const q = periodQuery(); state.home = await api(`/api/home?${q}`); state.pickerJobs = state.home.all_jobs; $("#navCount").hidden = !state.home.inbox_count; $("#navCount").textContent = state.home.inbox_count; return state.home; }

  const STATUS_ORDER = ["red", "amber", "green", "incomplete", "check", "not_started", "none"];
  const stamp = (iso) => iso ? new Date(iso).toLocaleString("en-IE", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "never";
  async function renderHome() {
    const h = await loadHome(); const t = h.tiles; const lb = t.left_to_bill;
    const attention = h.jobs.filter((j) => j.status === "red" || j.status === "amber");  // confirmed problems only: over budget first, then watch (the API's order)
    const counts = STATUS_ORDER.filter((s) => t.by_status[s]).map((s) => `<a class="scount" href="/jobs?status=${s}" data-link><i class="dot ${s}"></i>${esc(t.labels[s])} <b>${t.by_status[s]}</b></a>`).join("");
    const app = $("#app");
    app.innerHTML = `
      <div class="head"><div><h1>${greeting()}${h.first_name ? `, ${esc(h.first_name)}` : ""}</h1><p class="soft" style="margin:6px 0 0">Your jobs at a glance, ${today()}</p></div></div>
      <div class="cols">
        <section class="main-col">
      <div class="row group-head"><h2>Today</h2><span class="small soft">The jobs as they stand. The period does not change these.</span></div>
      <section class="tiles two">
        <a class="tile" href="/jobs?view=billing" data-link><span class="label">Left to bill</span><span class="big">${compact(lb.total)}</span><span class="sub">${compact(lb.part_billed)} part billed · ${compact(lb.not_started)} not started billing</span></a>
        <a class="tile ${t.at_risk ? "red" : ""}" href="/jobs?status=red" data-link><span class="label">Jobs at risk</span><span class="big">${t.at_risk}</span><span class="sub">${t.at_risk ? "confirmed over budget" : ["none confirmed", t.check ? `${t.check} job${t.check === 1 ? "" : "s"} with costs to check` : "", t.watch ? `${t.watch} to watch` : ""].filter(Boolean).join(" · ")}</span></a>
      </section>
      <section class="card status-strip"><span class="strip-title">${h.jobs.length} live job${h.jobs.length === 1 ? "" : "s"}</span>${counts || `<span class="small soft">No live jobs.</span>`}</section>
          <div class="row"><h2>Needs attention</h2><div class="legend">${STATUS_ORDER.map((s) => `<span><i class="dot ${s}"></i>${esc(t.labels[s])}</span>`).join("")}</div></div>
          ${attention.length ? attention.map(jobCard).join("") : `<div class="card empty">No confirmed problems.</div>`}
          ${h.top_left_to_bill.length ? `<h2 style="margin-top:8px">Biggest amounts left to bill</h2>
          <section class="card"><div class="scroll-x"><table class="tbl">
            <thead><tr><th>Job</th><th>Client</th><th class="n">Contract</th><th class="n">Billed</th><th class="n">Left to bill</th></tr></thead>
            <tbody>${h.top_left_to_bill.map((j) => `<tr><td><a href="${jobHref(j)}" data-link><b>${esc(j.name)}</b>${j.code ? ` <span class="small">${esc(j.code)}</span>` : ""}</a></td><td>${esc(j.client || "—")}</td><td class="n">${eur(j.contract)}</td><td class="n">${eur(j.billed || 0)}</td><td class="n"><b>${eur(j.wih)}</b></td></tr>`).join("")}</tbody>
          </table></div></section>` : ""}
          ${h.clients.length ? `<h2 style="margin-top:8px">Clients</h2>
          <section class="card"><div class="scroll-x"><table class="tbl">
            <thead><tr><th>Client</th><th class="n">Live jobs</th><th class="n">Contract value</th><th class="n">Left to bill</th><th class="n">Cost so far</th></tr></thead>
            <tbody>${h.clients.map((c) => `<tr><td><a href="/jobs?client=${encodeURIComponent(c.client)}" data-link><b>${esc(c.client)}</b></a></td><td class="n">${c.live_jobs}</td><td class="n">${eur(c.contract)}</td><td class="n">${eur(c.left_to_bill)}</td><td class="n">${eur(c.cost)}</td></tr>`).join("")}</tbody>
          </table></div></section>` : ""}
          ${h.finished.length ? `<a class="link-btn" href="/jobs" data-link>All jobs, ${h.finished.length} finished included</a>` : ""}
        </section>
        <aside class="side-col">
      <div class="row group-head"><h2>Costs in this period</h2>${periodHtml()}</div>
      <section class="tiles one">
        <a class="tile" href="/invoices?${periodQuery()}&everything=1&title=${encodeURIComponent(`Spent, ${periodWords()}`)}" data-link><span class="label">Spent · ${esc(periodWords())}</span><span class="big">${compact(t.spent)}</span><span class="sub">${compact(t.spent_jobs)} on jobs · ${compact(t.spent_overheads)} overheads · ${compact(t.spent_not_on_job)} not on a job yet</span></a>
        <div class="tile ${t.not_on_job.count ? "amber" : ""}">
          <a class="tile-link" href="/invoices?${periodQuery()}&waiting=1&title=${encodeURIComponent(`Costs not on a job, ${periodWords()}`)}" data-link><span class="label">Costs not on a job · ${esc(periodWords())}</span><span class="big">${eur(t.not_on_job.total)}</span><span class="sub">${t.not_on_job.count} invoice${t.not_on_job.count === 1 ? "" : "s"} with no job and no client</span></a>
          <a class="sub tile-line" href="/invoices?${periodQuery()}&bucket=1&title=${encodeURIComponent("Client known, job not yet")}" data-link>Client known, job not yet: <b>${eur(t.not_on_job.bucket_total)}</b> · ${t.not_on_job.bucket_count} invoice${t.not_on_job.bucket_count === 1 ? "" : "s"}</a>
        </div>
      </section>
          <h2>Needs your decision <span class="small soft" style="font-weight:400">${esc(periodWords())}</span></h2>
          ${h.inbox.length ? h.inbox.map(askCard).join("") : `<div class="card empty">Nothing waiting: every invoice is on a job.</div>`}
          ${h.inbox_count > 3 ? `<a href="/inbox" data-link style="font-weight:600;font-size:14px">See all ${h.inbox_count}</a>` : ""}
        </aside>
      </div>
      <footer class="foot"><span>Last sync: ${esc(stamp(h.last_sync))}</span><span>${esc(h.billing_note)}</span></footer>`;
    bindPeriod(); bindAsk(app, (delta) => { h.inbox_count += delta; h.tiles.decisions += delta; $("#navCount").textContent = h.inbox_count; $("#navCount").hidden = !h.inbox_count; });
  }

  // Jobs: by client (the default, remembered) or every job in one list
  function jobsView() { try { return localStorage.getItem("home.jobsView") === "all" ? "all" : "client"; } catch (_) { return "client"; } }
  async function renderJobs(params) {
    const h = state.home || await loadHome();
    const status = params.get("status"), client = params.get("client");
    if (params.get("view") === "billing") { renderBilling(h); return; }
    if (status) {  // one status, from a count on Home: the jobs under that label, nothing else
      const mine = h.jobs.filter((j) => j.status === status);
      $("#app").innerHTML = `${backLink("/", "Back to home")}
        <div class="head"><div><h1>${esc(h.tiles.labels[status] || "Jobs")}</h1><p class="soft" style="margin:6px 0 0">${mine.length} live job${mine.length === 1 ? "" : "s"}. Figures to date.</p></div></div>
        <section class="main-col">${mine.length ? mine.map(jobCard).join("") : `<div class="card empty">No live job reads ${esc(h.tiles.labels[status] || status)}.</div>`}</section>`;
      return;
    }
    const risk = params.get("risk") === "1";
    const view = client ? "client" : jobsView();
    const live = risk ? h.jobs.filter((j) => j.status === "red" || j.status === "amber") : client ? h.jobs.filter((j) => clientName(j.client) === client) : h.jobs;
    const groups = byClient(live, risk ? [] : client ? h.finished.filter((j) => clientName(j.client) === client) : h.finished);
    $("#app").innerHTML = `
      ${client ? backLink("/", "Back to home") : ""}
      <div class="head"><div><h1>${client ? esc(client) : "Jobs"}</h1><p class="soft" style="margin:6px 0 0">${client ? `${live.length} live job${live.length === 1 ? "" : "s"}. Figures to date.` : `${h.jobs.length} live, ${h.finished.length} finished. Figures to date.`}</p></div>
        <div class="seg" role="group" aria-label="Group jobs"><button type="button" class="${view === "client" ? "active" : ""}" data-view="client">By client</button><button type="button" class="${view === "all" ? "active" : ""}" data-view="all">All jobs</button></div></div>
      <div class="chips"><button type="button" class="chip ${risk ? "" : "active"}" data-chip="all">All live jobs</button><button type="button" class="chip ${risk ? "active" : ""}" data-chip="risk">Watch and over budget</button>${view === "client" && groups.some((g) => g.jobs.length !== 1) ? `<button type="button" class="chip" data-toggle-all style="margin-left:auto">${risk ? "Close all" : "Open all"}</button>` : ""}</div>
      ${view === "client"
        ? `<section class="main-col">${groups.length ? groups.map((g) => clientRow(g, { finished: true, open: risk || !!client })).join("") : `<div class="card empty">${risk ? "No job is at risk." : "No jobs."}</div>`}</section>`
        : `<section class="main-col">${live.length ? live.map(jobCard).join("") : `<div class="card empty">${risk ? "No job is at risk." : "No live jobs."}</div>`}</section>
      ${h.finished.length && !risk ? `<section><h2 style="margin-bottom:10px">Finished jobs</h2><div class="card list">${h.finished.map(finishedItem).join("")}</div></section>` : ""}`}`;
    $$("[data-chip]").forEach((c) => c.addEventListener("click", () => go(c.dataset.chip === "risk" ? "/jobs?risk=1" : "/jobs")));
    $$("[data-view]").forEach((b) => b.addEventListener("click", () => { try { localStorage.setItem("home.jobsView", b.dataset.view); } catch (_) { /* ignore */ } renderJobs(params); }));
    const toggle = $("[data-toggle-all]");
    if (toggle) {
      const rows = () => $$("details.client-row");
      const label = () => { toggle.textContent = rows().every((d) => d.open) ? "Close all" : "Open all"; };
      toggle.addEventListener("click", () => { const open = !rows().every((d) => d.open); rows().forEach((d) => { d.open = open; }); label(); });
      rows().forEach((d) => d.addEventListener("toggle", label));
      label();
    }
  }

  // the "Left to bill" tile's list: every live job with its contract, what is billed and what is left, part billed first, the totals the tile shows
  function renderBilling(h) {
    const lb = h.tiles.left_to_bill;
    const rows = (list) => list.map((j) => `<tr><td><a href="${jobHref(j)}" data-link><b>${esc(j.name)}</b>${j.code ? ` <span class="small">${esc(j.code)}</span>` : ""}</a></td><td>${esc(j.client || "—")}</td><td class="n">${eur(j.contract)}</td><td class="n">${eur(j.billed || 0)}</td><td class="n"><b>${eur(j.wih)}</b></td></tr>`).join("");
    const table = (title, list, total) => `<h2 style="margin-top:8px">${title} <span class="small soft">${list.length} job${list.length === 1 ? "" : "s"} · ${eur(total)}</span></h2>
      <section class="card"><div class="scroll-x"><table class="tbl"><thead><tr><th>Job</th><th>Client</th><th class="n">Contract</th><th class="n">Billed</th><th class="n">Left to bill</th></tr></thead>
      <tbody>${rows(list) || `<tr><td colspan="5" class="empty">None.</td></tr>`}</tbody></table></div></section>`;
    const part = h.jobs.filter((j) => (j.billed || 0) > 0).sort((a, b) => (b.wih || 0) - (a.wih || 0));
    const fresh = h.jobs.filter((j) => !(j.billed || 0)).sort((a, b) => (b.wih || 0) - (a.wih || 0));
    $("#app").innerHTML = `${backLink("/", "Back to home")}
      <div class="head"><div><h1>Left to bill</h1><p class="soft" style="margin:6px 0 0">${eur(lb.total)} across ${h.jobs.length} live job${h.jobs.length === 1 ? "" : "s"}. ${esc(h.billing_note)}</p></div></div>
      ${table("Part billed", part, lb.part_billed)}${table("Not started billing", fresh, lb.not_started)}`;
  }
  // the job page's fourth figure: the forecast margin (with the quoted margin under it, unless the job is over budget); with no forecast, the quoted margin, or on an over-budget job the overrun
  const marginFig = (j) => j.margin != null && j.status !== "check"
    ? `<span class="label">Forecast margin</span><span class="big">${pct(j.margin)}</span>${j.quoted_margin != null && j.status !== "red" ? `<span class="small soft">quoted margin ${pct(j.quoted_margin)}</span>` : ""}`
    : j.status === "red" ? `<span class="label">Forecast margin</span><span class="big">—</span><span class="small soft">${j.overrun ? `over budget by ${eur(j.overrun)}` : "no forecast yet"}</span>`
    : j.status === "check" ? `<span class="label">Forecast margin</span><span class="big">—</span><span class="small soft">some invoices may belong to another job</span>`
    : j.quoted_margin != null ? `<span class="label">Quoted margin</span><span class="big">${pct(j.quoted_margin)}</span><span class="small soft">no forecast yet: the sheet's margin</span>`
    : `<span class="label">Forecast margin</span><span class="big">—</span>`;
  async function renderJob(ref) {
    let j;
    try { j = await api(`/api/home/job?ref=${encodeURIComponent(ref)}`); } catch (e) { $("#app").innerHTML = `${backLink("/", "Back to home")}<div class="card empty">${esc(e.message)}</div>`; return; }
    const biggest = Math.max(...j.where.map((w) => w.amount || 0), 1);
    const latest = j.invoices.slice(0, 10);
    $("#app").innerHTML = `
      ${backLink("/", "Back to home")}
      <div class="head"><div><h1>${esc(j.name)}</h1><p class="soft" style="margin:6px 0 0">${esc([j.client, j.code].filter(Boolean).join(" · "))}</p></div>
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">${pill(j, true)}<a class="btn primary" href="/api/home/job/report?ref=${encodeURIComponent(ref)}">Download job report</a></div></div>
      ${j.unread ? `<div class="note">${j.unread} file${j.unread === 1 ? "" : "s"} naming this job ${j.unread === 1 ? "is" : "are"} not read yet, so the costs are not complete.</div>` : ""}
      <section class="figs">
        <div class="card fig"><span class="label">Contract value</span><span class="big">${eur(j.contract)}</span></div>
        <a class="card fig" href="/invoices?job=${encodeURIComponent(j.full_name)}&title=${encodeURIComponent(j.name)}" data-link style="color:inherit"><span class="label">Cost so far</span><span class="big">${eur(j.cost)}</span><span class="small soft">${j.invoice_count} invoice${j.invoice_count === 1 ? "" : "s"}${j.budget ? ` · budget ${eur(j.budget)}` : ""}</span></a>
        <div class="card fig"><span class="label">Billed to client</span><span class="big">${eur(j.billed)}</span></div>
        <div class="card fig ${j.status === "red" ? "red" : ""}">${marginFig(j)}</div>
      </section>
      <section class="card" style="display:flex;flex-direction:column;gap:16px">
        <h2 style="font-size:18px">Spend against progress</h2>
        <div class="bar-block"><div class="bar-line" style="font-size:14px"><span>Budget spent</span><b>${pct(j.spent_pct)}</b></div>${bar(j.spent_pct, j.status, true)}</div>
        <div class="bar-block"><div class="bar-line" style="font-size:14px"><span>Work done (billed to the client)</span><b>${pct(j.done_pct)}</b></div>${bar(j.done_pct, "", true)}</div>
        <p class="sentence">${esc(j.sentence)}</p>
      </section>
      <div class="cols">
        <section class="card" style="flex:1 1 340px;min-width:0;display:flex;flex-direction:column;gap:12px">
          <h2 style="font-size:18px">Where the money went</h2>
          ${j.where.map((w) => `<div class="bar-block"><div class="bar-line" style="font-size:14px"><span>${esc(w.label)}</span><b>${eur(w.amount)}</b></div>${bar((w.amount || 0) / biggest * 100, "blue")}</div>`).join("")}
          ${j.suppliers.length ? `<h3 style="margin-top:8px">Top suppliers</h3><div class="list">${j.suppliers.slice(0, 10).map((s) => `<a class="item" href="/invoices?job=${encodeURIComponent(j.full_name)}&supplier=${encodeURIComponent(s.supplier)}&title=${encodeURIComponent(s.supplier + " on " + j.name)}" data-link><span><b>${esc(s.supplier)}</b> <span class="small">${s.invoices} invoice${s.invoices === 1 ? "" : "s"}</span></span><b>${eur(s.amount)}</b></a>`).join("")}</div>` : ""}
        </section>
        <section class="card" style="flex:999 1 520px;min-width:0;display:flex;flex-direction:column;gap:12px">
          <div class="row"><h2 style="font-size:18px">Latest invoices</h2><a href="/invoices?job=${encodeURIComponent(j.full_name)}&title=${encodeURIComponent(j.name)}" data-link style="font-weight:600;font-size:14px">All ${j.invoice_count} invoices</a></div>
          ${invoiceRows(latest)}
        </section>
      </div>`;
    bindDocs($("#app"));
  }

  async function renderOverheads() {
    const h = state.home || await loadHome();
    const o = h.overheads;
    $("#app").innerHTML = `
      <div class="head"><div><h1>Overheads</h1><p class="soft" style="margin:6px 0 0">The company's own running costs, ${periodWords()}: not on any job.</p></div>${periodHtml()}</div>
      <section class="card list">
        <div class="row"><span style="font-weight:600">Total</span><a href="/invoices?${periodQuery()}&overheads=1&title=${encodeURIComponent("Overheads")}" data-link style="font-size:28px;font-weight:700;color:inherit">${eur(o.total)}</a></div>
        ${o.groups.map((g) => `<a class="item" href="/invoices?${periodQuery()}&group=${encodeURIComponent(g.group)}&title=${encodeURIComponent(g.group)}" data-link><span><b>${esc(g.group)}</b> <span class="small">${g.docs} invoice${g.docs === 1 ? "" : "s"}</span></span><b>${eur(g.expenses)}</b></a>`).join("") || `<div class="empty">No overheads in ${periodWords()}.</div>`}
      </section>`;
    bindPeriod();
  }

  // the inbox: the period's invoices first (the badge's count), the older ones behind "Show older invoices", never gone
  async function renderInbox() {
    const r = await api(`/api/home/inbox?${periodQuery()}`);
    state.inboxItems = r.items; state.pickerJobs = r.jobs || state.pickerJobs || [];
    if (!state.home) await loadHome();
    $("#navCount").hidden = !r.count; $("#navCount").textContent = r.count;
    const p = periodRange(state.period);
    const recent = (i) => !i.date || ((!p.from || i.date >= p.from) && (!p.to || i.date <= p.to));
    const now = r.items.filter(recent), older = r.items.filter((i) => !recent(i));
    const asks = now.filter((i) => i.kind !== "waiting"), waiting = now.filter((i) => i.kind === "waiting");
    const who = state.home && state.home.first_name ? `Waiting for ${state.home.first_name}` : "Waiting for you";
    const w = { count: waiting.length, total: waiting.reduce((s, i) => s + (i.amount || 0), 0) };
    const waitHead = () => `${who} <span class="small">${w.count} invoice${w.count === 1 ? "" : "s"} · ${eur(w.total, true)}</span>`;
    const oldTotal = older.reduce((s, i) => s + (i.amount || 0), 0);
    $("#app").innerHTML = `
      <div class="head"><div><h1>Needs your decision</h1><p class="soft" style="margin:6px 0 0">${r.count ? `${r.count} invoice${r.count === 1 ? "" : "s"} on no job, ${periodWords()}. Tap a job to link the invoice; Undo puts it back.` : `Nothing waiting from ${periodWords()}: every invoice is on a job.`}</p></div>${periodHtml()}</div>
      <section class="ask-list" id="inboxList">${asks.map(askCard).join("")}</section>
      ${waiting.length ? `<h2 id="waitHead" style="margin:24px 0 6px">${waitHead()}</h2>
      <p class="soft" style="margin:0 0 12px">These invoices name no job, so no job is suggested. They count nowhere until you set the job here, or file them as overheads.</p>
      <section class="ask-list" id="waitList">${waiting.map(askCard).join("")}</section>` : ""}
      ${older.length ? `<p style="margin:24px 0 0"><a href="#" id="showOlder" style="font-weight:600;font-size:14px">Show older invoices (${older.length} before ${periodWords()}, ${eur(oldTotal, true)})</a></p>
      <section class="ask-list" id="olderList" hidden><h2 style="margin:16px 0 6px">Older invoices <span class="small">${older.length} · ${eur(oldTotal, true)}</span></h2>${older.map(askCard).join("")}</section>` : ""}`;
    const show = $("#showOlder");
    if (show) show.addEventListener("click", (e) => { e.preventDefault(); $("#olderList").hidden = false; show.parentElement.hidden = true; });
    bindPeriod();
    bindAsk($("#app"), (delta, item) => {
      if (item && recent(item)) { r.count += delta; $("#navCount").textContent = r.count; $("#navCount").hidden = !r.count; }
      if (item && item.kind === "waiting" && recent(item)) { w.count += delta; w.total += delta * (item.amount || 0); const hd = $("#waitHead"); if (hd) hd.innerHTML = waitHead(); }
    });
  }

  // the invoices behind a figure: the server's one query (the ledger's rules), so the list adds up to the figure it came from
  async function renderInvoices(params) {
    const q = new URLSearchParams();
    ["from", "to", "job", "supplier", "group"].forEach((k) => { if (params.get(k)) q.set(k, params.get(k)); });
    if (params.get("overheads") === "1") q.set("overheads", "1");
    ["unplaced", "waiting", "bucket", "everything"].forEach((k) => { if (params.get(k) === "1") q.set(k, "1"); });
    const r = await api(`/api/home/invoices?${q}`);
    const title = params.get("title") || "Invoices";
    const spanWords = params.get("from") || params.get("to") ? ` from ${day(params.get("from"))} to ${day(params.get("to"))}` : "";
    const parent = params.get("job") ? [`/job/${encodeURIComponent(params.get("job"))}`, "Back to the job"]
      : (params.get("overheads") === "1" || params.get("group")) ? ["/overheads", "Back to overheads"] : ["/", "Back to home"];
    $("#app").innerHTML = `
      ${backLink(parent[0], parent[1])}
      <div class="head"><div><h1>${esc(title)}</h1><p class="soft" style="margin:6px 0 0">${r.count} invoice${r.count === 1 ? "" : "s"}${spanWords} · ${eur(r.total, true)}${params.get("everything") === "1" ? ` · ${eur(r.jobs, true)} on jobs, ${eur(r.overheads, true)} overheads, ${eur(r.not_on_job, true)} not on a job yet` : ""}</p></div></div>
      <section class="card">${invoiceRows(["unplaced", "waiting", "bucket", "everything"].some((k) => params.get(k) === "1") ? r.rows.map((i) => ({ ...i, job: i.job || (i.kind === "overhead" ? "Overhead" : i.client ? `${i.client} (no job yet)` : "No client") })) : r.rows, { showJob: !params.get("job") })}</section>`;
    bindDocs($("#app"));
  }

  async function renderSearch(params) {
    const q = params.get("q") || "";
    $("#searchBox").value = q;
    const r = q ? await api(`/api/home/search?q=${encodeURIComponent(q)}`) : { jobs: [], suppliers: [], invoices: [] };
    const none = !r.jobs.length && !r.suppliers.length && !r.invoices.length;
    $("#app").innerHTML = `
      <div class="head"><div><h1>Search</h1><p class="soft" style="margin:6px 0 0">${q ? `Results for \u201c${esc(q)}\u201d` : "Type a job, a supplier or a C-number in the box above."}</p></div></div>
      ${none && q ? `<div class="card empty">Nothing matches.</div>` : ""}
      ${r.jobs.length ? `<section><h2 style="margin-bottom:10px">Jobs</h2><div class="card list">${r.jobs.map((j) => `<a class="item" href="${jobHref(j)}" data-link><span><b>${esc(j.name)}</b> <span class="small">${esc([j.client, j.code].filter(Boolean).join(" · "))}</span></span><span>→</span></a>`).join("")}</div></section>` : ""}
      ${r.suppliers.length ? `<section><h2 style="margin-bottom:10px">Suppliers</h2><div class="card list">${r.suppliers.map((s) => `<a class="item" href="/invoices?supplier=${encodeURIComponent(s.name)}&title=${encodeURIComponent(s.name)}" data-link><span><b>${esc(s.name)}</b> <span class="small">${s.invoices} invoice${s.invoices === 1 ? "" : "s"}</span></span><b>${eur(s.amount)}</b></a>`).join("")}</div></section>` : ""}
      ${r.invoices.length ? `<section><h2 style="margin-bottom:10px">Invoices</h2><div class="card">${invoiceRows(r.invoices.map((i) => ({ ...i, what: i.job ? `${i.job}${i.number ? ` · ${i.number}` : ""}` : (i.number || i.what) })), {})}</div></section>` : ""}`;
    bindDocs($("#app"));
  }

  // ------------------------------------------------------------ routing
  // each history entry remembers the page it was reached from (this tab only); a "Back" link goes back when there is one, else to its parent page
  const hist = { idx: (history.state && history.state.idx) || 0, from: {} };
  function go(path) { hist.from[hist.idx + 1] = location.pathname + location.search; hist.idx += 1; history.pushState({ idx: hist.idx }, "", path); route(); }
  function cameFrom() { return hist.from[hist.idx] || null; }
  function backWords(path) {
    const p = path.replace(/\?.*$/, "");
    return p === "/" ? "Back to home" : p === "/jobs" ? "Back to jobs" : p.startsWith("/job/") ? "Back to the job" : p === "/overheads" ? "Back to overheads"
      : p === "/inbox" ? "Back to the inbox" : p === "/invoices" ? "Back to the invoices" : p === "/search" ? "Back to search" : "Back";
  }
  function backLink(parent, parentLabel) {
    const from = cameFrom();
    return `<a class="back" href="${esc(from || parent)}" data-link data-back><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#1F5FBF" stroke-width="2" aria-hidden="true"><path d="M15 18l-6-6 6-6"></path></svg>${esc(from ? backWords(from) : parentLabel)}</a>`;
  }
  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[data-link]"); if (!a || e.metaKey || e.ctrlKey) return;
    e.preventDefault();
    if (a.hasAttribute("data-back") && cameFrom()) { history.back(); return; }  // came from inside the app: back there; opened directly: the parent page
    go(a.getAttribute("href"));
  });
  window.addEventListener("popstate", () => { hist.idx = (history.state && history.state.idx) || 0; route(); });
  $("#searchForm").addEventListener("submit", (e) => { e.preventDefault(); go(`/search?q=${encodeURIComponent($("#searchBox").value.trim())}`); });
  async function route() {
    const path = location.pathname.replace(/\/+$/, "") || "/";
    const params = new URLSearchParams(location.search);
    const nav = path === "/" ? "home" : path.startsWith("/job") ? "jobs" : path.startsWith("/overheads") ? "overheads" : path.startsWith("/inbox") ? "inbox" : "";
    $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === nav));
    window.scrollTo({ top: 0 });
    try {
      if (path === "/") await renderHome();
      else if (path === "/jobs") await renderJobs(params);
      else if (path.startsWith("/job/")) await renderJob(decodeURIComponent(path.slice(5)));
      else if (path === "/overheads") await renderOverheads();
      else if (path === "/inbox") await renderInbox();
      else if (path === "/invoices") await renderInvoices(params);
      else if (path === "/search") await renderSearch(params);
      else await renderHome();
    } catch (e) { if (e.message !== "Please sign in") $("#app").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; }
  }

  async function boot() {
    const me = await api("/api/auth/me");
    if (!me.role) { showLogin(); return; }
    state.me = me.user || { role: me.role };
    hideLogin();
    $("#signOut").hidden = false;
    $("#adminLink").hidden = $("#ledgerLink").hidden = me.role !== "admin";
    try { state.config = await api("/api/config"); const name = state.config.company || "Roofing Ledger"; $("#brandName").textContent = name; $("#brandMark").textContent = name.split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase() || "RL"; document.title = name; } catch (_) { /* a user without the config: the brand stays */ }
    await route();
  }

  // old deep links into the full ledger (/#job=…, /#documents): the ledger moved to /ledger
  if (location.pathname === "/" && /^#(job|client|year|folder)=|^#(clients|projects|money-out|overview|documents|money-in|companies|ask|sync)$/.test(location.hash)) {
    location.replace("/ledger" + location.hash);
  } else {
    state.period = loadPeriod();
    boot().catch((e) => { if (e.message !== "Please sign in") { $("#app").hidden = false; $("#app").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; } });
  }
})();
