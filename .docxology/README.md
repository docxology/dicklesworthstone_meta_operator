# Corpus operator Sidecar foothold

`manifest.toml` records project metadata in seven fields. Owner and ORCID
are blank. The plain schema 2 lock has empty recipient and sealed-file
tables. Run `docxology-sidecar doctor . --json` from the repository root
to check the installation.

Source acceptance is `bash scripts/gate.sh` with an external `TMPDIR` and an
existing bound runtime. Its receipts remain in scratch, linked by the command
output. See [evidence boundaries](../docs/evidence.md) and
[public signposts](public/links.toml).

`gate/gate_report.json` is historical Flywheel evidence with its original
failed verdict. Its config retains paths from an earlier checkout; a new
source pass cannot refresh or replace that adoption result. Native Sidecar
doctor/coverage is another independent observation. A dirty working tree
remains `concerns`, not validated.
