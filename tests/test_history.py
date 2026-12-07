"""0.41.0: prior-visit history tables across sites and deep arm C (the sard architecture), end to end."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
duckdb = pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
pytest.importorskip("sklearn")

from omop_etl import history as hist  # noqa: E402
from omop_etl.intra_stay import StayTokenError  # noqa: E402


def _site(db_dir: Path, parq_dir: Path, name: str, n: int = 30):
    """Stay i of person i admitted 2020-06-01. Prior visits: one 60 days before (condition 100, drug 200), one 400 days before (condition 300,
    outside the 365-day window), and a condition 900 on the admission day itself and one 5 days after (neither may appear)."""
    persons = np.arange(1, n + 1) + (1000 if name == "B" else 0)
    admit = pd.Timestamp("2020-06-01")
    feat = pd.DataFrame({"person_id": persons, "visit_occurrence_id": persons * 10, "site_source": f"src_{name}", "admit_date": admit,
                         "discharge_date": admit + pd.Timedelta(days=5)})
    feat.to_parquet(parq_dir / f"features_{name}.parquet")
    con = duckdb.connect(str(db_dir / f"omop_{name}.duckdb"))
    con.execute("CREATE TABLE visit_occurrence(visit_occurrence_id BIGINT, person_id BIGINT, visit_start_date DATE)")
    con.execute("CREATE TABLE condition_occurrence(person_id BIGINT, condition_concept_id BIGINT, condition_start_date DATE, "
                "visit_occurrence_id BIGINT)")
    con.execute("CREATE TABLE drug_exposure(person_id BIGINT, drug_concept_id BIGINT, drug_exposure_start_date DATE, visit_occurrence_id BIGINT)")
    cond, drug, vis = [], [], []
    for p in persons:
        p = int(p)
        for k, (days, c, d) in enumerate([(60, 100, 200), (400, 300, None), (0, 900, None), (-5, 901, None)]):
            vid = p * 100 + k
            day = (admit - pd.Timedelta(days=days)).date()
            vis.append((vid, p, day)); cond.append((p, c + (1 if name == "B" and c == 100 else 0), day, vid))
            if d:
                drug.append((p, d, day, vid))
    con.executemany("INSERT INTO visit_occurrence VALUES (?,?,?)", vis)
    con.executemany("INSERT INTO condition_occurrence VALUES (?,?,?,?)", cond)
    con.executemany("INSERT INTO drug_exposure VALUES (?,?,?,?)", drug)
    con.close()
    return feat


@pytest.fixture()
def study(tmp_path):
    db, priv = tmp_path / "db", tmp_path / "priv"
    db.mkdir(); priv.mkdir()
    frame = pd.concat([_site(db, priv, "A"), _site(db, priv, "B")], ignore_index=True)
    return db, priv, frame


def test_history_is_prior_visits_only_and_vocabulary_is_shared(study):
    db, priv, frame = study
    t = hist.extract_history_tokens(db, priv, ["A", "B"], min_patient_freq=1, max_visits=4, max_visit_len=3)
    assert t["tokens"].shape == (len(frame), 4, 3) and t["days_before"].shape == (len(frame), 4)
    names = [str(n) for n in t["tokenizer"].concept_list]
    assert any(n.startswith("100 - condition") for n in names) and any(n.startswith("101 - condition") for n in names)  # both sites
    assert not any(n.startswith("900 ") or n.startswith("901 ") for n in names)       # on/after admission: never
    assert not any(n.startswith("300 ") for n in names)                               # 400 days back: outside the lookback
    assert t["n_with_history"] == 1.0
    one = t["tokens"][0]
    assert (one[0] != 3).sum() == 2 and (one[1:] == 3).all()   # one prior visit: condition 100 and drug 200
    assert t["days_before"][0, 0] == 60


def test_limit_errors_and_alignment(study, tmp_path):
    db, priv, frame = study
    assert len(hist.extract_history_tokens(db, priv, ["A"], min_patient_freq=1, limit=4)["tokens"]) == 4
    with pytest.raises(StayTokenError, match="not found"):
        hist.extract_history_tokens(db, priv, ["Z"])
    with pytest.raises(StayTokenError, match="no sites"):
        hist.extract_history_tokens(db, priv, [])
    t = hist.extract_history_tokens(db, priv, ["A", "B"], min_patient_freq=1, max_visits=4, max_visit_len=3)
    man = hist.save_history_tokens(tmp_path / "out", t)
    assert man["vocab_size"] == len(t["tokenizer"].concept_list)
    back = hist.load_history_tokens(tmp_path / "out")
    shuffled = frame.sample(frac=1, random_state=0).reset_index(drop=True)
    tok, days, missing = hist.align_history_tokens(shuffled, back)
    assert missing == 0.0 and tok.shape == (len(frame), 4, 3) and days.shape == (len(frame), 4)
    assert (days[(tok != 3).any(axis=2)] > 0).all() and (days[~(tok != 3).any(axis=2)] == 0).all()
    with pytest.raises(StayTokenError, match="not in the token table"):
        hist.align_history_tokens(frame.assign(visit_occurrence_id=lambda d: d["visit_occurrence_id"] + 1), back)


def test_extract_history_script(study, tmp_path, capsys):
    import extract_history

    db, priv, _ = study
    out = tmp_path / "hist"
    assert extract_history.main(["--db-dir", str(db), "--sites", "A", "B", "--private-dir", str(priv), "--out-dir", str(out),
                                 "--min-patient-freq", "1", "--max-visits", "4", "--max-visit-len", "3", "--limit", "10"]) == 0
    assert (out / "history_tokens.npz").is_file() and (out / "history_vocabulary.json").is_file()
    assert "prior history" in capsys.readouterr().out
    assert "patient" not in json.dumps(json.loads((out / "history_vocabulary.json").read_text())).lower()
