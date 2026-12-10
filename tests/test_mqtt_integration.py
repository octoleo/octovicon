"""Exercise continuous live updates and saved GX sessions over TLS."""
import unittest

from gx_fixture import GXTestCase, HAS_DEPS


@unittest.skipUnless(HAS_DEPS, "requires python3-paho-mqtt and openssl")
class MQTTIntegrationTest(GXTestCase):
    def test_continuous_subscription_writes_both_updates_and_stops_on_ctrl_c(self):
        self.server.second_update = True
        with self.stream("--ca-file", self.certs[0], interactive=True) as proc:
            self.wait_for_power(proc, 731)
            self.server.next_update.set()
            self.wait_for_power(proc, 884)
        self.assertEqual(proc.returncode, 0, self.logs)
        self.assertTrue(self.server.keepalive.is_set())
        self.assertIn("Wrote live GX data", self.logs)
        self.assertIn(str(self.status), self.logs)
        self.assertIn(str(self.text), self.logs)

    def test_explicit_ca_and_saved_session_including_expiry(self):
        for interactive in (True, False):
            with self.subTest(interactive=interactive):
                self.successful_run("--ca-file", self.certs[0], interactive=interactive)
                self.assertEqual(self.server.posts, 1)
                self.assertEqual((self.cache / "auth.json").stat().st_mode & 0o777, 0o600)
                self.assertFalse(self.pin.exists())
        self.server.expired = True
        result = self.invoke("--ca-file", self.certs[0])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("login required", result.stderr.lower())
        self.assertEqual(self.server.posts, 1)
