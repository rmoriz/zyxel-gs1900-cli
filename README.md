# zyxel-gs1900-cli

[![CI](https://github.com/rmoriz/zyxel-gs1900-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/rmoriz/zyxel-gs1900-cli/actions/workflows/ci.yml)
[![Release](https://github.com/rmoriz/zyxel-gs1900-cli/actions/workflows/release.yml/badge.svg)](https://github.com/rmoriz/zyxel-gs1900-cli/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A small, zero-dependency Python CLI for managing **Zyxel GS1900** smart switches
through their HTTPS web UI (`dispatcher.cgi`). It creates and renames VLANs,
inspects and changes port/LAG VLAN memberships, and saves the running
configuration.

The GS1900 SSH CLI exposes only a limited set of `show` commands on many
firmware versions, so configuration normally has to be done through the web UI.
This tool drives that web UI safely from scripts:

- **Dry-run by default** — mutating commands print a plan and send nothing
  unless `--apply` is given.
- **Read-back verification** — VLAN names and all 32 VLAN membership slots are
  read back and checked after every change.
- **Idempotent** — repeating a change is a no-op and sends no write request.
- **`.env` support** — connection settings can be loaded from a `.env` file
  (or `--env-file` / `ZYXEL_ENV_FILE`).
- **No external dependencies** — Python standard library only.

Tested against **Zyxel GS1900-24E**, firmware **V2.90(AAHK.4)**. Other GS1900
models with the same web UI/24-port + 8-LAG layout may work, but have not been
verified.

## Installation

Requires Python 3.15 (the current Python version; CI tests only this version).

Install with [pipx](https://pipx.pypa.io/) or [uv](https://docs.astral.sh/uv/):

```sh
pipx install git+https://github.com/rmoriz/zyxel-gs1900-cli.git
# or
uv tool install git+https://github.com/rmoriz/zyxel-gs1900-cli.git
```

Or use it directly from a checkout without installing:

```sh
git clone https://github.com/rmoriz/zyxel-gs1900-cli.git
cd zyxel-gs1900-cli
./zyxel-gs1900 --help
```

For a single-file installation:

```sh
install -m 0755 zyxel_gs1900.py ~/.local/bin/zyxel-gs1900
```

## Credentials and options

Connection options can be given before the subcommand or after it:

| Option | Environment / `.env` | Description |
| --- | --- | --- |
| `--host HOST` | `ZYXEL_HOST` | Switch IP/hostname (or full URL). Required unless `--base-url` is given. |
| `--base-url URL` | `ZYXEL_BASE_URL` | Full URL override, e.g. `https://192.0.2.10` (useful for tests/stubs). |
| `--user USER` | `ZYXEL_USER` | Web UI username (default: `admin`). |
| `--password-file PATH` | `ZYXEL_PASSWORD_FILE` | File containing the password; `-` reads stdin. |
| — | `ZYXEL_PASSWORD` | Password from the environment (used only if no file is given). |
| `--timeout SECONDS` | `ZYXEL_TIMEOUT` | HTTP timeout (default: `15`). |
| `--env-file PATH` | `ZYXEL_ENV_FILE` | Load a `.env` file explicitly (default: `.env` in the current directory). |
| `--no-env-file` | — | Do not load `.env` / `ZYXEL_ENV_FILE` automatically. |

Prefer a mode-`0600` password file or `.env` over shell history:

```sh
umask 077
printf '%s' 'switch-password' > ~/.switch.pw
chmod 600 ~/.switch.pw
```

### `.env` files

A `.env` file in the current directory is loaded automatically. Values already
present in the process environment take precedence over `.env`; command-line
options take precedence over both. Use `--env-file PATH` (or
`ZYXEL_ENV_FILE=PATH`) for a different location, or `--no-env-file` to disable
loading. See [`.env.example`](.env.example).

```dotenv
# .env (mode 0600, never commit)
# export prefix, comments and quoted values are supported
ZYXEL_HOST=192.0.2.10
ZYXEL_USER=admin
ZYXEL_PASSWORD_FILE=/home/me/.switch.pw
# ZYXEL_PASSWORD=switch-password
# ZYXEL_BASE_URL=https://192.0.2.10
# ZYXEL_TIMEOUT=15
```

Recognized keys: `ZYXEL_HOST`, `ZYXEL_BASE_URL`, `ZYXEL_USER`,
`ZYXEL_PASSWORD_FILE`, `ZYXEL_PASSWORD`, `ZYXEL_TIMEOUT`.

With a `.env` in place, commands become short:

```sh
zyxel-gs1900 vlans
zyxel-gs1900 port-config 5 --name TEST --disable --apply
```

Passwords and the derived login scramble are never printed or echoed.

## Commands

| Command | Writes | Description |
| --- | --- | --- |
| `vlans [--json]` | no | List VLANs (VID, name, type). |
| `ports [--json]` | no | List all ports with name, administrative state, link status, speed, duplex and flow control. |
| `vlan-members VID [--json]` | no | Show the 32 membership states of one VLAN: 24 physical ports and 8 LAGs. |
| `config-download [--type running\|startup\|backup] [--output PATH]` | no (exports a temp file on the switch) | Download a configuration file for backups (stdout by default). |
| `vlan-add VID --name NAME --apply` | yes | Add a VLAN and verify its exact name. |
| `vlan-rename VID --name NAME --apply` | yes | Rename an existing VLAN and verify the new name. |
| `vlan-delete VID --apply` | yes | Delete an existing VLAN (refuses default VLANs) and verify it is gone. |
| `vlan-set-members VID ... --apply` | yes | Merge VLAN membership changes and verify all 32 states. |
| `port-tag PORT VID --apply` | yes | Tag one VLAN on a single port/LAG while keeping its untagged VLAN/PVID and all other memberships untouched. |
| `port-config PORT [--name NAME] [--enable\|--disable] [--speed auto\|10m\|100m\|1000m] [--duplex auto\|full\|half] [--flow-control enable\|disable] --apply` | yes | Configure a physical port; only specified fields change and all fields are verified by readback. |
| `config-save [--backup] --apply` | yes | Persist running-config to startup-config; `--backup` also copies it to backup-config. |
| `selftest` | no | Run built-in offline checks (encoder, parsers, dry-run). |

Membership states are `0=Excluded`, `1=Forbidden`, `2=Tagged`,
`3=Untagged`. Interface lists accept comma-separated ports, ranges and LAGs:
`1,3-5,lag1,lag2-lag3` (physical port numbers are `1-24`, LAGs `lag1-lag8`).

### Examples

```sh
export ZYXEL_HOST=192.0.2.10
export ZYXEL_PASSWORD_FILE=~/.switch.pw

zyxel-gs1900 vlans
zyxel-gs1900 vlans --json
zyxel-gs1900 ports
zyxel-gs1900 ports --json
zyxel-gs1900 vlan-members 1001 --json

# Add a VLAN (dry-run first: drop --apply to see the plan)
zyxel-gs1900 vlan-add 2000 --name MUC-INTERNAL
zyxel-gs1900 vlan-add 2000 --name MUC-INTERNAL --apply

# Rename it
zyxel-gs1900 vlan-rename 2000 --name MUC-CORE --apply

# Delete a VLAN (destructive; dry-run unless --apply)
zyxel-gs1900 vlan-delete 3333 --apply

# Trunk ports 17, 19 and 21; forbid the VLAN on every other port/LAG
zyxel-gs1900 vlan-set-members 2000 \
  --tagged 17,19,21 --forbidden-rest --apply

# Tag VLAN 2000 on a single port that currently carries untagged traffic;
# its existing untagged VLAN/PVID and other memberships stay untouched
zyxel-gs1900 port-tag 5 2000 --apply

# Configure a physical port (only the fields passed are changed)
zyxel-gs1900 port-config 5 --name TEST --disable --speed 100m --duplex full --flow-control enable --apply
zyxel-gs1900 port-config 5 --enable --apply

# Persist running-config to startup-config
zyxel-gs1900 config-save --apply

# Persist running-config to startup-config and backup-config
zyxel-gs1900 config-save --backup --apply

# Download configurations for external backups
zyxel-gs1900 config-download --type running --output running.cfg
zyxel-gs1900 config-download --type startup --output startup.cfg
zyxel-gs1900 config-download --type backup --output backup.cfg
zyxel-gs1900 config-download --type startup > startup.cfg
```

Typical `vlan-members` output:

```text
VLAN 2000 memberships (0=Excluded, 1=Forbidden, 2=Tagged, 3=Untagged)
port1   Forbidden   1
port2   Forbidden   1
...
port17  Tagged      2
...
lag8    Forbidden   1
```

## Safety model

- Mutating commands (`vlan-add`, `vlan-rename`, `vlan-delete`,
  `vlan-set-members`, `port-tag`, `port-config`, `config-save`) are **dry runs
  unless `--apply` is passed**. Dry runs are fully offline: they send no HTTP
  requests and need no password.
- `vlan-add` first checks that the VLAN ID is unused.
- `vlan-delete` refuses VLAN 1 and any VLAN of type `Default`, deletes the VLAN
  only with `--apply`, and verifies it is absent from a fresh VLAN table read.
  Deleting a VLAN is destructive and cannot be undone by this tool.
- `port-tag` is a convenience wrapper around `vlan-set-members` for a single
  port/LAG and one VLAN. It requires the VLAN to exist, sets only that
  interface's membership slot to `Tagged(2)`, keeps all other memberships and
  the port's untagged VLAN/PVID unchanged, and verifies the readback.
- `port-config` opens the port edit form for one physical port (`cmd=769`),
  merges only the passed changes (name, enable/disable, speed, duplex, flow
  control), writes `cmd=770`, reopens the form and verifies every field. Empty
  `--name ''` clears the port name.
- `vlan-set-members` reads the current 32 memberships, merges only the
  requested changes, writes the complete form back, then reads the page again
  and fails if any slot differs from the requested state.
- `vlan-rename` and `vlan-add` read the VLAN table back and fail if the final
  name does not match exactly.
- If nothing would change, no write request is sent.
- `config-save` saves running-config to startup-config; `--backup` additionally
  copies running-config to the switch's backup configuration (File Management
  `cmd=5899`, source running, destination backup).
- `config-download` asks the switch to export a configuration via the HTTP
  backup form and downloads the resulting temporary `/tmp/*.cfg` file. It does
  not change the switch configuration. Without `--output` the exact bytes go
  to stdout.
- The tool deliberately does **not** change PVIDs or modify port accept-frame
  settings.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success (including dry-run plans). |
| `1` | Operational error (connection, login, verification mismatch, etc.). |
| `2` | Invalid command-line usage. |
| `130` | Interrupted. |

## Protocol notes

The GS1900 web UI has a few quirks that this tool handles:

- **Login password scramble** — the web UI does not submit the password
  directly. It builds a 321-character string with reversed password characters
  at every fifth position and two length digits at fixed positions, padded with
  random alphanumeric characters. The tool reproduces this and authenticates
  via the `authId` / `login_chk` handshake.
- **Form tokens** — each configuration form carries a hidden `XSSID` token
  which is sent back with the POST.
- **VLAN add appends the VID** — the add endpoint (`cmd=1285`) treats the name
  as a prefix and appends the VLAN ID (for example `MUC-INTERNAL2000`). The
  tool immediately renames the VLAN to the exact requested name and verifies
  it.
- **Membership form** — the VLAN port page (`cmd=1293`) contains all 32
  membership slots (0-23 = ports 1-24, 24-31 = LAG1-LAG8) plus `vlanMode_N`
  hidden fields. The tool preserves them and only changes what was requested.
- **Config save is a GET** — persistence uses the top-bar Save action via
  `GET dispatcher.cgi?cmd=6` (a side-effecting GET with no `XSSID`). Success is
  the switch's confirmation page; startup-config cannot be read back through
  that endpoint.
- **Backup config copy** — `config-save --backup` uses File Management
  (`GET cmd=5898` for the `XSSID`, `POST cmd=5899` with `srcFile=1` running and
  `dstFile=3` backup).
- **Config download** — the HTTP backup form (`GET cmd=5901` for `XSSID`,
  `POST cmd=5902` with `upmethod=1` and `type` 1/2/3) returns a small HTML/JS
  page pointing at `/tmp/running-config.cfg`, `/tmp/startup-config.cfg` or
  `/tmp/backup-config.cfg`. The tool follows that link with the same session
  and writes the bytes unchanged.
- **TLS** — the switch uses a self-signed certificate, so certificate
  verification is disabled. Use the tool only on a trusted management network;
  see [SECURITY.md](SECURITY.md).

## Development

```sh
make check        # lint/format + unit tests + fake-switch integration tests + selftest
make lint         # ruff check and ruff format --check
make test         # python3 -m unittest discover -s tests -v
make build        # python3 -m build (if build is installed)
```

Install the development tool with `python -m pip install -e ".[dev]"` (or run
`make lint RUFF="uvx ruff"` without installing it). Ruff is configured in
`pyproject.toml`; it lints and format-checks the Python sources and tests, and
CI runs both checks alongside the Python 3.15 test jobs.

The integration tests start an in-memory fake GS1900 web UI on `127.0.0.1` and
exercise login, VLAN read/add/rename, membership read-modify-write and
configuration save end to end. They never touch a real switch.

## Releasing

The version lives in `zyxel_gs1900.py` (`__version__`) and is read dynamically
by `pyproject.toml`. Update `CHANGELOG.md`, commit, then push a tag:

```sh
git tag -a v1.0.0 -m "v1.0.0"
git push origin v1.0.0
```

The release workflow verifies the tests and creates a GitHub release with
generated notes.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with or endorsed by Zyxel.
