#!/usr/bin/env bash
# Installs StickyToDo for the current user and makes it start automatically at login.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
BIN="$HOME/.local/bin/stickytodo"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
APPS_DIR="$HOME/.local/share/applications"
AUTOSTART_DIR="$HOME/.config/autostart"

mkdir -p "$(dirname "$BIN")" "$ICON_DIR" "$APPS_DIR" "$AUTOSTART_DIR"
install -m 755 "$SRC/stickytodo.py" "$BIN"
install -m 644 "$SRC/stickytodo.svg" "$ICON_DIR/stickytodo.svg"

DESKTOP="[Desktop Entry]
Type=Application
Name=StickyToDo
GenericName=Sticky Notes
Comment=Sticky notes and to-do lists on your desktop
Exec=$BIN
Icon=stickytodo
Terminal=false
Categories=Utility;
Keywords=notes;sticky;todo;tasks;xpad;
StartupWMClass=stickytodo"

printf '%s\n' "$DESKTOP" > "$APPS_DIR/stickytodo.desktop"
printf '%s\nX-GNOME-Autostart-enabled=true\nX-GNOME-Autostart-Delay=3\n' "$DESKTOP" \
    > "$AUTOSTART_DIR/stickytodo.desktop"

gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true
update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true

echo "Installed:"
echo "  app        $BIN"
echo "  launcher   $APPS_DIR/stickytodo.desktop"
echo "  autostart  $AUTOSTART_DIR/stickytodo.desktop"
echo "  your notes ~/.local/share/stickytodo/notes.json"

if ! python3 -c "import gi; gi.require_version('AyatanaAppIndicator3','0.1')" 2>/dev/null; then
    echo
    echo "Optional: for a top-bar tray icon (show/hide notes), run:"
    echo "  sudo apt install gir1.2-ayatanaappindicator3-0.1"
fi
