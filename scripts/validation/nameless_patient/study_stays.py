"""Nameless-patient tests: the stays the checks run on, made up or from the study.

Study stays come from a run's private folder and are read where they are. Only stays admitted before the cut-off are used, in order of admission;
the held-out stays are dropped at once. Billing codes (DRG, MDC) are never an input. The anonymized versions also leave out race, ethnicity, site,
area measures and dates. The features are those the package built from the OMOP tables, under the package's names: a repeated one is looked up in
the package's own list of repeats, and the inputs are compared with the ones the run recorded. Low and high mean below the 10th and above the 90th percentile of the fitting stays, for every number alike.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Callable, NamedTuple

import numpy as np
import pandas as pd

BILLING = r"^(mdc|drg)_"
LEAVE_OUT = re.compile(r"^(mdc|drg)_|race|ethnic|hispanic|^sdi|^ruca|site|zip|county|date|year", re.I)
GAP = re.compile(r"(?<!principal_dx)_missing$")
AGE, SEX, PRIOR, STAY = "age_at_index", "female", "prior_ip_count", "index_los_days"  # as omop_etl's feature step names them


class Stays(NamedTuple):
    X: pd.DataFrame
    y: np.ndarray
    patient: np.ndarray
    general: Callable[[str], pd.DataFrame]  # level -> the anonymized version of X
    quasi: list[str]                        # its columns that an outsider could know
    hide: list[str]                         # of these, the ones that are no input of the full record: counted, but not given to a model
    what: str


def split(n: int) -> tuple[int, int]:
    """End of the fitting stays (earliest 85%) and of the judging stays (next 7.5%). The rest is never used."""
    return int(0.85 * n), int(0.925 * n)


def model_name(X: pd.DataFrame, name: str) -> str:
    """The column of the model matrix that holds the package's feature ``name``: itself, or the one the package keeps when both are the same."""
    from omop_etl.study_report import MODEL_DUPLICATES

    for c in (name, MODEL_DUPLICATES.get(name)):
        if c in X:
            return c
    raise SystemExit(f"the package's feature {name} is not among the model inputs. Nothing was computed. The {X.shape[1]} inputs are: {', '.join(X)}")


def compare_with_record(inputs: list[str], run_json: str) -> str:
    """The study's inputs against the ones that ``run_study`` recorded for its models."""
    recorded = json.loads(Path(run_json).read_text(encoding="utf-8")).get("model_features")
    if not recorded:
        return "The run did not record its model inputs, so they were not compared."
    new, gone = sorted(set(inputs) - set(recorded)), sorted(set(recorded) - set(inputs))
    if not new and not gone:
        return f"The {len(recorded)} study inputs are the ones the run recorded."
    return f"The run recorded {len(recorded)} study inputs. Only here: {', '.join(new) or 'none'}. Only in the record: {', '.join(gone) or 'none'}."


def study_general(X: pd.DataFrame, stay: np.ndarray | None) -> tuple[Callable[[str], pd.DataFrame], list[str]]:
    """The three anonymized versions of the study's inputs, with cut points from the fitting stays."""
    A = X.iloc[:split(len(X))[0]]
    age, female, prior = (model_name(X, c) for c in (AGE, SEX, PRIOR))
    use = [c for c in X if not LEAVE_OUT.search(c) and not GAP.search(c) and c not in (age, female, prior, STAY, "sex_unknown")]
    yes_no = {c for c in use if set(A[c].dropna().unique()) <= {0.0, 1.0}}
    flags, numbers = [c for c in use if c in yes_no], [c for c in use if c not in yes_no]
    share = A[flags].mean()
    low, high = A[numbers].quantile(0.1), A[numbers].quantile(0.9)
    state = pd.DataFrame({c: np.select([X[c].isna(), X[c] < low[c], X[c] > high[c]], [3, 1, 2], 0) for c in numbers}, index=X.index)
    sex = np.where(X["sex_unknown"] == 1, 2, X[female]) if "sex_unknown" in X else X[female]

    def general(level: str) -> pd.DataFrame:
        i = ("fine", "medium", "coarse").index(level)
        band = lambda v, edges: np.digitize(np.asarray(v, float), edges)  # noqa: E731
        out = {"age": band(X[age], ([30, 40, 50, 60, 70, 80, 90], [45, 65, 80], [65])[i]), "sex": np.asarray(sex, int),
               "prior": band(X[prior].fillna(0), ([1, 2, 3], [1], [1])[i])}
        if stay is not None:
            out["stay"] = band(stay, ([2, 4, 7, 14], [4, 8], [4])[i])
        G = pd.DataFrame(out, index=X.index)
        if level == "coarse":  # only how many, in three groups of about the same size
            for name, n in (("abnormal", state.isin([1, 2]).sum(axis=1)), ("recorded", X[flags].sum(axis=1))):
                G[name] = band(n, np.unique(n.iloc[:len(A)].quantile([1 / 3, 2 / 3])))
            return G
        keep = [c for c in flags if share[c] >= (0.01, 0.05)[i]]
        return pd.concat([G, state if level == "fine" else state.replace(2, 1), X[keep].fillna(0).astype(int)], axis=1)

    return general, ["age", "sex", "prior"] + (["stay"] if stay is not None else [])


