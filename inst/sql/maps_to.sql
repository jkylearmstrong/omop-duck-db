-- The one 'Maps to' definition used by the PCORnet ETL loaders in R and Python (review 2026-12-13 F15): each source
-- concept to one standard concept through a valid 'Maps to' relationship, the smallest target id when there are
-- several. The loaders write @MAPS_TO@ where they join it; run_insert() in both languages puts this query in its place.
SELECT concept_id_1, MIN(concept_id_2) AS concept_id_2
FROM concept_relationship
WHERE relationship_id = 'Maps to' AND invalid_reason IS NULL
GROUP BY concept_id_1
