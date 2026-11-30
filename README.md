# Aeternix Claims OS

Cashless insurance claims for Indian hospitals, from admission to the money in the bank: policy check at admission,
bill audit, document intake with a pre-submission check, payer queries, follow-up letters, bank matching, leakage
reports, and NHCX.

> **Status:** working end to end on local machines against a mock insurer. **Demo data only:** known security gaps are open. Read [Security and data protection](#security-and-data-protection)
> and [Before real patients](#before-real-patients) first.

---

## Contents
- [How it fits together](#how-it-fits-together)
- [Run it locally](#run-it-locally)
- [Users and roles](#users-and-roles)
- [Test it: a walkthrough](#test-it-a-walkthrough)
- [NHCX](#nhcx)
- [Automated tests](#automated-tests)
- [Deploy](#deploy)
- [Repository layout](#repository-layout)
- [Rules and sources](#rules-and-sources)
- [Troubleshooting](#troubleshooting)
- [What is built, what is open](#what-is-built-what-is-open)
- [Security and data protection](#security-and-data-protection)
- [Before real patients](#before-real-patients)

---

## How it fits together

```
 Browser (web/, React)  ─── reads (RLS, own hospital only) ───►  Supabase Postgres
        │                                                         ▲
        └── every change ──►  Engine (engine/, FastAPI)  ─────────┘
                                 │  state machine, bill audit, OCR, checks,
                                 │  queries, letters, bank match, reports
                                 ▼
                       NHCX layer (nhcx/aeternix-core)  ◄──►  NHCX gateway  (nhcx/nhcx-mock locally)
```

- **The browser only reads.** Row-level security limits each user to their own hospital. It has no write access.
- **Every change goes through the engine**, and every claim move goes through one state machine
  (`engine/app/state_machine.py`, 17 stages). Each move adds a row to `case_events`, which cannot be edited or deleted.
- **Nothing reaches a payer without a person.** People confirm key fields, clear check items with a named note, a
  doctor signs clinical replies, and someone approves every letter.
- **Only a matched bank credit closes a claim.** A payer's "paid" message is not enough.

---

## Run it locally

Tested on Ubuntu with Python 3.12 (via uv) and Node 22.

### 1. One-time system packages
```bash
sudo apt install -y tesseract-ocr poppler-utils nodejs npm     # OCR, PDF tools, Node
curl -LsSf https://astral.sh/uv/install.sh | sh                # uv (Python manager)
source ~/.bashrc
node -v                                                         # must be 18 or higher
```
If Node is older: `curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt install -y nodejs`.
You do **not** need Python 3.12 from apt: uv downloads it.

### 2. Python environment
```bash
cd aeternix                       # the folder with engine/, web/, nhcx/, supabase/
uv venv .venv --python 3.12
source .venv/bin/activate
uv pip install -r engine/requirements.txt
uv pip install -e nhcx/aeternix-core -e nhcx/nhcx-mock
```

### 3. Supabase (once per project)
1. Create a project. **Region: Mumbai (ap-south-1)** for anything beyond demo data (see
   [Before real patients](#before-real-patients)). Keep RLS and the Data API **on**.
2. **SQL editor:** run each file in `supabase/migrations/` **once, in order**: `0001` → `0008`.
3. **Authentication → Users → Add user** (tick *Auto confirm*). Create at least `owner` and `desk` users.
4. Run `supabase/seed.sql` once, with `CHANGE-ME@example.com` replaced by one user's email. This creates the hospital,
   7 payers and that user's profile.
5. Link the other users. See [Users and roles](#users-and-roles).

### 4. Settings
```bash
cp engine/.env.example engine/.env
cp web/.env.example web/.env
python nhcx/aeternix-core/scripts/gen_dev_keys.py dev-keys     # dummy NHCX keys for the mock; never commit
```

`engine/.env`
```ini
SUPABASE_URL=https://<project-ref>.supabase.co
DATABASE_URL=postgresql://postgres.<project-ref>:<password>@aws-?-<region>.pooler.supabase.com:5432/postgres
SUPABASE_JWT_SECRET=                      # leave empty on new projects
SUPABASE_SERVICE_ROLE_KEY=<secret key>     # server only, never in web/
CORS_ORIGINS=http://localhost:5173

NHCX_ENABLED=true
AETERNIX_NHCX_BASE_URL=http://127.0.0.1:8000
AETERNIX_ENVELOPE_MODE=jwe                 # or plain (then no keys needed)
AETERNIX_KEYS_DIR=../dev-keys
AETERNIX_DEMO_MODE=true                    # mock only, never against a real gateway
```
`web/.env`
```ini
VITE_SUPABASE_URL=https://<project-ref>.supabase.co
VITE_SUPABASE_ANON_KEY=<anon / publishable key>
VITE_ENGINE_URL=http://localhost:8080
```

Where to find them:
| Value | Supabase dashboard |
|---|---|
| Project URL | Project Settings → Data API (or the `<project-ref>` from the pooler string) |
| `DATABASE_URL` | **Connect → Direct → Session pooler**, type URI (direct connection is IPv6-only) |
| anon / publishable key | Project Settings → API Keys |
| service role / secret key | Project Settings → API Keys |

If the database password has `@ # / : ? %`, encode it in the URL:
`python3 -c "import urllib.parse,getpass; print(urllib.parse.quote(getpass.getpass(), safe=''))"`

Check the connection: `cd engine && python -c "from app.db import pool; print(pool().connection().__enter__().execute('select count(*) from hospitals').fetchone())"`
should print `{'count': 1}`.

### 5. Start it (three terminals, each from `aeternix/`)
```bash
# 1. NHCX mock insurer
source .venv/bin/activate && cd nhcx/nhcx-mock
NHCX_MOCK_CALLBACK_BASE_URL=http://127.0.0.1:8080 NHCX_MOCK_ENVELOPE_MODE=jwe NHCX_MOCK_KEYS_DIR=../../dev-keys \
  uvicorn nhcx_mock.main:app --app-dir src --port 8000

# 2. Engine
source .venv/bin/activate && cd engine
uvicorn app.main:app --port 8080 --reload

# 3. Web app
cd web && npm install && npm run dev        # later runs: just npm run dev
```
Open **http://localhost:5173** (the product), **http://localhost:5173/demo/** (investor demo, sample data). API docs: engine at http://localhost:8080/docs, mock at http://localhost:8000/docs.

**Both NHCX terminals must use the same envelope mode** (`jwe` in both, or `plain` in both).

---

## Users and roles

| Role | Does |
|---|---|
| `desk` | Admissions, bill, documents, pre-auth, discharge, payer queries, NHCX sends |
| `doctor` | Clears clinical check items, signs clinical query replies, advises discharge |
| `accounts` | Claim file and settlement, bank match, letters, payer terms |
| `owner` | Setup, payers, bank match, reports; read-only on claim work |
| `admin` | Everything (use sparingly) |

Link users after creating them in Authentication → Users:
```sql
insert into profiles (user_id, hospital_id, full_name, role)
select u.id, (select id from hospitals order by created_at limit 1), x.name, x.role::user_role
from auth.users u
join (values ('contact@aeternix.in', 'Aeternix Admin',  'owner'),
             ('desk@aeternix.in',    'Insurance Desk',  'desk'),
             ('doctor@aeternix.in',  'Dr Test',         'doctor'),
             ('accounts@aeternix.in','Accounts',        'accounts')) as x(email, name, role)
  on lower(u.email) = x.email
on conflict (user_id) do update set role = excluded.role, full_name = excluded.full_name;
```
Check: `select u.email, p.role from profiles p join auth.users u on u.id = p.user_id;`
After changing a user's role or link, **refresh the page**.

Testing several roles at once: use a normal window, a private window and another browser.

---

## Test it: a walkthrough

About 20 minutes. Note anything odd with a screenshot (see [Reporting a problem](#reporting-a-problem)).

**Owner**
1. **Setup:** HFR ID `45675454`, NHCX code `aeternix-provider@hcx`, check the room tariff. Save.
2. **Payers → Insurer C:** NHCX code `mock-payer@hcx`. Save payer. Look at the rulebook (discount, TDS, package rates).

**Desk**
3. **Claims desk → New admission:** payer Insurer C, sum insured e.g. ₹3,00,000, room limit "1% of sum insured",
   pick a **single room**. Check the policy check on the right warns about a proportionate cut. Fill DOB, sex,
   ICD-10 (`I25.1`), doctor's HPR ID, member ID and product code if you'll test NHCX. Create.
4. **Bill and audit:** add lines (room, OT, surgeon, pharmacy, a non-medical item), **Save and check**. Check the payer
   and family amounts. For NHCX, give each line a SNOMED code (`77343006` angiography, `418285008` angioplasty; ICU fills itself).
5. **Documents:** upload a policy card, photo ID, admission note and a report (PDF or phone photo). Each should be
   sorted by type; **confirm** the key fields it reads. The pre-flight card on the right should lose its red items.
6. **Next step → Start pre-auth.** Clear any amber item with a note. Clinical ambers need the doctor.

**Doctor**
7. Open the same claim and clear the clinical amber items with a note.

**Desk, NHCX path**
8. **NHCX tab:** fill anything listed as missing (**Details for NHCX**). Choose *Insurer will… → ask for more info*, send.
   The journey shows the query; **Under the hood** shows each message.
9. **Queries tab:** **Draft a reply from the record**, fill bracketed items, attach a document, have the doctor
   **Approve and sign** if asked, then **Mark as sent to payer**. The insurer's final decision should arrive by itself.

**Desk, without NHCX** (any payer without an NHCX code): use **Next step** to record the payer's answers by hand.

10. Continue: **Advise discharge** (doctor) → **Request final approval** (needs discharge summary + bill) →
    **Record final approval** → **Prepare claim file** → send the claim (NHCX tab) or **Submit claim file**.

**Accounts / owner**
11. NHCX path: after the claim is settled, **Simulate insurer payment** on the NHCX tab, then **Bank match → Use a
    sample statement** (or import a CSV). The UTR match should be **Certain**. **Match certain** → claim becomes Paid.
12. **Claim to cash → Run the sweep:** letters appear for overdue, short-paid or rejected claims. Open, approve, PDF.
13. **Leakage** and **Reports:** check the numbers make sense against what you entered. Download the CSVs.

---

## The CTO's UI: product and investor demo

One build serves:

| Address | What it is |
|---|---|
| `/` | **The product.** The CTO's UI on the hospital's real data: sign in, every change saved to Supabase through the engine, shared between users (others' changes appear within 5 s). Real time only, real role from the profile. |
| `/demo/` | **Investor demo.** The CTO's approved demo, exactly (pixel-identical, checked). Sample hospital, simulated payers, fast-forward clock. Runs only in the visitor's browser; it never talks to the engine or Supabase, so it cannot touch real data. |
| `/classic/` | The earlier engine-first screens (kept for reference). |
| `/live/` | Old address; forwards to `/`. |

The UI source is `web/src/demo-ui/app.js` (de-minified from the approved build). Screens are unchanged; every
change is marked `Aeternix:` and switched on only in the product (`LIVE`).

**What the product does that the demo simulates**

- **Payer replies are recorded, not simulated.** Wherever the demo says "Skip to the payer's reply", the product
  says **Record the payer's reply** and opens a form for what actually came in: pre-auth approved / partly / query /
  denied; enhancement; final approval (the payer's figure; standard deductions are worked out from the bill and the
  policy and anything else is recorded as an extra cut, flagged unexplained if no reason was given); settlement
  letter / query / rejection; query reply accepted; money credited (amount, UTR, date); dispute outcome. The claim
  then moves exactly as the demo's own payer logic moves it. "Expected by" times are only reminders.
- **The hospital's own lists.** Setup → Payers, TPAs, Doctors, Procedures. Every dropdown and screen uses them.
  A new payer starts with the rules of a similar payer (edit them on Payers); a new procedure starts from the
  first procedure's charges (edit on Tariffs). Anything used on a claim cannot be removed.
- **Documents.** Upload on a claim's Documents tab stores the file privately (Supabase Storage, or
  `engine/.storage` locally when no service key is set), reads the text (PDF text, OCR for scans) and shows the
  key fields found. View opens the stored file. Remove keeps the file and marks it removed.
- **Bank statement import** (Bank match → Import a statement, CSV) saves the credits for matching.
- **Roles are enforced by the engine:** a doctor cannot change hospital details, payers, rules, tariff,
  doctors, procedures or bank credits. Theme is per device.
- **No data loss on close:** a change waiting to be sent is sent when the tab is hidden; closing with an unsent
  change asks first.
- **PDFs:** the UI's Print buttons (letters, realisation report, summaries) print or save as PDF from the browser.

Storage: migrations `0007_ui_store.sql` (claims, hospital record, append-only audit log) and `0008_ui_files.sql`
(uploaded files); engine `app/ui_store.py` and `app/ui_files.py`.

**Not yet in the product:** sending pre-auths and claims over NHCX from these screens (the NHCX module works on
the engine's own case model, used by `/classic/`; bridging it to the product's claims is the next step), and
adding users from the UI (use `seed` / the Supabase dashboard as in "Users and roles").

## NHCX

The protocol is the team's **aeternix-core** (`nhcx/aeternix-core`): NHA-guide FHIR ClaimBundle (checked against the
official NRCeS example), envelope, JWE, ABDM sandbox session, Fetch Certs, inbound parsing, decision reading.
**nhcx-mock** (`nhcx/nhcx-mock`) plays the exchange and insurer. `engine/app/nhcx.py` connects them to our claims:

| Event | What happens |
|---|---|
| Send pre-auth / claim | Missing identifiers listed in plain words → pre-flight gate → case moved and message saved → sent (workflow 12 / 15; 121 revised pre-auth) |
| Insurer decision | approved / part → pre-auth approved or settled (eligible amount); rejected; queried |
| Insurer query | Opens on the Queries desk; reply goes back over NHCX with attachments (workflow 19 / 161); undelivered → reopens |
| Payment notice | Stores the UTR and amount, acknowledges with a Task; the claim closes only when Bank match finds that UTR |
| Failed send | Case stays put, **Resend** offered |

Every message is stored in `nhcx_exchanges` and shown on the NHCX tab (**Under the hood**).

**Keys:** `dev-keys/` holds dummy keys for the mock only. The real sandbox needs NHCX onboarding (participant code,
keypair, sandbox client ID/secret), then `AETERNIX_AUTH_MODE=session`, `AETERNIX_KEY_SOURCE=nhcx`,
`AETERNIX_DEMO_MODE=false`, and a public HTTPS callback URL. No code changes.

**Off switch:** `NHCX_ENABLED=false` and everything else works; claims then go by the payer's portal as today.

**Changes made to nhcx-mock** to match aeternix-core's NHA-guide contract: "benefit" adjudication on decisions,
the insurer query as `communication/request` (workflow 24 / 27) answered on `communication/on_request`, and a
PaymentReconciliation with the UTR on payment notices.

Docker alternative: `docker compose -f docker-compose.nhcx.yml up` (engine + mock, JWE, demo mode).

---

## Automated tests
```bash
source .venv/bin/activate
(cd engine && pytest -q)                  # 55: state machine, bill audit, intake/OCR, checks, drafting, matching, leakage
(cd nhcx/aeternix-core && pytest -q)      # 85: ClaimBundle vs NHA example, envelope/JWE, contract with the mock
(cd nhcx/nhcx-mock && pytest -q)          # 39
```
End-to-end scripts against a local Postgres (no Supabase): `engine/tests/e2e_*.py`; each file's docstring says how.
The bill audit was checked against the CTO demo's own calculation on 500 random bills (0 differences).


### Local database without Supabase
```bash
export PGHOST=/tmp PGUSER=postgres          # or however your local Postgres is reached
scripts/local_db_reset.sh ax                # stub + all migrations + local seed (desk/doc/acc/owner@demo.in, other@x.in)
(cd engine && TEST_DATABASE_URL="postgresql://postgres@/ax?host=/tmp" pytest -q)   # includes the live DB tests
```
The e2e scripts chain on one database: `e2e_local` → `e2e_queries_letters` → `e2e_bank` → `e2e_reports` → `e2e_nhcx`.

### Model gateway (engine/app/gateway.py)
Every model call goes through one gateway: a registered purpose (9, per the 7-engine design), a model tier, identifier
masking, and a row in `model_calls` (never the prompt). `MODEL_PROVIDER=fake` (default, offline) or `gemini` with
`GEMINI_API_KEY`. Model names per tier: `MODEL_SMALL`, `MODEL_MID`, `MODEL_LARGE`, `MODEL_EMBED`.
AI Studio is for demo data only; switch to Vertex AI in an Indian region before real patients.

### Ingestion: AI reader and verify queue (engine/app/reader.py)
Each upload is read twice: the pattern reader (regex, unchanged) and the AI reader (gateway purpose `extract_fields`; text for
digital PDFs, page images for scans and photos). Every field gets a confidence, the page and the exact quote. Readers agreeing
raises confidence; disagreeing, or a value failing a check (date, amount, ICD-10, age), caps it below 80%. Below 80% goes to the
**Verify queue** (`GET /verify-queue`, web: *Verify queue*). Stats for the Engine room: `GET /engines/ingestion`, including
*wrong but confident* (corrected by a person despite high confidence), the number to watch. If the AI reader fails, the
pattern reader's fields are kept and `documents.ai_status` says why.

### Pre-flight, clinical defence, resolution, sign-off (engines 3 and 4)
- `app/preflight.py`: every non-green flag gets a family, rupees at stake (only where the bill arithmetic gives a number),
  a query/cut likelihood (draft priors, `priors-draft-2026.11`, until Engine 7 learns each payer's rates) and who acts.
  The claim gets an overall query risk, money at stake, a rulebook fingerprint (`rb-…`, changes with any rule file, the
  scrubber or the payer's rulebook) and `is_green`: nothing blocks and query risk is under the payer's
  `query_risk_threshold` (default 35%).
- `app/clinical_defence.py`: four fixed questions (draft wording, pending clinical review) answered by the large model
  from the record. Quotes are checked against the documents; a quote not found is dropped and an answer with no verified
  quote can't be "supported". Weak answers become amber clinical flags (`defence.q1..q4`) for the treating doctor.
  `POST/GET /cases/{id}/clinical-defence`.
- `app/resolution.py`: safe fixes (money and paperwork only; a guard and a test stop any fix touching a clinical fact),
  applied on request, re-checked up to 4 passes; the rest routed to desk or doctor. `GET /cases/{id}/resolution`,
  `POST /cases/{id}/resolve {apply:[rule_id]}`. **Sign-off** `POST /cases/{id}/signoff`: refused while blocked; above
  the risk threshold it needs a reason; it records the claim version's hash, and filing is refused if the claim changed
  after sign-off (`SIGNOFF_REQUIRED=true` by default; the old e2e scripts set it false).

### Bridge: the product's claims into the engine (engine/app/ui_bridge.py)
The product UI (`/`) keeps each claim as one JSON document (`ui_claims`). Every save through `PUT /ui/claims/{id}`, and
every upload through `/ui/files`, now projects that claim into the engine's case model (patient, policy, payer with its
rules, case, bill lines, documents with pages and fields, the UI's own document checklist) and records a claim version
when anything changed. Direction is always UI document -> engine rows. A bridge failure never loses the save: it runs in
a savepoint and the error is kept on `ui_claims.bridge_error`.
- Product uploads are now read by the AI reader too (confidence, quote, flags), and land in the verify queue.
- For bridged claims the pre-flight judges documents against the UI's own checklist, not the generic pack.
- `GET /ui/engine/{claim_id}` (case id, in-sync flag, last error), `POST /ui/engine/{claim_id}/sync`,
  `POST /ui/engine/sync-all` (owner/admin; run once after deploying migration 0012 to bridge existing claims).
- Tested on 1,132 claims generated by the CTO's own `/demo` build (every stage): all bridged, no errors, stages match,
  about 20 ms a save including the bridge. A 75-claim sample is a fixture (`tests/fixtures/ui_demo_sample.json`).

### The engines inside the product's screens (Day 5)
In the product (`/`) every claim has a **Pre-flight** tab (between Documents and Pre-auth; `/demo` is unchanged). It shows
the engine's red/amber/green flags for the next filing with family, rupees at stake, query/cut likelihood and who acts;
the claim's query risk, money at stake and expected payable; **values read from documents to check** (low confidence,
failed checks, unconfirmed key fields) with confirm/correct; **clinical defence** (run, verdicts, verified quotes); and
**sign-off** on the exact version. One-tap fixes change the claim in the UI's own data, so the next save carries them to
the engine (never the other way round).

Sending needs a current sign-off, checked twice:
- the UI asks the engine first (`GET /ui/engine/{id}/can-file?stage=`) when the desk sends a pre-auth, requests final
  approval, or submits the claim file; if not signed off it says so and opens the Pre-flight tab;
- the engine refuses a save that moves a claim into `preauth_pending`, `discharge_pending` or `submitted` without a
  current sign-off (422 `signoff_missing` / `signoff_stale`; the live adapter reloads the claim). The version that goes
  out is locked.

### Guardrails (29 Nov architecture) and the Query engine (Day 6)
- **Run modes** `replay | shadow | assist` on every case (`PUT /hospital/run-mode` sets the default for new claims,
  `PUT /cases/{id}/run-mode` one claim; owner/admin). Everything the engine sends goes through `run_mode.guard()`, which
  refuses anything outside assist and logs every attempt in `outbound_log`. Shadow and replay claims are never signed off.
- **Aadhaar**: masked to the last 4 digits in every stored page text and field, blacked out on page images before a model
  sees them. Data stored before step 13: `python scripts/mask_existing_aadhaar.py` (dry run), then `--apply`.
- **Logs** carry ids, never names, numbers or page text (log filter + scrubbed stored errors). **access_log** records
  every read or change of a claim (append-only).
- **Ingestion confidence by code**: 1.0 text layer, 0.95 two agreeing reads, 0.8 one read whose quote is on the page,
  0.5 any failed check. Amounts and IDs need two reads; a failing field gets one tier-2 re-read before a person.
- **Gateway**: prompts in `engine/prompts/<purpose>/<version>.yaml`, temperature 0, schema check with one repair retry,
  response cache, cost in rupees (`MODEL_PRICES_INR`), circuit breaker (`MODEL_FALLBACK_PROVIDER`), Vertex AI Mumbai
  (`MODEL_PROVIDER=vertex`, `VERTEX_PROJECT`), and with `APP_ENV=production` the engine refuses to start if any model
  endpoint is outside India.
- **Flags and tasks as rows**: status, severity (block/high/medium/low), desk action, at most 3 low flags shown; a task per
  open flag for a role, due by the claim's clock. `GET /cases/{id}/flags`, `POST /flags/{id}/actions`, `GET /tasks`.
  Fixes store before, after and citation (`fixes`); the loop stops at 3 passes; a forced clinical-path edit fails (tested).
- **Query engine** (`app/query_engine.py`): split into labelled asks, evidence by code (D0 = facts computed from the
  record), precedent from accepted replies, a draft where every factual sentence cites `[D<n> p<page>]`, quotes checked
  on the page and support checked; unsupported sentences removed, their ask `needs_input` with a task; doctor signs
  clinical replies; an uncited sentence can't be signed off; sent replies record `edit_ratio`; a repeated ask escalates.
  In the product: each open query shows **Engine draft with citations** with "Use in the reply" and sign-off.

### Claim versions (engine/app/versions.py)
Every change to a case writes an immutable version (full snapshot, diff, hash chained to the previous one). The version a
filing produces (`submit_preauth`, `request_final_auth`, `submit_claim`) is locked. API: `GET /cases/{id}/versions`,
`/versions/{n}`, `/versions/{a}/diff/{b}`; the list response includes a chain check.

---

## Rules as data: editing without code changes

Everything a medical team, a payer or a hospital may want changed lives as data, and takes effect on the next check
(files are re-read when they change; a file that doesn't parse keeps the last good version and logs an error):

- `engine/rules/clinical.yaml`: clinical evidence per procedure, expected stay. Owned by the medical team.
- `engine/rules/packs/*.yaml`: required documents per stage and payer kind, filing deadlines.
- `engine/rules/scrubber/`: Scrubber rules in layers: `global.yaml` → `insurer.yaml` / `tpa.yaml` / `scheme.yaml` →
  `products/<IRDAI product code>.yaml`. Each rule has an expression, a source and fixtures (examples where it must and
  must not fire); `tests/test_rules_engine.py` runs every fixture. Families: coverage, waiting, consistency, arithmetic
  (plus the document, clinical and billing checks in code).
- Per payer (a TPA's or insurer's MoU), in the database: `PUT /payers/{id}/scrubber-rules` (override or switch off a
  rule by id, or add one; new expressions must come with fixtures that pass) and `PUT /payers/{id}/clocks`
  (`preauth_minutes`, `final_minutes`, `claim_file_days`; unset = IRDAI 60 / 180 minutes and the pack's window).
- Per hospital: `PUT /hospital/scrubber-rules`. `GET /rules/effective?payer_id=` shows what is in force and from which layer.

## Packets and FHIR

`POST /cases/{id}/packets?stage=claim` builds the packet: an index page, the documents in the payer pack's order
(the payer's own letters left out), and `manifest.json` with every file's sha256; the manifest's hash is stored.
`GET /packets/{id}/verify` re-hashes the stored ZIP. `POST /cases/{id}/fhir` exports the ABDM FHIR ClaimBundle for
the current claim version (stored once per version, with a structural check against IG 6.5.0 and its errors).
Every field keeps where it was read: word boxes per page (`document_pages.words`, Aadhaar masked; ID cards keep no
numbers) and a box per field (`extracted_fields.bbox`, 0..1 of the page). `GET /documents/{id}/pages/{n}.png` renders a
page; `GET /documents/{id}/fields` lists fields with boxes. Pages carry a readability score (`document_pages.quality`); pages under 0.5 raise an amber "rescan" flag.

## Replay: a hospital's past claims (Phase A)

Replay runs a hospital's historical claims through the engines as if live, to measure what the Scrubber would have
caught before it touches a live claim (29 Nov architecture, sections 4 and 13). It is run by Aeternix staff, not
by the hospital.

**Staff access.** Aeternix people sign in with their own Supabase user, listed in `aeternix_staff`
(operator / reviewer / clinical_admin) with a row in `staff_grants` per hospital. With more than one grant they send
`X-Hospital: <hospital id>`. `GET /me` shows who the engine thinks you are.

**The job queue.** Every step is a row in `jobs`, queued by an event in `events`. Run a worker with
`python -m app.worker` (or call `POST /jobs/run` as an operator). Failed jobs retry after 30 s, 2 min, 10 min, then
go `dead` with an operator task. `GET /jobs?status=dead`, `POST /jobs/{id}/retry`.

**Import a bundle** (one ZIP: claim folders of PDFs, the TPA/insurer MIS register as CSV, the bank statement as CSV):

```bash
curl -F file=@bundle.zip -H "Authorization: Bearer $OPS" -H "X-Hospital: $HID" $API/imports
curl -X POST -H "Authorization: Bearer $OPS" -H "X-Hospital: $HID" $API/jobs/run
curl -H "Authorization: Bearer $OPS" -H "X-Hospital: $HID" $API/imports/<id>      # status, jobs, report
```

If the register's columns aren't recognised the import stops at `needs_mapping`; `GET /imports/<id>` lists the
columns and a guess, `PUT /imports/<id>/mapping` with `{"columns": {"claim_no": "...", "patient_name": "...", "doa": "..."}}`
saves a profile (reused automatically for the same export) and resumes.

What the import does: hashes every file and skips exact duplicates; reads documents with the rules reader (no model
calls in bulk); dates each document by the date printed on it (else the file's date): `effective_at`; makes one case
per register row; links each document by claim no → pre-auth no → policy+DOA → UHID+DOA → IP no → patient name+DOA
(Jaro-Winkler ≥ 0.92, low confidence), then by folder when a folder agrees on one claim; anything else becomes a
reviewer task. Outcomes: settlement letters → payer events and deductions (fixed reason codes, a cause per code; lines
must add up to claimed − settled), register values filled in where letters are silent and flagged where they disagree;
bank credits matched strictly (UTR → exact net amount within 10 days and unique → one credit = one exact subset of a
payer's claims; never fuzzy). The import report is in `imports.report`.

**Run and score:**

```bash
curl -X POST -d '{"import_id":"<id>"}' -H "Content-Type: application/json" ... $API/replay/runs
curl -X POST ... $API/jobs/run
curl ... $API/replay/runs/<run>                 # development split scored; holdout hidden
curl -X POST ... $API/replay/runs/<run>/freeze  # scores the holdout once, hashes the metrics
curl ... $API/replay/runs/<run>/report.pdf
```

Split by admission date: earliest 70% development, latest 30% holdout. Predictions are made at four checkpoints
(pre-auth filed, query received, final filed, after settlement) through the time cursor `checks.run(as_of=…)`, which
shows the engine only documents, fields and bill lines dated on or before the cursor; each prediction stores what it
saw. Predictions are append-only. Freezing records the commit, a fingerprint of `engine/rules/`, and prompt versions,
and is refused if the code or rules changed since the run. Reviewer corrections go to `POST /labels`; only the scorer
reads them (a test enforces it).

**The internal console** is at `/console/` (staff only; sign in with an Aeternix staff account). Imports: upload a
bundle, watch the jobs, map an unknown register. Per import: the claims table; the review queue (confirm or fix
document links, settle letter/register conflicts, match bank credits the matcher refused, code deductions it
couldn't); Replay runs (start, development numbers, freeze, report PDF); blind labelling (the page beside the field, the engine's reading
hidden until the label is saved, accuracy per field); AI usage and cost. Reviewer decisions are kept when outcomes
are rebuilt. Review actions: `GET /imports/<id>/review`, `POST /imports/<id>/documents/<doc>/link`,
`POST /imports/<id>/cases/<case>/resolve`, `POST /imports/<id>/credits/<txn>/match`.

**Scanned letters.** The rules read text-layer letters. When they can't (a scan through OCR, an odd layout, lines that
don't add up), the model reads it (`read_settlement_letter`); its answer is used only if its own deductions add up to
claimed minus settled, otherwise the letter goes to review. Unclear deduction reasons go to `map_deduction_reason`.

**Synthetic bundle.** `python engine/tests/bundle.py /tmp/bundle.zip` writes a 50-claim bundle with an answer key
(see the docstring). `tests/test_replay_live.py` is the Gate-1 acceptance suite over it.

## Phase B: learning from outcomes, tariffs, prompts and models

**Knowledge loop** (`app/knowledge.py`, console → Knowledge). Every payer deduction becomes an outcome row marked
predicted (a pre-filing flag named it: money rules by reason code, document and clinical flags only when the payer's
words name what the flag asked for) or missed. Replay runs write them; live claims are picked up nightly. The worker
queues `knowledge.nightly` for each hospital at 02:00 IST: missed preventable cuts are grouped by payer, reason code,
procedure (not for billing cuts) and the payer's wording; a group seen 3+ times in 90 days becomes a candidate.
Candidates are drafted only where the data says enough (a billed item the payer names, a document the payer asks for,
a stay length); clinical reasons and anything else wait for a person. Each candidate is backtested over past claims
at their final-filing cursor (how often it fires, how often that was a real cut, rupees) and approved or rejected in
the console; an approved rule goes into the payer's layer through the normal validation. Catch rate by settlement
month is kept per rulebook (`time_tests`); a fall of more than 10 points is shown as drift. Run now:
`POST /knowledge/run`.

**Tariffs** (`app/tariffs.py`, console → Payers). Upload the MoU tariff per payer as CSV: columns are guessed or
mapped by hand; "Check" shows rows read and refused, and how many bill lines it matches and prices above the tariff;
"Save" records it with an effective date (the previous one is superseded, kept for older admissions), prices the bill
lines of open claims (`mou_rate`) and puts package rates in the payer's rules. Turnaround per payer is edited there too.

**Prompt regression** (`prompts/<purpose>/regression/*.yaml`, synthetic cases with checks). CI replays recorded
answers for the current prompt version; a changed prompt shows as "needs recording" until the live set is run:
`python -m app.prompt_eval regress --live --record` (needs the model key; results in `prompt_regressions`).
No recordings ship yet: they must come from the real model.

**Model bake-off** (console → Models, or `python -m app.prompt_eval bakeoff --hospital H --import I --models a,b`).
The same labelled packets through each configured model (MODEL_* or `BAKEOFF_MODELS`); truth is the blind labels
(field reading) or the reconciled outcome (settlement letters); accuracy per field with ranges, failures, cost, latency.

## Phase C: channels

### Claims inbox (go 1)

Each hospital's address is `claims+<slug>@in.aeternix.in` (`GET /channels`; the slug comes from the hospital name).
The desk adds an auto-forward rule to it, and points the scanner's scan-to-email at it.

- **Mail server**: `python -m app.mail_server` on a small VM in Mumbai, the MX for `in.aeternix.in`. It refuses mail
  for unknown inboxes at RCPT (the sender gets a bounce), takes up to 25 MB, offers STARTTLS with `MAIL_TLS_CERT` /
  `MAIL_TLS_KEY`, stores every message unchanged (`.eml` in storage) and queues it. Run the worker beside it.
- **Senders** (`/senders`, owner or admin): staff addresses, the scanner, payer domains (`@tpaone.in`). Mail from
  anyone else is kept, not opened, and the operator gets a task. Staff and payer mail must be DKIM-signed by the
  sending domain; a scanner that can't sign is registered with `require_dkim: false`. Public mail domains can't be
  registered whole.
- **Processing**: attachments (PDF, images; small inline images skipped) are read like uploads and dated by the
  mail's Date. The claim comes from the thread first (a reply goes where the conversation went), then from identifiers
  in the subject, body and attachments against open claims. No single match → a desk task; the desk links it
  (`POST /inbox/{id}/link`). A payer's mail body is kept as a document and read as a payer letter (query, settlement,
  rejection) into payer events.

Infrastructure: see `docs/VM_SETUP.md` (one VM in India runs the API, worker and mail server; MX and A records for
`in.aeternix.in`; a Let's Encrypt certificate; inbound 25 and 443). Settings: `engine/.env.example`.

### WhatsApp (go 2)

Meta Cloud API direct, one shared Aeternix number. Webhook `POST /whatsapp/webhook` (signature checked with the app
secret before anything is read; `GET` answers Meta's verification). Staff numbers are registered per hospital
(`/senders`, channel `whatsapp`); a number registered with several hospitals starts its message with `#<slug>`.
Unknown numbers: kept, photos stored unread, listed for operators (`GET /whatsapp/unknown`). Documents go to the claim
the message replies to, else the one its caption names, else the sender is asked and their next message naming the
claim (within 30 minutes) links everything they sent. Receipts are free replies inside Meta's 24-hour window.
Templates (`engine/rules/whatsapp_templates.yaml`) must be approved in WhatsApp Manager with the same name and body;
sending goes through the run-mode guard (nothing leaves in replay or shadow) and every message keeps Meta's status.

### Claim card, clock alerts, evening digest (go 3)

Hospitals never log in. When a check run opens new flags on a live claim, the desk's registered WhatsApp numbers get a
`claim_card` message (patient initials only) with a link to that claim: signed with `CARD_SECRET`, valid 24 hours.
Opening it asks for a 6-digit code sent by WhatsApp (10 minutes, 5 tries, 3 sends an hour). The card shows the open
flags and five actions, each done as the person's own login (`/senders` with `user_email`) through the same code as
the app and recorded as an event: accept a catalogue fix, dismiss or accept the risk with a reason (never a blocking
flag), upload a document, approve (the sign-off on the exact version), mark filed (same gates as the app). Pages are
server-rendered, no JavaScript, CSRF-protected, not cached or indexed. At most one card per claim per 6 hours unless
the flags change.

Clock alerts: each open clock gets one alert when 30 minutes remain (1 day for day-long clocks) and one when overdue.
Evening digest at 19:00 IST to senders with `receives_digest`. Both go through the run-mode guard. The worker
schedules them.

## Deploy
- **Web → Netlify:** site from this repo; `web/netlify.toml` sets the build. Add the three `VITE_*` variables.
- **Engine → Fly.io (`bom`) or Render:** `docker build -f engine/Dockerfile .` **from the repo root** (it includes
  aeternix-core, Tesseract and Poppler). Set the variables from `engine/.env.example`; add the Netlify URL to `CORS_ORIGINS`.
- **Supabase:** migrations in order, then seed. Same project for both.
- The service role key goes only on the engine. Never in `web/`, never in git.

---

## Repository layout
```
engine/
  app/            main, auth, db, state_machine, cases, billing (bill audit), adjudicate, intake (OCR), documents,
                  scrubber + checks (pre-flight), drafting + querydesk, letters, matching + bank, leakage + reports,
                  nhcx, setup, storage
  rules/          packs/*.yaml (required documents per payer type), clinical.yaml, nhcx_codes.yaml
  tests/          unit tests + e2e_*.py
web/src/
  screens/        Overview, Desk worklists, Admit, CaseView, QueryDesk, BankMatch, Leakage, Reports, Payers, Setup, Login
  components/     Shell, Worklist, BillPanel, DocumentsPanel, ChecksCard, QueryEditor, LettersPanel, NhcxPanel
supabase/
  migrations/     0001_core … 0006_nhcx  (run once each, in order)
  seed.sql        first hospital, 7 payers, first user
nhcx/
  aeternix-core/  NHCX protocol layer (+ its own README, ABHA desk)
  nhcx-mock/      local NHCX gateway + insurer
docker-compose.nhcx.yml
```

---

## Rules and sources
- `engine/rules/packs/insurer.yaml`, `scheme.yaml`: documents each payer type needs, with the circular each rule comes
  from. Rules marked **UNVERIFIED** (most scheme rules) must be checked against current NHA / CGHS / ECHS circulars.
- `engine/rules/clinical.yaml`: evidence each procedure needs (e.g. gallstone ultrasound for lap chole). **Draft by
  engineering; clinical team must review and sign off (`reviewed_by`).**
- `engine/rules/nhcx_codes.yaml`: SNOMED codes for NHCX. Only codes from the NRCeS example are filled; the clinical
  team adds the rest.
- Bill audit sources (IRDAI proportionate deduction 2020, non-payables list, TDS 194J) are cited in `engine/app/adjudicate.py`.

---

## Troubleshooting

| You see | Cause and fix |
|---|---|
| "Your account isn't linked to a hospital yet" | No `profiles` row for that user. Run the link SQL above, then refresh. If the row exists: `grant select on all tables in schema public to authenticated;` |
| A button or form is missing | Your role can't do that. The screen says who can; bottom-left shows your role |
| "Only the insurance desk creates admissions" | Sign in as a desk user |
| `{'count': 0}` in the connection check | Seed not run (or failed). Run `seed.sql` |
| `column ... already exists` in the SQL editor | That migration already ran. Run each file once; move to the next |
| Engine can't reach the database | Use the **Session pooler** string, not Direct (IPv6). Encode special characters in the password |
| NHCX tab says "not switched on" | `NHCX_ENABLED=true` in `engine/.env`, restart the engine |
| NHCX send fails with a decryption / format error | The engine and mock use different envelope modes. Make both `jwe` or both `plain` |
| NHCX tab lists missing details | Fill them via **Details for NHCX**, Setup (hospital) and Payers (insurer code) |
| Duplicate upload refused | The same file is already on a case in this hospital (files are checked by fingerprint) |
| `npm audit` warnings | Dev-server tooling, not shipped code. Don't run `npm audit fix --force` |

### Reporting a problem
Send: the screen (screenshot), the user/role you were signed in as, the case number, what you clicked, and the last
lines of the **engine** terminal. Never send `.env` contents or keys.

---

## What is built, what is open

**Built:** admission with policy check and room advice · bill audit (discount, MoU rate, proportionate deduction,
package, co-pay, sub-limit, sum insured, TDS) · document upload with OCR, sorting and confirmed fields · pre-flight
check (red blocks, amber needs a named note, clinical items need a doctor) · IRDAI 1-hour and 3-hour clocks ·
query desk (Q1–Q8, replies drafted from the record, doctor sign-off) · follow-up letters with PDF · bank statement
import and matching · leakage L1–L7, payer scorecards, owner's pack, CSV exports · NHCX via aeternix-core ·
setup, payers, roles, live updates.

**Open:**
- Product (`/`): NHCX sending from the claim screens; adding users from the UI.
- Letter sweep and owner digest run by button; to be scheduled.
- NHCX: real sandbox not yet connected; Get Policy, enhancement (13), timeout follow-up not built.
- ABHA desk (ABDM M1) stays in aeternix-core.
- `npm audit` warnings to tidy before production.

## Security and data protection

### Where data is today
| Thing | Where | OK for |
|---|---|---|
| Database, logins, documents (current Supabase project) | **Mumbai (ap-south-1)**, free plan | **Synthetic / demo data only** until the gaps below are closed |
| Engine, web app | Developers' laptops (`localhost`) | Testing |
| NHCX | Local mock with dummy keys | Testing |

**No real patient data goes into the current project.** It is outside India, and the team's own design rule (D7) and
the DPDP Act point to keeping health data in India. Before a pilot: create a new project in **Mumbai (ap-south-1)**,
run the migrations and seed there, and switch the `.env` values (about 15 minutes, no code changes). The engine host
must also be in India (Fly.io `bom`, or a Mumbai provider).

### What protects data now
- **Hospital isolation:** row-level security on every table; tested that a second hospital sees nothing.
- **No writes from the browser:** browsers can only read; every change goes through the engine, which checks the
  user's role and hospital on each request.
- **Logins:** Supabase Auth. The engine verifies each request's token (JWKS or the project's JWT secret).
- **Audit trail:** `case_events` cannot be edited or deleted (database trigger). Original documents are stored
  unchanged in a **private** bucket, named by SHA-256; viewing uses links that expire in 5 minutes.
- **Messages out:** the owner's pack and digests carry case numbers, not patient names.
- **NHCX:** JWE encryption in transit (as the exchange requires); stored wire copies are encrypted.

### Known gaps (fix before real patients)
| Gap | Risk | Fix |
|---|---|---|
| **NHCX callbacks only check that a `bearer_auth` header exists**, not that it is the gateway's | Someone who finds the URL could post fake insurer decisions (they would still need a valid conversation ID) | Verify the gateway's token or signature on every callback; allow only the gateway's IPs |
| Readable copies of NHCX messages (`nhcx_exchanges.plain`) and document text (`document_pages`) are stored unencrypted in the database | Patient data in plain text if the database leaks | Encrypt these columns, or keep only what the UI needs; set a retention period |
| Server keys in `.env` files on laptops | Leak gives full database access | Keep `.env` out of git (already ignored); use the host's secret store in production; rotate keys if a laptop is lost |
| `SUPABASE_SERVICE_ROLE_KEY` bypasses all RLS | Full access if leaked | Engine only; never in `web/`, chat, screenshots or tickets |
| `dev-keys/` are dummy NHCX keys | None for the mock; must never reach production | Ignored by git; production keys come from NHCX onboarding |
| `AETERNIX_DEMO_MODE=true` lets the UI choose the insurer's answer | Must never be on against a real gateway | Off in production; the engine ignores scenarios unless demo mode is on |
| No rate limiting, no MFA, no session timeout policy | Brute force or shared-computer misuse | Supabase MFA for staff, rate limits on the engine, shorter sessions |
| Free Supabase plan: daily backups only, project pauses when idle | Data loss window, demo downtime | Paid plan with point-in-time recovery before a pilot |
| `npm audit` warnings (dev tooling) | Low (dev server only) | Update versions before production |
| No DPDP paperwork yet | Legal | Consent and notice at admission, data processing agreement with each hospital, breach process, retention policy |

### Never share
`.env` files, database password, service role key, private keys, or real patient documents in chat, email,
screenshots or GitHub issues. Use synthetic data for bug reports.

## Before real patients
1. **Mumbai region:** done (project moved to ap-south-1); the engine host must be in India too.
2. **Fix the known security gaps** above, starting with NHCX callback verification and column encryption.
3. **Clinical sign-off** of `engine/rules/clinical.yaml` and the SNOMED codes.
4. **Scheme rules** marked UNVERIFIED checked against current circulars.
5. **Letter citations** for grievance and ombudsman escalation reviewed by legal or operations.
6. **Accuracy on real files:** check OCR and field extraction on consented real documents from the pilot hospital.
7. **DPDP:** consent at admission, agreements with the hospital, retention and breach process.
