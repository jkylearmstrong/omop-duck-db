# From raw PCORnet files to one pooled odds ratio, all in R: ETL, local model, run manifest, pooling at the hub.
e2e_site <- function(dir, site, cells, release) {
  # cells: people by (hypertension, readmitted), c(n00, n01, n10, n11)
  raw <- file.path(dir, paste0("raw", site)); dir.create(raw)
  htn <- rep(c(0, 0, 1, 1), cells); readmit <- rep(c(0, 1, 0, 1), cells); id <- sprintf("s%d_%03d", site, seq_along(htn))
  writeLines(c("PATID,SEX,BIRTH_DATE,RACE,HISPANIC", sprintf("%s,F,1960-01-01,05,N", id)), file.path(raw, "demographic.csv"))
  writeLines(c("ENCOUNTERID,PATID,ENC_TYPE,ADMIT_DATE,DISCHARGE_DATE", sprintf("%s_1,%s,IP,2019-06-01,2019-06-05", id, id),
               sprintf("%s_2,%s,%s,%s,%s", id, id, ifelse(readmit == 1, "IP", "AV"), ifelse(readmit == 1, "2019-06-20", "2019-09-01"),
                       ifelse(readmit == 1, "2019-06-22", "2019-09-01"))), file.path(raw, "encounter.csv"))
  writeLines(c("DIAGNOSISID,PATID,ENCOUNTERID,DX_TYPE,DX,DX_DATE", sprintf("%s_a,%s,%s_1,10,E11.9,2019-06-01", id, id, id),
               sprintf("%s_b,%s,%s_1,10,I10,2019-06-01", id, id, id)[htn == 1]), file.path(raw, "diagnosis.csv"))
  db <- file.path(dir, paste0("site", site, ".duckdb"))
  utils::capture.output(suppressMessages(suppressWarnings({ build_schema(db); etl_pcornet(raw, db_path = db) })))
  con <- DBI::dbConnect(duckdb::duckdb(), db); on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, sprintf("INSERT INTO vocabulary (vocabulary_id, vocabulary_name, vocabulary_version, vocabulary_concept_id) VALUES ('None', 'OMOP Standardized Vocabularies', '%s', 0)", release))
  d <- DBI::dbGetQuery(con, "
    SELECT CAST(EXISTS (SELECT 1 FROM condition_occurrence c WHERE c.person_id = v.person_id AND c.condition_source_value = 'I10') AS INTEGER) AS htn,
           CAST(EXISTS (SELECT 1 FROM visit_occurrence w WHERE w.person_id = v.person_id AND w.visit_concept_id = 9201
                        AND w.visit_start_date > v.visit_end_date AND w.visit_start_date <= v.visit_end_date + INTERVAL 30 DAY) AS INTEGER) AS readmit
    FROM visit_occurrence v WHERE v.visit_concept_id = 9201 AND v.visit_start_date = DATE '2019-06-01'")
  fit <- summary(stats::glm(readmit ~ htn, data = d, family = stats::binomial()))$coefficients["htn", ]
  man <- file.path(dir, paste0("manifest", site, ".json"))
  write_run_manifest(run_manifest("site log odds ratio", con = con, options = list(model = "readmit ~ htn", days = 30L)), man)
  list(estimate = fit[["Estimate"]], std_error = fit[["Std. Error"]], manifest = man, data = d, cells = cells)
}

test_that("raw files at two sites give one pooled odds ratio, checked against the closed form", {
  dir <- withr::local_tempdir()
  s <- list(`Site A` = e2e_site(dir, 1L, c(80, 20, 60, 40), "v5.0 27-FEB-26"), `Site B` = e2e_site(dir, 2L, c(90, 30, 50, 30), "v5.0 27-FEB-26"))
  for (x in s) {  # the ETL and the model keep the planted two-by-two table
    expect_equal(as.vector(t(table(x$data$htn, x$data$readmit))), x$cells)
    expect_equal(x$estimate, log(x$cells[1] * x$cells[4] / (x$cells[2] * x$cells[3])), tolerance = 1e-6)
    expect_equal(x$std_error, sqrt(sum(1 / x$cells)), tolerance = 1e-5)
  }
  b <- vapply(s, `[[`, 0, "estimate"); se <- vapply(s, `[[`, 0, "std_error"); mans <- lapply(s, `[[`, "manifest")
  pool <- function(model, ...) federated_meta_analysis(estimates = b, std_errors = se, sites = names(s), model = model, effect_type = "log_or", ...)

  w <- 1 / se^2; fixed <- sum(w * b) / sum(w)
  res <- pool("fixed", manifests = mans)
  expect_equal(res$pooled_estimate, fixed, tolerance = 1e-9)
  expect_equal(res$pooled_exp_estimate, exp(fixed), tolerance = 1e-9)
  expect_equal(c(res$exp_ci_lower, res$exp_ci_upper), exp(fixed + c(-1, 1) * stats::qnorm(0.975) / sqrt(sum(w))), tolerance = 1e-9)
  expect_length(res$compatibility$differences, 0L)
  # close to one model on everybody's rows with a term for the site
  all <- rbind(cbind(s[[1]]$data, site = 1), cbind(s[[2]]$data, site = 2))
  expect_equal(fixed, unname(stats::coef(stats::glm(readmit ~ htn + factor(site), data = all, family = stats::binomial()))["htn"]), tolerance = 0.02)
  # DerSimonian-Laird
  q <- sum(w * (b - fixed)^2); tau2 <- max(0, (q - 1) / (sum(w) - sum(w^2) / sum(w))); wr <- 1 / (se^2 + tau2)
  expect_equal(pool("random", manifests = mans)$pooled_estimate, sum(wr * b) / sum(wr), tolerance = 1e-9)

  other <- e2e_site(dir, 3L, c(80, 20, 60, 40), "v5.0 30-AUG-25")  # another vocabulary release: no pooling
  expect_error(pool("fixed", manifests = list(`Site A` = mans[[1]], `Site B` = other$manifest)), class = "pooling_compatibility_error")
})
