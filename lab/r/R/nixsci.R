# A pipeline is a pure function. Its script is an R file whose value is `function(data)`; nixsci reads the view,
# calls the function on `data`, and writes what it returns. The script never sees a path, an environment variable or
# the filesystem, so the same data gives the same result wherever it runs.
#
#   data                  alias -> dataset -> data.frame, one alias per `use` of the analysis (data$exp$rate)
#   returns               a JSON-able value (written to values.json), or output(values, figures)
#
# This file is the runner's side: run_pipeline() is what nixsci calls, tables() and datasets() are the loader it uses.

#' The names of the datasets of one alias in a view.
#' @param view directory of an analysis's view (one subdirectory per alias)
#' @param alias name on the left of an entry in `use`
datasets <- function(view, alias) {
  root <- file.path(view, alias)
  if (!dir.exists(root)) {
    stop(sprintf("'%s' is not declared in `use`; declared: %s", alias,
                 paste(list.dirs(view, recursive = FALSE, full.names = FALSE), collapse = ", ")), call. = FALSE)
  }
  list.dirs(root, recursive = FALSE, full.names = FALSE)
}

#' The datasets of one alias as data frames: exactly the locked runs, with `run`, `seed` and `time` beside the
#' declared columns. Rows are in one canonical order, by run id (C locale, stable), so the rows a pipeline sees do not
#' depend on how the files were listed or scanned.
#' @param view directory of an analysis's view
#' @param alias name on the left of an entry in `use`
tables <- function(view, alias) {
  names <- datasets(view, alias)
  frames <- lapply(names, function(dataset) {
    frame <- as.data.frame(arrow::as_arrow_table(arrow::open_dataset(file.path(view, alias, dataset))))
    frame <- frame[order(frame$run, method = "radix"), , drop = FALSE]
    rownames(frame) <- NULL
    frame
  })
  stats::setNames(frames, names)
}

#' Everything a pipeline may read: `tables` of every alias of the view.
#' @param view directory of an analysis's view
read_view <- function(view) {
  aliases <- list.dirs(view, recursive = FALSE, full.names = FALSE)
  stats::setNames(lapply(aliases, function(alias) tables(view, alias)), aliases)
}

#' A figure of a pipeline: the plot, an R object (a ggplot), and the size it is drawn at. Nothing is drawn here; the
#' render stage (render_figures) draws it later. The size is in millimetres.
#' @param plot a ggplot
#' @param width,height size of the page it is drawn on, in mm
figure <- function(plot, width = 120, height = 90) {
  structure(list(plot = plot, width = width, height = height), class = "nixsci_figure")
}

#' What a pipeline returns when it has more than values: `figures` are R objects, kept as they are and drawn by the
#' render stage, so the function itself writes nothing. A figure is a plot (drawn at 120 x 90 mm) or figure(plot, w, h).
#' A figure carries the environment it was built in, so build it in a function whose frame holds only what it plots.
#' @param values a JSON-able value
#' @param figures a named list of ggplots or figure()s
output <- function(values, figures = list()) {
  if (length(figures) > 0) {
    ok <- is.list(figures) && !is.null(names(figures)) && all(grepl("^[A-Za-z0-9_.-]+$", names(figures))) &&
      !anyDuplicated(names(figures))
    if (!ok) stop("output(): figures must be a list named by distinct names of letters, digits and _.-", call. = FALSE)
    figures <- lapply(figures, function(f) if (inherits(f, "nixsci_figure")) f else figure(f))
  }
  structure(list(values = values, figures = figures), class = "nixsci_output")
}

#' The function a script's last expression is. Evaluated in a fresh environment, so scripts share nothing.
#' @param script path of the pipeline script
load_pipeline <- function(script) {
  value <- source(script, local = new.env(parent = globalenv()))$value
  if (!is.function(value) || length(formals(value)) != 1L) {
    stop(sprintf("%s: a pipeline's last expression must be a function of one argument, `function(data)`; it is %s",
                 script, if (is.function(value)) sprintf("a function of %d arguments", length(formals(value)))
                         else paste(class(value), collapse = "/")), call. = FALSE)
  }
  value
}

