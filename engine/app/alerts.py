"""Clock alerts and the evening digest (Phase C go 3). Both are engine output, so both go through the run-mode
guard: nothing leaves for shadow or replay claims (recorded as refused).

Clock alerts: an open clock (pre-auth, final approval, claim filing) gets one WhatsApp alert when 30 minutes (or, for
day-long clocks, 1 day) remain, and one when it is overdue, to the hospital's desk numbers, each with a claim card link.
Evening digest: at 19:00 IST, to the staff marked receives_digest: claims needing action, due tomorrow, settled today.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from fastapi import HTTPException

from . import jobs, whatsapp
from .db import tx

IST = timezone(timedelta(hours=5, minutes=30))
LABEL = {"preauth": "pre-authorisation", "discharge": "final approval", "claim_file": "claim filing"}


def _due_text(due: datetime, now: datetime) -> str:
    mins = int((due - now).total_seconds() // 60)
    if mins < 0:
        return f"overdue by {(-mins) // 60} h {(-mins) % 60} min" if -mins >= 60 else f"overdue by {-mins} min"
    if mins < 120:
        return f"in {mins} min"
    return "at " + due.astimezone(IST).strftime("%d %b %H:%M")


@jobs.handler("alerts.clocks")
def clocks(c, job):
    from . import card
    hid = str(job["hospital_id"])
    now = datetime.now(timezone.utc)
    sent = 0
    for k in c.execute("""select k.*, cs.case_number from clocks k join cases cs on cs.id=k.case_id
                          where k.hospital_id=%s and k.stopped_at is null and k.due_at < now() + interval '1 day'""", (hid,)).fetchall():
        span = k["due_at"] - k["started_at"]
        lead = timedelta(minutes=30) if span <= timedelta(hours=12) else timedelta(days=1)
        threshold = "overdue" if k["due_at"] <= now else ("due_soon" if k["due_at"] - now <= lead else None)
        if not threshold or c.execute("select 1 from clock_alerts where clock_id=%s and threshold=%s", (k["id"], threshold)).fetchone():
            continue
        c.execute("insert into clock_alerts (clock_id, threshold) values (%s,%s)", (k["id"], threshold))
        for r in card.recipients(c, hid):
            try:
                whatsapp.send(c, hospital_id=hid, to=r["address"], template="clock_alert",
                              params=[k["case_number"], LABEL.get(k["kind"], k["kind"]), _due_text(k["due_at"], now)],
                              kind="clock_alert", case_id=str(k["case_id"]))
                sent += 1
            except HTTPException:
                pass                                   # refused by run mode: recorded
    return {"sent": sent}


@jobs.handler("alerts.digest")
def digest(c, job):
    hid = str(job["hospital_id"])
    today = datetime.now(IST).date()
    start = datetime.combine(today, time(0, 0), tzinfo=IST)
    h = c.execute("select name from hospitals where id=%s", (hid,)).fetchone()
    action = c.execute("""select count(distinct case_id) n from flags where hospital_id=%s and status='open'""", (hid,)).fetchone()["n"]
    due = c.execute("""select count(distinct case_id) n from clocks where hospital_id=%s and stopped_at is null
                       and due_at between %s and %s""", (hid, start + timedelta(days=1), start + timedelta(days=2))).fetchone()["n"]
    settled = c.execute("""select count(*) n from case_events where hospital_id=%s and to_stage in ('settled','paid')
                           and created_at >= %s""", (hid, start)).fetchone()["n"]
    sent = 0
    for r in c.execute("""select * from registered_senders where hospital_id=%s and channel='whatsapp' and active and receives_digest""",
                       (hid,)).fetchall():
        try:
            whatsapp.send(c, hospital_id=hid, to=r["address"], template="evening_digest", params=[h["name"], action, due, settled], kind="digest")
            sent += 1
        except HTTPException:
            pass
    return {"sent": sent, "action": action, "due": due, "settled": settled}


def schedule(c, hospital_id: str, now: datetime | None = None) -> None:
    """Called by the worker every few minutes: a clock check per 5-minute slot, the digest once a day at 19:00 IST."""
    now = now or datetime.now(timezone.utc)
    slot = int(now.timestamp()) // 300
    jobs.enqueue(c, hospital_id=hospital_id, engine="submission", kind="alerts.clocks", payload={}, run_mode="assist",
                 key=f"clocks:{hospital_id}:{slot}")
    d = now.astimezone(IST).date()
    jobs.enqueue(c, hospital_id=hospital_id, engine="submission", kind="alerts.digest", payload={"date": d.isoformat()}, run_mode="assist",
                 run_after=datetime.combine(d, time(19, 0), tzinfo=IST), key=f"digest:{hospital_id}:{d}")
