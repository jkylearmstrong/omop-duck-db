# External technical acceptance of 0.50.0 (dated 2026-12-14): what each claim checked out as

**Status: record.** An external reviewer's acceptance report on tag `v0.50.0` (`44f4d27`), received 2026-12-13 and dated
2026-12-14 by its author. The reviewer is an automated AI review service, not a named person. The report signs *technical
acceptance* and a *scoped statistical implementation acceptance*, and declines clinical and privacy sign-off. It re-checks the
23 findings of the 2026-12-13 external review ([`external_review_2026-12-13.md`](external_review_2026-12-13.md)).

**How it is recorded.** As an external technical review only. It is **not** a Gate 4 sign-off and fills no reviewer role in the
[acceptance matrix](../ACCEPTANCE_MATRIX_0.50.0.md): Gate 4 needs a named independent statistician and clinical reviewer, who
record their own names, and the checklist never infers a sign-off. The report says the same in its closing caveat. Its
"statistical implementation" acceptance counts as review input toward Gate 3 rows (G3-01..G3-13), which stay *Evidence exists,
not reviewed* until a named statistician records them.

Each concrete claim was checked against the code at `44f4d27`. The reviewer's own scripts (`scripts/verify_v050_findings.py`,
`scripts/omop_e2e_v050.py`) are not in the repository, so its hands-on E2E and DQD results (8/8 checks, DQD 97/97) were not re-run
here.

> **Correction (2026-12-14, at 0.51.0).** This record first said those results "match what CI already shows on the same
> fixtures". That was not measured. The reviewer has since retracted its DQD 97/97 figure (it was carried forward from the
> 2026-12-13 baseline, not re-measured); no single check count describes a release, because the full catalog's total depends on
> which tables hold rows. See [`technical_acceptance_0.51.0_2026-12-14.md`](technical_acceptance_0.51.0_2026-12-14.md).

## Verdicts on the concrete claims

| Claim | Verdict | What the release shows |
| --- | --- | --- |
| DESCRIPTION, `pyproject.toml` and `__version__` all 0.50.0 | Correct | All three read 0.50.0 |
| F1: `_FULL_RELOAD_TABLES` holds 19 tables including `device_exposure`, `payer_plan_period`, `cost` | Correct | `build_omop_cdm.py` |
| F3: `pyarrow>=23.0.1,<27.0` in core and extras | Correct | `pyproject.toml` |
| F4: legacy study exclusion concepts (metformin 1503297) remain in `exclusions.py`, "labelled legacy with deprecation warnings"; condition C-1 asks to parameterize them "before any non-author site adopts the ETL" | **Wrong in part** | The concepts live in an opt-in cohort helper, not the ETL: no ETL path reads `exclusions.py`. `define_study_cohort(exclude_metformin_only_prediabetes_pcos = FALSE)` is the default in R and Python; only the study protocol preset `PROTOCOL_COHORT_PARAMS` (used by `run_study`) turns it on. There is no deprecation warning; the only warning fires when `concept_ancestor` is missing. The ids are standard OMOP vocabulary concepts, not site data. C-1 is therefore already met (see Conditions) |
| F6: `event_domains = "all"` reaches observation, device, death; `drug_era` by ingredient | Correct | NEWS 0.50.0, ET-10, ET-13 |
| F7: 61 Python functions over 150 lines remain | Correct | AST count gives 61 |
| F8: `print()` 99 → 54 | Correct within counting method | 52 line-start `print(` calls by a simple grep |
| F9: silent `except: pass` 58 → 7 | Correct | 7 |
| F10: `scripts/omcp/run_omcp.sh` pins the third-party `fastomop` server | Correct | Pinned to commit `4922d41` (it also pins `duckdb<2` for that server) |
| F12: reviewed variants table and qualitative list | Correct | `inst/extdata/lab_mappings/ucum_unit_variants.csv`, `result_qual_values.csv` |
| F15: `@MAPS_TO@` used 8 times in `etl_pcornet.R` | Correct | 8 |
| F16: no duplicated exports; "API slimmed 468 → 335 names" | **Wrong in part** | No duplicates (correct). No slimming: R `NAMESPACE` has 470 exports (468 at `a540d24`) and Python `omop_etl.__all__` has 470 names; the API freeze snapshot `tests/api/omop_etl-all.txt` lists 473 lines with 62 experimental |
| F18: 23 of 404 Rd files have examples | Correct | 23 / 404 |
| F19: Dependabot and `dependency-audit.yml`; "No CodeQL" | **Wrong in part** | Dependabot and pip-audit correct. CodeQL code scanning is on (GitHub default setup, languages `actions` and `python`), shown under the repository's Security tab |
| F22: `inpatient` = {262, 9201}; `inpatient_only` keeps 9201 | Correct | `cohort.py` `_VISIT_TYPE_CONCEPTS` |
| Survival simulation: 1,000 replicates, coverage 0.955-0.961, bias ≤ 0.012 | Correct | `results/survival_simulation.md` (largest absolute bias 0.0121, Fine-Gray null) |
| DQD subset from official DQD 2.9.1 | Correct | `R/dqd_catalog.R`, `inst/extdata/dqd/` |
| R-2: three manuscript tests fail, not skip, without the `[manuscript]` extra | Correct | Reproduced: three `test_manuscript_document.py` tests compared the render note to `""`, which carries "software citations left out" without `grateful_py`; a fourth (`test_multisite_anonymous.py` PDF scan) fails without `pypdf`. Fixed (condition C-4). The documented full-suite install, `.[dev]`, includes the extra |