# values.json: NA, NaN and Inf are null (jsonlite would write the strings "NA" and "Inf"), no digit is dropped.
write_values <- function(values, path) {
  jsonlite::write_json(values, path, auto_unbox = TRUE, pretty = TRUE, null = "null", na = "null", digits = NA)
}

#' The entry nixsci runs: load the pipeline, read the view, call, write `values.json` (and `figures/NAME.rds`) in `out`.
#' The collation is C and the time zone UTC for the whole call, so a sort or a date does not follow the machine.
#' @param script path of the pipeline script
#' @param view directory of the analysis's view
#' @param out directory the result is written to
run_pipeline <- function(script, view, out) {
  Sys.setlocale("LC_ALL", "C")
  Sys.setenv(TZ = "UTC")
  pipeline <- load_pipeline(script)
  result <- pipeline(read_view(view))
  if (!inherits(result, "nixsci_output")) result <- output(result)
  dir.create(out, recursive = TRUE, showWarnings = FALSE)
  write_values(result$values, file.path(out, "values.json"))
  if (length(result$figures) > 0) {
    dir.create(file.path(out, "figures"), showWarnings = FALSE)
    for (name in names(result$figures)) saveRDS(result$figures[[name]], file.path(out, "figures", paste0(name, ".rds")))
  }
  invisible(out)
}

# R stamps /CreationDate and /ModDate with the clock, and nothing else in the file depends on it (checked: two
# renders of one plot differ in those six bytes and no others). The dates become 1970-01-01, same length, so the
# cross-reference offsets stay valid and one figure is one file.
fix_pdf_dates <- function(path) {
  bytes <- readBin(path, "raw", n = file.size(path))
  searchable <- bytes
  searchable[searchable == as.raw(0)] <- as.raw(1)
  found <- gregexpr("D:[0-9]{14}", rawToChar(searchable), useBytes = TRUE)[[1]]
  if (found[1] > 0) {
    for (at in found) bytes[at:(at + 15)] <- charToRaw("D:19700101000000")
    writeBin(bytes, path)
  }
  invisible(path)
}

#' The render stage: draw every figure a pipeline kept (`<result>/figures/NAME.rds`) to `<out>/figures/NAME.pdf`.
#' It reads only the result and writes only PDFs, so a figure is redrawn without running the pipeline again. A figure
#' is a ggplot; any other class is an error that names it. The page is the figure's size, in mm. The same figure is
#' the same bytes: the clock stamps of the PDF are fixed.
#' @param result directory run_pipeline wrote
#' @param out directory the PDFs are written to
render_figures <- function(result, out) {
  Sys.setlocale("LC_ALL", "C")
  Sys.setenv(TZ = "UTC")
  kept <- list.files(file.path(result, "figures"), pattern = "[.]rds$", full.names = TRUE)
  if (length(kept) == 0) return(invisible(character(0)))
  if (!requireNamespace("ggplot2", quietly = TRUE)) stop("render_figures(): ggplot2 is not installed", call. = FALSE)
  dir.create(file.path(out, "figures"), recursive = TRUE, showWarnings = FALSE)
  drawn <- vapply(kept, function(path) {
    name <- sub("[.]rds$", "", basename(path))
    fig <- readRDS(path)
    if (!inherits(fig$plot, "ggplot")) {
      stop(sprintf("figure '%s' is a %s; only a ggplot can be drawn", name, paste(class(fig$plot), collapse = "/")),
           call. = FALSE)
    }
    target <- file.path(out, "figures", paste0(name, ".pdf"))
    ggplot2::ggsave(target, fig$plot, width = fig$width, height = fig$height, units = "mm")
    fix_pdf_dates(target)
    target
  }, character(1))
  invisible(unname(drawn))
}
