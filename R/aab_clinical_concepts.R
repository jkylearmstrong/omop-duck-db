# Labs and conditions the risk scores and small feature helpers look for, in one place. Labs come from the bundled concept sets
# (concept_sets/labs, expanded from the LOINC vocabulary), looked up by code in the connected vocabulary; conditions are a few
# named SNOMED ancestors plus everything below them in concept_ancestor. No other file should type its own list of concept ids:
# test-clinical-concepts.R and tests/test_clinical_concepts.py check the ids kept here, and those of the other built-in lists,
# against their official names. Mirror of python/omop_etl/clinical_concepts.py.

# Condition -> ancestor concept ids, named by their official names. A record counts when it is one of these or a descendant.
.CONDITION_ANCESTORS <- list(
  heart_failure = c("Heart failure" = 316139L),
  hypertension = c("Hypertensive disorder" = 316866L),
  # the vocabulary keeps the complications (what E11.2x-E11.6x map to) outside "Diabetes mellitus"
  diabetes = c("Diabetes mellitus" = 201820L, "Complication due to diabetes mellitus" = 442793L),
  stroke_tia = c("Cerebral infarction" = 443454L, "Cerebral artery occlusion" = 372924L, "Transient cerebral ischemia" = 373503L,
                 "Late effects of cerebrovascular disease" = 434056L),
  vascular_disease = c("Myocardial infarction" = 4329847L, "Peripheral vascular disease" = 321052L),
  malignancy = c("Malignant neoplastic disease" = 443392L)
)
# Below an ancestor, but not counted: diabetes coded in pregnancy (ICD-10 O24, ICD-9 648) is outside the study's ICD rule (249,
# 250, E08-E13). It is excluded by hierarchy; a patient who also has another diabetes diagnosis still counts.
.CONDITION_EXCLUDED <- list(
  diabetes = c("Gestational diabetes mellitus" = 4024659L, "Finding related to pregnancy" = 444094L,
               "Diabetes mellitus during pregnancy, childbirth and the puerperium" = 4058243L)
)
# Common members, always counted; with the ancestors they are the whole list when no concept_ancestor is reachable.
.WITHOUT_ANCESTOR <- list(
  hypertension = c("Essential hypertension" = 320128L),
  diabetes = c("Type 2 diabetes mellitus" = 201826L, "Type 1 diabetes mellitus" = 201254L, "Secondary diabetes mellitus" = 195771L,
               "Peripheral circulatory disorder due to type 2 diabetes mellitus" = 443729L,
               "Disorder of nervous system due to diabetes mellitus" = 443730L,
               "Renal disorder due to type 2 diabetes mellitus" = 443731L, "Disorder due to type 2 diabetes mellitus" = 443732L,
               "Disorder of eye due to type 2 diabetes mellitus" = 443733L,
               "Ketoacidosis due to type 2 diabetes mellitus" = 443734L, "Coma due to diabetes mellitus" = 443735L,
               "Diabetic - good control" = 4016045L)
)
# In the hemoglobin set but in mmol/L; the cut-offs here are in g/dL.
.OTHER_UNIT <- list(hemoglobin = 40762351L)
.MEAN_BP <- list(items = list(
  list(concept = list(CONCEPT_CODE = "8478-0", VOCABULARY_ID = "LOINC", CONCEPT_ID = 3027598L)),  # Mean blood pressure
  list(concept = list(CONCEPT_CODE = "76536-2", VOCABULARY_ID = "LOINC"))))                       # ... by Noninvasive
# Source text c(match, exclude), only for rows without a standard concept.
.LAB_TEXT <- list(
  hemoglobin = c("hemoglobin|haemoglobin|hgb", "a1c|glyc|urine|fetal|free|plasma|mean|mch"),
  sodium = c("sodium", "urine|excretion"),
  platelets = c("platelet", "volume|antibod|function|aggreg"),
  bilirubin_total = c("bilirubin", "direct|indirect|conjugated|urine|neonat"),
  creatinine = c("creatinine", "urine|ratio|clearance"),
  mean_bp = c("mean arterial|mean blood pressure|^map$", "pulmonary")
)

# Concept ids of one lab ("sodium"): looked up by LOINC code in `con`'s vocabulary, else the ids stored in the set.
.lab_ids <- function(name, con = NULL) {
  expr <- if (identical(name, "mean_bp")) .MEAN_BP else load_concept_set(paste0("labs/", name))$expression
  ids <- if (is.null(con)) numeric() else resolve_concept_sets(con, stats::setNames(list(expr), name), warn = FALSE)$concept_id
  if (!length(ids)) ids <- concept_set_ids(expr)
  as.integer(setdiff(ids, .OTHER_UNIT[[name]]))
}

# SQL condition: this measurement row is that lab. The source text decides only when the row has no standard concept.
.lab_predicate <- function(con, name, alias = "m") {
  sql <- paste0(alias, ".measurement_concept_id IN (", paste(.lab_ids(name, con), collapse = ", "), ")")
  txt <- .LAB_TEXT[[name]]
  if (!is.null(txt)) {
    src <- paste0("lower(", alias, ".measurement_source_value)")
    sql <- paste0(sql, " OR (COALESCE(", alias, ".measurement_concept_id, 0) = 0 AND regexp_matches(", src, ", '", txt[[1]],
                  "') AND NOT regexp_matches(", src, ", '", txt[[2]], "'))")
  }
  paste0("(", sql, ")")
}

# SQL condition: `column` is one of the condition's ancestors or below one in the vocabulary hierarchy.
.condition_predicate <- function(con, name, column = "cond.condition_concept_id") {
  .condition_predicate_ref(.comorb_resolve_concept_ancestor(con)$ref, name, column)
}

# The same for a concept_ancestor table already found; NULL leaves the listed ids only.
.condition_predicate_ref <- function(ref, name, column) {
  ids <- function(x) paste(x, collapse = ", ")
  listed <- paste0(column, " IN (", ids(c(.CONDITION_ANCESTORS[[name]], .WITHOUT_ANCESTOR[[name]])), ")")
  if (is.null(ref)) return(listed)
  below <- paste0(column, " IN (SELECT descendant_concept_id FROM ", ref, " WHERE ancestor_concept_id IN (",
                  ids(.CONDITION_ANCESTORS[[name]]), "))")
  if (!is.null(.CONDITION_EXCLUDED[[name]])) {
    below <- paste0("(", below, " AND ", column, " NOT IN (", ids(.CONDITION_EXCLUDED[[name]]), ") AND ", column,
                    " NOT IN (SELECT descendant_concept_id FROM ", ref, " WHERE ancestor_concept_id IN (", ids(.CONDITION_EXCLUDED[[name]]), ")))")
  }
  paste0("(", listed, " OR ", below, ")")
}
