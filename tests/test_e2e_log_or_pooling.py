"""From raw PCORnet files to one pooled odds ratio: ETL, local logistic model, run manifest, pooling at the hub. R: test-e2e-log-or-pooling.R."""
import duckdb
import numpy as np
import pytest
from test_issue69_e2e_sister_sites import _build_central_vocab, _write_pcornet_sister_site

from omop_etl import build_schema, etl_pcornet, federated_meta_analysis
from omop_etl.run_manifest import RunManifest

sm = pytest.importorskip("statsmodels.api")


def _site(folder, index, vocab):
    raw, db = folder / f"raw{index}", folder / f"site{index}.duckdb"
    _write_pcornet_sister_site(raw, index, n_patients=300)
    with duckdb.connect(str(db)) as con:
        build_schema(con)
    etl_pcornet(str(raw), str(db), central_vocab=str(vocab), data_cutoff="2020-12-31", key_check="ignore")
    with duckdb.connect(str(db)) as con:
        con.execute(f"ATTACH IF NOT EXISTS '{vocab.as_posix()}' AS central_vocab (READ_ONLY)")
        d = con.execute("""
            SELECT CAST(p.gender_concept_id = 8532 AS INTEGER) AS x,
                   CAST(EXISTS (SELECT 1 FROM visit_occurrence w WHERE w.person_id = v.person_id AND w.visit_concept_id = 9201
                                AND w.visit_start_date > v.visit_end_date AND w.visit_start_date <= v.visit_end_date + INTERVAL 30 DAY) AS INTEGER) AS y
            FROM visit_occurrence v JOIN person p USING (person_id) WHERE v.visit_concept_id = 9201 AND v.visit_start_date = DATE '2019-06-01'
        """).df()
        manifest = RunManifest("site log odds ratio", con=con)
        manifest.set_options({"model": "readmit ~ female", "days": 30})
        manifest = manifest.to_dict()
    fit = sm.Logit(d["y"], sm.add_constant(d["x"])).fit(disp=0)
    n = d.groupby(["x", "y"]).size()
    assert len(d) == 300 and len(n) == 4
    assert fit.params["x"] == pytest.approx(np.log(n[0, 0] * n[1, 1] / (n[0, 1] * n[1, 0])), abs=1e-6)
    assert fit.bse["x"] == pytest.approx(np.sqrt((1 / n).sum()), rel=1e-4)
    return fit.params["x"], fit.bse["x"], manifest


def test_raw_files_at_three_sites_give_one_pooled_odds_ratio(tmp_path):
    vocab = tmp_path / "central_vocabulary.duckdb"
    _build_central_vocab(vocab)
    sites = {f"Site {c}": _site(tmp_path, i, vocab) for i, c in enumerate("ABC", start=1)}
    b, se = (np.array([s[k] for s in sites.values()]) for k in (0, 1))
    w = 1 / se**2
    fixed = (w * b).sum() / w.sum()
    kw = dict(estimates=b, std_errors=se, sites=list(sites), effect_type="log_or", manifests={k: s[2] for k, s in sites.items()})
    res = federated_meta_analysis(model="fixed", **kw).data
    assert res["pooled_estimate"] == pytest.approx(fixed)
    assert [res["exp_ci_lower"], res["pooled_exp_estimate"], res["exp_ci_upper"]] == pytest.approx(
        list(np.exp(fixed + np.array([-1, 0, 1]) * 1.959963984540054 / np.sqrt(w.sum()))))
    assert res["compatibility"]["differences"] == []
    q = (w * (b - fixed) ** 2).sum()
    tau2 = max(0.0, (q - 2) / (w.sum() - (w**2).sum() / w.sum()))
    wr = 1 / (se**2 + tau2)
    assert federated_meta_analysis(model="random", **kw).data["pooled_estimate"] == pytest.approx((wr * b).sum() / wr.sum())
