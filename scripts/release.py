#!/usr/bin/env python3
"""
Unified Check, Test, Build, and Release Automation Script for omop-duck-db.

This script coordinates the dual-language lifecycle (R package 'omopduckdb' and Python package 'omop-duck-db'):
  1. Version check & sync (DESCRIPTION <-> pyproject.toml)
  2. README.Rmd rendering (quarto render)
  3. R test suite & coverage (testthat + covr)
  4. Python test suite & coverage (pytest + pytest-cov)
  5. Documentation & pkgdown site build
  6. Distribution builds & twine checks (python -m build + twine check)
  7. Release branch and pull request (--push), then the tag of the merged commit (--tag); never a push to main
  8. PyPI publication (optional)

Usage:
  python scripts/release.py --check-only
  python scripts/release.py --bump 0.2.0
  python scripts/release.py --bump 0.2.0 --push   # commits to release/v0.2.0 and opens a pull request
  python scripts/release.py --tag                 # after the merge, on an up-to-date main: creates the tag
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DESCRIPTION_FILE = ROOT_DIR / "DESCRIPTION"
PYPROJECT_FILE = ROOT_DIR / "pyproject.toml"
README_RMD = ROOT_DIR / "README.Rmd"


def log(msg, symbol="INFO"):
    print(f"\n[{symbol}] {msg}")


def run_cmd(cmd, cwd=ROOT_DIR, check=True):
    print(f"  $ {' '.join(cmd)}")
    use_shell = os.name == "nt"
    result = subprocess.run(cmd, cwd=cwd, text=True, shell=use_shell)
    if check and result.returncode != 0:
        print(f"[ERROR] Command failed with exit code {result.returncode}")
        sys.exit(result.returncode)
    return result.returncode


def tag_exists(tag, cwd=ROOT_DIR):
    """Whether the version tag exists here or on origin."""
    local = subprocess.run(["git", "tag", "--list", tag], cwd=cwd, capture_output=True, text=True).stdout.strip()
    remote = subprocess.run(["git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}"], cwd=cwd, capture_output=True,
                            text=True).stdout.strip()
    return bool(local or remote)


def git_out(*args, cwd=ROOT_DIR):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True).stdout.strip()


def open_release_pr(version, cwd=ROOT_DIR):
    """Commits the release changes to ``release/v<version>``, pushes that branch and opens a pull request into main."""
    branch = f"release/v{version}"
    if git_out("branch", "--list", branch, cwd=cwd) or git_out("ls-remote", "--heads", "origin", branch, cwd=cwd):
        print(f"[ERROR] {branch} already exists: continue on that branch, or delete it first")
        sys.exit(1)
    run_cmd(["git", "switch", "-c", branch], cwd=cwd)
    # tracked files and new help pages only: `git add .` would also commit anything left lying in the checkout
    run_cmd(["git", "add", "-u"], cwd=cwd)
    if (Path(cwd) / "man").is_dir():
        run_cmd(["git", "add", "man"], cwd=cwd)
    if not git_out("diff", "--cached", "--name-only", cwd=cwd):
        print(f"[ERROR] nothing to commit for {version}: if its changes are already on main, use --tag")
        sys.exit(1)
    run_cmd(["git", "commit", "-m", f"release: bump version to {version}"], cwd=cwd)
    run_cmd(["git", "push", "-u", "origin", branch], cwd=cwd)
    run_cmd(["gh", "pr", "create", "--base", "main", "--head", branch, "--title", f"release: {version}",
             "--body", f"Version {version}. After the merge: python scripts/release.py --tag"], cwd=cwd)


def tag_release(version, cwd=ROOT_DIR):
    """Tags the merged release commit. Pushing the tag starts the release workflows, so that step stays with a person."""
    tag = f"v{version}"
    run_cmd(["git", "fetch", "origin", "main"], cwd=cwd)
    if git_out("rev-parse", "HEAD", cwd=cwd) != git_out("rev-parse", "FETCH_HEAD", cwd=cwd):
        print("[ERROR] HEAD is not the tip of origin/main: merge the release pull request, then switch to main and pull")
        sys.exit(1)
    if git_out("status", "--porcelain", "--untracked-files=no", cwd=cwd):
        print("[ERROR] there are uncommitted changes: the tag would not match what was tested")
        sys.exit(1)
    run_cmd(["git", "tag", "-a", tag, "-m", f"Release {tag}"], cwd=cwd)
    log(f"{tag} created here only. To publish the release: git push origin {tag}")


def get_r_version():
    content = DESCRIPTION_FILE.read_text(encoding="utf-8")
    match = re.search(r"^Version:\s*(.+)$", content, re.MULTILINE)
    return match.group(1).strip() if match else None


def get_py_version():
    content = PYPROJECT_FILE.read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"(.*?)"', content, re.MULTILINE)
    return match.group(1).strip() if match else None


def set_version(new_version):
    log(f"Bumping version to {new_version} in DESCRIPTION and pyproject.toml...")

    # Update DESCRIPTION
    desc_text = DESCRIPTION_FILE.read_text(encoding="utf-8")
    desc_text = re.sub(r"^Version:\s*.+$", f"Version: {new_version}", desc_text, flags=re.MULTILINE)
    DESCRIPTION_FILE.write_text(desc_text, encoding="utf-8")

    # Update pyproject.toml
    py_text = PYPROJECT_FILE.read_text(encoding="utf-8")
    py_text = re.sub(r'^version\s*=\s*".*?"', f'version = "{new_version}"', py_text, flags=re.MULTILINE)
    PYPROJECT_FILE.write_text(py_text, encoding="utf-8")
    log("Version files updated successfully.", symbol="SUCCESS")


def main():
    parser = argparse.ArgumentParser(description="Automated Check, Build, and Release pipeline for omop-duck-db.")
    parser.add_argument("--bump", help="Bump version to new version (e.g. 0.2.0)")
    parser.add_argument("--check-only", action="store_true", help="Run tests and checks only without building/releasing")
    parser.add_argument("--skip-r", action="store_true", help="Skip R package steps")
    parser.add_argument("--skip-py", action="store_true", help="Skip Python package steps")
    parser.add_argument("--publish", action="store_true", help="Publish Python wheel to PyPI via twine")
    parser.add_argument("--tag", action="store_true", help="Tag the merged release (HEAD must be the tip of origin/main)")
    parser.add_argument("--push", action="store_true", help="Commit to release/vX.Y.Z, push it and open a pull request")
    args = parser.parse_args()
    if args.tag and (args.push or args.bump):
        parser.error("--tag is for the merged release: run --bump X.Y.Z --push first, merge the pull request, then --tag")
    if args.push and args.publish:
        parser.error("--publish before the pull request is merged would release code that is not on main")

    log("Starting omop-duck-db validation and release pipeline...")

    if args.tag or args.push:
        # release tags are never moved (.github/rulesets/release-tags.json), so find out before the tests run
        tag = f"v{args.bump or get_r_version()}"
        if tag_exists(tag):
            print(f"[ERROR] {tag} already exists and release tags are never moved: pick a new version with --bump")
            sys.exit(1)

    # Step 1: Version Check / Sync
    r_ver = get_r_version()
    py_ver = get_py_version()
    log(f"Current Versions -> R (DESCRIPTION): {r_ver} | Python (pyproject.toml): {py_ver}")

    if args.bump:
        set_version(args.bump)
        current_version = args.bump
    else:
        if r_ver != py_ver:
            log(f"WARNING: Version mismatch detected! R={r_ver}, Python={py_ver}", symbol="WARN")
        current_version = r_ver

    # Step 2: Render README.Rmd if quarto is available
    if README_RMD.exists() and not args.skip_r:
        log("Step 2: Rendering README.Rmd with Quarto...")
        run_cmd(["quarto", "render", "README.Rmd", "--to", "gfm"], check=False)

    # Step 3: R Documentation & Tests
    if not args.skip_r:
        log("Step 3: Running R documentation (roxygen2) and tests...")
        run_cmd(["Rscript", "-e", "devtools::document(); devtools::test()"])

        log("Step 4: Running R coverage...")
        run_cmd(["Rscript", "-e", "if (requireNamespace('covr', quietly=TRUE)) print(covr::package_coverage()) else message('covr not installed')"], check=False)

        if not args.check_only:
            log("Step 5: Building pkgdown site...")
            run_cmd(["Rscript", "-e", "options(pkgdown.internet=FALSE); if (requireNamespace('pkgdown', quietly=TRUE)) tryCatch(pkgdown::build_site(new_process=FALSE, install=FALSE, preview=FALSE), error=function(e) message('pkgdown build notice: ', e$message)) else message('pkgdown not installed')"], check=False)

    # Step 6: Python Tests & Coverage
    if not args.skip_py:
        log("Step 6: Running Python test suite with pytest & coverage...")
        cov_check = subprocess.run([sys.executable, "-m", "pytest", "--help"], capture_output=True, text=True).stdout
        cov_args = ["--cov=python/omop_etl", "--cov-report=term"] if "--cov" in cov_check else []
        run_cmd([sys.executable, "-m", "pytest", "tests/"] + cov_args)

    # Step 7: Build & Check Python Distribution
    if not args.skip_py and not args.check_only:
        log("Step 7: Building Python wheel/sdist distribution...")
        run_cmd([sys.executable, "-m", "build"])

        log("Step 8: Checking distribution with twine...")
        run_cmd([sys.executable, "-m", "twine", "check", "dist/*"])

    # Step 9: Release pull request, or the tag of the merged release
    if args.push:
        log("Step 9: Opening the release pull request...")
        open_release_pr(current_version)
    elif args.tag:
        log(f"Step 9: Tagging v{current_version}...")
        tag_release(current_version)

    # Step 10: PyPI Upload
    if args.publish and not args.skip_py:
        log("Step 10: Uploading distribution to PyPI...")
        run_cmd([sys.executable, "-m", "twine", "upload", "dist/*"])

    log("Pipeline completed successfully!", symbol="SUCCESS")


if __name__ == "__main__":
    main()
