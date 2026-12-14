-- Age with a partial birth date: how many inpatient stays could change sides of the age-18 rule.
--
-- define_study_cohort() computes age in completed years on the admission date from
-- make_date(year_of_birth, COALESCE(month_of_birth, 1), COALESCE(day_of_birth, 1)). A missing month or day therefore takes the
-- EARLIEST possible birth date, which gives the OLDEST possible age: the convention can only let a person in at the age limit,
-- never keep one out. This query bounds that effect by recomputing age from the LATEST possible birth date (31 December when
-- the month is missing, the last day of the month when only the day is missing) and counting the stays whose verdict differs.
--
-- Read-only. Run it on a site database (DuckDB, read_only) and keep the output at the site; only totals across sites go into the
-- repository (validation/LIVE_TESTING_ACCEPTANCE.md rules). Stays counted: visit_concept_id 9201 or 262 with a length of stay of
-- at least one day, any date (an upper bound for the study cohort, which also applies the window, wash-in, diabetes, exclusions
-- and one stay per patient). The age limit is 18 (the study's min_age); change the two 18s below for another limit.
-- Register: CO-11 (tests/test_age_birth_date_boundary.py).
WITH p AS (
    SELECT person_id,
           year_of_birth,
           month_of_birth,
           day_of_birth,
           make_date(year_of_birth, COALESCE(month_of_birth, 1), COALESCE(day_of_birth, 1)) AS dob_used,
           CASE
               WHEN year_of_birth IS NULL THEN NULL
               WHEN month_of_birth IS NULL THEN make_date(year_of_birth, 12, 31)
               WHEN day_of_birth IS NULL THEN last_day(make_date(year_of_birth, month_of_birth, 1))
               ELSE make_date(year_of_birth, month_of_birth, day_of_birth)
           END AS dob_latest
    FROM person
),
s AS (
    SELECT v.person_id,
           v.visit_occurrence_id,
           date_sub('year', p.dob_used, v.visit_start_date) AS age_used,
           date_sub('year', p.dob_latest, v.visit_start_date) AS age_latest,
           p.month_of_birth IS NULL OR p.day_of_birth IS NULL AS partial
    FROM visit_occurrence v
    JOIN p USING (person_id)
    WHERE v.visit_concept_id IN (9201, 262)
      AND v.visit_end_date >= v.visit_start_date + 1
      AND p.year_of_birth IS NOT NULL
)
SELECT
    (SELECT COUNT(*) FROM person) AS persons,
    (SELECT COUNT(*) FROM person WHERE year_of_birth IS NULL) AS persons_no_birth_year,
    (SELECT COUNT(*) FROM person WHERE year_of_birth IS NOT NULL AND month_of_birth IS NULL) AS persons_no_birth_month,
    (SELECT COUNT(*) FROM person WHERE month_of_birth IS NOT NULL AND day_of_birth IS NULL) AS persons_no_birth_day_only,
    (SELECT COUNT(*) FROM s) AS stays,
    (SELECT COUNT(*) FROM s WHERE partial) AS stays_partial_birth_date,
    (SELECT COUNT(*) FROM s WHERE age_used >= 18 AND age_latest < 18) AS stays_age_uncertain_at_18,
    (SELECT COUNT(DISTINCT person_id) FROM s WHERE age_used >= 18 AND age_latest < 18) AS persons_age_uncertain_at_18,
    (SELECT COUNT(*) FROM s WHERE partial AND age_used <> age_latest) AS stays_age_feature_uncertain;
