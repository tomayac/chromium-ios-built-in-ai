#!/bin/zsh
# Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
#
# Installs the launchd job that runs `auto_release.sh` every Monday at 10:00.
# If the Mac sleeps then, launchd runs it once it wakes. If it is off, the
# release watchdog workflow opens an issue instead.
#
# The job opens Terminal and runs the release there. macOS does not let a
# background job read `~/Documents` or the SanDisk volume, so the release runs
# with Terminal's own access to them, which macOS asks for once. `--check`
# opens Terminal on those folders right away, so the questions come up now
# rather than on a Monday morning.
#
#   ios-tools/install_weekly_release.sh            # install or update
#   ios-tools/install_weekly_release.sh --check    # ask for Terminal's access
#   ios-tools/install_weekly_release.sh --remove   # uninstall

set -eu
LABEL=com.github.tomayac.chromium-ios-built-in-ai.release
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SCRIPT=${0:A:h}/auto_release.sh
# Outside `~/Documents`, so that the job may hand it to Terminal.
SUPPORT="$HOME/Library/Application Support/chromium-ios-built-in-ai"
COMMAND="$SUPPORT/weekly-release.command"
DOMAIN="gui/$(id -u)"

if [[ ${1:-} == --check ]]; then
  mkdir -p "$SUPPORT"
  CHECK="$SUPPORT/check-access.command"
  cat >"$CHECK" <<EOF
#!/bin/zsh
# Reads and writes what the weekly release needs, so that macOS asks for
# Terminal's access to it.
ls "${SCRIPT:h}" >/dev/null && print "Read ${SCRIPT:h}."
touch /Volumes/SanDisk/tmp/.access-check && rm /Volumes/SanDisk/tmp/.access-check &&
  print "Wrote /Volumes/SanDisk/tmp."
EOF
  chmod +x "$CHECK"
  open -b com.apple.Terminal "$CHECK"
  print "Opened Terminal. Allow the access it asks for."
  exit 0
fi

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [[ ${1:-} == --remove ]]; then
  rm -f "$PLIST" "$COMMAND"
  print "Removed $LABEL."
  exit 0
fi

mkdir -p "${PLIST:h}" "$SUPPORT" "$HOME/Library/Logs"
cat >"$COMMAND" <<EOF
#!/bin/zsh
# The weekly release, which the launchd job $LABEL opens in Terminal.
"$SCRIPT" && {
  # Closes this window once the shell has exited. After a failure, it stays
  # open with the log, next to the issue.
  tty=\$(tty)
  ( sleep 1; osascript -e "tell application \\"Terminal\\" to close (every window whose tty of selected tab is \\"\$tty\\")" ) &!
  exit 0
}
EOF
chmod +x "$COMMAND"

cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/open</string>
    <string>-b</string>
    <string>com.apple.Terminal</string>
    <string>$COMMAND</string>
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
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST"
print "Installed $LABEL: Terminal runs $SCRIPT every Monday at 10:00."
