#!/usr/bin/env python3
"""Command-line tool for managing Zyxel GS1900 switches via their web UI.

Manages VLANs, port/LAG VLAN memberships and persisted configuration through
the switch's HTTPS ``dispatcher.cgi`` interface. Only the Python standard
library is required.

Read-only commands: ``vlans``, ``vlan-members``, ``ports``, ``config-download``.
Mutating commands (dry-run unless ``--apply`` is given): ``vlan-add``,
``vlan-rename``, ``vlan-delete``, ``vlan-set-members``, ``port-tag``,
``port-config``, ``config-save``.
"""

import argparse
import html as html_mod
import http.cookiejar
import json
import os
import random
import re
import ssl
import string
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

__version__ = "1.0.0"

PROG = "zyxel-gs1900"
DEFAULT_USER = "admin"
OPENER_PATH = "/cgi-bin/dispatcher.cgi"
STATE_NAMES = {0: "Excluded", 1: "Forbidden", 2: "Tagged", 3: "Untagged"}
CONFIG_FILE_TYPES = {"running": 1, "startup": 2, "backup": 3}
PORT_STATE_MAP = {"enable": 1, "disable": 0}
PORT_SPEED_MAP = {"auto": 0, "10m": 1, "100m": 2, "1000m": 3}
PORT_DUPLEX_MAP = {"auto": 0, "full": 1, "half": 2}
PORT_FLOW_MAP = {"enable": 1, "disable": 0}
PORT_STATE_NAMES = {1: "enable", 0: "disable"}
PORT_SPEED_NAMES = {0: "auto", 1: "10m", 2: "100m", 3: "1000m"}
PORT_DUPLEX_NAMES = {0: "auto", 1: "full", 2: "half"}
PORT_FLOW_NAMES = {1: "enable", 0: "disable"}
ENV_FILE_KEYS = frozenset(
    {
        "ZYXEL_HOST",
        "ZYXEL_BASE_URL",
        "ZYXEL_USER",
        "ZYXEL_PASSWORD",
        "ZYXEL_PASSWORD_FILE",
        "ZYXEL_TIMEOUT",
    }
)


class ToolError(Exception):
    pass


# ---------- protocol helpers ----------

def encode_password(pw):
    """GS1900 login scramble: 321-len(pw) chars, reversed password at every 5th
    position, password length digits at positions 123 and 289."""
    possible = string.ascii_uppercase + string.ascii_lowercase + string.digits
    text = []
    lenn = len(pw)
    ln = len(pw)
    for i in range(1, 321 - len(pw) + 1):
        if i % 5 == 0 and ln > 0:
            ln -= 1
            text.append(pw[ln])
        elif i == 123:
            text.append("0" if lenn < 10 else str(lenn // 10))
        elif i == 289:
            text.append(str(lenn % 10))
        else:
            text.append(random.choice(possible))
    return "".join(text)


class Switch:
    def __init__(self, base_url, user, password, timeout=15):
        self.base_url = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.timeout = timeout
        self.cookies = http.cookiejar.CookieJar()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx),
            urllib.request.HTTPCookieProcessor(self.cookies),
        )
        self.opener.addheaders = [("User-Agent", "Mozilla/5.0"), ("Accept", "*/*")]

    def _open_raw(self, path, data=None):
        url = self.base_url + path
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
        try:
            resp = self.opener.open(url, body, timeout=self.timeout)
            try:
                return resp.read()
            finally:
                resp.close()
        except urllib.error.HTTPError as exc:
            raise ToolError(
                "HTTP %s %s from %s on %s; check host and credentials"
                % (exc.code, exc.reason, path, self.base_url)
            )
        except urllib.error.URLError as exc:
            raise ToolError(
                "cannot reach %s (%s); check --host/--base-url and network"
                % (self.base_url, getattr(exc, "reason", exc))
            )
        except TimeoutError:
            raise ToolError("timed out after %ss talking to %s" % (self.timeout, self.base_url))
        except OSError as exc:
            raise ToolError("request to %s%s failed: %s" % (self.base_url, path, exc))

    def _open(self, path, data=None):
        return self._open_raw(path, data).decode("utf-8", "replace")

    def get(self, path):
        return self._open(path)

    def get_bytes(self, path):
        return self._open_raw(path)

    def post(self, path, fields):
        return self._open(path, fields)

    def login(self):
        last = ""
        for _attempt in range(4):
            self.cookies.clear()
            self.get(OPENER_PATH + "?cmd=0")
            blob = encode_password(self.password)
            authid = self.post(
                OPENER_PATH,
                {"username": self.user, "password": blob, "login": "true;"},
            ).strip()
            del blob
            if not authid:
                last = "empty authId"
                time.sleep(1.0)
                continue
            status = ""
            # The switch needs roughly 0.5s between authId and login_chk.
            for i in range(6):
                time.sleep(0.7 if i == 0 else 0.8)
                status = self.post(
                    OPENER_PATH, {"authId": authid, "login_chk": "true"}
                )
                if "OK" in status or "FAIL" in status or "Not Auth" in status:
                    break
            if "OK" in status:
                self.get(OPENER_PATH + "?cmd=1")
                return
            if "FAIL" in status:
                raise ToolError(
                    "login failed for user '%s' on %s: switch rejected username/password"
                    % (self.user, self.base_url)
                )
            last = status.strip().replace("\n", " ")[:60] or "empty response"
            time.sleep(1.0)
        raise ToolError(
            "login failed for user '%s' on %s: switch never returned OK (last: %r); "
            "another web session may be active, or the password is wrong"
            % (self.user, self.base_url, last)
        )


def parse_env_file(path):
    """Parse a simple .env file and return key/value pairs.

    Supports comments, blank lines, an optional leading ``export ``, quoted
    values (single/double quotes) and inline comments after unquoted values.
    """
    values = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            lines = fh.readlines()
    except OSError as exc:
        raise ToolError("cannot read env file %s: %s" % (path, exc))
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            raise ToolError(
                "invalid env file %s line %d: expected KEY=VALUE" % (path, lineno)
            )
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ToolError(
                "invalid env file %s line %d: invalid key %r" % (path, lineno, key)
            )
        raw_value = raw_value.strip()
        if raw_value[:1] in ("'", '"'):
            quote = raw_value[0]
            out = []
            i = 1
            closed = False
            while i < len(raw_value):
                ch = raw_value[i]
                if quote == '"' and ch == "\\" and i + 1 < len(raw_value):
                    nxt = raw_value[i + 1]
                    out.append(
                        {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}.get(
                            nxt, nxt
                        )
                    )
                    i += 2
                    continue
                if ch == quote:
                    closed = True
                    i += 1
                    break
                out.append(ch)
                i += 1
            if not closed:
                raise ToolError(
                    "invalid env file %s line %d: unterminated quoted value"
                    % (path, lineno)
                )
            rest = raw_value[i:].strip()
            if rest and not rest.startswith("#"):
                raise ToolError(
                    "invalid env file %s line %d: unexpected text after quoted value"
                    % (path, lineno)
                )
            value = "".join(out)
        else:
            value = re.split(r"\s+#", raw_value, maxsplit=1)[0].strip()
        values[key] = value
    return values


