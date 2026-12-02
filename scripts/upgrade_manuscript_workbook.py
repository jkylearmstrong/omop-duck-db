"""Bring a manuscript workbook written by an earlier release (run C22, 0.35.3) to the 0.36.1 layout without a model run, then
optionally re-render the manuscript from it and the run's saved files.

    python scripts/upgrade_manuscript_workbook.py --src run_C22/Study_Manuscript_Tables.xlsx --out run_C361 \
        --manuscript-params params.json --suffix C361

The run folder (``--src``'s folder) must hold ``Study_run.json`` and should hold ``Study_summary.json``,
``Study_Table_SHAP_Top_Predictors.csv``, ``Study_CONSORT_Attrition.csv``, ``Study_Table1.csv`` and the figures (``Study_*.png``);
they are copied to ``--out``, Figure 1 is redrawn from the CONSORT and Table 1 CSVs when both are there (``--keep-figure1`` keeps the
earlier drawing), and the manuscript is rendered there (``--no-render`` skips that). Prints every change and every Table 2 cell that could not be rounded exactly.
"""
import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl.manuscript_tables import upgrade_manuscript_workbook  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--src", required=True, type=Path, help="<prefix>_Manuscript_Tables.xlsx of the earlier run")
    p.add_argument("--out", required=True, type=Path, help="folder for the upgraded workbook and the re-rendered manuscript")
    p.add_argument("--manuscript-params", type=Path, help="the study team's parameters file (authors, review-board statement)")
    p.add_argument("--no-render", action="store_true")
    p.add_argument("--keep-figure1", action="store_true", help="do not redraw Figure 1 from the run's CONSORT and Table 1 CSVs")
    p.add_argument("--suffix", help="also write every file of the deliverable (workbook, PDF, Word file, figures, the run's CSV and "
                                     "JSON files) as <name>_<suffix>.<ext> (e.g. C361), with a provenance note; the text names the "
                                     "suffixed workbook")
    a = p.parse_args(argv)
    src, out = a.src.resolve(), a.out.resolve()
    if not src.name.endswith("_Manuscript_Tables.xlsx"):
        p.error("--src must be <prefix>_Manuscript_Tables.xlsx")
    prefix = src.name[: -len("_Manuscript_Tables.xlsx")]
    out.mkdir(parents=True, exist_ok=True)
    res = upgrade_manuscript_workbook(src, out / src.name)
    for c in res["changes"]:
        print("changed:", c)
    for c in res["ambiguous"]:
        print("not exactly roundable without the raw estimate:", c)
    names = [f"{prefix}_run.json", f"{prefix}_summary.json", f"{prefix}_Table_SHAP_Top_Predictors.csv", f"{prefix}_Missingness.csv",
             f"{prefix}_BMI_by_Age.csv", f"{prefix}_Sensitivity.csv", f"{prefix}_CONSORT_Attrition.csv", f"{prefix}_Table1.csv"]
    figs = run_figures(src.parent, prefix)
    written = [out / src.name]
    for f in [src.parent / n for n in names] + figs:
        if f.exists():
            if f.resolve() != (out / f.name).resolve():
                shutil.copy2(f, out / f.name)
            written.append(out / f.name)
    if (out / f"{prefix}_CONSORT_Attrition.csv").exists() and (out / f"{prefix}_Table1.csv").exists() and not a.keep_figure1:
        from omop_etl.study_run import redraw_cohort_flowchart

        fig1 = redraw_cohort_flowchart(out, prefix=prefix)  # current exclusion wording (0.36.1: no "did not meet No ...")
        print("redrawn:", fig1.name)
        if fig1 not in [out / f.name for f in figs]:
            figs.append(fig1)
            written.append(fig1)
    else:
        print("Figure 1 kept as the earlier run drew it" + ("" if a.keep_figure1 else
              f" ({prefix}_CONSORT_Attrition.csv and {prefix}_Table1.csv are needed to redraw it)"))
    if a.no_render:
        _deliver(written, a.suffix, out, prefix)
        return 0
    from omop_etl.manuscript_document import render_manuscript_document

    run_path = out / f"{prefix}_run.json"
    run = json.loads(run_path.read_text(encoding="utf-8")) if run_path.exists() else None
    doc = render_manuscript_document(out / src.name, out, prefix=prefix, figures=[out / f.name for f in figs],
                                     params=a.manuscript_params, run=run,
                                     software_versions=(run or {}).get("environment"),
                                     workbook_name=f"{src.stem}_{a.suffix}.xlsx" if a.suffix else None)
    print("rendered:", ", ".join(str(v) for v in doc["files"].values()), "| missing:", doc["missing"] or "none")
    if doc.get("bib") is None:  # without grateful_py the Software section and the reference list are left out (CBE C361, 2026-12-01)
        print("ERROR: no reference list was written:", doc.get("note") or "install grateful_py (pip install grateful_py)", file=sys.stderr)
        return 1
    _deliver(written + [Path(f) for f in doc["files"].values()], a.suffix, out, prefix)
    return 0 if not doc["missing"] else 1


def run_figures(folder: Path, prefix: str) -> list[Path]:
    """The run's own figures (``<prefix>_*.png``) in ``folder``, without the labelled copies an earlier ``--suffix`` wrote next to
    them (``<name>_C370.png`` beside ``<name>.png``): re-rendering a C370 folder as C371 must not deliver ``<name>_C370_C371.png``."""
    pngs = sorted(folder.glob(f"{prefix}_*.png"))
    stems = {f.stem for f in pngs}
    return [f for f in pngs if not ("_" in f.stem and f.stem.rsplit("_", 1)[0] in stems)]


def _deliver(files, suffix, out: Path, prefix: str) -> None:
    """With ``--suffix``, a ``<name>_<suffix>.<ext>`` copy of every file of the deliverable, so nothing in it carries the earlier
    run's label (Kyle, 2026-12-01: C361 should not show C22 files), and one provenance note naming the release that ran the models
    and the one that rendered."""
    if not suffix:
        return
    seen = set()
    for f in files:
        f = Path(f)
        if f in seen or not f.exists() or f.stem.endswith(f"_{suffix}"):
            continue
        seen.add(f)
        dst = f.with_name(f"{f.stem}_{suffix}{f.suffix}")
        shutil.copy2(f, dst)
        print("delivered:", dst.name)
    from omop_etl import __version__

    run_path = out / f"{prefix}_run.json"
    ran = ((json.loads(run_path.read_text(encoding="utf-8")) if run_path.exists() else {}).get("environment") or {}).get("omop-duck-db")
    note = out / f"{prefix}_Provenance_{suffix}.txt"
    note.write_text(f"Deliverable {suffix}: models fitted with omop-duck-db {ran or 'unknown'}; tables, figures and manuscript rendered "
                    f"with omop-duck-db {__version__} from that run's saved results (no model was refitted).\n", encoding="utf-8")
    print("delivered:", note.name)


if __name__ == "__main__":
    raise SystemExit(main())
