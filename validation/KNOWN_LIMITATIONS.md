# Known limitations

**Status: Proposed (skeleton).** What the package does not do, or does only approximately, that a statistical or clinical reviewer
should know. Each entry names where it applies and what would close it. Update this file in the pull request that adds, changes or
removes a limitation.

## Statistical methods

- **CIF confidence intervals are approximate.** With competing events, `estimate_cif()` uses `CIF^2 * sum(d1 / (n (n - d1)))` with
  a plain (Wald) interval. This is not the Aalen or delta-method variance of the Aalen-Johansen estimator, and its coverage has not
  been checked. Point estimates match `survival::survfit`. *Close by:* Milestone 2 (M2c).
- **`fine_gray_estimator()` is not a full Fine-Gray regression.** It takes one score step from beta = 0 with competing-event
  subjects kept in the risk set and no inverse-probability-of-censoring weights. It is not compared with `cmprsk::crr`. Use it as
  a screening statistic, not as a published subdistribution hazard ratio. *Close by:* M2c (compare or rename).
- **Same-time events.** Events of both types and censorings at the same time share one risk set; censored subjects are at risk at
  their censoring time, as in `survfit`. No ordering within a day is applied.
- **Median survival** is the first time with S(t) ≤ 0.5; it is not interpolated, and no interval is given.
- **Federated survival** (`consortium_survival_meta_analysis`) gives 95% intervals only (no `alpha`) and has no reference test.
- **Propensity scores and matching** have no independent-package comparison, overlap or extreme-weight tests yet (M2a, M2b).
- **Calibration and decision curves** have no reference tests yet (M2d).
- **Pooled AUPRC** across sites is an n-weighted mean of site values, not the AUPRC of the pooled data.

## Cohorts and phenotypes

- No phenotype has had independent clinical review or reference-standard validation. Circe parity shows the compiler matches
  CirceR; it does not show that a definition captures the intended patients.

## Privacy (OMCP)

- Small-cell suppression is not differential privacy.
- `with_laplace_noise()` (formerly `with_differential_privacy()`) is the Laplace mechanism only. It keeps no privacy budget
  and does not bound each person's contribution; the caller must do both before calling a release differentially private.
- It does not stop differencing (two allowed queries subtracted) or probing with `HAVING COUNT(*) = k`.
- A mean of a 0/1 indicator (`AVG(CASE WHEN ... THEN 1 ELSE 0 END)`) is not recognised as a share and is returned as it is.
- A share is allowed only in the outermost `SELECT`; queries that compute one in a CTE or subquery are refused rather than checked.
- Results may be individual-level; governance is the site's job (see the disclosure vignette).

## Software

- Coverage floors are overall only (Python 88%, R 82%); critical-module targets are goals, not enforced. There is no mutation testing.
- CI runs the R and Python test suites on Linux and Windows; macOS is checked by hand only.
