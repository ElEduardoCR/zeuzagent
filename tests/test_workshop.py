import base64
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from zeuzagent.config import AgentConfig
from zeuzagent.devices import DeviceDirectory
from zeuzagent.dnc_proxy import DNCEndpoint, DNCProxyError, ZeuzDNCProxy
from zeuzagent.machines import MachineRegistry
from zeuzagent.library import ProgramLibrary
from zeuzagent.transfer_preparation import prepare_program_send
from zeuzagent.workshop import WorkshopSync


class PeerProgramServerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = AgentConfig("Workshop", str(self.root / "programs"),
                                  program_server_host="programs.local", program_server_port=5000)
        self.registry = MachineRegistry(self.root / "machines.json")
        self.registry.save({"id": "fadal", "name": "Fadal", "dnc_host": "orange.local"})
        self.server = DNCEndpoint("programs.local", 5000)
        self.directory = DeviceDirectory(self.root / "devices.json")
        self.directory.save([{"host": self.server.host, "port": self.server.port,
                              "hostname": "programs", "device_id": "server-identity",
                              "address": "192.0.2.76"}])
        self.proxy = ZeuzDNCProxy()
        self.sync = WorkshopSync(self.config, self.registry, self.proxy)
        self.info = {"service": "zeuz-dnc", "hostname": "programs", "device_id": "server-identity"}
        self.addCleanup(ZeuzDNCProxy.forget_address, self.server.host)

    def test_cycle_publishes_verified_ip_without_changing_canonical_assignment(self):
        original_registry = self.registry.path.read_bytes()
        original_inventory = self.directory.path.read_bytes()
        with patch("zeuzagent.devices._addresses", return_value=["192.0.2.77"]), \
                patch("zeuzagent.devices._info", return_value=self.info) as info, \
                patch.object(self.sync, "sync_machines"), \
                patch.object(self.sync, "sync_programs") as programs, \
                patch.object(self.proxy, "forward", return_value=(200, {"ok": True})) as forward:
            self.sync.cycle()
        info.assert_called_once_with("192.0.2.77", 5000)
        programs.assert_called_once_with(self.server)
        forward.assert_called_once_with("POST", "/api/workshop/configure",
                                        {"program_server": "http://192.0.2.77:5000"},
                                        DNCEndpoint("orange.local", 5000))
        self.assertEqual(self.config.program_server_host, "programs.local")
        self.assertEqual(self.registry.path.read_bytes(), original_registry)
        self.assertEqual(self.directory.path.read_bytes(), original_inventory)

    def test_dhcp_change_is_rechecked_instead_of_reusing_old_address(self):
        with patch("zeuzagent.devices._addresses", side_effect=[["192.0.2.77"], ["192.0.2.88"]]), \
                patch("zeuzagent.devices._info", return_value=self.info):
            first = self.sync.peer_program_server_url(self.server)
            second = self.sync.peer_program_server_url(self.server)
        self.assertEqual(first, "http://192.0.2.77:5000")
        self.assertEqual(second, "http://192.0.2.88:5000")

    def test_server_referenced_by_verified_ip_is_not_configured_as_its_own_peer(self):
        self.registry.save({"id": "server-cnc", "name": "Server CNC", "dnc_host": "192.0.2.77"})
        with patch("zeuzagent.devices._addresses", return_value=["192.0.2.77"]), \
                patch("zeuzagent.devices._info", return_value=self.info), \
                patch.object(self.sync, "sync_machines"), \
                patch.object(self.sync, "sync_programs"), \
                patch.object(self.proxy, "forward", return_value=(200, {"ok": True})) as forward:
            self.sync.cycle()
        forward.assert_called_once_with("POST", "/api/workshop/configure",
                                        {"program_server": "http://192.0.2.77:5000"},
                                        DNCEndpoint("orange.local", 5000))

    def test_reassigned_address_does_not_replace_server_identity(self):
        wrong = {**self.info, "device_id": "different-device"}
        with patch("zeuzagent.devices._addresses", return_value=["192.0.2.77"]), \
                patch("zeuzagent.devices._info", return_value=wrong):
            with self.assertRaises(DNCProxyError):
                self.sync.peer_program_server_url(self.server)

    def test_saved_address_requires_matching_identity_when_dns_is_unavailable(self):
        with patch("zeuzagent.devices._addresses", side_effect=OSError("DNS unavailable")), \
                patch("zeuzagent.devices._info", return_value=self.info):
            self.assertEqual(self.sync.peer_program_server_url(self.server), "http://192.0.2.76:5000")
        self.directory.save([{"host": self.server.host, "port": self.server.port,
                              "hostname": "programs", "address": "192.0.2.76"}])
        with patch("zeuzagent.devices._addresses", side_effect=OSError("DNS unavailable")), \
                patch("zeuzagent.devices._info", return_value=self.info):
            with self.assertRaises(DNCProxyError):
                self.sync.peer_program_server_url(self.server)

    def test_first_discovery_requires_matching_hostname(self):
        self.directory.path.unlink()
        with patch("zeuzagent.devices._addresses", return_value=["192.0.2.77"]), \
                patch("zeuzagent.devices._info", return_value={**self.info, "hostname": "other"}):
            with self.assertRaises(DNCProxyError):
                self.sync.peer_program_server_url(self.server)
        with patch("zeuzagent.devices._addresses", return_value=["192.0.2.77"]), \
                patch("zeuzagent.devices._info", return_value=self.info):
            self.assertEqual(self.sync.peer_program_server_url(self.server), "http://192.0.2.77:5000")

    def test_unavailable_or_invalid_inventory_keeps_existing_peer_configuration(self):
        with patch("zeuzagent.devices._addresses", side_effect=OSError("DNS unavailable")), \
                patch("zeuzagent.devices._info", side_effect=OSError("offline")), \
                patch.object(self.sync, "sync_machines"), \
                patch.object(self.sync, "sync_programs"), \
                patch.object(self.proxy, "forward") as forward:
            self.sync.cycle()
        forward.assert_not_called()
        self.assertIn("Pendiente", self.sync.status)
        self.directory.path.write_text("invalid json")
        with patch("zeuzagent.workshop.probe_device") as probe:
            with self.assertRaises(DNCProxyError):
                self.sync.peer_program_server_url(self.server)
        probe.assert_not_called()

    def test_custom_transport_keeps_hostname_without_extra_network(self):
        sync = WorkshopSync(self.config, self.registry, proxy=Mock())
        with patch("zeuzagent.workshop.probe_device") as probe:
            self.assertEqual(sync.peer_program_server_url(self.server), "http://programs.local:5000")
        probe.assert_not_called()


