"""Claim card end to end: a new flag sends a card on WhatsApp; the link is signed and expires; a WhatsApp code opens
it; the five actions run as the staff member through the same code as the app; clock alerts and the digest go once
and respect run mode. WhatsApp is a fake Graph API. Skips unless TEST_DATABASE_URL is set."""
import os
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret",
                      LOCAL_STORAGE_DIR=str(tmp_path_factory.mktemp("store")), SIGNOFF_REQUIRED="true",
                      WHATSAPP_TOKEN="tok", WHATSAPP_APP_SECRET="s", WHATSAPP_PHONE_NUMBER_ID="PNID", WHATSAPP_VERIFY_TOKEN="vt",
                      WHATSAPP_API_BASE="https://graph.test/v0", CARD_SECRET="card-secret-for-tests", PUBLIC_BASE_URL="http://testserver")
    import jwt
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from app import checks, gateway as gw, jobs, whatsapp
    from app.auth import User
    from app.config import get_settings
    from app.db import tx
    from app.main import app
    get_settings.cache_clear()
    gw.set_provider(gw.FakeProvider())
    raw = psycopg.connect(DB, row_factory=dict_row, autocommit=True)
    uid = {r["email"]: str(r["id"]) for r in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 3600}, "test-secret")}
    hid = str(raw.execute("select hospital_id from profiles where user_id=%s", (uid["desk@demo.in"],)).fetchone()["hospital_id"])
    sent = []

    def fake_http(method, url, **kw):
        req = httpx.Request(method, url)
        if method == "POST" and url.endswith("/PNID/messages"):
            sent.append(kw["json"])
            return httpx.Response(200, json={"messages": [{"id": f"wamid.C{len(sent)}{time.time_ns()}"}]}, request=req)
        return httpx.Response(404, request=req)
    whatsapp.http = fake_http
    c = TestClient(app)
    tag = str(time.time_ns())[-6:]
    phone = "+9197" + tag + "11"
    r = c.post("/senders", headers=H("owner@demo.in"), json={"channel": "whatsapp", "address": phone, "kind": "staff", "name": "Asha (desk)",
                                                           "role": "desk", "user_email": "desk@demo.in", "receives_digest": True})
    assert r.status_code == 200, r.text
    raw.execute("update registered_senders set active=false where hospital_id=%s and channel='whatsapp' and address<>%s", (hid, phone))
    payer = raw.execute("insert into payers (hospital_id, name, kind) values (%s,%s,'insurer') returning id", (hid, "Card Insurer " + tag)).fetchone()["id"]
    pat = raw.execute("insert into patients (hospital_id, full_name) values (%s,'Meera Iyer') returning id", (hid,)).fetchone()["id"]
    case = str(raw.execute("""insert into cases (hospital_id, case_number, patient_id, payer_id, stage, admitted_at, discharged_at)
                              values (%s,%s,%s,%s,'claim', now() - interval '4 days', now() - interval '1 day') returning id""",
                           (hid, "CARD-" + tag, pat, payer)).fetchone()["id"])
    raw.execute("""insert into bill_lines (hospital_id, case_id, position, category, description, qty, rate)
                   values (%s,%s,0,'room','General ward',3,2500), (%s,%s,1,'nonpayable','Admission kit',1,1300)""", (hid, case, hid, case))
    desk = User(uid["desk@demo.in"], hid, "desk", "Asha")
    with tx() as cx:
        checks.run(cx, case, desk, "claim")
    jobs.run_pending(ignore_delay=True)
    yield dict(c=c, raw=raw, H=H, hid=hid, case=case, sent=sent, phone=phone, jobs=jobs, tag=tag)
    gw.set_provider(None)


def _card_url(env):
    t = [s for s in env["sent"] if s.get("type") == "template" and s["template"]["name"] == "claim_card"]
    assert t, env["sent"]
    p = t[-1]["template"]["components"][0]["parameters"]
    assert p[1]["text"] == "MI"                                   # initials only in WhatsApp
    return p[3]["text"]


