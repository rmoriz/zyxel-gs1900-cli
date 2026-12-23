"""Offline and fake-switch integration tests for zyxel_gs1900."""

import argparse
import html
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import zyxel_gs1900 as zg  # noqa: E402

SCRIPT = os.path.join(ROOT, "zyxel_gs1900.py")


def decode_password(blob, length):
    """Inverse of the GS1900 login scramble for a known password length."""
    chars = [blob[pos - 1] for pos in range(5, 5 * length + 1, 5)]
    return "".join(chars)[::-1]


def vlan_table_html(vlans):
    rows = []
    for vid, info in sorted(vlans.items()):
        rows.append(
            "<tr><td class=\"font-4\" ><div align=center>\n%d\n</div></td>"
            "<td class=\"font-4\" ><div align=center>\n%s\n</div></td>"
            "<td class=\"font-4\" ><div align=center>\n%s\n</div></td></tr>"
            % (vid, info["name"], info["type"])
        )
    return "<table>%s</table>" % "".join(rows)


def membership_html(vid, membership):
    parts = [
        '<html><body><form method="post" action="/cgi-bin/dispatcher.cgi">',
        '<input type="hidden" name="XSSID" value="TOKEN-MEMBERS">',
        '<select id="vid" name="vid"><option value="%d" selected>%d</option></select>'
        % (vid, vid),
    ]
    for idx in range(32):
        parts.append(
            '<input type="hidden" id="vlanMode_%d" name="vlanMode_%d" value="0">'
            % (idx, idx)
        )
        for val in range(4):
            checked = " checked" if membership[idx] == val else ""
            parts.append(
                '<input type="radio" name="membership_%d" id="membership_%d_%d" '
                'value="%d"%s>' % (idx, idx, val, val, checked)
            )
    parts.append('<input type="hidden" name="cmd" value="1294">')
    parts.append('<input name="sysSubmit" value="Apply" type="submit">')
    parts.append("</form></body></html>")
    return "".join(parts)


STATE_UI = {1: "Enable", 0: "Disable"}
SPEED_UI = {0: "Auto", 1: "10M", 2: "100M", 3: "1000M"}
DUPLEX_UI = {0: "Auto", 1: "Full", 2: "Half"}


def ports_table_html(ports):
    rows = []
    for num, port in sorted(ports.items()):
        cells = [
            '<td class="font-4" width="35"><div align=center>'
            '<input type="checkbox" name="port" value="%d"></div></td>' % num,
            '<td class="font-4" ><div align=center>\n%d\n</div></td>' % num,
            '<td class="font-4" ><div align=center>\n%s\n</div></td>'
            % html.escape(port["name"]),
            '<td class="font-4" ><div align=center>\n%s\n</div></td>'
            % STATE_UI[port["state"]],
            '<td class="font-4" ><div align=center>\n%s\n</div></td>'
            % port.get("link", "Down"),
            '<td class="font-4" ><div align=center>\n%s\n</div></td>'
            % SPEED_UI[port["speed"]],
            '<td class="font-4" ><div align=center>\n%s\n</div></td>'
            % DUPLEX_UI[port["duplex"]],
            '<td class="font-4" ><div align=center>\n%s\n</div></td>'
            % STATE_UI[port["fc"]],
        ]
        rows.append("<tr>%s</tr>" % "".join(cells))
    return (
        '<form><input type="hidden" name="XSSID" value="TOKEN-PORTLIST">'
        '<input type="hidden" name="cmd" value="769"><table>%s</table></form>'
        % "".join(rows)
    )


def port_edit_html(port, data):
    parts = [
        '<form><input type="hidden" name="XSSID" value="TOKEN-PORTEDIT">',
        '<input type="hidden" name="portlist" value="%d">' % port,
        '<input type="text" name="descp" value="%s">' % html.escape(data["name"]),
    ]
    for name, values in (
        ("state", (1, 0)),
        ("speed", (0, 1, 2, 3)),
        ("duplex", (0, 1, 2)),
        ("fc", (1, 0)),
    ):
        for val in values:
            checked = " checked" if data[name] == val else ""
            parts.append(
                '<input type="radio" name="%s" value="%d"%s>' % (name, val, checked)
            )
    parts.append('<input type="hidden" name="cmd" value="770"></form>')
    return "".join(parts)


