# Local dsOMOP pilot: the real DataSHIELD server packages on DuckDB CDM files, with DSLite in place of Opal, so no server is needed.
# Every released number is compared with the same number from plain SQL. With no arguments it builds two synthetic sites.
#
#   Rscript scripts/dsomop/local_pilot.R [work_dir] [cdm1.duckdb cdm2.duckdb ...]
#
# dsOMOP opens DuckDB files with WRITE access. Give it copies, never the only copy of a CDM. Vocabulary tables must be inside the file.
# Needs DSI, DSLite, dsBase, resourcer (CRAN) and dsOMOP (GitHub release). Prints checks only: no counts of people, ids or site names.
#
# On Windows, set DSOMOP_STATE_DIR to a path that starts with "/" (dsOMOP refuses drive letters) before starting R.
args <- commandArgs(TRUE)
work <- if (length(args)) args[[1]] else tempfile("dsomop-pilot-"); dir.create(work, showWarnings = FALSE, recursive = TRUE)
suppressPackageStartupMessages({ library(DSI); library(DSLite); library(dsBase); library(dsOMOP) })
if (!"omopduckdb" %in% loadedNamespaces()) suppressMessages(library(omopduckdb))
source(file.path(if (dir.exists("scripts/dsomop")) "scripts/dsomop" else ".", "resource_example.R"))

synthetic_site <- function(path, n) {
  unlink(path); utils::capture.output(build_schema(path))
  con <- DBI::dbConnect(duckdb::duckdb(), path); on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  ex <- function(...) DBI::dbExecute(con, sprintf(...))
  names <- c(`201820` = "Diabetes mellitus", `201826` = "Type 2 diabetes mellitus", `316866` = "Hypertensive disorder")
  for (id in names(names)) {
    ex("INSERT INTO concept VALUES (%s, '%s', 'Condition', 'SNOMED', 'Disorder', 'S', '%s', DATE '1970-01-01', DATE '2099-12-31', NULL)", id, names[[id]], id)
  }
  ex("INSERT INTO concept VALUES (8507, 'MALE', 'Gender', 'Gender', 'Gender', 'S', 'M', DATE '1970-01-01', DATE '2099-12-31', NULL), (8532, 'FEMALE', 'Gender', 'Gender', 'Gender', 'S', 'F', DATE '1970-01-01', DATE '2099-12-31', NULL)")
  ex("INSERT INTO concept_ancestor VALUES (201820, 201820, 0, 0), (201820, 201826, 1, 1), (201826, 201826, 0, 0), (316866, 316866, 0, 0)")
  # ids above 2^53: a double cannot hold them
  ex("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) SELECT r + 9007199254740993, CASE WHEN r %% 2 = 0 THEN 8507 ELSE 8532 END, 1940 + r %% 50, 0, 0 FROM range(%d) t(r)", n)
  ex("INSERT INTO observation_period SELECT row_number() OVER (), person_id, DATE '2015-01-01', DATE '2022-12-31', 32817 FROM person")
  ex("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_type_concept_id) SELECT row_number() OVER (), r + 9007199254740993, c, DATE '2018-01-01' + CAST(r %% 700 AS INTEGER), 32817 FROM range(%d) t(r), (VALUES (201826, 3), (316866, 2)) v(c, k) WHERE r %% k = 0", n)
  path
}
files <- args[-1]
if (!length(files)) files <- c(synthetic_site(file.path(work, "a.duckdb"), 300L), synthetic_site(file.path(work, "b.duckdb"), 450L))
sites <- paste0("site", seq_along(files))

sql <- function(q) lapply(stats::setNames(files, sites), function(f) {  # read before dsOMOP opens the file
  con <- DBI::dbConnect(duckdb::duckdb(), f, read_only = TRUE); on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbGetQuery(con, q)
})
truth <- list(
  person = sql("SELECT COUNT(*) AS n FROM person"),
  condition = sql("SELECT COUNT(*) AS n, COUNT(DISTINCT person_id) AS p FROM condition_occurrence"),
  gender = sql("SELECT CAST(gender_concept_id AS VARCHAR) AS value, COUNT(*) AS n FROM person GROUP BY 1 ORDER BY 1"),
  descendants = sql("SELECT descendant_concept_id AS id FROM concept_ancestor JOIN concept ON concept_id = descendant_concept_id WHERE ancestor_concept_id = 201820 ORDER BY 1"),
  t2d = sql("SELECT COUNT(*) AS n FROM condition_occurrence WHERE condition_concept_id = 201826"))

