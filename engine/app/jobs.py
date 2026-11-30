"""Job queue and events (29 Nov architecture, sections 3 and 6).

Engines never call each other. Each step writes an event; the event catalogue says which jobs that event
queues; workers take jobs with SELECT ... FOR UPDATE SKIP LOCKED.

- Idempotency: every job has a key = engine + kind + claim + input hash (+ rule and prompt versions the
  caller puts in the payload). A duplicate insert is ignored, so re-running an import never duplicates work.
- Retries: 3 attempts with backoff of 30 s, 2 min, 10 min; then `dead`, and a task for the operator.
  Model rate limits do not count as attempts.
- One running job per claim per engine: a transaction-level advisory lock on (claim, engine).
- Replay jobs run at low priority so live claims never queue behind a 50-claim import.
- run_mode is copied into every job (the outbound guard reads the claim's mode at send time).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb

from .auth import User, current_user
from .db import tx
from .privacy import scrub_error

log = logging.getLogger("aeternix.jobs")
BACKOFF_S = [30, 120, 600]
MAX_ATTEMPTS = 3
PRIORITY = {"assist": 100, "shadow": 200, "replay": 500}
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

HANDLERS: dict[str, Callable] = {}


def handler(kind: str):
    """Register a job handler: fn(conn, job_row) -> dict | None. It runs inside the job's transaction."""
    def deco(fn):
        HANDLERS[kind] = fn
        return fn
    return deco


# event -> jobs it queues: (engine, kind). Names are part of the contract (spec section 6).
CATALOGUE: dict[str, list[tuple[str, str]]] = {
    "import.created": [("replay", "replay.unpack")],
    "import.unpacked": [("replay", "replay.parse_register")],
    "import.register_parsed": [("replay", "replay.ingest")],
    "import.ingested": [("replay", "replay.link")],
    "import.linked": [("replay", "replay.outcomes")],
    "import.outcomes_built": [("replay", "replay.report")],
    "replay_run.created": [("replay", "replay.run_claims")],
}


class Retry(Exception):
    """Raise from a handler to try again later without counting an attempt (e.g. waiting on another job)."""
    def __init__(self, seconds: int = 10):
        self.seconds = seconds


def _key(engine: str, kind: str, case_id, payload: dict) -> str:
    return hashlib.sha256(json.dumps([engine, kind, str(case_id or ""), payload], sort_keys=True, default=str).encode()).hexdigest()


def enqueue(c, *, hospital_id: str, engine: str, kind: str, payload: dict | None = None, case_id: str | None = None,
            run_mode: str = "assist", priority: int | None = None, run_after: datetime | None = None,
            event_id: int | None = None, key: str | None = None) -> int | None:
    payload = payload or {}
    k = key or _key(engine, kind, case_id, payload)
    r = c.execute("""insert into jobs (hospital_id, case_id, engine, kind, run_mode, priority, payload, run_after, idempotency_key, event_id)
                     values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (idempotency_key) do nothing returning id""",
                  (hospital_id, case_id, engine, kind, run_mode, priority if priority is not None else PRIORITY.get(run_mode, 100),
                   Jsonb(payload, dumps=_dumps), run_after or datetime.now(timezone.utc), k, event_id)).fetchone()
    return r["id"] if r else None


def emit(c, *, hospital_id: str, name: str, case_id: str | None = None, payload: dict | None = None,
         run_mode: str = "assist") -> int:
    """Write an event and queue the jobs the catalogue names for it."""
    payload = payload or {}
    eid = c.execute("insert into events (hospital_id, case_id, name, run_mode, payload) values (%s,%s,%s,%s,%s) returning id",
                    (hospital_id, case_id, name, run_mode, Jsonb(payload, dumps=_dumps))).fetchone()["id"]
    for engine, kind in CATALOGUE.get(name, []):
        enqueue(c, hospital_id=hospital_id, engine=engine, kind=kind, payload=payload, case_id=case_id,
                run_mode=run_mode, event_id=eid, key=f"event:{eid}:{engine}:{kind}")   # one job per event; a repeated event is new work
    return eid


def _dumps(o):
    return json.dumps(o, default=str)


# ---------------------------------------------------------------- worker
def claim_one(hospital_id: str | None = None) -> dict | None:
    with tx() as c:
        q = "select id from jobs where status='queued' and run_after <= now()"
        args: list = []
        if hospital_id:
            q += " and hospital_id=%s"
            args.append(hospital_id)
        r = c.execute(q + " order by priority, id for update skip locked limit 1", args).fetchone()
        if not r:
            return None
        return c.execute("""update jobs set status='running', attempts=attempts+1, locked_by=%s, locked_at=now()
                            where id=%s returning *""", (WORKER_ID, r["id"])).fetchone()


def _rate_limited(e: Exception) -> bool:
    s = str(e)
    return getattr(e, "code", "") in ("rate_limited", "circuit_open") or s.startswith("429") or " 429" in s[:20]


