#!/bin/bash
# Remove vkb-hotas. Run with: sudo ./uninstall.sh   (keeps /etc/default/vkb-hotas)
set -uo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root: sudo $0"; exit 1; }
systemctl disable --now vkb-hotas.service 2>/dev/null
# the desktop user's tray autostart (others' entries do nothing without vkb-mapper: TryExec)
user=$(PYTHONPATH=/usr/local/lib/vkb-hotas PYTHONDONTWRITEBYTECODE=1 python3 -c \
    'from vkb_common import read_config; print(read_config().get("VKB_HOTAS_USER", ""))' 2>/dev/null)
if [[ -n $user ]] && home=$(getent passwd "$user" | cut -d: -f6) && [[ -n $home ]]; then
    rm -f "$home/.config/autostart/vkb-tray.desktop" "$home/.config/vkb-hotas/tray-autostart-chosen"
fi
rm -f /usr/local/lib/udev/rules.d/72-vkb-hotas.rules /usr/local/lib/systemd/system/vkb-hotas.service \
      /etc/udev/rules.d/72-vkb-hotas.rules /etc/systemd/system/vkb-hotas.service \
      /etc/modules-load.d/vkb-hotas.conf \
      /run/udev/rules.d/72-vkb-hotas-hide.rules \
      /usr/local/bin/vkb-mapper /usr/local/share/applications/vkb-mapper.desktop \
      /usr/local/bin/vkb-tray /usr/local/share/applications/vkb-tray.desktop /etc/xdg/autostart/vkb-tray.desktop \
      /usr/local/share/icons/hicolor/scalable/apps/vkb-hotas.svg \
      /usr/local/share/icons/hicolor/scalable/apps/vkb-hotas-attention.svg
rm -rf /usr/local/lib/vkb-hotas
for d in /usr/local/share/icons/hicolor/scalable/apps /usr/local/share/icons/hicolor/scalable \
         /usr/local/share/icons/hicolor /usr/local/share/icons; do
    rmdir "$d" 2>/dev/null  # only if now empty
done
systemctl daemon-reload
udevadm control --reload
udevadm trigger --action=change --subsystem-match=input --subsystem-match=hidraw
echo "Removed. Kept: /etc/default/vkb-hotas and ~/.config/vkb-hotas/ (your mappings); delete by hand if you like."
echo "Proton prefixes: ./tools/proton-setup.py --undo (as your user) restores the SDL backend."