# dsOMOP keeps its pseudonym key in a file with POSIX permissions; this gives it a throwaway key instead (its documented setting)
options(dsomop.pseudonym_root = paste(format(openssl::rand_bytes(32)), collapse = ""))
config <- DSLite::defaultDSConfiguration(include = c("dsBase", "dsOMOP"))
config$Options[["datashield.seed"]] <- "7231"
login <- DSI::newDSLoginBuilder()
for (i in seq_along(files)) {
  r <- dsomop_duckdb_resource(files[[i]])
  assign(paste0("server_", i), DSLite::newDSLiteServer(resources = list(cdm = resourcer::newResource(name = "cdm", url = r$url, format = r$format)), config = config), envir = globalenv())
  login$append(server = sites[[i]], url = paste0("server_", i), resource = "cdm", driver = "DSLiteDriver")
}
conns <- DSI::datashield.login(login$build(), assign = TRUE, symbol = "cdm")

failed <- 0L
check <- function(label, expr) {
  ok <- tryCatch(isTRUE(expr), error = function(e) {
    message("  ", conditionMessage(e)); print(DSI::datashield.errors()); FALSE
  })
  cat(if (ok) "ok    " else "FAILED", label, "\n"); if (!ok) failed <<- failed + 1L
}
ask <- function(expr) DSI::datashield.aggregate(conns, expr)
all_sites <- function(f) all(vapply(sites, f, logical(1)))
refused <- function(expr) inherits(try(ask(expr), silent = TRUE), "try-error")
encode <- function(x) paste0("B64:", sub("=+$", "", chartr("+/", "-_", gsub("\n", "", jsonlite::base64_enc(charToRaw(as.character(jsonlite::toJSON(x, auto_unbox = TRUE))))))))

check("opens the CDM at every site", { DSI::datashield.assign.expr(conns, "started", quote(omopInitDS("cdm"))); all_sites(function(s) isTRUE(ask(quote(omopPingDS("cdm")))[[s]]$db_alive)) })
p <- tryCatch(ask(quote(omopTableStatsDS("cdm", "person"))), error = function(e) NULL)
check("person count", all_sites(function(s) p[[s]]$persons == truth$person[[s]]$n))
d <- tryCatch(ask(quote(omopTableStatsDS("cdm", "condition_occurrence"))), error = function(e) NULL)
check("condition records and people", all_sites(function(s) d[[s]]$rows == truth$condition[[s]]$n && d[[s]]$persons == truth$condition[[s]]$p))
g <- tryCatch(ask(quote(omopValueCountsDS("cdm", "person", "gender_concept_id"))), error = function(e) NULL)
check("people by sex (exact, or the whole table withheld for a small cell)", all_sites(function(s) {
  t <- truth$gender[[s]]; if (any(t$n < 3)) return(nrow(g[[s]]) == 0L)
  identical(as.numeric(g[[s]]$n[order(g[[s]]$value)]), as.numeric(t$n))
}))
a <- tryCatch(ask(quote(omopGetDescendantsDS("cdm", 201820))), error = function(e) NULL)
check("descendants of diabetes", all_sites(function(s) setequal(as.numeric(a[[s]]$concept_id), as.numeric(truth$descendants[[s]]$id))))
check("refuses source values", refused(quote(omopValueCountsDS("cdm", "person", "person_source_value"))))
check("refuses year of birth", refused(quote(omopNumericQuantilesDS("cdm", "person", "year_of_birth"))))

plan <- list(cohort = NULL, outputs = list(events = list(
  type = "event_level", table = "condition_occurrence", concept_set = list(201826L), columns = list("person_id", "condition_concept_id", "condition_start_date"),
  representation = list(format = "long"), filters = list())), options = list(translate_concepts = FALSE, block_sensitive = TRUE))
plan$cohort <- NULL
check("extracts type 2 diabetes events into each session", {
  DSI::datashield.assign.expr(conns, "status", as.call(list(as.name("omopPlanExecuteDS"), "cdm", encode(plan), encode(list(events = "events")), concept_protocol = 1)))
  all_sites(function(s) "events" %in% DSI::datashield.symbols(conns)[[s]])
})
rows <- tryCatch(ask(quote(dimDS("events"))), error = function(e) NULL)
check("dsBase sees the same number of events in the extracted table", all_sites(function(s) rows[[s]][[1]] == truth$t2d[[s]]$n))
try(DSI::datashield.assign.expr(conns, "closed", quote(omopCleanupDS("cdm", close = TRUE))), silent = TRUE)
DSI::datashield.logout(conns)
cat(sprintf("%d sites, %d checks failed\n", length(files), failed))
quit(status = as.integer(failed > 0L))
