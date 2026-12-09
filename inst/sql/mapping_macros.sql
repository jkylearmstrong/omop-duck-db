-- Shared OMOP concept-mapping macros, used by both the R and Python PCORnet ETLs
-- so source-code -> standard-concept resolution logic lives in exactly one place.
--
-- Load once per DuckDB connection:
--   R:      dbExecute(con, paste(readLines(here::here("sql/mapping_macros.sql")), collapse = "\n"))
--   Python: con.execute(open("sql/mapping_macros.sql").read())
--
-- Requires the vocabulary tables (concept, concept_relationship, concept_ancestor)
-- to already be loaded -- see R/load_vocabulary.R -- or reachable through an
-- attached vocabulary database (omop_connect()). DuckDB validates the body of some
-- macros when they are *created*: map_to_standard_concept_id() and
-- source_concept_id() cannot be created while the table (or a column) they read is
-- not visible on the connection, whereas descendants_of() / ancestors_of() are
-- created regardless and fail when called without concept_ancestor. Once created,
-- the names are looked up again on every call through the connection's
-- search_path, so the table may live in the primary database or in an attached one.
--
-- Every definition must stay a `CREATE OR REPLACE MACRO` statement: against a
-- read-only database the loaders rewrite it to `CREATE OR REPLACE TEMP MACRO`
-- (load_macros() in Python, load_mapping_macros() in R).

-- Resolve a source vocabulary code (e.g. ICD10CM, RxNorm, LOINC, NDC) to its
-- standard concept_id via the "Maps to" relationship. Returns 0 (unmapped) if
-- no standard mapping exists, matching OMOP's convention for unmapped concepts.
CREATE OR REPLACE MACRO map_to_standard_concept_id(source_vocabulary_id, source_code) AS (
    COALESCE(
        (
            SELECT cr.concept_id_2
            FROM concept c
            JOIN concept_relationship cr
              ON cr.concept_id_1 = c.concept_id
             AND cr.relationship_id = 'Maps to'
            WHERE c.vocabulary_id = source_vocabulary_id
              AND c.concept_code = source_code
            LIMIT 1
        ),
        0
    )
);

-- Resolve a source vocabulary code to its own (non-standard) concept_id, for
-- populating *_source_concept_id columns (e.g. condition_source_concept_id).
-- Returns 0 if the code isn't found in the vocabulary at all.
CREATE OR REPLACE MACRO source_concept_id(source_vocabulary_id, source_code) AS (
    COALESCE(
        (
            SELECT concept_id
            FROM concept
            WHERE vocabulary_id = source_vocabulary_id
              AND concept_code = source_code
            LIMIT 1
        ),
        0
    )
);

-- Derive a surrogate 63-bit signed BIGINT from a source identifier (e.g. PCORnet PATID / ENCOUNTERID).
-- Bitwise AND with 0x7FFFFFFFFFFFFFFF ensures a strictly non-negative 63-bit integer [0, 9223372036854775807]
-- that completely avoids the birthday paradox collision defects (FR-C8) suffered with 31-bit integer hashes
-- at large health systems with tens of millions of encounters.
-- Built on MD5 (low 64 bits), NOT DuckDB hash(): hash() has structural collisions on real ID sets
-- (160 of 75.8M and 62 of 47.0M distinct encounters lost in v0.8.0 at two large sites, zero with MD5).
CREATE OR REPLACE MACRO pcornet_id(source_id) AS (
    (md5_number_lower(source_id::VARCHAR) & 9223372036854775807)::BIGINT
);

-- 53-bit variant for keys that R must hold as doubles (FR-C9): DatabaseConnector stops on integers >= 2^53.
-- Collision-free in practice at one site's person count (1e5-1e6); keep pcornet_id() for visit/event ids.
CREATE OR REPLACE MACRO pcornet_id53(source_id) AS (
    (md5_number_lower(source_id::VARCHAR) & 9007199254740991)::BIGINT
);

