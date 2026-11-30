"""Prompt regression set and model bake-off (29 Nov architecture, section 14).

Regression: each purpose keeps synthetic cases in prompts/<purpose>/regression/*.yaml:

    id: settlement-basic
    input: |                       # what the production caller would send (built by the same code, see DRIVERS)
      SETTLEMENT ADVICE ...
    expect:                        # checks on the parsed answer
      - {path: kind, equals: settlement_advice}
      - {path: "deductions[0].amount", equals: 1300}
      - {path: "fields[name=patient_name].value", normalised: Ravi Kumar}
    recorded:                      # the answer a real model gave, per prompt version (written by --record)
      v1: {...}

Two modes. `recorded` (CI, offline): replays the recorded answer for the current prompt version through the same
schema check and expectations; a case with no recording for the current version is reported "needs recording",
which is how a prompt change shows up. `live`: calls the real model through the gateway (masking, region,
logging) and, with --record, saves the answers. Runs are written to prompt_regressions.

    python -m app.prompt_eval regress [--purpose P] [--live] [--record]
    python -m app.prompt_eval bakeoff --hospital H --import I --models a,b,c [--purpose extract_fields] [--packets 10]

Bake-off: the same labelled packets through several models. Truth is what people labelled in the console (blind
labels, never the engine's own output) for extract_fields, and the reconciled outcome (letter checked against the
register, conflicts settled by a reviewer) for read_settlement_letter. Per model: accuracy per field, failures,
cost and latency. Results go to bakeoff_runs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

from . import gateway as gw

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"


# ---------------------------------------------------------------- drivers: build the call exactly as production does
def _extract_fields(inp) -> tuple[str, dict]:
    from . import intake, reader
    pages = inp if isinstance(inp, list) else [inp]
    res = intake.ReadResult(pages=pages, method="pdf-text", doc_type=intake.classify("\n".join(pages))[0],
                            page_types=[intake.classify(p)[0] for p in pages])
    return reader.ai_prompt(res, False), reader.SCHEMA


def _letter(inp) -> tuple[str, dict]:
    from . import tracking
    return inp, tracking.LETTER_SCHEMA


def _reason(inp) -> tuple[str, dict]:
    from . import tracking
    return inp, tracking.REASON_SCHEMA


def _split(inp) -> tuple[str, dict]:
    from . import query_engine
    return inp, query_engine.SPLIT_SCHEMA


DRIVERS = {"extract_fields": _extract_fields, "read_settlement_letter": _letter, "map_deduction_reason": _reason,
           "split_query": _split}


# ---------------------------------------------------------------- expectations
def get_path(data, path: str):
    cur = data
    for part in re.findall(r"[^.\[\]]+|\[[^\]]+\]", path):
        if part.startswith("["):
            inner = part[1:-1]
            if cur is None:
                return None
            if "=" in inner:
                k, v = inner.split("=", 1)
                cur = next((x for x in cur if isinstance(x, dict) and str(x.get(k)) == v), None)
            else:
                i = int(inner)
                cur = cur[i] if isinstance(cur, list) and -len(cur) <= i < len(cur) else None
        else:
            cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def _norm(v) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(v).lower())) if v is not None else ""


def check(data, expect: list[dict]) -> list[str]:
    fails = []
    for e in expect:
        v = get_path(data, e["path"])
        if "equals" in e and not (v == e["equals"] or (isinstance(e["equals"], (int, float)) and _num(v) == e["equals"])):
            fails.append(f"{e['path']}: got {v!r}, want {e['equals']!r}")
        if "normalised" in e and _norm(v) != _norm(e["normalised"]):
            fails.append(f"{e['path']}: got {v!r}, want ~{e['normalised']!r}")
        if "contains" in e and _norm(e["contains"]) not in _norm(v):
            fails.append(f"{e['path']}: {v!r} does not contain {e['contains']!r}")
        if "one_of" in e and v not in e["one_of"]:
            fails.append(f"{e['path']}: {v!r} not one of {e['one_of']}")
        if e.get("absent") and v not in (None, "", []):
            fails.append(f"{e['path']}: should be absent, got {v!r}")
        if "length" in e and (not isinstance(v, list) or len(v) != e["length"]):
            fails.append(f"{e['path']}: length {len(v) if isinstance(v, list) else None}, want {e['length']}")
    return fails


def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- regression
def cases(purpose: str) -> list[tuple[Path, dict]]:
    d = PROMPTS / purpose / "regression"
    return [(p, yaml.safe_load(p.read_text())) for p in sorted(d.glob("*.yaml"))] if d.exists() else []


def prompt_sha(purpose: str) -> tuple[str, str]:
    pr = gw.load_prompt(purpose)
    return pr["version"], hashlib.sha256(json.dumps(pr, sort_keys=True, default=str).encode()).hexdigest()[:16]


class _Replay(gw.FakeProvider):
    name = "recorded"


def regress(purpose: str, live: bool = False, record: bool = False) -> dict:
    version, sha = prompt_sha(purpose)
    results = []
    for path, case in cases(purpose):
        prompt, schema = DRIVERS[purpose](case["input"])
        if live:
            try:
                r = gw.call(purpose, prompt, schema=schema, run_mode="replay")
                data = r.data
            except gw.GatewayError as e:
                results.append({"id": case["id"], "ok": False, "problems": [f"gateway: {e.code}"]})
                continue
            if record:
                case.setdefault("recorded", {})[version] = data
                path.write_text(yaml.safe_dump(case, sort_keys=False, allow_unicode=True))
        else:
            data = (case.get("recorded") or {}).get(version)
            if data is None:
                results.append({"id": case["id"], "ok": False, "problems": [f"needs recording for prompt {version}"], "unrecorded": True})
                continue
            problems = gw.validate(data, schema)
            if problems:
                results.append({"id": case["id"], "ok": False, "problems": ["schema: " + p for p in problems]})
                continue
        fails = check(data, case["expect"])
        results.append({"id": case["id"], "ok": not fails, "problems": fails})
    model = gw.model_for(gw.PURPOSES[purpose].tier) if live else "recorded"
    out = {"purpose": purpose, "prompt_version": version, "prompt_sha": sha, "mode": "live" if live else "recorded", "model": model,
           "cases": len(results), "passed": sum(r["ok"] for r in results), "results": results}
    _save_regression(out)
    return out


def _save_regression(out: dict) -> None:
    try:
        from psycopg.types.json import Jsonb
        from .db import tx
        from .replay import commit_sha
        with tx() as c:
            c.execute("""insert into prompt_regressions (purpose, prompt_version, prompt_sha, model, mode, cases, passed, results, commit_sha)
                         values (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                      (out["purpose"], out["prompt_version"], out["prompt_sha"], out["model"], out["mode"], out["cases"], out["passed"],
                       Jsonb(out["results"]), commit_sha()))
    except Exception:                                   # noqa: BLE001 - CI without a database still gets the result
        pass


