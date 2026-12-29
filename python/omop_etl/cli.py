"""Standalone Command-Line Interface (CLI) for OMOP DuckDB ETL and Analytics.

Commands:
    omop-duckdb build --source <path> --target <db> [--vocab <path>] [--site-id <id>]
    omop-duckdb dqd --db <db> [--output <json>]
    omop-duckdb cohort define --db <db> --type <type> --out <tbl>
    omop-duckdb table1 export --db <db> --cohort <tbl> [--format <fmt>] [--out <path>]
    omop-duckdb export parquet --db <db> --table <tbl> --out <dir>
    omop-duckdb extract --url <sqlalchemy-url|env:VAR> --tables a,b --out <dir>
    omop-duckdb import-omop --url <url> --schema <cdm_schema> --out site.duckdb
    omop-duckdb check-source <dir> [--format csv|parquet]
    omop-duckdb evaluate --bundle bundle/ --db site.duckdb --site-id S01 --out telemetry_packet.json
"""

from __future__ import annotations

from omop_etl.jsonio import strict_dumps
from omop_etl.paths import sql_path_literal
from omop_etl.sqlsafe import check_ident
import argparse
import json
import os
import sys
from pathlib import Path
import duckdb

from omop_etl import (
    __version__,
    etl_pcornet,
    run_dqd,
    generate_table1,
    export_table1,
    define_study_cohort,
    build_readmission_cohort,
    build_mortality_cohort,
    execute_circe_cohort,
)
from omop_etl._duckdb_compat import fetchone


def _add_manifest_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--manifest", default=None, help="Write a run_manifest.json (versions, seeds, input hashes, counts) here.")
    p.add_argument("--verify-manifest", default=None, metavar="MANIFEST",
                   help="Re-check input hashes recorded in this manifest before running; fail if any changed.")


