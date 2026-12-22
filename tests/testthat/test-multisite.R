# Several sites whose person ids overlap: scores and Table 1 stay within a site, and survival is a real Cox / Fine-Gray fit
# (mirror of tests/test_multisite.py; the survival values are compared live with survival and cmprsk).

.ms_rows <- function() {
  p <- test_path("..", "fixtures", "survival_three_sites.csv")
  skip_if_not(file.exists(p), "shared fixture not available")
  utils::read.csv(p)
}

.ms_site <- function(sodium, prior_visits, births) {
  db <- tempfile(fileext = ".duckdb")
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  run <- function(...) DBI::dbExecute(con, sprintf(...))
  for (pid in seq_along(births)) {
    run("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) VALUES (%d, %d, %d, 0, 0)",
        pid, if (pid %% 2) 8507L else 8532L, as.integer(births[pid]))
    for (k in 0:prior_visits) {
      day <- if (k == 0) "DATE '2023-06-01'" else sprintf("DATE '2023-01-01' + %d", k * 10L)
      run(paste("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date,",
                "visit_type_concept_id) VALUES (%d, %d, 9201, %s, %s + 3, 32817)"), pid * 100L + as.integer(k), pid, day, day)
    }
    run(paste("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id,",
              "value_as_number, measurement_source_value) VALUES (%d, %d, 3019550, DATE '2023-06-02', 32817, %f, '2951-2')"), pid, pid, sodium)
  }
  run("INSERT INTO cohort SELECT 1, person_id, visit_start_date, visit_end_date FROM visit_occurrence WHERE visit_start_date = DATE '2023-06-01'")
  db
}

test_that("each site scores as it does alone, and a cohort that cannot be split by site is refused", {
  sites <- c("Site A" = .ms_site(140, 0, c(1950, 1960)), "Site B" = .ms_site(125, 3, c(1980, 1990, 2000)))
  fc <- federated_consortium(sites)
  res <- consortium_calculate_scores(fc)
  expect_equal(res$site_summary$n_patients, c(2L, 3L))
  expect_equal(res$site_summary$mean_hospital_score[2], res$site_summary$mean_hospital_score[1] + 3)

  DBI::dbExecute(fc$con, "CREATE TABLE my_cohort AS SELECT subject_id, cohort_start_date, cohort_end_date FROM v_cohort")
  expect_error(consortium_calculate_scores(fc, "my_cohort"), "more than one site")
  DBI::dbExecute(fc$con, "CREATE TABLE labelled AS SELECT *, 'Site Z' AS site FROM my_cohort")
  expect_error(consortium_calculate_scores(fc, "labelled"), "not sites of this consortium")
  DBI::dbExecute(fc$con, "CREATE TABLE one_site AS SELECT * FROM v_cohort WHERE site_anon = 'Site B'")
  one <- summary(consortium_calculate_scores(fc, "one_site"))
  expect_equal(one$n_patients, c(0L, 3L, 3L))
  expect_true(is.na(one$mean_lace_score[1]))
  DBI::dbExecute(fc$con, "CREATE TABLE nobody AS SELECT * FROM v_cohort WHERE false")
  expect_error(consortium_calculate_scores(fc, "nobody"), "no rows at any site")
  expect_equal(consortium_query(fc, "SELECT count(*) AS n FROM person")$n, 5)
  expect_equal(consortium_query(fc, "SELECT count(*) AS n FROM information_schema.tables WHERE table_name = '_one_site_cohort'")$n, 0)
  consortium_close(fc)

  for (s in names(sites)) {
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = sites[[s]])
    alone <- calculate_bedside_scores(con, scores = c("lace", "hospital"))
    DBI::dbDisconnect(con, shutdown = TRUE)
    got <- res$scores[res$scores$site == s, ]
    cols <- c("lace_score", "hospital_score")
    expect_equal(got[order(got$person_id), cols], alone[order(alone$person_id), cols], ignore_attr = TRUE)
  }
})

