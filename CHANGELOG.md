# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/).

## [1.0.1] - 2026-12-23

### Added

- Ruff configuration (`pyproject.toml`), `make lint` target and a CI lint/format
  job for Python 3.15.

### Fixed

- Missing-host/password test no longer picks up a developer's local `.env`.
- Explicit exception chaining and other lint/format cleanups.

## [1.0.0] - 2026-12-23

### Added

- Zero-dependency Python CLI for Zyxel GS1900 switches via the HTTPS web UI.
- VLAN commands: `vlans`, `vlan-add` (with exact-name rename workaround),
  `vlan-rename`, `vlan-delete` (refuses default VLANs), `vlan-members` and
  `vlan-set-members` with port/range/LAG syntax.
- Port commands: `ports` read-only summary and `port-config` for name,
  enable/disable, speed, duplex and flow control; `port-tag` to tag a single
  VLAN on a port/LAG while keeping its untagged VLAN/PVID untouched.
- Configuration commands: `config-save` (running → startup),
  `config-save --backup` (also running → backup) and `config-download` for
  running/startup/backup configurations.
- Safety model: mutating commands are offline dry-runs unless `--apply` is
  passed; unspecified fields are preserved; changes are verified by readback;
  repeated changes are no-ops.
- Connection settings from CLI, process environment or `.env`
  (`--env-file`, `ZYXEL_ENV_FILE`, `--no-env-file`); `.env.example` included.
- Built-in `selftest`, offline unit tests and a fake-GS1900 HTTP integration
  test suite covering login, VLANs, memberships, ports and configuration
  backup/download.
- Python packaging (`pyproject.toml`, `zyxel-gs1900` console script), MIT
  license, GitHub Actions CI (Python 3.15) and tag-based release workflow.