-- Multi-format date parsing macro to prevent silent data loss (NULLs) across
-- disparate PCORnet date formats (e.g. '01JAN2020', '2020-01-01', '01/01/2020').
CREATE OR REPLACE MACRO parse_omop_date(col) AS (
    COALESCE(
        TRY_CAST(col AS DATE),
        TRY_STRPTIME(col, '%d%b%Y'),
        TRY_STRPTIME(col, '%d-%b-%Y'),
        TRY_STRPTIME(col, '%Y-%m-%d'),
        TRY_STRPTIME(col, '%m/%d/%Y'),
        TRY_STRPTIME(col, '%Y%m%d'),
        TRY_CAST(TRY_CAST(col AS TIMESTAMP) AS DATE)
    )
);

-- Normalize time string to ensure valid HH:MM:SS format (FR-C6: handles single-digit hours e.g. '1:01' -> '01:01:00')
CREATE OR REPLACE MACRO normalize_time_str(t) AS (
    CASE
        WHEN t IS NULL OR trim(t) = '' THEN '00:00:00'
        -- 12-hour clock ('4:15 PM', '12:05:09 am'): convert to 24-hour so the
        -- timestamp cast cannot silently drop the meridiem (C-01).
        WHEN regexp_matches(upper(trim(t)), '^[0-9]{1,2}:[0-9]{2}(:[0-9]{2})? ?(AM|PM)$') THEN
            lpad(CAST(
                (CAST(regexp_extract(trim(t), '^([0-9]{1,2}):', 1) AS INTEGER) % 12)
                + CASE WHEN upper(trim(t)) LIKE '%PM' THEN 12 ELSE 0 END
            AS VARCHAR), 2, '0')
            || ':' || regexp_extract(trim(t), '^[0-9]{1,2}:([0-9]{2})', 1)
            || ':' || coalesce(nullif(regexp_extract(trim(t), '^[0-9]{1,2}:[0-9]{2}:([0-9]{2})', 1), ''), '00')
        WHEN regexp_matches(trim(t), '^[0-9]:[0-9]{2}$') THEN '0' || trim(t) || ':00'
        WHEN regexp_matches(trim(t), '^[0-9]:[0-9]{2}:[0-9]{2}$') THEN '0' || trim(t)
        WHEN regexp_matches(trim(t), '^[0-9]{2}:[0-9]{2}$') THEN trim(t) || ':00'
        -- bare digits: '415' / '0415' -> 04:15, '041530' -> 04:15:30
        WHEN regexp_matches(trim(t), '^[0-9]{3,4}$') THEN
            substr(lpad(trim(t), 4, '0'), 1, 2) || ':' || substr(lpad(trim(t), 4, '0'), 3, 2) || ':00'
        WHEN regexp_matches(trim(t), '^[0-9]{6}$') THEN
            substr(trim(t), 1, 2) || ':' || substr(trim(t), 3, 2) || ':' || substr(trim(t), 5, 2)
        ELSE trim(t)
    END
);

-- Multi-format timestamp parsing macro (resilient to single-digit hours & unstandardized clinical timestamps)
CREATE OR REPLACE MACRO parse_omop_datetime(date_col, time_col) AS (
    COALESCE(
        TRY_CAST(date_col || ' ' || normalize_time_str(time_col) AS TIMESTAMP),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%d%b%Y %H:%M:%S'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%d%b%Y %H:%M'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%d-%b-%Y %H:%M:%S'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%d-%b-%Y %H:%M'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%Y-%m-%d %H:%M:%S'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%Y%m%d %H:%M:%S'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%Y-%m-%d %H:%M'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%m/%d/%Y %H:%M:%S'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%m/%d/%Y %H:%M'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%d%b%Y %I:%M:%S %p'),
        TRY_STRPTIME(date_col || ' ' || normalize_time_str(time_col), '%d%b%Y %I:%M %p'),
        -- date_col already carries the time (single-column datetime, e.g. '2020-03-01 4:15 PM' with a NULL
        -- time_col): every attempt above saw it with ' 00:00:00' appended and failed, so parse it on its
        -- own before the date-only fallback, which would drop the time to midnight. Only strings holding
        -- a time reach these formats, so no date-only value changes.
        TRY_STRPTIME(trim(CAST(date_col AS VARCHAR)), [
            '%Y-%m-%d %I:%M:%S %p', '%Y-%m-%d %I:%M %p', '%Y-%m-%d %I:%M%p',
            '%m/%d/%Y %I:%M:%S %p', '%m/%d/%Y %I:%M %p', '%m/%d/%Y %I:%M%p',
            '%d%b%Y %I:%M:%S %p', '%d%b%Y %I:%M %p', '%d%b%Y %I:%M%p',
            '%d-%b-%Y %I:%M:%S %p', '%d-%b-%Y %I:%M %p',
            '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M',
            '%m/%d/%Y %H:%M:%S', '%m/%d/%Y %H:%M',
            '%d%b%Y %H:%M:%S', '%d%b%Y %H:%M', '%d-%b-%Y %H:%M:%S', '%d-%b-%Y %H:%M'
        ]),
        TRY_CAST(parse_omop_date(date_col) AS TIMESTAMP)
    )
);

