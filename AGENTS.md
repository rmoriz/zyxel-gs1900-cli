# AGENTS.md

Guidance for AI coding agents working on `zyxel-gs1900-cli`.

## Project overview

`zyxel-gs1900-cli` is a zero-dependency Python CLI for managing Zyxel GS1900
switches through their HTTPS web UI (`dispatcher.cgi`). It manages VLANs,
port/LAG VLAN memberships, physical port settings, and configuration
save/download/backup.

- Tested target: **Zyxel GS1900-24E**, firmware **V2.90(AAHK.4)** (24 physical
  ports + 8 LAG membership slots).
- Supported Python: **3.15** (CI and tests run only this version).
- No third-party runtime dependencies; standard library only.
- Single implementation file: `zyxel_gs1900.py`.
- `zyxel-gs1900` is a thin launcher for running directly from a checkout.
- Public repository: https://github.com/rmoriz/zyxel-gs1900-cli

## Common commands

```sh
make test          # python3 -m unittest discover -s tests -v
make lint          # ruff check + ruff format --check
make check         # lint + tests + built-in selftest
make check RUFF="uvx ruff"  # without installing ruff
python3 zyxel_gs1900.py selftest
python3 zyxel_gs1900.py --help
python3 zyxel_gs1900.py --version
make build         # python3 -m build (when build is installed)
```

Install/test packaging in a temporary venv if changing `pyproject.toml`:

```sh
python3 -m pip wheel --no-deps -w /tmp/zyxel-wheel .
python3 -m venv /tmp/zyxel-venv
/tmp/zyxel-venv/bin/pip install /tmp/zyxel-wheel/*.whl
/tmp/zyxel-venv/bin/zyxel-gs1900 --version
```

## Layout

| Path | Purpose |
| --- | --- |
| `zyxel_gs1900.py` | All CLI, protocol, parsing, mutation and selftest logic |
| `zyxel-gs1900` | Checkout launcher importing `zyxel_gs1900.main` |
| `tests/test_zyxel_gs1900.py` | Unit tests and fake-GS1900 HTTP integration tests |
| `pyproject.toml` | Packaging metadata; version is dynamic from `__version__` |
| `README.md` | User documentation, command reference, protocol notes |
| `SECURITY.md` | Vulnerability reporting and operational security notes |
| `CHANGELOG.md` | Keep a Changelog entries |
| `.env.example` | Template for `.env`; real `.env` is gitignored |
| `.github/workflows/` | Python 3.15 CI and tag-based GitHub release |

## Non-negotiable safety invariants

Keep these behavior guarantees when editing:

1. **Dry-run is default** for all mutating commands (`vlan-add`, `vlan-rename`,
   `vlan-delete`, `vlan-set-members`, `port-tag`, `port-config`,
   `config-save`). Without `--apply`, send **no HTTP requests** and require
   **no password**.
2. **Never print secrets** — passwords, login scrambles, or full configs with
   credentials in logs. Never commit `.env` or password files.
3. **Read back and verify** every mutation:
   - VLAN add/rename/delete: re-read VLAN table and compare.
   - Membership/port-tag/port-config: re-read form state and compare all
     affected slots/fields; fail on mismatch.
   - `port-config` and `vlan-set-members` must preserve unspecified fields
     (read-modify-write merge).
4. **Idempotent writes** — if the requested state already matches, print
   `unchanged; nothing sent` and do not POST.
5. **Destructive actions** — `vlan-delete` requires `--apply`, refuses VLAN 1 /
   `Default` VLANs, and verifies removal. Do not add unguarded destructive
   operations.
6. Do not change PVIDs or port accept-frame settings implicitly.

## Environment and `.env`

Connection settings can come from CLI flags, process environment, or `.env`:

- Recognized keys: `ZYXEL_HOST`, `ZYXEL_BASE_URL`, `ZYXEL_USER`,
  `ZYXEL_PASSWORD_FILE`, `ZYXEL_PASSWORD`, `ZYXEL_TIMEOUT`.
- Precedence: **CLI flags > process environment > `.env`**.
- Default discovery: `.env` in current working directory; overrides:
  `--env-file PATH`, env `ZYXEL_ENV_FILE`; disable with `--no-env-file`.
