"""Checks and runs the code shown in the vignettes, which are built with ``eval = FALSE``.

    python scripts/check_vignette_code.py                 # Python and shell blocks of every vignette
    python scripts/check_vignette_code.py --r             # also the R blocks (needs Rscript and the installed package)
    python scripts/check_vignette_code.py --json out.json # machine-readable findings

Every vignette is checked; nothing in it needs a site database. For each fenced block:

* **Python** (```` ```python ````): the block must parse. Every name imported from ``omop_etl`` (``from omop_etl[.module] import
  name``, ``omop_etl.name``) must exist, and every keyword argument passed to one of those functions or classes must be one of
  its parameters (unless it takes ``**kwargs``). This is what goes stale when a function is renamed or loses a parameter.
* **Shell** (```` ```bash ```` / ```` ```sh ````): each ``python scripts/<name>.py`` / ``python -m omop_etl.cli <command>`` /
  ``omop-duckdb <command>`` line must name a script or command that exists, and every ``--option`` it passes must be listed
  by that command's ``--help``.
* **R** (```` ```r ```` / ```` ```{r} ````, with ``--r``): checked by ``.github/scripts/check_vignette_r.R`` the same way:
  the block must parse, and each call to an ``omopduckdb`` export may only use argument names in its formals.
* Blocks preceded by the line ``<!-- ci: run -->`` are also **executed** (Python here, R with ``--r``), each vignette's marked
  blocks in order, in one namespace, in a temporary folder. Mark only blocks that need no site data. In a vignette that does
  not set ``eval = FALSE`` globally (``ml_bridge``), every ``{r}`` chunk knitr would run is run too (a chunk with an
  ``eval =`` condition is left to knitr; one with ``error = TRUE`` may fail).

A finding is a line ``vignette:line: message``; the exit status is 1 when there is any.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import importlib
import inspect
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIGNETTES = ROOT / "vignettes"
RUN_MARK = "<!-- ci: run -->"
FENCE = re.compile(r"^(?P<ind>[ \t]*)```+\s*\{?\s*(?P<lang>[A-Za-z0-9_+-]*)(?P<rest>[^\n]*)$")


@dataclass
class Block:
    vignette: str
    line: int          # 1-based line of the first code line
    lang: str
    code: str
    run: bool = False
    error_ok: bool = False   # a knitr chunk with error = TRUE: it is meant to show an error
    findings: list[str] = field(default_factory=list)


def extract_blocks(path: Path) -> list[Block]:
    """Fenced code blocks of one R Markdown file (the knitr setup chunk excluded)."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    # a vignette that does not switch evaluation off globally is knitted for real: its plain ```{r} chunks run in CI too
    knitted = not re.search(r"opts_chunk\$set\([^)]*eval\s*=\s*FALSE", text)
    out: list[Block] = []
    i = 0
    while i < len(lines):
        m = FENCE.match(lines[i])
        if not m or not m.group("lang"):
            i += 1
            continue
        lang = m.group("lang").lower()
        header = m.group("rest")
        j = i + 1
        while j < len(lines) and not re.match(r"^[ \t]*```+\s*$", lines[j]):
            j += 1
        prev = next((lines[k].strip() for k in range(i - 1, -1, -1) if lines[k].strip()), "")
        code = "\n".join(ln[len(m.group("ind")):] if ln.startswith(m.group("ind")) else ln for ln in lines[i + 1:j])
        chunk = "{" in lines[i]
        if not (lang == "r" and re.search(r"\bsetup\b", header)):
            run = prev == RUN_MARK or (knitted and chunk and lang == "r" and not re.search(r"\beval\s*=", header))
            out.append(Block(path.name, i + 2, {"sh": "bash", "shell": "bash", "py": "python"}.get(lang, lang), code, run,
                             bool(re.search(r"\berror\s*=\s*TRUE", header))))
        i = j + 1
    return out


# ---------------------------------------------------------------------------------------------------------------- Python
def _resolve(module: str, name: str | None):
    mod = importlib.import_module(module)
    return mod if name is None else getattr(mod, name)