def load_env_file(path=None, disabled=False):
    """Load ZYXEL_* connection settings from .env / --env-file.

    Precedence: --env-file > ZYXEL_ENV_FILE > .env in the current directory.
    Existing process environment variables win over values from the file.
    """
    if disabled:
        return None
    explicit = False
    if path:
        env_path = os.path.expanduser(path)
        explicit = True
    elif os.environ.get("ZYXEL_ENV_FILE"):
        env_path = os.path.expanduser(os.environ["ZYXEL_ENV_FILE"])
        explicit = True
    else:
        env_path = ".env"
    if not os.path.isfile(env_path):
        if explicit:
            raise ToolError("env file not found: %s" % env_path)
        return None
    values = parse_env_file(env_path)
    for key, value in values.items():
        if key in ENV_FILE_KEYS:
            os.environ.setdefault(key, value)
    return env_path


def resolve_password(args):
    path = getattr(args, "password_file", None) or os.environ.get("ZYXEL_PASSWORD_FILE")
    if path:
        if path == "-":
            pw = sys.stdin.read()
        else:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    pw = fh.read()
            except OSError as exc:
                raise ToolError("cannot read password file %s: %s" % (path, exc))
        pw = pw.rstrip("\r\n")
    else:
        env = os.environ.get("ZYXEL_PASSWORD")
        if env is None:
            raise ToolError(
                "no password: pass --password-file PATH, set ZYXEL_PASSWORD_FILE, or set ZYXEL_PASSWORD"
            )
        pw = env
    if not pw:
        raise ToolError("password is empty; check the password file or environment variable")
    if len(pw) > 64:
        raise ToolError("password is %d characters; the GS1900 form accepts at most 64" % len(pw))
    return pw


def resolve_timeout(args):
    value = getattr(args, "timeout", None)
    if value is None:
        value = os.environ.get("ZYXEL_TIMEOUT")
    if value is None or value == "":
        return 15
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        raise ToolError("timeout must be an integer number of seconds")
    if timeout <= 0:
        raise ToolError("timeout must be greater than 0")
    return timeout


def make_switch(args):
    base = getattr(args, "base_url", None) or os.environ.get("ZYXEL_BASE_URL")
    if not base:
        host = getattr(args, "host", None) or os.environ.get("ZYXEL_HOST")
        if not host:
            raise ToolError(
                "no switch host: pass --host IP_OR_HOSTNAME or set ZYXEL_HOST"
            )
        if host.startswith("http://") or host.startswith("https://"):
            host = host.rstrip("/")
        else:
            host = "https://" + host
        base = host
    if not (base.startswith("https://") or base.startswith("http://")):
        raise ToolError("--base-url must start with https:// or http://")
    user = getattr(args, "user", None) or os.environ.get("ZYXEL_USER") or DEFAULT_USER
    return Switch(base, user, resolve_password(args), resolve_timeout(args))


# ---------- HTML parsing ----------

class _InputCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inputs = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "input":
            return
        item = {}
        for key, value in attrs:
            key = key.lower()
            item[key] = True if value is None else value
        self.inputs.append(item)


def parse_inputs(page):
    parser = _InputCollector()
    parser.feed(page)
    parser.close()
    return parser.inputs


def find_xssid(inputs):
    for item in inputs:
        if item.get("name") == "XSSID":
            value = item.get("value")
            if isinstance(value, str) and value:
                return value
    return None


def require_xssid(page, what):
    token = find_xssid(parse_inputs(page))
    if not token:
        raise ToolError("could not find hidden XSSID form token on the %s page" % what)
    return token


def strip_html_text(fragment):
    fragment = re.sub(r"<script\b.*?</script\s*>", " ", fragment, flags=re.I | re.S)
    fragment = re.sub(r"<style\b.*?</style\s*>", " ", fragment, flags=re.I | re.S)
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    fragment = html_mod.unescape(fragment).replace("\xa0", " ")
    return re.sub(r"\s+", " ", fragment).strip()


def parse_vlans(page):
    rows = []
    for tr in re.finditer(r"<tr\b[^>]*>(.*?)</tr\s*>", page, re.I | re.S):
        cells = re.findall(
            r"<td\b[^>]*class\s*=\s*[\"'][^\"']*\bfont-4\b[^\"']*[\"'][^>]*>(.*?)</td\s*>",
            tr.group(1),
            re.I | re.S,
        )
        if len(cells) < 3:
            continue
        vid_text = strip_html_text(cells[0])
        if not re.fullmatch(r"\d+", vid_text):
            continue
        rows.append(
            {
                "vid": int(vid_text),
                "name": strip_html_text(cells[1]),
                "type": strip_html_text(cells[2]),
            }
        )
    return rows


def parse_membership_page(page):
    inputs = parse_inputs(page)
    token = find_xssid(inputs)
    current = {}
    modes = {}
    for item in inputs:
        name = item.get("name")
        if not isinstance(name, str):
            continue
        match = re.fullmatch(r"membership_(\d+)", name)
        if match and str(item.get("type", "")).lower() == "radio" and "checked" in item:
            idx = int(match.group(1))
            if 0 <= idx < 32:
                value = item.get("value")
                if isinstance(value, str) and value.isdigit():
                    current[idx] = int(value)
        match = re.fullmatch(r"vlanMode_(\d+)", name)
        if match:
            modes[int(match.group(1))] = str(item.get("value", "0"))
    missing = [i for i in range(32) if i not in current]
    if missing:
        raise ToolError(
            "could not parse current membership for %d interface(s) (indexes %s); "
            "the page layout may have changed, refusing an unsafe read-modify-write"
            % (len(missing), ",".join(str(i) for i in missing[:8]))
        )
    return token, current, modes


def fetch_vlans(sw):
    rows = parse_vlans(sw.get(OPENER_PATH + "?cmd=1283"))
    if not rows:
        raise ToolError(
            "switch returned no parseable VLAN rows; the session may have expired or the firmware layout differs"
        )
    return rows


# ---------- port pages ----------

def parse_ports_page(page):
    rows = []
    for tr in re.finditer(r"<tr\b[^>]*>(.*?)</tr\s*>", page, re.I | re.S):
        body = tr.group(1)
        if not re.search(r'name\s*=\s*["\']port["\']', body, re.I):
            continue
        cells = re.findall(
            r"<td\b[^>]*class\s*=\s*[\"'][^\"']*\bfont-4\b[^\"']*[\"'][^>]*>(.*?)</td\s*>",
            body,
            re.I | re.S,
        )
        if len(cells) < 8:
            continue
        text = [strip_html_text(cell) for cell in cells]
        if not text[1].isdigit():
            continue
        rows.append(
            {
                "port": int(text[1]),
                "name": text[2],
                "state": text[3],
                "link": text[4],
                "speed": text[5],
                "duplex": text[6],
                "flow_control": text[7],
            }
        )
    return rows


def fetch_ports(sw):
    rows = parse_ports_page(sw.get(OPENER_PATH + "?cmd=768"))
    if not rows:
        raise ToolError(
            "switch returned no parseable port rows; the session may have expired or the firmware layout differs"
        )
    return rows


