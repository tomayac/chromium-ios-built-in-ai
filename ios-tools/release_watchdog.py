#!/usr/bin/env python3
# Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
"""Opens an issue when a Chrome release did not go out.

The weekly launchd job on the Mac that builds the apps (`auto_release.sh`)
runs on Mondays at 10:00. The release workflow records each release in
`ios-tools/released.json`. This compares that with the newest Chrome for iOS
Stable, and when the Mac's Monday run after that Stable came out should have
released it by now, opens an issue that mentions the owner, with the command
to run by hand. Once the release is out, it closes the issue again.

Usage (in the release watchdog workflow, with `GH_TOKEN` set):
  release_watchdog.py [--test]
  release_watchdog.py --title TITLE --body BODY

`--test` opens the reminder right away, marked as a test, to check that it
gets noticed. `--title` and `--body` open the issue the Mac's weekly run sends
when it fails, so that it comes from the workflow and GitHub emails about it:
GitHub emails nobody about an issue they opened themselves.
"""

import datetime
import json
import os
import subprocess
import sys
import urllib.request

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = 'tomayac/chromium-ios-built-in-ai'
OWNER = 'tomayac'
DASH = ('https://chromiumdash.appspot.com/fetch_releases'
        '?channel=Stable&platform=iOS&num=1')
# The Mac's run starts Mondays at 10:00 in Europe, at 08:00 or 09:00 UTC, and
# a build and release take a few hours.
RUN_WEEKDAY = 0
RUN_HOUR_UTC = 9
GRACE = datetime.timedelta(hours=12)
TITLE = 'Release Chrome {version}'
COMMAND = '~/Documents/chromium-ios-built-in-ai/ios-tools/auto_release.sh'


def gh(*args):
  return subprocess.run(['gh', *args, '-R', REPO], check=True,
                        capture_output=True, text=True).stdout


def version_key(version):
  return tuple(int(part) for part in version.split('.'))


def deadline(published):
  """When the Mac's first run after `published` should have released it."""
  run = published.replace(hour=RUN_HOUR_UTC, minute=0, second=0, microsecond=0)
  run += datetime.timedelta(days=(RUN_WEEKDAY - run.weekday()) % 7)
  if run <= published:
    run += datetime.timedelta(days=7)
  return run + GRACE


def open_reminders():
  issues = json.loads(gh('issue', 'list', '--state', 'open', '--search',
                         'in:title "Release Chrome"', '--json',
                         'number,title'))
  return [i for i in issues if i['title'].startswith('Release Chrome ')]


def main():
  if '--title' in sys.argv and '--body' in sys.argv:
    title = sys.argv[sys.argv.index('--title') + 1]
    body = sys.argv[sys.argv.index('--body') + 1]
    if title and body:
      url = gh('issue', 'create', '--title', title, '--body', body).strip()
      print(f'Opened {url}.')
      return
  with urllib.request.urlopen(DASH, timeout=30) as response:
    stable = json.load(response)[0]
  version = stable['version']
  published = datetime.datetime.fromtimestamp(stable['time'] / 1000,
                                              datetime.timezone.utc)
  with open(os.path.join(TOOLS, 'released.json')) as f:
    released = json.load(f)['chrome']
  now = datetime.datetime.now(datetime.timezone.utc)
  print(f'Chrome iOS Stable {version}, out since {published:%Y-%m-%d %H:%M} UTC. '
        f'Released: {released}.')

  test = '--test' in sys.argv
  if test:
    version, released = '999.0.0.0', version
  elif version_key(released) >= version_key(version):
    for issue in open_reminders():
      gh('issue', 'close', str(issue['number']), '--comment',
         f'Chrome {released} is released. Closing.')
      print(f'Closed #{issue["number"]}.')
    return

  due = deadline(published)
  if not test and now < due:
    print(f'The Mac has until {due:%Y-%m-%d %H:%M} UTC to release it.')
    return
  title = ('[Test] ' if test else '') + TITLE.format(version=version)
  if any(issue['title'] == title for issue in open_reminders()):
    print(f'"{title}" is open already.')
    return
  body = f'''@{OWNER} Chrome {version} for iOS has been out since {published:%B %-d}, but the weekly release on your Mac didn't go out, so the apps are still on Chrome {released}. The Mac may have been off, or the run failed: then there's an issue with its log.

Turn on the Mac, make sure the SanDisk volume is mounted, and paste this in any terminal:

```sh
{COMMAND}
```

It builds both apps and starts the release workflow, which releases them on AltStore Classic, TestFlight, and the App Store. This issue closes itself once the release is out.'''
  if test:
    body += ('\n\n**This is a test of the release reminder.** No release is '
             'due; close this issue.')
  url = gh('issue', 'create', '--title', title, '--body', body).strip()
  print(f'Opened {url}.')


if __name__ == '__main__':
  main()