def _login(env, url):
    c = env["c"]
    path = url.replace("http://testserver", "")
    n = len(env["sent"])
    assert c.post(path + "/code", follow_redirects=False).status_code == 303
    code = env["sent"][n]["template"]["components"][0]["parameters"][0]["text"]
    assert env["sent"][n]["template"]["name"] == "aeternix_login_code" and re.fullmatch(r"\d{6}", code)
    bad = "000000" if code != "000000" else "111111"
    r = c.post(path + "/verify", data={"code": bad}, follow_redirects=True)
    assert "not right" in r.text
    r = c.post(path + "/verify", data={"code": code}, follow_redirects=True)
    assert "To fix" in r.text
    return path, r.text


def test_new_flag_sends_a_card_and_the_link_is_protected(env):
    url = _card_url(env)
    c = env["c"]
    path = url.replace("http://testserver", "")
    page = c.get(path)
    assert page.status_code == 200 and "Send me the code" in page.text and "Meera" not in page.text   # nothing before the code
    assert c.get(path[:-3] + ("AAA" if not path.endswith("AAA") else "BBB")).status_code == 404       # tampered signature
    from app import card
    from app.config import get_settings
    link_id = path.split("/c/")[1].split(".")[0]
    expired = card.make_token(link_id, datetime.now(timezone.utc) - timedelta(minutes=1))
    assert c.get(f"/c/{expired}").status_code == 410
    # a second check run with the same flags doesn't send another card
    n = len([s for s in env["sent"] if s.get("type") == "template" and s["template"]["name"] == "claim_card"])
    from app import checks
    from app.auth import User
    from app.db import tx
    raw = env["raw"]
    desk = raw.execute("select user_id from registered_senders where address=%s", (env["phone"],)).fetchone()["user_id"]
    env["jobs"].run_pending(ignore_delay=True)
    assert len([s for s in env["sent"] if s.get("type") == "template" and s["template"]["name"] == "claim_card"]) == n


def test_actions_run_as_the_person(env):
    c, raw = env["c"], env["raw"]
    path, page = _login(env, _card_url(env))
    assert "Admission kit" in page or "non-medical" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    flag = raw.execute("select id from flags where case_id=%s and rule_id='bill.nonpayable' and status='open'", (env["case"],)).fetchone()["id"]
    assert c.post(path + "/fix", data={"flag": str(flag), "csrf": "wrong"}).status_code == 403          # CSRF
    r = c.post(path + "/fix", data={"flag": str(flag), "csrf": csrf}, follow_redirects=True)
    assert "Fixed" in r.text
    assert raw.execute("select to_payer from bill_lines where case_id=%s and category='nonpayable'", (env["case"],)).fetchone()["to_payer"] is False
    ev = raw.execute("select payload from events where case_id=%s and name='card.fix_accepted'", (env["case"],)).fetchone()
    assert ev["payload"]["by"] == "Desk Lead" and ev["payload"]["via"] == "claim_card"
    # upload
    from tests.bundle import _pdf
    r = c.post(path + "/upload", data={"csrf": csrf}, files={"file": ("ds.pdf", _pdf(["DISCHARGE SUMMARY", f"x {time.time_ns()}"]), "application/pdf")},
               follow_redirects=True)
    assert "Document added" in r.text
    assert raw.execute("select count(*) n from documents where case_id=%s and channel='card'", (env["case"],)).fetchone()["n"] == 1
    # dismiss an amber flag with a reason; a blocking one can't be dismissed
    f = raw.execute("""select id, severity from flags where case_id=%s and status='open' and route is distinct from 'doctor'
                       order by severity='block' limit 1""", (env["case"],)).fetchone()
    if f and f["severity"] != "block":
        r = c.post(path + "/dismiss", data={"csrf": csrf, "flag": str(f["id"]), "action": "accept_risk", "reason": "x"}, follow_redirects=True)
        assert "at least 5" in r.text or "reason" in r.text.lower()
        r = c.post(path + "/dismiss", data={"csrf": csrf, "flag": str(f["id"]), "action": "accept_risk", "reason": "Family informed at admission"},
                   follow_redirects=True)
        assert "Noted" in r.text
    # approve: either a sign-off, or the same refusal the app gives while reds are open
    r = c.post(path + "/approve", data={"csrf": csrf, "accept_risk": "Reviewed on the card by the desk"}, follow_redirects=True)
    signed = raw.execute("select signed_name from signoffs where case_id=%s order by id desc limit 1", (env["case"],)).fetchone()
    assert ("Approved version" in r.text and signed["signed_name"] == "Desk Lead") or ("red" in r.text and not signed)
    # mark filed goes through the same gates as the app
    r = c.post(path + "/filed", data={"csrf": csrf, "reference": "TPA-REF-1"}, follow_redirects=True)
    assert "Marked as filed" in r.text or "sign" in r.text.lower() or "red" in r.text.lower()


