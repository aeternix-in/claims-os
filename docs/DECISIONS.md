# Decisions

Product and architecture decisions that change or interpret the 29 Nov architecture document. Code that depends on
one names its id.

## D-001 · Receipts and login codes are sent in shadow mode (30 Nov 2026)

**Context.** The architecture says that in shadow mode "nothing is sent to the hospital or a payer by the engine".
In shadow, hospital staff still send documents to us (WhatsApp, the claims inbox) and open claim cards, so two kinds
of message are needed for the channels to work at all.

**Decision.** Two kinds of message are a written exception to the shadow rule:
- `receipt`: acknowledging a document the person just sent ("Added 2 documents to claim ..."), or asking which claim it is for;
- `login_code`: the one-time code a person asked for to open a claim card.

**Limits.** No verdict, flag, risk score, draft reply, alert or digest is ever sent in shadow. The exceptions are
never sent for replay claims. Every exception is logged in `outbound_log` with reason "shadow exception D-001".
Receipts go only inside WhatsApp's 24-hour window (the person wrote first).

**Where.** `engine/app/run_mode.py` (`SHADOW_EXCEPTIONS`), used by `whatsapp.reply` and the claim card's code.
`tests/test_guardrails_live.py::test_shadow_exceptions_are_written_and_limited` pins it.

**Decided by.** Team, 30 Nov 2026 (asked by Soumodeep, answered by Mishy).
