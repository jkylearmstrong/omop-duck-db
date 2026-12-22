#' Native CIRCE / Atlas JSON-to-DuckDB Vectorized SQL Compiler
#'
#' Parses OHDSI CIRCE cohort definition JSON directly into vectorized DuckDB SQL
#' CTEs without requiring Java, rJava, CirceR, or SqlRender.
#'
#' @docType class
#' @name circe
NULL

.DOMAIN_TABLE_MAP <- list(
  ConditionOccurrence = list(
    table = "condition_occurrence",
    concept_col = "condition_concept_id",
    date_col = "condition_start_date",
    end_date_col = "COALESCE(condition_end_date, condition_start_date + INTERVAL '1' DAY)"
  ),
  DrugExposure = list(
    table = "drug_exposure",
    concept_col = "drug_concept_id",
    date_col = "drug_exposure_start_date",
    end_date_col = "COALESCE(drug_exposure_end_date, drug_exposure_start_date + INTERVAL (days_supply) DAY, drug_exposure_start_date + INTERVAL '1' DAY)"
  ),
  ProcedureOccurrence = list(
    table = "procedure_occurrence",
    concept_col = "procedure_concept_id",
    date_col = "procedure_date",
    end_date_col = "procedure_date + INTERVAL '1' DAY"
  ),
  VisitOccurrence = list(
    table = "visit_occurrence",
    concept_col = "visit_concept_id",
    date_col = "visit_start_date",
    end_date_col = "visit_end_date"
  ),
  Measurement = list(
    table = "measurement",
    concept_col = "measurement_concept_id",
    date_col = "measurement_date",
    end_date_col = "measurement_date + INTERVAL '1' DAY"
  ),
  # an event ends the day after it starts when the table has no end date (the ATLAS convention)
  Observation = list(
    table = "observation",
    concept_col = "observation_concept_id",
    date_col = "observation_date",
    end_date_col = "observation_date + INTERVAL '1' DAY"
  ),
  DeviceExposure = list(
    table = "device_exposure",
    concept_col = "device_concept_id",
    date_col = "device_exposure_start_date",
    end_date_col = "COALESCE(device_exposure_end_date, device_exposure_start_date + INTERVAL '1' DAY)"
  ),
  Death = list(
    table = "death",
    concept_col = "cause_concept_id",
    date_col = "death_date",
    end_date_col = "death_date + INTERVAL '1' DAY"
  )
)

.parse_op <- function(op_str) {
  op_clean <- tolower(trimws(as.character(op_str)))
  mapping <- list(
    "gte" = ">=", ">=" = ">=",
    "gt" = ">", ">" = ">",
    "lte" = "<=", "<=" = "<=",
    "lt" = "<", "<" = "<",
    "eq" = "=", "=" = "=", "==" = "=",
    "neq" = "!=", "!=" = "!=", "!eq" = "!=",
    "bt" = "bt", "!bt" = "!bt"
  )
  res <- mapping[[op_clean]]
  if (is.null(res)) stop(sprintf("Circe numeric operator '%s' is not supported by the native compiler.", op_str), call. = FALSE)
  res
}

.compile_numeric_filter <- function(col_expr, filter_dict) {
  if (!is.list(filter_dict)) {
    val_num <- suppressWarnings(as.numeric(filter_dict))
    if (!is.na(val_num)) {
      return(sprintf("%s = %s", col_expr, val_num))
    }
    return(sprintf("%s = '%s'", col_expr, as.character(filter_dict)))
  }
  op <- .parse_op(filter_dict$Op %||% "eq")
  if (op %in% c("bt", "!bt")) {
    val <- as.numeric(filter_dict$Value %||% 0)
    ext <- as.numeric(filter_dict$Extent %||% val)
    return(sprintf("%s %sBETWEEN %s AND %s", col_expr, if (op == "!bt") "NOT " else "", val, ext))
  }
  if (!is.null(filter_dict$Value)) {
    val <- as.numeric(filter_dict$Value)
    return(sprintf("%s %s %s", col_expr, op, val))
  }
  "1=1"
}

.compile_window_bound <- function(bound_dict, index_date = "p.event_start_date") {
  if (is.null(bound_dict) || !is.list(bound_dict)) return(NULL)
  days <- bound_dict$Days
  if (is.null(days)) return(NULL)
  coeff <- as.integer(bound_dict$Coeff %||% 1L)
  offset <- as.integer(days) * coeff
  if (offset == 0L) {
    index_date
  } else if (offset > 0L) {
    sprintf("%s + INTERVAL '%d' DAY", index_date, offset)
  } else {
    sprintf("%s - INTERVAL '%d' DAY", index_date, abs(offset))
  }
}

# attributes of a domain criterion the compiler evaluates; any other attribute that is set would narrow the official cohort
.SUPPORTED_ATTRS <- c("CodesetId", "ValueAsNumber", "First", "ConditionTypeExclude", "DrugTypeExclude", "MeasurementTypeExclude",
                      "ProcedureTypeExclude", "ObservationTypeExclude", "VisitTypeExclude", "DeviceTypeExclude", "Unit",
                      "ConditionSourceConcept", "DrugSourceConcept", "ProcedureSourceConcept", "VisitSourceConcept", "MeasurementSourceConcept",
                      "ObservationSourceConcept", "DeviceSourceConcept")
