#!/usr/bin/env python3
# Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
"""Catches the browser up with the newest Chrome for iOS, and releases it.

Each run first publishes the newest version that Apple has approved on
AltStore PAL, if AltStore PAL does not have it yet (see `altstore_pal.py`).
Then it asks Chromium Dash for the newest Chrome iOS Stable version. If that
is newer than the one in `released.json`, this:

1. checks out that Chrome release in a Chromium checkout of its own, a git
   worktree of the main one, and syncs its dependencies,
2. applies `patches/` onto it, and writes them back, so they keep up with
   Chrome's changes,
3. rebuilds the polyfill bundle from the newest web-ai-demos, and folds any
   change into the patch that adds the bundle,
4. builds the app with `release.gn`, unsigned, since Santa may not let
   `codesign` run on this Mac, and
5. pushes the new patches, attaches the app to a draft GitHub release, and
   starts the release workflow, which signs it on a GitHub-hosted Mac,
   releases it on TestFlight, submits it for App Store review, and publishes
   it for AltStore Classic (see `ci_release.py`).

Every stage can run again. If a patch does not apply, this stops with the
checkout in the middle of `git am`: resolve the conflict, run
`git am --continue`, and run this again with `--from patch`. Once App Review
has approved the version, the next run publishes it on AltStore PAL.

Usage:
  catch_up.py [--version 157.0.8103.37] [--force] [--no-release]
              [--altstore-only | --testflight-only] [--apps webkit,blink]
              [--from sync|patch|polyfills|build|upload]
"""

import argparse
import glob
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import urllib.request

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TOOLS)

# The main Chromium checkout, whose git objects the release checkout shares,
# and where the release checkout goes.
MAIN_SRC = os.environ.get('CHROMIUM_SRC', '/Volumes/SanDisk/chromium/src')
RELEASE_ROOT = os.environ.get('RELEASE_ROOT', '/Volumes/SanDisk/chromium-release')
RELEASE_SRC = os.path.join(RELEASE_ROOT, 'src')
# The two apps, built from the same checkout: Chromium on WebKit, and the
# build with Blink, whose args `blink.gn` changes.
VARIANTS = {
    'webkit': {'out': 'out/release', 'asset': 'Chromium-unsigned.zip',
               'gn': None},
    'blink': {'out': 'out/release-blink', 'asset': 'Chromium-blink-unsigned.zip',
              'gn': 'blink.gn'},
}
CHROMIUM_URL = 'https://chromium.googlesource.com/chromium/src.git'
WEB_AI_DEMOS_URL = 'https://github.com/GoogleChromeLabs/web-ai-demos.git'
# Polyfill changes the bundle needs before they land in web-ai-demos: the
# branch of each in this fork, and a file that exists once it has landed.
POLYFILL_FORK_URL = 'https://github.com/tomayac/web-ai-demos.git'
POLYFILL_BRANCHES = [
    # PR #558, landed.
    ('prompt-api-polyfill-native-backend',
     'prompt-api-polyfill/backends/native.js'),
    ('semantic-embedder-native-backend',
     'built-in-ai-task-apis-polyfills/semantic-embedder-native.js'),
]


# App Store Connect: the API key, which stays in
# ~/.appstoreconnect/private_keys, and the app.
ASC_KEY_ID = 'B78MTCSY2V'
ASC_ISSUER_ID = '69a6de6f-b54e-47e3-e053-5b8c7c11a4d1'
APP_ID = '6824947028'
PAL_SOURCE = os.path.join(REPO, 'altstore', 'pal', 'source.json')

STAGES = ['sync', 'patch', 'polyfills', 'build', 'upload']

# The tools and the Xcode the builds use, and room for temporary files, which
# the internal disk lacks.
os.environ['PATH'] = os.pathsep.join([
    os.environ.get('DEPOT_TOOLS', os.path.expanduser('~/bin/depot_tools')),
    '/opt/homebrew/bin', os.environ['PATH']])
os.environ.setdefault('DEVELOPER_DIR',
                      '/Volumes/SanDisk/xcode/sdk/Xcode.app/Contents/Developer')
os.environ.setdefault('TMPDIR', '/Volumes/SanDisk/tmp')


