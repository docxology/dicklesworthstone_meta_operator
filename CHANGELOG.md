# Changelog

All notable changes to `dicklesworthstone_meta_operator` are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Calendar Versioning](https://calver.org/).

## [Unreleased]

### Changed

- Use the seven-field Sidecar manifest and a plain schema 2 lock.
  The project identifiers, links and historical gate reports are unchanged.

### Fixed

- Detect a first upstream push after cloning an empty repository and
  recheck branch tracking and local files before its first pull. Bind pulls
  and submodule updates to the checked clone even under inherited Git settings.
- Report a missing upstream default even when a stale tracking ref remains.
  Fail verification if a moved tip cannot be confirmed by fetching it.
- Preserve command and CMA exit codes on non-UTF-8 output. Failure reports
  keep the end of the captured stderr tail.

## [2026.12.29] (planned)

### Changed

- Adopt calendar versions for development and preserve earlier release identifiers.

## [0.2.0] - 2026-12-26

### Added

- Docxology public-repository standard surfaces: `docs/`, `docs/manuscript/`,
  `docs/api/`, `docs/guides/`, verification notes, citation metadata, tests/CI
  baseline, and version alignment.