# ---------------------------------------------------------------- bake-off
def bakeoff_packets(c, hospital_id: str, import_id: str, purpose: str, n: int) -> list[dict]:
    """[{document_id, pages, truth}] with truth from people, never from the engine."""
    if purpose == "extract_fields":
        rows = c.execute("""select d.id, f.name, l.value->>'value' as truth from labels l join extracted_fields f on f.id::text=l.target_ref
                            join documents d on d.id=f.document_id where l.target_type='field' and d.import_id=%s and d.hospital_id=%s""",
                         (import_id, hospital_id)).fetchall()
        by: dict = {}
        for r in rows:
            by.setdefault(r["id"], {})[r["name"]] = r["truth"]
        docs = list(by.items())[:n]
    elif purpose == "read_settlement_letter":
        rows = c.execute("""select d.id, o.claimed, o.settled, o.tds, o.utr from documents d join claim_outcomes o on o.case_id=d.case_id
                            join payer_events e on e.document_id=d.id and e.kind='settlement_advice'
                            where d.import_id=%s and d.hospital_id=%s and o.complete order by d.effective_at limit %s""",
                         (import_id, hospital_id, n)).fetchall()
        docs = [(r["id"], {"claimed": float(r["claimed"]), "settled": float(r["settled"]), "tds": float(r["tds"] or 0), "utr": r["utr"]})
                for r in rows]
    else:
        raise ValueError(f"no bake-off truth for {purpose}")
    out = []
    for did, truth in docs:
        pages = [p["text"] for p in c.execute("select text from document_pages where document_id=%s order by page", (did,)).fetchall()]
        out.append({"document_id": str(did), "pages": pages, "truth": truth})
    return out


def _score_doc(purpose: str, data, truth: dict) -> dict[str, bool]:
    from .reader import same
    if purpose == "extract_fields":
        got = {f.get("name"): f.get("value") for f in (data or {}).get("fields", [])}
        return {k: bool(v) and same(k, got.get(k) or "", v) for k, v in truth.items()}
    return {k: (_num((data or {}).get(k)) == v if k != "utr" else str((data or {}).get(k) or "") == str(v or "")) for k, v in truth.items()}


def bakeoff(c, hospital_id: str, import_id: str, models: list[str], purpose: str = "extract_fields", n: int = 10) -> dict:
    packets = bakeoff_packets(c, hospital_id, import_id, purpose, n)
    if not packets:
        raise ValueError("no labelled packets: label fields in the console first (Labelling tab)")
    results = {}
    for m in models:
        per_field: dict = {}
        fails = cost = latency = calls = 0
        for pk in packets:
            prompt, schema = DRIVERS[purpose](pk["pages"] if purpose == "extract_fields" else "\n".join(pk["pages"]))
            try:
                r = gw.call(purpose, prompt, schema=schema, hospital_id=hospital_id, model=m, run_mode="replay")
                data = r.data
                latency += r.latency_ms
                cost += float(getattr(r, "cost_inr", 0) or 0)
                calls += 1
            except gw.GatewayError:
                fails += 1
                data = None
            for k, ok in _score_doc(purpose, data, pk["truth"]).items():
                b = per_field.setdefault(k, [0, 0])
                b[0] += ok
                b[1] += 1
        right = sum(v[0] for v in per_field.values())
        total = sum(v[1] for v in per_field.values())
        from .replay import wilson
        results[m] = {"accuracy": round(right / total, 3) if total else None, "accuracy_ci": wilson(right, total),
                      "by_field": {k: {"right": v[0], "of": v[1]} for k, v in sorted(per_field.items())},
                      "failures": fails, "cost_inr": round(cost, 2), "avg_latency_ms": round(latency / calls) if calls else None}
    return {"purpose": purpose, "packets": len(packets), "models": models, "results": results}


