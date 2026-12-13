"""Mutation testing of critical modules (validation checklist M5b).

Each mutant changes one operator or constant in one function of a module (``<`` to ``<=``, ``+`` to ``-``, ``and`` to ``or``,
``True`` to ``False``, a small integer by one, ...). The module's tests are then run against the mutant: a mutant the tests
catch is *killed*, one they miss *survived*. Survivors point to behaviour no test pins down; some are equivalent mutants (a
change that cannot alter the result) and need a person to judge.

    python scripts/validation/mutation_test.py --target survival --max-mutants 80 --out validation/results/mutation_survival.md

Targets are defined in ``TARGETS`` below. The script copies the repository to a scratch folder and mutates the copy, so the
working tree is never changed. Mutants are sampled with a fixed seed, so a run is reproducible.
"""

from __future__ import annotations

import argparse
import ast
import copy
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# target -> (module file, functions to mutate (empty: all), tests that pin them)
TARGETS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "survival": ("python/omop_etl/survival.py", (),
                 ("tests/test_survival_validation.py", "tests/test_survival.py")),
    "metrics": ("python/omop_etl/model_ablation.py", ("_WeightedMetrics", "_auroc", "_auprc", "_paired_bootstrap", "_interval"),
                ("tests/test_auprc_ties.py", "tests/test_metric_reference.py", "tests/test_model_ablation_reference.py",
                 "tests/test_model_ablation.py")),
    "omcp": ("python/omop_etl/omcp_server.py",
             ("_is_const", "_peel", "_clean_count", "_rate_parts", "_count_misuse", "_check_count_expressions", "_count_columns",
              "_with_rate_parts", "_small_count", "validate_omcp_sql", "read_only_query", "_run_error"),
             ("tests/test_omcp_cast_suppression.py", "tests/test_omcp_rate_classification.py", "tests/test_omcp_error_messages.py",
              "tests/test_sweep_0490.py", "tests/test_review_0490.py", "tests/test_omcp_set_operations.py",
              "tests/test_p1_fixes.py", "tests/test_dl_federation_leakage_omcp.py")),
    "propensity": ("python/omop_etl/propensity.py", ("weight_diagnostics", "match_nearest_neighbor", "generate_propensity_weights",
                                                     "_fit_logistic_irls"),
                   ("tests/test_propensity_reference.py", "tests/test_propensity.py", "tests/test_v064_advanced.py")),
}

_SWAP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
         ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult, ast.And: ast.Or, ast.Or: ast.And,
         ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}


@dataclass
class Point:
    """One place to mutate: the node's position in a walk of the tree, and a description."""

    index: int
    line: int
    func: str
    what: str


def _in_scope(tree: ast.Module, functions: tuple[str, ...]) -> dict[int, str]:
    """``{id(node): enclosing function or class name}`` for nodes inside the chosen functions (all when none are named)."""
    scope: dict[int, str] = {}
    for top in ast.walk(tree):
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and (not functions or top.name in functions):
            for n in ast.walk(top):
                scope.setdefault(id(n), top.name)
    return scope


def _points(tree: ast.Module, functions: tuple[str, ...]) -> list[Point]:
    scope = _in_scope(tree, functions)
    pts = []
    for i, n in enumerate(ast.walk(tree)):
        if id(n) not in scope or isinstance(n, ast.JoinedStr):
            continue
        line = getattr(n, "lineno", 0)
        if isinstance(n, ast.Compare) and type(n.ops[0]) in _SWAP:
            pts.append(Point(i, line, scope[id(n)], f"{type(n.ops[0]).__name__} -> {_SWAP[type(n.ops[0])].__name__}"))
        elif isinstance(n, ast.BinOp) and type(n.op) in _SWAP:
            pts.append(Point(i, line, scope[id(n)], f"{type(n.op).__name__} -> {_SWAP[type(n.op)].__name__}"))
        elif isinstance(n, ast.BoolOp) and type(n.op) in _SWAP:
            pts.append(Point(i, line, scope[id(n)], f"{type(n.op).__name__} -> {_SWAP[type(n.op)].__name__}"))
        elif isinstance(n, ast.Constant) and isinstance(n.value, bool):
            pts.append(Point(i, line, scope[id(n)], f"{n.value} -> {not n.value}"))
        elif isinstance(n, ast.Constant) and type(n.value) is int and 0 <= n.value <= 10:
            pts.append(Point(i, line, scope[id(n)], f"{n.value} -> {n.value + 1}"))
        elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            pts.append(Point(i, line, scope[id(n)], "not x -> x"))
    return pts


