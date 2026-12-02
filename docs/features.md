# Features

The last column shows what Boreas uses on Linux for each feature.

| Feature | Boreas | Linux interface |
|---|---|---|
| Silent / Balanced / Turbo | ✓ | `platform_profile` |
| Custom modes (Custom 1, 2, ...) | ✓ | based on a built-in mode (same `platform_profile`) |
| Per-mode fan curves | ✓ (CPU, GPU, mid) | `asus_custom_fan_curve` hwmon |
| CPU Boost mode (per mode) | ✓ (see notes) | `cpufreq/boost`, `energy_performance_preference` |
| Power profile (per mode) | ✓ (see notes) | `cpufreq/scaling_governor` |
| Power limits (SPL/SPPT/FPPT) | ✓ | asus-armoury `ppt_*` |
| NVIDIA Dynamic Boost / temp target | ✓ | asus-armoury `nv_*` |
| CPU temperature target (75-95 °C, per mode) | ✓ | Software feedback through asus-armoury |
| The CPU's own temperature ceiling (SMU, AMD Ryzen) | ✓ (see notes) | Boreas's own `boreas_smu` kernel module (DKMS) |
| Auto mode on battery / AC | ✓ | `power_supply` |
| GPU modes | ✓ (see notes) | `dgpu_disable`, `gpu_mux_mode`, cardwire D-Bus |
| Refresh rate: lowest, max or Auto | ✓ (KDE only) | `kscreen-doctor` |
| Panel overdrive | ✓ | `panel_overdrive` |
| Keyboard Aura effects | ✓ (see notes) | hidraw, report 0x5D (output report) |
| Keyboard color that follows the CPU temperature, GPU mode or battery | ✓ | hidraw, written by the service |
| Keyboard color on TUF models without an Aura USB device | ✓ (one color, no zones) | `asus::kbd_backlight/kbd_rgb_mode` |
| Keyboard brightness | ✓ | `asus::kbd_backlight` |
| Charge limit | ✓ | `charge_control_end_threshold` |
| Fn+F5 | ✓ | the service watches `platform_profile` and re-applies the mode's settings |
| Re-apply after sleep | ✓ | systemd-sleep hook |

## Notes

**CPU Boost mode.** The policies are:

- Default
- Disabled
- Efficient
- Balanced
- Aggressive
- Max

**Power profile.** The choices are Default, Power saver and Performance.
It sets the CPU frequency governor.
The desktop power menu did this before Boreas masked power-profiles-daemon.

**The CPU's own temperature ceiling.** It is on by default.
It needs `\_SB.AM00` in the BIOS, except on Renoir, Lucienne and Cezanne (Ryzen 4000 and 5000 mobile).
There the BIOS writes the SMU mailbox without a lock, so the module uses its own lock only.

**GPU modes.** Eco, Standard, Optimized and Ultimate. cardwire adds Smart.

- Firmware Eco and Optimized need an NVIDIA dGPU.
- cardwire has no Optimized.
- Radeon with cardwire is untested.

**Refresh rate.** Auto also turns panel overdrive on and off with AC.

**Keyboard Aura effects.**

- All keyboards: static, breathe with two colors, cycle and strobe.
- Rainbow: all keyboards except single-zone ones.
- Per-key keyboards also get Star, Rain, Highlight, Laser, Ripple, Comet and Flash.
- Four-zone keyboards: a color for each zone.

**Keyboard color on TUF models.** Without an Aura USB device, Boreas uses the firmware path.
It offers static, breathe, cycle and strobe with one color, and the colors that follow the machine.

## Not yet

- AniMe/Slash matrix
- M4/ROG key binding (bind `boreasctl mode next` to a KDE shortcut)
- GPU clock offsets
- AMD Ryzen CPU undervolt (Curve Optimizer)
- peripherals (mouse, headset)
- fan hysteresis
- keyboard light sleep/shutdown settings (Aura power)
- separate keyboard brightness for AC/battery
- one-time 100 % charge
- boot sound (`boot_sound`)
- USB-C charging mode
- per-key colors

## How it is built

Boreas is written from scratch for Linux in Python and Qt, with a small C kernel module.
The optional cardwire backend uses the official daemon over D-Bus. Boreas does not bundle cardwire code.
Hardware references from other projects are listed in the [third-party notices](../THIRD_PARTY_NOTICES.md).
