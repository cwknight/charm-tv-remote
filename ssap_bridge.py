#!/usr/bin/env python3
"""Charm TV Remote — SSAP bridge for LG webOS TVs.

A small, dependency-free (Python standard library only) bridge that lets the
Charm TV Remote client control an LG webOS TV:

  * It speaks SSAP — LG's WebSocket control protocol — to the TV on port 3001
    (secure WebSocket; webOS presents a self-signed certificate).
  * It reaches the TV through the Muse Home Link proxy: an HTTP CONNECT
    proxy that tunnels from wherever this script runs into the home network.
    The proxy URL comes from the HTTPS_PROXY environment variable, with the
    port replaced by 3129 (the Home Link tunnel port).
  * It exposes a tiny local HTTP API (bound to 127.0.0.1) that the Charm
    client's server side calls:

        GET  /status            foreground app, volume, inputs, installed apps
        POST /key    {"name": "ENTER"}     one remote button (allowlisted)
        POST /launch {"id": "youtube.leanback.v4"}
        POST /power  {"on": false}         turn off (on = Wake-on-LAN, below)
        GET  /usage                        optional: viewing-time feed for ranking

  * Directional/select buttons do NOT travel over the main SSAP channel.
    webOS hands out a separate "pointer input socket"; button presses are
    plain-text frames ("type:button\nname:ENTER\n\n") on that socket. The
    pointer socket needs its own pairing whose manifest asks for the
    CONTROL_MOUSE_AND_KEYBOARD permission, so this bridge keeps TWO paired
    identities: one for control/status calls, one for the pointer socket.

First run:  python3 ssap_bridge.py --pair
    Registers both identities. The TV shows a pairing prompt for each one —
    accept both with the TV remote. The returned client-keys are saved to the
    key files below (mode 0600). Later runs re-register silently with the
    stored keys and never prompt again.

Power-on: SSAP is unreachable while the TV is in standby, and a Wake-on-LAN
magic packet is a LAN broadcast that cannot cross the Home Link proxy. If
TV_MAC is set, POST /power {"on": true} shells out to the command in
WOL_COMMAND (run it on, or via, a machine that lives on the home LAN — see
the README's setup guide; a Tailscale-connected home PC works well).
"""

import base64
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# --------------------------------------------------------------------------
# Configuration — environment variables, with placeholder defaults.
# --------------------------------------------------------------------------
TV_IP = os.environ.get("TV_IP", "192.168.1.50")          # your TV's LAN address
TV_PORT = int(os.environ.get("TV_PORT", "3001"))         # SSAP secure port
TV_MAC = os.environ.get("TV_MAC", "")                    # for Wake-on-LAN
WOL_COMMAND = os.environ.get("WOL_COMMAND", "")          # e.g. "wakeonlan {mac}"
BRIDGE_HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
BRIDGE_PORT = int(os.environ.get("BRIDGE_PORT", "8773"))
BRIDGE_TOKEN = os.environ.get("BRIDGE_TOKEN", "")        # optional shared secret
HERE = os.path.dirname(os.path.abspath(__file__))
CONTROL_KEYFILE = os.environ.get(
    "CONTROL_KEYFILE", os.path.join(HERE, "ssap-control-key.json"))
POINTER_KEYFILE = os.environ.get(
    "POINTER_KEYFILE", os.path.join(HERE, "ssap-pointer-key.json"))
USAGE_FEED = os.environ.get("USAGE_FEED", "")            # optional JSON feed

# Buttons the bridge will send. Tap-only, deliberately small: no color
# buttons, no text input. Names are webOS pointer-socket button names.
KEY_ALLOWLIST = {
    "UP", "DOWN", "LEFT", "RIGHT", "ENTER", "BACK", "HOME", "EXIT",
    "MENU", "PLAY", "PAUSE", "REWIND", "FASTFORWARD",
}


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# --------------------------------------------------------------------------
# Home Link proxy: HTTPS_PROXY with the port swapped to 3129.
# --------------------------------------------------------------------------
def proxy_parts():
    url = os.environ.get("HTTPS_PROXY", "")
    if not url:
        raise RuntimeError(
            "HTTPS_PROXY is not set. The bridge reaches the TV through the "
            "Muse Home Link proxy; run it where that proxy is configured.")
    p = urlparse(url)
    auth = None
    if p.username:
        auth = base64.b64encode(
            f"{p.username}:{p.password or ''}".encode()).decode()
    return p.hostname, 3129, auth


