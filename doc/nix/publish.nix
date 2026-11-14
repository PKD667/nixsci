# What a document ships: the RO-Crate, the LaTeX zip (and the check that it compiles alone), and the
# `publish` directory with the PDF, the zip, the reproduction artifact and SHA256SUMS, and `share`:
# one zip to read and compile (tex/), with the data the figures read and the raw inputs behind it. `publish` is
# refused at build time when the document is a draft or its flake has uncommitted changes.
#
#   publish { name; template; source; projects; unclean; tree; sourceTree; fontFiles; latex; }
#     -> { crate; zip; zipCheck; refusals; publish; share; }
{ pkgs, lib, crateTool, engines, extension }:
{ name, template, source, projects, unclean, tree, sourceTree, fontFiles, latex, variants }:
let
  t = template;
  inherit (latex) flag texEnv texNames command stem;
  entry = latex.stem + ".tex";
  pdfBase = latex.pdf;

  crate = pkgs.runCommand "${name}-ro-crate" { nativeBuildInputs = [ crateTool ]; } ''
    python ${../crate.py} --name ${lib.escapeShellArg name} --source ${sourceTree} \
      --pdf ${pdfBase}/${name}.pdf --receipt ${pdfBase}/receipt.json --includes ${pkgs.writeText "none.json" "{}"} \
      --origins ${tree}/origins.tsv --out $out
  '';

  dirty = source != null && !(source ? rev);
  refusals = unclean
    ++ lib.optional (source == null) "the document does not name its flake (source = self), so its tree cannot be checked"
    ++ lib.optional dirty "the flake has uncommitted changes";
  # Refused at build time, not evaluation: the flake still evaluates while you write.
  publish =
    if refusals == [ ] then publishDir
    else pkgs.runCommand "${name}-publish-refused" { } ''
      echo ${lib.escapeShellArg "doc: ${name} cannot be published:\n  ${lib.concatStringsSep "\n  " refusals}"} >&2
      exit 1
    '';

  # zipCheck runs the command line this prints.
  engineName = engines.name t.engine;
  readme = pkgs.writeText "${name}-README.txt" (lib.concatStringsSep "\n" ([
    "${name}-latex.zip"
    "unzip in an empty directory, then:"
    ""
    "    ${lib.escapeShellArgs command}"
    ""
    "out:    ${stem}.pdf"
    "needs:  ${if texNames == [ ] then "base TeX Live" else "TeX Live (texliveSmall + dependencies): ${lib.concatStringsSep ", " texNames}"}"
    "date:   fixed by nixsci/latexmkrc; same source, same bytes"
  ] ++ lib.optionals (engineName != null) [
    "engine: ${engineName}; the command passes ${flag}"
    "        Overleaf: Menu > Compiler > ${engineName}"
  ] ++ lib.optional (fontFiles != [ ]) "fonts:  nixsci/fonts keep their own licence") + "\n");

  # The LaTeX project: the source tree and README.txt. Sorted names and fixed times, so two
  # builds give the same bytes.
  zip = pkgs.runCommand "${name}-zip" { nativeBuildInputs = [ pkgs.zip ]; } ''
    mkdir -p $out work
    cp -RL --no-preserve=mode ${sourceTree}/. work/
    [ ! -e work/README.txt ] || { echo "doc: ${name} has a README.txt at its root; the LaTeX zip adds one" >&2; exit 1; }
    cp ${readme} work/README.txt
    cd work
    find . -exec touch -h -d @0 {} +
    find . -type f -printf '%P\n' | LC_ALL=C sort | zip -X -D -q $out/${name}.zip -@
  '';

  # The check runs the README's command with nothing set but PATH: what the README says is all there is to do.
  zipCheck = pkgs.runCommand "${name}-zip-check"
    { nativeBuildInputs = [ pkgs.unzip pkgs.gnugrep ]; } ''
    unzip -q ${zip}/${name}.zip
    line=$(grep -m1 '^    latexmk ' README.txt) || { echo "doc: ${name}: README.txt prints no latexmk command" >&2; exit 1; }
    ${pkgs.coreutils}/bin/env -i PATH=${texEnv}/bin:${pkgs.coreutils}/bin:${pkgs.bash}/bin \
      TEXMFHOME=/nonexistent \
      sh -c "$line" > build.out 2>&1 || { cat build.out; echo "doc: ${name}: the README's command failed" >&2; exit 1; }
    if grep -nE "There were undefined references|Citation .* undefined|Reference .* undefined" ${stem}.log; then
      echo "doc: ${name}: the README\'s command leaves an undefined reference" >&2; exit 1
    fi
    mkdir $out
    cp ${stem}.pdf $out/${name}.pdf
  '';

  analysisViews = lib.concatMap (p: lib.mapAttrsToList (key: view: { project = p.name; inherit key view; }) p.analyses) projects;

  # share: <name>-share.zip, a folder that reads and edits without nix.
  #   README.txt <name>.pdf  <entry>.tex ...      the LaTeX project, as in the LaTeX zip
  #   figures/<project>/<key>.tex                 figure sources (edit; latexmk rebuilds what changed)
  #   data/<project>/<key>.<ext>                  the tables the figures read (edit; same)
  #   raw/<project>/<key>                         what the project declares in `raw`, and the analysis views
  #   nixsci/<project>/<key>.pdf                  the compiled figures; nixsci/figures.tsv lists them
  # shareCheck compiles it alone, with the figure PDFs deleted, so every figure is rebuilt from its source.
  rawEntries = lib.concatMap (p: lib.mapAttrsToList (k: path: { inherit k path; project = p.name; }) p.raw) projects;
  figureFonts = (t.figure.fonts or { }) != { };
  q = lib.escapeShellArg;
  pad = n: lib.fixedWidthString (if n < 30 then 30 - n else 2) " " "";
  shareEnv = engines.texEnv (ps: latex.texPkgs ps ++ [ ps.standalone ] ++ t.figure.packages ps);
  shareTexNames = lib.sort (a: b: a < b) (lib.unique (map latex.texName (latex.texPkgs pkgs.texlive ++ [ pkgs.texlive.standalone ] ++ t.figure.packages pkgs.texlive)));
  figs = import ./figures.nix { inherit lib; };
  paramsPrefix = figs.paramsTeX "" { };
  rows = lib.concatMap (p: map (v: {
    project = p.name; inherit (v) key from width;
    data = lib.concatMapStringsSep "," (d: "${d}${extension p.data.${d}.path}") v.fig.data;
    extra = lib.concatStringsSep " " (lib.filter (x: x != "") [ v.fig.options (lib.replaceStrings [ "\n" ] [ " " ] (lib.removePrefix "\n" (lib.removePrefix paramsPrefix v.paramsTeX))) ]);
  }) (variants p)) projects;
  figuresTsv = pkgs.writeText "${name}-figures.tsv" (
    "# engine ${flag}\nproject\tkey\tsource\twidth\tdata\textra\n"
    + lib.concatMapStrings (r: "${r.project}\t${r.key}\t${r.from}\t${r.width}\t${r.data}\t${r.extra}\n") rows);
  figureHead = pkgs.writeText "${name}-figure-head.tex" ''
    \documentclass[border=0pt,${t.figure.size}]{standalone}
    ${t.figure.useTex}${t.figure.preamble}
    \providecommand{\nixscipath}[1]{#1}
    ${paramsPrefix}
'';
  shareReadme = pkgs.writeText "${name}-share-README.txt" (lib.concatStringsSep "\n" ([
    "${name}"
    ""
    "  ${name}.pdf${pad (lib.stringLength "${name}.pdf")}built document"
    "  ${entry}, ...${pad (lib.stringLength "${entry}, ...")}source (edit)"
    "  figures/<project>/*.tex${pad 23}figure sources (edit)"
    "  data/<project>/${pad 15}tables the figures read (edit); PROVENANCE.tsv"
  ] ++ lib.optional (rawEntries != [ ] || analysisViews != [ ]) "  raw/<project>/${pad 14}raw runs and analysis scripts"
  ++ [
    "  nixsci/${pad 7}toolkit; nixsci/<project>/*.pdf: compiled figures"
    ""
    "build"
    "    ${lib.escapeShellArgs command}"
    ""
    "rebuilt by latexmk: a figure whose .tex, table or nixsci/figures.tsv entry changed"
    "needs:  ${lib.concatStringsSep ", " shareTexNames}"
    "engine: ${flag}"
  ] ++ lib.optional (fontFiles != [ ]) "fonts:  nixsci/fonts keep their own licence"
  ++ [ "flake:  ${if source == null then "unnamed" else source.rev or "uncommitted"}" ]
  ++ lib.optional (unclean != [ ]) "untraced: ${lib.concatStringsSep "; " unclean}") + "\n");

  shareTree = pkgs.runCommand "${name}-share-tree" { nativeBuildInputs = [ pkgs.unzip ]; } ''
    ${lib.optionalString figureFonts ''echo "doc: ${name}: share does not support figure fonts (template.figure.fonts)" >&2; exit 1''}
    mkdir -p $out/${q name}
    cd $out/${q name}
    unzip -q ${zip}/${name}.zip
    rm README.txt
    cp ${pdfBase}/${name}.pdf ${q "${name}.pdf"}
    cp ${shareReadme} README.txt
    cp ${figuresTsv} nixsci/figures.tsv
    cp ${figureHead} nixsci/figure-head.tex
    mkdir data
    printf 'file\tstatus\n' > data/PROVENANCE.tsv
    ${lib.concatMapStrings (p: lib.concatStrings (lib.mapAttrsToList (k: d: ''
      mkdir -p ${q "data/${p.name}"}
      cp -RL --no-preserve=mode ${d.path} ${q "data/${p.name}/${k}${extension d.path}"}
      printf '%s\t%s\n' ${q "${p.name}/${k}${extension d.path}"} ${q (if d.unclean == [ ] then "traced" else "untraced: ${lib.concatStringsSep "; " d.unclean}")} >> data/PROVENANCE.tsv
    '') p.data)) projects}
    ${lib.concatMapStrings (r: ''
      mkdir -p ${q "raw/${r.project}"}
      cp -RL --no-preserve=mode ${r.path} ${q "raw/${r.project}/${r.k}"}
    '') rawEntries}
    ${lib.concatMapStrings (a: ''
      mkdir -p ${q "raw/${a.project}/${a.key}"}
      cp -RL --no-preserve=mode ${a.view}/. ${q "raw/${a.project}/${a.key}"}/
    '') analysisViews}
    ${lib.concatMapStrings (p: lib.concatStrings (lib.mapAttrsToList (k: f: ''
      mkdir -p ${q "figures/${p.name}"}
      cp ${f.src} ${q "figures/${p.name}/${k}.tex"}
    '') p.figures)) projects}
  '';

  shareZip = pkgs.runCommand "${name}-share-zip" { nativeBuildInputs = [ pkgs.zip ]; } ''
    mkdir $out work
    cp -R --no-preserve=mode ${shareTree}/. work/
    cd work
    find . -exec touch -h -d @0 {} +
    find ${q name} -type f -printf '%p\n' | LC_ALL=C sort | zip -X -D -q $out/${q "${name}-share.zip"} -@
  '';

  # With the figure PDFs deleted, the README's command rebuilds them and the document.
  shareCheck = pkgs.runCommand "${name}-share-check"
    { nativeBuildInputs = [ pkgs.unzip pkgs.gnugrep ]; } ''
    unzip -q ${shareZip}/${name}-share.zip
    cd ${q name}
    line=$(grep -m1 '^    latexmk ' README.txt) || { echo "doc: ${name}: README.txt prints no latexmk command" >&2; exit 1; }
    ${lib.concatMapStrings (r: "rm ${q "nixsci/${r.project}/${r.key}.pdf"}\n") rows}
    run() { ${pkgs.coreutils}/bin/env -i PATH=${shareEnv}/bin:${pkgs.coreutils}/bin:${pkgs.bash}/bin TEXMFHOME=/nonexistent sh -c "$line"; }
    run > build.out 2>&1 || { cat build.out; echo "doc: ${name}: the share README's command failed" >&2; exit 1; }
    ${lib.concatMapStrings (r: "test -s ${q "nixsci/${r.project}/${r.key}.pdf"} || { echo 'doc: figure ${r.project}/${r.key} was not rebuilt' >&2; exit 1; }\n") rows}
    test -s ${q "${stem}.pdf"}
    if grep -nE "There were undefined references|Citation .* undefined|Reference .* undefined" ${stem}.log; then
      echo "doc: ${name}: the share leaves an undefined reference" >&2; exit 1
    fi
    # An edit: the first figure's source changes and only that figure is built again.
    ${lib.optionalString (rows != [ ]) (let r = lib.head rows; in ''
      echo '%' >> ${q "figures/${r.project}/${r.from}.tex"}
      run > edit.out 2>&1 || { cat edit.out; echo "doc: ${name}: the share does not build after an edit" >&2; exit 1; }
      [ "$(grep -c '^nixsci: figure' edit.out)" = ${toString (lib.length (lib.filter (x: x.from == r.from && x.project == r.project) rows))} ] \
        || { cat edit.out; echo "doc: ${name}: an edit to figures/${r.project}/${r.from}.tex rebuilt the wrong figures" >&2; exit 1; }
    '')}
    mkdir $out
  '';

  share = pkgs.runCommand "${name}-share" { } ''
    test -d ${shareCheck}
    mkdir $out
    cp ${shareZip}/${name}-share.zip $out/
  '';

  # publish: the document, its LaTeX project, and the reproduction artifact, with SHA256SUMS.
  publishDir = pkgs.runCommand "${name}-publish" { nativeBuildInputs = [ pkgs.zip ]; } ''
    # The zip is only shipped once it has compiled alone with its README's command (zipCheck).
    test -f ${zipCheck}/${name}.pdf
    mkdir -p $out art
    cp ${pdfBase}/${name}.pdf $out/${name}.pdf
    cp ${zip}/${name}.zip $out/${name}-latex.zip
    cp -RL --no-preserve=mode ${crate}/. art/
    cat > art/ARTIFACT-README.txt <<'EOF'
    This archive contains the RO-Crate files and the analysis views listed under data/.
    These views are not full raw experiment run directories.
    EOF
    ${lib.concatMapStrings (a: ''
      mkdir -p ${lib.escapeShellArg "art/data/${a.project}/${a.key}/view"}
      cp -RL --no-preserve=mode ${a.view}/. ${lib.escapeShellArg "art/data/${a.project}/${a.key}/view"}/
    '') analysisViews}
    find art -exec touch -h -d @0 {} +
    (cd art && find . -type f -printf '%P\n' | LC_ALL=C sort | zip -X -D -q $out/${name}-artifact.zip -@)
    cd $out
    files=$(find . -maxdepth 1 -type f -printf '%f\n' | LC_ALL=C sort)
    sha256sum $files > SHA256SUMS
  '';
in
{ inherit crate zip zipCheck refusals publish share shareCheck; }
