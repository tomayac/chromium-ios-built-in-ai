#!/usr/bin/env python3
# Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
"""Signs and releases a build that `catch_up.py` made, on a GitHub-hosted Mac.

`catch_up.py` builds the app without signing it, since the Mac it runs on may
not allow `codesign`, and attaches it to a draft GitHub release. This takes it
from there:

1. sets up the signing keychain with the Apple Distribution identity of the
   `SIGNING_P12` secret, and the App Store Connect API key and
   `testflight.json` from secrets,
2. signs the app ad hoc with the entitlements of a sideload build,
3. packages it for AltStore Classic, and attaches the .ipa to the release,
4. releases it on TestFlight and submits it for App Store review
   (`testflight.py --release --app-store`), and
5. publishes the GitHub release, and commits and pushes the AltStore source
   and `released.json`.

It does this for each app the release has an unsigned build of: Chromium on
WebKit (`Chromium-unsigned.zip`), and the build with Blink
(`Chromium-blink-unsigned.zip`), whose texts `testflight-blink.json` sets.

Usage (in the release workflow):
  ci_release.py --chrome 157.0.8103.37 --tag v157.8103.37 [--from altstore]

`--from altstore` skips TestFlight and App Store review, for a run that
already got that far.
"""

import argparse
import base64
import datetime
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time

import asc_provision

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TOOLS)

# App Store Connect: the API key's IDs and the TestFlight app.
ASC_KEY_ID = 'B78MTCSY2V'
ASC_ISSUER_ID = '69a6de6f-b54e-47e3-e053-5b8c7c11a4d1'
# The apps `catch_up.py` builds, by the unsigned asset it attaches for each.
VARIANTS = {
    'webkit': {
        'asset': 'Chromium-unsigned.zip',
        'bundle_id': 'com.tomayac.chromium.built-in-ai-browser.ios.dev',
        'ipa_prefix': 'BuiltInAIBrowser',
        'config': None,
    },
    'blink': {
        'asset': 'Chromium-blink-unsigned.zip',
        'bundle_id': 'com.tomayac.chromium.blink.ios.dev',
        'ipa_prefix': 'BuiltInAIBrowserBlink',
        'config': 'testflight-blink.json',
    },
}


def run(*cmd, cwd=None):
  print('+', ' '.join(cmd), flush=True)
  subprocess.run(cmd, cwd=cwd, check=True)


def notes(chrome):
  return f'Catches up with Chrome {chrome}.'


def secrets():
  """Puts the API key, testflight.json, and the signing identity in place."""
  keys = os.path.expanduser('~/.appstoreconnect/private_keys')
  os.makedirs(keys, exist_ok=True)
  with open(os.path.join(keys, f'AuthKey_{ASC_KEY_ID}.p8'), 'w') as f:
    f.write(os.environ['ASC_API_KEY'])
  with open(os.path.join(TOOLS, 'testflight.json'), 'w') as f:
    f.write(os.environ['TESTFLIGHT_JSON'])
  password = asc_provision.ensure_keychain()
  with tempfile.NamedTemporaryFile(suffix='.p12') as p12:
    p12.write(base64.b64decode(os.environ['SIGNING_P12']))
    p12.flush()
    run('security', 'import', p12.name, '-k', asc_provision.KEYCHAIN,
        '-P', os.environ['SIGNING_P12_PASSWORD'],
        '-T', '/usr/bin/codesign', '-T', '/usr/bin/security')
  # Lets codesign use the key without asking.
  run('security', 'set-key-partition-list', '-S', 'apple-tool:,apple:,codesign:',
      '-s', '-k', password, asc_provision.KEYCHAIN)
  if not asc_provision.find_identity('DISTRIBUTION'):
    sys.exit('SIGNING_P12 has no valid Apple Distribution identity.')


def assets(tag):
  out = subprocess.run(['gh', 'release', 'view', tag, '--json', 'assets'],
                       cwd=REPO, check=True, capture_output=True, text=True)
  return {asset['name'] for asset in json.loads(out.stdout)['assets']}


def unpack(tag, asset, work):
  run('gh', 'release', 'download', tag, '--pattern', asset,
      '--dir', work, cwd=REPO)
  run('ditto', '-x', '-k', os.path.join(work, asset), work)
  return os.path.join(work, 'Chromium.app'), os.path.join(work, 'release.entitlements')