def connect_tunnel(host, port):
    """Open a TCP connection to host:port through the Home Link CONNECT
    proxy and return the plain socket (TLS is layered on by the caller)."""
    phost, pport, auth = proxy_parts()
    s = socket.create_connection((phost, pport), timeout=30)
    req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if auth:
        req += f"Proxy-Authorization: Basic {auth}\r\n"
    s.sendall((req + "\r\n").encode())
    b = b""
    while b"\r\n\r\n" not in b:
        c = s.recv(4096)
        if not c:
            raise ConnectionError("proxy closed during CONNECT")
        b += c
    if b" 200 " not in b.split(b"\r\n")[0]:
        raise ConnectionError(f"CONNECT refused: {b.splitlines()[0]!r}")
    return s


def ws_handshake(sock, host, port, path="/"):
    """Layer TLS (for wss) and perform the WebSocket upgrade on an already
    tunneled socket. Returns (socket, leftover_bytes_after_headers)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False          # webOS uses a self-signed certificate
    ctx.verify_mode = ssl.CERT_NONE
    sock = ctx.wrap_socket(sock, server_hostname=host)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    ).encode())
    b = b""
    while b"\r\n\r\n" not in b:
        c = sock.recv(4096)
        if not c:
            raise ConnectionError("handshake closed")
        b += c
    if b"101" not in b.split(b"\r\n")[0]:
        raise ConnectionError(f"WebSocket handshake failed: {b.splitlines()[0]!r}")
    return sock, b.split(b"\r\n\r\n", 1)[1]


def ws_send_text(sock, text):
    d = text.encode()
    m = os.urandom(4)
    h = bytearray([0x81])
    n = len(d)
    if n < 126:
        h.append(0x80 | n)
    elif n < 65536:
        h.append(0x80 | 126)
        h += struct.pack(">H", n)
    else:
        h.append(0x80 | 127)
        h += struct.pack(">Q", n)
    sock.sendall(bytes(h) + m + bytes(x ^ m[i % 4] for i, x in enumerate(d)))


class WSConnection:
    """Minimal WebSocket client: masked text frames out, JSON messages in,
    ping -> pong, exactly what SSAP needs and nothing more."""

    def __init__(self, sock, leftover=b""):
        self.s = sock
        self.buf = leftover

    def send_json(self, obj):
        ws_send_text(self.s, json.dumps(obj))

    def recv_json(self, timeout=20):
        self.s.settimeout(timeout)
        while True:
            b = self.buf
            if len(b) >= 2:
                op = b[0] & 0x0F
                ln = b[1] & 0x7F
                off = 2
                if ln == 126 and len(b) >= 4:
                    ln = struct.unpack(">H", b[2:4])[0]
                    off = 4
                elif ln == 127 and len(b) >= 10:
                    ln = struct.unpack(">Q", b[2:10])[0]
                    off = 10
                if isinstance(ln, int) and len(b) >= off + ln:
                    pl = b[off:off + ln]
                    self.buf = b[off + ln:]
                    if op == 9:      # ping -> pong
                        m = os.urandom(4)
                        self.s.sendall(bytes([0x8A, 0x80 | len(pl)]) + m +
                                       bytes(x ^ m[i % 4] for i, x in enumerate(pl)))
                        continue
                    if op in (1, 2):
                        return json.loads(pl.decode(errors="replace"))
                    if op == 8:
                        raise ConnectionError("closed by peer")
            c = self.s.recv(65536)
            if not c:
                raise ConnectionError("socket closed")
            self.buf += c

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Pairing manifests. Registration is how webOS grants a client-key; the
# manifest declares which permissions that identity may use.
# --------------------------------------------------------------------------
def _manifest(app_id, app_name, permissions):
    return {
        "manifestVersion": 1, "appVersion": "1.0",
        "appId": app_id, "vendorId": "com.example",
        "localizedAppNames": {"": app_name},
        "localizedVendorNames": {"": "Example"},
        "permissions": permissions,
        # Any unique hex string; it identifies this client software build.
        "serial": "0123456789abcdeffedcba9876543210",
        "signatures": [{"signatureVersion": 1, "signature": "eyJhbGdvcml6aA=="}],
    }


CONTROL_MANIFEST = _manifest(
    "com.example.charmremote", "Charm TV Remote",
    ["LAUNCH", "CLOSE", "CONTROL_AUDIO", "CONTROL_DISPLAY", "CONTROL_POWER",
     "READ_APP_STATUS", "READ_CURRENT_CHANNEL", "READ_INPUT_DEVICE_LIST",
     "READ_NETWORK_STATE", "READ_RUNNING_APPS", "READ_TV_CHANNEL_LIST",
     "READ_UPDATE_INFO"])

POINTER_MANIFEST = _manifest(
    "com.example.charmremote.pointer", "Charm TV Remote (pointer)",
    ["CONTROL_INPUT_MEDIA_PLAYBACK", "CONTROL_INPUT_TV",
     "CONTROL_MOUSE_AND_KEYBOARD", "READ_APP_STATUS"])


def load_key(path):
    try:
        with open(path) as f:
            return json.load(f)["client_key"]
    except Exception:
        return None


def save_key(path, key):
    with open(path, "w") as f:
        json.dump({"client_key": key}, f)
    os.chmod(path, 0o600)


class SSAPClient:
    """One registered SSAP session to the TV over the main control channel."""

    def __init__(self, manifest, keyfile):
        self.manifest = manifest
        self.keyfile = keyfile
        self.n = 0
        self.ws = None

    def connect(self):
        sock = connect_tunnel(TV_IP, TV_PORT)
        sock, leftover = ws_handshake(sock, TV_IP, TV_PORT)
        self.ws = WSConnection(sock, leftover)
        return self

    def register(self, deadline_s=240):
        """Register with the stored key if there is one (silent), otherwise
        pair fresh: the TV shows a prompt and returns a new client-key,
        which is saved. Returns (client_key, prompt_was_shown)."""
        payload = {"forcePairing": False, "pairingType": "PROMPT",
                   "manifest": self.manifest}
        key = load_key(self.keyfile)
        if key:
            payload["client-key"] = key
        self.ws.send_json({"type": "register", "id": "register_0",
                           "payload": payload})
        deadline = time.time() + deadline_s
        prompted = False
        while time.time() < deadline:
            try:
                msg = self.ws.recv_json(timeout=20)
            except socket.timeout:
                continue
            if msg.get("id") != "register_0":
                continue
            if msg.get("type") == "response":
                prompted = True   # pairing prompt is on the TV screen
            elif msg.get("type") == "registered":
                new_key = msg.get("payload", {}).get("client-key") or key
                if new_key and new_key != key:
                    save_key(self.keyfile, new_key)
                return new_key, prompted
            elif msg.get("type") == "error":
                raise RuntimeError(f"register error: {msg.get('payload')}")
        raise TimeoutError("registration did not complete before the deadline")

    def call(self, uri, payload=None, timeout=15):
        self.n += 1
        rid = f"c{self.n}"
        msg = {"id": rid, "type": "request", "uri": uri}
        if payload:
            msg["payload"] = payload
        self.ws.send_json(msg)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                m = self.ws.recv_json(timeout=10)
            except socket.timeout:
                continue
            if m.get("id") == rid:
                if m.get("type") == "error":
                    raise RuntimeError(f"{uri}: {m.get('payload')}")
                return m.get("payload", {})
        raise TimeoutError(f"no response for {uri}")

    def close(self):
        if self.ws:
            self.ws.close()
            self.ws = None


class PointerClient:
    """Button presses via the pointer input socket. Uses the second paired
    identity, because getPointerInputSocket only answers for a manifest
    holding CONTROL_MOUSE_AND_KEYBOARD."""

    def __init__(self):
        self.control = SSAPClient(POINTER_MANIFEST, POINTER_KEYFILE)
        self.sock = None

    def connect(self):
        self.control.connect()
        self.control.register(deadline_s=60)
        pl = self.control.call(
            "ssap://com.webos.service.networkinput/getPointerInputSocket")
        sp = pl.get("socketPath")
        if not sp:
            raise RuntimeError(f"no pointer socketPath in response: {pl}")
        u = urlparse(sp)
        host = u.hostname or TV_IP
        port = u.port or (3001 if u.scheme == "wss" else 3000)
        path = u.path + (("?" + u.query) if u.query else "")
        raw = connect_tunnel(host, port)
        if u.scheme == "wss":
            self.sock, _ = ws_handshake(raw, host, port, path)
        else:
            key = base64.b64encode(os.urandom(16)).decode()
            raw.sendall((
                f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode())
            b = b""
            while b"\r\n\r\n" not in b:
                c = raw.recv(4096)
                if not c:
                    raise ConnectionError("input socket handshake closed")
                b += c
            self.sock = raw
        return self

    def send_button(self, name):
        if name not in KEY_ALLOWLIST:
            raise ValueError(f"button not allowlisted: {name}")
        ws_send_text(self.sock, f"type:button\nname:{name}\n\n")

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.control.close()


# --------------------------------------------------------------------------
# Session management: one control session and one pointer session, created
# lazily and rebuilt once if the TV drops them (TV off, network hiccup).
# --------------------------------------------------------------------------
_lock = threading.Lock()
_control = None
_pointer = None


def get_control():
    global _control
    if _control is None:
        _control = SSAPClient(CONTROL_MANIFEST, CONTROL_KEYFILE).connect()
        _control.register(deadline_s=60)
    return _control


def get_pointer():
    global _pointer
    if _pointer is None:
        _pointer = PointerClient().connect()
    return _pointer


def drop_sessions():
    global _control, _pointer
    for sess in (_control, _pointer):
        try:
            if sess:
                sess.close()
        except Exception:
            pass
    _control = None
    _pointer = None


def with_control(fn):
    with _lock:
        try:
            return fn(get_control())
        except Exception:
            drop_sessions()
            return fn(get_control())


def send_key(name):
    with _lock:
        try:
            get_pointer().send_button(name)
        except Exception:
            drop_sessions()
            get_pointer().send_button(name)


def tv_status():
    def _read(tv):
        fg = tv.call("ssap://com.webos.applicationManager/getForegroundAppInfo")
        try:
            vol = tv.call("ssap://audio/getVolume")
        except Exception:
            vol = {}
        try:
            inputs = tv.call("ssap://tv/getExternalInputList")
        except Exception:
            inputs = {}
        try:
            apps = tv.call("ssap://com.webos.applicationManager/listApps")
        except Exception:
            apps = {}
        return {
            "foreground": fg.get("appId", ""),
            "volume": vol.get("volume"),
            "muted": vol.get("mute"),
            "inputs": [{"id": d.get("appId") or d.get("id"),
                        "label": d.get("label") or d.get("deviceName") or ""}
                       for d in inputs.get("devices", [])],
            "apps": [{"id": a.get("id"), "title": a.get("title") or a.get("id")}
                     for a in apps.get("apps", []) if a.get("id")],
        }
    return with_control(_read)


def tv_launch(app_id):
    return with_control(
        lambda tv: tv.call("ssap://system.launcher/launch", {"id": app_id}))


def tv_power_off():
    return with_control(lambda tv: tv.call("ssap://system/turnOff"))


def tv_power_on():
    if not (TV_MAC and WOL_COMMAND):
        raise RuntimeError(
            "power-on needs Wake-on-LAN: set TV_MAC and WOL_COMMAND "
            "(the command must run where it can reach the home LAN)")
    cmd = WOL_COMMAND.replace("{mac}", TV_MAC)
    subprocess.run(cmd, shell=True, check=True, timeout=30)


def usage_feed():
    if not USAGE_FEED:
        return {"apps": {}}
    with open(USAGE_FEED) as f:
        return json.load(f)


# --------------------------------------------------------------------------
# Local HTTP API.
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log(f"{self.address_string()} {fmt % args}")

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        if not BRIDGE_TOKEN:
            return True
        return self.headers.get("X-Bridge-Token") == BRIDGE_TOKEN

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if not self._authorized():
            return self._reply(403, {"error": "bad token"})
        try:
            if self.path == "/status":
                return self._reply(200, tv_status())
            if self.path == "/usage":
                return self._reply(200, usage_feed())
            return self._reply(404, {"error": "unknown path"})
        except Exception as e:
            return self._reply(502, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        if not self._authorized():
            return self._reply(403, {"error": "bad token"})
        try:
            body = self._body()
            if self.path == "/key":
                name = str(body.get("name", "")).upper()
                if name not in KEY_ALLOWLIST:
                    return self._reply(400, {"error": f"not allowlisted: {name}"})
                send_key(name)
                return self._reply(200, {"ok": True, "key": name})
            if self.path == "/launch":
                app_id = body.get("id")
                if not app_id:
                    return self._reply(400, {"error": "missing id"})
                tv_launch(app_id)
                return self._reply(200, {"ok": True, "launched": app_id})
            if self.path == "/power":
                if body.get("on"):
                    tv_power_on()
                else:
                    tv_power_off()
                return self._reply(200, {"ok": True})
            return self._reply(404, {"error": "unknown path"})
        except Exception as e:
            return self._reply(502, {"error": f"{type(e).__name__}: {e}"})


def pair():
    """First-run pairing for both identities. Watch the TV and accept."""
    for manifest, keyfile, label in (
            (CONTROL_MANIFEST, CONTROL_KEYFILE, "control"),
            (POINTER_MANIFEST, POINTER_KEYFILE, "pointer")):
        client = SSAPClient(manifest, keyfile).connect()
        print(f"Registering the {label} identity — if the TV shows a "
              f"pairing prompt, accept it.", flush=True)
        _, prompted = client.register()
        print(f"{label}: registered (prompt shown: {prompted}); "
              f"key saved to {keyfile}", flush=True)
        client.close()
    print("Pairing complete. Start the bridge with: "
          "python3 ssap_bridge.py", flush=True)


def main():
    if "--pair" in sys.argv:
        pair()
        return
    server = ThreadingHTTPServer((BRIDGE_HOST, BRIDGE_PORT), Handler)
    log(f"Charm TV Remote bridge listening on {BRIDGE_HOST}:{BRIDGE_PORT} "
        f"(TV {TV_IP}:{TV_PORT} via Home Link proxy)")
    server.serve_forever()


if __name__ == "__main__":
    main()
