"""Worker process: `python -m app.worker` (same image as the API, a second process / Cloud Run service).
Runs queued jobs, and once every 10 minutes makes sure each hospital has today's knowledge job queued (it runs at
02:00 IST; the idempotency key makes repeats free)."""
import logging
import time

from . import alerts, card, inbox, knowledge, prompt_eval, replay, whatsapp  # noqa: F401  (registers their job handlers)
from .db import tx
from .jobs import claim_one, run_job
from .privacy import install_log_filter

log = logging.getLogger("worker")


def schedule_all() -> None:
    with tx() as c:
        for h in c.execute("select id from hospitals").fetchall():
            knowledge.schedule_nightly(c, str(h["id"]))
            alerts.schedule(c, str(h["id"]))


def main(poll_s: float = 1.0) -> None:            # pragma: no cover - process entry point
    last = 0.0
    while True:
        if time.time() - last > 240:
            try:
                schedule_all()
            except Exception as e:                   # noqa: BLE001
                log.warning("scheduling failed: %s", e)
            last = time.time()
        job = claim_one()
        if not job:
            time.sleep(poll_s)
            continue
        run_job(job)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    install_log_filter()
    main()
