# The run preflight in R: the values Python is tested against, and the ways a failure could slip through the gate.

pf_today <- as.Date("2021-06-01")

pf_world <- function(env = parent.frame()) {
  root <- tempfile("preflight")
  dir.create(root)
  withr::defer(unlink(root, recursive = TRUE), envir = env)
  sql <- paste(sub("^--.*$", "", readLines(test_path("fixtures", "preflight_site.sql"))), collapse = "\n")
  dbs <- list(`Site A` = file.path(root, "A.duckdb"), `Site B` = file.path(root, "B.duckdb"))
  w <- list(root = root, dbs = dbs)
  for (s in names(dbs)) for (q in strsplit(sql, ";", fixed = TRUE)[[1]]) if (nzchar(trimws(q))) pf_sql(w, s, q)
  blank <- write_preflight_templates(file.path(root, "blank"))
  t <- jsonlite::fromJSON(blank[[1]], simplifyVector = FALSE)
  t$study_window <- list(start = "2018-01-01", end = "2020-04-01")
  t$package_version <- as.character(utils::packageVersion("omopduckdb"))
  t$vocabulary_version <- "v5.0 TEST"
  t$observation_period_cap <- "none"
  t$sites <- list("Site A", "Site B")
  w$terms <- t
  w
}

pf_sql <- function(w, site, sql) {
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = w$dbs[[site]])
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, sql)
}

pf_put <- function(w, name, x) {
  p <- file.path(w$root, paste0(name, ".json"))
  writeLines(jsonlite::toJSON(x, auto_unbox = TRUE, null = "null", digits = NA), p)
  p
}

pf_run <- function(w, change = list(), ...) run_preflight(pf_put(w, "terms", utils::modifyList(w$terms, change)), w$dbs, today = pf_today, ...)

pf_signed <- list(reason = "Looked at and accepted.", person = "A. Tester", date = "2021-05-01")

pf_override <- function(w, r, pairs, change = list()) {
  rows <- lapply(pairs, function(p) c(list(check = p[[1]], site = p[[2]]), utils::modifyList(pf_signed, change)))
  pf_put(w, "overrides", list(format = 1, report_id = r$report_id, overrides = rows))
}

pf_clean <- function(w) for (s in names(w$dbs)) pf_sql(w, s, "UPDATE procedure_occurrence SET procedure_concept_id = 2000000")

pf_get <- function(r, check, site) r$checks[r$checks$check == check & r$checks$site == site, ]

test_that("every check gives the values Python is tested against, and a report survives a file", {
  w <- pf_world()
  r <- pf_run(w)
  want <- utils::read.csv(test_path("fixtures", "preflight_expected.csv"))
  for (s in names(w$dbs)) {
    got <- r$checks[r$checks$site == s, names(want)]
    rownames(got) <- NULL
    expect_equal(got, want)
  }
  back <- read_preflight_report(write_preflight_report(r, file.path(w$root, "r.json")))
  expect_identical(back$report_id, r$report_id)
  expect_false(grepl("Site|80", summary(r)))
  expect_output(print(r), "Checks that block the run: 2")
})

test_that("the gate stops on a failure and overrides cover one check at one site of one report", {
  w <- pf_world()
  r <- pf_run(w)
  e <- expect_error(clear_run(r), class = "preflight_error")
  expect_equal(e$failures$site, c("Site A", "Site B"))
  both <- list(c("unmapped_procedures", "Site A"), c("unmapped_procedures", "Site B"))
  expect_equal(clear_run(r, pf_override(w, r, both), today = pf_today)$n_overrides, 2)
  expect_error(clear_run(r, pf_override(w, r, both[1]), today = pf_today), "unmapped_procedures at Site B", class = "preflight_error")
  for (p in list(list(c("all", "all")), list(c("unmapped_drugs", "Site A")), c(both, both[1]))) {
    expect_error(clear_run(r, pf_override(w, r, p), today = pf_today), "overrides file")
  }
  for (ch in list(list(reason = " "), list(person = ""), list(date = "2021-07-01"), list(date = "soon"))) {
    expect_error(clear_run(r, pf_override(w, r, both, ch), today = pf_today), "overrides file")
  }
  signed <- pf_override(w, r, both)
  pf_sql(w, "Site B", "INSERT INTO person VALUES (9999)")
  expect_error(clear_run(pf_run(w), signed, today = pf_today), "another report")
  pf_clean(w)
  expect_s3_class(clear_run(pf_run(w)), "cleared_run")
})

test_that("a missing or empty table blocks and cannot be overridden", {
  w <- pf_world()
  pf_clean(w)
  pf_sql(w, "Site A", "DELETE FROM measurement")
  pf_sql(w, "Site B", "DROP TABLE concept_ancestor")
  r <- suppressWarnings(pf_run(w))
  expect_equal(pf_get(r, "table_measurement", "Site A")$verdict, "fail")
  expect_equal(pf_get(r, "vocabulary", "Site B")$verdict, "fail")
  for (p in list(c("table_measurement", "Site A"), c("vocabulary", "Site B"))) {
    expect_error(clear_run(r, pf_override(w, r, list(p)), today = pf_today), "cannot be overridden")
  }
})

