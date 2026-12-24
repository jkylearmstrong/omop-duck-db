"""A01: what the three scripts share. Standard library only."""
from __future__ import annotations

TYPES = ["UNMAPPED", "WRONG_CONCEPT", "WRONG_DOMAIN", "UNIT_OR_VALUE", "TIME", "CONTRADICTION"]
#: planted defect -> how it is shown in the summary
PLANTED = {"unmapped": "mapping removed (concept 0)", "wrong_concept": "code mapped to another concept of the same kind",
           "wrong_words": "text without an official code mapped to another concept",
           "wrong_domain": "mapped to a concept of another domain", "unit": "lab value in another unit than its label",
           "time": "dated before birth", "contradiction": "all diabetes diagnoses removed, diabetes drug kept"}
STRATA = {"words": "unmapped text with words", "code": "unmapped code", "drug_code": "diabetes drug the name rule misses",
          "gap": "diabetes drug or HbA1c 6.5+ without a diabetes diagnosis", "unit": "missing unit or impossible value",
          "clean": "nothing flagged by SQL"}


def line_text(x: dict) -> str:
    """One record group as one line of text: what the model reads."""
    f = lambda v: "" if v is None else f"{v:g}" if isinstance(v, float) else str(v)
    std = {"S": "standard", "C": "classification"}.get(x["standard"], "not standard") if x["concept_id"] else "no concept"
    val = "" if x.get("med") is None else f" | value low/median/high {f(x['lo'])}/{f(x['med'])}/{f(x['hi'])} unit {x['unit'] or 'MISSING'}"
    age = f"age {f(x['first'])}" + ("" if x["first"] == x["last"] else f" to {f(x['last'])}")
    after = f" | {x['after_death']} days after death" if x.get("after_death") else ""
    return (f"{x['r']} | {x['table']} | source: {x['source'] or '(blank)'} | concept {x['concept_id']}: {x['concept']} "
            f"[{x['domain']}, {std}] | {x['n']}x, {age}{val}{after}")
