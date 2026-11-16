# lab

Experiments and analyses as Nix values. An experiment, in any language, records what it measured in one line. Nix describes the experiment (seeds, sweeps, declared data) and builds everything pure: the compaction of records into Parquet and R or Python analyses are derivations over the finished runs, built in the sandbox. Python only executes: it runs the jobs on hosts and adds each finished run to the Nix store.

A check whose subject is deterministic (a compile, a bounded model check) is not a measurement: it is a verdict, see [`nixsci.validate`](../validate/README.md).

The record side has no dependencies. Running on hosts uses [`nixsci.deploy`](../deploy/README.md); `nixsci.lab` never reimplements deployment.

## The pipeline

```
nix run .#demo            impure, Python: run the jobs, seal each run, add it to the Nix store,
                          list it in lab.lock                      (commit that file)
nix build .#demo-curves   pure, Nix: compact each run to Parquet, build a view of the runs the
                          lock names, run the pipelines in the sandbox
```

Everything pure is cached by Nix. A new run compacts once, and only the analyses that use it rebuild. The derivation graph of a result is its provenance: `nix-store -qR $(nix path-info --derivation .#demo-curves)` lists the runs it was built from.

A document's `--remeasure` path reuses each original experiment's exact spec and closures, but runs into a separate empty store and supplies those fresh locks through `analysis.withLock`. It does not patch source files or change the code closure. The distinction matters: a code-input override could produce a different executable while appearing to reproduce the same experiment.

## Describing an experiment

In the project's flake:

```nix
let lab = nixsci.lib.lab { inherit pkgs; project = self; }; in {
  lab.${system}.experiments.demo = lab.experiment {
    name = "demo";
    closures.${system} = self.deployments.${system}.demo;   # what to run, built by Nix
    seeds = [ 0 1 ];                                        # one job per seed
    sweep.epsilon = [ 0.1 0.3 ];                            # every combination is a job
    params.size = 32;                                       # fixed, visible to lab.params()
    resources = { provider = "cluster"; hosts = 2; walltime = 120; opts.queue = "besteffort"; };
    span = 4;  # each job runs on 4 hosts of the lease (NIX_DEPLOY_HOSTFILE lists them)
    data.loss.columns = { epoch = "int"; value = "float"; split = "str?"; };   # ? = may be null
  };
  apps.${system}.demo = self.lab.${system}.experiments.demo.run;
}
```

`closures` maps each system you deploy to a built deployment; `systems` (default: this machine's) names which of them to build. `resources.provider` is a name from `~/.config/nixsci/providers.json`, and provider-specific settings go only under `resources.opts`. Unknown fields and a malformed name are evaluation errors.

`span` (default 1) is how many hosts one job runs on: the lease's hosts are cut into consecutive groups of `span`, and a job starts on the first host of its group and reaches the others through `NIX_DEPLOY_RSH` (see `deploy/README.md`, "What a job sees").

`nix run .#demo` resolves nothing at run time: Nix already built the closures. The executor leases hosts, spreads the jobs over them, waits, fetches each run's `lab/` directory, writes its `manifest.json` (state `ok`, `failed` or `incomplete`, seed, parameters, target, times, the flake's source identity and the closure path), adds the run directory to the Nix store and lists it in `lab.lock`. Flakes only see git-tracked files, so `git add lab.lock`.

The executor refuses a dirty tree. A run names the commit it came from, and that commit rebuilds the closure that ran; uncommitted code has no name anyone else can rebuild.

`lab.lock` holds the runs of the experiment as it is now: its closure, and the jobs its spec expands to. Each `nix run` drops the other runs from the lock; they stay in `.nixsci/runs`, in the store until collected, and in the lock's git history.

## Recording (inside an experiment)

```python
from nixsci import lab

lab.record("loss", 0.25, epoch=3)         # JSON-like value, stored inline
lab.record("weights", numpy_array)        # arrays, bytes and paths become content-addressed artifacts
lab.params()                              # this run's parameters (dict)
lab.seed()                                # this run's seed (int or None)
```

Values are JSON only. There is no pickle: anything else is stored as an artifact with a media type, so any language can read it back. Records are appended to `$NIX_LAB_DIR/records.jsonl`; large payloads go to `$NIX_LAB_DIR/artifacts/<sha256>`. The exact format is [SPEC.md](SPEC.md). It is the contract: a writer in another language only has to produce that format.

```python
rows = lab.load("path/to/a/run")                                # records of one run
lab.artifact(run_dir, rows[3])                                  # bytes of an artifact record
lab.runs(".nixsci/runs", app="demo", seed=1, params__epsilon=0.3)   # find run directories by manifest fields
```

## Typed datasets

`data.<name>.columns` declares a dataset, and `lab.record` checks every row against it, at record time, in the run itself:

```python
lab.record("loss", {"epoch": 3, "value": 0.25, "split": None})   # ok
lab.record("loss", {"epoch": 3.5, "value": 0.25, "split": "a"})  # TypeError, nothing written
lab.record("lossy", {...})                                       # ValueError: not declared
```

Add `key = [ "epoch" "split" ];` to a dataset and each key may appear once per run: a second row with the same key is refused at record time, and compaction re-checks the whole run. Key columns must be declared and not nullable. Types are `int`, `float`, `str`, `bool`. A row carries exactly the declared columns (`run`, `seed` and `time` are reserved: nixsci.lab adds them). The schema travels to the run in `NIX_LAB_SCHEMA` (keys in `NIX_LAB_KEYS`) and is copied into the run's `manifest.json`.

A dataset with a `bool` column named `ran` says, row by row, whether the job got as far as measuring. A job that exits 0 but whose rows all say `ran = false` did not work (a launcher that died, a host that was never reached), so the run is marked `failed`, kept in the runs directory, and left out of `lab.lock`; some rows false is only a note. The name is not `ok`: a measured `ok` is a result, and `false` in every row is allowed to be one.

## Recording a run by hand

A script that the executor does not launch (a measurement you start yourself, a long service) records through `lab.Run`. Point it at the spec file Nix wrote: `nix build .#lab.<system>.experiments.demo.specFile`. It creates `<root>/<app>/<name>/`, applies the declared datasets and keys, and writes `manifest.json` when the block ends (`ok`, or `failed` if it raised):

```python
with lab.Run(None, lab.run_name("meas", seed=3), spec="result/demo-spec.json", seed=3,
             params={"workers": 62}) as run:
    run.record("size", {"n": 1000, "seconds": 1.5})
```

`root=None` means `<project>/.nixsci/runs`. Then `nixsci lab add <run directory>` adds the run to the Nix store and `lab.lock`, which makes it visible to analyses. It is *untraced*: no closure says what code produced it, so an analysis that uses it is not clean (below).

## Where files live

Runs are staged in `<project>/.nixsci/runs/<app>/<run>/`, a cache: what counts as measured is what `lab.lock` lists.
`lab.lock` names finished runs by name and recursive SHA-256; these derive the same Nix store path
on every machine. `fetchRun` takes that name and hash. Nix uses a local copy or a configured
substituter. If neither has it, the build asks you to pull from a peer.

Each machine can be both a reader and a peer. Configure Nix store URLs in
`~/.config/nixsci/peers.json` (`/etc/nixsci/peers.json` supplies defaults):

```json
{"peers": ["ssh-ng://peer-a", "ssh-ng://peer-b"]}
```

```sh
nixsci lab pull                     # try peers until each locked run is present
nixsci lab push                     # copy locked runs to every peer
nixsci lab sync                     # pull, then push
nixsci lab pull file:///cache       # use one explicit peer instead
```

Peer addresses stay out of the experiment
and lock hashes. Peers need not be online when you measure; sync is explicit. The committed lock
is the inventory, so peers synchronize the same project's locked runs, not every path in a store.
Nix verifies content-addressed paths without signing keys; SSH still requires host authentication.

Adding or pulling a run creates a GC root under `$XDG_STATE_HOME/nixsci/roots` (default
`~/.local/state/nixsci/roots`). Pushing to an SSH store also roots the copy there. Binary caches
retain files without store GC roots. Roots are retained until removed; automatic expiry is not
implemented. A failed copy leaves the local run intact.

## Replicates, identity and reproducing a run

A run is identified by its **inputs**: the experiment closure (the code and every dependency), the parameters, the seed, the declared schema and keys, and the `span` when the experiment declares one. Runs with the same inputs are *replicates*. Nix computes the same identity (`experiment.ids`) to tell a locked run of the experiment as it is now from any other. `replicates = 3;` asks for at least three finished runs per input, and a dataset's `noisy.seconds = 0.25;` lets that column differ by up to 25% between replicates; other columns must match.

- `nix run .#demo` is **idempotent and resumable**: inputs that already have enough finished replicates **in `lab.lock`** are skipped, whichever machine measured them, so a preempted sweep continues where it stopped, and a fresh clone measures nothing the lock already has. Changed code (a new closure) or a changed schema is a new input. A run whose name another machine already locked with other contents is refused, not substituted: update `lab.lock` from git and run again. A run whose rows the executor finds invalid (a wrong type, a repeated key) is `failed` and kept out of the lock. A workdir an interrupted attempt left behind is removed before the retry; one whose job is still running is refused. `nix run .#demo -- --again` adds one more replicate.
- Every run is **sealed**: its manifest holds the SHA-256 of `records.jsonl` and of the spec (a copy is stored as `spec.json`), the source identity Nix reports, the closure, and the machine (hostname, kernel, CPU, cores, memory). Compaction refuses a run whose records changed afterwards, and so does the Nix hash in the lock.
- `nixsci lab repro <run>` prints everything needed to run that measurement again.
- `nixsci lab verify <run>` runs one new replicate from the closure the run used and compares the datasets. Exact columns must match; `noisy` columns must agree within their tolerance. It exits 0 only if they do.