test_that("Table 1 over sites counts stays and patients and keeps sites apart", {
  fc <- federated_consortium(c("Site A" = .ms_site(140, 0, c(1950, 1960)), "Site B" = .ms_site(125, 3, c(1980, 1990, 2000))))
  on.exit(consortium_close(fc))
  t <- consortium_generate_table1(fc, stratify_by = "site")$table1
  expect_equal(t$Variable[1:2], c("Total Stays", "Distinct Patients"))
  expect_equal(unname(unlist(t[1, 3:5])), c("14 (100.0%)", "2 (14.3%)", "12 (85.7%)"))
  expect_equal(unname(unlist(t[2, 3:5])), c("5", "2", "3"))
  expect_equal(names(t)[4:5], c("Site A (N=2)", "Site B (N=12)"))
  t <- consortium_generate_table1(fc, "cohort", domain = list(labs = list(sodium = "2951-2"), conditions = list(ckd = "N18")), stratify_by = "site")$table1
  expect_equal(t$Variable[1], "Total Patients")
  expect_equal(sub(" .*", "", unlist(t[t$Variable == "sodium" & t$Category == "Mean (SD)", 3:5])), c("131.0", "140.0", "125.0"), ignore_attr = TRUE)
})

test_that("rows give the Cox and Fine-Gray models and curves of survival and cmprsk", {
  d <- .ms_rows()
  r <- consortium_survival_meta_analysis(d, group_col = "group", min_cell_size = 1L)
  est <- r$site_estimates
  expect_equal(est$log_hr, c(0.393263867, 0.6521007928, 0.1726132445), tolerance = 1e-7)
  expect_equal(est$se, c(0.2125696181, 0.2330942733, 0.1858987457), tolerance = 1e-7)
  expect_equal(r$competing_risk_estimates$log_hr, c(0.2532429417, 0.6405076524, 0.1219372872), tolerance = 1e-7)
  expect_equal(c(r$pooled_hr, r$fine_gray_hr), c(1.46, 1.3708), tolerance = 1e-4)
  expect_identical(r$cause_specific_hr, r$pooled_hr)
  skip_if_not_installed("survival")
  Surv <- survival::Surv
  for (s in unique(d$site_id)) {
    f <- survival::coxph(Surv(time, event == 1) ~ group, data = d[d$site_id == s, ])
    expect_equal(c(est$log_hr[est$site_id == s], est$se[est$site_id == s]), c(stats::coef(f)[[1]], sqrt(stats::vcov(f)[1, 1])), tolerance = 1e-6)
    expect_equal(est$ph_p[est$site_id == s], survival::cox.zph(f)$table[1, "p"], tolerance = 1e-6)
  }
  lung <- data.frame(time = survival::lung$time, event = as.integer(survival::lung$status == 2), female = survival::lung$sex - 1)
  f <- survival::coxph(Surv(time, event) ~ female, data = lung)
  got <- consortium_survival_meta_analysis(lung, group_col = "female")$site_estimates
  expect_equal(c(got$log_hr, got$se, got$ph_p), c(stats::coef(f)[[1]], sqrt(stats::vcov(f)[1, 1]), survival::cox.zph(f)$table[1, "p"]),
               tolerance = 1e-6)
  k <- summary(survival::survfit(Surv(time, event == 1) ~ 1, data = d, conf.type = "plain"))
  expect_equal(r$km_table$n_risk, k$n.risk)
  near <- function(x, y) expect_lt(max(abs(x - y)), 5.1e-5)  # printed to 4 decimals
  near(r$km_table$survival_prob, k$surv)
  near(r$km_table$ci_lower, k$lower)
  m <- summary(survival::survfit(Surv(time, factor(event)) ~ 1, data = d))
  near(r$cif_table$cif_event_1, m$pstate[, 2])
  near(r$cif_table$cif_event_2, m$pstate[, 3])
  skip_if_not_installed("cmprsk")
  g <- cmprsk::crr(d$time[d$site_id == "Site A"], d$event[d$site_id == "Site A"], d$group[d$site_id == "Site A"])
  expect_equal(r$competing_risk_estimates$se[1], sqrt(g$var[1, 1]), tolerance = 1e-6)
})