def create_parser() -> argparse.ArgumentParser:
    """Builds the main command line parser with all subcommands."""
    parser = argparse.ArgumentParser(
        prog="omop-duckdb",
        description="High-performance OMOP CDM v5.4 ETL, DQD, Cohorts, and ML Analytics on DuckDB.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # 1. Build
    build_parser = subparsers.add_parser("build", help="Run PCORnet to OMOP CDM ETL pipeline.")
    build_parser.add_argument("--source", "-s", required=True, help="Directory containing source CSV extracts.")
    build_parser.add_argument("--target", "-t", required=True, help="Target DuckDB database file path.")
    build_parser.add_argument("--vocab", "-v", default=None, help="Path to central Athena vocabulary DuckDB database.")
    build_parser.add_argument("--site-id", default=None, help="Unique site identifier for namespacing.")
    build_parser.add_argument("--site-name", default=None, help="Descriptive site facility name.")
    build_parser.add_argument("--strict-source", action="store_true", help="Fail fast on missing required source tables/columns.")
    build_parser.add_argument("--key-check", choices=["warn", "raise", "ignore"], default="warn",
                              help="Source-key collision check; results are logged in the run manifest.")
    build_parser.add_argument("--use-enrollment", choices=["auto", "true", "false"], default="auto",
                              help="Build observation_period from the PCORnet ENROLLMENT file.")
    build_parser.add_argument("--enrollment-type-concept-id", type=int, default=0,
                              help="period_type_concept_id for enrolment-derived periods.")
    build_parser.add_argument("--data-cutoff", default="auto", metavar="YYYY-MM-DD|auto|today",
                              help="Cap observation_period ends: an ISO date, 'auto' for the latest event before today "
                                   "(default), or 'today' to keep the extraction date.")
    build_parser.add_argument("--mode", choices=["full", "append"], default="full",
                              help="'append' adds newly arrived rows to an existing --target database (needs --since).")
    build_parser.add_argument("--since", default=None, metavar="YYYY-MM-DD",
                              help="With --mode append: only events dated on/after this day are loaded.")
    _add_manifest_args(build_parser)

    # 2. DQD
    dqd_parser = subparsers.add_parser("dqd", help="Run Duck-DQD data quality and integrity checks.")
    dqd_parser.add_argument("--db", "-d", required=True, help="Path to DuckDB database file.")
    dqd_parser.add_argument("--output", "-o", default=None, help="Path to output report file (JSON or MD).")
    dqd_parser.add_argument("--full", action="store_true", help="Also run the schema-driven check catalog over every CDM table.")

    ach = subparsers.add_parser("achilles", help="Run in-database Achilles analyses (a subset of the ~170 in the R package; see achilles_analysis_catalog()); writes achilles_results* tables into the DB.")
    ach.add_argument("--db", "-d", required=True, help="DuckDB CDM file (opened read-write: results tables are created in it).")
    ach.add_argument("--analysis", "-a", type=int, nargs="*", default=None, help="Analysis ids (default: all implemented).")
    ach.add_argument("--min-cell-count", type=int, default=0, help="Drop result rows with count_value below this.")

    # 3. Cohort
    cohort_parser = subparsers.add_parser("cohort", help="Define and materialize study cohorts.")
    cohort_sub = cohort_parser.add_subparsers(dest="cohort_action", help="Cohort actions")
    define_sub = cohort_sub.add_parser("define", help="Define a cohort")
    define_sub.add_argument("--db", "-d", required=True, help="Path to DuckDB database file.")
    define_sub.add_argument(
        "--type",
        "-t",
        required=True,
        choices=["inpatient", "ederri_diabetes", "diabetes", "readmission", "mortality", "circe"],
        help="Type of study cohort to construct.",
    )
    define_sub.add_argument("--out", "-o", default="cohort", help="Destination cohort table name.")
    define_sub.add_argument("--circe-json", default=None, help="Path to CIRCE JSON file (if type is circe).")
    define_sub.add_argument("--seed", type=int, default=42, help="Random seed for index-stay sampling (inpatient type).")
    define_sub.add_argument("--persist-keys", default=None, help="CSV of selected index stays; reused if it exists (inpatient type).")
    _add_manifest_args(define_sub)

    # 4. Table 1
    t1_parser = subparsers.add_parser("table1", help="Generate and export Table 1 demographic reconciliation.")
    t1_sub = t1_parser.add_subparsers(dest="table1_action", help="Table 1 actions")
    t1_exp = t1_sub.add_parser("export", help="Export Table 1")
    t1_exp.add_argument("--db", "-d", required=True, help="Path to DuckDB database file.")
    t1_exp.add_argument("--cohort", "-c", default="cohort", help="Source cohort table name.")
    t1_exp.add_argument(
        "--format",
        "-f",
        default="markdown",
        choices=["markdown", "csv", "html", "latex"],
        help="Output export format.",
    )
    t1_exp.add_argument("--out", "-o", default=None, help="Optional output file path.")

    # 5. Export
    exp_parser = subparsers.add_parser("export", help="Export CDM tables to external formats.")
    exp_sub = exp_parser.add_subparsers(dest="export_action", help="Export actions")
    pq_exp = exp_sub.add_parser("parquet", help="Export table to partitioned Parquet")
    pq_exp.add_argument("--db", "-d", required=True, help="Path to DuckDB database file.")
    pq_exp.add_argument("--table", required=True, help="CDM table name to export.")
    pq_exp.add_argument("--out", "-o", required=True, help="Destination directory.")
    pq_exp.add_argument("--partition-by", default=None, help="Column to partition by.")

    # 6. Source-database neutrality
    ex = subparsers.add_parser("extract", help="Stream source tables from a SQL server to Parquet.")
    ex.add_argument("--url", required=True, help="SQLAlchemy URL, or env:VARNAME to read it from the environment.")
    ex.add_argument("--tables", required=True, help="Comma-separated tables (name or name=SOURCE_TABLE).")
    ex.add_argument("--out", "-o", required=True, help="Output directory for <table>.parquet files.")
    ex.add_argument("--schema", default=None, help="Source schema.")
    ex.add_argument("--table-map", default=None, help="JSON or 'expected,source' CSV mapping expected -> actual table names.")
    ex.add_argument("--chunksize", type=int, default=500_000, help="Rows per chunk (default 500000).")

    imp = subparsers.add_parser("import-omop", help="Copy an existing OMOP CDM from a SQL server into a DuckDB file.")
    imp.add_argument("--url", required=True, help="SQLAlchemy URL, or env:VARNAME.")
    imp.add_argument("--schema", default=None, help="CDM schema on the server.")
    imp.add_argument("--out", "-o", required=True, help="Destination DuckDB file.")
    imp.add_argument("--tables", default=None, help="Comma-separated subset of CDM tables.")
    imp.add_argument("--include-vocab", action="store_true", help="Also copy vocabulary tables.")
    imp.add_argument("--table-map", default=None, help="JSON or CSV mapping CDM table -> server table name.")
    imp.add_argument("--chunksize", type=int, default=500_000)

    pf = subparsers.add_parser("preflight", help="Check the site databases against a terms file before a run, and clear the run.")
    pf_sub = pf.add_subparsers(dest="preflight_command", required=True)
    pt = pf_sub.add_parser("templates", help="Write blank terms, site and overrides files.")
    pt.add_argument("directory")
    for name, text in (("run", "Run every check, read-only, and write the private report."),
                       ("baseline", "Write each site's share per quarter, the baseline of its warnings.")):
        q = pf_sub.add_parser(name, help=text)
        q.add_argument("--terms", required=True, help="Terms file (JSON).")
        q.add_argument("--site", action="append", required=True, metavar="LABEL=FILE", help="A site label of the terms file and its database; repeat per site.")
        q.add_argument("--vocabulary", default=None, help="Separate vocabulary database.")
        q.add_argument("--site-file", action="append", default=[], metavar="LABEL=FILE", help="A site's signed file of local codes and limits.")
        q.add_argument("--out", required=True, help="Output file; it holds counts per site, so keep it private.")
        if name == "run":
            q.add_argument("--baseline", default=None, help="File written by 'preflight baseline'.")
            q.add_argument("--previous", default=None, help="Report of the last cleared run.")
            q.add_argument("--summary", default=None, help="Also write the shareable summary (verdicts only) here.")
    pc = pf_sub.add_parser("clear", help="Exit 0 when the run may start, 1 with the list of failures when it may not.")
    pc.add_argument("--report", required=True)
    pc.add_argument("--overrides", default=None, help="Signed overrides file.")

    cs = subparsers.add_parser("check-source", help="Check a source directory against the ETL file/column contract.")
    cs.add_argument("source_dir", help="Directory of <table>.csv / <table>.parquet files.")
    cs.add_argument("--format", choices=["csv", "parquet"], default=None, help="Restrict to one format.")
    cs.add_argument("--json", action="store_true", help="Print the report as JSON.")

    sc = subparsers.add_parser("score", help="Score a feature table with a hash-verified model bundle.")
    sc.add_argument("--bundle", required=True, help="Model bundle directory.")
    sc.add_argument("--features", required=True, help="Feature table (.parquet or .csv).")
    sc.add_argument("--out", "-o", required=True, help="Output scores file (.parquet or .csv).")
    sc.add_argument("--on-violation", choices=["raise", "clip", "nullify"], default="raise")
    _add_manifest_args(sc)

    ev = subparsers.add_parser("evaluate", help="One-shot consortium evaluation: check-source, features, validate, score, telemetry.")
    ev.add_argument("--bundle", required=True, help="Model bundle directory.")
    ev.add_argument("--db", required=True, help="Site OMOP CDM DuckDB file (opened read-only).")
    ev.add_argument("--out", "-o", required=True, help="Telemetry packet JSON to write.")
    ev.add_argument("--site-id", required=True, help="Opaque consortium site code, [A-Za-z0-9_-]{1,32}.")
    ev.add_argument("--source-dir", default=None, help="Raw source directory to preflight with check-source first.")
    ev.add_argument("--source-format", choices=["csv", "parquet"], default=None)
    ev.add_argument("--cohort-table", default=None, help="Existing cohort table with an outcome_flag column (default: define the 30-day readmission cohort).")
    ev.add_argument("--extra-features", default=None, help="Parquet/CSV of extra feature columns keyed by subject_id + cohort_start_date (labs, elix_*, med_*).")
    ev.add_argument("--on-violation", choices=["raise", "clip", "nullify"], default="raise")
    ev.add_argument("--min-cell", type=int, default=11)
    ev.add_argument("--seed", type=int, default=42)
    ev.add_argument("--persist-keys", default=None, help="CSV of index stays to reuse/write for identical cohorts across runs.")
    ev.add_argument("--manifest", default=None, help="run_manifest.json path (default: next to --out).")

    se = subparsers.add_parser("score-encounter", help="Score one encounter from its latest pre-discharge labs/vitals (JSON to stdout).")
    se.add_argument("--bundle", required=True, help="Model bundle directory.")
    se.add_argument("--db", required=True, help="OMOP CDM DuckDB file (opened read-only).")
    se.add_argument("--visit-id", type=int, required=True, help="visit_occurrence_id to score.")
    se.add_argument("--as-of", default=None, help="Count measurements up to this date (default: the earlier of visit end and today).")
    se.add_argument("--extra-features", default=None, help="Parquet/CSV of extra feature columns keyed by subject_id + cohort_start_date.")
    se.add_argument("--risk-tiers", default=None, help="JSON file of [{name, min}] cut-points replacing the bundle's tiers (see risk-tiers fit).")
    se.add_argument("--on-violation", choices=["raise", "clip", "nullify"], default="raise")
    se.add_argument("--explain", action="store_true", help="Add top_drivers: the patient-specific features pushing the risk up/down.")
    se.add_argument("--top-k", type=int, default=5)

    sf = subparsers.add_parser("score-fhir", help="Score a FHIR Bundle (JSON file) in memory - no database needed.")
    sf.add_argument("--bundle", required=True, help="Model bundle directory.")
    sf.add_argument("--fhir", required=True, help="FHIR Bundle JSON file.")
    sf.add_argument("--concept-map", default=None, help="JSON {system|code: omop_concept_id} for Condition/MedicationRequest codes.")
    sf.add_argument("--explain", action="store_true")
    sf.add_argument("--top-k", type=int, default=5)

    rd = subparsers.add_parser("report-drift", help="Self-contained HTML report of the monitoring log (PSI, Brier, calibration).")
    rd.add_argument("--log", required=True, help="Monitoring log written by 'monitor' (.csv or .jsonl).")
    rd.add_argument("--out", required=True, help="HTML file to write.")
    rd.add_argument("--scores", default=None, help="Optional scores with an outcome column for the calibration curve.")
    rd.add_argument("--prob-col", default="prob")
    rd.add_argument("--outcome-col", default="outcome_flag")
    rd.add_argument("--model-version", default=None)
    rd.add_argument("--months", type=int, default=12)

    uc = subparsers.add_parser("unit-check", help="Flag lab features whose site median is >N x off the reference median (unit mismatch).")
    uc.add_argument("--features", required=True, help="Feature table (.parquet or .csv).")
    uc.add_argument("--reference", default=None, help="JSON {feature: reference_median} overriding the built-in medians.")
    uc.add_argument("--max-ratio", type=float, default=3.0)
    uc.add_argument("--fail-on-flag", action="store_true", help="Exit 2 if any feature is flagged.")

    mo = subparsers.add_parser("monitor", help="Monthly drift (PSI) and calibration report for live scores; upserts an aggregate-only CSV log.")
    mo.add_argument("--scores", required=True, help="Live scores (.parquet or .csv) with a date, a probability and optionally an outcome column.")
    mo.add_argument("--baseline", required=True, help="Frozen baseline scores (.parquet or .csv) with a probability column.")
    mo.add_argument("--log", required=True, help="CSV log to upsert (keyed on model version + month).")
    mo.add_argument("--model-version", default="", help="Model version recorded in the log.")
    mo.add_argument("--date-col", default="score_date")
    mo.add_argument("--prob-col", default="prob")
    mo.add_argument("--outcome-col", default="outcome_flag")
    mo.add_argument("--as-of", default=None, help="Report date (default today); a month is assessed once month end + follow-up <= this.")
    mo.add_argument("--followup-days", type=int, default=30)
    mo.add_argument("--min-events", type=int, default=30)
    mo.add_argument("--fail-on-flag", action="store_true", help="Exit 2 if any month is 'drift' or 'miscalibrated'.")

    rt = subparsers.add_parser("risk-tiers", help="Capacity-calibrated risk tiers: fit cut-points, apply them to scores.")
    rt_sub = rt.add_subparsers(dest="risk_tiers_command", required=True)
    rtf = rt_sub.add_parser("fit", help="Cut-points so each tier holds its share of a reference score set.")
    rtf.add_argument("--reference", required=True, help="Reference scores (.parquet or .csv).")
    rtf.add_argument("--prob-col", default="prob")
    rtf.add_argument("--tier", action="append", default=[], metavar="NAME=FRACTION",
                     help="Tier and its CUMULATIVE top fraction, highest risk first, e.g. --tier high=0.10 --tier elevated=0.30.")
    rtf.add_argument("--lowest", default="standard", help="Name of the remainder tier (default: standard).")
    rtf.add_argument("--out", "-o", required=True, help="Thresholds JSON to write.")
    rta = rt_sub.add_parser("apply", help="Add a risk_tier column to a score table.")
    rta.add_argument("--scores", required=True, help="Scores (.parquet or .csv).")
    rta.add_argument("--thresholds", required=True, help="Thresholds JSON from 'risk-tiers fit'.")
    rta.add_argument("--prob-col", default="prob")
    rta.add_argument("--out", "-o", required=True, help="Output file (.parquet or .csv).")
    rta.add_argument("--capacity", action="append", default=[], metavar="TIER=PER_PERIOD", help="Cases per period a tier's team can handle.")
    rta.add_argument("--periods", type=int, default=1, help="Days/weeks covered by the scores (for the capacity check).")

    rg = subparsers.add_parser("registry", help="Champion-challenger model registry: register, register-run, label, nominate, check, promote, rollback, list, verify, fingerprint, verify-copy.")
    rg_sub = rg.add_subparsers(dest="registry_command", required=True)
    rgr = rg_sub.add_parser("register", help="Copy a model bundle into the registry as a challenger, or for research.")
    rgr.add_argument("--registry", required=True); rgr.add_argument("--bundle", required=True); rgr.add_argument("--id", required=True)
    rgr.add_argument("--by", required=True); rgr.add_argument("--reason", default="")
    rgr.add_argument("--evaluation", help="JSON file with the model's evaluation record (benchmark metrics, hashes).")
    rgr.add_argument("--status", choices=["challenger", "research"], default="challenger", help="A research model can be scored but never promoted.")
    rgr.add_argument("--track", choices=["traditional", "deep"], help="Which body of work the model belongs to.")
    rgk = rg_sub.add_parser("label", help="Set a model's track, or label a model whose file has no labels (logged).")
    rgk.add_argument("--registry", required=True); rgk.add_argument("--id", required=True); rgk.add_argument("--by", required=True)
    rgk.add_argument("--reason", required=True); rgk.add_argument("--track", choices=["traditional", "deep"])
    rgk.add_argument("--method", help="For example xgboost; the family follows from it.")
    rgk.add_argument("--training", choices=["pooled", "federated"], default="pooled")
    rgk.add_argument("--inputs", nargs="+", help='For example "study features" "encounter fields".')
    rgk.add_argument("--available-at", choices=["discharge", "billing"], help="When the last of its inputs is known.")
    rgu = rg_sub.add_parser("register-run", help="Register every model a run saved (run_challenger.py --save-models) for research, all or none.")
    rgu.add_argument("--registry"); rgu.add_argument("--dir", required=True); rgu.add_argument("--by"); rgu.add_argument("--reason", default="")
    rgu.add_argument("--expect", type=int, help="Number of models the run must hold.")
    rgu.add_argument("--check-only", action="store_true", help="Only check that the run is complete and every file loads; register nothing.")
    rgn = rg_sub.add_parser("nominate", help="Make a research model a challenger (it must be fitted on all stays and read only what is known at discharge).")
    rgn.add_argument("--registry", required=True); rgn.add_argument("--id", required=True); rgn.add_argument("--by", required=True)
    rgn.add_argument("--reason", required=True)
    rgc = rg_sub.add_parser("check", help="Promotion gate: challenger vs champion on the same stays; writes an evidence JSON.")
    rgc.add_argument("--scores", required=True, help="Table (.parquet or .csv) with the outcome and both models' probabilities, one row per stay.")
    rgc.add_argument("--outcome-col", default="outcome"); rgc.add_argument("--champion-col", default="p_champion")
    rgc.add_argument("--challenger-col", default="p_challenger"); rgc.add_argument("--site-col")
    rgc.add_argument("--subgroup-col", action="append", default=[], help="Column of subgroup labels (repeatable).")
    rgc.add_argument("--criteria", help="JSON file overriding DEFAULT_CRITERIA.")
    rgc.add_argument("--out", "-o", required=True, help="Evidence JSON to write (aggregate only).")
    rgp = rg_sub.add_parser("promote", help="Make a challenger the champion (needs passing evidence, or --force with a reason).")
    rgp.add_argument("--registry", required=True); rgp.add_argument("--id", required=True); rgp.add_argument("--by", required=True)
    rgp.add_argument("--reason", required=True); rgp.add_argument("--evidence", help="Evidence JSON from 'registry check'.")
    rgp.add_argument("--force", action="store_true")
    rgb = rg_sub.add_parser("rollback", help="Restore the previous champion.")
    rgb.add_argument("--registry", required=True); rgb.add_argument("--by", required=True); rgb.add_argument("--reason", required=True)
    rgl = rg_sub.add_parser("list", help="Registered models and their status.")
    rgl.add_argument("--registry", required=True)
    for _f in ("role", "family", "method", "training", "inputs", "available-at", "track", "run"):
        rgl.add_argument(f"--{_f}", nargs="+", help="Only models with one of these values.")
    rgv = rg_sub.add_parser("verify", help="Re-check every registered bundle; exit 1 if any fails.")
    rgv.add_argument("--registry", required=True)

    rgf = rg_sub.add_parser("fingerprint", help="Write a bundle's fingerprint, to check a copy of it on another machine.")
    rgf.add_argument("--bundle", required=True); rgf.add_argument("--out", "-o", required=True, help="Fingerprint JSON to write (keep it with the bundle).")
    rgy = rg_sub.add_parser("verify-copy", help="Check a copied bundle against its fingerprint: same files, same risks here; exit 1 if not.")
    rgy.add_argument("--bundle", required=True)
    rgy.add_argument("--expect", required=True, help="Fingerprint JSON from the machine that fitted it, or the manifest's SHA-256 (files only).")

    ms = subparsers.add_parser("model-server", help="Experimental: serve the registry's models on this computer (localhost, token from $OMOP_MODEL_SERVER_TOKEN).")
    ms.add_argument("--registry", required=True); ms.add_argument("--port", type=int, default=8765)
    ms.add_argument("--log", help="File for one line of totals per request (no patient values).")
    ms.add_argument("--records", help="Private folder for each stay's input and every model's response (default: $OMOP_MODEL_RECORDS; not kept without either).")

    mr = subparsers.add_parser("model-responses", help="Experimental: review the model server's private record of each stay's responses.")
    mr_sub = mr.add_subparsers(dest="responses_command", required=True)
    for _name, _help in (("page", "Write a readable page per stay, an index and a table (private)."),
                         ("copy", "Write a copy without identifiers for reviewers elsewhere, after a check. Nothing is sent."),
                         ("delete", "Delete stays from the record for good.")):
        _p = mr_sub.add_parser(_name, help=_help)
        _p.add_argument("--records", help="The record's private folder (default: $OMOP_MODEL_RECORDS).")
        _p.add_argument("--key", help="The client's key file, which links the record to the stays.")
        _p.add_argument("--stay", nargs="+", help="Only these stays (needs --key).")
        if _name != "delete":
            _p.add_argument("--out", required=_name == "copy", help="Folder to write to (page: default is 'pages' in the record's folder).")
        if _name == "copy":
            _p.add_argument("--names", required=True, help="Text file, one per line: institutions, clinicians and computers that must not appear.")
            _p.add_argument("--include-text", action="store_true", help="Also copy what agents read and wrote (checked like the rest).")
            _p.add_argument("--leave-out-findings", action="store_true", help="Leave out stays in which the check finds something, and copy the others.")
        if _name == "delete":
            _p.add_argument("--before", help="Everything recorded before this date (YYYY-MM-DD, UTC).")
            _p.add_argument("--yes", action="store_true", help="Delete; without it, only the number of stays is shown.")

    ou = subparsers.add_parser("outreach", help="Experimental: a private record of who was contacted after discharge, and the daily list. It contacts nobody.")
    ou_sub = ou.add_subparsers(dest="outreach_command", required=True)
    for _name, _help in (("daily", "Add new discharges with the champion's risks and make the day's list."), ("contact", "Enter one contact or try."),
                         ("close", "End the follow-up of a stay."), ("take-back", "Mark an entry as wrong; it stays in the record."),
                         ("report", "Totals only, 1 to 10 as <11.")):
        _p = ou_sub.add_parser(_name, help=_help)
        _p.add_argument("--record", required=True, help="Private folder of the record, outside any git repository.")
        _p.add_argument("--day", help="YYYY-MM-DD (default: today; report: the whole record).")
        if _name in ("contact", "close"):
            _p.add_argument("--stay", required=True)
        if _name in ("contact", "close", "take-back"):
            _p.add_argument("--by", required=True, help="Role or team, not a person's name.")
        if _name == "daily":
            _p.add_argument("--registry", required=True); _p.add_argument("--model-id", required=True, help="The model that gave the risks; must be the champion.")
            _p.add_argument("--discharges", required=True, help="CSV or parquet with stay, person, discharge_date and risk.")
            _p.add_argument("--capacity", type=int, required=True, help="How many stays the team can contact that day.")
            _p.add_argument("--rules", help="JSON file with the rules that differ from the defaults (omop_etl.outreach.RULES).")
        if _name == "contact":
            _p.add_argument("--time", help="HH:MM"); _p.add_argument("--how", required=True); _p.add_argument("--result", required=True)
            _p.add_argument("--next-date", help="Agreed day of the next contact.")
        if _name == "close":
            _p.add_argument("--reason", required=True)
        if _name == "take-back":
            _p.add_argument("--entry", required=True, help="The entry's id.")

    ck = subparsers.add_parser("checkpoint", help="CHECKPOINT DuckDB files so they can be attached READ_ONLY (no .wal left).")
    ck.add_argument("db", nargs="+", help="DuckDB file(s) to checkpoint; no other process may have them open.")

    vm = subparsers.add_parser("verify-manifest", help="Verify input hashes recorded in a run_manifest.json.")
    vm.add_argument("manifest", help="Path to run_manifest.json.")

    mv = subparsers.add_parser("materialize-vocab", help="Copy central_vocab views into real tables so HADES can open the file alone.")
    mv.add_argument("db", help="DuckDB CDM file.")
    mv.add_argument("--vocab", default=None, help="Vocabulary DuckDB file to ATTACH read-only as central_vocab first.")

    return parser


def handle_model_responses(args: argparse.Namespace) -> int:
    from omop_etl import model_records as MR

    folder = args.records or os.environ.get(MR.RECORDS_ENV)
    try:
        if not folder or not (Path(folder) / "responses.sqlite").is_file():
            raise MR.RecordError(f"there is no record: give --records or set ${MR.RECORDS_ENV}.")
        rec, key = MR.ModelRecords(folder), MR.StayKey(args.key) if args.key else None
        before = getattr(args, "before", None)
        if args.stay and key is None:
            raise MR.RecordError("--stay needs --key.")
        if args.responses_command == "delete" and bool(args.stay) == bool(before):
            raise MR.RecordError("delete needs either --stay or --before.")
        refs = {r for r, s in key.stays().items() if s in set(args.stay)} if args.stay else None
        ids = rec.ids(refs=refs, before=before)
        if not ids:
            raise MR.RecordError("no stay in the record fits.")
        if args.responses_command == "page":
            print(MR.write_pages(rec, response_ids=ids, key=key, out=args.out))
            return 0
        if args.responses_command == "copy":
            names = Path(args.names).read_text(encoding="utf-8").splitlines()
            got = MR.copy_without_identifiers(rec, args.out, names=names, response_ids=ids, key=key, include_text=args.include_text,
                                              leave_out_findings=args.leave_out_findings)
            print(json.dumps(got, indent=1))
            if not got["stays_copied"]:
                print("model-responses copy: nothing was copied; last_copy_findings.json in the record's folder says which stays.", file=sys.stderr)
            return 0 if got["stays_copied"] else 1
        if not args.yes:
            print(f"{len(ids)} stay(s) would be deleted for good; add --yes")
            return 0
        gone = {rec.read(i)["request_ref"] for i in ids} - {None}
        n = rec.delete(ids)
        if key:
            key.delete(gone)
        print(f"{n} stay(s) deleted" + ("" if key else "; their lines in the key file remain (no --key)") + ". Copies and pages elsewhere are not reached.")
        return 0
    except (MR.RecordError, OSError, ValueError) as exc:
        print(f"model-responses: {exc}", file=sys.stderr)
        return 2


def handle_outreach(args: argparse.Namespace) -> int:
    from datetime import date

    import pandas as pd

    from omop_etl import outreach as O
    from omop_etl.registry import RegistryError

    day = args.day or date.today().isoformat()
    try:
        if args.outreach_command != "daily" and not (Path(args.record) / "outreach.sqlite").is_file():
            raise O.OutreachError("there is no record in this folder yet; 'daily' starts one.")
        rec = O.OutreachRecord(args.record)
        if args.outreach_command == "daily":
            ids = {"stay": str, "person": str}
            df = pd.read_parquet(args.discharges) if args.discharges.endswith(".parquet") else pd.read_csv(args.discharges, dtype=ids)
            rules = json.loads(Path(args.rules).read_text(encoding="utf-8")) if args.rules else None
            todo = rec.daily(df, registry=args.registry, model_id=args.model_id, capacity=args.capacity, day=day, rules=rules)
            out = rec.path.parent / f"list_{pd.Timestamp(day):%Y-%m-%d}.csv"
            todo.to_csv(out, index=False)
            print(f"list for {pd.Timestamp(day):%Y-%m-%d} written to the record's folder (patient data)")
            print(json.dumps(rec.totals(day), indent=1))
        elif args.outreach_command == "contact":
            when = f"{day} {args.time}" if args.time else day
            print(rec.contact(args.stay, when=when, how=args.how, by=args.by, result=args.result, next_date=args.next_date))
        elif args.outreach_command == "close":
            print(rec.close(args.stay, when=day, by=args.by, reason=args.reason))
        elif args.outreach_command == "take-back":
            print(rec.take_back(args.entry, when=day, by=args.by))
        else:
            print(json.dumps(rec.totals(args.day), indent=1))
        return 0
    except (O.OutreachError, RegistryError, OSError, ValueError) as exc:
        print(f"outreach: {exc}", file=sys.stderr)
        return 2


def handle_materialize_vocab(args: argparse.Namespace) -> int:
    import duckdb
    from omop_etl.build_omop_cdm import attach_central_vocabulary, materialize_vocabulary

    con = duckdb.connect(args.db)
    try:
        if args.vocab:
            attach_central_vocabulary(con, args.vocab, temporary=True)
        done = materialize_vocabulary(con)
    finally:
        con.close()
    for tbl, n in done.items():
        print(f"{tbl}: {n} rows")
    if not done:
        print("No vocabulary views to materialize.")
    return 0


def _verify_first(args: argparse.Namespace) -> None:
    if getattr(args, "verify_manifest", None):
        from omop_etl.run_manifest import verify_manifest

        verify_manifest(args.verify_manifest)
        print(f"Manifest {args.verify_manifest} verified.")


def handle_score(args: argparse.Namespace) -> int:
    from omop_etl.run_manifest import RunManifest
    from omop_etl.scoring import load_model_bundle, score_cohort

    _verify_first(args)
    with RunManifest("score", inputs=[args.bundle + "/manifest.json", args.features],
                     feature_spec=Path(args.bundle) / "feature_spec.json") as m:
        scores = score_cohort(load_model_bundle(args.bundle), args.features, on_violation=args.on_violation)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.suffix.lower() == ".parquet":
            scores.to_parquet(out, index=False)
        else:
            scores.to_csv(out, index=False)
        m.add_step("scored", len(scores))
    if args.manifest:
        m.write(args.manifest)
    print(f"Scored {len(scores)} rows -> {args.out}")
    return 0


def _read_table(path: str):
    import pandas as pd

    return pd.read_parquet(path) if str(path).lower().endswith(".parquet") else pd.read_csv(path)


def _write_table(df, path: str) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, index=False) if out.suffix.lower() == ".parquet" else df.to_csv(out, index=False)