def run_job(job: dict) -> str:
    fn = HANDLERS.get(job["kind"])
    try:
        with tx() as c:
            if job["case_id"]:
                got = c.execute("select pg_try_advisory_xact_lock(hashtext(%s)) as ok",
                                (f"{job['case_id']}:{job['engine']}",)).fetchone()["ok"]
                if not got:
                    raise Retry(5)
            if not fn:
                raise RuntimeError(f"no handler for {job['kind']}")
            result = fn(c, job) or {}
            c.execute("update jobs set status='done', result=%s, error=null, finished_at=now() where id=%s",
                      (Jsonb(result, dumps=_dumps), job["id"]))
        return "done"
    except Retry as r:
        with tx() as c:
            c.execute("update jobs set status='queued', attempts=attempts-1, run_after=now() + make_interval(secs => %s) where id=%s",
                      (r.seconds, job["id"]))
        return "retry"
    except Exception as e:                                  # noqa: BLE001 - recorded on the job, scrubbed
        err = scrub_error(e)
        log.warning("job %s %s failed: %s", job["id"], job["kind"], err)
        with tx() as c:
            if _rate_limited(e):
                c.execute("update jobs set status='queued', attempts=attempts-1, error=%s, run_after=now() + interval '30 seconds' where id=%s",
                          (err, job["id"]))
                return "rate_limited"
            if job["attempts"] >= MAX_ATTEMPTS:
                c.execute("update jobs set status='dead', error=%s, finished_at=now() where id=%s", (err, job["id"]))
                if job["case_id"]:
                    c.execute("""insert into tasks (hospital_id, case_id, kind, role, title, due_at)
                                 values (%s,%s,'other','operator',%s, now() + interval '1 day')""",
                              (job["hospital_id"], job["case_id"], f"Job {job['kind']} failed {MAX_ATTEMPTS} times: {err}"[:200]))
                c.execute("insert into events (hospital_id, case_id, name, payload) values (%s,%s,'job.dead',%s)",
                          (job["hospital_id"], job["case_id"], Jsonb({"job_id": job["id"], "kind": job["kind"], "error": err})))
                return "dead"
            delay = BACKOFF_S[min(job["attempts"], len(BACKOFF_S)) - 1]
            c.execute("update jobs set status='queued', error=%s, run_after=now() + make_interval(secs => %s) where id=%s",
                      (err, delay, job["id"]))
            return "failed"


def run_pending(hospital_id: str | None = None, max_jobs: int = 10_000, ignore_delay: bool = False) -> dict:
    """Drain the queue (tests, CLI, and the inline 'run now' button). With ignore_delay, retries run at once."""
    counts: dict[str, int] = {}
    for _ in range(max_jobs):
        if ignore_delay:
            with tx() as c:
                c.execute("update jobs set run_after=now() where status='queued' and run_after > now()"
                          + (" and hospital_id=%s" if hospital_id else ""), (hospital_id,) if hospital_id else ())
        job = claim_one(hospital_id)
        if not job:
            break
        out = run_job(job)
        counts[out] = counts.get(out, 0) + 1
    return counts


def worker_loop(poll_s: float = 1.0) -> None:            # pragma: no cover - process entry point
    log.info("worker %s started", WORKER_ID)
    while True:
        job = claim_one()
        if not job:
            time.sleep(poll_s)
            continue
        run_job(job)


# ---------------------------------------------------------------- routes (operator)
router = APIRouter(tags=["jobs"])


def _operator(user: User) -> None:
    if user.role not in ("owner", "admin") and getattr(user, "staff_role", None) != "operator":
        raise HTTPException(403, "Operator, owner or admin only")


@router.get("/jobs")
def list_jobs(status: str | None = None, limit: int = 100, user: User = Depends(current_user)):
    _operator(user)
    with tx() as c:
        q = "select id, case_id, engine, kind, run_mode, priority, status, attempts, run_after, error, created_at, finished_at from jobs where hospital_id=%s"
        args: list = [user.hospital_id]
        if status:
            q += " and status=%s"
            args.append(status)
        rows = c.execute(q + " order by id desc limit %s", (*args, min(limit, 1000))).fetchall()
        depth = c.execute("""select engine, status, count(*) n, extract(epoch from now() - min(created_at))::int as oldest_s
                             from jobs where hospital_id=%s and status in ('queued','running','dead') group by 1, 2""",
                          (user.hospital_id,)).fetchall()
    return {"jobs": rows, "depth": depth}


@router.post("/jobs/{job_id}/retry")
def retry(job_id: int, user: User = Depends(current_user)):
    _operator(user)
    with tx() as c:
        r = c.execute("""update jobs set status='queued', attempts=0, run_after=now(), error=null
                         where id=%s and hospital_id=%s and status in ('dead','failed') returning id""", (job_id, user.hospital_id)).fetchone()
    if not r:
        raise HTTPException(404, "No dead or failed job with that id")
    return {"queued": job_id}


@router.post("/jobs/run")
def run_now(user: User = Depends(current_user)):
    """Run this hospital's queued jobs now, in this request (no separate worker yet in a deployment)."""
    _operator(user)
    return run_pending(user.hospital_id, max_jobs=2000)


@router.get("/me")
def me(user: User = Depends(current_user)):
    """Who is signed in, in which hospital, and (for Aeternix staff) which hospitals they may switch to."""
    with tx() as c:
        h = c.execute("select id, name, city, settings->>'runMode' as run_mode from hospitals where id=%s", (user.hospital_id,)).fetchone()
        grants = c.execute("""select h.id, h.name from staff_grants g join hospitals h on h.id=g.hospital_id where g.user_id=%s
                              order by h.name""", (user.id,)).fetchall() if user.staff_role else []
    return {"id": user.id, "name": user.full_name, "role": user.role, "staff_role": user.staff_role, "hospital": h, "grants": grants}
