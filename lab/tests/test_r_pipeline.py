"""R pipelines are pure functions of the view (lab/r): run_pipeline reads the tables, calls the function, writes the value.

Needs the pinned R (`nix build .#r-env`), so the sandboxed flake checks leave it out (flake.nix) and
`nix develop --command pytest` runs it."""
import json
import subprocess
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def rscript() -> str:
    out = subprocess.run(["nix", "build", "--no-link", "--print-out-paths", f"{REPO}#r-env^out"],
                         text=True, capture_output=True, check=True).stdout.strip()
    return f"{out}/bin/Rscript"


def make_view(root: Path) -> Path:
    """Two aliases. Rows of one dataset are spread over run files whose names sort differently from their order."""
    view = root / "view"
    runs = {"zz": [3.0, 1.0], "aa": [2.0, float("nan")], "mm": [5.0, float("inf")]}
    for run, xs in runs.items():
        table = pa.table({"run": [run] * len(xs), "seed": [0] * len(xs), "time": [0.0] * len(xs), "x": xs})
        for alias in ("exp", "other"):
            (view / alias / "d").mkdir(parents=True, exist_ok=True)
            pq.write_table(table, view / alias / "d" / f"{run}.parquet")
    (view / "exp" / "runs.json").write_text("[]")  # metadata is in the view, not in the data
    return view


def run(rscript: str, script: Path, view: Path, out: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [rscript, "--vanilla", "-e", "a <- commandArgs(TRUE); nixsci::run_pipeline(a[1], a[2], a[3])",
         str(script), str(view), str(out)], text=True, capture_output=True)


def test_value_is_written_with_rows_in_run_order_and_na_as_null(tmp_path, rscript):
    view = make_view(tmp_path)
    script = tmp_path / "p.R"
    script.write_text('function(data) list(aliases = names(data), datasets = I(names(data$exp)),\n'
                      '                    runs = data$exp$d$run, x = data$exp$d$x)\n')
    done = run(rscript, script, view, tmp_path / "out")
    assert done.returncode == 0, done.stderr
    got = json.loads((tmp_path / "out" / "values.json").read_text())
    assert got["aliases"] == ["exp", "other"] and got["datasets"] == ["d"]  # no runs.json, no code.json in the data
    assert got["runs"] == ["aa", "aa", "mm", "mm", "zz", "zz"]
    assert got["x"] == [2.0, None, 5.0, None, 3.0, 1.0]  # NaN and Inf are null, never the strings "NaN" and "Inf"


def test_figure_is_an_r_object_kept_beside_the_values(tmp_path, rscript):
    view = make_view(tmp_path)
    script = tmp_path / "p.R"
    script.write_text('library(ggplot2)\n'
                      'function(data) nixsci::output(list(n = nrow(data$exp$d)),\n'
                      '  figures = list(xs = ggplot(data$exp$d, aes(run, x)) + geom_point()))\n')
    done = run(rscript, script, view, tmp_path / "out")
    assert done.returncode == 0, done.stderr
    assert json.loads((tmp_path / "out" / "values.json").read_text()) == {"n": 6}
    kept = subprocess.run([rscript, "--vanilla", "-e",
                           f'cat(class(readRDS("{tmp_path}/out/figures/xs.rds")$plot)[1])'],
                          text=True, capture_output=True)
    assert kept.stdout.endswith("ggplot")  # a bare plot is kept as a figure() of the default size
    assert not list((tmp_path / "out").glob("*.pdf"))


def test_a_script_that_is_not_a_function_of_one_argument_is_refused(tmp_path, rscript):
    view = make_view(tmp_path)
    for body, what in (("1 + 1", "numeric"), ("function(a, b) 1", "2 arguments")):
        script = tmp_path / "p.R"
        script.write_text(body + "\n")
        done = run(rscript, script, view, tmp_path / "out")
        assert done.returncode != 0
        assert "function(data)" in done.stderr and what in done.stderr


def render(rscript: str, result: Path, out: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [rscript, "--vanilla", "-e", "a <- commandArgs(TRUE); nixsci::render_figures(a[1], a[2])", str(result), str(out)],
        text=True, capture_output=True)


FIGURE = ('library(ggplot2)\n'
          'function(data) nixsci::output(list(n = 1), figures = list(\n'
          '  xs = nixsci::figure(ggplot(data$exp$d, aes(run, x)) + geom_point(), width = 100, height = 60)))\n')


def test_render_draws_the_kept_figure_to_a_pdf_of_its_size_and_the_same_figure_is_the_same_bytes(tmp_path, rscript):
    view = make_view(tmp_path)
    script = tmp_path / "p.R"
    script.write_text(FIGURE)
    assert run(rscript, script, view, tmp_path / "result").returncode == 0
    pdfs = []
    for i in (1, 2):
        done = render(rscript, tmp_path / "result", tmp_path / f"drawn{i}")
        assert done.returncode == 0, done.stderr
        pdfs.append((tmp_path / f"drawn{i}" / "figures" / "xs.pdf").read_bytes())
    assert pdfs[0].startswith(b"%PDF-")
    assert b"/MediaBox [0 0 283 170]" in pdfs[0]  # 100 x 60 mm, in points, as the PDF rounds them
    assert pdfs[0] == pdfs[1]  # R stamps the clock into a PDF; the render stage fixes the stamps
    assert not list((tmp_path / "drawn1").glob("*.json"))  # it writes figures and nothing else


def test_render_of_a_result_without_figures_writes_nothing(tmp_path, rscript):
    view = make_view(tmp_path)
    script = tmp_path / "p.R"
    script.write_text("function(data) list(n = 1)\n")
    assert run(rscript, script, view, tmp_path / "result").returncode == 0
    assert render(rscript, tmp_path / "result", tmp_path / "drawn").returncode == 0
    assert not (tmp_path / "drawn" / "figures").exists()


def test_render_refuses_a_figure_it_cannot_draw_and_names_it(tmp_path, rscript):
    view = make_view(tmp_path)
    script = tmp_path / "p.R"
    script.write_text('function(data) nixsci::output(list(), figures = list(table = data.frame(a = 1)))\n')
    assert run(rscript, script, view, tmp_path / "result").returncode == 0
    done = render(rscript, tmp_path / "result", tmp_path / "drawn")
    assert done.returncode != 0 and "figure 'table'" in done.stderr and "data.frame" in done.stderr
