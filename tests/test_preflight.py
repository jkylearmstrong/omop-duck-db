"""The run preflight: what each check finds, and every way a failure could slip through the gate."""
import csv
import datetime as dt
import json
from pathlib import Path

import duckdb
import pytest

from omop_etl import __version__
from omop_etl.preflight import (CHECKS, NEVER_OVERRIDE, ClearedRun, PreflightCheck, PreflightError, PreflightReport, clear_run,
                                measure_preflight_baseline, read_preflight_report, run_preflight, write_preflight_templates)

FIX = Path(__file__).parent / "testthat" / "fixtures"
TODAY = dt.date(2021, 6, 1)
SIGNED = {"reason": "Looked at and accepted.", "person": "A. Tester", "date": "2021-05-01"}


class World:
    def __init__(self, root):
        self.root, self.dbs = root, {}
        for s in ("Site A", "Site B"):
            self.dbs[s] = root / f"{s[-1]}.duckdb"
            with duckdb.connect(str(self.dbs[s])) as con:
                con.execute((FIX / "preflight_site.sql").read_text(encoding="utf-8"))
        template = write_preflight_templates(root / "blank")[0]
        self.terms = json.loads(template.read_text(encoding="utf-8"))
        self.terms.update(study_window={"start": "2018-01-01", "end": "2020-04-01"}, package_version=__version__, vocabulary_version="v5.0 TEST", observation_period_cap="none",
                          sites=["Site A", "Site B"])

    def put(self, name, data):
        p = self.root / f"{name}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def sql(self, site, sql):
        with duckdb.connect(str(self.dbs[site])) as con:
            con.execute(sql)

    def run(self, terms=None, **kw):
        return run_preflight(self.put("terms", {**self.terms, **(terms or {})}), self.dbs, today=TODAY, **kw)

    def site_file(self, site="Site A", codes=(), limits=()):
        extra = {**SIGNED, "review_by": "2021-12-31"}
        return {site: self.put(f"file_{site[-1]}", {"format": 1, "site": site, "local_codes": [{**extra, **c} for c in codes], "limits": [{**extra, **x} for x in limits]})}

    def override(self, rep, pairs, **change):
        return self.put("overrides", {"format": 1, "report_id": rep.report_id, "overrides": [{"check": c, "site": s, **SIGNED, **change} for c, s in pairs]})

    def clean(self):
        """No failure is left: the local procedure code is mapped at both sites."""
        for s in self.dbs:
            self.sql(s, "UPDATE procedure_occurrence SET procedure_concept_id = 2000000")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_every_check_matches_the_values_r_is_tested_against(world):
    rep = world.run()
    with open(FIX / "preflight_expected.csv", newline="") as fh:
        want = [(r["check"], int(r["numerator"]), int(r["denominator"]), int(r["explained"]), r["verdict"]) for r in csv.DictReader(fh)]
    for site in world.dbs:
        assert [(c.check, c.numerator, c.denominator, c.explained, c.verdict) for c in rep.checks if c.site == site] == want
    assert rep.get("package_version").verdict == "pass" and {c.check for c in rep.checks} == set(CHECKS)
    back = read_preflight_report(rep.write(world.root / "report.json"))
    assert back == rep and back.report_id == rep.report_id


def test_gate_stops_on_a_failure_and_clears_a_clean_report(world):
    with pytest.raises(PreflightError) as e:
        clear_run(world.run())
    assert e.value.failures == [("unmapped_procedures", "Site A", "fail"), ("unmapped_procedures", "Site B", "fail")]
    world.clean()
    ok = clear_run(world.run())
    assert ok.record()["cleared"] is True and ok.record()["n_warnings"] == 2 and "Site" not in json.dumps(ok.record())
    with pytest.raises(TypeError):
        ClearedRun(world.run(), 0)
    with pytest.raises(AttributeError):
        ok.report = None


def test_overrides_cover_one_check_at_one_site_of_one_report(world):
    rep = world.run()
    both = [("unmapped_procedures", "Site A"), ("unmapped_procedures", "Site B")]
    assert clear_run(rep, world.override(rep, both), today=TODAY).n_overrides == 2
    with pytest.raises(PreflightError, match="unmapped_procedures at Site B"):
        clear_run(rep, world.override(rep, both[:1]), today=TODAY)
    for pairs in ([("all", "all")], [("unmapped_procedures", "all")], [("unmapped_drugs", "Site A")], both + both[:1]):
        with pytest.raises(ValueError):
            clear_run(rep, world.override(rep, pairs), today=TODAY)
    for change in ({"reason": " "}, {"person": ""}, {"date": "2021-07-01"}, {"date": "soon"}):
        with pytest.raises(ValueError):
            clear_run(rep, world.override(rep, both, **change), today=TODAY)
    signed = world.override(rep, both)
    world.sql("Site B", "INSERT INTO person VALUES (9999)")                       # the database changed: the signature lapses
    with pytest.raises(ValueError, match="another report"):
        clear_run(world.run(), signed, today=TODAY)


