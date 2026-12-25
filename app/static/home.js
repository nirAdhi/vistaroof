/* Roofing Ledger — the client view: Home, Jobs, a job's page, Overheads, the "needs your decision" inbox, invoice lists
 * and search. Plain words only; every figure links to the invoices behind it. Data: /api/home, /api/home/job,
 * /api/home/inbox, /api/home/search, /api/documents (lists), PATCH /api/documents/{id} (an answer in the inbox).
 * Routing is by path (/, /jobs, /job/<C-number>, /overheads, /inbox, /invoices, /search); the server serves this
 * page for each. Home's "Spent each month" is /api/home/months?year=. The full ledger (every tab) lives at /ledger; old deep
 * links to /#job=… are sent there. */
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
  $("#brandLogo").addEventListener("error", () => { $("#brandLogo").hidden = true; $("#brandName").hidden = false; });  // the company's logo; its name if the file is missing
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
  // the client view shows "Costs incomplete" and "Check costs" as one status, "Costs being checked" (the full ledger keeps the two apart)
  const checking = (st) => st === "incomplete" || st === "check";
  const clientLabel = (j) => checking(j.status) ? "Costs being checked" : j.label;
  const labelOf = (statuses, labels) => statuses.length > 1 ? "Costs being checked" : (labels[statuses[0]] || statuses[0]);
  const STRIP = [["red"], ["amber"], ["green"], ["incomplete", "check"], ["not_started"], ["none"]];  // the status strip, one count per label
  const statusCounts = (t) => STRIP.map((ss) => { const n = ss.reduce((acc, k) => acc + (t.by_status[k] || 0), 0); return n ? `<a class="scount" href="/jobs?status=${ss.join(",")}" data-link><i class="dot ${ss[0]}"></i>${esc(labelOf(ss, t.labels))} <b>${n}</b></a>` : ""; }).join("");
  // a finished job: "Finished" when set by hand or billed out, "Finished?" (with what is not billed) when the rule finished it short
  const finishedPill = (j, lg) => `<span class="pill ${j.finished_label === "Finished?" ? "amber" : "none"} ${lg ? "lg" : ""}">${esc(j.finished_label || "Finished")}</span>`;
  const unbilledNote = (j) => j.finished_label === "Finished?" && j.unbilled ? `<span class="small soft">${eur(j.unbilled)} not billed</span>` : "";
  const pill = (j, lg) => j.live === false ? finishedPill(j, lg) : `<span class="pill ${j.status} ${lg ? "lg" : ""}">${esc(j.shown_as || clientLabel(j))}</span>`;
  const STATE_WORDS = { automatic: "Automatic", live: "Live", finished: "Finished" };
  // an admin sets the job's state on its page: Automatic (the rule decides), Live or Finished; a hand-set state always wins and every sync keeps it
  const stateControl = (j) => state.me && state.me.role === "admin"
    ? `<label class="state-ctl small">State <select id="jobState" aria-label="Job state">${Object.entries(STATE_WORDS).map(([v, l]) => `<option value="${v}" ${(j.state || "automatic") === v ? "selected" : ""}>${l}</option>`).join("")}</select></label>`
    : j.state && j.state !== "automatic" ? `<span class="small soft">${esc(STATE_WORDS[j.state])}, set by hand</span>` : "";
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
  // the clients, one row each over every job (live and finished): the most billed first; the Jobs page sorts by any heading
  const clientName = (c) => c || "No client";
  const CLIENT_COLS = [["client", "Client"], ["live", "Live jobs"], ["all", "All jobs"], ["contract", "Contract value"], ["billed", "Billed to date"], ["left", "Left to bill"]];
  const DEFAULT_SORT = { key: "billed", dir: -1 };
  function clientTable(h) {
    const rows = new Map();
    const add = (j, live) => {
      const c = clientName(j.client);
      if (!rows.has(c)) rows.set(c, { client: c, live: 0, all: 0, contract: 0, billed: 0, left: 0, cost: 0 });
      const r = rows.get(c);
      r.all += 1; r.live += live ? 1 : 0; r.contract += j.contract || 0; r.billed += j.billed || 0; r.left += live ? (j.wih || 0) : 0; r.cost += j.cost || 0;
    };
    h.jobs.forEach((j) => add(j, true)); (h.finished || []).forEach((j) => add(j, false));
    return [...rows.values()];
  }
  function sortedClients(rows, sort) {
    const { key, dir } = sort || DEFAULT_SORT;
    const by = (a, b) => key === "client" ? a.client.localeCompare(b.client) : (a[key] || 0) - (b[key] || 0);
    return [...rows].sort((a, b) => by(a, b) * dir || b.billed - a.billed || a.client.localeCompare(b.client));
  }
  const clientHref = (c) => `/client/${encodeURIComponent(c)}`;
  function clientTableHtml(rows, { sortable, sort } = {}) {
    const cur = sort || DEFAULT_SORT;
    const th = (k, l) => sortable
      ? `<th class="${k === "client" ? "" : "n"} sort ${k === cur.key ? "on" : ""}" data-sort="${k}"><button type="button" aria-label="Sort by ${esc(l)}">${esc(l)}${k === cur.key ? (cur.dir < 0 ? " \u2193" : " \u2191") : ""}</button></th>`
      : `<th class="${k === "client" ? "" : "n"}">${esc(l)}</th>`;
    return `<div class="scroll-x"><table class="tbl"><thead><tr>${CLIENT_COLS.map(([k, l]) => th(k, l)).join("")}</tr></thead>
      <tbody>${rows.map((r) => `<tr class="rowlink" data-href="${clientHref(r.client)}"><td><a href="${clientHref(r.client)}" data-link><b>${esc(r.client)}</b></a></td><td class="n">${r.live}</td><td class="n">${r.all}</td><td class="n">${eur(r.contract)}</td><td class="n">${eur(r.billed)}</td><td class="n">${eur(r.left)}</td></tr>`).join("") || `<tr><td colspan="6" class="empty">No clients.</td></tr>`}</tbody></table></div>`;
  }
  const bindRowLinks = (root) => $$("tr.rowlink", root).forEach((tr) => tr.addEventListener("click", (e) => { if (e.target.closest("a")) return; go(tr.dataset.href); }));
  // the Jobs page's table: a heading sorts (again: the other way), the rows open the client
  function bindClientTable(box, rows, limit) {
    const draw = () => {
      box.innerHTML = clientTableHtml(sortedClients(rows, state.clientSort).slice(0, limit || rows.length), { sortable: true, sort: state.clientSort });
      $$("th.sort button", box).forEach((b) => b.addEventListener("click", () => {
        const k = b.parentElement.dataset.sort, cur = state.clientSort || DEFAULT_SORT;
        state.clientSort = { key: k, dir: cur.key === k ? -cur.dir : (k === "client" ? 1 : -1) };
        draw();
      }));
      bindRowLinks(box);
    };
    draw();
  }
  function askCard(a) {
    const opts = a.options.map((o) => `<button type="button" class="btn" data-pick="${esc(o.job)}">${esc(o.name)}${o.code ? ` · ${esc(o.code)}` : ""}</button>`).join("");
    return `<div class="card ask-card" data-ask="${a.id}">
      <div class="ask-row"><span class="ask-who"><b>${esc(a.supplier)}</b><span class="small">${day(a.date)}${a.client ? ` · ${esc(a.client)}` : ""}</span></span><b class="ask-amt">${eur(a.amount, true)}</b><button type="button" class="btn" data-choose aria-expanded="false">Choose job</button></div>
      <div class="ask-more" hidden>
        <p>${esc(a.question)}${a.ref ? ` <span class="mute">Ref: ${esc(a.ref)}.</span>` : ""}${a.what && a.what !== "—" ? ` <span class="mute">${esc(a.what)}.</span>` : ""} <button type="button" class="link-btn small" data-view="${a.id}">See the invoice</button></p>
        <div class="choices">${opts}<div class="other"><input type="search" data-other placeholder="Other job… type to search" aria-label="Other job" autocomplete="off"><div class="other-list" hidden></div></div><button type="button" class="btn" data-overhead>It's an overhead</button></div>
      </div>
      <div class="confirm-line" hidden></div>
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
  const BIG_INVOICE = 5000;  // over this, the job and the amount are confirmed before saving
  function bindAsk(root, onDone) {
    $$("[data-ask]", root).forEach((card) => {
      const id = +card.dataset.ask;
      const item = (state.inboxItems || []).find((x) => x.id === id) || (state.home && (state.home.inbox || []).find((x) => x.id === id));
      const choose = $("[data-choose]", card), more = $(".ask-more", card), confirmBox = $(".confirm-line", card);
      const fold = (open) => { more.hidden = !open; choose.setAttribute("aria-expanded", String(open)); choose.textContent = open ? "Close" : "Choose job"; if (!open) confirmBox.hidden = true; };
      choose.addEventListener("click", () => fold(more.hidden));
      const putBack = async (prev) => {
        await api(`/api/documents/${id}`, { method: "PATCH", body: JSON.stringify({ project: prev.project || null, client: prev.client || null, category: prev.category || null }) });
        $(".done-line", card).hidden = true; choose.hidden = false; fold(false); onDone && onDone(1, item);
      };
      const answer = async (body, text) => {
        const prev = item ? item.previous : {};
        try {
          await api(`/api/documents/${id}`, { method: "PATCH", body: JSON.stringify(body) });
          fold(false); choose.hidden = true;
          const done = $(".done-line", card); done.hidden = false;
          done.innerHTML = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#1E8E5A" stroke-width="2.5" aria-hidden="true"><path d="M5 12l5 5 9-10"></path></svg><span>${esc(text)}</span><button type="button" class="link-btn" data-undo>Undo</button>`
            + (item && item.reusable_code && body.project && state.me && state.me.role === "admin" ? ` <button type="button" class="link-btn" data-reuse>Use this for all invoices with \u201c${esc(item.reusable_code)}\u201d</button>` : "");
          onDone && onDone(-1, item);
          $("[data-undo]", done).addEventListener("click", async () => { await putBack(prev); toast("Put back"); });
          const reuse = $("[data-reuse]", done);
          reuse && reuse.addEventListener("click", async () => { const r = await api("/api/home/unit-map", { method: "POST", body: JSON.stringify({ code: item.reusable_code, job: body.project }) }); toast(`Every invoice with \u201c${item.reusable_code}\u201d goes to this job from the next sync (${r.rescan} to check again)`); reuse.remove(); });
          toast(text, async () => { await putBack(prev); });
        } catch (e) { toast(e.message); }
      };
      // a big invoice: the job and the amount are read back and confirmed before anything is saved
      const ask = (body, text, what) => {
        const amount = item ? (item.amount || 0) : 0;
        if (Math.abs(amount) <= BIG_INVOICE) { answer(body, text); return; }
        confirmBox.hidden = false;
        confirmBox.innerHTML = `<span>${esc(item.supplier)}, <b>${eur(amount, true)}</b>: ${esc(what)}?</span><button type="button" class="btn primary sm" data-confirm>Yes, save</button><button type="button" class="btn sm" data-cancel>Cancel</button>`;
        $("[data-confirm]", confirmBox).addEventListener("click", () => { confirmBox.hidden = true; answer(body, text); });
        $("[data-cancel]", confirmBox).addEventListener("click", () => { confirmBox.hidden = true; });
      };
      $$("[data-pick]", card).forEach((b) => b.addEventListener("click", () => { const label = b.textContent.trim(); ask({ project: b.dataset.pick }, `Linked to ${label}`, `link it to ${label}`); }));
      bindPicker(card, item ? item.client : null, (job, label) => ask({ project: job }, `Linked to ${label}`, `link it to ${label}`));
      $("[data-overhead]", card).addEventListener("click", () => ask({ category: "overhead", project: null, client: null }, "Filed as an overhead", "file it as an overhead"));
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
  async function loadHome() { const q = periodQuery(); state.home = await api(`/api/home?${q}`); state.pickerJobs = state.home.all_jobs; setBadge(state.home.badge_count); return state.home; }
  // the menu badge counts this year's invoices on no job, the same rows as Home's "Costs with no job yet" tile, whatever period a page has saved
  function setBadge(n) { if (state.home) state.home.badge_count = n; $("#navCount").hidden = !n; $("#navCount").textContent = n; }
  const thisYearDated = (i) => !!(i && i.date && i.date.startsWith(String(new Date().getFullYear())));

  const stamp = (iso) => iso ? new Date(iso).toLocaleString("en-IE", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "never";
  // ------------------------------------------------------------ Home: the owner's overview (three tiles, the jobs needing attention, "Spent each month", the live jobs, the top clients)
  const SERIES = [["jobs", "On jobs", "blue"], ["overheads", "Overheads", "green"], ["not_on_job", "Not on a job yet", "orange"]];
  const MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const monthWords = (m) => new Date(m + "-01T00:00:00").toLocaleDateString("en-IE", { month: "long", year: "numeric" });
  const lastDay = (m) => { const [y, mo] = m.split("-").map(Number); return `${m}-${String(new Date(y, mo, 0).getDate()).padStart(2, "0")}`; };
  const yearLink = (y, extra, title) => `/invoices?from=${y}-01-01&to=${y}-12-31&${extra}&title=${encodeURIComponent(title)}`;
  const monthLink = (m, extra, title) => `/invoices?from=${m}-01&to=${lastDay(m)}&${extra}&title=${encodeURIComponent(title)}`;
  const PART_LINK = { jobs: "on_jobs=1", overheads: "overheads=1", not_on_job: "unplaced=1" };
  const thisYear = () => new Date().getFullYear();
  const yearWords = (y) => y === thisYear() ? "this year" : `in ${y}`;
  const hv = () => state.hv || (state.hv = { series: "all", sort: "left", status: "all", open: null, client: null, month: null, moreJobs: false, moreClients: false });
  // a round ceiling for the axis: 1, 2, 2.5 or 5 × a power of ten, so three or four ticks fit
  function niceTicks(max) {
    if (!(max > 0)) return { top: 1, step: 1 };
    const raw = max / 3, pow = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((k) => k * pow).find((s) => s >= raw);
    return { top: Math.ceil(max / step) * step, step };
  }
  // the stacked bars, one group per month, each a button (Enter or Space opens the month); a 2px gap between the parts
  function chartSvg(m) {
    const v = hv();
    const narrow = window.innerWidth < 640;
    const W = narrow ? 380 : 640, H = narrow ? 220 : 250, L = narrow ? 44 : 54, R = 8, T = 10, B = 28, plotH = H - T - B, slot = (W - L - R) / 12, bw = slot * 0.6;
    const parts = v.series === "all" ? SERIES : SERIES.filter((s) => s[0] === v.series);
    const height = (x) => Math.max(0, parts.reduce((acc, s) => acc + Math.max(0, x[s[0]] || 0), 0));
    const { top, step } = niceTicks(Math.max(...m.months.map(height)));
    const y = (val) => T + plotH - (val / top) * plotH;
    let g = "";
    for (let t = 0; t <= top + 1e-9; t += step) {
      g += `<line x1="${L}" x2="${W - R}" y1="${y(t).toFixed(1)}" y2="${y(t).toFixed(1)}"></line><text x="${L - 8}" y="${(y(t) + 4).toFixed(1)}" text-anchor="end">${t ? esc(compact(t)) : "0"}</text>`;
    }
    const bars = m.months.map((x, i) => {
      const x0 = L + i * slot + (slot - bw) / 2;
      let base = 0, rects = "";
      parts.forEach((s) => {
        const val = Math.max(0, x[s[0]] || 0); if (!val) return;
        const y1 = y(base + val), y0 = y(base), hgt = Math.max(0, y0 - y1 - (base ? 2 : 0));
        rects += `<rect class="c-${s[2]}" x="${x0.toFixed(1)}" y="${y1.toFixed(1)}" width="${bw.toFixed(1)}" height="${hgt.toFixed(1)}"></rect>`;
        base += val;
      });
      const label = `${monthWords(x.month)}: ${eur(x.total, true)}${v.series === "all" ? "" : ` (${parts[0][1]} ${eur(x[parts[0][0]], true)})`}`;
      return `<g class="mbar" role="button" tabindex="0" data-month="${x.month}" aria-pressed="${v.month === x.month}" aria-label="${esc(label)}"><title>${esc(label)}</title>
        <rect class="hit" x="${(L + i * slot).toFixed(1)}" y="${T}" width="${slot.toFixed(1)}" height="${plotH}" rx="6"></rect>${rects}
        <text class="mlabel" x="${(x0 + bw / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle">${MONTH_ABBR[i]}</text></g>`;
    }).join("");
    return `<svg class="bars" viewBox="0 0 ${W} ${H}" role="img" aria-label="Spent each month, ${m.year}: a bar for each month"><g class="axis">${g}</g>${bars}</svg>`;
  }
  // the panel beside the chart: the whole year, or the month tapped (its split and the single invoices over a fifth of its spending)
  function chartSide(m) {
    const v = hv(), y = m.year;
    const rows = (src, link) => SERIES.map(([k, label, tone]) => `<a class="srow" href="${link(k, label)}" data-link><span><i class="sw c-${tone}"></i>${label}</span><b>${eur(src[k])}</b></a>`).join("");
    if (v.month) {
      const x = m.months.find((q) => q.month === v.month) || { total: 0, jobs: 0, overheads: 0, not_on_job: 0, count: 0, notable: [] };
      const title = monthWords(v.month);
      return `<div class="side-title"><span>${esc(title)}</span><button type="button" class="link-btn small" data-month-clear>Whole year</button></div>
        <a class="side-big" href="${monthLink(v.month, "everything=1", `Spent, ${title}`)}" data-link>${eur(x.total)}</a>
        <div class="small soft">${x.count} invoice${x.count === 1 ? "" : "s"}</div>
        <div class="side-rows">${rows(x, (k, label) => monthLink(v.month, PART_LINK[k], `${label}, ${title}`))}</div>
        ${x.notable.length ? `<div class="side-note"><b>Stands out</b>${x.notable.map((n) => `<div>${Math.round(n.share)}% of the month is one invoice: <button type="button" class="link-btn small" data-doc="${n.id}" data-title="${esc(n.supplier)} · ${esc(eur(n.amount, true))}">${esc(n.supplier)}${n.job ? ` for ${esc(n.job)}` : n.kind === "overhead" ? " (an overhead)" : " (no job yet)"}, ${esc(eur(n.amount))}</button></div>`).join("")}</div>` : ""}
        <a class="small see-all" href="${monthLink(v.month, "everything=1", `Spent, ${title}`)}" data-link>See the month's invoices</a>`;
    }
    return `<div class="side-title"><span>${y === thisYear() ? "Whole year so far" : `Whole of ${y}`}</span></div>
      <a class="side-big" href="${yearLink(y, "everything=1", `Spent ${yearWords(y)}`)}" data-link>${eur(m.total)}</a>
      <div class="small soft">${m.count} invoice${m.count === 1 ? "" : "s"}</div>
      <div class="side-rows">${rows(m, (k, label) => yearLink(y, PART_LINK[k], `${label} ${yearWords(y)}`))}</div>
      <p class="small soft" style="margin:10px 0 0">Tap a month to see its split.</p>`;
  }
  function chartCard(m) {
    const v = hv();
    const years = m.years.includes(m.year) ? m.years : [...m.years, m.year].sort();
    return `<div class="row chart-head"><h2>Spent each month, <select id="chartYear" aria-label="Year">${years.map((y) => `<option value="${y}" ${y === m.year ? "selected" : ""}>${y}</option>`).join("")}</select></h2>
      <div class="chips ink" role="group" aria-label="Show">
        <button type="button" class="chip ${v.series === "all" ? "active" : ""}" data-series="all" aria-pressed="${v.series === "all"}">All</button>
        ${SERIES.map(([k, label, tone]) => `<button type="button" class="chip ${v.series === k ? "active" : ""}" data-series="${k}" aria-pressed="${v.series === k}"><i class="sw c-${tone}"></i>${label}</button>`).join("")}
      </div></div>
      <div class="chart-body"><div class="chart-plot">${chartSvg(m)}</div><div class="chart-side">${chartSide(m)}</div></div>`;
  }
  function bindChart(box, m, onYear) {
    const v = hv();
    const redraw = () => { box.innerHTML = chartCard(m); bindChart(box, m, onYear); };
    $("#chartYear", box).addEventListener("change", (e) => onYear(+e.target.value));
    $$("[data-series]", box).forEach((b) => b.addEventListener("click", () => { v.series = b.dataset.series; redraw(); }));
    const pick = (month) => { v.month = v.month === month ? null : month; redraw(); };
    $$(".mbar", box).forEach((g) => {
      g.addEventListener("click", () => pick(g.dataset.month));
      g.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(g.dataset.month); } });
    });
    const clear = $("[data-month-clear]", box); clear && clear.addEventListener("click", () => { v.month = null; redraw(); });
    bindDocs(box);
  }
  // the live jobs: the amount and the order by "Left to bill", "Contract" or "Billed"; a status chip narrows; a row opens to its figures and an "Open job" link
  const SORT_KEY = { left: "wih", contract: "contract", billed: "billed" };
  const liveChips = (t, v) => [["all", "All", Object.values(t.by_status).reduce((a, b) => a + b, 0)], ...STRIP.map((ss) => [ss.join(","), labelOf(ss, t.labels), ss.reduce((a, k) => a + (t.by_status[k] || 0), 0)])]
    .filter(([k, , n]) => n || k === "all").map(([k, label, n]) => `<button type="button" class="chip ${v.status === k ? "active" : ""}" data-status="${k}" aria-pressed="${v.status === k}">${esc(label)} ${n}</button>`).join("");
  function liveCard(h) {
    const v = hv(), key = SORT_KEY[v.sort];
    const wanted = v.status === "all" ? null : v.status.split(",");
    const rows = h.jobs.filter((j) => !wanted || wanted.includes(j.status)).sort((a, b) => (b[key] || 0) - (a[key] || 0) || a.name.localeCompare(b.name));
    const biggest = Math.max(...h.jobs.map((j) => j.contract || 0), 1);
    const shown = v.moreJobs ? rows : rows.slice(0, 10);
    const row = (j) => {
      const open = v.open === j.full_name, contract = j.contract || 0, billed = j.billed || 0;
      return `<div class="jrow ${open ? "open" : ""}">
        <button type="button" class="jrow-btn" data-open="${esc(j.full_name)}" aria-expanded="${open}">
          <span class="jname"><b>${esc(j.name)}</b> <span class="small">${esc([j.code, j.client].filter(Boolean).join(" · "))}</span></span>
          <b class="jamt">${eur(j[key] || 0)}</b>
          <span class="jbar"><span class="track" style="width:${(contract / biggest * 100).toFixed(1)}%"><i class="fill" style="width:${contract ? Math.min(100, billed / contract * 100).toFixed(1) : 0}%"></i></span></span>
        </button>
        ${open ? `<div class="jmore">${pill(j)}<span>Contract <b>${eur(contract)}</b></span><span>Billed <b>${eur(billed)}</b></span><span>Left to bill <b>${eur(j.wih)}</b></span><span>Cost so far <b>${eur(j.cost)}</b>${j.budget ? ` of ${eur(j.budget)}` : ""}</span>${j.sentence ? `<span class="jsent">${esc(j.sentence)}</span>` : ""}<a class="see-all" href="${jobHref(j)}" data-link>Open job \u2192</a></div>` : ""}
      </div>`;
    };
    return `<div class="row"><h2>Live jobs</h2><div class="seg ink" role="group" aria-label="Show as">${[["left", "Left to bill"], ["contract", "Contract"], ["billed", "Billed"]].map(([k, l]) => `<button type="button" class="${v.sort === k ? "active" : ""}" data-sort="${k}" aria-pressed="${v.sort === k}">${l}</button>`).join("")}</div></div>
      <div class="chips ink" role="group" aria-label="Status">${liveChips(h.tiles, v)}</div>
      <div class="legend"><span><i class="sw c-blue"></i>Billed</span><span><i class="sw c-pale"></i>Left to bill</span></div>
      <div class="jrows">${shown.map(row).join("") || `<div class="empty">No live job reads that.</div>`}</div>
      ${rows.length > shown.length ? `<button type="button" class="link-btn small" data-more-jobs>Show all ${rows.length} live jobs</button>` : ""}`;
  }
  function bindLive(box, h) {
    const v = hv();
    const redraw = () => { box.innerHTML = liveCard(h); bindLive(box, h); };
    $$("[data-sort]", box).forEach((b) => b.addEventListener("click", () => { v.sort = b.dataset.sort; redraw(); }));
    $$("[data-status]", box).forEach((b) => b.addEventListener("click", () => { v.status = b.dataset.status; redraw(); }));
    $$("[data-open]", box).forEach((b) => b.addEventListener("click", () => { v.open = v.open === b.dataset.open ? null : b.dataset.open; redraw(); }));
    const more = $("[data-more-jobs]", box); more && more.addEventListener("click", () => { v.moreJobs = true; redraw(); });
  }
  // the top clients by what has been billed over every job, live and finished; a row opens to the client's live jobs and an "Open client page" link
  function clientsCard(h) {
    const v = hv();
    const rows = sortedClients(clientTable(h), { key: "billed", dir: -1 });
    const biggest = Math.max(...rows.map((r) => r.billed || 0), 1);
    const shown = v.moreClients ? rows : rows.slice(0, 10);
    const row = (r) => {
      const open = v.client === r.client, live = h.jobs.filter((j) => clientName(j.client) === r.client);
      return `<div class="crow ${open ? "open" : ""}">
        <button type="button" class="crow-btn" data-client="${esc(r.client)}" aria-expanded="${open}">
          <span class="jname"><b>${esc(r.client)}</b> <span class="small">${r.live ? `${r.live} live` : "none live"}</span></span><b class="jamt">${compact(r.billed)}</b>
          <span class="jbar"><span class="track pale"><i class="fill" style="width:${(r.billed / biggest * 100).toFixed(1)}%"></i></span></span>
        </button>
        ${open ? `<div class="cmore">${live.map((j) => `<a class="cjob" href="${jobHref(j)}" data-link><span><b>${esc(j.name)}</b> <span class="small">${esc(j.code || "")}</span></span>${pill(j)}<span class="small">billed ${eur(j.billed || 0)} · left ${eur(j.wih)}</span></a>`).join("") || `<div class="small soft">No live job. ${r.all} finished job${r.all === 1 ? "" : "s"} on file.</div>`}
          <a class="see-all" href="${clientHref(r.client)}" data-link>Open client page \u2192</a></div>` : ""}
      </div>`;
    };
    return `<h2>Top clients by billing</h2>
      <div class="crows">${shown.map(row).join("") || `<div class="empty">No clients.</div>`}</div>
      <p class="small soft" style="margin:12px 0 0">All years, live and finished jobs. Tap one to see its live jobs.</p>
      ${rows.length > shown.length ? `<button type="button" class="link-btn small" data-more-clients>Show all ${rows.length} clients</button>` : ""}`;
  }
  function bindClients(box, h) {
    const v = hv();
    const redraw = () => { box.innerHTML = clientsCard(h); bindClients(box, h); };
    $$("[data-client]", box).forEach((b) => b.addEventListener("click", () => { v.client = v.client === b.dataset.client ? null : b.dataset.client; redraw(); }));
    const more = $("[data-more-clients]", box); more && more.addEventListener("click", () => { v.moreClients = true; redraw(); });
  }
  async function loadMonths(year) { return api(`/api/home/months?year=${year}`); }
  async function renderHome(params) {
    const h = await loadHome(); const t = h.tiles; const lb = t.left_to_bill; const v = hv();
    const asked = Number(params && params.get("year")) || v.year;
    let m = await loadMonths(asked || thisYear());
    if (!asked && !m.total && m.years.length && !m.years.includes(m.year)) m = await loadMonths(m.years[m.years.length - 1]);  // nothing spent yet this year: the last year with costs
    v.year = m.year;
    if (v.month && !v.month.startsWith(String(m.year))) v.month = null;
    const attention = h.jobs.filter((j) => j.status === "red" || j.status === "amber");  // confirmed problems only: over budget first, then watch (the API's order)
    const share = m.total ? Math.round(m.not_on_job / m.total * 100) : 0;
    const app = $("#app");
    app.innerHTML = `
      <div class="head"><div><h1>${greeting()}${h.first_name ? `, ${esc(h.first_name)}` : ""}</h1><p class="soft" style="margin:6px 0 0">Tap any number, bar or client to see what is behind it.</p></div>
        <span class="small soft">Live figures from the last sync, ${esc(stamp(h.last_sync))}</span></div>
      <section class="tiles three">
        <a class="tile" href="/jobs?view=billing" data-link><span class="label">Left to bill on live jobs</span><span class="big">${compact(lb.total)}</span>
          <span class="split"><i class="c-blue" style="width:${lb.total ? (lb.part_billed / lb.total * 100).toFixed(1) : 0}%"></i><i class="c-pale" style="flex:1"></i></span>
          <span class="sub">${compact(lb.part_billed)} part billed, ${compact(lb.not_started)} not started billing</span></a>
        <a class="tile" href="${yearLink(m.year, "everything=1", `Spent ${yearWords(m.year)}`)}" data-link><span class="label">Spent ${esc(yearWords(m.year))}</span><span class="big">${compact(m.total)}</span>
          <span class="split">${SERIES.map(([k, , tone]) => `<i class="c-${tone}" style="width:${m.total > 0 ? (Math.max(0, m[k]) / m.total * 100).toFixed(1) : 0}%"></i>`).join("")}</span>
          <span class="sub">${compact(m.jobs)} on jobs, ${compact(m.overheads)} overheads, ${compact(m.not_on_job)} no job</span></a>
        <div class="tile">
          <a class="tile-link" href="${yearLink(m.year, "unplaced=1", `Costs with no job yet, ${yearWords(m.year)}`)}" data-link><span class="label">Costs with no job yet</span><span class="big">${compact(m.not_on_job)}</span>
            <span class="split"><i class="c-orange" style="width:${share}%"></i><i class="c-pale" style="flex:1"></i></span>
            <span class="sub">${share}% of ${esc(yearWords(m.year) === "this year" ? "this year's" : `${m.year}'s`)} spending, ${m.not_on_job_count} invoice${m.not_on_job_count === 1 ? "" : "s"}</span></a>
          <a class="sub tile-line" href="/inbox" data-link>Review \u2192</a>
        </div>
      </section>
      ${attention.length ? `<section class="attention"><h2>Needs attention</h2>${attention.map(jobCard).join("")}</section>` : ""}
      <section class="card chart-card" id="chartCard"></section>
      <div class="cols home-cols">
        <section class="card live-card" id="liveCard"></section>
        <aside class="card clients-card" id="clientsCard"></aside>
      </div>
      <footer class="foot"><span>Last sync: ${esc(stamp(h.last_sync))}</span><span>${esc(h.billing_note)}</span></footer>`;
    const chart = $("#chartCard"); chart.innerHTML = chartCard(m);
    state.chartRedraw = () => { if (location.pathname === "/" && $("#chartCard")) { chart.innerHTML = chartCard(m); bindChart(chart, m, onYear); } };
    const onYear = async (year) => { v.year = year; v.month = null; const q = new URLSearchParams(location.search); q.set("year", year); history.replaceState(history.state, "", `/?${q}`); await renderHome(new URLSearchParams(location.search)); };
    bindChart(chart, m, onYear);
    const live = $("#liveCard"); live.innerHTML = liveCard(h); bindLive(live, h);
    const clients = $("#clientsCard"); clients.innerHTML = clientsCard(h); bindClients(clients, h);
  }

  // Jobs: one table of the clients, the most billed first, every heading a sort; a client's page lists all of its jobs
  async function renderJobs(params) {
    const h = state.home || await loadHome();
    const status = params.get("status"), client = params.get("client");
    if (params.get("view") === "billing") { renderBilling(h); return; }
    if (params.get("view") === "check") { renderCheckFinished(h); return; }
    if (client) { await renderClient(client); return; }
    if (status) {  // one status, from a count on Home: the jobs under that label, nothing else ("Costs being checked" is two of the ledger's)
      const wanted = status.split(",");
      const mine = h.jobs.filter((j) => wanted.includes(j.status));
      const title = labelOf(wanted, h.tiles.labels);
      $("#app").innerHTML = `${backLink("/", "Back to home")}
        <div class="head"><div><h1>${esc(title)}</h1><p class="soft" style="margin:6px 0 0">${mine.length} live job${mine.length === 1 ? "" : "s"}. Figures to date.</p></div></div>
        <section class="main-col">${mine.length ? mine.map(jobCard).join("") : `<div class="card empty">No live job reads ${esc(title)}.</div>`}</section>`;
      return;
    }
    if (params.get("risk") === "1") {
      const mine = h.jobs.filter((j) => j.status === "red" || j.status === "amber");
      $("#app").innerHTML = `${backLink("/", "Back to home")}
        <div class="head"><div><h1>Watch and over budget</h1><p class="soft" style="margin:6px 0 0">${mine.length} live job${mine.length === 1 ? "" : "s"}. Figures to date.</p></div></div>
        <section class="main-col">${mine.length ? mine.map(jobCard).join("") : `<div class="card empty">No job is at risk.</div>`}</section>`;
      return;
    }
    const clients = clientTable(h);
    const all = params.get("all") === "1", limit = all ? clients.length : 10;
    $("#app").innerHTML = `
      <div class="head"><div><h1>Jobs</h1><p class="soft" style="margin:6px 0 0">${h.jobs.length} live, ${h.finished.length} finished, across ${clients.length} client${clients.length === 1 ? "" : "s"}. Figures to date. A client opens its jobs; a heading sorts.</p>
        ${h.check_finished && h.check_finished.count ? `<p style="margin:6px 0 0"><a href="/jobs?view=check" data-link style="font-weight:600;font-size:14px">Check if finished: ${h.check_finished.count} job${h.check_finished.count === 1 ? "" : "s"}</a></p>` : ""}</div></div>
      <section class="card"><div id="clientTbl"></div>
      ${clients.length > limit ? `<p style="margin:12px 0 0"><a href="/jobs?all=1" data-link class="see-all">Show all ${clients.length} clients</a></p>` : ""}</section>`;
    bindClientTable($("#clientTbl"), clients, limit);
  }
  async function renderClient(name) {
    const h = state.home || await loadHome();
    const live = h.jobs.filter((j) => clientName(j.client) === name), done = (h.finished || []).filter((j) => clientName(j.client) === name);
    const sum = (list, k) => list.reduce((acc, j) => acc + (j[k] || 0), 0);
    const row = (j, isLive) => `<tr class="rowlink" data-href="${jobHref(j)}"><td><a href="${jobHref(j)}" data-link><b>${esc(j.name)}</b>${j.code ? ` <span class="small">${esc(j.code)}</span>` : ""}</a></td><td>${isLive ? pill(j) : `${finishedPill(j)} ${unbilledNote(j)}`}</td><td class="n">${eur(j.contract)}</td><td class="n">${eur(j.billed || 0)}</td><td class="n">${isLive ? eur(j.wih) : "—"}</td><td class="n">${eur(j.cost)}</td></tr>`;
    const rows = [...live.map((j) => row(j, true)), ...done.map((j) => row(j, false))].join("");
    const n = live.length + done.length;
    $("#app").innerHTML = `${backLink("/jobs", "Back to jobs")}
      <div class="head"><div><h1>${esc(name)}</h1><p class="soft" style="margin:6px 0 0">${n} job${n === 1 ? "" : "s"}, ${live.length} live. Contract value ${eur(sum([...live, ...done], "contract"))} · billed to date ${eur(sum([...live, ...done], "billed"))} · left to bill ${eur(sum(live, "wih"))} · cost so far ${eur(sum([...live, ...done], "cost"))}. Figures to date; a job opens its page.</p></div></div>
      <section class="card"><div class="scroll-x"><table class="tbl"><thead><tr><th>Job</th><th>Status</th><th class="n">Contract</th><th class="n">Billed</th><th class="n">Left to bill</th><th class="n">Cost so far</th></tr></thead>
      <tbody>${rows || `<tr><td colspan="6" class="empty">No jobs for this client.</td></tr>`}</tbody></table></div></section>`;
    bindRowLinks($("#app"));
  }

  // "Check if finished", two lists: finished but not fully billed (largest unbilled first, with the total), then fully billed but still live (the last supplier invoice); a job opens to set its state
  function renderCheckFinished(h) {
    const c = h.check_finished || { not_billed: [], still_live: [], count: 0, unbilled_total: 0 };
    const jobCell = (j) => `<td><a href="${jobHref(j)}" data-link><b>${esc(j.name)}</b>${j.code ? ` <span class="small">${esc(j.code)}</span>` : ""}</a></td><td>${esc(j.client || "\u2014")}</td>`;
    const notBilled = c.not_billed.map((j) => `<tr class="rowlink" data-href="${jobHref(j)}">${jobCell(j)}<td class="n">${eur(j.contract)}</td><td class="n">${eur(j.billed || 0)}</td><td class="n"><b>${eur(j.unbilled)}</b></td><td class="small soft">${esc(j.why)}</td></tr>`).join("");
    const stillLive = c.still_live.map((j) => `<tr class="rowlink" data-href="${jobHref(j)}">${jobCell(j)}<td>${pill(j)}</td><td class="n">${eur(j.contract)}</td><td class="n">${eur(j.billed || 0)}</td><td>${j.last_invoice ? day(j.last_invoice) : "\u2014"}</td><td class="small soft">${esc(j.why)}</td></tr>`).join("");
    const n = (list) => `${list.length} job${list.length === 1 ? "" : "s"}`;
    $("#app").innerHTML = `${backLink("/jobs", "Back to jobs")}
      <div class="head"><div><h1>Check if finished</h1><p class="soft" style="margin:6px 0 0">${c.count} job${c.count === 1 ? "" : "s"} whose billing does not agree with their state. Open a job to set its state.</p></div></div>
      <h2 style="margin-top:8px">Finished, but not fully billed <span class="small soft">${n(c.not_billed)} · ${eur(c.unbilled_total)} not billed</span></h2>
      <section class="card"><div class="scroll-x"><table class="tbl"><thead><tr><th>Job</th><th>Client</th><th class="n">Contract</th><th class="n">Billed</th><th class="n">Not billed</th><th>Why</th></tr></thead>
      <tbody>${notBilled || `<tr><td colspan="6" class="empty">None.</td></tr>`}</tbody></table></div></section>
      <h2 style="margin-top:8px">Fully billed, but still live <span class="small soft">${n(c.still_live)}</span></h2>
      <section class="card"><div class="scroll-x"><table class="tbl"><thead><tr><th>Job</th><th>Client</th><th>Shown as</th><th class="n">Contract</th><th class="n">Billed</th><th>Last supplier invoice</th><th>Why</th></tr></thead>
      <tbody>${stillLive || `<tr><td colspan="7" class="empty">None.</td></tr>`}</tbody></table></div></section>`;
    bindRowLinks($("#app"));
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
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">${pill(j, true)}${unbilledNote(j)}${stateControl(j)}<a class="btn primary" href="/api/home/job/report?ref=${encodeURIComponent(ref)}">Download job report</a></div></div>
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
    const sel = $("#jobState");
    if (sel) sel.addEventListener("change", async () => {
      const chosen = sel.value;
      try {
        await api("/api/admin/job-state", { method: "PUT", body: JSON.stringify({ ref: j.code || j.ref || j.full_name, state: chosen }) });
        state.home = null;  // Home, Jobs and the client pages read the state afresh
        toast(chosen === "automatic" ? "State set to Automatic: the rule decides" : `State set to ${STATE_WORDS[chosen]}`);
        await renderJob(ref);
      } catch (e) { toast(e.message); sel.value = j.state || "automatic"; }
    });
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
    if (!state.home) await loadHome();  // the badge comes from Home's figures (this year); the period here changes only this page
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
      if (item && recent(item)) r.count += delta;
      if (thisYearDated(item)) setBadge((state.home.badge_count || 0) + delta);
      if (item && item.kind === "waiting" && recent(item)) { w.count += delta; w.total += delta * (item.amount || 0); const hd = $("#waitHead"); if (hd) hd.innerHTML = waitHead(); }
    });
  }

  // the invoices behind a figure: the server's one query (the ledger's rules), so the list adds up to the figure it came from
  async function renderInvoices(params) {
    const q = new URLSearchParams();
    ["from", "to", "job", "supplier", "group"].forEach((k) => { if (params.get(k)) q.set(k, params.get(k)); });
    if (params.get("overheads") === "1") q.set("overheads", "1");
    ["unplaced", "waiting", "bucket", "everything", "on_jobs"].forEach((k) => { if (params.get(k) === "1") q.set(k, "1"); });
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
    return p === "/" ? "Back to home" : p === "/jobs" ? "Back to jobs" : p.startsWith("/job/") ? "Back to the job" : p.startsWith("/client/") ? "Back to the client" : p === "/overheads" ? "Back to overheads"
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
  let wasNarrow = window.innerWidth < 640;
  window.addEventListener("resize", () => { const narrow = window.innerWidth < 640; if (narrow !== wasNarrow) { wasNarrow = narrow; state.chartRedraw && state.chartRedraw(); } });
  window.addEventListener("popstate", () => { hist.idx = (history.state && history.state.idx) || 0; route(); });
  $("#searchForm").addEventListener("submit", (e) => { e.preventDefault(); go(`/search?q=${encodeURIComponent($("#searchBox").value.trim())}`); });
  async function route() {
    const path = location.pathname.replace(/\/+$/, "") || "/";
    const params = new URLSearchParams(location.search);
    const nav = path === "/" ? "home" : path.startsWith("/job") || path.startsWith("/client/") ? "jobs" : path.startsWith("/overheads") ? "overheads" : path.startsWith("/inbox") ? "inbox" : "";
    $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === nav));
    window.scrollTo({ top: 0 });
    try {
      if (path === "/") await renderHome(params);
      else if (path === "/jobs") await renderJobs(params);
      else if (path.startsWith("/job/")) await renderJob(decodeURIComponent(path.slice(5)));
      else if (path.startsWith("/client/")) await renderClient(decodeURIComponent(path.slice(8)));
      else if (path === "/overheads") await renderOverheads();
      else if (path === "/inbox") await renderInbox();
      else if (path === "/invoices") await renderInvoices(params);
      else if (path === "/search") await renderSearch(params);
      else await renderHome(params);
    } catch (e) { if (e.message !== "Please sign in") $("#app").innerHTML = `<div class="card empty">${esc(e.message)}</div>`; }
  }

  async function boot() {
    const me = await api("/api/auth/me");
    if (!me.role) { showLogin(); return; }
    state.me = me.user || { role: me.role };
    hideLogin();
    $("#signOut").hidden = false;
    $("#adminLink").hidden = $("#ledgerLink").hidden = me.role !== "admin";
    try { state.config = await api("/api/config"); const name = state.config.company || "Roofing Ledger"; $("#brandName").textContent = name; $("#brandLogo").alt = name; document.title = name; } catch (_) { /* a user without the config: the brand stays */ }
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
