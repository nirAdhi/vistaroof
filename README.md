# Roofing Ledger

Reads every invoice, receipt, quote, payslip and statement in your SharePoint / OneDrive folders and
Google Drives with Claude and gives the owner a live, verifiable picture of the business: revenue,
costs, profit, VAT, who owes what, per month, customer, supplier and job. Two-way sync: files added
in SharePoint or Drive appear in the ledger within minutes; files uploaded in the app are saved back
to SharePoint or Drive.

| Screen | URL | Who |
|---|---|---|
| Owner dashboard | `/` | any user account (email + password); admins too |
| Admin | `/admin` | accounts with the admin role, or the built-in admin password |

Documentation:

- **docs/PRD.md** — what the product does, requirements, bookkeeping rules, API, acceptance criteria
- **docs/DEPLOYMENT.md** — production setup (Docker + Caddy HTTPS or systemd), environment, backups
- **docs/SECURITY.md** — threat model, controls, findings fixed, residual risks, release checklist

## Quick start on a PC (evaluation)

1. Double-click `run.bat` (creates a virtual environment the first time).
2. Open <http://127.0.0.1:8000/admin>, create the admin password.
3. Admin → Claude API: paste the key, Test, Save. Admin → Company: name as printed on invoices.
4. Admin → Microsoft setup: enter the Entra app registration (instructions on the page), then
   Admin → Sources: Add a Microsoft 365 folder → paste the SharePoint folder link → sign in → the
   first sync starts. (Google Drive works the same way via Admin → Google setup.)
5. Admin → Users & security: create an account (name, email, password) for the owner and anyone
   else who should see the ledger. Admin → Data: remove demo data.

Admin login: either create the password in the browser on first visit, or put `ADMIN_EMAIL` and
`ADMIN_PASSWORD` in `.env.production` (or `.env`) and the app takes them at every start; the admin
then signs in with exactly that email and password.
Forgot a browser-created password? `.venv\Scripts\python -m app.reset_admin` (Docker:
`docker compose exec app python -m app.reset_admin`) clears it; `/admin` then asks for a new one.

Read-only by design: documents stay in SharePoint / OneDrive / Drive and are only read; the server
keeps the extracted figures, not the files (an opt-in switch under Admin → Data keeps copies for
faster previews). Untick "Allow uploads" on a source and the app never asks for write access.

The dashboard ships with demo data (including generated sample pages for previews) so it can be
explored before anything is connected.

## Look and feel

The dashboard and admin carry the Vista Roofing logo (`app/static/vista-logo.svg`, white variant for
dark mode, the shield alone as the favicon) and the brand gold `#cd9f2b` as the accent: gold fills
with black text for buttons, the active tab and progress bars, a darker gold for links so text stays
readable, light and dark themes (◐ in the header, or the system setting). Chart series keep their
own colour-blind-safe palette. The layout is built for phones too: below 1440 px the tabs take a row
of their own and scroll sideways, below 760 px the filters, tables, drawers and modals go full width.

## How syncing works (full read once, then changes only)

The first sync of a source lists every file and reads each one with the document reader. After that
nothing is re-read unless it changed: the watcher asks SharePoint / OneDrive / Google Drive for
*changes* every `watch_interval_seconds` (Admin → Document reader; default 120 s, minimum 10 s)
using their change feeds (Microsoft Graph delta / Drive changes). A check is one small request per
folder and costs no GPU or API usage; only a new or modified file is downloaded and read. Every
check asks each connected source separately and syncs only the one where something changed; the
Sync tab names the sources being watched, and each card shows when it was last checked and when
a change was last found. The
dashboard notices new figures within 20 s and refreshes itself. "Full re-read" re-reads everything
and is only for when the reader or its prompt changed.

A sync that starts by itself is one of these, and the Sync log (Admin → Sync log, and the Sync tab
on the dashboard) says which in its "Started by" column: a change reported by SharePoint / Drive, a
request queued behind the previous run (a Sync button pressed while one was running), the auto-sync
timer, or a fresh sign-in. A watch-triggered run re-lists the whole folder (a few minutes for
thousands of files) but only downloads and reads what changed, plus error rows that have not yet
used their three attempts.

The cards are synced top to bottom ("Sync all sources", the auto-sync timer and queued requests all
follow the card order); the ▲ ▼ buttons on a card move it, so the folder that matters most is read
first. Each source card in Admin has its own progress line. While its part of a run goes: a bar of files
checked out of the total, how many turned out new or changed (and how many of those are read so
far), the files being read right now and the last few read — so when the watcher picks up two new
uploads in a folder of thousands, the card says "2 new or changed" and names them, and it is plain
that the rest is only being checked, not re-read. When idle: **✓ 100% complete — all N files
checked · X new or changed read · Y unchanged or skipped · finished at …**, or "Stopped at 40%"
(the next sync carries on from there) or "Failed" with the reason. The Sync & setup tab on the
dashboard shows the same line per source.

Each source card in Admin shows how many of its files were read, skipped and failed; the numbers and
"View documents" open the dashboard's Documents tab filtered to that source (and status) — the tab
has an "All sources" selector for the same purpose. While a sync runs, every control on the source
cards is greyed out (a second Sync would only queue behind it; Edit / Remove / Disconnect would pull
the folder from under the run) until it finishes or is stopped.

**Workbooks with one record per sheet** (a job-costing workbook with a sheet per job, every sheet
from the same template) are read sheet by sheet: each sheet becomes its own document named
"Book.xlsx › Sheet" with that sheet's text as its preview, and the workbook row shows as *Workbook*
with a link to its sheet documents. The split happens when three or more sheets start with the same
line, or when the whole workbook is longer than one document can be (300,000 characters after
empty cells are trimmed).

**Job summary sheets are read without a model.** A sheet that starts with "JOB SUMMARY" (Vista's
job-costing layout: SITE / JOB NO, CONTRACT VALUE/SUM, VALUATION columns, INVOICED/PAYMENT with
"INVOICE AMOUNT Excl VAT", DATE and "PAID N/Y" rows) is parsed cell by cell (`app/jobsheet.py`):
every invoice column with an amount becomes a **sales invoice** document named
"Book.xlsx › 101 › Invoice 4" — net amount, invoice date, paid or unpaid (a `**Y` is paid less 20%
RCT tax, flagged), the site as the customer and "Site (job N)" as its project — so the dashboard's
revenue, monthly figures, top customers, Companies and the Jobs tab come straight from the sheet; the sheet document itself is the job record (type other, counts
nothing) with the contract value, final agreed figure, works to date per valuation and balance due in
its summary. Reader shown as `jobsheet`, confidence 100 %. A hand correction on an invoice row is kept
across syncs; a column removed from the sheet is removed from the ledger. The workbook row's note
says what was found ("279 separate sheets: 240 job summary sheets with 1,120 invoices, 31 of them
with nothing invoiced yet; 39 other sheets read by the document reader") so a short list can be
checked against the workbook. A job sheet a model read before the parser existed is parsed on the
next ordinary sync (no Full re-read needed); columns headed Total / Total Paid / Gross Due /
Retention Due are totals, not invoices, and an empty or 0.00 column is nothing invoiced.

**Turnover tables (one row per job) are read without a model too.** Vista's newer workbook layout
has a "Turnover and WIH <year>" sheet per year and a "Retention" sheet, each a table with a header row.
A year sheet reads Job | Description | Margin | Client | Total Contract | Variations | Total | one column
per month (Nov-20 … Dec-21) | Value | Gross Profit | Carry Over; the Retention sheet reads Job Nr |
Project | Client | Total Contract Value | Valuations to Date | Paid to Date | Current Due | Overdue |
Retention Due | note. `app/jobtable.py` recognises such a sheet by its header (columns by name, any
order, within the first 8 lines; a heading split over two cells — "Total Contract" in the line above
"/Carry Over", "Budget" above "Margin" — is read as one heading; unknown figure columns are kept in the
document's raw data) and turns every job row into documents: on a year sheet each month figure is a
**sales invoice** ("Book.xlsx › Turnover and WIH 2020-21 › C101 Bakers Yard › Nov 2020", the Client as
the customer, "Description (job 101)" as the project, dated the 1st of the month; a Turnover / Value
column without month columns is dated 1 January of the sheet's year), on any other sheet the row is the
job's record ("Book.xlsx › Retention › 101 Bakers Yard": contract value, valued to date, paid, due,
retention and the free-text note in its summary). Months are dated from the **sheet's name**, never from
the header's own year: a "2020-21" sheet whose months start at Nov runs Nov 2020 … Dec 2021, and a
"2023" sheet counts as 2023 even when its headers still say "Jan-22" (a sheet copied from the year
before keeps the old headers). "C101" on a year sheet and "101" on the Retention sheet are one job.
Totals lines ("Secured Work In Hand", "Actual / Projected turnover by month") have no job number and
are skipped. A figure typed as text ("4,100 ", "3 930", "(1,234)", "€ 500") is still a figure; a row
whose month cells give no figure at all but whose Value column has one counts that Value, dated
1 January, and keeps the month cells as written so the project page can show them next to the mismatch. Reader shown as `jobtable`. Every row the parser writes carries the parser's version
(`jobtable.PARSER_VERSION`); when the parser changes, the next sync reads every turnover workbook again
by itself, file unchanged, so a deploy never leaves rows read the old way (hand-corrected rows stay).
Turnover figures are not invoices, so they never count as money owed. The workbook row's note reads "8 separate sheets: 7 turnover tables with 240 job rows and
1,620 turnover figures". A year sheet's plain "Total" column right after Contract / Variations is the
contract total (the final figure, variations included) and its Margin column the quoted margin; both are
on the job's record.

**Costs land on their job (`app/jobs.py`).** Cormac's question is money *out* per job, split into
materials and labour, against the margin the job was quoted at. Supplier and subcontractor documents
quote the job number somewhere — "C266" in the invoice text, the file name ("C266 Fixfast inv 4471.pdf")
or the folder — so after every sync, re-read and hand edit the ledger looks for a job number in each cost
document's project text, file name and folder, and when the turnover workbook knows that job the
document's project becomes the job's own name ("Dutch Embassy (job 266)"). Failing a job number, the site code the sheet's own
description uses ("XYZ051", "QRS060": letters then digits, unique to one job) found in the document's
project, file name, folder, number or summary does the same. Failing both, the site the reader named
(or the file name or folder) is matched word by word against the sheets' descriptions, and the document
lands on a job only when exactly one description fits (every telling word of it present). What has none
of these sits under "(no client)"; the Clients page also counts the documents not read yet (error,
skipped, waiting) so missing invoices are not mistaken for missing links. Hand-corrected rows are left
as corrected. The Jobs tab then shows, per job and all
before VAT: client, contract (final), quoted margin, revenue, materials (materials categories), labour
(subcontractors and wages), other costs (hire, scaffolding, waste, fuel, …), gross profit and the real
margin with its gap to the quoted one. Every invoice is a cost whatever its payment status.

**The tree Cormac reads the workbook by: client → projects → documents.** The Clients tab (the home
page, `/api/clients`) lists every client of the turnover workbook with their projects' contracts, revenue,
materials, labour, gross profit and margin for the period. A client's page (`/api/clients?name=`, hash
`#client=`) shows its projects one row each as on the sheet — job, description, budget margin, contract,
variations, total, revenue, costs, gross profit, margin against the quoted one, carry over — the turnover
by month per project (by year when the period spans more than 14 months), the Retention sheet's valued /
paid / due / retention figures, and every invoice and cost linked with the client so far. A project opens
its own page (the Jobs tab lists them all). Costs with no job number sit under "(no client)". Within one
calendar year the list is exactly that year's sheet — as many projects per client as the sheet has — plus
the "(no project stated)" catch-all; for other periods a project is listed when it sits on a sheet of one
of the period's years or has documents in the period. Turnover is always the workbook's figures: a sales
invoice document on a job is listed with the job (as "Invoice") but adds nothing to its turnover, so a
2026 invoice for an old job never makes a 2026 project. Every tracker table sorts by any column on a
click of its heading, like a sheet. Within a year, a project's budget, budget margin and carry over come
from **that year's** sheet row only (a job listed again on a later sheet keeps its own figure per year;
nothing is borrowed from the Retention sheet or another year), and
the sheet's own Value column is carried along: wherever the app's month figures for a project do not add
up to it, the client's projects table and the project page say "sheet says …", so a stale or different
file is seen at once (tests/test_sheet_replica.py replays a year sheet laid out like the real one through the app). Picking a period preset or typing a date leaves the year
view and its button. **Work in hand** = the project's final contract less everything turned over so
far (every year's figures), per project, per client and for the company; the Clients page opens with
the company's standing — contracts, turnover in the period (and how much of it the sheet projects for
months to come), work in hand, costs, gross profit — and ends with the actual / projected turnover by
month per client, like the bottom line of the sheet.

