# API freeze: the package's exports must match the snapshot in tests/testthat/api/NAMESPACE-exports.txt. Sister sites
# write code against these names, so a removed or renamed export breaks their scripts, and a new one becomes API that
# has to be kept. Update the snapshot with `python scripts/update_api_snapshot.py` only for a deliberate change, and note
# it in NEWS.md.

test_that("NAMESPACE exports match the API snapshot", {
  snap <- readLines(test_path("api", "NAMESPACE-exports.txt"), warn = FALSE)
  snap <- trimws(snap[nzchar(trimws(snap)) & !startsWith(snap, "#")])
  exports <- getNamespaceExports("omopduckdb")
  removed <- sort(setdiff(snap, exports))
  added <- sort(setdiff(exports, snap))
  expect(length(removed) == 0L, paste0(
    "Exports in the API snapshot are no longer exported (a breaking change for sites that call them): ",
    paste(removed, collapse = ", "),
    ". Restore them (or keep a deprecated alias), or, if the removal is deliberate, run ",
    "`python scripts/update_api_snapshot.py` and note it in NEWS.md."))
  expect(length(added) == 0L, paste0(
    "New exports are not in the API snapshot: ", paste(added, collapse = ", "),
    ". If they are meant to be public API, run `python scripts/update_api_snapshot.py` and note them in NEWS.md; ",
    "otherwise drop the @export tag."))
  expect_identical(snap, sort(unique(snap), method = "radix"))
})
