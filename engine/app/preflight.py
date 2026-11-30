"""Engine 3, pre-flight: turns scrubber results into red/green flags a person can act on.

For every flag that isn't green it adds the rule family, the rupees at stake (only where the bill
arithmetic gives a number), the chance the payer queries or cuts it, and who acts on it. For the claim
it adds the overall query risk, the money at stake, the rulebook fingerprint, and whether it is GREEN:
nothing blocking and query risk under the payer's threshold.

Query likelihoods here are draft priors from desk experience, marked as such. Engine 7 (Knowledge)
replaces them with each payer's observed rates once outcomes build up.
"""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

ENGINE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_THRESHOLD = 0.35          # a claim is green below this query risk unless the payer's rulebook says otherwise
CLEARED_WEIGHT = 0.3              # a cleared amber still carries some risk: the note may not satisfy the payer
PRIORS_VERSION = "priors-draft-2026.11"

FAMILIES = {
    "doc": "Documents", "fields": "Identity and fields", "coding": "Coding", "bill": "Billing",
    "clinical": "Clinical evidence", "defence": "Clinical defence", "deadline": "Timeliness",
}

# rule (or prefix) -> (chance of a query or cut if it goes out like this, what happens)
PRIORS: dict[str, tuple[float, str]] = {
    "doc": (0.85, "query"), "fields.unconfirmed": (0.30, "query"), "fields.name_match": (0.70, "query"),
    "fields.admission_date": (0.40, "query"), "coding.icd10": (0.35, "query"),
    "bill.nonpayable": (0.95, "cut"), "bill.room_proportion": (0.90, "cut"), "bill.above_mou": (0.80, "cut"),
    "bill.enhancement": (0.95, "denial"), "clinical": (0.50, "query"), "clinical.icu_chart": (0.60, "query"),
    "clinical.los": (0.45, "query"), "defence": (0.55, "query"), "deadline": (0.50, "denial"),
}

# rupees at stake, read from the bill audit
MONEY = {"bill.nonpayable": "nonpayable_to_payer", "bill.room_proportion": "pd", "bill.above_mou": "above_mou",
         "bill.enhancement": "unauthorised_excess"}


def family(rule_id: str) -> str:
    return FAMILIES.get(rule_id.split(".")[0], "Other")


def prior(rule_id: str) -> tuple[float, str]:
    if rule_id in PRIORS:
        return PRIORS[rule_id]
    return PRIORS.get(rule_id.split(".")[0], (0.3, "query"))


def route(r: dict) -> str:
    """Who acts on a flag: the treating doctor for clinical items, else the insurance desk."""
    return "doctor" if r.get("clinical") else "desk"


@lru_cache
def _source_fingerprint() -> str:
    h = hashlib.sha256()
    for p in sorted((ENGINE_DIR / "rules").rglob("*.yaml")) + [ENGINE_DIR / "app" / "scrubber.py",
                                                               ENGINE_DIR / "app" / "preflight.py"]:
        h.update(p.name.encode())
        h.update(p.read_bytes())
    h.update(PRIORS_VERSION.encode())
    return h.hexdigest()


def rulebook_fingerprint(payer_rules: dict | None) -> str:
    """Changes whenever a rule file, the scrubber code, the priors or this payer's rulebook changes."""
    h = hashlib.sha256(_source_fingerprint().encode())
    h.update(json.dumps(payer_rules or {}, sort_keys=True, default=str).encode())
    return "rb-" + h.hexdigest()[:12]


def enrich(summary: dict, audit: dict | None, payer_rules: dict | None) -> dict:
    payer_rules = payer_rules or {}
    threshold = float(payer_rules.get("query_risk_threshold") or DEFAULT_THRESHOLD)
    keep_going = 1.0
    at_stake = 0.0
    for r in summary["results"]:
        r["family"] = family(r["rule_id"])
        if r["level"] == "green":
            continue
        p, effect = prior(r["rule_id"])
        r["query_likelihood"] = p
        r["severity"] = severity(r["level"], p)
        r["effect"] = effect
        r["route"] = route(r)
        key = MONEY.get(r["rule_id"])
        r["rupees_at_risk"] = round(float(audit.get(key) or 0)) if audit and key else None
        weight = CLEARED_WEIGHT if r.get("cleared") else 1.0
        keep_going *= 1 - p * weight
        if r["rupees_at_risk"] and not r.get("cleared"):
            at_stake += r["rupees_at_risk"]
    risk = round(1 - keep_going, 3)
    hidden = noise_budget(summary["results"])
    summary.update({
        "hidden_low": hidden,
        "query_risk": risk, "query_risk_threshold": threshold, "rupees_at_risk": round(at_stake),
        "expected_payable": round(float(audit["expected_payable"])) if audit and audit.get("expected_payable") is not None else None,
        "is_green": not summary["blocked"] and risk <= threshold,     # summary["green"] is the count of green checks
        "rulebook": rulebook_fingerprint(payer_rules), "priors": PRIORS_VERSION,
        "families": _families(summary["results"]),
    })
    return summary


LOW_SHOWN = 3      # spec 9: at most 3 low flags shown to the desk; the rest stay in the log for scoring


def severity(level: str, likelihood: float) -> str:
    """block = will be rejected or returned; high = likely deduction or query; medium = possible; low = hygiene."""
    if level == "red":
        return "block"
    return "high" if likelihood >= 0.7 else "medium" if likelihood >= 0.4 else "low"


def noise_budget(results: list[dict]) -> int:
    lows = sorted([r for r in results if r.get("severity") == "low" and not r.get("cleared")],
                  key=lambda r: -(r.get("query_likelihood") or 0))
    for r in lows[LOW_SHOWN:]:
        r["hidden"] = True
    return max(0, len(lows) - LOW_SHOWN)


def _families(results: list[dict]) -> list[dict]:
    out: dict[str, dict] = {}
    for r in results:
        f = out.setdefault(r["family"], {"family": r["family"], "red": 0, "amber": 0, "green": 0})
        f[r["level"]] += 1
    return sorted(out.values(), key=lambda f: (-f["red"], -f["amber"], f["family"]))
