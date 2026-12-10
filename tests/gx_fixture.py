"""A local HTTPS and MQTT/WebSocket peer for OctoViCon integration tests."""
import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import shutil
import signal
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
import getpass, os, runpy, socket, sys
from pathlib import Path
source, port, interactive, *args = sys.argv[1:]
resolve = socket.getaddrinfo
def loopback(host, service, *args, **kwargs):
    if host in ("localhost", "public.example.org", "wrong.local"):
        host = "8.8.8.8" if host == "public.example.org" else "127.0.0.1"
        if service == 443:
            service = int(port)
    return resolve(host, service, *args, **kwargs)
socket.getaddrinfo = loopback
connect = socket.socket.connect
def local_connect(sock, address):
    # Present public DNS records for the public-host policy test; all actual I/O is local.
    if isinstance(address, tuple) and address[0] == "8.8.8.8":
        address = ("127.0.0.1", int(port))
    return connect(sock, address)
socket.socket.connect = local_connect
if interactive == "yes":
    sys.stdin.isatty = lambda: True
def password(prompt):
    Path(os.environ["HOME"], "password-requested").touch()
    return "fixture-password"
getpass.getpass = password
sys.path.insert(0, str(Path(source).resolve().parent))
sys.argv = [source, *args]
runpy.run_path(source, run_name="__main__")
"""


class GXHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            # TLS certificate inspection closes the socket before an HTTP request.
            pass

    def log_message(self, *args):
        pass

    def reply(self, status, headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if status != 101:
            self.send_header("Content-Length", "0")
        self.end_headers()

    def record(self):
        self.server.requests.append((self.connection.cert_number, self.command, self.path,
                                     self.headers.get("Cookie")))

    def do_POST(self):
        self.record()
        self.server.posts += 1
        data = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path != "/auth/login.php?page=/" or data != {
            "username": ["remoteconsole"], "password": ["fixture-password"]
        }:
            self.reply(403)
            return
        self.reply(302, [("Set-Cookie", COOKIE + "; Path=/; HttpOnly; Secure"), ("Location", "/")])

    def do_GET(self):
        self.record()
        if self.path == "/auth/test.php" and self.server.expired:
            self.reply(302, [("Location", "/login")])
        elif self.path == "/login":
            self.reply(200)
        elif self.headers.get("Cookie") != COOKIE:
            self.reply(403)
        elif self.path == "/auth/test.php":
            if self.server.rotate_after_auth:
                self.server.rotated.set()
            self.reply(200)
        elif self.path == "/websocket-mqtt" and self.headers.get("Sec-WebSocket-Protocol") == "mqtt":
            self.upgrade_mqtt()
        else:
            self.reply(404)

    def client_frame(self):
        # This fixture exchanges only short, unfragmented MQTT binary frames.
        header = self.rfile.read(2)
        if not header:
            raise EOFError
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
            self.server.subscribed.set()
            self.publish(b"system/0/Dc/Pv/Power", b'{"value":731}')
            keepalive = self.client_frame()
            if keepalive[0] != 0x30 or keepalive[4:] != b"R/" + PORTAL + b"/keepalive":
                raise ValueError("Expected Venus full-publish keepalive")
            self.server.keepalive.set()
            if self.server.rotate_after_publish:
                self.server.rotated.set()
                return
            if self.server.second_update:
                if not self.server.next_update.wait(6):
                    raise ValueError("Second publish was not requested")
                self.publish(b"system/0/Dc/Pv/Power", b'{"value":884}')
            self.client_frame()  # Wait for DISCONNECT or socket close.
        except (EOFError, ConnectionError):
            pass  # The client may close the TLS socket when interrupted.
        except Exception as exc:
            self.server.errors.append(str(exc))

    def publish(self, path, payload):
        topic = b"N/" + PORTAL + b"/" + path
        self.mqtt(0x30, len(topic).to_bytes(2, "big") + topic + payload)

HAS_DEPS = importlib.util.find_spec("paho") and shutil.which("openssl")


class GXTestCase(unittest.TestCase):
    """Drive the unmodified CLI against a real local TLS listener."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.cache = self.home / "cache"
        self.pin = self.home / "config/octovicon/trusted-certificates/localhost.sha256"
        self.password = self.home / "password-requested"
        self.status = self.cache / "status.json"
        self.text = self.cache / "conky.txt"
        self.default_ca = None
        self.certs = []
        contexts = []
        for n in range(2):
            key, cert = self.home / f"key{n}.pem", self.home / f"cert{n}.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                            "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,DNS:public.example.org",
                            "-keyout", key, "-out", cert], check=True, capture_output=True)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            contexts.append(tls)
            self.certs.append(cert)

        server = self.server = ThreadingHTTPServer(("127.0.0.1", 0), GXHandler)
        server.posts, server.expired = 0, False
        server.second_update, server.next_update = False, threading.Event()
        server.rotate_after_auth = server.rotate_after_publish = False
        server.requests, server.errors = [], []
        server.keepalive, server.subscribed = threading.Event(), threading.Event()
        server.rotated, server.rotated_handshake = threading.Event(), threading.Event()
        def choose_cert(sock, hostname, context):
            n = int(server.rotated.is_set() or (self.home / "rotate-on-password").exists()
                    and self.password.exists())
            sock.context, sock.cert_number = contexts[n], n
            if n:
                server.rotated_handshake.set()
        contexts[0].set_servername_callback(choose_cert)
        server.socket = contexts[0].wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self.stop_peer, thread)

    def stop_peer(self, thread):
        self.server.shutdown()
        thread.join()
        self.server.server_close()
        self.assertEqual(self.server.errors, [])

    def command(self, *args, interactive=False, host="localhost"):
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"))
        if self.default_ca:
            env["SSL_CERT_FILE"] = str(self.default_ca)
        cmd = [sys.executable, "-c", RUN_CLI, os.environ.get("OCTOVICON_BIN", SOURCE),
               str(self.server.server_port), "yes" if interactive else "no",
               "run", "--host", host, "--cache-dir", self.cache, "--write-interval", "0.2", *args]
        return cmd, env

    def invoke(self, *args, interactive=False, answer="", host="localhost", timeout=10):
        cmd, env = self.command(*args, interactive=interactive, host=host)
        result = subprocess.run(cmd, env=env, input=answer, capture_output=True, text=True, timeout=timeout)
        self.assertNotIn("fixture-password", result.stderr + result.stdout)
        self.assertNotIn("integration-session", result.stderr + result.stdout)
        return result

    def fingerprint(self, n):
        der = ssl.PEM_cert_to_DER_cert(self.certs[n].read_text())
        return hashlib.sha256(der).hexdigest()

    def wait_for_power(self, proc, watts):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stdout, stderr = proc.communicate()
                self.fail(f"Monitor exited early ({proc.returncode}): {stderr + stdout}")
            if self.status.exists() and self.text.exists():
                data = json.loads(self.status.read_text())
                if (data["connection"]["connected"] and data["connection"]["portal_id"] == PORTAL.decode()
                        and data["dashboard"]["power_flow"]["solar_total_power_w"] == watts
                        and f"solar_total_power_w={watts}\n" in self.text.read_text()):
                    return
            time.sleep(0.03)
        self.fail(f"Missing {watts} W in live JSON and text. Server errors: {self.server.errors}")

    def successful_run(self, *flags, interactive=False, answer="", host="localhost"):
        for path in (self.status, self.text):
            path.unlink(missing_ok=True)
        with self.stream(*flags, interactive=interactive, answer=answer, host=host) as proc:
            self.wait_for_power(proc, 731)
        self.assertEqual(proc.returncode, 0, self.logs)

    def accept(self):
        self.successful_run(interactive=True, answer="yes\n")

    @contextlib.contextmanager
    def stream(self, *flags, interactive=False, answer="", host="localhost"):
        cmd, env = self.command(*flags, interactive=interactive, host=host)
        with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                proc.stdin.write(answer)
                proc.stdin.close()
                proc.stdin = None
                yield proc
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                try:
                    stdout, stderr = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    self.fail("Monitor did not stop after Ctrl+C")
                self.logs = stderr + stdout
                self.assertNotIn("fixture-password", self.logs)
                self.assertNotIn("integration-session", self.logs)