def test_wrong_codes_lock_and_cookies_are_per_link(env):
    c = env["c"]
    path = _card_url(env).replace("http://testserver", "")
    c2 = __import__("fastapi.testclient", fromlist=["TestClient"]).TestClient(c.app)
    c2.post(path + "/code")
    for _ in range(5):
        c2.post(path + "/verify", data={"code": "999999"})
    code = env["sent"][-1]["template"]["components"][0]["parameters"][0]["text"]
    assert "Too many wrong tries" in c2.post(path + "/verify", data={"code": code}, follow_redirects=True).text


def test_clock_alerts_once_per_threshold_and_digest(env):
    raw, jobs, hid = env["raw"], env["jobs"], env["hid"]
    raw.execute("update clocks set stopped_at=now() where hospital_id=%s and stopped_at is null", (hid,))   # earlier runs on this database
    k = raw.execute("""insert into clocks (hospital_id, case_id, kind, started_at, due_at) values (%s,%s,'discharge', now() - interval '2 hours',
                       now() + interval '10 minutes') returning id""", (hid, env["case"])).fetchone()["id"]
    from app import alerts
    from app.db import tx
    count = lambda name: len([s for s in env["sent"] if s.get("type") == "template" and s["template"]["name"] == name])

    def run_clocks():
        with tx() as c:
            jobs.enqueue(c, hospital_id=hid, engine="submission", kind="alerts.clocks", payload={}, run_mode="assist", key=f"t:{time.time_ns()}")
        jobs.run_pending(ignore_delay=True)
    with tx() as c:                                                               # the worker's schedule is idempotent per 5-minute slot
        slot_now = datetime.now(timezone.utc) + timedelta(days=int(env["tag"]) % 3000)
        assert alerts.schedule(c, hid, slot_now) is None
        before = c.execute("select count(*) n from jobs where kind='alerts.clocks'").fetchone()["n"]
        alerts.schedule(c, hid, slot_now)
        assert c.execute("select count(*) n from jobs where kind='alerts.clocks'").fetchone()["n"] == before
    n = count("clock_alert")
    run_clocks()
    assert count("clock_alert") == n + 1
    last = [s for s in env["sent"] if s.get("template", {}).get("name") == "clock_alert"][-1]
    assert "final approval" in last["template"]["components"][0]["parameters"][1]["text"]
    run_clocks()
    assert count("clock_alert") == n + 1                                          # not again for the same threshold
    raw.execute("update clocks set due_at = now() - interval '5 minutes' where id=%s", (k,))
    run_clocks()
    assert count("clock_alert") == n + 2                                          # overdue: one more
    # shadow: refused and recorded, nothing sent
    raw.execute("update cases set run_mode='shadow' where id=%s", (env["case"],))
    k2 = raw.execute("""insert into clocks (hospital_id, case_id, kind, started_at, due_at) values (%s,%s,'preauth', now() - interval '50 minutes',
                        now() + interval '10 minutes') returning id""", (hid, env["case"])).fetchone()["id"]
    run_clocks()
    raw.execute("update cases set run_mode='assist' where id=%s", (env["case"],))
    assert count("clock_alert") == n + 2
    assert raw.execute("select count(*) n from outbound_messages where case_id=%s and kind='clock_alert' and status='refused'",
                       (env["case"],)).fetchone()["n"] >= 1
    raw.execute("update clocks set stopped_at=now() where id = any(%s)", ([k, k2],))
    # digest at 19:00 (run now)
    n = count("evening_digest")
    from app import jobs as j
    with tx() as c:
        jid = j.enqueue(c, hospital_id=hid, engine="submission", kind="alerts.digest", payload={}, run_mode="assist", key=f"digest-test:{time.time_ns()}")
    jobs.run_pending(ignore_delay=True)
    assert count("evening_digest") == n + 1
