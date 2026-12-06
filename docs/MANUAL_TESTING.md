# Aeternix Claims Engine: running it and testing it by hand

For one person running the whole system on a laptop and testing it through the screens. The automated tests
(`pytest`) check the code; this guide checks that a hospital could actually use it.

**Use dummy data only.** Everything here uses the made-up patients from the sample files. No real patient data goes
into AI Studio (Gemini) or a test project.

Contents
1. What runs where
2. One-time setup
3. Start it (the terminals)
4. Accounts and roles
5. Make test data
6. Test scripts, screen by screen (A to K)
7. What to check after each script
8. Resetting and starting over
9. Reporting a problem
10. Quick reference

---

## 1. What runs where

| Piece | What it is | Where it runs |
|---|---|---|
| Engine API | FastAPI, port 8080. Everything goes through it | Terminal 1 |
| Worker | Runs the queued jobs: reading documents, checks, nightly learning, alerts, the digest | Terminal 2 |
| Web | Vite, port 5173. Serves the product, the old desk app and the console | Terminal 3 |
| NHCX mock insurer | A fake insurer gateway, port 8000 (optional) | Terminal 4 |
| Claims mail server | Takes mail sent to the claims inbox; port 2525 locally (optional) | Terminal 5 |
| Database and logins | Supabase project (Postgres, Auth, Storage) | Cloud |
| AI models | `fake` (offline), `gemini` (AI Studio, dummy data only) or `vertex` (India) | Cloud or none |

**Addresses once running**