@pytest.mark.parametrize("table", ["measurement", "person", "concept_ancestor", "concept"])
@pytest.mark.parametrize("how", ["DELETE FROM", "DROP TABLE"])
@pytest.mark.filterwarnings("ignore")
def test_a_missing_or_empty_table_blocks_and_cannot_be_overridden(world, table, how):
    world.clean()
    world.sql("Site B", f"{how} {table}")
    rep = world.run()
    name = "vocabulary" if table.startswith("concept") else f"table_{table}"
    assert rep.get(name, "Site B").verdict == "fail" and name in NEVER_OVERRIDE
    with pytest.raises(PreflightError, match=name):
        clear_run(rep)
    with pytest.raises(ValueError, match="cannot be overridden"):
        clear_run(rep, world.override(rep, [(name, "Site B")]), today=TODAY)


def test_a_check_that_cannot_run_blocks(world):
    world.clean()
    world.sql("Site A", "ALTER TABLE measurement DROP COLUMN unit_source_value")
    with pytest.warns(UserWarning, match="hba1c_unit could not be measured"):
        rep = world.run()
    assert rep.get("hba1c_unit", "Site A").verdict == "not_run"
    with pytest.raises(PreflightError, match="hba1c_unit at Site A: not run"):
        clear_run(rep)


def test_a_report_with_a_check_missing_twice_or_edited_is_refused(world):
    world.clean()
    rep = world.run()
    parts = {k: getattr(rep, k) for k in rep.__dataclass_fields__}
    for checks in (rep.checks[:-1], rep.checks + rep.checks[-1:], ()):
        with pytest.raises(PreflightError, match="exactly once"):
            clear_run(PreflightReport(**{**parts, "checks": checks}))
    with pytest.raises(PreflightError, match="not a check result"):
        clear_run(PreflightReport(**{**parts, "checks": ({"check": "x"},)}))
    with pytest.raises(ValueError, match="does not follow"):
        PreflightCheck("unmapped_drugs", "Site A", 90, 100, warn=0.1, fail=0.2, verdict="pass")
    with pytest.raises(ValueError):
        PreflightCheck("a note about a patient", "Site A")
    rec = json.loads(rep.write(world.root / "report.json").read_text())
    for c in rec["checks"]:
        if c["check"] == "unmapped_drugs":
            c.update(numerator=0, verdict="pass")
    with pytest.raises(ValueError, match="changed after it was written"):
        clear_run(world.put("edited", rec))
    with pytest.raises(ValueError, match="unknown note"):
        clear_run(world.put("extra", {**rec, "note": "x"}))


@pytest.mark.parametrize("change", [{"vocabulary_version": ""}, {"sites": []}, {"sites": ["all"]}, {"study_window": {"start": "2018-01-01"}}, {"limits": {}},
                                    {"extra": 1}, {"diabetes_drug_rule": "rxnorm_cuis"}, {"previous_report": "sha256:x"}, {"sites": ["Site A"]}])
def test_incomplete_terms_stop_before_a_database_is_opened(world, change, monkeypatch):
    monkeypatch.setattr("omop_etl.preflight._open_site", lambda *a: pytest.fail("a database was opened"))
    with pytest.raises(ValueError):
        world.run(change)


def test_wrong_versions_and_window_fail(world):
    world.clean()
    rep = world.run({"package_version": "0.0.1", "vocabulary_version": "v0", "study_window": {"start": "2010-01-01", "end": "2020-04-01"}})
    assert [rep.get(c, s).verdict for c, s in (("package_version", "all"), ("vocabulary_release", "Site A"), ("study_window", "Site A"))] == ["fail"] * 3


def test_every_criterion_must_find_someone_at_every_site(world):
    world.clean()
    world.sql("Site B", "UPDATE drug_exposure SET drug_source_value = '860975'")  # the site stores codes, so a search by name finds nobody
    with pytest.raises(PreflightError, match="diabetes_medication at Site B"):
        clear_run(world.run())


