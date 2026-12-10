"""Check trust before transmitting credentials on every real TLS connection."""
import json
import subprocess
import sys
import unittest

from gx_fixture import GXTestCase, HAS_DEPS, SOURCE


@unittest.skipUnless(HAS_DEPS, "requires python3-paho-mqtt and openssl")
class TrustTests(GXTestCase):
    def test_initial_unattended_and_declined_prompt_send_nothing(self):
        unattended = self.invoke(answer="yes\n")
        self.assertNotEqual(unattended.returncode, 0, unattended.stderr)
        for answer in ("no\n", ""):
            with self.subTest(answer=answer):
                result = self.invoke(interactive=True, answer=answer)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                display = (result.stderr + result.stdout).replace(":", "").lower()
                self.assertIn(self.fingerprint(0), display)
                self.assertFalse(self.pin.exists())
                self.assertFalse(self.password.exists())
                self.assertEqual(self.server.requests, [])

    def test_accepts_fingerprint_and_reuses_without_input(self):
        self.accept()
        self.assertEqual(self.pin.read_text().strip(), self.fingerprint(0))
        self.assertEqual(self.pin.stat().st_mode & 0o777, 0o600)
        self.password.unlink()
        self.successful_run()
        self.assertFalse(self.password.exists())
        self.assertEqual(self.server.posts, 1)
        self.assertEqual(json.loads(self.status.read_text())["dashboard"]["power_flow"]["solar_total_power_w"], 731)

    def test_only_explicit_interactive_confirmation_replaces_a_changed_pin(self):
        self.accept()
        self.password.unlink()
        self.server.requests.clear()
        self.server.rotated.set()
        for flags, interactive, answer in (
            ([], True, "yes\n"), (["--insecure"], True, "yes\n"),
            (["--trust-new-certificate"], False, "yes\n"),
            (["--trust-new-certificate"], True, "no\n"),
        ):
            with self.subTest(flags=flags, interactive=interactive, answer=answer):
                result = self.invoke(*flags, interactive=interactive, answer=answer)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.pin.read_text().strip(), self.fingerprint(0))
                self.assertFalse(self.password.exists())
                self.assertEqual(self.server.requests, [])
        self.successful_run("--trust-new-certificate", interactive=True, answer="yes\n")
        display = self.logs.replace(":", "").lower()
        for index in (0, 1):
            self.assertIn(self.fingerprint(index), display)
        self.assertEqual(self.pin.read_text().strip(), self.fingerprint(1))
        self.assertTrue(self.password.exists())
        self.assertEqual(self.server.posts, 2)

    def test_changed_certificate_before_login_cannot_receive_password(self):
        (self.home / "rotate-on-password").touch()
        result = self.invoke(interactive=True, answer="yes\n")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.server.rotated_handshake.is_set(), result.stderr)
        self.assertTrue(self.password.exists())
        self.assertEqual(self.server.requests, [])

    def test_changed_certificate_before_websocket_upgrade_cannot_receive_cookie(self):
        self.server.rotate_after_auth = True
        result = self.invoke(interactive=True, answer="yes\n")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.server.rotated_handshake.is_set(), result.stderr)
        self.assertGreater(len(self.server.requests), 0)
        self.assertFalse(any(cert == 1 for cert, *_ in self.server.requests))

    def test_mqtt_reconnect_enforces_saved_pin(self):
        self.accept()
        self.server.requests.clear()
        self.server.rotate_after_publish = True
        with self.stream():
            self.assertTrue(self.server.rotated_handshake.wait(7), "Missing reconnect attempt")
            self.server.rotated_handshake.clear()
            self.assertTrue(self.server.rotated_handshake.wait(8), "Missing second reconnect attempt")
        self.assertEqual(self.logs.count("Warning: TLS certificate verification failed for localhost"), 1, self.logs)
        self.assertTrue(any(path == "/websocket-mqtt" for _, _, path, _ in self.server.requests))
        self.assertFalse(any(cert == 1 for cert, *_ in self.server.requests))

    def test_public_host_with_valid_system_trust_needs_no_pin(self):
        self.default_ca = self.certs[0]
        self.successful_run(host="public.example.org", interactive=True)
        self.assertFalse(any(self.home.glob("config/octovicon/trusted-certificates/*.sha256")))
        self.assertNotIn("Trust this certificate", self.logs)

    def test_explicit_ca_wrong_hostname_and_public_host_never_offer_trust(self):
        for host, flags in (("localhost", ["--ca-file", self.certs[1]]),
                            ("wrong.local", ["--ca-file", self.certs[0]]),
                            ("public.example.org", [])):
            with self.subTest(host=host, flags=flags):
                result = self.invoke(*flags, host=host, interactive=True, answer="yes\n")
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.password.exists())
                self.assertEqual(self.server.requests, [])
                self.assertFalse(any(self.home.glob("config/octovicon/trusted-certificates/*.sha256")))

    def test_explicit_persisted_insecure_setting_and_switch_back_to_verification(self):
        _, env = self.command()
        # Use the real installed/source CLI to persist both changes.
        configure = [sys.executable, env.get("OCTOVICON_BIN", SOURCE), "configure", "--host", "localhost"]
        subprocess.run([*configure, "--insecure"], env=env, check=True, capture_output=True)
        self.successful_run(interactive=True)  # No fingerprint answer.
        self.assertFalse(self.pin.exists())
        self.assertEqual(self.server.posts, 1)
        subprocess.run([*configure, "--no-insecure"], env=env, check=True, capture_output=True)
        self.server.requests.clear()
        self.password.unlink()
        result = self.invoke()  # Existing cookie must not be sent to untrusted TLS.
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.password.exists())
        self.assertEqual(self.server.requests, [])
        self.accept()
        self.assertEqual(self.pin.read_text().strip(), self.fingerprint(0))