class FakeSwitchServer:
    """Minimal in-memory GS1900 web UI for end-to-end tests."""

    def __init__(self, password="s3cret-switch"):
        self.password = password
        self.vlans = {
            1: {"name": "default", "type": "Default"},
            1001: {"name": "HOSTEX1001", "type": "Static"},
        }
        self.membership = {
            1: [3] + [1] * 31,
            1001: [1] * 32,
        }
        self.saved = 0
        self.copies = []
        self.configs = {
            "running": b"! System Description: Fake Switch (running)\nvlan 2000\n name \"MUC-INTERNAL\"\n",
            "startup": b"! System Description: Fake Switch (startup)\nvlan 2000\n name \"MUC-INTERNAL\"\n",
            "backup": b"! System Description: Fake Switch (backup)\nvlan 2000\n name \"MUC-INTERNAL\"\n",
        }
        self.tmpfiles = {}
        self.requests = []
        self.lock = threading.Lock()
        self.ports = {
            num: {"name": "Rambo" if num == 5 else "", "state": 1, "speed": 0, "duplex": 0, "fc": 0, "link": "Down"}
            for num in range(1, 25)
        }
        self.port_writes = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return "http://127.0.0.1:%d" % self.port

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, status, body, content_type="text/html; charset=utf-8"):
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                if parsed.path.startswith("/tmp/"):
                    with fake.lock:
                        fake.requests.append(("GET", parsed.path, {}))
                        body = fake.tmpfiles.get(parsed.path)
                    if body is None:
                        self._send(404, "not found")
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    return
                if parsed.path != zg.OPENER_PATH:
                    self._send(404, "not found")
                    return
                cmd = query.get("cmd", [""])[0]
                with fake.lock:
                    fake.requests.append(("GET", cmd, query))
                if cmd == "0":
                    self._send(200, "<html>login</html>")
                elif cmd == "1":
                    self._send(200, "<html>home</html>")
                elif cmd == "768":
                    self._send(200, ports_table_html(fake.ports))
                elif cmd == "1283":
                    self._send(200, vlan_table_html(fake.vlans))
                elif cmd == "1284":
                    self._send(
                        200,
                        '<form><input type="hidden" name="XSSID" value="TOKEN-ADD">'
                        '<input type="hidden" name="cmd" value="1285"></form>',
                    )
                elif cmd == "1286":
                    vid = int(query.get("_edit", ["0"])[0])
                    self._send(
                        200,
                        '<form><input type="hidden" name="XSSID" value="TOKEN-RENAME">'
                        '<input name="vidValue" value="%d">'
                        '<input name="editName" value="%s">'
                        '<input type="hidden" name="cmd" value="1287"></form>'
                        % (vid, fake.vlans.get(vid, {}).get("name", "")),
                    )
                elif cmd == "1289":
                    vid = int(query.get("_del", ["0"])[0])
                    if vid in fake.vlans:
                        fake.vlans.pop(vid, None)
                        fake.membership.pop(vid, None)
                        self._send(200, "<html>ok</html>")
                    else:
                        self._send(200, "<html>not found</html>")
                elif cmd == "1293":
                    vid = int(query.get("vid", ["1"])[0])
                    if vid not in fake.membership:
                        self._send(404, "unknown vlan")
                        return
                    self._send(200, membership_html(vid, fake.membership[vid]))
                elif cmd == "6":
                    fake.saved += 1
                    self._send(200, "<html>Configuration saved!</html>")
                elif cmd == "5898":
                    self._send(
                        200,
                        '<form><input type="hidden" name="XSSID" value="TOKEN-COPY">'
                        '<input type="radio" name="srcFile" value="1" checked>'
                        '<input type="radio" name="dstFile" value="2" checked>'
                        '<input type="hidden" name="cmd" value="5899"></form>',
                    )
                elif cmd == "5901":
                    self._send(
                        200,
                        '<form><input type="hidden" name="XSSID" value="TOKEN-DOWNLOAD">'
                        '<input type="hidden" name="cmd" value="5902"></form>',
                    )
                else:
                    self._send(404, "unknown cmd")

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != zg.OPENER_PATH:
                    self._send(404, "not found")
                    return
                length = int(self.headers.get("Content-Length", "0"))
                form = urllib.parse.parse_qs(
                    self.rfile.read(length).decode("utf-8"), keep_blank_values=True
                )
                flat = {k: v[0] for k, v in form.items()}
                with fake.lock:
                    fake.requests.append(("POST", flat.get("cmd", flat.get("login", "")), flat))
                if "login" in flat:
                    ok = (
                        flat.get("username") == "admin"
                        and decode_password(flat.get("password", ""), len(fake.password))
                        == fake.password
                    )
                    self._send(200, "AUTH-1" if ok else "FAIL")
                    return
                if "login_chk" in flat:
                    self._send(200, "OK" if flat.get("authId") == "AUTH-1" else "FAIL")
                    return
                cmd = flat.get("cmd", "")
                if cmd == "769":
                    port = int(flat["port"])
                    self._send(200, port_edit_html(port, fake.ports[port]))
                elif cmd == "770":
                    port = int(flat["portlist"])
                    new = {
                        "name": flat.get("descp", ""),
                        "state": int(flat["state"]),
                        "speed": int(flat["speed"]),
                        "duplex": int(flat["duplex"]),
                        "fc": int(flat["fc"]),
                        "link": fake.ports[port].get("link", "Down"),
                    }
                    fake.ports[port] = new
                    fake.port_writes.append((port, new))
                    self._send(200, "<html>ok</html>")
                elif cmd == "1285":
                    vid = int(flat["vlanlist"])
                    if vid in fake.vlans:
                        self._send(200, "<html>exists</html>")
                        return
                    # Mimic the real switch: appends VID to the supplied prefix.
                    fake.vlans[vid] = {
                        "name": "%s%d" % (flat.get("name", ""), vid),
                        "type": "Static",
                    }
                    fake.membership[vid] = [0] * 32
                    self._send(200, "<html>ok</html>")
                elif cmd == "1287":
                    vid = int(flat["vidValue"])
                    fake.vlans[vid]["name"] = flat["editName"]
                    self._send(200, "<html>ok</html>")
                elif cmd == "1294":
                    vid = int(flat["vid"])
                    fake.membership[vid] = [
                        int(flat["membership_%d" % idx]) for idx in range(32)
                    ]
                    self._send(200, "<html>ok</html>")
                elif cmd == "5899":
                    fake.copies.append((int(flat["srcFile"]), int(flat["dstFile"])))
                    self._send(200, "<html>File Management</html>")
                elif cmd == "5902":
                    typ = int(flat["type"])
                    name = {1: "running", 2: "startup", 3: "backup"}[typ]
                    path = "/tmp/%s-config.cfg" % name
                    fake.tmpfiles[path] = fake.configs[name]
                    self._send(
                        200,
                        "<html><script>function redir2file(){ "
                        "top.window.location.href = \"%s\"; "
                        "window.location.replace('/cgi-bin/dispatcher.cgi?cmd=5901') "
                        "}</script></html>" % path,
                    )
                else:
                    self._send(404, "unknown post")

        return Handler