**A year at a click.** The period bar lists the years the workbook has a sheet for (`/api/years`: only
years with a "Turnover and WIH" sheet, never a year from a mistyped date on a document, which the
job-sheet date parser now also rejects);
clicking one sets the period to that year and opens the year's table (`/api/year?year=`, hash `#year=`):
the "Turnover and WIH <year>" sheet with every column it has — job, description, budget margin, client,
total contract, variations, total, the twelve months (months after the current one marked projected),
value, gross profit, carry over to the next year, any column the app does not know under its own header —
plus work in hand, the costs on the job from the documents and the real margin, and the sheet's bottom
line (actual / projected turnover by month, total contracts, work in hand, GP and margin for the year).
A project opens its page, a client its tree.

**Simple by default: a project tracker, nothing else.** The dashboard is one tree. The Clients page is
one table for the period: client, projects, budget (the total contract, variations included), turned
over in the period, progress to date (turned over so far against the budget), remaining, invoices. A
client's page lists its projects with the sheet's own headings (Budget Margin, Total Contract / Carry
Over, Variation, Total, Value <year>, Gross Profit, Carry Over, then progress to date, remaining and
invoices; a column the sheet has nothing in is left out), then every invoice and document linked with
the client. A
project's page is its figures from the workbook (budget, variations, budget margin, turned over, progress,
remaining, GP, carry over, valued / paid / retention, turnover by month) and its invoices; its list also
carries every workbook row of the job that counts nothing ("Workbook row": the Retention row, or a year
row with no turnover figure) with the row's summary saying why, so the page tells the job's story rather
than showing an empty list. Every other document that names the job is there too, whatever it is: an
invoice or a cost with its figures, a delivery note or certificate ("Document", no figures), and a file
the reader could not read yet ("Not read yet", with its status), each with a link that opens the file
where it lives (SharePoint / Drive). The year buttons open that year's sheet in full.

**The cost tree (what the simple dashboard shows since 2026-12-14).** Cormac wants each job's costs and
nothing else: the Clients page lists clients with their projects, invoices and suppliers; a client's page
lists each project on its own with its invoices, suppliers, materials, labour, other and total costs,
nothing added up across projects (every job is a separate thing, even for one client); a project's page
shows its costs, the split, the suppliers and the costs by category, then the invoices behind them with
the documents that carry no figures and the files not read yet. Only the invoices received from
suppliers count: the invoices Cormac sent are not costs and are left out of the counts, the suppliers
and the figures (``sales_docs`` keeps their number for the full dashboard). A project's page also has
"Spend by supplier": per supplier the invoices, materials, labour, other and total (``by_supplier``).
Turnover, budget, progress, the workbook's rows and the year table stay behind Admin → Settings →
"Show the full dashboard"; in the cost tree a year button is just the period.

**The invoice's own total over the reader's figure.** The small reader misreads spreadsheet invoices
(a stated total read as a fraction of itself). When the document states its total on a line labelled Invoice Total,
Grand total, Total due, Amount due, Balance due or Total to pay, that figure stands (``textract.invoice_total``,
``extract.apply_text_total``), the net following it: the stated net line when there is one, the total less
the VAT the reader found, or the total itself under the reverse charge; flagged ``total_from_text``.
Rows read before get the same correction in the end-of-sync search (``db.apply_text_total``), hand-corrected
rows never. **One invoice, several sites.** A subcontractor's invoice with "Site: …" sections for two or
more sites, whose sections add up to the invoice's total (``textract.site_sections``, stored as
``site_split``), is on each site's job for that site's part — the figure counted once, each project charged
its share ("Invoice 19.11.2026.xlsx › Alpha Barracks Town"); a part naming no job stays with the invoice's
own job. In the cost tree a supplier's window shows what was spent with them net, nothing of VAT or
paid / unpaid.

**A total the reader gives must be written in the document.** The small reader invents figures on
some invoices (261,278 on an invoice whose VAT box reads 2,060.50). When the reader's total appears
nowhere in the document's text (``textract.amount_in_text``, any of the usual spellings) and the
document has no labelled total line, the document's own VAT box — a net line, a VAT line and a total
that add up (``textract.vat_triple``) — replaces the reader's figures (``total_from_text``); when the net
alone is written in the document the figures count by the net; when nothing can be taken from the
document the row is marked "Figure?" (``total_not_in_text``) so it is looked at. The same rule runs over
every invoice already read in the sync's text pass. **A supplier's window opened from a project** shows
that project's documents first ("on <job>"), with every document of that supplier, every job, a click
away.

**The doubtful ones go to the better reader by themselves.** With Gemini or Claude set as the fallback
reader, the sync's text pass sends every invoice whose figures the document does not confirm — the total
written nowhere in its text, or net and total implying a VAT rate that is not an Irish one — back through
that reader (``sync._doubtful``, ``reprocess(provider=…)``), and the closing message says how many. The
text checks also know "TOTAL PAYABLE", "Total EUR" and a VAT line reading "0% … 0.00" under the reverse
charge ("VAT payable by main contractor" counts as reverse-charge wording). Strong words in a supplier's
name settle its cost type over the reader's label (``categorise.name_category``: scaffolding, skips, hire,
insurance, accountants, fuel, construction / contractors / roofing → subcontractor), starred on the row,
weaker only than a category set by hand. The supplier's window gives the invoice itself most of the room.

**Several Gemini keys, the next taking over when one runs out.** Admin → Document reader → "More keys,
for when one runs out of quota" (one per line, each from its own Google account). The main key is tried
first; a key that answers 429 after the retries rests for an hour while the next key takes the same request
(``gemini.generate_pooled``, ``settings.gemini_keys``); a key Google rejects outright rests six hours and is
skipped; only when every key rests does the quota error come through, naming how long the first still
rests. The page shows each key masked with how long it rests. "Forget the extra keys" goes back to the
main key alone once the backlog is read. With one key nothing changes. The extra keys are stored
encrypted like the main one and travel only in the ``x-goog-api-key`` header.

**The client view (2026-12-22).** `/` is now a plain-language front end for the owner, written for a phone as much as a desk: Home, Jobs, Overheads, "Not on a job yet" and a search box, with a small Admin link and a "Full ledger" link (the whole dashboard, now at `/ledger`; old `/#job=…` links are sent there). Plain words only: no scan version, flag, treatment, file name, confidence or model name reaches it. Home greets by first name, shows four tiles (work in hand across the live jobs, spent this month split jobs / overheads, jobs at risk, decisions waiting), one card per live job sorted red → amber → green then by cost (status pill, "Budget spent" bar = cost to date ÷ cost budget, grey "Work done" bar = billed ÷ contract, cost so far of budget, forecast margin), the first three decisions and the overheads by group for the period; the period selector sits top right (last 12 months by default) and applies to the overheads and the invoice lists, while a job's figures are to date. A job's page (`/job/C270`) has the four figure cards, the two bars with one plain sentence built from the numbers ("Spending is 27 points ahead of the work done. At this rate the job finishes about €42,000 over its cost budget." / "Spending is in line with progress."), where the money went (Materials, Subcontract labour, Plant & hire, Other), the top suppliers, the latest ten invoices and a "Download job report" button (a one-page PDF written by `app/pdfreport.py`, no library). The status rule, with its thresholds under Admin → Settings → "Job status on the Home page": gap = budget spent % − work done %; green when the gap is at most 5 points and the forecast margin at least 10 %; amber for a gap of 6–15 or a margin of 0–10 %; red for a gap over 15, a negative margin or costs past the budget; a job with no budget gets a grey "No budget set". "Needs your decision" (`/inbox`) lists the invoices in a client's bucket, the ones whose reference fits several jobs ("Job?") and the sheets that could not be split, each with one question and two to four job buttons (the jobs its words name, the supplier's usual jobs with that client, the client's live jobs), an "Other job…" picker and "It's an overhead"; a tap links the invoice by hand (it survives every sync), shows "Linked to …" with Undo, and a reusable code ("ORDER 14") offers "Use this for all invoices with it", which writes the unit → job map. Every number links to the invoices behind it, and an invoice opens in an overlay preview. Endpoints: GET /api/home, /api/home/job?ref=, /api/home/job/report?ref=, /api/home/inbox, /api/home/search?q=, POST /api/home/unit-map. The monthly e-mail summary is not built yet. Second round (same day): "What for" and the inbox's question never show the reader's summary: the first line item that says something, else the job or site reference found in the text, else the category in plain words (`home.PLAIN_CATEGORY`), and a credit note reads "Credit note · …" under its supplier; the question names the invoice ("Acme Ltd invoice 123, 5 Dec 2026. Which of X's jobs is it for?") with the reference apart ("Ref: …"); the greeting uses Admin → Company → "Owner's first name" (`owner_first_name`), never a login name; a card or page with no forecast shows "Budget margin N%" from the sheet instead of a dash (the PDF too); the "Other job…" control is a type-to-search box listing the live jobs first, then the client's other jobs, then the rest, leaving out jobs finished more than twelve months ago (`home.picker_jobs`); and a test holds the card, the job page and the ledger's all-time figure to the cent, credit notes and split parts included (the ledger's period figure differs only by what is dated outside the period). Third round (same day): Home shows the over-budget and watch jobs first as job cards under "Needs attention" (or "Every live job is on track"), then the clients collapsed, one row each (name, live jobs, status dots, cost so far) that opens to the client's job cards; a client with one live job shows the job's name on its row and the row opens the job. The Jobs page groups by client by default, with a "By client / All jobs" switch remembered in the browser; under each client's cards a small arrow shows that client's finished jobs when it has any, and a client with one live job is again one row that opens the job. Fourth round (2026-12-23): a client's display name is fixed: stored the first time the job directory meets the client (the fullest spelling on its sheets, a note after a dash dropped) and never changed by a sync or a restart after that, editable under Admin → Data → "Client → display name" (`any spelling = Name to show`; a line deleted lets the rule choose again); a margin that is the sheet's is called "Quoted margin" everywhere, and an over-budget job never shows it (its card and page show the overrun instead, or no forecast); the client rows on Home and Jobs read "Cost so far €X of €Y · P%" from the live jobs' summed cost and cost budget (with a note when a job has no budget); the Jobs page starts every client collapsed on the same row as Home, with "Open all / Close all", and the "Watch and over budget" filter opens the matching groups. Names and the front end only: no figure changed.