# per domain: the key column (to order events), the source-concept column and the attribute that filters on it
.DOMAIN_EXTRA <- list(
  ConditionOccurrence = c("condition_occurrence_id", "condition_source_concept_id", "ConditionSourceConcept"),
  DrugExposure = c("drug_exposure_id", "drug_source_concept_id", "DrugSourceConcept"),
  ProcedureOccurrence = c("procedure_occurrence_id", "procedure_source_concept_id", "ProcedureSourceConcept"),
  VisitOccurrence = c("visit_occurrence_id", "visit_source_concept_id", "VisitSourceConcept"),
  Measurement = c("measurement_id", "measurement_source_concept_id", "MeasurementSourceConcept"),
  Observation = c("observation_id", "observation_source_concept_id", "ObservationSourceConcept"),
  DeviceExposure = c("device_exposure_id", "device_source_concept_id", "DeviceSourceConcept"),
  Death = c(NA_character_, NA_character_, NA_character_)
)
.GROUP_TYPES <- c("ALL", "ANY", "AT_LEAST", "AT_MOST")

# attributes the compiler evaluates on an entry event (primary criterion) but not on an inclusion-rule criterion
.PRIMARY_ONLY_ATTRS <- c("Age", "DateAdjustment", "CorrelatedCriteria")

.circe_empty <- function(v) is.null(v) || identical(v, FALSE) || identical(v, "") || (is.list(v) && length(v) == 0L)

# The table, or with `First` the earliest event of the person among those in the criterion's concept set (ATLAS takes the first event
# before the window and before the other attributes: a person whose first measurement has the wrong unit does not qualify).
.event_relation <- function(domain_key, cfg, c_item, cdm_schema) {
  tbl <- sprintf("%s.%s", cdm_schema, cfg$table)
  if (!isTRUE(c_item$First)) return(tbl)
  pk <- .DOMAIN_EXTRA[[domain_key]][[1]]
  ord <- paste0("t.", cfg$date_col, if (!is.na(pk)) paste0(", t.", pk) else "")
  where <- if (!is.null(c_item$CodesetId)) {
    sprintf("WHERE t.%s IN (SELECT concept_id FROM _cs_resolved WHERE codeset_id = %d) ", cfg$concept_col, as.integer(c_item$CodesetId))
  } else ""
  sprintf("(SELECT t.* FROM %s t %sQUALIFY ROW_NUMBER() OVER (PARTITION BY t.person_id ORDER BY %s) = 1)", tbl, where, ord)
}

# SQL conditions on the event alias e for the value, unit and source-concept attributes.
.attr_conditions <- function(domain_key, c_item) {
  conds <- character(0)
  if (!is.null(c_item$ValueAsNumber) && !.circe_empty(c_item$ValueAsNumber)) conds <- c(conds, .compile_numeric_filter("e.value_as_number", c_item$ValueAsNumber))
  units <- unlist(lapply(c_item$Unit %||% list(), function(u) if (is.list(u)) (u$CONCEPT_ID %||% u$concept_id) else NULL))
  if (length(units)) conds <- c(conds, sprintf("e.unit_concept_id IN (%s)", paste(sprintf("%.0f", as.numeric(units)), collapse = ", ")))
  ex <- .DOMAIN_EXTRA[[domain_key]]
  if (!is.null(ex) && !is.na(ex[[3]]) && !is.null(c_item[[ex[[3]]]])) {
    conds <- c(conds, sprintf("e.%s IN (SELECT concept_id FROM _cs_resolved WHERE codeset_id = %d)", ex[[2]], as.integer(c_item[[ex[[3]]]])))
  }
  conds
}

# A criteria group (an inclusion rule's expression, the CorrelatedCriteria of an entry event, AdditionalCriteria), with its subgroups.
.check_group_supported <- function(expr, where) {
  gtype <- toupper(expr$Type %||% "ALL")
  if (!(gtype %in% .GROUP_TYPES)) stop(sprintf("%s: group type '%s' is not supported.", where, expr$Type), call. = FALSE)
  if (gtype %in% c("AT_LEAST", "AT_MOST") && is.null(expr$Count)) stop(sprintf("%s: a %s group needs a Count.", where, gtype), call. = FALSE)
  for (k in seq_along(expr$Groups %||% list())) .check_group_supported(expr$Groups[[k]], sprintf("%s group %d", where, k))
}

.check_criteria_supported <- function(item, where, primary = FALSE) {
  set <- names(item)[!vapply(item, .circe_empty, logical(1))]
  extra <- setdiff(set, if (primary) c(.SUPPORTED_ATTRS, .PRIMARY_ONLY_ATTRS) else .SUPPORTED_ATTRS)
  if (length(extra)) {
    stop(sprintf("%s: criterion attribute(s) %s are not supported by the native compiler; run this definition with CirceR + CohortGenerator.",
                 where, paste(sort(extra), collapse = ", ")), call. = FALSE)
  }
  if (primary) {
    adj <- item$DateAdjustment %||% list()
    for (key in c("StartWith", "EndWith")) {
      if (!is.null(adj[[key]]) && !(toupper(adj[[key]]) %in% c("START_DATE", "END_DATE")))
        stop(sprintf("%s: DateAdjustment %s '%s' is not supported by the native compiler.", where, key, adj[[key]]), call. = FALSE)
    }
    if (!.circe_empty(item$CorrelatedCriteria)) .check_group_supported(item$CorrelatedCriteria, paste(where, "CorrelatedCriteria"))
  }
}

.check_wrapper_supported <- function(w, where) {
  if (!is.list(w)) return(invisible())
  if (isTRUE(w$RestrictVisit)) stop(sprintf("%s: RestrictVisit is not supported by the native compiler.", where), call. = FALSE)
  if (isTRUE(w$Occurrence$IsDistinct)) stop(sprintf("%s: distinct-count occurrences are not supported by the native compiler.", where), call. = FALSE)
  if (!.circe_empty(w$EndWindow)) stop(sprintf("%s: EndWindow is not supported by the native compiler.", where), call. = FALSE)
  if (isTRUE(w$StartWindow$UseIndexEnd) || isTRUE(w$StartWindow$UseEventEnd)) {
    stop(sprintf("%s: windows anchored on the index or event end are not supported by the native compiler.", where), call. = FALSE)
  }
  crit <- w$Criteria %||% w
  for (key in intersect(names(crit), names(.DOMAIN_TABLE_MAP))) {
    if (is.list(crit[[key]])) .check_criteria_supported(crit[[key]], paste(where, key))
  }
}

