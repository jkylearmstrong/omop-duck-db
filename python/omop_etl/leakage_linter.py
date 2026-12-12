"""Pre-flight static leakage linter for OMOP feature specs and SQL definitions.

Catches temporal, target, and post-index leakage *before* feature
extraction or model training runs—complementing ``omop_etl.integrity.leakage_scan``
(which audits already-materialized DataFrames).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence


DEFAULT_LEAKY_NAME_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(^|_)(readmit(ted|sion)?|readmission)(_|$)", "Feature name references readmission outcome"),
    (r"(^|_)(30d|30_day)_?(readmit|mort|death)(_|$)", "Feature name references 30-day outcome"),
    (r"(^|_)(death|mort|mortality|died)(_|$)", "Feature name references mortality outcome"),
    (r"(^|_)(outcome|target|label|y_true)(_|$)", "Feature name references target/outcome"),
    (r"(^|_)post_?(discharge|index|admit)(_|$)", "Feature name references post-index event"),
    (r"(^|_)future_?", "Feature name references future window"),
)

_INDEX = r"(?:[a-z_]\w*\.)?(?:index_date|discharge_date|cohort_start_date)\b"
_DIFF = r"\bDATE_?DIFF\s*\(\s*['\"]?\w+['\"]?\s*,\s*"
_AFTER = r"(?:>=?\s*\d|<=?\s*[1-9]|BETWEEN\s+\d)"  # days after the index: > 0, or an upper bound past it
_BEFORE = r"(?:<=?\s*(?:-\s*\d|0\b)|>=?\s*-\s*\d|BETWEEN\s+-\s*\d)"  # the same with the two dates swapped

_POST_INDEX_SQL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(index_date|discharge_date|admit_date|cohort_start_date)\s*\+\s*(?:INTERVAL\s+)?['\"]?\d+", re.I),
        "SQL adds a positive offset to index/discharge date",
    ),
    (
        re.compile(r"\bDATE_?ADD\s*\(\s*(?:['\"]?\w+['\"]?\s*,\s*\d+\s*,\s*)?(?:[a-z_]\w*\.)?(index_date|discharge_date|cohort_start_date)\b"
                   r"(?!\s*,\s*(?:INTERVAL\s*)?\(?\s*['\"]?\s*-)", re.I),
        "SQL DATE_ADD shifts index/discharge date forward",
    ),
    (
        # not `>= index_date - INTERVAL ...`: that is the start of a lookback window
        re.compile(r">=?\s*(?:[a-z_]\w*\.)?(index_date|discharge_date|cohort_start_date)\b(?!\s*-)", re.I),
        "SQL compares event date on or after index/discharge date",
    ),
    (
        re.compile(r"(?<!-)(?<!-\s)(?<![\w.])(?:[a-z_]\w*\.)?(index_date|discharge_date|cohort_start_date)\s*<=?(?!=)\s*", re.I),
        "SQL compares index/discharge date before or equal to event date",
    ),
    (
        re.compile(r"\b(readmission_date|next_admit_date|death_date|outcome_date)\b", re.I),
        "SQL references post-index outcome date column",
    ),
    (
        re.compile(rf"{_DIFF}{_INDEX}\s*,[^(),]+\)\s*{_AFTER}|{_DIFF}[^(),]+,\s*{_INDEX}\s*\)\s*{_BEFORE}", re.I),
        "SQL DATEDIFF keeps events after index/discharge date",
    ),
    (
        re.compile(rf"-\s*{_INDEX}\s*\)?\s*{_AFTER}|{_INDEX}\s*-\s*[a-z_][\w.]*\s*\)?\s*{_BEFORE}", re.I),
        "SQL date subtraction keeps events after index/discharge date",
    ),
    (
        re.compile(rf"\bBETWEEN\s+{_INDEX}(?!\s*-)", re.I),
        "SQL BETWEEN starts at index/discharge date",
    ),
    (
        # an index date on the left (`index_date > visit_end_date`) selects earlier stays, which is fine
        re.compile(rf"(?<![\w.])(?!{_INDEX})[\w.]+\s*>=?\s*(?:[a-z_]\w*\.)?"
                   r"(?:cohort_end_date|visit_end_date|observation_period_end_date)\b(?!\s*-)", re.I),
        "SQL compares event date on or after the end of the stay, cohort or observation period",
    ),
)

_DDL_OR_FUTURE_SQL = re.compile(r"\bLEAD\s*\(", re.I)


@dataclass(frozen=True)
class LeakageFinding:
    """Single static leakage finding from pre-flight linting."""

    feature: str
    severity: str  # "error" | "warning"
    rule: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class LeakageLintReport:
    """Aggregated pre-flight leakage lint report."""

    findings: list[LeakageFinding] = field(default_factory=list)
    n_features_checked: int = 0

    @property
    def n_errors(self) -> int:
        return sum(1 for f in self.findings if f.severity == "error")

    @property
    def n_warnings(self) -> int:
        return sum(1 for f in self.findings if f.severity == "warning")

    @property
    def passed(self) -> bool:
        return self.n_errors == 0

    def raise_if_failed(self) -> None:
        if not self.passed:
            msgs = "; ".join(f"[{f.feature}] {f.rule}: {f.message}" for f in self.findings if f.severity == "error")
            raise ValueError(f"Pre-flight leakage lint failed ({self.n_errors} error(s)): {msgs}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "n_features_checked": self.n_features_checked,
            "n_errors": self.n_errors,
            "n_warnings": self.n_warnings,
            "findings": [f.to_dict() for f in self.findings],
        }


def lint_feature_sql(
    sql: str,
    *,
    feature_name: str = "<sql>",
) -> list[LeakageFinding]:
    """Lint a SQL expression or query for post-index temporal leakage.

    Text patterns, not a SQL parser: a comparison with ``index_date - INTERVAL ...`` (a lookback window) passes, and the date
    columns may carry any table alias.
    """
    findings: list[LeakageFinding] = []
    if not sql or not sql.strip():
        return findings

    for pattern, msg in _POST_INDEX_SQL_PATTERNS:
        if pattern.search(sql):
            findings.append(
                LeakageFinding(
                    feature=feature_name,
                    severity="error",
                    rule="sql_post_index_reference",
                    message=msg,
                )
            )
    if _DDL_OR_FUTURE_SQL.search(sql):
        findings.append(
            LeakageFinding(
                feature=feature_name,
                severity="error",
                rule="sql_lead_window",
                message="SQL uses LEAD() window function which looks ahead to future rows",
            )
        )
    return findings


def _extract_feature_entries(spec: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> list[tuple[str, Mapping[str, Any]]]:
    if isinstance(spec, Mapping):
        if "features" in spec and isinstance(spec["features"], Mapping):
            return [(str(k), v) for k, v in spec["features"].items() if isinstance(v, Mapping)]
        if "features" in spec and isinstance(spec["features"], Sequence):
            out: list[tuple[str, Mapping[str, Any]]] = []
            for item in spec["features"]:
                if isinstance(item, Mapping):
                    name = str(item.get("name") or item.get("feature") or "<unnamed>")
                    out.append((name, item))
                elif isinstance(item, str):
                    out.append((item, {}))  # a plain list of feature names: the name check still applies
            return out
        return [(str(k), v) for k, v in spec.items() if isinstance(v, Mapping)]
    out = []
    for item in spec:
        if isinstance(item, Mapping):
            name = str(item.get("name") or item.get("feature") or "<unnamed>")
            out.append((name, item))
        elif isinstance(item, str):
            out.append((item, {}))
    return out


def lint_feature_spec(
    spec: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | Path,
    *,
    allowlist: Iterable[str] = (),
    extra_name_patterns: Sequence[tuple[str, str]] = (),
) -> LeakageLintReport:
    """Lint a feature specification dict, list, or JSON path before extraction.

    Checks:
    1. ``window_end_days`` / ``offset_days`` > 0 or ``post_index=True``.
    2. Negative ``lookback_days`` (indicating a future window), or ``window_start_days`` > 0 with no window end.
    3. ``window_start_days`` > ``window_end_days``.
    4. SQL expressions via :func:`lint_feature_sql`.
    5. Suspicious feature names (unless listed in ``allowlist``).
    """
    if isinstance(spec, (str, Path)):
        loaded = json.loads(Path(spec).read_text(encoding="utf-8"))
        spec_obj = loaded
    else:
        spec_obj = spec

    allowed = set(allowlist)
    entries = _extract_feature_entries(spec_obj)
    findings: list[LeakageFinding] = []
    name_patterns = [
        (re.compile(pat, re.I), msg)
        for pat, msg in (*DEFAULT_LEAKY_NAME_PATTERNS, *extra_name_patterns)
    ]

    for name, meta in entries:
        if name in allowed:
            continue

        if meta.get("post_index") is True:
            findings.append(
                LeakageFinding(
                    feature=name,
                    severity="error",
                    rule="post_index_flag",
                    message="Feature explicitly marked post_index=True",
                )
            )

        lookback = meta.get("lookback_days")
        if isinstance(lookback, (int, float)) and lookback < 0:
            findings.append(
                LeakageFinding(
                    feature=name,
                    severity="error",
                    rule="negative_lookback",
                    message=f"lookback_days={lookback} is negative (looks into future)",
                )
            )

        win_end = meta.get("window_end_days", meta.get("offset_days"))
        if isinstance(win_end, (int, float)) and win_end > 0:
            findings.append(
                LeakageFinding(
                    feature=name,
                    severity="error",
                    rule="positive_window_end",
                    message=f"window_end_days={win_end} extends past index date",
                )
            )

        win_start = meta.get("window_start_days")
        if (
            isinstance(win_start, (int, float))
            and isinstance(win_end, (int, float))
            and win_start > win_end
        ):
            findings.append(
                LeakageFinding(
                    feature=name,
                    severity="error",
                    rule="inverted_window",
                    message=f"window_start_days ({win_start}) > window_end_days ({win_end})",
                )
            )

        if isinstance(win_start, (int, float)) and win_start > 0 and not isinstance(win_end, (int, float)):
            findings.append(
                LeakageFinding(
                    feature=name,
                    severity="error",
                    rule="positive_window_start",
                    message=f"window_start_days={win_start} starts after index date",
                )
            )

        sql = meta.get("sql") or meta.get("expression")
        if isinstance(sql, str):
            findings.extend(lint_feature_sql(sql, feature_name=name))

        for pat, msg in name_patterns:
            if pat.search(name):
                findings.append(
                    LeakageFinding(
                        feature=name,
                        severity="warning",
                        rule="suspicious_feature_name",
                        message=msg,
                    )
                )
                break

    return LeakageLintReport(findings=findings, n_features_checked=len(entries))
