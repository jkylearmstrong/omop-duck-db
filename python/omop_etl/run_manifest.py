"""Reproducibility manifest for every pipeline run (FR-A5).

Each CLI entry point can write ``run_manifest.json`` recording package / interpreter / DuckDB versions, random seeds,
SHA-256 of the input files and of the feature spec, the git commit, wall time and the cohort size at every attrition step.
Pass ``con=`` to record the vocabulary release the run used (``vocabulary_version``, ODD-10) and ``outputs=`` / ``add_output``
to hash the files the run wrote, so a reviewer can tell that the files they were given are the ones the run produced.
:func:`verify_manifest` (``omop-duckdb verify-manifest`` / ``--verify-manifest``) re-hashes the inputs before scoring, so a
changed input file fails fast.

Pass ``con=`` and the manifest also carries ``provenance`` (:func:`run_provenance`): the package, DuckDB and vocabulary versions
and a fingerprint of the database, the same identity :func:`omop_etl.dqd_catalog.dqd_provenance` stamps into DQD results. Before
results from several sites are pooled, :func:`check_pooling_compatibility` compares those stamps (and the run options) across the
sites' manifests and refuses to pool outputs made with other package, DuckDB or vocabulary versions.
"""

from __future__ import annotations

import hashlib
import json
import re
import platform
import shutil
import subprocess
import sys
import time
import warnings
import datetime as _dt
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from omop_etl.jsonio import strict_dumps  # noqa: E402
from omop_etl._duckdb_compat import fetchone
from omop_etl._log import get_logger as _debug_log

__all__ = ["RunManifest", "ManifestVerificationError", "verify_manifest", "file_sha256", "vocabulary_info", "database_fingerprint",
           "run_provenance", "check_pooling_compatibility", "PoolingCompatibilityError", "POOLING_CHECKS"]

#: 2 (0.49.0): adds ``provenance`` (versions and database fingerprint). Readers of version 1 files still work: every check falls
#: back to the ``packages`` and ``vocabulary`` keys that version 1 already had.
MANIFEST_VERSION = 2

#: What :func:`check_pooling_compatibility` compares across sites, and why a difference matters.
POOLING_CHECKS: dict[str, str] = {
    "package_version": "omop-duck-db version: cohort, feature and model defaults change between releases",
    "duckdb_version": "DuckDB major.minor: a 2.x database cannot be read by 1.x, and aggregate float sums can differ between lines",
    "vocabulary_version": "OMOP vocabulary release: concept hierarchies (concept_ancestor) decide which codes a feature counts",
    "cdm_version": "OMOP CDM major.minor (cdm_source.cdm_version): tables and columns differ between 5.3 and 5.4",
    "options": "the run options the sites were asked to use (window, preset, decisions ...): pooled cells must mean the same thing",
}


class PoolingCompatibilityError(ValueError):
    """Outputs from several sites were made with different package, DuckDB or vocabulary versions or options."""

    def __init__(self, message: str, report: Mapping[str, Any]):
        super().__init__(message)
        self.report = dict(report)