def parse_port_edit_page(page):
    inputs = parse_inputs(page)
    token = find_xssid(inputs)
    port = None
    saw_descp = False
    values = {"name": "", "state": None, "speed": None, "duplex": None, "fc": None}
    for item in inputs:
        name = item.get("name")
        if name == "portlist":
            value = item.get("value")
            if isinstance(value, str) and value.isdigit():
                port = int(value)
        elif name == "descp":
            saw_descp = True
            value = item.get("value", "")
            values["name"] = value if isinstance(value, str) else ""
        elif name in ("state", "speed", "duplex", "fc"):
            if str(item.get("type", "")).lower() == "radio" and "checked" in item:
                value = item.get("value")
                if isinstance(value, str) and value.isdigit():
                    values[name] = int(value)
    if (
        not token
        or port is None
        or not saw_descp
        or any(values[key] is None for key in ("state", "speed", "duplex", "fc"))
    ):
        raise ToolError(
            "could not parse the port edit form (the page layout may have changed)"
        )
    values["port"] = port
    values["token"] = token
    return values


def fetch_port_edit(sw, port):
    page = sw.get(OPENER_PATH + "?cmd=768")
    token = require_xssid(page, "port list")
    response = sw.post(
        OPENER_PATH,
        {"XSSID": token, "port": str(port), "cmd": "769", "sysSubmit": " Edit "},
    )
    data = parse_port_edit_page(response)
    if data["port"] != port:
        raise ToolError(
            "switch returned the edit form for port %d instead of port %d"
            % (data["port"], port)
        )
    return data


# ---------- interface / port specs ----------

def interface_name(index):
    if 0 <= index < 24:
        return "port%d" % (index + 1)
    return "lag%d" % (index - 23)


def _parse_port_token(token):
    token = token.strip().lower()
    if not token:
        raise ToolError("empty interface in port list")
    match = re.fullmatch(r"(?:port)?(\d+)", token)
    if match:
        num = int(match.group(1))
        if 1 <= num <= 24:
            return ("port", num)
        raise ToolError(
            "invalid port '%s': physical ports are 1-24; use lag1-lag8 for LAG interfaces"
            % token
        )
    match = re.fullmatch(r"(?:lag|l)(\d+)", token)
    if match:
        num = int(match.group(1))
        if 1 <= num <= 8:
            return ("lag", num)
        raise ToolError("invalid LAG '%s': LAGs are lag1-lag8" % token)
    raise ToolError(
        "invalid interface '%s'; use port numbers 1-24, lag1-lag8, or ranges like 1-4,lag1-lag2"
        % token
    )


def parse_port_specs(specs):
    indexes = set()
    for spec in specs or []:
        for raw in str(spec).split(","):
            token = raw.strip()
            if not token:
                continue
            if "-" in token:
                left, right = token.split("-", 1)
                kind_l, num_l = _parse_port_token(left)
                kind_r, num_r = _parse_port_token(right)
                if kind_l != kind_r:
                    raise ToolError("range '%s' mixes ports and LAGs" % token)
                if num_l > num_r:
                    raise ToolError("range '%s' runs backwards" % token)
                for num in range(num_l, num_r + 1):
                    indexes.add((num - 1) if kind_l == "port" else (23 + num))
            else:
                kind, num = _parse_port_token(token)
                indexes.add((num - 1) if kind == "port" else (23 + num))
    return indexes


def format_indexes(indexes):
    return ", ".join(interface_name(i) for i in sorted(indexes))


def port_number_arg(text):
    value = str(text).strip().lower()
    if value.startswith("port"):
        value = value[4:]
    if not re.fullmatch(r"\d+", value):
        raise argparse.ArgumentTypeError("port must be a number between 1 and 24")
    number = int(value)
    if not 1 <= number <= 24:
        raise argparse.ArgumentTypeError("port must be between 1 and 24")
    return number


def vlan_id_arg(text):
    try:
        value = int(text, 10)
    except ValueError:
        raise argparse.ArgumentTypeError("VLAN ID must be an integer 1-4094")
    if not 1 <= value <= 4094:
        raise argparse.ArgumentTypeError("VLAN ID must be between 1 and 4094")
    return value


def validate_name(name):
    if name is None or name == "":
        raise ToolError("VLAN name must not be empty")
    if len(name) > 32:
        raise ToolError("VLAN name is %d characters; the switch allows at most 32" % len(name))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ToolError("VLAN name must not contain control characters or newlines")
    return name