**Fifth round (2026-12-23): fixes.** The "Back" links are real links (the page's parent: Home, Overheads or the job) with a listener that goes back in the browser's history when the page was reached from inside the app; the CSP (`script-src 'self'`) blocks `javascript:` URLs, and a test now refuses any `javascript:` URL or inline handler in the pages. The "Spent this month" tile and its list are one query, `home.invoices` (`GET /api/home/invoices?from&to&job&supplier&group&overheads`): every cost row by the ledger's own rules (a duplicate by number or file counted once, a statement or a flagged figure counting nothing, a credit note the other way, a split invoice as its parts, the net as the ledger takes it) across every job, every client's bucket and the costs on no job; the tile is the list's total, and "Cost so far" on a job's page opens the same query for the job. With `explain=1` an admin also gets the documents a plain read of the stored rows would list that the query leaves out or counts differently, each with the rule. Two more statuses: **Not started** (nothing billed, no supplier invoice) and **Costs incomplete** (the ledger's `costs_look_incomplete`, far more billed than spent) in place of "On track", on the cards, the job page and the PDF report. A job is live when what has been billed to the client (the sheet's months before this one) is short of the contract, never by the ledger's work in hand, which counts the sheet's later month cells (projections): a job on next year's sheet with nothing billed is live and "Not started", not finished; the tile's work in hand is contract less billed. A sync run row left `running` by a worker that went away (a deploy, a crash) is marked **Interrupted**, with the reason, at the next start-up and on a stop signal. The header's menu no longer wraps one link at a time (it keeps one line, and takes a whole row of its own below about 1100 px).

**Sixth round (2026-12-24): the duplicate rule and the live rule, corrected.** A reliably read document number decides whether two documents from one supplier are one invoice filed twice: the same number counts once, and two documents with different numbers are never duplicates, whatever their date, amount or file size (a supplier issues two credits on one day for the same amount against two invoices). The same file name, date or file size with the same amount makes a duplicate only when a number is missing or unreliable on either side: under three characters, no digit in it, a date, or the invoice's own amount in the number box (`analytics._reliable_number`). A job is live when it is on the latest year's sheet with what has been billed to the client short of the contract by more than one euro, or when a supplier invoice (never a credit note) came in the last three months. "Billed" is the sheet's months before this one; this month's cell and later ones are projections and never count as billing, so a job with nothing billed yet is live however full its projections, and a job absent from the latest sheet with no recent invoice is finished however short its billing stopped. The work in hand tile counts the live jobs only. `GET /api/admin/rule-changes` (read-only) lists every document the duplicate rule now counts differently and every job the live rule or the statuses now place or label differently, with the figures the rules read, for a before/after check on the stored data.

**Seventh round (2026-12-24): invoices with no job reference wait for a person.** An invoice that names no job and no client is not guessed onto a job and gets no suggestion: it sits in its own group at the foot of the inbox, "Waiting for <the owner's first name>" (count and total), with the "Other job…" box and "It's an overhead" only, and it counts in no job's costs, no overhead, no tile and no list until a person sets the job (`home.invoices` leaves the costs on no job out unless asked for them with ``waiting``; an overhead on no job is filed and counts). The explain output names them. A job set by hand is never changed by the app: not by a reference found later in the text (`jobs.link` skips hand-edited rows) and not by a split naming other sites (`_site_parts` keeps the whole invoice on the hand-set job).

**Eighth round (2026-12-24): line splitting corrected.** A line of a subcontractor's sheet names a job only by its C-number, its site code, the site's full name as the sheet spells it (its words run together or apart) or an approved alias in full (Admin → Data, "Job → site aliases", `C321 = St Fintas Lodge; Fintas Lodge`, `PUT /api/admin/site-aliases`); a single word of a name, a word spelt a little wrong, a product description, the supplier's or subcontractor's own name and the company's own name and address (Admin → Company, stripped from every line) name nothing, and a line carrying a telling word of another job's name names none. A figure with a leading zero or seven digits and more (a customer number, an account number) is no amount. A materials invoice is never split: its lines are products. A job number on the invoice's own reference lines beats any name on its lines: the invoice is that job's whole. A split is made only when two jobs or more are named and their parts, alone or with the lines naming no job, come to the invoice's net (failing a net, its total) to the euro; otherwise the reason is stored as the split note. The stored splits are not rewritten by a sync: `GET /api/admin/split-review` (Admin → Data, "Check the stored splits") lists every document the rules now would split differently, with its parts before and after, the reason, each job's share before and after and every job's cost before and after; `POST /api/admin/split-review/apply` ("Apply the changes", audited) writes them, hand-edited documents and documents with no stored text left alone. Documents synced after the deploy use the new rules as they are read.

**Ninth round (2026-12-24): "Check costs".** Every cost row on a job carries how it got there (`jobs.link_how`, the row's `how`, a split part's `how`): "hand" (set by a person), "sheet", "number" (a C-number in the reader's site, the file name, the folder or the document's own text), "code" (a site code), "alias" (an approved alias) or "name" (the site's full name alone, the one way a person has not confirmed; a split part stored by an earlier pass without a C-number in its site text counts as a name match). A job whose name-only part of the cost is above the threshold (Admin → Company, "Share of a job's cost matched by a site's name alone", setting `status_name_only`, 10 % by default) reads **Check costs** in place of On track, Watch or Over budget: no forecast margin, a grey bar, the text "Some invoices may belong to another job.", never counted in "Jobs at risk" (the tile's `check` count carries them). The job row and the job page carry `name_only_cost` and `name_only_share`; `GET /api/admin/rule-changes` has a `check_costs` part listing every such job with the label it read before, its cost, the name-only part and the share.

**Tenth round (2026-12-24): the Home page for the owner's overview.** Top to bottom: four tiles, each opening the list its figure is the sum of: "Left to bill" (the live jobs' contract less billed, split part billed / not started billing; opens `/jobs?view=billing`, the two tables with their totals), "Spent this month" (jobs and overheads; opens the month's invoices), "Jobs at risk" (confirmed over budget only; opens `/jobs?status=red`) and "Costs not on a job" (count and value of every cost on no job, a client's bucket and no client alike; opens `/invoices?unplaced=1`, `home.invoices(unplaced=True)`); a strip of the live jobs by status, each count a link to `/jobs?status=<status>` and the counts adding up to the live total; "Needs attention" with the confirmed over-budget and watch jobs only, else "No confirmed problems."; "Biggest amounts left to bill", the top five jobs with client, contract, billed and left; a Clients table (live jobs, contract value, left to bill, cost so far; a row opens `/jobs?client=<name>`); "Needs your decision" with three and "See all"; a footer with the last sync's time (`db.last_sync_at`, in the page cache's stamp) and "Billing counted up to the end of <last month>."; the colour key shows every status. The payload (`/api/home`) carries `tiles.left_to_bill`, `tiles.by_status`, `tiles.labels`, `tiles.not_on_job`, `top_left_to_bill`, `clients` (`home.client_rows`), `last_sync` and `billing_note`. The tiles are two to a row under 1100 px and one under 560 px; the tables scroll sideways in their own box on a phone. A test checks each figure against the list it opens.

**Eleventh round (2026-12-24): "Costs not on a job" follows the period.** The tile follows the Period selector (last 12 months by default; no all-time figure): its main figure is the period's costs with no job and no client, `home.invoices(waiting=True)`, the same rows as the full ledger's "costs not on a job" row without its overheads; its second line the costs whose client is known and job is not, `home.invoices(bucket=True)` (every client's "not yet on a job" bucket); each line opens exactly its invoices (`/invoices?waiting=1` / `?bucket=1` with the period, `/api/home/invoices` takes `waiting` and `bucket`), with the same total. `home.not_on_job_counts` is the one source: the tile, the menu badge "Not on a job yet" (the two counts together, within the period, `inbox_count`) and `/api/home/inbox` (now taking `from` and `to`; returns every item, the period's `count`, the `older` count and `not_on_job`). The inbox page shows the period's invoices first and puts the older ones behind "Show older invoices (N before …, €X)", nothing deleted or hidden for good. A test checks that the tile, the ledger row, the badge and the lists agree, within the period and all time.