def test_a_change_in_who_meets_a_criterion_needs_a_reason(world):
    world.clean()
    first = world.run()
    clear_run(first)
    path = first.write(world.root / "first.json")
    named = {"previous_report": first.report_id}
    clear_run(world.run(named, previous=path))                                     # nothing changed
    world.sql("Site A", "UPDATE measurement SET value_as_number = 5.5 WHERE person_id = 1")
    second = world.run(named, previous=path)
    assert (second.get("diabetes_hba1c_change", "Site A").numerator, second.get("diabetes_hba1c_change", "Site B").numerator) == (1, 0)
    with pytest.raises(PreflightError, match="diabetes_hba1c_change at Site A"):
        clear_run(second)
    clear_run(second, world.override(second, [("diabetes_hba1c_change", "Site A")]), today=TODAY)


def test_site_file_explains_exact_codes_and_sets_a_signed_limit(world):
    rep = world.run(site_files={**world.site_file("Site A", codes=[{"check": "unmapped_procedures", "code": "LOC1"}]),
                                **world.site_file("Site B", limits=[{"check": "unmapped_procedures", "share": 0.19}])})
    a, b = rep.get("unmapped_procedures", "Site A"), rep.get("unmapped_procedures", "Site B")
    assert (a.numerator, a.explained, a.verdict) == (0, 80, "pass") and (b.warn, b.fail, b.verdict) == (0.2, 0.24, "warn")
    clear_run(rep)
    late = world.run(site_files=world.site_file("Site A", codes=[{"check": "unmapped_procedures", "code": "LOC1", "review_by": "2021-05-31"}]))
    assert late.get("unmapped_procedures", "Site A").verdict == "fail"             # past its review date it stops counting
    risen = world.run(site_files=world.site_file("Site B", limits=[{"check": "unmapped_procedures", "share": 0.15}]))
    assert risen.get("unmapped_procedures", "Site B").verdict == "fail"            # five points above the signed share


@pytest.mark.parametrize("entry", [{"codes": [{"check": "unmapped_procedures", "code": c}]} for c in ("", " ", "%", "LOC*", "NI", "null")]
                         + [{"codes": [{"check": "table_person", "code": "x"}]}, {"limits": [{"check": "vocabulary", "share": 0.1}]},
                            {"limits": [{"check": "diabetes_hba1c_change", "share": 0.1}]}, {"limits": [{"check": "unmapped_drugs", "share": 1}]},
                            {"limits": [{"check": "unmapped_drugs", "share": 0.1, "reason": ""}]}])
def test_site_file_cannot_excuse_blanks_patterns_or_fixed_checks(world, entry):
    with pytest.raises(ValueError):
        world.run(site_files=world.site_file(**entry))


def test_site_file_signed_for_another_site_is_refused(world):
    with pytest.raises(ValueError, match="another site"):
        world.run(site_files={"Site A": world.site_file("Site B")["Site B"]})


def test_baseline_gives_each_site_its_own_warning_band(world, monkeypatch):
    monkeypatch.setattr("omop_etl.preflight._BAND_MIN_ROWS", 10)
    world.sql("Site B", "UPDATE drug_exposure SET drug_concept_id = 1503297")
    base = measure_preflight_baseline(world.put("terms", world.terms), world.dbs, world.root / "baseline.csv")
    rep = world.run(baseline=base)
    a, b = rep.get("unmapped_drugs", "Site A"), rep.get("unmapped_drugs", "Site B")
    assert a.verdict == "pass" and a.warn_low < 0.125 < a.warn                      # usual there; the fixed limit alone warned
    assert (b.warn_low, b.warn, b.fail) == (0, 0.01, 0.2)
    assert rep.get("unmapped_procedures", "Site A").verdict == "fail"               # usual is not the same as good
    world.sql("Site A", "UPDATE drug_exposure SET drug_concept_id = 1503297")
    assert world.run(baseline=base).get("unmapped_drugs", "Site A").verdict == "warn"  # below its band as well


def test_summary_and_errors_show_no_count_or_site(world):
    text = world.run().summary()
    assert "Site" not in text and "80" not in text and "| unmapped procedures | fail |" in text
    missing = {**world.dbs, "Site B": world.root / "secret_name.duckdb"}
    with pytest.raises(ValueError) as e:
        run_preflight(world.put("terms", world.terms), missing)
    assert "secret_name" not in str(e.value)


def test_databases_are_not_changed(world):
    before = {s: p.read_bytes() for s, p in world.dbs.items()}
    world.run()
    assert before == {s: p.read_bytes() for s, p in world.dbs.items()}


