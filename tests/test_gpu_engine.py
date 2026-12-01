"""GPU routing must never fall back to firmware after a cardwire error."""
import os
import unittest
from unittest.mock import Mock, patch
import os as _os  # noqa: E402
import sys as _sys  # noqa: E402
_sys.path.insert(0, _os.path.join(_os.path.dirname(__file__), ".."))  # run from tests/ too
from boreas import gpu, gpu_cardwire, gpu_engine, hw


class CardwireIsolation(unittest.TestCase):
    """Default to an absent cardwire installation, independently for every test."""
    def setUp(self):
        super().setUp()
        original_run = gpu_cardwire.subprocess.run
        def run(args, *pos, **kwargs):
            if isinstance(args, (list, tuple)) and args:
                if args[0] == "systemctl":
                    return gpu_cardwire.subprocess.CompletedProcess(args, 4, "", "Test service is not installed")
                if args[0] == "busctl":
                    raise AssertionError("Unmocked cardwire D-Bus call")
            return original_run(args, *pos, **kwargs)
        subprocess_patch = patch.object(gpu_cardwire.subprocess, "run", side_effect=run)
        subprocess_patch.start()
        self.addCleanup(subprocess_patch.stop)
        for obj, name, value in ((gpu_cardwire, "installed", lambda: False),
                                  (gpu_cardwire, "_available_cache", (float("-inf"), False)),
                                  (gpu_cardwire, "_active_cache", (float("-inf"), False)),
                                  (gpu_cardwire, "_read_failure", (float("-inf"), None)),
                                  (gpu_engine, "_instance", None),
                                  (gpu_engine, "_config_backend", "firmware")):
            patcher = patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class RoutingTests(CardwireIsolation):
    def test_cardwire_never_uses_firmware_even_on_failure(self):
        backend = Mock()
        backend.set_eco.side_effect = OSError("cardwire failed")
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="cardwire"), patch.object(gpu_engine, "get", return_value=backend), patch.object(gpu, "_detach_dgpu") as detach, patch.object(hw, "set_attr") as write:
            with self.assertRaises(OSError):
                gpu.set_eco(True)
            detach.assert_not_called()
            write.assert_not_called()

    def test_hidden_state_is_read_from_engine(self):
        backend = Mock()
        backend.request.return_value = {"policy": "eco", "runtime_status": "active", "power_state": "D0", "users": ["game(1)"]}
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="cardwire"), patch.object(gpu_engine, "get", return_value=backend), patch.object(hw, "get_attr", return_value=Mock(current=1)), patch.object(hw, "read_int", return_value=0), patch.object(gpu, "dgpu_runtime_status") as probe:
            st = gpu.state()
            self.assertEqual(st["mode"], "eco")
            self.assertEqual(st["dgpu_runtime"], "active")  # blocked != asleep
            self.assertEqual(st["engine"]["power_state"], "D0")
            probe.assert_not_called()

    def test_failed_status_is_unknown_not_standard(self):
        backend = Mock()
        backend.request.side_effect = OSError("unavailable")
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="cardwire"), patch.object(gpu_engine, "get", return_value=backend), patch.object(hw, "get_attr", return_value=None), patch.object(hw, "read_int", return_value=0):
            st = gpu.state()
            self.assertEqual(st["mode"], "unknown")
            self.assertIn("unavailable", st["backend_error"])

    def test_mux_ultimate_does_not_start_engine(self):
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="cardwire"), patch.object(gpu_engine, "get") as get, patch.object(hw, "get_attr", return_value=Mock(current=0)), patch.object(hw, "read_int", return_value=0):
            self.assertEqual(gpu.state()["mode"], "ultimate")
            get.assert_not_called()

    def test_firmware_is_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(gpu_engine.selected())


