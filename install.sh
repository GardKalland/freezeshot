#!/bin/sh
# Installs freezeshot for the current user.   ./install.sh            install or update
#                                             ./install.sh uninstall  remove (keeps config and screenshots)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
data=${XDG_DATA_HOME:-$HOME/.local/share}
app=$data/freezeshot
bin=$HOME/.local/bin
service=$data/dbus-1/services/dev.freezeshot.service

reload_dbus() {
    gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
        --method org.freedesktop.DBus.ReloadConfig >/dev/null || true
}
stop() { pkill -f "$app/freezeshot.py" || true; }

if [ "${1:-}" = uninstall ]; then
    stop
    rm -f "$app/freezeshot.py" "$bin/freezeshot" "$service"
    rmdir "$app" 2>/dev/null || true
    reload_dbus
    echo "Removed. Remember to delete the keybind."
    exit 0
fi

if command -v pacman >/dev/null; then
    packages="python python-gobject gtk4 gtk4-layer-shell grim wl-clipboard libnotify glib2"
    missing=$(pacman -T $packages || true)
    if [ -n "$missing" ]; then
        echo "Installing: $(echo $missing)"
        sudo pacman -S --needed $missing
    fi
fi
for cmd in python3 hyprctl grim wl-copy notify-send gdbus; do
    command -v "$cmd" >/dev/null || { echo "Missing: $cmd" >&2; exit 1; }
done
python3 - <<'PY' || { echo "Missing: Python GObject, GTK 4 or gtk4-layer-shell (see README)" >&2; exit 1; }
import ctypes
ctypes.CDLL("libgtk4-layer-shell.so")
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gtk, Gtk4LayerShell
PY

mkdir -p "$app" "$bin" "$(dirname "$service")"
install -m 755 "$here/freezeshot.py" "$app/freezeshot.py"
install -m 755 "$here/freezeshot" "$bin/freezeshot"
printf '[D-BUS Service]\nName=dev.freezeshot\nExec=%s --gapplication-service\n' "$app/freezeshot.py" > "$service"
reload_dbus
stop # an old version; it starts again on the next screenshot

echo "Installed. Add a keybind to your Hyprland config (see README), for example:"
echo "  hyprland.conf:  bind = ALT, S, exec, $bin/freezeshot"
echo "  hyprland.lua:   hl.bind(\"ALT + S\", hl.dsp.exec_cmd(\"$bin/freezeshot\"))"
