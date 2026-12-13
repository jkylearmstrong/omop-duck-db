#!/usr/bin/env python3
"""Compare the active Python/R/Quarto environment (or a Docker image) against config/reference_env.json (0.36.0, M3).

Examples:
    python scripts/check_env.py                                    # report differences in the current environment
    python scripts/check_env.py --policy pinned                    # fail if pinned tools or compatible library ranges fail
    python scripts/check_env.py --policy exact                     # fail if any version differs from reference_env.json
    python scripts/check_env.py --image omopduckdb:ci --policy pinned
    python scripts/check_env.py --image omopduckdb:dgx --dgx --policy compatible
    python scripts/check_env.py --paper --policy pinned           # the paper's reproduction environment (duckdb 1.5.6)

Components listed under "optional" in reference_env.json (torch) may be absent: a site environment without the [deep] extra
still passes; when present they must be in range. --dgx compares against the "dgx" block (what the NGC PyTorch base brings).

R's duckdb package is reported as "duckdb (R)" when it is installed, and must be on the same major version as Python's: a
database written by DuckDB 2.x cannot be opened by 1.x.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REF = REPO_ROOT / "config" / "reference_env.json"

_PROBE_SNIPPET = r"""
import importlib, json, platform, re, shutil, subprocess, sys
mods = {"duckdb": "duckdb", "pandas": "pandas", "pyarrow": "pyarrow",
        "scikit-learn": "sklearn", "xgboost": "xgboost", "numpy": "numpy", "torch": "torch"}
out = {"python": platform.python_version()}
errors = {}
for name, mod in mods.items():
    try:
        m = importlib.import_module(mod)
        out[name] = getattr(m, "__version__", "unknown")
    except Exception as exc:
        print(f"[check_env] failed to import {name} ({mod}): {type(exc).__name__}: {exc}", file=sys.stderr)
        out[name] = None
        # not installed = the module itself is absent; anything else (a broken wheel, an ABI or NumPy mismatch, a missing
        # dependency of the module) is an import error and must not read as "missing"
        if not (isinstance(exc, ModuleNotFoundError) and (exc.name or "").split(".")[0] == mod.split(".")[0]):
            errors[name] = f"{type(exc).__name__}: {exc}"[:300]
out["_import_errors"] = errors
for cmd, key, pat in ((["R", "--version"], "R", r"R version ([0-9]+\.[0-9]+\.[0-9]+)"),
                      (["quarto", "--version"], "quarto", r"([0-9]+\.[0-9]+\.[0-9]+)")):
    exe = shutil.which(cmd[0])
    if not exe:
        out[key] = None
        continue
    try:
        txt = subprocess.check_output([exe, cmd[1]], stderr=subprocess.STDOUT, text=True, timeout=30)
        m = re.search(pat, txt)
        out[key] = m.group(1) if m else txt.splitlines()[0].strip()
    except Exception:
        out[key] = None
out["duckdb (R)"] = None
rscript = shutil.which("Rscript")
if rscript:
    try:  # --no-init-file: a project .Rprofile (renv) must not swap the library that is checked
        txt = subprocess.check_output([rscript, "--no-init-file", "-e", "cat('duckdb-r', as.character(packageVersion('duckdb')))"],
                                      stderr=subprocess.DEVNULL, text=True, timeout=60)
        m = re.search(r"duckdb-r ([0-9][0-9.]*)", txt)
        out["duckdb (R)"] = m.group(1) if m else None
    except Exception:
        pass
