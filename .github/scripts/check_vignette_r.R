# R side of scripts/check_vignette_code.py: checks the R blocks of the vignettes and runs the marked ones.
#   Rscript --vanilla .github/scripts/check_vignette_r.R <blocks.json>
# Each block must parse; a call to an omopduckdb export may only name arguments in its formals (unless it takes ...);
# `omopduckdb::name` must be exported; a function called but never defined (not exported, not in base R or a package on
# the search path or a package the vignette attaches, not assigned in the vignette, not `pkg::`-qualified, not a `my_*`
# placeholder for the reader's own code) is reported. Blocks marked `<!-- ci: run -->` are
# evaluated in order, one environment per vignette, in a temporary folder. Prints one finding per line; exit 1 if any.
args <- commandArgs(trailingOnly = TRUE)
blocks <- jsonlite::fromJSON(args[[1]], simplifyVector = FALSE)
if (nzchar(Sys.getenv("OMOP_VIGNETTE_SOURCE"))) {
  # development: the package's R files sourced into one environment instead of the installed package
  pkg <- new.env()
  for (f in sort(list.files("R", pattern = "[.]R$", full.names = TRUE))) try(sys.source(f, envir = pkg), silent = TRUE)
  exports <- intersect(sub("^export\\((.*)\\)$", "\\1", grep("^export\\(", readLines("NAMESPACE"), value = TRUE)), ls(pkg, all.names = TRUE))
  attach(pkg, name = "package:omopduckdb", warn.conflicts = FALSE)
} else {
  suppressPackageStartupMessages(library(omopduckdb))
  pkg <- asNamespace("omopduckdb")
  exports <- getNamespaceExports("omopduckdb")
}

findings <- character()
add <- function(b, msg) findings <<- c(findings, sprintf("%s:%d: %s", b$vignette, as.integer(b$line), msg))

# every name the vignettes assign (x <- ..., x = ... at top level, function arguments): user objects, not package functions
assigned_in <- function(exprs) {
  out <- character()
  walk <- function(e) {
    if (is.call(e)) {
      head <- e[[1]]
      if (is.symbol(head) && as.character(head) %in% c("<-", "=", "<<-", "assign") && length(e) >= 2 && is.symbol(e[[2]])) {
        out <<- c(out, as.character(e[[2]]))
      }
      if (is.symbol(head) && as.character(head) == "function") out <<- c(out, names(e[[2]]))
      for (x in as.list(e)[-1]) if (!missing(x)) walk(x)
    }
  }
  for (e in exprs) walk(e)
  unique(out)
}

check_calls <- function(b, exprs, user) {
  walk <- function(e) {
    if (!is.call(e)) return(invisible())
    head <- e[[1]]
    fn <- NULL; label <- NULL
    if (is.call(head) && identical(head[[1]], as.name("::")) ) {
      p <- as.character(head[[2]]); n <- as.character(head[[3]])
      if (p == "omopduckdb") {
        if (!n %in% exports) add(b, sprintf("`omopduckdb::%s` is not exported", n)) else { fn <- get(n, envir = pkg); label <- n }
      }
    } else if (is.symbol(head)) {
      n <- as.character(head)
      if (n %in% exports) {
        fn <- get(n, envir = pkg); label <- n
      } else if (!n %in% user && !"*" %in% user && !startsWith(n, "my_") && !exists(n, mode = "function")) {
        add(b, sprintf("`%s()` is called but is not an omopduckdb export, an R function or defined in the vignette", n))
      }
    }
    if (is.function(fn)) {
      fm <- names(formals(fn))
      given <- names(as.list(e)[-1])
      if (!is.null(fm) && !"..." %in% fm && !is.null(given)) {
        for (g in given[nzchar(given)]) {
          if (!g %in% fm && !any(startsWith(fm, g))) add(b, sprintf("`%s()` has no argument `%s`", label, g))
        }
      }
    }
    for (x in as.list(e)) if (!missing(x)) walk(x)
  }
  for (e in exprs) walk(e)
}

parsed <- lapply(blocks, function(b) tryCatch(parse(text = b$code, keep.source = FALSE), error = function(e) {
  add(b, paste("R block does not parse:", conditionMessage(e))); NULL
}))
by_vignette <- split(seq_along(blocks), vapply(blocks, function(b) b$vignette, ""))
attached_pkgs <- function(exprs) {
  out <- character()
  walk <- function(e) {
    if (is.call(e)) {
      if (is.symbol(e[[1]]) && as.character(e[[1]]) %in% c("library", "require", "requireNamespace") && length(e) >= 2) {
        out <<- c(out, as.character(e[[2]]))
      }
      for (x in as.list(e)[-1]) if (!missing(x)) walk(x)
    }
  }
  for (e in exprs) walk(e)
  unique(out)
}
for (v in names(by_vignette)) {
  idx <- by_vignette[[v]]
  exprs <- unlist(lapply(parsed[idx], as.list), recursive = FALSE)
  user <- assigned_in(exprs)
  for (p in setdiff(attached_pkgs(exprs), "omopduckdb")) {
    # a package the vignette attaches: its functions are known when it is installed; if it is not, its calls are not judged
    ex <- tryCatch(getNamespaceExports(p), error = function(e) NULL)
    user <- c(user, if (is.null(ex)) "*" else ex)
  }
  for (i in idx) if (!is.null(parsed[[i]])) check_calls(blocks[[i]], parsed[[i]], user)
  run <- Filter(function(i) isTRUE(blocks[[i]]$run) && !is.null(parsed[[i]]), idx)
  if (length(run)) {
    env <- new.env(parent = globalenv())
    old <- setwd(tempdir())
    for (i in run) {
      ok <- tryCatch({ for (e in parsed[[i]]) utils::capture.output(eval(e, env)); TRUE }, error = function(e) {
        if (isTRUE(blocks[[i]]$error_ok)) return(TRUE)   # a chunk written to show an error (knitr error = TRUE)
        add(blocks[[i]], paste("marked block failed when run:", conditionMessage(e))); FALSE
      })
      if (!ok) break
    }
    setwd(old)
  }
}
cat(findings, sep = "\n")
if (length(findings)) cat("\n")
quit(status = if (length(findings)) 1L else 0L)