def test_cleared_run_is_for_the_run_that_was_checked(world):
    world.clean()
    rep = world.run()
    ok = clear_run(rep)
    run = dict(databases=dict(rep.databases), window=("2018-01-01", "2020-04-01"), preset="package")
    ok.verify(**run)
    for change in ({"databases": {**rep.databases, "Site A": "sha256:0"}}, {"databases": {"Site A": rep.databases["Site A"]}}, {"window": ("2017-01-01", "2020-04-01")},
                   {"preset": "delivered_2026_11_11"}, {"diabetes_drug_rule": "atc_a10"}, {"diabetes_drug_records": "prescribed"},
                   {"observation_period_cap": "2020-12-31"}):
        with pytest.raises(PreflightError, match="another run"):
            ok.verify(**{**run, **change})


def test_a_pile_of_period_ends_passes_only_when_the_run_caps_it(world):
    """300 of 400 periods end on 2021-05-01, as when a missing date is filled with the build date."""
    world.clean()
    world.sql("Site A", "UPDATE observation_period SET observation_period_end_date = DATE '2021-05-01' WHERE person_id <= 300")
    world.sql("Site A", "UPDATE observation_period SET observation_period_end_date = DATE '2021-04-30' - CAST(person_id % 60 AS INTEGER) WHERE person_id > 300")

    def ends(cap):
        rep = world.run({"observation_period_cap": cap})
        return rep, rep.get("observation_period_ends", "Site A").verdict

    assert ends("none")[1] == "fail" and ends("2021-05-02")[1] == "fail"            # a cap after the pile leaves the pile in
    assert ends("2021-05-01")[1] == "pass"
    rep, verdict = ends("2020-12-31")
    assert verdict == "pass" and rep.observation_period_cap == "2020-12-31" and read_preflight_report(rep.write(world.root / "r.json")) == rep
    run = dict(databases=dict(rep.databases), window=("2018-01-01", "2020-04-01"), preset="package")
    clear_run(rep).verify(**run, observation_period_cap="2020-12-31")
    for cap in (None, "2021-01-31"):
        with pytest.raises(PreflightError, match="observation period cap"):
            clear_run(rep).verify(**run, observation_period_cap=cap)
    for bad in ("", "2020-03-31", "31.12.2020"):
        with pytest.raises(ValueError, match="observation_period_cap"):
            ends(bad)


def test_run_study_takes_only_a_cleared_run_for_the_same_databases(world):
    from omop_etl import run_study

    world.clean()
    db = world.root / "db"
    db.mkdir()
    for s, p in world.dbs.items():
        (db / f"omop_{s[-1].lower()}.duckdb").write_bytes(p.read_bytes())
    rep = world.run()
    kw = dict(sites=["a", "b"], start="2018-01-01", end="2020-04-01", document=False)
    with pytest.raises(TypeError, match="clear_run"):
        run_study(db, world.root / "o", cleared=rep, **kw)
    with pytest.raises(PreflightError, match="study window differ"):
        run_study(db, world.root / "o", cleared=clear_run(rep), **{**kw, "end": "2020-03-01"})
    with duckdb.connect(str(db / "omop_b.duckdb")) as con:
        con.execute("INSERT INTO person VALUES (9999)")
    with pytest.raises(PreflightError, match="databases differ"):
        run_study(db, world.root / "o", cleared=clear_run(rep), **kw)


def test_final_run_record_needs_a_cleared_preflight():
    from omop_etl.manuscript_checks import run_record_checks

    def result(rec):
        return {x["check"]: x["ok"] for x in run_record_checks(rec, final=True)}.get("run: final preflight cleared")

    assert result({"environment": {"omop-duck-db": "0.52.0"}}) is None              # an earlier release recorded none
    assert result({"preflight": None}) is False and result({"environment": {"omop-duck-db": "0.53.0"}}) is False
    assert result({"preflight": {"cleared": True}}) is True


def test_command_line(world, capsys):
    from omop_etl.cli import main

    def cli(*a):
        with pytest.MonkeyPatch.context() as m:
            m.setattr("sys.argv", ["omop-duckdb", "preflight", *map(str, a)])
            return main()

    terms = world.put("terms", world.terms)
    sites = [x for s, p in world.dbs.items() for x in ("--site", f"{s}={p}")]
    out = world.root / "r.json"
    assert cli("run", "--terms", terms, *sites, "--out", out, "--summary", world.root / "s.md") == 1
    assert cli("clear", "--report", out) == 1 and "unmapped_procedures at Site A" in capsys.readouterr().err
    world.clean()
    assert cli("run", "--terms", terms, *sites, "--out", out) == 0 and cli("clear", "--report", out) == 0
    assert cli("baseline", "--terms", terms, *sites, "--out", world.root / "b.csv") == 0
    assert cli("templates", world.root / "blank") == 1                              # an existing file is never replaced
