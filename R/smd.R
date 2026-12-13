# One convention for standardized mean differences when the pooled within-group SD is 0 (review 2026-12-13, F1).
# A variable constant within each group has a pooled SD of 0; following cobalt::col_w_smd (cobalt 5.1.0) the denominator
# is then the SD of both groups together: n - 1 variance for continuous variables, p(1 - p) of the combined proportion for
# binary ones. Equal constants give 0; different constants give a large SMD, never 0, NA or Inf. Same as omop_etl._smd;
# used by table1.R and parity.R (propensity.R and reconciliation.R apply the same fallback to raw data).

.smd_whole_sample_var <- function(m1, s1, n1, m0, s0, n0) {
  n <- n1 + n0
  if (n <= 1) return(0)
  s1 <- if (is.na(s1)) 0 else s1
  s0 <- if (is.na(s0)) 0 else s0
  max(((n1 - 1) * s1^2 + (n0 - 1) * s0^2 + n1 * n0 / n * (m1 - m0)^2) / (n - 1), 0)
}

.smd_ratio <- function(diff, denom, tol = 1e-12) {
  if (is.na(diff)) return(NA_real_)
  if (abs(diff) <= tol) return(0)
  if (is.na(denom) || !is.finite(denom) || denom <= tol) return(sign(diff) * Inf)
  diff / denom
}

# signed (m1 - m0) / sqrt((s1^2 + s0^2) / 2), whole-sample SD when that is 0
.smd_continuous <- function(m1, s1, n1, m0, s0, n0) {
  s1 <- if (is.na(s1)) 0 else s1
  s0 <- if (is.na(s0)) 0 else s0
  pooled <- sqrt((s1^2 + s0^2) / 2)
  if (pooled <= 1e-12) pooled <- sqrt(.smd_whole_sample_var(m1, s1, n1, m0, s0, n0))
  .smd_ratio(m1 - m0, pooled)
}

# signed (p1 - p0) / sqrt((p1(1-p1) + p0(1-p0)) / 2), sqrt(p(1-p)) of the combined proportion when that is 0
.smd_binary <- function(p1, n1, p0, n0) {
  if (is.na(p1) || is.na(p0)) return(NA_real_)
  d <- sqrt(max((p1 * (1 - p1) + p0 * (1 - p0)) / 2, 0))
  if (d <= 1e-12 && (n1 + n0) > 0) {
    p <- (p1 * n1 + p0 * n0) / (n1 + n0)
    d <- sqrt(max(p * (1 - p), 0))
  }
  .smd_ratio(p1 - p0, d)
}