# SQL condition (on the alias p with subject_id and event_start_date) of a criteria group, or NULL when it has none. ALL / ANY combine the
# criteria and the subgroups with AND / OR; AT_LEAST / AT_MOST count how many hold.
.compile_group <- function(expr, cdm_schema) {
  group_type <- toupper(expr$Type %||% "ALL")
  clauses <- character(0)
  for (crit_wrapper in expr$CriteriaList %||% list()) {
    c_sql <- .compile_criteria(crit_wrapper, cdm_schema = cdm_schema)
    if (!is.null(c_sql) && nzchar(c_sql)) clauses <- c(clauses, c_sql)
  }
  # ATLAS puts age / gender conditions of a rule in DemographicCriteriaList (evaluated on the entry date)
  for (demo in expr$DemographicCriteriaList %||% list()) {
    c_sql <- .compile_criteria(list(Criteria = list(DemographicCriteria = demo)), cdm_schema = cdm_schema)
    if (!is.null(c_sql) && nzchar(c_sql)) clauses <- c(clauses, c_sql)
  }
  for (sub in expr$Groups %||% list()) {
    g_sql <- .compile_group(sub, cdm_schema)
    if (!is.null(g_sql)) clauses <- c(clauses, g_sql)
  }
  if (!length(clauses)) return(NULL)
  if (group_type %in% c("AT_LEAST", "AT_MOST")) {
    total <- paste(sprintf("(CASE WHEN %s THEN 1 ELSE 0 END)", clauses), collapse = " + ")
    return(sprintf("(\n                (%s) %s %d\n            )", total, if (group_type == "AT_LEAST") ">=" else "<=", as.integer(expr$Count)))
  }
  join_op <- if (group_type == "ALL") " AND\n                " else " OR\n                "
  sprintf("(\n                %s\n            )", paste(clauses, collapse = join_op))
}

