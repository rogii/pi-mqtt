import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent import Agent
import display


class DisplayTests(unittest.TestCase):
    def test_only_connected_hdmi_connectors_are_detected(self):
        with TemporaryDirectory() as path:
            drm = Path(path)
            for name, state in (("HDMI-A-1", "connected"), ("HDMI-A-2", "disconnected"),
                                ("DSI-1", "connected")):
                connector = drm / f"card9-{name}"
                connector.mkdir()
                (connector / "status").write_text(state + "\n")
            self.assertEqual(display.connected_hdmi(drm), {"HDMI-A-1"})

    @patch("display.Path.is_file", return_value=True)
    @patch("display.wayland_sockets", return_value=[("user", "endpoint")])
    @patch("display.wlopm")
    def test_individual_and_group_commands_leave_other_outputs_alone(self, wlopm, sockets, exists):
        outputs = {"HDMI-A-1", "HDMI-A-2"}
        both_on = "HDMI-A-1 on\nHDMI-A-2 on\nDSI-1 on\n"
        first_off = "HDMI-A-1 off\nHDMI-A-2 on\nDSI-1 on\n"
        all_off = "HDMI-A-1 off\nHDMI-A-2 off\nDSI-1 on\n"
        wlopm.side_effect = [both_on, "", first_off, first_off, "", all_off, all_off, "", both_on]
        self.assertEqual(display.control("hdmi_1 OFF", outputs),
                         {"HDMI-A-1": "OFF", "HDMI-A-2": "ON"})
        self.assertEqual(display.control("all_hdmi OFF", outputs),
                         {"HDMI-A-1": "OFF", "HDMI-A-2": "OFF"})
        self.assertEqual(display.control("all_hdmi ON", outputs),
                         {"HDMI-A-1": "ON", "HDMI-A-2": "ON"})
        self.assertEqual(wlopm.call_args_list[1].args[2:], ("--off", "HDMI-A-1"))
        self.assertEqual(wlopm.call_args_list[4].args[2:], ("--off", "HDMI-A-2"))
        self.assertEqual(wlopm.call_args_list[7].args[2:], ("--on", "HDMI-A-1", "--on", "HDMI-A-2"))

    def test_discovery_tracks_hotplug_and_keeps_connected_switches_on_backend_failure(self):
        agent = self.agent()
        agent.publish_displays({"HDMI-A-1", "HDMI-A-2"},
                               {"hdmi_1": "ON", "hdmi_2": "OFF", "all_hdmi": "ON"}, refresh=True)
        for key in ("hdmi_1", "hdmi_2", "all_hdmi"):
            topic = f"homeassistant/switch/pi_mqtt_test-pi/{key}/config"
            self.assertEqual(json.loads(agent.outbox[topic])["command_topic"], f"pi-mqtt/test-pi/command/{key}")
        agent.outbox.clear()
        agent.publish_displays({"HDMI-A-1", "HDMI-A-2"}, {})
        self.assertEqual(agent.outbox, {"pi-mqtt/test-pi/display": "{}"})
        agent.publish_displays({"HDMI-A-1"}, {"hdmi_1": "OFF"})
        self.assertEqual(agent.outbox["homeassistant/switch/pi_mqtt_test-pi/hdmi_2/config"], "")
        self.assertEqual(agent.outbox["homeassistant/switch/pi_mqtt_test-pi/all_hdmi/config"], "")

    def test_retained_and_unrecognized_display_commands_are_ignored(self):
        agent = self.agent()
        topic = "pi-mqtt/test-pi/command/hdmi_1"
        for payload, retained in ((b"OFF", True), (b"PRESS", False), (b"ON", False)):
            agent.on_message(None, None, SimpleNamespace(topic=topic, retain=retained, payload=payload))
        _, action, payload = agent.commands.get_nowait()
        self.assertEqual((action, payload), ("hdmi_1", b"ON"))
        self.assertTrue(agent.commands.empty())

    def test_kiosk_orientation_has_separate_controls_and_state_per_hdmi_port(self):
        agent = self.agent()
        agent.config["kiosk_orientation"] = True
        outputs = {"HDMI-A-1", "HDMI-A-2"}
        active = agent.discovery(agent.orientation_ports(outputs))["components"]
        for port in ("hdmi_1", "hdmi_2"):
            key = port + "_orientation"
            self.assertEqual(active[key]["options"], ["Landscape", "Portrait"])
            self.assertEqual(active[key]["command_topic"], f"pi-mqtt/test-pi/command/{key}")
            self.assertEqual(active[key]["default_entity_id"], f"select.test_pi_{key}")

        agent.client = SimpleNamespace(is_connected=lambda: True)
        with TemporaryDirectory() as work, patch.object(display, "ORIENTATION_DIR", Path(work)), \
                patch("agent.connected_hdmi", return_value=outputs), \
                patch.object(agent, "display_state", return_value={}):
            topic = "pi-mqtt/test-pi/command/hdmi_2_orientation"
            agent.on_message(None, None, SimpleNamespace(topic=topic, retain=True, payload=b"Portrait"))
            self.assertTrue(agent.commands.empty())
            agent.on_message(None, None, SimpleNamespace(topic=topic, retain=False, payload=b"Portrait"))
            agent.run_commands()
            self.assertEqual(display.read_orientation("hdmi_1"), "Landscape")
            self.assertEqual(display.read_orientation("hdmi_2"), "Portrait")
            self.assertEqual(json.loads(agent.outbox["pi-mqtt/test-pi/display"]),
                             {"hdmi_1_orientation": "Landscape", "hdmi_2_orientation": "Portrait"})

            outputs.remove("HDMI-A-2")
            agent.on_message(None, None, SimpleNamespace(topic=topic, retain=False, payload=b"Landscape"))
            agent.run_commands()
            self.assertEqual(display.read_orientation("hdmi_2"), "Portrait")
            active = agent.discovery(agent.orientation_ports(outputs))["components"]
            self.assertEqual(active["hdmi_2_orientation"], {"platform": "select"})

    @staticmethod
    def agent():
        agent = Agent.__new__(Agent)
        agent.config = {"discovery_prefix": "homeassistant", "name": "Test Pi"}
        agent.id, agent.root, agent.birth = "test-pi", "pi-mqtt/test-pi", "homeassistant/status"
        agent.displays, agent.display_targets, agent.outbox = {}, set(), {}
        agent.collector = SimpleNamespace(model="Pi")
        agent.version = "1.0.1"
        agent.publish = agent.outbox.__setitem__
        agent.actions, agent.commands, agent.display_enabled = set(), Queue(), True
        return agent


if __name__ == "__main__":
    unittest.main()