class ComputerServerTests(unittest.TestCase):
    """With the computer as the workshop server, no Pi keeps a server role."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = AgentConfig("Workshop", str(self.root / "programs"))
        self.registry = MachineRegistry(self.root / "machines.json")
        self.registry.save({"id": "hardinge", "name": "Hardinge", "dnc_host": "raspberry.local"})
        self.registry.save({"id": "fadal", "name": "Fadal", "dnc_host": "orange.local"})
        self.proxy = ZeuzDNCProxy()
        self.sync = WorkshopSync(self.config, self.registry, self.proxy)
        self.offline = set()

    def forward(self, method, path, body=None, endpoint=None, **kwargs):
        if endpoint.host in self.offline:
            raise DNCProxyError("No se pudo contactar ZeuzDNC: timed out")
        if path == "/api/workshop/info":
            old_routes = [{"host": "orange.local", "port": 5000, "machines": [{"id": "fadal", "baudrate": 38400}]}]
            return 200, {"ok": True, "program_server": "",
                         "machine_routes": old_routes if endpoint.host == "raspberry.local" else []}
        return 200, {"ok": True}

    def test_old_pi_server_routes_are_cleared_once(self):
        with patch.object(self.sync, "sync_machines"), patch.object(self.sync, "mirror_library"), \
                patch.object(self.proxy, "forward", side_effect=self.forward) as calls:
            self.sync.cycle()
            self.sync.cycle()
        configured = [c for c in calls.call_args_list if c.args[1] == "/api/workshop/configure"]
        self.assertEqual(len(configured), 1)
        self.assertEqual(configured[0].args[3].host, "raspberry.local")
        self.assertEqual(configured[0].args[2], {"program_server": "", "machine_routes": []})
        checks = [c for c in calls.call_args_list if c.args[1] == "/api/workshop/info"]
        self.assertEqual(len(checks), 2, "Each Pi is checked once per run, not every cycle")

    def test_offline_pi_is_released_when_it_returns(self):
        self.offline.add("raspberry.local")
        with patch.object(self.sync, "sync_machines"), \
                patch.object(self.proxy, "forward", side_effect=self.forward) as calls:
            self.sync.cycle()
            self.offline.clear()
            self.sync.cycle()
        configured = [c.args[3].host for c in calls.call_args_list if c.args[1] == "/api/workshop/configure"]
        self.assertEqual(configured, ["raspberry.local"])

    def test_configured_pi_server_is_left_alone(self):
        config = AgentConfig("Workshop", str(self.root / "programs"),
                             program_server_host="raspberry.local", program_server_port=5000)
        sync = WorkshopSync(config, self.registry, self.proxy)
        with patch.object(sync, "release_pi_servers") as release, \
                patch.object(sync, "sync_machines"), patch.object(sync, "sync_programs"), \
                patch.object(sync, "peer_program_server_url", return_value="http://raspberry.local:5000"), \
                patch.object(self.proxy, "forward", return_value=(200, {"ok": True})):
            sync.cycle()
        release.assert_not_called()


class MirrorLibraryTests(unittest.TestCase):
    """With the computer as the library, every DNC keeps a dated copy."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.programs = self.root / "programs"
        self.programs.mkdir()
        self.config = AgentConfig("Workshop", str(self.programs))
        self.registry = MachineRegistry(self.root / "machines.json")
        self.registry.save({"id": "fadal", "name": "Fadal", "dnc_host": "touch.local"})
        self.proxy = ZeuzDNCProxy()
        self.sync = WorkshopSync(self.config, self.registry, self.proxy)
        self.endpoint = DNCEndpoint("touch.local", 5000)
        self.dnc = {}          # path -> (bytes, modified)
        self.workshop = {"program_server": ""}
        self.capable = True
        self.offline = False

    def forward(self, method, path, body=None, endpoint=None, **kwargs):
        if self.offline:
            raise DNCProxyError("No se pudo contactar ZeuzDNC: timed out")
        if path == "/api/info":
            return 200, {"ok": True, "capabilities": {"program_mirror": 1} if self.capable else {}}
        if path == "/api/workshop/info":
            return 200, {"ok": True, **self.workshop}
        if path == "/api/workshop/configure":
            self.workshop.update(body)
            return 200, {"ok": True, **self.workshop}
        if path == "/api/workshop/manifest":
            return 200, {name: len(raw) for name, (raw, _) in self.dnc.items()}
        if path == "/api/workshop/mirror":
            raw = base64.b64decode(body["data"])
            self.dnc[body["path"]] = (raw, body.get("modified") if self.capable else None)
            return 200, {"ok": True, "sha256": hashlib.sha256(raw).hexdigest()}
        return 200, {"ok": True}

    def write(self, name, raw, modified):
        path = self.programs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        os.utime(path, (modified, modified))

    def cycle(self):
        with patch.object(self.sync, "sync_machines"), \
                patch("zeuzagent.workshop.local_timezone", return_value="America/Mexico_City"), \
                patch.object(self.proxy, "forward", side_effect=self.forward) as calls:
            self.sync.cycle()
        return [c.args[1] for c in calls.call_args_list if c.args[1] == "/api/workshop/mirror"]

    def test_copies_programs_with_their_dates_and_skips_clutter(self):
        self.write("100.nc", b"G0\r\n", 1795999140)
        self.write("Moldes/7.nc", b"G1\r\n", 1795000000)
        self.write("100.nc.failed", b"!Error: Failed to post data.", 1795999141)
        self.write("Agent Transfers/663cf764862049d48185be411a93e8f4/1.nc", b"G2", 1794000000)
        self.write(".oculto.nc", b"G3", 1794000000)
        self.cycle()
        self.assertEqual(self.dnc, {"100.nc": (b"G0\r\n", 1795999140), "Moldes/7.nc": (b"G1\r\n", 1795000000)})
        self.assertEqual(self.workshop["timezone"], "America/Mexico_City")
        self.assertIn("Programas copiados a los equipos", self.sync.status)

    def test_only_new_or_changed_programs_are_sent_again(self):
        self.write("100.nc", b"G0", 1795999140)
        self.write("200.nc", b"G2", 1795000000)
        self.assertEqual(len(self.cycle()), 2)
        self.assertEqual(self.cycle(), [], "Nothing changed: nothing is sent")
        self.write("100.nc", b"G0 X1", 1796000000)
        self.assertEqual(len(self.cycle()), 1)
        self.assertEqual(self.dnc["100.nc"], (b"G0 X1", 1796000000))
        del self.dnc["200.nc"]          # removed on the touchscreen
        self.assertEqual(len(self.cycle()), 1)
        self.assertIn("200.nc", self.dnc)

    def test_touchscreen_edit_stays_until_the_computer_changes_it(self):
        self.write("100.nc", b"G0", 1795999140)
        self.cycle()
        self.dnc["100.nc"] = (b"G0 EDITADO", 1796000500)
        self.assertEqual(self.cycle(), [])
        self.assertEqual(self.dnc["100.nc"][0], b"G0 EDITADO")

    def test_firmware_that_learns_dates_gets_one_full_pass(self):
        self.capable = False
        self.write("100.nc", b"G0", 1795999140)
        self.cycle()
        self.assertEqual(self.dnc["100.nc"], (b"G0", None))
        self.assertNotIn("timezone", self.workshop)
        self.assertEqual(self.cycle(), [])
        self.capable = True
        self.sync._mirror_info.clear()      # as after the 60 s recheck
        self.sync._mirror_prepared.clear()
        self.assertEqual(len(self.cycle()), 1)
        self.assertEqual(self.dnc["100.nc"], (b"G0", 1795999140))
        self.assertEqual(self.workshop["timezone"], "America/Mexico_City")

    def test_dnc_without_program_server_setting_is_told_to_use_its_copy(self):
        self.workshop = {}
        self.write("1.nc", b"G0", 1795999140)
        self.cycle()
        self.assertEqual(self.workshop["program_server"], "")

    def test_offline_dnc_is_skipped_and_catches_up(self):
        self.write("1.nc", b"G0", 1795999140)
        self.offline = True
        with patch.object(self.proxy, "forward", side_effect=self.forward):
            self.sync.cycle()
        self.assertEqual(self.dnc, {})
        self.assertIn("Pendiente", self.sync.status)
        self.offline = False
        self.cycle()
        self.assertEqual(self.dnc["1.nc"][0], b"G0")

    def test_shared_pi_server_mode_does_not_mirror_to_every_dnc(self):
        sync = WorkshopSync(AgentConfig("Workshop", str(self.programs), program_server_host="server.local"),
                            self.registry, self.proxy)
        with patch.object(sync, "sync_machines"), patch.object(sync, "sync_programs"), \
                patch.object(sync, "peer_program_server_url", return_value="http://server.local:5000"), \
                patch.object(sync, "mirror_library") as mirror, \
                patch.object(self.proxy, "forward", side_effect=self.forward):
            sync.cycle()
        mirror.assert_not_called()


class SendPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.library = ProgramLibrary(Path(self.temporary.name))
        (self.library.root / "Moldes").mkdir()
        (self.library.root / "Moldes" / "O1.nc").write_bytes(b"O1\nM30\n")
        os.utime(self.library.root / "Moldes" / "O1.nc", (1795999140, 1795999140))
        self.machine = {"dnc_host": "touch.local", "dnc_port": 5000}
        self.mirrored = []

    def request(self, method, path, body, target):
        if path == "/api/workshop/mirror":
            self.mirrored.append((target.host if hasattr(target, "host") else target, body))
            return {"ok": True, "sha256": body["sha256"]}
        raise AssertionError(path)

    def test_send_uses_the_library_path_and_date(self):
        path, name = prepare_program_send(AgentConfig("W", str(self.library.root)), self.library, self.machine,
                                          "Moldes/O1.nc", self.request,
                                          resolve_destination=lambda m: DNCEndpoint("touch.local", 5000))
        self.assertEqual((path, name), ("Moldes/O1.nc", "O1.nc"))
        self.assertEqual(self.mirrored[0][1]["path"], "Moldes/O1.nc")
        self.assertEqual(self.mirrored[0][1]["modified"], 1795999140)

    def test_shared_pi_library_keeps_a_separate_copy(self):
        path, _ = prepare_program_send(AgentConfig("W", str(self.library.root)), self.library, self.machine,
                                       "Moldes/O1.nc", self.request,
                                       resolve_destination=lambda m: DNCEndpoint("server.local", 5000))
        self.assertTrue(path.startswith("Agent Transfers/") and path.endswith("/O1.nc"))
        self.assertNotIn("modified", self.mirrored[0][1])


if __name__ == "__main__":
    unittest.main()