class ManifestVerificationError(RuntimeError):
    """An input recorded in the manifest is missing or changed."""


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pkg_versions() -> dict[str, str | None]:
    from importlib import metadata

    out: dict[str, str | None] = {}
    for name in ("omop-duck-db", "duckdb", "pandas", "numpy", "pyarrow", "sqlalchemy", "xgboost", "onnxruntime", "scipy",
                 "scikit-learn", "matplotlib"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    if out["omop-duck-db"] is None:
        try:
            from omop_etl import __version__

            out["omop-duck-db"] = __version__
        except Exception as _exc:
            _debug_log(__name__).debug("ignored: %s: %s", type(_exc).__name__, _exc)
    return out


def vocabulary_info(con: Any) -> dict[str, Any]:
    """Which OMOP vocabulary release a connection holds: ``{"vocabulary_version", "n_concepts", "vocabularies"}``.

    ``vocabulary_version`` is the release string Athena stores in the ``vocabulary`` row with ``vocabulary_id = 'None'``
    (``None`` when the table or row is absent). ``vocabularies`` maps each vocabulary_id to its own version, so a reviewer can
    see e.g. which LOINC and SNOMED releases were in the build. Never raises: a database without a vocabulary gives ``None`` values.
    """
    info: dict[str, Any] = {"vocabulary_version": None, "n_concepts": None, "vocabularies": {}}
    if con is None:
        return info
    try:
        rows = con.execute("SELECT vocabulary_id, vocabulary_version FROM vocabulary").fetchall()
        info["vocabularies"] = {str(a): (None if b is None else str(b)) for a, b in rows if str(a) != "None"}
        for a, b in rows:
            if str(a) == "None" and b is not None:
                info["vocabulary_version"] = str(b)
    except Exception as _exc:
        _debug_log(__name__).debug("ignored: %s: %s", type(_exc).__name__, _exc)
    try:
        info["n_concepts"] = int(fetchone(con.execute("SELECT COUNT(*) FROM concept"))[0])
    except Exception as _exc:
        _debug_log(__name__).debug("ignored: %s: %s", type(_exc).__name__, _exc)
    return info


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def database_fingerprint(con: Any) -> dict[str, Any]:
    """Identity of the database behind ``con``: ``{"database_fingerprint": "sha256:...", "database_tables": n}``.

    A SHA-256 over every table of the connection's current schema, its columns and types, and its row count, so two runs on the
    same CDM give the same value and a reloaded or changed CDM gives another. It reads no file bytes (cheap on a large CDM) and
    holds no path, file name or count: a path can name a site. The same value as R's ``database_fingerprint()`` and as the
    fingerprint in :func:`omop_etl.dqd_catalog.dqd_provenance`.

    A view counts by name only. The vocabulary tables of a site database can be views over an attached ``central_vocab``
    (:func:`omop_etl.build_omop_cdm.attach_central_vocabulary`); they cannot be read when the file is opened alone, and the
    fingerprint must be the same with and without the vocabulary file. Their release is in ``vocabulary_version`` instead.
    """
    where = "WHERE table_catalog = current_database() AND table_schema = current_schema()"
    db, schema = fetchone(con.execute("SELECT current_database(), current_schema()"))
    views = {r[0] for r in con.execute(f"SELECT lower(table_name) FROM information_schema.tables {where} AND table_type = 'VIEW'").fetchall()}
    cols = con.execute(f"SELECT lower(table_name), lower(column_name), upper(data_type) FROM information_schema.columns {where} "
                       "ORDER BY 1, ordinal_position").fetchall()
    tables: dict[str, list[str]] = {v: [] for v in views}
    for t, c, d in cols:
        if t not in views:
            tables.setdefault(t, []).append(f"{c}:{d}")
    h = hashlib.sha256()
    for t in sorted(tables):
        if t in views:
            h.update(f"{t}|view\n".encode("utf-8"))
            continue
        # the full name: a temporary view of the same name (a capped observation_period) must not be counted instead
        n = fetchone(con.execute(f"SELECT count(*) FROM {_q(db)}.{_q(schema)}.{_q(t)}"))[0]
        h.update(f"{t}|{','.join(tables[t])}|{int(n)}\n".encode("utf-8"))
    return {"database_fingerprint": "sha256:" + h.hexdigest(), "database_tables": len(tables)}


def _package_version() -> str | None:
    try:
        from omop_etl.package_citations import omop_duck_db_version

        return omop_duck_db_version()  # the code that ran, even from a checkout over an older installed package
    except Exception:  # noqa: BLE001
        try:
            from omop_etl import __version__

            return __version__
        except Exception:  # noqa: BLE001
            return None


def run_provenance(con: Any = None) -> dict[str, Any]:
    """The stamp every output of a run carries: package, DuckDB and vocabulary versions and the database fingerprint.

    ``{"package", "package_version", "language", "language_version", "duckdb_version", "vocabulary_version", "cdm_version",
    "database_fingerprint", "database_tables"}``. Without ``con`` the database keys are ``None``. ``vocabulary_version`` is the
    Athena release row of the ``vocabulary`` table (``vocabulary_id = 'None'``), else that row in an attached ``central_vocab``,
    else ``cdm_source.vocabulary_version`` (free text a site wrote, so attach the vocabulary file first when there is one);
    ``cdm_version`` is ``cdm_source.cdm_version`` (``None`` when the table or value is missing). Nothing
    in it names a site, a path or a count, so it can go into shareable files. R's ``run_provenance()`` returns the same keys
    (``language = "R"``), so manifests from either language can be compared by :func:`check_pooling_compatibility`.
    """
    import duckdb

    out: dict[str, Any] = {"package": "omop-duck-db", "package_version": _package_version(), "language": "python",
                           "language_version": sys.version.split()[0], "duckdb_version": duckdb.__version__,
                           "vocabulary_version": None, "cdm_version": None, "database_fingerprint": None,
                           "database_tables": None}
    if con is None:
        return out
    try:
        out.update(database_fingerprint(con))
    except Exception as exc:  # noqa: BLE001 - not a DuckDB connection, or no catalog: the versions are still worth stamping
        # the type only: a message can hold a path
        warnings.warn(f"the database could not be fingerprinted ({type(exc).__name__}): a later change to it will not be detected",
                      stacklevel=2)
    vocab = vocabulary_info(con).get("vocabulary_version")
    if vocab is None:
        try:
            row = fetchone(con.execute("SELECT max(vocabulary_version) FROM central_vocab.main.vocabulary WHERE vocabulary_id = 'None'"))
            vocab = None if not row or row[0] is None else str(row[0])
        except Exception:  # noqa: BLE001 - no central vocabulary attached
            vocab = None
    if vocab is None:
        try:
            # the ETL writes 'Unknown' there when it found no release row: not a release
            row = fetchone(con.execute("SELECT max(vocabulary_version) FROM cdm_source "
                                       "WHERE lower(trim(vocabulary_version)) NOT IN ('', 'unknown')"))
            vocab = None if not row or row[0] is None else str(row[0])
        except Exception:  # noqa: BLE001
            vocab = None
    out["vocabulary_version"] = vocab
    try:
        row = fetchone(con.execute("SELECT max(cdm_version) FROM cdm_source"))
        out["cdm_version"] = None if not row or row[0] is None else str(row[0])
    except Exception:  # noqa: BLE001 - no cdm_source table
        out["cdm_version"] = None
    return out


def _major_minor(v: Any) -> str | None:
    if v is None:
        return None
    parts = str(v).split(".")
    return ".".join(parts[:2])


def _cdm_major_minor(v: Any) -> str | None:
    """``"v5.4"``, ``"5.4.0"`` and ``"CDM v5.4"`` all compare as ``"5.4"``."""
    if v is None or str(v).strip() == "":
        return None
    txt = str(v).strip()
    m = re.search(r"(\d+)(?:\.(\d+))?", txt)
    if not m:
        return txt
    return m.group(1) + ("." + m.group(2) if m.group(2) is not None else "")


def _release(v: Any) -> Any:
    """A vocabulary release, or ``None`` for the ``'Unknown'`` the ETL writes when it found no release row."""
    return None if v is None or str(v).strip().lower() in ("", "unknown") else v


def _option_json(v: Any) -> str:
    """Canonical JSON of an option value. A whole float is written as an integer, as R writes it (``5`` and ``5.0`` are equal)."""
    def norm(x: Any) -> Any:
        if isinstance(x, float) and x.is_integer():
            return int(x)
        if isinstance(x, Mapping):
            return {str(k): norm(w) for k, w in x.items()}
        if isinstance(x, (list, tuple)):
            return [norm(w) for w in x]
        return x

    return json.dumps(norm(v), sort_keys=True, default=str)


def _stamp(man: Mapping[str, Any]) -> dict[str, Any]:
    """The comparable values of one manifest: version 2 ``provenance`` first, then version 1 keys (``packages``,
    ``vocabulary``), then a top-level or ``extra`` ``package_version`` / ``vocabulary_version`` / ``cdm_version`` (hand-made or
    federated manifests)."""
    prov = dict(man.get("provenance") or {})
    pk = dict(man.get("packages") or {})
    voc = dict(man.get("vocabulary") or {})
    ext = dict(man.get("extra") or {})

    def first(*vals: Any) -> Any:
        return next((v for v in vals if v is not None and v != ""), None)

    return {"package_version": first(prov.get("package_version"), pk.get("omop-duck-db"), pk.get("omopduckdb"),
                                     man.get("package_version"), ext.get("package_version")),
            "duckdb_version": _major_minor(first(prov.get("duckdb_version"), pk.get("duckdb"), man.get("duckdb_version"),
                                                 ext.get("duckdb_version"))),
            "vocabulary_version": first(*(_release(d.get("vocabulary_version")) for d in (prov, voc, man, ext))),
            "cdm_version": _cdm_major_minor(first(prov.get("cdm_version"), man.get("cdm_version"), ext.get("cdm_version"))),
            "options": man.get("options")}


def check_pooling_compatibility(manifests: Mapping[str, Mapping[str, Any] | str | Path], *, allow: Iterable[str] = (),
                                checks: Iterable[str] = tuple(POOLING_CHECKS)) -> dict[str, Any]:
    """Checks, before pooling, that every site's output was made with the same versions and options.

    ``manifests`` maps an anonymous site label to its manifest (a dict, or the path of a ``manifest.json`` /
    ``run_manifest.json`` from Python or R). Compared (``checks``, see :data:`POOLING_CHECKS`): ``package_version`` exactly,
    ``duckdb_version`` by major.minor, ``vocabulary_version`` exactly, ``cdm_version`` by major.minor, and ``options`` (the
    manifest's ``options`` dict) key by key. A value that is unknown at some sites but known at others is a difference too, and so
    is a version, or the ``options``, that no site recorded, since nothing shows that the sites agree; it is also listed under
    ``unrecorded``. Each difference not named in ``allow`` raises :class:`PoolingCompatibilityError`, whose message lists the labels and values; otherwise returns the
    report ``{"sites", "values": {check: {value: [labels]}}, "differences": [...], "allowed": [...], "unrecorded": [...]}``.
    Labels must already be anonymous: the report goes into shareable run records. This is the one pooling check of the package:
    every entry point that pools site outputs should call it rather than compare versions itself.
    """
    if not manifests:
        raise ValueError("manifests is empty: there is nothing to compare (give {site label: manifest})")
    checks = list(checks)
    bad = sorted(set(checks) - set(POOLING_CHECKS))
    if bad:
        raise ValueError(f"unknown pooling check(s) {bad}; choose from {sorted(POOLING_CHECKS)}")
    allow_set = {str(a) for a in allow}
    unknown = allow_set - set(POOLING_CHECKS) - {"all"}
    if unknown:
        raise ValueError(f"allow: unknown name(s) {sorted(unknown)}; give {sorted(POOLING_CHECKS)} or 'all'")
    stamps: dict[str, dict[str, Any]] = {}
    for label, man in manifests.items():
        if not isinstance(man, Mapping):
            man = json.loads(Path(man).read_text(encoding="utf-8"))
        stamps[str(label)] = _stamp(man)
    values: dict[str, dict[str, list[str]]] = {}
    differences: list[dict[str, Any]] = []
    for check in checks:
        if check == "options" and len(stamps) > 1 and all(s["options"] is None for s in stamps.values()):
            values[check] = {"unknown": list(stamps)}
            differences.append({"check": check, "values": values[check]})
            continue
        if check == "options":
            keys = sorted({k for s in stamps.values() for k in (s["options"] or {})})
            diff_keys = [k for k in keys if len({_option_json((s["options"] or {}).get(k)) for s in stamps.values()}) > 1]
            if any(s["options"] is None for s in stamps.values()) and any(s["options"] is not None for s in stamps.values()):
                diff_keys = ["(options not recorded at some sites)"] + diff_keys
            by: dict[str, list[str]] = {}
            for lab, s in stamps.items():
                by.setdefault(_option_json(s["options"]), []).append(lab)
            values[check] = by
            if diff_keys:
                differences.append({"check": check, "keys": diff_keys, "values": by})
            continue
        by = {}
        for lab, s in stamps.items():
            by.setdefault(str(s[check]) if s[check] is not None else "unknown", []).append(lab)
        values[check] = by
        if len(by) > 1 or (len(stamps) > 1 and "unknown" in by):
            differences.append({"check": check, "values": by})
    allowed = [d for d in differences if "all" in allow_set or d["check"] in allow_set]
    failing = [d for d in differences if d not in allowed]
    unrecorded = [c for c in checks if c != "options" and set(values.get(c, {})) == {"unknown"}]
    if "options" in checks and stamps and all(s["options"] is None for s in stamps.values()):
        unrecorded.append("options")
    report = {"sites": sorted(stamps), "values": values, "differences": differences, "allowed": [d["check"] for d in allowed],
              "unrecorded": unrecorded}
    if failing:
        lines = []
        for d in failing:
            vals = "; ".join(f"{v}: {', '.join(sorted(labs))}" for v, labs in sorted(d["values"].items()))
            extra = f" (keys: {', '.join(d['keys'])})" if d.get("keys") else ""
            what = "was not recorded by any site" if set(d["values"]) == {"unknown"} else "differs across sites"
            lines.append(f"  {d['check']}{extra} {what} -> {vals}\n    why it matters: {POOLING_CHECKS[d['check']]}")
        raise PoolingCompatibilityError(
            "the site outputs cannot be pooled as they are:\n" + "\n".join(lines) +
            "\nRe-run the sites on the same release, DuckDB line, vocabulary, CDM version and options, or name the check(s) in allow=[...] "
            "(allow_mismatch=[...] in the pooling functions) to pool anyway (the difference is then recorded).", report)
    return report


def _git_commit(cwd: str | Path | None) -> str | None:
    git = shutil.which("git")
    if not git:
        return None
    try:
        r = subprocess.run([git, "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _r_version() -> str | None:
    r = shutil.which("Rscript")
    if not r:
        return None
    try:
        p = subprocess.run([r, "--version"], capture_output=True, text=True, timeout=20)
        return (p.stderr or p.stdout).strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


class RunManifest:
    """Collects run provenance; use as a context manager or call :meth:`write`.

    >>> with RunManifest("cohort define", seeds={"random_state": 42}, inputs=["site.duckdb"]) as m:  # doctest: +SKIP
    ...     cohort = define_study_cohort(con)
    ...     m.add_attrition(cohort.attrs["attrition"])
    >>> m.write("run_manifest.json")  # doctest: +SKIP
    """

    def __init__(self, entry_point: str, *, seeds: Mapping[str, Any] | None = None,
                 inputs: Iterable[str | Path] = (), feature_spec: str | Path | None = None,
                 extra: Mapping[str, Any] | None = None, git_dir: str | Path | None = None, include_r: bool = False,
                 con: Any = None, outputs: Iterable[str | Path] = ()):
        self.entry_point = entry_point
        self.seeds = dict(seeds or {})
        self.inputs = [Path(p) for p in inputs]
        self.feature_spec = None if feature_spec is None else Path(feature_spec)
        self.extra = dict(extra or {})
        self.outputs = [Path(p) for p in outputs]
        self.vocabulary = vocabulary_info(con) if con is not None else None
        self.provenance = run_provenance(con) if con is not None else None
        self.options = None
        self.attrition: list[dict[str, Any]] = []
        self._git_dir = git_dir
        self._include_r = include_r
        self._t0 = time.perf_counter()
        self._started = _dt.datetime.now(_dt.timezone.utc)
        self.wall_time_seconds: float | None = None

    def add_input(self, path: str | Path) -> None:
        """Records an input file (hashed when the manifest is written; add it once it is in its final state)."""
        self.inputs.append(Path(path))

    def add_output(self, path: str | Path) -> None:
        """Records a file the run wrote (hashed when the manifest is written; add it once it is complete)."""
        self.outputs.append(Path(path))

    def set_connection(self, con: Any) -> None:
        """Records the vocabulary release and the provenance stamp of ``con`` (also done at construction when ``con=`` is given)."""
        self.vocabulary = vocabulary_info(con)
        self.provenance = run_provenance(con)

    def set_options(self, options: Mapping[str, Any]) -> None:
        """Records the run options sites must share to be pooled (compared by :func:`check_pooling_compatibility`)."""
        self.options = json.loads(json.dumps(dict(options), sort_keys=True, default=str))

    def add_step(self, step: str, n: int, **detail: Any) -> None:
        self.attrition.append({"step": str(step), "n": int(n), **detail})

    def add_attrition(self, attrition: Any) -> None:
        """Takes ``define_study_cohort(...).attrs['attrition']`` (a list of dicts) or the equivalent DataFrame."""
        rows = attrition.to_dict("records") if hasattr(attrition, "to_dict") else list(attrition)
        for r in rows:
            step = r.get("step") or r.get("step_name") or r.get("name") or str(len(self.attrition))
            n = r.get("subjects_retained", r.get("n_patients", r.get("n", 0)))
            self.add_step(step, int(n))

    def finish(self) -> "RunManifest":
        self.wall_time_seconds = round(time.perf_counter() - self._t0, 3)
        return self

    def __enter__(self) -> "RunManifest":
        return self

    def __exit__(self, *exc) -> None:
        self.finish()

    def to_dict(self) -> dict[str, Any]:
        if self.wall_time_seconds is None:
            self.finish()
        return {
            "manifest_version": MANIFEST_VERSION, "entry_point": self.entry_point,
            "started": self._started.isoformat(timespec="seconds"), "wall_time_seconds": self.wall_time_seconds,
            "python": sys.version.split()[0], "platform": platform.platform(),
            "r_version": _r_version() if self._include_r else None,
            "packages": _pkg_versions(), "seeds": self.seeds,
            "git_commit": _git_commit(self._git_dir),
            "inputs": {str(p): file_sha256(p) for p in self.inputs},
            "feature_spec": None if self.feature_spec is None else {"path": str(self.feature_spec),
                                                                    "sha256": file_sha256(self.feature_spec)},
            "attrition": self.attrition, "extra": self.extra,
            "vocabulary": self.vocabulary,
            "provenance": self.provenance if self.provenance is not None else run_provenance(None),
            "options": self.options,
            "outputs": {str(p): file_sha256(p) for p in self.outputs},
        }

    def write(self, path: str | Path = "run_manifest.json") -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(strict_dumps(self.to_dict(), indent=2, sort_keys=True, default=str), encoding="utf-8")
        return p


def verify_manifest(path: str | Path, *, base_dir: str | Path | None = None,
                    attrition: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Re-hashes every recorded input and output (and the feature spec) and optionally compares attrition counts.

    Raises :class:`ManifestVerificationError` listing each changed / missing file or differing count; returns the loaded
    manifest when everything matches. Relative input paths resolve against ``base_dir`` (default: current directory).
    """
    m = json.loads(Path(path).read_text(encoding="utf-8"))
    base = Path(base_dir) if base_dir else Path.cwd()
    problems: list[str] = []
    entries = dict(m.get("inputs", {}))
    entries.update(m.get("outputs") or {})
    if m.get("feature_spec"):
        entries[m["feature_spec"]["path"]] = m["feature_spec"]["sha256"]
    for name, want in entries.items():
        f = Path(name)
        f = f if f.is_absolute() else base / f
        if not f.is_file():
            problems.append(f"{name}: file not found")
        elif file_sha256(f) != want:
            problems.append(f"{name}: SHA-256 changed since the manifest was written")
    if attrition is not None:
        old = [(a["step"], a["n"]) for a in m.get("attrition", [])]
        new = [(a["step"], int(a["n"])) for a in attrition]
        if old != new:
            problems.append(f"attrition counts differ: manifest {old} vs rerun {new}")
    if problems:
        raise ManifestVerificationError("Manifest verification failed:\n  " + "\n  ".join(problems))
    return m
