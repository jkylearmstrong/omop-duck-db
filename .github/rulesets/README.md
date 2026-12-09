# Repository rulesets

Two GitHub rulesets protect the default branch and the release tags. They are kept here so they can be reviewed and re-applied like code.
GitHub does not read this folder by itself: each ruleset has to be imported once.

| File | Applies to | What it does |
|---|---|---|
| `main-branch.json` | the default branch (`main`) | Changes reach `main` only through a pull request. The pull request needs 0 approvals, because an owner cannot approve their own pull request. The CI checks listed below must pass. Force pushes and deleting the branch are blocked. Repository admins can bypass these rules. |
| `release-tags.json` | tags matching `v*` | Pushing a new tag works as before. Deleting a release tag, or moving it to another commit, is blocked. There are no bypass actors. |

## Required checks (`main-branch.json`)

All of these run on every pull request, whatever files it touches, and all are GitHub Actions jobs:

- from `ci.yml`: `secret-scan`, `r-check` (Ubuntu and Windows), `python-test` (Ubuntu and Windows × Python 3.10, 3.11 and 3.12), `python-only`, `schema-keys-numeric`, `docker-build` (amd64 and arm64), `paper-duckdb-1x`
- `test-coverage` (R) and `python-test-coverage`

The following checks are left out on purpose:

- Codecov's `codecov/project` coverage target and the macOS PostgreSQL job, which have been flaky.
- Workflows that run only when certain paths change, such as `python-vs-r`, `webapi-postgres`, `concept-level`, `embedded-postgres` and the image builds. A required check that never starts would block every pull request that doesn't touch those paths.

If a job is renamed in a workflow, or a matrix entry is added or dropped, update its `context` here in the same pull request. Otherwise the ruleset waits forever for a check that no longer exists.

## Importing them (web)

Go to **Settings > Rules > Rulesets > New ruleset > Import a ruleset**, choose the JSON file, review it, and click **Create**. Repeat for the second file.

## Applying them with `gh api`

You need admin rights on the repository. Run this from the repository root:

```sh
gh api -X POST repos/{owner}/{repo}/rulesets --input .github/rulesets/main-branch.json
gh api -X POST repos/{owner}/{repo}/rulesets --input .github/rulesets/release-tags.json
```

To change a ruleset that already exists, find its id with `gh api repos/{owner}/{repo}/rulesets`. Then run
`gh api -X PUT repos/{owner}/{repo}/rulesets/<id> --input <file>`.

If you ever have to move a release tag on purpose, set `release-tags` to **Disabled**, fix the tag, and set it back to **Active**.