def _accepts(obj, kw: str) -> bool | None:
    try:
        sig = inspect.signature(obj.__init__ if inspect.isclass(obj) and "__init__" in vars(obj) else obj)
    except (TypeError, ValueError):
        return None
    params = sig.parameters
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return None
    return kw in params


def check_python(block: Block) -> None:
    try:
        tree = ast.parse(block.code)
    except SyntaxError as exc:
        block.findings.append(f"Python block does not parse: {exc.msg} (block line {exc.lineno})")
        return
    names: dict[str, object] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] in ("omop_etl", "omop_duck_db"):
            for a in node.names:
                try:
                    names[a.asname or a.name] = _resolve(node.module, a.name)
                except (ImportError, AttributeError) as exc:
                    block.findings.append(f"`from {node.module} import {a.name}` fails: {exc}")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in ("omop_etl", "omop_duck_db"):
                    try:
                        names[a.asname or a.name.split(".")[0]] = importlib.import_module(a.asname and a.name or a.name.split(".")[0])
                        importlib.import_module(a.name)
                    except ImportError as exc:
                        block.findings.append(f"`import {a.name}` fails: {exc}")
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = None
        f = node.func
        if isinstance(f, ast.Name) and f.id in names:
            target, label = names[f.id], f.id
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and inspect.ismodule(names.get(f.value.id)):
            label = f"{f.value.id}.{f.attr}"
            target = getattr(names[f.value.id], f.attr, None)
            if target is None:
                block.findings.append(f"`{label}` does not exist")
                continue
        if target is None or not callable(target):
            continue
        for kw in node.keywords:
            if kw.arg is not None and _accepts(target, kw.arg) is False:
                block.findings.append(f"`{label}()` has no parameter `{kw.arg}` (block line {node.lineno})")


# ----------------------------------------------------------------------------------------------------------------- shell
_HELP_CACHE: dict[tuple[str, ...], str | None] = {}


def _help(cmd: tuple[str, ...]) -> str | None:
    if cmd not in _HELP_CACHE:
        try:
            r = subprocess.run([sys.executable, *cmd, "--help"], cwd=ROOT, capture_output=True, text=True, timeout=120,
                               env={**os.environ, "PYTHONPATH": str(ROOT / "python") + os.pathsep + os.environ.get("PYTHONPATH", "")})
            _HELP_CACHE[cmd] = r.stdout + r.stderr if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            _HELP_CACHE[cmd] = None
    return _HELP_CACHE[cmd]


def _commands(code: str) -> list[tuple[int, list[str]]]:
    """Logical command lines (``\\`` and PowerShell backtick continuations joined), with their first line number."""
    out, buf, start = [], "", 0
    for n, raw in enumerate(code.splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not buf:
            start = n
        if line.endswith("\\") or line.endswith("`"):
            buf += line[:-1] + " "
            continue
        buf += line
        if buf.strip():
            try:
                out.append((start, shlex.split(buf, posix=True)))
            except ValueError:
                out.append((start, buf.split()))
        buf = ""
    return out


def check_shell(block: Block) -> None:
    for n, argv in _commands(block.code):
        for k, tok in enumerate(argv):
            cmd: tuple[str, ...] | None = None
            if re.match(r"^(python3?|py)$", tok) and k + 1 < len(argv):
                nxt = argv[k + 1]
                if nxt.startswith("scripts/") and nxt.endswith(".py"):
                    if not (ROOT / nxt).is_file():
                        block.findings.append(f"`{nxt}` does not exist (block line {n})")
                        break
                    cmd, rest = (nxt,), argv[k + 2:]
                elif nxt == "-m" and k + 2 < len(argv) and argv[k + 2] == "omop_etl.cli" and k + 3 < len(argv):
                    cmd, rest = ("-m", "omop_etl.cli", argv[k + 3]), argv[k + 4:]
            elif tok == "omop-duckdb" and k + 1 < len(argv):
                cmd, rest = ("-m", "omop_etl.cli", argv[k + 1]), argv[k + 2:]
            if cmd is None:
                continue
            text = _help(cmd)
            nested = re.search(r"\{([\w,-]+)\} \.\.\.", text or "")  # a command with its own subcommands, such as `omop-duckdb preflight run`
            if nested and rest and rest[0] in nested.group(1).split(","):
                cmd, rest = (*cmd, rest[0]), rest[1:]
                text = _help(cmd)
            if text is None:
                block.findings.append(f"`{' '.join(cmd).replace('-m omop_etl.cli', 'omop-duckdb')} --help` fails (block line {n})")
                break
            listed = set(re.findall(r"(--[A-Za-z0-9][A-Za-z0-9_-]*)", text))
            for opt in rest:
                o = opt.split("=", 1)[0]
                if o.startswith("--") and len(o) > 2 and o not in listed:
                    block.findings.append(f"`{' '.join(cmd).replace('-m omop_etl.cli', 'omop-duckdb')}` has no option `{o}` (block line {n})")
            break


# ------------------------------------------------------------------------------------------------------------------- run
def run_python(blocks: list[Block]) -> None:
    ns: dict[str, object] = {"__name__": "__vignette__"}
    if not blocks:
        return
    here = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)  # contextlib.chdir needs Python 3.11; CI still tests 3.10
        try:
            for b in blocks:
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        exec(compile(b.code, f"{b.vignette}:{b.line}", "exec"), ns)  # noqa: S102 - the package's own docs
                except Exception as exc:  # noqa: BLE001
                    b.findings.append(f"marked block failed when run: {type(exc).__name__}: {exc}")
                    return
        finally:
            ns.clear()  # close connections before the folder goes
            os.chdir(here)