nixsci.lab does not promise identical bytes: a measurement with an uncontrolled component (MPI timing, a shared cluster) is a random variable. What it guarantees is exact *provenance* and honest *re-measurement*. [DESIGN.md](DESIGN.md) gives the reasoning and the literature.

## Analyses

An analysis is a derivation. It never measures and an experiment never aggregates:

```nix
lab.${system}.analyses.demo-curves = lab.analysis {
  name = "demo-curves";
  use.demo = experiments.demo;                 # alias = an experiment; its locked runs are the input
  pipelines.curve.script = ./demo.R;           # a path: the script is hashed with the build
};
packages.${system}.demo-curves = self.lab.${system}.analyses.demo-curves;
```

`nix build .#demo-curves` compacts each locked run to typed Parquet (`<dataset>/<run id>.parquet` with the declared columns plus `run`, `seed` and `time`), links exactly those files into a view, and runs each pipeline in the sandbox. The sandbox has no network and no other runs: a pipeline cannot read what it did not `use`, and it cannot fetch anything. Constitute outside data into a dataset first, then use it by hash.

An analysis is **clean** when every locked run it uses measured the experiment's current closure and a job of its current spec (its parameters, seed, schema, keys and span), every job has `replicates` such runs, and no run was recorded by hand. Evaluation checks identity fields copied to v2 locks; compaction checks those facts against the
hashed manifest. Legacy locks fetch the manifest at evaluation time. A stale, orphan, missing or untraced run fails evaluation and names itself; `draft = true` builds anyway, with a warning. The result carries `clean` and the four lists, which is what a publication build refuses on.

The view also records each experiment's derivation (`<alias>/code.json`) as a dependency: the `.drv`, not its output, so the code that produced the runs is in the analysis's derivation graph and nothing is rebuilt.

### R pipelines

An R pipeline is a pure function of its data. The script is an R file whose last expression is `function(data)`; it reads nothing and writes nothing:

```r
library(dplyr)

function(data) {                      # data$<alias>$<dataset> is a data frame, one alias per `use`
  final <- data$demo$loss |>
    group_by(run) |> slice_max(epoch, n = 1) |> ungroup() |>
    select(run, seed, epsilon, final_loss = value)
  list(runs = nrow(final), final = final)     # written to values.json
}
```

- `data` holds the datasets of the locked runs and nothing else: not `runs.json`, not the run parameters. A value the analysis needs is a column of a dataset; the experiment records it. Rows come in one canonical order (by run id), so the same runs give the same frame.
- The value is JSON: lists are objects or arrays, data frames are arrays of records, `NA`, `NaN` and `Inf` are `null`. A vector of length 1 is a scalar, not a one-element array, so its shape follows the data: wrap it in `I()` where the value must stay an array.
- A pipeline that has figures returns `nixsci::output(values, figures = list(name = plot))`, where a plot is a ggplot, or `nixsci::figure(plot, width, height)` for a size in mm (the default is 120 x 90). The function draws nothing and writes nothing. A figure is an R object: it carries the environment it was built in, so build it in a function whose frame holds only what it plots.
- Two stages make the result. The pipeline's derivation holds `values.json` and `figures/name.rds`. A second derivation per R pipeline, the render stage (`nixsci::render_figures`), draws each figure to `figures/name.pdf`; it reads only the first stage's result, so a figure is redrawn without running the pipeline again. Both are in the analysis's output. A document includes the PDF with `doc.output analysis "figures/name.pdf"`; a figure named alike in two pipelines is a build error that names it.
- Only a ggplot can be drawn; another class is an error that names the figure. R stamps the clock into a PDF, and nothing else in it depends on the clock, so the render stage sets those stamps to 1970-01-01 and one figure is one file, byte for byte (tested, on R 4.6.1 and ggplot2 4.0.3).
- nixsci runs the function with `nixsci::run_pipeline(script, view, out)` under the C collation and UTC, and hands the script no path and no environment variable. To test a pipeline without nixsci: `f <- source("analysis.R")$value; f(data)`.
- `nixsci::tables(view, alias)` and `nixsci::datasets(view, alias)` read a view outside a build.
- A project adds R packages to the environment with `nixsci.lib.lab { inherit pkgs project; rPackages = [ ... ]; }`; the pipelines and the offline export both run in it.

