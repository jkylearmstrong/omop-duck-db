# Publishing the R package on r-universe

r-universe builds `omopduckdb` from this repository into binaries for Windows, macOS and Linux and serves them as a CRAN-like
repository at `https://jkylearmstrong.r-universe.dev`. Nothing in this repository publishes; r-universe reads a separate registry
repository.

One-time setup (owner of the GitHub account):

1. Create a **public** repository named `jkylearmstrong.r-universe.dev` (all lowercase) and put `packages.json` from this folder at
   its root.
2. Install the r-universe GitHub app on the account (https://github.com/apps/r-universe/installations/new). It asks only for
   commit-status access, to put build checkmarks on commits.
3. The first build usually takes under an hour; it runs in `github.com/r-universe/jkylearmstrong`.

`"branch": "*release"` makes r-universe build the latest **GitHub release**, not every push to `main` (whose DESCRIPTION
version does not change between releases). `.github/workflows/github-release.yml` creates that release when a `v*` tag is
pushed, after checking that the tag matches `DESCRIPTION`. So the release flow stays the same: bump, merge, push the tag.

Then:

```r
options(repos = c(jkylearmstrong = "https://jkylearmstrong.r-universe.dev", CRAN = "https://cloud.r-project.org"))
install.packages("omopduckdb")
```

The OHDSI packages in `Suggests` (CohortGenerator, CirceR, FeatureExtraction, PatientLevelPrediction, ...) are not needed to
install; r-universe resolves them from other universes where it can. The vignettes are in `.Rbuildignore`, so r-universe shows
no articles; the pkgdown site stays the documentation.
