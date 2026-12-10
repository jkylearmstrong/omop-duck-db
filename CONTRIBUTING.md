# Contributing

## Avoid duplicate work

Several people (and AI sessions) often work from the same review report or issue list. Before starting anything that will take more than a few minutes:

1. **Look for overlap.** Run `gh pr list --state all`, `git log origin/main -15` and `git worktree list`. A report from the last few days is likely already being worked on.
2. **Claim the work.** Open a draft PR (or an issue) in the first minutes. Put the report or finding IDs in the title, for example `[review-0.20.0 C-01..C-10] ...`. If a report is shared, split it by finding ID so no two people hold the same items.
3. **Merge `main` often.** `git fetch origin main && git merge FETCH_HEAD` at least once an hour on a long branch, so a conflicting change shows up early rather than as 29 conflicted files at the end.
4. **Keep PRs small.** One concern per PR (fixes, a breaking default change, docs, new checks). Small PRs conflict less and are easy to drop or reorder.

## Before you open a PR

- Run both suites: Python `PYTHONPATH=python python -m pytest tests -q`, R `devtools::test()`.
- The full Python suite needs the `[dev]` extra: `pip install -e ".[dev]"` (scikit-learn, scipy, tabulate, openpyxl,
  python-docx, matplotlib, statsmodels, shap, ...). The deep-model and bundle tests also use `torch` and `xgboost`
  (`[deep]`, `[bundle]`) and skip without them. In a smaller install, pytest's header lists what is missing and a test
  that fails only for a missing optional library is reported as skipped with the install hint. Set
  `OMOP_REQUIRE_TEST_DEPS=1` (CI does) to make a missing dependency fail instead.
- Add a `NEWS.md` entry; flag breaking changes as **Breaking**.
- The public API is frozen: a test compares the R exports (`NAMESPACE`) and Python's `omop_etl.__all__` with snapshots in
  `tests/testthat/api/` and `tests/api/`. A deliberate addition or removal needs `python scripts/update_api_snapshot.py`
  and a `NEWS.md` line saying what changed.
- Vignette code is checked against the package (`python scripts/check_vignette_code.py`, `--r` for the R blocks). Put
  `<!-- ci: run -->` on the line before a block that needs no site data so CI runs it too.
- Changes to shared SQL (`inst/sql/`) or the DDL must be checked in both languages.

## Releases

A release is a version bump (`DESCRIPTION`, `pyproject.toml`, `python/omop_etl/__init__.py`, `python/omop_duck_db/__init__.py`), a merged PR, then a `v*` tag pushed from `main`. The tag triggers the Docker workflow, which runs both test suites and publishes the image, the PyPI build, and
`github-release.yml`, which creates the GitHub release that r-universe builds the R package from (see `.github/r-universe/`).

## README

`README.md` is generated from `README.Rmd`: edit the `.Rmd`, then run `Rscript scripts/render_readme.R` (needs Quarto, knitr and rmarkdown). `Rscript scripts/render_readme.R --check` exits non-zero if `README.md` is stale.
