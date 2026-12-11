"""Checks that every AI model the engine uses answers, with a one-line prompt each (a fraction of a paisa).

    cd ~/claims-os/engine && ../.venv/bin/python scripts/check_ai.py

Uses the engine's own settings (engine/.env) and the same provider code as the gateway, so a pass here means
the pipeline's AI steps can reach their models. Each tier is tried twice: plain text, and the structured (JSON)
answer the pipeline asks for. The embedding model is tried once. Nothing is written to the database.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import gateway as gw  # noqa: E402
from app.config import get_settings  # noqa: E402

JOBS = {
    "small": "sort pages, classify payer mail, split queries, check drafts",
    "mid": "read papers, read settlement letters, draft query replies",
    "large": "re-read doubtful values, clinical-defence check",
}
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}, "word": {"type": "string"}}, "required": ["ok", "word"]}


def main() -> int:
    s = get_settings()
    name = (s.model_provider or "fake").lower()
    where = f"{s.vertex_project} in {s.vertex_location}" if name == "vertex" else "AI Studio" if name == "gemini" else "no real model"
    print(f"Provider: {name} ({where})\n")
    if name == "fake":
        print("MODEL_PROVIDER is fake: no AI is in use. Set MODEL_PROVIDER=vertex in engine/.env and restart.")
        return 1
    try:
        prov = gw.provider()
    except gw.GatewayError as e:
        print(f"FAIL  cannot set up the provider: {e.code}: {e}")
        return 1

    failed = 0
    for tier, jobs in JOBS.items():
        model = gw.model_for(tier)
        for kind, schema in (("text", None), ("json", SCHEMA)):
            t = time.time()
            try:
                prompt = "Reply with the single word OK." if not schema else 'Return ok=true and word="OK".'
                text, tin, tout = prov.generate(model, "check", prompt, [], schema, None)
                print(f"ok    {tier:<5} {kind:<4} {model:<28} {time.time() - t:5.1f}s  tokens {tin}/{tout}  -> {text.strip()[:40]!r}")
            except gw.GatewayError as e:
                failed += 1
                print(f"FAIL  {tier:<5} {kind:<4} {model:<28} {e.code}: {str(e)[:160]}")
            except Exception as e:  # network or unexpected answer shape
                failed += 1
                print(f"FAIL  {tier:<5} {kind:<4} {model:<28} {type(e).__name__}: {str(e)[:160]}")
        print(f"      used for: {jobs}")

    model = gw.model_for("embed")
    t = time.time()
    try:
        vec, _ = prov.embed(model, "OK")
        print(f"ok    embed      {model:<28} {time.time() - t:5.1f}s  vector of {len(vec)}")
    except Exception as e:
        failed += 1
        print(f"FAIL  embed      {model:<28} {getattr(e, 'code', type(e).__name__)}: {str(e)[:160]}")
    print("      used for: indexing sent replies (Knowledge)")

    print()
    if failed:
        print(f"{failed} check(s) failed. A 404 or 'not found' means that model isn't offered to this project in this region:")
        print("set another one in engine/.env (MODEL_SMALL, MODEL_MID, MODEL_LARGE or MODEL_EMBED), restart, and run this again.")
        return 1
    print("All AI models answer. Every AI step in the pipeline can reach its model.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
