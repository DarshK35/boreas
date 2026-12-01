"""Client for the installed cardwired service, without an embedded helper."""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import threading
import time

from . import hw

SERVICE = "org.opengamingcollective.cardwire"
UNIT = "cardwired.service"
ROOT = "/org/opengamingcollective/cardwire"
MODE = SERVICE + ".Mode"
GPU = SERVICE + ".Gpu"
READ_TIMEOUT = 3
WRITE_TIMEOUT = 30
READ_RETRY = 30
USERS_CACHE = 5
USERS_SCAN_BUDGET = 1.5
AVAILABLE_MODES_CACHE = 60
_available_cache = (float("-inf"), False)
_active_cache = (float("-inf"), False)
_available_modes_cache = (float("-inf"), None)
_read_failure = (float("-inf"), None)


def _busctl(*args, write=False, typed=False, record_failure=True):
    global _read_failure
    try:
        result = subprocess.run(["busctl", "--system", "--json=short", *args],
                                capture_output=True, text=True,
                                timeout=WRITE_TIMEOUT if write else READ_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"cardwire busctl: {exc}", file=sys.stderr, flush=True)
        if isinstance(exc, subprocess.TimeoutExpired):
            error = OSError("cardwire did not answer in time")
        elif isinstance(exc, FileNotFoundError):
            error = OSError("busctl not found")
        else:
            error = OSError("cardwire D-Bus request failed")
    else:
        error = None
        if result.returncode:
            detail = result.stderr.strip()
            error = OSError(f"cardwire D-Bus request failed: {detail}" if detail else
                            "cardwire D-Bus request failed")
    if error is not None:
        if not write and record_failure:
            _read_failure = (time.monotonic(), error)
        raise error
    if not write:
        try:
            response = json.loads(result.stdout)
        except ValueError:
            raise ValueError("Invalid cardwire D-Bus response") from None
        if not isinstance(response, dict) or "data" not in response:
            raise ValueError("Invalid cardwire D-Bus response")
        return response if typed else response["data"]


def service_active():
    return subprocess.run(["systemctl", "is-active", "--quiet", UNIT],
                          capture_output=True, text=True, timeout=READ_TIMEOUT).returncode == 0


def cached_service_active(fresh=False):
    """Share the service probe with available() during status polling."""
    global _active_cache
    now = time.monotonic()
    if fresh or now - _active_cache[0] >= 10:
        try:
            active = installed() and service_active()
        except (OSError, subprocess.SubprocessError):
            active = False
        _active_cache = (now, active)
    return _active_cache[1]


def change_service(verb, now=False):
    """Control only the fixed cardwire unit, on explicit daemon requests."""
    if verb not in ("enable", "disable", "start", "stop") or (now and verb not in ("enable", "disable")):
        raise ValueError("Invalid cardwired service operation")
    args = ["systemctl", verb, *(["--now"] if now else []), UNIT]
    try:
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired as exc:
            detail = exc.stderr or ""
            if isinstance(detail, bytes):
                detail = detail.decode(errors="replace")
            detail = detail.strip()
            raise OSError(f"cardwired service operation timed out: {detail}" if detail else
                          "cardwired service operation timed out") from exc
        except OSError as exc:
            detail = str(exc).strip()
            raise OSError(f"cardwired service operation failed: {detail}" if detail else
                          "cardwired service operation failed") from exc
        if result.returncode:
            detail = result.stderr.strip()
            raise OSError(f"cardwired service operation failed: {detail}" if detail else
                          "cardwired service operation failed")
    finally:
        clear_caches()