print(json.dumps(out))
"""


def _ver_tuple(v: str | None) -> tuple[int, ...] | None:
    if not v:
        return None
    nums = re.findall(r"\d+", str(v).split("+")[0])
    return tuple(int(x) for x in nums[:3]) if nums else None


def _in_range(version: str | None, spec: str | None) -> bool:
    vt = _ver_tuple(version)
    if vt is None:
        return False
    if not spec:
        return True
    for part in spec.split(","):
        part = part.strip()
        m = re.match(r"^(>=|<=|==|!=|>|<)\s*([0-9.]+)$", part)
        if not m:
            continue
        op, target_s = m.group(1), m.group(2)
        tt = _ver_tuple(target_s)
        if tt is None:
            continue
        # Pad shorter tuple with zeros for fair comparison (e.g. 2.0 -> 2.0.0)
        n = max(len(vt), len(tt))
        a = vt + (0,) * (n - len(vt))
        b = tt + (0,) * (n - len(tt))
        ok = (
            (op == ">=" and a >= b)
            or (op == "<=" and a <= b)
            or (op == ">" and a > b)
            or (op == "<" and a < b)
            or (op == "==" and a == b)
            or (op == "!=" and a != b)
        )
        if not ok:
            return False
    return True


def probe_local() -> dict[str, str | None]:
    """The same probe as :func:`probe_image`, run with this interpreter."""
    out = subprocess.check_output([sys.executable, "-c", _PROBE_SNIPPET], text=True, timeout=300)
    return json.loads(out.strip().splitlines()[-1])


def probe_image(image: str, docker_bin: str = "docker") -> dict[str, str | None]:
    out = subprocess.check_output(
        [docker_bin, "run", "--rm", "--entrypoint", "python", image, "-c", _PROBE_SNIPPET],
        text=True,
        timeout=120,
    )
    return json.loads(out.strip().splitlines()[-1])


def compare_environment(
    actual: dict[str, str | None],
    ref_data: dict[str, Any],
    *,
    skip_r: bool = False,
    skip_pinned_python: bool = False,
    dgx: bool = False,
    paper: bool = False,
) -> list[dict[str, Any]]:
    versions: dict[str, str] = dict(ref_data.get("versions", {}))
    dgx_versions: dict[str, str] = ref_data.get("dgx", {}).get("versions", {}) if dgx else {}
    versions.update(dgx_versions)
    optional = set(ref_data.get("optional", []))
    pinned = set(ref_data.get("pinned", []))
    if paper:  # the paper's reproduction path: its own versions (duckdb 1.5.6), held exactly
        versions.update(ref_data.get("paper", {}).get("versions", {}))
        pinned.update(ref_data.get("paper", {}).get("pinned", []))
    if skip_pinned_python:
        pinned.discard("python")
    ranges: dict[str, str] = dict(ref_data.get("compatible_ranges", {}))
    import_errors: dict[str, str] = dict(actual.get("_import_errors") or {})

    rows: list[dict[str, Any]] = []
    for name, ref_ver in versions.items():
        if skip_r and name == "R":
            continue
        got = actual.get(name)
        clean_got = got.split("+")[0] if isinstance(got, str) else None
        exact = clean_got == ref_ver
        if dgx and name in dgx_versions:  # NGC's torch calls itself 2.6.0a0+<commit>: compare the release number
            exact = _ver_tuple(got) is not None and _ver_tuple(got) == _ver_tuple(ref_ver)
        is_pinned = name in pinned
        rng = ranges.get(name)
        compatible = exact if is_pinned else _in_range(clean_got, rng)
        if got is None and name in optional and name not in import_errors:
            compatible = True
        status = "match" if exact else ("missing" if got is None else ("compatible_drift" if compatible else "incompatible"))
        if name in import_errors:  # installed but cannot be imported: never "missing", never compatible
            status, compatible = "import_error", False
        rows.append({
            "component": name,
            "reference": ref_ver,
            "actual": got if name not in import_errors else f"error: {import_errors[name]}",
            "pinned": is_pinned,
            "range": rng,
            "exact": exact,
            "compatible": compatible,
            "status": status,
        })
    r_duckdb, py_duckdb = _ver_tuple(actual.get("duckdb (R)")), _ver_tuple(actual.get("duckdb"))
    if r_duckdb and py_duckdb and not skip_r:
        same_line, same_major = r_duckdb[:2] == py_duckdb[:2], r_duckdb[0] == py_duckdb[0]
        rows.append({
            "component": "duckdb (R)",
            "reference": f"{py_duckdb[0]}.x",
            "actual": actual["duckdb (R)"],
            "pinned": False,
            "range": f"the major version of Python's duckdb ({actual['duckdb']})",
            "exact": same_line,
            "compatible": same_major,
            "status": "match" if same_line else ("compatible_drift" if same_major else "incompatible"),
        })
    return rows


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--reference", type=Path, default=DEFAULT_REF, help="Path to reference_env.json")
    p.add_argument("--image", help="Optional Docker image tag/digest to inspect via `docker run`")
    p.add_argument("--policy", choices=("report", "pinned", "compatible", "exact"), default="report",
                   help="Exit policy: 'report' prints diffs and exits 0; 'pinned' enforces exact pinned tools + library ranges; "
                        "'compatible' enforces library ranges + quarto (allows base-image Python on DGX); 'exact' enforces all exact.")
    p.add_argument("--skip-r", action="store_true", help="Skip R check (for Python-only environments)")
    p.add_argument("--dgx", action="store_true", help="Compare against the reference's 'dgx' block (the versions the NGC PyTorch base image brings)")
    p.add_argument("--paper", action="store_true",
                   help="Compare against the reference's 'paper' block: the DuckDB the paper's runs used (1.5.6), held exactly")
    p.add_argument("--json", action="store_true", help="Emit JSON report")
    args = p.parse_args(argv)

    ref_data = json.loads(args.reference.read_text(encoding="utf-8"))
    actual = probe_image(args.image) if args.image else probe_local()
    rows = compare_environment(
        actual,
        ref_data,
        skip_r=args.skip_r,
        skip_pinned_python=(args.policy == "compatible"),
        dgx=args.dgx,
        paper=args.paper,
    )

    diffs = [r for r in rows if not r["exact"]]
    if args.policy == "exact":
        failures = [r for r in rows if not r["exact"]]
    elif args.policy in ("pinned", "compatible"):
        failures = [r for r in rows if not r["compatible"]]
    else:
        failures = []

    if args.json:
        print(json.dumps({"policy": args.policy, "ok": not failures, "differences": len(diffs), "components": rows}, indent=2))
    else:
        print(f"{'Component':<15} {'Reference':<12} {'Actual':<14} {'Status'}")
        print("-" * 60)
        for r in rows:
            act = r["actual"] if r["actual"] is not None else "(missing)"
            if r["status"] == "import_error":
                act = "(import error)"
            print(f"{r['component']:<15} {r['reference']:<12} {act:<14} {r['status']}")
        for r in rows:
            if r["status"] == "import_error":
                print(f"\n{r['component']} is installed but does not import: {r['actual'][len('error: '):]}")
        if diffs:
            summary = ", ".join(f"{r['component']} ({r['actual'] or 'missing'} vs {r['reference']})" for r in diffs)
            print(f"\nDiffering from reference ({len(diffs)}): {summary}")
        else:
            print("\nAll checked components match config/reference_env.json.")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