test_that("small cells are merged, and no hazard ratio is invented", {
  d <- .ms_rows()
  full <- consortium_survival_meta_analysis(d, min_cell_size = 1L)
  r <- consortium_survival_meta_analysis(d)
  expect_true(r$small_cell_suppression && !full$small_cell_suppression)
  expect_true(all(r$km_table$n_events >= 11))
  expect_equal(sum(r$km_table$n_events), sum(full$km_table$n_events))
  for (t in c(list(r$cif_table), r$site_cifs)) for (v in c(t$n_events, t$n_competing)) expect_true(v == 0 || v >= 11)
  expect_equal(r$km_table$survival_prob, full$km_table$survival_prob[match(r$km_table$time, full$km_table$time)])
  expect_true(is.na(r$pooled_hr) && is.null(r$fine_gray_hr))
  few <- consortium_survival_meta_analysis(head(d[d$site_id == "Site A", ], 15))
  expect_true(nrow(few$km_table) == 0 && few$small_cell_suppression && is.na(few$site_estimates$n_events))
  blocks <- omopduckdb:::.fs_blocks
  expect_equal(blocks(c(3, 9, 2, 12), rep(0, 4), 11), c(0L, 0L, 1L, 1L))
  expect_equal(blocks(c(12, 12, 0), c(0, 11, 2), 11), c(0L, 1L, 1L))
  expect_equal(blocks(c(12, 12), c(0, 3), 11), c(-1L, -1L))
})

test_that("a site without an estimate is left out, and unusable input is refused", {
  d <- .ms_rows()
  d$event <- as.integer(d$event == 1)
  sites <- split(d, d$site_id)
  want <- consortium_survival_meta_analysis(sites, group_col = "group")$pooled_hr
  one_sided <- data.frame(time = 1:4, event = c(1, 1, 0, 0), group = c(1, 1, 0, 0))
  expect_warning(got <- consortium_survival_meta_analysis(c(sites, list("Site D" = one_sided)), group_col = "group"), "Site D")
  expect_equal(got$pooled_hr, want)
  mixed <- suppressWarnings(  # Site B does not say what it estimated
    consortium_survival_meta_analysis(list("Site A" = sites[[1]], "Site B" = list(log_hr = 0.3, se = 0.1, n_events = 5)), group_col = "group"))
  expect_equal(mixed$site_estimates$site_id, c("Site A", "Site B"))
  expect_true(is.na(mixed$site_estimates$n_events[2]))
  expect_error(consortium_survival_meta_analysis(list(A = list(log_hr = 0.3))), "needs log_hr and se")
  expect_error(consortium_survival_meta_analysis(list(A = transform(d, event = 7)), group_col = "group"), "must hold only")
  expect_error(consortium_survival_meta_analysis(list(A = transform(d, group = 2)), group_col = "group"), "must be 0")
  expect_error(consortium_survival_meta_analysis(list(A = transform(d, time = NA)), group_col = "group"), "missing values")
})

test_that("unlike estimates are not pooled", {
  a <- list(log_hr = 0.3, se = 0.1, model = "cox", outcome = "readmission_30d", term = "treated (1 vs 0)", adjusted_for = "sex, age",
            se_type = "model", ties = "efron")
  with <- function(...) consortium_survival_meta_analysis(list(A = a, B = utils::modifyList(a, list(...))))
  r <- with(adjusted_for = c("age", "sex"), ph_p = 0.01)
  expect_equal(r$site_estimates$adjusted_for, rep("age, sex", 2))
  expect_equal(r$site_estimates$ph_violated, c(NA, TRUE))
  expect_error(with(model = "fine_gray"), "differ in 'model'")
  expect_error(with(outcome = "death"), "differ in 'outcome'")
  expect_error(with(term = "treated (0 vs 1)"), "differ in 'term'")
  expect_error(with(adjusted_for = ""), "differ in 'adjusted_for'")
  expect_error(with(se_type = "robust"), "differ in 'se_type'")
  expect_warning(with(ties = "breslow"), "ties differently")
  expect_warning(with(se_type = NULL), "'se_type' is not given for B")
})

test_that("risk tables sent by the sites give the curve of the rows", {
  d <- .ms_rows()
  tab <- function(x) data.frame(time = 1:40, n_risk = vapply(1:40, function(t) sum(x$time >= t), numeric(1)),
                                n_events = tabulate(x$time[x$event == 1], 40), n_competing = tabulate(x$time[x$event == 2], 40))
  sent <- lapply(split(d, d$site_id), function(x) list(log_hr = 0.1, se = 0.1, km = tab(x), cif = tab(x)))
  a <- consortium_survival_meta_analysis(sent)
  b <- consortium_survival_meta_analysis(d)
  expect_equal(a$km_table, b$km_table)
  expect_equal(a$cif_table, b$cif_table)
})
