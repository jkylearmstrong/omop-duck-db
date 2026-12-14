"""0.51.0: Methods sentences for the two PCORnet null-code indicators (template v0.51.0). They print only for a run whose tables
show a "Sex: Unknown" or "No Principal Diagnosis Recorded" row, so a C372-style run (old rules) renders as v0.37.1 did."""
from __future__ import annotations

import sys
from pathlib import Path

import jinja2
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from omop_etl.manuscript_text import _indicators, template_dir  # noqa: E402


def _lines(version: str, starts: tuple[str, ...]) -> list[str]:
    text = (template_dir(version) / "manuscript.md.j2").read_text(encoding="utf-8").splitlines()
    return [x for x in text if x.startswith(starts)]


STARTS = ("- Demographic Features:", "- Laboratory Measures", "- Historical Healthcare Utilization:")


def _render(line: str, **ind) -> str:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["join_and"] = lambda v: ", ".join(v or [])
    return env.from_string(line).render(ref={"lr": "Table 4", "table1": "Table 1"}, indicators=ind,
                                        lr={"labs": ["eGFR", "Creatinine"]}, last_labs=True, features={})


def test_template_0510_is_picked_for_0510():
    assert template_dir("0.51.0").name == "v0.51.0"
    assert template_dir("0.50.0").name == "v0.37.1"


def test_without_indicators_the_text_is_v0371():
    new, old = _lines("0.51.0", STARTS), _lines("0.37.1", STARTS)
    assert len(new) == len(old) == 3
    for a, b in zip(new, old):
        assert _render(a) == _render(b)
        assert _render(a, sex_unknown=False, principal_dx_missing=False) == _render(b)


def test_with_indicators_the_methods_describe_them():
    demo, labs, util = (_render(x, sex_unknown=True, principal_dx_missing=True) for x in _lines("0.51.0", STARTS))
    assert "Sex: Unknown category rather than counted as male or female" in demo
    assert "male and unknown sex are each compared with female" in demo and "Table 4" in demo
    assert "left missing for a patient whose sex is unknown" in labs
    assert "No Principal Diagnosis Recorded" in util and "all of its codes count as secondary diagnoses" in util
    # each indicator only brings its own sentences
    demo_s, _, util_s = (_render(x, sex_unknown=True) for x in _lines("0.51.0", STARTS))
    assert "Sex: Unknown" in demo_s and "No Principal Diagnosis" not in util_s


def test_indicators_are_read_from_the_tables():
    t1 = pd.DataFrame({"Characteristic": ["Unique Patients", "Sex: Female", "Sex: Unknown", "No Principal Diagnosis Recorded"],
                       "All": ["10", "5 (50%)", "1 (10%)", "2 (20%)"]})
    assert _indicators({"Table 1": ("", t1)}) == {"sex_unknown": True, "principal_dx_missing": True}
    old = pd.DataFrame({"Characteristic": ["Unique Patients", "Sex: Female"], "All": ["10", "5 (50%)"]})
    assert _indicators({"Table 1": ("", old)}) == {"sex_unknown": False, "principal_dx_missing": False}
    t6 = pd.DataFrame({"Feature": ["No Principal Diagnosis Recorded"], "OR": ["1.10"]})
    assert _indicators({"Table 1": ("", old), "Table 6": ("", t6)})["principal_dx_missing"] is True


def test_bullets_keep_their_line_breaks_with_the_renderer_settings():
    # the renderer uses trim_blocks: a line ending in a bare "{% endif %}" would glue the next bullet onto it (CI, PR 203)
    text = (template_dir("0.51.0") / "manuscript.md.j2").read_text(encoding="utf-8")
    start = text.index("- Demographic Features:")
    block = text[start:text.index("### 2.3", start)]
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined, trim_blocks=True, lstrip_blocks=True)
    env.filters["join_and"] = lambda v: ", ".join(v or [])
    for ind in ({}, {"sex_unknown": True, "principal_dx_missing": True}):
        out = env.from_string(block).render(ref={"lr": "Table 4"}, indicators=ind, lr={"labs": ["eGFR"]}, last_labs=True,
                                            features={}, decisions={})
        assert ".- " not in out
        assert "\n- Discharge Status:" in out and "\n- Comorbidity Indices:" in out
