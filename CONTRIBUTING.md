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

**When to tag.** Only when something a user gets has changed since the last tag: package code, a default, bundled SQL, concept sets or templates,
dependency ranges, or the Docker image. There is no calendar. Documentation, tests, CI, validation records and run prompts do not need a
tag; they wait under "development version" in `NEWS.md` for the next one. A study run that needs no code change runs on the tag that exists.

**Before a tag:**

1. `NEWS.md` states the diabetes rule under "Diabetes rule in this release": each criterion, its default, and changed or unchanged since the last tag. This applies
   also when nothing changed, because the rule decides who is in the study. `tests/test_headline_numbers.py` compares the text with the defaults in R and Python.
2. That test holds the headline numbers of a synthetic study. If a change moves them on purpose, explain it in `NEWS.md` and regenerate the file in the same PR.
3. When cohort, feature or model code changed, run the study on the site databases and compare it with the paper of record:
   `python scripts/validation/check_headline_numbers.py --workbook <run>/Study_Manuscript_Tables.xlsx`. A number that moved needs an
   explanation in `NEWS.md`; it does not have to be an error.

## README

`README.md` is generated from `README.Rmd`: edit the `.Rmd`, then run `Rscript scripts/render_readme.R` (needs Quarto, knitr and rmarkdown). `Rscript scripts/render_readme.R --check` exits non-zero if `README.md` is stale.