- `.env` is gitignored; only `.env.example` is tracked. Keep credentials out of
  tests, docs, and git history.
- `load_env_file()` uses `os.environ.setdefault`, which implements the
  process-environment-wins precedence.

## Protocol notes (GS1900 web UI)

- Base path `/cgi-bin/dispatcher.cgi`, self-signed HTTPS (verification
  disabled by design).
- Login: password scramble (`encode_password`) + `authId`/`login_chk`; expect
  occasional transient `Not Auth` on rapid reconnects.
- Forms require hidden per-page `XSSID` token via POST.
- Key endpoints:
  - VLAN list `cmd=1283`; add form `1284` / add `1285` (appends VID to name,
    then rename to exact name); rename `1286`/`1287`; delete
    `cmd=1289&_del=VID`.
  - Membership `cmd=1293&vid=VID` / apply `cmd=1294` (32 slots: 0-23 =
    port1-24, 24-31 = lag1-lag8; `0 Excluded`, `1 Forbidden`, `2 Tagged`,
    `3 Untagged`).
  - Ports list `cmd=768`; edit form `POST cmd=769` with `port=N`; apply
    `POST cmd=770` (fields `descp`, `state`, `speed`, `duplex`, `fc`).
  - Config save: `GET cmd=6` (running → startup); copy
    `GET cmd=5898` token + `POST cmd=5899` (`srcFile=1`, `dstFile=3` for
    backup); download form `cmd=5901` + `POST cmd=5902` (`upmethod=1`,
    `type` 1/2/3), follow returned `/tmp/*.cfg` link.
- `config-save` does not independently read startup-config through the API;
  `config-download` can fetch running/startup/backup for verification.

## Adding or changing a command

When adding a command or option:

1. Follow existing parser/help structure in `build_parser()` and add a
   dry-run plan when mutating; use `add_apply_flags`.
2. Parse and validate inputs; reuse `parse_port_specs`, `vlan_id_arg`,
   `port_number_arg`, `validate_name`, etc.
3. Wrap errors in `ToolError` so `main()` prints `zyxel-gs1900: <error>` and
   returns 1.
4. Add the dry-run case to `run_selftest()` (`dry_runs`) if applicable.
5. Extend `FakeSwitchServer` in `tests/test_zyxel_gs1900.py` with minimal
   endpoints/layout and add both success and error tests.
6. Update `README.md` (commands/examples/safety/protocol), `CHANGELOG.md`, and
   `SECURITY.md` if security-relevant.
7. Bump `__version__` in `zyxel_gs1900.py` (the package version comes from it).
8. Run `make check` and, if packaging changed, build/install the wheel in a
   temporary venv.
9. Commit and push to GitHub (`main`); never force-push or rewrite released
   tags.

## Testing rules

- Default test runs must be fully offline. Tests use an in-process
  `FakeSwitchServer` on `127.0.0.1`; do not call a real switch in the test suite.
- Live-switch testing is only allowed when the user explicitly asks/approves:
  - Prefer an unused port (e.g. port 5 in the lab setup) and restore its
    original state afterwards.
  - Never save test changes to startup/backup config unless asked; delete test
    VLANs afterwards if appropriate.
  - Never paste passwords or config secrets into chat/output; use
    `--password-file` / env / `.env`.
- CI runs on Ubuntu with Python **3.15** only (`ci.yml` has no version matrix);
  keep it that way unless asked.
- Ruff lint/format checks are configured in `pyproject.toml` and run in CI;
  `UP031` is ignored because the codebase intentionally uses `%` formatting.
  Run `make check RUFF="uvx ruff"` if `ruff` is not installed globally.

## Style

- Standard library only; avoid adding dependencies.
- Keep the single-file design unless there is a strong reason to split; if
  modules are added, update `pyproject.toml`.
- Match existing code style (`%` formatting, explicit error messages, no f-string
  requirement) and keep CLI help/epilog examples generic (use `192.0.2.10`, not
  private lab IPs).
- Keep the CLI text in English; conversation with the maintainer may be German.