# One SELECT (subject_id, event_start_date, event_end_date, criteria_type) per criterion: entry events and censoring events.
.event_selects <- function(crit_list, cdm_schema) {
  selects <- character(0)
  for (crit in crit_list) {
    for (dom_key in names(.DOMAIN_TABLE_MAP)) {
      if (!is.null(crit[[dom_key]])) {
        c_item <- crit[[dom_key]]
        codeset_id <- c_item$CodesetId
        cfg <- .DOMAIN_TABLE_MAP[[dom_key]]
        pk <- .DOMAIN_EXTRA[[dom_key]][[1]]
        event_id <- paste0("e.", if (is.na(pk)) "person_id" else pk)   # breaks ties on the date, as in CirceR

        cs_join <- if (!is.null(codeset_id)) {
          sprintf("JOIN _cs_resolved cs ON e.%s = cs.concept_id AND cs.codeset_id = %d", cfg$concept_col, as.integer(codeset_id))
        } else ""

        # DateAdjustment moves the event's start / end onto its start or end date plus an offset (ATLAS: an index on discharge)
        adj <- c_item$DateAdjustment %||% list()
        src <- c(START_DATE = sprintf("CAST(e.%s AS DATE)", cfg$date_col), END_DATE = sprintf("CAST(%s AS DATE)", cfg$end_date_col))
        start_expr <- src[["START_DATE"]]
        end_expr_ev <- src[["END_DATE"]]
        if (!.circe_empty(adj)) {
          start_expr <- sprintf("CAST(%s + INTERVAL '%d' DAY AS DATE)", src[[toupper(adj$StartWith %||% "START_DATE")]], as.integer(adj$StartOffset %||% 0L))
          end_expr_ev <- sprintf("CAST(%s + INTERVAL '%d' DAY AS DATE)", src[[toupper(adj$EndWith %||% "END_DATE")]], as.integer(adj$EndOffset %||% 0L))
        }
        # a measurement entry event can carry a value filter (e.g. HbA1c >= 6.5); Age is the year of the (adjusted) start date
        # minus the year of birth, as in ATLAS
        filters <- .attr_conditions(dom_key, c_item)
        if (!.circe_empty(adj)) filters <- c(filters, sprintf("%s >= %s", end_expr_ev, start_expr))  # as in CirceR
        person_join <- ""
        if (!.circe_empty(c_item$Age)) {
          person_join <- sprintf("JOIN %s.person per ON per.person_id = e.person_id", cdm_schema)
          filters <- c(filters, .compile_numeric_filter(sprintf("(year(%s) - per.year_of_birth)", start_expr), c_item$Age))
        }
        value_where <- if (length(filters)) paste("WHERE", paste(filters, collapse = " AND ")) else ""
        # CorrelatedCriteria qualify the entry event itself, before the primary limit, so the limit picks the earliest event that qualifies
        corr_sql <- if (!.circe_empty(c_item$CorrelatedCriteria)) .compile_group(c_item$CorrelatedCriteria, cdm_schema) else NULL
        corr_where <- if (!is.null(corr_sql)) paste("WHERE", corr_sql) else ""

        selects <- c(selects, sprintf("
          SELECT p.subject_id, p.event_id, p.event_start_date, p.event_end_date, p.criteria_type
          FROM (
            SELECT
              e.person_id AS subject_id,
              %s AS event_id,
              %s AS event_start_date,
              %s AS event_end_date,
              '%s' AS criteria_type
            FROM %s e
            %s
            %s
            %s
          ) p
          %s
        ", event_id, start_expr, end_expr_ev, dom_key, .event_relation(dom_key, cfg, c_item, cdm_schema), cs_join, person_join, value_where, corr_where))
      }
    }
  }
  selects
}

# Whether every censoring criterion can be evaluated (an event of this kind ends the cohort period).
.censoring_supported <- function(data) {
  tryCatch({
    for (crit in data$CensoringCriteria) {
      for (key in names(crit)) {
        if (!(key %in% names(.DOMAIN_TABLE_MAP))) return(FALSE)
        .check_criteria_supported(crit[[key]], paste("censoring criterion", key), primary = TRUE)
      }
    }
    .event_selects(data$CensoringCriteria, "main")
    TRUE
  }, error = function(e) FALSE)
}

# Raises for constructs that change WHO is in the cohort and that this compiler does not evaluate (silently dropping them gave
# larger cohorts than ATLAS); warns for constructs that only change the end dates.
.check_definition_supported <- function(data) {
  if (!.circe_empty(data$AdditionalCriteria)) .check_group_supported(data$AdditionalCriteria, "AdditionalCriteria")
  for (cs in data$ConceptSets %||% list()) {
    for (item in cs$expression$items %||% list()) {
      if (isTRUE(item$includeMapped)) stop(sprintf("concept set '%s': includeMapped is not supported by the native compiler.", cs$name %||% ""), call. = FALSE)
    }
  }
  for (rule in data$InclusionRules %||% list()) {
    .check_group_supported(rule$expression %||% list(), sprintf("inclusion rule '%s'", rule$name %||% ""))
  }
  for (crit in data$PrimaryCriteria$CriteriaList %||% list()) {
    if (!length(intersect(names(crit), names(.DOMAIN_TABLE_MAP)))) {
      stop(sprintf("primary criterion type %s is not supported by the native compiler; supported: %s.",
                   paste(sort(names(crit)), collapse = "/"), paste(sort(names(.DOMAIN_TABLE_MAP)), collapse = ", ")), call. = FALSE)
    }
    for (key in intersect(names(crit), names(.DOMAIN_TABLE_MAP))) {
      if (is.list(crit[[key]])) .check_criteria_supported(crit[[key]], paste("primary criterion", key), primary = TRUE)
    }
  }
  if (!is.null(data$CensorWindow$StartDate) || !is.null(data$CensorWindow$EndDate)) {
    stop("CensorWindow is not supported by the native compiler.", call. = FALSE)
  }
  notes <- character(0)
  strat <- data$EndStrategy %||% list()
  if ("CustomEra" %in% names(strat) && is.null(strat$CustomEra$DrugCodesetId)) stop("EndStrategy CustomEra needs a DrugCodesetId.", call. = FALSE)
  if (length(strat) && !any(c("DateOffset", "CustomEra") %in% names(strat))) notes <- c(notes, paste("EndStrategy", paste(names(strat), collapse = "/")))
  if (!.circe_empty(data$CensoringCriteria) && !.censoring_supported(data)) notes <- c(notes, "CensoringCriteria")
  if (!(data$ExpressionLimit$Type %||% "All") %in% c("All", "First")) notes <- c(notes, "ExpressionLimit Last")
  if (length(notes)) {
    warning("native Circe compiler: ", paste(notes, collapse = ", "), " not applied; subject_id follows the definition but cohort_end_date (and so the era collapse and cohort_start_date of repeated entries) is the entry event's end date.", call. = FALSE)
  }
  invisible()
}

.compile_criteria <- function(crit_wrapper, cdm_schema = "main") {
  .check_wrapper_supported(crit_wrapper, "inclusion criterion")
  crit <- crit_wrapper$Criteria %||% crit_wrapper
  start_win <- crit_wrapper$StartWindow %||% list()
  occ <- crit_wrapper$Occurrence %||% list()
  occ_type <- as.integer(occ$Type %||% 2L)
  occ_count <- as.integer(occ$Count %||% 1L)

  # 1. DemographicCriteria
  if (!is.null(crit$DemographicCriteria)) {
    demo <- crit$DemographicCriteria
    demo_conds <- "per.person_id = p.subject_id"
    if (!is.null(demo$Age)) {
      age_expr <- sprintf("date_diff('year', make_date(per.year_of_birth, COALESCE(per.month_of_birth, 1), COALESCE(per.day_of_birth, 1)), p.event_start_date)")
      demo_conds <- c(demo_conds, .compile_numeric_filter(age_expr, demo$Age))
    }
    if (!is.null(demo$Gender)) {
      g_items <- demo$Gender
      g_cids <- integer(0)
      if (is.list(g_items)) {
        for (g in g_items) {
          if (is.list(g)) {
            cid <- g$CONCEPT_ID %||% g$concept_id
            if (!is.null(cid)) g_cids <- c(g_cids, as.integer(cid))
          } else {
            g_cids <- c(g_cids, as.integer(g))
          }
        }
      } else {
        g_cids <- as.integer(g_items)
      }
      if (length(g_cids) > 0) {
        demo_conds <- c(demo_conds, sprintf("per.gender_concept_id IN (%s)", paste(g_cids, collapse = ", ")))
      }
    }
    subquery <- sprintf("SELECT 1 FROM %s.person per WHERE %s", cdm_schema, paste(demo_conds, collapse = " AND "))
    if ((occ_type == 0L && occ_count == 0L) || (occ_type == 1L && occ_count == 0L)) {
      return(sprintf("NOT EXISTS (%s)", subquery))
    }
    return(sprintf("EXISTS (%s)", subquery))
  }

  # 2. Clinical Domain Criteria
  for (domain_key in names(.DOMAIN_TABLE_MAP)) {
    if (!is.null(crit[[domain_key]])) {
      c_item <- crit[[domain_key]]
      cfg <- .DOMAIN_TABLE_MAP[[domain_key]]
      tbl <- cfg$table
      c_col <- cfg$concept_col
      d_col <- cfg$date_col

      conds <- "e.person_id = p.subject_id"
      codeset_id <- c_item$CodesetId
      if (!is.null(codeset_id)) {
        conds <- c(conds, sprintf("e.%s IN (SELECT concept_id FROM _cs_resolved WHERE codeset_id = %d)", c_col, as.integer(codeset_id)))
      }

      if (!isTRUE(crit_wrapper$IgnoreObservationPeriod)) {
        conds <- c(conds, sprintf("EXISTS (SELECT 1 FROM %s.observation_period o WHERE o.person_id = p.subject_id AND o.observation_period_start_date <= p.event_start_date AND o.observation_period_end_date >= p.event_start_date AND CAST(e.%s AS DATE) BETWEEN o.observation_period_start_date AND o.observation_period_end_date)", cdm_schema, d_col))
      }
      start_bound <- .compile_window_bound(start_win$Start)
      end_bound <- .compile_window_bound(start_win$End)
      if (!is.null(start_bound)) {
        conds <- c(conds, sprintf("CAST(e.%s AS DATE) >= %s", d_col, start_bound))
      }
      if (!is.null(end_bound)) {
        conds <- c(conds, sprintf("CAST(e.%s AS DATE) <= %s", d_col, end_bound))
      }

      conds <- c(conds, .attr_conditions(domain_key, c_item))
      rel <- .event_relation(domain_key, cfg, c_item, cdm_schema)

      where_clause <- paste(conds, collapse = " AND ")
      subquery <- sprintf("SELECT 1 FROM %s e WHERE %s", rel, where_clause)

      if ((occ_type == 0L && occ_count == 0L) || (occ_type == 1L && occ_count == 0L)) {
        return(sprintf("NOT EXISTS (%s)", subquery))
      } else if (occ_type == 2L && occ_count <= 1L) {
        return(sprintf("EXISTS (%s)", subquery))
      } else if (occ_type == 2L) {
        return(sprintf("(SELECT COUNT(*) FROM %s e WHERE %s) >= %d", rel, where_clause, occ_count))
      } else if (occ_type == 0L) {
        return(sprintf("(SELECT COUNT(*) FROM %s e WHERE %s) = %d", rel, where_clause, occ_count))
      } else if (occ_type == 1L) {
        return(sprintf("(SELECT COUNT(*) FROM %s e WHERE %s) <= %d", rel, where_clause, occ_count))
      }
    }
  }
  stop(sprintf("criterion type %s is not supported by the native compiler; supported: %s and DemographicCriteria.",
               paste(sort(names(crit)), collapse = "/"), paste(sort(names(.DOMAIN_TABLE_MAP)), collapse = ", ")), call. = FALSE)
}

#' Compile CIRCE JSON to Vectorized DuckDB SQL
#'
#' Evaluates a SUBSET of Circe, in the ATLAS order: entry events of the Condition, Drug, Procedure, Visit, Measurement,
#' Observation and Device domains (concept sets with descendants and exclusions, `ValueAsNumber`), the observation window,
#' the primary limit, inclusion rules (windows, occurrence counts, age and gender), `ExpressionLimit`, the end
#' (`DateOffset`, `CustomEra`, censoring events or the end of the observation period) and the era collapse. Constructs that would change who is in the cohort (`AdditionalCriteria`, `includeMapped`,
#' nested groups, unevaluated criterion attributes, unknown operators) are an error; a censoring criterion that cannot be evaluated
#' only changes end dates and warns. For other definitions use CirceR + CohortGenerator.
#'
#' @param circe_json JSON character string, parsed list, or file path.
#' @param target_cohort_id Target cohort definition id (default 1).
#' @param cdm_schema CDM schema name (default `"main"`).
#' @param stage `NULL` (the cohort), or `"_primary_events_raw"` (entry events), `"_primary_limited"` (inside the observation window, after the
#'   primary limit) or `"_primary_qualified"` (after the inclusion rules): returns `subject_id, event_start_date` of that step. [explain_cohort_gaps()] uses it.
#' @return SQL character string.
#' @export
compile_circe_to_duckdb <- function(circe_json,
                                    target_cohort_id = 1L,
                                    cdm_schema = "main",
                                    stage = NULL) {
  if (!is.null(stage) && !(stage %in% c("_primary_events_raw", "_primary_limited", "_primary_qualified"))) {
    stop(sprintf("unknown stage '%s'", stage), call. = FALSE)
  }
  data <- if (is.character(circe_json) && file.exists(circe_json)) {
    jsonlite::fromJSON(circe_json, simplifyVector = FALSE)
  } else if (is.character(circe_json)) {
    jsonlite::fromJSON(circe_json, simplifyVector = FALSE)
  } else if (is.list(circe_json)) {
    circe_json
  } else {
    stop("`circe_json` must be a JSON string, list, or file path.", call. = FALSE)
  }

  .check_definition_supported(data)

  # Concept Sets
  cs_list <- data$ConceptSets %||% list()
  cs_unions <- character(0)
  for (cs in cs_list) {
    cs_id <- as.integer(cs$id %||% 0L)
    items <- cs$expression$items %||% list()
    included <- character(0)
    excluded <- character(0)
    for (item in items) {
      cid <- as.integer(item$concept$CONCEPT_ID %||% item$concept$concept_id %||% 0L)
      # the concept itself, plus its descendants when includeDescendants (includeMapped is not supported)
      sel <- sprintf("SELECT %d AS concept_id", cid)
      if (isTRUE(item$includeDescendants)) {
        sel <- paste0(sel, sprintf(" UNION SELECT descendant_concept_id FROM %s.concept_ancestor WHERE ancestor_concept_id = %d",
                                   cdm_schema, cid), " AND descendant_concept_id NOT IN (SELECT concept_id FROM _cs_retired)")
      }
      if (isTRUE(item$isExcluded)) excluded <- c(excluded, sel) else included <- c(included, sel)
    }
    if (!length(included)) next
    body <- paste(included, collapse = " UNION ")
    if (length(excluded)) {
      # ATLAS semantics: excluded items (and their descendants) are removed from the set
      body <- sprintf("SELECT concept_id FROM (%s) WHERE concept_id NOT IN (%s)", body, paste(excluded, collapse = " UNION "))
    }
    cs_unions <- c(cs_unions, sprintf("SELECT %d AS codeset_id, concept_id FROM (%s)", cs_id, body))
  }

  cs_sql <- if (length(cs_unions) > 0) paste(cs_unions, collapse = " UNION ALL\n    ") else "SELECT 0 AS codeset_id, 0 AS concept_id WHERE 1=0"

  # Primary Criteria
  primary_crit <- data$PrimaryCriteria %||% list()
  crit_list <- primary_crit$CriteriaList %||% list()
  obs_win <- primary_crit$ObservationWindow %||% list()
  prior_days <- as.integer(obs_win$PriorDays %||% 0L)
  post_days <- as.integer(obs_win$PostDays %||% 0L)

  primary_selects <- .event_selects(crit_list, cdm_schema)

  if (length(primary_selects) == 0) {
    primary_selects <- sprintf("
      SELECT
        person_id AS subject_id,
        visit_occurrence_id AS event_id,
        visit_start_date AS event_start_date,
        visit_end_date AS event_end_date,
        'VisitOccurrence' AS criteria_type
      FROM %s.visit_occurrence
    ", cdm_schema)
  }

  primary_union <- paste(primary_selects, collapse = " UNION ALL\n")

  # an entry event must fall in an observation period (with the required days before and after), as in ATLAS
  obs_filter <- sprintf("
      JOIN %s.observation_period op
        ON op.person_id = p.subject_id
       AND op.observation_period_start_date <= p.event_start_date - INTERVAL '%d' DAY
       AND op.observation_period_end_date >= p.event_start_date + INTERVAL '%d' DAY
    ", cdm_schema, prior_days, post_days)

  limit_rule <- tolower(primary_crit$PrimaryCriteriaLimit$Type %||% "all")
  order_clause <- if (limit_rule == "first") {
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY p.subject_id ORDER BY p.event_start_date, p.event_id) = 1"
  } else ""

  # 5. Inclusion Rules
  inclusion_rules <- data$InclusionRules %||% list()
  rule_clauses <- character(0)
  # AdditionalCriteria filter the entry events after the primary limit (verified against CirceR), before the inclusion rules
  if (!.circe_empty(data$AdditionalCriteria)) {
    add_sql <- .compile_group(data$AdditionalCriteria, cdm_schema)
    if (!is.null(add_sql)) rule_clauses <- c(rule_clauses, add_sql)
  }
  for (rule in inclusion_rules) {
    rule_sql <- .compile_group(rule$expression %||% list(), cdm_schema)
    if (!is.null(rule_sql)) rule_clauses <- c(rule_clauses, rule_sql)
  }

  inc_filter <- if (length(rule_clauses) > 0) {
    paste0("WHERE ", paste(rule_clauses, collapse = " AND\n          "))
  } else ""
  # ATLAS order: observation window, then the primary-criteria limit, then the inclusion rules, then the expression limit
  # (one entry event per person), the end dates and the era collapse (QualifiedLimit is a legacy field that CirceR does not apply)
  expression_clause <- if (identical(data$ExpressionLimit$Type %||% "All", "First")) {
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY subject_id ORDER BY event_start_date, event_id) = 1"
  } else ""
  era_pad <- as.integer(data$CollapseSettings$EraPad %||% 0L)
  # The end of an entry event is the earliest of: the end of its observation period, the EndStrategy date and the first censoring
  # event. A date before the entry (or a missing one) does not count, as in CirceR.
  strategy <- data$EndStrategy %||% list()
  offset <- strategy$DateOffset
  custom <- strategy$CustomEra
  ends <- character(0)
  end_ctes <- ""
  end_joins <- ""
  if (!is.null(offset)) {
    base <- if (tolower(offset$DateField %||% "StartDate") == "startdate") "event_start_date" else "event_end_date"
    ends <- sprintf("CAST(q.%s + INTERVAL '%d' DAY AS DATE)", base, as.integer(offset$Offset %||% 0L))
  } else if (!is.null(custom)) {
    # CustomEra: exposures to the concept set (standard or source concept) at most GapDays apart are one era; the entry event ends
    # with the era it falls in, plus Offset days
    gap <- as.integer(custom$GapDays %||% 0L)
    exposure_end <- if (!is.null(custom$DaysSupplyOverride)) {
      sprintf("drug_exposure_start_date + INTERVAL '%d' DAY", as.integer(custom$DaysSupplyOverride))
    } else .DOMAIN_TABLE_MAP$DrugExposure$end_date_col
    codes <- sprintf("(SELECT concept_id FROM _cs_resolved WHERE codeset_id = %d)", as.integer(custom$DrugCodesetId))
    end_ctes <- sprintf("
    _custom_exposures AS (
        SELECT person_id, CAST(drug_exposure_start_date AS DATE) AS s, CAST(%s AS DATE) + %d AS e
        FROM %s.drug_exposure
        WHERE (drug_concept_id IN %s OR drug_source_concept_id IN %s)
          AND person_id IN (SELECT subject_id FROM _entries)
    ),
    _custom_flagged AS (
        SELECT *, CASE WHEN MAX(e) OVER (PARTITION BY person_id ORDER BY s, e ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) >= s
                       THEN 0 ELSE 1 END AS new_era
        FROM _custom_exposures
    ),
    _custom_eras AS (
        SELECT person_id, MIN(s) AS era_start, MAX(e) - %d AS era_end
        FROM (SELECT *, SUM(new_era) OVER (PARTITION BY person_id ORDER BY s, e) AS era FROM _custom_flagged)
        GROUP BY person_id, era
    ),", exposure_end, as.integer(custom$Offset %||% 0L) + gap, cdm_schema, codes, codes, gap)
    end_joins <- "
        LEFT JOIN _custom_eras ce ON ce.person_id = q.subject_id AND q.event_start_date BETWEEN ce.era_start AND ce.era_end"
    ends <- "ce.era_end"
  } else if (length(strategy)) {
    ends <- "q.event_end_date"                                       # an unknown strategy is not applied (warned)
  }
  if (!.circe_empty(data$CensoringCriteria) && .censoring_supported(data)) {
    end_ctes <- paste0(end_ctes, sprintf("
    _censor_events AS (
        %s
    ),
    _censored AS (
        SELECT q.subject_id, q.event_start_date, MIN(c.event_start_date) AS censor_date
        FROM _entries q JOIN _censor_events c ON c.subject_id = q.subject_id AND c.event_start_date >= q.event_start_date
        GROUP BY ALL
    ),", paste(.event_selects(data$CensoringCriteria, cdm_schema), collapse = " UNION ALL ")))
    end_joins <- paste0(end_joins, "
        LEFT JOIN _censored cn ON cn.subject_id = q.subject_id AND cn.event_start_date = q.event_start_date")
    ends <- c(ends, "cn.censor_date")
  }
  end_expr <- if (!is.null(offset)) {
    # only here the observation period is no fallback: an entry with neither a valid end nor a censoring event is dropped
    censor <- if (length(ends) > 1L) ends[[2]] else "NULL"
    sprintf("CASE WHEN %s >= q.event_start_date THEN LEAST(%s, q.op_end, COALESCE(%s, q.op_end)) WHEN %s <= q.op_end THEN %s END",
            ends[[1]], ends[[1]], censor, censor, censor)
  } else if (length(ends)) {
    sprintf("LEAST(q.op_end, %s)", paste(sprintf("CASE WHEN %s >= q.event_start_date THEN %s ELSE q.op_end END", ends, ends), collapse = ", "))
  } else "q.op_end"                                                  # ATLAS default: the end of the observation period

  sql <- sprintf("
    WITH _cs_retired AS (  -- as in ATLAS, a retired concept counts only when the concept set names it
        SELECT concept_id FROM %s.concept WHERE COALESCE(invalid_reason, '') <> ''
    ),
    _cs_resolved AS (
        %s
    ),
    _primary_events_raw AS (
        %s
    ),
    _primary_limited AS (
        SELECT
            p.subject_id,
            p.event_id,
            p.event_start_date,
            p.event_end_date,
            op.observation_period_end_date AS op_end
        FROM _primary_events_raw p
        %s
        %s
    ),
    _primary_qualified AS (
        SELECT
            p.subject_id,
            p.event_id,
            p.event_start_date,
            p.event_end_date,
            p.op_end
        FROM _primary_limited p
        %s
    ),
    _entries AS (  -- ExpressionLimit
        SELECT * FROM _primary_qualified
        %s
    ),%s
    _events_ended AS (
        SELECT q.subject_id, q.event_start_date AS s, %s AS e
        FROM _entries q%s
    ),
    _era_flagged AS (
        SELECT subject_id, s, e,
               CASE WHEN MAX(e) OVER (PARTITION BY subject_id ORDER BY s, e ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) IS NULL
                      OR s > MAX(e) OVER (PARTITION BY subject_id ORDER BY s, e ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) + INTERVAL '%d' DAY
                    THEN 1 ELSE 0 END AS new_era
        FROM _events_ended WHERE e IS NOT NULL
    ),
    _eras AS (
        SELECT subject_id, MIN(s) AS cohort_start_date, MAX(e) AS cohort_end_date
        FROM (SELECT *, SUM(new_era) OVER (PARTITION BY subject_id ORDER BY s, e) AS era FROM _era_flagged)
        GROUP BY subject_id, era
    )
    SELECT
        %d AS cohort_definition_id,
        subject_id,
        cohort_start_date,
        cohort_end_date
    FROM _eras
    ORDER BY subject_id, cohort_start_date;
  ", cdm_schema, cs_sql, primary_union, obs_filter, order_clause, inc_filter, expression_clause, end_ctes, end_expr, end_joins, era_pad, as.integer(target_cohort_id))

  if (!is.null(stage)) {
    last_id <- utils::tail(gregexpr("AS cohort_definition_id", sql, fixed = TRUE)[[1]], 1)
    sel <- utils::tail(gregexpr("SELECT", substr(sql, 1, last_id), fixed = TRUE)[[1]], 1)
    sql <- paste0(substr(sql, 1, sel - 1), "SELECT DISTINCT subject_id, event_start_date FROM ", stage)
  }
  trimws(sql)
}

#' Execute CIRCE JSON Cohort Directly in DuckDB
#'
#' @param con Active DuckDB connection (DBI::dbConnect).
#' @param circe_json CIRCE JSON string, list, or file path.
#' @param target_cohort_id Target cohort definition id (default 1).
#' @param cohort_table Target cohort table name (default `"cohort"`).
#' @param cdm_schema Schema holding CDM tables (default `"main"`).
#' @return A `data.frame` of resulting cohort records.
#' @examples
#' source(system.file("examples", "small_cdm.R", package = "omopduckdb"))   # small_cdm(): a synthetic database
#' db <- small_cdm()
#' con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
#' # The shipped definition: adults' inpatient stays with a year of prior observation
#' target <- file.path(cohort_definitions_dir(), "target_cohort.circe.json")
#' cohort <- execute_circe_cohort(con, target, target_cohort_id = 7)
#' nrow(cohort)
#' head(cohort)
#' DBI::dbDisconnect(con, shutdown = TRUE)
#' unlink(db)
#' @export
execute_circe_cohort <- function(con,
                                 circe_json,
                                 target_cohort_id = 1L,
                                 cohort_table = "cohort",
                                 cdm_schema = "main") {
  if (!inherits(con, "duckdb_connection")) stop("`con` must be a DuckDB connection.", call. = FALSE)
  sql <- compile_circe_to_duckdb(circe_json, target_cohort_id = target_cohort_id, cdm_schema = cdm_schema)
  DBI::dbExecute(con, sprintf("CREATE TABLE IF NOT EXISTS %s (cohort_definition_id INT, subject_id BIGINT, cohort_start_date DATE, cohort_end_date DATE);", cohort_table))
  DBI::dbExecute(con, sprintf("DELETE FROM %s WHERE cohort_definition_id = %d;", .check_ident(cohort_table, "cohort_table"), as.integer(target_cohort_id)))
  DBI::dbExecute(con, sprintf("INSERT INTO %s %s;", .check_ident(cohort_table, "cohort_table"), sql))
  DBI::dbGetQuery(con, sprintf("SELECT * FROM %s WHERE cohort_definition_id = %d;", cohort_table, as.integer(target_cohort_id)))
}

#' Export CohortFlow to OHDSI Circe JSON
#'
#' @description
#' Translates a `CohortFlow` computable phenotype definition into compliant
#' OHDSI CIRCE JSON specification for round-trip compatibility with OHDSI Atlas
#' and the OHDSI Phenotype Library.
#'
#' @param cohort_flow A `cohort_flow` object or list containing visit concepts and steps.
#' @param cohort_name Display name of the cohort (default `"Consortium Cohort"`).
#' @param cohort_description Optional narrative description.
#' @param output_path Optional file path to write JSON.
#'
#' @return A named list representing the CIRCE JSON structure.
#' @export
export_to_circe_json <- function(cohort_flow,
                                 cohort_name = "Consortium Cohort",
                                 cohort_description = NULL,
                                 output_path = NULL) {
  v_ids <- if (!is.null(cohort_flow$visit_concept_ids)) {
    as.integer(cohort_flow$visit_concept_ids)
  } else {
    c(9201L, 262L)
  }

  visit_items <- lapply(v_ids, function(cid) {
    list(
      concept = list(
        CONCEPT_ID = cid,
        CONCEPT_NAME = sprintf("Encounter Visit Concept %d", cid),
        STANDARD_CONCEPT = "S",
        STANDARD_CONCEPT_CAPTION = "Standard",
        INVALID_REASON = "V",
        INVALID_REASON_CAPTION = "Valid",
        CONCEPT_CODE = as.character(cid),
        DOMAIN_ID = "Visit",
        VOCABULARY_ID = "Visit",
        CONCEPT_CLASS_ID = "Visit"
      ),
      isExcluded = FALSE,
      includeDescendants = TRUE,
      includeMapped = FALSE
    )
  })

  concept_sets <- list(
    list(
      id = 0L,
      name = sprintf("%s - Index Visit Types", cohort_name),
      expression = list(items = visit_items)
    )
  )

  post_d <- if (!is.null(cohort_flow$follow_up_days)) as.integer(cohort_flow$follow_up_days) else 0L
  one_v <- if (!is.null(cohort_flow$one_visit_per_person)) isTRUE(cohort_flow$one_visit_per_person) else FALSE

  primary_criteria <- list(
    CriteriaList = list(
      list(
        VisitOccurrence = list(
          CodesetId = 0L
        )
      )
    ),
    ObservationWindow = list(
      PriorDays = 0L,
      PostDays = post_d
    ),
    PrimaryCriteriaLimit = list(
      Type = if (one_v) "First" else "All"
    )
  )

  steps <- if (!is.null(cohort_flow$steps)) cohort_flow$steps else list()
  inclusion_rules <- list()

  for (idx in seq_along(steps)) {
    st <- steps[[idx]]
    st_name <- if (is.list(st) || is.vector(st)) st[[1]] else sprintf("Step %d", idx)
    st_pred <- if ((is.list(st) || is.vector(st)) && length(st) >= 2) st[[2]] else ""
    pred_l <- tolower(as.character(st_pred))

    rule_crit <- list(
      list(
        VisitOccurrence = list(
          CodesetId = 0L
        ),
        Occurrence = list(Type = 2L, Count = 1L),
        StartWindow = list(
          Start = list(Days = 0L, Coeff = -1L),
          End = list(Days = 0L, Coeff = 1L)
        )
      )
    )

    inclusion_rules[[idx]] <- list(
      name = as.character(st_name),
      description = sprintf("SQL Predicate: %s", as.character(st_pred)),
      expression = list(
        Type = "ALL",
        CriteriaList = rule_crit
      )
    )
  }

  circe_data <- list(
    ConceptSets = concept_sets,
    PrimaryCriteria = primary_criteria,
    InclusionRules = inclusion_rules,
    QualifiedLimit = list(
      Type = if (one_v) "First" else "All"
    ),
    ExpressionType = "SIMPLE_EXPRESSION",
    Title = cohort_name,
    Description = if (!is.null(cohort_description)) cohort_description else sprintf("Exported from omopduckdb cohort_flow (%d inclusion rule(s)).", length(steps))
  )

  if (!is.null(output_path)) {
    json_txt <- jsonlite::toJSON(circe_data, auto_unbox = TRUE, pretty = TRUE)
    writeLines(json_txt, con = output_path)
  }

  circe_data
}