-- Concept ancestry macros (RFC 1.2): one-line access to the OMOP concept hierarchy.
--
-- descendants_of(ancestor_id) -> TABLE (concept_id)
--   Every concept at or below `ancestor_id`, read from concept_ancestor.
-- ancestors_of(descendant_id) -> TABLE (concept_id)
--   Every concept at or above `descendant_id`, read from concept_ancestor.
--
-- Athena's concept_ancestor already holds a self row (ancestor = descendant, 0
-- levels of separation) for every standard concept, so both macros include the
-- concept itself; they do not add one. An id with no rows (unknown, or a
-- non-standard concept that is not in concept_ancestor) and NULL both return an
-- empty set. concept_ancestor is resolved at call time through the connection's
-- search_path, so it may live in the primary database or in an attached
-- vocabulary (see omop_connect()).
--
--   SELECT * FROM condition_occurrence
--   WHERE condition_concept_id IN (SELECT concept_id FROM descendants_of(201826));
--
-- Two name-capture hazards shape these definitions. DuckDB pastes the caller's
-- argument expression into the macro body, so an unqualified column in that
-- expression is resolved in the scope where it lands:
--   * Parameter names are deliberately not column names of concept_ancestor
--     (ancestor_concept_id, descendant_concept_id, min/max_levels_of_separation):
--     DuckDB substitutes a macro parameter for any identically-named column in
--     the body, which would silently turn the filter into a tautology.
--   * The argument is therefore evaluated in a derived table of its own, which
--     has no columns in scope, instead of in the WHERE clause next to
--     concept_ancestor and the output column `concept_id`. Pasted into that
--     WHERE clause, an unqualified caller column such as `concept_id` (the most
--     common column name in OMOP tables) or `ancestor_concept_id` would bind to
--     the macro's own column instead of the caller's, and the filter would
--     silently match only the self rows (or everything). Written this way,
--     descendants_of(concept_id) is a correlated call on the caller's column,
--     exactly like descendants_of(t.concept_id).
CREATE OR REPLACE MACRO descendants_of(ancestor_id) AS TABLE
SELECT ca.descendant_concept_id AS concept_id
FROM (SELECT ancestor_id) AS arg(id)
JOIN concept_ancestor AS ca ON ca.ancestor_concept_id = arg.id;

CREATE OR REPLACE MACRO ancestors_of(descendant_id) AS TABLE
SELECT ca.ancestor_concept_id AS concept_id
FROM (SELECT descendant_id) AS arg(id)
JOIN concept_ancestor AS ca ON ca.descendant_concept_id = arg.id;

-- Physiologic range clamping (RFC 6.1): clamp_physiologic(val, min_val, max_val)
-- winsorises `val` into the closed interval [min_val, max_val].
--   * NULL val stays NULL (a missing measurement is never invented).
--   * Both bounds are inclusive: a value equal to a bound is returned unchanged.
--   * A NULL bound leaves that side open, e.g. clamp_physiologic(x, 0, NULL)
--     only floors at 0.
--   * min_val > max_val is a caller error and raises (the result would
--     otherwise depend on which side of the inverted range a value fell on).
--     It raises even for a NULL val, but not on empty input.
--   * DuckDB orders NaN above every number, so a NaN DOUBLE clamps to max_val.
CREATE OR REPLACE MACRO clamp_physiologic(val, min_val, max_val) AS (
    CASE
        WHEN min_val > max_val THEN error(
            'clamp_physiologic: min_val (' || min_val || ') is greater than max_val (' || max_val || ')'
        )
        WHEN val IS NULL THEN NULL
        WHEN val < min_val THEN min_val
        WHEN val > max_val THEN max_val
        ELSE val
    END
);