def sign_ad_hoc(app, entitlements):
  """Signs the app ad hoc, with the entitlements of a sideload build.

  `make-altstore-release.sh` reads the entitlements from this signature, and
  `testflight.py` re-signs the app with the App Store profile's own.
  """
  nested = []
  for root, dirs, _ in os.walk(app):
    nested += [os.path.join(root, d) for d in dirs
               if d.endswith(('.framework', '.appex'))]
  # Inside out: nested code first, the app last.
  for code in sorted(nested, key=len, reverse=True):
    run('codesign', '--force', '--sign', '-', '--timestamp=none', code)
  run('codesign', '--force', '--sign', '-', '--timestamp=none',
      '--entitlements', entitlements, app)
  run('codesign', '--verify', '--deep', '--strict', app)


# App Store versions that Apple still has: a new version would replace them in
# App Review, or cannot be created next to them.
IN_REVIEW = ('WAITING_FOR_REVIEW', 'IN_REVIEW', 'PENDING_DEVELOPER_RELEASE',
             'PROCESSING_FOR_DISTRIBUTION')
# A review that waits longer than this gives way to a newer version.
STALE_REVIEW = datetime.timedelta(days=7)


def asc_client():
  return asc_provision.AppStoreConnect(ASC_KEY_ID, ASC_ISSUER_ID, os.path.expanduser(
      f'~/.appstoreconnect/private_keys/AuthKey_{ASC_KEY_ID}.p8'))


def app_store_busy(bundle_id, now=None):
  """The App Store version of the app that Apple still has, if any.

  A submission still waiting for review after `STALE_REVIEW` is cancelled
  instead, so the newer version can take its place: that is rare, and the
  newer Chrome may carry security fixes. Approved versions stay.
  """
  asc = asc_client()
  now = now or datetime.datetime.now(datetime.timezone.utc)
  for app in asc.get(f'/apps?filter[bundleId]={bundle_id}')['data']:
    versions = asc.get(f'/apps/{app["id"]}/appStoreVersions?limit=10')['data']
    busy = next((v['attributes']['versionString'] for v in versions
                 if v['attributes']['appVersionState'] in IN_REVIEW), None)
    if not busy:
      continue
    submissions = asc.get(f'/reviewSubmissions?filter[app]={app["id"]}'
                          '&filter[platform]=IOS&limit=10')['data']
    for submission in submissions:
      attributes = submission['attributes']
      if attributes['state'] not in ('WAITING_FOR_REVIEW', 'IN_REVIEW'):
        continue
      submitted = datetime.datetime.fromisoformat(
          attributes['submittedDate'].replace('Z', '+00:00'))
      if now - submitted < STALE_REVIEW:
        return busy
      print(f'{busy} has waited for App Review since {submitted:%Y-%m-%d}, '
            'so the newer version takes its place.', flush=True)
      cancel(asc, submission['id'])
      return None
    return busy
  return None


def cancel(asc, submission):
  """Takes a submission out of App Review, and waits until it is out."""
  asc.request('PATCH', f'/reviewSubmissions/{submission}', {
      'data': {'type': 'reviewSubmissions', 'id': submission,
               'attributes': {'canceled': True}}})
  for _ in range(40):
    state = asc.get(f'/reviewSubmissions/{submission}')['data']['attributes'][
        'state']
    if state not in ('CANCELING', 'WAITING_FOR_REVIEW', 'IN_REVIEW'):
      return
    time.sleep(15)
  sys.exit(f'Review submission {submission} did not cancel.')


