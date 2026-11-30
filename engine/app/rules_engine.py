"""Scrubber rules as data (29 Nov architecture, section 9): YAML rules in layers, each with an expression, a source
and pass/fail fixtures that CI runs.

Layers, later overriding earlier by rule id (a layer can also switch a rule off with `enabled: false`):
  global                rules/scrubber/global.yaml
  payer kind            rules/scrubber/<insurer|tpa|scheme>.yaml
  product               rules/scrubber/products/<product_code>.yaml   (a policy's IRDAI product code)
  payer                 payers.rules -> scrubber_rules: [ ... ]
  tenant (hospital)     hospitals.settings -> scrubber_rules: [ ... ]

Expressions are a small, safe, CEL-like subset of Python syntax, evaluated over a read-only context: comparisons,
and/or/not, + - * /, literals, `x.y` and `x['y']` on the context, `in`, and the functions listed in FUNCS. No
attribute calls, no imports, no loops. A rule fires when `when` is true; a rule whose inputs are missing (None)
does not fire: it can't speak about what it can't see. (cel-python can replace the evaluator without touching the
YAML; the syntax used here is the common subset.)
"""
from __future__ import annotations

import ast
import re
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent / "rules" / "scrubber"
LEVELS = {"red", "amber"}
FAMILIES = {"coverage", "waiting", "consistency", "arithmetic", "document", "clinical", "billing", "deadline", "coding"}


class Missing(Exception):
    """An input the rule needs is not known for this claim."""


def _days(a, b) -> int:
    if a is None or b is None:
        raise Missing()
    a = a.date() if isinstance(a, datetime) else a
    b = b.date() if isinstance(b, datetime) else b
    return (b - a).days


def _has(s, *words) -> bool:
    if s is None:
        raise Missing()
    t = str(s).lower()
    return any(w.lower() in t for w in words)


def _startswith(s, *prefixes) -> bool:
    if s is None:
        raise Missing()
    return any(str(s).upper().startswith(p.upper()) for p in prefixes)


FUNCS = {"days": _days, "abs": abs, "len": len, "min": min, "max": max, "has": _has, "startswith": _startswith,
         "known": lambda x: x is not None}
OPS = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b}
CMP = {ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b, ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b,
       ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b, ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}


@lru_cache(maxsize=2048)
def compile_expr(src: str) -> ast.AST:
    tree = ast.parse(src, mode="eval")
    for n in ast.walk(tree):
        ok = isinstance(n, (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.BinOp, ast.Compare,
                            ast.Name, ast.Load, ast.Constant, ast.Attribute, ast.Subscript, ast.List, ast.Tuple, ast.Call)
                         + tuple(OPS) + tuple(CMP))
        if not ok:
            raise ValueError(f"not allowed in a rule expression: {type(n).__name__}")
        if isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in FUNCS):
            raise ValueError("only the listed functions may be called: " + ", ".join(FUNCS))
        if isinstance(n, ast.Attribute) and n.attr.startswith("_"):
            raise ValueError("no private attributes")
    return tree


