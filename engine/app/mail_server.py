"""The claims inbox mail server: `python -m app.mail_server` on the Mumbai VM (MX for in.aeternix.in).

Accepts mail only for claims+<slug>@in.aeternix.in of a known hospital (others are refused at RCPT, so senders get
a bounce, not silence), at most 25 MB, offers STARTTLS when a certificate is configured, and hands each message to
inbox.receive(), which stores it unchanged and queues it. It runs no other logic and holds nothing in memory.

Environment: MAIL_HOST (0.0.0.0), MAIL_PORT (25), MAIL_TLS_CERT / MAIL_TLS_KEY (PEM paths), plus the engine's
DATABASE_URL and storage settings.
"""
from __future__ import annotations

import asyncio
import logging
import os
import ssl

from aiosmtpd.controller import Controller

from . import inbox

log = logging.getLogger("mail")


class Handler:
    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        hid = await asyncio.get_running_loop().run_in_executor(None, inbox.hospital_for, address)
        if not hid:
            return "550 5.1.1 No such claims inbox"
        if len(envelope.rcpt_tos) >= 5:
            return "452 4.5.3 Too many recipients"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        raw = envelope.original_content or envelope.content
        if len(raw) > inbox.MAX_BYTES:
            return "552 5.3.4 Message too big"
        loop = asyncio.get_running_loop()
        for rcpt in envelope.rcpt_tos:
            try:
                r = await loop.run_in_executor(None, inbox.receive, raw, rcpt, session.peer[0] if session.peer else None)
            except Exception as e:                       # noqa: BLE001 - tell the sender to retry rather than lose mail
                log.error("store failed: %s", type(e).__name__)
                return "451 4.3.0 Try again later"
            log.info("mail for %s: %s", rcpt.split("@")[0], r.get("status"))
        return "250 Message accepted"


def controller(host: str = "0.0.0.0", port: int = 25) -> Controller:
    tls = None
    cert, key = os.environ.get("MAIL_TLS_CERT"), os.environ.get("MAIL_TLS_KEY")
    if cert and key:
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(cert, key)
    return Controller(Handler(), hostname=host, port=port, data_size_limit=inbox.MAX_BYTES, tls_context=tls,
                      require_starttls=False, server_hostname=f"mx.{inbox.DOMAIN}", decode_data=False)


if __name__ == "__main__":                                 # pragma: no cover - process entry point
    from .privacy import install_log_filter
    logging.basicConfig(level=logging.INFO)
    install_log_filter()
    ctl = controller(os.environ.get("MAIL_HOST", "0.0.0.0"), int(os.environ.get("MAIL_PORT", "25")))
    ctl.start()
    log.info("claims inbox listening on %s:%s", ctl.hostname, ctl.port)
    try:
        asyncio.get_event_loop().run_forever()
    finally:
        ctl.stop()