class BackendSwitchTests(CardwireIsolation):
    def setUp(self):
        super().setUp()
        import tempfile
        import threading
        from boreas import config, daemon
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = daemon.Daemon.__new__(daemon.Daemon)
        self.d.cfg = config.Config(self.tmp.name + "/config.json")
        self.d.lock = threading.RLock()
        self.d.notice = ""
        self.d.apply_gpu_target = Mock(return_value={})
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(gpu_engine.set_config_backend, None)
        self.backend = Mock()
        self.getter = patch.object(gpu_engine, "get", return_value=self.backend)
        self.getter.start()
        self.addCleanup(self.getter.stop)
        self.reset = patch.object(gpu_engine, "reset")
        self.reset_mock = self.reset.start()
        self.addCleanup(self.reset.stop)
        for name, value in (("supported", True),):
            patcher = patch.object(gpu, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("installed", True), ("available", True)):
            patcher = patch.object(gpu_cardwire, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (("available_modes", {0, 1}), ("preflight", 1)):
            patcher = patch.object(gpu_cardwire.Client, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(hw, "get_attr", side_effect=lambda name: Mock(current=1) if name == "gpu_mux_mode" else Mock(current=0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failed_policy_application_restores_choice(self):
        self.d.cfg["gpu_target"] = "eco"
        self.d.apply_gpu_target.side_effect = OSError("monitor attached")
        with self.assertRaisesRegex(OSError, "monitor attached"):
            self.d.set_gpu_backend("cardwire")
        self.assertEqual(self.d.cfg["gpu_backend"], "firmware")
        self.assertEqual(self.d.cfg["gpu_target"], "eco")
        self.assertFalse(os.path.exists(self.d.cfg.path))

    def test_on_off_on_releases_and_recreates_client(self):
        self.d.set_gpu_backend("cardwire")
        self.d.set_gpu_backend("firmware")
        self.assertEqual(self.d.cfg["gpu_target"], "standard")
        self.reset_mock.assert_called_once()
        self.d.set_gpu_backend("cardwire")
        self.assertTrue(gpu_engine.selected())
        self.assertEqual(self.d.apply_gpu_target.call_count, 2)

    def test_disable_in_ultimate_never_writes_mux_or_requests_reboot(self):
        self.d.cfg["gpu_backend"] = "cardwire"
        self.d.cfg["gpu_target"] = "ultimate"
        with patch.object(hw, "get_attr", return_value=Mock(current=0)), patch.object(gpu, "set_mux") as mux:
            result = self.d.set_gpu_backend("firmware")
        self.assertEqual(result, {"backend": "firmware"})
        self.assertEqual(self.d.cfg["gpu_target"], "ultimate")
        self.d.apply_gpu_target.assert_not_called()
        mux.assert_not_called()

    def test_disable_preserves_pending_ultimate_request(self):
        self.d.cfg["gpu_backend"] = "cardwire"
        self.d.cfg["gpu_target"] = "ultimate"
        self.d.set_gpu_backend("firmware")
        self.assertEqual(self.d.cfg["gpu_target"], "ultimate")
        self.d.apply_gpu_target.assert_not_called()

    def test_environment_override_is_not_silently_ignored(self):
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="cardwire"):
            with self.assertRaisesRegex(ValueError, "override"):
                self.d.set_gpu_backend("firmware")
        self.assertFalse(os.path.exists(self.d.cfg.path))

    def test_save_failure_restores_runtime_backend(self):
        with patch.object(self.d.cfg, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.d.set_gpu_backend("cardwire")
        self.assertFalse(gpu_engine.selected())
        self.assertEqual(self.d.cfg["gpu_backend"], "firmware")

    def test_firmware_save_failure_restores_previous_cardwire_policy(self):
        self.d.cfg["gpu_backend"] = "cardwire"
        self.d.cfg["gpu_target"] = "eco"
        gpu_engine.set_config_backend("cardwire")
        with patch.object(self.d.cfg, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.d.set_gpu_backend("firmware")
        self.assertTrue(gpu_engine.selected())
        self.d.apply_gpu_target.assert_called_with("eco", explicit=True)


class FaultRecoveryTests(CardwireIsolation):
    """Backend failures preserve the selected policy without resetting the client."""
    def setUp(self):
        super().setUp()
        import tempfile
        import threading
        from boreas import config, daemon
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = daemon.Daemon.__new__(daemon.Daemon)
        self.d.cfg = config.Config(self.tmp.name + "/config.json")
        self.d.lock = threading.RLock()
        self.d.notice = ""
        self.d.eco_stuck = False
        self.env = patch.dict(os.environ, BOREAS_GPU_BACKEND="cardwire")
        self.env.start()
        self.addCleanup(self.env.stop)
        for name, value in (("supported", True), ("set_eco", None)):
            patcher = patch.object(gpu, name, return_value=value)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.faulted = {"backend_error": "cardwire unavailable", "mode": "unknown", "mux": 1,
                        "has_mux": True, "pending_reboot": False}

    def test_periodic_apply_never_resets_faulted_client(self):
        with patch.object(gpu, "state", return_value=self.faulted), patch.object(gpu_engine, "reset") as reset:
            self.assertEqual(self.d.apply_gpu_target("eco"), {})
        reset.assert_not_called()
        self.set_eco.assert_not_called()
        self.assertIn("unavailable", self.d.notice)

    def test_firmware_backend_error_is_not_reset(self):
        with patch.dict(os.environ, BOREAS_GPU_BACKEND="firmware"), \
                patch.object(gpu, "state", return_value=self.faulted), patch.object(gpu_engine, "reset") as reset:
            with self.assertRaises(OSError):
                self.d.apply_gpu_target("standard", explicit=True)
        reset.assert_not_called()