def save_bakeoff(c, hospital_id: str, out: dict) -> str:
    from psycopg.types.json import Jsonb
    from .replay import commit_sha
    return str(c.execute("""insert into bakeoff_runs (hospital_id, purpose, models, packets, results, commit_sha)
                            values (%s,%s,%s,%s,%s,%s) returning id""",
                         (hospital_id, out["purpose"], out["models"], out["packets"], Jsonb(out["results"]), commit_sha())).fetchone()["id"])


# ---------------------------------------------------------------- CLI
def main(argv=None) -> int:                          # pragma: no cover - command line
    ap = argparse.ArgumentParser(prog="python -m app.prompt_eval")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("regress")
    r.add_argument("--purpose")
    r.add_argument("--live", action="store_true")
    r.add_argument("--record", action="store_true")
    b = sub.add_parser("bakeoff")
    b.add_argument("--hospital", required=True)
    b.add_argument("--import", dest="import_id", required=True)
    b.add_argument("--models", required=True)
    b.add_argument("--purpose", default="extract_fields")
    b.add_argument("--packets", type=int, default=10)
    a = ap.parse_args(argv)
    if a.cmd == "regress":
        bad = 0
        for p in [a.purpose] if a.purpose else sorted(DRIVERS):
            out = regress(p, live=a.live, record=a.record)
            print(f"{p} {out['prompt_version']}: {out['passed']}/{out['cases']} ({out['mode']}, {out['model']})")
            for x in out["results"]:
                if not x["ok"]:
                    print("   ", x["id"], "; ".join(x["problems"]))
            bad += out["cases"] - out["passed"]
        return 1 if bad else 0
    from .db import tx
    with tx() as c:
        out = bakeoff(c, a.hospital, a.import_id, [m.strip() for m in a.models.split(",")], a.purpose, a.packets)
        rid = save_bakeoff(c, a.hospital, out)
    print(json.dumps({**out, "id": rid}, indent=2))
    return 0


if __name__ == "__main__":                            # pragma: no cover
    sys.exit(main())


# ---------------------------------------------------------------- routes (console)
from fastapi import APIRouter, Depends, HTTPException  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from . import jobs  # noqa: E402
from .auth import User, current_user  # noqa: E402
from .db import tx  # noqa: E402

router = APIRouter(tags=["models"])


class BakeoffIn(BaseModel):
    import_id: str
    models: list[str]
    purpose: str = "extract_fields"
    packets: int = 10


@router.post("/bakeoff")
def start_bakeoff(body: BakeoffIn, user: User = Depends(current_user)):
    from .replay import _staff
    _staff(user)
    bad = [m for m in body.models if m not in gw.allowed_models()]
    if bad or not body.models:
        raise HTTPException(422, f"Models must be configured (MODEL_* or BAKEOFF_MODELS): {bad}")
    if body.purpose not in ("extract_fields", "read_settlement_letter") or not 1 <= body.packets <= 50:
        raise HTTPException(422, "purpose is extract_fields or read_settlement_letter; 1-50 packets")
    with tx() as c:
        jid = jobs.enqueue(c, hospital_id=user.hospital_id, engine="models", kind="bakeoff.run", payload=body.model_dump(),
                           run_mode="replay", key=f"bakeoff:{user.hospital_id}:{hashlib.sha256(body.model_dump_json().encode()).hexdigest()[:12]}:"
                                                f"{__import__('time').time_ns()}")
    return {"job_id": jid}


@jobs.handler("bakeoff.run")
def _bakeoff_job(c, job):
    p = job["payload"]
    out = bakeoff(c, str(job["hospital_id"]), p["import_id"], p["models"], p["purpose"], p["packets"])
    return {"id": save_bakeoff(c, str(job["hospital_id"]), out)}


@router.get("/bakeoff")
def list_bakeoffs(user: User = Depends(current_user)):
    from .replay import _staff
    _staff(user, write=False)
    with tx() as c:
        return {"runs": c.execute("""select id, purpose, models, packets, results, created_at from bakeoff_runs where hospital_id=%s
                                     order by created_at desc limit 20""", (user.hospital_id,)).fetchall(),
                "models": sorted(gw.allowed_models()),
                "regressions": c.execute("""select distinct on (purpose, mode) purpose, mode, prompt_version, model, cases, passed, created_at
                                            from prompt_regressions order by purpose, mode, created_at desc""").fetchall()}
