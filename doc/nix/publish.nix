# What a document ships: the RO-Crate, the LaTeX zip (and the check that it compiles alone), and the
# `publish` directory with the PDF, the zip, the reproduction artifact and SHA256SUMS, and `share`:
# one zip to read and compile (tex/), with the data the figures read and the raw inputs behind it. `publish` is
# refused at build time when the document is a draft or its flake has uncommitted changes.
#
#   publish { name; template; source; projects; unclean; tree; sourceTree; fontFiles; latex; }
#     -> { crate; zip; zipCheck; refusals; publish; share; }
{ pkgs, lib, crateTool, engines, extension }:
{ name, template, source, projects, unclean, tree, sourceTree, fontFiles, latex }:
let
  t = template;
  inherit (latex) flag texEnv texNames command stem;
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

  # share: <name>-share.zip, one folder. Compile in tex/ with its README.txt; read data/ and raw/.
  #   README.md  <name>.pdf  tex/  data/<project>/<key>.<ext>  data/PROVENANCE.tsv
  #   raw/<project>/<key>  figures/<project>/<key>.tex
  # tex/ is the LaTeX zip, so zipCheck covers it. No draft is refused: README.md says what is untraced.
  entries = p: kind: lib.mapAttrsToList (k: e: { inherit k e; project = p.name; }) p.${kind};
  dataEntries = lib.concatMap (p: entries p "data") projects;
  rawEntries = lib.concatMap (p: lib.mapAttrsToList (k: path: { inherit k path; project = p.name; }) p.raw) projects;
  figureEntries = lib.concatMap (p: lib.mapAttrsToList (k: f: { inherit k f; project = p.name; }) p.figures) projects;
  q = lib.escapeShellArg;
  shareReadme = pkgs.writeText "${name}-share-README.md" (lib.concatStringsSep "\n" ([
    "# ${name}"
    ""
    "| path | what |"
    "|---|---|"
    "| `${name}.pdf` | the document |"
    "| `tex/` | LaTeX source + compiled figures; compiles alone |"
    "| `data/` | what the figures read; `PROVENANCE.tsv`: traced or not |"
  ] ++ lib.optional (rawEntries != [ ] || analysisViews != [ ]) "| `raw/` | inputs the data comes from |"
  ++ lib.optional (figureEntries != [ ]) "| `figures/` | figure sources |"
  ++ [
    ""
    "```sh"
    "cd tex"
    "${lib.escapeShellArgs command}"
    "```"
    ""
    "- needs: ${if texNames == [ ] then "base TeX Live" else lib.concatStringsSep ", " texNames}"
    "- `tex/README.txt`: engine, fonts"
    "- flake: ${if source == null then "unnamed" else source.rev or "uncommitted"}"
  ] ++ lib.optionals (unclean != [ ]) ([ "" "## untraced" "" ] ++ map (u: "- ${u}") unclean)) + "\n");

  share = pkgs.runCommand "${name}-share" { nativeBuildInputs = [ pkgs.zip pkgs.unzip ]; } ''
    test -f ${zipCheck}/${name}.pdf
    mkdir -p $out ${q name}/tex
    cd ${q name}
    unzip -q ${zip}/${name}.zip -d tex
    cp ${pdfBase}/${name}.pdf ${q "${name}.pdf"}
    cp ${shareReadme} README.md
    mkdir data
    printf 'file\tstatus\n' > data/PROVENANCE.tsv
    ${lib.concatMapStrings (d: ''
      mkdir -p ${q "data/${d.project}"}
      cp -RL --no-preserve=mode ${d.e.path} ${q "data/${d.project}/${d.k}${extension d.e.path}"}
      printf '%s\t%s\n' ${q "${d.project}/${d.k}${extension d.e.path}"} ${q (if d.e.unclean == [ ] then "traced" else "untraced: ${lib.concatStringsSep "; " d.e.unclean}")} >> data/PROVENANCE.tsv
    '') dataEntries}
    ${lib.concatMapStrings (r: ''
      mkdir -p ${q "raw/${r.project}"}
      cp -RL --no-preserve=mode ${r.path} ${q "raw/${r.project}/${r.k}"}
    '') rawEntries}
    ${lib.concatMapStrings (a: ''
      mkdir -p ${q "raw/${a.project}/${a.key}"}
      cp -RL --no-preserve=mode ${a.view}/. ${q "raw/${a.project}/${a.key}"}/
    '') analysisViews}
    ${lib.concatMapStrings (f: ''
      mkdir -p ${q "figures/${f.project}"}
      cp ${f.f.src} ${q "figures/${f.project}/${f.k}.tex"}
    '') figureEntries}
    find . -exec touch -h -d @0 {} +
    cd ..
    find ${q name} -type f -printf '%p\n' | LC_ALL=C sort | zip -X -D -q $out/${q "${name}-share.zip"} -@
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
{ inherit crate zip zipCheck refusals publish share; }