def public_gitconfig():
  """Points git at the global config minus its URL rewrites.

  Some setups rewrite https://*.googlesource.com to a remote that needs a
  login, but Chromium and its dependencies are all public.
  """
  source = os.path.expanduser('~/.gitconfig')
  if not os.path.exists(source):
    return
  kept, skipping = [], False
  with open(source) as f:
    for line in f:
      if line.lstrip().startswith('['):
        skipping = line.lstrip().lower().startswith('[url ')
      if not skipping:
        kept.append(line)
  os.makedirs(RELEASE_ROOT, exist_ok=True)
  path = os.path.join(RELEASE_ROOT, 'gitconfig')
  with open(path, 'w') as f:
    f.writelines(kept)
  os.environ['GIT_CONFIG_GLOBAL'] = path


public_gitconfig()
BUNDLE_PATH = 'ios/chrome/browser/built_in_ai/model/resources/built_in_ai_polyfills.js'
DASH = ('https://chromiumdash.appspot.com/fetch_releases'
        '?channel=Stable&platform=iOS&num=1')


def run(*cmd, cwd=None, env=None, check=True, capture=False):
  print('+', ' '.join(cmd), flush=True)
  result = subprocess.run(cmd, cwd=cwd, env=env, check=False, text=True,
                          capture_output=capture)
  if check and result.returncode:
    if capture:
      sys.stderr.write(result.stdout + result.stderr)
    sys.exit(f'Failed ({result.returncode}): {" ".join(cmd)}')
  return result


def git(*args, cwd=RELEASE_SRC, check=True):
  return run('git', *args, cwd=cwd, check=check, capture=True)


def newest_chrome():
  with urllib.request.urlopen(DASH, timeout=30) as response:
    return json.load(response)[0]['version']


def version_key(version):
  return tuple(int(part) for part in version.split('.'))


def released():
  with open(os.path.join(TOOLS, 'released.json')) as f:
    return json.load(f)['chrome']


def branch_name(version):
  return f'built-in-ai-ios-{version}'


def patches():
  return sorted(glob.glob(os.path.join(REPO, 'patches', '*.patch')))


def am_in_progress():
  # A worktree keeps its `git am` state in the main checkout's git directory.
  path = git('rev-parse', '--git-path', 'rebase-apply').stdout.strip()
  return os.path.exists(os.path.join(RELEASE_SRC, path))


def git_dependencies(root):
  """The paths of the git repositories that gclient checked out under root."""
  revinfo = run('gclient', 'revinfo', cwd=root, capture=True).stdout
  paths = []
  for line in revinfo.splitlines():
    path = line.split(': ', 1)[0]
    # CIPD packages and Cloud Storage files have colons in their names.
    if path != 'src' and ':' not in path and \
        os.path.isdir(os.path.join(root, path, '.git')):
      paths.append(path)
  return paths


def seed_dependencies():
  """Clones the dependencies of a new release checkout from the main one.

  `--shared` borrows the main checkout's objects, so this takes seconds and no
  space, and `gclient sync` then only fetches what the release needs on top.
  """
  main_root = os.path.dirname(MAIN_SRC)
  for path in git_dependencies(main_root):
    source = os.path.join(main_root, path)
    target = os.path.join(RELEASE_ROOT, path)
    if os.path.exists(target):
      continue
    url = git('remote', 'get-url', 'origin', cwd=source).stdout.strip()
    run('git', 'clone', '--quiet', '--shared', '--no-checkout', source, target)
    git('remote', 'set-url', 'origin', url, cwd=target)


def share_objects():
  """Drops the objects that the main checkout's dependencies already have.

  Links each dependency of the release checkout to the same one in the main
  checkout, and repacks it without the objects it can borrow from there.
  """
  main_root = os.path.dirname(MAIN_SRC)
  for path in git_dependencies(RELEASE_ROOT):
    source = os.path.join(main_root, path, '.git', 'objects')
    alternates = os.path.join(RELEASE_ROOT, path, '.git', 'objects', 'info',
                              'alternates')
    if not os.path.isdir(source) or os.path.exists(alternates):
      continue
    with open(alternates, 'w') as f:
      f.write(source + '\n')
    git('repack', '-a', '-d', '-l', '-q', cwd=os.path.join(RELEASE_ROOT, path))


