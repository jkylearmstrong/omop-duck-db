"""The Python and shell code in the vignettes (built with eval = FALSE) still matches the package: every name imported from
omop_etl exists, keyword arguments are real parameters, scripts and their --options exist, and the blocks marked
``<!-- ci: run -->`` run. The R blocks are checked by the `vignette code` workflow (scripts/check_vignette_code.py --r)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_vignette_code as cvc  # noqa: E402


def test_vignette_python_and_shell_code_matches_the_package(capsys):
    assert cvc.main([]) == 0, capsys.readouterr().out


def test_the_checker_catches_a_stale_argument_and_a_missing_name(tmp_path):
    v = tmp_path / "stale.Rmd"
    v.write_text("```python\nfrom omop_etl import define_study_cohort, no_such_function\n"
                 "define_study_cohort(con, not_a_parameter=1)\n```\n\n"
                 "```bash\npython scripts/check_vignette_code.py --no-such-option\n```\n", encoding="utf-8")
    blocks = cvc.extract_blocks(v)
    for b in blocks:
        (cvc.check_python if b.lang == "python" else cvc.check_shell)(b)
    found = [m for b in blocks for m in b.findings]
    assert any("no_such_function" in m for m in found)
    assert any("has no parameter `not_a_parameter`" in m for m in found)
    assert any("has no option `--no-such-option`" in m for m in found)


def test_marked_blocks_run_and_a_failing_one_is_reported(tmp_path):
    v = tmp_path / "run.Rmd"
    v.write_text("<!-- ci: run -->\n```python\nx = 1\n```\n\n<!-- ci: run -->\n```python\nassert x == 2, 'boom'\n```\n", encoding="utf-8")
    blocks = cvc.extract_blocks(v)
    assert [b.run for b in blocks] == [True, True]
    cvc.run_python(blocks)
    assert blocks[0].findings == [] and "boom" in blocks[1].findings[0]
