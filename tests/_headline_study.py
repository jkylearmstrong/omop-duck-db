"""A made-up three-site study for tests/test_headline_numbers.py: raw PCORnet files, the ETL and ``run_study`` with the paper's settings.

Everything is drawn from a seeded generator. No number here comes from a real site or resembles one on purpose. Each patient is of one
kind, so that every cohort rule of the study keeps some patients and removes others, and the 30-day readmission depends on
a few known risk factors, so that the odds ratios and AUROCs have something to find."""
from __future__ import annotations

import csv
import datetime as dt
import math
import warnings
from pathlib import Path
from unittest import mock

import duckdb
import numpy as np
import pandas as pd

SITES = ("northtest", "easttest", "westtest")
PATIENTS = 1100
SEED = 372

#: kind -> (share of patients, how it meets or misses the cohort)
KINDS = {
    "dx_icd10": (0.51, "diabetes by an ICD-10 diagnosis"),
    "dx_neuropathy_icd9": (0.03, "diabetes only through the vocabulary (357.2 is not on the ICD list of the rule)"),
    "drug_name": (0.12, "diabetes only by a drug name in the source text"),
    "hba1c": (0.10, "diabetes only by an HbA1c of 6.5 % or more"),
    "drug_code": (0.05, "insulin recorded as a code: not found by the default rule, found by the code rules"),
    "none": (0.06, "no diabetes"),
    "pcos_metformin": (0.03, "metformin with PCOS only: excluded, some with a high HbA1c"),
    "minor": (0.02, "under 18"),
    "short": (0.02, "same-day stay"),
    "no_washin": (0.02, "no year of history"),
    "transfer": (0.01, "transferred out"),
    "still_in": (0.01, "still in hospital"),
    "died": (0.01, "died in hospital"),
    "no_followup": (0.01, "nothing recorded after discharge"),
}
LABS = {"4548-4": (3004410, "%"), "2160-0": (3016723, "mg/dL"), "1751-7": (3024561, "g/dL"), "718-7": (3000963, "g/dL"),
        "3094-0": (3013682, "mg/dL"), "2951-2": (3019550, "mmol/L")}
#: source code -> (vocabulary, made-up source concept id, standard concept id, standard name)
DIAGNOSES = {
    "E11.9": ("ICD10CM", 2000000001, 201826, "Type 2 diabetes mellitus"),
    "357.2": ("ICD9CM", 2000000002, 443730, "Disorder of nervous system due to diabetes mellitus"),
    "I50.9": ("ICD10CM", 2000000003, 316139, "Heart failure"),
    "I10": ("ICD10CM", 2000000004, 320128, "Essential hypertension"),
    "C79.9": ("ICD10CM", 2000000005, 432851, "Metastatic malignant neoplasm"),
    "E28.2": ("ICD10CM", 2000000006, 40443308, "Polycystic ovary syndrome"),
    "J18.9": ("ICD10CM", 2000000007, 255848, "Pneumonia"),
}


