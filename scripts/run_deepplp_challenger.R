# Train OHDSI DeepPatientLevelPrediction (DeepPLP) models on a finished run's pre-cutoff stays and write their probabilities for the
# held-out stays, so scripts/run_challenger.py --external judges them against the champion on exactly the gate's rows (0.45.0).
#
# Input: the private folder written by scripts/export_plp_split.py (split.parquet: identifiers, y, admit_date, split_index = -1 for
# held-out stays or a training fold 1..k, standardised features f0000.. and their *_missing indicators). The frame becomes a plpData
# (one covariate per feature, analysis 999 continuous / 998 missing indicators), PatientLevelPrediction::runPlp() trains with
# createExistingSplitSettings(split_index), so the held-out stays are PLP's test set and the folds are its cross-validation folds.
# Output (row-level, private): <out>/<model>_heldout.parquet with site_anon, visit_occurrence_id, person_id, p; and <out>/<model>_summary.json
# (aggregate: PLP's own test AUROC, seconds, settings).
#
#   Rscript scripts/run_deepplp_challenger.R --split run_D04_private/plp_split --out run_D04_private/deepplp \
#       --models resnet,transformer,mlp,realmlp --device cuda:0 --epochs 30
#   python scripts/run_challenger.py ... --archs --external deepplp_resnet=run_D04_private/deepplp/resnet_heldout.parquet
#
# Needs: PatientLevelPrediction (>= 6.4, createExistingSplitSettings), DeepPatientLevelPrediction (>= 2.4), FeatureExtraction, Andromeda,
# duckdb, jsonlite; Python with torch (>= 2.7 for DeepPLP 2.4) and polars for reticulate (RETICULATE_PYTHON). On the DGX Spark build the dgx image
# with DeepPLP: docker build -f Dockerfile.dgx --build-arg NGC_TAG=25.10-py3 --build-arg WITH_DEEPPLP=true -t omop-duck-db:dgx-deepplp .
# (on CBE: docker build --build-arg WITH_DEEPPLP=true -t omop-duck-db:deepplp .), then run this script in it with the clone mounted.
# Python torch must be imported before duckdb and HADES load their native libraries (see scripts/ohdsi_parity_deepplp.R).
invisible(reticulate::import("torch"))
suppressMessages({library(PatientLevelPrediction); library(DeepPatientLevelPrediction); library(Andromeda)})

args <- commandArgs(trailingOnly = TRUE)
opt <- function(name, default = NULL) {
  i <- match(paste0("--", name), args)
  if (is.na(i)) default else args[[i + 1]]
}
split_dir <- opt("split"); out_dir <- opt("out")
if (is.null(split_dir) || is.null(out_dir)) stop("usage: run_deepplp_challenger.R --split DIR --out DIR [--models resnet,transformer,mlp,realmlp] [--device cuda:0] [--epochs 30] [--batch-size 1024] [--seed 42] [--limit N]")
models <- strsplit(opt("models", "resnet,transformer"), ",")[[1]]
device <- opt("device", "cuda:0"); epochs <- as.integer(opt("epochs", "30")); batch <- as.integer(opt("batch-size", "1024"))
seed <- as.integer(opt("seed", "42")); limit <- as.integer(opt("limit", "0"))
dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)

con <- DBI::dbConnect(duckdb::duckdb())
# Identifiers as text: R reads BIGINT as double, and ids above 2^53 would lose digits and miss the join back (D05).
frame <- DBI::dbGetQuery(con, sprintf("SELECT * REPLACE (CAST(person_id AS VARCHAR) AS person_id, CAST(visit_occurrence_id AS VARCHAR) AS visit_occurrence_id) FROM read_parquet('%s')",
                                      gsub("\\\\", "/", file.path(split_dir, "split.parquet"))))
DBI::dbDisconnect(con, shutdown = TRUE)
if (limit > 0) {  # smoke: a stratified-by-split sample (keeps both sides of the cutoff)
  set.seed(seed)
  frame <- frame[sort(unlist(lapply(split(seq_len(nrow(frame)), frame$split_index < 0), function(ix) ix[sample.int(length(ix), min(length(ix), limit %/% 2))]))), ]
}
n <- nrow(frame)
feat <- grep("^f[0-9]{4}", names(frame), value = TRUE)
cat(sprintf("stays %d (held out %d), feature columns %d, models %s, device %s\n", n, sum(frame$split_index < 0), length(feat),
            paste(models, collapse = ","), device))

# plpData ------------------------------------------------------------------------------------------------------------------------
cohorts <- data.frame(rowId = seq_len(n), subjectId = match(frame$person_id, unique(frame$person_id)), targetId = 1L,
                      cohortStartDate = as.Date(frame$admit_date), daysFromObsStart = 365, daysToCohortEnd = 0, daysToObsEnd = 365,
                      ageYear = 60, gender = 8507)
pos <- which(frame$y == 1)
outcomes <- data.frame(rowId = pos, outcomeId = 2L, daysToEvent = 1)
cov_id <- function(j, missing) (j + 1) * 1000 + if (missing) 998 else 999
parts <- lapply(seq_along(feat), function(k) {
  nm <- feat[[k]]; j <- as.integer(substr(nm, 2, 5)); v <- frame[[nm]]; nz <- which(v != 0)
  data.frame(rowId = nz, covariateId = cov_id(j, grepl("_missing$", nm)), covariateValue = as.numeric(v[nz]))
})
covariates <- do.call(rbind, parts); rm(parts)
cref <- data.frame(covariateId = vapply(feat, function(nm) cov_id(as.integer(substr(nm, 2, 5)), grepl("_missing$", nm)), numeric(1)),
                   covariateName = feat, analysisId = ifelse(grepl("_missing$", feat), 998, 999), conceptId = 0, stringsAsFactors = FALSE)