def sync(version):
  """Checks out the Chrome release in the release checkout, with its deps."""
  tag = f'refs/tags/{version}'
  # By URL, since the main checkout's remote may need a login.
  git('fetch', CHROMIUM_URL, f'+{tag}:{tag}', '--no-tags', cwd=MAIN_SRC)
  if not os.path.exists(RELEASE_SRC):
    os.makedirs(RELEASE_ROOT, exist_ok=True)
    # A worktree shares the main checkout's objects, which saves a 70 GB clone,
    # and leaves whatever the main checkout is doing alone.
    git('worktree', 'add', '--detach', RELEASE_SRC, tag, cwd=MAIN_SRC)
    shutil.copy(os.path.join(os.path.dirname(MAIN_SRC), '.gclient'), RELEASE_ROOT)
    seed_dependencies()
  if am_in_progress():
    sys.exit('The release checkout is in the middle of `git am`. Finish it with '
             '`git am --continue` or drop it with `git am --abort`, then run '
             'this again.')
  git('checkout', '-B', branch_name(version), tag)
  run('gclient', 'sync', '-D', '--force', '--reset', cwd=RELEASE_ROOT)
  share_objects()


def apply_patches(version):
  """Applies patches/ onto the release, and writes them back from it."""
  tag = f'refs/tags/{version}'
  applied = int(git('rev-list', '--count', f'{tag}..HEAD').stdout)
  if applied == 0:
    # `--keep-non-patch` keeps the "[iOS]" that starts each subject.
    result = run('git', 'am', '-3', '--keep-non-patch',
                 '--committer-date-is-author-date', *patches(),
                 cwd=RELEASE_SRC, check=False)
    if result.returncode:
      sys.exit(f'A patch did not apply onto Chrome {version}. In {RELEASE_SRC}, '
               'resolve the conflict, `git add` the files, run '
               '`git am --continue`, and then run this again with '
               '`--from patch`.')
  elif applied != len(patches()):
    sys.exit(f'{RELEASE_SRC} has {applied} commits on Chrome {version}, but there '
             f'are {len(patches())} patches. Check the branch, or start over '
             'with `--from sync`.')
  write_patches(version)
  apply_v8_patches()


def v8_patches():
  return sorted(glob.glob(os.path.join(REPO, 'patches', 'v8', '*.patch')))


def apply_v8_patches():
  """Applies patches/v8/ onto the V8 that the release pins, and writes them
  back from it."""
  v8 = os.path.join(RELEASE_SRC, 'v8')
  pinned = git('ls-tree', 'HEAD', 'v8').stdout.split()[2]
  applied = int(git('rev-list', '--count', f'{pinned}..HEAD', cwd=v8).stdout)
  if applied == 0:
    result = run('git', 'am', '-3', '--committer-date-is-author-date',
                 *v8_patches(), cwd=v8, check=False)
    if result.returncode:
      sys.exit(f'A V8 patch did not apply. In {v8}, resolve the conflict, '
               '`git add` the files, run `git am --continue`, and then run '
               'this again with `--from patch`.')
  elif applied != len(v8_patches()):
    sys.exit(f'{v8} has {applied} commits on the pinned V8, but there are '
             f'{len(v8_patches())} V8 patches. Check its branch, or start '
             'over with `--from sync`.')
  for path in v8_patches():
    os.remove(path)
  git('format-patch', '--no-signature', '--zero-commit', '--no-numbered',
      '-o', os.path.join(REPO, 'patches', 'v8'), f'{pinned}..HEAD', cwd=v8)


def write_patches(version):
  for path in patches():
    os.remove(path)
  git('format-patch', '--no-signature', '--zero-commit', '--no-numbered',
      '-o', os.path.join(REPO, 'patches'), f'refs/tags/{version}..HEAD')