test_that("a check that cannot run blocks, and an edited or incomplete report is refused", {
  w <- pf_world()
  pf_clean(w)
  r <- pf_run(w)
  bad <- r
  bad$checks <- bad$checks[-1, ]
  expect_error(clear_run(bad), "changed after", class = "preflight_error")
  bad$report_id <- .pf_report_id(bad)
  expect_error(clear_run(bad), "exactly once", class = "preflight_error")
  p <- write_preflight_report(r, file.path(w$root, "r.json"))
  txt <- readLines(p)
  i <- grep("\"unmapped_drugs\"", txt)[[1]]
  txt[i + 2L] <- sub("50", "0", txt[i + 2L])
  writeLines(txt, p)
  expect_error(clear_run(p), "does not follow|changed after")
  pf_sql(w, "Site A", "ALTER TABLE measurement DROP COLUMN unit_source_value")
  expect_error(clear_run(suppressWarnings(pf_run(w))), "hba1c_unit at Site A: not run", class = "preflight_error")
})

test_that("incomplete terms are refused", {
  w <- pf_world()
  for (ch in list(list(vocabulary_version = ""), list(study_window = list(start = "2020-05-01")), list(extra = 1),
                  list(diabetes_drug_rule = "rxnorm_cuis"), list(previous_report = "sha256:x"), list(limits = list(hba1c_unit = list(warn = 0))))) {
    expect_error(pf_run(w, ch), "terms file")
  }
  w$terms$limits$hba1c_unit <- NULL
  expect_error(pf_run(w), "missing hba1c_unit")
})

test_that("every criterion must find someone, and a change since the last report needs a reason", {
  w <- pf_world()
  pf_clean(w)
  first <- pf_run(w)
  p <- write_preflight_report(first, file.path(w$root, "first.json"))
  named <- list(previous_report = first$report_id)
  expect_s3_class(clear_run(pf_run(w, named, previous = p)), "cleared_run")
  pf_sql(w, "Site A", "UPDATE measurement SET value_as_number = 5.5 WHERE person_id = 1")
  second <- pf_run(w, named, previous = p)
  expect_error(clear_run(second), "diabetes_hba1c_change at Site A", class = "preflight_error")
  expect_s3_class(clear_run(second, pf_override(w, second, list(c("diabetes_hba1c_change", "Site A"))), today = pf_today), "cleared_run")
  pf_sql(w, "Site B", "UPDATE drug_exposure SET drug_source_value = '860975'")
  expect_error(clear_run(pf_run(w)), "diabetes_medication at Site B", class = "preflight_error")
})

test_that("a site file explains exact codes and sets a signed limit until its review date", {
  w <- pf_world()
  file <- function(site, codes = list(), limits = list(), review = "2021-12-31") {
    sign <- function(x) lapply(x, function(e) c(e, pf_signed, list(review_by = review)))
    pf_put(w, paste0("file_", substring(site, 6)), list(format = 1, site = site, local_codes = sign(codes), limits = sign(limits)))
  }
  code <- list(list(check = "unmapped_procedures", code = "LOC1"))
  limit <- list(list(check = "unmapped_procedures", share = 0.19))
  r <- pf_run(w, site_files = list(`Site A` = file("Site A", code), `Site B` = file("Site B", limits = limit)))
  expect_equal(unlist(pf_get(r, "unmapped_procedures", "Site A")[c("numerator", "explained")], use.names = FALSE), c(0, 80))
  expect_equal(unlist(pf_get(r, "unmapped_procedures", "Site B")[c("warn", "fail")], use.names = FALSE), c(0.2, 0.24))
  expect_s3_class(clear_run(r), "cleared_run")
  late <- pf_run(w, site_files = list(`Site A` = file("Site A", code, review = "2021-05-31")))
  expect_equal(pf_get(late, "unmapped_procedures", "Site A")$verdict, "fail")
  for (x in c("", "%", "LOC*", "NI")) {
    expect_error(pf_run(w, site_files = list(`Site A` = file("Site A", list(list(check = "unmapped_procedures", code = x))))), "exact code")
  }
  expect_error(pf_run(w, site_files = list(`Site A` = file("Site A", limits = list(list(check = "vocabulary", share = 0.1))))), "share checks")
  expect_error(pf_run(w, site_files = list(`Site A` = file("Site B"))), "another site")
})

test_that("a baseline gives each site its own band", {
  w <- pf_world()
  b <- measure_preflight_baseline(pf_put(w, "terms", w$terms), w$dbs, file.path(w$root, "b.csv"))
  bands <- .pf_bands(b, names(w$dbs), min_rows = 10)
  drugs <- bands[["unmapped_drugs|Site A"]]
  expect_true(drugs[[1]] < 0.125 && 0.125 < drugs[[2]])
  expect_length(.pf_bands(b, names(w$dbs)), 0L)                                  # quarters this small give no band
  expect_error(run_preflight(pf_put(w, "terms", w$terms), w$dbs, baseline = pf_put(w, "x", list(a = 1))), "baseline file")
})

test_that("a pile of period ends passes only when the run caps it", {
  w <- pf_world()
  pf_sql(w, "Site A", "UPDATE observation_period SET observation_period_end_date = DATE '2021-05-01' WHERE person_id <= 300")
  pf_sql(w, "Site A", "UPDATE observation_period SET observation_period_end_date = DATE '2021-04-30' - CAST(person_id % 60 AS INTEGER) WHERE person_id > 300")
  ends <- function(cap) pf_get(pf_run(w, list(observation_period_cap = cap)), "observation_period_ends", "Site A")$verdict
  expect_equal(c(ends("none"), ends("2021-05-02"), ends("2021-05-01"), ends("2020-12-31")), c("fail", "fail", "pass", "pass"))
  r <- pf_run(w, list(observation_period_cap = "2020-12-31"))
  expect_identical(read_preflight_report(write_preflight_report(r, file.path(w$root, "cap.json")))$observation_period_cap, "2020-12-31")
  for (bad in c("", "2020-03-31", "31.12.2020")) expect_error(ends(bad), "observation_period_cap")
})