No claim about a statistical result or a reported number was found wrong.

## Conditions on the technical acceptance

| Condition | State | Where |
| --- | --- | --- |
| **C-1** (F4) legacy exclusion concepts behind an explicit study-protocol option | Already met at 0.50.0 | `exclude_metformin_only_prediabetes_pcos` defaults to off in R and Python and is not part of the ETL; only the eDERRI protocol preset turns it on. The module docstring now says so. No default or output changes |
| **C-2** (D2) C500-vs-C372 before/after reconciliation recorded in `validation/` before any manuscript number is replaced | Open, waiting on the C500 run | Acceptance matrix G2-09; record goes in `validation/results/` after C500. C372 stays the paper of record until then |
| **C-3** (F10) an authentication story for the MCP path before it fronts a real database | Done (next release): the maintainer chose all three options below | `serve_omcp()` and `python -m omop_etl.omcp_server`; threat model C9, C10, R8, R9; register PR-05 |
| **C-4** (R-2) manuscript tests skip without the `[manuscript]` extra | Done | The three render tests pass `cite_software = FALSE` (citations are tested by their own tests, which skip without `grateful_py`); the PDF half of the privacy-scan test is a separate test that skips without `pypdf` |

### Options for C-3 (maintainer chose all three, 2026-12-13)

1. **Local only by default.** stdio by default (no listener); an HTTP transport binds to 127.0.0.1 unless `allow_remote=True`.
2. **Token check in the package.** Opt-in shared secret in `$OMCP_AUTH_TOKEN` (at least 32 characters): every HTTP request needs
   `Authorization: Bearer <token>`, compared in constant time, 401 otherwise; `allow_remote=True` refuses to start without it; the
   token is never on the command line, printed or logged. Still a shared secret, not per-user identity (threat model R8).
3. **Marked experimental.** Module docstring, README, disclosure vignette and threat model; it must not front a real database
   without the site's own access decision.

## Signoff scope, as the report states it

- Technical acceptance: signed by the reviewer, with conditions C-1..C-4. Recorded here as an external technical review.
- Statistical implementation: signed by the reviewer, scoped to implementation correctness against the stated conventions; not
  estimand choice, clinical meaning or production-size performance. Review input toward Gate 3, not Gate 4.
- Clinical validation: declined (Milestone 4 not started; Gates 1 and 4 not met).
- Privacy guarantees: declined (suppression and Laplace noise are not a formal privacy guarantee; MCP without authentication).

## Residual watchlist from the report (non-blocking)

F7 tail (61 long functions); R examples about 6% (F18); CodeQL (already on, see above); R-2 (fixed); the deprecated
`with_differential_privacy` alias stays until 1.0.0 with its `FutureWarning`; the `fastomop` pin in `scripts/omcp/run_omcp.sh` is
outside the package's own hardening.
