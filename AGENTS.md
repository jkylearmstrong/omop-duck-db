# AGENTS.md — Working in `omop-duck-db` (Including Live Multi-Site Data)

Audience: any coding/research agent (and human contributor) working in this repository, especially runs that touch live multi-site healthcare data.

## What this project is

`omop-duck-db` standardizes multi-source healthcare extracts into an analysis-ready OMOP CDM v5.4 database in DuckDB, with data-quality validation, cohort/feature extraction, and multi-site pooling in both R (`omopduckdb`) and Python (`omop_etl` / `omop_duck_db`). It is in live use across a five-site hospital consortium (~225,500 index inpatient stays; ~530,000 qualifying stays).

Reports and docs must compel prospective sites to test the package: a busy site investigator, data lead, or privacy officer should finish page one knowing what was asked, what was found, whether it is safe and worthwhile to try at their site, and exactly what trying it involves.

## Non-negotiable live-data rules

- **Aggregate outputs only in shared channels.** Never emit patient-level rows, real site identifiers, site-to-letter mappings, `--names-file` contents, or cell counts below the disclosure threshold (`1..10` shown as `<11` with complementary subtraction blanking; subgroup results hidden below the gate's minimum events) into tracked repository files, commits, PRs, multi-site deliverables, or cloud LLM chat responses. Authorised single-site internal deliverables (e.g., a site's own DQD report prepared for research-team handoff) must be written directly to gitignored local handoff directories by local scripts—never pasted into chat or committed. When in doubt, suppress and say so.
- **Local-by-default.** Patient-level DuckDBs and source extracts stay behind local/approved firewalls (mounted read-only `:ro` in containers; `--network none` recommended). Package code performs zero outbound network calls, telemetry, or cloud uploads on clinical data.
- **Scope notes on every report.** Cohort definition, `N`, hold-out definition, package version, comparator, and applied disclosure rules must be stated up front—not buried.
- **Prespecify before running.** Primary comparisons, promotion-gate criteria, and falsifiable expectations are written down before results are seen. Everything else is labeled exploratory.
- **Separate evidence classes in writing.** Distinguish what was executed and observed, what was read in code or PR text, and what is suspected. Environment failures (missing system libraries, version floors, sandbox limits) are never reported as package defects.
- **Re-verify against current `HEAD`.** Check `origin/main` and open PRs (`gh pr list --state open`, `git log origin/main -15`) before claiming anything is fixed, present, or missing, to avoid stale claims or duplicate work.
- **Settled decisions stay settled unless the maintainer reopens them:**
  - Charlson Quan ICD lists are the default, with claims worded by definition;
  - Deep models, champion/challenger helpers, and study-pipeline helpers are experimental (`tests/api/experimental.txt`), outside the frozen 1.0.0 stable API;
  - Multi-site pooling stops on unrecorded or mismatched provenance options (`PoolingCompatibilityError`);
  - Read-only query tooling stays non-blocking and restricted to synthetic data for LLM-facing MCP demos.

## Report-writing rules (every report, no exceptions)

- **Decision page first:** *What did we ask? What did we find? What do we do now?* Three to five plain-language bullets before any table.
- **Organize by question, not by method:** Section headline = the question in plain words (*"Can we use this at discharge, before billing codes exist?"*), followed by a one-sentence answer, one figure or compact table, and *"so what / decision."*
- **Verdicts with thresholds:** State the promotion gate, pass/fail status, and operational consequence. Metrics alone are data, not findings.
- **Progressive disclosure:** Headline results visible; full ledgers, raw Run IDs, and tuning detail in appendices or collapsed sections.
- **Naming discipline:** Descriptive names in the report layer (*"discharge-available features,"* not internal shorthand), paired with one glossary/guide table mapping shorthand to meaning (`A0a` / `A0b`). No reader should need project memory to follow the argument.
- **Figures before tables:** Lead each question with one clear plot; exact values live in supporting/appendix tables.
- **Plain-language translation line:** Every artifact gets one plain-language capability summary for readers unfamiliar with OMOP/PCORnet acronyms.
- **State limitations and deployment caveats alongside claims:** Qualify every headline number in the same document (e.g., billing-time DRG codes are not available at real-time hospital discharge).

## Site-adoption rules (compelling other sites)

- **Surface live consortium use:** *"Already running live across five hospitals"* is the strongest trust signal available; surface it in the `README` and report front pages (using approved anonymous consortium framing—never naming individual hospitals publicly). Never let scope disclaimers read as if the package were untested.
- **Answer a prospective site's questions up front:** *How much work and hardware is this? Is it safe for our IRB/CISO? What could go wrong, and who helps if it breaks? What does our site get back?* (And note that sister sites holding an existing PCORnet extract need zero new EHR queries.)
- **Keep a one-page *"What testing involves"* summary current:** Data needed, compute needed, estimated effort, local outputs returned to the site, safety posture (aggregate-only, local-by-default, `<11` disclosure rules), and support path—linked from `README.md` and `vignette("sister_site_guide")`.
- **Zero-PHI synthetic smoke test in minutes:** Worked examples must run out of the box on fabricated fixtures (`tests/fixtures/pcornet_sample`) so any site engineer can verify the pipeline before touching clinical data.

