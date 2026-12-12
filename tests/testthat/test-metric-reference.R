# Milestone 1 reference tests (validation checklist 1.4): the R AUROC / AUPRC helpers agree with
# scikit-learn (values computed once with sklearn.metrics and pasted here) on tied scores, in any row order.
# model_ablation is covered in test-auprc-ties.R. Mirrors tests/test_metric_reference.py.

ref_cases <- list(
  list(y = c(0, 0, 0, 0, 1, 1, 1, 0, 0, 0, 0, 1, 0, 0, 0, 1, 1, 0, 0, 0, 0, 1),
       p = c(0.4, 0.6, 0.7, 1.0, 0.3, 0.6, 0.7, 0.3, 0.0, 1.0, 0.3, 0.3, 0.9, 0.6, 0.5, 0.8, 0.0, 0.7, 0.4, 0.1, 0.7, 0.9),
       ap = 0.32377534745955794, auc = 0.4714285714285714),
  list(y = c(0, 1, 0, 1, 1, 1, 0, 0, 0, 0, 1, 1),
       p = c(0.1, 0.9, 0.6, 0.4, 0.5, 0.7, 0.3, 0.1, 0.8, 0.7, 0.5, 0.8),
       ap = 0.6972222222222222, auc = 0.6944444444444444),
  list(y = c(1, 1, 0, 0, 1, 0, 1, 0, 1, 0, 1, 0),
       p = c(0.7, 0.5, 0.6, 0.7, 0.1, 0.6, 0.7, 0.4, 0.5, 0.2, 0.7, 1.0),
       ap = 0.5685185185185184, auc = 0.48611111111111116),
  list(y = c(0, 0, 1, 1), p = c(0.5, 0.5, 0.5, 0.5), ap = 0.5, auc = 0.5),
  list(y = c(0, 0, 1, 1), p = c(0.1, 0.4, 0.35, 0.8), ap = 0.8333333333333333, auc = 0.75)
)

test_that("R AUPRC and AUROC helpers match sklearn on tied scores in any row order", {
  set.seed(1)
  for (cs in ref_cases) {
    for (o in list(seq_along(cs$y), rev(seq_along(cs$y)), sample(seq_along(cs$y)))) {
      y <- cs$y[o]
      p <- cs$p[o]
      expect_equal(average_precision(y, p), cs$ap, tolerance = 1e-12)
      expect_equal(.tr_auprc(y, p), cs$ap, tolerance = 1e-12)
      expect_equal(unname(auroc_delong(y, p)["auc"]), cs$auc, tolerance = 1e-12)
      expect_equal(.tr_auroc(y, p), cs$auc, tolerance = 1e-12)
    }
  }
})