def service_state():
    """Return the active and enabled state before a service transaction."""
    try:
        active = service_active()
        if not active and not installed():
            return False, False
        result = subprocess.run(["systemctl", "show", "-p", "ActiveState,UnitFileState",
                                 "-p", "SubState", UNIT],
                                capture_output=True, text=True, timeout=READ_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise OSError("cardwired service operation timed out") from exc
    if result.returncode:
        detail = result.stderr.strip()
        raise OSError(f"cardwired service operation failed: {detail}" if detail else
                      "cardwired service operation failed")
    state = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    return active, state.get("UnitFileState") == "enabled"


def wait_ready(timeout=15):
    """Wait a bounded interval for both systemd and the D-Bus Mode property."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if service_active() and _mode() in (0, 1, 2, 3):
                return
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    raise OSError("cardwired did not answer on D-Bus after it was started")


def installed():
    return any(os.path.exists(path + "/" + UNIT) for path in
               ("/usr/lib/systemd/system", "/etc/systemd/system", "/lib/systemd/system"))


def clear_caches():
    global _available_cache, _active_cache, _available_modes_cache, _read_failure
    _available_cache = (float("-inf"), False)
    _active_cache = (float("-inf"), False)
    _available_modes_cache = (float("-inf"), None)
    _read_failure = (float("-inf"), None)


def release_required():
    """An inactive daemon can still be about to restore a saved blocking mode."""
    if service_active():
        return True
    result = subprocess.run(["systemctl", "show", "-p", "ActiveState,UnitFileState",
                             "-p", "SubState", UNIT],
                            capture_output=True, text=True, timeout=READ_TIMEOUT)
    state = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (state.get("ActiveState") in ("activating", "reloading")
            or state.get("SubState") == "auto-restart"):
        raise OSError("cardwired is starting; try again in a few seconds")
    if state.get("UnitFileState") != "enabled":
        return False
    try:
        with open(hw.p("/var/lib/cardwire/mode.json")) as stream:
            saved = json.load(stream)
    except (FileNotFoundError, ValueError):
        saved = {}
    # cardwire v0.12.3 falls back to Hybrid when its saved state cannot be parsed.
    mode = saved.get("mode", "hybrid") if isinstance(saved, dict) else "hybrid"
    if mode in ("integrated", "smart"):
        raise OSError("cardwire will block the dGPU again at its next start: start cardwired so Boreas can switch it to Hybrid, or disable it (sudo systemctl disable cardwired)")
    return False


def _cached_error():
    return _read_failure[1] if time.monotonic() - _read_failure[0] < READ_RETRY else None


def _values(data):
    if isinstance(data, dict):
        for key, value in data.items():
            yield key
            yield from _values(value)
    elif isinstance(data, list):
        for value in data:
            yield from _values(value)
    else:
        yield data


def _mode():
    data = _busctl("get-property", SERVICE, ROOT, MODE, "Mode")
    while isinstance(data, list) and len(data) == 1:
        data = data[0]
    if type(data) is not int or data not in (0, 1, 2, 3):
        raise ValueError("Invalid cardwire Mode")
    return data


def available(fresh=False) -> bool:
    """A running service with a readable Mode; failed probes never escape to callers."""
    global _available_cache, _available_modes_cache, _read_failure
    if fresh:
        _available_modes_cache = (float("-inf"), None)
    if not installed():
        return False
    now = time.monotonic()
    if not fresh and _cached_error() is not None:
        return False
    if not fresh and now - _available_cache[0] < 10:
        return _available_cache[1]
    try:
        ok = cached_service_active(fresh=fresh) and _mode() in (0, 1, 2, 3)
    except (OSError, ValueError, subprocess.SubprocessError):
        ok = False
    _available_cache = (now, ok)
    if ok and fresh:
        _read_failure = (float("-inf"), None)
    return ok


class Client:
    def __init__(self):
        self.lock = threading.RLock()
        self.device = None
        self.nodes = []
        self.cards = []
        self.gpu_path = None
        self.connectors = None
        self.mode_written = False
        self.last_error = ""
        self.users_cache = (float("-inf"), [])

    def available_modes(self, fresh=True):
        """User requests query D-Bus; polling keeps the last known modes on failure."""
        global _available_modes_cache
        now = time.monotonic()
        if not fresh and now - _available_modes_cache[0] < AVAILABLE_MODES_CACHE:
            return set(_available_modes_cache[1] or ())
        try:
            data = _busctl("call", SERVICE, ROOT, MODE, "AvailableModes", record_failure=fresh)
            names = {"integrated": 0, "hybrid": 1, "manual": 2, "smart": 3}
            modes = {v if type(v) is int else names[v.lower()]
                     for v in _values(data)
                     if (type(v) is int and v in range(4))
                     or (isinstance(v, str) and v.lower() in names)}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if fresh:
                raise OSError(str(exc)) from exc
            modes = _available_modes_cache[1]
        _available_modes_cache = (now, modes)
        return set(modes or ())

    def _device_info(self):
        from . import gpu
        if self.device is not None:
            return self.device
        candidates, unknown = [], False
        objects = _busctl("call", SERVICE, ROOT, "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
        paths = sorted({v for v in _values(objects) if isinstance(v, str)
                        and re.fullmatch(re.escape(ROOT) + r"/Gpu/[0-9]+", v)})
        for path in paths:
            try:
                response = _busctl("call", SERVICE, path, GPU, "GetDevice", typed=True)
            except (OSError, ValueError, subprocess.SubprocessError):
                continue  # GPU objects can disappear during enumeration.
            signature = response.get("type")
            fields = response["data"]
            # busctl --json=short prints a struct reply without the outer parentheses and
            # with its members as a flat list; accept the wrapped form as well.
            if isinstance(signature, str) and signature.startswith("(") and signature.endswith(")"):
                signature = signature[1:-1]
            if signature not in ("ssuubbbbssbs", "ssuubussa{sv}"):
                unknown = True
                continue
            if isinstance(fields, list) and len(fields) == 1 and isinstance(fields[0], list):
                fields = fields[0]
            if not isinstance(fields, list):
                raise ValueError("Invalid cardwire D-Bus response")
            legacy = signature == "ssuubbbbssbs"
            if len(fields) != (12 if legacy else 9):
                raise ValueError("Invalid cardwire D-Bus response")
            discrete = fields[5] is True if legacy else type(fields[5]) is int and fields[5] == 1
            if fields[4] is not False or not discrete:
                continue
            pci, render, card = fields[1:4]
            if (not isinstance(pci, str) or not gpu.PCI_ADDR.fullmatch(pci.lower())
                    or type(render) is not int or render < 0 or type(card) is not int or card < 0):
                raise ValueError("Invalid cardwire D-Bus response")
            vendor = fields[8 if legacy else 6]
            vendor = vendor.lower() if isinstance(vendor, str) else ""
            if vendor not in ("nvidia", "amd"):
                vendors = {"0x10de": "nvidia", "0x1002": "amd"}
                vendor = vendors.get(vendor)
                if vendor is None:
                    vendor = vendors.get(hw.read("/sys/bus/pci/devices/" + pci + "/vendor"))
            minor = fields[11] if legacy else None
            if not legacy and isinstance(fields[8], dict):
                minor = fields[8].get("nvidia_minor")
            # busctl represents a variant with its type and data, including u32 NVIDIA minors.
            if isinstance(minor, dict):
                minor = next((v for v in _values(minor.get("data")) if type(v) is int), None)
            nodes = [f"/dev/dri/card{card}", f"/dev/dri/renderD{render}"]
            if vendor == "nvidia":
                if (type(minor) is int and minor >= 0) or (isinstance(minor, str) and minor.isascii() and minor.isdigit()):
                    nodes.append(f"/dev/nvidia{int(minor)}")
                nodes.append("/dev/nvidiactl")
            candidates.append((path, {"vendor": vendor, "pci": pci.lower()}, [f"card{card}"], nodes))
        if len(candidates) > 1 or (not candidates and not unknown):
            raise OSError("Could not identify the dGPU for cardwire")
        if candidates:
            if candidates[0][1]["vendor"] not in ("nvidia", "amd"):
                raise OSError("Could not identify the dGPU for cardwire")
            self.gpu_path, self.device, self.cards, self.nodes = candidates[0]
            return self.device
        return self._sysfs_device(paths)

    def _sysfs_device(self, paths):
        from . import gpu
        candidates = [(path, "nvidia") for path in gpu.nvidia_pci_devices()
                      if (hw.read(path + "/class") or "").startswith("0x03")]
        if not candidates and gpu.amd_offload_present():
            for path in sorted(glob.glob(hw.p("/sys/bus/pci/devices/*"))):
                path = path[len(hw.ROOT):]
                if gpu._amd_candidate(path, hw.read(path + "/vendor")):
                    candidates.append((path, "amd"))
        if len(candidates) != 1:
            raise OSError("Could not identify the dGPU for cardwire")
        device, vendor = candidates[0]
        if not gpu.PCI_ADDR.fullmatch(os.path.basename(device).lower()):
            raise OSError("Could not identify the dGPU for cardwire")
        self.device = {"vendor": vendor, "pci": os.path.basename(device).lower()}
        # Cache DRM nodes before Integrated blocks PCI sysfs and device-node opens.
        # /proc/PID/fd readlink still works while cardwire's blocker is active.
        names = sorted(os.path.basename(n) for n in glob.glob(hw.p(device + "/drm/*")))
        self.cards = [n for n in names if re.fullmatch(r"card[0-9]+", n)]
        self.nodes = ["/dev/dri/" + n for n in names
                      if re.fullmatch(r"(?:card|renderD)[0-9]+", n)]
        for path in paths:
            try:
                fields = _busctl("call", SERVICE, path, GPU, "GetDevice")
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            if self.device["pci"] in _values(fields):
                self.gpu_path = path
                break
        return self.device

    def _find_gpu(self):
        self._device_info()
        if self.gpu_path is None:
            raise OSError("cardwire dGPU object not found")
        return self.gpu_path

    def _power_state(self):
        for _ in range(2):
            try:
                path = self.gpu_path or self._find_gpu()
                data = _busctl("call", SERVICE, path, GPU, "PowerState")
                value = next((v for v in _values(data) if isinstance(v, str)), None)
                if value is None:
                    raise ValueError("Invalid cardwire PowerState")
                return value.strip()
            except (OSError, ValueError, subprocess.SubprocessError):
                # Object numbers and device identity are not stable; rediscover once.
                self.gpu_path = self.device = None
                self.cards, self.nodes = [], []
                self.connectors = None
                self.users_cache = (float("-inf"), [])
        return None

    def _check_outputs(self, mode, smart=False):
        if mode != 1:
            raise OSError("Cannot read connector status")
        for attempt in range(2):
            if not self._cache_connectors(mode):
                raise OSError("Cannot read connector status")
            for path in self.connectors:
                status = hw.read(path)
                if status not in ("connected", "disconnected"):
                    if attempt == 0 and not os.path.exists(hw.p(os.path.dirname(path))):
                        break  # A hot-unplugged connector needs a fresh enumeration.
                    raise OSError("Cannot read connector status")
                if status == "connected":
                    raise OSError("A display is connected to the dGPU; refusing Smart" if smart else
                                  "A display is connected to the dGPU; refusing Eco")
            else:
                return

    def _cache_connectors(self, mode):
        if mode != 1 or not self.cards:
            return False
        paths = []
        for card in self.cards:
            connectors = glob.glob(hw.p("/sys/class/drm/" + card + "-*"))
            paths.extend(path[len(hw.ROOT):] + "/status" for path in sorted(connectors))
        if _mode() != 1:
            return False  # Preserve the last visible list if cardwire hid DRM during the scan.
        self.connectors = paths
        return True

    def preflight(self, eco=False):
        """Check readability and outputs without changing cardwire's saved mode."""
        mode = _mode()
        self._device_info()
        if eco and mode == 1:
            self._check_outputs(mode)
        return mode

    def _status(self):
        from . import gpu
        if not installed():
            raise OSError("cardwire is not running: install it and enable cardwired.service")
        mode = _mode()
        if mode == 2:
            raise OSError("cardwire is in Manual mode; choose Eco or Standard in Boreas")
        device = self._device_info()
        power = self._power_state()
        device = self.device or device
        if mode == 1:
            self._cache_connectors(mode)
        runtime = hw.read("/sys/bus/pci/devices/" + device["pci"] + "/power/runtime_status") if mode == 1 else None
        if time.monotonic() - self.users_cache[0] >= USERS_CACHE:
            pids = gpu._proc_pids(self.nodes, budget=USERS_SCAN_BUDGET)
            users = sorted(f"{gpu._comm(pid)}({pid})" for pid in pids
                           if pid.isascii() and pid.isdigit() and pid != str(os.getpid()))
            self.users_cache = (time.monotonic(), users)
        users = self.users_cache[1]
        return {"policy": {0: "eco", 1: "standard", 3: "smart"}[mode], "cardwire_mode": mode,
                "power_state": power, "runtime_status": runtime, "rtd3_status": self._rtd3_status(device),
                "users": users, "device": dict(device)}

    def _rtd3_status(self, device):
        if device["vendor"] != "nvidia":
            return None
        try:
            with open(hw.p("/proc/driver/nvidia/gpus/" + device["pci"] + "/power")) as stream:
                for line in stream:
                    name, sep, value = line.partition(":")
                    if sep and name.strip() == "Runtime D3 status":
                        return value.strip() or None
        except OSError:
            pass
        return None

    def _write_mode(self, mode):
        self.mode_written = True  # Even a failed reply can follow an applied write.
        _busctl("set-property", SERVICE, ROOT, MODE, "Mode", "u", str(mode), write=True)

    def _report_error(self, exc):
        message = str(exc)
        if message != self.last_error:
            print(f"cardwire: {message}", file=sys.stderr, flush=True)
            self.last_error = message

    def request(self, command):
        global _read_failure
        with self.lock:
            restore_mode = None
            written = self.mode_written
            try:
                if command not in ("status", "eco", "standard", "smart"):
                    raise ValueError("Unknown cardwire command")
                if command == "eco":
                    mode = self.preflight()
                    if mode in (2, 3):
                        restore_mode = mode
                        self._write_mode(1)
                        if _mode() != 1:
                            raise OSError("cardwire did not apply the requested policy")
                        self._check_outputs(1)
                    elif mode == 1:
                        self._check_outputs(mode)
                    self._write_mode(0)
                elif command == "smart":
                    mode = self.preflight()
                    if mode == 2:
                        restore_mode = mode
                        self._write_mode(1)
                        if _mode() != 1:
                            raise OSError("cardwire did not apply the requested policy")
                        self._check_outputs(1, smart=True)
                    elif mode == 1:
                        self._check_outputs(mode, smart=True)
                    if mode != 3:
                        self._write_mode(3)
                    if _mode() != 3:
                        raise ValueError("cardwire did not apply the requested policy")
                elif command == "standard":
                    self._write_mode(1)
                elif _cached_error() is not None:
                    raise _cached_error()
                status = self._status()
                if command != "status" and status["policy"] != command:
                    raise ValueError("cardwire did not apply the requested policy")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                if restore_mode is not None:
                    try:
                        self._write_mode(restore_mode)
                    except (OSError, ValueError, subprocess.SubprocessError) as rollback_error:
                        raise OSError(f"{exc}; rollback failed: {rollback_error}") from exc
                    self.mode_written = written
                if command == "status":
                    self._report_error(exc)
                if isinstance(exc, OSError) or (command == "smart" and isinstance(exc, ValueError)):
                    raise
                raise OSError(str(exc)) from exc
            self.last_error = ""
            _read_failure = (float("-inf"), None)
            return status

    def set_eco(self, enabled: bool):
        self.request("eco" if enabled else "standard")

    def close(self, strict=False):
        # Shutdown must preserve cardwire's persistent policy. Strict close is a backend release.
        if not strict:
            return
        with self.lock:
            try:
                if not release_required():
                    return  # The unpinned BPF links disappeared with cardwired.
                owner = _busctl("call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                                "org.freedesktop.DBus", "NameHasOwner", "s", SERVICE)
                if not any(v is True for v in _values(owner)):
                    return
                self._write_mode(1)
                if _mode() != 1:
                    raise ValueError("cardwire did not apply the requested policy")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise OSError(str(exc)) from exc
            self.gpu_path = None