def check_r(blocks: list[Block]) -> list[str]:
    """Hands the R blocks to .github/scripts/check_vignette_r.R; returns its findings."""
    rscript = os.environ.get("RSCRIPT") or shutil.which("Rscript")
    if rscript is None:
        return ["Rscript not found: the R blocks were not checked"]
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "blocks.json"
        src.write_text(json.dumps([{"vignette": b.vignette, "line": b.line, "code": b.code, "run": b.run, "error_ok": b.error_ok} for b in blocks]), encoding="utf-8")
        r = subprocess.run([rscript, "--vanilla", str(ROOT / ".github" / "scripts" / "check_vignette_r.R"), str(src)],
                           cwd=ROOT, capture_output=True, text=True, timeout=1800)
        if r.returncode not in (0, 1):
            return [f"the R checker failed: {r.stderr[-1500:]}"]
        return [ln for ln in r.stdout.splitlines() if ln.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--r", action="store_true", help="also check (and run marked) R blocks with Rscript")
    ap.add_argument("--json", help="write the findings and a per-vignette summary to this file")
    ap.add_argument("vignettes", nargs="*", help="vignette files (default: every vignettes/*.Rmd)")
    a = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT / "python"))
    files = [Path(v) for v in a.vignettes] or sorted(VIGNETTES.glob("*.Rmd"))
    all_blocks: list[Block] = []
    summary = {}
    for f in files:
        blocks = extract_blocks(f)
        all_blocks += blocks
        for b in blocks:
            if b.lang == "python":
                check_python(b)
            elif b.lang == "bash":
                check_shell(b)
        run_python([b for b in blocks if b.lang == "python" and b.run])
        summary[f.name] = {lang: sum(1 for b in blocks if b.lang == lang) for lang in sorted({b.lang for b in blocks})}
        summary[f.name]["run"] = sum(1 for b in blocks if b.run)
    findings = [f"{b.vignette}:{b.line}: {msg}" for b in all_blocks for msg in b.findings]
    if a.r:
        findings += check_r([b for b in all_blocks if b.lang == "r"])
    for f in findings:
        print(f)
    n = {lang: sum(1 for b in all_blocks if b.lang == lang) for lang in ("python", "r", "bash")}
    print(f"{len(files)} vignettes: {n['python']} Python, {n['r']} R and {n['bash']} shell blocks checked"
          f"{'' if a.r else ' (R blocks skipped: pass --r)'}; {sum(1 for b in all_blocks if b.run)} marked blocks run; "
          f"{len(findings)} finding(s).", file=sys.stderr)
    if a.json:
        Path(a.json).write_text(json.dumps({"findings": findings, "vignettes": summary}, indent=1), encoding="utf-8")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