def run_cli(args, env=None, timeout=20, cwd=None):
    full_env = dict(os.environ)
    for key in (
        "ZYXEL_PASSWORD",
        "ZYXEL_PASSWORD_FILE",
        "ZYXEL_HOST",
        "ZYXEL_BASE_URL",
        "ZYXEL_USER",
        "ZYXEL_TIMEOUT",
        "ZYXEL_ENV_FILE",
    ):
        full_env.pop(key, None)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, SCRIPT] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=full_env,
        cwd=cwd,
    )


class UnitTests(unittest.TestCase):
    def test_encode_password_roundtrip(self):
        for pw in ("a", "12345678", "correcthorsebattery", "x" * 32):
            blob = zg.encode_password(pw)
            self.assertEqual(len(blob), 321 - len(pw))
            self.assertTrue(blob.isalnum())
            self.assertEqual(decode_password(blob, len(pw)), pw)
            self.assertTrue(blob[122].isdigit())
            self.assertTrue(blob[288].isdigit())

    def test_parse_port_specs(self):
        self.assertEqual(
            zg.parse_port_specs(["1,3-5,lag1,lag2-lag3"]),
            {0, 2, 3, 4, 24, 25, 26},
        )
        self.assertEqual(zg.parse_port_specs(["port1-port3"]), {0, 1, 2})
        self.assertEqual(zg.parse_port_specs(["l1"]), {24})
        self.assertEqual(zg.parse_port_specs([""]), set())
        for bad in (["25"], ["lag9"], ["1-lag2"], ["5-3"], ["nope"]):
            with self.assertRaises(zg.ToolError, msg=bad):
                zg.parse_port_specs(bad)

    def test_vlan_id_argument(self):
        self.assertEqual(zg.vlan_id_arg("1"), 1)
        self.assertEqual(zg.vlan_id_arg("4094"), 4094)
        for bad in ("0", "4095", "-1", "abc"):
            with self.assertRaises(argparse.ArgumentTypeError):
                zg.vlan_id_arg(bad)

    def test_validate_name(self):
        self.assertEqual(zg.validate_name("MUC-INTERNAL"), "MUC-INTERNAL")
        for bad in ("", "x" * 33, "bad\nname", "bad\x00name"):
            with self.assertRaises(zg.ToolError, msg=repr(bad)):
                zg.validate_name(bad)

    def test_port_number_arg_and_port_name(self):
        self.assertEqual(zg.port_number_arg("5"), 5)
        self.assertEqual(zg.port_number_arg("port24"), 24)
        for bad in ("0", "25", "abc", "lag1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                zg.port_number_arg(bad)
        self.assertEqual(zg.validate_port_name(""), "")
        self.assertEqual(zg.validate_port_name("x" * 32), "x" * 32)
        for bad in ("x" * 33, "bad\nname", "bad\x00name"):
            with self.assertRaises(zg.ToolError, msg=repr(bad)):
                zg.validate_port_name(bad)

    def test_parse_ports_and_edit_pages(self):
        rows = zg.parse_ports_page(
            ports_table_html(
                {5: {"name": "Rambo", "state": 1, "speed": 0, "duplex": 0, "fc": 0}}
            )
        )
        self.assertEqual(
            rows,
            [
                {
                    "port": 5,
                    "name": "Rambo",
                    "state": "Enable",
                    "link": "Down",
                    "speed": "Auto",
                    "duplex": "Auto",
                    "flow_control": "Disable",
                }
            ],
        )
        edit = zg.parse_port_edit_page(
            port_edit_html(
                5,
                {"name": "Rambo", "state": 1, "speed": 2, "duplex": 1, "fc": 1},
            )
        )
        self.assertEqual(edit["port"], 5)
        self.assertEqual(edit["token"], "TOKEN-PORTEDIT")
        self.assertEqual(edit["name"], "Rambo")
        self.assertEqual(
            (edit["state"], edit["speed"], edit["duplex"], edit["fc"]), (1, 2, 1, 1)
        )

    def test_parse_vlans(self):
        page = vlan_table_html(
            {20: {"name": "IOT", "type": "Static"}, 1001: {"name": "HOSTEX1001", "type": "Static"}}
        )
        self.assertEqual(
            zg.parse_vlans(page),
            [
                {"vid": 20, "name": "IOT", "type": "Static"},
                {"vid": 1001, "name": "HOSTEX1001", "type": "Static"},
            ],
        )

    def test_parse_membership_page(self):
        membership = [(idx % 4) for idx in range(32)]
        token, current, modes = zg.parse_membership_page(membership_html(20, membership))
        self.assertEqual(token, "TOKEN-MEMBERS")
        self.assertEqual(current, dict(enumerate(membership)))
        self.assertEqual(modes, {idx: "0" for idx in range(32)})

    def test_parse_membership_rejects_incomplete_page(self):
        with self.assertRaises(zg.ToolError):
            zg.parse_membership_page(
                '<input name="XSSID" value="T"><input type="radio" name="membership_0" value="1" checked>'
            )

    def test_version_and_help(self):
        proc = run_cli(["--version"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "zyxel-gs1900 1.0.0")
        proc = run_cli(["--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage:", proc.stdout.lower())
        self.assertIn("config-save", proc.stdout)

    def test_dry_run_is_offline_without_credentials(self):
        cases = [
            ["vlan-add", "20", "--name", "IOT"],
            ["vlan-rename", "20", "--name", "NEW"],
            ["vlan-delete", "3333"],
            ["vlan-set-members", "20", "--tagged", "1-2", "--forbidden-rest"],
            ["port-tag", "5", "2000"],
            ["port-config", "5", "--name", "TEST", "--disable"],
            ["config-save"],
            ["config-save", "--backup"],
        ]
        for case in cases:
            proc = run_cli(["--base-url", "http://127.0.0.1:9"] + case)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("dry-run", proc.stdout.lower(), case)

    def test_parse_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "test.env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "# comment\n\n"
                    'export ZYXEL_HOST="192.0.2.10"\n'
                    "ZYXEL_PASSWORD='p a s s # not a comment'\n"
                    "ZYXEL_USER=admin # inline comment\n"
                    "ZYXEL_TIMEOUT=30\n"
                    "ZYXEL_PASSWORD_FILE=/tmp/pw\n"
                )
            values = zg.parse_env_file(path)
            self.assertEqual(
                values,
                {
                    "ZYXEL_HOST": "192.0.2.10",
                    "ZYXEL_PASSWORD": "p a s s # not a comment",
                    "ZYXEL_USER": "admin",
                    "ZYXEL_TIMEOUT": "30",
                    "ZYXEL_PASSWORD_FILE": "/tmp/pw",
                },
            )
            bad = os.path.join(tmp, "bad.env")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("not a valid line\n")
            with self.assertRaises(zg.ToolError):
                zg.parse_env_file(bad)

    def test_missing_host_and_password_errors(self):
        proc = run_cli(["vlans"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no switch host", proc.stderr)
        proc = run_cli(["--host", "127.0.0.1", "vlans"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no password", proc.stderr)

    def test_env_password_and_host_work_for_errors(self):
        proc = run_cli(
            ["vlans"],
            env={"ZYXEL_HOST": "127.0.0.1:9", "ZYXEL_PASSWORD": "x"},
            timeout=30,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("cannot reach", proc.stderr)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSwitchServer()
        self.fake.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.pwfile = os.path.join(self.tmp.name, "switch.pw")
        with open(self.pwfile, "w", encoding="utf-8") as fh:
            fh.write(self.fake.password + "\n")
        self.common = [
            "--base-url",
            self.fake.base_url,
            "--password-file",
            self.pwfile,
        ]

    def tearDown(self):
        self.fake.stop()
        self.tmp.cleanup()

    def run_ok(self, args):
        proc = run_cli(self.common + args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_vlans_text_and_json(self):
        proc = self.run_ok(["vlans"])
        self.assertIn("1001\tHOSTEX1001\tStatic", proc.stdout)
        proc = self.run_ok(["vlans", "--json"])
        rows = json.loads(proc.stdout)
        self.assertIn({"vid": 1001, "name": "HOSTEX1001", "type": "Static"}, rows)

    def test_vlan_add_renames_to_exact_name_and_verifies(self):
        proc = self.run_ok(["vlan-add", "2000", "--name", "MUC-INTERNAL", "--apply"])
        self.assertIn("renamed to exact name", proc.stdout)
        self.assertEqual(self.fake.vlans[2000]["name"], "MUC-INTERNAL")
        self.assertEqual(self.fake.membership[2000], [0] * 32)

        proc = run_cli(self.common + ["vlan-add", "2000", "--name", "OTHER", "--apply"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("already exists", proc.stderr)
        self.assertEqual(self.fake.vlans[2000]["name"], "MUC-INTERNAL")

    def test_vlan_rename(self):
        self.fake.vlans[2000] = {"name": "MUC-INTERNAL2000", "type": "Static"}
        self.fake.membership[2000] = [0] * 32
        proc = self.run_ok(["vlan-rename", "2000", "--name", "MUC-INTERNAL", "--apply"])
        self.assertIn("renamed VLAN 2000", proc.stdout)
        self.assertEqual(self.fake.vlans[2000]["name"], "MUC-INTERNAL")

        proc = self.run_ok(["vlan-rename", "2000", "--name", "MUC-INTERNAL", "--apply"])
        self.assertIn("nothing sent", proc.stdout)

    def test_vlan_set_members_and_idempotency(self):
        self.fake.vlans[2000] = {"name": "MUC-INTERNAL", "type": "Static"}
        self.fake.membership[2000] = [0] * 32
        proc = self.run_ok(
            [
                "vlan-set-members",
                "2000",
                "--tagged",
                "17,19,21",
                "--forbidden-rest",
                "--apply",
            ]
        )
        self.assertIn("updated and verified", proc.stdout)
        expected = [1] * 32
        for port in (17, 19, 21):
            expected[port - 1] = 2
        self.assertEqual(self.fake.membership[2000], expected)

        writes_before = sum(
            1 for req in self.fake.requests if req[0] == "POST" and req[1] == "1294"
        )
        proc = self.run_ok(
            [
                "vlan-set-members",
                "2000",
                "--tagged",
                "17,19,21",
                "--forbidden-rest",
                "--apply",
            ]
        )
        self.assertIn("unchanged; nothing sent", proc.stdout)
        writes_after = sum(
            1 for req in self.fake.requests if req[0] == "POST" and req[1] == "1294"
        )
        self.assertEqual(writes_after, writes_before)

    def test_vlan_members_json(self):
        self.fake.vlans[2000] = {"name": "MUC-INTERNAL", "type": "Static"}
        self.fake.membership[2000] = [1] * 32
        self.fake.membership[2000][16] = 2
        proc = self.run_ok(["vlan-members", "2000", "--json"])
        data = json.loads(proc.stdout)
        self.assertEqual(data["vid"], 2000)
        self.assertEqual(len(data["interfaces"]), 32)
        self.assertEqual(data["interfaces"][16]["name"], "port17")
        self.assertEqual(data["interfaces"][16]["state"], "Tagged")

    def test_vlan_delete(self):
        self.fake.vlans[3333] = {"name": "TEST3333", "type": "Static"}
        self.fake.membership[3333] = [0] * 32
        proc = self.run_ok(["vlan-delete", "3333", "--apply"])
        self.assertIn("deleted VLAN 3333 (name 'TEST3333')", proc.stdout)
        self.assertNotIn(3333, self.fake.vlans)
        self.assertNotIn(3333, self.fake.membership)

        proc = run_cli(self.common + ["vlan-delete", "3333", "--apply"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not exist", proc.stderr)

        proc = run_cli(self.common + ["vlan-delete", "1", "--apply"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("default VLAN 1", proc.stderr)
        self.assertIn(1, self.fake.vlans)

    def test_port_tag_single_port_keeps_other_memberships(self):
        self.fake.vlans[2000] = {"name": "MUC-INTERNAL", "type": "Static"}
        self.fake.membership[2000] = [1] * 32
        vlan1_before = list(self.fake.membership[1])
        proc = self.run_ok(["port-tag", "5", "2000", "--apply"])
        self.assertIn("port5 on VLAN 2000 updated and verified", proc.stdout)
        self.assertIn("Forbidden(1) -> Tagged(2)", proc.stdout)
        self.assertEqual(self.fake.membership[2000][4], 2)
        self.assertEqual(
            [state for idx, state in enumerate(self.fake.membership[2000]) if idx != 4],
            [1] * 31,
        )
        self.assertEqual(self.fake.membership[1], vlan1_before)

        writes_before = sum(
            1 for req in self.fake.requests if req[0] == "POST" and req[1] == "1294"
        )
        proc = self.run_ok(["port-tag", "port5", "2000", "--apply"])
        self.assertIn("already Tagged(2); nothing sent", proc.stdout)
        writes_after = sum(
            1 for req in self.fake.requests if req[0] == "POST" and req[1] == "1294"
        )
        self.assertEqual(writes_after, writes_before)

    def test_port_tag_requires_existing_vlan_and_single_interface(self):
        proc = run_cli(self.common + ["port-tag", "5", "2999", "--apply"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not exist", proc.stderr)

        proc = run_cli(["port-tag", "1-2", "2000"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("exactly one port/LAG", proc.stderr)

    def test_ports_text_and_json(self):
        proc = self.run_ok(["ports"])
        self.assertIn("PORT\tNAME\tSTATE\tLINK\tSPEED\tDUPLEX\tFLOW", proc.stdout)
        self.assertIn("5\tRambo\tEnable\tDown\tAuto\tAuto\tDisable", proc.stdout)
        proc = self.run_ok(["ports", "--json"])
        rows = json.loads(proc.stdout)
        self.assertEqual(len(rows), 24)
        port5 = next(row for row in rows if row["port"] == 5)
        self.assertEqual(
            port5,
            {
                "port": 5,
                "name": "Rambo",
                "state": "Enable",
                "link": "Down",
                "speed": "Auto",
                "duplex": "Auto",
                "flow_control": "Disable",
            },
        )

    def test_port_config_updates_and_preserves_other_fields(self):
        original_ports = {
            num: dict(data) for num, data in self.fake.ports.items()
        }
        proc = self.run_ok(
            [
                "port-config",
                "5",
                "--name",
                "TEST-PORT5",
                "--disable",
                "--speed",
                "100m",
                "--duplex",
                "full",
                "--flow-control",
                "enable",
                "--apply",
            ]
        )
        self.assertIn("port 5 configuration updated and verified", proc.stdout)
        self.assertEqual(
            self.fake.ports[5],
            {
                "name": "TEST-PORT5",
                "state": 0,
                "speed": 2,
                "duplex": 1,
                "fc": 1,
                "link": "Down",
            },
        )
        for num, data in original_ports.items():
            if num != 5:
                self.assertEqual(self.fake.ports[num], data)

        proc = self.run_ok(["port-config", "5", "--enable", "--apply"])
        self.assertIn("state: disable -> enable", proc.stdout)
        self.assertEqual(self.fake.ports[5]["state"], 1)
        self.assertEqual(self.fake.ports[5]["name"], "TEST-PORT5")
        self.assertEqual(self.fake.ports[5]["speed"], 2)
        self.assertEqual(self.fake.ports[5]["duplex"], 1)
        self.assertEqual(self.fake.ports[5]["fc"], 1)

        writes_before = len(self.fake.port_writes)
        proc = self.run_ok(["port-config", "5", "--enable", "--apply"])
        self.assertIn("unchanged; nothing sent", proc.stdout)
        self.assertEqual(len(self.fake.port_writes), writes_before)

        proc = self.run_ok(
            [
                "port-config",
                "5",
                "--name",
                "Rambo",
                "--speed",
                "auto",
                "--duplex",
                "auto",
                "--flow-control",
                "disable",
                "--apply",
            ]
        )
        self.assertIn("port 5 configuration updated and verified", proc.stdout)
        self.assertEqual(self.fake.ports[5], original_ports[5])

    def test_port_config_requires_options(self):
        proc = run_cli(self.common + ["port-config", "5", "--apply"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no port settings to change", proc.stderr)

    def test_env_file_autoload_and_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".env"), "w", encoding="utf-8") as fh:
                fh.write('# local settings\n')
                fh.write('export ZYXEL_BASE_URL="%s"\n' % self.fake.base_url)
                fh.write("ZYXEL_PASSWORD=wrong-password\n")
                fh.write("ZYXEL_USER=admin\n")
            # Without process override the wrong .env password is used.
            proc = run_cli(["vlans"], cwd=tmp)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("login failed", proc.stderr)
            # Process environment wins over .env.
            proc = run_cli(
                ["vlans", "--json"],
                env={"ZYXEL_PASSWORD": self.fake.password},
                cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = json.loads(proc.stdout)
            self.assertIn(
                {"vid": 1001, "name": "HOSTEX1001", "type": "Static"}, rows
            )

    def test_env_file_option_and_zyxel_env_file_var(self):
        env_path = os.path.join(self.tmp.name, "custom.env")
        with open(env_path, "w", encoding="utf-8") as fh:
            fh.write(
                "ZYXEL_BASE_URL=%s\nZYXEL_PASSWORD_FILE=%s\n"
                % (self.fake.base_url, self.pwfile)
            )
        for args in (
            ["--env-file", env_path, "vlans", "--json"],
            ["vlans", "--env-file", env_path, "--json"],
            ["vlans", "--json"],
        ):
            env = {"ZYXEL_ENV_FILE": env_path} if args[-1] == "--json" and "--env-file" not in args else None
            proc = run_cli(args, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(
                {"vid": 1001, "name": "HOSTEX1001", "type": "Static"},
                json.loads(proc.stdout),
            )

    def test_env_file_errors_and_no_env_file(self):
        missing = os.path.join(self.tmp.name, "missing.env")
        proc = run_cli(["--env-file", missing, "vlans"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("env file not found", proc.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".env"), "w", encoding="utf-8") as fh:
                fh.write("invalid line without equals\n")
            proc = run_cli(["vlans"], cwd=tmp)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("invalid env file", proc.stderr)
            proc = run_cli(
                [
                    "--no-env-file",
                    "--base-url",
                    self.fake.base_url,
                    "--password-file",
                    self.pwfile,
                    "vlans",
                ],
                cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_config_save(self):
        proc = self.run_ok(["config-save", "--apply"])
        self.assertIn("configuration saved", proc.stdout)
        self.assertEqual(self.fake.saved, 1)
        self.assertEqual(self.fake.copies, [])

    def test_config_save_with_backup(self):
        proc = self.run_ok(["config-save", "--backup", "--apply"])
        self.assertIn("configuration saved", proc.stdout)
        self.assertIn("backup configuration updated", proc.stdout)
        self.assertEqual(self.fake.saved, 1)
        self.assertEqual(self.fake.copies, [(1, 3)])

    def test_config_download_stdout_default_running(self):
        proc = run_cli(self.common + ["config-download"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.encode(), self.fake.configs["running"])

    def test_config_download_types_to_file(self):
        for kind in ("startup", "backup"):
            out = os.path.join(self.tmp.name, "%s.cfg" % kind)
            proc = self.run_ok(
                ["config-download", "--type", kind, "--output", out]
            )
            self.assertIn("downloaded %s configuration" % kind, proc.stdout)
            with open(out, "rb") as fh:
                self.assertEqual(fh.read(), self.fake.configs[kind])


if __name__ == "__main__":
    unittest.main()
