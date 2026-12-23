# Security Policy

## Supported Versions

Only the latest 1.x release is supported with security fixes.

## Reporting a Vulnerability

Please use GitHub's private vulnerability reporting
("Security" → "Report a vulnerability") on
https://github.com/rmoriz/zyxel-gs1900-cli, or email roland@moriz.de.

Do not open a public issue for credentials leaks, authentication bypasses or
other exploitable findings.

## Operational Security Notes

- This tool talks to the switch's HTTPS web UI. In line with the switch's
  built-in self-signed certificate, TLS certificate verification is disabled.
  Run it only on a trusted management network.
- Prefer `--password-file`, `ZYXEL_PASSWORD_FILE` or `.env` (mode `0600`,
  gitignored). `.env` is loaded from the current directory by default, so do
  not put secrets in a shared directory.
- Passwords and derived login blobs are never printed by the tool.
- Restrict management access to the switch (VLAN/firewall/ACL) and do not
  expose the web UI to the internet.
- Mutating commands are dry-run by default and require `--apply`; they verify
  critical state by reading it back from the switch. `vlan-delete` is
  destructive, refuses default VLANs, and verifies removal.
- The tool does not change PVIDs or port accept-frame settings.
