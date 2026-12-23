"""Starter concept sets for 25 common conditions, defined through the vocabulary hierarchy.

Each bundle names a few SNOMED ancestors; the concept set is those concepts plus everything below them in ``concept_ancestor``
(:func:`omop_etl.resolve_concept_set`). The ids and their official names are checked in
``tests/test_phenotype_bundles.py``. The bundles are written for this package: they are not copies of definitions in the OHDSI
Phenotype Library and have had no clinical review. Mirror of ``R/phenotypes.R``.
"""

from __future__ import annotations

from typing import Any

from omop_etl.concept_sets import concept_set_from_ids

#: Bundle -> definition. ``concept_names`` holds the ancestor concept ids with their official names.
PHENOTYPE_BUNDLES: dict[str, dict[str, Any]] = {
    "type_2_diabetes": {
        "name": "Type 2 Diabetes Mellitus",
        "domain_id": "Condition",
        "concept_names": {201826: "Type 2 diabetes mellitus", 443732: "Disorder due to type 2 diabetes mellitus"},
        "primary_snomed_id": 201826,
        "icd10_prefixes": ["E11", "E11.0", "E11.1", "E11.2", "E11.3", "E11.4", "E11.5", "E11.6", "E11.8", "E11.9"],
        "icd9_prefixes": ["250.00", "250.02", "250.10", "250.20"],
        "description": "Type 2 diabetes mellitus diagnosis including chronic complications.",
    },
    "heart_failure": {
        "name": "Heart Failure",
        "domain_id": "Condition",
        "concept_names": {316139: "Heart failure", 314378: "Hypertensive heart disease with congestive heart failure",
                          40482727: "Combined systolic and diastolic dysfunction"},
        "primary_snomed_id": 316139,
        "icd10_prefixes": ["I50", "I50.1", "I50.2", "I50.3", "I50.4", "I50.9", "I11.0", "I13.0", "I13.2"],
        "icd9_prefixes": ["428.0", "428.1", "428.2", "428.3", "428.4", "428.9"],
        "description": "Heart failure (systolic, diastolic, combined, and hypertensive heart failure).",
    },
    "sepsis": {
        "name": "Sepsis & Septic Shock",
        "domain_id": "Condition",
        "concept_names": {132797: "Sepsis"},
        "primary_snomed_id": 132797,
        "icd10_prefixes": ["A41", "A41.9", "R65.2", "R65.20", "R65.21"],
        "icd9_prefixes": ["038.9", "995.91", "995.92", "785.52"],
        "description": "Severe sepsis, systemic inflammatory response syndrome, and septic shock.",
    },
    "copd": {
        "name": "Chronic Obstructive Pulmonary Disease",
        "domain_id": "Condition",
        "concept_names": {255573: "Chronic obstructive pulmonary disease", 261325: "Pulmonary emphysema",
                          258780: "Emphysematous bronchitis", 46270376: "Acute exacerbation of chronic obstructive bronchitis"},
        "primary_snomed_id": 255573,
        "icd10_prefixes": ["J44", "J44.0", "J44.1", "J44.9", "J43"],
        "icd9_prefixes": ["491.2", "492.8", "496"],
        "description": "Chronic obstructive pulmonary disease and emphysema.",
    },
    "acute_kidney_injury": {
        "name": "Acute Kidney Injury",
        "domain_id": "Condition",
        "concept_names": {197320: "Acute kidney injury", 432961: "Acute renal papillary necrosis with renal failure",
                          444044: "Acute tubular necrosis"},
        "primary_snomed_id": 197320,
        "icd10_prefixes": ["N17", "N17.0", "N17.1", "N17.2", "N17.8", "N17.9"],
        "icd9_prefixes": ["584.5", "584.6", "584.7", "584.8", "584.9"],
        "description": "Acute kidney injury and acute renal failure.",
    },
    "atrial_fibrillation": {
        "name": "Atrial Fibrillation & Flutter",
        "domain_id": "Condition",
        "concept_names": {313217: "Atrial fibrillation", 314665: "Atrial flutter"},
        "primary_snomed_id": 313217,
        "icd10_prefixes": ["I48", "I48.0", "I48.1", "I48.2", "I48.9", "I48.91", "I48.92"],
        "icd9_prefixes": ["427.31", "427.32"],
        "description": "Atrial fibrillation and atrial flutter.",
    },
    "hypertension": {
        "name": "Hypertension",
        "domain_id": "Condition",
        "concept_names": {320128: "Essential hypertension", 442604: "Hypertensive heart disease", 201313: "Hypertensive renal disease",
                          319826: "Secondary hypertension"},
        "primary_snomed_id": 320128,
        "icd10_prefixes": ["I10", "I11", "I12", "I13", "I15"],
        "icd9_prefixes": ["401.1", "401.9", "402.90"],
        "description": "Essential and secondary hypertension, hypertensive heart disease and hypertensive renal disease.",
    },
    "ischemic_stroke": {
        "name": "Ischemic Stroke",
        "domain_id": "Condition",
        "concept_names": {443454: "Cerebral infarction"},
        "primary_snomed_id": 443454,
        "icd10_prefixes": ["I63", "I63.0", "I63.1", "I63.2", "I63.3", "I63.4", "I63.5", "I63.9"],
        "icd9_prefixes": ["434.91", "434.11", "433.11"],
        "description": "Acute ischemic stroke (cerebral infarction).",
    },
    "chronic_kidney_disease": {
        "name": "Chronic Kidney Disease",
        "domain_id": "Condition",
        "concept_names": {46271022: "Chronic kidney disease", 193782: "End-stage renal disease"},
        "primary_snomed_id": 46271022,
        "icd10_prefixes": ["N18", "N18.1", "N18.2", "N18.3", "N18.4", "N18.5", "N18.6", "N18.9"],
        "icd9_prefixes": ["585.1", "585.2", "585.3", "585.4", "585.5", "585.6", "585.9"],
        "description": "Chronic kidney disease stages 1-5 and end-stage renal disease (ESRD).",
    },
    "asthma": {
        "name": "Asthma",
        "domain_id": "Condition",
        "concept_names": {317009: "Asthma"},
        "primary_snomed_id": 317009,
        "icd10_prefixes": ["J45", "J45.0", "J45.1", "J45.2", "J45.3", "J45.4", "J45.5", "J45.8", "J45.9"],
        "icd9_prefixes": ["493.0", "493.1", "493.2", "493.9"],
        "description": "Asthma including allergic, non-allergic, and status asthmaticus.",
    },
    "rheumatoid_arthritis": {
        "name": "Rheumatoid Arthritis",
        "domain_id": "Condition",
        "concept_names": {80809: "Rheumatoid arthritis", 81097: "Felty's syndrome",
                          4102493: "Polyneuropathy in rheumatoid arthritis", 4107913: "Myopathy due to rheumatoid arthritis",
                          256197: "Rheumatoid lung disease", 4142899: "Subcutaneous rheumatoid nodule"},
        "primary_snomed_id": 80809,
        "icd10_prefixes": ["M05", "M06", "M05.0", "M05.1", "M05.2", "M05.3", "M06.0", "M06.9"],
        "icd9_prefixes": ["714.0", "714.1", "714.2"],
        "description": "Rheumatoid arthritis with and without rheumatoid factor or organ involvement.",
    },
    "major_depressive_disorder": {
        "name": "Major Depressive Disorder",
        "domain_id": "Condition",
        "concept_names": {4152280: "Major depressive disorder"},
        "primary_snomed_id": 4152280,
        "icd10_prefixes": ["F32", "F33", "F32.0", "F32.1", "F32.2", "F32.3", "F32.9", "F33.0", "F33.1", "F33.2", "F33.3", "F33.9"],
        "icd9_prefixes": ["296.2", "296.3"],
        "description": "Single episode and recurrent major depressive disorder.",
    },
    "dementia_alzheimers": {
        "name": "Dementia & Alzheimer's Disease",
        "domain_id": "Condition",
        "concept_names": {4182210: "Dementia", 378419: "Alzheimer's disease"},
        "primary_snomed_id": 4182210,
        "icd10_prefixes": ["G30", "G30.0", "G30.1", "G30.8", "G30.9", "F01", "F02", "F03"],
        "icd9_prefixes": ["331.0", "290.0", "290.1", "290.2", "290.4"],
        "description": "Alzheimer's disease, vascular dementia, and unspecified senile dementia.",
    },
    "liver_cirrhosis": {
        "name": "Liver Cirrhosis & Portal Hypertension",
        "domain_id": "Condition",
        "concept_names": {4064161: "Cirrhosis of liver", 192680: "Portal hypertension"},
        "primary_snomed_id": 4064161,
        "icd10_prefixes": ["K74", "K74.0", "K74.1", "K74.2", "K74.3", "K74.4", "K74.5", "K74.6", "K70.3", "K76.6"],
        "icd9_prefixes": ["571.2", "571.5", "572.3"],
        "description": "Cirrhosis of liver (alcoholic and non-alcoholic) and portal hypertension.",
    },
    "breast_cancer": {
        "name": "Malignant Neoplasm of Breast",
        "domain_id": "Condition",
        "concept_names": {4112853: "Malignant neoplasm of breast"},
        "primary_snomed_id": 4112853,
        "icd10_prefixes": ["C50", "C50.0", "C50.1", "C50.2", "C50.3", "C50.4", "C50.5", "C50.6", "C50.8", "C50.9"],
        "icd9_prefixes": ["174.0", "174.1", "174.2", "174.3", "174.4", "174.5", "174.6", "174.8", "174.9"],
        "description": "Malignant neoplasm of the female or male breast.",
    },
    "colorectal_cancer": {
        "name": "Colorectal Cancer",
        "domain_id": "Condition",
        "concept_names": {4180790: "Malignant neoplasm of colon", 443390: "Malignant neoplasm of rectum",
                          4180792: "Malignant neoplasm of rectosigmoid junction", 432837: "Primary malignant neoplasm of cecum"},
        "primary_snomed_id": 4180790,
        "icd10_prefixes": ["C18", "C19", "C20", "C18.0", "C18.2", "C18.7", "C18.9", "C20"],
        "icd9_prefixes": ["153.0", "153.1", "153.2", "153.3", "153.4", "153.9", "154.0", "154.1"],
        "description": "Primary malignant neoplasm of colon, rectosigmoid junction, and rectum.",
    },
    "lung_cancer": {
        "name": "Malignant Neoplasm of Lung and Bronchus",
        "domain_id": "Condition",
        "concept_names": {443388: "Malignant neoplasm of lung", 257503: "Primary malignant neoplasm of main bronchus"},
        "primary_snomed_id": 443388,
        "icd10_prefixes": ["C34", "C34.0", "C34.1", "C34.2", "C34.3", "C34.8", "C34.9"],
        "icd9_prefixes": ["162.2", "162.3", "162.4", "162.5", "162.8", "162.9"],
        "description": "Malignant neoplasm of bronchus and lung (NSCLC and SCLC).",
    },
    "prostate_cancer": {
        "name": "Malignant Neoplasm of Prostate",
        "domain_id": "Condition",
        "concept_names": {4163261: "Malignant neoplasm of prostate"},
        "primary_snomed_id": 4163261,
        "icd10_prefixes": ["C61"],
        "icd9_prefixes": ["185"],
        "description": "Malignant neoplasm of the prostate gland.",
    },
    "covid_19": {
        "name": "COVID-19 Acute Infection",
        "domain_id": "Condition",
        "concept_names": {37311061: "COVID-19"},
        "primary_snomed_id": 37311061,
        "icd10_prefixes": ["U07.1", "J12.82"],
        "icd9_prefixes": [],
        "description": "Coronavirus disease 2019 (SARS-CoV-2 acute infection).",
    },
    "venous_thromboembolism": {
        "name": "Venous Thromboembolism (DVT & PE)",
        "domain_id": "Condition",
        "concept_names": {4133004: "Deep venous thrombosis", 440417: "Pulmonary embolism",
                          40481089: "Embolism from thrombosis of vein of lower extremity", 46273489: "Thrombosis of vein of upper limb",
                          435565: "Embolism and thrombosis of the vena cava", 4327889: "Thromboembolism of vein"},
        "primary_snomed_id": 4133004,
        "icd10_prefixes": ["I82", "I82.4", "I82.9", "I26", "I26.0", "I26.9"],
        "icd9_prefixes": ["453.4", "453.8", "453.9", "415.11", "415.19"],
        "description": "Acute deep vein thrombosis (DVT) and pulmonary embolism (PE).",
    },
    "peripheral_artery_disease": {
        "name": "Peripheral Artery Disease",
        "domain_id": "Condition",
        "concept_names": {321052: "Peripheral vascular disease", 315558: "Atherosclerosis of arteries of the extremities",
                          442774: "Intermittent claudication", 37312529: "Intermittent claudication due to atherosclerosis of artery of limb",
                          37312531: "Gangrene of limb due to atherosclerosis of artery of limb", 37312520: "Ischemic foot ulcer due to atherosclerosis of artery of lower limb",
                          37312519: "Ulcer of calf due to atherosclerosis of artery of lower limb", 37312524: "Ulcer of ankle due to atherosclerosis of artery of lower limb"},
        "primary_snomed_id": 321052,
        "icd10_prefixes": ["I73.9", "I70.2", "I70.20", "I70.21", "I70.22"],
        "icd9_prefixes": ["443.9", "440.20", "440.21"],
        "description": "Peripheral artery occlusive disease and arteriosclerosis of native extremities.",
    },
    "inflammatory_bowel_disease": {
        "name": "Inflammatory Bowel Disease (Crohn's & Ulcerative Colitis)",
        "domain_id": "Condition",
        "concept_names": {201606: "Crohn's disease", 81893: "Ulcerative colitis",
                          46273477: "Complication due to ulcerative colitis", 46269839: "Complication due to chronic ulcerative pancolitis",
                          46269843: "Complication due to chronic ulcerative proctitis", 46269849: "Complication due to chronic ulcerative rectosigmoiditis",
                          46269889: "Complication due to Crohn's disease", 46269874: "Complication due to Crohn's disease of large intestine",
                          46269879: "Complication due to Crohn's disease of small and large intestines", 46269884: "Complication due to Crohn's disease of small intestine",
                          46269860: "Complication due to colonic inflammatory polyps", 75580: "Chronic ulcerative proctitis",
                          81064: "Pseudopolyposis of colon"},
        "primary_snomed_id": 201606,
        "icd10_prefixes": ["K50", "K50.0", "K50.1", "K50.9", "K51", "K51.0", "K51.9"],
        "icd9_prefixes": ["555.0", "555.1", "555.9", "556.0", "556.9"],
        "description": "Crohn's disease (regional enteritis) and ulcerative colitis.",
    },
    "severe_aortic_stenosis": {
        "name": "Severe Aortic Stenosis",
        "domain_id": "Condition",
        "concept_names": {4189343: "Aortic valve stenosis", 313221: "Rheumatic aortic stenosis"},
        "primary_snomed_id": 4189343,
        "icd10_prefixes": ["I35.0", "I35.2", "I06.0", "I06.2"],
        "icd9_prefixes": ["424.1", "395.0", "395.2"],
        "description": "Aortic valve stenosis (calcific, rheumatic, or non-rheumatic).",
    },
    "atopic_dermatitis": {
        "name": "Atopic Dermatitis",
        "domain_id": "Condition",
        "concept_names": {133834: "Atopic dermatitis"},
        "primary_snomed_id": 133834,
        "icd10_prefixes": ["L20", "L20.0", "L20.8", "L20.84", "L20.9"],
        "icd9_prefixes": ["691.8"],
        "description": "Atopic dermatitis, including flexural eczema.",
    },
    "osteoarthritis": {
        "name": "Osteoarthritis",
        "domain_id": "Condition",
        "concept_names": {80180: "Osteoarthritis", 72993: "Localized, primary osteoarthritis",
                          78505: "Localized, primary osteoarthritis of the ankle and/or foot", 434123: "Primary localized osteoarthrosis of pelvic region",
                          4116450: "Secondary multiple arthrosis", 4116451: "Erosive osteoarthrosis",
                          4155797: "Heberden node", 4066493: "Bouchard's node",
                          4114585: "Primary gonarthrosis, bilateral", 4115380: "Primary coxarthrosis, bilateral",
                          4114586: "Primary arthrosis of first carpometacarpal joints, bilateral", 4115519: "Coxarthrosis resulting from dysplasia, bilateral",
                          4115521: "Post-traumatic gonarthrosis, bilateral", 4115522: "Post-traumatic arthrosis of first carpometacarpal joints, bilateral",
                          37311899: "Osteoarthritis of knee due to and following trauma"},
        "primary_snomed_id": 80180,
        "icd10_prefixes": ["M15", "M16", "M17", "M18", "M19", "M15.0", "M16.0", "M17.0", "M19.9"],
        "icd9_prefixes": ["715.00", "715.11", "715.15", "715.16", "715.90"],
        "description": "Primary generalized and localized osteoarthritis (knee, hip, hand, spine).",
    },
}
for _bundle in PHENOTYPE_BUNDLES.values():
    _bundle["standard_concept_ids"] = list(_bundle["concept_names"])
