#' Default OMOP CDM concept sets for drug exposure types
#' @name DEFAULT_PRESCRIBED_TYPE_CONCEPT_IDS
#' @aliases DEFAULT_ADMINISTERED_TYPE_CONCEPT_IDS DEFAULT_DISPENSED_TYPE_CONCEPT_IDS
#' @export
DEFAULT_PRESCRIBED_TYPE_CONCEPT_IDS <- c(32838L, 38000177L, 32817L)
#' @rdname DEFAULT_PRESCRIBED_TYPE_CONCEPT_IDS
#' @export
DEFAULT_ADMINISTERED_TYPE_CONCEPT_IDS <- c(38000180L, 32828L)
#' @rdname DEFAULT_PRESCRIBED_TYPE_CONCEPT_IDS
#' @export
DEFAULT_DISPENSED_TYPE_CONCEPT_IDS <- c(38000175L, 32823L)

#' @keywords internal
#' @noRd
.med_q <- function(x) paste0("'", gsub("'", "''", as.character(x), fixed = TRUE), "'")

#' @keywords internal
#' @noRd
.med_first_present <- function(columns, candidates, what, given = NULL) {
  lower <- tolower(columns)
  if (!is.null(given)) {
    if (!tolower(given) %in% lower) stop(sprintf("%s column '%s' not in %s.", what, given, paste(columns, collapse = ", ")))
    return(columns[match(tolower(given), lower)])
  }
  for (cand in candidates) {
    if (cand %in% lower) return(columns[match(cand, lower)])
  }
  stop(sprintf("Could not find a %s column among %s; pass it explicitly.", what, paste(columns, collapse = ", ")))
}

#' @keywords internal
#' @noRd
.med_resolve_table <- function(con, name, vocab_schema = NULL, vocab_db = NULL) {
  candidates <- c()
  if (!is.null(vocab_db) && nzchar(vocab_db) && !is.null(vocab_schema) && nzchar(vocab_schema)) {
    candidates <- c(candidates, paste0(vocab_db, ".", vocab_schema, ".", name))
  }
  if (!is.null(vocab_db) && nzchar(vocab_db)) {
    candidates <- c(candidates, paste0(vocab_db, ".main.", name), paste0(vocab_db, ".", name))
  }
  if (!is.null(vocab_schema) && nzchar(vocab_schema)) {
    candidates <- c(candidates, paste0(vocab_schema, ".", name))
  }
  candidates <- c(candidates, name, paste0("central_vocab.main.", name), paste0("central_vocab.", name))
  candidates <- unique(candidates)
  for (ref in candidates) {
    hit <- tryCatch(nrow(DBI::dbGetQuery(con, paste0("SELECT 1 FROM ", ref, " LIMIT 1"))) >= 0, error = function(e) FALSE)
    if (isTRUE(hit)) return(ref)
  }
  stop(sprintf("Vocabulary table '%s' is not reachable (or empty) on this connection.", name))
}

# Relationships from a drug concept to a concept that may name its ingredients, and from there to an ingredient (retired links
# count: a deprecated drug keeps them). Mirror of omop_etl.medication_classes._nonstandard_drug_targets_sql.
.MED_HOP_RELATIONSHIPS <- c("Tradename of", "Quantified form of", "Consists of", "Has quantified form", "Contains", "Form of")
.MED_INGREDIENT_RELATIONSHIPS <- c("RxNorm has ing", "Has ingredient", "Brand name of", "Tradename of")