def handle_score_encounter(args: argparse.Namespace) -> int:
    from omop_etl.encounter import score_encounter

    tiers = json.loads(Path(args.risk_tiers).read_text(encoding="utf-8")) if args.risk_tiers else None
    extra = _read_table(args.extra_features) if args.extra_features else None
    con = duckdb.connect(args.db, read_only=True)
    try:
        res = score_encounter(con, args.visit_id, args.bundle, as_of=args.as_of, extra_features=extra,
                              on_violation=args.on_violation, risk_tiers=tiers,
                              explain=args.explain, top_k=args.top_k)
    except (ValueError, KeyError) as exc:
        print(f"score-encounter: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()
    print(strict_dumps(res, indent=2, default=str))
    return 0


def handle_score_fhir(args: argparse.Namespace) -> int:
    from omop_etl.fhir import score_fhir_bundle

    cmap = json.loads(Path(args.concept_map).read_text(encoding="utf-8")) if args.concept_map else None
    try:
        res = score_fhir_bundle(Path(args.fhir), args.bundle, concept_map=cmap, explain=args.explain, top_k=args.top_k)
    except (ValueError, KeyError, OSError) as exc:
        print(f"score-fhir: {exc}", file=sys.stderr)
        return 1
    print(strict_dumps(res, indent=2, default=str))
    return 0


def handle_report_drift(args: argparse.Namespace) -> int:
    from omop_etl.drift_report import write_drift_report

    scores = _read_table(args.scores) if args.scores else None
    try:
        out = write_drift_report(args.log, args.out, scores=scores, prob_col=args.prob_col, outcome_col=args.outcome_col,
                                 model_version=args.model_version, months=args.months)
    except (KeyError, ValueError, OSError) as exc:
        print(f"report-drift: {exc}", file=sys.stderr)
        return 1
    print(f"Report -> {out}")
    return 0


def handle_unit_check(args: argparse.Namespace) -> int:
    from omop_etl.unit_guard import check_unit_sanity

    ref = json.loads(Path(args.reference).read_text(encoding="utf-8")) if args.reference else None
    res = check_unit_sanity(_read_table(args.features), reference_medians=ref, max_ratio=args.max_ratio, warn=False)
    print(res.to_string(index=False, float_format=lambda v: f"{v:.4g}") if len(res) else "No checkable features found.")
    return 2 if args.fail_on_flag and res["flag"].any() else 0


def handle_monitor(args: argparse.Namespace) -> int:
    from omop_etl.monitoring import monitor_scores, update_monitoring_log

    baseline = _read_table(args.baseline)
    if args.prob_col not in baseline.columns:
        print(f"monitor: baseline has no {args.prob_col!r} column.", file=sys.stderr)
        return 1
    try:
        report = monitor_scores(_read_table(args.scores), baseline[args.prob_col].to_numpy(), date_col=args.date_col,
                                prob_col=args.prob_col, outcome_col=args.outcome_col, as_of=args.as_of,
                                followup_days=args.followup_days, min_events=args.min_events)
    except (KeyError, ValueError) as exc:
        print(f"monitor: {exc}", file=sys.stderr)
        return 1
    update_monitoring_log(report, args.log, model_version=args.model_version)
    print(report.to_string(index=False, float_format=lambda v: f"{v:.4g}"))
    print(f"Log -> {args.log}")
    if args.fail_on_flag and report["status"].isin(["drift", "miscalibrated"]).any():
        return 2
    return 0


def _pairs(items: list[str], what: str) -> list[tuple[str, float]]:
    out = []
    for it in items:
        name, sep, val = it.partition("=")
        try:
            out.append((name, float(val)))
        except ValueError:
            raise ValueError(f"{what} expects NAME=NUMBER, got {it!r}") from None
    return out


def handle_risk_tiers(args: argparse.Namespace) -> int:
    from omop_etl.risk_tiers import fit_capacity_thresholds, map_risk_tiers, tier_load

    try:
        if args.risk_tiers_command == "fit":
            tiers = [{"name": n, "top_fraction": f} for n, f in _pairs(args.tier, "--tier")] + [{"name": args.lowest}]
            ref = _read_table(args.reference)[args.prob_col].to_numpy()
            ts = fit_capacity_thresholds(ref, tiers)
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(strict_dumps(ts, indent=2), encoding="utf-8")
            for t in ts[::-1]:
                print(f"{t['name']}: p >= {t['min']:.4g}  ({t['fraction']:.1%} of reference)")
            return 0
        ts = json.loads(Path(args.thresholds).read_text(encoding="utf-8"))
        df = _read_table(args.scores)
        df["risk_tier"] = map_risk_tiers(df[args.prob_col].to_numpy(), ts)
        _write_table(df, args.out)
        cap = dict(_pairs(args.capacity, "--capacity")) or None
        print(tier_load(df[args.prob_col].to_numpy(), ts, capacity=cap, periods=args.periods).to_string(index=False))
        return 0
    except (KeyError, ValueError) as exc:
        print(f"risk-tiers: {exc}", file=sys.stderr)
        return 1


def handle_evaluate(args: argparse.Namespace) -> int:
    from omop_etl.evaluate import EvaluationError, evaluate_site

    try:
        evaluate_site(args.bundle, args.db, args.out, site_id=args.site_id, source_dir=args.source_dir,
                      source_format=args.source_format, cohort_table=args.cohort_table, extra_features=args.extra_features,
                      on_violation=args.on_violation, min_cell=args.min_cell, seed=args.seed, persist_keys=args.persist_keys,
                      manifest=args.manifest)
    except EvaluationError as exc:
        print(f"evaluate failed: {exc}", file=sys.stderr)
        return 1
    return 0


def handle_verify_manifest(args: argparse.Namespace) -> int:
    from omop_etl.run_manifest import verify_manifest

    verify_manifest(args.manifest)
    print(f"Manifest {args.manifest} verified.")
    return 0


def handle_extract(args: argparse.Namespace) -> int:
    from omop_etl.extract import from_sql

    report = from_sql(args.url, [t for t in args.tables.split(",") if t.strip()], args.out, chunksize=args.chunksize,
                      schema=args.schema, table_map=args.table_map)
    for r in report:
        print(f"{r['table']}: {r['rows']} rows, {len(r['columns'])} columns -> {r['file']}")
    return 0


def handle_import_omop(args: argparse.Namespace) -> int:
    from omop_etl.extract import import_omop

    tables = [t for t in args.tables.split(",") if t.strip()] if args.tables else None
    for r in import_omop(args.url, args.out, schema=args.schema, tables=tables, include_vocab=args.include_vocab,
                         chunksize=args.chunksize, table_map=args.table_map):
        print(f"{r['table']}: " + (f"{r['rows']} rows" if r.get("rows") is not None else f"skipped ({r.get('skipped')})"))
    return 0


def handle_preflight(args) -> int:
    from omop_etl import preflight as pf

    def by_label(pairs):
        out = {}
        for x in pairs:
            label, sep, path = x.partition("=")
            if not sep or label in out:
                raise ValueError("--site and --site-file take LABEL=FILE, once per label")
            out[label] = path
        return out

    try:
        if args.preflight_command == "templates":
            for f in pf.write_preflight_templates(args.directory):
                print(f"Wrote {f.name}")
            return 0
        if args.preflight_command == "clear":
            pf.clear_run(args.report, args.overrides)
            print("Cleared: the run may start.")
            return 0
        common = dict(vocabulary=args.vocabulary, site_files=by_label(args.site_file))
        if args.preflight_command == "baseline":
            pf.measure_preflight_baseline(args.terms, by_label(args.site), args.out, **common)
            print("Wrote the baseline. Keep it private.")
            return 0
        rep = pf.run_preflight(args.terms, by_label(args.site), baseline=args.baseline, previous=args.previous, **common)
        rep.write(args.out)
        if args.summary:
            Path(args.summary).write_text(rep.summary(), encoding="utf-8")
        print(rep.summary())
        print(f"report_id: {rep.report_id}\nChecks that block the run: {len(rep.blocking())}")
        return 1 if rep.blocking() else 0
    except (pf.PreflightError, ValueError, FileExistsError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def handle_check_source(args: argparse.Namespace) -> int:
    from omop_etl.source_check import check_source, format_report

    report = check_source(args.source_dir, args.format)
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 0 if report["ok"] else 1


def handle_build(args: argparse.Namespace) -> int:
    """Executes the build command."""
    from omop_etl.run_manifest import RunManifest

    _verify_first(args)
    print(f"Building OMOP CDM from '{args.source}' -> '{args.target}'...")
    src_files = sorted(p for p in Path(args.source).glob("*") if p.is_file() and p.suffix.lower() in (".csv", ".parquet"))
    with RunManifest("build", inputs=src_files, extra={"site_id": args.site_id}) as m:
        etl_pcornet(
            args.source,
            args.target,
            build_schema_flag=args.mode != "append",
            mode=args.mode,
            since=args.since,
            central_vocab=args.vocab,
            site_id=args.site_id,
            site_name=args.site_name,
            strict_source=args.strict_source,
            key_check=args.key_check,
            use_enrollment={"auto": "auto", "true": True, "false": False}[args.use_enrollment],
            enrollment_type_concept_id=args.enrollment_type_concept_id,
            data_cutoff=None if str(args.data_cutoff).lower() == "today" else args.data_cutoff,
            key_check_callback=lambda report: [
                m.add_step(f"key_check:{r['table']}.{r['id_column']}", r["distinct_ids"], distinct_keys=r["distinct_keys"],
                           lost=r["lost"], ok=r["ok"], cdm_table=r["cdm_table"], cdm_rows=r["cdm_rows"])
                for r in report],
            date_audit_callback=lambda report: [
                m.add_step(f"date_audit:{r['source']}", r["dated_by_fallback"], dropped_undated=r["dropped_undated"],
                           cdm_table=r["cdm_table"], fallback_by_column=r["fallback_by_column"])
                for r in report],
            orphan_callback=lambda dropped: m.add_step("orphan_rows_dropped", sum(dropped.values()), by_table=dropped),
            encounter_fields_callback=lambda r: m.add_step("encounter_fields", int(r.get("matched", 0)),
                                                           **{k: v for k, v in r.items() if k != "matched"}),
        )
        con = duckdb.connect(args.target, read_only=True)
        try:
            m.set_connection(con)  # the vocabulary release and fingerprint of the database just built
            for t in ("person", "visit_occurrence", "condition_occurrence", "measurement", "drug_exposure"):
                m.add_step(f"rows:{t}", fetchone(con.execute(f"SELECT count(*) FROM {t}"))[0])
            m.add_step("observation_period:total", fetchone(con.execute("SELECT count(*) FROM observation_period"))[0])
            if args.use_enrollment != "false":
                m.add_step("observation_period:enrollment_spans", fetchone(con.execute(
                    "SELECT count(*) FROM observation_period WHERE period_type_concept_id = ?",
                    [args.enrollment_type_concept_id]))[0], use_enrollment=args.use_enrollment,
                    enrollment_type_concept_id=args.enrollment_type_concept_id)
        finally:
            con.close()
    if args.manifest:
        m.write(args.manifest)
    print("Build completed successfully.")
    return 0


def handle_dqd(args: argparse.Namespace) -> int:
    """Executes the DQD command."""
    con = duckdb.connect(args.db, read_only=True)
    try:
        if getattr(args, "full", False):
            from omop_etl.dqd_catalog import run_dqd_full

            results = run_dqd_full(con)
        else:
            results = run_dqd(con)
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            if out_p.suffix.lower() == ".json":
                out_p.write_text(strict_dumps(results, indent=2, default=str), encoding="utf-8")
            else:
                md_lines = ["# Duck-DQD Data Quality Report\n"]
                for k, v in results.items():
                    md_lines.append(f"## {k}\n```\n{v}\n```\n")
                out_p.write_text("\n".join(md_lines), encoding="utf-8")
            print(f"DQD report written to {args.output}")
        else:
            print(strict_dumps(results, indent=2, default=str))
        return 0
    finally:
        con.close()


def handle_cohort(args: argparse.Namespace) -> int:
    """Executes cohort definition subcommands."""
    from omop_etl.run_manifest import RunManifest

    check_ident(args.out, "--out")
    _verify_first(args)
    # the database is written by this command, so it is not hashed; its source row counts are recorded instead
    manifest = RunManifest("cohort define", seeds={"random_state": args.seed},
                           extra={"type": args.type, "out": args.out, "db": str(args.db)})
    con = duckdb.connect(args.db)
    try:
        manifest.set_connection(con)  # the database as it was before the cohort table is written
        if args.type == "inpatient":
            df = define_study_cohort(con, visit_type="inpatient", random_state=args.seed, persist_keys=args.persist_keys,
                                     table_name=args.out)
            manifest.add_attrition(df.attrs.get("attrition", []))
            if args.persist_keys:
                manifest.add_input(args.persist_keys)
        elif args.type in ("ederri_diabetes", "diabetes"):
            df = define_study_cohort(con, visit_type="inpatient", require_diabetes=True, random_state=args.seed,
                                     persist_keys=args.persist_keys, table_name=args.out)
            manifest.add_attrition(df.attrs.get("attrition", []))
            if args.persist_keys:
                manifest.add_input(args.persist_keys)
        elif args.type == "readmission":
            build_readmission_cohort(con, target_table=args.out)
        elif args.type == "mortality":
            build_mortality_cohort(con, target_table=args.out)
        elif args.type == "circe":
            if not args.circe_json:
                print("Error: --circe-json is required when --type is circe", file=sys.stderr)
                return 1
            circe_def = json.loads(Path(args.circe_json).read_text(encoding="utf-8"))
            execute_circe_cohort(con, circe_def, target_cohort_table=args.out)
        count = fetchone(con.execute(f"SELECT count(*) FROM {args.out}"))[0]
        for t in ("person", "visit_occurrence"):
            manifest.add_step(f"source_rows:{t}", fetchone(con.execute(f"SELECT count(*) FROM {t}"))[0])
        manifest.add_step("cohort_rows", count)
        print(f"Cohort '{args.out}' generated with {count} records.")
        con.close()
        if args.manifest:
            manifest.finish().write(args.manifest)
        return 0
    finally:
        con.close()


def handle_table1(args: argparse.Namespace) -> int:
    """Executes Table 1 export subcommands."""
    check_ident(args.cohort, "--cohort")
    con = duckdb.connect(args.db, read_only=True)
    try:
        t1_df = generate_table1(con, cohort_table=args.cohort)
        exported = export_table1(t1_df, format=args.format)
        if args.out:
            Path(args.out).write_text(exported, encoding="utf-8")
            print(f"Table 1 exported to {args.out}")
        else:
            print(exported)
        return 0
    finally:
        con.close()


def handle_export(args: argparse.Namespace) -> int:
    """Executes Parquet export subcommands."""
    con = duckdb.connect(args.db, read_only=True)
    try:
        dest_dir = Path(args.out)
        dest_dir.mkdir(parents=True, exist_ok=True)
        table = check_ident(args.table, "--table")
        parts = [check_ident(c.strip(), "--partition-by column", 1) for c in args.partition_by.split(",")] if args.partition_by else []
        part_clause = f", PARTITION_BY ({', '.join(parts)})" if parts else ""
        sql = f"COPY {table} TO {sql_path_literal(dest_dir)} (FORMAT PARQUET{part_clause});"
        con.execute(sql)
        print(f"Table '{args.table}' exported to {args.out}")
        return 0
    finally:
        con.close()



def handle_registry(args: argparse.Namespace) -> int:
    from omop_etl import model_labels as ML
    from omop_etl import registry as R

    cmd = args.registry_command
    if cmd == "register":
        rec = R.register(args.registry, args.bundle, model_id=args.id, by=args.by, reason=args.reason, evaluation=args.evaluation, status=args.status, track=args.track)
        print(f"registered {args.id} as {rec['status']}")
        return 0
    if cmd == "register-run":
        try:
            if args.check_only:
                print(f"{len(R.check_run(args.dir, expect=args.expect))} saved models, all complete; nothing registered")
                return 0
            if not args.registry or not args.by:
                raise R.RegistryError("--registry and --by are needed to register")
            done = R.register_run(args.registry, args.dir, by=args.by, reason=args.reason, expect=args.expect)
        except R.RegistryError as exc:
            print(f"registry register-run: {exc}", file=sys.stderr)
            return 2
        print(f"registered {len(done['registered'])} models for research, {len(done['already'])} already there")
        return 0
    if cmd == "nominate":
        try:
            R.nominate(args.registry, args.id, by=args.by, reason=args.reason)
        except R.RegistryError as exc:
            print(f"registry nominate: {exc}", file=sys.stderr)
            return 2
        print(f"{args.id} is now a challenger")
        return 0
    if cmd == "check":
        df = _read_table(args.scores)
        crit = json.loads(Path(args.criteria).read_text(encoding="utf-8")) if args.criteria else None
        res = R.check_promotion(df[args.outcome_col], df[args.champion_col], df[args.challenger_col],
                                sites=df[args.site_col] if args.site_col else None,
                                subgroups={c: df[c] for c in args.subgroup_col} or None, criteria=crit)
        out = {"passed": res["passed"], "checks": res["checks"].to_dict(orient="records"), "criteria": res["criteria"], "n": res["n"]}
        Path(args.out).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
        print(res["checks"].to_string(index=False))
        print(f"\npromotion gate: {'PASSED' if res['passed'] else 'NOT PASSED'}")
        return 0 if res["passed"] else 2
    if cmd == "promote":
        ev = json.loads(Path(args.evidence).read_text(encoding="utf-8")) if args.evidence else None
        try:
            R.promote(args.registry, args.id, by=args.by, reason=args.reason, evidence=ev, force=args.force)
        except R.RegistryError as exc:
            print(f"registry promote: {exc}", file=sys.stderr)
            return 2
        print(f"{args.id} is now the champion")
        return 0
    if cmd == "rollback":
        reg = R.rollback(args.registry, by=args.by, reason=args.reason)
        print(f"{reg['champion']} is the champion again")
        return 0
    if cmd == "list":
        try:
            table = R.list_models(args.registry, **{f: getattr(args, f) for f in ML.FILTERS if getattr(args, f)})
        except ML.LabelError as exc:
            print(f"registry list: {exc}", file=sys.stderr)
            return 2
        print(table.to_string(index=False))
        return 0
    if cmd == "label":
        given = [args.method, args.inputs, args.available_at]
        try:
            if any(given) and not all(given):
                raise ML.LabelError("labels need --method, --inputs and --available-at together.")
            labels = {"family": ML.METHODS.get(args.method), "method": args.method, "training": args.training, "inputs": args.inputs,
                      "available_at": args.available_at} if all(given) else None
            R.set_labels(args.registry, args.id, by=args.by, reason=args.reason, track=args.track, labels=labels)
        except (R.RegistryError, ValueError) as exc:
            print(f"registry label: {exc}", file=sys.stderr)
            return 2
        print(f"{args.id} labelled")
        return 0
    if cmd == "fingerprint":
        fp = R.bundle_fingerprint(args.bundle)
        Path(args.out).write_text(json.dumps(fp, indent=1), encoding="utf-8")
        print(f"bundle {fp['manifest_sha256'][:12]}, fitted with XGBoost {fp['fitted_with_xgboost'] or 'not recorded'}, scored here with "
              f"{fp['scored_with_xgboost']}; fingerprint written")
        return 0
    if cmd == "verify-copy":
        from omop_etl.model_bundle import BundleIntegrityError

        try:
            fp = R.verify_copy(args.bundle, args.expect)
        except (R.RegistryError, BundleIntegrityError) as exc:
            print(f"registry verify-copy: {exc}", file=sys.stderr)
            return 1
        print(f"bundle {fp['manifest_sha256'][:12]} verified: {fp['check']}" + ("" if fp["max_abs_diff"] is None else f", max |diff| {fp['max_abs_diff']:.2g}"))
        return 0
    if cmd == "verify":
        rep = R.verify(args.registry)
        print(rep.to_string(index=False))
        return 0 if rep["ok"].all() else 1
    return 1

def main(argv: list[str] | None = None) -> int:
    """Main CLI entrypoint."""
    parser = create_parser()
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        parser.print_help()
        return 0

    args = parser.parse_args(argv)

    if args.command == "build":
        return handle_build(args)
    if args.command == "dqd":
        return handle_dqd(args)
    if args.command == "achilles":
        from omop_etl.achilles import run_achilles

        con = duckdb.connect(args.db)
        try:
            out = run_achilles(con, args.analysis, min_cell_count=args.min_cell_count)
        finally:
            con.close()
        print(strict_dumps(out, indent=2, default=str))
        return 0
    if args.command == "cohort":
        return handle_cohort(args)
    if args.command == "table1":
        return handle_table1(args)
    if args.command == "export":
        return handle_export(args)
    if args.command == "score":
        return handle_score(args)
    if args.command == "evaluate":
        return handle_evaluate(args)
    if args.command == "score-encounter":
        return handle_score_encounter(args)
    if args.command == "monitor":
        return handle_monitor(args)
    if args.command == "score-fhir":
        return handle_score_fhir(args)
    if args.command == "report-drift":
        return handle_report_drift(args)
    if args.command == "unit-check":
        return handle_unit_check(args)
    if args.command == "risk-tiers":
        return handle_risk_tiers(args)
    if args.command == "model-server":
        from omop_etl import model_server as MS

        try:
            MS.serve(args.registry, port=args.port, log=args.log, records=args.records or os.environ.get("OMOP_MODEL_RECORDS") or None)
        except (MS.ModelServerError, OSError) as exc:
            print(f"model-server: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.command == "outreach":
        return handle_outreach(args)
    if args.command == "model-responses":
        return handle_model_responses(args)
    if args.command == "registry":
        return handle_registry(args)
    if args.command == "materialize-vocab":
        return handle_materialize_vocab(args)
    if args.command == "checkpoint":
        from omop_etl.build_omop_cdm import checkpoint_database

        for db in args.db:
            checkpoint_database(db)
            print(f"Checkpointed {db}")
        return 0
    if args.command == "verify-manifest":
        return handle_verify_manifest(args)
    if args.command == "extract":
        return handle_extract(args)
    if args.command == "import-omop":
        return handle_import_omop(args)
    if args.command == "check-source":
        return handle_check_source(args)
    if args.command == "preflight":
        return handle_preflight(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
