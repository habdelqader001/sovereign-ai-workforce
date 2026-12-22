#!/usr/bin/env bash
# Puts "Disconnect VPN" on this account's Desktop: a double-click runs scripts/disconnect_vpn.sh in a
# terminal window, which disconnects the Spark from Tailscale and any other VPN it is connected to.
#   scripts/desktop_shortcut.sh            make it (again), as the installation does
#   scripts/desktop_shortcut.sh --once     only if it was never made here: someone who deleted it keeps it deleted
# User-space only. Never fails the caller: a Spark without a desktop simply gets no shortcut.
cd "$(dirname "$0")/.." || exit 0
APP="$PWD"
MADE="var/desktop-shortcut-made"
[ "${1:-}" = "--once" ] && [ -f "$MADE" ] && exit 0

DESK="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
[ -n "$DESK" ] && [ "$DESK" != "$HOME" ] || DESK="$HOME/Desktop"
mkdir -p "$DESK" var 2>/dev/null || exit 0
FILE="$DESK/disconnect-vpn.desktop"

if [ -e "$FILE" ] && ! grep -q '^X-ASAW-Shortcut=disconnect-vpn$' "$FILE" 2>/dev/null; then
  echo "      $FILE exists and was not made by this app; left unchanged"
  exit 0
fi
quoted="$(printf '%s' "$APP/scripts/disconnect_vpn.sh" | sed -e 's/[\\"`$]/\\&/g' -e 's/%/%%/g')"
tmp="$(mktemp "$DESK/.disconnect-vpn.XXXXXX")" || exit 0
cat > "$tmp" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Disconnect VPN
Comment=Disconnect this Spark from Tailscale and any other VPN
Exec="$quoted"
Terminal=true
Icon=network-vpn-disconnected-symbolic
Categories=Network;
X-ASAW-Shortcut=disconnect-vpn
EOF
chmod 755 "$tmp" && mv -f "$tmp" "$FILE" || { rm -f "$tmp"; exit 0; }
chmod +x scripts/disconnect_vpn.sh 2>/dev/null
# GNOME starts a launcher from the Desktop only once it is marked trusted. That needs the desktop session's bus;
# without one (no one logged in yet), "Allow Launching" in the icon's right-click menu does the same once.
bus="/run/user/$(id -u)/bus"
if command -v gio >/dev/null 2>&1; then
  if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "$bus" ]; then export DBUS_SESSION_BUS_ADDRESS="unix:path=$bus"; fi
  gio set "$FILE" metadata::trusted true >/dev/null 2>&1 && trusted=1
fi
touch "$MADE"
hint=""
[ -n "${trusted:-}" ] || hint="; if it does not start, right-click it and choose Allow Launching"
echo "      \"Disconnect VPN\" is on the Desktop ($FILE)$hint"
exit 0
