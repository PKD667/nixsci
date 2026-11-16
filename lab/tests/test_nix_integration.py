"""Local Nix boundary checks, against the real nix on PATH. No SSH. Always run; they need nix, so the sandboxed
flake checks leave them out (flake.nix) and `nix develop --command pytest` runs them."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from nixsci import lab
from nixsci.lab import publish

REPO = Path(__file__).resolve().parents[2]


def cmd(*args):
    return subprocess.run(args, text=True, capture_output=True, check=True).stdout.strip()


def flake():
    return f'let f=builtins.getFlake {json.dumps(str(REPO))}; p=f.inputs.nixpkgs.legacyPackages.${{builtins.currentSystem}}; '


def recorded(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"name": "demo", "data": {"loss": {
        "columns": {"epoch": "int", "value": "float"}, "key": ["epoch"]}}}))
    for i in range(3):
        with lab.Run(tmp_path / "runs", f"cache-{tmp_path.name}-{i}", spec=spec, seed=i) as run:
            run.record("loss", {"epoch": 1, "value": 2.0})
        publish.publish(run.directory, project)
    return project, publish.read_lock(project)["demo"]


def test_unsigned_cache_substitutes_exact_fixed_output_path(tmp_path, monkeypatch):
    project, entries = recorded(tmp_path, monkeypatch)
    e = entries[0]
    expected = cmd("nix", "eval", "--impure", "--raw", "--expr", flake() +
                   f'in (f.lib.fetchRun p {{name={json.dumps(e["name"])};sha256={json.dumps(e["sha256"])};}}).outPath')
    assert expected == e["path"]
    cache = "file://" + str(tmp_path / "cache")
    cmd("nix", "copy", "--to", cache, expected)
    assert "Sig:" not in next((tmp_path / "cache").glob("*.narinfo")).read_text()
    expr = ('derivation { name=' + json.dumps(e["name"]) + ';system=builtins.currentSystem;'
            'builder="/bin/sh";args=["-c" "exit 99"];outputHashMode="recursive";'
            'outputHashAlgo="sha256";outputHash=' + json.dumps(e["sha256"]) + ';}')
    store = tmp_path / "empty-store"
    try:
        got = cmd("nix", "build", "--impure", "--store", str(store), "--substituters", cache,
                  "--no-link", "--print-out-paths", "--expr", expr)
        assert got == expected  # builder exits 99: success can only be substitution
    finally:
        if store.exists():
            subprocess.run(["chmod", "-R", "u+w", str(store)], check=True)


def test_sandbox_r_python_bindings_and_claim_report(tmp_path, monkeypatch):
    project, entries = recorded(tmp_path, monkeypatch)
    py = tmp_path / "pipeline.py"
    py.write_text('from nixsci.lab.analysis import use, values\n'
                  'rows=use("demo").table("loss").to_table().to_pylist()\n'
                  'values({"mean":sum(x["value"] for x in rows)/len(rows)}, name="py-values.json")\n')
    r = tmp_path / "pipeline.R"
    r.write_text('function(data) list(mean = mean(data$demo$loss$value))\n')
    expr = flake() + f'l=f.lib.lab {{pkgs=p;project={project};}}; in l.analysis {{'
    expr += (f'name="bindings-smoke";use.demo=l.experiment {{name="demo";}};draft=true;'
             f'pipelines.py.script={py};pipelines.r.script={r};'
             'claims.mean={kind="above";of={use="demo";dataset="loss";column="value";};than=1.0;};confidence=0.99;}')
    result = Path(cmd("nix", "build", "--impure", "--no-link", "--print-out-paths", "--expr", expr))
    assert json.loads((result / "py-values.json").read_text()) == {"mean": 2.0}
    assert json.loads((result / "values.json").read_text()) == {"mean": 2.0}
    claim = json.loads((result / "claims-report.json").read_text())["claims"]["mean"]["original"]
    assert claim["verdict"] == "supported" and claim["level"] == 0.99


def test_two_pipelines_writing_one_file_fail_the_build_naming_it(tmp_path, monkeypatch):
    project, entries = recorded(tmp_path, monkeypatch)
    scripts = {}
    for name in ("a", "b"):
        scripts[name] = tmp_path / f"{name}.py"
        scripts[name].write_text(f'from nixsci.lab.analysis import values\nvalues({{"pipeline": "{name}"}})\n')
    expr = flake() + f'l=f.lib.lab {{pkgs=p;project={project};}}; in l.analysis {{'
    expr += (f'name="collide";use.demo=l.experiment {{name="demo";}};draft=true;'
             f'pipelines.a.script={scripts["a"]};pipelines.b.script={scripts["b"]};}}')
    done = subprocess.run(["nix", "build", "--impure", "--no-link", "--expr", expr], text=True, capture_output=True)
    assert done.returncode != 0
    assert "values.json is written by two pipelines (second: b)" in done.stderr


def test_a_project_adds_r_packages_to_the_environment_its_pipelines_run_in(tmp_path, monkeypatch):
    """lib.lab's `rPackages`: a package of the project is on the library path of an R pipeline, as nixsci's own is."""
    project, entries = recorded(tmp_path, monkeypatch)
    pkg = tmp_path / "hello"
    (pkg / "R").mkdir(parents=True)
    (pkg / "DESCRIPTION").write_text("Package: hello\nVersion: 0.1.0\nTitle: x\nDescription: x.\nLicense: MIT\n")
    (pkg / "NAMESPACE").write_text("export(twice)\n")
    (pkg / "R" / "hello.R").write_text("twice <- function(x) 2 * x\n")
    script = tmp_path / "pipeline.R"
    script.write_text("library(hello)\nfunction(data) list(twice = twice(mean(data$demo$loss$value)))\n")
    expr = flake() + ('hello=p.rPackages.buildRPackage {pname="hello";version="0.1.0";src=' + str(pkg) + ';}; '
                      f'l=f.lib.lab {{pkgs=p;project={project};rPackages=[hello];}}; in l.analysis {{'
                      'name="r-packages";use.demo=l.experiment {name="demo";};draft=true;'
                      f'pipelines.summary.script={script};}}')
    result = Path(cmd("nix", "build", "--impure", "--no-link", "--print-out-paths", "--expr", expr))
    assert json.loads((result / "values.json").read_text()) == {"twice": 4.0}


def test_an_analysis_keeps_a_figure_as_an_r_object_and_renders_it_to_a_pdf(tmp_path, monkeypatch):
    """The two stages: the pipeline keeps `figures/xs.rds` and values.json; the render stage adds `figures/xs.pdf`."""
    project, entries = recorded(tmp_path, monkeypatch)
    script = tmp_path / "pipeline.R"
    script.write_text('library(ggplot2)\n'
                      'function(data) nixsci::output(list(n = nrow(data$demo$loss)),\n'
                      '  figures = list(xs = ggplot(data$demo$loss, aes(epoch, value)) + geom_point()))\n')
    expr = flake() + (f'l=f.lib.lab {{pkgs=p;project={project};}}; in l.analysis {{'
                      'name="figure";use.demo=l.experiment {name="demo";};draft=true;'
                      f'pipelines.summary.script={script};}}')
    result = Path(cmd("nix", "build", "--impure", "--no-link", "--print-out-paths", "--expr", expr))
    assert json.loads((result / "values.json").read_text()) == {"n": 3}
    assert (result / "figures" / "xs.rds").is_file()
    assert (result / "figures" / "xs.pdf").read_bytes().startswith(b"%PDF-")
