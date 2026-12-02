#!/usr/bin/env bash
# Removes StickyToDo. Your notes in ~/.local/share/stickytodo are kept.
set -u
pkill -f "$HOME/.local/bin/stickytodo" 2>/dev/null || true
rm -f "$HOME/.local/bin/stickytodo" \
      "$HOME/.local/share/applications/stickytodo.desktop" \
      "$HOME/.config/autostart/stickytodo.desktop" \
      "$HOME/.local/share/icons/hicolor/scalable/apps/stickytodo.svg"
echo "StickyToDo removed. Notes kept in ~/.local/share/stickytodo/"