def _mutate(tree: ast.Module, point: Point) -> str:
    t = copy.deepcopy(tree)
    for i, n in enumerate(ast.walk(t)):
        if i != point.index:
            continue
        if isinstance(n, ast.Compare):
            n.ops[0] = _SWAP[type(n.ops[0])]()
        elif isinstance(n, (ast.BinOp, ast.BoolOp)):
            n.op = _SWAP[type(n.op)]()
        elif isinstance(n, ast.Constant) and isinstance(n.value, bool):
            n.value = not n.value
        elif isinstance(n, ast.Constant):
            n.value = n.value + 1
        elif isinstance(n, ast.UnaryOp):
            n.op = ast.UAdd()  # +x on a bool keeps the truth value
        break
    return ast.unparse(t)


def run(target: str, max_mutants: int, seed: int, timeout: int) -> list[dict]:
    module, functions, tests = TARGETS[target]
    src = (REPO / module).read_text(encoding="utf-8")
    tree = ast.parse(src)
    pts = _points(tree, functions)
    random.Random(seed).shuffle(pts)
    pts = sorted(pts[:max_mutants], key=lambda p: (p.line, p.index))
    work = Path(tempfile.mkdtemp(prefix="mutation-"))
    try:
        for d in ("python", "tests", "inst", "scripts"):
            shutil.copytree(REPO / d, work / d, ignore=shutil.ignore_patterns("__pycache__", "*.duckdb"))
        for f in ("pyproject.toml", "conftest.py", "pytest.ini", "setup.cfg"):
            if (REPO / f).exists():
                shutil.copy(REPO / f, work / f)
        env = {**os.environ, "PYTHONPATH": str(work / "python"), "PYTHONDONTWRITEBYTECODE": "1"}
        cmd = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "--no-header", *tests]
        base = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout * 4)
        if base.returncode != 0:
            raise SystemExit(f"the tests fail without any mutation:\n{base.stdout[-2000:]}")
        results = []
        target_file = work / module
        for p in pts:
            target_file.write_text(_mutate(tree, p), encoding="utf-8")
            t0 = time.perf_counter()
            try:
                r = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=timeout)
                status = "killed" if r.returncode != 0 else "survived"
            except subprocess.TimeoutExpired:
                status = "killed (timeout)"
            results.append({"line": p.line, "function": p.func, "mutation": p.what, "status": status,
                            "seconds": round(time.perf_counter() - t0, 1)})
        target_file.write_text(src, encoding="utf-8")
        return results
    finally:
        shutil.rmtree(work, ignore_errors=True)


def to_markdown(target: str, results: list[dict], seed: int, n_points: int) -> str:
    module, _, tests = TARGETS[target]
    killed = sum(r["status"].startswith("killed") for r in results)
    lines = [f"# Mutation testing: {target}", "",
             f"Module `{module}`; tests {', '.join(f'`{t}`' for t in tests)}.",
             f"{len(results)} mutants sampled from {n_points} mutation points (seed {seed}): {killed} killed, "
             f"{len(results) - killed} survived (mutation score {killed / max(len(results), 1):.0%}).",
             "", "Survivors are either gaps in the tests or equivalent mutants; each needs a look.", "",
             "| Line | Function | Mutation | Result |", "| --- | --- | --- | --- |"]
    lines += [f"| {r['line']} | `{r['function']}` | {r['mutation']} | {r['status']} |" for r in results if r["status"] == "survived"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--target", choices=sorted(TARGETS), required=True)
    ap.add_argument("--max-mutants", type=int, default=60)
    ap.add_argument("--seed", type=int, default=20261213)
    ap.add_argument("--timeout", type=int, default=120, help="seconds per mutant run")
    ap.add_argument("--out", help="markdown report")
    a = ap.parse_args(argv)
    module, functions, _ = TARGETS[a.target]
    n_points = len(_points(ast.parse((REPO / module).read_text(encoding="utf-8")), functions))
    results = run(a.target, a.max_mutants, a.seed, a.timeout)
    md = to_markdown(a.target, results, a.seed, n_points)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