#' @keywords internal
#' @noRd
.med_nonstandard_targets_sql <- function(drugs_sql, concept, cr, ds = NULL) {
  hop <- paste(.med_q(.MED_HOP_RELATIONSHIPS), collapse = ", ")
  ing <- paste(.med_q(.MED_INGREDIENT_RELATIONSHIPS), collapse = ", ")
  ds_sql <- if (!is.null(ds)) sprintf("UNION SELECT r.src, d.ingredient_concept_id FROM rel r JOIN %s d ON d.drug_concept_id = r.cid", ds) else ""
  paste0("
    WITH s AS (SELECT DISTINCT x.drug_concept_id AS src FROM (", drugs_sql, ") x
               LEFT JOIN ", concept, " c ON c.concept_id = x.drug_concept_id
               WHERE coalesce(x.drug_concept_id, 0) <> 0
                 AND (c.concept_id IS NULL OR c.standard_concept IS DISTINCT FROM 'S' OR c.invalid_reason IS NOT NULL)),
    rel1 AS (SELECT src, src AS cid FROM s
             UNION SELECT s.src, r.concept_id_2 FROM s JOIN ", cr, " r ON r.concept_id_1 = s.src AND r.relationship_id IN (", hop, ")),
    rel AS (SELECT src, cid FROM rel1
            UNION SELECT r1.src, r.concept_id_2 FROM rel1 r1 JOIN ", cr, " r ON r.concept_id_1 = r1.cid AND r.relationship_id IN (", hop, ")),
    cand AS (SELECT r.src, x.concept_id_2 AS tgt FROM rel r JOIN ", cr, " x ON x.concept_id_1 = r.cid AND x.relationship_id IN (", ing, ")
             ", ds_sql, "
             UNION SELECT s.src, t.concept_id FROM s JOIN ", concept, " c ON c.concept_id = s.src AND c.concept_class_id = 'Ingredient'
                   JOIN ", concept, " t ON lower(t.concept_name) = lower(c.concept_name) AND t.concept_id <> c.concept_id),
    ingr AS (SELECT DISTINCT cand.src, t.concept_id AS tgt FROM cand
             JOIN ", concept, " t ON t.concept_id = cand.tgt AND t.concept_class_id = 'Ingredient'
              AND t.vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND t.standard_concept = 'S' AND t.invalid_reason IS NULL),
    hops AS (SELECT DISTINCT r.src, t.concept_id AS tgt FROM rel r
             JOIN ", concept, " t ON t.concept_id = r.cid AND r.cid <> r.src AND t.vocabulary_id IN ('RxNorm', 'RxNorm Extension')
              AND t.standard_concept = 'S' AND t.invalid_reason IS NULL),
    maps AS (SELECT DISTINCT s.src, r.concept_id_2 AS tgt FROM s
             JOIN ", cr, " r ON r.concept_id_1 = s.src AND r.relationship_id = 'Maps to' AND r.invalid_reason IS NULL
             JOIN ", concept, " t ON t.concept_id = r.concept_id_2 AND t.standard_concept = 'S' AND t.invalid_reason IS NULL)
    SELECT src AS drug_concept_id, tgt AS target_concept_id,
           count(*) FILTER (WHERE kind = 'ingredient') OVER (PARTITION BY src) AS n_targets FROM (
      SELECT src, tgt, 'ingredient' AS kind FROM ingr UNION SELECT src, tgt, 'drug' FROM hops UNION SELECT src, tgt, 'drug' FROM maps)")
}

#' Combination Product Disaggregation Audit
#'
#' Audits medication exposures for a specific OMOP class concept to determine the proportion
#' of patients receiving plain single-ingredient formulations vs fixed-dose combination products.
#'
#' @param con Active DuckDB connection.
#' @param class_concept_id Concept ID(s) of interest (e.g. RxNorm ingredient ID or ATC class concept ID).
#' @param cohort_table Optional cohort table name to restrict exposures to.
#' @param vocab_schema Optional schema containing vocabulary tables.
#' @param vocab_db Optional attached database containing vocabulary tables.
#' @return A named list of audit counts and shares.
#' @export
audit_combination_products <- function(con, class_concept_id, cohort_table = NULL, vocab_schema = NULL, vocab_db = NULL) {
  anc_tbl <- .med_resolve_table(con, "concept_ancestor", vocab_schema = vocab_schema, vocab_db = vocab_db)
  concept_tbl <- .med_resolve_table(con, "concept", vocab_schema = vocab_schema, vocab_db = vocab_db)

  ids <- as.integer(class_concept_id)
  ids_str <- paste(ids, collapse = ", ")

  cohort_join <- if (!is.null(cohort_table) && nzchar(cohort_table)) {
    sprintf("JOIN %s coh ON coh.person_id = de.person_id", cohort_table)
  } else {
    ""
  }

  summary_sql <- sprintf("
    WITH target_descendants AS (
        SELECT DISTINCT ca.descendant_concept_id AS drug_concept_id
        FROM %s ca
        WHERE ca.ancestor_concept_id IN (%s)
    ),
    ingredient_counts AS (
        SELECT td.drug_concept_id, count(DISTINCT ca2.ancestor_concept_id) AS n_ing
        FROM target_descendants td
        JOIN %s ca2 ON ca2.descendant_concept_id = td.drug_concept_id
        JOIN %s c ON c.concept_id = ca2.ancestor_concept_id
        WHERE c.concept_class_id = 'Ingredient'
        GROUP BY td.drug_concept_id
    ),
    classified_drugs AS (
        SELECT
            td.drug_concept_id,
            CASE WHEN COALESCE(ic.n_ing, 1) > 1 THEN 1 ELSE 0 END AS is_combination
        FROM target_descendants td
        LEFT JOIN ingredient_counts ic ON ic.drug_concept_id = td.drug_concept_id
    ),
    patient_flags AS (
        SELECT
            de.person_id,
            MAX(cd.is_combination) AS has_combo,
            MAX(CASE WHEN cd.is_combination = 0 THEN 1 ELSE 0 END) AS has_plain,
            SUM(cd.is_combination) AS combo_exp,
            SUM(CASE WHEN cd.is_combination = 0 THEN 1 ELSE 0 END) AS plain_exp
        FROM drug_exposure de
        JOIN classified_drugs cd ON cd.drug_concept_id = de.drug_concept_id
        %s
        GROUP BY de.person_id
    )
    SELECT
        COUNT(DISTINCT person_id) AS total_patients,
        COUNT(CASE WHEN has_plain = 1 AND has_combo = 0 THEN 1 END) AS plain_only_patients,
        COUNT(CASE WHEN has_combo = 1 AND has_plain = 0 THEN 1 END) AS combination_only_patients,
        COUNT(CASE WHEN has_plain = 1 AND has_combo = 1 THEN 1 END) AS overlapping_patients,
        COALESCE(SUM(plain_exp), 0) AS plain_only_exposures,
        COALESCE(SUM(combo_exp), 0) AS combination_only_exposures,
        COALESCE(SUM(plain_exp + combo_exp), 0) AS total_exposures
    FROM patient_flags;
  ", anc_tbl, ids_str, anc_tbl, concept_tbl, cohort_join)

  res <- DBI::dbGetQuery(con, summary_sql)
  tot_pts <- as.integer(res$total_patients[1] %||% 0)
  plain_pts <- as.integer(res$plain_only_patients[1] %||% 0)
  combo_pts <- as.integer(res$combination_only_patients[1] %||% 0)
  overlap_pts <- as.integer(res$overlapping_patients[1] %||% 0)
  plain_exp <- as.integer(res$plain_only_exposures[1] %||% 0)
  combo_exp <- as.integer(res$combination_only_exposures[1] %||% 0)
  tot_exp <- as.integer(res$total_exposures[1] %||% 0)

  combo_share <- if (tot_pts > 0) round((combo_pts + overlap_pts) / tot_pts, 4) else 0.0

  list(
    class_concept_ids = ids,
    total_patients = tot_pts,
    plain_only_patients = plain_pts,
    combination_only_patients = combo_pts,
    overlapping_patients = overlap_pts,
    plain_only_exposures = plain_exp,
    combination_only_exposures = combo_exp,
    total_exposures = tot_exp,
    combination_share_patients = combo_share,
    plain_only_share = if (tot_pts > 0) round(plain_pts / tot_pts, 4) else 0.0,
    overlapping_share = if (tot_pts > 0) round(overlap_pts / tot_pts, 4) else 0.0
  )
}

#' @keywords internal
#' @noRd
.med_normalize_specs <- function(medication_specs) {
  if (length(medication_specs) == 0) stop("medication_specs must define at least one drug class.")
  known <- c("ancestor_concept_ids", "atc_codes", "rxnorm_ingredient_ids", "source_values")
  out <- list()
  for (cls in names(medication_specs)) {
    spec <- medication_specs[[cls]]
    if (is.list(spec)) {
      extra <- setdiff(names(spec), known)
      if (length(extra)) stop(sprintf("Unknown keys %s in spec for '%s'; expected %s.", paste(extra, collapse = ", "), cls, paste(known, collapse = ", ")))
      out[[cls]] <- stats::setNames(lapply(known, function(k) spec[[k]] %||% vector("list", 0)), known)
      out[[cls]] <- lapply(out[[cls]], unlist)
    } else {
      out[[cls]] <- list(ancestor_concept_ids = spec, atc_codes = NULL, rxnorm_ingredient_ids = NULL, source_values = NULL)
    }
  }
  out
}

#' @keywords internal
#' @noRd
.med_load_crosswalk <- function(con, crosswalk) {
  empty <- data.frame(source_value = character(0), drug_class = character(0), stringsAsFactors = FALSE)
  if (is.null(crosswalk)) return(empty)
  df <- if (is.data.frame(crosswalk)) {
    crosswalk
  } else if (grepl("\\.(csv|tsv|txt|csv\\.gz)$", crosswalk, ignore.case = TRUE) || file.exists(crosswalk)) {
    DBI::dbGetQuery(con, paste0("SELECT * FROM ", read_csv_sql(crosswalk, all_varchar = TRUE)))
  } else {
    DBI::dbGetQuery(con, paste0("SELECT * FROM ", crosswalk))
  }
  src <- .med_first_present(names(df), c("source_value", "source_code", "source", "code", "cui", "ndc"), "crosswalk source-value")
  cls <- .med_first_present(names(df), c("drug_class", "medication_class", "class", "class_name"), "crosswalk drug-class")
  out <- data.frame(source_value = toupper(trimws(as.character(df[[src]]))),
                    drug_class = trimws(as.character(df[[cls]])), stringsAsFactors = FALSE)
  out <- out[nzchar(out$source_value) & out$source_value != "NA", , drop = FALSE]
  unique(out)
}

# ---- extract_medication_classes(), step by step (review F7: the function was one 385-line block). Each helper keeps the
# queries, messages and order of the code it replaced. `st` is an environment holding the temporary tables to drop (the
# caller's on.exit() reads it, so a table a helper creates is dropped even when the helper fails) and the flags.

# Reads the cohort rows (row id, person, index date, stay end when a window needs it, site).
.med_cohort_base <- function(db_con, cohort_table, person_col, index_date_col, site_col, cohort_definition_id, window,
                             offset_anchor, anchor, end_date_col) {
  cols <- DBI::dbGetQuery(db_con, paste0("DESCRIBE SELECT * FROM ", cohort_table))$column_name
  pcol <- .med_first_present(cols, c("subject_id", "person_id"), "person", person_col)
  icol <- .med_first_present(cols, c("cohort_start_date", "index_date"), "index date", index_date_col)
  scol <- NULL
  if (!is.null(site_col) || any(c("site_anon", "site_id", "site") %in% tolower(cols))) {
    scol <- .med_first_present(cols, c("site_anon", "site_id", "site"), "site", site_col)
  }
  where <- ""
  if (!is.null(cohort_definition_id)) {
    .med_first_present(cols, "cohort_definition_id", "cohort_definition_id")
    where <- sprintf("WHERE cohort_definition_id = %d", as.integer(cohort_definition_id))
  }

  oa <- tolower(if (!is.null(anchor)) anchor else if (!is.null(offset_anchor) && length(offset_anchor) == 1) offset_anchor else "visit_start_date")
  use_end_anchor <- oa %in% c("visit_end_date", "end", "discharge", "cohort_end_date")

  ecol <- NULL
  if (use_end_anchor || (!is.null(window) && window %in% c("inpatient", "discharge"))) {
    ecol <- .med_first_present(cols, c("cohort_end_date", "visit_end_date", "discharge_date", "end_date"),
                               "stay end date", end_date_col)
  }
  end_sel <- if (!is.null(ecol)) sprintf(', CAST("%s" AS DATE) AS end_date', ecol) else ""
  site_sel <- if (!is.null(scol)) sprintf(', "%s" AS site', scol) else ""
  base <- DBI::dbGetQuery(db_con, sprintf(
    'SELECT ROW_NUMBER() OVER () AS row_id, "%s" AS person_id, CAST("%s" AS DATE) AS index_date%s%s FROM %s %s',
    pcol, icol, end_sel, site_sel, cohort_table, where))
  result <- base[, setdiff(names(base), c("row_id", "end_date")), drop = FALSE]
  list(base = base, result = result, has_end = !is.null(ecol), use_end_anchor = use_end_anchor)
}

# SQL bounds on the exposure start date for the window (lo may be empty: unbounded lookback).
.med_window_bounds <- function(window, lookback_days, lookahead_days, use_end_anchor) {
  ref_date <- if (use_end_anchor) "v.end_date" else "v.index_date"
  d <- "de.drug_exposure_start_date"
  if (identical(window, "pre_admission")) {
    lb <- if (is.null(lookback_days)) 365L else as.integer(lookback_days)
    list(lo = sprintf("AND %s >= v.index_date - %d", d, lb), hi = sprintf("AND %s <= v.index_date - 1", d))
  } else if (identical(window, "inpatient")) {
    list(lo = sprintf("AND %s >= v.index_date", d), hi = sprintf("AND %s <= v.end_date", d))
  } else if (identical(window, "discharge")) {
    list(lo = sprintf("AND %s >= v.end_date", d), hi = sprintf("AND %s <= v.end_date", d))
  } else {
    list(lo = if (is.null(lookback_days)) "" else sprintf("AND %s >= %s - %d", d, ref_date, as.integer(lookback_days)),
         hi = sprintf("AND %s <= %s + %d", d, ref_date, as.integer(lookahead_days)))
  }
}

# "AND <column> IN (...)" for a non-empty id vector, else "".
.med_in_clause <- function(column, ids) {
  if (is.null(ids) || length(ids) == 0) return("")
  sprintf("AND %s IN (%s)", column, paste(as.integer(ids), collapse = ", "))
}

# (class, ancestor concept id) rows of the specs, ATC codes resolved through concept.
.med_ancestor_rows <- function(db_con, specs, concept, on_unresolved) {
  rows <- list()
  for (cls in names(specs)) {
    spec <- specs[[cls]]
    ids <- as.integer(c(spec$ancestor_concept_ids, spec$rxnorm_ingredient_ids))
    if (length(spec$atc_codes)) {
      codes <- paste(.med_q(spec$atc_codes), collapse = ", ")
      found_atc <- DBI::dbGetQuery(db_con, sprintf(
        "SELECT concept_id FROM %s WHERE vocabulary_id LIKE 'ATC%%' AND concept_code IN (%s)", concept, codes))$concept_id
      ids <- c(ids, found_atc)
      if (length(found_atc) == 0 && on_unresolved %in% c("raise", "warn")) {
        msg <- sprintf("Medication class '%s' ATC codes %s resolved to no concept in vocabulary.", cls, paste(spec$atc_codes, collapse = ", "))
        if (on_unresolved == "raise") stop(msg) else warning(msg)
      }
    }
    if (length(ids)) {
      rows[[length(rows) + 1L]] <- data.frame(drug_class = cls, ancestor_concept_id = sort(unique(as.integer(ids))),
                                              stringsAsFactors = FALSE)
    } else if (length(spec$atc_codes) == 0 && on_unresolved %in% c("raise", "warn")) {
      msg <- sprintf("Medication class '%s' has no ancestor concepts or ATC codes.", cls)
      if (on_unresolved == "raise") stop(msg) else warning(msg)
    }
  }
  if (length(rows)) do.call(rbind, rows) else data.frame(drug_class = character(0), ancestor_concept_id = integer(0))
}

# SQL conditions on ca.descendant_concept_id (and concept c) for the dose forms to leave out.
.med_dose_form_exclusions <- function(cr_tbl, concept, exclude_dose_form_concept_ids, exclude_forms) {
  ex_cond_parts <- character(0)
  if (!is.null(exclude_dose_form_concept_ids) && length(exclude_dose_form_concept_ids) > 0) {
    df_ids <- paste(as.integer(exclude_dose_form_concept_ids), collapse = ", ")
    ex_cond_parts <- c(ex_cond_parts, sprintf("(
        ca.descendant_concept_id IN (
          SELECT cr_sub.concept_id_1
          FROM %s cr_sub
          WHERE cr_sub.relationship_id = 'RxNorm has dose form'
            AND cr_sub.concept_id_2 IN (%s)
        )
        OR ca.descendant_concept_id IN (%s)
      )", cr_tbl, df_ids, df_ids))
  }
  if (!is.null(exclude_forms) && length(exclude_forms) > 0) {
    ex_form_strings <- tolower(exclude_forms[!grepl("^[0-9]+$", as.character(exclude_forms))])
    ex_form_ids <- as.integer(exclude_forms[grepl("^[0-9]+$", as.character(exclude_forms))])
    if (length(ex_form_ids) > 0) {
      df_ids <- paste(ex_form_ids, collapse = ", ")
      ex_cond_parts <- c(ex_cond_parts, sprintf("(
          ca.descendant_concept_id IN (
            SELECT cr_sub.concept_id_1
            FROM %s cr_sub
            WHERE cr_sub.relationship_id = 'RxNorm has dose form'
              AND cr_sub.concept_id_2 IN (%s)
          )
          OR ca.descendant_concept_id IN (%s)
        )", cr_tbl, df_ids, df_ids))
    }
    if (length(ex_form_strings) > 0) {
      c_matches <- paste(sprintf("LOWER(c.concept_name) LIKE '%%%s%%'", ex_form_strings), collapse = " OR ")
      df_matches <- paste(sprintf("LOWER(df_c.concept_name) LIKE '%%%s%%'", ex_form_strings), collapse = " OR ")
      ex_cond_parts <- c(ex_cond_parts, sprintf("(
          (%s)
          OR ca.descendant_concept_id IN (
            SELECT cr_sub.concept_id_1
            FROM %s cr_sub
            JOIN %s df_c ON df_c.concept_id = cr_sub.concept_id_2
            WHERE cr_sub.relationship_id = 'RxNorm has dose form'
              AND (%s)
          )
        )", c_matches, cr_tbl, concept, df_matches))
    }
  }
  ex_cond_parts
}

# _med_class_concepts: every descendant concept of each class (with is_combination when asked), dose forms left out.
.med_class_concepts <- function(db_con, anc, concept, ex_cond_parts, filter_combo) {
  exclude_clause <- ""
  if (length(ex_cond_parts) > 0) {
    combined_ex <- paste(ex_cond_parts, collapse = " OR ")
    exclude_clause <- sprintf("JOIN %s c ON c.concept_id = ca.descendant_concept_id WHERE NOT (%s)", concept, combined_ex)
  }

  combo_sel <- ""
  combo_join <- ""
  if (filter_combo) {
    combo_join <- sprintf("
        LEFT JOIN (
          SELECT ca_ing.descendant_concept_id, count(DISTINCT ca_ing.ancestor_concept_id) AS n_ing
          FROM %s ca_ing
          JOIN %s c_ing ON c_ing.concept_id = ca_ing.ancestor_concept_id
          WHERE c_ing.concept_class_id = 'Ingredient'
          GROUP BY ca_ing.descendant_concept_id
        ) ic ON ic.descendant_concept_id = ca.descendant_concept_id
      ", anc, concept)
    combo_sel <- ", CASE WHEN COALESCE(ic.n_ing, 1) > 1 THEN 1 ELSE 0 END AS is_combination"
  }

  DBI::dbExecute(db_con, sprintf(
    paste0("CREATE OR REPLACE TEMPORARY TABLE _med_class_concepts AS ",
           "SELECT DISTINCT a.drug_class, ca.descendant_concept_id AS concept_id%s FROM _med_anc a ",
           "JOIN %s ca ON ca.ancestor_concept_id = a.ancestor_concept_id ",
           "%s %s"), combo_sel, anc, combo_join, exclude_clause))
}

# Non-standard drug concepts (no concept_ancestor rows) credit the classes of their ingredients (issue 106).
# Returns the hits with these added; sets st$combination_flags.
.med_combination_hits <- function(db_con, st, hits, v_schema, vocab_db, concept, cr_tbl, ex_cond_parts, filter_combo, type_sel, bounds_sql) {
  ds_tbl <- tryCatch(.med_resolve_table(db_con, "drug_strength", vocab_schema = v_schema, vocab_db = vocab_db), error = function(e) NULL)
  cr_ok <- tryCatch({ DBI::dbGetQuery(db_con, paste0("SELECT 1 FROM ", cr_tbl, " LIMIT 0")); TRUE }, error = function(e) FALSE)
  concept_cols <- tolower(names(DBI::dbGetQuery(db_con, paste0("SELECT * FROM ", concept, " LIMIT 0"))))
  cr_ok <- cr_ok && all(c("standard_concept", "invalid_reason", "vocabulary_id") %in% concept_cols)
  if (!cr_ok) return(hits)
  drugs <- "SELECT DISTINCT de.drug_concept_id FROM drug_exposure de WHERE de.person_id IN (SELECT person_id FROM _med_cohort)"
  DBI::dbExecute(db_con, paste0("CREATE OR REPLACE TEMPORARY TABLE _med_drug_targets AS ",
                                .med_nonstandard_targets_sql(drugs, concept, cr_tbl, ds_tbl)))
  st$tmp <- c(st$tmp, "_med_drug_targets")
  if (length(ex_cond_parts) > 0) {  # the dose-form exclusions apply to the exposure's own concept too
    DBI::dbExecute(db_con, sprintf(paste0(
      "DELETE FROM _med_drug_targets WHERE drug_concept_id IN (SELECT ca.descendant_concept_id FROM ",
      "(SELECT DISTINCT drug_concept_id AS descendant_concept_id FROM _med_drug_targets) ca ",
      "JOIN %s c ON c.concept_id = ca.descendant_concept_id WHERE (%s))"), concept, paste(ex_cond_parts, collapse = " OR ")))
  }
  combo2 <- if (filter_combo) ", GREATEST(m.is_combination, CASE WHEN t.n_targets > 1 THEN 1 ELSE 0 END) AS is_combination" else ""
  extra <- DBI::dbGetQuery(db_con, paste0(
    "SELECT DISTINCT v.row_id, m.drug_class", combo2, type_sel, " FROM _med_cohort v ",
    "JOIN drug_exposure de ON de.person_id = v.person_id ",
    "JOIN _med_drug_targets t ON t.drug_concept_id = de.drug_concept_id ",
    "JOIN _med_class_concepts m ON m.concept_id = t.target_concept_id ",
    "WHERE TRUE ", bounds_sql))
  if (nrow(extra)) {
    st$combination_flags <- length(setdiff(paste(extra$row_id, extra$drug_class), paste(hits$row_id, hits$drug_class)))
    hits <- unique(rbind(hits, extra[, names(hits), drop = FALSE]))
  }
  hits
}

# Rows per "<class>_type_<id>" key, for by_type.
.med_type_flags <- function(hits) {
  non_na_hits <- hits[!is.na(hits$drug_type_concept_id), , drop = FALSE]
  if (nrow(non_na_hits) == 0) return(NULL)
  keys <- paste0(non_na_hits$drug_class, "_type_", as.integer(non_na_hits$drug_type_concept_id))
  split(non_na_hits$row_id, keys)
}

# Strategy B: classes through the OMOP hierarchy (concept_ancestor), with dose-form exclusions and combination products.
.med_standard_flags <- function(db_con, st, specs, v_schema, vocab_db, on_unresolved, exclude_dose_form_concept_ids, exclude_forms,
                                filter_combo, by_type, combination_ingredients, bounds_sql) {
  anc <- .med_resolve_table(db_con, "concept_ancestor", vocab_schema = v_schema, vocab_db = vocab_db)
  concept <- .med_resolve_table(db_con, "concept", vocab_schema = v_schema, vocab_db = vocab_db)
  cr_tbl <- tryCatch(.med_resolve_table(db_con, "concept_relationship", vocab_schema = v_schema, vocab_db = vocab_db), error = function(e) "concept_relationship")
  anc_df <- .med_ancestor_rows(db_con, specs, concept, on_unresolved)
  DBI::dbWriteTable(db_con, "_med_anc", anc_df, temporary = TRUE, overwrite = TRUE)
  st$tmp <- c(st$tmp, "_med_anc", "_med_class_concepts")
  ex_cond_parts <- .med_dose_form_exclusions(cr_tbl, concept, exclude_dose_form_concept_ids, exclude_forms)
  .med_class_concepts(db_con, anc, concept, ex_cond_parts, filter_combo)

  if (on_unresolved %in% c("raise", "warn")) {
    desc_counts <- DBI::dbGetQuery(db_con, "SELECT drug_class, count(*) AS n FROM _med_class_concepts GROUP BY drug_class")
    for (cls in names(specs)) {
      if (!cls %in% anc_df$drug_class) next
      cnt <- if (cls %in% desc_counts$drug_class) desc_counts$n[desc_counts$drug_class == cls] else 0
      if (cnt == 0) {
        msg <- sprintf("Medication class '%s' resolved to no descendant concepts in concept_ancestor.", cls)
        if (on_unresolved == "raise") stop(msg) else warning(msg)
      }
    }
  }

  type_sel <- if (isTRUE(by_type)) ", de.drug_type_concept_id" else ""
  combo_hit_sel <- if (filter_combo) ", m.is_combination" else ""
  hits <- DBI::dbGetQuery(db_con, paste0(
    "SELECT DISTINCT v.row_id, m.drug_class", combo_hit_sel, type_sel, " FROM _med_cohort v ",
    "JOIN drug_exposure de ON de.person_id = v.person_id ",
    "JOIN _med_class_concepts m ON m.concept_id = de.drug_concept_id ",
    "WHERE TRUE ", bounds_sql))
  if (isTRUE(combination_ingredients)) {
    hits <- .med_combination_hits(db_con, st, hits, v_schema, vocab_db, concept, cr_tbl, ex_cond_parts, filter_combo, type_sel, bounds_sql)
  }
  st$flags$standard <- split(hits$row_id, hits$drug_class)
  if (filter_combo && "is_combination" %in% names(hits)) {
    plain_hits <- hits[hits$is_combination == 0, , drop = FALSE]
    combo_hits <- hits[hits$is_combination == 1, , drop = FALSE]
    st$flags_plain$standard <- split(plain_hits$row_id, plain_hits$drug_class)
    st$flags_combo$standard <- split(combo_hits$row_id, combo_hits$drug_class)
  }
  if (isTRUE(by_type) && "drug_type_concept_id" %in% names(hits)) {
    tf <- .med_type_flags(hits)
    if (!is.null(tf)) st$flags_by_type$standard <- tf
  }
  invisible(NULL)
}

# "AND NOT (...)" on de for the dose forms to leave out of source matches.
.med_source_exclusions <- function(db_con, v_schema, vocab_db, exclude_forms, exclude_dose_form_concept_ids) {
  cr_tbl <- tryCatch(.med_resolve_table(db_con, "concept_relationship", vocab_schema = v_schema, vocab_db = vocab_db), error = function(e) "concept_relationship")
  concept_tbl <- tryCatch(.med_resolve_table(db_con, "concept", vocab_schema = v_schema, vocab_db = vocab_db), error = function(e) "concept")
  src_ex_conds <- character(0)
  if (!is.null(exclude_dose_form_concept_ids) && length(exclude_dose_form_concept_ids) > 0) {
    df_ids <- paste(as.integer(exclude_dose_form_concept_ids), collapse = ", ")
    src_ex_conds <- c(src_ex_conds, sprintf("(
          de.drug_concept_id IN (
            SELECT concept_id_1 FROM %s
            WHERE relationship_id = 'RxNorm has dose form'
              AND concept_id_2 IN (%s)
          )
          OR de.drug_concept_id IN (%s)
        )", cr_tbl, df_ids, df_ids))
  }
  if (!is.null(exclude_forms) && length(exclude_forms) > 0) {
    s_ex_strings <- tolower(exclude_forms[!grepl("^[0-9]+$", as.character(exclude_forms))])
    s_ex_ids <- as.integer(exclude_forms[grepl("^[0-9]+$", as.character(exclude_forms))])
    if (length(s_ex_ids) > 0) {
      df_ids <- paste(s_ex_ids, collapse = ", ")
      src_ex_conds <- c(src_ex_conds, sprintf("(
            de.drug_concept_id IN (
              SELECT concept_id_1 FROM %s
              WHERE relationship_id = 'RxNorm has dose form'
                AND concept_id_2 IN (%s)
            )
            OR de.drug_concept_id IN (%s)
          )", cr_tbl, df_ids, df_ids))
    }
    if (length(s_ex_strings) > 0) {
      val_conds <- paste(sprintf("LOWER(de.drug_source_value) LIKE '%%%s%%'", s_ex_strings), collapse = " OR ")
      df_conds <- paste(sprintf("LOWER(df_c.concept_name) LIKE '%%%s%%'", s_ex_strings), collapse = " OR ")
      src_ex_conds <- c(src_ex_conds, sprintf("(
            (%s)
            OR de.drug_concept_id IN (
              SELECT cr_sub.concept_id_1
              FROM %s cr_sub
              JOIN %s df_c ON df_c.concept_id = cr_sub.concept_id_2
              WHERE cr_sub.relationship_id = 'RxNorm has dose form'
                AND (%s)
            )
          )", val_conds, cr_tbl, concept_tbl, df_conds))
    }
  }
  if (length(src_ex_conds) > 0) sprintf("AND NOT (%s)", paste(src_ex_conds, collapse = " OR ")) else ""
}

# Strategy A: classes through the source crosswalk and inline source values (source value or source concept code).
.med_source_flags <- function(db_con, st, specs, v_schema, vocab_db, crosswalk, apply_source_filter, exclude_forms,
                              exclude_dose_form_concept_ids, by_type, lo, hi, route_clause) {
  xw <- .med_load_crosswalk(db_con, crosswalk)
  inline <- do.call(rbind, c(list(data.frame(source_value = character(0), drug_class = character(0), stringsAsFactors = FALSE)),
    lapply(names(specs), function(cls) {
      v <- specs[[cls]]$source_values
      if (length(v)) data.frame(source_value = toupper(trimws(as.character(v))), drug_class = cls, stringsAsFactors = FALSE)
    })))
  xw <- unique(rbind(xw, inline))
  xw <- xw[xw$drug_class %in% names(specs), , drop = FALSE]
  if (nrow(xw) == 0) {
    stop("Strategy 'source' needs a crosswalk or inline source_values for the classes in medication_specs.")
  }
  DBI::dbWriteTable(db_con, "_med_xw", xw, temporary = TRUE, overwrite = TRUE)
  st$tmp <- c(st$tmp, "_med_xw")
  code_join <- ""
  code_expr <- "NULL"
  de_cols <- tryCatch(tolower(DBI::dbGetQuery(db_con, "DESCRIBE SELECT * FROM drug_exposure LIMIT 0")$column_name), error = function(e) character(0))
  concept_ref <- tryCatch(.med_resolve_table(db_con, "concept", vocab_schema = v_schema, vocab_db = vocab_db), error = function(e) NULL)
  if (!is.null(concept_ref) && "drug_source_concept_id" %in% de_cols) {
    code_join <- sprintf("LEFT JOIN %s sc ON sc.concept_id = de.drug_source_concept_id", concept_ref)
    code_expr <- "UPPER(TRIM(sc.concept_code))"
  }

  src_exclude_clause <- ""
  if (apply_source_filter && ((!is.null(exclude_forms) && length(exclude_forms) > 0) ||
                              (!is.null(exclude_dose_form_concept_ids) && length(exclude_dose_form_concept_ids) > 0))) {
    src_exclude_clause <- .med_source_exclusions(db_con, v_schema, vocab_db, exclude_forms, exclude_dose_form_concept_ids)
  }

  type_sel <- if (isTRUE(by_type)) ", de.drug_type_concept_id" else ""
  hits <- DBI::dbGetQuery(db_con, paste0(
    "SELECT DISTINCT v.row_id, x.drug_class", type_sel, " FROM _med_cohort v ",
    "JOIN drug_exposure de ON de.person_id = v.person_id ", code_join, " ",
    "JOIN _med_xw x ON x.source_value = UPPER(TRIM(de.drug_source_value)) OR x.source_value = ", code_expr, " ",
    "WHERE TRUE ", lo, " ", hi, " ", route_clause, " ", src_exclude_clause))
  st$flags$source <- split(hits$row_id, hits$drug_class)
  if (isTRUE(by_type) && "drug_type_concept_id" %in% names(hits)) {
    tf <- .med_type_flags(hits)
    if (!is.null(tf)) st$flags_by_type$source <- tf
  }
  invisible(NULL)
}

# The 0/1 columns per class (and per class and drug type).
.med_flag_columns <- function(result, base, specs, st, use_source, use_standard, filter_combo, by_type) {
  for (cls in names(specs)) {
    present <- character(0)
    if (use_source) {
      result[[paste0(cls, "_source")]] <- as.integer(base$row_id %in% (st$flags$source[[cls]] %||% integer(0)))
      present <- c(present, paste0(cls, "_source"))
    }
    if (use_standard) {
      result[[paste0(cls, "_standard")]] <- as.integer(base$row_id %in% (st$flags$standard[[cls]] %||% integer(0)))
      present <- c(present, paste0(cls, "_standard"))
      if (filter_combo) {
        result[[paste0(cls, "_plain")]] <- as.integer(base$row_id %in% (st$flags_plain$standard[[cls]] %||% integer(0)))
        result[[paste0(cls, "_combination")]] <- as.integer(base$row_id %in% (st$flags_combo$standard[[cls]] %||% integer(0)))
      }
    }
    result[[cls]] <- do.call(pmax, unname(as.list(result[present])))
  }

  if (isTRUE(by_type)) {
    all_type_keys <- sort(unique(c(names(st$flags_by_type$source), names(st$flags_by_type$standard))))
    for (tkey in all_type_keys) {
      rows_s <- st$flags_by_type$source[[tkey]] %||% integer(0)
      rows_t <- st$flags_by_type$standard[[tkey]] %||% integer(0)
      result[[tkey]] <- as.integer(base$row_id %in% union(rows_s, rows_t))
    }
  }
  result
}

#' Dual-strategy medication-class classifier
#'
#' Classifies each cohort member's medication exposure two independent ways, so sites with very different
#' drug coding (legacy CUI / NDC source strings vs standardized RxNorm) can be compared:
#'
#' * **Strategy A, source / crosswalk** (`"source"`): a user-supplied crosswalk (CSV path, DuckDB table, or
#'   data frame) maps source strings to drug classes. Matched against `drug_source_value` and the
#'   `concept_code` of `drug_source_concept_id`.
#' * **Strategy B, OMOP standard hierarchy** (`"standard"`): `concept_ancestor` traversal from ATC class
#'   concepts (levels 3/4/5, by concept id or ATC code) or RxNorm ingredients down to `drug_concept_id`.
#' * `strategy = "both"` runs both; the combined flag is their OR.
#'
#' Mirror of `omop_etl.medication_classes.extract_medication_classes` in Python.
#'
#' @param db_con DuckDB DBI connection with `drug_exposure` (and `concept_ancestor` / `concept` for the
#'   standard strategy).
#' @param cohort_table Table / view with a person column (`subject_id` / `person_id`) and an index date
#'   (`cohort_start_date` / `index_date`).
#' @param medication_specs Named list `class_name -> spec`. `spec` is a list with any of
#'   `ancestor_concept_ids` (ATC class or RxNorm ingredient concept ids), `atc_codes`, `rxnorm_ingredient_ids`,
#'   `source_values` (inline strategy-A strings); or a bare vector, taken as `ancestor_concept_ids`.
#' @param strategy `"source"`, `"standard"` or `"both"`.
#' @param crosswalk Strategy-A mapping of source strings to classes (data frame, CSV path or table name with
#'   columns like `source_value` / `drug_class`). Combined with inline `source_values`.
#' @param cohort_definition_id Restrict a stacked OMOP cohort table to one definition.
#' @param person_col,index_date_col,site_col Override column auto-detection. A site column
#'   (`site_anon` / `site_id` / `site`) carries through for per-site auditing.
#' @param lookback_days,lookahead_days Exposure window around the index date. `NULL` lookback = unbounded.
#' @param window Optional named temporal frame overriding the lookback/lookahead days: `"pre_admission"` =
#'   `[index - lookback_days (default 365), index - 1]`; `"inpatient"` = `[index, stay end]`; `"discharge"` =
#'   `[stay end, stay end]` (orders written at discharge).
#' @param end_date_col Stay end column for `"inpatient"` / `"discharge"` (default `cohort_end_date` /
#'   `visit_end_date`).
#' @param on_unresolved Action when concepts or ATC codes fail to resolve (`"raise"`, `"warn"`, or `"ignore"`).
#' @param exclude_forms Character vector of dosage/form patterns to exclude (e.g. `"topical"`, `"ophthalmic"`).
#' @param exclude_dose_form_concept_ids Optional concept IDs of dose forms to exclude via 'RxNorm has dose form'.
#' @param apply_exclude_to_source Also apply form/dose-form exclusions to strategy A source values.
#' @param exclude_forms_source Alias for `apply_exclude_to_source`.
#' @param disaggregate_combinations If `TRUE`, adds `<class>_plain` and `<class>_combination` columns.
#' @param is_combination Alias for `disaggregate_combinations`.
#' @param vocab_schema Optional schema name containing vocabulary tables.
#' @param vocab_db Optional attached database containing vocabulary tables.
#' @param route_concept_ids Vector of standard OMOP route concept IDs to filter exposures by.
#' @param by_type Logical; if `TRUE`, also extracts flags separated by source concept type.
#' @param offset_anchor Reference anchor date to evaluate offsets against (`"visit_start_date"`, `"visit_end_date"`, `"index_date"`).
#' @param anchor Alias for `offset_anchor`.
#' @param drug_type_concept_ids Optional vector of concept IDs to restrict drug exposure type concepts.
#' @param combination_ingredients Standard strategy (default `TRUE`, 0.35.0): a drug row whose `drug_concept_id` is not a valid
#'   standard concept (a deprecated RxNorm drug, a Brand Name, a combination product no single ingredient could replace) has no
#'   place in `concept_ancestor`, so it used to count for no class. It now counts for the class of each of its valid standard
#'   RxNorm ingredients (`drug_strength` and the ingredient relationships, retired links included), of the valid standard drugs
#'   met on the way and of its valid 'Maps to' targets: a combination product counts for every class of its ingredients.
#'   `drug_exposure` is not changed. `FALSE` restores the earlier behaviour. `attr(result, "combination_flags")` counts the
#'   (row, class) flags only this rule set.
#' @param return_audit Also return [audit_medication_strategies()] output (needs `strategy = "both"`).
#' @param ... Forwarded to [audit_medication_strategies()].
#' @return A data frame with `person_id`, `index_date`, optional `site`, and per class `<class>_source`,
#'   `<class>_standard` (0/1, per the chosen strategy) and `<class>` (OR of the available flags). With
#'   `return_audit = TRUE`, a list `list(flags =, audit =)`.
#' @export
extract_medication_classes <- function(db_con, cohort_table, medication_specs, strategy = c("both", "source", "standard"),
                                       crosswalk = NULL, cohort_definition_id = NULL, person_col = NULL,
                                       index_date_col = NULL, site_col = NULL, lookback_days = NULL,
                                       lookahead_days = 0L, window = NULL, end_date_col = NULL,
                                       on_unresolved = c("raise", "warn", "ignore"),
                                       exclude_forms = NULL,
                                       exclude_dose_form_concept_ids = NULL,
                                       apply_exclude_to_source = FALSE,
                                       exclude_forms_source = FALSE,
                                       disaggregate_combinations = FALSE,
                                       is_combination = FALSE,
                                       vocab_schema = NULL,
                                       vocab_db = NULL,
                                       route_concept_ids = NULL, by_type = FALSE,
                                       offset_anchor = c("visit_start_date", "visit_end_date", "index_date"),
                                       anchor = NULL,
                                       drug_type_concept_ids = NULL,
                                       combination_ingredients = TRUE,
                                       return_audit = FALSE, ...) {
  strategy <- match.arg(strategy)
  on_unresolved <- match.arg(on_unresolved)
  windows <- c("pre_admission", "inpatient", "discharge")
  if (!is.null(window) && !window %in% windows) stop(sprintf("window must be one of %s, got '%s'.", paste(windows, collapse = ", "), window))
  if (isTRUE(return_audit) && strategy != "both") stop("return_audit = TRUE requires strategy = 'both'.")
  specs <- .med_normalize_specs(medication_specs)
  use_source <- strategy %in% c("source", "both")
  use_standard <- strategy %in% c("standard", "both")
  filter_combo <- isTRUE(disaggregate_combinations) || isTRUE(is_combination)
  apply_source_filter <- isTRUE(apply_exclude_to_source) || isTRUE(exclude_forms_source)
  v_schema <- if (!is.null(vocab_schema) && nzchar(vocab_schema)) vocab_schema else vocab_db

  cb <- .med_cohort_base(db_con, cohort_table, person_col, index_date_col, site_col, cohort_definition_id, window,
                         offset_anchor, anchor, end_date_col)
  base <- cb$base
  bounds <- .med_window_bounds(window, lookback_days, lookahead_days, cb$use_end_anchor)
  lo <- bounds$lo
  hi <- bounds$hi
  route_clause <- .med_in_clause("de.route_concept_id", route_concept_ids)
  dt_clause <- .med_in_clause("de.drug_type_concept_id", drug_type_concept_ids)

  st <- new.env(parent = emptyenv())
  st$combination_flags <- 0L
  st$flags <- list(source = list(), standard = list())
  st$flags_plain <- list(standard = list())
  st$flags_combo <- list(standard = list())
  st$flags_by_type <- list(source = list(), standard = list())
  st$tmp <- character(0)
  on.exit(for (t in st$tmp) try(DBI::dbExecute(db_con, paste0("DROP TABLE IF EXISTS ", t)), silent = TRUE), add = TRUE)
  DBI::dbWriteTable(db_con, "_med_cohort", base[, c("row_id", "person_id", "index_date", if (cb$has_end) "end_date")], temporary = TRUE, overwrite = TRUE)
  st$tmp <- c(st$tmp, "_med_cohort")

  if (use_standard) {
    .med_standard_flags(db_con, st, specs, v_schema, vocab_db, on_unresolved, exclude_dose_form_concept_ids, exclude_forms,
                        filter_combo, by_type, combination_ingredients, paste0(lo, " ", hi, " ", route_clause, " ", dt_clause))
  }
  if (use_source) {
    # the source strategy does not apply drug_type_concept_ids here (the Python version does); kept as it was (F7 is a pure refactor)
    .med_source_flags(db_con, st, specs, v_schema, vocab_db, crosswalk, apply_source_filter, exclude_forms,
                      exclude_dose_form_concept_ids, by_type, lo, hi, route_clause)
  }

  result <- .med_flag_columns(cb$result, base, specs, st, use_source, use_standard, filter_combo, by_type)
  attr(result, "combination_flags") <- as.integer(st$combination_flags)
  if (isTRUE(return_audit)) {
    return(list(flags = result, audit = audit_medication_strategies(result, classes = names(specs),
                                                                   vocab_schema = vocab_schema, vocab_db = vocab_db, ...)))
  }
  result
}

#' @keywords internal
#' @noRd
.med_kappa <- function(a, b, c, d) {
  n <- a + b + c + d
  if (n == 0) return(NaN)
  po <- (a + d) / n
  pe <- ((a + b) * (a + c) + (c + d) * (b + d)) / (n * n)
  if (pe >= 1) return(if (po == 1) 1 else NaN)
  (po - pe) / (1 - pe)
}

#' Per-site agreement audit of the source-crosswalk and OMOP-hierarchy strategies
#'
#' Computes, for each site and drug class (plus a pooled `ALL` row), the 2x2 agreement table of the two
#' strategies, Cohen's kappa, raw concordance and prevalences, and flags data-quality anomalies. Sites with
#' broken drug mappings stand out; nothing is hardcoded to particular sites.
#' Mirror of `omop_etl.medication_classes.audit_medication_strategies` in Python.
#'
#' @param flags Output of [extract_medication_classes()] with `strategy = "both"`.
#' @param classes Classes to audit (default: every class with both `_source` and `_standard` columns).
#' @param site_col Site column in `flags`; if absent all rows are audited as one site, `"all"`.
#' @param kappa_threshold Flag Cohen's kappa below this.
#' @param concordance_threshold Flag raw agreement below this.
#' @param prevalence_gap_threshold Flag `|prevalence_source - prevalence_standard|` above this.
#' @param peer_kappa_gap With at least 3 sites, flag a site whose kappa trails the median of the *other* sites
#'   by more than this.
#' @param min_n Minimum cohort size to audit (default 10).
#' @param min_prevalence Minimum expected prevalence threshold (default NULL).
#' @param explain If TRUE, joins disagreement explanation (requires \code{con} and \code{medication_specs}).
#' @param con Active DuckDB DBI connection (needed if \code{explain = TRUE}).
#' @param medication_specs Medication class specifications (needed if \code{explain = TRUE}).
#' @param cohort_table Cohort table name (default 'cohort').
#' @param vocab_schema Optional schema containing vocabulary tables.
#' @param vocab_db Optional attached database containing vocabulary tables.
#' @param ... Forwarded to [explain_medication_disagreement()] if \code{explain = TRUE}.
#' @return A data frame with one row per (site, class): `site`, `medication_class`, `n`, `both`,
#'   `source_only`, `standard_only`, `neither`, `source_prevalence`, `standard_prevalence`, `concordance`,
#'   `kappa`, `reason` (`both_blind`, `source_blind`, `standard_blind`, `below_min_prevalence`, `low_kappa`,
#'   `low_concordance`, `prevalence_gap`, `peer_outlier`) and `flagged`.
#'   If `explain = TRUE`, returns a list `list(audit =, explanation =)`.
#' @export
audit_medication_strategies <- function(flags, classes = NULL, site_col = "site", kappa_threshold = 0.6,
                                        concordance_threshold = 0.9, prevalence_gap_threshold = 0.10,
                                        peer_kappa_gap = 0.25, min_n = 10, min_prevalence = NULL,
                                        explain = FALSE, con = NULL, medication_specs = NULL,
                                        cohort_table = "cohort", vocab_schema = NULL, vocab_db = NULL, ...) {
  if (is.null(classes)) {
    src <- sub("_source$", "", grep("_source$", names(flags), value = TRUE))
    classes <- src[paste0(src, "_standard") %in% names(flags)]
  }
  if (length(classes) == 0) {
    stop("No class has both '<class>_source' and '<class>_standard' columns; run extract_medication_classes(strategy = 'both').")
  }
  frame <- flags
  if (!site_col %in% names(frame)) frame[[site_col]] <- "all"
  sites <- as.character(frame[[site_col]])

  records <- list()
  for (cls in classes) {
    s <- as.logical(frame[[paste0(cls, "_source")]])
    t <- as.logical(frame[[paste0(cls, "_standard")]])
    groups <- c(split(seq_along(s), sites), list(ALL = seq_along(s)))
    for (site in names(groups)) {
      idx <- groups[[site]]
      ss <- s[idx]
      tt <- t[idx]
      a <- sum(ss & tt)
      b <- sum(ss & !tt)
      c_ <- sum(!ss & tt)
      d <- sum(!ss & !tt)
      n <- a + b + c_ + d
      records[[length(records) + 1L]] <- data.frame(
        site = site, medication_class = cls, n = n, both = a, source_only = b, standard_only = c_, neither = d,
        source_prevalence = if (n) (a + b) / n else NaN, standard_prevalence = if (n) (a + c_) / n else NaN,
        concordance = if (n) (a + d) / n else NaN, kappa = .med_kappa(a, b, c_, d), stringsAsFactors = FALSE
      )
    }
  }
  audit <- do.call(rbind, records)
  rownames(audit) <- NULL

  reasons <- vector("list", nrow(audit))
  for (i in seq_len(nrow(audit))) {
    r <- audit[i, ]
    cls <- r$medication_class
    why <- character(0)
    if (r$n > 0) {
      if (r$source_prevalence == 0 && r$standard_prevalence > 0) {
        why <- c(why, "source_blind")
      } else if (r$standard_prevalence == 0 && r$source_prevalence > 0) {
        why <- c(why, "standard_blind")
      } else if (r$source_prevalence == 0 && r$standard_prevalence == 0) {
        if (min_n > 0 && r$n >= min_n) {
          why <- c(why, "both_blind")
        }
      }

      if (!is.null(min_prevalence) && (min_n == 0 || r$n >= min_n)) {
        floor <- if (is.list(min_prevalence) || (is.vector(min_prevalence) && !is.null(names(min_prevalence)))) {
          min_prevalence[[cls]] %||% 0.0
        } else {
          as.numeric(min_prevalence)
        }
        if (!is.na(floor) && floor > 0 && (r$source_prevalence < floor || r$standard_prevalence < floor)) {
          why <- c(why, "below_min_prevalence")
        }
      }

      if (!is.nan(r$kappa) && r$kappa < kappa_threshold && length(why) == 0) why <- c(why, "low_kappa")
      if (r$concordance < concordance_threshold) why <- c(why, "low_concordance")
      if (abs(r$source_prevalence - r$standard_prevalence) > prevalence_gap_threshold) why <- c(why, "prevalence_gap")
    }
    reasons[[i]] <- why
  }
  per_site <- audit$site != "ALL"
  for (cls in classes) {
    mask <- per_site & audit$medication_class == cls
    if (sum(mask) >= 3) {
      for (i in which(mask)) {
        k <- audit$kappa[[i]]
        peers <- audit$kappa[mask & seq_len(nrow(audit)) != i]
        peers <- peers[!is.nan(peers)]
        if (!is.nan(k) && length(peers) && k < stats::median(peers) - peer_kappa_gap) {
          reasons[[i]] <- c(reasons[[i]], "peer_outlier")
        }
      }
    }
  }
  audit$reason <- vapply(reasons, function(x) paste(unique(x), collapse = ","), character(1))
  audit$flagged <- nzchar(audit$reason)

  if (isTRUE(explain)) {
    if (is.null(con) || is.null(medication_specs)) {
      stop("explain = TRUE requires con and medication_specs to be provided.")
    }
    expl <- explain_medication_disagreement(
      con = con, flags = flags, medication_specs = medication_specs, cohort_table = cohort_table,
      classes = classes, site_col = site_col, vocab_schema = vocab_schema, vocab_db = vocab_db, ...
    )
    return(list(audit = audit, explanation = expl))
  }

  audit
}

#' Assert Non-Zero Medication Exposure Coverage Across Sites
#'
#' Verifies that medication classes have non-zero (or expected) exposure coverage across sites,
#' preventing silent-zero data drops.
#'
#' @param flags Data frame with exposure flags (from [extract_medication_classes()]).
#' @param classes Classes to check (default: all base class columns).
#' @param min_n Minimum site cohort size required to trigger assertion (default 1000).
#' @param site_col Site column name (default 'site').
#' @param min_prevalence Minimum expected prevalence threshold (default 0.0).
#' @return Invisibly returns NULL; throws an error if assertion fails.
#' @export
assert_exposure_coverage <- function(flags, classes = NULL, min_n = 1000, site_col = "site", min_prevalence = 0.0) {
  df <- flags
  actual_site <- if (site_col %in% names(df)) site_col else NULL
  if (is.null(actual_site)) {
    df[["_site"]] <- "ALL"
    actual_site <- "_site"
  }

  if (is.null(classes)) {
    base_candidates <- setdiff(names(df), c("person_id", "subject_id", "index_date", "site", actual_site))
    classes <- base_candidates[!grepl("(_source|_standard)$", base_candidates) & !grepl("^_", base_candidates) & !grepl("_type_\\d+$", base_candidates)]
  }

  sites <- unique(df[[actual_site]])
  for (site in sites) {
    grp <- df[df[[actual_site]] == site, , drop = FALSE]
    n <- nrow(grp)
    if (n < min_n) next
    for (cls in classes) {
      col <- if (cls %in% names(grp)) cls else if (paste0(cls, "_standard") %in% names(grp)) paste0(cls, "_standard") else if (paste0(cls, "_source") %in% names(grp)) paste0(cls, "_source") else NULL
      if (is.null(col)) next
      prev <- mean(grp[[col]], na.rm = TRUE)
      if (is.na(prev) || prev <= min_prevalence || prev == 0.0) {
        stop(sprintf(
          "assert_exposure_coverage failed for medication class '%s' at site '%s': observed prevalence %.4f <= threshold %f (N=%d). Check vocabulary mapping and input drug_exposure completeness.",
          cls, site, if (is.na(prev)) 0 else prev, min_prevalence, n
        ))
      }
    }
  }
  invisible(NULL)
}

#' Explain Strategy Disagreements for Medication Exposure
#'
#' Identifies top drug concepts and source values present in one strategy but missing in the other,
#' applying small-cell count suppression (<11) so output aggregates can safely leave the institution.
#'
#' @param con Active DuckDB DBI connection.
#' @param flags Output of [extract_medication_classes()] with `strategy = 'both'`.
#' @param medication_specs Medication class specifications list.
#' @param cohort_table Cohort table name (default 'cohort').
#' @param classes Classes to audit.
#' @param site_col Site column name (default 'site').
#' @param person_col Person identifier column name (default 'person_id' or auto-detected).
#' @param top_n Maximum top disagreement patterns to return per site and class (default 10).
#' @param min_cell_count Cell count threshold for privacy suppression (default 11).
#' @param mask_value Suppression mask string (default '<11').
#' @param vocab_schema Optional schema containing vocabulary tables.
#' @param vocab_db Optional attached database containing vocabulary tables.
#' @return A data frame with columns `site`, `medication_class`, `disagreement_type`,
#'   `drug_source_value`, `drug_concept_id`, `concept_name`, `concept_class_id`,
#'   `patient_count`, `row_count`, `is_suppressed`.
#' @export
explain_medication_disagreement <- function(con, flags, medication_specs, cohort_table = "cohort",
                                            classes = NULL, site_col = "site", person_col = NULL,
                                            top_n = 10, min_cell_count = 11, mask_value = "<11",
                                            vocab_schema = NULL, vocab_db = NULL) {
  if (is.null(classes)) {
    src <- sub("_source$", "", grep("_source$", names(flags), value = TRUE))
    classes <- src[paste0(src, "_standard") %in% names(flags)]
  }

  pcol <- person_col %||% if ("person_id" %in% names(flags)) "person_id" else "subject_id"
  df <- flags
  actual_site <- if (site_col %in% names(df)) site_col else NULL
  if (is.null(actual_site)) {
    df[["_site"]] <- "ALL"
    actual_site <- "_site"
  }

  concept_table <- tryCatch(.med_resolve_table(con, "concept", vocab_schema = vocab_schema, vocab_db = vocab_db), error = function(e) "concept")
  records <- list()

  for (cls in classes) {
    src_col <- paste0(cls, "_source")
    std_col <- paste0(cls, "_standard")
    if (!src_col %in% names(df) || !std_col %in% names(df)) next

    sites <- unique(df[[actual_site]])
    for (site in sites) {
      grp <- df[df[[actual_site]] == site, , drop = FALSE]

      # Source only
      src_only_pids <- unique(grp[[pcol]][grp[[src_col]] == 1 & grp[[std_col]] == 0])
      if (length(src_only_pids) > 0) {
        pid_df <- data.frame(pid = as.integer(src_only_pids))
        DBI::dbWriteTable(con, "_disagree_pids", pid_df, temporary = TRUE, overwrite = TRUE)
        res <- DBI::dbGetQuery(con, sprintf("
          SELECT 
            COALESCE(de.drug_source_value, 'None') AS drug_source_value,
            COALESCE(de.drug_concept_id, 0) AS drug_concept_id,
            COALESCE(c.concept_name, 'Unknown Concept') AS concept_name,
            COALESCE(c.concept_class_id, 'None') AS concept_class_id,
            COUNT(DISTINCT de.person_id) AS patient_count,
            COUNT(*) AS row_count
          FROM drug_exposure de
          JOIN _disagree_pids dp ON dp.pid = de.person_id
          LEFT JOIN %s c ON c.concept_id = de.drug_concept_id
          GROUP BY 1, 2, 3, 4
          ORDER BY patient_count DESC, row_count DESC
          LIMIT %d
        ", concept_table, as.integer(top_n)))
        try(DBI::dbExecute(con, "DROP TABLE IF EXISTS _disagree_pids"), silent = TRUE)

        if (nrow(res) > 0) {
          for (r in seq_len(nrow(res))) {
            p_cnt <- as.integer(res$patient_count[r])
            r_cnt <- as.integer(res$row_count[r])
            suppressed <- p_cnt < min_cell_count
            records[[length(records) + 1L]] <- data.frame(
              site = site, medication_class = cls, disagreement_type = "source_only",
              drug_source_value = res$drug_source_value[r],
              drug_concept_id = as.integer(res$drug_concept_id[r]),
              concept_name = res$concept_name[r],
              concept_class_id = res$concept_class_id[r],
              patient_count = if (suppressed) mask_value else as.character(p_cnt),
              row_count = if (r_cnt < min_cell_count) mask_value else as.character(r_cnt),
              is_suppressed = suppressed, stringsAsFactors = FALSE
            )
          }
        }
      }

      # Standard only
      std_only_pids <- unique(grp[[pcol]][grp[[src_col]] == 0 & grp[[std_col]] == 1])
      if (length(std_only_pids) > 0) {
        pid_df <- data.frame(pid = as.integer(std_only_pids))
        DBI::dbWriteTable(con, "_disagree_pids", pid_df, temporary = TRUE, overwrite = TRUE)
        res <- DBI::dbGetQuery(con, sprintf("
          SELECT 
            COALESCE(de.drug_source_value, 'None') AS drug_source_value,
            COALESCE(de.drug_concept_id, 0) AS drug_concept_id,
            COALESCE(c.concept_name, 'Unknown Concept') AS concept_name,
            COALESCE(c.concept_class_id, 'None') AS concept_class_id,
            COUNT(DISTINCT de.person_id) AS patient_count,
            COUNT(*) AS row_count
          FROM drug_exposure de
          JOIN _disagree_pids dp ON dp.pid = de.person_id
          LEFT JOIN %s c ON c.concept_id = de.drug_concept_id
          GROUP BY 1, 2, 3, 4
          ORDER BY patient_count DESC, row_count DESC
          LIMIT %d
        ", concept_table, as.integer(top_n)))
        try(DBI::dbExecute(con, "DROP TABLE IF EXISTS _disagree_pids"), silent = TRUE)

        if (nrow(res) > 0) {
          for (r in seq_len(nrow(res))) {
            p_cnt <- as.integer(res$patient_count[r])
            r_cnt <- as.integer(res$row_count[r])
            suppressed <- p_cnt < min_cell_count
            records[[length(records) + 1L]] <- data.frame(
              site = site, medication_class = cls, disagreement_type = "standard_only",
              drug_source_value = res$drug_source_value[r],
              drug_concept_id = as.integer(res$drug_concept_id[r]),
              concept_name = res$concept_name[r],
              concept_class_id = res$concept_class_id[r],
              patient_count = if (suppressed) mask_value else as.character(p_cnt),
              row_count = if (r_cnt < min_cell_count) mask_value else as.character(r_cnt),
              is_suppressed = suppressed, stringsAsFactors = FALSE
            )
          }
        }
      }
    }
  }

  out <- if (length(records)) do.call(rbind, records) else data.frame()
  if (nrow(out) == 0) {
    return(data.frame(
      site = character(0), medication_class = character(0), disagreement_type = character(0),
      drug_source_value = character(0), drug_concept_id = integer(0), concept_name = character(0),
      concept_class_id = character(0), patient_count = character(0), row_count = character(0),
      is_suppressed = logical(0), stringsAsFactors = FALSE
    ))
  }
  rownames(out) <- NULL
  out
}

#' Export Medication Class Crosswalk from OMOP Hierarchy
#'
#' Traverses ATC classes and RxNorm ingredient hierarchies to extract descendant RxNorm concept
#' codes, plus historical/retired concepts that map to them via OMOP 'Maps to' relationships.
#'
#' @param con Active DuckDB DBI connection.
#' @param medication_specs Medication class specifications list.
#' @param output_path Optional file path to write exported CSV.
#' @param include_retired Whether to include older retired RxNorm codes mapped via 'Maps to' (default TRUE).
#' @param exclude_forms Optional vector of dosage form strings to exclude (e.g. 'Ophthalmic', 'Topical').
#' @param must_contain Optional vector of required RxNorm codes or source strings; throws error if missing.
#' @param vocab_schema Optional schema containing vocabulary tables.
#' @param vocab_db Optional attached database containing vocabulary tables.
#' @return A data frame with columns `source_value`, `drug_class`, `concept_id`, `concept_name`,
#'   `concept_class_id`, `vocabulary_id`, `source`.
#' @export
export_medication_crosswalk <- function(con, medication_specs, output_path = NULL,
                                        include_retired = TRUE, exclude_forms = NULL,
                                        must_contain = NULL, vocab_schema = NULL, vocab_db = NULL) {
  specs <- .med_normalize_specs(medication_specs)
  anc <- .med_resolve_table(con, "concept_ancestor", vocab_schema = vocab_schema, vocab_db = vocab_db)
  concept <- .med_resolve_table(con, "concept", vocab_schema = vocab_schema, vocab_db = vocab_db)
  rel <- tryCatch(.med_resolve_table(con, "concept_relationship", vocab_schema = vocab_schema, vocab_db = vocab_db), error = function(e) "concept_relationship")

  rows <- list()
  for (cls in names(specs)) {
    spec <- specs[[cls]]
    ids <- as.integer(c(spec$ancestor_concept_ids, spec$rxnorm_ingredient_ids))
    if (length(spec$atc_codes)) {
      codes <- paste(.med_q(spec$atc_codes), collapse = ", ")
      ids <- c(ids, DBI::dbGetQuery(con, sprintf(
        "SELECT concept_id FROM %s WHERE vocabulary_id LIKE 'ATC%%' AND concept_code IN (%s)", concept, codes))$concept_id)
    }
    if (length(ids)) {
      rows[[length(rows) + 1L]] <- data.frame(drug_class = cls, ancestor_concept_id = sort(unique(as.integer(ids))),
                                              stringsAsFactors = FALSE)
    }
  }

  if (length(rows) == 0) {
    stop("No ancestor concept IDs or ATC codes could be resolved from medication_specs.")
  }

  anc_df <- do.call(rbind, rows)
  DBI::dbWriteTable(con, "_exp_anc_df", anc_df, temporary = TRUE, overwrite = TRUE)
  on.exit(try(DBI::dbExecute(con, "DROP TABLE IF EXISTS _exp_anc_df"), silent = TRUE), add = TRUE)

  curr_sql <- sprintf("
    SELECT DISTINCT 
      c.concept_code AS source_value,
      a.drug_class,
      c.concept_id,
      c.concept_name,
      c.concept_class_id,
      c.vocabulary_id,
      'current' AS source
    FROM _exp_anc_df a
    JOIN %s ca ON ca.ancestor_concept_id = a.ancestor_concept_id
    JOIN %s c ON c.concept_id = ca.descendant_concept_id
  ", anc, concept)
  curr_df <- DBI::dbGetQuery(con, curr_sql)
  all_dfs <- list(curr_df)

  if (isTRUE(include_retired) && nrow(curr_df) > 0) {
    desc_ids <- paste(as.integer(unique(curr_df$concept_id)), collapse = ", ")
    ret_sql <- sprintf("
      SELECT DISTINCT 
        c_old.concept_code AS source_value,
        a.drug_class,
        c_old.concept_id,
        c_old.concept_name,
        c_old.concept_class_id,
        c_old.vocabulary_id,
        'maps_to' AS source
      FROM %s cr
      JOIN %s c_old ON c_old.concept_id = cr.concept_id_1
      JOIN _exp_anc_df a ON 1=1
      JOIN %s ca ON ca.ancestor_concept_id = a.ancestor_concept_id AND ca.descendant_concept_id = cr.concept_id_2
      WHERE cr.relationship_id = 'Maps to'
        AND cr.concept_id_2 IN (%s)
        AND c_old.concept_id NOT IN (%s)
    ", rel, concept, anc, desc_ids, desc_ids)
    ret_df <- tryCatch(DBI::dbGetQuery(con, ret_sql), error = function(e) {
      warning("Retired codes were not added to the medication crosswalk: ", conditionMessage(e), call. = FALSE)
      data.frame()
    })
    if (nrow(ret_df) > 0) {
      all_dfs[[length(all_dfs) + 1L]] <- ret_df
    }
  }

  out <- unique(do.call(rbind, all_dfs))

  if (!is.null(exclude_forms) && length(exclude_forms) > 0 && nrow(out) > 0) {
    for (f in exclude_forms) {
      out <- out[!grepl(tolower(f), tolower(out$concept_name), fixed = TRUE), , drop = FALSE]
    }
  }

  if (!is.null(must_contain) && length(must_contain) > 0) {
    present_codes <- toupper(trimws(as.character(out$source_value)))
    req_codes <- toupper(trimws(as.character(must_contain)))
    missing <- setdiff(req_codes, present_codes)
    if (length(missing) > 0) {
      stop(sprintf("Export crosswalk validation failed; missing required codes: %s", paste(missing, collapse = ", ")))
    }
  }

  if (!is.null(output_path)) {
    dir.create(dirname(output_path), recursive = TRUE, showWarnings = FALSE)
    utils::write.csv(out, output_path, row.names = FALSE)
  }

  rownames(out) <- NULL
  out
}

#' Medication exposure engine bound to a connection and drug-class specs
#'
#' A thin stateful front-end over [extract_medication_classes()]: RxNorm / ATC `concept_ancestor` roll-up
#' (`strategy = "standard"`), a local NDC / CUI crosswalk (`"source"`), or both, framed in time with
#' `window = "pre_admission"`, `"inpatient"` or `"discharge"`. Mirror of `omop_etl.MedicationExtractor`.
#'
#' @param con DuckDB DBI connection.
#' @param medication_specs See [extract_medication_classes()].
#' @param strategy,crosswalk See [extract_medication_classes()]. Default strategy `"standard"`.
#' @return A list with functions `extract(cohort_table, window = NULL, ...)` and
#'   `extract_all_windows(cohort_table, ...)` (one data frame with `<class>__<window>` flag columns).
#' @export
medication_extractor <- function(con, medication_specs, strategy = "standard", crosswalk = NULL) {
  windows <- c("pre_admission", "inpatient", "discharge")
  extract <- function(cohort_table, window = NULL, ...) {
    extract_medication_classes(con, cohort_table, medication_specs, strategy = strategy, crosswalk = crosswalk,
                               window = window, ...)
  }
  extract_all_windows <- function(cohort_table, ...) {
    out <- NULL
    for (w in windows) {
      df <- extract(cohort_table, window = w, ...)
      flag <- df[, names(medication_specs), drop = FALSE]
      names(flag) <- paste0(names(flag), "__", w)
      keep <- df[, setdiff(names(df), c(names(medication_specs), grep("_(source|standard)$", names(df), value = TRUE))), drop = FALSE]
      out <- if (is.null(out)) cbind(keep, flag) else cbind(out, flag)
    }
    out
  }
  structure(list(extract = extract, extract_all_windows = extract_all_windows), class = "medication_extractor")
}

#' Transitions-of-care medication trajectories and trajectory summary statistics
#'
#' @param data Cohort data frame with transition columns.
#' @param classes Character vector of medication class names.
#' @return A list with S3 class `medication_transitions` exposing `$data`, `$classes`,
#'   `$summary()`, `$transition_matrix(drug_class)`, and `$to_dataframe()`.
#' @export
medication_transitions <- function(data, classes) {
  classes <- as.character(classes)
  summary_fn <- function() {
    n <- nrow(data)
    rows <- list()
    for (c in classes) {
      pre_col <- paste0(c, "_pre_admission")
      inp_col <- paste0(c, "_inpatient")
      dis_col <- paste0(c, "_discharge")
      init_col <- paste0(c, "_initiated_inpatient")
      disc_col <- paste0(c, "_discontinued_at_discharge")
      cont_col <- paste0(c, "_continued_across_stay")

      pre <- if (pre_col %in% names(data)) sum(data[[pre_col]], na.rm = TRUE) else 0L
      inp <- if (inp_col %in% names(data)) sum(data[[inp_col]], na.rm = TRUE) else 0L
      dis <- if (dis_col %in% names(data)) sum(data[[dis_col]], na.rm = TRUE) else 0L
      init <- if (init_col %in% names(data)) sum(data[[init_col]], na.rm = TRUE) else 0L
      disc <- if (disc_col %in% names(data)) sum(data[[disc_col]], na.rm = TRUE) else 0L
      cont <- if (cont_col %in% names(data)) sum(data[[cont_col]], na.rm = TRUE) else 0L

      rows[[length(rows) + 1]] <- data.frame(
        medication_class = c,
        total_patients = n,
        pre_admission_n = as.integer(pre),
        inpatient_n = as.integer(inp),
        discharge_n = as.integer(dis),
        initiated_inpatient_n = as.integer(init),
        discontinued_at_discharge_n = as.integer(disc),
        continued_across_stay_n = as.integer(cont),
        pct_initiated = round(100.0 * init / max(1, n), 1),
        pct_discontinued = round(100.0 * disc / max(1, if (pre > 0) pre else n), 1),
        pct_continued = round(100.0 * cont / max(1, if (pre > 0) pre else n), 1),
        stringsAsFactors = FALSE
      )
    }
    do.call(rbind, rows)
  }

  transition_matrix_fn <- function(drug_class) {
    if (!drug_class %in% classes) {
      stop(sprintf("drug_class '%s' not in classes: %s", drug_class, paste(classes, collapse = ", ")), call. = FALSE)
    }
    pre_col <- paste0(drug_class, "_pre_admission")
    dis_col <- paste0(drug_class, "_discharge")
    table(Pre_Admission = data[[pre_col]], Discharge = data[[dis_col]])
  }

  obj <- list(
    data = data,
    classes = classes,
    summary = summary_fn,
    transition_matrix = transition_matrix_fn,
    to_dataframe = function() data
  )
  class(obj) <- "medication_transitions"
  obj
}

#' Extract medication trajectory flags across care transitions
#'
#' Evaluates drug exposure across three canonical transitions (`pre_admission`, `inpatient`, `discharge`)
#' to classify trajectory flags:
#' - `{cls}_initiated_inpatient`: 1 if unexposed pre-admission and exposed during inpatient or discharge.
#' - `{cls}_discontinued_at_discharge`: 1 if exposed pre-admission/inpatient and not active at discharge.
#' - `{cls}_continued_across_stay`: 1 if exposed both pre-admission and at discharge.
#'
#' Also populates summary trajectory flags:
#' - `med_initiated_inpatient`: 1 if ANY evaluated drug class was newly initiated.
#' - `med_discontinued_at_discharge`: 1 if ANY evaluated drug class was discontinued.
#' - `med_continued_across_stay`: 1 if ANY evaluated drug class was continued across stay.
#'
#' @param con Active DuckDB connection.
#' @param cohort_table Cohort table name.
#' @param medication_specs Drug-class specs mapping (defaults to DEFAULT_MEDICATION_CONCEPTS).
#' @param strategy Extraction strategy (`"standard"`, `"source"`, or `"both"`).
#' @param crosswalk Optional source-value crosswalk.
#' @param lookback_days Pre-admission lookback window in days (default 365).
#' @param person_id_col,index_date_col,end_date_col Column name overrides.
#' @return A `medication_transitions` object.
#' @export
extract_medication_transitions <- function(con, cohort_table = "cohort",
                                           medication_specs = NULL,
                                           strategy = "standard",
                                           crosswalk = NULL,
                                           lookback_days = 365,
                                           person_id_col = NULL,
                                           index_date_col = NULL,
                                           end_date_col = NULL) {
  if (is.null(medication_specs)) {
    medication_specs <- DEFAULT_MEDICATION_CONCEPTS
  }
  specs <- .med_normalize_specs(medication_specs)
  classes <- names(specs)

  extractor <- medication_extractor(con, medication_specs, strategy = strategy, crosswalk = crosswalk)

  df_pre <- extractor$extract(cohort_table, window = "pre_admission", lookback_days = lookback_days,
                              person_id_col = person_id_col, index_date_col = index_date_col, end_date_col = end_date_col)
  df_inp <- extractor$extract(cohort_table, window = "inpatient",
                              person_id_col = person_id_col, index_date_col = index_date_col, end_date_col = end_date_col)
  df_dis <- extractor$extract(cohort_table, window = "discharge",
                              person_id_col = person_id_col, index_date_col = index_date_col, end_date_col = end_date_col)

  base_cols <- setdiff(names(df_pre), c(classes, grep("_(source|standard)$", names(df_pre), value = TRUE)))
  out <- df_pre[, base_cols, drop = FALSE]

  n <- nrow(out)
  any_init <- rep(0L, n)
  any_disc <- rep(0L, n)
  any_cont <- rep(0L, n)

  for (c in classes) {
    pre_s <- as.integer(df_pre[[c]])
    inp_s <- as.integer(df_inp[[c]])
    dis_s <- as.integer(df_dis[[c]])

    init_s <- as.integer(pre_s == 0L & (inp_s == 1L | dis_s == 1L))
    disc_s <- as.integer((pre_s == 1L | inp_s == 1L) & dis_s == 0L)
    cont_s <- as.integer(pre_s == 1L & dis_s == 1L)

    out[[paste0(c, "_pre_admission")]] <- pre_s
    out[[paste0(c, "_inpatient")]] <- inp_s
    out[[paste0(c, "_discharge")]] <- dis_s
    out[[paste0(c, "_initiated_inpatient")]] <- init_s
    out[[paste0(c, "_discontinued_at_discharge")]] <- disc_s
    out[[paste0(c, "_continued_across_stay")]] <- cont_s

    any_init <- as.integer(any_init == 1L | init_s == 1L)
    any_disc <- as.integer(any_disc == 1L | disc_s == 1L)
    any_cont <- as.integer(any_cont == 1L | cont_s == 1L)
  }

  out$med_initiated_inpatient <- any_init
  out$med_discontinued_at_discharge <- any_disc
  out$med_continued_across_stay <- any_cont

  medication_transitions(out, classes)
}

#' Compute Drug Eras On-The-Fly
#'
#' Groups continuous or near-continuous periods of drug exposure within a specified persistence gap
#' using vectorized DuckDB island-and-gap window functions.
#'
#' @param con Active DuckDB connection.
#' @param concept_set Optional vector of drug_concept_ids (or ingredient IDs) to restrict to.
#' @param persistence_window_days Maximum allowable gap in days between exposures to stay in the same era (default 30).
#' @param drug_exposure_table Name of drug exposure table in DuckDB (default 'drug_exposure').
#' @param output_table Optional table name to materialize the computed eras into.
#' @return A data frame with columns: `drug_era_id`, `person_id`, `drug_concept_id`, `drug_era_start_date`,
#'   `drug_era_end_date`, `drug_exposure_count`, `era_days`, `gap_days`.
#' @export
compute_drug_eras <- function(con, concept_set = NULL, persistence_window_days = 30,
                              drug_exposure_table = "drug_exposure", output_table = NULL) {
  filter_clause <- ""
  if (!is.null(concept_set) && length(concept_set) > 0) {
    c_str <- paste(as.integer(concept_set), collapse = ", ")
    filter_clause <- sprintf("AND drug_concept_id IN (%s)", c_str)
  }

  sql <- sprintf("
    WITH raw_exposures AS (
        SELECT
            person_id,
            drug_concept_id,
            CAST(drug_exposure_start_date AS DATE) AS start_date,
            CAST(COALESCE(
                drug_exposure_end_date,
                drug_exposure_start_date + CAST(COALESCE(days_supply, 1) - 1 AS INTEGER),
                drug_exposure_start_date
            ) AS DATE) AS end_date
        FROM %s
        WHERE drug_concept_id IS NOT NULL %s
    ),
    ordered AS (
        SELECT
            person_id,
            drug_concept_id,
            start_date,
            end_date,
            MAX(end_date) OVER (
                PARTITION BY person_id, drug_concept_id
                ORDER BY start_date, end_date
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ) AS prev_max_end
        FROM raw_exposures
    ),
    flagged AS (
        SELECT
            person_id,
            drug_concept_id,
            start_date,
            end_date,
            CASE
                WHEN prev_max_end IS NULL OR start_date > prev_max_end + %d THEN 1
                ELSE 0
            END AS is_new_era
        FROM ordered
    ),
    grouped AS (
        SELECT
            person_id,
            drug_concept_id,
            start_date,
            end_date,
            SUM(is_new_era) OVER (
                PARTITION BY person_id, drug_concept_id
                ORDER BY start_date, end_date
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            ) AS era_group
        FROM flagged
    )
    SELECT
        ROW_NUMBER() OVER (ORDER BY person_id, drug_concept_id, MIN(start_date)) AS drug_era_id,
        person_id,
        drug_concept_id,
        MIN(start_date) AS drug_era_start_date,
        MAX(end_date) AS drug_era_end_date,
        COUNT(*) AS drug_exposure_count,
        CAST(date_diff('day', MIN(start_date), MAX(end_date)) + 1 AS INTEGER) AS era_days,
        CAST(GREATEST(0, date_diff('day', MIN(start_date), MAX(end_date)) + 1 - SUM(date_diff('day', start_date, end_date) + 1)) AS INTEGER) AS gap_days
    FROM grouped
    GROUP BY person_id, drug_concept_id, era_group
    ORDER BY person_id, drug_concept_id, drug_era_start_date
  ", drug_exposure_table, filter_clause, as.integer(persistence_window_days))

  if (!is.null(output_table) && nzchar(output_table)) {
    DBI::dbExecute(con, sprintf("CREATE OR REPLACE TABLE %s AS %s", .check_ident(output_table, "output_table"), sql))
    return(DBI::dbGetQuery(con, sprintf("SELECT * FROM %s", output_table)))
  }

  DBI::dbGetQuery(con, sql)
}

#' Compute Adherence (PDC & MPR)
#'
#' Computes Proportion of Days Covered (PDC) and Medication Possession Ratio (MPR) over a study window
#' using DuckDB interval unions.
#'
#' @param con Active DuckDB connection.
#' @param cohort_table Cohort table name.
#' @param concept_set Sequence of target drug_concept_ids.
#' @param lookback_days Lookback window in days (default 180).
#' @param lookahead_days Lookahead window in days (default 0).
#' @param offset_anchor Milestone date to anchor to ('visit_start_date' | 'visit_end_date' | 'index_date').
#' @param anchor Alias for offset_anchor.
#' @param drug_exposure_table OMOP drug_exposure table name.
#' @param person_id_col,index_date_col,end_date_col Custom column names.
#' @return A data frame with `person_id`, `index_date`, `window_start`, `window_end`, `covered_days`,
#'   `total_days`, `pdc`, `mpr`, `is_adherent_80`.
#' @export
compute_adherence_pdc <- function(con, cohort_table = "cohort", concept_set = NULL,
                                  lookback_days = 180, lookahead_days = 0,
                                  offset_anchor = c("visit_start_date", "visit_end_date", "index_date"),
                                  anchor = NULL, drug_exposure_table = "drug_exposure",
                                  person_id_col = NULL, index_date_col = NULL, end_date_col = NULL) {
  oa <- tolower(if (!is.null(anchor)) anchor else if (!is.null(offset_anchor) && length(offset_anchor) == 1) offset_anchor else "visit_start_date")
  cols <- tolower(DBI::dbGetQuery(con, sprintf("DESCRIBE SELECT * FROM %s", cohort_table))$column_name)

  pcol <- if (!is.null(person_id_col)) person_id_col else if ("person_id" %in% cols) "person_id" else "subject_id"
  icol <- if (!is.null(index_date_col)) index_date_col else if ("cohort_start_date" %in% cols) "cohort_start_date" else "index_date"
  ecol <- if (!is.null(end_date_col)) end_date_col else if ("cohort_end_date" %in% cols) "cohort_end_date" else if ("visit_end_date" %in% cols) "visit_end_date" else icol

  use_end <- oa %in% c("visit_end_date", "end", "discharge", "cohort_end_date")
  anchor_col <- if (use_end) ecol else icol

  c_filter <- ""
  if (!is.null(concept_set) && length(concept_set) > 0) {
    c_str <- paste(as.integer(concept_set), collapse = ", ")
    c_filter <- sprintf("AND de.drug_concept_id IN (%s)", c_str)
  }

  sql <- sprintf("
    WITH cohort_windows AS (
        SELECT DISTINCT
            CAST(\"%s\" AS BIGINT) AS person_id,
            CAST(\"%s\" AS DATE) AS index_date,
            CAST(\"%s\" AS DATE) - %d AS w_start,
            CAST(\"%s\" AS DATE) + %d AS w_end,
            CAST(date_diff('day', CAST(\"%s\" AS DATE) - %d, CAST(\"%s\" AS DATE) + %d) + 1 AS INTEGER) AS total_days
        FROM %s
    ),
    raw_exp AS (
        SELECT
            cw.person_id,
            cw.index_date,
            cw.w_start,
            cw.w_end,
            cw.total_days,
            GREATEST(cw.w_start, CAST(de.drug_exposure_start_date AS DATE)) AS exp_start,
            LEAST(cw.w_end, CAST(COALESCE(
                de.drug_exposure_end_date,
                de.drug_exposure_start_date + CAST(COALESCE(de.days_supply, 1) - 1 AS INTEGER),
                de.drug_exposure_start_date
            ) AS DATE)) AS exp_end,
            CAST(COALESCE(de.days_supply, 1) AS INTEGER) AS days_supply
        FROM cohort_windows cw
        JOIN %s de ON de.person_id = cw.person_id
        WHERE de.drug_concept_id IS NOT NULL %s
          AND CAST(de.drug_exposure_start_date AS DATE) <= cw.w_end
          AND CAST(COALESCE(
                de.drug_exposure_end_date,
                de.drug_exposure_start_date + CAST(COALESCE(de.days_supply, 1) - 1 AS INTEGER),
                de.drug_exposure_start_date
            ) AS DATE) >= cw.w_start
    ),
    valid_exp AS (
        SELECT * FROM raw_exp WHERE exp_start <= exp_end
    ),
    ordered_exp AS (
        SELECT
            person_id,
            index_date,
            w_start,
            w_end,
            total_days,
            exp_start,
            exp_end,
            days_supply,
            MAX(exp_end) OVER (
                PARTITION BY person_id, index_date
                ORDER BY exp_start, exp_end
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ) AS prev_max_end
        FROM valid_exp
    ),
    flagged_exp AS (
        SELECT
            person_id,
            index_date,
            w_start,
            w_end,
            total_days,
            exp_start,
            exp_end,
            days_supply,
            CASE
                WHEN prev_max_end IS NULL OR exp_start > prev_max_end + 1 THEN 1
                ELSE 0
            END AS is_new_block
        FROM ordered_exp
    ),
    grouped_exp AS (
        SELECT
            person_id,
            index_date,
            w_start,
            w_end,
            total_days,
            exp_start,
            exp_end,
            days_supply,
            SUM(is_new_block) OVER (
                PARTITION BY person_id, index_date
                ORDER BY exp_start, exp_end
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            ) AS block_id
        FROM flagged_exp
    ),
    merged_blocks AS (
        SELECT
            person_id,
            index_date,
            w_start,
            w_end,
            total_days,
            block_id,
            date_diff('day', MIN(exp_start), MAX(exp_end)) + 1 AS block_covered_days,
            SUM(days_supply) AS block_days_supply
        FROM grouped_exp
        GROUP BY person_id, index_date, w_start, w_end, total_days, block_id
    ),
    patient_adherence AS (
        SELECT
            person_id,
            index_date,
            w_start,
            w_end,
            total_days,
            SUM(block_covered_days) AS covered_days,
            SUM(block_days_supply) AS total_supply_days
        FROM merged_blocks
        GROUP BY person_id, index_date, w_start, w_end, total_days
    )
    SELECT
        cw.person_id,
        cw.index_date,
        cw.w_start AS window_start,
        cw.w_end AS window_end,
        COALESCE(pa.covered_days, 0) AS covered_days,
        cw.total_days,
        ROUND(CAST(COALESCE(pa.covered_days, 0) AS DOUBLE) / GREATEST(1, cw.total_days), 4) AS pdc,
        ROUND(CAST(COALESCE(pa.total_supply_days, 0) AS DOUBLE) / GREATEST(1, cw.total_days), 4) AS mpr,
        CASE WHEN ROUND(CAST(COALESCE(pa.covered_days, 0) AS DOUBLE) / GREATEST(1, cw.total_days), 4) >= 0.80 THEN 1 ELSE 0 END AS is_adherent_80
    FROM cohort_windows cw
    LEFT JOIN patient_adherence pa ON pa.person_id = cw.person_id AND pa.index_date = cw.index_date
    ORDER BY cw.person_id, cw.index_date
  ", pcol, icol, anchor_col, as.integer(lookback_days), anchor_col, as.integer(lookahead_days),
     anchor_col, as.integer(lookback_days), anchor_col, as.integer(lookahead_days),
     cohort_table, drug_exposure_table, c_filter)

  DBI::dbGetQuery(con, sql)
}