def study(a: argparse.Namespace) -> Stays:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "python"))
    from omop_etl.challenger import drop_extra_columns, load_study_frame, temporal_split_rows
    from omop_etl.study_report import prepare_model_matrix

    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    if any(re.search(BILLING, str(c)) for c in df.attrs.get("extra_columns", [])):
        df, _ = drop_extra_columns(df, BILLING)
    extra = set(df.attrs.get("extra_columns", []))
    df = df.reset_index(drop=True)
    before, held = temporal_split_rows(df, a.cutoff)
    df = df.iloc[before].sort_values(["admit_date", "site_anon", "visit_occurrence_id"], kind="stable").reset_index(drop=True)
    X, y = prepare_model_matrix(df)
    bad = [c for c in X if re.search(BILLING, c)]
    if bad:
        raise SystemExit("billing codes are among the inputs. Nothing was computed.")
    if STAY in df:
        stay = df[STAY].to_numpy(float)
    else:  # not a model input of this run
        stay = (pd.to_datetime(df["discharge_date"]) - pd.to_datetime(df["admit_date"])).dt.days.to_numpy(float) if "discharge_date" in df else None
    if stay is not None and np.isnan(stay).any():
        raise SystemExit("some stays have no length. Nothing was computed.")
    patient = pd.factorize(pd.MultiIndex.from_frame(df[["site_anon", "person_id"]].astype(str)))[0]
    general, quasi = study_general(X, stay)
    hide = ["stay"] if stay is not None and STAY not in X else []
    return Stays(X, y.to_numpy(), patient, general, quasi, hide, f"Study stays before {a.cutoff}: {len(X):,}, {X.shape[1]} inputs. The {len(held):,} held-out stays are not used.\n"
                 + compare_with_record([c for c in X if c not in extra], a.run_json))


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--made-up", type=int, metavar="N", help="use N made-up stays")
    ap.add_argument("--seed", type=int, default=1)
    g = ap.add_argument_group("study stays (instead of --made-up)")
    g.add_argument("--private-dir")
    g.add_argument("--run-json")
    g.add_argument("--extra-features", nargs="+")
    g.add_argument("--cutoff", default="2021-08-01")


def from_arguments(ap: argparse.ArgumentParser, a: argparse.Namespace) -> Stays:
    if (a.made_up is None) == (a.private_dir is None) or (a.private_dir and not a.run_json):
        ap.error("give either --made-up, or --private-dir with --run-json")
    if a.private_dir:
        return study(a)
    if a.made_up < 5000:
        ap.error("--made-up needs at least 5,000 stays")
    from nameless_versions import QUASI, generalize, made_up_stays

    X, y, patient = made_up_stays(a.made_up, a.seed)
    common = X.iloc[:split(len(X))[0]][[c for c in X if c.startswith("dx_")]].mean()
    return Stays(X, y, patient, lambda level: generalize(X, level, common), QUASI, [], "Made-up stays: the numbers show that the checks work, and say nothing about the study.")