## Inputs: datasets and models

Reference. Inputs are the data an experiment reads and the models it loads. They live in an input store, which is meant to be shared: the default is `~/.nixsci`; `{"path": "/shared/inputs"}` in `inputs.json` (next to `peers.json`, see `config.py`) or `--inputs` moves it, and a grid whose nodes share storage points it there, so the data is stored once for the whole grid and read in place.

```sh
nixsci lab data import dataset shd shd.parquet --unit time=s --source https://example.org/shd
nixsci lab data import model nir-shd net.nir --io '{"input": {"shape": [700]}, "output": {"shape": [20]}}'
nixsci lab data ls
nixsci lab data show shd@2          # name, name@3 or name#<hash prefix>
nixsci lab data diff shd@1 shd@2    # columns, rows and bytes that changed
nixsci lab data verify shd          # re-hash the files
nixsci lab data path shd            # where the files are
```

| Kind | Holds | Learned from |
|---|---|---|
| `dataset` | One Parquet table. | The file: columns, types, row count. You add units and sources. |
| `model` | One file. | You add its inputs and outputs. |

What an import could not learn is listed as `gaps` and never guessed. Each revision records the hash of its parent, and its number is its depth in that chain. A bare name means the tip. If two revisions extend the same parent, a reference that cannot tell them apart fails and lists them; pin one with `name#<hash>`. This store is being replaced by datasets and models as Nix store objects, so that analyses can `use` them like runs.

## Recording from Rust

`rust/lab` is a small crate (serde_json + sha2) that writes the same format:

```rust
lab::record("loss", &serde_json::json!({"epoch": 3, "split": "train", "value": 0.25}))?;
lab::record_bytes("weights", &bytes, "application/octet-stream")?;
let epsilon = lab::params()["epsilon"].as_f64();   // lab::seed() -> Option<i64>
```

It enforces the same declared columns and keys as the Python module. Use it as a path dependency (`lab = { path = "../nixsci/lab/rust/lab" }`) or vendor it. `tests/test_rust.py` builds nothing itself: point `NIX_LAB_RUST_EMIT` at the `emit` example and Python checks that it can read what Rust wrote. The pinned `rust-recorder` flake check builds that fixture with nixpkgs and runs the test:

```sh
nix build .#checks.x86_64-linux.rust-recorder
```

It checks this Rust fixture against the Python reader; it does not prove equivalence for arbitrary Rust programs or other languages. A recorder in another language only has to follow `SPEC.md`.

## Making a flake experiment

`lib.mkExperiment` wraps a program so it gets a record directory, forwards SIGTERM, and always writes `status.json`:

```nix
deployments.${system}.blocks = nixsci.lib.mkExperiment pkgs {
  name = "blocks";
  program = "${python}/bin/python ${./blocks.py}";
  runtime = [ pkgs.clang ];           # extra tools on PATH
  metadata = { project = "x"; };
  hardware = { arch = "x86_64"; };   # optional exact target pin: cpu, arch, cores
};
```

`packages.<system>.lab-py` is the `lab` module alone, with no dependencies, ready to put in any Python environment.

## How a recorder finds its run

An experiment written with `nixsci.lab` (Python), the R package or the Rust crate calls `record`, `params` and `seed` and never reads the environment. Those functions find the run through `NIX_LAB_DIR`, `NIX_LAB_RUN`, `NIX_LAB_SEED`, `NIX_LAB_PARAMS`, `NIX_LAB_SCHEMA` and `NIX_LAB_KEYS`, which the executor sets: that is the contract between the executor and a recorder (SPEC.md), for whoever writes a recorder in another language.

## Claims and Python analyses

A pipeline ending in `.py` runs with Python (this one is not yet a pure function: it finds the view and the output directory through `NIXSCI_VIEW` and `NIXSCI_OUT`); other scripts are R pipelines. Set `language = "r"`
or `language = "python"` explicitly when needed, and `packages = [ ... ];` for extra Nix packages.

```python
from nixsci.lab.analysis import use, out, values

demo = use("demo")
rows = demo.table("loss").to_table().to_pylist()
values({"last": rows[-1]["value"]})  # values.json
```

Analyses can declare `claims`
and `confidence` beside `pipelines`. `nixsci.stats` evaluates these on the view; see
[stats](../stats/README.md) for the declaration and its assumptions. Claims do not compare machine
names or require identical hardware. The old row-tolerance `verify` remains available; it is not a
statistical claim check.

## Checks

```
nix develop --command pytest -q deploy/tests lab/tests stats/tests
nix flake check
```

Local peer tests use file caches and isolated stores. They do not test remote SSH access.
Artifact-array comparison, automatic root expiry, and run dependencies on other run artifacts are
not implemented.