def validate_port_name(name):
    if name is None:
        raise ToolError("port name must not be None")
    if len(name) > 32:
        raise ToolError(
            "port name is %d characters; the switch allows at most 32" % len(name)
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ToolError("port name must not contain control characters or newlines")
    return name


# ---------- mutating workflows ----------

def do_vlan_add(args):
    name = validate_name(args.name)
    vid = args.vid
    if not args.apply:
        print("VLAN %d add plan (dry-run; no requests sent):" % vid)
        print("  1. read VLAN table; abort if VLAN %d already exists" % vid)
        print(
            "  2. POST %s cmd=1285 (XSSID, vlanlist=%d, name=%r, vlanAction=0, sysSubmit=Apply)"
            % (OPENER_PATH, vid, name)
        )
        print(
            "  3. read VLAN table; GS1900 appends the VID to the add name, so if the name is not exactly %r POST cmd=1287 to rename VLAN %d to it"
            % (name, vid)
        )
        print("  4. read VLAN table again and require the exact name %r" % name)
        print("Run again with --apply to perform these changes.")
        return
    sw = make_switch(args)
    sw.login()
    before = fetch_vlans(sw)
    existing = next((row for row in before if row["vid"] == vid), None)
    if existing is not None:
        raise ToolError(
            "VLAN %d already exists (name %r); use vlan-rename %d --name %r --apply"
            % (vid, existing["name"], vid, name)
        )
    page = sw.get(OPENER_PATH + "?cmd=1284")
    token = require_xssid(page, "VLAN add")
    response = sw.post(
        OPENER_PATH,
        {
            "XSSID": token,
            "vlanlist": str(vid),
            "name": name,
            "vlanAction": "0",
            "cmd": "1285",
            "sysSubmit": "Apply",
        },
    )
    after = fetch_vlans(sw)
    row = next((r for r in after if r["vid"] == vid), None)
    if row is None:
        detail = strip_html_text(response)[:200]
        raise ToolError(
            "switch did not create VLAN %d (response: %r)" % (vid, detail)
        )
    created_name = row["name"]
    if created_name != name:
        rename_vlan_request(sw, vid, name)
        after = fetch_vlans(sw)
        row = next((r for r in after if r["vid"] == vid), None)
        if row is None or row["name"] != name:
            actual = None if row is None else row["name"]
            raise ToolError(
                "VLAN %d was created but rename to %r failed (switch now reports %r); "
                "retry with: vlan-rename %d --name %r --apply"
                % (vid, name, actual, vid, name)
            )
        print(
            "added VLAN %d name %r (add first created %r, then renamed to exact name); verified by reading back"
            % (vid, name, created_name)
        )
    else:
        print("added VLAN %d name %r; verified by reading back" % (vid, name))


def rename_vlan_request(sw, vid, name):
    page = sw.get(OPENER_PATH + "?cmd=1286&_edit=%d" % vid)
    token = require_xssid(page, "VLAN rename")
    sw.post(
        OPENER_PATH,
        {
            "XSSID": token,
            "vidValue": str(vid),
            "editName": name,
            "cmd": "1287",
            "sysSubmit": "Apply",
        },
    )


def do_vlan_rename(args):
    name = validate_name(args.name)
    vid = args.vid
    if not args.apply:
        print("VLAN %d rename plan (dry-run; no requests sent):" % vid)
        print("  1. read VLAN table; require VLAN %d exists and show its current name" % vid)
        print(
            "  2. GET %s?cmd=1286&_edit=%d for XSSID; POST cmd=1287 (vidValue=%d, editName=%r, sysSubmit=Apply)"
            % (OPENER_PATH, vid, vid, name)
        )
        print("  3. read VLAN table and require VLAN %d name is exactly %r" % (vid, name))
        print("Run again with --apply to perform these changes.")
        return
    sw = make_switch(args)
    sw.login()
    before = fetch_vlans(sw)
    row = next((r for r in before if r["vid"] == vid), None)
    if row is None:
        raise ToolError("VLAN %d does not exist; list VLANs with: vlans" % vid)
    old_name = row["name"]
    if old_name == name:
        print("VLAN %d already has name %r; nothing sent" % (vid, name))
        return
    rename_vlan_request(sw, vid, name)
    after = fetch_vlans(sw)
    row = next((r for r in after if r["vid"] == vid), None)
    if row is None or row["name"] != name:
        actual = None if row is None else row["name"]
        raise ToolError(
            "rename of VLAN %d failed: wanted %r, switch reports %r; check with: vlan-members %d"
            % (vid, name, actual, vid)
        )
    print("renamed VLAN %d: %r -> %r; verified by reading back" % (vid, old_name, name))


def do_vlan_delete(args):
    vid = args.vid
    if vid == 1:
        raise ToolError("refusing to delete default VLAN 1")
    if not args.apply:
        print("VLAN %d delete plan (dry-run; no requests sent):" % vid)
        print("  1. read VLAN table; require VLAN %d exists and is not a default VLAN" % vid)
        print("  2. GET %s?cmd=1289&_del=%d" % (OPENER_PATH, vid))
        print("  3. read VLAN table and require VLAN %d is gone" % vid)
        print("Warning: deleting a VLAN is destructive and cannot be undone by this tool.")
        print("Run again with --apply to perform the delete.")
        return
    sw = make_switch(args)
    sw.login()
    before = fetch_vlans(sw)
    row = next((r for r in before if r["vid"] == vid), None)
    if row is None:
        raise ToolError("VLAN %d does not exist; list VLANs with: vlans" % vid)
    if row["type"].lower() == "default":
        raise ToolError("refusing to delete default VLAN %d (%r)" % (vid, row["name"]))
    old_name = row["name"]
    sw.get(OPENER_PATH + "?cmd=1289&_del=%d" % vid)
    after = fetch_vlans(sw)
    if any(r["vid"] == vid for r in after):
        raise ToolError(
            "delete of VLAN %d did not remove it; check the switch with: vlans" % vid
        )
    print("deleted VLAN %d (name %r); verified by reading back" % (vid, old_name))


def do_vlan_members(args):
    sw = make_switch(args)
    sw.login()
    page = sw.get(OPENER_PATH + "?cmd=1293&vid=%d" % args.vid)
    _token, current, _modes = parse_membership_page(page)
    if args.json:
        data = {
            "vid": args.vid,
            "interfaces": [
                {
                    "index": idx,
                    "name": interface_name(idx),
                    "code": current[idx],
                    "state": STATE_NAMES.get(current[idx], "Unknown(%d)" % current[idx]),
                }
                for idx in range(32)
            ],
        }
        print(json.dumps(data, indent=2))
        return
    print(
        "VLAN %d memberships (0=Excluded, 1=Forbidden, 2=Tagged, 3=Untagged)"
        % args.vid
    )
    for idx in range(32):
        code = current[idx]
        print(
            "%s\t%s\t%d"
            % (interface_name(idx), STATE_NAMES.get(code, "Unknown"), code)
        )


def do_vlan_set_members(args):
    vid = args.vid
    tagged = parse_port_specs(args.tagged)
    untagged = parse_port_specs(args.untagged)
    excluded = parse_port_specs(args.excluded)
    forbidden = parse_port_specs(args.forbidden)
    groups = [
        ("--tagged", tagged, 2),
        ("--untagged", untagged, 3),
        ("--excluded", excluded, 0),
        ("--forbidden", forbidden, 1),
    ]
    explicit = {}
    for flag, indexes, code in groups:
        for idx in indexes:
            if idx in explicit:
                raise ToolError(
                    "%s appears in both %s and %s"
                    % (interface_name(idx), explicit[idx][0], flag)
                )
            explicit[idx] = (flag, code)
    rest_mode = "forbidden" if args.forbidden_rest else ("excluded" if args.excluded_rest else "preserve")
    if not explicit and rest_mode == "preserve":
        raise ToolError(
            "nothing to do: pass --tagged/--untagged/--excluded/--forbidden "
            "or --forbidden-rest/--excluded-rest"
        )

    if not args.apply:
        print("VLAN %d membership plan (dry-run; no requests sent):" % vid)
        for flag, indexes, code in groups:
            if indexes:
                print(
                    "  %s: %s -> %s(%d)"
                    % (flag[2:], format_indexes(indexes), STATE_NAMES[code], code)
                )
        if rest_mode == "preserve":
            print("  rest: preserved as currently configured")
        else:
            print(
                "  rest: %s(%d) for every interface not listed above"
                % (STATE_NAMES[0 if rest_mode == "excluded" else 1], 0 if rest_mode == "excluded" else 1)
            )
        print(
            "  on --apply: read current memberships from cmd=1293&vid=%d, merge, POST cmd=1294 only if changed, then read back and verify all 32 states"
            % vid
        )
        print("Run again with --apply to perform these changes.")
        return

    sw = make_switch(args)
    sw.login()
    page = sw.get(OPENER_PATH + "?cmd=1293&vid=%d" % vid)
    token, current, modes = parse_membership_page(page)
    if not token:
        raise ToolError("could not find hidden XSSID form token on the VLAN membership page")
    desired = dict(current)
    for idx, (_flag, code) in explicit.items():
        desired[idx] = code
    if rest_mode == "forbidden":
        for idx in range(32):
            if idx not in explicit:
                desired[idx] = 1
    elif rest_mode == "excluded":
        for idx in range(32):
            if idx not in explicit:
                desired[idx] = 0
    if desired == current:
        print("VLAN %d memberships unchanged; nothing sent" % vid)
        return
    write_membership_update(sw, vid, token, desired, modes)
    changes = [
        (idx, current[idx], desired[idx]) for idx in range(32) if current[idx] != desired[idx]
    ]
    print("VLAN %d memberships updated and verified by readback:" % vid)
    for idx, old, new in changes:
        print(
            "  %s: %s(%d) -> %s(%d)"
            % (
                interface_name(idx),
                STATE_NAMES.get(old, "Unknown"),
                old,
                STATE_NAMES.get(new, "Unknown"),
                new,
            )
        )


def write_membership_update(sw, vid, token, desired, modes):
    fields = {
        "XSSID": token,
        "vid": str(vid),
        "membership": "0",
        "cmd": "1294",
        "sysSubmit": "Apply",
    }
    for idx in range(32):
        fields["vlanMode_%d" % idx] = modes.get(idx, "0")
        fields["membership_%d" % idx] = str(desired[idx])
    sw.post(OPENER_PATH, fields)
    check_page = sw.get(OPENER_PATH + "?cmd=1293&vid=%d" % vid)
    _tok2, actual, _modes2 = parse_membership_page(check_page)
    mismatches = [
        (idx, desired[idx], actual[idx]) for idx in range(32) if desired[idx] != actual[idx]
    ]
    if mismatches:
        detail = "; ".join(
            "%s expected %s(%d) got %s(%d)"
            % (
                interface_name(idx),
                STATE_NAMES.get(want, "Unknown"),
                want,
                STATE_NAMES.get(got, "Unknown"),
                got,
            )
            for idx, want, got in mismatches[:6]
        )
        raise ToolError(
            "readback mismatch after updating VLAN %d (%d interface(s)): %s; "
            "inspect with: vlan-members %d"
            % (vid, len(mismatches), detail, vid)
        )


def do_port_tag(args):
    indexes = parse_port_specs([args.port])
    if len(indexes) != 1:
        raise ToolError("port-tag expects exactly one port/LAG, got %r" % args.port)
    idx = next(iter(indexes))
    vid = args.vid
    if not args.apply:
        print("port-tag plan (dry-run; no requests sent):")
        print("  %s on VLAN %d -> Tagged(2)" % (interface_name(idx), vid))
        print(
            "  keeps all other VLAN memberships and leaves the port's untagged VLAN/PVID untouched"
        )
        print(
            "  on --apply: require VLAN %d exists, read cmd=1293&vid=%d, POST cmd=1294 and verify all 32 states"
            % (vid, vid)
        )
        print("Run again with --apply to perform this change.")
        return
    sw = make_switch(args)
    sw.login()
    vlans = fetch_vlans(sw)
    if not any(row["vid"] == vid for row in vlans):
        raise ToolError(
            "VLAN %d does not exist; create it first with: vlan-add %d --name NAME --apply"
            % (vid, vid)
        )
    page = sw.get(OPENER_PATH + "?cmd=1293&vid=%d" % vid)
    token, current, modes = parse_membership_page(page)
    if not token:
        raise ToolError(
            "could not find hidden XSSID form token on the VLAN membership page"
        )
    if current[idx] == 2:
        print(
            "%s on VLAN %d is already Tagged(2); nothing sent"
            % (interface_name(idx), vid)
        )
        return
    desired = dict(current)
    desired[idx] = 2
    write_membership_update(sw, vid, token, desired, modes)
    print(
        "%s on VLAN %d updated and verified by readback:"
        % (interface_name(idx), vid)
    )
    print(
        "  %s: %s(%d) -> %s(2)"
        % (
            interface_name(idx),
            STATE_NAMES.get(current[idx], "Unknown"),
            current[idx],
            STATE_NAMES[2],
        )
    )


def copy_config_file(sw, src_file, dst_file):
    page = sw.get(OPENER_PATH + "?cmd=5898")
    token = require_xssid(page, "configuration file management")
    return sw.post(
        OPENER_PATH,
        {
            "XSSID": token,
            "srcFile": str(src_file),
            "dstFile": str(dst_file),
            "cmd": "5899",
            "sysSubmit": "Apply",
        },
    )


def do_config_save(args):
    if not args.apply:
        print("config-save plan (dry-run; no requests sent):")
        print(
            "  GET %s?cmd=6 -- the switch's top-bar Save action persists running-config to startup-config"
            % OPENER_PATH
        )
        print("  Note: cmd=6 is a side-effecting GET with no XSSID token.")
        if args.backup:
            print("  --backup: also copy running-config to the backup configuration:")
            print(
                "    GET %s?cmd=5898 for XSSID; POST cmd=5899 (srcFile=1 running, dstFile=3 backup, sysSubmit=Apply)"
                % OPENER_PATH
            )
        print("Run again with --apply to perform the save.")
        return
    sw = make_switch(args)
    sw.login()
    response = sw.get(OPENER_PATH + "?cmd=6")
    if "saved" not in response.lower() and "save" not in response.lower():
        detail = strip_html_text(response)[:200]
        raise ToolError(
            "switch did not confirm configuration save (response: %r)" % detail
        )
    print(
        "configuration saved: the switch confirmed it persisted running-config to startup-config via GET cmd=6 "
        "(startup-config content cannot be read back through this API)"
    )
    if args.backup:
        copy_config_file(sw, 1, 3)
        print(
            "backup configuration updated: running-config copied to backup configuration via POST cmd=5899 "
            "(srcFile=1 running, dstFile=3 backup)"
        )


def download_config(sw, kind):
    typ = CONFIG_FILE_TYPES[kind]
    page = sw.get(OPENER_PATH + "?cmd=5901")
    token = require_xssid(page, "configuration backup")
    response = sw.post(
        OPENER_PATH,
        {
            "XSSID": token,
            "upmethod": "1",
            "tftp_srvip": "",
            "type": str(typ),
            "cmd": "5902",
            "sysSubmit": "Apply",
        },
    )
    match = re.search(
        r"""window\.location\.href\s*=\s*["']([^"']+)["']""", response, re.I
    )
    if not match:
        if response.lstrip().startswith("!"):
            return response.encode("utf-8")
        detail = strip_html_text(response)[:200]
        raise ToolError(
            "switch did not return a download path for %s configuration (response: %r)"
            % (kind, detail)
        )
    path = match.group(1).strip()
    if not path.startswith("/"):
        raise ToolError("switch returned an unexpected download path %r" % path)
    data = sw.get_bytes(path)
    head = data.lstrip()[:200].lower()
    if head.startswith(b"<!doctype") or head.startswith(b"<html") or b"<html" in head:
        raise ToolError(
            "switch returned HTML instead of %s configuration; the download link may have expired"
            % kind
        )
    return data


def do_config_download(args):
    sw = make_switch(args)
    sw.login()
    data = download_config(sw, args.type)
    if args.output in (None, "-"):
        sys.stdout.buffer.write(data)
        return
    try:
        with open(args.output, "wb") as fh:
            fh.write(data)
    except OSError as exc:
        raise ToolError("cannot write %s: %s" % (args.output, exc))
    print(
        "downloaded %s configuration (%d bytes) to %s"
        % (args.type, len(data), args.output)
    )


def _port_value_text(field, value):
    if field == "name":
        return repr(value)
    names = {
        "state": PORT_STATE_NAMES,
        "speed": PORT_SPEED_NAMES,
        "duplex": PORT_DUPLEX_NAMES,
        "fc": PORT_FLOW_NAMES,
    }
    return names[field].get(value, str(value))


def do_ports(args):
    sw = make_switch(args)
    sw.login()
    rows = fetch_ports(sw)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print("PORT\tNAME\tSTATE\tLINK\tSPEED\tDUPLEX\tFLOW")
    for row in rows:
        print(
            "%d\t%s\t%s\t%s\t%s\t%s\t%s"
            % (
                row["port"],
                row["name"],
                row["state"],
                row["link"],
                row["speed"],
                row["duplex"],
                row["flow_control"],
            )
        )


def do_port_config(args):
    overrides = {}
    if args.name is not None:
        overrides["name"] = validate_port_name(args.name)
    if args.state is not None:
        overrides["state"] = PORT_STATE_MAP[args.state]
    if args.speed is not None:
        overrides["speed"] = PORT_SPEED_MAP[args.speed]
    if args.duplex is not None:
        overrides["duplex"] = PORT_DUPLEX_MAP[args.duplex]
    if args.flow_control is not None:
        overrides["fc"] = PORT_FLOW_MAP[args.flow_control]
    if not overrides:
        raise ToolError(
            "no port settings to change: pass --name, --enable/--disable/--state, "
            "--speed, --duplex or --flow-control"
        )
    fields = [
        ("name", "name"),
        ("state", "state"),
        ("speed", "speed"),
        ("duplex", "duplex"),
        ("fc", "flow-control"),
    ]
    if not args.apply:
        print(
            "port %d configuration plan (dry-run; no requests sent):" % args.port
        )
        for field, label in fields:
            if field in overrides:
                print("  %s -> %s" % (label, _port_value_text(field, overrides[field])))
        print("  keeps all fields not listed above unchanged")
        print(
            "  on --apply: open the port edit form (cmd=769), POST cmd=770 with the merged "
            "values, then reopen the edit form and verify all fields"
        )
        print("Run again with --apply to perform this change.")
        return
    sw = make_switch(args)
    sw.login()
    before = fetch_port_edit(sw, args.port)
    keys = ("name", "state", "speed", "duplex", "fc")
    desired = {key: before[key] for key in keys}
    desired.update(overrides)
    if all(desired[key] == before[key] for key in keys):
        print("port %d configuration unchanged; nothing sent" % args.port)
        return
    sw.post(
        OPENER_PATH,
        {
            "XSSID": before["token"],
            "portlist": str(args.port),
            "descp": desired["name"],
            "state": str(desired["state"]),
            "speed": str(desired["speed"]),
            "duplex": str(desired["duplex"]),
            "fc": str(desired["fc"]),
            "cmd": "770",
            "sysSubmit": "Apply",
        },
    )
    after = fetch_port_edit(sw, args.port)
    mismatches = [key for key in keys if after[key] != desired[key]]
    if mismatches:
        detail = "; ".join(
            "%s expected %s(%s) got %s(%s)"
            % (
                key,
                _port_value_text(key, desired[key]),
                desired[key],
                _port_value_text(key, after[key]),
                after[key],
            )
            for key in mismatches
        )
        raise ToolError(
            "readback mismatch after configuring port %d: %s; inspect with: ports"
            % (args.port, detail)
        )
    print("port %d configuration updated and verified by readback:" % args.port)
    for field, label in fields:
        if before[field] != desired[field]:
            print(
                "  %s: %s -> %s"
                % (
                    label,
                    _port_value_text(field, before[field]),
                    _port_value_text(field, desired[field]),
                )
            )


# ---------- self test ----------

def run_selftest(_args):
    def check(cond, message):
        if not cond:
            raise ToolError("selftest failed: " + message)

    pw = "Abc12345"
    blob = encode_password(pw)
    check(len(blob) == 321 - len(pw), "encoded password length")
    check(all(ch.isalnum() for ch in blob), "encoded password charset")
    rev = pw[::-1]
    fifth_positions = [i for i in range(1, len(blob) + 1) if i % 5 == 0][: len(pw)]
    check(
        [blob[pos - 1] for pos in fifth_positions] == list(rev),
        "reversed password placement at every fifth position",
    )
    check(blob[122] == "0", "length tens digit at position 123")
    check(blob[288] == str(len(pw) % 10), "length units digit at position 289")

    check(
        parse_port_specs(["1,3-5,lag1,lag2-lag3"]) == {0, 2, 3, 4, 24, 25, 26},
        "port/LAG spec expansion",
    )
    try:
        parse_port_specs(["25"])
    except ToolError:
        pass
    else:
        raise ToolError("selftest failed: bare port 25 was accepted")

    vlan_fixture = (
        '<table><tr><td class="font-4" ><div align=center>20</div></td>'
        '<td class="font-4" ><div align=center>IOT</div></td>'
        '<td class="font-4" ><div align=center>Static</div></td></tr></table>'
    )
    check(
        parse_vlans(vlan_fixture) == [{"vid": 20, "name": "IOT", "type": "Static"}],
        "VLAN table parsing",
    )

    parts = ['<input type="hidden" name="XSSID" value="TOKEN">']
    for idx in range(32):
        parts.append(
            '<input type="hidden" name="vlanMode_%d" value="0">' % idx
        )
        for val in range(4):
            checked = " checked" if val == (idx % 4) else ""
            parts.append(
                '<input type="radio" name="membership_%d" value="%d"%s>'
                % (idx, val, checked)
            )
    token, current, modes = parse_membership_page("".join(parts))
    check(token == "TOKEN", "membership XSSID parsing")
    check(len(current) == 32 and current[0] == 0 and current[3] == 3, "membership parsing")
    check(len(modes) == 32, "vlanMode parsing")

    script = os.path.abspath(__file__)
    env = dict(os.environ)
    for key in (
        "ZYXEL_PASSWORD",
        "ZYXEL_PASSWORD_FILE",
        "ZYXEL_HOST",
        "ZYXEL_BASE_URL",
        "ZYXEL_USER",
        "ZYXEL_TIMEOUT",
        "ZYXEL_ENV_FILE",
    ):
        env.pop(key, None)
    dry_runs = [
        ["vlan-add", "20", "--name", "IOT"],
        ["vlan-rename", "20", "--name", "NEW"],
        ["vlan-delete", "3333"],
        ["vlan-set-members", "20", "--tagged", "1-2", "--forbidden-rest"],
        ["port-tag", "5", "2000"],
        ["port-config", "5", "--name", "TEST", "--disable"],
        ["config-save"],
        ["config-save", "--backup"],
    ]
    for command in dry_runs:
        proc = subprocess.run(
            [
                sys.executable,
                script,
                "--no-env-file",
                "--base-url",
                "http://127.0.0.1:9",
            ]
            + command,
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
        check(
            proc.returncode == 0 and "dry-run" in proc.stdout.lower(),
            "offline dry-run failed for %s (rc=%s stderr=%s)"
            % (" ".join(command), proc.returncode, proc.stderr.strip()),
        )
    print("selftest: ok (encoder, port specs, HTML parsers, offline dry-run does not touch network)")


# ---------- CLI ----------

def add_connection_args(parser, suppress_defaults=False):
    def d(value):
        return argparse.SUPPRESS if suppress_defaults else value

    parser.add_argument(
        "--host",
        default=d(None),
        metavar="HOST",
        help="switch IP/hostname for https://<host> (else env/.env ZYXEL_HOST)",
    )
    parser.add_argument(
        "--base-url",
        default=d(None),
        help="full base URL override, e.g. https://192.0.2.10 (else env/.env ZYXEL_BASE_URL)",
    )
    parser.add_argument(
        "--user",
        default=d(None),
        help="web UI username (else env/.env ZYXEL_USER; default: %s)" % DEFAULT_USER,
    )
    parser.add_argument(
        "--password-file",
        default=d(None),
        help="file containing the password (else env/.env ZYXEL_PASSWORD_FILE, then env/.env ZYXEL_PASSWORD; '-' reads stdin)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=d(None),
        metavar="SECONDS",
        help="HTTP timeout in seconds (else env/.env ZYXEL_TIMEOUT; default: 15)",
    )
    parser.add_argument(
        "--env-file",
        default=d(None),
        metavar="PATH",
        help="load ZYXEL_* settings from PATH (default: .env in cwd if present, or env ZYXEL_ENV_FILE)",
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        default=d(False),
        help="do not load .env / ZYXEL_ENV_FILE automatically",
    )


def add_apply_flags(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--apply",
        action="store_true",
        help="perform the change (default without it is dry-run: print plan, send nothing)",
    )
    group.add_argument(
        "--dry-run",
        action="store_true",
        help="explicitly print the plan and send nothing (default)",
    )


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    add_connection_args(common, suppress_defaults=False)
    subcommon = argparse.ArgumentParser(add_help=False)
    add_connection_args(subcommon, suppress_defaults=True)

    epilog = """\
Environment / .env:
  Connection settings can come from the process environment or a .env file
  (ZYXEL_HOST, ZYXEL_BASE_URL, ZYXEL_USER, ZYXEL_PASSWORD_FILE,
  ZYXEL_PASSWORD, ZYXEL_TIMEOUT). A .env in the current directory is loaded
  automatically unless --no-env-file is passed; --env-file PATH overrides the
  path. Precedence: CLI flags > process environment > .env.

When to use: configure VLANs, port/LAG VLAN memberships and save config on
Zyxel GS1900-series switches when only their HTTPS web UI is available, instead
of writing ad-hoc scramble/cookie/dispatcher scripts.

Side effects: vlan-add, vlan-rename, vlan-delete, vlan-set-members, port-tag,
port-config and config-save change the switch. They print a plan and send
NOTHING unless --apply is passed. Dry-run is fully offline: it sends no requests
and needs no password. Read-only commands (vlans, vlan-members, ports) log in
and send GET requests only.
config-download asks the switch to export a configuration file and downloads
it; it does not modify the switch configuration.
Passwords and login blobs are never printed or echoed.

Protocol quirks handled:
  * Login POSTs username, scrambled password (GS1900 321-len(pw) scramble,
    reversed password at every 5th char, length digits at 123 and 289) and
    waits ~0.5s before authId/login_chk; the tool retries Not Auth races.
  * Each form POST sends back the page's hidden XSSID token.
  * VLAN add (cmd=1285) treats the name as a prefix and appends the VLAN ID;
    vlan-add renames to the exact requested name afterwards and verifies.
  * VLAN delete uses GET cmd=1289&_del=VID, refuses the default VLAN, and
    verifies that the VLAN is gone from a fresh VLAN table read.
  * Memberships: indexes 0-23 = port1-port24, 24-31 = lag1-lag8;
    codes 0=Excluded, 1=Forbidden, 2=Tagged, 3=Untagged. Port lists accept
    comma/range syntax: 1,3-5,lag1,lag2-lag3. Bare 25-32 is rejected.
  * vlan-set-members always reads current memberships first, merges explicit
    assignments (and optional --forbidden-rest/--excluded-rest), leaves the
    rest unchanged by default, then reads back all 32 states to verify.
  * port-tag is a convenience wrapper around the same read-modify-write for a
    single port/LAG on one VLAN: it sets that slot to Tagged(2) and leaves the
    port's other VLAN memberships, untagged VLAN and PVID untouched.
  * port-config edits a port's name/state/speed/duplex/flow control: it opens
    the edit form (GET cmd=768 for XSSID, POST cmd=769 with port=N), sends
    POST cmd=770 with the merged values, then reopens the form and verifies
    every field.
  * config-save uses the web UI's top-bar Save action, GET cmd=6 (an unusual
    side-effecting GET with no XSSID); success is the switch's saved response
    page, since startup-config cannot be read back through this API.
  * config-save --backup additionally copies running-config to the switch's
    backup configuration via File Management (GET cmd=5898 for XSSID,
    POST cmd=5899 with srcFile=1, dstFile=3).
  * config-download submits the HTTP backup form (GET cmd=5901 for XSSID,
    POST cmd=5902 with upmethod=1 and type=1/2/3), follows the returned
    /tmp/*.cfg download link with the same session and returns the exact bytes.
  * TLS is accepted with a self-signed certificate (verification disabled).

Examples:
  zyxel-gs1900 --env-file ~/.config/zyxel.env vlans --json
  zyxel-gs1900 --host 192.0.2.10 --password-file ~/.switch.pw vlans --json
  zyxel-gs1900 --host 192.0.2.10 ports --json
  zyxel-gs1900 --host 192.0.2.10 port-config 5 --name TEST --disable --speed 100m --duplex full --flow-control enable --apply
  zyxel-gs1900 --host 192.0.2.10 vlan-members 20
  zyxel-gs1900 --host 192.0.2.10 vlan-add 20 --name IOT --apply
  zyxel-gs1900 --host 192.0.2.10 vlan-rename 20 --name IOT-2 --apply
  zyxel-gs1900 --host 192.0.2.10 vlan-delete 20 --apply
  zyxel-gs1900 --host 192.0.2.10 vlan-set-members 20 --tagged 1-4,lag1 --untagged 5 --forbidden-rest --apply
  zyxel-gs1900 --host 192.0.2.10 port-tag 5 2000 --apply
  zyxel-gs1900 --host 192.0.2.10 config-save --apply
  zyxel-gs1900 --host 192.0.2.10 config-save --backup --apply
  zyxel-gs1900 --host 192.0.2.10 config-download --type startup --output startup.cfg
  zyxel-gs1900 selftest
"""
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Manage VLANs, memberships and saved configuration on Zyxel GS1900 "
            "switches via their HTTPS web UI (dispatcher.cgi). Read-only commands "
            "list state; mutating commands are dry-run plans unless --apply is given."
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    parser.add_argument("--version", action="version", version="%s %s" % (PROG, __version__))
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser(
        "vlans",
        parents=[subcommon],
        help="list VLANs (VID, name, type); read-only",
        description="List VLANs on the switch (read-only GET cmd=1283).",
    )
    p.add_argument("--json", action="store_true", help="emit JSON array")
    p.set_defaults(func=do_vlans)

    p = sub.add_parser(
        "ports",
        parents=[subcommon],
        help="list ports with name, state, link, speed, duplex and flow control; read-only",
        description=(
            "List all physical ports and their current name, administrative state, "
            "link status, speed, duplex and flow control (read-only GET cmd=768)."
        ),
    )
    p.add_argument("--json", action="store_true", help="emit JSON array")
    p.set_defaults(func=do_ports)

    p = sub.add_parser(
        "vlan-add",
        parents=[subcommon],
        help="add a VLAN and force its name to the exact requested value",
        description=(
            "Add a VLAN (mutating). GS1900 cmd=1285 appends the VID to the supplied "
            "name, so the tool renames it afterwards to the exact name and verifies."
        ),
    )
    p.add_argument("vid", type=vlan_id_arg, help="VLAN ID 1-4094")
    p.add_argument("--name", required=True, help="exact VLAN name (1-32 chars)")
    add_apply_flags(p)
    p.set_defaults(func=do_vlan_add)

    p = sub.add_parser(
        "vlan-rename",
        parents=[subcommon],
        help="rename an existing VLAN and verify it",
        description="Rename an existing VLAN (mutating; cmd=1286/cmd=1287), then read back and verify.",
    )
    p.add_argument("vid", type=vlan_id_arg, help="VLAN ID 1-4094")
    p.add_argument("--name", required=True, help="new exact VLAN name (1-32 chars)")
    add_apply_flags(p)
    p.set_defaults(func=do_vlan_rename)

    p = sub.add_parser(
        "vlan-delete",
        parents=[subcommon],
        help="delete an existing VLAN and verify it is gone",
        description=(
            "Delete an existing VLAN (mutating; dry-run unless --apply is given). "
            "Refuses default VLANs, then verifies disappearance from a fresh VLAN "
            "table read. Deletion is destructive and cannot be undone by this tool."
        ),
    )
    p.add_argument("vid", type=vlan_id_arg, help="VLAN ID 1-4094")
    add_apply_flags(p)
    p.set_defaults(func=do_vlan_delete)

    p = sub.add_parser(
        "vlan-members",
        parents=[subcommon],
        help="show the 32 membership states (ports 1-24, LAG1-8) of one VLAN",
        description=(
            "Show the 32 membership states of a VLAN (read-only GET cmd=1293). "
            "States: 0=Excluded, 1=Forbidden, 2=Tagged, 3=Untagged."
        ),
    )
    p.add_argument("vid", type=vlan_id_arg, help="VLAN ID 1-4094")
    p.add_argument("--json", action="store_true", help="emit JSON object")
    p.set_defaults(func=do_vlan_members)

    p = sub.add_parser(
        "vlan-set-members",
        parents=[subcommon],
        help="safely merge VLAN membership changes and verify readback",
        description=(
            "Read-modify-write VLAN memberships (mutating). Explicit --tagged/"
            "--untagged/--excluded/--forbidden assignments are merged onto current "
            "memberships; unspecified interfaces are preserved unless "
            "--forbidden-rest or --excluded-rest is given. Reads back all 32 states."
        ),
    )
    p.add_argument("vid", type=vlan_id_arg, help="VLAN ID 1-4094")
    p.add_argument(
        "--tagged",
        action="append",
        default=[],
        metavar="PORTS",
        help="interfaces to make Tagged(2), e.g. 1-4,lag1 (repeatable)",
    )
    p.add_argument(
        "--untagged",
        action="append",
        default=[],
        metavar="PORTS",
        help="interfaces to make Untagged(3), e.g. 5,6",
    )
    p.add_argument(
        "--excluded",
        action="append",
        default=[],
        metavar="PORTS",
        help="interfaces to make Excluded(0)",
    )
    p.add_argument(
        "--forbidden",
        action="append",
        default=[],
        metavar="PORTS",
        help="interfaces to make Forbidden(1)",
    )
    rest = p.add_mutually_exclusive_group()
    rest.add_argument(
        "--forbidden-rest",
        action="store_true",
        help="set every interface not explicitly listed to Forbidden(1)",
    )
    rest.add_argument(
        "--excluded-rest",
        action="store_true",
        help="set every interface not explicitly listed to Excluded(0)",
    )
    rest.add_argument(
        "--preserve-rest",
        action="store_true",
        help="keep current states for interfaces not explicitly listed (default)",
    )
    add_apply_flags(p)
    p.set_defaults(func=do_vlan_set_members)

    p = sub.add_parser(
        "port-tag",
        parents=[subcommon],
        help="tag one VLAN on a single port/LAG without touching its untagged VLAN",
        description=(
            "Add a tagged VLAN membership to one interface via the same read-modify-write "
            "as vlan-set-members (mutating; dry-run unless --apply is given). Useful for a "
            "port that currently carries untagged traffic: the existing untagged VLAN/PVID "
            "and all other memberships are preserved; only VLAN VID becomes Tagged(2) on "
            "that port."
        ),
    )
    p.add_argument(
        "port",
        metavar="PORT",
        help="single interface: port number 1-24, portN, lagN or lN",
    )
    p.add_argument("vid", type=vlan_id_arg, help="VLAN ID 1-4094")
    add_apply_flags(p)
    p.set_defaults(func=do_port_tag)

    p = sub.add_parser(
        "port-config",
        parents=[subcommon],
        help="configure port name, enable/disable, speed, duplex and flow control",
        description=(
            "Configure a single physical port via the port edit form (cmd=769/cmd=770; "
            "mutating; dry-run unless --apply is given). Only the options passed are "
            "changed; all other fields are preserved. Values are verified by reopening "
            "the edit form and comparing every field."
        ),
    )
    p.add_argument("port", type=port_number_arg, help="physical port number 1-24")
    p.add_argument(
        "--name",
        metavar="NAME",
        help="port description/name (max 32 chars; empty string clears it)",
    )
    state_group = p.add_mutually_exclusive_group()
    state_group.add_argument(
        "--state",
        choices=("enable", "disable"),
        help="administratively enable or disable the port",
    )
    state_group.add_argument(
        "--enable",
        dest="state",
        action="store_const",
        const="enable",
        help="administratively enable the port",
    )
    state_group.add_argument(
        "--disable",
        dest="state",
        action="store_const",
        const="disable",
        help="administratively disable the port",
    )
    p.add_argument(
        "--speed",
        choices=("auto", "10m", "100m", "1000m"),
        help="port speed (default: unchanged)",
    )
    p.add_argument(
        "--duplex",
        choices=("auto", "full", "half"),
        help="duplex mode (default: unchanged)",
    )
    p.add_argument(
        "--flow-control",
        dest="flow_control",
        choices=("enable", "disable"),
        help="flow control (default: unchanged)",
    )
    add_apply_flags(p)
    p.set_defaults(func=do_port_config)

    p = sub.add_parser(
        "config-save",
        parents=[subcommon],
        help="persist running-config to startup-config (and optionally backup-config)",
        description=(
            "Persist running configuration to startup configuration via the web UI "
            "Save action, GET cmd=6 (mutating; dry-run unless --apply). With --backup "
            "also copies running-config to the switch's backup configuration via "
            "POST cmd=5899 (srcFile=1, dstFile=3)."
        ),
    )
    p.add_argument(
        "--backup",
        action="store_true",
        help="also copy running-config to the switch's backup configuration",
    )
    add_apply_flags(p)
    p.set_defaults(func=do_config_save)

    p = sub.add_parser(
        "config-download",
        parents=[subcommon],
        help="download running, startup or backup configuration (e.g. for backups)",
        description=(
            "Download a configuration file from the switch via the HTTP backup form "
            "(cmd=5901/cmd=5902), following the switch's temporary /tmp/*.cfg link. "
            "Does not modify the switch configuration. Default writes to stdout; use "
            "--output PATH to write a file."
        ),
    )
    p.add_argument(
        "--type",
        choices=("running", "startup", "backup"),
        default="running",
        help="configuration to download (default: running)",
    )
    p.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="write configuration bytes to PATH instead of stdout ('-' for stdout)",
    )
    p.set_defaults(func=do_config_download)

    p = sub.add_parser(
        "selftest",
        parents=[subcommon],
        help="run offline unit checks (encoder, parsers, dry-run no-network)",
        description="Run offline unit checks for password encoding, port specs, HTML parsers and dry-run behaviour.",
    )
    p.set_defaults(func=run_selftest)

    return parser


def do_vlans(args):
    sw = make_switch(args)
    sw.login()
    rows = fetch_vlans(sw)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print("VID\tNAME\tTYPE")
    for row in rows:
        print("%d\t%s\t%s" % (row["vid"], row["name"], row["type"]))


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        load_env_file(
            getattr(args, "env_file", None), getattr(args, "no_env_file", False)
        )
        args.func(args)
    except ToolError as exc:
        print("%s: %s" % (PROG, exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("%s: interrupted" % PROG, file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