del _bundle


def get_phenotype_concept_set(phenotype_name: str, version: str = "ohdsi_v2.0") -> dict[str, Any]:
    """One phenotype bundle: ancestor concepts, ICD code prefixes and a ready-made concept set.

    ``standard_concept_ids`` are ancestors, not the full list: a patient has the condition when a record is one of them or a
    descendant. Resolve the full list in your vocabulary with ``resolve_concept_set(con, bundle["standard_concept_ids"])``.

    Args:
        phenotype_name: Bundle key, such as ``"heart_failure"``; see :func:`list_available_phenotypes`.
        version: Label returned as ``version`` (default 'ohdsi_v2.0'); it does not select a different definition.

    Returns:
        dict: ``name``, ``domain_id``, ``standard_concept_ids``, ``concept_names`` (id to official name), ``concept_set`` (an
            ATLAS / Circe expression with descendants), ``primary_snomed_id`` (the first concept id), ``icd10_prefixes``,
            ``icd9_prefixes``, ``description`` and ``version``.

    Raises:
        KeyError: If phenotype_name is not recognized.
    """
    key = phenotype_name.lower().strip().replace(" ", "_").replace("-", "_")
    if key not in PHENOTYPE_BUNDLES:
        available = sorted(PHENOTYPE_BUNDLES.keys())
        raise KeyError(
            f"Unknown phenotype '{phenotype_name}'. Available phenotypes: {', '.join(available)}"
        )
    bundle = dict(PHENOTYPE_BUNDLES[key])
    bundle["concept_set"] = concept_set_from_ids(bundle["standard_concept_ids"])
    bundle["version"] = version
    return bundle


def list_available_phenotypes() -> list[str]:
    """List all available pre-compiled phenotype bundle keys."""
    return sorted(PHENOTYPE_BUNDLES.keys())