**Twelfth round (2026-12-24): a cost that is not trading; everything spent this month; the check count on the at-risk tile.** Any document can be marked "Not a trading cost" by hand (the full ledger's document editor, a tick box; `PATCH /api/documents/{id}` with `not_trading`; the column `documents.not_trading`): it stays on file with its figures and in the lists of documents (the row reads "Not a cost", `_flags` adds `not_trading`), and counts in no total: not the job's cost, not the month, not the ledger, not the inbox (`analytics._money_build` treats it as a statement does); the admin's explain names it; the mark is a hand edit, kept through every sync, and unticked the document counts again. "Spent this month" is everything spent: `home.invoices(everything=True)` takes the costs on no job in too, and returns `not_on_job` (the buckets and the costs on no job, overheads apart) beside `overheads` and `jobs`, the three adding up to the total; the tile shows the three parts and opens `/invoices?everything=1`, whose rows carry their `kind` (job, overhead, bucket, waiting) and read "Overhead", "<Client> (no job yet)" or "No client". "Jobs at risk" at 0 reads "none confirmed · N jobs with costs to check" (and the watch count). Tests: the mark counts nowhere until cleared; the month tile equals its list and its three parts.

**Thirteenth round (2026-12-24): what the Period selector changes.** Home is in two groups. "Today" (the left column): "Left to bill", "Jobs at risk", the live jobs by status, "Needs attention", the biggest amounts left to bill and the clients, the jobs as they stand, the same whatever the period. "Costs in this period" (the right column, the Period selector beside its heading): "Spent" (was "Spent this month"; `tiles.spent`, `spent_jobs`, `spent_overheads`, `spent_not_on_job` from `home.invoices(date_from, date_to, everything=True)`), "Costs not on a job" and "Needs your decision", each tile naming its period ("Spent · last 12 months"), and the selector gains "This month". "All time" is all time from the start year in Admin (`read_from_year`, `home()` returns it as `start_year`), so it reads "All time (from 2025)". A test walks this month, the last 12 months, all time and chosen dates: the tiles, their lists and the badge agree, and "Today" does not change; the start year moves "All time" and its label.

**Fourteenth round (2026-12-24): simpler for the owner, display only.** The Jobs page is one table of the clients over every job, live and finished (Client, Live jobs, All jobs, Contract value, Billed to date, Left to bill), the most billed first, any heading sorting, the top 10 then "Show all clients" (`/jobs?all=1`), no coloured dots; a client opens `/client/<name>`, every one of its jobs in one table, live first (Job, Status, Contract, Billed, Left to bill, Cost so far; a finished job reads "Finished"), each row opening the job. Home shows "Costs incomplete" and "Check costs" as one status, "Costs being checked" (the strip count links `/jobs?status=incomplete,check`; the full ledger keeps the two apart), drops the colour key, lists the top five clients in the Jobs page's order with "See all", and puts the decisions on one line ("N invoices need a job, €X" with a Review button to the inbox). The inbox rows show the supplier, the date, the amount and the client with one "Choose job" button; the job buttons, the "Other job" search and "It's an overhead" open only on pressing it; an invoice over €5,000 reads its supplier, amount and the chosen job back and waits for "Yes, save" before anything is written (Cancel keeps it). All of it in home.js and home.css; `/client/{name}` is one more path of the client view. Checked headless at 1400 and 390 px.

**Fifteenth round (2026-12-25): Home rebuilt to the owner's example page.** The "Not on a job yet" menu badge counts this year's invoices on no job (`badge_count` on `/api/home`, the rows of the "Costs with no job yet" tile) whatever period a browser has saved; the Period selector on the inbox changes only that page. The client view shows "Costs being checked" in one blue. An admin sets a job's state on its page, Automatic (the rule decides), Live or Finished (`PUT /api/admin/job-state`, settings key `job_states`, audited as `job_state` with who and when); a hand-set state always wins and every sync keeps it. A finished job reads "Finished" when set by hand or billed out, "Finished?" with the unbilled amount when the rule finished it short; the Jobs page links "Check if finished" (`check_finished` on `/api/home`, two lists: "Finished, but not fully billed", largest unbilled first with the total, then "Fully billed, but still live" with the last supplier invoice date; the link counts both; hand-set jobs are in neither). A job short of the contract by less than the setting `finished_short_eur` (Admin → Company, €100 by default) is billed out: "Finished", off the list. Left to bill counts live jobs only, so setting a job Live adds its unbilled amount. The job page and the PDF report take their live state, state, label (`shown_as`) and billing figures from the same cards as Home and the client pages (`home._cards`), so every page agrees on each job; the report prints "Finished" / "Finished?" for a finished job. Backups: an application backup runs every day unless Admin → Data → Backups says otherwise (`BACKUP_EVERY_HOURS`, 24 by default, 0 = off); the default folder `<DATA_DIR>/backups` is made at start and `docker-compose.yml` binds it to `./backups` on the host (make it and `chown 1000:1000` it before the first start); the last good backup, the next one due and the last failure are recorded (`backup_last_ok`, `backup_last_name`, `backup_last_error`) and shown on that card. Scheduled backups (`app/nightly.py`): the database copy every night at `backup_db_time` (01:00), integrity-checked, kept `backup_keep_days` (14); the invoice files every night at `backup_files_time` (02:00), incremental (only new or changed files fetched), full on the first Sunday of the month and on the first ever run (every file fetched and checked); every distinct file once under `files/store/<sha256>` with a manifest per run under `files/manifests`, so any date restores by itself; retention keeps 14 daily and `backup_keep_monthly` (3) full backups and removes only stored files no kept manifest names; a run that failed or was stopped is written `ok: false` and counts for nothing; a run is refused while another backup runs or when it would leave under `backup_min_free_gb` (10) free; a sync is no reason: the database copy runs beside it (SQLite's online backup), and the files run asks the sync to pause between files (`sync.request_pause`, a runtime row `sync_pause` the sync reads before every file and every row of its reference pass, good for `PAUSE_GRACE` 180 s unless renewed, so a backup process that died releases the sync by itself), waits until it stands with no file in flight (`sync.is_paused`), fetches, and releases it whatever happened (`release_sync` in a `finally`), after which the sync carries on from the next file and the runs held meanwhile start (`sync.resume_held` from the scheduler); a run that could not start (another backup; a sync that reached no gap in `PAUSE_WAIT_SECONDS` 15 min, its pause request left standing so the next try finds it paused) is tried again every `RETRY_SECONDS` 15 minutes and the card shows "Waiting: …" (`backup_waiting`); an alert goes out when nothing has succeeded for 36 hours; Admin shows the last good database, incremental and full backup with size and file count, the next runs with the estimated size, the last failure, and has "Run incremental now" / "Run full now" (`POST /api/admin/backups/files/{inc,full}`); a backup folder that cannot be written is logged at start-up with the exact `chown` command and shown on the card; `python -m app.restore_backup --date YYYY-MM-DD --to <new folder>` restores that date into a new folder, never over live data. Display only; no figure, matching or stored
data changed. The header carries the company's own logo (`/static/vista-logo.svg`). Three tiles: "Left to bill on live
jobs" (part billed against not started), "Spent this year" (on jobs, overheads, not on a job yet, the three parts as one
bar) and "Costs with no job yet" (its share of the year's spending, the invoice count, a Review link to the inbox). Any
live job confirmed over budget or to watch sits above the chart. "Spent each month" is one request,
`GET /api/home/months?year=`, returning each month's jobs, overheads and not-on-a-job figures from the one query behind
"Spent" (so the twelve months add up to the year's figure), with the single invoices over a fifth of a month's spending
named under it (the rule replaces notes typed by hand), and the years with costs for the year selector, which replaces
the Period selector on Home (the other pages keep theirs). The chips narrow the chart to one series; a month opens its
split beside the chart, by mouse or keyboard. The live jobs list shows the amount and order by Left to bill, Contract or
Billed, narrows by status, and a row opens to its figures with an "Open job" link; the top clients by billing (all years,
live and finished) open to the client's live jobs with an "Open client page" link. `on_jobs=1` on `/api/home/invoices`
lists the rows on a real job alone (the "On jobs" part's own list). Every name is escaped; the page is built in
`static/home.js` and `static/home.css` under the unchanged security policy. Test: the months add up to the year's Spent
figure, each month's parts to its total and to the lists they open, the notable rule, the years offered.

**Fourteenth pass: the pairing past header words and a bare IBAN, place words set by hand (2026-12-22).** In a column-wise PDF the descriptions may sit between lone header words ("Invoice", "Description") and a bare IBAN, with the first amount's description last: a description must carry a plain word of its own (no header word, no digits), a bare IBAN ("IE29AIBK…") or an "Acc No" line is a bank line everywhere, and when more descriptions than amounts are left the ones naming a job pair first (`jobs._HEADER_WORDS`, `_BANK_LINE`). Admin → Data → "Job → extra place words" (`C260 = Navan`, PUT /api/admin/place-words, settings key `job_places`): the words join the job's `place`, so a word that is one job's name and another job's place names neither on its own; saving sends every money document through the text pass again (`db.mark_all_scan_stale`), and the readers' cached directory follows the map. Scan version 21.

**Thirteenth pass: the descriptions past the footer, a place word shared by two jobs (2026-12-22).** The pairing of a column-wise PDF reaches the descriptions wherever they come after the first amount line, past the sheet's own Gross Pay line, a date and its closing words ("Thank you for your business", "Payment due within 7 days"), which are no descriptions and no amounts (`jobs._FOOT_TEXT`, `_DATE_LINE`); the pairing runs on the raw lines before the sheet's own lines are dropped, by quantity over every description, then in order. A word of one job's name that another job's address (the job sheet's line under the site) or client's name carries too names neither job on its own: the directory keeps each job's `place` words, `unique_words` gives a word to a job only when no other job's name, address or client has it, and `by_site_name` names no job whose every word is a place word of another (`place_words`). A line naming such a word alone goes to "other lines". Scan version 20 re-runs the split over the stored rows.

**Subcontractor sheets split by line, twelfth pass (2026-12-22).** A line names a job by its site words run together too ("Park west" for a job spelt "Parkwest"), or spelt at least 80 % right ("Mochas" for "Mochta", "Castelknock" for "Castleknock"; words under five letters must be exact), still only when exactly one job fits; a line that also carries another client's name, or another job's word, names neither (`jobs.joined_words`, `close_word`, `other_clients_client`). A PDF whose text comes out column by column, the amounts first ("650,00€ 2.600,00€") and the descriptions after ("… x 4nr dormers"), is read as rows again: each amount-only line is paired with a description, by the quantity the unit price and total imply when a description carries it, else in order (`jobs._paired_lines`). A line that ends in a figure with a trailing € or EUR, or a Dutch thousands point, is an amount line; a line with IBAN, BIC, account, phone, VAT or PPS wording, or a run of seven digits or more, never is; the sheet's own Gross Pay / Total payable line neither. When the named parts fall short of half the net but the named parts and the lines naming no job add up to it, the split is made with the rest as "other lines" (left on the invoice's own job); the "Split?" reason then says what the unnamed lines came to. Scan version 19 re-runs the split over the stored rows.

**Overheads by kind (2026-12-22).** An overhead (category `overhead`: the suppliers the overhead template lists, kept out of every job's costs and out of "costs not on a job") carries a sub-group, one of Vehicles & fuel, Equipment, Premises & admin, Small tools & bins, Accommodation & safety, Insurance & professional, Finance & bank, Other overheads (`documents.overhead_group`, `app/overheads.py`). The group is defaulted, never read by a model: the supplier's name first (the words listed per group under `groups:` in the overhead template of `templates/suppliers.yaml`, which also recognise the supplier), then the cost category the reader gave before the template made an overhead of the document (fuel, travel → Vehicles & fuel; office, phones, utilities → Premises & admin; tools, waste → Small tools & bins; PPE → Accommodation & safety; insurance, professional fees → Insurance & professional; equipment purchase or hire → Equipment), then hotel words, else Other overheads. The Clients page's Overheads card lists one row per group with its net and invoice count; a row opens the Documents view filtered to that group (the toolbar's "Any overhead group" select). The document panel has an "Overhead group" dropdown; a group set by hand is marked `overhead_group_by = 'hand'` and is never overwritten, not by a re-read, not by the pass, not by a change to the rules. Every stored overhead document gets its group at start-up and at the end of every sync (`overheads.persist`, cheap, no reader; a hand-set category of overhead included, only the group is filled in); scan version 18 re-applies the templates so the new supplier words (tyres, fuel cards, parking, hire, hotels, the invoice-finance house …) make overheads of their invoices.

**A busy reader is not a failed file (2026-12-21).** A 5xx from Gemini that outlasts the retries, or a quota
answer, is not the file's error and no attempt is used up: the file goes back to pending as "waiting to retry", with a
growing pause before the next try (1, 5, 15, then 60 minutes), and a sync inside the pause leaves it alone. The
scheduler starts a sync of its own (trigger "retry") when a pause has passed, the source card counts the files waiting
with the next time, and "retry now" makes them all due at once. Files an older build put in error for such an answer
are requeued at start-up.

**A file's type from its own bytes (2026-12-21).** SharePoint serves a file it cannot classify as octet-stream, as
does a name without a known extension. Such a file is fetched and its first bytes decide: PDF, PNG / JPEG / GIF / WebP /
TIFF / BMP, a zip holding an Office or OpenDocument package, an OLE2 file (old Excel, Word, Outlook), a bare old-Excel
stream, or plain text. The type found stays on the document across listings. Bytes matching nothing known are skipped
as "unknown file type". Excel 97-2003 workbooks (.xls) are read through xlrd, sheet by sheet like .xlsx, and sort
first with the other workbooks.

**Excluded folders (2026-12-21).** Admin → Settings → "Skip folders whose name contains": a file whose folder path
carries one of the words is left unread with the reason "folder excluded". Blank means the default, the stems
"supersed, superced, superceed" (a superseded copy of a job-summary workbook read beside the current one would count
its jobs twice); "none" excludes nothing. Changing the words takes effect at the next sync without a download.

**Supplier templates (2026-12-20).** One small set of rules per supplier in ``templates/suppliers.yaml``: how to
recognise its documents (letterhead words, an invoice number prefix, a VAT number, an e-mail domain, an IBAN, the
reader's supplier name, a file name, the company's own name at the head), where the job reference sits (a labelled
box, a "Ref:" line; a leading delivery-note number stripped; values that mean no job), which labelled amounts are the
net, the VAT and the total (the last such line wins; ``vat_zero`` for a UK or EU supplier or a reverse-charge
subcontractor; ``cost_is: net`` when the total is after a deduction), which pages and lines to ignore (terms of sale,
a minimum-order clause, a line billed last time), when it is a credit note (a number prefix or pattern, wording; a
credit memo takes the job of the invoice it credits), its usual category (kept unless the lines say skip / waste),
an "Order confirmation" as a purchase order, wording that sends it to the "To check" list, the company's own sales
invoice as revenue, and the running-cost suppliers as ``overhead`` (shown apart as "Overheads" under the costs not
on a job). The first template whose match rules hold wins; it is applied on a fresh read after the text guards and
in the text pass over the stored rows (scan version 17); a template value overrides the reader, a hand edit
overrides everything. The document panel shows the template and where each value came from ("Job from Customer
Reference: C270 …"). The job reference is resolved in order: a job number → that job; a site name or code naming
one job → that job; one naming several → not linked, marked "Job?"; nothing → no job (the client's "not yet on a
job" list when the client is known). The file is reloaded when it changes, no rebuild; the Admin page's Data
section lists the templates loaded, the errors in the file, and how many documents each read. No client data in the
file: supplier rules only. **Unit → job map:** a client's unit bills name the unit or the order, not the job; the
Admin page's map (``CODE = C261`` per line, with the client) is looked up by the templates marked ``unit_map``: one
job → the job, several → split by line, none → the map's client, no job. Saving the map sends that client's
documents and those read with such a template through the text pass at the next sync. The map starts empty.
``GET /api/admin/templates`` and ``PUT /api/admin/unit-map`` behind it.

**Eleventh pass (2026-12-20).** When the pass repairs an invoice's net, the split by job that follows stands its
lines over the repaired net in the same pass, not the next. When no split is made, the reason is kept with the
document (``split_note``) and shown in its facts as "Split?": no text in the file, no jobs on the sheet yet, no
figure, no line naming a job, one job only (named, with its sum), or the parts (each job named with its sum)
fitting neither net nor total. ``GET /api/documents/{id}/text`` gives the text the pass read, so a "Split?" can be
checked line by line. The duplicate rule works across folders: the same supplier with the same number ("INVOICE
No." and the like stripped), or the same file name, date or file size with the same amount, is one invoice filed
twice. The hand-edited copy is kept, else the one read first; the other is marked and counts nowhere. A
``duplicate_of`` set by hand (the editor's "Duplicate of", or PATCH) stands, and one cleared by hand means its own
invoice, whatever the rule says.

**A figure over a million (2026-12-20).** No single supplier invoice runs to a million: a net above it is a number
on the page (an account, a reference) read as the amount. It is marked "Figure?" and "Needs review", left as read,
and counted nowhere until someone has looked; a hand-set figure counts. Judged on a fresh read, in the pass (scan
version 15) and at view time, so a stored row is out of the totals before the pass reaches it. The Documents tab's
mark filter has "Figure? — over a million", and the rows sit in the "To check by hand" list. A sane net under a
runaway total is the older case: the total is put back over the net.

**Not yet on a job (2026-12-20).** An invoice whose client is known but whose job is not gets a ``client`` by hand
(the document editor, "Set client…" on the "(no client)" page, or several at once). It then sits in that client's
"Not yet on a job" list on the client's page: counted in the client's costs, in no project's cost, margin, progress
or forecast, and no longer under "(no client)". A row is dragged onto a project (several at once with the
checkboxes), or moved with "Move to job…", "Move selected", or the suggested-job chip when the document's own text
or the supplier's other invoices name one of the client's jobs; a toast offers Undo. "Remove from job" on a project's
list sends an invoice back to the bucket. Setting the client marks the row hand-edited, so syncs and re-links leave
it. `PATCH /api/documents/bulk {ids, client?, project?}` moves several; `POST /api/documents/to-bucket {project,
suppliers, dry_run}` (admin) moves the invoices parked on a catch-all job by hand whose supplier matches a pattern
into the client's bucket — a dry run first, then `dry_run: false`.

**Tenth pass (2026-12-19).** A "Subtotal" line below the total corrects the net only when the difference is VAT
at an Irish rate; otherwise it is one section's subtotal (one site's share) and the invoice's net stands. Rows an
older pass gave such a net are put back to the reader's answer and judged again. The split of one invoice over
several jobs knows sections too: a site's name on its own line and its amounts below, and the lines are stood
over the net or the total, whichever they fit. A supplier's majority category (half or more of five invoices or
more) takes the odd invoice labelled otherwise, unless the invoice's own words carry its label ("skip", "waste"),
which also holds against the supplier-name rule. The Documents tab's mark filter has "To check by hand": every
document a rule marked, the marks judged at view time (duplicates, outliers) included, from
`/api/documents/review`; `/?flag=to_check#documents` opens it.

**Ninth pass (2026-12-19).** No figure is ever guessed from the largest amount on a page: the terms of sale carry
amounts too ("deliveries of less than 4,000.00 excluding VAT"), so an invoice with no totals box in its text is
marked for a look and counts nothing. A totals box dumped column by column with the line amounts above it pairs
its labels with the last amounts. A date the reader took month first ("01/04/26" as 4 January) is put right by the
document's own day-first dates. A site's name as the workbook spells a job is never the supplier; the letterhead
names the supplier instead. A subcontractor's invoice whose lines name several jobs is split by its lines, each job
its part and the rest with the invoice's own job (after the "Site:" sections rule). A category set by hand on one
of a supplier's invoices settles all of them, and the odd one out among five or more of a supplier's invoices
follows the rest.

**Eighth pass (2026-12-19).** A file named "credit note" is a credit note on a fresh read too, not only in the
backfill (a scanned credit note has no text to say so). The lost-decimal rule only fires on an impossible figure:
one bigger than any amount the document carries. A plausible figure is never shrunk, and rows an older pass shrunk
are judged again from the reader's own answer and put back when the rule no longer applies. Dutch amounts without
cents ("3.600,-") are amounts. The page with the totals box is always among the pages a small model sees, even when
the last page is terms. Net, VAT and total must add up: a net equal to the total beside a VAT figure makes the
total net plus VAT. A supplier who charges one VAT rate on nearly every invoice: a figure read as both net and total
is the gross, and the net is what that rate implies (marked). The ten-times outlier rule wants five of the
supplier's invoices on file, and a total under 5 among a supplier's hundreds is marked the other way. The Documents
tab has an "Any mark" filter (decimal restored, Figure?, figures made to add up...), and the API takes
`?flag=decimal_restored`.

**Seventh pass (2026-12-19).** A totals box a PDF dumped column by column — the labels on consecutive lines,
then the amounts on as many — is paired line for line before the label checks (``textract._pair_columns``),
and "Total ex. tax" is a net line. A reader's total written nowhere in the document while a hundredth of it is
written there is the decimal point lost: the document's figure stands, net and VAT shrink with it
(``decimal_restored``). A net of 0 against a total is no net: total less VAT, else the net the text's one VAT
rate implies (``net_derived``), else the total marked ``net_missing``. A total under 5 on a document full of
larger amounts, with no total line to take the real one from, is marked ``total_tiny``. "Credit note" or
"credit memo" in the file name makes a credit note of any money document, whatever the reader typed it (a bare
"credit" does not: a card receipt stays a receipt), and the text pass writes a changed sign. A supplier
invoice more than ten times the supplier's largest other invoice (three or more of theirs, above 1,000) is
marked ``figure_outlier`` and counts nothing until someone has looked — a hand-corrected row counts
(``analytics._flag_figure_outliers``). The same file name and amount from one supplier counts once
(``duplicate_file``). Scan version 11 runs the text rules over the rows read before.

**Backfill first (2026-12-18).** When the rules change (a new scan version), the rows read under the older
rules are put right before the reader reads anything new: a sync starts with the text pass over them
(``db.stale_scan_count``), then re-pairs and re-links, so the pages show the corrected figures while the
reader works through the backlog. At start-up every link is judged again by the current rules
(``main._relink_at_start``): a rule withdrawn takes its links away on deploy, not at the end of the next
sync. Hand-corrected rows are never touched by either.

**Sixth pass (2026-12-18).** The last page of a multi-page PDF always reaches the reader (the totals box
lives there), and "Total ex. tax" / "Total incl. tax" are read as the net and total lines. An invoice the
reader typed right but left with no figures takes them from its own text — the VAT box, else the labelled
total, else the largest amount with cents, marked a guess (``extract.fill_missing_figures``; nothing found
→ ``needs_review``). A stated "Total Net" below a total that was read as both net and total corrects a gross
read as net (``net_from_text``). A total above a hundred times the net, or above fifty million, is the
reader's digits running away: the net stands and the total is net plus VAT (``figures_fixed``). A credit
note is one by any of its wordings or "credit" in its file name. A supplier who charges VAT on nearly every
invoice and an invoice of theirs with none, under no reverse charge, is marked ``vat_missing_for_supplier``
("VAT?"): the figure stands, the invoice is looked at. All of it runs over the rows read before in the
text pass (scan version 10).

**Fifth pass (2026-12-17, late).** A re-read never replaces a figure the document confirms with a worse one:
when the earlier total is written in the text and the new one differs by more than half or has the other
sign, the earlier figures stay and the read is flagged ``reread_rejected`` (``extract.keep_good_figures``,
also over the text pass's corrections). A link no rule supports any more is dropped: the site the reader
itself named is kept in ``project_read`` the first time the job's name is written over it, so it stays
evidence, while a project that is a job's own name is this app's writing and is not — an invoice put on a
job by its client's name earlier comes off it at the next sync. A part of a multi-site invoice keeps its
site's job in the summary. "X trading as Y" / "X t/a Y" and "Y" are one supplier. Progress counts the
sheet's months before this month (this month's cell is still a projection). The company card on the
Clients page is the "not on a job" row, the same figure its page shows.

**Fourth pass (2026-12-17, night).** A file left in error by a reader's used-up quota goes back to waiting
at start-up (``db.requeue_quota_failures``) and is retried every sync while a fallback reader is set (the
keys take turns): nothing stays stuck on "QuotaExhausted". A job is never matched by its client's name:
the client's words are taken out of a job's site words (a job described as "Delta Air" for Delta Air has
no site words and collects nothing by name; the job code, the site code and the IKO customer reference
still place its invoices). "Billed to the client" is the turnover sheet's months up to today only: later
months are projections and the carry-over is still to bill, so progress is what has been billed, not the
whole year. A pass that places invoices bumps the ledger's version, so the pages refresh.

**Third pass (2026-12-17, evening).** A statement is judged first and last in the chain of guards, is
never a credit note whatever "credit" lines its ledger lists, carries sign 0 and a summary of its own, and
is skipped by the sums whatever else is on its row. Dutch and German amounts ("21.790,00", BTW, MwSt,
Subtotaal) are read as such (``textract._amount``, one parser); a labelled total that is a hundredth of
a reader's figure written in the document is a misread, not a correction (``total_mismatch``). An invoice
by its words whose figures sit in a column the text lost takes the largest amount with cents as its total,
marked a guess (``total_guessed``). "INVOICE # 163.00" is "INVOICE # 163". A negative net with no subtotal
is put right too. The cent a row shows is the cent the totals add. A re-read keeps the earlier read until
the new one lands: a reader's trouble is reported, never stored as the document's state
(``db.clear_override``).

**Second pass of the review (2026-12-17).** A statement is a statement whatever the reader typed it
(receipt, "other"): by its name ("Statement for …", eStatement, Statement_), by its head ("Customer
Statement", "Statement of account") or by its shape (dated lines with amounts under a Balance column:
``extract.looks_like_statement``); a credit note by its file name too. A total or net written on the line
after its label ("Total EUR" / "9,167.00") is read as one line (``textract._join_label_lines``), which is
how an invoice the reader typed as a document gets its figures. Net and total must carry the same sign
and the net cannot exceed the total; otherwise the total stands and the net is total less VAT
(``extract.sanity_figures``, ``figures_fixed``). A supplier left blank or set to a table header is taken from
the letterhead (``extract.letterhead_supplier``) when the e-mail domain and the number prefix say nothing.
Every figure a page shows is signed the same way the totals are (a credit note reads −106 everywhere), a
row written without its sign still counts, the workbook's own sheets are not documents of a job, and a
free-text site the reader wrote is not a job: it stays under "not on a job". Clients' name variants are
one client (``jobs.canon_client``). A job's page shows what has been billed to the client against the
contract; when far more has been billed than spent (progress − budget used > 30 points) the costs are
called incomplete and no margin is forecast; projects with fewer than three invoices stay out of the
client's weighted margin; "doubtful" replaces the reader's confidence beside a doubtful flag.

**Progress, forecast and "over budget" (review of 2026-12-16).** "Contract less costs so far" is only the
share not spent yet, so it is no longer a margin on any page. A project's progress is what has been billed
to the client on the turnover sheet against the whole contract (``pct_complete``); the cost forecast at
completion is supplier costs so far ÷ that progress; the forecast margin is (contract − forecast) ÷
contract, shown against the budgeted margin; "over budget" means costs so far above the budget's share
for the work done, not above the whole budget (``analytics._budget_cost``). A client's track record counts
only projects with invoices and weights the forecast margins by contract value. "Paid out" reads "Supplier
costs (billed)": invoices received, not payments made. One supplier's name variants are one line
(``jobs.canon_supplier``); a second document with the same supplier and invoice number is a duplicate,
counted once (``duplicate_number``); the rules' cost types are written back after every sync so every panel
shows the same one (``categorise.persist``, ``category_from_rules``); the reverse charge quiets "VAT?". An
invoice on no job gets a suggested job on the folder page — the job this supplier's other invoices went to
around the same date — and one click assigns it. "Last 12 months" is today less a year; a year chip is
shown only for years up to the current one; the account button reads "Account".

**The money going in is checked against the document (review of 2026-12-16).** Four guards run on
every read and, in the sync's text pass, on every document read before (``SCAN_VERSION`` 7): an invoice
typed as a "document", delivery note, quote or pro forma by the reader becomes a supplier invoice when its
text says invoice, its figures taken from its own total line or VAT box when the reader gave none
(``needs_review`` when none can be found); a credit note read as an invoice ("credit memo" in the text, a
number like SPCM-000777) becomes a credit note and is taken off; a supplier statement ("Customer
Statement" at the top, an aged-balance table) counts nothing whatever columns follow; the company's own
name, a table header ("Unit Vat Rate") or a job code in the supplier field is replaced by the supplier the
document's e-mail domain or invoice-number prefix was seen with before (``settings.learn_supplier``), else
cleared and flagged ``supplier_unknown``. Invoice numbers are text ("163.00" is "163"). A reader's quota
failure leaves the file waiting for the next sync, not in error. Every page uses the folders' "not read"
count; a client's and a project's page say how many files naming them are not read yet; the AI badge
names the fallback reader and its keys.

**A "quote" whose text says invoice is an invoice.** The reader calls an invoice a quote now and then.
When the document's own text carries an invoice number or date, a payment due date, an amount due,
"Total EUR" or "Total payable", and nothing in it says quotation, estimate, proposal, pro forma, tender
or "valid until", ``extract.quote_guard`` makes it an invoice — a supplier's with the money going out, or
the company's own with the money coming in — so its figures count; flagged ``type_from_text``. The same
verdict runs over the files read before in the sync's text pass (``db.set_type``), never on a hand-corrected
row.

**An invoice's type follows the money.** The small reader calls a subcontractor's invoice to the company
a "sales invoice" while saying the money goes out, and echoes "issued by the company to a customer" in
its summary — wrong on the page even though the figure was counted as a cost. ``extract.reconcile_type``
(every reader) makes a sales invoice with money out a supplier invoice and the reverse, rewrites the
summary and flags it ("type_from_direction"); "VAT to be applied by the principal contractor", "reverse
charge" or RCT in the text makes it a supplier invoice with money out whatever the reader said
("reverse_charge"). Rows read before the rule existed are put right at start-up
(``db.reconcile_invoice_types``), hand-corrected rows and the workbook's own rows left alone.

**Always before VAT, no paid / unpaid.** The cost tree is the actual cost: every figure is the invoice's
net line as read (the "Before VAT / With VAT" switch belongs to the full dashboard and is hidden), and
the paid / unpaid status — the reader's guess per invoice, or the job sheet's PAID row for the invoices
sent — is shown nowhere in it, not in the document window nor in the edit form. The "VAT?" marker stays:
it means the reader found only a gross total on that invoice and no net line, so the figure may include
VAT (subcontractor invoices under the reverse charge carry none; merchants' invoices do).

**Budgeted cost against the invoices: over or under, profitable or not.** The turnover sheet holds no
actual cost; its only cost figure is planned: Total × (1 − Budget Margin) for the whole contract
(``analytics._budget_cost`` → ``budget_cost``). The whole contract is the largest figure any year's sheet
gave the job (``contract_full`` in the job directory): a job carried into a later year is re-listed there
with only its carry-over as "Total Contract / Carry Over", and a budget worked from that sliver against
every invoice ever on the job can only come out over. A project with no supplier invoice in the years counted reads "no invoices
yet" with no margin, and is neither within nor over budget in the client's track record. A project's page
names the whole contract beside the year's carry-over when they differ. The Clients table labels the period's columns "(period)" and carries "Invoices to date (all time)"
beside the budget columns, so a client with invoices last year and none in the period does not read as a
contradiction. The budget columns on a client's
rows are labelled "(all time)": "Paid out to date" opens the project with All time selected so the invoices behind it can be
checked one by one, and when they add up to more than the whole contract the row says so — a loss on the
job, or an invoice linked to the wrong job. A client's project rows show that budgeted cost beside
what the supplier invoices on the project add up to so far (all time), what is left of the budget
(negative = over, with a bar), and the margin so far (contract less what suppliers billed) against the
sheet's budget margin. A project's own page keeps to the facts Cormac asked for (2026-12-15): the
sheet's contract and budget margin, what was paid out in the period and to date, the split, the
suppliers, and "Spend by month" — what suppliers billed each month, the running total, every invoice of
the month named with its preview, and a first row for the invoices dated before the period, named too,
so "paid out to date" can be checked invoice by invoice. The supplier table ends with a total row that
is the figure above it. A client's page and the Clients table carry the client's track record from its projects'
own figures, nothing pooled: how many projects are within or over the budgeted cost and the plain average
of their margins so far against the budgeted ones — the basis for deciding whether to take the next job
from that client.

**The fallback reader takes what the small model cannot.** With a second reader chosen in Admin →
Document reader (Gemini or Claude, its key saved), a file Ollama answers unusably (no JSON after its
retries, a 500, a repeat-limit abort) is handed to it, as photos, scans, slow files and an unreachable
Ollama already were; and the files already in error from the small reader ("RuntimeError: Ollama …",
connection errors) get one more go on the next sync, even after the sync had given up on them, so the
backlog of unreadable scans drains by itself once the fallback is set. A file the fallback fails on
too stays an error with the fallback's own message. The workbooks of a source are read first, on their
own, before the pool of other files, so the jobs they name are known when the invoices beside them are
read.

**Read documents from a year onwards.** Admin → Settings → "Read documents from … onwards": a file whose
folder path or date puts it in an earlier year ("Invoices/2023/…") is left unread, with no download and no
reader time, marked "before the start year", not counted as missing, and looked at again every sync so
lowering the year reads it. The year is a floor for the figures too (``analytics.start_year_floor``, applied
wherever documents are summed): a document dated before it — by its own date, else by its folder or file
date — counts nowhere, not in a job's paid out to date, not against its budget, not in the month table,
even when it was read before the year was set; the workbook's own rows always stay, so the jobs do. The
owner sees the latest jobs and their costs only. **A VAT rate that is not an Irish one** (net 250, total 375) is marked "VAT?"
on the row: the reader misread one of the two figures. **"Paid out to date"** on a project row is every
supplier invoice on it whatever its date; the budget columns work from it, while "Paid out" is the
period's.

**A cost type for every supplier invoice.** The small local reader often returns no cost category, which
put a job's whole spend under "Other". ``app/categorise.py`` fills the gap in two steps: the supplier's
own history (the category the same supplier's other invoices carry — a hand-corrected one first, then
the commonest the reader gave — so setting the category on one invoice of a subcontractor makes all of
their invoices labour), then words in the invoice (supplier name, file name, summary and, when the file is read or scanned, its own text: "membrane",
"slates", "battens" → roofing materials; "labour", "day work", "skilled felters", "subcontract" →
subcontractor; "scaffold", "hire", "diesel", "skip" → what they say; ``extract.category_from_text``,
flagged ``category_from_text``). An income category on a cost ("roof_installation") is the reader's
mistake and counts as no category. The supplier's name, the file name and the summary speak for every
category; the invoice's own text only for kinds of work and goods — every invoice carries a mobile number
and an address, so those never make a phone bill — and "VAT to be applied by the principal contractor",
"reverse charge" or RCT in the text makes it a subcontractor's invoice (labour) whatever roof words
describe the work, and makes its net the total (no VAT on it). A category guessed from the text does not
vote for the supplier and yields to the supplier's history once the reader or a hand edit has given one.
A supplier that is a person, not a company (two or three capitalised words, no company word:
``categorise.looks_like_person``), billing for "materials" is a subcontractor describing roof work in
roofing words: labour, starred as a guess; a category set by hand on any invoice of that supplier
overrides it.
A project's "Spend by month" opens with what was paid out before the period, so its running total and
"left of budget" agree with the figures at the top of the page. A row's cost type is shown under the supplier,
with a star when it was filled in this way; what nothing settles is shown as "not categorised" with the
hint to set it once.

**The company's own costs.** Under the clients table sits one card for the invoices and payments that
name no job (fuel, insurance, the office, hire with no job named): the company's running costs for the
period, split materials / labour / other and summed by category, kept apart from the projects so the
owner sees how the company is going without them muddying a job. Click it for the documents. The
clients table shows the costs on each client's jobs; a project's row and page show the costs on that
job (materials, labour, other), and every document row, read or not, has a preview (the PDF or image
itself, with what was read beside it) and the link to the file where it lives.

**Folders.** Under the clients table the Clients page lists every connected folder ("Invoices/2024",
"Invoices/Invoice Jan - Feb 2026" …) with how many files it holds, how many are read, how many of those
sit on a project and how many on none, and how many are not read yet. Click a folder for its files one by
one, the ones on no project first, each with the project it landed on, its figures and its link: the
answer to "is this folder considered, and where did its invoices go". A project's row and page also say
how many invoices it has and from how many suppliers (the names on hover / on the page). An invoice's own
text is searched for the job as well when the file is read: "Your ref: C242", "Job No 118-2" or
"Site: XYZ051" on a line that reads like a reference links it (a product code "C120" in a line of goods
does not); the references found are kept in documents.text_refs ("" once searched with nothing found).
Part of a site's name names the job too when it can name no other: "Alpha Barracks" in the text for a job
described as "Alpha Barracks Town" (two of three telling words), never when a second job fits. The Clients
table and a client's project rows carry "Not read yet": files whose name or folder names the job that the
reader has not read — invoices still to come, listed on the project's page. Files read before this existed are searched at the end of the next sync without the reader: the file is
fetched again and its text searched, cheap per file, until none is left (the sync's progress line says
"Finding job references in N files read before"). A source card also says why its files could not be
read, by reason ("Not read because: 1,200 × reader too slow …"), how many read files are not yet searched, and
has a "Find job references" button that runs only that search; the search also starts by itself, once per
source after the app starts, whenever the app is idle and a source has read files not yet searched. The site's name as the sheet spells it
("Alpha Barracks Town", two telling words or more, the job's alone) in the text names the job as well.
Workbooks are read before the other files of a source, so the jobs they name are known when the
invoices are read; a file read while no job is known yet is searched at the end of the sync instead. An
invoice copy that doubles a job sheet's invoice column (same net to the cent, dates close: app/dedupe.py)
is that job's invoice too, linked through the sheet row even when the copy names the job nowhere. A file
the search could not fetch stays unsearched for the next run, and the sync's closing message says how
many files were searched, in how many a job was found, and how many could not be fetched. No costs, profits or computed margins are shown for now: the figures
are the sheet's and the documents behind them, so the tracker can be read against the workbook; those
views come back as they are asked for. The dashboard is the Clients tab and its pages, with the period presets and the before / with VAT switch — nothing about payment status, VAT
periods, pipeline or cash owed: every invoice is a cost, paid or not, and VAT is the accountant's
business. Sync still runs (the Sync now button and Admin → Sources show its progress). Admin → Settings →
Dashboard → "Show the full dashboard" brings back Overview, Costs, Documents, Money in, Companies, Ask,
Sync & setup, Upload and the extra figures as they are asked for; nothing is deleted, only hidden.

**The Jobs tab is the home page and every job has its own page.** Cormac wants a project tracker, not
accountancy software: the Jobs tab opens first, and clicking a job opens its page (`/api/jobs?name=`):
contract (final) and quoted margin, valued / paid / due / retention from the Retention sheet, revenue,
costs split materials / labour / other, gross profit and the real margin against the quoted one, the
month-by-month figures and every document behind the costs (click a group chip to see only the materials
or only the labour; the eye opens the file).

**The client's files are only ever read.** A SharePoint / OneDrive source is connected read-only
(`Files.Read.All`, `Sites.Read.All`): the ledger never edits, moves, renames or deletes anything there, and
everything it works out (figures, which job a cost is on, hand corrections) lives in its own database.
The one exception is opt-in: ticking "Allow uploads" on a source asks for the create-files permission so
the dashboard's Upload button can add new files to that folder; it still never touches existing ones.

**Before VAT, by default; one switch for the whole app.** The "Before VAT" button in the header flips every
figure on every tab (summary, jobs, companies) to "With VAT" and back; the choice is remembered in the
browser and sent as `vat=incl` on the API calls. Before VAT is the default because VAT is the accountant's
business: the client is billed under reverse charge, supplier VAT is reclaimed, and figures only compare
from supplier to supplier and job to job without it. When a reader gives only a gross total,
the net and VAT are taken from the document's own text (`textract.vat_breakdown`: the subtotal and VAT
lines when they add up to the total, else the one VAT rate the document states, else a reverse-charge
document is all net); a document where that fails is flagged `vat_unknown` so it can be corrected by hand.
A supplier's **statement of account** (file name or heading says so) is never counted as an invoice
(flag `statement_not_invoice`): its invoices are counted from their own documents.

**Workbook layout (Admin → source card).** Auto-detect reads both layouts. When a folder holds both
the old per-job workbook and the new tables, the same job would be counted twice, so the card's
"Workbook layout" selector picks which one carries the revenue: *Job summary sheets* (turnover tables
still give job records, no revenue rows) or *Turnover tables* (job sheets still give job records, no
invoice rows). Changing it queues the source's workbook and sheet rows for re-reading and starts a
sync of that source; hand-corrected rows are kept. A source with no JOB SUMMARY sheet anywhere has
nothing to double count, so its turnover tables are counted whatever the selector says. **Older copies
of a workbook count nowhere:** when two workbooks, in one source or in two, carry a sheet of the same
name (a "Superseded copies" subfolder, a saved-as copy, the same workbook connected from two folders;
"Turnover & WIH 2026" and "Turnover and WIH 2026" are the same name), only the most recently modified
workbook's rows count; the others stay in the Documents list but in no figure. **A job sheet's invoices
on a job the turnover workbook covers count nowhere either:** the old job-costing workbook's JOB SUMMARY
sheets list the same jobs with their invoice columns; a job that has month figures from a "Turnover and
WIH" sheet keeps those invoice rows as evidence ("Invoice", listed with the job, in no figure), so the
job's value is the sheet's and not the sheet's plus what was invoiced. A job the turnover workbook has
not got keeps its job sheet's invoices as its turnover. The Retention sheet's wording and Client column
name a job and its client; a job sheet (whose "customer" is the site) only fills what they left empty. A project page names
the workbook behind every month figure ("Book.xlsx › sheet › job › month"), so a figure that comes
from the wrong file is seen at once. **One name per job:** a job spelt differently on
different sheets ("XYZ051" on a year sheet, "XYZ 051" on the Retention sheet) is one job, named as the
Retention sheet names it, and every workbook row and invoice of it is filed under that one name.

Previews of spreadsheets are HTML grids (`app/sheetview.py`), not text dumps: the workbook row shows
every sheet with a sheet list, a sheet document its sheet, and a job summary sheet opens as a page —
job and site, contract value / cost / mark-up / margin, final agreed, balance due, an invoices table
(date, net excl VAT, paid) and a valuations table (works to date, increase, retention, date) — with the
invoice row the owner opened highlighted and the raw grid underneath. Cell values are written as a
person would (36672.21, not 36672.21000000001; dates without a midnight time) both in previews and in
what the reader and the job-sheet parser see.

**Counted once.** When the same invoice is in the ledger twice — a job-sheet row and the invoice PDF from
the Invoices library — the sheet row is marked as a duplicate of the PDF (`app/dedupe.py`: same net
amount to the cent, and dates within 60 days or the PDF naming the site) and the dashboard counts the
PDF only; the row stays in the Documents list with a "counted once" chip that links to the PDF. The
marks are recomputed after every sync, re-read and hand edit, so a deleted PDF or a corrected amount
takes effect at once; the Sync tab's totals report how many rows are counted once. A sheet deleted from the workbook is removed on the next sync; a changed
workbook re-reads its sheets; hand entries on a sheet document are kept. A two-sheet statement or
an invoice with a "Rates" sheet stays one document. A job summary sheet is read as type *other*
with the site and job number as the job, the contract value as the total and a one-line summary
(contract value, cost, gross profit, balance due), so it never counts as income or spend. A single
file still too long to read is skipped with that reason: enter the figures by hand, or save the
relevant sheet as its own file.

## Speed: the worker process, the page cache, the stored text (2026-12-22)

In the Docker image (`SYNC_WORKER=1`) the sync, the file reading and the readers run in a separate
low-priority process, `app/worker.py`, which the web process starts and restarts if it dies. The web
process never reads a file: every Sync, Stop, "Find job references" and "Re-read" button writes a
request row (table `worker_requests`) that the worker takes within a second, and the worker writes
its progress and a heartbeat (table `runtime`) that the Sync tab and the source cards read. A page is
answered while files are read, because no page waits on the reader. Without the variable (a PC
evaluation, the tests) everything runs in the one process as before.

The read-only pages (Home, a job's page, the inbox, Clients, the summary, folders, years, a job's
ledger page) come from a server-side cache keyed by the ledger's version, the settings that shape the
figures and the signed-in role. A hand edit, a read file or a new budget moves the version and drops
the whole cache, so no stale figure is served; while a sync runs, the worker moves the shared
version at most every five seconds, and the web process does the pages' groundwork (the document
list, its categories, the job directory, the inbox) in the background right after each change, so
the next page is a cache hit or close to one. The ledger loads its four requests together and polls
the sync every 10 s. On a synthetic ledger of 9,800 documents and 300 jobs, Home went from 2.2 s to
under 20 ms from the cache and under 1 s built anew; every figure is the same to the cent
(`/api/admin/figures` lists every job's figures and the Home cards, to save before a deploy and
compare after it).

Each read file's own text is kept (table `document_text`), so a pass over the stored rows (a scan
version bump) reads the text from the database instead of fetching and parsing every file from
SharePoint again: the "hours-long sync after a deploy" was that fetch. Files read before this
exists are fetched once more, on their next pass, and kept from then on.

## When the reader is off (and email alerts)

Every figure lives in the app's own database, so the dashboard, documents, companies, previews and
hand edits keep working when the document reader is unreachable — the Ollama PC switched off, a
Claude or Gemini key out of credit. Only *reading new files* pauses: new documents wait as *pending*
and the next change check reads them once the reader is back; nothing has to be re-synced.

Admin → Alerts sends an email (SMTP: Microsoft 365, Gmail or any mail server; the password is stored
encrypted) when the reader goes down or comes back and when a sync is stopped because a reader
could not be used. The same alert is not repeated within an hour; a recovery is always sent; "Send
test email" checks the settings. Initial values: `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY`,
`SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `ALERT_TO` in `.env`.

## Backups (Admin → Data → Backups)

Two kinds, written to a folder on the server — point it at a mounted USB / external drive — and
also downloadable as a zip to save on a drive attached to your own PC:

| | Application backup | Full backup |
|---|---|---|
| Contents | `ledger.db` (every figure, setting, source, user; secrets stay encrypted), `documents.csv`, `summary.json`, `manifest.json` in one zip | The same zip under `app/` plus every document file fetched again from SharePoint / OneDrive / Drive / local folders under `files/<source>/<folder>/<name>` |
| Takes | seconds | minutes to hours (one download per file; nothing on the sources is changed) |
| Schedule | every N hours (`backup_every_hours`), keeping the newest `backup_keep` | on demand, with progress and Stop |
| Restore | stop the app, replace `data/ledger.db` with the one in the zip, start | same; the `files` tree is a plain copy of the folders |

`BACKUP_DIR` / `BACKUP_EVERY_HOURS` / `BACKUP_KEEP` in `.env` give the starting values;
`BACKUP_ROOTS` can confine where backups may be written. Backups are listed, downloadable and
deletable from the same card; only files matching the app's own naming pattern are ever touched.

## Which model reads the documents (Ollama, Claude or Gemini)

The reader is chosen under Admin → Document reader (default from `LLM_PROVIDER` in `.env`;
`ollama` when unset). A second reader can be named as the fallback.

| | `ollama` (default) | `claude` | `gemini` |
|---|---|---|---|
| Where the content goes | A self-hosted Ollama server on your network; nothing leaves the LAN | The Anthropic API | The Google Gemini API |
| Reads | Text PDFs, Excel, Word, LibreOffice (.odt/.ods), text/CSV (text is extracted first, `app/textract.py`); photos and scanned PDFs too when `OLLAMA_VISION_MODEL` names a vision model (e.g. `qwen3-vl:2b`) | Everything, incl. photos and scanned PDFs | Everything, incl. photos and scanned PDFs |
| Needs | `OLLAMA_BASE_URL`, `OLLAMA_MODEL` (e.g. `qwen2.5:3b`) | A Claude key (Admin) | A Gemini key (Admin); model `auto` = newest Flash the key can use |
| Prompt | Short prompt + flat JSON schema written for a 3B model | Full prompt + strict schema | Full prompt + response schema |
| Client | `app/ollama.py` (native API over httpx) | Anthropic SDK | `app/gemini.py` (REST over httpx, key in a header) |

```
LLM_PROVIDER=ollama                          # ollama | claude | gemini
LLM_FALLBACK=                                # second reader: claude | gemini | ollama, or empty
OLLAMA_BASE_URL=http://192.168.0.183:11434   # the Ollama PC; keep it off the internet, it has no login
OLLAMA_MODEL=qwen2.5:3b
# OLLAMA_VISION_MODEL=qwen3-vl:2b   # optional: photos and scanned PDFs read locally too (ollama pull qwen3-vl:2b); images are shrunk to 1600 px
# OLLAMA_NUM_CTX=8192  OLLAMA_TIMEOUT=180  OLLAMA_KEEP_ALIVE=30m
# OLLAMA_VISION_TIMEOUT=300  OLLAMA_VISION_MAX_SIDE=1280   # per photo / scan; a slower file is skipped, never an outage
# GEMINI_API_KEY=AIza...  GEMINI_MODEL=auto    (or paste the key in Admin, stored encrypted; auto = newest Flash model for the key)
```

Adding a fourth provider is a transport module like `app/gemini.py`, an entry in
`extract.EXTRACTORS`, a branch in `ask._answer`, and the name in `config.PROVIDERS` (see `app/llm.py`).

Every Ollama request uses temperature 0, a JSON schema in `format`, `num_ctx` ≥ 8192 (long documents
are cut to fit, keeping the start and the end), `keep_alive` 30m and a 180 s timeout. A malformed
answer is retried twice with the error pointed out. If the Ollama PC is asleep the sync stops with
one clear message instead of failing every file; photos and scanned PDFs are marked *skipped* with
the reason unless the Claude fallback is on.

With Ollama the sync reads **one file at a time**: the Ollama PC serves one request at a time, so
parallel requests only queue there and spend their timeout waiting (three files sent together meant
the third waited for two whole reads before its own clock mattered, and was reported "too slow").
Photos and scans are read after the text documents so a small GPU is not swapping the text and
vision models on every file. The small model gets at most `OLLAMA_MAX_DOC_CHARS` (12,000) characters
per document; a multi-page PDF keeps the pages that carry amounts and document details and drops
terms-and-conditions pages first, naming the omitted pages.

A file is never allowed to stall the sync: when a request times out but the Ollama server still
answers a probe, that *file* is skipped as "reader too slow" and the run carries on. Such a file is
tried again on the next two syncs (the queue or a model swap was often the cause) and then left alone
with "gave up after 3 attempts" until it is entered by hand, re-read, or handed to the fallback
reader. Only a server that answers nothing is reported as unreachable. A file whose read fails with an error is retried on the next two
syncs at most; after three attempts it rests as an error (with "gave up" in the message) until it
changes, a Full re-read, Re-read, or a hand entry. Rows left "processing" by a restart mid-sync go
back to pending at start-up.

### Ask about the books with the local model

The Ask tab sends the question, the dashboard aggregates and the ledger rows to the chosen reader;
the files themselves are never sent. With Ollama the prompt is kept small so a 3B model on a small
GPU answers in seconds, not minutes: a trimmed summary plus at most 60 rows picked for the question
(rows naming the customer or job asked about, unpaid invoices for "who owes us", expenses for
"supplier", newest first). The Ollama PC answers one request at a time, so while a sync is reading
documents a question waits behind them; the Ask tab shows a live timer and says so, and a question the
model cannot finish in `OLLAMA_TIMEOUT` seconds is reported as such (not as an outage).

### Entering a document by hand

Handwritten receipts, faint carbon copies and odd scans are often quicker to type in than to keep
re-reading. Any *skipped*, *error* or *pending* document has an **Enter by hand** button (Documents
list, the preview and the details drawer): look at the file, choose what it is, fill in the amounts
and save. The figures count in the dashboard immediately, show as "by hand" (reader `manual` in the
Sync tab), and are never overwritten by a sync; "Re-read" lets a model try again later. **Not a
financial document** marks a note or site photo as nothing to count so it leaves the skipped list.

Checks:

```
.venv\Scripts\python -m app.llm_check            # version, installed models, is OLLAMA_MODEL pulled, one-line probe
.venv\Scripts\python -m app.llm_check --sample   # + classifies two built-in sample documents
.venv\Scripts\python scripts\ollama_smoke.py     # end to end: a text invoice, a PDF receipt and an Excel statement
```

The same check is behind the **Check now** button under Admin → Claude API, where the reader can
also be switched between Ollama and Claude (and the Claude fallback turned on) without touching
`.env`. The app re-checks the reader every minute: the dashboard header shows a badge (**AI: Ollama ·
connected / UNREACHABLE / model missing**, or **AI: Claude · ready / no key**), the admin status
strip shows the same, a toast announces every change, and the Sync & setup tab lists how many
documents each model has read. Only the extracted figures are stored, never the files.

## Production

See `docs/DEPLOYMENT.md`. In short:

```bash
cp .env.production.example .env.production   # PUBLIC_BASE_URL, LEDGER_DOMAIN, APP_SECRET_KEY
docker compose up -d --build
```

**Security (2026-12-23).** The session cookie is HttpOnly, Secure on HTTPS, SameSite=Lax, 14 days, a signed stateless token checked against the account's `token_version` (a password change or a disable signs every browser out). Every POST/PUT/PATCH/DELETE must carry an Origin or Referer of the app's own host: one from another site, or none at all, is refused (403); a browser always sends one, so a script calling the API with the cookie must send `Origin: https://<the domain>` too. Sign-in is rate limited per address (10 attempts in 15 minutes, the address from Cloudflare's own header when the request came that way) and locked per account (5 wrong passwords in 15 minutes lock the account, the built-in admin included, for the rest of the window). Every `/api/admin/*` route needs the admin role (a plain user gets 403; a test walks the router). The **audit log** (Admin → Security & users, `GET /api/admin/audit`) records sign-ins and failed sign-ins, lockouts, sign-outs, account creation, changes, password resets and deletions, the admin password change, deletions of a source, a backup or an OAuth client, the clearing of documents, and every hand link of an invoice to a job, a client's bucket or the overheads (single, bulk and "to bucket"), with who, when and from where. Two-step sign-in for admins is proposed, not built: a TOTP code (RFC 6238, no new dependency) enrolled under Admin → Security with recovery codes, asked for after the password on every admin sign-in.

## Development

```
.venv\Scripts\python -m pytest tests        # 105 tests, no network (fake Claude, fake Ollama, fake Gemini, fake Drive, fake Graph, fake SMTP)
.venv\Scripts\python -m pip_audit           # dependency vulnerabilities
.venv\Scripts\python -m bandit -r app -ll   # static analysis
```

Project layout:

```
app/
  main.py        routes: pages, auth, owner API, admin API, OAuth, uploads, middleware
  settings.py    DB-backed settings, passwords, session tokens
  crypto.py      encryption of secrets at rest (APP_SECRET_KEY)
  sources.py     Google Drive (list, fetch, changes feed, upload, OAuth), local folders, source factory
  microsoft.py   Microsoft 365: Graph client, OAuth+PKCE, link resolution, listing, delta, uploads
  sync.py        sync pipeline, watcher/scheduler thread, uploads processing
  extract.py     document reading: Claude structured extraction, the small-model (Ollama) prompt + schema, bookkeeping rules
  ollama.py      Ollama client (native /api/chat with JSON schema, num_ctx, keep_alive; health check)
  gemini.py      Gemini client (REST generateContent with a response schema; key test; schema converter)
  textract.py    plain-text extraction (PDF text layer, Excel, Word) for text-only models
  llm.py         provider façade (ready? health?) + llm_check.py command line; errors.py shared ApiUnavailable
  backup.py      application / full backups to a folder (USB drive), zip downloads, retention, schedule; repair.py date repair
  notify.py      email alerts over SMTP (reader down / back, sync stopped by a reader failure)
  analytics.py   dashboard aggregates and company directory
  ask.py         natural-language questions
  previews.py    cached viewable copies of files; render_demo.py sample pages; images.py photo normalisation
  db.py          SQLite schema, migrations, queries
  logsetup.py    rotating log files
  static/        index.html + app.js (owner), admin.html + admin.js (admin), styles.css
tests/           pytest suite (fakes for Claude and Google Drive)
deploy/          Caddyfile; Dockerfile and docker-compose.yml at the root
```

Every module starts with a docstring explaining its role, design choices and debugging tips.
