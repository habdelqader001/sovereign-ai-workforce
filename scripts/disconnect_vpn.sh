#!/usr/bin/env bash
# Disconnects this Spark from every VPN it is connected to, and says what it did.
#   Tailscale                         tailscale down: the Spark stays a member, the dashboard's Reconnect needs no key
#   NetworkManager VPN and WireGuard  nmcli connection down
#   WireGuard tunnels from wg-quick   wg-quick down
#   OpenVPN and ZeroTier services     systemctl stop
# An extra SSH key, if the dashboard added one with Tailscale, is removed first, as the dashboard's own Disconnect
# does; which key that is stands in ~/.config/sovereign-ai-workforce/temporary-ssh-keys. The password is asked for (by sudo, in this window) only when something needs it.
# The Desktop has a shortcut to this script ("Disconnect VPN"), made by scripts/desktop_shortcut.sh.
set -u
did=()
left=()
ts_done=0

say() { printf '%s\n' "$*"; }
ask_root() { sudo -p "Password of $(id -un) for sudo: " "$@"; }

# ---- the extra SSH key (only the lines with a key the dashboard noted as temporary)
NOTE="$HOME/.config/sovereign-ai-workforce/temporary-ssh-keys"
AUTH="$HOME/.ssh/authorized_keys"
if [ -s "$NOTE" ] && [ -f "$AUTH" ]; then
  while IFS= read -r blob; do
    [[ "$blob" =~ ^[A-Za-z0-9+/]{40,}={0,3}$ ]] && grep -qF -- "$blob" "$AUTH" || continue
    tmp="$(mktemp "$AUTH.XXXXXX")" && grep -vF -- "$blob" "$AUTH" > "$tmp"; chmod 600 "$tmp" && mv "$tmp" "$AUTH"
    if grep -qF -- "$blob" "$AUTH"; then left+=("the extra SSH key is still in $AUTH"); else did+=("removed the extra SSH key"); fi
  done < "$NOTE"
fi

# ---- Tailscale
ts_state() { tailscale status --json 2>/dev/null | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("BackendState") or "")
except Exception: print("")' 2>/dev/null; }
if command -v tailscale >/dev/null 2>&1; then
  state="$(ts_state)"
  if [ "$state" = Running ] || [ "$state" = Starting ]; then
    say "Disconnecting Tailscale..."
    tailscale down 2>/dev/null || ask_root tailscale down
    state="$(ts_state)"
    if [ "$state" = Running ] || [ "$state" = Starting ]; then left+=("Tailscale still says $state"); else did+=("disconnected Tailscale"); ts_done=1; fi
  fi
fi

# ---- NetworkManager: VPN and WireGuard connections
managed=""
if command -v nmcli >/dev/null 2>&1; then
  while IFS=: read -r name uuid kind device; do
    [ -n "$uuid" ] || continue
    case "$kind" in
      vpn|wireguard)
        say "Disconnecting $name..."
        managed="$managed $device"
        if nmcli connection down uuid "$uuid" >/dev/null 2>&1 || ask_root nmcli connection down uuid "$uuid" >/dev/null; then
          did+=("disconnected $name")
        else
          left+=("$name ($kind) could not be disconnected")
        fi ;;
    esac
  done < <(nmcli -t -f NAME,UUID,TYPE,DEVICE connection show --active 2>/dev/null)
fi

# ---- WireGuard tunnels that NetworkManager does not manage (wg-quick)
if command -v ip >/dev/null 2>&1; then
  for dev in $(ip -o link show type wireguard 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1); do
    case " $managed " in *" $dev "*) continue ;; esac
    say "Disconnecting the WireGuard tunnel $dev..."
    if command -v wg-quick >/dev/null 2>&1 && ask_root wg-quick down "$dev" >/dev/null 2>&1; then
      did+=("disconnected the WireGuard tunnel $dev")
    else
      left+=("the WireGuard tunnel $dev is still up (not started with wg-quick)")
    fi
  done
fi

# ---- OpenVPN and ZeroTier services
if command -v systemctl >/dev/null 2>&1; then
  for unit in $(systemctl list-units --type=service --state=active --plain --no-legend 'openvpn*' 'zerotier-one*' 2>/dev/null | awk '{print $1}'); do
    say "Stopping $unit..."
    if ask_root systemctl stop "$unit"; then did+=("stopped $unit"); else left+=("$unit is still running"); fi
  done
fi

# ---- what happened
say ""
if [ ${#did[@]} -eq 0 ] && [ ${#left[@]} -eq 0 ]; then
  say "This Spark is not connected to any VPN. Nothing was changed."
else
  for line in ${did[@]+"${did[@]}"}; do say "Done: $line."; done
  for line in ${left[@]+"${left[@]}"}; do say "NOT done: $line."; done
fi
[ "$ts_done" = 1 ] && say "Reconnect Tailscale from the dashboard (System > Tailscale); no new key is needed."
if [ -t 0 ]; then
  say ""
  read -r -p "Press Enter to close this window. " _ || true
fi
[ ${#left[@]} -eq 0 ]