def polyfills(version):
  """Rebuilds the polyfill bundle from the newest web-ai-demos.

  That is web-ai-demos `main`, with the commits of `POLYFILL_BRANCHES` that
  have not landed on top.
  """
  demos = os.path.join(RELEASE_ROOT, 'web-ai-demos')
  if not os.path.exists(demos):
    # Without blobs until checkout: the history is enough to find the backend's
    # commits.
    run('git', 'clone', '--filter=blob:none', '--no-checkout', WEB_AI_DEMOS_URL,
        demos)
    git('remote', 'add', 'backend', POLYFILL_FORK_URL, cwd=demos)
  git('fetch', 'origin', 'main', cwd=demos)
  git('checkout', '--force', '-B', 'release', 'origin/main', cwd=demos)
  for branch, landed_file in POLYFILL_BRANCHES:
    landed = git('cat-file', '-e', f'origin/main:{landed_file}', cwd=demos,
                 check=False).returncode == 0
    if landed:
      continue
    git('fetch', 'backend', branch, cwd=demos)
    result = run('git', 'cherry-pick', f'origin/main..backend/{branch}',
                 cwd=demos, check=False)
    if result.returncode:
      run('git', 'cherry-pick', '--abort', cwd=demos, check=False)
      sys.exit(f'{branch} does not apply onto web-ai-demos main. Update it in '
               f'{POLYFILL_FORK_URL} to apply onto it, and run this again with '
               '`--from polyfills`.')
  bundle = os.path.join(REPO, 'bundle')
  run('npm', 'ci', '--silent', cwd=bundle)
  run(os.path.join(bundle, 'update-chromium.sh'), RELEASE_SRC,
      env={**os.environ, 'WEB_AI_DEMOS': demos})
  if not git('status', '--porcelain', BUNDLE_PATH).stdout.strip():
    print('The polyfill bundle is unchanged.')
    return
  # Folds the new bundle into the patch that added it, so the patches stay one
  # per change.
  owner = git('log', '-1', '--format=%H', 'HEAD', '--', BUNDLE_PATH).stdout.strip()
  git('commit', '--fixup', owner, BUNDLE_PATH)
  run('git', 'rebase', '--autosquash', '--committer-date-is-author-date',
      '--interactive', f'refs/tags/{version}', cwd=RELEASE_SRC,
      env={**os.environ, 'GIT_SEQUENCE_EDITOR': 'true'})
  write_patches(version)


def gn_args(variant='webkit'):
  with open(os.path.join(TOOLS, 'release.gn')) as f:
    args = f.read()
  overrides = VARIANTS[variant]['gn']
  if overrides:
    with open(os.path.join(TOOLS, overrides)) as f:
      changes = re.findall(r'^(\w+) = (.+)$', f.read(), re.MULTILINE)
    added = []
    for name, value in changes:
      args, found = re.subn(rf'^{name} = .+$', f'{name} = {value}', args,
                            flags=re.MULTILINE)
      if not found:
        added.append(f'{name} = {value}')
    if added:
      args += f'\n# From {overrides}.\n' + '\n'.join(added) + '\n'

  with open(os.path.join(TOOLS, 'signing.json')) as f:
    signing = json.load(f)['gn_args']
  # The build signs nothing (see release.gn), so it only takes the bundle ID
  # from signing.json. With a signing identity, it would expect a provisioning
  # profile in the app.
  prefix = signing['ios_app_bundle_id_prefix']
  args += f'\n# From signing.json.\nios_app_bundle_id_prefix = "{prefix}"\n'
  return args


def build(variants):
  run('python3', 'third_party/litert_lm/fetch.py', cwd=RELEASE_SRC)
  for variant in variants:
    out_dir = VARIANTS[variant]['out']
    out = os.path.join(RELEASE_SRC, out_dir)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'args.gn'), 'w') as f:
      f.write(gn_args(variant))
    print(f'Building {variant} in {out_dir}.', flush=True)
    run('gn', 'gen', out_dir, cwd=RELEASE_SRC)
    run('autoninja', '-C', out_dir, 'chrome', cwd=RELEASE_SRC)


def app_path(variant='webkit'):
  return os.path.join(RELEASE_SRC, VARIANTS[variant]['out'], 'Chromium.app')


