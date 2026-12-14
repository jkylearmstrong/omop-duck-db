# External technical acceptance carry-forward to 0.51.0 (2026-12-14): what each claim checked out as

**Status: record.** An external reviewer's verification of tag `v0.51.0` (`d697198`), dated 2026-12-14, carrying forward its
0.50.0 acceptance ([`technical_acceptance_2026-12-14.md`](technical_acceptance_2026-12-14.md)). The reviewer is an automated AI
review service, not a named person. The report carries *technical acceptance* and the *scoped statistical implementation
acceptance* to 0.51.0, declines clinical and privacy sign-off again, and corrects one number in its own 0.50.0 report (DQD 97/97).

**How it is recorded.** As an external technical review only, as at 0.50.0. It is **not** a Gate 4 sign-off and fills no reviewer
role in the [0.51.0 acceptance matrix](../ACCEPTANCE_MATRIX_0.51.0.md): Gate 4 needs a named independent statistician and
clinical reviewer who record their own names, and the checklist never infers a sign-off. The report says the same in its closing
caveat. Its statistical implementation acceptance is review input toward Gate 3, which stays *Evidence exists, not reviewed*.

Each concrete claim was checked against the code at `d697198`. The reviewer's scripts (`scripts/omop_e2e_v051.py` and its E2E
checks 1-14) are not in the repository, so its hands-on results were not re-run here. CI on `d697198` passed (31 checks green, one
cancelled duplicate run). The DQD numbers were re-checked on the repository's own DQD test fixture (below).

## Verdicts on the concrete claims

| Claim | Verdict | What the release shows |
| --- | --- | --- |
| Tag `v0.51.0` = `d697198` = main tip; 25 commits past `v0.50.0`; 88 files, +4,407 / −158 | Correct | `git rev-list --count v0.50.0..v0.51.0` = 25; `git diff --shortstat` matches |
| "25 commits from six PRs (#191, #193, #196, #198, #200, #201, #202)" | **Wrong in part** | The list has seven merges, and all seven are in the range. PR 197 (the HbA1c null-unit fix) has no merge of its own: it was stacked under PR 198 and arrived with it |
| DESCRIPTION, `pyproject.toml`, `__version__` all 0.51.0 | Correct | All three read 0.51.0 |
| `STORED_RULES`: two rules at 0.51.0, three at 0.50.0 | Correct | `db_build.py`: `dispensing_end_date` and `lab_unit_and_result_concepts` at 0.51.0; `orphan_rows_dropped`, `observation_period_domains`, `drug_era_by_ingredient` at 0.50.0 |
| `pcornet_codes`: `PCORNET_NULL_CODES = {NI, UN, OT}`, `SOP_NO_PAYER_CODES = {99, 9999}` | Correct | Tuples `("NI", "UN", "OT")` and `("99", "9999")` |
| "Run C500 on real data found five defect classes (ET-25…ET-29)" | **Wrong in part** | C500 found one: HbA1c with an `NI` / `UN` / `OT` unit dropped from the diabetes phenotype (fix PR 197, register CO-05). That finding started a code audit of null-code handling in R, Python and SQL, which found the other classes (ET-25..ET-29: lab result words behind a null `RESULT_QUAL`, null unit codes, `CH` procedures, untrimmed demographic and encounter codes, generic disposition and payer); a read-only totals check on site data then sized the decisions in ET-30..ET-33 (unknown sex, implausible days supply, undated deaths, no principal diagnosis). The substance stands: each fix has a regression test that fails on the old code |
| HbA1c `NI` / `UN` unit read as no unit; `OT` only up to 20, flagged for clinical review | Correct | CO-05; `KNOWN_LIMITATIONS.md` ("The `OT` choice needs clinical review") |
| Paper profile: `profile = "ederri"` adds exactly `sex_unknown` and `principal_dx_missing`; old-rule kwargs reproduce C372 / C500; C372 stays the paper of record until C510 is reviewed | Correct | NEWS 0.51.0 summary; ET-30, ET-33 |
| C-1: `exclusions.py` docstring states the study-protocol contract; the opt-in wiring predates 0.51.0 | Correct | Docstring quoted correctly. As recorded at 0.50.0, C-1 was already met there; 0.51.0 adds only the written contract |
| C-3: first-party `omop_etl.omcp_server`, stdio default, loopback unless `allow_remote=True`, refuses without a token of at least 32 characters, `hmac.compare_digest`, `OmcpAuthError`, token never printed or logged, experimental | Correct | `omcp_server.py`: `MIN_TOKEN_LENGTH = 32`, `_check_listen(host, allow_remote, token)`, `compare_digest`, "The server keeps no log" |
| C-3 residual: `scripts/omcp/run_omcp.sh` still pins third-party `fastomop`, framed as a synthetic-data demo | Correct | The script refuses a database without the `cdm_source` synthetic demo stamp |
| C-4: "`pytest.importorskip("grateful_py")` in the manuscript tests" | **Wrong in part** | The outcome is right (the suite has no failures without the extra), the mechanism is not: the three render tests pass `cite_software = FALSE`; `importorskip("grateful_py")` is in the citation tests only, and the PDF half of the privacy scan skips on `importorskip("pypdf")` |
| `migrate_database()` maps qualitative results only from stored `value_source_value`, so a row with a number and a result word keeps 0; a fresh build is exact | Correct | Documented under "Limits" in the `migrate_database()` docstring |
| The build stamp stores no path, count or site name | Correct | `db_build.py` ("Holds no path, count or site name") |
| Live-testing records are blank templates; the null-code check prompt is not in the repository | Correct | `validation/live_testing/README.md` ("nothing here is a result"); LT-11 has no entries. The check prompt is a run file kept outside the repository |
| `dqd_catalog.py` byte-identical between `v0.50.0` and `v0.51.0`, 479 lines | Correct | No diff; 479 lines. `dqd.py` is also unchanged |
| §4: 1,886 checks, 878 passed, 27 failed, 981 not applicable on a fresh ETL database | Not re-run; plausible | The total depends on which tables hold rows: the repository's two-person DQD test fixture gives 1,747 checks (590 passed, 3 failed, 1,154 not applicable) on `d697198`. 1,886 is a property of the reviewer's fixture, not of the release |
| §4 explanation: at `a540d24` `run_dqd` returned a 97-row DataFrame, and by 0.50.0 the DQD "had been rebuilt" as the full catalog | **Wrong in part** | `dqd_catalog.py` (`run_dqd_full`) is byte-identical at `a540d24` too, and `run_dqd` already returned a dict (`Metadata`, `Overview`, `CheckResults`) there. Between `a540d24` and 0.50.0 `run_dqd` was only split into one function per check group, with no output change (review F7). The 97 is most likely the quick `run_dqd` check count on the reviewer's fixture (53 on the repository's fixture). The retraction itself is right: 97/97 was never a full-catalog result |
| §7.1: NEWS.md line 80 reads "without the `` `anuscript]` `` extra" | **Wrong** | Line 80 at the tag and on main reads "without the `[manuscript]` extra (condition C-4)." No garbled bracket anywhere in NEWS.md; nothing to fix. Most likely an artefact of how the reviewer rendered the Markdown |

