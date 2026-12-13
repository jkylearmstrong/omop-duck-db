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

No entries yet.

## Closing LT-11

LT-11 closes when every entry is fixed with a regression test or accepted as a limitation, and the scoring line is written. If the
log is empty when live testing ends, the scoring line instead gives a written account of which LT items actually ran and which
did not (prediction: at least one entry; surprise: none).
