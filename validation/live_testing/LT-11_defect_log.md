# LT-11 defect log: what live testing found that synthetic data could not

**Owner:** Kyle (to confirm). **Deadline for the log:** to be set by the owner; proposed: before any live-testing item is scored
in [`LIVE_TESTING_ACCEPTANCE.md`](../LIVE_TESTING_ACCEPTANCE.md), and closed before the 1.0.0 release decision.

Every defect found while running live-testing items is entered here the day it is found, including defects already fixed. A
defect also gets a GitHub issue with the label `live-found` once the owner files it; the log keeps the entry if no issue is
filed. No site names, site letters or per-site counts: say "at one site" or "at every site".

## Format

| Field | What goes in it |
|---|---|
| ID | LF-01, LF-02, ... in order found; never reused |
| Found | Date and run label (for example C500, C502) |
| Item | The LT item that was running (LT-01..LT-10), or "other" |
| Defect class | Real coding variation, missingness pattern, scale, operational, documentation, other |
| Why synthetic data missed it | One sentence |
| Severity | Critical, high, medium, low (as in the acceptance matrix) |
| Issue | Issue number, or "not filed" |
| Fix | Pull request, or "open" |
| Regression test | `TEST_REGISTER.md` row, or "none yet" |
| Status | Open, fixed, accepted as limitation (with the KNOWN_LIMITATIONS entry) |

## Log

| ID | Found | Item | Defect class | Why synthetic data missed it | Severity | Issue | Fix | Regression test | Status |
|---|---|---|---|---|---|---|---|---|---|
| LF-01 | 2026-12-13, C500 | LT-04 | Real coding variation | Fixtures held real units or blanks; the site extracts write the PCORnet null codes `NI`, `UN` and `OT` as HbA1c unit text, and the new NGSP rule read them as untrusted units and dropped the value | High (moved cohort membership; fewer than 11 patients) | not filed | PR 197 (in 0.51.0); the wider null-code audit followed (PR 198, 200, 201) | CO-05 | Fixed: the C372 cohort came back exactly (0 lost, 0 gained) |
| LF-02 | 2026-12-14, C510 | other | Real coding variation | Fixtures dated the principal diagnosis inside the stay; real data often date it before admission (an ED arrival or a pre-admission order), so `principal_dx_missing` flagged stays that have one | Medium (over-counts a new model feature, not the cohort) | not filed | PR 205 (draft): a principal diagnosis on the index visit counts whatever its date | ET-33 (PR 205) | Open until PR 205 merges and a rerun records the new rate |
| LF-03 | 2026-12-14, C510 | other | Operational | Test databases were package builds or filtered the warning; the real site databases come from another builder, have no build stamp, and `run_study()` counted its own stamp warning as an unexpected data finding, failing one release-gate check | Low (no data or number affected) | not filed | PR 205 (draft): an unstamped database is an expected note | ET-23 (PR 205) | Open until PR 205 merges |

## Closing LT-11

LT-11 closes when every entry is fixed with a regression test or accepted as a limitation, and the scoring line is written. If the
log is empty when live testing ends, the scoring line instead gives a written account of which LT items actually ran and which
did not (prediction: at least one entry; surprise: none).
