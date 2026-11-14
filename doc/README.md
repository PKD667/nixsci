# nixsci doc

```nix
doc = nixsci.lib.doc { inherit pkgs; };
# project template templates document static output    (signatures: nix/doc.nix)

p = doc.project {
  name = "p";
  style = ./p.sty;                                   # \usepackage{p}
  packages = ps: [ ps.pgfplots ];                    # TeX packages style + figures need
  files.assets = ./assets;                           # p/assets/...
  data.band = doc.static ./data/band.tsv;            # read by figures; static = untraced
  figures.band = { src = ./figures/band.tex; data = [ "band" ]; };   # p/band.pdf
  values.band = doc.output analysis "band.json";     # \val{p/band.median}
  raw.runs = ./data/runs;                            # shipped by share only; no build reads it
  bib = ./references.bib;                            # \bibliography{p}
};

paper = doc.document {
  name = "paper";
  src = ./paper;                     # main.tex, names its class
  template = doc.templates.plain;    # or doc.template {...}
  meta = { };                        # checked against template slots
  projects = [ p ];
  figures.p.band = "8.6cm";          # width here; { from; width; options; } = variant
  source = self;                     # publish checks uncommitted changes
};
```

## outputs

| `paper.*` | is |
|---|---|
| `pdf` | the PDF |
| `zip` | LaTeX source: dereferenced tree, compiled figures, `README.txt` (command, TeX Live packages) |
| `publish` | dir: `paper.pdf` `paper-latex.zip` `paper-artifact.zip` `SHA256SUMS`; no upload |
| `share` | `paper-share.zip`: editable folder, compiles without nix |
| `source` | source tree |
| `crate` | RO-Crate |
| `unclean` | static inputs + non-clean lab analyses |
| `refusals` | why `publish` fails |
| `shell` `apps` | dev shell, apps |

## share

```sh
nix build .#paper-zip        # compiles alone; README.txt has the command
nix build .#paper-publish    # zipCheck compiles the zip alone first
```

- `publish` fails: `unclean` not empty | `source` missing | uncommitted changes
- `paper-artifact.zip`: RO-Crate + analysis views from project outputs; not full raw runs
- `SHA256SUMS`: pdf + both zips

### one folder

```sh
nix build .#paper-share      # paper-share.zip; check: .#checks.<system>.paper-share-check
```

```
paper/
  README.txt          command, packages, flake rev, untraced inputs
  paper.pdf
  main.tex ...        LaTeX source
  figures/<project>/<key>.tex     edit
  data/<project>/     tables the figures read; PROVENANCE.tsv   edit
  raw/<project>/      project `raw` entries + analysis views
  nixsci/             toolkit; nixsci/<project>/<key>.pdf compiled figures; figures.tsv
```

```sh
cd paper && latexmk -pdf -r nixsci/latexmkrc main.tex   # no nix
```

- `nixsci/latexmkrc` rebuilds a figure when its `.tex`, a table it reads, `nixsci/<project>.sty` or `figures.tsv` is newer than its PDF
- `figures.tsv`: project, key, source, width, data, extra (options, params)
- check: figure PDFs deleted, command run in a bare PATH, then one figure edited; only that figure may rebuild
- drafts are not refused; README.txt lists untraced inputs
- `raw`: key -> path; read by no build, so no provenance
- not supported: `template.figure.fonts` (share refuses)
- the bundle cannot regenerate the data; that needs the flake

zip root: `nixsci.cls` `nixsci.sty` `nixsci/` `README.txt`
- class at root: `\documentclass` runs before `\usepackage{nixsci}`
- `README.txt`: engine, Overleaf selection

## figures

- own build each: `standalone` + project style + template `figure` (`width` `size` `preamble` `packages`)
- `\datadir`: declared data as `<key>.<ext>`
- `\figwidth`: requested width
- project files: `p/<key>`
- output: `p/<figure>.pdf` in document tree

## values

- entry = JSON file; scalar -> `\val{p/<entry>.<path>}`, path = JSON path, dot-joined
- strings TeX-escaped (`%` `_` are text); numbers as JSON prints
- unknown key: LaTeX error
- key with `% # \ { }`: build error

## templates

`doc.template { name; files; packages; engine; meta; render; figure; }`

- `meta`: slot -> `"required"` | `"optional"`; `null` = any slots
- `render`: `meta` -> TeX, read by `nixsci.sty` at load
- class loads `nixsci` after what `render` sets
- `doc.templates`: `plain` `paper` `slides` `poster`

## provenance

- `unclean` not empty: DRAFT line on every page
- doc whose TeX never loads `nixsci`: no build (cannot show the line)
- non-clean analysis: `-nixsci-draft` in derivation name
- `doc.project` refuses `"${analysis}/file"` (no provenance); write `doc.output analysis "file"`
- not caught: draft read through own derivation that copies its output

## workspace

```nix
nixsci.lib.workspace { inherit inputs; root = ./.; }   # whole flake; flake.nix is one line
```

- document = dir with `project.nix` | `document.nix` | `template.nix`
- name = dir; document = last two path parts
- skipped: `archive` `node_modules` `.*` `result*`

## edit

```sh
nix run .#<doc>
```

- links tree to `<flake root>/.nixsci/doc/<doc>`; sets `TEXINPUTS`; `latexmk -pvc` in `srcDir`
- flake root = git toplevel, else nearest dir with `flake.nix`; nothing else written
- shell `latexmk` passes `\nixsciroot` = absolute path of `nixsci/` in the link
- after editing a figure source: `nix run` again

## remeasure

```sh
nix run .#<doc> -- --remeasure --level 0.99 --output DIR
nixsci doc remeasure FLAKE#DOC --level 0.95 --output DIR     # exported PDF package: measurementPlan, withMeasurements
```

- runs every job of the original experiment specs, original closures, isolated empty stores; fresh PDF from those locks
- `DIR` empty; failed runs keep diagnostics, no stale PDF
- `reports/`: claim comparisons, `summary.json`
- PDF: every page marks contradicted | inconclusive | unsupported counts
- level: two-sided interval per claim; not joint
- no machine-hardware comparison
- `formalVerification: not-performed`: provenance checks are not proofs
- no declared claims: unjudged, not supported
- static inputs, hand-recorded experiments: cannot remeasure
- changes: lock inputs, analysis outputs only; no code-flake override, no temp commits, no source-checkout change

## source layout

`nix/doc.nix` wires modules.

| module | does |
|---|---|
| `template.nix` `fonts.nix` `figures.nix` | typesetting; figure widths, parameters |
| `provenance.nix` `project.nix` | `static`, `output`, `doc.project` |
| `document.nix` | `doc.document`; wires the stages below |
| `meta.nix` | `meta` against template slots |
| `figure-build.nix` | each figure variant |
| `remeasure.nix` | lab analyses a document reads; plan to measure again |
| `tree.nix` `values.jq` | tree under `nixsci/`, `generated.tex` (values TeX-escaped); source tree |
| `latex.nix` | TeX env, command, PDF, receipt |
| `publish.nix` | crate, zip + check, `publish` |
| `dev.nix` | dev shell, apps |
| `workspace.nix` | flake of documents by directory convention |

TeX side: `files/nixsci.sty` (document calls | Nix seam | media | loading). Contract: `INTERFACE.md`.
