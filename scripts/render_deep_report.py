"""Render the deep-model comparison report from run records (0.50.0; spec testing/deep-model-report-spec.md).

NOT PART OF THE MANUSCRIPT: the manuscript covers the shallow models only. This report compares the experimental models on the temporal
hold-out from the aggregate ``<name>_report.json`` files that ``scripts/run_challenger.py`` and the blend export scripts write; it never
opens the row-level score files. The output passes a privacy check before anything is written (exit 1 otherwise).

    python scripts/render_deep_report.py --reports C381=run_C381_private/challengers C390=run_C390_private/challengers \\
        --registry registry --config deep_report_config.json --out deep_report --label D01 --site-names site_names.txt

``--ledger-csv`` loads a hand-built ledger (the 2026-12-09 ``heldout_metrics_all.csv`` layout) instead of, or with, the run records.
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--reports", nargs="*", default=[], help="folders (or RUN=folder) holding <name>_report.json files")
    p.add_argument("--ledger-csv", help="a hand-built ledger CSV, added to the records")
    p.add_argument("--registry", help="the model registry folder (registry.json)")
    p.add_argument("--config", help="report config JSON: champion_id, primary_comparisons, registry_ids, pairs, findings, known_issues, loso, next_steps")
    p.add_argument("--out", required=True, help="output folder")
    p.add_argument("--label", default="", help="run label; every file name carries it")
    p.add_argument("--site-names", help="file of real site names (one per line) the output is scanned for")
    p.add_argument("--min-cell", type=int, default=11)
    p.add_argument("--no-figures", action="store_true")
    p.add_argument("--allow-unbacked-findings", action="store_true", help="render even if a finding quotes a number the facts file does not hold")
    a = p.parse_args(argv)

    from omop_etl.model_comparison_report import collect_results, load_ledger_csv, render_model_comparison_report
    from omop_etl.study_run import RunPrivacyError

    parts = []
    if a.reports:
        parts.append(collect_results(a.reports))
    if a.ledger_csv:
        parts.append(load_ledger_csv(a.ledger_csv))
    if not parts:
        p.error("give --reports and/or --ledger-csv")
    ledger = parts[0] if len(parts) == 1 else pd.concat(parts, ignore_index=True)
    ledger.attrs = parts[0].attrs
    if ledger["model_id"].duplicated().any():
        p.error(f"duplicate model ids: {sorted(ledger.loc[ledger['model_id'].duplicated(), 'model_id'])}; name the runs (RUN=folder)")
    try:
        paths = render_model_comparison_report(ledger, a.out, registry=a.registry, config=a.config, figures=not a.no_figures, min_cell=a.min_cell,
                                               label=a.label, site_names=a.site_names, strict_findings=not a.allow_unbacked_findings)
    except RunPrivacyError as e:
        print(f"privacy check failed: {e}", file=sys.stderr)
        return 1
    print(f"{len(ledger)} models; report: {paths['md']} and {paths['html']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
