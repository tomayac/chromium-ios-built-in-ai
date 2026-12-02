#!/bin/zsh
# Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
#
# Installs the launchd job that runs `auto_release.sh` every Monday at 10:00.
# If the Mac sleeps then, launchd runs it once it wakes. If it is off, the
# release watchdog workflow opens an issue instead.
#
#   ios-tools/install_weekly_release.sh            # install or update
#   ios-tools/install_weekly_release.sh --remove   # uninstall

set -eu
LABEL=com.github.tomayac.chromium-ios-built-in-ai.release
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SCRIPT=${0:A:h}/auto_release.sh
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [[ ${1:-} == --remove ]]; then
  rm -f "$PLIST"
  print "Removed $LABEL."
  exit 0
fi

mkdir -p "${PLIST:h}" "$HOME/Library/Logs"
cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>$SCRIPT</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key>
    <integer>1</integer>
    <key>Hour</key>
    <integer>10</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>$HOME/Library/Logs/chromium-ios-built-in-ai-release.log</string>
  <key>StandardErrorPath</key>
  <string>$HOME/Library/Logs/chromium-ios-built-in-ai-release.log</string>
  <key>ProcessType</key>
  <string>Background</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST"
print "Installed $LABEL: $SCRIPT runs every Monday at 10:00."
