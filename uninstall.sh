#!/bin/sh
# Uninstalls Boreas and brings asusd / supergfxd / power-profiles-daemon back. Service settings stay in /etc/boreas.
set -e
if [ "$(id -u)" != 0 ]; then
    echo "Run as root: sudo ./uninstall.sh" >&2
    exit 1
fi
if [ -f "${BOREAS_PACKAGED_MARK:-/usr/lib/boreas/packaged}" ]; then
    echo "Boreas is installed as a package. Remove it with your package manager (pacman -R boreas or boreas-git)." >&2
    exit 1
fi
SRC="$(cd "$(dirname "$0")" && pwd)"
# stops boreasd and brings back the services the installer masked, in the state they had
sh "$SRC/data/boreas-setup" disable --legacy
# the optional CPU temperature ceiling module; the choice in /etc/boreas/smu or
# /etc/boreas/smu-off stays with the other settings
smu_foreign=""
smu_module=$(modinfo -n boreas_smu </dev/null 2>/dev/null || true)
case "$smu_module" in
    /*/updates/dkms/*) ;; # ownership survives removal of the dkms command
    /*)
        smu_foreign="$smu_module"
        if command -v dkms >/dev/null 2>&1; then
            smu_kernel=$(uname -r)
            smu_dkms_status=$(dkms status -m boreas-smu -v 1 -k "$smu_kernel" </dev/null 2>/dev/null || true)
            while IFS= read -r smu_entry; do
                case "$smu_entry" in
                    "boreas-smu/1, $smu_kernel, "*": installed"*) smu_foreign="" ;;
                esac
            done <<EOF
$smu_dkms_status
EOF
        elif [ -d /usr/src/boreas-smu-1 ]; then
            smu_foreign=""
        fi
        ;;
esac
rm -f /etc/modules-load.d/boreas-smu.conf
modprobe -r boreas_smu 2>/dev/null || true
if command -v dkms >/dev/null 2>&1; then
    dkms remove boreas-smu/1 --all </dev/null >/dev/null 2>&1 || true
fi
if [ -z "$smu_foreign" ]; then
    rm -rf /usr/src/boreas-smu-1
fi
rm -rf /usr/lib/boreas /usr/share/doc/boreas
rm -f /usr/bin/boreas /usr/bin/boreasd /usr/bin/boreasctl /usr/bin/boreas-setup \
      /usr/lib/systemd/system/boreasd.service /usr/lib/systemd/system-sleep/boreas \
      /usr/share/applications/boreas.desktop /usr/share/icons/hicolor/scalable/apps/boreas.svg \
      /usr/share/icons/hicolor/16x16/apps/boreas.svg /usr/share/icons/hicolor/22x22/apps/boreas.svg \
      /usr/share/icons/hicolor/24x24/apps/boreas.svg
rm -rf /etc/xdg/boreas
systemctl daemon-reload
echo "Removed. Settings are kept in /etc/boreas."
