-- Queries of the run preflight, shared by Python (omop_etl.preflight) and R (run_preflight).
-- A block starts at "-- name:"; @word@ is filled in by the caller. Every query returns totals only, never a patient row.

-- name: share_by_quarter
-- Rows of one table in the study window: all, those that miss the check, and those among them a signed site file explains.
SELECT CAST(date_trunc('quarter', day) AS DATE) AS quarter,
       count(*) AS denominator,
       count(*) FILTER (WHERE bad) AS missed,
       count(*) FILTER (WHERE bad AND code IN (@codes@)) AS explained
FROM (
    SELECT CAST(m.@date@ AS DATE) AS day, (@bad@) AS bad, trim(CAST(@source@ AS VARCHAR)) AS code
    FROM @table@ AS m
    WHERE @where@
) AS r
WHERE day BETWEEN DATE '@start@' AND DATE '@end@'
GROUP BY 1
ORDER BY 1

-- name: window_cover
-- 1 when the site's inpatient stays start or end more than @slack@ days inside the study window.
SELECT count(*) AS stays,
       CASE WHEN date_diff('day', max(day), DATE '@end@') > @slack@ OR date_diff('day', DATE '@start@', min(day)) > @slack@
            THEN 1 ELSE 0 END AS short
FROM (SELECT CAST(visit_start_date AS DATE) AS day FROM visit_occurrence WHERE visit_concept_id IN (@inpatient@)) AS v

-- name: people
-- People who meet one criterion of the diabetes rule at any time.
SELECT count(DISTINCT @alias@.person_id) AS people FROM @table@ AS @alias@ WHERE @criterion@
