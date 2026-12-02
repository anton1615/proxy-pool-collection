"""The Funnel switch: what the gateway tells tailscale at start, and what it
does when the config turns Funnel off."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webui"))

from gateway import config, main  # noqa: E402

STATUS = ["tailscale", "serve", "status", "--json"]
PUBLISH = [["tailscale", "funnel", "--bg", "--https=10000", "http://127.0.0.1:17878"],
           ["tailscale", "funnel", "--bg", "--tls-terminated-tcp=8443", "tcp://127.0.0.1:17879"]]
WITHDRAW = [["tailscale", "funnel", "--https=443", "off"],
            ["tailscale", "funnel", "--tls-terminated-tcp=8443", "off"]]
BOTH_UP = json.dumps({"Web": {"gateway.test:443": {}}, "TCP": {"gateway.test:8443": {}}})
NOTHING_UP = json.dumps({"Web": {}, "TCP": {}})


def make_config(**overrides):
    cfg = {
        "prefix": "11111111-2222-3333-4444-555555555555",
        "vless_uuid": "66666666-7777-8888-9999-000000000000",
        "basic_user": "owner",
        "basic_pass": "correct horse battery",
        "age_recipient": "age1" + "q" * 58,
        "shell_url": "http://127.0.0.1:1",
        "public_host": "gateway.test",
        "public_port": 8443,
        "http_port": 17878,
        "relay_port": 17879,
        "state_dir": os.path.join(tempfile.gettempdir(), "ppc-gateway-funnel-test-state"),
        "mihomo_bin": "",
        "controller_port": 17880,
        "listener_port_base": 17881,
        "listener_port_max": 17980,
        "http_max_connections": 32,
        "relay_max_connections": 64,
        "header_timeout": 5,
        "idle_timeout": 900,
        "max_body_bytes": 1024,
    }
    cfg.update(overrides)
    return config.validate(cfg)


def recorder(stdout):
    """A stand-in for subprocess.run that notes each command and answers 0 with `stdout`."""
    commands = []

    def run(command, **options):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout, "")
    return commands, run


def refusing(stdout):
    """Like recorder, but every command fails with tailscale's last line on stderr."""
    commands = []

    def run(command, **options):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, stdout, "Access denied: not the operator\n")
    return commands, run


class FunnelSwitchTest(unittest.TestCase):
    def test_switch_defaults_to_on_with_funnel_https_on_443(self):
        cfg = make_config()
        self.assertIs(cfg["funnel"], True)
        self.assertEqual(cfg["funnel_https_port"], 443)
        off = make_config(funnel=False, funnel_https_port=10000)
        self.assertIs(off["funnel"], False)
        self.assertEqual(off["funnel_https_port"], 10000)

    def test_bad_switch_values_do_not_start(self):
        cases = {
            "funnel not a bool": dict(funnel="yes"),
            "funnel is an integer": dict(funnel=1),
            "https port outside Funnel's three": dict(funnel_https_port=8080),
            "https port not an integer": dict(funnel_https_port="443"),
            "https port is a bool": dict(funnel_https_port=True),
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                with self.assertRaises(config.ConfigError):
                    make_config(**overrides)

    def test_on_publishes_both_listeners(self):
        commands, run = recorder(BOTH_UP)
        main.funnel(make_config(funnel_https_port=10000), run)
        self.assertEqual(commands, PUBLISH)

    def test_off_withdraws_the_listeners_that_are_up(self):
        commands, run = recorder(BOTH_UP)
        main.funnel(make_config(funnel=False), run)
        self.assertEqual(commands, [STATUS] + WITHDRAW)

    def test_off_again_turns_off_nothing_twice(self):
        # tailscale refuses `off` for a listener that is already down.
        commands, run = recorder(NOTHING_UP)
        main.funnel(make_config(funnel=False), run)
        self.assertEqual(commands, [STATUS])

    def test_off_leaves_listeners_on_other_ports_alone(self):
        other = json.dumps({"Web": {"gateway.test:10000": {}}, "TCP": {"gateway.test:10000": {}}})
        commands, run = recorder(other)
        main.funnel(make_config(funnel=False), run)
        self.assertEqual(commands, [STATUS])

    def test_refusal_names_the_command_and_stops_the_gateway(self):
        commands, run = refusing(BOTH_UP)
        with self.assertRaises(OSError) as refused_by:
            main.funnel(make_config(funnel_https_port=10000), run)
        self.assertEqual(commands, PUBLISH[:1], "the second command never ran")
        self.assertIn("'funnel --bg --https=10000 http://127.0.0.1:17878'", str(refused_by.exception))
        self.assertIn("Access denied: not the operator", str(refused_by.exception))

        commands, run = refusing(BOTH_UP)
        with self.assertRaises(OSError) as refused_by:
            main.funnel(make_config(funnel=False), run)
        self.assertEqual(commands, [STATUS])
        self.assertIn("'serve status --json'", str(refused_by.exception))

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(make_config(), fh)
            with mock.patch.dict(os.environ, {"PPC_GATEWAY_CONFIG": path}, clear=True), \
                    mock.patch.object(main, "funnel", side_effect=OSError("tailscale refused")), \
                    mock.patch.object(main, "start", return_value=(None, None)) as start:
                with self.assertRaises(SystemExit) as stopped:
                    main.main()
        self.assertTrue(str(stopped.exception.code).startswith("gateway: tailscale refused"))
        start.assert_called_once()

    def test_off_binds_nothing_and_waits_for_sigterm(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(make_config(funnel=False), fh)
            said = io.StringIO()
            with mock.patch.dict(os.environ, {"PPC_GATEWAY_CONFIG": path}, clear=True), \
                    mock.patch.object(main, "funnel") as funnel, \
                    mock.patch.object(main, "start") as start, \
                    mock.patch.object(main.signal, "pause", side_effect=KeyboardInterrupt) as pause, \
                    mock.patch.object(sys, "stderr", said):
                self.assertIsNone(main.main())
        funnel.assert_called_once()
        self.assertIs(funnel.call_args[0][0]["funnel"], False)
        start.assert_not_called()
        pause.assert_called_once()
        self.assertIn("funnel is off", said.getvalue())


if __name__ == "__main__":
    unittest.main()
