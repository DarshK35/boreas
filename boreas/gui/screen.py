"""Built-in display refresh rate. Runs in the user session, never in the root service.

One backend per display tool: kscreen-doctor (KDE), gdctl (GNOME 48+), mutter (GNOME 3.0+), hyprctl (Hyprland),
wlr-randr (sway and other wlroots desktops) and xrandr (X11 sessions only: under Wayland it talks to
XWayland, which does not report the panel's real rates)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import json
import math
import os
import re
import shutil
import subprocess
from typing import Any


READ_TIMEOUT = 5
WRITE_TIMEOUT = 10
_SAFE = re.compile(r"^[\w.\-@:]+$")      # output names and mode handles, as they reach argv
_PANEL = ("eDP", "LVDS")

# XDG_CURRENT_DESKTOP tokens; the first known one decides
_DESKTOPS = {
    "kde": "kwin", "plasma": "kwin",
    "gnome": "gnome", "ubuntu": "gnome",
    "hyprland": "hyprland",
    "sway": "wlroots", "river": "wlroots", "wayfire": "wlroots", "labwc": "wlroots",
    # not Mutter even when GNOME follows in the list: Unity is Compiz on X11, Budgie 10.10 runs on labwc
    "unity": "", "budgie": "",
}


def _run(argv: list[str], timeout: int = READ_TIMEOUT) -> str | None:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "LC_ALL": "C"})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout


def _safe(text) -> bool:
    return isinstance(text, str) and bool(_SAFE.match(text))


def _panel(name) -> bool:
    return isinstance(name, str) and name.startswith(_PANEL) and _safe(name)


def _session() -> tuple[str, str]:
    """(kind, desktop): kind is 'wayland', 'x11' or '' (unknown); desktop is 'kwin', 'gnome',
    'hyprland', 'wlroots' or ''."""
    env = os.environ
    if env.get("XDG_SESSION_TYPE") == "wayland" or env.get("WAYLAND_DISPLAY"):
        kind = "wayland"
    elif env.get("XDG_SESSION_TYPE") == "x11" or env.get("DISPLAY"):
        kind = "x11"
    else:
        kind = ""
    desktop = None
    for token in env.get("XDG_CURRENT_DESKTOP", "").lower().split(":"):
        if token.strip() in _DESKTOPS:
            desktop = _DESKTOPS[token.strip()]
            break
    if desktop is None:
        if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
            desktop = "hyprland"
        elif env.get("SWAYSOCK"):
            desktop = "wlroots"
        else:
            desktop = ""
    return kind, desktop


def _order() -> list[str]:
    kind, desktop = _session()
    if desktop == "kwin":
        order = ["kscreen"]
    elif desktop == "gnome":
        order = ["gdctl"]
    elif desktop == "hyprland":
        order = ["hyprctl", "wlr-randr"]
    elif desktop == "wlroots":
        order = ["wlr-randr"]
    elif kind == "x11":
        order = []
    else:
        order = ["kscreen", "gdctl", "hyprctl", "wlr-randr"]
    if kind != "wayland":
        order.append("xrandr")  # never under Wayland: XWayland's answer is not the panel's
    return order


# ---------------------------------------------------------------- base screen driver class

class ScreenDriver(ABC):
    def __init__(self):
        pass

    @abstractmethod
    def read(self) -> tuple[dict[str, Any], Any] | None:
        pass

    @abstractmethod
    def apply(self, info, best, extra) -> bool:
        pass

# ---------------------------------------------------------------- kscreen-doctor (KDE)

class KdeScreenDriver(ScreenDriver):
    def read(self):
        out = _run(["kscreen-doctor", "-j"])
        if out is None:
            return None
        for o in json.loads(out).get("outputs", []):
            if not (o.get("enabled") and o["name"].startswith(_PANEL)) or not _safe(o["name"]):
                continue
            modes = {m["id"]: m for m in o.get("modes", [])}
            cur = modes.get(o.get("currentModeId"))
            if not cur:
                continue
            rates = {}
            for m in modes.values():
                if m["size"] == cur["size"]:
                    hz = round(m["refreshRate"])
                    rates.setdefault(hz, m["id"])
            return {"name": o["name"], "current": round(cur["refreshRate"]), "rates": rates}, None
        return None


    def apply(self, info, best, extra) -> bool:
        return _run(["kscreen-doctor", f"output.{info['name']}.mode.{info['rates'][best]}"],
                    WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- wlr-randr (sway, river, wayfire, labwc)

class WlrScreenDriver(ScreenDriver):
    def _handle(self, m) -> str:
        return f"{int(m['width'])}x{int(m['height'])}@{float(m['refresh']):.3f}Hz"


    def read(self):
        out = _run(["wlr-randr", "--json"])  # wlr-randr 0.4 or newer; older ones print text, which json rejects
        if out is None:
            return None
        outputs = json.loads(out)
        if not isinstance(outputs, list):
            return None
        for o in outputs:
            if not (o.get("enabled") and _panel(o["name"])):
                continue
            modes = o.get("modes", [])
            cur = next((m for m in modes if m.get("current")), None)
            if not cur:
                continue
            rates = {round(cur["refresh"]): self._handle(cur)}
            for m in modes:
                if (m["width"], m["height"]) == (cur["width"], cur["height"]):
                    rates.setdefault(round(m["refresh"]), self._handle(m))
            return {"name": o["name"], "current": round(cur["refresh"]), "rates": rates}, None
        return None


    def apply(self, info, best, extra) -> bool:
        # only the mode changes: wlr-randr keeps scale and position as they are
        return _run(["wlr-randr", "--output", info["name"], "--mode", info["rates"][best]],
                    WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- hyprctl (Hyprland)

class HyprScreenDriver(ScreenDriver):
    _HYPR_MODE = re.compile(r"^(\d+)x(\d+)@([\d.]+)Hz$")


    def read(self):
        out = _run(["hyprctl", "monitors", "-j"])
        if out is None:
            return None
        monitors = json.loads(out)
        if not isinstance(monitors, list):
            return None
        for o in monitors:
            if o.get("disabled") or not _panel(o["name"]):
                continue
            w, h = int(o["width"]), int(o["height"])
            rates = {}
            for text in o["availableModes"]:
                m = self._HYPR_MODE.match(text)
                if m and (int(m.group(1)), int(m.group(2))) == (w, h):
                    rates.setdefault(round(float(m.group(3))), f"{w}x{h}@{m.group(3)}")
            if not rates:
                continue
            extra = {"x": int(o["x"]), "y": int(o["y"]), "scale": float(o["scale"]),
                     "transform": int(o.get("transform", 0))}
            return {"name": o["name"], "current": round(float(o["refreshRate"])), "rates": rates}, extra
        return None


    def apply(self, info, best, extra) -> bool:
        # The rule replaces the monitor's whole rule: position, scale and transform are carried over;
        # vrr, bitdepth and mirror settings from hyprland.conf come back when the config is reloaded.
        rule = f"{info['name']},{info['rates'][best]},{extra['x']}x{extra['y']},{extra['scale']:g}"
        if extra["transform"]:
            rule += f",transform,{extra['transform']}"
        out = _run(["hyprctl", "keyword", "monitor", rule], WRITE_TIMEOUT)
        return out is not None and out.strip() == "ok"  # hyprctl exits 0 on errors too


# ---------------------------------------------------------------- gdctl (GNOME 48+)

class GnomeScreenDriver(ScreenDriver):
    _GD_MODE = re.compile(r"^(\d+)x(\d+)@([\d.]+)$")
    _GD_CURRENT = re.compile(r"^is-current\s*(?:⇒|=>|:)\s*yes$")
    _GD_TREE = "│├└─┃┣┗━ \t"
    _GD_POS = re.compile(r"^\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)$")


    def _tree(self, text: str) -> list:
        """gdctl's tree drawing --> nested [text, children] nodes; the depth is where the text starts."""
        root = ["", []]
        stack = [(-1, root)]
        for line in text.splitlines():
            clean = line.lstrip(self._GD_TREE).strip()
            if not clean:
                continue
            depth = len(line) - len(line.lstrip(self._GD_TREE))
            while stack[-1][0] >= depth:
                stack.pop()
            node = [clean, []]
            stack[-1][1][1].append(node)
            stack.append((depth, node))
        return root[1]


    def _walk(self, node):
        for child in node[1]:
            yield child
            yield from self._walk(child)


    def _find(self, nodes, prefix):
        return next((n for n in nodes if n[0].startswith(prefix)), None)


    def _monitors(self, node) -> dict:
        monitors = {}
        for mon in node[1]:
            parts = mon[0].split()
            if len(parts) < 2 or parts[0] != "Monitor" or not _safe(parts[1]):
                continue
            modes, current = [], None
            modes_node = self._find(mon[1], "Modes")
            for mode in modes_node[1] if modes_node else []:
                if not self._GD_MODE.match(mode[0]):
                    continue
                modes.append(mode[0])
                if any(self._GD_CURRENT.match(n[0]) for n in self._walk(mode)):
                    current = mode[0]
            if current is None:
                cur_node = self._find(mon[1], "Current mode")
                if cur_node and cur_node[1] and cur_node[1][0][0] in modes:
                    current = cur_node[1][0][0]
            monitors[parts[1]] = {"current": current, "modes": modes}
        return monitors


    def _layout(self, text: str):
        """(monitors, logical): monitors {name: {'current': mode, 'modes': [mode, ...]}} from 'Monitors',
        logical [{'x','y','scale','transform','primary','monitors': [name]}] from 'Logical monitors'.
        None when anything looks unexpected: then nothing is written."""
        top = self._tree(text)
        mons_node, logical_node = self._find(top, "Monitors"), self._find(top, "Logical monitors")
        if not mons_node or not logical_node:
            return None
        monitors = self._monitors(mons_node)
        logical = []
        for lm in logical_node[1]:
            if not lm[0].startswith("Logical monitor"):
                continue
            fields = {}
            for n in lm[1]:
                key, _, value = n[0].partition(":")
                fields[key.strip().lower()] = (value.strip(), n)
            pos = self._GD_POS.match(fields.get("position", ("", None))[0])
            scale = fields.get("scale", ("", None))[0]           # as gdctl printed it: Mutter checks it exactly
            transform = fields.get("transform", ("normal", None))[0] or "normal"
            if not pos or not re.match(r"^\d+(\.\d+)?$", scale) or not re.match(r"^[\w-]+$", transform):
                return None
            names = []
            for n in fields.get("monitors", ("", ["", []]))[1][1]:
                parts = n[0].split()
                if len(parts) >= 2 and parts[0] == "Monitor":
                    names.append(parts[1])
            if not names or any(nm not in monitors or not monitors[nm]["current"] for nm in names):
                return None
            logical.append({"x": pos.group(1), "y": pos.group(2), "scale": scale, "transform": transform,
                            "primary": fields.get("primary", ("no", None))[0].lower() == "yes",
                            "monitors": names})
        if not logical:
            return None
        return monitors, logical


    def read(self):
        out = _run(["gdctl", "show", "-v"])
        if out is None:
            return None
        layout = self._layout(out)
        if not layout:
            return None
        monitors, logical = layout
        in_use = {nm for lm in logical for nm in lm["monitors"]}
        for name, mon in monitors.items():
            if not _panel(name) or name not in in_use or not mon["current"]:
                continue
            cw, ch, crate = self._GD_MODE.match(mon["current"]).groups()
            rates = {round(float(crate)): mon["current"]}
            for mode in mon["modes"]:
                w, h, rate = self._GD_MODE.match(mode).groups()
                if (w, h) == (cw, ch):
                    rates.setdefault(round(float(rate)), mode)
            return {"name": name, "current": round(float(crate)), "rates": rates}, layout
        return None


    def apply(self, info, best, extra) -> bool:
        # gdctl set replaces the whole layout: every logical monitor is given again as it is, only the
        # panel's mode changes. Not --persistent: a persistent change makes GNOME ask to keep it.
        monitors, logical = extra
        argv = ["gdctl", "set"]
        for lm in logical:
            argv.append("--logical-monitor")
            if lm["primary"]:
                argv.append("--primary")
            argv += ["--x", lm["x"], "--y", lm["y"], "--scale", lm["scale"]]
            if lm["transform"] != "normal":
                argv += ["--transform", lm["transform"]]
            for name in lm["monitors"]:
                mode = info["rates"][best] if name == info["name"] else monitors[name]["current"]
                argv += ["--monitor", name, "--mode", mode]
        return _run(argv, WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- mutter (GNOME 3.0+)

class MutterScreenDriver(ScreenDriver):
    from gi.repository import Gio, GLib

    # Storage Class
    class DisplayConfig:
        METHOD_VERIFY = 0
        METHOD_TEMPORARY = 1
        METHOD_PERSISTENT = 2

        _MONITOR_PROP_SIGS: dict[str, str] = {
            "underscanning": "b",
            "color-mode": "u"
        }
        _APPLY_PROP_SIGS: dict[str, str] = {
            "layout-mode": "u",
            "monitors-for-lease": "a(ssss)"
        }

        def __init__(self) -> None:
            self.serial: int = 0
            self.logical_monitors: list[tuple[
                int,
                int,
                float,
                int,
                bool,
                list[tuple[
                    str,
                    str,
                    str,
                    str
                ]]
            ]] = []
            self._active_modes: dict[
                tuple[str, str, str, str],
                str
            ] = {}
            self._monitor_props: dict[
                tuple[str, str, str, str],
                dict[str, Any]
            ] = {}
            self.apply_props: dict[str, Any] = {}

            self._builtin_spec: tuple[str, str, str, str] | None = None
            self.builtin_name: str = ""
            self.builtin_current: float = 0.0
            self.builtin_modes: dict[float, str] = {}


        # Build index for the built-in display from given monitor spec and modes list
        def _index_builtin(
            self,
            spec: tuple[str, str, str, str],
            modes_raw: list[Any],
            m_props: dict[str, Any],
            current: Any) -> None:
            _, width, height, curr_rate, _, _, curr_props = current
            curr_interlace = bool(curr_props.get("is-interlaced", False))
            curr_vrr = str(curr_props.get("refresh-rate-mode", "fixed"))

            # Match current resolution and display properties to filter available refresh rates
            candidate_modes = [
                (str(mid), float(rate), bool(mp.get("is-preferred", False)))
                for mid, w, h, rate, _, _, mp in modes_raw
                if w == width
                and h == height
                and bool(mp.get("is-interlaced", False)) == curr_interlace
                and str(mp.get("refresh-rate-mode", "fixed")) == curr_vrr
            ]

            by_rate: dict[float, str] = {}
            for mid, hz, _ in candidate_modes:
                if not any(math.isclose(hz, seen, abs_tol=1e-3) for seen in by_rate):
                    by_rate[hz] = mid

            # Update marked builtin display details
            self._builtin_spec = spec
            self.builtin_name = str(m_props.get("display-name") or spec[0])
            self.builtin_current = float(curr_rate)
            self.builtin_modes = dict(sorted(by_rate.items()))
            self.builtin_modes = {round(float(k)): v for k, v in self.builtin_modes.items()}


        def update_from_current_state(
            self,
            serial: int,
            monitors: Any,
            logical_monitors: Any,
            properties: dict[str, Any] | None = None
        ):
            self.serial = int(MutterScreenDriver._unwrap(serial))
            props = dict(MutterScreenDriver._unwrap(properties)) if properties else {}

            # Build list of active monitors
            self.logical_monitors = [
                (
                    int(x),
                    int(y),
                    float(scale),
                    int(transform),
                    bool(primary),
                    [
                        (str(c), str(v), str(p), str(s)) for c, v, p, s in m_specs
                    ]
                )
                for x, y, scale, transform, primary, m_specs, _ in logical_monitors
            ]
            active = {spec for lm in self.logical_monitors for spec in lm[5]}

            # Null initializations
            self._active_modes = {}
            self._monitor_props = {}
            self._builtin_spec = None
            self.builtin_name = ""
            self.builtin_current = 0.0
            self.builtin_modes = {}
            leased: list[tuple[str, str, str, str]] = []

            for (c, v, p, s), modes_raw, m_props in MutterScreenDriver._unwrap(monitors):
                spec = (str(c), str(v), str(p), str(s))

                if spec in active:
                    current = next(m for m in modes_raw if m[6].get("is-current"))
                    self._active_modes[spec] = str(current[0])

                    w_props: dict[str, Any] = {}
                    if "is-underscanning" in m_props:
                        w_props["underscanning"] = bool(m_props["is-underscanning"])
                    if "color-mode" in m_props:
                        w_props["color-mode"] = int(m_props["color-mode"])
                    self._monitor_props[spec] = w_props

                    if self._builtin_spec is None and m_props.get("is-builtin"):
                        self._index_builtin(spec, modes_raw, m_props, current)

                if m_props.get("is-for-lease"):
                    leased.append(spec)

            self.apply_props = {}
            if props.get("supports-changing-layout-mode") and "layout-mode" in props:
                self.apply_props["layout-mode"] = int(props["layout-mode"])
            if leased:
                self.apply_props["monitors-for-lease"] = leased


        def update_display_mode(self, mode_id: str) -> bool:
            if self._builtin_spec is None:
                return False

            # to_apply_args will build argument list based on mode_id
            self._active_modes[self._builtin_spec] = mode_id
            return True


        def _pack_props(
            self,
            props: dict[str, Any],
            signatures: dict[str, str]
        ) -> dict[str, Any]:
            packed: dict[str, Any] = {}
            GLib = MutterScreenDriver.GLib
            for k, v in props.items():
                if isinstance(v, GLib.Variant):
                    packed[k] = v
                    continue

                sig = signatures[k]
                if sig == "b":
                    packed[k] = GLib.Variant("b", bool(v))
                elif sig == "u":
                    packed[k] = GLib.Variant("u", int(v))
                elif sig == "a(ssss)":
                    packed[k] = GLib.Variant(\
                        "a(ssss)",
                        [tuple(str(part) for part in spec) for spec in v]
                    )
                else:
                    packed[k] = GLib.Variant(sig, v)
            return packed

        def to_apply_args(
            self,
            method: int = METHOD_TEMPORARY
        ) -> tuple[int, int, list[tuple[Any, ...]], dict[str, Any]]:
            apply_lms = [
                (
                    x,
                    y,
                    scale,
                    transform,
                    primary,
                    [
                        (
                            spec[0],
                            self._active_modes[spec],
                            self._pack_props(self._monitor_props[spec], self._MONITOR_PROP_SIGS)
                        )
                        for spec in specs
                    ]
                )
                for x, y, scale, transform, primary, specs in self.logical_monitors
            ]
            return (
                self.serial,
                int(method),
                apply_lms,
                self._pack_props(self.apply_props, self._APPLY_PROP_SIGS)
            )

    @classmethod
    def _unwrap(cls, value: Any) -> Any:
        return value.unpack() if hasattr(value, "unpack") else value

    _proxy: Gio.DBusProxy
    _config: DisplayConfig

    def __init__(self):
        self._proxy = self.Gio.DBusProxy.new_for_bus_sync(
            self.Gio.BusType.SESSION,
            self.Gio.DBusProxyFlags.NONE,
            None,
            "org.gnome.Mutter.DisplayConfig",
            "/org/gnome/Mutter/DisplayConfig",
            "org.gnome.Mutter.DisplayConfig",
            None,
        )
        self._config = self.DisplayConfig()

    def read(self):
        serial, monitors, logical_monitors, properties = self._proxy.call_sync(
            "GetCurrentState",
            None,
            self.Gio.DBusCallFlags.NONE,
            READ_TIMEOUT * 1000,
            None
        ).unpack()

        self._config.update_from_current_state(serial, monitors, logical_monitors, properties)

        return {
            "name": self._config.builtin_name,
            "current": self._config.builtin_current,
            "rates": {round(float(k)): v for k, v in self._config.builtin_modes.items()}
        }, None

    def apply(self, info, best, extra) -> bool:
        self._config.update_display_mode(self._config.builtin_modes[best])

        params = self._config.to_apply_args()
        dbus_params = self.GLib.Variant("(uua(iiduba(ssa{sv}))a{sv})", params)
        self._proxy.call_sync(
            "ApplyMonitorsConfig",
            dbus_params,
            self.Gio.DBusCallFlags.NONE,
            WRITE_TIMEOUT * 1000,
            None
        )
        return True

# ---------------------------------------------------------------- xrandr (X11 sessions only)

class XRandrScreenDriver(ScreenDriver):
    _XR_HEAD = re.compile(r"^(\S+) connected\b")
    _XR_MODE = re.compile(r"^\s+(\d+x\d+)\S*\s+(.*)$")
    _XR_RATE = re.compile(r"(\d+\.\d+)(\*?)")   # flags are padded with spaces: "240.00 +  60.00*"


    def read(self):
        out = _run(["xrandr", "--query"])
        if out is None:
            return None
        name, rows = None, []
        for line in out.splitlines():
            if name is None:
                m = self._XR_HEAD.match(line)
                if m and _panel(m.group(1)):
                    name = m.group(1)
                continue
            if not line[:1].isspace():
                break
            m = self._XR_MODE.match(line)
            if m:
                rows.append((m.group(1), self._XR_RATE.findall(m.group(2))))
        if name is None:
            return None
        size = current = None
        for res, found in rows:
            for rate, star in found:
                if star:
                    size, current = res, rate
        if size is None:
            return None  # connected but switched off
        rates = {round(float(current)): current}
        for res, found in rows:
            if res == size:
                for rate, _ in found:
                    rates.setdefault(round(float(rate)), rate)
        return {"name": name, "current": round(float(current)), "rates": rates}, {"size": size}


    def apply(self, info, best, extra) -> bool:
        # only the panel is named: other screens stay as they are
        return _run(["xrandr", "--output", info["name"], "--mode", extra["size"], "--rate", info["rates"][best]],
                    WRITE_TIMEOUT) is not None


# ---------------------------------------------------------------- the public API

_BACKENDS: dict[str, tuple[str, type[ScreenDriver]]] = {
    "kscreen": ("kscreen-doctor", KdeScreenDriver),
    "gdctl": ("gdctl", MutterScreenDriver),
    "hyprctl": ("hyprctl", HyprScreenDriver),
    "wlr-randr": ("wlr-randr", WlrScreenDriver),
    "xrandr": ("xrandr", XRandrScreenDriver),
}


def _detect():
    """(info, extra) from the first backend that answers in this session, or (None, None)."""
    driver = None
    for backend in _order():
        tool, driver_const = _BACKENDS[backend]
        if not shutil.which(tool):
            continue
        try:
            driver = driver_const()
            found = driver.read()
            if found and not all(_safe(str(h)) for h in found[0]["rates"].values()):
                found = None
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            found = None  # an unexpected shape from one tool: the next one may still answer
        if not found:
            continue
        info, extra = found
        info["driver"] = driver
        return info, extra
    return None, None


def internal() -> dict | None:
    """{'name', 'current': Hz, 'rates': {Hz: handle}, 'driver'}: the rates at the current resolution.
    A handle means something only to its own backend. None without an internal panel or a supported
    display tool, and also when the tool's output has an unexpected shape."""
    return _detect()[0]


def set_rate(hz: int) -> bool:
    info, extra = _detect()
    if not info or not info["rates"]:
        return False
    best = min(info["rates"], key=lambda r: abs(r - hz))
    if best == info["current"]:
        return True
    try:
        return bool(info["driver"].apply(info, best, extra))
    except (KeyError, TypeError, ValueError):
        return False