| Address | What |
|---|---|
| `http://localhost:5173/app/` | **The product**, the one to test (the sandbox's design on the real engine) |
| `http://localhost:5173/console/` | The Aeternix console (also shown inside the product, under *Aeternix team*) |
| `http://localhost:5173/` | The old desk app (still works; no longer needed) |
| `http://localhost:8080/docs` | Engine API documentation |
| `http://localhost:8000/docs` | NHCX mock documentation |

The trailing slash matters: `/app/` and `/console/`, not `/app` or `/console`.

---

## 2. One-time setup

### 2.1 Tools (Ubuntu or WSL)
```bash
sudo apt install -y git tesseract-ocr poppler-utils nodejs npm
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.bashrc
node -v        # must be 18 or higher
```
If Node is too old: `curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt install -y nodejs`

### 2.2 The code
```bash
cd ~/Aeternix/aeternix
git checkout engines-v1
git pull ~/Downloads/engines-v1.bundle engines-v1        # each time a new bundle arrives
```

### 2.3 Python
```bash
cd ~/Aeternix/aeternix
uv venv .venv --python 3.12
source .venv/bin/activate
uv pip install -r engine/requirements.txt
uv pip install -e nhcx/aeternix-core -e nhcx/nhcx-mock
```
If you see `externally-managed-environment`, the virtual environment is not active: run `source .venv/bin/activate`.
If you see `No module named aeternix_core`, run the last line again.

### 2.4 Supabase (once per project)
1. Use a test project in **Mumbai (ap-south-1)**.
2. **SQL editor:** run each file in `supabase/migrations/` once, in order, **0001 to 0022**. If the project already has
   some of them, run only the ones it is missing. To see which tables exist:
   `select table_name from information_schema.tables where table_schema='public' order by 1;`
3. **Authentication → Users → Add user** (tick *Auto confirm*). For a full test, make five:
   `contact@aeternix.in` (owner), `desk@aeternix.in`, `doctor@aeternix.in`, `accounts@aeternix.in`, and one spare.
4. If the project is new, run `supabase/seed.sql` once (with `CHANGE-ME@example.com` replaced by the owner's email).
5. Link the users to the hospital with their roles (SQL editor). Later you can do this from the product, under
   **Access control → People**.
```sql
insert into profiles (user_id, hospital_id, full_name, role)
select u.id, (select id from hospitals order by created_at limit 1), x.name, x.role::user_role
from auth.users u
join (values ('contact@aeternix.in',  'Aeternix Admin', 'owner'),
             ('desk@aeternix.in',     'Insurance Desk', 'desk'),
             ('doctor@aeternix.in',   'Dr Test',        'doctor'),
             ('accounts@aeternix.in', 'Accounts',       'accounts')) as x(email, name, role)
  on lower(u.email) = x.email
on conflict (user_id) do update set role = excluded.role, full_name = excluded.full_name;
```
Check it: `select u.email, p.role from profiles p join auth.users u on u.id=p.user_id;`

### 2.5 Settings files
```bash
cp engine/.env.example engine/.env
cp web/.env.example web/.env
python nhcx/aeternix-core/scripts/gen_dev_keys.py dev-keys      # dummy keys for the NHCX mock only
```

`engine/.env` for local testing:
```ini
SUPABASE_URL=https://<project-ref>.supabase.co
DATABASE_URL=postgresql://postgres.<project-ref>:<password>@aws-0-ap-south-1.pooler.supabase.com:5432/postgres
SUPABASE_SERVICE_ROLE_KEY=<service_role / secret key>    # needed for uploads and for adding new logins from the UI
SUPABASE_JWT_SECRET=                                      # leave empty on new projects
CORS_ORIGINS=http://localhost:5173
APP_ENV=development
SIGNOFF_REQUIRED=true

MODEL_PROVIDER=fake           # fake: no AI calls, reads text PDFs. gemini: AI Studio, DUMMY DATA ONLY
GEMINI_API_KEY=               # only with MODEL_PROVIDER=gemini; never commit it

NHCX_ENABLED=true             # false if you skip the NHCX mock
AETERNIX_NHCX_BASE_URL=http://127.0.0.1:8000
AETERNIX_ENVELOPE_MODE=jwe
AETERNIX_KEYS_DIR=../dev-keys
AETERNIX_DEMO_MODE=true

CARD_SECRET=any-long-random-string-for-local
PUBLIC_BASE_URL=http://localhost:8080
# WhatsApp: leave empty unless testing with a real Meta number (section 6, script I)
WHATSAPP_TOKEN=
WHATSAPP_APP_SECRET=
WHATSAPP_PHONE_NUMBER_ID=
WHATSAPP_VERIFY_TOKEN=
```
If the database password has special characters (`@ # / : ? %`), encode it:
`python3 -c "import urllib.parse,getpass; print(urllib.parse.quote(getpass.getpass(), safe=''))"`

`web/.env`:
```ini
VITE_SUPABASE_URL=https://<project-ref>.supabase.co
VITE_SUPABASE_ANON_KEY=<anon / publishable key>
VITE_ENGINE_URL=http://localhost:8080
```

Check the database connection:
```bash
cd engine && python -c "from app.db import pool; print(pool().connection().__enter__().execute('select count(*) from hospitals').fetchone())"
```
It should print a count of at least 1.

---

## 3. Start it (the terminals)

Open each terminal in `~/Aeternix/aeternix`. Terminals 1 to 3 are always needed; 4 and 5 only for those tests.

**Terminal 1: Engine API**
```bash
source .venv/bin/activate && cd engine
uvicorn app.main:app --port 8080 --reload
```
Ready when it prints `Application startup complete`. Check: open `http://localhost:8080/docs`.

**Terminal 2: Worker** (documents are read, checks run and the nightly jobs happen here; without it, uploads sit at "queued")
```bash
source .venv/bin/activate && cd engine
python -m app.worker
```

**Terminal 3: Web**
```bash
cd web
npm install          # first time, and after a bundle that changes package.json
npm run dev
```
Open `http://localhost:5173/app/`.

**Terminal 4: NHCX mock insurer** (optional; for script F)
```bash
source .venv/bin/activate && cd nhcx/nhcx-mock
NHCX_MOCK_CALLBACK_BASE_URL=http://127.0.0.1:8080 NHCX_MOCK_ENVELOPE_MODE=jwe NHCX_MOCK_KEYS_DIR=../../dev-keys \
  uvicorn nhcx_mock.main:app --app-dir src --port 8000
```
The envelope mode (`jwe` or `plain`) must match `AETERNIX_ENVELOPE_MODE` in `engine/.env`.

**Terminal 5: Claims mail server** (optional; for script H). Locally on port 2525, without TLS:
```bash
source .venv/bin/activate && cd engine
MAIL_PORT=2525 MAIL_TLS_CERT= MAIL_TLS_KEY= python -m app.mail_server
```

**Stopping:** `Ctrl+C` in each terminal.

---

## 4. Accounts and roles

| Role | Does in the product |
|---|---|
| Insurance desk | Admits, adds documents, edits the bill and details, confirms read values, checks and signs off, files, records the payer's replies |
| Doctor | Signs clinical query replies, advises discharge, clears clinical items |
| Accounts | Bank match, settlements, deductions |
| Hospital owner | Setup, run mode, people, senders, approves learned rules; sees everything |
| Admin | Everything (for Aeternix use) |

**Test several roles at once:** a normal window, a private window and another browser are three separate sign-ins.
Refresh the page after changing someone's role.

---

## 5. Make test data

Run these once, from `~/Aeternix/aeternix/engine` with the virtual environment active. The files land in `~/axtest`.

**Sample claim documents** (made-up patient Ravi Kumar, gallstones surgery; dates set to today):
```bash
mkdir -p ~/axtest && python -c "
import datetime
from tests.sample_docs import DOCS, pdf
t = datetime.date.today().strftime('%d/%m/%Y')
for k in DOCS: open(f'$HOME/axtest/{k}.pdf', 'wb').write(pdf(k, adm=t, dis=t))
print(list(DOCS))"
```
You get: `policy_card`, `id_proof`, `admission_note`, `usg` (scan supporting the diagnosis), `usg_normal` (a scan that
does **not** support it), `usg_other_name` (a scan for a **different patient**), `discharge_summary`, `ot_notes`, `bill`.

**A past-claims ZIP for Replay** (40 made-up claims with folders of PDFs, a TPA register and a bank statement):
```bash
python -m tests.bundle ~/axtest/replay_bundle.zip
```

**When admitting the sample patient**, use the details on the documents, so the engine's cross-checks pass:
name **Ravi Kumar**, male, age 46 (date of birth any day in 1980), payer **Insurer C** (via TPA Two),
policy **IC-2026-778812**, sum insured **₹3,00,000**, doctor **Dr. A. Mehta**, diagnosis **Symptomatic cholelithiasis**,
ICD-10 **K80.2**.

---

## 6. Test scripts

Each script says who to sign in as, what to do, and what you should see. Tick each line. If something differs,
screenshot it (section 9).

### A. Sign-in, shell and Engine room (owner, 5 min)
1. Open `/app/`, sign in as `contact@aeternix.in`.
   - [ ] The black sidebar shows: Overview, The seven engines, Money, Foundation, Hospital, and **Aeternix team**.
   - [ ] The top bar shows the hospital name, today's date, your name and role.
2. **Engine room**
   - [ ] Seven engine cards with numbers; three loop lines; the strip "Under all seven" (gateway, audit, access).
   - [ ] The status line (Draft → Reconciled, Denied). Click a status: Claims opens filtered to it.
   - [ ] "Waiting for a person" lists items; clicking one opens its claim.
   - [ ] "What the engine did" lists recent steps.
3. Sign out, sign in as `desk@aeternix.in`.
   - [ ] No *Aeternix team* section for the desk.
4. Sign in with a wrong password.
   - [ ] A clear error; no crash.

### B. A cashless claim from admission to approval (desk, 20 min). The main test.
1. **Claims → New admission.** Fill in the sample patient's details (section 5). **Admit**.
   - [ ] The claim opens. Status pill **Draft**, stage **Admitted**. The progress bar starts at Draft.
2. **Act on this claim → Start pre-auth.**
   - [ ] The stage changes to **Pre-auth**.
3. **Check and sign off** now, before adding any paper.
   - [ ] Result **Blocked**, with red items: policy card missing, photo ID missing, admission note missing, no report.
   - [ ] The **Sign off** button is disabled. Close the window.
4. **Act on this claim → File pre-auth**, with an estimate.
   - [ ] Refused, with a message naming the red items still open. Nothing was filed.
5. **Add documents:** choose `policy_card.pdf`, `id_proof.pdf`, `admission_note.pdf` and `usg.pdf` together, and leave
   *What is it?* as "Let the engine sort it". **Upload**.
   - [ ] After a few seconds (the worker must be running), the **1 Ingestion** tab lists four documents, each with the
     right type, and the fields read from each, with page numbers and confidence.
6. On the **1 Ingestion** tab, **Confirm** each value (or **Change** one to correct it).
   - [ ] Each turns to *Confirmed*. The **Ingestion** count in the sidebar goes down.
7. **Bill** tab → **Add line**: Room, "General ward", qty 3, rate 2500 → **Save bill**.
   - [ ] The bill shows ₹7,500 and "The payer should pay" fills in. Add a non-medical line (category *nonpayable*,
     "Toiletries kit", 1 × 300) → **Save bill**: "Non-payable to payer" shows ₹300.
8. **Check and sign off** again.
   - [ ] Result **Clean** (or only warnings). Red 0. **Sign off as <your name>** is enabled. Sign.
   - [ ] The status pill becomes **Ready**. The **4 Resolution** tab shows your sign-off on this version.
9. **Edit claim details:** change the doctor's HPR id. Save.
   - [ ] A new version appears on the **2 Record** tab, and the status drops back from Ready (the sign-off was on the
     older version). **Check and sign off** once more.
10. **File pre-auth** with an estimate of ₹90,000.
    - [ ] Status **Filed**, stage **Pre-auth with payer**. The **5 Tracking** tab shows a running pre-auth clock.
    - [ ] The **2 Record** tab shows a locked version with a filing label.
11. **Payer sent a query**: type "Please send the ultrasound report and the indication for surgery".
    - [ ] Status **Queried**. The **6 Query** screen lists it.
12. **Reply sent to the query**, then **Pre-auth approved** with ₹85,000.
    - [ ] Status **Approved**, stage **In treatment**. The money panel shows Approved ₹85,000. The clock shows *Met*.

### C. Discharge, claim file and settlement (desk, doctor, accounts, 15 min)
Continue the claim from B.
1. As **doctor** (another window): open the claim → **Discharge advised**.
2. As **desk**: **Add documents** → `discharge_summary.pdf`, `ot_notes.pdf`, `bill.pdf`. Confirm the read values.
3. **Check and sign off** (final approval) → sign → **Request final approval** with the final bill.
   - [ ] A final-approval clock starts.
4. **Final approval received** → **Prepare the claim file** → **Check and sign off** → **Submit the claim**.
   - [ ] Status **Filed** again, stage **Claim submitted**.
5. **Settlement letter received**: settled ₹80,000, any reference.
   - [ ] Status **Settled**. **Claim to cash** shows it as settled, money awaited.
6. As **accounts**: **Bank match → Use a sample statement** (dummy data only).
   - [ ] Credits appear; one points at your claim with **exact** or **likely**. **Confirm**.
   - [ ] The claim's status becomes **Reconciled**; **In the bank** shows the amount.
   - [ ] Try **Match by hand** on another credit (type a case number) and **Not a claim** on one (give a reason).

### D. Things that must be refused (15 min). Nothing here should succeed.
- [ ] Upload `usg_other_name.pdf` (another patient's scan) to the claim: Check and sign off flags a name mismatch.
- [ ] A new claim with `usg_normal.pdf` as the only report: the Scrubber warns the report doesn't support the diagnosis.
- [ ] As **owner**, open a claim: there is no **File** button (the owner is read-only on claim work).
- [ ] As **desk**, a clinical query reply: **Sign** is disabled ("A doctor signs this reply").
- [ ] In **Resolution**, a blocking flag shows "Fix on the claim", with no Dismiss button.
- [ ] **Accept risk** on a warning without a reason: it asks for one; it can't be skipped.
- [ ] Open the filed version on **2 Record**: it is locked; no edit changes it (any change makes a new version).
- [ ] **Setup → Shadow**, then admit a new claim: the claim says *shadow*; **Act on this claim** says nothing is
  signed off or filed from here. Switch back to **Assist** afterwards.
- [ ] Sign out, paste a claim's address (`/app/#claim-…`) into the address bar: you get the sign-in page, not the claim.

### E. The seven engine screens (owner, 15 min)
For each, check the numbers match what you did in B and C.
- [ ] **Ingestion:** pages and fields read; *To verify* lists only unconfirmed values; *Arrived by mail and WhatsApp*.
- [ ] **Claim Record:** your claim's versions in order, with the locked filing versions.
- [ ] **Scrubber:** flags by family, the rules that fired most, the latest checks, the rulebook layers.
- [ ] **Resolution:** open flags, tasks (**Done** works), cleared flags (how), sign-offs with names.
- [ ] **Submission & Tracking:** claims with payers, clocks (running, met, late), payer replies, messages sent.
- [ ] **Query:** your query, its status, and who signed.
- [ ] **Knowledge:** deductions studied; learned rules waiting (Approve or Reject with a reason); **Learn now** runs.

### F. NHCX path (desk, 15 min; needs Terminal 4)
1. **Setup → Payers**: Insurer C's NHCX code is `mock-payer@hcx` (set it under *Aeternix team → Payer clocks and tariffs*).
2. Admit a claim as in B and file pre-auth. It goes to the mock insurer instead of being recorded by hand.
   - [ ] The payer's answer arrives by itself on **5 Tracking → From the payer** (source: NHCX).
3. Open the old desk app at `/` for that claim's NHCX tab if you want to see each message (*Under the hood*).

### G. Money and reports (owner or accounts, 10 min)
- [ ] **Claim to cash:** the buckets add up; "From bill to bank" bars: billed minus discount, family, leakage, TDS
  and outstanding equals what is in the bank.
- [ ] **Leakage:** causes with amounts; the claims list; **Download CSV** opens in a spreadsheet.
- [ ] **Reports:** a scorecard for each payer; ageing; both CSVs download.

### H. The claims inbox (mail) (owner, 10 min; needs Terminal 5)
1. **Access control → Senders → Add a sender**: Email, Hospital staff, address `desk@test.local`, untick *Require a
   DKIM signature* (local mail is unsigned). Note the claims inbox address shown at the top of the card,
   `claims+<slug>@in.aeternix.in`.
2. Send a mail with a sample PDF to the local mail server (replace `<slug>`):
```bash
python - <<'EOF'
import smtplib, os
from email.message import EmailMessage
m = EmailMessage()
m["From"], m["To"], m["Subject"] = "desk@test.local", "claims+<slug>@in.aeternix.in", "Ravi Kumar documents"
m.set_content("Policy card attached")
m.add_attachment(open(os.path.expanduser("~/axtest/policy_card.pdf"), "rb").read(), maintype="application", subtype="pdf", filename="policy_card.pdf")
smtplib.SMTP("localhost", 2525).send_message(m)
print("sent")
EOF
```
   - [ ] **Ingestion → Arrived by mail and WhatsApp** lists it, *processed*, linked to the Ravi Kumar claim (or
     *not linked* if none matches).
3. Send the same from an unregistered address (`From: stranger@test.local`).
   - [ ] It shows as *unknown sender*; nothing is read from it.
4. Send to `claims+wrong@in.aeternix.in`.
   - [ ] The mail server refuses it (an error in your terminal).

### I. WhatsApp (needs a real Meta test number; skip otherwise)
Needs the Meta app with `WHATSAPP_*` in `engine/.env`, and the engine reachable from the internet
(for example `cloudflared tunnel --url http://localhost:8080`), with the webhook in Meta set to
`<tunnel URL>/whatsapp/webhook` and the same verify token.
1. **Access control → Add a sender**: WhatsApp, Hospital staff, your phone with `+91…`, and your Aeternix login.
2. From that phone, send a photo of a document to the business number.
   - [ ] It shows under *Arrived by mail and WhatsApp*.
3. Make an alert happen (a pre-auth clock close to breach) and check the claim card link opens on the phone.
4. Sign-in codes over WhatsApp: still go out in Shadow mode (decision D-001).

### J. People, senders and access (owner, 10 min)
1. **Access control → People → Add a person**: an email that already has a login (the spare user), role Accounts.
   - [ ] Added at once, no password shown. They can sign in and see Accounts' view.
2. Add a person with a new email.
   - [ ] With `SUPABASE_SERVICE_ROLE_KEY` set: a **one-time password** is shown once. Sign in with it in a private window.
   - [ ] Without it: a clear message saying what to set.
3. Change someone's role in the dropdown; they refresh and see the new role.
4. **Remove** a person: they lose access (their next page load says so). Their earlier actions are still in the **Audit log**.
5. Try to remove yourself: refused. Try to demote the only owner: refused.
6. **Audit log:** search for "signoff" and your name; switch between People, Engine and Claims.
7. **Model gateway:** with `MODEL_PROVIDER=fake`, calls show as the fake provider; with Gemini, calls, cost and masking.

### K. Replay of past claims (Aeternix team, 20 min)
1. **Aeternix team → Imports and Replay → Upload bundle (ZIP)** → `~/axtest/replay_bundle.zip`.
   - [ ] A progress bar moves through the steps to *built* (it runs in batches; the worker must be running).
2. Open the import: the review queue (*check link*, *conflict: resolve* open the review tab). Resolve a few.
3. Start a Replay run.
   - [ ] Progress shows claims done. The scores show what the engine would have caught, in rupees.
4. Back in the product: **Claims → Imported history** lists them; **Live claims** does not.
5. **Payer clocks and tariffs**, **Model bake-off** and **Model cost** open inside the product; *Open full screen* works.

---

### L. Demo: drop a claim (desk, 5 min)
The quickest way to show the engine. Make fresh demo papers first (each pack is a new made-up patient, so a pack
can only be dropped once; make more for each demo):
```bash
cd engine && python scripts/demo_pack.py ~/axtest/demo 5
```
Each pack has a discharge summary, an itemised bill and a policy e-card. Pack 3 also has a lab report of another patient.
1. **Claims → Drop a claim**, or drag a pack's PDFs anywhere onto the Claims page.
   - [ ] Each paper shows what it is; the patient, payer, policy, diagnosis, ICD-10, doctor, sum insured, room rent
     limit and bill lines are filled in, each with the paper and page it came from.
   - [ ] With pack 3: a red box, "The papers disagree", naming the two patient names and where each was read.
2. Choose **Going home: start at final approval (demo)** → **Start the claim**.
   - [ ] The claim opens and **Check and sign off** opens by itself, with: non-medical items billed to the payer,
     the room-rent proportionate cut in rupees, and the bill lines not adding up to the printed total.
3. Tick the safe fix (moves non-medical items to the family's bill) → **Apply**. **Accept risk** on the rest, with a reason.
   **Sign off** → **Request final approval**. Status: **Filed**.
4. **Payer sent a query** → the Query screen; **Final approval received**, then on to settlement and the bank (script C).
5. Drop the same pack again.
   - [ ] "Already on another claim", with a link to it; no second claim is made.

## 7. What to check after each script

- **Terminal 1 (engine):** no red `Traceback`. A `403` or `422` line for a refused action is fine.
- **Terminal 2 (worker):** jobs end `done`, not `failed` again and again.
- **The browser:** no red error box you didn't expect. Press `F12` → Console for errors if a screen looks empty.
- **Numbers agree across screens:** the claim's money panel, Claim to cash, Leakage and Reports should tell the same story.

Useful checks in the Supabase SQL editor:
```sql
select status, count(*) from jobs group by 1;                                  -- anything stuck or failed?
select name, created_at from events order by created_at desc limit 20;        -- what the engine just did
select case_number, stage, run_mode from cases order by created_at desc limit 10;
```

---

## 8. Resetting and starting over

- **One claim gone wrong:** admit a new one; nothing needs deleting.
- **Everything (test project only!):** in the SQL editor, delete the test claims. This keeps users, payers and setup:
```sql
-- TEST PROJECT ONLY
truncate cases, bank_credits, inbound_messages, imports restart identity cascade;
```
- **Switch to the demo data again:** run script B to make fresh claims.

---

## 9. Reporting a problem

For each problem, note:
1. Which script and step (for example "B.8").
2. Who was signed in.
3. What you expected, and what happened.
4. A screenshot of the screen, and the last 20 lines of Terminal 1 and Terminal 2.
5. The claim's number (shown under the patient's name, like `AX-2611-0009`).

---

## 10. Quick reference

```bash
# every session, four terminals, from ~/Aeternix/aeternix
source .venv/bin/activate && cd engine && uvicorn app.main:app --port 8080 --reload     # 1 engine
source .venv/bin/activate && cd engine && python -m app.worker                         # 2 worker
cd web && npm run dev                                                                   # 3 web
source .venv/bin/activate && cd nhcx/nhcx-mock && NHCX_MOCK_CALLBACK_BASE_URL=http://127.0.0.1:8080 \
  NHCX_MOCK_ENVELOPE_MODE=jwe NHCX_MOCK_KEYS_DIR=../../dev-keys uvicorn nhcx_mock.main:app --app-dir src --port 8000   # 4 NHCX
source .venv/bin/activate && cd engine && MAIL_PORT=2525 MAIL_TLS_CERT= MAIL_TLS_KEY= python -m app.mail_server       # 5 mail

# after pulling a new bundle
git pull ~/Downloads/engines-v1.bundle engines-v1
uv pip install -r engine/requirements.txt          # if requirements changed
(cd web && npm install)                             # if package.json changed
# then run any new files in supabase/migrations/ in the SQL editor

# code-level tests (optional; need a local Postgres)
cd engine && TEST_DATABASE_URL=postgresql://... python -m pytest -q tests
```

| Problem | Fix |
|---|---|
| `/console` shows the desk app | Use `/console/` with the slash |
| Uploads stay *queued* | Start the worker (Terminal 2) |
| "Not linked to a hospital" after sign-in | The user has no row in `profiles` (section 2.4, step 5) |
| CORS error in the browser | `CORS_ORIGINS=http://localhost:5173` in `engine/.env`, restart Terminal 1 |
| Adding a new person fails | Set `SUPABASE_SERVICE_ROLE_KEY` in `engine/.env` |
| Mail is *unknown sender* | Add the sender under Access control; untick DKIM for local tests |
| NHCX calls fail | Terminal 4 running, and the same envelope mode in both places |