aref <- data.frame(analysisId = c(999, 998), analysisName = c("StudyFeature", "StudyFeatureMissing"), domainId = "Study",
                   startDay = NA_real_, endDay = 0, isBinary = c("N", "Y"), missingMeansZero = "Y", stringsAsFactors = FALSE)
cd <- Andromeda::andromeda(covariates = covariates, covariateRef = cref, analysisRef = aref)
attr(cd, "metaData") <- list(populationSize = n, cohortIds = 1L)
class(cd) <- methods::getClass("CovariateData", where = asNamespace("FeatureExtraction"))@className
plp <- structure(list(cohorts = cohorts, outcomes = outcomes, covariateData = cd, timeRef = NULL,
                      metaData = list(databaseDetails = list(targetId = 1L, outcomeIds = 2L, cdmDatabaseName = "omopduckdb", cdmDatabaseId = "omopduckdb"),
                                      restrictPlpDataSettings = NULL, covariateSettings = list(source = "omop-duck-db export_plp_split.py"))),
                 class = "plpData")

pop_settings <- createStudyPopulationSettings(riskWindowStart = 1, riskWindowEnd = 30, requireTimeAtRisk = FALSE, firstExposureOnly = FALSE,
                                              washoutPeriod = 0, removeSubjectsWithPriorOutcome = FALSE, includeAllOutcomes = TRUE)
split_settings <- createExistingSplitSettings(splitIds = data.frame(rowId = seq_len(n), index = as.integer(frame$split_index)))

est <- function() setEstimator(learningRate = "auto", weightDecay = 1e-6, batchSize = batch, epochs = epochs, device = device, seed = seed)
make_model <- function(m) switch(m,
  resnet = setDefaultResNet(estimatorSettings = est()),
  transformer = setDefaultTransformer(estimatorSettings = est()),
  mlp = setMultiLayerPerceptron(numLayers = 3L, sizeHidden = 256L, dropout = 0.2, sizeEmbedding = 64L, estimatorSettings = est(),
                                hyperParamSearch = "random", randomSample = 1L, randomSampleSeed = seed),
  realmlp = setRealMLP(numLayers = 3L, sizeHidden = 256L, dropout = 0.15, device = device),  # 2.4.0 takes device, not estimatorSettings (D03c)
  stop("unknown model ", m))

for (m in models) {
  t0 <- Sys.time()
  res <- tryCatch({
    ms <- make_model(m)
    fit <- runPlp(plpData = plp, outcomeId = 2, analysisId = paste0("deepplp_", m), analysisName = m, populationSettings = pop_settings,
                  splitSettings = split_settings, sampleSettings = createSampleSettings(),
                  featureEngineeringSettings = createFeatureEngineeringSettings(),
                  preprocessSettings = createPreprocessSettings(minFraction = 0, normalize = FALSE, removeRedundancy = FALSE),
                  modelSettings = ms, logSettings = createLogSettings(verbosity = "WARN"), executeSettings = createDefaultExecuteSettings(),
                  saveDirectory = file.path(out_dir, paste0("plp_", m)))
    pred <- fit$prediction
    pred <- pred[pred$evaluationType == "Test", c("rowId", "value")]
    ids <- intersect(c("site_anon", "visit_occurrence_id", "person_id"), names(frame))
    outp <- cbind(frame[pred$rowId, ids, drop = FALSE], p = pred$value)
    if (nrow(outp) != sum(frame$split_index < 0)) warning(sprintf("%s: %d test predictions for %d held-out stays", m, nrow(outp), sum(frame$split_index < 0)))
    con <- DBI::dbConnect(duckdb::duckdb()); duckdb::duckdb_register(con, "_p", outp)
    DBI::dbExecute(con, sprintf("COPY _p TO '%s' (FORMAT PARQUET)", gsub("\\\\", "/", file.path(out_dir, paste0(m, "_heldout.parquet")))))
    DBI::dbDisconnect(con, shutdown = TRUE)
    st <- fit$performanceEvaluation$evaluationStatistics
    auc <- as.numeric(st$value[st$evaluation == "Test" & st$metric == "AUROC"])
    list(model = m, ok = TRUE, plp_test_auroc = round(auc, 3), n_test = nrow(outp))
  }, error = function(e) list(model = m, ok = FALSE, error = conditionMessage(e)))
  res$seconds <- round(as.numeric(difftime(Sys.time(), t0, units = "secs")), 1)
  res$deepplp_version <- as.character(utils::packageVersion("DeepPatientLevelPrediction"))
  res$plp_version <- as.character(utils::packageVersion("PatientLevelPrediction"))
  res$settings <- list(epochs = epochs, batch_size = batch, device = device, seed = seed, limit = limit)
  writeLines(jsonlite::toJSON(res, auto_unbox = TRUE, pretty = TRUE), file.path(out_dir, paste0(m, "_summary.json")))
  cat(sprintf("%-12s %s  test AUROC %s  %.0f s\n", m, if (isTRUE(res$ok)) "ok" else paste("FAILED:", res$error),
              if (isTRUE(res$ok)) format(res$plp_test_auroc) else "-", res$seconds))
}