def write_entitlements(variant):
  """Writes the entitlements of a sideload build, for `ci_release.py`.

  They come from the build's template, minus what signing for a team fills
  in, such as the application identifier.
  """
  template = os.path.join(RELEASE_SRC, 'ios', 'chrome', 'app', 'resources',
                          'Chrome+Sideload.entitlements')
  with open(template, 'rb') as f:
    entitlements = plistlib.load(f)
  entitlements = {key: value for key, value in entitlements.items()
                  if not (isinstance(value, str) and '$(' in value)}
  out = os.path.join(RELEASE_SRC, VARIANTS[variant]['out'])
  with open(os.path.join(out, 'release.entitlements'), 'wb') as f:
    plistlib.dump(entitlements, f)


def upload_asset(tag, path, attempts=4):
  """Attaches `path` to the release `tag`, retrying GitHub's upload timeouts."""
  for attempt in range(1, attempts + 1):
    last = attempt == attempts
    if not run('gh', 'release', 'upload', tag, path, '--clobber', cwd=REPO,
               check=last).returncode:
      return
    print(f'Upload failed, trying again ({attempt}/{attempts - 1}).', flush=True)
    time.sleep(30)


def set_respin(variants, respin):
  """Gives a rebuild of a released Chrome version a build number of its own.

  AltStore offers an update only for a new version or build number, and both
  come from Chrome's version. Respin 1 of Chrome 159.0.8154.57 is build
  159.0.8154.57.1. TestFlight and the App Store number builds themselves.
  """
  for variant in variants:
    path = os.path.join(app_path(variant), 'Info.plist')
    with open(path, 'rb') as f:
      raw = f.read()
    info = plistlib.loads(raw)
    chrome = '.'.join(info['CFBundleVersion'].split('.')[:4])
    info['CFBundleVersion'] = f'{chrome}.{respin}'
    with open(path, 'wb') as f:
      plistlib.dump(info, f, fmt=plistlib.FMT_BINARY
                    if raw.startswith(b'bplist') else plistlib.FMT_XML)


def upload(version, variants, altstore_only=False, testflight_only=False):
  """Hands the builds to the release workflow.

  With `altstore_only`, the workflow skips TestFlight and the App Store, which
  can wait on App Review, and releases on AltStore Classic only. With
  `testflight_only`, it uploads the builds for internal testers and releases
  nothing, through a draft release of their own that it deletes afterwards.
  """
  with open(os.path.join(app_path(variants[0]), 'Info.plist'), 'rb') as f:
    tag = 'v' + plistlib.load(f)['CFBundleVersion']
  if testflight_only:
    tag += '-testflight'

  archives = []
  for variant in variants:
    write_entitlements(variant)
    out = os.path.join(RELEASE_SRC, VARIANTS[variant]['out'])
    archive = os.path.join(out, VARIANTS[variant]['asset'])
    if os.path.exists(archive):
      os.remove(archive)
    # `-y` keeps the frameworks' symlinks.
    run('zip', '-qry', archive, 'Chromium.app', 'release.entitlements', cwd=out)
    archives.append(archive)

  # The workflow checks out the repository, so the patches go first.
  run('git', 'add', '--all', 'patches', cwd=REPO)
  if run('git', 'diff', '--cached', '--quiet', cwd=REPO, check=False).returncode:
    run('git', 'commit', '-m', f'Catch up the patches with Chrome {version}',
        cwd=REPO)
  run('git', 'push', cwd=REPO)

  title = f'Built-In AI Browser {tag[1:]}'
  if run('gh', 'release', 'view', tag, cwd=REPO, check=False,
         capture=True).returncode:
    run('gh', 'release', 'create', tag, '--draft', '--title', title,
        '--notes', f'Catches up with Chrome {version}.', cwd=REPO)
  for archive in archives:
    upload_asset(tag, archive)
    os.remove(archive)
  run('gh', 'workflow', 'run', 'release.yml', '-f', f'chrome={version}',
      '-f', f'tag={tag}', *(['-f', 'from=altstore'] if altstore_only else []),
      *(['-f', 'from=testflight-only'] if testflight_only else []),
      cwd=REPO)


def chrome_version(app_version):
  """The Chrome version of an app version: 157.8103.37 is 157.0.8103.37."""
  major, build, patch = app_version.split('.')
  return f'{major}.0.{build}.{patch}'


