/* Roofing Ledger — owner dashboard
 *
 * Structure of this file
 *   1. helpers: DOM shortcuts, escaping, money/date formatting, toast, api() (fetch wrapper that
 *      shows the login box on 401)
 *   2. tooltip + hand-drawn SVG charts (grouped columns, line, horizontal bars) with table twins
 *   3. renderAll(): fills every tab from /api/summary (tiles, charts, tables)
 *   4. documents table, document details drawer (edit / re-read)
 *   5. preview viewer (file + facts), company window, companies directory
 *   6. upload window (app -> Drive), sync panel, Ask tab
 *   7. navigation (tabs via URL hash), period presets, theme, login, live refresh, boot
 *
 * All data comes from the JSON API in app/main.py; nothing is computed server-side for the UI except
 * the aggregates in app/analytics.py. Every number in a chart is also reachable in a table view.
 */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const state = {
    config: null, meta: null, range: { from: null, to: null, preset: "last12" },
    summary: null, docs: [], chartModes: {}, syncTimer: null, emailRequired: false,
    vat: "excl",  // the header switch: every figure before VAT (default) or with VAT
  };
  try { if (localStorage.getItem("vat") === "incl") state.vat = "incl"; } catch (_) { /* ignore */ }
  const vatWord = (upper) => { const w = state.vat === "incl" ? "incl. VAT" : "net of VAT"; return upper ? w[0].toUpperCase() + w.slice(1) : w; };
  const vatQuery = (p) => { if (state.vat === "incl") p.set("vat", "incl"); return p; };
  const full = () => !!(state.config && state.config.full_dashboard);  // Admin → Dashboard → "Show the full dashboard"
  const SIMPLE_VIEWS = ["clients", "client", "job", "year", "folder", "documents"];  // the project tracker: clients → projects → documents, a year's sheet, and the document list an Overheads row opens (no tab of its own here)
  function applyMode() {
    document.body.classList.toggle("simple", !full());
    if (!full()) state.vat = "excl";  // the cost tree is always before VAT: the actual cost, the VAT is the accountant's business
  }
  function applyVatLabels() {
    $("#vatBtn").textContent = state.vat === "incl" ? "With VAT" : "Before VAT";
    $("#vatBtn").classList.toggle("on", state.vat === "incl");
    $$("[data-vat]").forEach((el) => { el.textContent = vatWord(el.dataset.vat === "u"); });
  }

  // ------------------------------------------------------------ formatting
  let moneyFmt, moneyFmt0;
  function setupFormats(currency) {
    moneyFmt = new Intl.NumberFormat("en-IE", { style: "currency", currency, maximumFractionDigits: 2 });
    moneyFmt0 = new Intl.NumberFormat("en-IE", { style: "currency", currency, maximumFractionDigits: 0 });
  }
  const money = (v, dec = true) => (v == null || isNaN(v)) ? "—" : (dec ? moneyFmt : moneyFmt0).format(v);
  function compact(v) {
    const a = Math.abs(v);
    const sym = (state.config && state.config.currency === "EUR") ? "€" : (state.config && state.config.currency === "GBP") ? "£" : "";
    const sign = v < 0 ? "-" : "";
    if (a >= 1e6) return `${sign}${sym}${(a / 1e6).toFixed(a >= 1e7 ? 0 : 1)}M`;
    if (a >= 1e3) return `${sign}${sym}${(a / 1e3).toFixed(a >= 1e4 ? 0 : 1)}K`;
    return `${sign}${sym}${Math.round(a)}`;
  }
  const label = (s) => s ? String(s).replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase()) : "—";
  /** Source kinds: Google Drive, Microsoft 365 (SharePoint/OneDrive) or a local folder. */
  const kindLabel = (k) => ({ drive: "Google Drive", m365: "SharePoint / OneDrive", local: "folder", demo: "demo" })[k] || k;
  /** A document nobody has figures for yet (not read, not being read, not a workbook whose sheets are the documents): hand entry applies. */
  const notRead = (d) => d.status !== "done" && d.status !== "processing" && d.status !== "split" && d.source !== "demo";
  /** Why a sync run started. A run nobody pressed a button for is the watcher reacting to a change in SharePoint / Drive. */
  const TRIGGER = { manual: "Sync button", watch: "Change in SharePoint / Drive", queued: "Queued behind the previous run", schedule: "Auto-sync timer", oauth: "After sign-in", upload: "Upload" };
  /** Text for the link that opens the original file where it lives. */
  const openWhere = (d) => d.source === "m365" ? "Open in SharePoint" : d.source === "drive" ? "Open in Drive" : "Open original";
  const monthLabel = (m) => { const [y, mo] = m.split("-"); return new Date(+y, +mo - 1, 1).toLocaleString("en-IE", { month: "short", year: "2-digit" }); };
  const fmtDate = (d) => d ? new Date(d + "T00:00:00").toLocaleDateString("en-IE", { day: "2-digit", month: "short", year: "numeric" }) : "—";
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

  function toast(msg, ms = 2600, undo = null) {
    const t = $("#toast"); t.style.display = "block";
    if (undo) {  // "Moved 3 invoices to Oak Drive · Undo"
      t.innerHTML = `${esc(msg)} <button class="link-btn" id="toastUndo" style="color:inherit;text-decoration:underline;margin-left:8px">Undo</button>`;
      $("#toastUndo").addEventListener("click", async () => { t.style.display = "none"; try { await undo(); } catch (err) { toast(err.message, 6000); } });
      ms = Math.max(ms, 8000);
    } else t.textContent = msg;
    clearTimeout(t._h); t._h = setTimeout(() => (t.style.display = "none"), ms);
  }

  /** fetch() wrapper: JSON in/out, surfaces the API's `detail` message, shows the login box on 401. */
  async function api(path, opts = {}) {
    const isForm = opts.body instanceof FormData;
    const res = await fetch(path, { headers: isForm ? {} : { "Content-Type": "application/json" }, ...opts });
    if (res.status === 401 && path !== "/api/auth/login") { showLogin(); throw new Error("Please sign in"); }
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail || detail; } catch (_) { /* ignore */ }
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    return res.json();
  }

  // ------------------------------------------------------------ login
  /** Signed-out state: nothing but the brand and the sign-in box (body.signed-out hides the rest, see styles.css). */
  function showLogin() {
    closeAccount();
    document.body.classList.add("signed-out");
    $("#authWrap").style.display = "grid";
    $("main").style.display = "none"; $(".filterbar").style.display = "none";
    $("#sourceLine").textContent = "Sign in to continue";
    $("#authEmail").required = state.emailRequired;  // ADMIN_EMAIL set on the server: the admin signs in with it, never with an empty email
    $("#authAdminHint").textContent = state.emailRequired ? "Administrator? Sign in with the admin email and password." : "Administrator? Enter the admin email (or leave it empty) and the admin password.";
    ($("#authEmail").value ? $("#authPassword") : $("#authEmail")).focus();
  }
  function hideLogin() {
    document.body.classList.remove("signed-out");
    $("#authWrap").style.display = "none"; $("main").style.display = ""; $(".filterbar").style.display = "";
  }
  $("#authForm").addEventListener("submit", async (e) => {
    e.preventDefault(); $("#authError").textContent = "";
    try {
      await api("/api/auth/login", { method: "POST", body: JSON.stringify({ email: $("#authEmail").value.trim(), password: $("#authPassword").value }) });
      $("#authPassword").value = ""; hideLogin(); await init();
    } catch (err) { $("#authError").textContent = err.message; }
  });

  // ------------------------------------------------------------ account window (who am I, change password, log out)
  const accountModal = $("#accountModal"), accountBackdrop = $("#accountBackdrop");
  function closeAccount() { accountModal.classList.remove("open"); accountBackdrop.classList.remove("open"); }
  /** Reflect the signed-in person in the header and the account window. */
  function renderUser(u) {
    const me = u || {};
    $("#accountBtn").textContent = "Account"; $("#accountBtn").title = me.name ? `${me.name} — your account` : "Your account";  // not the signed-in name: "Admin" twice in the header read as two Admin buttons
    $("#accountName").textContent = me.name || "Account";
    $("#accountMeta").textContent = [me.email, me.role === "admin" ? "administrator" : "dashboard user"].filter(Boolean).join(" · ");
    $("#adminLink").classList.toggle("hidden", me.role !== "admin");
    const builtin = !me.uid;  // uid 0 = signed in with the admin password, which has no account row
    $("#accountPasswordForm").style.display = builtin ? "none" : "";
    $("#accountBuiltin").style.display = builtin ? "" : "none";
  }
  $("#accountBtn").addEventListener("click", () => { accountModal.classList.add("open"); accountBackdrop.classList.add("open"); });
  $("#accountClose").addEventListener("click", closeAccount);
  accountBackdrop.addEventListener("click", closeAccount);
  $("#accountPasswordForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target).entries());
    try { await api("/api/auth/password", { method: "POST", body: JSON.stringify(body) }); toast("Password changed"); e.target.reset(); closeAccount(); }
    catch (err) { toast(err.message, 6000); }
  });
  $("#logoutBtn").addEventListener("click", async () => { await api("/api/auth/logout", { method: "POST" }); showLogin(); });

  // ------------------------------------------------------------ tooltip
  const tip = $("#tooltip");
  function showTip(html, ev) { tip.innerHTML = html; tip.style.display = "block"; moveTip(ev); }
  function moveTip(ev) {
    const pad = 14, w = tip.offsetWidth, h = tip.offsetHeight;
    let x = ev.clientX + pad, y = ev.clientY + pad;
    if (x + w > window.innerWidth - 8) x = ev.clientX - w - pad;
    if (y + h > window.innerHeight - 8) y = ev.clientY - h - pad;
    tip.style.left = x + "px"; tip.style.top = y + "px";
  }
  const hideTip = () => (tip.style.display = "none");
  function bindTips(root) {
    $$("[data-tip]", root).forEach((el) => {
      el.addEventListener("mouseenter", (e) => showTip(el.dataset.tip, e));
      el.addEventListener("mousemove", moveTip);
      el.addEventListener("mouseleave", hideTip);
      el.addEventListener("focus", (e) => { const r = el.getBoundingClientRect(); showTip(el.dataset.tip, { clientX: r.left + r.width / 2, clientY: r.top }); });
      el.addEventListener("blur", hideTip);
    });
  }

  // ------------------------------------------------------------ charts
  function niceMax(v) {
    if (v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    const n = v / p;
    const m = n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10;
    return m * p;
  }

  /** Grouped columns: rows = [{month, ...}], series = [{key,label,color}] */
  function groupedColumns(el, rows, series, opts = {}) {
    if (!rows.length) { el.innerHTML = `<div class="empty">No data for this period</div>`; return; }
    const W = 900, H = 260, padL = 48, padR = 12, padT = 12, padB = 30;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const vals = rows.flatMap((r) => series.map((s) => r[s.key] || 0));
    const maxV = niceMax(Math.max(...vals, 0));
    const minV = Math.min(0, ...vals);
    const minN = minV < 0 ? -niceMax(-minV) : 0;
    const y = (v) => padT + plotH * (1 - (v - minN) / (maxV - minN));
    const band = plotW / rows.length;
    const gap = 2;
    const barW = Math.min(24, (band * 0.7 - gap * (series.length - 1)) / series.length);
    const groupW = barW * series.length + gap * (series.length - 1);
    const ticks = 4;
    let g = "";
    for (let i = 0; i <= ticks; i++) {
      const v = minN + (maxV - minN) * i / ticks;
      g += `<line class="gridline" x1="${padL}" x2="${W - padR}" y1="${y(v)}" y2="${y(v)}"/>`;
      g += `<text x="${padL - 6}" y="${y(v) + 4}" text-anchor="end">${compact(v)}</text>`;
    }
    const zeroY = y(0);
    let bars = "";
    rows.forEach((r, i) => {
      const x0 = padL + band * i + (band - groupW) / 2;
      const tipHtml = `<b>${esc(opts.rowLabel ? opts.rowLabel(r) : r.month)}</b><br>` + series.map((s) => `${esc(s.label)}: ${money(r[s.key] || 0)}`).join("<br>") + (opts.extra ? "<br>" + opts.extra(r) : "");
      bars += `<g tabindex="0" data-tip="${esc(tipHtml)}"><rect class="hit" x="${padL + band * i}" y="${padT}" width="${band}" height="${plotH}"/>`;
      series.forEach((s, j) => {
        const v = r[s.key] || 0;
        const x = x0 + j * (barW + gap);
        const top = Math.min(y(v), zeroY), h = Math.abs(zeroY - y(v));
        const rr = Math.min(4, h / 2);
        const path = v >= 0
          ? `M${x},${zeroY} V${top + rr} Q${x},${top} ${x + rr},${top} H${x + barW - rr} Q${x + barW},${top} ${x + barW},${top + rr} V${zeroY} Z`
          : `M${x},${zeroY} V${zeroY + h - rr} Q${x},${zeroY + h} ${x + rr},${zeroY + h} H${x + barW - rr} Q${x + barW},${zeroY + h} ${x + barW},${zeroY + h - rr} V${zeroY} Z`;
        bars += `<path class="mark" d="${path}" fill="${s.color}"/>`;
      });
      const every = rows.length > 18 ? 3 : rows.length > 9 ? 2 : 1;
      if (i % every === 0) bars += `<text x="${padL + band * i + band / 2}" y="${H - 8}" text-anchor="middle">${esc(opts.xLabel ? opts.xLabel(r) : monthLabel(r.month))}</text>`;
      bars += `</g>`;
    });
    el.innerHTML = `<div class="chart-wrap"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.aria || "column chart")}">${g}<line class="baseline" x1="${padL}" x2="${W - padR}" y1="${zeroY}" y2="${zeroY}"/>${bars}</svg>
      <div class="legend">${series.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.label)}</span>`).join("")}</div></div>`;
    bindTips(el);
  }

  function lineChart(el, rows, key, color, opts = {}) {
    if (!rows.length) { el.innerHTML = `<div class="empty">No data for this period</div>`; return; }
    const W = 600, H = 240, padL = 50, padR = 50, padT = 14, padB = 30;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const vals = rows.map((r) => r[key] || 0);
    const maxV = niceMax(Math.max(...vals, 0)), minRaw = Math.min(0, ...vals);
    const minV = minRaw < 0 ? -niceMax(-minRaw) : 0;
    const y = (v) => padT + plotH * (1 - (v - minV) / (maxV - minV));
    const x = (i) => padL + (rows.length === 1 ? plotW / 2 : plotW * i / (rows.length - 1));
    let g = "";
    for (let i = 0; i <= 4; i++) {
      const v = minV + (maxV - minV) * i / 4;
      g += `<line class="gridline" x1="${padL}" x2="${W - padR}" y1="${y(v)}" y2="${y(v)}"/><text x="${padL - 6}" y="${y(v) + 4}" text-anchor="end">${compact(v)}</text>`;
    }
    const pts = rows.map((r, i) => `${x(i)},${y(r[key] || 0)}`);
    const area = `M${x(0)},${y(0)} L${pts.join(" L")} L${x(rows.length - 1)},${y(0)} Z`;
    let dots = "";
    rows.forEach((r, i) => {
      const t = `<b>${esc(monthLabel(r.month))}</b><br>${esc(opts.label || label(key))}: ${money(r[key] || 0)}`;
      dots += `<g tabindex="0" data-tip="${esc(t)}"><rect class="hit" x="${x(i) - (plotW / rows.length) / 2}" y="${padT}" width="${plotW / rows.length}" height="${plotH}"/><circle cx="${x(i)}" cy="${y(r[key] || 0)}" r="6" fill="var(--surface)"/><circle class="mark" cx="${x(i)}" cy="${y(r[key] || 0)}" r="4" fill="${color}"/></g>`;
    });
    const every = rows.length > 12 ? 3 : rows.length > 6 ? 2 : 1;
    const xl = rows.map((r, i) => i % every === 0 ? `<text x="${x(i)}" y="${H - 8}" text-anchor="middle">${esc(monthLabel(r.month))}</text>` : "").join("");
    const last = rows[rows.length - 1];
    const endLabel = `<text class="ink" x="${x(rows.length - 1) + 8}" y="${y(last[key] || 0) + 4}" font-weight="600">${compact(last[key] || 0)}</text>`;
    el.innerHTML = `<div class="chart-wrap"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.aria || "line chart")}">${g}<line class="baseline" x1="${padL}" x2="${W - padR}" y1="${y(0)}" y2="${y(0)}"/>
      <path d="${area}" fill="${color}" opacity="0.1"/><path d="M${pts.join(" L")}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>${dots}${endLabel}${xl}</svg></div>`;
    bindTips(el);
  }

  /** Horizontal bars for a ranked list: rows = [{name, amount, count}] */
  function hbars(el, rows, color, opts = {}) {
    rows = rows.filter((r) => r.amount !== 0).slice(0, opts.limit || 10);
    if (!rows.length) { el.innerHTML = `<div class="empty">Nothing here for this period</div>`; return; }
    const maxV = Math.max(...rows.map((r) => Math.abs(r.amount)));
    const rowH = 30, labelW = 170, W = 600, padR = 70;
    const H = rows.length * rowH + 4;
    const plotW = W - labelW - padR;
    let b = "";
    rows.forEach((r, i) => {
      const w = Math.max(2, plotW * Math.abs(r.amount) / maxV);
      const yy = i * rowH + 4, h = 18, rr = 4;
      const x0 = labelW;
      const path = `M${x0},${yy} H${x0 + w - rr} Q${x0 + w},${yy} ${x0 + w},${yy + rr} V${yy + h - rr} Q${x0 + w},${yy + h} ${x0 + w - rr},${yy + h} H${x0} Z`;
      const name = r.name.length > 26 ? r.name.slice(0, 25) + "…" : r.name;
      const t = `<b>${esc(r.name)}</b><br>${money(r.amount)}${r.count != null ? `<br>${r.count} document${r.count === 1 ? "" : "s"}` : ""}`;
      b += `<g tabindex="0" data-tip="${esc(t)}" ${opts.onClick ? `data-name="${esc(r.name)}" style="cursor:pointer"` : ""}><rect class="hit" x="0" y="${yy - 4}" width="${W}" height="${rowH}"/>
        <text class="ink" x="${labelW - 10}" y="${yy + 13}" text-anchor="end">${esc(opts.labelFn ? opts.labelFn(r.name) : name)}</text>
        <path class="mark" d="${path}" fill="${r.amount < 0 ? "var(--muted)" : color}"/>
        <text class="ink" x="${x0 + w + 8}" y="${yy + 13}">${compact(r.amount)}</text></g>`;
    });
    el.innerHTML = `<div class="chart-wrap"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.aria || "bar chart")}">${b}</svg></div>`;
    bindTips(el);
    if (opts.onClick) $$("g[data-name]", el).forEach((g) => g.addEventListener("click", () => opts.onClick(g.dataset.name)));
  }

  /** Donut (part-to-whole): the biggest slices in fixed palette order, the rest folded into "Other"; share labels on
   *  slices wide enough to carry one, the total in the middle, and a legend list so identity never rests on colour. */
  function donut(el, rows, opts = {}) {
    rows = rows.filter((r) => r.amount > 0);
    if (!rows.length) { el.innerHTML = `<div class="empty">Nothing here for this period</div>`; return; }
    const total = rows.reduce((a, r) => a + r.amount, 0);
    const max = opts.slices || 6;
    let slices = rows.slice(0, max);
    const rest = rows.slice(max);
    if (rest.length) slices = slices.concat([{ name: "Other", amount: rest.reduce((a, r) => a + r.amount, 0), count: rest.reduce((a, r) => a + (r.count || 0), 0), other: rest.length }]);
    const S = 240, cx = 120, cy = 120, R = 108, r = 66;
    const pt = (ang, rad) => [cx + rad * Math.cos(ang), cy + rad * Math.sin(ang)];
    let a0 = -Math.PI / 2, paths = "", labels = "";
    slices.forEach((s, i) => {
      const share = s.amount / total, a1 = a0 + share * 2 * Math.PI;
      const fill = s.other ? "var(--muted)" : `var(--cat-${i + 1})`;
      const nm = opts.labelFn && !s.other ? opts.labelFn(s.name) : s.name;
      const tipHtml = `<b>${esc(nm)}</b><br>${money(s.amount)} · ${(share * 100).toFixed(1)}%${s.count ? `<br>${s.count} document${s.count === 1 ? "" : "s"}` : ""}${s.other ? `<br>${s.other} smaller categories` : ""}`;
      let d;
      if (share > 0.9999) {  // a single slice: two half rings (one arc cannot draw a full circle)
        const [x1, y1] = pt(a0, R), [x2, y2] = pt(a0 + Math.PI, R), [x3, y3] = pt(a0, r), [x4, y4] = pt(a0 + Math.PI, r);
        d = `M${x1},${y1} A${R},${R} 0 1 1 ${x2},${y2} A${R},${R} 0 1 1 ${x1},${y1} M${x3},${y3} A${r},${r} 0 1 0 ${x4},${y4} A${r},${r} 0 1 0 ${x3},${y3}`;
      } else {
        const large = share > 0.5 ? 1 : 0;
        const [x1, y1] = pt(a0, R), [x2, y2] = pt(a1, R), [x3, y3] = pt(a1, r), [x4, y4] = pt(a0, r);
        d = `M${x1},${y1} A${R},${R} 0 ${large} 1 ${x2},${y2} L${x3},${y3} A${r},${r} 0 ${large} 0 ${x4},${y4} Z`;
      }
      paths += `<g tabindex="0" data-tip="${esc(tipHtml)}" ${opts.onClick && !s.other ? `data-name="${esc(s.name)}" style="cursor:pointer"` : ""}><path class="mark" d="${d}" fill="${fill}" fill-rule="evenodd" stroke="var(--surface)" stroke-width="2"/></g>`;
      if (share >= 0.08) { const [lx, ly] = pt((a0 + a1) / 2, (R + r) / 2); labels += `<text class="slice ${i === 3 && !s.other ? "dark" : ""}" x="${lx}" y="${ly + 4}" text-anchor="middle">${Math.round(share * 100)}%</text>`; }
      a0 = a1;
    });
    const legend = slices.map((s, i) => `<li><i style="background:${s.other ? "var(--muted)" : `var(--cat-${i + 1})`}"></i><span class="name">${esc(opts.labelFn && !s.other ? opts.labelFn(s.name) : s.name)}</span><span class="pct">${(s.amount / total * 100).toFixed(0)}%</span><span class="amt">${money(s.amount, false)}</span></li>`).join("");
    el.innerHTML = `<div class="chart-wrap donut-wrap"><svg viewBox="0 0 ${S} ${S}" role="img" aria-label="${esc(opts.aria || "share chart")}">${paths}${labels}
      <text class="center" x="${cx}" y="${cy + 2}" text-anchor="middle">${esc(compact(total))}</text><text class="center-sub" x="${cx}" y="${cy + 18}" text-anchor="middle">${esc(opts.centerLabel || "total")}</text></svg><ul class="donut-legend">${legend}</ul></div>`;
    bindTips(el);
    if (opts.onClick) $$("g[data-name]", el).forEach((g) => g.addEventListener("click", () => opts.onClick(g.dataset.name)));
  }

  /** Several lines on one axis (same unit): 2px lines, ringed markers, direct end labels, one tooltip per month listing every series. */
  function multiLine(el, rows, series, opts = {}) {
    if (!rows.length) { el.innerHTML = `<div class="empty">No data for this period</div>`; return; }
    const W = 900, H = 260, padL = 56, padR = 96, padT = 14, padB = 30;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const vals = rows.flatMap((r) => series.map((s) => r[s.key] || 0));
    if (!vals.some((v) => v)) { el.innerHTML = `<div class="empty">No data for this period</div>`; return; }
    const maxV = niceMax(Math.max(...vals, 0)), minRaw = Math.min(0, ...vals);
    const minV = minRaw < 0 ? -niceMax(-minRaw) : 0;
    const y = (v) => padT + plotH * (1 - (v - minV) / (maxV - minV));
    const x = (i) => padL + (rows.length === 1 ? plotW / 2 : plotW * i / (rows.length - 1));
    let g = "";
    for (let i = 0; i <= 4; i++) { const v = minV + (maxV - minV) * i / 4; g += `<line class="gridline" x1="${padL}" x2="${W - padR}" y1="${y(v)}" y2="${y(v)}"/><text x="${padL - 6}" y="${y(v) + 4}" text-anchor="end">${compact(v)}</text>`; }
    const band = rows.length > 1 ? plotW / (rows.length - 1) : plotW;
    let hits = "";
    rows.forEach((r, i) => {
      const t = `<b>${esc(monthLabel(r.month))}</b><br>` + series.map((s) => `${esc(s.label)}: ${money(r[s.key] || 0)}`).join("<br>");
      hits += `<g tabindex="0" data-tip="${esc(t)}"><rect class="xhit" x="${x(i) - band / 2}" y="${padT}" width="${band}" height="${plotH}"/></g>`;
    });
    let lines = "", ends = "";
    const lastYs = [];
    series.forEach((s) => {
      const pts = rows.map((r, i) => `${x(i)},${y(r[s.key] || 0)}`);
      lines += `<path d="M${pts.join(" L")}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
      rows.forEach((r, i) => { lines += `<circle cx="${x(i)}" cy="${y(r[s.key] || 0)}" r="6" fill="var(--surface)"/><circle class="mark" cx="${x(i)}" cy="${y(r[s.key] || 0)}" r="4" fill="${s.color}"/>`; });
      const last = rows[rows.length - 1]; let ly = y(last[s.key] || 0) + 4;
      while (lastYs.some((v) => Math.abs(v - ly) < 13)) ly += 13;  // keep end labels from overlapping
      lastYs.push(ly);
      ends += `<text class="ink" x="${x(rows.length - 1) + 10}" y="${ly}" font-weight="600">${esc(s.label)} ${compact(last[s.key] || 0)}</text>`;
    });
    const every = rows.length > 12 ? 3 : rows.length > 6 ? 2 : 1;
    const xl = rows.map((r, i) => i % every === 0 ? `<text x="${x(i)}" y="${H - 8}" text-anchor="middle">${esc(monthLabel(r.month))}</text>` : "").join("");
    el.innerHTML = `<div class="chart-wrap"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.aria || "trend lines")}">${g}<line class="baseline" x1="${padL}" x2="${W - padR}" y1="${y(0)}" y2="${y(0)}"/>${hits}${lines}${ends}${xl}</svg>
      <div class="legend">${series.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.label)}</span>`).join("")}</div></div>`;
    bindTips(el);
  }

  /** The strip above the trend lines: the latest month with activity against the month before it. */
  function renderTrendStrip(el, monthly, periodTo) {
    const active = monthly.filter((m) => m.revenue || m.expenses);
    if (active.length < 2) { el.innerHTML = `<div class="muted small">Not enough months in this period for a month-on-month trend yet.</div>`; return; }
    const cur = active[active.length - 1], prev = active[active.length - 2];
    const partial = periodTo && cur.month === periodTo.slice(0, 7) && periodTo.slice(8, 10) !== "31";
    const stat = (label, key, goodWhenUp) => {
      const a = cur[key] || 0, b = prev[key] || 0;
      const change = b ? (a - b) / Math.abs(b) * 100 : null;
      const dir = change == null ? "" : change > 0.5 ? "up" : change < -0.5 ? "down" : "";
      const good = dir === "" ? "" : (dir === "up") === goodWhenUp ? "up" : "down";
      const arrow = dir === "up" ? "▲" : dir === "down" ? "▼" : "▶";
      return `<div class="trend-stat"><div class="label">${esc(label)} · ${esc(monthLabel(cur.month))}${partial ? " so far" : ""}</div><div class="value ${a < 0 ? "neg" : ""}">${money(a, false)}</div>
        <div class="delta ${good}">${change == null ? "no figure for the month before" : `${arrow} ${Math.abs(change).toFixed(0)}% vs ${esc(monthLabel(prev.month))} (${money(b, false)})`}</div></div>`;
    };
    el.innerHTML = stat("Revenue", "revenue", true) + stat("Costs", "expenses", false) + stat("Profit", "profit", true);
  }

  function tableHtml(cols, rows, opts = {}) {
    if (!rows.length) return `<div class="empty">${esc(opts.empty || "Nothing here for this period")}</div>`;
    const th = cols.map((c) => `<th class="${c.num ? "num" : ""}">${esc(c.label)}</th>`).join("");
    const body = rows.map((r) => `<tr ${opts.rowAttr ? opts.rowAttr(r) : ""}>${cols.map((c) => `<td class="${c.num ? "num" : ""}">${c.render ? c.render(r) : esc(r[c.key])}</td>`).join("")}</tr>`).join("");
    return `<table><thead><tr>${th}</tr></thead><tbody>${body}</tbody></table>`;
  }
  /** Click a column heading to sort the table by it (again for the other way); a totals row stays at the bottom. */
  function makeSortable(root) {
    $$("table", root).forEach((table) => {
      const ths = $$("thead th", table);
      ths.forEach((th, i) => {
        if (!th.textContent.trim()) return;
        th.classList.add("sortable"); th.title = "Sort by this column";
        th.addEventListener("click", () => {
          const dir = th.dataset.dir === "asc" ? "desc" : "asc";
          ths.forEach((x) => { delete x.dataset.dir; }); th.dataset.dir = dir;
          const tbody = $("tbody", table), rows = $$("tr", tbody);
          const total = rows.filter((r) => r.classList.contains("total-row")), data = rows.filter((r) => !r.classList.contains("total-row"));
          const val = (tr) => { const t = ((tr.children[i] || {}).innerText || "").trim(); if (!t || t === "—") return null; const n = Number(t.replace(/[€,%\s]/g, "")); return isNaN(n) ? t.toLowerCase() : n; };
          data.sort((a, b) => {
            const x = val(a), y = val(b);
            if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1;
            const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
            return dir === "asc" ? c : -c;
          });
          data.concat(total).forEach((r) => tbody.appendChild(r));
        });
      });
    });
  }

  /** Chart card with a chart/table toggle. renderChart(el) and tableRows() supplied by caller. */
  function chartCard(id, renderChart, tableCols, tableRows, renderPie) {
    const el = $(`#chart-${id}`);
    const mode = state.chartModes[id] || "chart";
    if (mode === "chart") renderChart(el);
    else if (mode === "pie" && renderPie) renderPie(el);
    else el.innerHTML = `<div class="table-scroll" style="max-height:320px">${tableHtml(tableCols, tableRows())}</div>`;
    const toggle = $(`.view-toggle[data-chart="${id}"]`);
    if (toggle) $$("button", toggle).forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  }
  $$(".view-toggle").forEach((t) => $$("button", t).forEach((b) => b.addEventListener("click", () => {
    state.chartModes[t.dataset.chart] = b.dataset.mode; renderAll();
  })));

  // ------------------------------------------------------------ tiles
  function tile({ label: l, value, sub, cls = "", color, pct, onClick }) {
    const bar = pct != null ? `<div class="bar"><i style="width:${Math.max(0, Math.min(100, pct))}%;background:${color || "var(--accent)"}"></i></div>` : "";
    const shown = typeof value === "number" ? money(value, false) : String(value ?? "");
    const size = shown.length > 12 ? "xlong" : shown.length > 9 ? "long" : "";  // the whole figure stays visible: a wider tile first, a smaller font after
    const exact = typeof value === "number" ? money(value, true) : shown;
    return `<div class="card tile ${cls} ${onClick ? "clickable" : ""} ${size ? "wide" : ""}" ${onClick ? `data-go="${onClick}"` : ""}><div class="label">${esc(l)}</div><div class="value ${value < 0 ? "neg" : ""} ${size}" title="${esc(exact)}">${typeof value === "number" ? shown : esc(shown)}</div>${sub ? `<div class="delta">${sub}</div>` : ""}${bar}</div>`;
  }

  function statusChip(s) { return s ? `<span class="status ${esc(s)}">${label(s)}</span>` : "—"; }
  function treatmentChip(t) {
    const cls = t === "revenue" || t === "payment" ? "in" : t === "expense" ? "out" : (t === "pipeline" || t === "commitment") ? "pipe" : "";
    return `<span class="chip ${cls}">${label(t)}</span>`;
  }
  const docLink = (d) => `<a href="#" data-doc="${d.id}">${esc(d.name)}</a>`;
  const previewBtn = (d) => `<button class="eye" data-preview="${d.id}" title="See the actual document">👁 Preview</button>`;
  const companyLink = (name) => name ? `<button class="link-btn" data-company="${esc(name)}">${esc(name)}</button>` : "—";
  function bindPreviews(root, list) { $$("[data-preview]", root).forEach((b) => b.addEventListener("click", (e) => { e.stopPropagation(); openPreview(+b.dataset.preview, list); })); }
  function bindCompanies(root) { $$("[data-company]", root).forEach((b) => b.addEventListener("click", (e) => { e.stopPropagation(); openCompany(b.dataset.company, $("#view-job").classList.contains("active") ? state.job : null); })); }

  // ------------------------------------------------------------ preview viewer (the actual file)
  const viewer = $("#viewerModal"), viewerBackdrop = $("#viewerBackdrop");
  function closeViewer() { viewer.classList.remove("open"); viewerBackdrop.classList.remove("open"); viewer.innerHTML = ""; }
  viewerBackdrop.addEventListener("click", closeViewer);
  /** What was read from the document, laid out next to the file. */
  const DOUBT = ["total_not_in_text", "vat_odd", "needs_review", "supplier_unknown", "figures_fixed", "total_guessed", "total_mismatch", "reread_rejected", "vat_missing_for_supplier", "net_from_supplier_rate", "figure_outlier", "figure_huge", "job_ambiguous", "total_tiny", "net_missing", "duplicate_file"];  // the reader's own confidence means nothing beside these
  /** Where the supplier template took each value from ("Job from Customer Reference: C270 …"). */
  function templateTrail(d) {
    let from = d.template_from;
    try { if (typeof from === "string") from = JSON.parse(from || "{}"); } catch (_) { from = {}; }
    const items = Object.entries(from || {});
    if (!items.length) return "";
    const names = { supplier: "Supplier", document_number: "Number", issue_date: "Date", type: "Type", net: "Net", vat: "VAT", total: "Total", figures: "Figures", category: "Category", job: "Job", client: "Client", review: "Review" };
    return `<ul class="muted small" style="margin:4px 0 0 16px;padding:0">${items.map(([k, v]) => `<li>${esc(names[k] || label(k))} from ${esc(String(v))}</li>`).join("")}</ul>`;
  }
  /** The sites an invoice was split over, as stored (a JSON string or a list). */
  function splitParts(d) {
    try { const p = typeof d.site_split === "string" ? JSON.parse(d.site_split || "[]") : d.site_split; return Array.isArray(p) ? p : []; } catch (_) { return []; }
  }
  function factsHtml(d) {
    const open = new Set(["unpaid", "partial", "overdue", "unknown"]);
    const outstanding = (d.doc_type === "sales_invoice" || d.doc_type === "supplier_invoice") && open.has(d.payment_status) ? Math.max((d.total || d.net_amount || 0) - (d.amount_paid || 0), 0) : null;
    const row = (l, v) => v == null || v === "" ? "" : `<dt>${l}</dt><dd>${v}</dd>`;
    if (d.status !== "done") return `<div class="note"><b>${label(d.status)}</b>${d.error ? ` — ${esc(d.error)}` : d.status === "pending" ? " — not read yet. Run a sync." : ""}${d.source !== "demo" && d.status !== "processing" ? `<br><br>Can you read it yourself? Use <b>Enter by hand</b> to type the figures in while looking at the file; they count in the dashboard immediately.` : ""}</div>`;
    const items = (d.line_items || []).length ? `<h4>Line items</h4>${tableHtml([
      { key: "description", label: "Description" }, { key: "quantity", label: "Qty", num: true, render: (r) => r.quantity ?? "" },
      { key: "unit_price", label: "Unit", num: true, render: (r) => r.unit_price != null ? money(r.unit_price) : "" },
      { key: "amount", label: "Amount", num: true, render: (r) => r.amount != null ? money(r.amount) : "" }], d.line_items)}` : "";
    return `
      <div class="facts-head">${treatmentChip(d.treatment)} <b>${esc(label(d.doc_type))}</b>${d.direction === "money_in" ? ' <span class="chip in">money in</span>' : d.direction === "money_out" ? ' <span class="chip out">money out</span>' : ""}</div>
      ${d.summary ? `<p class="facts-summary">${esc(d.summary)}</p>` : ""}
      <dl class="facts-grid">
        ${row(d.counterparty_role === "customer" ? "Customer" : d.counterparty_role === "supplier" ? "Supplier" : "Who", d.counterparty ? companyLink(d.counterparty) : null)}
        ${row("Number", esc(d.document_number))}
        ${row("Date", d.issue_date ? fmtDate(d.issue_date) : null)}
        ${row("Due", d.due_date ? fmtDate(d.due_date) : null)}
        ${row("Job / site", esc(d.project))}
        ${row("Split?", d.split_note && splitParts(d).length < 2 ? `<span class="muted">Not split by job: ${esc(d.split_note)}</span>` : null)}
        ${row("Template", d.template ? `<b>${esc(d.template)}</b>${templateTrail(d)}` : null)}
        ${row("Category", d.category ? esc(label(d.category)) : null)}
        ${row("Net (ex VAT)", d.subtotal != null ? money(d.subtotal) : null)}
        ${row("VAT", d.vat_amount != null ? money(d.vat_amount) : null)}
        ${row("Total", d.total != null ? `<b>${money(d.total)}</b>` : null)}
        ${full() ? row("Paid", d.payment_status && d.payment_status !== "not_applicable" ? statusChip(d.payment_status) + (d.amount_paid ? ` · ${money(d.amount_paid)} received` : "") : null) : ""}
        ${full() ? row("Outstanding", outstanding ? `<b class="neg">${money(outstanding)}</b>` : null) : ""}
        ${row("Confidence", d.confidence != null ? (DOUBT.some((f) => (d.flags || []).includes(f)) ? `<span class="neg">doubtful</span>` : `${(d.confidence * 100).toFixed(0)}%`) + ((d.flags || []).length ? " · " + d.flags.map((f) => `<span class="flag">${esc(label(f))}</span>`).join(" ") : "") : null)}
        ${row("File", `${esc(d.name)}<div class="muted small">${esc(d.source_name || "")}${d.folder ? " · " + esc(d.folder) : ""}</div>`)}
      </dl>
      ${items}
      ${d.overridden ? `<p class="muted small">Edited by hand — these values override what was read.</p>` : ""}`;
  }

  function fileFrame(d) {
    return `<iframe src="/api/documents/${d.id}/preview?embed=1" title="Preview of ${esc(d.name)}"></iframe>${d.source === "demo" ? `<div class="sample-tag">Sample rendering of demo data — real documents show the actual scan, photo or PDF</div>` : ""}`;
  }

  async function fullDoc(docOrId) {
    if (typeof docOrId === "object" && docOrId.line_items !== undefined && docOrId.raw !== undefined) return docOrId;
    return api(`/api/documents/${typeof docOrId === "object" ? docOrId.id : docOrId}`);
  }

  /** Preview window: the file on the left, what was read on the right, prev/next through `list`. */
  async function openPreview(docOrId, list) {
    const d = await fullDoc(docOrId);
    if (list) { state.viewerList = list; state.viewerIndex = list.findIndex((x) => x.id === d.id); }
    else if (!state.viewerList || !state.viewerList.some((x) => x.id === d.id)) { state.viewerList = [d]; state.viewerIndex = 0; }
    else state.viewerIndex = state.viewerList.findIndex((x) => x.id === d.id);
    const n = state.viewerList.length, i = state.viewerIndex;
    viewer.innerHTML = `
      <div class="modal-head">
        <div><h2>${esc(d.name)}</h2><div class="muted small">${esc(d.source_name || "")}${d.counterparty ? ` · ${esc(d.counterparty)}` : ""}${d.total != null ? ` · ${money(d.total)}` : ""}${n > 1 ? ` · ${i + 1} of ${n}` : ""}</div></div>
        <div class="actions" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          ${n > 1 ? `<button class="btn sm" id="viewerPrev" ${i <= 0 ? "disabled" : ""}>‹ Previous</button><button class="btn sm" id="viewerNext" ${i >= n - 1 ? "disabled" : ""}>Next ›</button>` : ""}
          <a class="btn sm" href="/api/documents/${d.id}/preview" target="_blank" rel="noopener">Open full size</a>
          ${d.web_link ? `<a class="btn sm" href="${esc(d.web_link)}" target="_blank" rel="noopener">${openWhere(d)}</a>` : ""}
          <button class="btn sm ${notRead(d) ? "primary" : ""}" id="viewerDetails">${notRead(d) ? "Enter by hand" : d.status === "split" ? "Details" : "Edit details"}</button>
          <button class="icon-btn" id="viewerClose" aria-label="Close">✕</button>
        </div>
      </div>
      <div class="modal-body split">
        <div class="pane-file">${fileFrame(d)}</div>
        <div class="facts">${factsHtml(d)}</div>
      </div>`;
    $("#viewerClose").addEventListener("click", closeViewer);
    $("#viewerDetails").addEventListener("click", () => { closeViewer(); openDoc(d.id); });
    const pv = $("#viewerPrev"), nx = $("#viewerNext");
    if (pv) pv.addEventListener("click", () => openPreview(state.viewerList[i - 1]));
    if (nx) nx.addEventListener("click", () => openPreview(state.viewerList[i + 1]));
    bindCompanies(viewer);
    viewer.classList.add("open"); viewerBackdrop.classList.add("open");
  }
  document.addEventListener("keydown", (e) => {
    if (!viewer.classList.contains("open")) return;
    if (e.key === "ArrowLeft" && $("#viewerPrev") && !$("#viewerPrev").disabled) $("#viewerPrev").click();
    if (e.key === "ArrowRight" && $("#viewerNext") && !$("#viewerNext").disabled) $("#viewerNext").click();
  });

  // ------------------------------------------------------------ company view
  const companyModal = $("#companyModal"), companyBackdrop = $("#companyBackdrop");
  function closeCompany() { companyModal.classList.remove("open"); companyBackdrop.classList.remove("open"); }
  companyBackdrop.addEventListener("click", closeCompany);
  /** Company window: all-time totals computed client-side from that counterparty's documents, a document
   *  list on the left and the selected document's file + facts on the right. */
  async function openCompany(name, job = null, all = false) {
    const everything = await api(`/api/documents?counterparty=${encodeURIComponent(name)}&limit=5000`);
    const onJob = job ? everything.filter((d) => d.project === job) : everything;
    const docs = all || !job ? everything : onJob;  // from a project's page: that project's documents, the rest a click away
    const done = docs.filter((d) => d.status === "done");
    const open = new Set(["unpaid", "partial", "overdue", "unknown"]);
    const sum = (f) => done.reduce((a, d) => a + (f(d) || 0), 0);
    const revenue = sum((d) => d.treatment === "revenue" ? d.net_amount * d.sign : 0);
    const expenses = sum((d) => d.treatment === "expense" ? d.net_amount * d.sign : 0);
    const gross = sum((d) => (d.treatment === "revenue" || d.treatment === "expense") ? (d.total || 0) * d.sign : 0);
    const outstanding = sum((d) => (d.doc_type === "sales_invoice" || d.doc_type === "supplier_invoice") && open.has(d.payment_status) && d.payment_status !== "paid" ? Math.max((d.total || d.net_amount || 0) - (d.amount_paid || 0), 0) : 0);
    const pipeline = sum((d) => (d.treatment === "pipeline" || d.treatment === "commitment") ? d.net_amount * d.sign : 0);
    const roles = {}; done.forEach((d) => { roles[d.counterparty_role || "other"] = (roles[d.counterparty_role || "other"] || 0) + 1; });
    const role = Object.keys(roles).sort((a, b) => roles[b] - roles[a])[0] || "other";
    const dates = done.map((d) => d.issue_date).filter(Boolean).sort();
    const isCustomer = revenue >= expenses;
    const stat = (l, v, cls = "") => `<div class="stat"><div class="label">${l}</div><div class="value ${cls}">${typeof v === "number" ? money(v, false) : v}</div></div>`;
    const typeCounts = {}; docs.forEach((d) => { if (d.doc_type) typeCounts[d.doc_type] = (typeCounts[d.doc_type] || 0) + 1; });
    const mix = Object.entries(typeCounts).sort((a, b) => b[1] - a[1]).map(([t, c]) => `${c} ${label(t).toLowerCase()}${c > 1 ? "s" : ""}`).join(", ");
    companyModal.innerHTML = `
      <div class="modal-head">
        <div><h2>${esc(name)}${job && !all ? ` <span class="muted" style="font-weight:normal">on ${esc(jobLabel(job))}</span>` : ""}</h2><div class="muted small">${job && !all ? `${onJob.length} document${onJob.length === 1 ? "" : "s"} on this project · <button class="link-btn" id="companyAll">show all ${everything.length} with this supplier, every job</button>` : `${esc(label(role))} · ${docs.length} document${docs.length === 1 ? "" : "s"}${mix ? ` (${esc(mix)})` : ""}`}${dates.length ? ` · ${fmtDate(dates[0])} to ${fmtDate(dates[dates.length - 1])}` : ""} · all time</div></div>
        <button class="icon-btn" id="companyClose" aria-label="Close">✕</button>
      </div>
      <div class="modal-body">
        <div class="stats">
          ${isCustomer ? stat("Invoiced to them (net)", revenue) : stat("Spent with them (net)", expenses)}
          ${full() ? stat("Gross incl. VAT", gross) : ""}
          ${full() ? stat(isCustomer ? "They still owe" : "We still owe", outstanding, outstanding ? "neg" : "") : ""}
          ${pipeline ? stat(isCustomer ? "Quoted, not yet invoiced" : "On order, not yet billed", pipeline) : ""}
          ${isCustomer && expenses ? stat("Also spent with them", expenses) : !isCustomer && revenue ? stat("Also invoiced to them", revenue) : ""}
        </div>
        <div class="split company-split">
          <div class="table-scroll doc-list">${tableHtml([
            { key: "issue_date", label: "Date", render: (r) => fmtDate(r.issue_date) },
            { key: "doc_type", label: "Type", render: (r) => r.status === "done" ? esc(label(r.doc_type)) : `<span class="chip">${esc(label(r.status))}</span>` },
            { key: "document_number", label: "Number", render: (r) => esc(r.document_number || "") },
            ...(full() ? [{ key: "payment_status", label: "Paid?", render: (r) => r.payment_status && r.payment_status !== "not_applicable" ? statusChip(r.payment_status) : "" },
                          { key: "total", label: "Total", num: true, render: (r) => r.total != null ? money(r.total) : "" }]
                       : [{ key: "net_amount", label: "Net", num: true, render: (r) => r.net_amount != null ? money(r.net_amount) : "" }]),
          ], docs, { empty: "No documents", rowAttr: (r) => `class="row-link" data-sel="${r.id}"` })}</div>
          <div class="pane" id="companyPane"><div class="empty">Select a document to see it</div></div>
        </div>
      </div>`;
    $("#companyClose").addEventListener("click", closeCompany);
    const allBtn = $("#companyAll");
    if (allBtn) allBtn.addEventListener("click", () => openCompany(name, job, true));
    const select = async (id) => {
      $$("#companyModal tr[data-sel]").forEach((tr) => tr.classList.toggle("selected", +tr.dataset.sel === id));
      const d = await fullDoc(id);
      $("#companyPane").innerHTML = `
        <div class="pane-file">${fileFrame(d)}</div>
        <div class="pane-actions"><a class="btn sm" href="/api/documents/${d.id}/preview" target="_blank" rel="noopener">Open full size</a>${d.web_link ? ` <a class="btn sm" href="${esc(d.web_link)}" target="_blank" rel="noopener">${openWhere(d)}</a>` : ""} <button class="btn sm" id="paneBig">Large preview</button> <button class="btn sm" id="paneEdit">Edit details</button></div>
        <div class="facts">${factsHtml(d)}</div>`;
      $("#paneBig").addEventListener("click", () => openPreview(d, docs));
      $("#paneEdit").addEventListener("click", () => openDoc(d.id));
      bindCompanies($("#companyPane"));
    };
    $$("#companyModal tr[data-sel]").forEach((tr) => tr.addEventListener("click", () => select(+tr.dataset.sel)));
    companyModal.classList.add("open"); companyBackdrop.classList.add("open");
    if (docs.length) select(docs[0].id);
  }

  // ------------------------------------------------------------ companies directory
  let companiesCache = null;
  async function loadCompanies() {
    companiesCache = await api(`/api/companies?${vatQuery(new URLSearchParams())}`);
    renderCompanies();
  }
  function renderCompanies() {
    const q = $("#companySearch").value.trim().toLowerCase(), role = $("#companyRole").value;
    const rows = (companiesCache || []).filter((c) => (!q || c.name.toLowerCase().includes(q)) && (!role || c.role === role));
    $("#companyCount").textContent = `${rows.length} compan${rows.length === 1 ? "y" : "ies"}`;
    $("#companyTable").innerHTML = tableHtml([
      { key: "name", label: "Company", render: (r) => companyLink(r.name) },
      { key: "role", label: "Role", render: (r) => esc(label(r.role)) },
      { key: "docs", label: "Docs", num: true },
      { key: "revenue", label: "Invoiced to them", num: true, render: (r) => r.revenue ? money(r.revenue) : "" },
      { key: "expenses", label: "Spent with them", num: true, render: (r) => r.expenses ? money(r.expenses) : "" },
      { key: "outstanding", label: "Outstanding", num: true, render: (r) => r.outstanding ? `<b class="neg">${money(r.outstanding)}</b>` : "" },
      { key: "pipeline", label: "Quoted / on order", num: true, render: (r) => r.pipeline ? money(r.pipeline) : "" },
      { key: "last_date", label: "Last document", render: (r) => fmtDate(r.last_date) },
    ], rows, { empty: "No companies yet" });
    bindCompanies($("#companyTable"));
  }
  $("#companySearch").addEventListener("input", renderCompanies);
  $("#companyRole").addEventListener("change", renderCompanies);

  // ------------------------------------------------------------ render views
  /** Re-draw every tab from state.summary (the /api/summary payload for the selected period). */
  function renderAll() {
    const s = state.summary; if (!s) return;
    const t = s.totals;
    $("#periodNote").textContent = `${t.documents} documents in period` + (t.undated_docs ? ` · ${t.undated_docs} without a date (placed by file date)` : "");

    // ---- Overview tiles
    const margin = t.margin_pct != null ? `${t.margin_pct.toFixed(1)}% margin` : "";
    $("#tiles").innerHTML = [
      tile({ label: "Gross profit (revenue − costs)", value: t.profit, sub: margin, cls: "hero" }),
      tile({ label: `Revenue (${vatWord()})`, value: t.revenue, sub: `${t.revenue_docs} sales documents · ${state.vat === "incl" ? `net ${money(t.revenue_net, false)}` : `gross ${money(t.revenue_gross, false)}`}`, onClick: "money-in" }),
      tile({ label: `Costs (${vatWord()})`, value: t.expenses, sub: `${t.expense_docs} cost documents · ${state.vat === "incl" ? `net ${money(t.expenses_net, false)}` : `gross ${money(t.expenses_gross, false)}`}`, onClick: "money-out" }),
      ...(full() ? [
        tile({ label: "Owed to us (unpaid invoices)", value: t.receivables, sub: `${t.receivables_count} invoices · <span class="${t.overdue_receivables ? "neg" : ""}">${money(t.overdue_receivables, false)} overdue</span>`, onClick: "money-in" }),
        tile({ label: "We owe (unpaid bills)", value: t.payables, sub: `${t.payables_count} bills · <span class="${t.overdue_payables ? "neg" : ""}">${money(t.overdue_payables, false)} overdue</span>`, onClick: "money-out" }),
        tile({ label: "VAT position", value: t.vat_position, sub: `charged ${money(t.vat_on_sales, false)} · paid ${money(t.vat_on_purchases, false)}` }),
        tile({ label: "Pipeline (quotes & proformas)", value: t.pipeline, sub: `${t.pipeline_count} documents`, onClick: "money-in" }),
      ] : [tile({ label: "Jobs with costs", value: String(s.projects.filter((p) => p.expenses).length), sub: `${s.projects.length} jobs in the period`, onClick: "projects" })]),
    ].join("");
    $$("#tiles [data-go]").forEach((el) => el.addEventListener("click", () => showView(el.dataset.go)));

    const series = [{ key: "revenue", label: "Revenue", color: "var(--revenue)" }, { key: "expenses", label: "Costs", color: "var(--expense)" }];
    const monthCols = [
      { key: "month", label: "Month", render: (r) => esc(monthLabel(r.month)) },
      { key: "revenue", label: "Revenue", num: true, render: (r) => money(r.revenue) },
      { key: "expenses", label: "Costs", num: true, render: (r) => money(r.expenses) },
      { key: "profit", label: "Profit", num: true, render: (r) => `<span class="${r.profit < 0 ? "neg" : ""}">${money(r.profit)}</span>` },
      { key: "cumulative_profit", label: "Cumulative", num: true, render: (r) => money(r.cumulative_profit) },
    ];
    chartCard("monthly", (el) => groupedColumns(el, s.monthly, series, { aria: "Revenue and costs by month", extra: (r) => `Profit: ${money(r.profit)}` }), monthCols, () => s.monthly);
    chartCard("cumulative", (el) => lineChart(el, s.monthly, "cumulative_profit", "var(--profit)", { label: "Cumulative profit", aria: "Cumulative profit" }), monthCols, () => s.monthly);
    renderTrendStrip($("#trend-strip"), s.monthly, s.period.to);
    const trendSeries = [{ key: "revenue", label: "Revenue", color: "var(--cat-1)" }, { key: "expenses", label: "Costs", color: "var(--cat-2)" }, { key: "profit", label: "Profit", color: "var(--cat-3)" }];
    chartCard("trend", (el) => multiLine(el, s.monthly, trendSeries, { aria: "Revenue, costs and profit by month" }), monthCols, () => s.monthly);
    const catCols = [{ key: "name", label: "Category", render: (r) => esc(label(r.name)) }, { key: "count", label: "Docs", num: true }, { key: "amount", label: "Amount", num: true, render: (r) => money(r.amount) }];
    chartCard("expcat", (el) => hbars(el, s.expenses_by_category, "var(--expense)", { labelFn: label, aria: "Costs by category" }), catCols, () => s.expenses_by_category,
      (el) => donut(el, s.expenses_by_category, { labelFn: label, aria: "Share of costs by category", centerLabel: "costs" }));

    // ---- Attention
    const att = s.attention;
    const overdueR = s.open_receivables.filter((d) => d.due_date && d.due_date < s.period.today);
    const overdueP = s.open_payables.filter((d) => d.due_date && d.due_date < s.period.today);
    const items = [];
    if (overdueR.length) items.push(`<li><b class="neg">${overdueR.length} overdue customer invoice${overdueR.length > 1 ? "s" : ""}</b> worth ${money(t.overdue_receivables, false)} — ${overdueR.slice(0, 3).map((d) => `${esc(d.counterparty || d.name)} (${money(d.outstanding, false)})`).join(", ")}${overdueR.length > 3 ? "…" : ""}</li>`);
    if (overdueP.length) items.push(`<li><b class="neg">${overdueP.length} overdue supplier bill${overdueP.length > 1 ? "s" : ""}</b> worth ${money(t.overdue_payables, false)} — ${overdueP.slice(0, 3).map((d) => `${esc(d.counterparty || d.name)} (${money(d.outstanding, false)})`).join(", ")}${overdueP.length > 3 ? "…" : ""}</li>`);
    if (att.outliers && att.outliers.length) items.push(`<li><b class="neg">${att.outliers.length} document${att.outliers.length > 1 ? "s" : ""} with unusually large amounts</b> (over ${money(att.outlier_threshold, false)} — far above the rest of this period). A statement balance or a reference number may have been read as a total; open and correct them: ${att.outliers.slice(0, 5).map((d) => `${docLink(d)} (${money(d.total, false)})`).join(", ")}${att.outliers.length > 5 ? "…" : ""}</li>`);
    if (att.other_currencies.length) items.push(`<li>Documents in other currencies (${att.other_currencies.join(", ")}) are added without conversion.</li>`);
    if (att.low_confidence.length) items.push(`<li>${att.low_confidence.length} document${att.low_confidence.length > 1 ? "s" : ""} read with low confidence — worth a quick check: ${att.low_confidence.slice(0, 3).map(docLink).join(", ")}${att.low_confidence.length > 3 ? "…" : ""}</li>`);
    if (att.flagged.length) items.push(`<li>${att.flagged.length} document${att.flagged.length > 1 ? "s" : ""} flagged by the reader (poor scans, mismatched totals, etc.).</li>`);
    const counts = state.config.counts || {};
    if (counts.error) items.push(`<li class="neg">${counts.error} file${counts.error > 1 ? "s" : ""} failed to process — see Documents › Error.</li>`);
    if (counts.pending) items.push(`<li>${counts.pending} file${counts.pending > 1 ? "s" : ""} still pending — run a sync.</li>`);
    $("#attention").innerHTML = items.length ? `<ul style="margin:0;padding-left:18px;line-height:1.7">${items.join("")}</ul>` : `<div class="empty">Nothing needs attention</div>`;
    bindDocLinks($("#attention"));

    // ---- Doc mix
    $("#docmix").innerHTML = tableHtml([
      { key: "doc_type", label: "Type", render: (r) => esc(label(r.doc_type)) },
      { key: "count", label: "Count", num: true },
      { key: "total", label: "Gross total", num: true, render: (r) => r.total ? money(r.total, false) : "—" },
    ], s.by_doc_type, { rowAttr: (r) => `class="row-link" data-filter-type="${esc(r.doc_type)}"` });
    $$("#docmix [data-filter-type]").forEach((tr) => tr.addEventListener("click", () => { $("#docType").value = tr.dataset.filterType; showView("documents"); loadDocs(); }));

    // ---- Money in
    $("#tiles-in").innerHTML = [
      tile({ label: `Revenue (${vatWord()})`, value: t.revenue, sub: `${t.revenue_docs} documents`, cls: "hero" }),
      state.vat === "incl" ? tile({ label: "Revenue net of VAT", value: t.revenue_net, sub: `VAT charged ${money(t.vat_on_sales, false)}` })
                           : tile({ label: "Revenue incl. VAT", value: t.revenue_gross, sub: `VAT charged ${money(t.vat_on_sales, false)}` }),
      tile({ label: "Owed to us", value: t.receivables, sub: `${t.receivables_count} unpaid invoices` }),
      tile({ label: "Overdue", value: t.overdue_receivables, sub: `${t.overdue_receivables_count} invoices past due date`, color: "var(--critical)", pct: t.receivables ? t.overdue_receivables / t.receivables * 100 : 0 }),
      tile({ label: "Pipeline", value: t.pipeline, sub: `${t.pipeline_count} quotes / proformas` }),
      tile({ label: "Payments recorded", value: t.payments_recorded, sub: `${t.payments_count} receipts / remittances` }),
    ].join("");
    const cpCols = [{ key: "name", label: "Name" }, { key: "count", label: "Docs", num: true }, { key: "amount", label: "Amount", num: true, render: (r) => money(r.amount) }];
    const goDocsFor = (name) => openCompany(name);
    chartCard("customers", (el) => hbars(el, s.top_customers, "var(--revenue)", { aria: "Revenue by customer", onClick: goDocsFor }), cpCols, () => s.top_customers,
      (el) => donut(el, s.top_customers, { aria: "Share of revenue by customer", centerLabel: "revenue", onClick: goDocsFor }));
    chartCard("revcat", (el) => hbars(el, s.revenue_by_category, "var(--revenue)", { labelFn: label, aria: "Revenue by category" }), catCols, () => s.revenue_by_category,
      (el) => donut(el, s.revenue_by_category, { labelFn: label, aria: "Share of revenue by type of work", centerLabel: "revenue" }));
    const openCols = [
      { key: "counterparty", label: "Who", render: (r) => companyLink(r.counterparty) },
      { key: "document_number", label: "Number", render: (r) => esc(r.document_number || "—") },
      { key: "name", label: "File", render: (r) => `${docLink(r)} ${previewBtn(r)}` },
      { key: "issue_date", label: "Issued", render: (r) => fmtDate(r.issue_date) },
      { key: "due_date", label: "Due", render: (r) => `<span class="${r.due_date && r.due_date < s.period.today ? "neg" : ""}">${fmtDate(r.due_date)}</span>` },
      { key: "payment_status", label: "Status", render: (r) => statusChip(r.payment_status) },
      { key: "total", label: "Total", num: true, render: (r) => money(r.total) },
      { key: "outstanding", label: "Outstanding", num: true, render: (r) => `<b>${money(r.outstanding)}</b>` },
    ];
    $("#receivables").innerHTML = `<div class="table-scroll">${tableHtml(openCols, s.open_receivables, { empty: "No unpaid sales invoices in this period" })}</div>`;
    bindDocLinks($("#receivables")); bindPreviews($("#receivables"), s.open_receivables); bindCompanies($("#receivables"));
    $("#pipeline").innerHTML = `<div class="table-scroll">${tableHtml([
      { key: "counterparty", label: "Customer", render: (r) => companyLink(r.counterparty) },
      { key: "doc_type", label: "Type", render: (r) => esc(label(r.doc_type)) },
      { key: "name", label: "File", render: (r) => `${docLink(r)} ${previewBtn(r)}` },
      { key: "project", label: "Job", render: (r) => esc(r.project || "—") },
      { key: "issue_date", label: "Date", render: (r) => fmtDate(r.issue_date) },
      { key: "total", label: "Value", num: true, render: (r) => money(r.total) },
    ], s.pipeline_docs, { empty: "No quotes or proformas in this period" })}</div>`;
    bindDocLinks($("#pipeline")); bindPreviews($("#pipeline"), s.pipeline_docs); bindCompanies($("#pipeline"));

    // ---- Money out
    $("#tiles-out").innerHTML = [
      tile({ label: `Costs (${vatWord()})`, value: t.expenses, sub: `${t.expense_docs} documents`, cls: "hero" }),
      state.vat === "incl" ? tile({ label: "Costs net of VAT", value: t.expenses_net, sub: `VAT paid ${money(t.vat_on_purchases, false)}` })
                           : tile({ label: "Costs incl. VAT", value: t.expenses_gross, sub: `VAT paid ${money(t.vat_on_purchases, false)}` }),
      ...(full() ? [
        tile({ label: "We owe", value: t.payables, sub: `${t.payables_count} unpaid bills` }),
        tile({ label: "Overdue", value: t.overdue_payables, sub: `${t.overdue_payables_count} bills past due date`, color: "var(--critical)", pct: t.payables ? t.overdue_payables / t.payables * 100 : 0 }),
        tile({ label: "Committed (purchase orders)", value: t.commitments, sub: `${t.commitments_count} POs not yet billed` }),
      ] : []),
    ].join("");
    chartCard("suppliers", (el) => hbars(el, s.top_suppliers, "var(--expense)", { aria: "Spend by supplier", onClick: goDocsFor }), cpCols, () => s.top_suppliers,
      (el) => donut(el, s.top_suppliers, { aria: "Share of spend by supplier", centerLabel: "spend", onClick: goDocsFor }));
    chartCard("expcat2", (el) => hbars(el, s.expenses_by_category, "var(--expense)", { labelFn: label, aria: "Spend by category", limit: 20 }), catCols, () => s.expenses_by_category,
      (el) => donut(el, s.expenses_by_category, { labelFn: label, aria: "Share of spend by category", centerLabel: "spend" }));
    $("#payables").innerHTML = `<div class="table-scroll">${tableHtml(openCols, s.open_payables, { empty: "No unpaid supplier bills in this period" })}</div>`;
    bindDocLinks($("#payables")); bindPreviews($("#payables"), s.open_payables); bindCompanies($("#payables"));

    // ---- Projects
    const marginCell = (r) => {
      if (r.margin == null) return "—";
      const real = `<b class="${r.margin < 0 ? "neg" : ""}">${r.margin.toFixed(1)}%</b>`;
      if (r.quoted_margin == null) return real;
      const gap = r.margin - r.quoted_margin;
      return `${real} <span class="small ${gap < 0 ? "neg" : "muted"}" title="quoted ${r.quoted_margin}%">${gap >= 0 ? "+" : ""}${gap.toFixed(1)} vs quoted</span>`;
    };
    $("#projects").innerHTML = `<div class="table-scroll">${tableHtml([
      { key: "name", label: "Job / site" },
      { key: "client", label: "Client", render: (r) => esc(r.client || "") },
      { key: "contract", label: "Contract", num: true, render: (r) => r.contract ? money(r.contract) : "—" },
      { key: "variations", label: "Variations", num: true, render: (r) => r.variations ? money(r.variations) : "—" },
      { key: "wih", label: "Work in hand", num: true, render: (r) => r.wih ? money(r.wih) : "—" },
      { key: "quoted_margin", label: "Quoted margin", num: true, render: (r) => r.quoted_margin == null ? "—" : `${r.quoted_margin}%` },
      { key: "revenue", label: "Revenue", num: true, render: (r) => money(r.revenue) },
      { key: "materials", label: "Materials", num: true, render: (r) => r.materials ? money(r.materials) : "—" },
      { key: "labour", label: "Labour", num: true, render: (r) => r.labour ? money(r.labour) : "—" },
      { key: "other_costs", label: "Other costs", num: true, render: (r) => r.other_costs ? money(r.other_costs) : "—" },
      { key: "profit", label: "Gross profit", num: true, render: (r) => `<b class="${r.profit < 0 ? "neg" : ""}">${money(r.profit)}</b>` },
      { key: "margin", label: "Margin", num: true, render: marginCell },
      { key: "docs", label: "Docs", num: true },
    ], s.projects, { rowAttr: (r) => `class="row-link" data-project="${esc(r.name)}"`, empty: state.config && state.config.sources && state.config.sources.length ? "No jobs in this period — try All time, or run Sync now" : "No sources connected yet — Admin → Sources" })}</div>
    <p class="muted small" style="margin:10px 0 0">All figures ${vatWord()} (the switch in the header changes that). Revenue, contract and quoted margin come from the turnover workbook. A cost lands on a job when the supplier document carries the job number (C274) in its text, file name or folder; materials bought without a job reference show under “(no project stated)”. Materials = materials categories, labour = subcontractors and wages, other = hire, scaffolding, waste, fuel and the rest.</p>`;
    $$("#projects [data-project]").forEach((tr) => tr.addEventListener("click", () => openJob(tr.dataset.project)));
  }

  // ------------------------------------------------------------ the project tree: clients → projects → invoices
  const thisMonth = () => new Date().toISOString().slice(0, 7);
  const GROUPS = { revenue: "Turnover", invoice: "Invoice", record: "Workbook row", document: "Document", unread: "Not read yet", materials: "Materials", labour: "Labour", other_costs: "Other costs", quotes: "Quotes" };
  const progressOf = (turned, budget) => budget ? Math.min(100, Math.max(0, turned / budget * 100)) : null;
  const progressCell = (turned, budget) => {
    const p = progressOf(turned, budget);
    return p == null ? "—" : `<div class="progress" title="${money(turned)} of ${money(budget)} turned over so far"><i style="width:${p.toFixed(0)}%"></i><span>${p.toFixed(0)}%</span></div>`;
  };
  const periodLabel = () => state.year ? String(state.year) : state.range.from || state.range.to ? `${state.range.from ? fmtDate(state.range.from) : "…"} – ${state.range.to ? fmtDate(state.range.to) : "…"}` : "all time";
  const NO_CLIENT = "(no client)", NO_PROJECT = "(no project stated)";
  const companyName = () => (state.config && state.config.company) || "The company";
  const clientLabel = (name) => name === NO_CLIENT ? `${companyName()} — costs not on a job` : name;
  const jobLabel = (name) => name === NO_PROJECT ? "Not on a job" : name;
  // The project tracker as Cormac wants it: each job on its own with the costs on it (materials, labour, other) and
  // the invoices behind them — no turnover, budget or progress; those stay behind the full dashboard switch.
  const COST_GROUPS = ["materials", "labour", "other_costs"];
  const costDoc = (d) => COST_GROUPS.includes(d.group) || d.group === "document" || d.group === "unread";
  /** A client's track record from its projects' own figures (each project judged on its own, nothing pooled):
   *  how many are within or over the budgeted cost, and the plain average of their margins so far. */
  /** A client's track record from its projects' own figures: the projects with invoices judged against the budget's
   *  share for the work done, and the forecast margin weighted by contract value (a simple mean of percentages
   *  would let a small job count as much as a large one). */
  const trackRecord = (c) => {
    const budgeted = c.jobs.filter((pj) => pj.budget_cost != null && pj.paid_out_to_date > 0);  // a job with no invoice yet is neither within nor over
    const over = budgeted.filter((pj) => pj.over_budget).length;
    const noInvoices = c.jobs.filter((pj) => !pj.paid_out_to_date).length;
    const fc = c.jobs.filter((pj) => pj.forecast_margin_pct != null && pj.contract_full && (pj.docs_to_date || 0) >= 3);  // fewer than three invoices say nothing yet
    const w = fc.reduce((a, pj) => a + pj.contract_full, 0);
    const avg = w ? fc.reduce((a, pj) => a + pj.forecast_margin_pct * pj.contract_full, 0) / w : null;
    const quoted = c.jobs.filter((pj) => pj.quoted_margin != null && pj.contract_full);
    const wq = quoted.reduce((a, pj) => a + pj.contract_full, 0);
    const avgQuoted = wq ? quoted.reduce((a, pj) => a + pj.quoted_margin * pj.contract_full, 0) / wq : null;
    return { budgeted: budgeted.length, within: budgeted.length - over, over, noInvoices, avg, avgQuoted, forecasts: fc.length };
  };
  const trackLine = (c) => {
    const t = trackRecord(c);
    if (!t.budgeted && t.avg == null) return "";
    return `${t.budgeted ? `${t.within} of ${t.budgeted} project${t.budgeted === 1 ? "" : "s"} with invoices within the budget's share for the work done${t.over ? `, <span class="neg">${t.over} over</span>` : ""}${t.noInvoices ? ` (${t.noInvoices} with no invoice yet)` : ""}` : ""}${t.avg != null ? `${t.budgeted ? " · " : ""}forecast margin ${t.avg.toFixed(1)}% weighted by contract over ${t.forecasts} project${t.forecasts === 1 ? "" : "s"}${t.avgQuoted != null ? ` (budgeted ${t.avgQuoted.toFixed(1)}%)` : ""}` : ""}`;
  };
  const COST_CLIENT_COLS = [
    { key: "name", label: "Client" },
    { key: "jobs", label: "Projects", num: true, render: (c) => String(c.jobs.length) },
    { key: "docs", label: "Supplier invoices (period)", num: true },
    { key: "suppliers", label: "Suppliers (period)", num: true, render: (c) => String(c.suppliers || 0) },
    { key: "docs_to_date", label: "Invoices to date (all time)", num: true, render: (c) => `<span title="Supplier invoices on this client's projects whatever their year — what the budget columns judge">${c.docs_to_date || 0}</span>` },
    { key: "unread_count", label: "Not read yet", num: true, render: (c) => c.unread_count ? `<span class="neg" title="Files whose name or folder names one of this client's projects that the reader has not read (error, skipped, waiting): invoices still to come">${c.unread_count}</span>` : "" },
    { key: "within", label: "Within budget (all time)", num: true, render: (c) => { const t = trackRecord(c); return t.budgeted ? `<span title="Projects with invoices whose supplier costs are within the budget's share for the work done${t.noInvoices ? `; ${t.noInvoices} project${t.noInvoices === 1 ? " has" : "s have"} no invoice yet and ${t.noInvoices === 1 ? "is" : "are"} not counted` : ""}">${t.within} of ${t.budgeted}</span>` : ""; } },
    { key: "over", label: "Over budget", num: true, render: (c) => { const t = trackRecord(c); return t.over ? `<span class="neg">${t.over}</span>` : t.budgeted ? "0" : ""; } },
    { key: "margin", label: "Forecast margin (weighted)", num: true, render: (c) => { const t = trackRecord(c); return t.avg == null ? "" : `<span class="${t.avgQuoted != null && t.avg < t.avgQuoted ? "neg" : ""}" title="The projects' forecast margins (contract less the cost forecast at completion) weighted by contract value${t.avgQuoted != null ? `; the sheet budgeted ${t.avgQuoted.toFixed(1)}% weighted the same way` : ""}">${t.avg.toFixed(1)}%</span>`; } },
  ];
  const costProjectCols = () => [
    { key: "job_no", label: "Job", render: (pj) => esc(pj.job_no || "") },
    { key: "name", label: "Description", render: (pj) => `<a href="#" data-job="${esc(pj.name)}">${esc(jobLabel(pj.name))}</a>` },
    { key: "docs", label: "Supplier invoices", num: true },
    { key: "unread_count", label: "Not read yet", num: true, render: (pj) => pj.unread_count ? `<span class="neg" title="Files naming this project that the reader has not read (error, skipped, waiting): listed on the project's page">${pj.unread_count}</span>` : "" },
    { key: "suppliers", label: "Suppliers", num: true, render: (pj) => pj.suppliers && pj.suppliers.length ? `<span title="${esc(pj.suppliers.join(", "))}">${pj.suppliers.length}</span>` : "0" },
    { key: "materials", label: "Materials", num: true, render: (pj) => pj.materials ? money(pj.materials, false) : "" },
    { key: "labour", label: "Labour", num: true, render: (pj) => pj.labour ? money(pj.labour, false) : "" },
    { key: "other_costs", label: "Other", num: true, render: (pj) => pj.other_costs ? money(pj.other_costs, false) : "" },
    { key: "expenses", label: "Supplier costs (billed)", num: true, render: (pj) => `<b title="${money(pj.expenses)}">${money(pj.expenses, false)}</b>${pj.paid_out_to_date != null && Math.abs(pj.paid_out_to_date - pj.expenses) > 0.5 ? `<div class="small"><a href="#" data-job-all="${esc(pj.name)}" title="Every supplier invoice on this project whatever its year — the budget columns work from this. Click to see them all, one by one.">${money(pj.paid_out_to_date, false)} to date</a></div>` : pj.paid_out_to_date ? `<div class="small"><a href="#" data-job-all="${esc(pj.name)}" title="All of this project's invoices, one by one">all time</a></div>` : ""}${pj.contract_full && pj.paid_out_to_date > pj.contract_full ? `<div class="neg small" title="The invoices on this project add up to more than its whole contract: a loss on the job, or an invoice linked to the wrong job — open the list and check.">more than the contract (${money(pj.contract_full, false)})</div>` : ""}` },
    { key: "budget_cost", label: "Budgeted cost", num: true, render: (pj) => pj.budget_cost != null ? `<span title="Total × (1 − Budget Margin): the whole job's contract as the sheet first stated it (not a later year's carry-over), against every invoice on the job whatever its year">${money(pj.budget_cost, false)}</span>` : "" },
    { key: "budget_used_pct", label: "Budget used (all time)", render: (pj) => pj.budget_cost != null && !pj.paid_out_to_date ? `<span class="muted" title="No supplier invoice on this project in the years counted: the whole budgeted cost is still there, but nothing can be said about it yet">no invoices yet</span>` : pj.budget_cost != null ? `<span class="${pj.over_budget ? "neg" : ""}" title="Supplier costs to date against the budgeted cost${pj.pct_complete != null ? `; the job is ${pj.pct_complete}% complete by what has been billed to the client, so the budget's share for the work done is ${money(pj.budget_cost * pj.pct_complete / 100, false)}` : ""}${pj.over_budget ? " — over that share" : ""}">${pj.budget_used_pct}%${pj.pct_complete != null ? ` <span class="muted small">of budget · ${pj.pct_complete}% complete</span>` : ""}</span> ${progressCell(pj.budget_cost - pj.budget_left, pj.budget_cost)}<div class="muted small" title="Budgeted cost less supplier costs to date">${money(pj.budget_left, false)} left</div>` : "" },
    { key: "forecast_margin_pct", label: "Forecast margin", num: true, render: (pj) => pj.forecast_margin_pct == null ? (pj.costs_look_incomplete ? `<span class="neg small" title="${pj.pct_complete}% billed to the client but only ${pj.budget_used_pct}% of the budget spent: the costs look incomplete (invoices not read yet, or not on the job), so no margin is forecast">costs incomplete</span>` : pj.paid_out_to_date ? `<span class="muted small" title="No valuation billed to the client yet on the sheet, so the job's progress is unknown and no margin can be forecast">—</span>` : "") : `<span class="${pj.quoted_margin != null && pj.forecast_margin_pct < pj.quoted_margin ? "neg" : ""}" title="(contract − cost forecast at completion) / contract; the forecast is supplier costs so far ÷ ${pj.pct_complete}% complete = ${money(pj.forecast_cost, false)}${pj.quoted_margin != null ? `; the sheet budgeted ${pj.quoted_margin}%` : ""}">${pj.forecast_margin_pct}%${pj.quoted_margin != null ? ` <span class="muted small">(${pj.quoted_margin}%)</span>` : ""}</span>` },
  ];
  /** The proof Cormac asked for: month by month, the figure the turnover sheet carries for the job next to the
   *  supplier invoices dated that month, with those invoices listed, so every figure can be checked against the
   *  documents behind it. */
  const monthProof = (j, docs) => {
    const byMonth = {};
    const add = (d, before) => { const k = d.date.slice(0, 7); (byMonth[k] = byMonth[k] || { month: k, before, invoices: [] }).invoices.push(d); };
    (j.documents_before || []).filter((d) => d.date).forEach((d) => add(d, true));  // the invoices dated before the period, under their own months
    docs.filter((d) => COST_GROUPS.includes(d.group) && d.date).forEach((d) => add(d, false));
    const rows = Object.values(byMonth).sort((a, b) => a.month.localeCompare(b.month));
    if (!rows.length) return "";
    const sumInv = (r) => r.invoices.reduce((a, d) => a + (d.net_amount || 0), 0);
    const before = rows.filter((r) => r.before).reduce((a, r) => a + sumInv(r), 0);
    let running = 0;
    const totInv = rows.filter((r) => !r.before).reduce((a, r) => a + sumInv(r), 0);
    return `<div class="card" style="margin-bottom:14px"><div class="card-head"><div><h2>Spend by month</h2>
      <div class="sub">What suppliers billed on this job each month, before VAT, with every invoice of the month named so it can be opened and checked, and the running total beside it.</div></div></div>
      <div class="table-scroll"><table><thead><tr><th>Month</th><th class="num">Supplier invoices</th><th class="num">Costs to date (billed)</th><th>The invoices</th></tr></thead><tbody>
      ${rows.map((r) => { const s = sumInv(r); running += s; return `<tr class="${r.before ? "muted" : ""}"><td>${esc(monthLabel(r.month))}${r.before ? ` <span class="muted small">(before the period)</span>` : ""}</td><td class="num">${money(s)}</td><td class="num">${money(running)}</td>
        <td class="small">${r.invoices.map((d) => `${docLink(d)} <span class="muted">${d.date ? fmtDate(d.date) + " · " : ""}${d.counterparty ? esc(d.counterparty) + " · " : ""}${money(d.net_amount)}</span> ${previewBtn(d)}`).join("<br>")}</td></tr>`; }).join("")}
      <tr class="total-row"><td><b>Total</b></td><td class="num"><b>${money(before + totInv)}</b></td><td class="num"><b>${money(before + totInv)}</b></td><td class="small muted">${rows.reduce((a, r) => a + r.invoices.length, 0)} supplier invoices on this job${before > 0.005 ? `: ${money(before, false)} dated before the period, ${money(totInv, false)} in it` : ""}</td></tr>
      </tbody></table></div></div>`;
  };
  const costKvs = (j, kv) => {
    const cats = Object.entries(j.categories || {});
    const sup = j.by_supplier || [];
    const sh = j.sheet || {};
    return `<div class="kvs">${j.contract_full && j.contract && Math.abs(j.contract_full - j.contract) > 1 ? kv("Contract (whole job)", j.contract_full) + kv("On this year's sheet (carry-over)", j.contract) : kv("Contract (Total on the sheet)", j.contract)}${kv("Budget margin (sheet)", j.quoted_margin == null ? null : `${j.quoted_margin}%`)}${kv("Supplier costs (billed)", j.expenses)}${j.pct_complete != null ? kv("Complete (billed to the client ÷ contract)", `${j.pct_complete}%<div class="muted small" style="font-weight:normal">${money(j.billed_to_client, false)} billed to the client on the turnover sheet, of the ${money(j.contract_full, false)} contract</div>`) : ""}${j.costs_look_incomplete ? kv("Costs look incomplete", `<span class="neg">${j.pct_complete}% billed but only ${j.budget_used_pct}% of the budget spent</span><div class="muted small" style="font-weight:normal">invoices for this job are probably not read yet or sit under "costs not on a job"; no margin is forecast until they are in</div>`) : ""}${j.budget_cost != null && j.paid_out_to_date == null ? "" : ""}${j.forecast_margin_pct != null ? kv("Forecast margin", `<span class="${j.quoted_margin != null && j.forecast_margin_pct < j.quoted_margin ? "neg" : ""}">${j.forecast_margin_pct}%</span><div class="muted small" style="font-weight:normal">cost forecast at completion ${money(j.forecast_cost, false)} = supplier costs so far ÷ ${j.pct_complete}% complete${j.quoted_margin != null ? `; the sheet budgeted ${j.quoted_margin}%` : ""}</div>`) : ""}${j.all_time && j.all_time.expenses !== j.expenses ? kv("Supplier costs to date (billed, all time)", `${money(j.all_time.expenses)}<div class="muted small" style="font-weight:normal">every supplier invoice on this job whatever its date: the period's ${money(j.expenses, false)} plus ${money(j.all_time.expenses - j.expenses, false)} dated before it, listed under Spend by month</div>`) : ""}${kv("Materials", j.materials)}${kv("Labour", j.labour)}${kv("Other", j.other_costs)}${kv("Supplier invoices", `${j.docs} from ${(j.suppliers || []).length} supplier${(j.suppliers || []).length === 1 ? "" : "s"}`)}</div>
      ${cats.length ? `<div class="muted small" style="margin-top:12px">By category: ${cats.map(([k, v]) => `${esc(label(k))} ${money(v, false)}`).join(" · ")}${j.categories && j.categories["not categorised"] ? ` — <span title="The reader gave these invoices no cost type and nothing in them tells it. Open one, set its category, and every invoice of that supplier follows.">not categorised: open one such invoice, set its category, and the supplier's other invoices follow</span>` : ""}</div>` : ""}
      ${sup.length ? `<h3 style="margin:16px 0 6px">Spend by supplier</h3><p class="muted small" style="margin:0 0 6px">A supplier's name variants are one line. A cost type marked * was filled in by the app's rules (the supplier's other invoices, the words of the invoice, the supplier's name) rather than by the reader; set it on one invoice to correct the supplier's.</p><div class="table-scroll">${tableHtml([
        { key: "supplier", label: "Supplier", render: (s) => companyLink(s.supplier) },
        { key: "docs", label: "Invoices", num: true },
        { key: "materials", label: "Materials", num: true, render: (s) => s.materials ? money(s.materials) : "" },
        { key: "labour", label: "Labour", num: true, render: (s) => s.labour ? money(s.labour) : "" },
        { key: "other_costs", label: "Other", num: true, render: (s) => s.other_costs ? money(s.other_costs) : "" },
        { key: "expenses", label: "Total", num: true, render: (s) => `<b>${money(s.expenses)}</b>` },
      ], sup, {}).replace("</tbody>", `<tr class="total-row"><td><b>Total</b></td><td class="num"><b>${sup.reduce((a, x) => a + x.docs, 0)}</b></td><td class="num"><b>${money(sup.reduce((a, x) => a + x.materials, 0))}</b></td><td class="num"><b>${money(sup.reduce((a, x) => a + x.labour, 0))}</b></td><td class="num"><b>${money(sup.reduce((a, x) => a + x.other_costs, 0))}</b></td><td class="num"><b>${money(sup.reduce((a, x) => a + x.expenses, 0))}</b></td></tr></tbody>`)}</div><p class="muted small" style="margin:6px 0 0">The total row is the figure above: the suppliers split it.</p>` : ""}`;
  };
  function renderClients() {
    const all = state.clients || [];
    const company = all.find((c) => c.name === NO_CLIENT);
    const rows = all.filter((c) => c.name !== NO_CLIENT);
    const sum = (k) => rows.reduce((a, c) => a + (c[k] || 0), 0);
    const projects = rows.reduce((a, c) => a + c.jobs.length, 0);
    const unread = (state.folders || []).reduce((a, f) => a + (f.unread || 0), 0);  // the one count: the folders' (files left unread on purpose do not count)
    $("#clients").innerHTML = `${full() ? `<p class="sub" style="margin:0 0 10px">${esc(periodLabel())}: ${rows.length} client${rows.length === 1 ? "" : "s"} · ${projects} project${projects === 1 ? "" : "s"} · budget ${money(sum("contract"), false)} · turned over ${money(sum("revenue"), false)} in the period · ${sum("docs")} invoices and documents · ${vatWord()}${unread ? ` · <span class="neg" title="Documents in the connected folders that have not been read yet or could not be read (error / skipped / waiting). They are on no job until they are read. Admin → Sources shows why.">${unread} documents not read yet</span>` : ""}</p>` : `<p class="sub" style="margin:0 0 10px">${esc(periodLabel())}: ${rows.length} client${rows.length === 1 ? "" : "s"} · ${projects} project${projects === 1 ? "" : "s"} · ${sum("docs")} supplier invoices · each project on its own, with what is paid out on it · ${vatWord()}${unread ? ` · <span class="neg">${unread} documents not read yet</span>` : ""}</p>`}
    <div class="table-scroll">${tableHtml(full() ? [
      { key: "name", label: "Client", render: (c) => `${esc(c.name)}${c.bucket && c.bucket.docs ? `<div class="muted small" title="Invoices of this client that name no job: counted in the client's costs, on no project's">not yet on a job: ${money(c.bucket.expenses, false)} · ${c.bucket.docs}</div>` : ""}` },
      { key: "jobs", label: "Projects", num: true, render: (c) => String(c.jobs.length) },
      { key: "contract", label: "Budget", num: true, render: (c) => c.contract ? money(c.contract) : "—" },
      { key: "revenue", label: "Turned over in the period", num: true, render: (c) => money(c.revenue) },
      { key: "progress", label: "Progress to date", render: (c) => progressCell(c.turnover_to_date, c.contract) },
      { key: "wih", label: "Remaining", num: true, render: (c) => c.wih ? money(c.wih) : "—" },
      { key: "docs", label: "Invoices", num: true },
      { key: "expenses", label: "Costs on the jobs", num: true, render: (c) => c.expenses ? money(c.expenses) : "—" },
    ] : COST_CLIENT_COLS, rows, { rowAttr: (c) => `class="row-link" data-client="${esc(c.name)}"`, empty: state.config && state.config.sources && state.config.sources.length ? "No projects in this period — pick a year or All time, or run Sync now" : "No sources connected yet — Admin → Sources" })}</div>
    ${companyCard(company)}
    ${overheadsCard(all)}
    ${full() ? `<p class="muted small" style="margin:10px 0 0">Budget = the project's total contract (variations included) on the turnover workbook. Progress = turned over so far against that budget. Remaining = what is still to turn over. Click a client to see its projects, a project to see its invoices. An invoice lands on a job by its job number (C265), by the sheet's site code (ARN051) or by the site name the reader found; the rest sit under “(no client)”.</p>` : `<p class="muted small" style="margin:10px 0 0">Click a client for its projects, a project for the invoices behind its costs. Every project stands on its own: nothing is added up across projects. An invoice lands on a project by its job number, the site code or the site name, in the invoice, its file name or its folder; the rest sit under “costs not on a job”.</p>`}`;
    $$("#clients [data-client]").forEach((tr) => tr.addEventListener("click", () => openClient(tr.dataset.client)));
    $$("#clients [data-overhead-group]").forEach((tr) => tr.addEventListener("click", (e) => { e.stopPropagation(); openOverheadDocs(tr.dataset.overheadGroup); }));
    makeSortable($("#clients"));
    renderFolders();
  }

  /** The company's overheads by sub-group (vehicles & fuel, premises & admin, small tools & bins …): one row per
   *  group with its amount and invoice count, over every overhead of the period wherever it sits. Click for the documents. */
  function overheadsCard(all) {
    const groups = {};
    (all || []).forEach((c) => (c.jobs || []).forEach((pj) => (pj.overhead_groups || []).forEach((g) => { const o = groups[g.group] || (groups[g.group] = { group: g.group, docs: 0, expenses: 0 }); o.docs += g.docs; o.expenses += g.expenses; })));
    const order = state.meta && state.meta.overhead_groups ? state.meta.overhead_groups : Object.keys(groups);
    const rows = order.filter((g) => groups[g]).map((g) => groups[g]);
    if (!rows.length) return "";
    const total = rows.reduce((a, g) => a + g.expenses, 0), docs = rows.reduce((a, g) => a + g.docs, 0);
    return `<div class="card-head" style="margin-top:18px"><div><h2>Overheads</h2><div class="sub">${esc(periodLabel())}: the company's running costs by kind — never a job's cost, never "not on a job". Click a row for its documents; set a document's group in its panel ("Overhead group") when the rule got it wrong.</div></div></div>
    <div class="table-scroll"><table class="row-link" id="overheadGroups"><thead><tr><th>Group</th><th class="num">Net</th><th class="num">Invoices</th></tr></thead>
    <tbody>${rows.map((g) => `<tr class="row-link" data-overhead-group="${esc(g.group)}"><td>${esc(g.group)}</td><td class="num">${money(g.expenses)}</td><td class="num">${g.docs}</td></tr>`).join("")}
    <tr class="total-row"><td><b>All overheads</b></td><td class="num"><b>${money(total)}</b></td><td class="num"><b>${docs}</b></td></tr></tbody></table></div>`;
  }

  /** The costs that sit on no job — fuel, insurance, the office, hire with no job named: the company's own running
   *  costs, kept apart from the jobs and summed by category so the owner sees how the company is going. */
  function companyCard(c) {
    if (!c) return "";
    const own = c.jobs.find((pj) => pj.name === NO_PROJECT);  // the company's own costs: the "not on a job" row, the same figure its page shows; jobs the sheet lists without a client are not it
    if (own) c = { ...c, expenses: own.expenses, materials: own.materials, labour: own.labour, other_costs: own.other_costs, overheads: own.overheads || 0, docs: own.docs, jobs: [own] };
    const overheads = c.overheads || 0;
    const cats = {};
    c.jobs.forEach((pj) => Object.entries(pj.categories || {}).forEach(([k, v]) => { cats[k] = (cats[k] || 0) + v; }));
    const top = Object.entries(cats).sort((a, b) => b[1] - a[1]);
    return `<div class="card-head" style="margin-top:18px"><div><h2>${esc(companyName())} — costs not on a job</h2><div class="sub">${esc(periodLabel())}: the invoices and payments that name no job — the company's own running costs, kept apart from the projects. Click for the documents.</div></div></div>
    <div class="table-scroll"><table class="row-link" id="companyCosts"><thead><tr><th>Costs not on a job</th><th class="num">Materials</th><th class="num">Labour</th><th class="num">Other</th><th class="num" title="The company's running costs (fuel cards, insurance, phones, waste, accountants, vehicles, hotels): never a job's, shown apart">Overheads</th><th class="num">Documents</th><th>By category</th></tr></thead>
    <tbody><tr class="row-link" data-client="${esc(c.name)}"><td><b>${money(c.expenses - overheads)}</b>${overheads ? `<div class="muted small">+ overheads ${money(overheads)}</div>` : ""}</td><td class="num">${money(c.materials)}</td><td class="num">${money(c.labour)}</td><td class="num">${money(c.other_costs - overheads)}</td><td class="num">${money(overheads)}</td><td class="num">${c.docs}</td>
    <td class="small">${top.length ? top.slice(0, 8).map(([k, v]) => `${esc(label(k))} ${money(v, false)}`).join(" · ") + (top.length > 8 ? ` · and ${top.length - 8} more` : "") : "—"}</td></tr></tbody></table></div>`;
  }

  // ------------------------------------------------------------ the source folders: what is read and what sits on a project
  function renderFolders() {
    const rows = state.folders || [];
    const el = $("#folders");
    if (!rows.length) { el.innerHTML = ""; return; }
    const sum = (k) => rows.reduce((a, f) => a + (f[k] || 0), 0);
    el.innerHTML = `<div class="card-head" style="margin-top:18px"><div><h2>Folders</h2><div class="sub">Every connected folder, all time: how many of its files are read, how many of those sit on a project, and how many are not read yet. Click a folder to see its files one by one.</div></div></div>
    <div class="table-scroll">${tableHtml([
      { key: "folder", label: "Folder" },
      { key: "files", label: "Files", num: true },
      { key: "read", label: "Read", num: true },
      { key: "on_project", label: "On a project", num: true, render: (f) => f.on_project ? `<b>${f.on_project}</b>` : "0" },
      { key: "no_project", label: "On no project", num: true, render: (f) => f.no_project ? `<span class="neg">${f.no_project}</span>` : "0" },
      { key: "unread", label: "Not read yet", num: true, render: (f) => f.unread ? `<span class="neg">${f.unread}</span>` : "0" },
    ], rows, { rowAttr: (f) => `class="row-link" data-folder="${esc(f.folder)}"` })}</div>
    <p class="muted small" style="margin:10px 0 0">${sum("files")} files in all · ${sum("on_project")} on a project · ${sum("no_project")} read but on no project (no job number, site code or site name found in the file, its name or its folder) · ${sum("unread")} not read yet.</p>`;
    $$("#folders [data-folder]").forEach((tr) => tr.addEventListener("click", () => openFolder(tr.dataset.folder)));
    makeSortable(el);
  }

  async function openFolder(name) {
    state.folder = name;
    let f;
    try { f = await api(`/api/folders?${vatQuery(new URLSearchParams({ name }))}`); } catch (err) { toast(err.message, 6000); return; }
    const docs = f.documents;
    $("#folder").innerHTML = `
      <div class="card"><div class="card-head"><div><button class="link-btn" id="folderBack">← All clients</button><h2 style="margin-top:4px">${esc(f.folder)}</h2>
        <div class="sub">${f.files} files · ${f.on_project} on a project · ${f.no_project} on no project · ${f.unread} not read yet · ${vatWord()}. The files on no project come first, then the ones not read yet. Click one for its figures, or Open for the file.</div></div></div>
        <div class="table-scroll">${tableHtml(docCols(true), docs, { rowAttr: (d) => d.group === "unread" ? "" : `class="row-link" data-id="${d.id}"`, empty: "Nothing in this folder" })}</div></div>`;
    $("#folderBack").addEventListener("click", () => showView("clients"));
    $$("#folder [data-assign]").forEach((b) => b.addEventListener("click", async (e) => {
      e.stopPropagation();
      try { await api(`/api/documents/${b.dataset.assign}`, { method: "PATCH", body: JSON.stringify({ project: b.dataset.assignJob }) }); toast(`Put on ${jobLabel(b.dataset.assignJob)}`); openFolder(name); }
      catch (err) { toast(err.message, 6000); }
    }));
    $$("#folder [data-job]").forEach((el) => el.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); openJob(el.dataset.job); }));
    $$("#folder tr[data-id]").forEach((tr) => tr.addEventListener("click", (e) => { if (e.target.closest("a")) return; openDoc(+tr.dataset.id); }));
    bindDocLinks($("#folder")); bindPreviews($("#folder"), docs); bindCompanies($("#folder"));
    makeSortable($("#folder"));
    showView("folder");
  }

  const docCols = (withProject) => [
    { key: "date", label: "Date", render: (d) => d.date ? (d.undated ? `<span class="muted" title="No date on the document; placed by the file's date">~${fmtDate(d.date)}</span>` : fmtDate(d.date)) : "—" },
    ...(withProject ? [{ key: "job", label: "Project", render: (d) => d.job ? `<a href="#" data-job="${esc(d.job)}">${esc(jobLabel(d.job))}</a>` : d.suggested_job ? `<span class="muted small">no job named ·</span> <button class="btn sm" data-assign="${d.id}" data-assign-job="${esc(d.suggested_job)}" title="This supplier's other invoices around the same date went to this project">Assign to ${esc(jobLabel(d.suggested_job))}</button>` : "" }] : []),
    { key: "group", label: "What", render: (d) => `<span class="chip ${d.group === "revenue" ? "in" : d.group === "unread" ? "warn" : d.group === "quotes" || d.group === "record" || d.group === "document" ? "pipe" : "out"}">${GROUPS[d.group] || label(d.group)}</span>` },
    { key: "counterparty", label: "Who", render: (d) => `${d.counterparty ? companyLink(d.counterparty) : ""}${d.category && COST_GROUPS.includes(d.group) ? `<div class="muted small" title="${d.category_from === "supplier" ? "Cost type taken from this supplier's other invoices" : d.category_from === "words" ? "Cost type told by words in the invoice" : d.category_from === "person" ? "A person, not a company, billing for materials: taken as a subcontractor (labour). Set the category on one invoice if that is wrong." : d.category_from === "name" ? "Cost type settled by the supplier's name (scaffolding, skips, hire, insurance, construction …). Set the category on one invoice if that is wrong." : (d.flags || []).includes("category_from_text") ? "Cost type told by the invoice's own text" : "Cost type the reader gave"}">${esc(label(d.category))}${d.category_from || (d.flags || []).includes("category_from_text") ? "*" : ""}${d.overhead_group ? ` · ${esc(d.overhead_group)}` : ""}</div>` : ""}` },
    { key: "name", label: "Document", render: (d) => `${d.group === "unread" ? esc(d.name) : docLink(d)}${d.document_number ? `<div class="muted small">${esc(d.document_number)}</div>` : ""}${d.summary ? `<div class="muted small">${esc(d.summary)}</div>` : ""}` },
    { key: "web_link", label: "Link", render: (d) => d.web_link ? `<a href="${esc(d.web_link)}" target="_blank" rel="noopener" title="Open the file where it lives (SharePoint / Drive)">Open ↗</a>` : "" },
    { key: "net_amount", label: "Net", num: true, render: (d) => d.net_amount != null ? money(d.net_amount) : "" },
    { key: "total", label: "Total", num: true, render: (d) => d.total != null ? money(d.total) : "" },
    { key: "id", label: "", render: (d) => (d.not_trading ? `<span class="flag" title="Marked by hand as not a trading cost: on file, counted in no total.">Not a cost</span> ` : (d.flags || []).includes("job_ambiguous") ? `<span class="flag" title="The job reference names more than one job on the sheet: not linked. Open the document and set its job.">Job?</span> ` : (d.flags || []).includes("figure_huge") ? `<span class="flag" title="Over a million: no one supplier invoice runs to that. A number on the page read as the amount. Not counted. Open the preview and set the figure; a corrected row counts.">Figure?</span> ` : (d.flags || []).includes("figure_outlier") ? `<span class="flag" title="More than ten times this supplier's largest other invoice: a lost decimal or a misread until someone has looked. Not counted. Open the preview and set the figure; a corrected row counts.">Figure?</span> ` : (d.flags || []).includes("total_tiny") ? `<span class="flag" title="A total under 5 on a document full of larger amounts, with no total line to take the real one from: the reader's misread. Open the preview and set the figure.">Figure?</span> ` : (d.flags || []).includes("duplicate_file") ? `<span class="flag" title="The same file name and amount from this supplier is already counted: this copy counts nothing.">Duplicate</span> ` : (d.flags || []).includes("net_from_supplier_rate") ? `<span class="flag" title="The reader gave this figure as both net and total; this supplier charges VAT at one rate on nearly every invoice, so the figure is taken as the gross and the net is what that rate implies. Check it against the invoice.">VAT?</span>` : "") + ((d.flags || []).includes("decimal_restored") ? `<span class="flag" title="The reader's figure was a hundred times an amount written in the document and bigger than any amount on it: the decimal point was put back. Check it against the invoice.">÷100</span>` : "") + ((d.flags || []).includes("net_missing") ? `<span class="flag" title="The reader gave a net of 0 against a total and the document states no VAT: the total is taken as the net. Check it.">VAT?</span> ` : (d.flags || []).includes("vat_unknown") ? `<span class="flag" title="The reader found no VAT breakdown; this figure may include VAT">VAT?</span> ` : (d.flags || []).includes("vat_odd") ? `<span class="flag" title="Net and total imply a VAT rate that is not an Irish one: the reader misread one of the two. Open the preview and correct the figure.">VAT?</span> ` : (d.flags || []).includes("total_not_in_text") ? `<span class="flag" title="The total the reader gave is written nowhere in the document and the document has no VAT box to take it from: the figure is doubtful. Open the preview and correct it.">Figure?</span> ` : (d.flags || []).includes("total_guessed") ? `<span class="flag" title="No labelled total could be read: the largest amount on the invoice is taken as its total. Open the preview and check it.">Figure?</span> ` : (d.flags || []).includes("total_mismatch") ? `<span class="flag" title="The document's labelled total is a hundredth of the reader's figure, which is written in the document: a foreign number format or a column misread. The reader's figure stands; check it.">Figure?</span> ` : (d.flags || []).includes("vat_missing_for_supplier") ? `<span class="flag" title="This supplier charges VAT on nearly every invoice, and this one has none: the gross may have been read as the net. Check the invoice's Total Net line.">VAT?</span> ` : "") + previewBtn(d) },
  ];
  async function openClient(name) {
    state.client = name;
    const p = vatQuery(new URLSearchParams({ name }));
    if (state.range.from) p.set("from", state.range.from);
    if (state.range.to) p.set("to", state.range.to);
    let c;
    try { c = await api(`/api/clients?${p}`); } catch (err) { toast(err.message, 6000); return; }
    const docs = c.jobs.flatMap((pj) => (pj.documents || []).map((d) => ({ ...d, job: pj.name }))).concat((c.other_documents || []).map((d) => ({ ...d, job: "" })));
    docs.sort((a, b) => (b.date || "").localeCompare(a.date || "") || b.id - a.id);
    const has = (k) => c.jobs.some((pj) => pj[k] != null && pj[k] !== 0);  // a column the sheet has nothing in is left out
    const y = state.year || "";
    const projectCols = (full() ? [
      { key: "job_no", label: "Job", render: (pj) => esc(pj.job_no || "") },
      { key: "name", label: "Description", render: (pj) => `<a href="#" data-job="${esc(pj.name)}">${esc(jobLabel(pj.name))}</a>${state.year && pj.sheet_year && pj.sheet_year !== state.year ? ` <span class="muted small" title="Listed because it has turnover dated ${state.year}">(on the ${pj.sheet_year} sheet)</span>` : ""}` },
      has("quoted_margin") && { key: "quoted_margin", label: "Quoted margin", num: true, render: (pj) => pj.quoted_margin == null ? "" : `${pj.quoted_margin}%` },
      has("contract_value") && { key: "contract_value", label: "Total Contract / Carry Over", num: true, render: (pj) => pj.contract_value ? money(pj.contract_value) : "" },
      has("variations") && { key: "variations", label: "Variation", num: true, render: (pj) => pj.variations ? money(pj.variations) : "" },
      has("contract") && { key: "contract", label: "Total", num: true, render: (pj) => pj.contract ? money(pj.contract) : "" },
      { key: "revenue", label: y ? `Value ${y}` : "Turned over in the period", num: true, render: (pj) => `${money(pj.revenue)}${pj.sheet_mismatch ? `<div class="neg small" title="The sheet's own Value column says ${money(pj.sheet_value)}; the app's month figures for this project add up to ${money(pj.revenue)}. Open the project and compare its documents with the sheet, then run Sync now (Full re-read) on the source.">sheet says ${money(pj.sheet_value, false)}</div>` : ""}` },
      has("sheet_gross_profit") && { key: "sheet_gross_profit", label: "Gross Profit", num: true, render: (pj) => pj.sheet_gross_profit ? money(pj.sheet_gross_profit) : "" },
      has("carry_over") && { key: "carry_over", label: y ? `Carry Over to ${y + 1}` : "Carry Over", num: true, render: (pj) => pj.carry_over ? money(pj.carry_over) : "" },
      has("contract") && { key: "progress", label: "Progress to date", render: (pj) => progressCell(pj.turnover_to_date, pj.contract) },
      has("wih") && { key: "wih", label: "Remaining", num: true, render: (pj) => pj.wih ? money(pj.wih) : "" },
      { key: "docs", label: "Invoices", num: true },
      { key: "suppliers", label: "Suppliers", num: true, render: (pj) => pj.suppliers && pj.suppliers.length ? `<span title="${esc(pj.suppliers.join(", "))}">${pj.suppliers.length}</span>` : "0" },
      has("expenses") && { key: "expenses", label: "Costs", num: true, render: (pj) => pj.expenses ? `<span title="Materials ${money(pj.materials)} · labour ${money(pj.labour)} · other ${money(pj.other_costs)}">${money(pj.expenses)}</span>` : "" },
    ] : costProjectCols()).filter(Boolean);
    const shown = full() ? docs : docs.filter(costDoc);
    const bucket = c.bucket || { docs: 0, expenses: 0, documents: [] };
    const bucketRows = (bucket.documents || []).filter((d) => COST_GROUPS.includes(d.group));
    const jobOptions = (sel) => `<option value="">Move to job…</option>${c.jobs.filter((pj) => pj.name !== NO_PROJECT).map((pj) => `<option value="${esc(pj.name)}" ${pj.name === sel ? "selected" : ""}>${esc(jobLabel(pj.name))}</option>`).join("")}`;
    const bucketCols = [
      { key: "id", label: "", render: (d) => `<input type="checkbox" class="pick" data-pick="${d.id}" title="Select to move several at once">` },
      { key: "date", label: "Date", render: (d) => d.date ? fmtDate(d.date) : "—" },
      { key: "counterparty", label: "Supplier", render: (d) => d.counterparty ? companyLink(d.counterparty) : "" },
      { key: "document_number", label: "Number", render: (d) => esc(d.document_number || "") },
      { key: "net_amount", label: "Net", num: true, render: (d) => d.net_amount != null ? money(d.net_amount) : "" },
      { key: "summary", label: "Reference", render: (d) => `${docLink(d)}${d.summary ? `<div class="muted small">${esc(d.summary.slice(0, 140))}</div>` : ""}` },
      { key: "suggested_job", label: "Suggested job", render: (d) => d.suggested_job ? `<button class="btn sm" data-accept="${d.id}" data-accept-job="${esc(d.suggested_job)}" title="${d.suggested_how === "text" ? "The document's own text names this job" : "This supplier's other invoices sit on this job"}">${esc(jobLabel(d.suggested_job))} ✓</button>` : "" },
      { key: "move", label: "", render: (d) => `<select class="sm" data-move="${d.id}" title="Put this invoice on one of the client's jobs">${jobOptions("")}</select>` },
      { key: "preview", label: "", render: (d) => previewBtn(d) },
    ];
    const clientNames = (state.clients || []).map((x) => x.name).filter((n) => n !== NO_CLIENT).sort();
    const clientOptions = `<option value="">Set client…</option>${clientNames.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("")}`;
    const noClient = c.name === NO_CLIENT;
    const shownCols = noClient
      ? [{ key: "id", label: "", render: (d) => COST_GROUPS.includes(d.group) ? `<input type="checkbox" class="pick" data-pick="${d.id}">` : "" }, ...docCols(true),
         { key: "client", label: "Client", render: (d) => COST_GROUPS.includes(d.group) ? `<select class="sm" data-set-client="${d.id}" title="The client this invoice belongs to, when the job is not known: it moves to that client's “not yet on a job” list">${clientOptions}</select>` : "" }]
      : docCols(true);
    $("#client").innerHTML = `
      <div class="card" style="margin-bottom:14px"><div class="card-head"><div><button class="link-btn" id="clientBack">← All clients</button><h2 style="margin-top:4px">${esc(clientLabel(c.name))}</h2>
        ${bucket.docs ? `<div class="small" style="margin:0 0 8px">Not yet on a job: <b>${money(bucket.expenses)}</b> (${bucket.docs} invoice${bucket.docs === 1 ? "" : "s"}) — counted in this client's costs, on no project's.</div>` : ""}
        ${full() ? `<div class="sub">${esc(periodLabel())}: ${c.jobs.length} project${c.jobs.length === 1 ? "" : "s"}${c.contract ? ` · total contract ${money(c.contract, false)}` : ""} · value ${money(c.revenue, false)} in the period · ${c.docs} invoice${c.docs === 1 ? "" : "s"} from ${c.suppliers} supplier${c.suppliers === 1 ? "" : "s"} · ${docs.length} documents in all · ${vatWord()} · the columns are the sheet's own</div>` : `<div class="sub">${esc(periodLabel())}: ${c.jobs.length} project${c.jobs.length === 1 ? "" : "s"} · ${c.docs} supplier invoice${c.docs === 1 ? "" : "s"} from ${c.suppliers} supplier${c.suppliers === 1 ? "" : "s"} · ${vatWord()} · each project on its own; the invoices Cormac sent are not costs and are left out${trackLine(c) ? `<br><b>Track record:</b> ${trackLine(c)}` : ""}</div>`}</div></div>
        ${c.unread_count ? `<div class="neg small" style="margin:0 0 8px">${c.unread_count} file${c.unread_count === 1 ? "" : "s"} naming this client's projects ${c.unread_count === 1 ? "is" : "are"} not read yet — the totals are incomplete until the reader gets to them.</div>` : ""}
        <div class="table-scroll${full() ? "" : " fit"}">${tableHtml(projectCols, c.jobs, { rowAttr: (pj) => `class="row-link" data-job="${esc(pj.name)}" ${pj.name !== NO_PROJECT ? `data-drop-job="${esc(pj.name)}"` : ""}`, empty: "No projects in this period" })}</div></div>
      ${!noClient ? `<details class="card" style="margin-bottom:14px" ${bucketRows.length ? "open" : ""}><summary><b>Not yet on a job</b> (${bucketRows.length}) — ${money(bucket.expenses)}</summary>
        <div class="sub" style="margin:8px 0">Invoices that belong to this client but name no job. They count in the client's costs and in no project's. Drag a row onto a project above, or use “Move to job…”.
          <span class="inline" style="margin-left:10px"><select class="sm" id="bulkMove">${jobOptions("")}</select> <button class="btn sm" id="bulkMoveBtn">Move selected</button></span></div>
        <div class="table-scroll">${tableHtml(bucketCols, bucketRows, { rowAttr: (d) => `class="row-link" draggable="true" data-id="${d.id}" data-bucket="${d.id}"`, empty: "Nothing waiting: every invoice of this client is on a job" })}</div></details>` : ""}
      ${noClient ? `<div class="sub" style="margin:0 0 8px"><span class="inline"><select class="sm" id="bulkClient">${clientOptions}</select> <button class="btn sm" id="bulkClientBtn">Set client for selected</button></span> — an invoice whose client is known but whose job is not goes to that client's “not yet on a job” list.</div>` : ""}
      <div class="card"><div class="card-head"><div><h2>Invoices and documents</h2><div class="sub">${full() ? "Everything linked with this client in the period, newest first." : "The invoices behind each project's costs, newest first, with the documents on the projects that carry no figures and the files not read yet."} Click one for its figures, or the eye for the file.</div></div></div>
        <div class="table-scroll">${tableHtml(shownCols, shown, { rowAttr: (d) => d.group === "unread" ? "" : `class="row-link" data-id="${d.id}"`, empty: "Nothing linked with this client in the period" })}</div></div>`;
    $("#clientBack").addEventListener("click", () => showView("clients"));
    // ---- moving invoices: drag onto a project, "Move to job…", the suggested job, bulk; "Set client…" on the no-client page
    const picked = () => $$("#client .pick:checked").map((cb) => +cb.dataset.pick);
    const move = async (ids, patch, msg, undoPatch) => {
      if (!ids.length) { toast("Nothing selected"); return; }
      try {
        await api("/api/documents/bulk", { method: "PATCH", body: JSON.stringify({ ids, ...patch }) });
        toast(msg, 4000, async () => { await api("/api/documents/bulk", { method: "PATCH", body: JSON.stringify({ ids, ...undoPatch }) }); toast("Undone"); await refresh(); openClient(name); });
        await refresh(); openClient(name);
      } catch (err) { toast(err.message, 6000); }
    };
    const toJob = (ids, job) => move(ids, { project: job }, `Moved ${ids.length} invoice${ids.length === 1 ? "" : "s"} to ${jobLabel(job)}`, { project: null, client: c.name });
    $$("#client [data-move]").forEach((sel) => sel.addEventListener("change", (e) => { e.stopPropagation(); if (sel.value) toJob([+sel.dataset.move], sel.value); }));
    $$("#client [data-accept]").forEach((b) => b.addEventListener("click", (e) => { e.stopPropagation(); toJob([+b.dataset.accept], b.dataset.acceptJob); }));
    $$("#client .pick").forEach((cb) => cb.addEventListener("click", (e) => e.stopPropagation()));
    const bulkBtn = $("#bulkMoveBtn"); if (bulkBtn) bulkBtn.addEventListener("click", () => { const job = $("#bulkMove").value; if (!job) { toast("Choose a job first"); return; } toJob(picked(), job); });
    $$("#client [data-set-client]").forEach((sel) => sel.addEventListener("change", (e) => { e.stopPropagation(); if (sel.value) move([+sel.dataset.setClient], { client: sel.value, project: null }, `Put on ${sel.value}'s “not yet on a job” list`, { client: null }); }));
    const bulkClientBtn = $("#bulkClientBtn"); if (bulkClientBtn) bulkClientBtn.addEventListener("click", () => { const cl = $("#bulkClient").value; if (!cl) { toast("Choose a client first"); return; } move(picked(), { client: cl, project: null }, `Put ${picked().length} invoices on ${cl}'s “not yet on a job” list`, { client: null }); });
    let dragging = [];
    $$("#client tr[data-bucket]").forEach((tr) => {
      tr.addEventListener("dragstart", (e) => { const own = +tr.dataset.bucket; const sel = picked(); dragging = sel.includes(own) ? sel : [own]; e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", dragging.join(",")); tr.classList.add("dragging"); });
      tr.addEventListener("dragend", () => tr.classList.remove("dragging"));
    });
    $$("#client tr[data-drop-job]").forEach((tr) => {
      tr.addEventListener("dragover", (e) => { if (dragging.length) { e.preventDefault(); e.dataTransfer.dropEffect = "move"; tr.classList.add("drop-ok"); } });
      tr.addEventListener("dragleave", () => tr.classList.remove("drop-ok"));
      tr.addEventListener("drop", (e) => { e.preventDefault(); tr.classList.remove("drop-ok"); const ids = dragging.slice(); dragging = []; if (ids.length) toJob(ids, tr.dataset.dropJob); });
    });
    $$("#client [data-job]").forEach((el) => el.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); openJob(el.dataset.job); }));
    $$("#client [data-job-all]").forEach((el) => el.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); openJobAllTime(el.dataset.jobAll); }));
    $$("#client tr[data-id]").forEach((tr) => tr.addEventListener("click", (e) => { if (e.target.closest("a")) return; openDoc(+tr.dataset.id); }));
    bindDocLinks($("#client")); bindPreviews($("#client"), shown.concat(bucketRows)); bindCompanies($("#client"));
    makeSortable($("#client"));
    showView("client");
  }

  // ------------------------------------------------------------ one project: its figures from the workbook and its invoices
  /** A project with every year's invoices: the period set to All time first (the budget columns are all time). */
  async function openJobAllTime(name) {
    state.range = { from: null, to: null, preset: "all" };
    $("#fromDate").value = ""; $("#toDate").value = "";
    $$("#presets button").forEach((b) => b.classList.toggle("active", b.dataset.range === "all"));
    $$("#years button").forEach((b) => b.classList.toggle("active", false));
    state.year = null;
    await refresh();
    await openJob(name);
  }

  async function openJob(name) {
    state.job = name;
    const p = vatQuery(new URLSearchParams({ name }));
    if (state.range.from) p.set("from", state.range.from);
    if (state.range.to) p.set("to", state.range.to);
    let j;
    try { j = await api(`/api/jobs?${p}`); } catch (err) { toast(err.message, 6000); return; }
    const r = j.record, sh = j.sheet || {};
    const kv = (l, v) => v == null ? "" : `<div class="kv"><span class="muted small">${l}</span><b>${typeof v === "number" ? money(v) : v}</b></div>`;
    const months = j.months.filter((m) => m.revenue);
    const shownJ = full() ? j.documents : j.documents.filter(costDoc);
    const back = state.client && j.client === state.client ? esc(state.client) : "All clients";
    $("#job").innerHTML = `
      <div class="card" style="margin-bottom:14px"><div class="card-head"><div><button class="link-btn" id="jobBack">← ${back}</button><h2 style="margin-top:4px">${esc(jobLabel(j.name))}</h2>
        <div class="sub">${j.client ? `Client ${esc(j.client)} · ` : ""}${full() ? `${esc([sh.sheet, r && r.sheet].filter(Boolean).join(" · "))}${r && r.note ? ` · ${esc(r.note)}` : ""} · ` : ""}${vatWord()}</div></div>${full() && r ? `<button class="eye" data-preview="${r.id}" title="See the sheet">👁 Sheet</button>` : ""}</div>
        ${j.unread ? `<div class="neg" style="margin:0 0 10px">${j.unread} file${j.unread === 1 ? "" : "s"} naming this project ${j.unread === 1 ? "is" : "are"} not read yet — the totals are incomplete until the reader gets to them (listed below as "Not read yet").</div>` : ""}
        ${full() ? `<div class="kvs">${kv("Budget (total contract)", j.contract)}${kv("of which variations", sh.variations)}${kv("Quoted margin", j.quoted_margin == null ? null : `${j.quoted_margin}%`)}${kv("Turned over in the period", j.revenue)}${(j.revenue_by_file || []).length > 1 || j.sheet_mismatch ? kv("Made up of", (j.revenue_by_file || []).map((f) => `${money(f.revenue)} <span class="muted small" style="font-weight:normal">from ${esc(f.file)} (${f.rows} month figure${f.rows === 1 ? "" : "s"})</span>`).join("<br>") || "no turnover figure from the workbook in this period") : ""}${j.sheet_value != null ? kv("Value on the sheet", `${money(j.sheet_value)}${j.sheet_mismatch ? ` <span class="neg small">differs from the month figures below — compare the documents with the sheet, then Sync now (Full re-read)</span>` : ""}`) : ""}${kv("Turned over to date", j.all_time.revenue)}${kv("Progress", progressCell(j.all_time.revenue, j.contract))}${kv("Remaining", j.wih)}${kv("Invoices", `${j.docs} from ${(j.suppliers || []).length} supplier${(j.suppliers || []).length === 1 ? "" : "s"}${j.suppliers && j.suppliers.length ? `<div class="muted small" style="font-weight:normal">${esc(j.suppliers.join(", "))}</div>` : ""}`)}${j.expenses ? kv("Costs on this job", `${money(j.expenses)}<div class="muted small" style="font-weight:normal">materials ${money(j.materials, false)} · labour ${money(j.labour, false)} · other ${money(j.other_costs, false)}</div>`) : ""}${kv("GP (sheet)", sh.gross_profit)}${kv("Carry over (sheet)", sh.carry_over)}${r ? kv("Valued to date", r.valuations_to_date) + kv("Paid to date", r.paid_to_date) + kv("Retention due", r.retention_due) : ""}</div>` : costKvs(j, kv)}
        ${full() && months.length ? `<div class="muted small" style="margin-top:12px">Turnover by month: ${months.map((m) => `${esc(monthLabel(m.month))} ${money(m.revenue, false)}${m.month > thisMonth() ? " (projected)" : ""}`).join(" · ")}</div>` : ""}
        ${full() && j.sheet_mismatch && sh.cells ? `<div class="small" style="margin-top:8px">Month cells as read from the sheet: ${Object.entries(sh.cells).map(([k, v]) => `${esc(k.length === 7 ? monthLabel(k) : k)} “${esc(v)}”`).join(" · ")}</div>` : ""}</div>
      ${full() ? "" : monthProof(j, j.documents)}
      <div class="card"><div class="card-head"><div><h2>Invoices and documents</h2><div class="sub">${full() ? "Everything on this project in the period: the turnover figures from the workbook and the invoices behind the costs." : "The invoices behind this project's costs in the period, newest first, with its documents that carry no figures and its files not read yet."} Click one for its figures, or the eye for the file.</div></div></div>
        <div class="table-scroll">${tableHtml([...docCols(false), { key: "unlink", label: "", render: (d) => COST_GROUPS.includes(d.group) && !d.part ? `<button class="btn sm" data-unlink="${d.id}" title="Take this invoice off the project: it goes to the client's “not yet on a job” list">Remove from job</button>` : "" }], shownJ, { rowAttr: (d) => d.group === "unread" ? "" : `class="row-link" data-id="${d.id}"`, empty: "Nothing on this project in the period" })}</div></div>`;
    $("#jobBack").addEventListener("click", () => (state.client && j.client === state.client ? showView("client") : showView("clients")));
    $$("#job [data-unlink]").forEach((b) => b.addEventListener("click", async (e) => {
      e.stopPropagation();
      const ids = [+b.dataset.unlink], client = j.client && j.client !== NO_CLIENT ? j.client : null;
      try {
        await api("/api/documents/bulk", { method: "PATCH", body: JSON.stringify({ ids, project: null, client }) });
        toast(client ? `Moved to ${client}'s “not yet on a job” list` : "Taken off the project", 4000, async () => { await api("/api/documents/bulk", { method: "PATCH", body: JSON.stringify({ ids, project: name }) }); toast("Undone"); await refresh(); openJob(name); });
        await refresh(); openJob(name);
      } catch (err) { toast(err.message, 6000); }
    }));
    $$("#job tr[data-id]").forEach((tr) => tr.addEventListener("click", (e) => { if (e.target.closest("a")) return; openDoc(+tr.dataset.id); }));
    bindDocLinks($("#job")); bindPreviews($("#job"), shownJ.concat(j.documents_before || [])); bindCompanies($("#job"));
    showView("job");
  }

  function bindDocLinks(root) { $$("a[data-doc]", root).forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); openDoc(+a.dataset.doc); })); }

  // ------------------------------------------------------------ upload (app -> Google Drive / folder)
  const uploadModal = $("#uploadModal"), uploadBackdrop = $("#uploadBackdrop");
  let pendingFiles = [];
  function closeUpload() { uploadModal.classList.remove("open"); uploadBackdrop.classList.remove("open"); }
  uploadBackdrop.addEventListener("click", closeUpload);
  $("#uploadClose").addEventListener("click", closeUpload);
  async function openUpload() {
    const targets = await api("/api/upload/targets");
    const sel = $("#uploadTarget");
    sel.innerHTML = targets.length
      ? targets.map((t) => `<option value="${t.id}" ${t.can_upload ? "" : "disabled"}>${esc(t.name)} (${kindLabel(t.kind)}${t.folder ? ": " + esc(t.folder) : ""})${t.can_upload ? "" : " — uploads not enabled (see Admin → Sources)"}</option>`).join("")
      : `<option value="">No connected source — add one in Admin</option>`;
    pendingFiles = []; $("#uploadFiles").value = ""; $("#uploadList").textContent = ""; $("#uploadResults").innerHTML = ""; $("#uploadStatus").textContent = "";
    $("#uploadGo").disabled = true;
    uploadModal.classList.add("open"); uploadBackdrop.classList.add("open");
  }
  $("#uploadBtn").addEventListener("click", openUpload);
  function setFiles(list) {
    pendingFiles = Array.from(list).slice(0, 20);
    $("#uploadList").textContent = pendingFiles.length ? pendingFiles.map((f) => `${f.name} (${(f.size / 1024).toFixed(0)} KB)`).join(" · ") : "";
    $("#uploadGo").disabled = !pendingFiles.length || !$("#uploadTarget").value;
  }
  $("#uploadFiles").addEventListener("change", (e) => setFiles(e.target.files));
  const dz = $("#dropzone");
  ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("over"); }));
  dz.addEventListener("drop", (e) => setFiles(e.dataTransfer.files));
  $("#uploadGo").addEventListener("click", async () => {
    const fd = new FormData();
    fd.append("source_id", $("#uploadTarget").value);
    pendingFiles.forEach((f) => fd.append("files", f, f.name));
    $("#uploadGo").disabled = true; $("#uploadStatus").textContent = `Uploading and reading ${pendingFiles.length} file${pendingFiles.length > 1 ? "s" : ""}… this can take a minute.`;
    try {
      const r = await api("/api/upload", { method: "POST", body: fd });
      $("#uploadStatus").textContent = "Done.";
      $("#uploadResults").innerHTML = r.results.map((x) => `<div class="upload-row">${x.ok ? (x.status === "done" ? "✅" : x.status === "pending" ? "⏳" : "⚠️") : "❌"} <b>${esc(x.name)}</b>
        <span class="muted">${x.ok ? (x.status === "done" ? `${esc(label(x.doc_type))}${x.counterparty ? " · " + esc(x.counterparty) : ""}${x.total != null ? " · " + money(x.total) : ""}` : x.status === "pending" ? "saved; will be read when a Claude key is set" : esc(x.error || label(x.status))) : esc(x.error)}</span>
        <span class="spacer"></span>${x.ok && x.doc_id ? `<button class="eye" data-preview="${x.doc_id}">👁 Preview</button> ${x.web_link ? `<a class="eye" href="${esc(x.web_link)}" target="_blank" rel="noopener">Open original</a>` : ""}` : ""}</div>`).join("");
      bindPreviews($("#uploadResults"));
      pendingFiles = []; $("#uploadFiles").value = ""; $("#uploadList").textContent = "";
      await refresh();
    } catch (err) { $("#uploadStatus").textContent = ""; toast("Upload failed: " + err.message, 7000); $("#uploadGo").disabled = false; }
  });

  // ------------------------------------------------------------ document reader badge (Ollama / Claude, reachable or not)
  const AI_CLASS = { connected: "good", ready: "good", model_missing: "warning", unreachable: "critical", no_key: "critical", key_invalid: "critical" };
  const AI_SHORT = { connected: "connected", ready: "ready", model_missing: "model missing", unreachable: "UNREACHABLE", no_key: "no key", key_invalid: "key rejected", unknown: "checking…" };
  let lastAiState = null;
  const aiTime = (iso) => iso ? new Date(iso).toLocaleTimeString("en-IE", { hour: "2-digit", minute: "2-digit" }) : "";
  /** Header badge + a toast whenever the reader's state changes (e.g. the Ollama PC goes to sleep or comes back). */
  function renderAi(l) {
    if (!l || !l.state) return;
    const cls = AI_CLASS[l.state] || "", who = { ollama: "Ollama", claude: "Claude", gemini: "Gemini" }[l.provider] || "AI";
    const b = $("#aiBadge");
    b.className = `ai-badge ${cls}`;
    const fb = state.config && state.config.llm_fallback ? { ollama: "Ollama", claude: "Claude", gemini: "Gemini" }[state.config.llm_fallback] : "";
    b.textContent = `AI: ${who} · ${AI_SHORT[l.state] || l.state}${fb ? ` · fallback ${fb}${state.config.gemini_key_count > 1 && state.config.llm_fallback === "gemini" ? ` (${state.config.gemini_key_count} keys)` : ""}` : ""}`;
    b.title = `${l.message || ""}${l.model ? ` · model ${l.model}` : ""}${l.checked_at ? ` · checked ${aiTime(l.checked_at)}` : ""}`;
    if (lastAiState && lastAiState !== l.state) {
      toast(l.ok ? `${who} is ${AI_SHORT[l.state]} again — documents can be read.` : `${l.label}: ${l.message}`, l.ok ? 5000 : 12000);
    }
    lastAiState = l.state;
  }

  // ------------------------------------------------------------ live refresh (new documents arriving from Drive)
  let lastVersion = null;
  async function pollVersion() {
    try {
      const v = await api("/api/version");
      renderAi(v.llm);
      if (lastVersion && v.version !== lastVersion && !v.sync_running) { toast("New documents arrived — refreshing"); await refresh(); }
      lastVersion = v.version;
    } catch (_) { /* logged out or offline */ }
  }
  setInterval(pollVersion, 20000);

  // ------------------------------------------------------------ documents
  /** Fetch /api/documents with the current period + toolbar filters and render the ledger table. */
  async function loadDocs() {
    const p = new URLSearchParams();
    if (state.range.from) p.set("from", state.range.from);
    if (state.range.to) p.set("to", state.range.to);
    const q = $("#docSearch").value.trim(); if (q) p.set("q", q);
    for (const [id, key] of [["docType", "doc_type"], ["docTreatment", "treatment"], ["docPay", "payment_status"], ["docStatus", "status"], ["docSource", "source_ref"], ["docFlag", "flag"], ["docOverhead", "overhead_group"]]) {
      const v = $("#" + id).value; if (v) p.set(key, v);
    }
    if ($("#docFlag").value === "to_check") {  // every document a rule marked for a look, the marks judged at view time included
      const r = new URLSearchParams(); if (state.range.from) r.set("from", state.range.from); if (state.range.to) r.set("to", state.range.to);
      state.docs = await api(`/api/documents/review?${r}`);
    } else state.docs = await api(`/api/documents?${p}`);
    const srcSel = $("#docSource");
    $("#docCount").textContent = `${state.docs.length} documents` + (srcSel.value ? ` in ${srcSel.options[srcSel.selectedIndex].textContent}` : "") + ($("#docOverhead").value ? ` · overheads: ${$("#docOverhead").value}` : "");
    $("#docTable").innerHTML = tableHtml([
      { key: "issue_date", label: "Date", render: (r) => r.issue_date ? fmtDate(r.issue_date) : r.modified_at ? `<span class="muted" title="No date was read from the document; placed by the file's date">~${fmtDate(r.modified_at.slice(0, 10))}</span>` : "—" },
      { key: "name", label: "File", render: (r) => `<div>${esc(r.name)}</div><div class="muted small">${esc(r.folder || r.source_name || "")}</div>` },
      { key: "doc_type", label: "Type", render: (r) => r.status === "done" ? esc(label(r.doc_type)) : r.status === "split" ? `<span class="chip" title="${esc(r.error || "")}">Workbook</span>` : `<span class="chip">${esc(label(r.status))}</span>` },
      { key: "treatment", label: "Counted as", render: (r) => r.treatment ? treatmentChip(r.treatment) : "" },
      { key: "counterparty", label: "Who", render: (r) => r.counterparty ? companyLink(r.counterparty) : "" },
      { key: "document_number", label: "Number", render: (r) => esc(r.document_number || "") },
      { key: "project", label: "Job", render: (r) => esc(r.project || "") },
      { key: "payment_status", label: "Paid?", render: (r) => r.payment_status && r.payment_status !== "not_applicable" ? statusChip(r.payment_status) : "" },
      { key: "net_amount", label: "Net", num: true, render: (r) => r.net_amount != null ? money(r.net_amount) : "" },
      { key: "total", label: "Total", num: true, render: (r) => r.total != null ? money(r.total) : "" },
      { key: "confidence", label: "", render: (r) => (notRead(r) ? `<button class="btn sm" data-manual="${r.id}" title="${esc(r.error || "Not read")} — type the figures in yourself">Enter by hand</button> ` : "") + (r.overridden ? `<span class="chip" title="${r.model === "manual" ? "Figures entered by hand" : "Edited by hand"}">${r.model === "manual" ? "by hand" : "edited"}</span> ` : "") + (r.duplicate_of ? `<span class="chip" title="The same invoice is also in the ledger as ${esc(r.duplicate_name || "another document")}; the figures count once">counted once</span> ` : "") + (r.flags && r.flags.length ? `<span class="flag" title="${esc(r.flags.join(", "))}">⚑</span> ` : "") + previewBtn(r) },
    ], state.docs, { rowAttr: (r) => `class="row-link" data-id="${r.id}"`, empty: "No documents match" });
    $$("#docTable tr[data-id]").forEach((tr) => tr.addEventListener("click", () => openDoc(+tr.dataset.id)));
    $$("#docTable [data-manual]").forEach((b) => b.addEventListener("click", (e) => { e.stopPropagation(); openDoc(+b.dataset.manual); }));
    bindPreviews($("#docTable"), state.docs); bindCompanies($("#docTable"));
  }
  let searchTimer;
  $("#docSearch").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadDocs, 250); });
  ["docType", "docTreatment", "docPay", "docStatus", "docSource", "docFlag", "docOverhead"].forEach((id) => $("#" + id).addEventListener("change", loadDocs));
  /** The Overheads card's row: the Documents view, this period, that group only. */
  function openOverheadDocs(group) {
    $("#docSearch").value = ""; $("#docStatus").value = ""; $("#docFlag").value = ""; $("#docType").value = ""; $("#docTreatment").value = ""; $("#docPay").value = ""; $("#docSource").value = "";
    $("#docOverhead").value = group;
    showView("documents"); loadDocs();
  }
  /** The Documents toolbar's source list (Admin's "View documents" / "N skipped" links arrive as /?source=ID&status=skipped#documents). */
  function fillSources() {
    const sel = $("#docSource"), keep = sel.value;
    sel.innerHTML = `<option value="">All sources</option>` + (state.config.sources || []).map((s) => `<option value="${s.id}">${esc(s.name)}</option>`).join("");
    sel.value = keep;
    if (sel.value !== keep) sel.value = "";
  }
  function applyDocLink() {
    const q = new URLSearchParams(location.search);
    if (!q.has("source") && !q.has("status") && !q.has("flag")) return false;
    fillSources();
    $("#docSource").value = q.get("source") || "";
    $("#docStatus").value = q.get("status") || "";
    $("#docFlag").value = q.get("flag") || "";
    history.replaceState(null, "", location.pathname + "#documents");  // the filters now live in the toolbar
    return true;
  }
  $("#exportCsv").addEventListener("click", () => {
    const cols = ["id", "issue_date", "due_date", "doc_type", "treatment", "direction", "counterparty", "document_number", "project", "category", "currency", "subtotal", "vat_amount", "total", "amount_paid", "payment_status", "name", "folder", "web_link", "summary"];
    const csv = [cols.join(",")].concat(state.docs.map((d) => cols.map((c) => { const v = d[c]; const s = v == null ? "" : String(v); return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; }).join(","))).join("\n");
    const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" })); a.download = "ledger.csv"; a.click();
  });

  // ------------------------------------------------------------ drawer
  const drawer = $("#drawer"), backdrop = $("#drawerBackdrop");
  function closeDrawer() { drawer.classList.remove("open"); backdrop.classList.remove("open"); }
  backdrop.addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") { if (viewer.classList.contains("open")) closeViewer(); else if (drawer.classList.contains("open")) closeDrawer(); else if (accountModal.classList.contains("open")) closeAccount(); else closeCompany(); } });

  const READER_NAMES = { ollama: "Ollama", claude: "Claude", gemini: "Gemini" };
  /** Options for "Re-read with": every reader with a key, the current one first; a photo/scan that Ollama skipped
   *  preselects the first reader that can see images, since sending it to Ollama again would skip it again. */
  function readerOptions(d) {
    const provs = (state.config.providers || []).filter((p) => p.ready);
    const needsVision = d.status === "skipped" && /vision reader/.test(d.error || "");
    const current = state.config.llm_provider;
    let pick = current;
    if (needsVision || current === "ollama" && /^image\//.test(d.mime || "")) pick = (provs.find((p) => p.id !== "ollama") || {}).id || current;
    return provs.map((p) => `<option value="${p.id}" ${p.id === pick ? "selected" : ""}>${esc(READER_NAMES[p.id] || p.label)}${p.id === current ? " (current reader)" : ""}${p.id === "ollama" ? " — text only" : ""}</option>`).join("")
      || `<option value="">No reader has a key yet</option>`;
  }

  /** Details drawer: inline preview + editable extracted fields (PATCH) + re-read (POST reprocess). */
  async function openDoc(id) {
    const d = await api(`/api/documents/${id}`);
    const m = state.meta;
    const manual = notRead(d) || (d.status === "processing" && d.source !== "demo");  // nothing was read: the person types the figures in while looking at the file
    const opt = (list, cur, allowNull = true, placeholder = "—") => (allowNull ? `<option value="">${placeholder}</option>` : "") + list.map((v) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(label(v))}</option>`).join("");
    const field = (name, type = "text", ph = "") => `<input name="${name}" type="${type}" value="${esc(d[name] ?? "")}" ${type === "number" ? 'step="0.01"' : ""} ${ph ? `placeholder="${esc(ph)}"` : ""}>`;
    const reason = d.error ? ` — ${esc(d.error.replace(/\.\s*$/, ""))}` : "";
    const why = d.status === "skipped" ? `The reader skipped this file${reason}.`
      : d.status === "error" ? `The reader could not read this file${reason}.`
      : d.status === "processing" ? "This file is being read right now." : "This file has not been read yet.";
    const manualPanel = manual ? `
      <div class="note manual" style="margin-top:12px">
        <b>${d.status === "processing" ? "Being read" : "Enter this document by hand"}</b> — ${why}
        ${d.status === "processing" ? "" : `<br>Handwritten or faint documents are often quicker to type in than to keep re-reading: look at the file below, fill in what it is and the amounts, then <b>Save</b>. The figures count in the dashboard straight away, are marked “entered by hand” and are never overwritten by a sync. If it is not a financial document at all (a note, a photo of the site), choose <b>Not a financial document</b> and it leaves the skipped list without counting anything.`}
      </div>` : "";
    const items = (d.line_items || []).length ? `<h3 style="font-size:13px;margin:14px 0 6px">Line items</h3>${tableHtml([
      { key: "description", label: "Description" }, { key: "quantity", label: "Qty", num: true, render: (r) => r.quantity ?? "" },
      { key: "unit_price", label: "Unit", num: true, render: (r) => r.unit_price != null ? money(r.unit_price) : "" },
      { key: "amount", label: "Amount", num: true, render: (r) => r.amount != null ? money(r.amount) : "" }], d.line_items)}` : "";
    drawer.innerHTML = `
      <div style="display:flex;justify-content:space-between;gap:10px;align-items:flex-start">
        <div><h2>${esc(d.name)}</h2><div class="muted small">${esc(d.folder || "")} · ${d.size ? (d.size / 1024).toFixed(0) + " KB" : ""} · modified ${esc((d.modified_at || "").slice(0, 10))}</div></div>
        <button class="icon-btn" id="drawerClose" aria-label="Close">✕</button>
      </div>
      ${manual ? manualPanel : d.status === "split" ? `<div class="note" style="margin-top:12px"><b>Workbook</b> — ${esc(d.error || "read sheet by sheet")}. The figures are on the sheet documents, not here. <button class="link-btn" id="showSheets">Show its sheet documents</button></div>` : d.status !== "done" ? `<div class="note" style="margin-top:12px"><b>${label(d.status)}</b>${d.error ? ` — ${esc(d.error)}` : ""}</div>` : ""}
      <iframe class="preview-frame" src="/api/documents/${d.id}/preview?embed=1" title="Preview of ${esc(d.name)}" loading="lazy"></iframe>
      <div class="small"><button class="link-btn" id="drawerPreview">Open large preview</button>${d.web_link ? ` · <a href="${esc(d.web_link)}" target="_blank" rel="noopener">${openWhere(d)}</a>` : ""}${d.counterparty ? ` · <button class="link-btn" data-company="${esc(d.counterparty)}">All documents from ${esc(d.counterparty)}</button>` : ""}${d.source === "demo" ? ` · <span class="muted">sample rendering of demo data</span>` : ""}</div>
      ${d.summary ? `<p style="margin:12px 0 4px">${esc(d.summary)}</p>` : ""}
      <div class="flagline">${d.not_trading ? `<span class="chip">not a trading cost: counted nowhere</span>` : ""}${d.treatment ? treatmentChip(d.treatment) : ""}${d.confidence != null ? `<span class="chip">confidence ${(d.confidence * 100).toFixed(0)}%</span>` : ""}${(d.flags || []).map((f) => `<span class="flag">${esc(label(f))}</span>`).join("")}${d.overridden ? `<span class="chip">edited by hand</span>` : ""}</div>
      ${d.duplicate_of ? `<div class="note" style="margin-top:8px"><b>Counted once.</b> This document doubles <button class="link-btn" data-open-doc="${d.duplicate_of}">${esc(d.duplicate_name || "another invoice document")}</button> (the same invoice: same number, or same file name, date or size with the same amount, from the same supplier; or a job-sheet row of an invoice document), so the dashboard counts that one and not this row. Set by hand with the editor's "Duplicate of" (blank = its own invoice).</div>` : ""}
      <form id="docForm">
      <dl class="kv">
        <dt>Type${manual ? " *" : ""}</dt><dd><select name="doc_type" ${manual ? "required" : ""}>${opt(m.doc_types, d.doc_type, manual, "Choose what this document is…")}</select></dd>
        <dt>Direction</dt><dd><select name="direction">${opt(m.directions, d.direction, manual, "Usual for the type (sales invoice = money in, receipt = money out)")}</select></dd>
        <dt>Counterparty</dt><dd>${field("counterparty", "text", manual ? "Customer or supplier name" : "")}</dd>
        <dt>Role</dt><dd><select name="counterparty_role">${opt(["customer", "supplier", "employee", "authority", "bank", "other"], d.counterparty_role)}</select></dd>
        <dt>Number</dt><dd>${field("document_number")}</dd>
        <dt>Issue date</dt><dd>${field("issue_date", "date")}</dd>
        <dt>Due date</dt><dd>${field("due_date", "date")}</dd>
        <dt>Currency</dt><dd>${field("currency", "text", manual ? "EUR" : "")}</dd>
        <dt>Net (ex VAT)</dt><dd>${field("subtotal", "number", manual ? "leave blank to work it out from the total" : "")}</dd>
        <dt>VAT</dt><dd>${field("vat_amount", "number")}</dd>
        <dt>Total</dt><dd>${field("total", "number", manual ? "amount including VAT" : "")}</dd>
        <dt>Amount paid</dt><dd>${field("amount_paid", "number")}</dd>
        ${full() ? `<dt>Payment status</dt><dd><select name="payment_status">${opt(m.payment_statuses, d.payment_status, manual, "Unknown")}</select></dd>` : ""}
        <dt>Category</dt><dd><select name="category"><option value="">—</option><optgroup label="Income">${m.income_categories.map((v) => `<option value="${v}" ${v === d.category ? "selected" : ""}>${label(v)}</option>`).join("")}</optgroup><optgroup label="Costs">${m.expense_categories.map((v) => `<option value="${v}" ${v === d.category ? "selected" : ""}>${label(v)}</option>`).join("")}</optgroup></select></dd>
        ${d.category === "overhead" || d.overhead_group ? `<dt>Overhead group</dt><dd><select name="overhead_group" title="What kind of running cost this is (the Overheads card's rows). Set by hand it is kept, whatever the rules say later."><option value="">—</option>${(m.overhead_groups || []).map((g) => `<option value="${esc(g)}" ${g === d.overhead_group ? "selected" : ""}>${esc(g)}</option>`).join("")}</select>${d.overhead_group_by === "hand" ? `<div class="muted small">set by hand</div>` : d.template_from && d.template_from.overhead_group ? `<div class="muted small">from ${esc(d.template_from.overhead_group)}</div>` : ""}</dd>` : ""}
        <dt>Job / site</dt><dd>${field("project")}</dd>
        ${manual ? "" : `<dt>Duplicate of</dt><dd><input name="duplicate_of" type="number" step="1" min="1" value="${d.duplicate_of || ""}" placeholder="id of the document this one doubles; blank = its own invoice" title="The id of the invoice document this file doubles (the number in its link). It then counts nowhere; blank means it is its own invoice, whatever the duplicate rule says."></dd>`}
        <dt>Counted</dt><dd><label class="checkline" title="Set by hand: a cost that is not the business trading (a property bought at auction, a personal purchase). It stays on file and in the lists, and counts in no total: no job, no overhead, no tile. Untick to count it again."><input type="checkbox" name="not_trading" value="1" ${d.not_trading ? "checked" : ""}> Not a trading cost: leave it out of every cost total</label></dd>
        <dt>Summary</dt><dd><textarea name="summary">${esc(d.summary || "")}</textarea></dd>
      </dl>
      <div class="actions">
        <button class="btn primary" type="submit">${manual ? "Save figures entered by hand" : "Save changes"}</button>
        ${manual ? `<button class="btn" type="button" id="notFinancialBtn" title="Mark as a non-financial file (note, photo, letter): it stops showing as skipped and counts nothing">Not a financial document</button>` : ""}
        ${d.web_link ? `<a class="btn" href="${esc(d.web_link)}" target="_blank" rel="noopener">${openWhere(d)}</a>` : ""}
        ${d.source !== "demo" ? `<span class="inline" style="display:inline-flex;gap:6px;align-items:center"><select id="reprocessWith" title="Which reader to use for this file">${readerOptions(d)}</select><button class="btn" type="button" id="reprocessBtn">Re-read</button></span>` : ""}
      </div>
      </form>
      ${items}
      <p class="muted small" style="margin-top:16px">${manual
        ? "Figures saved by hand are kept even when the file is re-synced. If you would rather let a model try, “Re-read” sends just this file to the reader you pick (Claude and Gemini read photos and scans; Ollama needs its vision model for those)."
        : "Saved changes are kept even when the file is re-synced. “Re-read” discards them and extracts the file again with the reader you pick — useful for a photo or scan that the text-only Ollama model skipped: send just that file to Claude or Gemini."}</p>`;
    $("#drawerClose").addEventListener("click", closeDrawer);
    $$("#drawer [data-open-doc]").forEach((b) => b.addEventListener("click", () => openDoc(+b.dataset.openDoc)));
    const sheetsBtn = $("#showSheets");
    if (sheetsBtn) sheetsBtn.addEventListener("click", () => { closeDrawer(); $("#docSearch").value = d.name + " ›"; $("#docStatus").value = ""; showView("documents"); loadDocs(); });
    const dp = $("#drawerPreview"); if (dp) dp.addEventListener("click", () => openPreview(d));
    bindCompanies(drawer);
    const savePatch = async (patch, okMsg) => {
      try { await api(`/api/documents/${id}`, { method: "PATCH", body: JSON.stringify(patch) }); toast(okMsg); closeDrawer(); await refresh(); }
      catch (err) { toast("Save failed: " + err.message, 6000); }
    };
    $("#docForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target); const patch = {};
      for (const [k, v] of fd.entries()) {
        if (["subtotal", "vat_amount", "total", "amount_paid"].includes(k)) patch[k] = v === "" ? null : Number(v);
        else if (k === "duplicate_of") patch[k] = v === "" ? null : parseInt(v, 10);
        else patch[k] = v === "" ? null : v;
      }
      patch.not_trading = fd.has("not_trading");  // an unticked box is absent from the form: sent as false, so clearing the mark counts the document again
      if (manual) {
        if (!patch.doc_type) { toast("Choose what this document is (Type) first", 5000); return; }
        if (patch.total == null && patch.subtotal == null && !["other", "delivery_note", "contract_agreement", "insurance", "certificate_compliance", "bank_statement", "tax_document"].includes(patch.doc_type)) { toast("Enter the total (or the net amount)", 5000); return; }
        for (const k of Object.keys(patch)) if (patch[k] == null) delete patch[k];  // blanks: let the server pick the usual direction, EUR, unknown payment
      }
      await savePatch(patch, manual ? "Saved — entered by hand, now counted in the dashboard" : "Saved");
    });
    const nf = $("#notFinancialBtn");
    if (nf) nf.addEventListener("click", () => savePatch({ doc_type: "other", direction: "none", payment_status: "not_applicable", summary: "Not a financial document (marked by hand)" }, "Marked as not a financial document"));
    const rp = $("#reprocessBtn");
    if (rp) rp.addEventListener("click", async () => {
      const prov = $("#reprocessWith").value;
      rp.disabled = true; rp.textContent = "Reading…";
      try { await api(`/api/documents/${id}/reprocess${prov ? `?provider=${prov}` : ""}`, { method: "POST" }); toast(`Document re-read with ${READER_NAMES[prov] || "the current reader"}`); await refresh(); openDoc(id); }
      catch (err) { toast("Failed: " + err.message, 8000); rp.disabled = false; rp.textContent = "Re-read"; }
    });
    drawer.classList.add("open"); backdrop.classList.add("open"); drawer.scrollTop = 0;
  }

  // ------------------------------------------------------------ sync & setup
  /** Sync tab: progress of the running sync (polled every 2 s while running), watcher status, run history. */
  function renderSync(st) {
    const pct = st.total ? Math.round((st.processed + st.skipped + st.errors) / st.total * 100) : 0;
    const c = st.counts || {};
    const runs = (st.runs || []).map((r) => `<tr><td>${esc((r.started_at || "").replace("T", " ").slice(0, 16))}</td><td>${esc(r.source_name || r.source)}</td><td class="muted small">${esc(TRIGGER[r.trigger] || label(r.trigger))}</td><td class="num">${r.total}</td><td class="num">${r.processed}</td><td class="num">${r.skipped}</td><td class="num">${r.errors}</td><td>${esc(label(r.status))}</td></tr>`).join("");
    const watched = (state.config.sources || []).filter((s) => s.enabled && s.connected);
    const enabled = watched.length;
    const watch = state.config.watch_interval_seconds;
    const watchWhat = watched.length ? watched.map((s) => `<b>${esc(s.name)}</b>`).join(", ") : "SharePoint / Drive";
    renderAi(st.llm);
    const l = st.llm || {}, lcls = AI_CLASS[l.state] || "", readBy = Object.entries(st.read_by || {});
    const reader = l.provider === "ollama" ? `Ollama · model <b>${esc(l.model)}</b> at <b>${esc(l.url)}</b> (your own server — documents never leave the network)`
      : l.provider === "claude" ? `Claude API · model <b>${esc(l.model || state.config.model)}</b>`
      : l.provider === "gemini" ? `Gemini API · model <b>${esc(l.model)}</b>` : "checking…";
    $("#syncPanel").innerHTML = `
      <div class="card" style="margin:0 0 14px;padding:12px 14px">
        <div class="sync-status">Document reader: ${reader}</div>
        <div class="sync-status" style="margin-top:4px"><span class="ai-badge ${lcls}">${esc(l.label || "Checking…")}</span>
          <span class="muted small" style="margin-left:8px">${esc(l.message || "")}${l.checked_at ? ` · checked ${aiTime(l.checked_at)}` : ""}${l.fallback ? ` · fallback: ${esc({ ollama: "Ollama", claude: "Claude", gemini: "Gemini" }[l.fallback] || l.fallback)}` : ""}</span></div>
        <div class="small" style="margin-top:8px">Figures in this ledger were read by: ${readBy.length ? readBy.map(([m, n]) => `<span class="chip ${m.startsWith("ollama/") ? "in" : m === "manual" ? "" : "pipe"}">${esc(m.startsWith("ollama/") ? "Ollama " + m.slice(7) : m.startsWith("gemini/") ? "Gemini " + m.slice(7) : m === "manual" ? "Entered by hand" : m === "jobsheet" ? "Job summary sheets" : m === "jobtable" ? "Turnover tables" : m)}: ${n} document${n === 1 ? "" : "s"}</span>`).join(" ") : "nothing read yet"}</div>
      </div>
      <div class="sync-status"><b>${esc(st.message || (st.running ? "Working…" : "Idle"))}</b>${st.current_source ? ` — ${esc(st.current_source)}` : ""}${st.current_file ? ` · ${esc(st.current_file)}` : ""}</div>
      <div class="progress"><i style="width:${pct}%"></i></div>
      <div class="sync-status">${st.running ? `${st.processed + st.skipped + st.errors} of ${st.total}` : ""} · read ${st.processed} · unchanged/skipped ${st.skipped} · errors ${st.errors}</div>
      <div style="margin:12px 0" class="small">In database: ${Object.entries(c).map(([k, v]) => `<span class="chip">${k === "split" ? "Workbooks read sheet by sheet" : esc(label(k))}: ${v}</span>`).join(" ") || "nothing yet"}</div>
      <div class="actions" style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn primary" id="syncNow" ${st.running || !enabled || !state.config.llm_ready ? "disabled" : ""}>Sync new &amp; changed files</button>
        <button class="btn" id="syncForce" ${st.running || !enabled || !state.config.llm_ready ? "disabled" : ""} title="Re-read every file, even ones already processed">Full re-read</button>
      </div>
      ${state.config.llm_ready && enabled ? `<p class="muted small"><span class="live-dot"></span>${watch > 0 ? `Watching ${watchWhat} for changes every ${watch >= 60 ? Math.round(watch / 60) + " min" : watch + " s"}${st.last_watch_at ? ` · last check ${new Date(st.last_watch_at).toLocaleTimeString("en-IE", { hour: "2-digit", minute: "2-digit" })}` : ""}. Each source is asked separately in every check, and only the one where something changed is synced. New files appear here automatically.` : "Automatic watching is off (Admin → Claude API)."}</p>` : ""}
      ${!state.config.llm_ready ? `<p class="muted small">No document reader yet — add a Claude API key in <a href="/admin#claude">Admin → Claude API</a>, or set LLM_PROVIDER=ollama in .env.</p>` : ""}
      ${!enabled ? `<p class="muted small">No connected sources yet — add a SharePoint / OneDrive folder, Google Drive or local folder in <a href="/admin#sources">Admin → Sources</a>.</p>` : ""}
      ${st.recent_errors && st.recent_errors.length ? `<h3 style="font-size:13px;margin:14px 0 6px">Recent errors</h3><ul class="small" style="padding-left:18px">${st.recent_errors.map((e) => `<li><b>${esc(e.file)}</b>: ${esc(e.error)}</li>`).join("")}</ul>` : ""}
      ${runs ? `<h3 style="font-size:13px;margin:14px 0 6px">Previous runs</h3><table><thead><tr><th>Started</th><th>Source</th><th>Started by</th><th class="num">Files</th><th class="num">Read</th><th class="num">Skipped</th><th class="num">Errors</th><th>Status</th></tr></thead><tbody>${runs}</tbody></table>` : ""}`;
    $("#syncNow").addEventListener("click", () => startSync(false));
    $("#syncForce").addEventListener("click", () => { if (confirm(state.config.llm_provider === "ollama" ? "Re-read every file with the local model? This takes a while." : "Re-read every file with Claude? This costs API usage for every document.")) startSync(true); });
    $("#syncBtn").disabled = !!st.running || !state.config.llm_ready;
    $("#syncBtn").title = state.config.llm_ready ? "Scan every connected source for new or changed documents" : "No document reader is ready — see Admin → Document reader";
    $("#syncBtn").textContent = st.running ? `Syncing ${pct}%` : "Sync now";
  }

  /** One line under a source on the Sync & setup tab: live progress of its part of a running sync, else "100% complete" with the last run's figures. */
  function sourceLine(s, st) {
    const nf = (n) => (n || 0).toLocaleString("en-IE");
    const live = st && st.running && st.sources && st.sources[s.id];
    if (live && live.phase === "listing") return `<div class="src-line small"><span class="live-dot"></span>Listing the files in this folder…</div>`;
    if (live && live.phase === "processing") {
      const p = live.total ? Math.min(100, Math.round(live.checked / live.total * 100)) : 0;
      return `<div class="src-line small"><div class="progress"><i style="width:${p}%"></i></div><span class="live-dot"></span><b>Syncing ${p}%</b> — ${nf(live.checked)} of ${nf(live.total)} files checked · ${live.to_read ? `${nf(live.to_read)} new or changed (${nf(live.read)} read)` : "no new or changed files so far"}${live.reading.length ? ` · reading now: ${live.reading.map(esc).join(", ")}` : ""}</div>`;
    }
    const r = s.last_run;
    if (!r) return "";
    if (r.status === "done") return `<div class="src-line small"><span class="pos"><b>✓ 100% complete</b></span> — all ${nf(r.total)} files checked · ${nf(r.processed)} new or changed read · ${nf(r.skipped)} unchanged or skipped${r.errors ? ` · <span class="neg">${nf(r.errors)} failed</span>` : ""} · finished ${new Date(r.finished_at).toLocaleString("en-IE", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" })}${TRIGGER[r.trigger] ? ` · started by: ${TRIGGER[r.trigger].toLowerCase()}` : ""}${r.files && r.files.length && r.processed ? `<br><span class="muted">Last files read: ${r.files.slice().reverse().map(esc).join(", ")}</span>` : ""}</div>`;
    const done = (r.processed || 0) + (r.skipped || 0) + (r.errors || 0), p = r.total ? Math.round(done / r.total * 100) : 0;
    if (r.status === "stopped") return `<div class="src-line small"><b>Stopped at ${p}%</b>${r.message && r.message !== "stopped by the admin" ? ` <span class="neg">(${esc(r.message)})</span>` : ""} — ${nf(done)} of ${nf(r.total)} files checked. The next sync carries on from here.</div>`;
    if (r.status === "failed") return `<div class="src-line small neg"><b>Failed at ${p}%</b> — ${esc(r.message || "")}</div>`;
    return "";
  }

  function renderSetup() {
    const c = state.config;
    const srcs = c.sources || [];
    const when = (iso) => iso ? new Date(iso).toLocaleString("en-IE", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "never";
    $("#setupPanel").innerHTML = (srcs.length ? `<div class="sources-mini">${srcs.map((s) => `<div class="row">
        <span class="chip ${s.kind === "local" ? "pipe" : "in"}">${kindLabel(s.kind)}</span><b>${esc(s.name)}</b>
        <span class="muted small">${s.kind === "local" ? esc(s.local_folder) : esc(s.account_email || "not signed in")}</span>
        <span class="spacer"></span>
        <span class="muted small"><a href="#" data-src-docs="${s.id}" data-status="done">${s.done_count} read</a>${s.skipped_count ? ` · <a href="#" data-src-docs="${s.id}" data-status="skipped">${s.skipped_count} skipped</a>` : ""}${s.error_count ? ` · <a href="#" class="neg" data-src-docs="${s.id}" data-status="error">${s.error_count} errors</a>` : ""} · last sync ${when(s.last_sync_at)}${s.kind !== "local" && s.connected ? ` · checked for changes ${when(s.last_change_check)} · last change found ${when(s.last_change_found)}` : ""}</span>
        <span class="status ${s.last_status === "ok" || s.last_status === "connected" || s.last_status === "ready" ? "paid" : s.last_status === "failed" ? "overdue" : "unknown"}">${label(s.enabled ? s.last_status : "disabled")}</span>
        ${sourceLine(s, state.lastSync)}
      </div>`).join("")}</div>` : `<div class="empty">No sources connected yet</div>`) +
      `<p class="muted small" style="margin:12px 0 0">Reader: <b>${esc({ ollama: "Ollama", claude: "Claude", gemini: "Gemini" }[c.llm_provider] || c.llm_provider)}</b> · model <b>${esc(c.llm_model)}</b>${c.llm_fallback ? ` · fallback ${esc({ ollama: "Ollama", claude: "Claude", gemini: "Gemini" }[c.llm_fallback] || c.llm_fallback)}` : ""} · <span class="${c.llm_ready ? "pos" : "neg"}">${c.llm_ready ? "ready" : "key missing"}</span> · currency <b>${esc(c.currency)}</b>${c.auto_sync_minutes ? ` · auto-sync every ${c.auto_sync_minutes} min` : ""}</p>`;
    $$("#setupPanel [data-src-docs]").forEach((a) => a.addEventListener("click", (e) => {
      e.preventDefault();
      fillSources(); $("#docSource").value = a.dataset.srcDocs; $("#docStatus").value = a.dataset.status || "";
      showView("documents");
    }));
    const tr = state.meta.treatments;
    $("#rulesPanel").innerHTML = `<table><thead><tr><th>Counted as</th><th>Meaning</th><th>Which documents</th></tr></thead><tbody>
      <tr><td>${treatmentChip("revenue")}</td><td>${esc(tr.revenue)}</td><td>Sales invoices the company issued (credit notes issued are subtracted)</td></tr>
      <tr><td>${treatmentChip("expense")}</td><td>${esc(tr.expense)}</td><td>Supplier bills, purchase receipts, payslips, expense claims (credit notes received are subtracted)</td></tr>
      <tr><td>${treatmentChip("pipeline")}</td><td>${esc(tr.pipeline)}</td><td>Quotes, estimates and proforma invoices sent to customers</td></tr>
      <tr><td>${treatmentChip("commitment")}</td><td>${esc(tr.commitment)}</td><td>Purchase orders raised, supplier quotes / proformas received</td></tr>
      <tr><td>${treatmentChip("payment")}</td><td>${esc(tr.payment)}</td><td>Receipts issued to customers, remittance advices</td></tr>
      <tr><td>${treatmentChip("none")}</td><td>${esc(tr.none)}</td><td>Bank statements, contracts, insurance schedules, certificates, tax forms, delivery notes</td></tr>
    </tbody></table>
    <p class="muted small" style="margin:10px 0 0">Figures are on an invoice basis (by document date), ${vatWord()} (the switch in the header changes that). Open any document to correct a reading — your correction wins over the automatic one.</p>`;
  }

  async function startSync(force) {
    try {
      const r = await api(`/api/sync?force=${force ? 1 : 0}`, { method: "POST" });
      if (!r.started) toast("A sync is already running");
      showView("sync"); pollSync();
    } catch (err) { toast(err.message, 6000); showView("sync"); }
  }
  async function pollSync() {
    clearTimeout(state.syncTimer);
    const st = await api("/api/sync/status");
    state.lastSync = st;
    renderSync(st);
    if (st.running) { state.wasSyncing = true; renderSetup(); state.syncTimer = setTimeout(pollSync, 10000); }  // every 10 s: the progress line, not a live feed
    else if (state.wasSyncing) { state.wasSyncing = false; await refresh(); renderSync(await api("/api/sync/status")); }
  }
  $("#syncBtn").addEventListener("click", () => startSync(false));

  // ------------------------------------------------------------ ask
  async function askQuestion() {
    const q = $("#askInput").value.trim(); if (!q) return;
    const btn = $("#askBtn"); btn.disabled = true; btn.textContent = "Thinking…";
    const local = state.config.llm_provider === "ollama";
    let syncing = false;
    try { syncing = !!(await api("/api/sync/status")).running; } catch (_) { /* the question still goes out */ }
    const t0 = Date.now();
    // a live timer: the local model on a small GPU takes 10-60 s, and far longer while a sync keeps it busy
    const tick = () => {
      const s = Math.round((Date.now() - t0) / 1000);
      $("#answer").innerHTML = `<span class="muted">Reading the ledger… ${s} s${local ? ` · asking Ollama (${esc(state.config.llm_model || "")}) on your own PC` : ""}${syncing && local ? `<br>A sync is running: the Ollama PC is reading documents at the same time and answers one request at a time, so this can take several minutes. Stop the sync (Sync &amp; setup) for instant answers.` : ""}</span>`;
    };
    tick(); const timer = setInterval(tick, 1000);
    try {
      const r = await api("/api/ask", { method: "POST", body: JSON.stringify({ question: q, date_from: state.range.from, date_to: state.range.to }) });
      clearInterval(timer);
      const by = r.reader ? `${READER_NAMES[r.reader] || r.reader}${r.model ? " " + r.model : ""}` : "";
      $("#answer").innerHTML = `${esc(r.answer)}<div class="muted small" style="margin-top:10px">Answered in ${r.seconds} s${by ? ` by ${esc(by)}` : ""} from ${r.documents} documents in the selected period.${r.note ? `<br>${esc(r.note)}` : ""}</div>`;
    } catch (err) { clearInterval(timer); $("#answer").innerHTML = `<span class="neg">${esc(err.message)}</span>`; }
    btn.disabled = false; btn.textContent = "Ask";
  }
  $("#askBtn").addEventListener("click", askQuestion);
  $("#askInput").addEventListener("keydown", (e) => { if (e.key === "Enter") askQuestion(); });
  $$(".suggestions button").forEach((b) => b.addEventListener("click", () => { $("#askInput").value = b.textContent; askQuestion(); }));

  // ------------------------------------------------------------ navigation, period, theme
  const VIEWS = ["clients", "client", "folder", "projects", "year", "overview", "money-in", "money-out", "job", "companies", "documents", "ask", "sync"];
  function showView(name) {
    if (!VIEWS.includes(name)) name = "clients";
    if (name === "job" && !state.job) name = "clients";
    if (name === "client" && !state.client) name = "clients";
    if (name === "year" && !state.year) name = "clients";
    if (name === "folder" && !state.folder) name = "clients";
    if (!full() && !SIMPLE_VIEWS.includes(name)) name = "clients";
    $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${name}`));
    $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.view === (name === "job" ? "projects" : name === "client" || name === "folder" ? "clients" : name)));
    const hash = name === "job" ? `#job=${encodeURIComponent(state.job)}` : name === "client" ? `#client=${encodeURIComponent(state.client)}` : name === "folder" ? `#folder=${encodeURIComponent(state.folder)}` : name === "year" ? `#year=${state.year}` : `#${name}`;
    if (location.hash !== hash) history.replaceState(null, "", hash);
    if (name === "documents") loadDocs();
    if (name === "companies") loadCompanies();
    if (name === "sync") pollSync();
    window.scrollTo({ top: 0 });
  }
  $$("#tabs button").forEach((b) => b.addEventListener("click", () => showView(b.dataset.view)));
  const hashView = () => {
    const h = location.hash.slice(1);
    if (h.startsWith("job=")) { openJob(decodeURIComponent(h.slice(4))); return "job"; }
    if (h.startsWith("client=")) { openClient(decodeURIComponent(h.slice(7))); return "client"; }
    if (h.startsWith("year=")) { openYear(+h.slice(5)); return "year"; }
    if (h.startsWith("folder=")) { openFolder(decodeURIComponent(h.slice(7))); return "folder"; }
    return h;
  };
  window.addEventListener("hashchange", () => { const v = hashView(); if (v !== "job" && v !== "client" && v !== "year" && v !== "folder") showView(v); });

  function applyPreset(p) {
    const now = new Date(); let from = null, to = null;
    if (p === "ytd") { from = `${now.getFullYear()}-01-01`; to = iso(now); }
    else if (p === "last12") { const d = new Date(now); d.setDate(d.getDate() - 365); from = iso(d); to = iso(now); }  // today less a year, to today
    else if (p === "lastyear") { from = `${now.getFullYear() - 1}-01-01`; to = `${now.getFullYear() - 1}-12-31`; }
    else if (p === "q") { const qm = Math.floor(now.getMonth() / 3) * 3; from = iso(new Date(now.getFullYear(), qm, 1)); to = iso(now); }
    else if (p === "vat" || p === "vatprev") {  // Irish bi-monthly VAT periods: Jan–Feb, Mar–Apr, May–Jun, Jul–Aug, Sep–Oct, Nov–Dec
      let y = now.getFullYear(), m0 = Math.floor(now.getMonth() / 2) * 2;
      if (p === "vatprev") { m0 -= 2; if (m0 < 0) { m0 = 10; y -= 1; } }
      from = iso(new Date(y, m0, 1)); to = p === "vat" ? iso(now) : iso(new Date(y, m0 + 2, 0));
    }
    state.range = { from, to, preset: p };
    $("#fromDate").value = from || ""; $("#toDate").value = to || "";
    $$("#presets button").forEach((b) => b.classList.toggle("active", b.dataset.range === p));
    leaveYear();
  }
  /** A preset or a typed date ends the year view: the year button goes quiet and the year's table gives way to the clients. */
  function leaveYear() {
    state.year = null;
    $$("#years button").forEach((b) => b.classList.remove("active"));
    if ($("#view-year").classList.contains("active")) showView("clients");
  }

  // ------------------------------------------------------------ a year's sheet, straight away
  function renderYearButtons(years) {
    years = (years || []).filter((y) => y <= new Date().getFullYear());  // a sheet for a future year is projections, not a period to pick
    $("#years").innerHTML = years.map((y) => `<button data-year="${y}">${y}</button>`).join("");
    $("#yearsLabel").hidden = $("#years").hidden = !(years || []).length;
    $$("#years button").forEach((b) => b.addEventListener("click", () => openYear(+b.dataset.year)));
  }
  async function openYear(y) {
    state.year = y;
    state.range = { from: `${y}-01-01`, to: `${y}-12-31`, preset: null };  // the whole app follows the year
    $("#fromDate").value = state.range.from; $("#toDate").value = state.range.to;
    $$("#presets button").forEach((b) => b.classList.remove("active"));
    $$("#years button").forEach((b) => b.classList.toggle("active", +b.dataset.year === y));
    if (!full()) { state.year = null; showView("clients"); await refresh(); return; }  // the cost tree: the year is a period, there is no turnover table to show
    showView("year");
    await refresh();  // renders the year table too (and the clients / jobs for that year behind it)
  }
  async function renderYear() {
    const y = state.year;
    let t;
    try { t = await api(`/api/year?${vatQuery(new URLSearchParams({ year: y }))}`); } catch (err) { toast(err.message, 6000); return; }
    const now = thisMonth();
    const tot = t.totals;
    const monthCols = t.months.map((m) => ({ key: m, label: `${monthLabel(m)}${m > now ? "<br><span class='muted small'>projected</span>" : ""}`, num: true,
      render: (r) => { const v = r._total ? tot.by_month[m] : r.months[m]; return v ? `<span class="${m > now ? "muted" : ""}">${money(v, false)}</span>` : ""; } }));
    const cols = [
      { key: "job_no", label: "Job", render: (r) => r._total ? "" : esc(r.job_no || "") },
      { key: "name", label: "Description", render: (r) => r._total ? `<b>${esc(r.name)}</b>` : `<a href="#" data-job="${esc(r.name)}">${esc(r.name)}</a>${r.on_sheet ? "" : ` <span class="muted small" title="Not on this year's sheet; turnover documents dated in the year">(documents)</span>`}` },
      { key: "budget_margin", label: "Quoted margin", num: true, render: (r) => r.budget_margin == null ? "" : `${r.budget_margin}%` },
      { key: "client", label: "Client", render: (r) => r._total ? "" : (r.client ? `<a href="#" data-client="${esc(r.client)}">${esc(r.client)}</a>` : "") },
      { key: "contract_value", label: "Total contract", num: true, render: (r) => r.contract_value ? money(r.contract_value, false) : "" },
      { key: "variations", label: "Variations", num: true, render: (r) => r.variations ? money(r.variations, false) : "" },
      { key: "contract", label: "Total", num: true, render: (r) => r.contract ? money(r.contract, false) : "" },
      ...monthCols,
      { key: "value", label: `Value ${y}`, num: true, render: (r) => `<b>${r.value ? money(r.value, false) : ""}</b>${!r._total && r.sheet_value != null && Math.abs(r.sheet_value - r.value) > 1 ? `<div class="muted small" title="The sheet's own Value column">sheet ${money(r.sheet_value, false)}</div>` : ""}` },
      { key: "gross_profit", label: "Gross profit", num: true, render: (r) => r.gross_profit ? money(r.gross_profit, false) : "" },
      { key: "carry_over", label: `Carry over to ${y + 1}`, num: true, render: (r) => r.carry_over ? money(r.carry_over, false) : "" },
      ...t.other_columns.map((k) => ({ key: `other:${k}`, label: esc(k), num: true, render: (r) => r._total ? "" : (r.other[k] != null ? money(r.other[k], false) : "") })),
      { key: "wih", label: "Work in hand", num: true, render: (r) => r.wih ? money(r.wih, false) : "" },
      { key: "docs", label: "Docs", num: true, render: (r) => r._total ? "" : String(r.docs) },
    ];
    const rows = [...t.rows, { name: "Actual / projected turnover by month", months: {}, value: tot.value, contract_value: tot.contract_value, variations: tot.variations, contract: tot.contract,
                               gross_profit: tot.gross_profit, carry_over: tot.carry_over, wih: tot.wih, other: {}, _total: true }];
    const future = t.months.filter((m) => m > now).reduce((a, m) => a + (tot.by_month[m] || 0), 0);
    $("#year").innerHTML = `
      <div class="card" style="margin-bottom:14px"><div class="card-head"><div><button class="link-btn" id="yearBack">← Clients</button><h2 style="margin-top:4px">Turnover &amp; work in hand ${y}</h2>
        <div class="sub">${t.sheet ? `The “${esc(t.sheet)}” sheet, every column, ` : ""}${t.rows.length} projects · all figures ${vatWord()} · months after this one are what the sheet projects</div></div></div></div>
      <div class="grid tiles">
        ${tile({ label: `Value ${y} (turnover)`, value: tot.value, sub: future ? `of which ${money(future, false)} projected` : "", cls: "hero" })}
        ${tile({ label: "Total contracts", value: tot.contract, sub: `contracts ${money(tot.contract_value, false)} + variations ${money(tot.variations, false)}` })}
        ${tile({ label: "Work in hand", value: tot.wih, sub: "contracts not yet turned over" })}
        ${tile({ label: `GP ${y} (sheet)`, value: tot.gross_profit, sub: tot.sheet_margin == null ? "" : `margin ${tot.sheet_margin.toFixed(2)}%` })}
        ${tile({ label: `Carry over to ${y + 1}`, value: tot.carry_over })}
      </div>
      <div class="card"><div class="table-scroll">${tableHtml(cols, rows, { rowAttr: (r) => r._total ? `class="total-row"` : `class="row-link" data-job="${esc(r.name)}"`, empty: `No turnover sheet or figures for ${y}` })}</div>
      <p class="muted small" style="margin:10px 0 0">Job, description, budget margin, client, contract, variations, total, the months, value, gross profit and carry over are the sheet's own columns${t.other_columns.length ? ` (so are ${t.other_columns.map(esc).join(", ")})` : ""}. Work in hand = total less everything turned over so far. Click a project for its page and documents, a client for its tree.</p></div>`;
    $("#yearBack").addEventListener("click", () => showView("clients"));
    $$("#year [data-job]").forEach((el) => el.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); openJob(el.dataset.job); }));
    $$("#year a[data-client]").forEach((el) => el.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); openClient(el.dataset.client); }));
    makeSortable($("#year"));
  }
  $$("#presets button").forEach((b) => b.addEventListener("click", () => { applyPreset(b.dataset.range); refresh(); }));
  ["fromDate", "toDate"].forEach((id) => $("#" + id).addEventListener("change", () => {
    state.range = { from: $("#fromDate").value || null, to: $("#toDate").value || null, preset: null };
    $$("#presets button").forEach((b) => b.classList.remove("active")); leaveYear(); refresh();
  }));

  function applyTheme(t) {
    if (t) document.documentElement.setAttribute("data-theme", t); else document.documentElement.removeAttribute("data-theme");
    try { if (t) localStorage.setItem("theme", t); else localStorage.removeItem("theme"); } catch (_) { /* ignore */ }
  }
  $("#vatBtn").addEventListener("click", () => {
    state.vat = state.vat === "incl" ? "excl" : "incl";
    try { localStorage.setItem("vat", state.vat); } catch (_) { /* ignore */ }
    applyVatLabels();
    toast(state.vat === "incl" ? "Showing every figure with VAT" : "Showing every figure before VAT", 3000);
    refresh().then(() => { if ($("#view-companies").classList.contains("active")) loadCompanies(); });
  });
  applyVatLabels();
  $("#themeBtn").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const osDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    const isDark = cur ? cur === "dark" : osDark;
    applyTheme(isDark ? "light" : "dark");
  });
  try { const t = localStorage.getItem("theme"); if (t) applyTheme(t); } catch (_) { /* ignore */ }

  // ------------------------------------------------------------ boot
  async function refresh({ config = true } = {}) {
    if (config) { state.config = await api("/api/config"); applyMode(); }  // boot already has it
    const p = vatQuery(new URLSearchParams());
    if (state.range.from) p.set("from", state.range.from);
    if (state.range.to) p.set("to", state.range.to);
    // the four are independent of each other: asked for together, not one after the other
    const [summary, clients, folders, years] = await Promise.all([api(`/api/summary?${p}`), api(`/api/clients?${p}`), api("/api/folders"), state.years ? null : api("/api/years")]);
    state.summary = summary; state.clients = clients; state.folders = folders;
    if (years) { state.years = years.years; renderYearButtons(state.years); }
    renderAll();
    renderClients();
    renderSetup();
    if ($("#view-documents").classList.contains("active")) loadDocs();
    if ($("#view-job").classList.contains("active") && state.job) openJob(state.job);
    if ($("#view-client").classList.contains("active") && state.client) openClient(state.client);
    if ($("#view-year").classList.contains("active") && state.year) renderYear();
    if ($("#view-folder").classList.contains("active") && state.folder) openFolder(state.folder);
  }

  async function init() {
    const me = await api("/api/auth/me");
    state.emailRequired = !!me.email_required;
    if (me.needs_setup) { location.href = "/admin"; return; }
    if (!me.role) { showLogin(); return; }
    hideLogin();
    renderUser(me.user);
    state.config = await api("/api/config");
    applyMode();
    lastVersion = state.config.version;
    state.meta = await api("/api/meta");
    setupFormats(state.config.currency || "EUR");
    $("#companyName").textContent = state.config.company;
    renderAi(state.config.llm_status);
    const srcs = state.config.sources || [];
    const nDrive = srcs.filter((s) => s.kind === "drive").length, nMs = srcs.filter((s) => s.kind === "m365").length, nLocal = srcs.length - nDrive - nMs;
    $("#sourceLine").textContent = (srcs.length
      ? [nMs ? `${nMs} SharePoint/OneDrive` : "", nDrive ? `${nDrive} Google Drive${nDrive > 1 ? "s" : ""}` : "", nLocal ? `${nLocal} folder${nLocal > 1 ? "s" : ""}` : ""].filter(Boolean).join(" · ")
      : (state.config.demo_loaded ? "Demo data" : "No sources connected")) + (state.config.code_updated ? ` · code ${state.config.code_updated}` : "");
    $("#sourceLine").title = "The sources connected, and when the code running here was last updated";
    const fill = (id, list, allowBlank = true) => { const sel = $("#" + id); const first = sel.options[0].outerHTML; sel.innerHTML = first + list.map((v) => `<option value="${esc(v)}">${esc(label(v))}</option>`).join(""); };
    fill("docType", state.meta.doc_types); fill("docTreatment", Object.keys(state.meta.treatments)); fill("docPay", state.meta.payment_statuses);
    { const sel = $("#docOverhead"); sel.innerHTML = sel.options[0].outerHTML + (state.meta.overhead_groups || []).map((g) => `<option value="${esc(g)}">${esc(g)}</option>`).join(""); }
    fillSources();
    if (!state.range.from && !state.range.to && state.range.preset) applyPreset(state.range.preset);
    const linked = applyDocLink();
    await refresh({ config: false });  // the config was just fetched above
    renderSetup();
    const total = Object.values(state.config.counts || {}).reduce((a, b) => a + b, 0);
    const wanted = linked ? "documents" : hashView();
    if (wanted === "job" || wanted === "client" || wanted === "year") { /* opened by hashView */ }
    else if (wanted && VIEWS.includes(wanted)) showView(wanted);
    else if (!total && full()) showView("sync");
    pollSync();
  }
  init().catch((err) => { console.error(err); if (!/sign in/i.test(err.message)) toast("Failed to load: " + err.message, 8000); });
})();
