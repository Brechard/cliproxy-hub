#!/bin/sh
# Install the reset router as a per-user launchd job. Rerun after pulling changes.
# AUTO_REDEEM=off router/install.sh installs it without using banked resets; later runs keep that.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dest="$HOME/.local/share/cliproxy-reset-router"
label=local.cliproxy-reset-router
plist="$HOME/Library/LaunchAgents/$label.plist"

if [ ! -s "$HOME/.cli-proxy-api/management-key.txt" ]; then
  echo "Put the proxy's management key in ~/.cli-proxy-api/management-key.txt (chmod 600) first." >&2
  exit 1
fi
auto_redeem=${AUTO_REDEEM:-}
if [ -z "$auto_redeem" ] && [ -f "$plist" ]; then
  auto_redeem=$(/usr/libexec/PlistBuddy \
    -c 'Print :EnvironmentVariables:AUTO_REDEEM' "$plist" 2>/dev/null || true)
fi
auto_redeem=${auto_redeem:-on}
case $auto_redeem in on|off) ;; *) echo "AUTO_REDEEM must be on or off." >&2; exit 1 ;; esac
mkdir -p "$dest"
cp "$here"/*.py "$dest"/
sed -e "s#__INSTALL_DIR__#$dest#g" -e "s#__HOME__#$HOME#g" \
  -e "s#__AUTO_REDEEM__#$auto_redeem#g" "$here/$label.plist" > "$plist"
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "Installed to $dest; banked resets: $auto_redeem; log: ~/Library/Logs/cliproxy-reset-router.log"