def publish_pal():
  """Publishes the newest approved version on AltStore PAL, if it is new."""
  sys.path.insert(0, TOOLS)
  from asc_provision import AppStoreConnect
  asc = AppStoreConnect(ASC_KEY_ID, ASC_ISSUER_ID, os.path.expanduser(
      f'~/.appstoreconnect/private_keys/AuthKey_{ASC_KEY_ID}.p8'))
  current = '0.0.0'
  if os.path.exists(PAL_SOURCE):
    with open(PAL_SOURCE) as f:
      current = json.load(f)['apps'][0]['versions'][0]['version']
  approved = [v['attributes']['versionString']
              for v in asc.get(f'/apps/{APP_ID}/appStoreVersions?limit=50')['data']
              if v['attributes']['appVersionState'] in
              ('READY_FOR_DISTRIBUTION', 'READY_FOR_SALE')]
  newer = [v for v in approved if version_key(v) > version_key(current)]
  if not newer:
    print(f'AltStore PAL has the newest approved version, {current}.')
    return
  version = max(newer, key=version_key)
  print(f'Publishing {version} on AltStore PAL, which has {current}.')
  run(os.path.join(TOOLS, 'altstore_pal.py'), '--key-id', ASC_KEY_ID,
      '--issuer-id', ASC_ISSUER_ID, '--app', APP_ID, '--version', version,
      '--notes', f'Catches up with Chrome {chrome_version(version)}.', cwd=REPO)
  run('git', 'add', PAL_SOURCE, cwd=REPO)
  run('git', 'commit', '-m', f'Publish {version} on AltStore PAL', cwd=REPO)
  # The push starts the Pages workflow, which publishes the package.
  run('git', 'push', cwd=REPO)


def main():
  parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
  parser.add_argument('--version', help='a Chrome version, by default the newest '
                      'Chrome iOS Stable')
  parser.add_argument('--force', action='store_true',
                      help='run even if this version is already released')
  parser.add_argument('--no-release', action='store_true',
                      help='stop after the build')
  parser.add_argument('--altstore-only', action='store_true',
                      help='release on AltStore Classic only, without '
                      'TestFlight and the App Store')
  parser.add_argument('--respin', type=int, metavar='N',
                      help='release a rebuild of a released Chrome version as '
                      'its Nth respin, with a build number of its own (with '
                      '--force)')
  parser.add_argument('--testflight-only', action='store_true',
                      help='upload to TestFlight for internal testers and '
                      'release nothing, for example to try a fix on the '
                      'version already released (with --force)')
  parser.add_argument('--apps', default='webkit,blink',
                      help='which apps to build and release, of webkit and '
                      'blink (default: both)')
  parser.add_argument('--from', dest='start', choices=STAGES, default='sync',
                      help='skip the stages before this one')
  args = parser.parse_args()
  variants = args.apps.split(',')
  if not variants or set(variants) - set(VARIANTS):
    parser.error(f'--apps takes {", ".join(VARIANTS)}.')

  if not args.no_release and not args.testflight_only:
    print('== AltStore PAL', flush=True)
    publish_pal()

  version = args.version or newest_chrome()
  last = released()
  print(f'Newest Chrome iOS Stable: {version}. Last released: {last}.')
  if version_key(version) <= version_key(last) and not args.force:
    print('Up to date.')
    return

  stages = STAGES[STAGES.index(args.start):]
  if args.no_release:
    stages = [s for s in stages if s != 'upload']
  for stage in stages:
    print(f'\n== {stage}', flush=True)
    {'sync': sync, 'patch': apply_patches, 'polyfills': polyfills,
     'build': lambda v: build(variants),
     'upload': lambda v: (set_respin(variants, args.respin) if args.respin
                         else None,
                         upload(v, variants, args.altstore_only,
                                args.testflight_only))}[stage](version)
  if 'upload' in stages:
    print(f'\nStarted the release of Chrome {version}. Follow it with '
          '`gh run watch`.')
  else:
    for variant in variants:
      print(f'\nBuilt {app_path(variant)}, unsigned.')


if __name__ == '__main__':
  main()