def _ev(n, ctx):
    if isinstance(n, ast.Expression):
        return _ev(n.body, ctx)
    if isinstance(n, ast.Constant):
        return n.value
    if isinstance(n, (ast.List, ast.Tuple)):
        return [_ev(x, ctx) for x in n.elts]
    if isinstance(n, ast.Name):
        if n.id in ("true", "True"):
            return True
        if n.id in ("false", "False"):
            return False
        if n.id in ("null", "None"):
            return None
        return ctx.get(n.id)
    if isinstance(n, ast.Attribute):
        base = _ev(n.value, ctx)
        return base.get(n.attr) if isinstance(base, dict) else None
    if isinstance(n, ast.Subscript):
        base, key = _ev(n.value, ctx), _ev(n.slice, ctx)
        if isinstance(base, dict):
            return base.get(key)
        if isinstance(base, (list, tuple)) and isinstance(key, int):
            return base[key] if -len(base) <= key < len(base) else None
        return None
    if isinstance(n, ast.BoolOp):
        if isinstance(n.op, ast.And):
            return all(_ev(v, ctx) for v in n.values)
        return any(_ev(v, ctx) for v in n.values)
    if isinstance(n, ast.UnaryOp):
        v = _ev(n.operand, ctx)
        if isinstance(n.op, ast.Not):
            return not v
        if v is None:
            raise Missing()
        return -v
    if isinstance(n, ast.BinOp):
        a, b = _ev(n.left, ctx), _ev(n.right, ctx)
        if a is None or b is None:
            raise Missing()
        return OPS[type(n.op)](a, b)
    if isinstance(n, ast.Compare):
        left = _ev(n.left, ctx)
        for op, right_n in zip(n.ops, n.comparators):
            right = _ev(right_n, ctx)
            if not isinstance(op, (ast.Eq, ast.NotEq)) and (left is None or right is None):
                raise Missing()
            if not CMP[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(n, ast.Call):
        return FUNCS[n.func.id](*[_ev(a, ctx) for a in n.args])
    raise ValueError(type(n).__name__)


def evaluate(expr: str, ctx: dict) -> bool | None:
    """True / False, or None when an input is missing."""
    try:
        return bool(_ev(compile_expr(expr), ctx))
    except Missing:
        return None


def _fmt(s: str, ctx: dict) -> str:
    def sub(m):
        try:
            v = _ev(compile_expr(m.group(1)), ctx)
        except (Missing, Exception):          # noqa: BLE001 - a template never breaks a check
            return "?"
        if isinstance(v, float):
            return f"{v:,.0f}"
        if isinstance(v, (date, datetime)):
            return v.strftime("%d %b %Y")
        return str(v)
    return re.sub(r"\{([^{}]+)\}", sub, s or "")


# ---------------------------------------------------------------- loading layers
def _file(p: Path) -> list[dict]:
    if not p.exists():
        return []
    from .scrubber import load_yaml
    data = load_yaml(p)
    return [{**r, "_layer": str(p.relative_to(ROOT))} for r in data.get("rules", [])]


def validate_rule(r: dict) -> None:
    for k in ("id", "family", "level", "when", "title", "source"):
        if not r.get(k) and r.get("enabled", True):
            raise ValueError(f"rule {r.get('id')}: missing {k}")
    if r.get("enabled", True):
        if r["level"] not in LEVELS:
            raise ValueError(f"rule {r['id']}: level must be red or amber")
        if r["family"] not in FAMILIES:
            raise ValueError(f"rule {r['id']}: unknown family {r['family']}")
        compile_expr(r["when"])


def layers(payer_kind: str | None, product_code: str | None = None, payer_rules: list | None = None,
           tenant_rules: list | None = None) -> list[dict]:
    """The rules in force for one claim, later layers overriding earlier by id."""
    out: dict[str, dict] = {}
    seq = _file(ROOT / "global.yaml") + _file(ROOT / f"{payer_kind or 'insurer'}.yaml")
    if product_code:
        seq += _file(ROOT / "products" / f"{re.sub(r'[^A-Za-z0-9_-]', '', product_code)}.yaml")
    seq += [{**r, "_layer": "payer"} for r in payer_rules or []] + [{**r, "_layer": "tenant"} for r in tenant_rules or []]
    for r in seq:
        out[r["id"]] = {**out.get(r["id"], {}), **r}
    rules = [r for r in out.values() if r.get("enabled", True)]
    for r in rules:
        validate_rule(r)
    return rules


def run(rules: list[dict], ctx: dict) -> list[dict]:
    """Scrubber results for the rules that fire. Same shape as scrubber._r."""
    out = []
    for r in rules:
        hit = evaluate(r["when"], ctx)
        if hit:
            out.append({"rule_id": r["id"], "level": r["level"], "title": _fmt(r["title"], ctx), "detail": _fmt(r.get("detail", ""), ctx),
                        "source": r["source"], "fix": r.get("fix", ""), "clinical": r["family"] == "clinical",
                        "evidence": [], "family": r["family"], "layer": r["_layer"]})
    return out


# ---------------------------------------------------------------- the context a rule sees
def _num(v):
    try:
        return float(str(v).replace(",", "")) if v not in (None, "") else None
    except ValueError:
        return None


def context(row: dict, lines: list[dict], fields: list[dict], docs: list[dict], audit: dict | None, as_of=None,
            payer: str | None = None) -> dict:
    """Everything rules may read, from what the engine can see (the time cursor has already filtered the inputs)."""
    from .reader import parse_date
    adm, dis = row.get("admitted_at"), row.get("discharged_at")
    billed = sum(float(l["qty"]) * float(l["rate"]) for l in lines) if lines else None
    fval = {}
    for f in fields:
        fval.setdefault(f["name"], f["value"])
    room_days = sum(float(l["qty"]) for l in lines if l["category"] in ("room", "icu")) if lines else None
    bill_dod = next((parse_date(f["value"]) for f in fields if f["name"] == "discharge_date"
                     and any(d["id"] == f["document_id"] and d["doc_type"] == "bill" for d in docs)), None)
    printed = next((_num(f["value"]) for f in fields if f["name"] == "total_amount"
                    and any(d["id"] == f["document_id"] and d["doc_type"] == "bill" for d in docs)), None)
    return {
        "case": {"doa": adm, "dod": dis, "los": _days(adm, dis) if adm and dis else None, "procedure": row.get("procedure_id"),
                 "icd10": row.get("icd10") or fval.get("icd10"), "diagnosis": row.get("provisional_dx") or fval.get("diagnosis"),
                 "room_category": row.get("room_category")},
        "policy": {"sum_insured": _num(row.get("sum_insured")), "balance": _num(row.get("balance_available")),
                   "valid_from": row.get("valid_from"), "valid_to": row.get("valid_to"), "inception": row.get("inception_date"),
                   "copay_pct": _num(row.get("copay_pct")), "product": row.get("product_code")},
        "bill": {"lines_total": billed, "printed_total": printed, "room_days": room_days, "lines": len(lines),
                 "discharge_date": bill_dod, "admissible": (audit or {}).get("admissible"),
                 "text": " | ".join(f"{l['category']} {l.get('description') or ''}".lower() for l in lines) if lines else None,
                 "categories": sorted({l["category"] for l in lines})},
        "record": " ".join((d.get("text") or "") for d in docs).lower()[:60000] if docs else None,
        "payer": payer,
        "docs": sorted({d["doc_type"] for d in docs}),
        "fields": fval,
        "today": (as_of.date() if as_of is not None else date.today()),
    }


# ---------------------------------------------------------------- fixtures and editing
def check_fixtures(rule: dict) -> list[str]:
    """Every fail fixture must fire and every pass fixture must not. Returns the problems."""
    out = []
    fx = rule.get("fixtures") or {}
    for i, ctx in enumerate(fx.get("fail") or []):
        if evaluate(rule["when"], ctx) is not True:
            out.append(f"{rule['id']}: fail fixture {i + 1} did not fire")
    for i, ctx in enumerate(fx.get("pass") or []):
        if evaluate(rule["when"], ctx):
            out.append(f"{rule['id']}: pass fixture {i + 1} fired")
    return out


from fastapi import APIRouter, Depends, HTTPException  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from .auth import User, current_user  # noqa: E402
from .db import tx  # noqa: E402

router = APIRouter(tags=["rules"])
EDITORS = ("owner", "admin")


def _check_layer(rules: list[dict], base_kind: str) -> list[dict]:
    """Validate a payer or hospital layer before saving: ids, expressions, and fixtures for new or changed rules."""
    if not isinstance(rules, list):
        raise HTTPException(422, "rules must be a list")
    try:
        eff = {r["id"]: r for r in layers(base_kind, None, rules if base_kind != "_tenant" else None)}
    except (ValueError, KeyError, SyntaxError) as e:
        raise HTTPException(422, f"rule does not validate: {e}")
    problems = []
    for r in rules:
        if "id" not in r:
            raise HTTPException(422, "every rule needs an id")
        if r.get("enabled", True) and r["id"] in eff:
            problems += check_fixtures(eff[r["id"]])
            if "when" in r and not (r.get("fixtures") or eff[r["id"]].get("fixtures")):
                problems.append(f"{r['id']}: a new or changed expression needs fixtures (at least one fail and one pass)")
    if problems:
        raise HTTPException(422, {"code": "fixtures", "message": "; ".join(problems)})
    return rules


class LayerIn(BaseModel):
    rules: list[dict]


@router.get("/rules/effective")
def effective(payer_id: str | None = None, user: User = Depends(current_user)):
    """The rules in force for a payer at this hospital, each with the layer it came from."""
    with tx() as c:
        p = c.execute("select kind, rules from payers where id=%s and hospital_id=%s", (payer_id, user.hospital_id)).fetchone() if payer_id else None
        h = c.execute("select settings from hospitals where id=%s", (user.hospital_id,)).fetchone()
    rs = layers((p or {}).get("kind") or "insurer", None, ((p or {}).get("rules") or {}).get("scrubber_rules"),
                (h["settings"] or {}).get("scrubber_rules"))
    return [{k: v for k, v in r.items() if k != "fixtures"} | {"layer": r["_layer"]} for r in rs]


@router.put("/payers/{payer_id}/scrubber-rules")
def put_payer_rules(payer_id: str, body: LayerIn, user: User = Depends(current_user)):
    if user.role not in EDITORS:
        raise HTTPException(403, "Owner or admin only")
    with tx() as c:
        p = c.execute("select kind from payers where id=%s and hospital_id=%s", (payer_id, user.hospital_id)).fetchone()
        if not p:
            raise HTTPException(404, "Payer not found")
        _check_layer(body.rules, p["kind"])
        c.execute("update payers set rules = coalesce(rules,'{}') || jsonb_build_object('scrubber_rules', %s::jsonb) where id=%s",
                  (Jsonb(body.rules), payer_id))
    return {"ok": True, "rules": len(body.rules)}


@router.put("/hospital/scrubber-rules")
def put_hospital_rules(body: LayerIn, user: User = Depends(current_user)):
    if user.role not in EDITORS:
        raise HTTPException(403, "Owner or admin only")
    _check_layer(body.rules, "insurer")
    with tx() as c:
        c.execute("update hospitals set settings = coalesce(settings,'{}') || jsonb_build_object('scrubber_rules', %s::jsonb) where id=%s",
                  (Jsonb(body.rules), user.hospital_id))
    return {"ok": True, "rules": len(body.rules)}


class ClocksIn(BaseModel):
    preauth_minutes: int | None = None
    final_minutes: int | None = None
    claim_file_days: int | None = None


@router.put("/payers/{payer_id}/clocks")
def put_clocks(payer_id: str, body: ClocksIn, user: User = Depends(current_user)):
    """A payer's turnaround from its MoU. Unset values fall back to IRDAI (pre-auth 60 min, final 180 min) and the pack."""
    if user.role not in EDITORS + ("accounts",):
        raise HTTPException(403, "Owner, admin or accounts only")
    for k, v in body.model_dump().items():
        if v is not None and not (1 <= v <= 60 * 24 * 90):
            raise HTTPException(422, f"{k} out of range")
    with tx() as c:
        r = c.execute("""update payers set rules = coalesce(rules,'{}') || jsonb_build_object('clocks', %s::jsonb)
                         where id=%s and hospital_id=%s returning id""",
                      (Jsonb({k: v for k, v in body.model_dump().items() if v is not None}), payer_id, user.hospital_id)).fetchone()
    if not r:
        raise HTTPException(404, "Payer not found")
    return {"ok": True}