No claim about a statistical result or a reported number was found wrong.

## The DQD 97/97 retraction

The correction is the reviewer's own (§4 of its report): its 0.50.0 report carried forward "97 checks, 97 passed" from the
2026-12-13 baseline instead of re-measuring. The 0.50.0 record here said those results "match what CI already shows on the same
fixtures"; that sentence was not backed by a measurement either and is corrected in
[`technical_acceptance_2026-12-14.md`](technical_acceptance_2026-12-14.md). What CI shows is that the catalog runs, passes its
structural checks on a clean fixture and fingerprints the database; no single check count describes the release.

## Conditions, as carried to 0.51.0

| Condition | State | Where |
| --- | --- | --- |
| **C-1** legacy exclusion concepts behind an explicit study-protocol option | Closed (met at 0.50.0, contract written at 0.51.0) | `exclusions.py` docstring |
| **C-2** before/after reconciliation recorded before any manuscript number is replaced | Open | Matrix row G2-09. C500 ran and found the HbA1c defect, so it is not the baseline; the comparison of record is C510 against C372 |
| **C-3** MCP access | Closed at 0.51.0 | `omcp_server.py`; threat model C9, C10, R8, R9 |
| **C-4** manuscript tests skip without the extra | Closed at 0.51.0 | See the C-4 row above for the mechanism |

The report's §6 calls C-1, C-3 and C-4 "the two conditions"; it means three.

## Proposed: closing C-2 (observation 2), after the C510 rerun

Not done here; for the maintainer to decide once C510 has been reviewed. A record `validation/results/c510_vs_c372.md` that follows
the live-testing rules (totals across sites, yes/no answers and ranges only; no site names, site letters or per-site counts; run
label, date, package version, commit and vocabulary version stated):

1. Cohort N and readmission rate, C372 and C510, and whether the cohort rows are identical (the C510 prompt stops on any row change).
2. Attribution: the features added (`sex_unknown`, `principal_dx_missing`) and their pooled prevalence; every other feature and
   Table 1 row unchanged, yes/no.
3. Model metrics before and after refit (pooled AUROC, AUPRC, calibration), C372 vs C510.
4. Null-code totals from the read-only check, pooled and rounded as already reported (undated deaths, inpatient stays without a
   principal diagnosis, discharge `OT`, unknown sex, days supply over 365).
5. The C500 HbA1c defect as the first LT-11 entry (found by C500, fixed in PR 197, CO-05), with no counts.

C372 stays the paper of record until the maintainer decides; this record would close C-2, not replace any manuscript number.

## Signoff scope, as the report states it

- Technical acceptance: carried to 0.51.0 by the reviewer. Recorded here as an external technical review.
- Statistical implementation: carried, same scope (implementation against stated conventions, not estimand choice). Review input
  toward Gate 3, not Gate 4.
- Clinical validation: declined (no named clinical reviewer, no mapping specifications, no phenotype review record, no PPV).
- Privacy guarantees: declined (no formal privacy evaluation).

## Watchlist carried by the report (non-blocking)

F7 tail (61 long functions), R examples about 6% (F18), the deprecated `with_differential_privacy` alias. The report lists "CodeQL
absence" again; as recorded at 0.50.0, CodeQL default setup is on (`actions`, `python`).