## Package-surface checklist (keep current)

- **`README.Rmd` -> `README.md`:** *"In live consortium use"* + *"Privacy & PHI posture"* in the first minute, capability translation line, badges (CI, R/Python coverage, Codecov, PyPI, r-universe, Docker), *"Try it at your site"* table, zero-PHI smoke test, and full vignette guide index. **Never hand-edit `README.md`**—edit `README.Rmd` and run `Rscript scripts/render_readme.R`.
- **Repo metadata & release docs:** `DESCRIPTION`, `pyproject.toml`, `NEWS.md` (with reasoning, not just diffs), `CONTRIBUTING.md`, `SECURITY.md`, and `_pkgdown.yml`.
- **Architecture & parity documentation:** Keep `vignette("status_and_roadmap")` and `vignette("sister_site_guide")` synchronized with stored-rule migrations (`omop_duck_db_build` stamp) and R/Python parity.

## Repo & CI invariants for agents

- **DuckDB 2.x cursor compatibility (`tests/test_duckdb_compat.py`):** Never call bare `.fetchone()` inside `python/omop_etl/`; always wrap cursors with `omop_etl._duckdb_compat.fetchone(con.execute(...))` so half-read results never block `con.register()` or `con.sql()`.
- **No silent exception handlers (`tests/test_review_2026_12_13.py`):** Never write `except Exception: pass` in `python/omop_etl/`; route library messages through the `omop_etl` logger.
- **Frozen public API (`tests/test_api_freeze.py`):** R `NAMESPACE` and Python `omop_etl.__all__` are locked to `tests/testthat/api/` and `tests/api/`. Intentional export additions/removals require `python scripts/update_api_snapshot.py` and a `NEWS.md` entry.
- **R package build hygiene (`.Rbuildignore`):** Non-R top-level files must be listed in `.Rbuildignore` so `R CMD check` (`r-check` on Ubuntu and Windows) passes with zero warnings/notes.
- **Mandatory deliverable privacy scan:** Every generated report or handoff directory must pass `python scripts/check_run_privacy.py --dir <out_dir> --names-file <names_file>` with **`0 hit(s)`** (and zero `Site [A-Z]` leaks in pooled-only reports) before release.
- **Working discipline:** Reproduce defects by executing code where possible; check vignette code (`python scripts/check_vignette_code.py` and `pytest tests/test_sister_site_guide.py`); respect scope as given and propose out-of-scope work with cost stated first.

## Verified baseline to build on (`main` post-PR #211)

Do not redo this work; extend it:

- **CI & test baseline:** All 22/22 GitHub Actions checks pass (`pytest` 3.10–3.12 on Ubuntu/Windows, `r-check` on Ubuntu/Windows, `python-vs-r`, `paper-duckdb-1x`, `python-only`, `schema-keys-numeric`, `vignette-code`, `docker-build` amd64/arm64, `CodeQL`, `secret-scan`, `codecov`).
- **`DeepReport` redesign (`omop_etl.model_comparison_report`):** Human-readable display names across tables `D1–D13` and figures `F1–F9` (raw `Run ID` in appendix `D1a`), executive progression narrative, plain-English `A0a`/`A0b` Feature & Model Guides, single subtle top `.scope-note`, and plain-English `A2` operational notes.
- **`ChronoSite-Net` (`omop_etl.chronosite_net`):** Pre-cutoff validation recalibration (`recalibrate="platt"` default / `"temperature"` / `"none"`) anchored to training prevalence, optional intra-stay daily token GRU branch, and GPU placement. Platt recalibration lifts 464-feature `ChronoSite-Net` from uncalibrated slope `0.735` (`FAIL`) to **`AUROC 0.721, slope 1.090, O/E 0.912, Gate PASS`**; adding intra-stay tokens lifts discrimination to **`AUROC 0.724`** (`AUPRC 0.239`, 5-seed ensemble slope `1.175`).
- **Disclosure-safe aggregate findings available for citation:**
  - *Discharge-available ablation:* Dropping 13 billing-time DRG/MDC features retains **81.3%** (`+0.013` of `+0.016`) of the AUROC gain (`Champion v3` blend **`0.726`** on `451` discharge-only features vs. `0.729` on `464` features with DRG, **Gate PASS**).
  - *5-site leave-one-site-out transport (`omop_etl.loso_arena`):* Led zero-shot by `FT-Transformer` (`mean AUROC 0.7336`, `worst site 0.7035`), `HistGBM` (`mean 0.7312`, `worst 0.7063`), and `XGBoost` (`mean 0.7300`, `worst 0.7072`).
  - *Subgroup, drift, causal, MEDS & federated benchmarks:* Subgroup calibration + class-conditional Mondrian conformal (`~89.9%` coverage at `alpha = 0.10`), Kitagawa–Oaxaca pre/post-cutoff missingness drift decomposition (`lab_albumin`, `spec_missing`), 5-fold AIPW causal audits attenuating crude BMI/metformin contrasts by `~76–82%`, streaming MEDS pretraining over `529,840` qualifying stays (`181M` events), and 5-site Flower `FedProx` (`AUROC 0.6936`) outperforming `FedAvg` and unregularized centralized MLP.
