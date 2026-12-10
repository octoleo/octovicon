"""Exercise the CLI and output files. Set OCTOVICON_BIN to test the installed package."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "cerbo-snapshot.json"
VERSION = (ROOT / "VERSION").read_text().strip()
CLI = ([os.environ["OCTOVICON_BIN"]] if "OCTOVICON_BIN" in os.environ
       else [sys.executable, str(ROOT / "src" / "octovicon.py")])


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / "settings" / "octovicon" / "config.json"
        self.cache = self.home / "data-cache" / "octovicon"
        self.env = dict(os.environ, HOME=str(self.home),
                        XDG_CONFIG_HOME=str(self.config.parents[1]),
                        XDG_CACHE_HOME=str(self.cache.parent))
        self.env.pop("OCTOVICON_CONFIG", None)

    def cli(self, *args, code=0):
        result = subprocess.run([*CLI, *map(str, args)], cwd=self.home, env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    @staticmethod
    def load(path):
        return json.loads(path.read_text())

    def test_version_and_help_require_no_setup(self):
        self.assertIn(VERSION, self.cli("--version").stdout)
        help_text = self.cli("-h").stdout
        for command in ("run", "configure", "start", "stop", "restart", "status",
                        "enable", "disable", "logs"):
            self.assertIn(command, help_text)
            self.assertIn(command, self.cli(command, "-h").stdout)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_snapshot_json_and_conky_agree(self):
        self.cli("run", "--load-snapshot", FIXTURE)
        status = self.load(self.cache / "status.json")
        self.assertEqual(status["schema_version"], 3)
        self.assertFalse(status["connection"]["connected"])
        self.assertEqual(status["connection"]["portal_id"], "test-gx")
        self.assertEqual(status["connection"]["message_count"], 36)
        flow = status["dashboard"]["power_flow"]
        expected = {"solar_dc_mppt_power_w": 750, "solar_ac_pv_inverter_power_w": 420,
                    "solar_total_power_w": 1170, "home_load_w": 1550, "grid_power_w": 130,
                    "grid_import_power_w": 130, "grid_export_power_w": 0,
                    "grid_direction": "import", "battery_power_w": -250,
                    "battery_charge_power_w": 0, "battery_discharge_power_w": 250}
        lines = (self.cache / "conky.txt").read_text().splitlines()
        conky = dict(line.split("=", 1) for line in lines)
        self.assertEqual(len(conky), len(lines))
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertEqual(flow[key], value)
                self.assertEqual(conky[key], str(value))
        self.assertEqual(conky["battery_soc_percent"], "76.5")
        self.assertFalse((self.cache / "raw.json").exists())
        self.assertFalse((self.cache / "auth.json").exists())

    def test_falls_back_to_device_measurements_without_double_counting(self):
        snapshot = self.load(FIXTURE)
        values = snapshot["latest_values"]
        for key in list(values):
            if (key.startswith("system/0/Ac/Grid/") or key.startswith("system/0/Ac/PvOnOutput/")
                    or key == "system/0/Dc/Pv/Power"):
                del values[key]
        values["grid/40/Ac/Power"] = -68
        values["solarcharger/14/Yield/Power"] = 369  # prefer link yield for same charger
        values["solarcharger/23/Dc/0/Voltage"] = 50
        values["solarcharger/23/Dc/0/Current"] = 2
        snapshot_file = self.home / "device-data.json"
        snapshot_file.write_text(json.dumps(snapshot))
        self.cli("run", "--load-snapshot", snapshot_file)
        flow = self.load(self.cache / "status.json")["dashboard"]["power_flow"]
        self.assertEqual(flow["solar_dc_mppt_power_w"], 850)
        self.assertEqual(flow["solar_ac_pv_inverter_power_w"], 420)
        self.assertEqual(flow["solar_total_power_w"], 1270)
        self.assertEqual(flow["grid_import_power_w"], 0)
        self.assertEqual(flow["grid_export_power_w"], 68)

    def test_active_bms_and_vebus_use_the_discovered_device_instances(self):
        snapshot = {
            "latest_values": {
                "system/0/ActiveBmsInstance": 54,
                "battery/29/DeviceInstance": 29,
                "battery/29/CustomName": "Reserve bank",
                "battery/29/Soh": 78,
                "battery/54/DeviceInstance": 54,
                "battery/54/CustomName": "Main bank",
                "battery/54/Soc": 81,
                "battery/54/Soh": 99,
                "battery/54/Dc/0/Voltage": 52,
                "battery/54/Dc/0/Current": -3,
                "battery/54/Info/MaxChargeVoltage": 56,
                "vebus/17/DeviceInstance": 17,
                "vebus/17/Dc/0/Capacity": 460,
                "vebus/17/BatteryOperationalLimits/MaxChargeCurrent": 115,
                "vebus/17/BatteryOperationalLimits/MaxChargeVoltage": 57
            }
        }
        path = self.home / "alternative-instances.json"
        path.write_text(json.dumps(snapshot))
        self.cli("run", "--load-snapshot", path)
        dashboard = self.load(self.cache / "status.json")["dashboard"]
        battery = dashboard["battery"]
        self.assertEqual(battery["name"], "Main bank")
        self.assertEqual(battery["soc_percent"], 81)
        self.assertEqual(battery["soh_percent"], 99)
        self.assertEqual(battery["voltage_v"], 52)
        self.assertEqual(battery["current_a"], -3)
        self.assertEqual(dashboard["power_flow"]["battery_power_w"], -156)
        self.assertEqual(battery["installed_capacity_ah"], 460)
        self.assertEqual(battery["limits"]["max_charge_current_a"], 115)
        self.assertEqual(battery["limits"]["max_charge_voltage_v"], 56)

    def test_config_persists_while_run_overrides_only_this_invocation(self):
        configured = self.home / "renderer output.json"
        transient = self.home / "run output.json"
        text = self.home / "display.txt"
        self.cli("configure", "--host", "cerbo.example", "--output", configured,
                 "--text-output", text, "--raw-output", "--compact-json", "--no-raw-payloads")
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        saved = self.config.read_bytes()
        self.cli("run", "--load-snapshot", FIXTURE, "--output", transient, "--no-raw-output")
        self.assertTrue(transient.is_file())
        self.assertFalse(configured.exists())
        self.assertTrue(text.is_file())
        self.assertFalse((self.cache / "raw.json").exists())
        self.assertEqual(self.config.read_bytes(), saved)
        self.cli("run", "--load-snapshot", FIXTURE)
        self.assertEqual(len(configured.read_text().splitlines()), 1)
        raw = self.cache / "raw.json"
        self.assertEqual(stat.S_IMODE(raw.stat().st_mode), 0o600)
        diagnostics = self.load(raw)
        self.assertEqual(diagnostics["values_flat"]["platform/0/Serial"], "synthetic-fixture")
        self.assertNotIn("payloads_flat", diagnostics)
        self.assertNotIn("payloads_tree", diagnostics)
        self.assertNotIn("values_flat", self.load(configured))

    def test_explicit_config_file_and_custom_raw_output(self):
        config = self.home / "selected profile.json"
        raw = self.home / "diagnostics" / "snapshot.json"
        self.cli("--config", config, "configure", "--host", "cerbo.example",
                 "--raw-output", raw, "--raw-payloads")
        self.cli("run", "--config", config, "--load-snapshot", FIXTURE)
        diagnostics = self.load(raw)
        topic = "system/0/Dc/Battery/Soc"
        self.assertEqual(diagnostics["payloads_flat"][topic], {"value": 76.5, "text": "76.5 %"})
        self.assertEqual(diagnostics["last_seen_flat"][topic], "2026-01-01T12:34:56+00:00")
        self.assertEqual(stat.S_IMODE(raw.stat().st_mode), 0o600)
        self.assertFalse(self.config.exists())
        self.assertFalse((self.cache / "raw.json").exists())

    def test_raw_export_can_be_replayed_without_a_cerbo(self):
        raw = self.home / "recording.json"
        self.cli("run", "--load-snapshot", FIXTURE, "--raw-output", raw)
        original = self.load(self.cache / "status.json")
        self.cli("run", "--load-snapshot", raw)
        replay = self.load(self.cache / "status.json")
        self.assertEqual(replay["dashboard"], original["dashboard"])
        for key in ("host", "portal_id", "topic_count", "message_count"):
            self.assertEqual(replay["connection"][key], original["connection"][key])

    def test_rejects_bad_configuration_without_replacing_previous_settings(self):
        self.cli("configure", "--host", "cerbo.example")
        saved = self.config.read_bytes()
        for option, value in (("--host", "https://cerbo.example/"),
                              ("--write-interval", "0"), ("--write-interval", "nan")):
            with self.subTest(option=option, value=value):
                self.cli("configure", option, value, code=2)
                self.assertEqual(self.config.read_bytes(), saved)

    def test_overlapping_paths_cannot_destroy_session_config_or_snapshot(self):
        self.cli("configure", "--host", "cerbo.example")
        self.cache.mkdir(parents=True, exist_ok=True)
        auth = self.cache / "auth.json"
        auth.write_text('{"session_cookie":"fixture-only"}')
        auth.chmod(0o600)
        snap = self.home / "input.json"
        snap.write_bytes(FIXTURE.read_bytes())
        before = {p: p.read_bytes() for p in (auth, self.config, snap)}
        for options in (("--output", auth), ("--text-output", self.config),
                        ("--raw-output", snap), ("--text-output", self.cache / "status.json")):
            with self.subTest(args=options):
                self.cli("run", "--load-snapshot", snap, *options, code=2)
                for path, contents in before.items():
                    self.assertEqual(path.read_bytes(), contents)
                self.assertFalse((self.cache / "status.json").exists())

    def test_corrupt_config_requires_attention_before_running_or_replacing(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text('{"host":')
        for args in (("run", "--load-snapshot", FIXTURE),
                     ("configure", "--host", "cerbo.example")):
            with self.subTest(args=args):
                result = self.cli(*args, code=2)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.config.read_text(), '{"host":')
                self.assertFalse((self.cache / "status.json").exists())

    def test_noninteractive_first_authentication_returns_setup_status(self):
        self.cli("configure", "--host", "cerbo.example")
        result = self.cli("run", code=2)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.cache / "auth.json").exists())

    def test_invalid_snapshot_leaves_existing_output_untouched(self):
        self.cli("run", "--load-snapshot", FIXTURE)
        status = self.cache / "status.json"
        saved = status.read_bytes()
        bad = self.home / "corrupt.json"
        bad.write_text('{"latest_values":')
        result = subprocess.run([*CLI, "run", "--load-snapshot", str(bad)], env=self.env,
                                cwd=self.home, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(status.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
