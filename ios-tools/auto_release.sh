#!/bin/zsh
# Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
#
# Catches up with the newest Chrome for iOS Stable and releases both apps:
# what the weekly launchd job runs, and what to paste when it couldn't.
#
#   ~/Documents/chromium-ios-built-in-ai/ios-tools/auto_release.sh [catch_up.py options]
#
# It works from any directory and without a terminal of its own: it sets up
# the PATH, Xcode, and git's credentials, keeps the Mac awake while it builds,
# and logs to $RELEASE_LOGS. If `catch_up.py` fails, the release watchdog
# workflow opens a GitHub issue with the end of the log. The workflow opens it,
# and not this script, because GitHub emails nobody about an issue they opened
# themselves.

set -u
REPO=${0:A:h:h}
GITHUB_REPO=tomayac/chromium-ios-built-in-ai
VOLUME=/Volumes/SanDisk
RELEASE_LOGS=${RELEASE_LOGS:-$VOLUME/chromium/release-tools/logs}

# `/usr/local/bin` has `gcert`, by which depot_tools tells a corp machine,
# which may use Chromium's remote build service.
export PATH="/opt/homebrew/bin:/usr/local/bin:$VOLUME/chromium/depot_tools:$HOME/bin/depot_tools:/usr/bin:/bin:/usr/sbin:/sbin"
export DEVELOPER_DIR=${DEVELOPER_DIR:-$VOLUME/xcode/sdk/Xcode.app/Contents/Developer}
export TMPDIR=${TMPDIR_OVERRIDE:-$VOLUME/tmp}
# Pushes go over HTTPS with gh's token, so nothing asks for an SSH passphrase.
export GIT_CONFIG_COUNT=2
export GIT_CONFIG_KEY_0='url.https://github.com/.insteadOf'
export GIT_CONFIG_VALUE_0='git@github.com:'
export GIT_CONFIG_KEY_1=credential.helper
export GIT_CONFIG_VALUE_1='!gh auth git-credential'

if [[ ! -d $VOLUME/chromium ]]; then
  print -u2 "$VOLUME is not mounted, so there is no Chromium checkout to build."
  exit 1
fi
mkdir -p "$RELEASE_LOGS" "$TMPDIR"
LOG="$RELEASE_LOGS/release-$(date +%Y-%m-%d-%H%M).log"
print "Logging to $LOG"

cd "$REPO" || exit 1
git pull -q --ff-only "https://github.com/$GITHUB_REPO.git" main >>"$LOG" 2>&1

# `caffeinate -i` keeps the Mac from sleeping in the middle of the build.
caffeinate -i ios-tools/catch_up.py "$@" >>"$LOG" 2>&1
code=$?
tail -5 "$LOG"
if (( code )); then
  body=$(cat <<EOF
@tomayac The weekly release on your Mac stopped with exit code $code.

The end of \`$LOG\`:

\`\`\`
$(tail -40 "$LOG")
\`\`\`

If a patch no longer applies, resolve the conflict in the release checkout, run \`git am --continue\` there, and then:

\`\`\`sh
~/Documents/chromium-ios-built-in-ai/ios-tools/auto_release.sh --from patch
\`\`\`

Otherwise, once fixed, run it again from the start:

\`\`\`sh
~/Documents/chromium-ios-built-in-ai/ios-tools/auto_release.sh
\`\`\`
EOF
)
  title="Weekly release failed ($(date +%Y-%m-%d))"
  if gh workflow run release-watchdog.yml -R "$GITHUB_REPO" -f "title=$title" \
      -f "body=$body" >>"$LOG" 2>&1; then
    print "Asked the release watchdog to open an issue: $title"
  else
    # Without the workflow, an issue of one's own is better than none.
    url=$(gh issue create -R "$GITHUB_REPO" --title "$title" --body "$body") &&
      print "Opened $url."
  fi
fi
exit $code
