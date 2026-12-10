"""Run the real client against a loopback GX protocol fixture over verified TLS."""
import base64
import hashlib
import importlib.util
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs


SOURCE = Path(__file__).resolve().parents[1] / "src" / "octovicon.py"
COOKIE = "VENUS_SESSION_ID=integration-session"
PORTAL = b"testportal"

# Only replace terminal input and route the GX address to an unprivileged port.
# TLS, HTTP, WebSocket, MQTT and subscription handling use the installed clients.
RUN_CLI = """\
import getpass, runpy, socket, sys
source, port, interactive, *args = sys.argv[1:]
resolve = socket.getaddrinfo
def loopback(host, service, *args, **kwargs):
    if host == "localhost" and int(service) == 443:
        service = int(port)
    return resolve(host, service, *args, **kwargs)
socket.getaddrinfo = loopback
if interactive == "yes":
    sys.stdin.isatty = lambda: True
    getpass.getpass = lambda prompt: "fixture-password"
sys.argv = [source, *args]
runpy.run_path(source, run_name="__main__")
"""


class GXHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if status != 101:
            self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        self.server.posts += 1
        data = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path != "/auth/login.php?page=/" or data != {
            "username": ["remoteconsole"], "password": ["fixture-password"]
        }:
            self.reply(403)
            return
        self.reply(302, [("Set-Cookie", COOKIE + "; Path=/; HttpOnly; Secure"), ("Location", "/")])

    def do_GET(self):
        if self.path == "/auth/test.php" and self.server.expired:
            self.reply(302, [("Location", "/login")])
        elif self.path == "/login":
            self.reply(200)
        elif self.headers.get("Cookie") != COOKIE:
            self.reply(403)
        elif self.path == "/auth/test.php":
            self.reply(200)
        elif self.path == "/websocket-mqtt" and self.headers.get("Sec-WebSocket-Protocol") == "mqtt":
            self.upgrade_mqtt()
        else:
            self.reply(404)

    def client_frame(self):
        # This fixture exchanges only short, unfragmented MQTT binary frames.
        header = self.rfile.read(2)
        if len(header) != 2 or header[0] != 0x82 or not header[1] & 0x80:
            raise ValueError("Expected a masked binary WebSocket frame")
        length = header[1] & 0x7F
        if length >= 126:
            raise ValueError("Unexpectedly large fixture frame")
        mask = self.rfile.read(4)
        return bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(length)))

    def mqtt(self, kind, payload):
        packet = bytes([kind, len(payload)]) + payload
        self.wfile.write(bytes([0x82, len(packet)]) + packet)

    def upgrade_mqtt(self):
        self.close_connection = True
        nonce = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(nonce.encode()).digest()).decode()
        self.reply(101, [("Upgrade", "websocket"), ("Connection", "Upgrade"),
                         ("Sec-WebSocket-Accept", accept), ("Sec-WebSocket-Protocol", "mqtt")])
        self.connection.settimeout(10)
        try:
            if self.client_frame()[0] != 0x10:  # CONNECT
                raise ValueError("Expected MQTT CONNECT")
            self.mqtt(0x20, b"\0\0")  # CONNACK
            sub = self.client_frame()
            if sub[0] != 0x82 or sub[4:] != b"\0\x05N/+/#\0":
                raise ValueError("Expected subscription to N/+/#")
            self.mqtt(0x90, sub[2:4] + b"\0")  # SUBACK
            topic = b"N/" + PORTAL + b"/system/0/Dc/Pv/Power"
            self.mqtt(0x30, len(topic).to_bytes(2, "big") + topic + b'{"value":731}')
            keepalive = self.client_frame()
            if keepalive[0] != 0x30 or keepalive[4:] != b"R/" + PORTAL + b"/keepalive":
                raise ValueError("Expected Venus full-publish keepalive")
            self.server.keepalive.set()
            self.client_frame()  # Stay connected until the monitor stops.
        except Exception as exc:
            self.server.errors.append(str(exc))


class MQTTIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("paho") and shutil.which("openssl"),
                         "requires python3-paho-mqtt and openssl")
    def test_login_stream_and_reuse_saved_session(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            key, cert = home / "key.pem", home / "ca.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                            "-keyout", key, "-out", cert], check=True, capture_output=True)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            server = ThreadingHTTPServer(("127.0.0.1", 0), GXHandler)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            server.posts, server.expired = 0, False
            server.keepalive, server.errors = threading.Event(), []
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with self.subTest("untrusted certificate"):
                    command, env = self.command(home, server, "yes")
                    result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                            capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("certificate verify failed", result.stderr.lower())
                    self.assertEqual(server.posts, 0)
                    self.assertFalse((home / "cache" / "auth.json").exists())
                for interactive in ("yes", "no"):
                    with self.subTest(interactive=interactive):
                        self.run_client(home, cert, server, interactive)
                        self.assertEqual(server.posts, 1)
                with self.subTest("saved session redirects to login"):
                    server.expired = True
                    command, env = self.command(home, server, "no", cert)
                    result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("login required", result.stderr.lower())
                    self.assertEqual(server.posts, 1)
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
            self.assertEqual(server.errors, [])

    def command(self, home, server, interactive, cert=None):
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / "config"))
        args = [sys.executable, "-c", RUN_CLI, os.environ.get("OCTOVICON_BIN", SOURCE),
                str(server.server_port), interactive, "run", "--host", "localhost",
                "--cache-dir", home / "cache", "--write-interval", "0.2"]
        if cert:
            args.extend(["--ca-file", cert])
        return args, env

    def run_client(self, home, cert, server, interactive):
        cache = home / "cache"
        status, text = cache / "status.json", cache / "conky.txt"
        for path in (status, text):
            path.unlink(missing_ok=True)
        server.keepalive.clear()
        args, env = self.command(home, server, interactive, cert)
        with subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                deadline = time.monotonic() + 12
                while proc.poll() is None and time.monotonic() < deadline:
                    if server.keepalive.is_set() and text.exists() and "solar_total_power_w=731\n" in text.read_text():
                        break
                    time.sleep(0.05)
                else:
                    self.fail(f"Live data missing. GX errors: {server.errors}")
                data = json.loads(status.read_text())
                self.assertTrue(data["connection"]["connected"])
                self.assertEqual(data["connection"]["portal_id"], PORTAL.decode())
                self.assertEqual(data["dashboard"]["power_flow"]["solar_total_power_w"], 731)
                self.assertEqual((cache / "auth.json").stat().st_mode & 0o777, 0o600)
            finally:
                proc.terminate()
                try:
                    _, log = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    self.fail("Monitor did not terminate")
                self.assertEqual(proc.returncode, 0, log)
                self.assertNotIn("fixture-password", log)
                self.assertNotIn("integration-session", log)
