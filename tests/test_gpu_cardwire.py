"""cardwire D-Bus routing and transitions, with no real bus or service operations."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from boreas import client, config, daemon, gpu, gpu_cardwire, gpu_engine, hw
try:
    from .test_gpu_engine import CardwireIsolation
except ImportError:
    from test_gpu_engine import CardwireIsolation

INSTALLED = gpu_cardwire.installed
PROC_PIDS = gpu._proc_pids

PCI = "0000:01:00.0"
DEVICE = "/sys/bus/pci/devices/" + PCI
GPU0 = gpu_cardwire.ROOT + "/Gpu/0"
GPU1 = gpu_cardwire.ROOT + "/Gpu/1"


class Bus:
    def __init__(self):
        self.mode = 1
        self.modes = [0, 1, 3]
        self.devices = {GPU0: ["0000:06:00.0", "integrated"],
                        GPU1: ["NVIDIA", [12, PCI], "discrete"]}
        self.signatures = {}
        self.device_failures = set()
        self.owner = True
        self.calls = []
        self.power_failures = {}
        self.error = None
        self.active = True
        self.active_state = "inactive"
        self.unit_file_state = "disabled"
        self.sub_state = "dead"
        self.ignore_write = False

    def run(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == "systemctl":
            if args == ["systemctl", "show", "-p", "ActiveState,UnitFileState", "-p", "SubState", "cardwired.service"]:
                return subprocess.CompletedProcess(args, 0,
                    f"ActiveState={self.active_state}\nUnitFileState={self.unit_file_state}\nSubState={self.sub_state}\n", "")
            if args != ["systemctl", "is-active", "--quiet", "cardwired.service"]:
                raise AssertionError("Unexpected service operation: " + repr(args))
            return subprocess.CompletedProcess(args, 0 if self.active else 3, "", "")
        if args[:3] != ["busctl", "--system", "--json=short"]:
            raise AssertionError("Unexpected command: " + repr(args))
        if self.error:
            return subprocess.CompletedProcess(args, 1, "", self.error)
        action = args[3]
        if action == "set-property":
            if not self.ignore_write:
                self.mode = int(args[-1])
            return subprocess.CompletedProcess(args, 0, "", "")
        if "NameHasOwner" in args:
            data, signature = [self.owner], "b"
        elif action == "get-property":
            data, signature = self.mode, "u"
        elif args[-1] == "AvailableModes":
            data, signature = [self.modes], "au"
        elif args[-1] == "GetManagedObjects":
            data, signature = [{p: {} for p in self.devices}], "a{oa{sa{sv}}}"
        elif args[-1] == "GetDevice":
            if args[5] in self.device_failures:
                return subprocess.CompletedProcess(args, 1, "", "org.freedesktop.DBus.Error.UnknownObject: gone")
            data, signature = self.devices[args[5]], self.signatures.get(args[5], "(ssu)")
        elif args[-1] == "PowerState":
            path = args[5]
            if self.power_failures.get(path, 0):
                self.power_failures[path] -= 1
                return subprocess.CompletedProcess(args, 1, "", "org.freedesktop.DBus.Error.UnknownObject: gone")
            data, signature = ["D3cold\n" if self.mode == 0 else "D0\n"], "s"
        else:
            raise AssertionError("Unexpected D-Bus call: " + repr(args))
        return subprocess.CompletedProcess(args, 0, json.dumps({"type": signature, "data": data}), "")

    def writes(self):
        return [args for args, _ in self.calls if args[0] == "busctl" and args[3] == "set-property"]

    def count(self, method):
        return sum(args[-1] == method for args, _ in self.calls)


class CardwireTests(CardwireIsolation):
    def setUp(self):
        super().setUp()
        self.patch(gpu_cardwire, "installed", return_value=True)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch(hw, "ROOT", self.tmp.name)
        self.patch(gpu_engine, "_instance", None)
        self.patch(gpu_engine, "_config_backend", "firmware")
        self.patch(gpu_cardwire, "_available_cache", (float("-inf"), False))
        self.patch(gpu_cardwire, "_read_failure", (float("-inf"), None))
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BOREAS_GPU_BACKEND", None)
        self.bus = Bus()
        self.run = self.patch(gpu_cardwire.subprocess, "run", side_effect=self.bus.run)
        self.patch(gpu, "_proc_pids", return_value=set())
        self.client = gpu_cardwire.Client()
        self.put(DEVICE + "/vendor", "0x10de")
        self.put(DEVICE + "/class", "0x030000")
        self.put(DEVICE + "/power/runtime_status", "active")
        self.put(DEVICE + "/drm/card1/dev", "226:1")
        self.put(DEVICE + "/drm/renderD129/dev", "226:129")
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "disconnected")
        self.put(hw.ARMOURY + "/gpu_mux_mode/current_value", 1)
        self.put(hw.ARMOURY + "/dgpu_disable/current_value", 0)
        self.put(hw.ARMOURY + "/pending_reboot/current_value", 0)

    def patch(self, obj, name, *args, **kwargs):
        patcher = patch.object(obj, name, *args, **kwargs)
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def put(self, path, value):
        path = hw.p(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as stream:
            stream.write(str(value) + "\n")

    def make_daemon(self, backend="firmware", target="standard"):
        d = daemon.Daemon.__new__(daemon.Daemon)
        d.cfg = config.Config(self.tmp.name + "/config.json")
        d.cfg["gpu_backend"], d.cfg["gpu_target"] = backend, target
        d.cfg.save()
        d.lock = threading.RLock()
        d.notice, d.eco_stuck = "", False
        d.gpu_temp_cache = (float("-inf"), None)
        gpu_engine.set_config_backend(backend)
        return d

    def test_backend_from_environment(self):
        os.environ["BOREAS_GPU_BACKEND"] = "cardwire"
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertTrue(gpu_engine.selected())

    def test_backend_from_config(self):
        gpu_engine.set_config_backend("cardwire")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertTrue(gpu_engine.selected())

    def test_invalid_environment_overrides_config_with_firmware(self):
        gpu_engine.set_config_backend("cardwire")
        os.environ["BOREAS_GPU_BACKEND"] = "invalid"
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertFalse(gpu_engine.selected())

    def test_invalid_config_is_firmware(self):
        gpu_engine.set_config_backend("invalid")
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertFalse(gpu_engine.selected())

    def test_environment_takes_precedence(self):
        gpu_engine.set_config_backend("ebpf")
        os.environ["BOREAS_GPU_BACKEND"] = "cardwire"
        self.assertEqual(gpu_engine.backend(), "cardwire")

    def test_config_round_trip(self):
        d = self.make_daemon("cardwire")
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "cardwire")

    def test_status_integrated(self):
        self.bus.mode = 0
        status = self.client.request("status")
        self.assertEqual(status["policy"], "eco")
        self.assertEqual(status["cardwire_mode"], 0)
        self.assertEqual(status["power_state"], "D3cold")
        self.assertIsNone(status["runtime_status"])
        self.assertEqual(status["device"], {"vendor": "nvidia", "pci": PCI})

    def test_status_hybrid(self):
        status = self.client.request("status")
        self.assertEqual(status["policy"], "standard")
        self.assertEqual(status["cardwire_mode"], 1)
        self.assertEqual(status["runtime_status"], "active")

    def test_manual_mode_is_refused(self):
        self.bus.mode = 2
        with self.assertRaisesRegex(OSError, "cardwire is in Manual mode; choose Eco or Standard in Boreas"):
            self.client.request("status")

    def test_smart_mode_is_refused(self):
        self.bus.mode = 3
        with self.assertRaisesRegex(OSError, "cardwire is in Smart mode; choose Eco or Standard in Boreas"):
            self.client.request("status")

    def test_dbus_error_keeps_name_and_message(self):
        self.bus.error = "org.freedesktop.DBus.Error.AccessDenied: permission denied"
        with self.assertRaisesRegex(OSError, self.bus.error):
            self.client.request("status")

    def test_error_is_logged_once_and_status_waits_before_retry(self):
        self.bus.error = "org.freedesktop.DBus.Error.Failed: unavailable"
        with contextlib.redirect_stderr(io.StringIO()) as log:
            for _ in range(3):
                with self.assertRaises(OSError):
                    self.client.request("status")
        self.assertEqual(len(log.getvalue().splitlines()), 1)
        self.assertEqual(len(self.bus.calls), 1)
        self.bus.error = None
        with patch.object(gpu_cardwire.time, "monotonic", return_value=gpu_cardwire._read_failure[0] + 30):
            self.assertEqual(self.client.request("status")["policy"], "standard")

    def test_changed_error_is_logged(self):
        with contextlib.redirect_stderr(io.StringIO()) as log:
            for now, name in ((0, "Failed"), (30, "AccessDenied")):
                with patch.object(gpu_cardwire.time, "monotonic", return_value=now):
                    self.bus.error = "org.freedesktop.DBus.Error." + name
                    with self.assertRaises(OSError):
                        self.client.request("status")
        self.assertEqual(len(log.getvalue().splitlines()), 2)

    def test_eco_writes_uint_zero_and_verifies(self):
        status = self.client.request("eco")
        self.assertEqual(status["policy"], "eco")
        self.assertEqual(self.bus.writes()[0][-3:], ["Mode", "u", "0"])
        actions = [args[3] for args, _ in self.bus.calls]
        self.assertIn("get-property", actions[actions.index("set-property") + 1:])

    def test_unapplied_policy_is_an_error(self):
        self.bus.ignore_write = True
        with self.assertRaisesRegex(OSError, "did not apply the requested policy"):
            self.client.request("eco")

    def test_standard_writes_uint_one(self):
        self.bus.mode = 0
        self.assertEqual(self.client.request("standard")["policy"], "standard")
        self.assertEqual(self.bus.writes()[0][-2:], ["u", "1"])

    def test_available_modes_numeric(self):
        self.assertEqual(self.client.available_modes(), {0, 1, 3})

    def test_available_modes_strings(self):
        self.bus.modes = ["INTEGRATED", "Hybrid", "manual", "sMaRt"]
        self.assertEqual(self.client.available_modes(), {0, 1, 2, 3})

    def test_available_requires_service_and_readable_mode(self):
        self.assertTrue(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), 2)
        self.assertTrue(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), 2)

    def test_available_inactive_never_calls_busctl(self):
        self.bus.active = False
        self.assertFalse(gpu_cardwire.available())
        self.assertTrue(all(args[0] == "systemctl" for args, _ in self.bus.calls))

    def test_available_dbus_error_does_not_escape(self):
        self.bus.error = "org.freedesktop.DBus.Error.ServiceUnknown: missing"
        self.assertFalse(gpu_cardwire.available())

    def test_missing_busctl_is_oserror(self):
        self.run.side_effect = FileNotFoundError("busctl not found")
        with self.assertRaisesRegex(OSError, "busctl not found"):
            self.client.request("status")
        self.assertFalse(gpu_cardwire.available())

    def test_timeout_is_oserror(self):
        self.run.side_effect = subprocess.TimeoutExpired(["busctl"], 10)
        with self.assertRaises(OSError):
            self.client.request("status")
        self.assertFalse(gpu_cardwire.available())

    def test_invalid_json_is_oserror(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, "broken JSON", "")
        self.run.side_effect = None
        with self.assertRaises(OSError):
            self.client.request("status")

    def test_read_and_write_timeouts(self):
        self.client.request("eco")
        for args, kwargs in self.bus.calls:
            self.assertEqual(kwargs["timeout"], 30 if args[3] == "set-property" else 3)
            self.assertTrue(kwargs["capture_output"])
            self.assertTrue(kwargs["text"])

    def test_gpu_path_selected_by_pci_not_object_number(self):
        self.client.request("status")
        paths = [args[5] for args, _ in self.bus.calls if args[-1] == "PowerState"]
        self.assertEqual(paths, [GPU1])
        self.assertEqual(self.client.gpu_path, GPU1)

    def test_gpu_path_is_cached(self):
        self.client.request("status")
        self.client.request("status")
        self.assertEqual(self.bus.count("GetManagedObjects"), 1)

    def test_stale_gpu_path_is_rediscovered_once(self):
        self.client.request("status")
        self.bus.devices[GPU0], self.bus.devices[GPU1] = self.bus.devices[GPU1], self.bus.devices[GPU0]
        self.bus.power_failures[GPU1] = 1
        self.client.request("status")
        self.assertEqual(self.client.gpu_path, GPU0)
        self.assertEqual(self.bus.count("GetManagedObjects"), 2)
        self.assertEqual(self.bus.count("PowerState"), 3)

    def test_power_state_failure_is_optional_and_retry_is_bounded(self):
        self.bus.power_failures[GPU1] = 10
        self.assertIsNone(self.client.request("status")["power_state"])
        self.assertEqual(self.bus.count("GetManagedObjects"), 2)
        self.assertEqual(self.bus.count("PowerState"), 2)

    def test_device_identity_and_nodes_survive_integrated_sysfs_denial(self):
        self.client.request("status")
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("Eco must not read PCI sysfs")):
            status = self.client.request("status")
        self.assertEqual(status["device"]["pci"], PCI)
        self.assertIsNone(status["runtime_status"])
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_runtime_unreadable_in_standard_is_none(self):
        os.remove(hw.p(DEVICE + "/power/runtime_status"))
        self.assertIsNone(self.client.request("status")["runtime_status"])

    def test_process_users_use_proc_and_clean_names(self):
        self.patch(gpu, "_proc_pids", return_value={"42", str(os.getpid()), "bogus"})
        proc = self.tmp.name + "/proc"
        os.makedirs(proc + "/42")
        with open(proc + "/42/comm", "w") as stream:
            stream.write("game\nname\n")
        self.patch(gpu, "PROC", proc)
        self.assertEqual(self.client.request("status")["users"], ["game?name(42)"])

    def test_amd_identity_and_cached_nodes(self):
        self.put(DEVICE + "/vendor", "0x1002")
        self.patch(gpu, "amd_offload_present", return_value=True)
        self.patch(gpu, "_amd_candidate", side_effect=lambda path, vendor: path == DEVICE)
        proc = self.patch(gpu, "_proc_pids", return_value={"42"})
        self.patch(gpu, "_comm", return_value="game")
        status = self.client.request("status")
        self.assertEqual(status["device"], {"vendor": "amd", "pci": PCI})
        self.assertEqual(status["users"], ["game(42)"])
        self.assertEqual(proc.call_args.args[0], ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_client_never_changes_services_or_writes_firmware(self):
        write = self.patch(hw, "set_attr")
        mux = self.patch(gpu, "set_mux")
        for enabled in (True, False):
            self.client.set_eco(enabled)
        self.client.close(strict=True)
        self.assertTrue(all(args[0] == "busctl" or args ==
                            ["systemctl", "is-active", "--quiet", "cardwired.service"]
                            for args, _ in self.bus.calls))
        write.assert_not_called()
        mux.assert_not_called()

    def test_connected_dgpu_monitor_refuses_eco_before_write(self):
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with self.assertRaisesRegex(OSError, "A display is connected to the dGPU; refusing Eco"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_connected_igpu_monitor_does_not_refuse_eco(self):
        self.put("/sys/class/drm/card0-HDMI-A-1/status", "connected")
        self.assertEqual(self.client.request("eco")["policy"], "eco")

    def test_close_releases_integrated(self):
        self.bus.mode = 0
        self.client.close(strict=True)
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual(self.bus.writes()[0][-2:], ["u", "1"])

    def test_strict_close_reports_failure(self):
        self.bus.error = "org.freedesktop.DBus.Error.Failed: rejected"
        with self.assertRaisesRegex(OSError, "Failed"):
            self.client.close(strict=True)
        self.client.close()

    def test_singleton_changes_backend_and_releases_old(self):
        gpu_engine.set_config_backend("ebpf")
        old = gpu_engine.get()
        self.assertIsInstance(old, gpu_engine.Engine)
        with patch.object(old, "close") as close:
            gpu_engine.set_config_backend("cardwire")
            new = gpu_engine.get()
        close.assert_called_once_with(strict=True)
        self.assertIsInstance(new, gpu_cardwire.Client)
        self.assertIs(new, gpu_engine.get())
        gpu_engine.set_config_backend("ebpf")
        self.assertIsInstance(gpu_engine.get(), gpu_engine.Engine)
        self.assertEqual(self.bus.writes()[-1][-1], "1")

    def test_reset_cardwire_and_reap_never_touch_helper(self):
        gpu_engine.set_config_backend("cardwire")
        old = gpu_engine.get()
        gpu_engine.reap()
        self.assertFalse(self.bus.calls)
        gpu_engine.reset()
        self.assertIsNone(gpu_engine._instance)
        self.assertIsNot(old, gpu_engine.get())

    def test_firmware_backend_change_drops_ebpf_singleton(self):
        gpu_engine.set_config_backend("ebpf")
        old = gpu_engine.get()
        with patch.object(old, "close") as close:
            gpu_engine.set_config_backend("firmware")
            self.assertIsNot(gpu_engine.get(), old)
        close.assert_called_once_with(strict=True)

    def test_unavailable_transition_preserves_config_and_firmware(self):
        d = self.make_daemon()
        self.bus.active = False
        write = self.patch(hw, "set_attr")
        with self.assertRaisesRegex(ValueError, "cardwire is not running: install it and enable cardwired.service"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "firmware")
        self.assertEqual(gpu_engine.backend(), "firmware")
        write.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_ultimate_transition_is_refused(self):
        d = self.make_daemon()
        self.put(hw.ARMOURY + "/gpu_mux_mode/current_value", 0)
        with self.assertRaisesRegex(ValueError, "Leave Ultimate and reboot before selecting cardwire"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.calls)

    def test_pending_ultimate_transition_is_refused(self):
        d = self.make_daemon(target="ultimate")
        with self.assertRaisesRegex(ValueError, "Leave Ultimate"):
            d.set_gpu_backend("cardwire")

    def test_unsupported_device_transition_is_refused(self):
        d = self.make_daemon()
        self.patch(gpu, "supported", return_value=False)
        with self.assertRaisesRegex(ValueError, "GPU switching is not supported"):
            d.set_gpu_backend("cardwire")

    def test_missing_integrated_mode_is_refused(self):
        d = self.make_daemon()
        self.bus.modes = [1, 2]
        with self.assertRaisesRegex(ValueError, "cardwire does not offer Integrated mode on this device"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    def test_firmware_eco_transition_is_refused(self):
        d = self.make_daemon(target="eco")
        self.put(hw.ARMOURY + "/dgpu_disable/current_value", 1)
        with self.assertRaisesRegex(ValueError, "Leave firmware Eco and reboot before selecting cardwire"):
            d.set_gpu_backend("cardwire")
        self.assertFalse(self.bus.writes())

    def test_successful_transition_persists_config_and_applies_eco(self):
        d = self.make_daemon(target="eco")
        write = self.patch(hw, "set_attr")
        self.assertEqual(d.set_gpu_backend("cardwire"), {"backend": "cardwire"})
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "cardwire")
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(gpu_engine.backend(), "cardwire")
        write.assert_not_called()

    def test_ebpf_to_cardwire_releases_helper_first(self):
        d = self.make_daemon("ebpf", "eco")
        old = gpu_engine._instance = gpu_engine.Engine()
        self.patch(old, "request", return_value={"policy": "standard"})
        events = []
        original = self.bus.run
        self.run.side_effect = lambda args, **kw: (events.append(args[-1]), original(args, **kw))[1]
        with patch.object(old, "close", side_effect=lambda **kw: events.append("release")):
            d.set_gpu_backend("cardwire")
        self.assertLess(events.index("release"), events.index("0"))
        self.assertEqual(self.bus.mode, 0)

    def test_cardwire_to_firmware_releases_to_hybrid_without_firmware_writes(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.mode = 0
        write = self.patch(hw, "set_attr")
        detach = self.patch(gpu, "_detach_dgpu")
        self.assertEqual(d.set_gpu_backend("firmware"), {"backend": "firmware"})
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual(self.bus.writes()[0][-2:], ["u", "1"])
        self.assertEqual(d.cfg["gpu_target"], "standard")
        write.assert_not_called()
        detach.assert_not_called()

    def test_cardwire_to_firmware_preserves_pending_ultimate(self):
        d = self.make_daemon("cardwire", "ultimate")
        write = self.patch(hw, "set_attr")
        d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_target"], "ultimate")
        write.assert_not_called()

    def test_cardwire_to_ebpf_active_is_rejected_before_any_write(self):
        d = self.make_daemon("cardwire", "eco")
        gpu_engine.get().request("eco")
        write = self.patch(hw, "set_attr")
        spawn = self.patch(gpu_engine.subprocess, "Popen")
        with self.assertRaisesRegex(ValueError, "Choose Standard in Boreas first, then stop cardwired"):
            d.set_gpu_backend("ebpf")
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertEqual([args[-1] for args in self.bus.writes()], ["0"])
        write.assert_not_called()
        spawn.assert_not_called()

    def test_failed_cardwire_opt_in_never_detaches_or_writes_firmware(self):
        d = self.make_daemon(target="eco")
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        write = self.patch(hw, "set_attr")
        detach = self.patch(gpu, "_detach_dgpu")
        with self.assertRaisesRegex(OSError, "A display is connected"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertEqual(self.bus.mode, 1)
        write.assert_not_called()
        detach.assert_not_called()

    def test_save_failure_restores_cardwire_eco_policy(self):
        d = self.make_daemon("cardwire", "eco")
        gpu_engine.get().request("eco")
        write = self.patch(hw, "set_attr")
        with patch.object(d.cfg, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertEqual(self.bus.mode, 0)
        write.assert_not_called()

    def test_rollback_with_pending_ultimate_never_writes_mux(self):
        d = self.make_daemon("cardwire", "ultimate")
        write = self.patch(hw, "set_attr")
        mux = self.patch(gpu, "set_mux")
        with patch.object(d.cfg, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(d.cfg["gpu_target"], "ultimate")
        self.assertEqual(self.bus.mode, 1)
        write.assert_not_called()
        mux.assert_not_called()

    def test_failed_release_preserves_cardwire_without_firmware_writes(self):
        d = self.make_daemon("cardwire", "eco")
        gpu_engine.get().request("eco")
        self.bus.ignore_write = True
        write = self.patch(hw, "set_attr")
        with self.assertRaisesRegex(OSError, "did not apply the requested policy"):
            d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "cardwire")
        self.assertEqual(gpu_engine.backend(), "cardwire")
        self.assertEqual(self.bus.mode, 0)
        write.assert_not_called()

    def test_ebpf_policy_is_restored_after_failed_cardwire_transition(self):
        d = self.make_daemon("ebpf", "eco")
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        write = self.patch(hw, "set_attr")
        detach = self.patch(gpu, "_detach_dgpu")
        with patch.object(gpu_engine.Engine, "request", return_value={"policy": "eco"}), \
                patch.object(gpu_engine.Engine, "set_eco") as set_eco:
            with self.assertRaisesRegex(OSError, "A display is connected"):
                d.set_gpu_backend("cardwire")
        self.assertEqual(d.cfg["gpu_backend"], "ebpf")
        self.assertEqual(gpu_engine.backend(), "ebpf")
        set_eco.assert_not_called()
        self.assertEqual(self.bus.mode, 1)
        write.assert_not_called()
        detach.assert_not_called()

    def test_explicit_policy_recovers_from_manual_without_reset(self):
        d = self.make_daemon("cardwire")
        self.bus.mode = 2
        reset = self.patch(gpu_engine, "reset")
        d.apply_gpu_target("eco", explicit=True)
        self.assertEqual(self.bus.mode, 0)
        reset.assert_not_called()

    def test_optimized_tracks_power_source(self):
        d = self.make_daemon("cardwire", "optimized")
        ac = self.patch(hw, "ac_online", return_value=False)
        d.apply_gpu_target("optimized")
        self.assertEqual(self.bus.mode, 0)
        ac.return_value = True
        d.apply_gpu_target("optimized")
        self.assertEqual(self.bus.mode, 1)

    def test_gpu_state_reports_cardwire_and_engine_runtime(self):
        gpu_engine.set_config_backend("cardwire")
        status = gpu.state()
        self.assertEqual(status["backend"], "cardwire")
        self.assertTrue(status["cardwire_available"])
        self.assertEqual(status["dgpu_runtime"], "active")
        self.assertIsNone(gpu.eco_refusal(status))
        self.assertIsNone(gpu.eco_refusal({"backend": "cardwire"}))

    def test_gpu_state_does_not_probe_cardwire_on_unsupported_device(self):
        self.patch(gpu, "supported", return_value=False)
        available = self.patch(gpu_cardwire, "available")
        self.assertFalse(gpu.state()["cardwire_available"])
        available.assert_not_called()

    def test_gpu_state_eco_uses_no_sysfs_runtime_probe(self):
        gpu_engine.set_config_backend("cardwire")
        gpu_engine.get().request("eco")
        probe = self.patch(gpu, "dgpu_runtime_status")
        self.assertIsNone(gpu.state()["dgpu_runtime"])
        probe.assert_not_called()

    def test_gpu_temperature_eco_never_runs_nvidia_smi(self):
        d = self.make_daemon("cardwire", "eco")
        self.assertIsNone(d.gpu_temp({"engine": {"policy": "eco", "runtime_status": "active"}}))
        self.assertFalse(self.bus.calls)

    def test_gpu_temperature_amd_never_runs_nvidia_smi(self):
        d = self.make_daemon("cardwire")
        self.assertIsNone(d.gpu_temp({"engine": {"policy": "standard", "runtime_status": "active",
                                                "device": {"vendor": "amd"}}}))
        self.assertFalse(self.bus.calls)

    def test_cli_sends_cardwire_backend(self):
        with patch.object(client, "call", return_value={"backend": "cardwire"}) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.main(["gpu-backend", "cardwire"]), 0)
        call.assert_called_once_with("set_gpu_backend", backend="cardwire", timeout=90)
        self.assertIn("gpu-backend firmware|ebpf|cardwire", client.USAGE)

    def known_devices(self, head=False, vendor="Nvidia"):
        signature = "(ssuubussa{sv})" if head else "(ssuubbbbssbs)"
        def fields(pci, default, discrete, card, render):
            if head:
                return [["GPU", pci, render, card, default, 1 if discrete else 0,
                         vendor, "driver", {"nvidia_minor": {"type": "u", "data": 2}}]]
            return [["GPU", pci, render, card, default, discrete, False, True,
                     vendor, "driver", vendor == "Nvidia", "2"]]
        self.bus.devices = {GPU0: fields("0000:06:00.0", True, False, 0, 128),
                            GPU1: fields(PCI, False, True, 1, 129)}
        self.bus.signatures = {GPU0: signature, GPU1: signature}

    def live_v0123_devices(self):
        # Verbatim busctl --system --json=short GetDevice replies from cardwire 0.12.3
        # (ROG Strix G713PV, 29 Nov 2026): no outer parentheses, members as a flat list.
        replies = {
            GPU0: '{"type":"ssuubbbbssbs","data":["AMD Radeon 610M","0000:08:00.0",128,1,'
                  'true,false,false,true,"AMD","amdgpu",false,"none"]}',
            GPU1: '{"type":"ssuubbbbssbs","data":["NVIDIA GeForce RTX 4060 Laptop GPU",'
                  '"0000:01:00.0",129,0,false,true,false,true,"Nvidia","nvidia",true,"0"]}',
        }
        for path, text in replies.items():
            reply = json.loads(text)
            self.bus.devices[path] = reply["data"]
            self.bus.signatures[path] = reply["type"]

    def test_live_v0123_reply_identifies_dgpu_without_sysfs(self):
        self.live_v0123_devices()
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("No sysfs identity probe")):
            status = self.client.request("status")
        self.assertEqual(status["device"], {"vendor": "nvidia", "pci": PCI})
        self.assertEqual(self.client.gpu_path, GPU1)
        self.assertEqual(self.client.cards, ["card0"])
        self.assertEqual(self.client.nodes, ["/dev/dri/card0", "/dev/dri/renderD129",
                                             "/dev/nvidia0", "/dev/nvidiactl"])

    def test_live_v0123_reply_allows_eco_from_smart_with_hidden_pci(self):
        self.live_v0123_devices()
        self.bus.mode = 3
        self.put("/sys/class/drm/card0-HDMI-A-1/status", "disconnected")
        with patch.object(gpu, "nvidia_pci_devices", side_effect=AssertionError("No sysfs fallback")):
            status = self.client.request("eco")
        self.assertEqual(status["policy"], "eco")
        self.assertEqual([w[-1] for w in self.bus.writes()], ["1", "0"])

    def test_v0123_device_identity_works_with_hidden_sysfs_in_integrated(self):
        self.known_devices()
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("No sysfs identity probe")):
            status = self.client.request("status")
        self.assertEqual(status["device"], {"vendor": "nvidia", "pci": PCI})
        self.assertEqual(self.client.cards, ["card1"])
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129",
                                             "/dev/nvidia2", "/dev/nvidiactl"])
        self.assertEqual(self.client.gpu_path, GPU1)

    def test_head_device_identity_works_with_hidden_sysfs_in_integrated(self):
        self.known_devices(head=True)
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("No sysfs identity probe")):
            self.assertEqual(self.client.request("status")["device"]["pci"], PCI)
        self.assertEqual(self.client.nodes[-2:], ["/dev/nvidia2", "/dev/nvidiactl"])

    def test_two_discrete_devices_are_rejected(self):
        self.known_devices()
        self.bus.devices[GPU0][0][4:6] = [False, True]
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_no_discrete_device_is_rejected_even_if_sysfs_has_nvidia(self):
        self.known_devices(head=True)
        self.bus.devices[GPU1][0][5] = 0
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_default_discrete_gpu_is_not_selected(self):
        self.known_devices()
        self.bus.devices[GPU1][0][4] = True
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_unknown_signature_falls_back_to_sysfs(self):
        self.assertEqual(self.client.request("status")["device"]["pci"], PCI)
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_unknown_signature_with_hidden_sysfs_is_an_identity_error(self):
        with patch.object(gpu, "nvidia_pci_devices", return_value=[]), \
                patch.object(gpu, "amd_offload_present", return_value=False):
            with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
                self.client.request("status")

    def test_getdevice_error_on_one_object_does_not_hide_valid_discrete(self):
        self.known_devices()
        self.bus.device_failures.add(GPU0)
        self.assertEqual(self.client.request("status")["device"]["pci"], PCI)
        self.assertEqual(self.client.gpu_path, GPU1)
        self.assertEqual(self.bus.count("GetDevice"), 2)

    def test_known_identity_cache_is_replaced_after_object_failure(self):
        self.known_devices(head=True)
        self.client.request("status")
        self.bus.devices[GPU0], self.bus.devices[GPU1] = self.bus.devices[GPU1], self.bus.devices[GPU0]
        self.bus.devices[GPU0][0][1:4] = ["0000:02:00.0", 130, 2]
        self.bus.power_failures[GPU1] = 1
        status = self.client.request("status")
        self.assertEqual(self.client.device["pci"], "0000:02:00.0")
        self.assertEqual(status["device"]["pci"], "0000:02:00.0")
        self.assertEqual(self.client.cards, ["card2"])
        self.assertEqual(self.bus.count("GetManagedObjects"), 2)

    def test_head_amd_vendor_and_device_nodes(self):
        self.known_devices(head=True, vendor="AMD")
        self.assertEqual(self.client.request("status")["device"]["vendor"], "amd")
        self.assertEqual(self.client.nodes, ["/dev/dri/card1", "/dev/dri/renderD129"])

    def test_vendor_can_fall_back_to_pci_vendor(self):
        self.known_devices(vendor="Unknown Vendor")
        self.assertEqual(self.client.request("status")["device"]["vendor"], "nvidia")

    def test_cardwire_stopped_to_firmware_does_not_write_mode(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.mode, self.bus.active = 0, False
        d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    def test_cardwire_stopped_to_ebpf_skips_sysfs_capability_gate(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.active = False
        self.patch(gpu, "eco_capable", return_value=False)
        self.patch(gpu, "amd_ebpf_supported", return_value=False)
        with patch.object(gpu_engine.Engine, "request", return_value={"policy": "eco"}), \
                patch.object(gpu_engine.Engine, "set_eco") as apply:
            d.set_gpu_backend("ebpf")
        apply.assert_called_once_with(True)
        self.assertEqual(d.cfg["gpu_backend"], "ebpf")
        self.assertFalse(self.bus.writes())

    def test_cardwire_without_bus_owner_is_already_released(self):
        self.bus.owner = False
        self.client.close(strict=True)
        self.assertFalse(self.bus.writes())
        self.assertEqual(self.bus.count(gpu_cardwire.SERVICE), 1)

    def test_reset_stopped_cardwire_does_not_write_mode(self):
        d = self.make_daemon("cardwire")
        gpu_engine.get()
        self.bus.active = False
        gpu_engine.reset()
        self.assertIsNone(gpu_engine._instance)
        self.assertFalse(self.bus.writes())

    def test_active_cardwire_to_ebpf_precheck_does_not_release_client(self):
        d = self.make_daemon("cardwire", "eco")
        reset = self.patch(gpu_engine, "reset")
        with self.assertRaisesRegex(ValueError, "Stop cardwired first"):
            d.set_gpu_backend("ebpf")
        reset.assert_not_called()
        self.assertFalse(self.bus.writes())
        self.assertEqual(config.Config(d.cfg.path)["gpu_backend"], "cardwire")

    def test_firmware_to_ebpf_keeps_capability_gate(self):
        d = self.make_daemon()
        self.patch(gpu, "eco_capable", return_value=False)
        self.patch(gpu, "amd_ebpf_supported", return_value=False)
        with self.assertRaisesRegex(ValueError, "needs an NVIDIA dGPU"):
            d.set_gpu_backend("ebpf")
        self.assertFalse(self.bus.writes())

    def test_shutdown_close_preserves_integrated_policy(self):
        self.bus.mode = 0
        self.client.close()
        self.assertEqual(self.bus.mode, 0)
        self.assertFalse(self.bus.calls)

    def test_cardwire_has_no_atexit_release(self):
        gpu_engine.set_config_backend("cardwire")
        with patch.object(gpu_engine.atexit, "register") as register:
            gpu_engine.get()
        register.assert_not_called()

    def test_main_finally_preserves_cardwire_mode(self):
        self.bus.mode = 0
        gpu_engine._instance = self.client
        d = Mock(last_profile="balanced", last_ac=True)
        with patch.object(daemon, "wait_for_hardware", return_value=True), \
                patch.object(daemon, "Daemon", return_value=d), \
                patch.object(daemon.signal, "signal"), patch.object(daemon.os, "unlink"), \
                patch.object(daemon, "Server", side_effect=OSError("stop before serving")):
            with self.assertRaisesRegex(OSError, "stop before serving"):
                daemon.main()
        d.shutdown.assert_called_once()
        self.assertEqual(self.bus.mode, 0)
        self.assertFalse(self.bus.writes())

    def tick_ready(self, d):
        d.last_ac, d.last_profile = True, "balanced"
        d.ticks, d.source_mode_pending, d.aura_follow_error = 0, False, ""
        self.patch(hw, "ac_online", return_value=True)
        self.patch(hw, "get_profile", return_value="balanced")
        for name in ("maintain_cpu_temp", "track_temp", "follow_aura"):
            self.patch(d, name)

    def test_startup_failure_retries_on_tick_and_stops_after_success(self):
        d = self.make_daemon("cardwire", "eco")
        self.tick_ready(d)
        self.patch(d, "apply_extras")
        self.patch(d, "switch_source_mode")
        now = self.patch(daemon.time, "monotonic", return_value=0)
        notice = self.patch(d, "set_notice", wraps=d.set_notice)
        self.bus.error = "org.freedesktop.DBus.Error.ServiceUnknown: starting"
        d.reapply(at_boot=True)
        self.assertIsNotNone(d.gpu_retry)
        calls = len(self.bus.calls)
        now.return_value = 4
        d.tick()
        self.assertEqual(len(self.bus.calls), calls)
        now.return_value = 5
        d.tick()
        self.assertEqual(notice.call_count, 1)
        self.bus.error = None
        now.return_value = 30
        d.tick()
        self.assertEqual(self.bus.mode, 0)
        self.assertIsNone(d.gpu_retry)
        writes = len(self.bus.writes())
        now.return_value = 40
        d.tick()
        self.assertEqual(len(self.bus.writes()), writes)
        self.assertEqual(notice.call_count, 1)

    def test_retry_deadline_expires_without_another_apply(self):
        d = self.make_daemon("cardwire", "eco")
        self.tick_ready(d)
        now = self.patch(daemon.time, "monotonic", return_value=0)
        self.bus.error = "not ready"
        d.apply_gpu_target("eco")
        calls = len(self.bus.calls)
        now.return_value = 120
        d.tick()
        now.return_value = 130
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(len(self.bus.calls), calls)

    def test_resume_standard_failure_is_scheduled_for_retry(self):
        d = self.make_daemon("cardwire", "standard")
        self.patch(d, "apply_extras")
        self.patch(d, "switch_source_mode")
        self.patch(hw, "ac_online", return_value=True)
        self.bus.error = "not ready"
        d.reapply(at_boot=False)
        self.assertEqual(d.gpu_retry["target"], "standard")

    def test_failed_write_schedules_retry_without_repeating_notice(self):
        d = self.make_daemon("cardwire", "eco")
        self.tick_ready(d)
        now = self.patch(daemon.time, "monotonic", return_value=0)
        notice = self.patch(d, "set_notice", wraps=d.set_notice)
        self.bus.ignore_write = True
        d.apply_gpu_target("eco")
        now.return_value = 5
        d.tick()
        self.assertEqual(notice.call_count, 1)
        self.assertEqual(d.gpu_retry["until"], 120)
        self.bus.ignore_write = False
        now.return_value = 10
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(self.bus.mode, 0)

    def test_explicit_request_cancels_automatic_retry(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.error = "not ready"
        d.apply_gpu_target("eco")
        self.assertIsNotNone(d.gpu_retry)
        self.bus.error = None
        d.apply_gpu_target("standard", explicit=True)
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(self.bus.mode, 1)

    def test_backend_change_cancels_automatic_retry(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.error = "not ready"
        d.apply_gpu_target("eco")
        self.bus.active = False
        d.set_gpu_backend("firmware")
        self.assertIsNone(d.gpu_retry)

    def test_monitor_preflight_preserves_live_ebpf_helper(self):
        d = self.make_daemon("ebpf", "eco")
        old = gpu_engine._instance = gpu_engine.Engine()
        self.patch(old, "request", return_value={"policy": "standard"})
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with patch.object(old, "close") as close, patch.object(gpu_engine, "reset") as reset:
            with self.assertRaisesRegex(OSError, "A display is connected"):
                d.set_gpu_backend("cardwire")
        close.assert_not_called()
        reset.assert_not_called()
        self.assertIs(gpu_engine._instance, old)
        self.assertFalse(self.bus.writes())

    def test_optimized_battery_monitor_preflight_preserves_helper(self):
        d = self.make_daemon("ebpf", "optimized")
        self.patch(hw, "ac_online", return_value=False)
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with patch.object(gpu_engine, "reset") as reset:
            with self.assertRaisesRegex(OSError, "A display is connected"):
                d.set_gpu_backend("cardwire")
        reset.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_cardwire_readability_preflight_does_not_release_helper(self):
        d = self.make_daemon("ebpf")
        self.patch(gpu_cardwire, "available", return_value=True)
        self.bus.error = "not readable"
        with patch.object(gpu_engine, "reset") as reset:
            with self.assertRaises(OSError):
                d.set_gpu_backend("cardwire")
        reset.assert_not_called()
        self.assertEqual(d.cfg["gpu_backend"], "ebpf")
        self.assertFalse(self.bus.writes())

    def test_ebpf_policy_rollback_reports_real_start_guard(self):
        d = self.make_daemon("ebpf", "eco")
        old = gpu_engine._instance = gpu_engine.Engine()
        self.patch(old, "request", return_value={"policy": "standard"})
        with patch.object(old, "close"), patch.object(d.cfg, "save", side_effect=OSError("disk full")), \
                patch.object(gpu_engine.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(OSError, "to return to the eBPF engine stop cardwired first"):
                d.set_gpu_backend("cardwire")
        spawn.assert_not_called()
        self.assertIn("Stop cardwired before selecting Boreas's embedded eBPF engine", d.notice)
        self.assertIn("to return to the eBPF engine stop cardwired first", d.notice)
        self.assertEqual(d.cfg["gpu_backend"], "ebpf")
        self.assertEqual(self.bus.mode, 1)

    def test_smart_selection_succeeds_first_time(self):
        d = self.make_daemon(target="eco")
        self.bus.mode = 3
        d.set_gpu_backend("cardwire")
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1", "0"])

    def test_manual_selection_succeeds_first_time(self):
        d = self.make_daemon("ebpf", "standard")
        self.bus.mode = 2
        with patch.object(gpu_engine, "reset"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(self.bus.mode, 1)
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1"])

    def test_rejected_smart_selection_never_changes_saved_mode(self):
        d = self.make_daemon(target="eco")
        self.bus.mode = 3
        self.put("/sys/class/drm/card1-HDMI-A-1/status", "connected")
        with self.assertRaisesRegex(OSError, "A display is connected"):
            d.set_gpu_backend("cardwire")
        self.assertEqual(self.bus.mode, 3)
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1", "3"])

    def test_rejection_after_switch_without_mode_write_does_not_release_cardwire(self):
        d = self.make_daemon(target="standard")
        self.bus.mode = 3
        def reject(*args, **kwargs):
            gpu_engine.get()
            raise OSError("policy refused")
        with patch.object(d, "apply_gpu_target", side_effect=reject):
            with self.assertRaisesRegex(OSError, "policy refused"):
                d.set_gpu_backend("cardwire")
        self.assertEqual(gpu_engine.backend(), "firmware")
        self.assertEqual(self.bus.mode, 3)
        self.assertFalse(self.bus.writes())

    def test_failed_release_before_switch_does_not_reapply_old_policy(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.mode, self.bus.ignore_write = 0, True
        apply = self.patch(d, "apply_gpu_target")
        with self.assertRaisesRegex(OSError, "did not apply"):
            d.set_gpu_backend("firmware")
        apply.assert_not_called()
        self.assertEqual([args[-1] for args in self.bus.writes()], ["1"])
        self.assertEqual(gpu_engine.backend(), "cardwire")

    def test_connector_status_missing_is_rejected(self):
        os.remove(hw.p("/sys/class/drm/card1-HDMI-A-1/status"))
        with self.assertRaisesRegex(OSError, "Cannot read connector status"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_no_connectors_is_rejected(self):
        # G3 permits an empty connector list in Hybrid; hidden lists are tested separately.
        self.client._device_info()
        with patch.object(gpu_cardwire.glob, "glob", return_value=[]):
            self.assertEqual(self.client.request("eco")["policy"], "eco")
        self.assertEqual(self.client.connectors, [])

    def test_empty_card_list_is_rejected(self):
        self.client._device_info()
        self.client.cards = []
        with self.assertRaisesRegex(OSError, "Cannot read connector status"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_connector_names_cached_in_hybrid_still_require_readable_status(self):
        self.known_devices()
        self.client.request("status")
        self.assertEqual(self.client.connectors, ["/sys/class/drm/card1-HDMI-A-1/status"])
        os.remove(hw.p("/sys/class/drm/card1-HDMI-A-1/status"))
        with self.assertRaisesRegex(OSError, "Cannot read connector status"):
            self.client.request("eco")
        self.assertFalse(self.bus.writes())

    def test_integrated_skips_connector_check(self):
        self.known_devices()
        self.bus.mode = 0
        with patch.object(self.client, "_check_outputs", side_effect=AssertionError("Already Eco")):
            self.assertEqual(self.client.request("eco")["policy"], "eco")

    def test_status_timeout_is_cached_for_thirty_seconds(self):
        now = self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        self.run.side_effect = subprocess.TimeoutExpired(["busctl"], 3)
        with self.assertRaises(OSError) as first:
            self.client.request("status")
        self.assertEqual(self.run.call_count, 1)
        now.return_value = 29
        with self.assertRaises(OSError) as second:
            self.client.request("status")
        self.assertIs(first.exception, second.exception)
        self.assertFalse(gpu_cardwire.available())
        self.assertEqual(self.run.call_count, 1)
        now.return_value = 30
        self.run.side_effect = self.bus.run
        self.assertEqual(self.client.request("status")["policy"], "standard")
        self.assertGreater(self.run.call_count, 1)

    def test_explicit_eco_bypasses_status_error_cooldown(self):
        self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        self.bus.error = "temporary failure"
        with self.assertRaises(OSError):
            self.client.request("status")
        self.bus.error = None
        self.assertEqual(self.client.request("eco")["policy"], "eco")
        self.assertEqual(self.bus.mode, 0)

    def test_available_cache_expires_and_probes_again(self):
        now = self.patch(gpu_cardwire.time, "monotonic", return_value=0)
        self.assertTrue(gpu_cardwire.available())
        calls = len(self.bus.calls)
        now.return_value = 9
        self.bus.active = False
        self.assertTrue(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), calls)
        now.return_value = 10
        self.assertFalse(gpu_cardwire.available())
        self.assertEqual(len(self.bus.calls), calls + 1)

    def test_cardwire_selection_does_not_alone_make_ebpf_available(self):
        gpu_engine.set_config_backend("cardwire")
        self.patch(gpu, "eco_capable", return_value=False)
        self.patch(gpu, "amd_ebpf_supported", return_value=False)
        self.patch(gpu.os.path, "isfile", return_value=True)
        self.assertFalse(gpu.state()["ebpf_available"])
        with patch.object(gpu, "amd_ebpf_supported", return_value=True):
            self.assertTrue(gpu.state()["ebpf_available"])
            with patch.object(gpu.os.path, "isfile", return_value=False):
                self.assertFalse(gpu.state()["ebpf_available"])

    def test_pci_vendor_in_getdevice_does_not_require_sysfs(self):
        self.known_devices(head=True, vendor="0x1002")
        self.bus.mode = 0
        with patch.object(hw, "read", side_effect=AssertionError("PCI vendor is already known")):
            self.assertEqual(self.client.request("status")["device"]["vendor"], "amd")

    def test_unknown_signature_multiple_sysfs_dgpus_are_rejected(self):
        extra = "/sys/bus/pci/devices/0000:02:00.0"
        self.put(extra + "/vendor", "0x10de")
        self.put(extra + "/class", "0x030000")
        with self.assertRaisesRegex(OSError, "Could not identify the dGPU"):
            self.client.request("status")

    def test_getdevice_card_number_selects_connector_check(self):
        self.known_devices(head=True)
        self.bus.devices[GPU1][0][3] = 7
        self.put("/sys/class/drm/card7-DP-1/status", "connected")
        with self.assertRaisesRegex(OSError, "A display is connected"):
            self.client.request("eco")
        self.assertEqual(self.client.cards, ["card7"])
        self.assertFalse(self.bus.writes())

    def test_unowned_cardwire_to_firmware_does_not_write_mode(self):
        d = self.make_daemon("cardwire", "eco")
        self.bus.owner = False
        d.set_gpu_backend("firmware")
        self.assertEqual(d.cfg["gpu_backend"], "firmware")
        self.assertFalse(self.bus.writes())

    @contextlib.contextmanager
    def hidden_connectors(self):
        self.known_devices()
        original = gpu_cardwire.glob.glob
        def visible(pattern):
            if pattern.endswith('/card1-*') and self.bus.mode != 1:
                return []
            return original(pattern)
        with patch.object(gpu_cardwire.glob, 'glob', side_effect=visible):
            yield

    def test_smart_eco_reveals_connectors_before_checking(self):
        self.bus.mode = 3
        with self.hidden_connectors():
            self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0'])
        self.assertEqual(self.client.connectors, ['/sys/class/drm/card1-HDMI-A-1/status'])

    def test_manual_eco_reveals_connectors_before_checking(self):
        self.bus.mode = 2
        with self.hidden_connectors():
            self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0'])

    def test_smart_eco_connector_rejection_restores_smart(self):
        self.bus.mode = 3
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'connected')
        with self.hidden_connectors(), self.assertRaisesRegex(OSError, 'A display is connected'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 3)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '3'])

    def test_manual_eco_unreadable_connector_restores_manual(self):
        self.bus.mode = 2
        os.remove(hw.p('/sys/class/drm/card1-HDMI-A-1/status'))
        with self.hidden_connectors(), self.assertRaisesRegex(OSError, 'Cannot read connector status'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 2)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '2'])

    def test_smart_selection_optimized_on_battery_reveals_outputs(self):
        d = self.make_daemon(target='optimized')
        self.bus.mode = 3
        self.patch(hw, 'ac_online', return_value=False)
        with self.hidden_connectors():
            d.set_gpu_backend('cardwire')
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0'])

    def test_manual_selection_eco_reveals_outputs(self):
        d = self.make_daemon(target='eco')
        self.bus.mode = 2
        with self.hidden_connectors():
            d.set_gpu_backend('cardwire')
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0'])

    def helper_eco_transition(self, target):
        d = self.make_daemon('ebpf', target)
        self.known_devices()
        old = gpu_engine._instance = gpu_engine.Engine()
        self.patch(old, 'request', return_value={'policy': 'eco'})
        blocked = [True]
        checks = []
        original = gpu_cardwire.Client._check_outputs
        def check(client, mode):
            self.assertEqual(blocked[0], not checks, 'An unstarted helper must not skip the preflight')
            checks.append(mode)
            return original(client, mode)
        with patch.object(old, 'close', side_effect=lambda **kw: blocked.__setitem__(0, False)) as close, \
                patch.object(gpu_cardwire.Client, '_check_outputs', check):
            d.set_gpu_backend('cardwire')
        close.assert_called_once_with(strict=True)
        self.assertEqual(checks, [1, 1])
        self.assertEqual(self.bus.mode, 0)

    def test_ebpf_eco_preflight_skips_hidden_connector_check(self):
        self.helper_eco_transition('eco')

    def test_ebpf_eco_preflight_for_battery_optimized_skips_outputs(self):
        self.patch(hw, 'ac_online', return_value=False)
        self.helper_eco_transition('optimized')

    def test_ebpf_eco_preflight_still_requires_readable_cardwire(self):
        d = self.make_daemon('ebpf', 'eco')
        old = gpu_engine._instance = Mock()
        old.request.return_value = {'policy': 'eco'}
        self.bus.error = 'unreadable'
        with self.assertRaisesRegex(ValueError, 'cardwire is not running'):
            d.set_gpu_backend('cardwire')
        old.close.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_no_connectors_hidden_is_not_cached_as_no_outputs(self):
        self.bus.mode = 3
        with self.hidden_connectors():
            self.client._device_info()
            with self.assertRaisesRegex(OSError, 'Cannot read connector status'):
                self.client._check_outputs(3)
        self.assertIsNone(self.client.connectors)
        self.assertFalse(self.bus.writes())

    def test_empty_connector_cache_survives_integrated_mode(self):
        self.known_devices()
        with patch.object(gpu_cardwire.glob, 'glob', return_value=[]):
            self.client.request('status')
        self.assertEqual(self.client.connectors, [])
        with patch.object(gpu_cardwire.glob, 'glob', wraps=gpu_cardwire.glob.glob) as scan:
            self.client.request('eco')
            scan.assert_called_once_with(hw.p('/sys/class/drm/card1-*'))
            self.client.request('status')
            scan.assert_called_once()
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(self.client.connectors, ['/sys/class/drm/card1-HDMI-A-1/status'])

    def test_unknown_connector_status_refuses_eco(self):
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'unknown')
        with self.assertRaisesRegex(OSError, 'Cannot read connector status'):
            self.client.request('eco')
        self.assertFalse(self.bus.writes())

    def test_retry_applies_by_ten_seconds_after_service_ready_at_six(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.error = 'not ready'
        d.apply_gpu_target('eco')
        self.assertEqual(gpu_cardwire._read_failure[0], 0)
        probes = []
        for tick in range(1, 11):
            now.return_value = tick
            if tick == 6:
                self.bus.error = None
            before = len(self.bus.calls)
            d.tick()
            if len(self.bus.calls) > before:
                probes.append(tick)
        self.assertEqual(probes, [5, 10])
        self.assertEqual(self.bus.mode, 0)
        self.assertIsNone(d.gpu_retry)

    def test_retry_updates_changed_notice_but_suppresses_same_text(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        notice = self.patch(d, 'set_notice', wraps=d.set_notice)
        self.bus.error = 'first error'
        d.apply_gpu_target('eco')
        now.return_value = 5
        d.tick()
        self.assertEqual(notice.call_count, 1)
        self.bus.error = 'different error'
        now.return_value = 10
        d.tick()
        self.assertEqual(notice.call_count, 2)
        self.assertIn('different error', d.notice)
        now.return_value = 15
        d.tick()
        self.assertEqual(notice.call_count, 2)

    def test_selection_bypasses_negative_available_cache(self):
        d = self.make_daemon()
        self.bus.active = False
        self.assertFalse(gpu_cardwire.available())
        before = len(self.bus.calls)
        self.bus.active = True
        d.set_gpu_backend('cardwire')
        self.assertEqual(self.bus.calls[before][0], ['systemctl', 'is-active', '--quiet', 'cardwired.service'])
        self.assertEqual(self.bus.calls[before + 1][0][3], 'get-property')
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')

    def test_selection_bypasses_status_error_cooldown(self):
        d = self.make_daemon()
        self.bus.error = 'not ready'
        with self.assertRaises(OSError):
            self.client.request('status')
        self.bus.error = None
        d.set_gpu_backend('cardwire')
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        self.assertIsNone(gpu_cardwire._cached_error())

    def test_selection_rechecks_cached_available_service(self):
        d = self.make_daemon()
        self.assertTrue(gpu_cardwire.available())
        self.bus.active = False
        before = len(self.bus.calls)
        with self.assertRaisesRegex(ValueError, 'cardwire is not running'):
            d.set_gpu_backend('cardwire')
        self.assertEqual(len(self.bus.calls), before + 1)
        self.assertEqual(d.cfg['gpu_backend'], 'firmware')
        self.assertFalse(self.bus.writes())

    def test_missing_unit_files_cost_no_subprocess_for_available_or_state(self):
        self.patch(gpu_cardwire, 'installed', new=INSTALLED)
        self.patch(gpu_cardwire.os.path, 'exists', return_value=False)
        self.run.side_effect = AssertionError('No subprocess for absent cardwire')
        for backend in ('firmware', 'cardwire'):
            gpu_engine.set_config_backend(backend)
            self.assertFalse(gpu_cardwire.available())
            self.assertFalse(gpu_cardwire.available(fresh=True))
            self.assertFalse(gpu.state()['cardwire_available'])
        self.run.assert_not_called()

    def test_installed_checks_all_supported_unit_directories(self):
        for path in ('/usr/lib/systemd/system/cardwired.service', '/etc/systemd/system/cardwired.service',
                     '/lib/systemd/system/cardwired.service', None):
            with patch.object(gpu_cardwire.os.path, 'exists', side_effect=lambda p: p == path) as exists:
                self.assertEqual(INSTALLED(), path is not None)
                self.assertLessEqual(exists.call_count, 3)
        self.assertFalse(self.bus.calls)

    def test_stopped_enabled_integrated_close_refuses_without_writing(self):
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': 'integrated'}))
        with self.assertRaisesRegex(OSError, 'cardwire will block the dGPU again at its next start'):
            self.client.close(strict=True)
        self.assertFalse(self.bus.writes())
        self.assertEqual(sum(args[1] == 'show' for args, _ in self.bus.calls), 1)

    def test_stopped_enabled_smart_preflight_preserves_backend(self):
        d = self.make_daemon('cardwire', 'eco')
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': 'smart'}))
        reset = self.patch(gpu_engine, 'reset')
        for backend in ('firmware', 'ebpf'):
            with self.assertRaisesRegex(OSError, 'cardwire will block the dGPU again'):
                d.set_gpu_backend(backend)
            self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        reset.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_stopped_enabled_hybrid_and_manual_are_released(self):
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        for mode in ('hybrid', 'manual'):
            self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': mode}))
            self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_stopped_enabled_without_mode_file_is_released(self):
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.client.close(strict=True)
        self.assertFalse(self.bus.writes())
        self.assertTrue(any(args[1] == 'show' for args, _ in self.bus.calls))

    def test_stopped_unenabled_blocking_modes_are_released(self):
        self.bus.active = False
        for state in ('disabled', 'static', ''):
            self.bus.unit_file_state = state
            for mode in ('integrated', 'smart'):
                self.put('/var/lib/cardwire/mode.json', json.dumps({'mode': mode}))
                self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_starting_and_reloading_close_are_not_released(self):
        self.bus.active = False
        for state in ('activating', 'reloading'):
            self.bus.active_state = state
            with self.assertRaisesRegex(OSError, 'cardwired is starting; try again in a few seconds'):
                self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_auto_restart_preflight_is_not_released(self):
        d = self.make_daemon('cardwire')
        self.bus.active, self.bus.sub_state = False, 'auto-restart'
        with self.assertRaisesRegex(OSError, 'cardwired is starting; try again in a few seconds'):
            d.set_gpu_backend('firmware')
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        self.assertFalse(self.bus.writes())

    def test_active_nonhybrid_ebpf_guidance_requires_standard_first(self):
        d = self.make_daemon('cardwire', 'eco')
        reset = self.patch(gpu_engine, 'reset')
        for mode in (0, 2, 3):
            self.bus.mode = mode
            with self.assertRaisesRegex(ValueError, 'Choose Standard in Boreas first, then stop cardwired'):
                d.set_gpu_backend('ebpf')
        reset.assert_not_called()
        self.assertFalse(self.bus.writes())

    def test_active_hybrid_ebpf_guidance_only_requires_stopping(self):
        d = self.make_daemon('cardwire')
        with self.assertRaisesRegex(ValueError, '^Stop cardwired first'):
            d.set_gpu_backend('ebpf')
        self.assertFalse(self.bus.writes())

    def test_users_scan_is_cached_for_five_seconds(self):
        now = self.patch(gpu_cardwire.time, 'monotonic', return_value=0)
        proc = self.patch(gpu, '_proc_pids', return_value={'42'})
        self.patch(gpu, '_comm', return_value='game')
        self.assertEqual(self.client.request('status')['users'], ['game(42)'])
        proc.assert_called_once_with(self.client.nodes, budget=1.5)
        proc.return_value = set()
        now.return_value = 4.99
        self.assertEqual(self.client.request('status')['users'], ['game(42)'])
        self.assertEqual(proc.call_count, 1)
        now.return_value = 5
        self.assertEqual(self.client.request('status')['users'], [])
        self.assertEqual(proc.call_count, 2)

    def test_users_scan_stops_inside_large_fd_directory_at_budget(self):
        clock = [0.0]
        self.patch(gpu.time, 'monotonic', side_effect=lambda: clock[0])
        self.patch(gpu, 'PROC', '/fake-proc')
        def entries(path):
            return ['1', '2', '3'] if path == '/fake-proc' else ['0', '1', '2', '3']
        self.patch(gpu.os, 'listdir', side_effect=entries)
        def link(path):
            clock[0] += 0.5
            return '/dev/dri/card1' if path == '/fake-proc/1/fd/0' else '/unrelated'
        readlink = self.patch(gpu.os, 'readlink', side_effect=link)
        self.assertEqual(PROC_PIDS(['/dev/dri/card1'], budget=1.5), {'1'})
        self.assertEqual(clock[0], 1.5)
        self.assertEqual([c.args[0] for c in readlink.call_args_list],
                         ['/fake-proc/1/fd/0', '/fake-proc/2/fd/0', '/fake-proc/2/fd/1'])

    def test_users_scan_stops_before_next_process_at_budget(self):
        self.patch(gpu.time, 'monotonic', side_effect=[0, 0, 0, 1.5])
        self.patch(gpu, 'PROC', '/fake-proc')
        listing = self.patch(gpu.os, 'listdir', side_effect=[['1', '2'], ['0']])
        self.patch(gpu.os, 'readlink', return_value='/dev/dri/card1')
        self.assertEqual(PROC_PIDS(['/dev/dri/card1'], budget=1.5), {'1'})
        self.assertEqual(listing.call_count, 2)

    def assert_invalid_saved_modes_released(self, state):
        self.bus.active, self.bus.unit_file_state = False, state
        for content in ('', '[]', '{"mode": "hyb', 'null', '17',
                        '{"mode": "unknown"}', '{"mode": []}'):
            with self.subTest(content=content):
                self.put('/var/lib/cardwire/mode.json', content)
                self.assertFalse(gpu_cardwire.release_required())
                self.client.close(strict=True)
        self.assertFalse(self.bus.writes())

    def test_enabled_invalid_saved_modes_default_to_hybrid(self):
        self.assert_invalid_saved_modes_released('enabled')

    def test_disabled_invalid_saved_modes_are_released(self):
        self.assert_invalid_saved_modes_released('disabled')

    def test_missing_unit_invalid_saved_modes_are_released(self):
        self.assert_invalid_saved_modes_released('')

    def test_unenabled_release_never_opens_saved_mode_file(self):
        self.bus.active = False
        for state in ('disabled', 'static', ''):
            self.bus.unit_file_state = state
            with self.subTest(state=state), patch('builtins.open', side_effect=AssertionError('Do not read mode.json')):
                self.assertFalse(gpu_cardwire.release_required())
                self.client.close(strict=True)

    def test_invalid_saved_mode_allows_backend_exit(self):
        d = self.make_daemon('cardwire')
        self.bus.active, self.bus.unit_file_state = False, 'enabled'
        self.put('/var/lib/cardwire/mode.json', '[]')
        d.set_gpu_backend('firmware')
        self.assertEqual(d.cfg['gpu_backend'], 'firmware')
        self.assertFalse(self.bus.writes())

    def test_eco_rescans_connector_added_after_status(self):
        self.client.request('status')
        self.put('/sys/class/drm/card1-DP-2/status', 'connected')
        with self.assertRaisesRegex(OSError, 'A display is connected'):
            self.client.request('eco')
        self.assertIn('/sys/class/drm/card1-DP-2/status', self.client.connectors)
        self.assertFalse(self.bus.writes())

    def test_eco_rescans_connector_removed_after_status(self):
        self.put('/sys/class/drm/card1-DP-2/status', 'disconnected')
        self.client.request('status')
        os.remove(hw.p('/sys/class/drm/card1-DP-2/status'))
        os.rmdir(hw.p('/sys/class/drm/card1-DP-2'))
        self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertNotIn('/sys/class/drm/card1-DP-2/status', self.client.connectors)

    def test_status_mode_race_does_not_cache_hidden_empty_connectors(self):
        self.known_devices()
        def hidden(pattern):
            self.bus.mode = 0
            return []
        with patch.object(gpu_cardwire.glob, 'glob', side_effect=hidden):
            self.client.request('status')
        self.assertIsNone(self.client.connectors)
        self.bus.mode = 1
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'connected')
        with self.assertRaisesRegex(OSError, 'A display is connected'):
            self.client.request('eco')
        self.assertFalse(self.bus.writes())

    def test_eco_mode_race_refuses_hidden_empty_scan(self):
        self.known_devices()
        self.client.request('status')
        previous = list(self.client.connectors)
        def hidden(pattern):
            self.bus.mode = 3
            return []
        with patch.object(gpu_cardwire.glob, 'glob', side_effect=hidden):
            with self.assertRaisesRegex(OSError, 'Cannot read connector status'):
                self.client.request('eco')
        self.assertEqual(self.client.connectors, previous)
        self.assertFalse(self.bus.writes())

    def test_connector_removed_during_check_is_rescanned(self):
        read = hw.read
        def unplug(path):
            if path == '/sys/class/drm/card1-HDMI-A-1/status':
                os.remove(hw.p(path))
                os.rmdir(hw.p(os.path.dirname(path)))
                return None
            return read(path)
        with patch.object(hw, 'read', side_effect=unplug):
            self.assertEqual(self.client.request('eco')['policy'], 'eco')
        self.assertEqual(self.client.connectors, [])

    def test_retry_success_clears_its_failure_notice(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.error = 'not ready'
        d.apply_gpu_target('eco')
        self.assertEqual(d.notice, d.gpu_retry['message'])
        self.bus.error = None
        now.return_value = 5
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(d.notice, '')

    def test_retry_success_preserves_a_newer_notice(self):
        d = self.make_daemon('cardwire', 'standard')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.error = 'not ready'
        d.apply_gpu_target('standard')
        d.set_notice('newer notice')
        self.bus.error = None
        now.return_value = 5
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(d.notice, 'newer notice')

    def test_retry_success_clears_changed_write_failure_notice(self):
        d = self.make_daemon('cardwire', 'eco')
        self.tick_ready(d)
        now = self.patch(daemon.time, 'monotonic', return_value=0)
        self.bus.ignore_write = True
        d.apply_gpu_target('eco')
        self.assertIn('Could not change the GPU mode:', d.notice)
        self.assertEqual(d.notice, d.gpu_retry['message'])
        self.bus.ignore_write = False
        now.return_value = 5
        d.tick()
        self.assertIsNone(d.gpu_retry)
        self.assertEqual(d.notice, '')

    def assert_eco_write_rollback(self, mode, failed_mode, timeout=False, written=False):
        self.bus.mode, self.client.mode_written = mode, written
        run = self.bus.run
        def fail(args, **kwargs):
            result = run(args, **kwargs)
            if args[3] == 'set-property' and args[-1] == str(failed_mode):
                if timeout:
                    raise subprocess.TimeoutExpired(args, 30)
                return subprocess.CompletedProcess(args, 1, '', 'org.freedesktop.DBus.Error.Failed: write failed')
            return result
        self.run.side_effect = fail
        message = 'cardwire did not answer in time' if timeout else 'write failed'
        with self.assertRaisesRegex(OSError, message):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, mode)
        self.assertEqual([args[-1] for args in self.bus.writes()],
                         ['1', str(mode)] if failed_mode == 1 else ['1', '0', str(mode)])
        self.assertEqual(self.client.mode_written, written)

    def test_smart_failed_integrated_write_restores_smart(self):
        self.assert_eco_write_rollback(3, 0)

    def test_manual_integrated_timeout_restores_manual(self):
        self.assert_eco_write_rollback(2, 0, timeout=True)

    def test_failed_hybrid_write_after_apply_restores_smart(self):
        self.assert_eco_write_rollback(3, 1)

    def test_failed_hybrid_write_timeout_restores_manual(self):
        self.assert_eco_write_rollback(2, 1, timeout=True)

    def test_successful_rollback_preserves_previous_mode_written(self):
        self.assert_eco_write_rollback(3, 0, written=True)

    def test_hybrid_verification_failure_restores_manual(self):
        self.bus.mode = 2
        self.bus.ignore_write = True
        with self.assertRaisesRegex(OSError, 'cardwire did not apply the requested policy'):
            self.client.request('eco')
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '2'])
        self.assertFalse(self.client.mode_written)

    def test_integrated_verification_failure_restores_smart(self):
        self.bus.mode = 3
        run = self.bus.run
        def ignore_integrated(args, **kwargs):
            self.bus.ignore_write = args[3] == 'set-property' and args[-1] == '0'
            return run(args, **kwargs)
        self.run.side_effect = ignore_integrated
        with self.assertRaisesRegex(OSError, 'cardwire did not apply the requested policy'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 3)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '0', '3'])
        self.assertFalse(self.client.mode_written)

    def test_connector_refusal_survives_failed_smart_rollback(self):
        self.bus.mode = 3
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'connected')
        run = self.bus.run
        def fail_rollback(args, **kwargs):
            if args[3] == 'set-property' and args[-1] == '3':
                self.bus.calls.append((args, kwargs))
                return subprocess.CompletedProcess(args, 1, '', 'org.freedesktop.DBus.Error.Failed: restore failed')
            return run(args, **kwargs)
        self.run.side_effect = fail_rollback
        with self.assertRaisesRegex(OSError, 'A display is connected.*; rollback failed: .*restore failed'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 1)
        self.assertTrue(self.client.mode_written)
        self.assertEqual([args[-1] for args in self.bus.writes()], ['1', '3'])

    def test_integrated_failure_survives_failed_manual_rollback(self):
        self.bus.mode = 2
        run = self.bus.run
        def fail(args, **kwargs):
            if args[3] == 'set-property' and args[-1] in ('0', '2'):
                self.bus.calls.append((args, kwargs))
                detail = 'primary failure' if args[-1] == '0' else 'secondary failure'
                return subprocess.CompletedProcess(args, 1, '', 'org.freedesktop.DBus.Error.Failed: ' + detail)
            return run(args, **kwargs)
        self.run.side_effect = fail
        with self.assertRaisesRegex(OSError, 'primary failure; rollback failed: .*secondary failure'):
            self.client.request('eco')
        self.assertEqual(self.bus.mode, 1)
        self.assertTrue(self.client.mode_written)

    def test_never_started_helper_can_switch_despite_real_start_guard(self):
        d = self.make_daemon('ebpf', 'eco')
        old = gpu_engine._instance = gpu_engine.Engine()
        with patch.object(gpu_engine.subprocess, 'Popen') as spawn:
            with self.assertRaisesRegex(OSError, "Stop cardwired before selecting Boreas's embedded eBPF engine"):
                old._start()
            self.assertIsNone(old.process)
            with patch.object(old, 'request', wraps=old.request) as request:
                d.set_gpu_backend('cardwire')
            request.assert_not_called()
            spawn.assert_not_called()
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        self.assertEqual(self.bus.mode, 0)

    def test_exited_helper_status_is_not_requested_for_transition(self):
        d = self.make_daemon('ebpf', 'eco')
        old = gpu_engine._instance = gpu_engine.Engine()
        self.patch(old, 'process', Mock(poll=Mock(return_value=1)))
        self.patch(old, 'close')
        request = self.patch(old, 'request', side_effect=AssertionError('Exited helper must not be queried'))
        d.set_gpu_backend('cardwire')
        request.assert_not_called()
        self.assertEqual(self.bus.mode, 0)
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')

    def test_live_helper_status_oserror_does_not_block_transition(self):
        d = self.make_daemon('ebpf', 'eco')
        old = gpu_engine._instance = gpu_engine.Engine()
        self.patch(old, 'process', Mock(poll=Mock(return_value=None)))
        self.patch(old, 'close')
        request = self.patch(old, 'request', side_effect=OSError('helper pipe closed'))
        d.set_gpu_backend('cardwire')
        request.assert_called_once_with('status')
        self.assertEqual(d.cfg['gpu_backend'], 'cardwire')
        self.assertEqual(self.bus.mode, 0)

    def test_stopped_helper_does_not_skip_connected_monitor_preflight(self):
        d = self.make_daemon('ebpf', 'eco')
        old = gpu_engine._instance = gpu_engine.Engine()
        request = self.patch(old, 'request', return_value={'policy': 'eco'})
        self.put('/sys/class/drm/card1-HDMI-A-1/status', 'connected')
        with patch.object(old, 'close') as close:
            with self.assertRaisesRegex(OSError, 'A display is connected'):
                d.set_gpu_backend('cardwire')
            close.assert_not_called()
        request.assert_not_called()
        self.assertFalse(self.bus.writes())

    def assert_live_eco_helper_skips_preflight(self, target):
        d = self.make_daemon('ebpf', target)
        old = gpu_engine._instance = gpu_engine.Engine()
        self.patch(old, 'process', Mock(poll=Mock(return_value=None)))
        request = self.patch(old, 'request', return_value={'policy': 'eco'})
        released, checks = [], []
        original = gpu_cardwire.Client._check_outputs
        def check(client, mode):
            self.assertTrue(released)
            checks.append(mode)
            return original(client, mode)
        with patch.object(old, 'close', side_effect=lambda **kw: released.append(True)), \
                patch.object(gpu_cardwire.Client, '_check_outputs', check):
            d.set_gpu_backend('cardwire')
        request.assert_called_once_with('status')
        self.assertEqual(checks, [1])

    def test_live_eco_helper_skips_preflight_until_release(self):
        self.assert_live_eco_helper_skips_preflight('eco')

    def test_live_eco_helper_battery_optimized_skips_preflight_until_release(self):
        self.patch(hw, 'ac_online', return_value=False)
        self.assert_live_eco_helper_skips_preflight('optimized')

    def assert_busctl_exception_is_sanitized(self, exc, expected, command):
        self.run.side_effect = exc
        with contextlib.redirect_stderr(io.StringIO()) as log:
            with self.assertRaises(OSError) as raised:
                self.client.request(command)
        self.assertEqual(str(raised.exception), expected)
        self.assertNotIn('--system', str(raised.exception))
        self.assertNotIn(gpu_cardwire.SERVICE, str(raised.exception))
        self.assertIn(str(exc), log.getvalue())

    def test_read_timeout_hides_argv_and_logs_detail(self):
        args = ['busctl', '--system', '--json=short', 'get-property', gpu_cardwire.SERVICE]
        self.assert_busctl_exception_is_sanitized(subprocess.TimeoutExpired(args, 3),
                                                'cardwire did not answer in time', 'status')

    def test_write_timeout_hides_argv_and_logs_detail(self):
        args = ['busctl', '--system', 'set-property', gpu_cardwire.SERVICE]
        self.assert_busctl_exception_is_sanitized(subprocess.TimeoutExpired(args, 30),
                                                'cardwire did not answer in time', 'standard')

    def test_missing_busctl_hides_errno_and_logs_detail(self):
        self.assert_busctl_exception_is_sanitized(FileNotFoundError(2, 'No such file or directory', 'busctl'),
                                                'busctl not found', 'status')

    def test_other_subprocess_failure_hides_argv_and_logs_detail(self):
        exc = subprocess.CalledProcessError(1, ['busctl', '--system', gpu_cardwire.SERVICE])
        self.assert_busctl_exception_is_sanitized(exc, 'cardwire D-Bus request failed', 'status')