def _vocabulary(path: Path) -> None:
    from omop_etl import build_schema

    con = duckdb.connect(str(path))
    build_schema(con)
    con.execute("INSERT INTO vocabulary (vocabulary_id, vocabulary_name, vocabulary_version, vocabulary_concept_id) "
                "VALUES ('None', 'OMOP Standardized Vocabularies', 'v5.0 TEST', 44819096)")
    span = (dt.date(1970, 1, 1), dt.date(2099, 12, 31), None)
    concepts = [(201820, "Diabetes mellitus", "Condition", "SNOMED", "Disorder", "S", "73211009"),
                (442793, "Complication due to diabetes mellitus", "Condition", "SNOMED", "Disorder", "S", "74627003"),
                (1503297, "metformin", "Drug", "RxNorm", "Ingredient", "S", "6809"),
                (1596977, "insulin, regular, human", "Drug", "RxNorm", "Ingredient", "S", "253182"),
                (21600712, "DRUGS USED IN DIABETES", "Drug", "ATC", "ATC 2nd", "C", "A10")]
    links = []
    for code, (voc, source, standard, name) in DIAGNOSES.items():
        concepts += [(source, f"{code} (test)", "Condition", voc, "billing code", None, code), (standard, name, "Condition", "SNOMED", "Disorder", "S", f"T{standard}")]
        links.append((source, standard, "Maps to", *span))
    concepts += [(cid, f"LOINC {code} (test)", "Measurement", "LOINC", "Lab Test", "S", code) for code, (cid, _) in LABS.items()]
    con.executemany("INSERT INTO concept VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [(*c, *span) for c in concepts])
    con.executemany("INSERT INTO concept_relationship VALUES (?, ?, ?, ?, ?, ?)", links)
    con.execute("""INSERT INTO concept_ancestor SELECT concept_id, concept_id, 0, 0 FROM concept WHERE standard_concept IS NOT NULL
                   UNION ALL VALUES (201820, 201826, 1, 1), (442793, 443730, 1, 1), (21600712, 1503297, 3, 3), (21600712, 1596977, 3, 3)""")
    con.close()


def _raw_site(folder: Path, site: int) -> None:
    rng = np.random.default_rng([SEED, site])
    t = {k: [] for k in ("demographic", "encounter", "diagnosis", "lab_result_cm", "prescribing", "vital", "lds_address_history")}
    kinds = rng.choice(list(KINDS), size=PATIENTS, p=[s for s, _ in KINDS.values()])

    def add(table, **row):
        t[table].append(row)

    for i, kind in enumerate(kinds):
        pid, first = f"T{site}-{i:05d}", dt.date(2018, 6, 1) + dt.timedelta(days=int(rng.integers(0, 900)))
        age = int(rng.integers(8, 17)) if kind == "minor" else int(np.clip(rng.normal(62, 15), 19, 94))
        chf, mets, ama = rng.random() < 0.25, rng.random() < 0.08, rng.random() < 0.05
        albumin, hgb = float(np.clip(rng.normal(3.5, 0.6), 1.5, 5.2)), float(np.clip(rng.normal(11.5, 1.8), 6, 17))
        prior = int(rng.poisson(0.6))
        female = kind == "pcos_metformin" or rng.random() < 0.5
        add("demographic", PATID=pid, BIRTH_DATE=dt.date(first.year - age, 3, 15), SEX="F" if female else "M", RACE=rng.choice(["05", "03", "02"], p=[0.6, 0.3, 0.1]), HISPANIC=rng.choice(["Y", "N"], p=[0.1, 0.9]))
        add("lds_address_history", ADDRESSID=f"A{pid}", PATID=pid, ADDRESS_STATE="PA", ADDRESS_ZIP5=f"{99001 + int(rng.integers(0, 10))}", ADDRESS_PREFERRED="Y", ADDRESS_PERIOD_START="2010-01-01")
        n = 0

        def visit(kind_, start, days, status="HO"):
            nonlocal n
            n += 1
            add("encounter", ENCOUNTERID=f"E{pid}-{n}", PATID=pid, ENC_TYPE=kind_, ADMIT_DATE=start, ADMIT_TIME="09:00", DISCHARGE_DATE=start + dt.timedelta(days=days), DISCHARGE_TIME="17:00", DISCHARGE_STATUS=status)
            return f"E{pid}-{n}"

        def dx(enc, code, day, pdx="S"):
            add("diagnosis", DIAGNOSISID=f"D{len(t['diagnosis'])}-{site}", PATID=pid, ENCOUNTERID=enc, DX=code, DX_TYPE="09" if code[0].isdigit() else "10", DX_DATE=day, PDX=pdx)

        def drug(enc, day, name="", cui=""):
            add("prescribing", PRESCRIBINGID=f"R{len(t['prescribing'])}-{site}", PATID=pid, ENCOUNTERID=enc, RXNORM_CUI=cui, RX_START_DATE=day, RAW_RX_MED_NAME=name)

        history = first - dt.timedelta(days=60 if kind == "no_washin" else 500)
        visit("AV", history, 0)
        for _ in range(0 if kind == "no_washin" else prior):       # earlier stays, under a day long so that they are not index stays
            visit("IP" if rng.random() < 0.6 else "ED", first - dt.timedelta(days=int(rng.integers(8, 350))), 0)
        for _ in range(0 if kind == "no_washin" else int(rng.poisson(2))):
            visit("AV", first - dt.timedelta(days=int(rng.integers(5, 350))), 0)
        status = {"transfer": "IP", "still_in": "SH", "died": "EX"}.get(kind) or ("AM" if ama else str(rng.choice(["HO", "HH", "SN"], p=[0.65, 0.2, 0.15])))
        los = 0 if kind == "short" else int(rng.integers(1, 12))
        index, out = visit("IP", first, los, status), first + dt.timedelta(days=los)
        dx(index, "J18.9", first, "P")
        for code, has in (("I50.9", chf), ("I10", rng.random() < 0.6), ("C79.9", mets)):
            if has:
                dx(index, code, first)
        if kind not in ("dx_neuropathy_icd9", "drug_name", "hba1c", "drug_code", "none", "pcos_metformin"):
            dx(index, "E11.9", first)
        for code in rng.choice(["R05", "R06.02", "R07.9", "R10.9", "R42", "R53.1", "R55"], size=int(rng.integers(0, 7)), replace=False):
            dx(index, str(code), first)                            # symptoms: the diagnosis count is not just the sum of the risk factors
        a1c = float(rng.uniform(6.6, 11))
        if kind == "dx_neuropathy_icd9":
            dx(index, "357.2", first)
        elif kind == "drug_name":
            drug(index, first, name=str(rng.choice(["Metformin 500 mg tablet", "insulin glargine 100 unit/mL", "glipizide 5 mg"])))
        elif kind == "drug_code":
            drug(index, first, cui="253182")
        elif kind == "pcos_metformin":
            dx(index, "E28.2", first)
            drug(index, first, name="metformin 500 mg tablet")
        if kind in ("drug_name", "drug_code", "none") or (kind == "pcos_metformin" and i % 3):
            a1c = float(rng.uniform(4.8, 6.2))
        labs = {"4548-4": a1c, "2160-0": rng.uniform(0.6, 2.4), "1751-7": albumin, "718-7": hgb, "3094-0": rng.uniform(8, 45), "2951-2": rng.uniform(130, 146)}
        for code, value in labs.items():
            if code in ("4548-4", "2160-0") and kind == "hba1c" or rng.random() < 0.9:       # some values are missing, as in real data
                add("lab_result_cm", LAB_RESULT_CM_ID=f"L{len(t['lab_result_cm'])}-{site}", PATID=pid, ENCOUNTERID=index, LAB_LOINC=code, RESULT_DATE=first, RESULT_NUM=f"{value:.1f}", RESULT_UNIT=LABS[code][1])
        add("vital", VITALID=f"V{pid}", PATID=pid, ENCOUNTERID=index, MEASURE_DATE=first, HT=67, WT=f"{rng.normal(190, 35):.0f}", ORIGINAL_BMI="", SYSTOLIC=int(rng.normal(132, 18)), DIASTOLIC=int(rng.normal(76, 11)), SMOKING="NI", TOBACCO=rng.choice(["01", "02", "03"]))
        logit = -1.4 + 0.35 * prior + 0.7 * chf + 1.0 * mets + 0.9 * ama - 0.6 * (albumin - 3.5) - 0.1 * (hgb - 11.5) + 0.012 * (age - 62)
        if kind in ("no_followup", "died"):
            continue
        if rng.random() < 1 / (1 + math.exp(-logit)):
            visit("IP", out + dt.timedelta(days=int(rng.integers(3, 28))), 2)
        visit("AV", out + dt.timedelta(days=90), 0)

    folder.mkdir(parents=True)
    for name, rows in t.items():
        with open(folder / f"{name}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, list(rows[0]))
            w.writeheader()
            w.writerows(rows)


def build_sites(root: Path) -> Path:
    """The three site databases, converted from raw PCORnet files; returns the folder ``run_study`` reads."""
    from omop_etl import build_schema, etl_pcornet

    db = root / "db"
    db.mkdir(parents=True)
    vocab = db / "central_vocabulary.duckdb"
    _vocabulary(vocab)
    for k, site in enumerate(SITES, 1):
        _raw_site(root / "raw" / site, k)
        con = duckdb.connect(str(db / f"omop_{site}.duckdb"))
        build_schema(con)
        con.close()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            etl_pcornet(str(root / "raw" / site), str(db / f"omop_{site}.duckdb"), central_vocab=str(vocab), data_cutoff="2022-12-31", key_check="ignore")
    zips = [f"{99001 + i}" for i in range(10)]
    pd.DataFrame({"zipcode": zips, "ruca_code": [1, 1, 1, 1, 1, 2, 2, 4, 7, 1]}).to_csv(root / "ruca.csv", index=False)
    pd.DataFrame({"zcta5_fips": zips, "sdi_score": [5, 20, 30, 38, 45, 55, 60, 70, 85, 95]}).to_csv(root / "sdi.csv", index=False)
    return db


def run(root: Path, name: str = "out", **changes) -> Path:
    """``run_study`` as the paper runs it (package preset, ``ederri`` profile, protocol cohort), without figures or a document."""
    from omop_etl import study_report
    from omop_etl.study_run import run_study

    out = root / name
    settings = dict(sites=SITES, start="2018-06-01", end="2020-11-30", ruca_crosswalk=root / "ruca.csv", sdi_table=root / "sdi.csv", n_bootstraps=3, loso=False,
                    figures=False, document=False, observation_period_cap="2022-12-31",
                    allow_data_gaps=["labs", "vitals", "medications", "feature_skipped", "column_missing"])
    grid = study_report.default_model_grid
    first = {k: (scale, configs[:1]) for k, (scale, configs) in grid(n_jobs=1).items()}      # each model's fixed benchmark: quick, and no choice between near ties
    with warnings.catch_warnings(), mock.patch.object(study_report, "default_model_grid", lambda *a, **k: first):
        warnings.simplefilter("ignore")
        run_study(root / "db", out, **{**settings, **changes})
    return out