def release_app(variant, app, chrome, tag, work, start):
  """Releases one app on AltStore Classic, then on TestFlight and the App
  Store, so App Review never holds up AltStore."""
  settings = VARIANTS[variant]
  with open(os.path.join(app, 'Info.plist'), 'rb') as f:
    build = plistlib.load(f)['CFBundleVersion']
  altstore = os.path.join(REPO, 'altstore')
  env = {**os.environ, 'IPA_PREFIX': settings['ipa_prefix']}
  print('+ make-altstore-release.sh', variant, flush=True)
  # `make-altstore-release.sh` signs a copy, so `app` stays as it is for
  # `testflight.py`.
  subprocess.run([os.path.join(TOOLS, 'make-altstore-release.sh'), app,
                  altstore, notes(chrome)], env=env, check=True)
  ipa = os.path.join(altstore, f'{settings["ipa_prefix"]}-{build}.ipa')
  run('gh', 'release', 'upload', tag, ipa, '--clobber', cwd=REPO)
  os.remove(ipa)

  if start == 'testflight-only':
    # A build for internal testers: no AltStore, no App Store, no public link.
    override = ([] if not settings['config'] else
                ['--config-override', os.path.join(TOOLS, settings['config'])])
    run(os.path.join(TOOLS, 'testflight.py'), '--key-id', ASC_KEY_ID,
        '--issuer-id', ASC_ISSUER_ID, '--app', app,
        '--bundle-id', settings['bundle_id'], '--out', work, *override)
    run('gh', 'release', 'delete-asset', tag, settings['asset'], '--yes',
        cwd=REPO)
    return

  if start == 'testflight':
    override = ([] if not settings['config'] else
                ['--config-override', os.path.join(TOOLS, settings['config'])])
    busy = app_store_busy(settings['bundle_id'])
    if busy:
      print(f'App Review still has {busy} of {variant}, so this build goes to '
            'TestFlight only, and the App Store gets a later one.', flush=True)
    run(os.path.join(TOOLS, 'testflight.py'), '--key-id', ASC_KEY_ID,
        '--issuer-id', ASC_ISSUER_ID, '--app', app,
        '--bundle-id', settings['bundle_id'], '--out', work,
        '--notes', notes(chrome), '--release',
        *([] if busy else ['--app-store']), *override)
  run('gh', 'release', 'delete-asset', tag, settings['asset'], '--yes',
      cwd=REPO)


def release(chrome, tag):
  """Publishes the GitHub release, and records the release."""
  run('gh', 'release', 'edit', tag, '--draft=false', '--latest', cwd=REPO)

  with open(os.path.join(TOOLS, 'released.json'), 'w') as f:
    json.dump({'chrome': chrome}, f, indent=2)
    f.write('\n')
  run('git', 'add', 'altstore/source.json', 'ios-tools/released.json', cwd=REPO)
  run('git', 'commit', '-m', f'Release Chrome {chrome}', cwd=REPO)
  run('git', 'push', cwd=REPO)
  # Pushes with the workflow's token start no workflows, so this publishes the
  # new AltStore source itself.
  run('gh', 'workflow', 'run', 'pages.yml', cwd=REPO)


def main():
  parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  parser.add_argument('--chrome', required=True, help='the Chrome version')
  parser.add_argument('--tag', required=True,
                      help='the draft GitHub release with the unsigned app')
  parser.add_argument('--from', dest='start',
                      choices=['testflight', 'altstore', 'testflight-only'],
                      default='testflight',
                      help='skip the stages before this one, or, with '
                      'testflight-only, upload for internal testers and '
                      'release nothing')
  args = parser.parse_args()
  secrets()
  attached = assets(args.tag)
  variants = [v for v, s in VARIANTS.items() if s['asset'] in attached]
  if not variants:
    sys.exit(f'{args.tag} has no unsigned app to release.')
  # One app's App Review can fail while the other's goes through, so each
  # app is released on its own, and the GitHub release goes out after both.
  failed = []
  for variant in variants:
    print(f'\n== {variant}', flush=True)
    with tempfile.TemporaryDirectory() as work:
      try:
        app, entitlements = unpack(args.tag, VARIANTS[variant]['asset'], work)
        sign_ad_hoc(app, entitlements)
        release_app(variant, app, args.chrome, args.tag, work, args.start)
      except subprocess.CalledProcessError as error:
        print(f'Releasing {variant} failed: {error}', flush=True)
        failed.append(variant)
  if len(failed) == len(variants):
    sys.exit('No app was released.')
  if args.start == 'testflight-only':
    # A draft release has no tag yet, so deleting the draft is all there is.
    run('gh', 'release', 'delete', args.tag, '--yes',
        cwd=REPO)
    if failed:
      sys.exit(f'Uploading {", ".join(failed)} to TestFlight failed.')
    print('The builds are on TestFlight for internal testers.')
    return
  release(args.chrome, args.tag)
  if failed:
    sys.exit(f'Released Chrome {args.chrome}, except {", ".join(failed)}. '
             'Its unsigned app stays on the release for another run.')
  print(f'Released Chrome {args.chrome}. Once App Review has approved it, it goes '
        'out on the App Store, and `altstore_pal.py` publishes it on AltStore '
        'PAL.')


if __name__ == '__main__':
  main()
