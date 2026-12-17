"""updater.py — GitHub zip-sync for EnsembleEmailTool.

On launch: compare remote main HEAD sha with local .sha; if different,
download the repo archive, replace app\*.py files only.

NEVER touches: *.enc, *_session.json, templates.json, tool_user.json,
python\, or this updater's own run state.

Run: pythonw updater.py --quiet   (from SiteEmail.bat)
Repo: https://github.com/Anas-web-glitch/EnsembleEmailTool
"""

import os, sys, json, io, zipfile, hashlib, urllib.request, urllib.error

REPO   = 'Anas-web-glitch/EnsembleEmailTool'
BRANCH = 'main'
APP_DIR = os.path.dirname(os.path.abspath(__file__))
SHA_FILE = os.path.join(APP_DIR, '.update_sha')
TOKEN_FILE = os.path.join(APP_DIR, 'github_token.txt')   # optional PAT

# synced from repo's app\ — everything except state/user files
KEEP_LOCAL = ('.enc', 'enphase_session.json', 'salesforce_session.json',
              'templates.json', 'tool_user.json', 'github_token.txt',
              '.update_sha', '__pycache__')


def _log(msg):
    print(f'[updater] {msg}')


def _token():
    try:
        return open(TOKEN_FILE).read().strip() or None
    except Exception:
        return None


def _req(url):
    req = urllib.request.Request(url, headers={
        'User-Agent': 'EnsembleEmailTool-updater',
        'Accept': 'application/vnd.github+json'})
    tok = _token()
    if tok:
        req.add_header('Authorization', f'Bearer {tok}')
    return urllib.request.urlopen(req, timeout=20)


def remote_sha():
    r = _req(f'https://api.github.com/repos/{REPO}/commits/{BRANCH}')
    return json.loads(r.read())['sha']


def local_sha():
    try:
        return open(SHA_FILE).read().strip()
    except Exception:
        return ''


def apply_zip(zbytes):
    """Extract app/ files from repo archive, skipping KEEP_LOCAL."""
    z = zipfile.ZipFile(io.BytesIO(zbytes))
    top = z.namelist()[0].split('/')[0]          # '<repo>-<sha>/'
    changed = []
    for name in z.namelist():
        rel = name[len(top) + 1:]
        if not rel.startswith('app/') or name.endswith('/'):
            continue
        base = os.path.basename(rel)
        if base in KEEP_LOCAL or base.startswith('.'):
            continue
        dest = os.path.join(APP_DIR, rel[len('app/'):])
        data = z.read(name)
        if os.path.exists(dest) and open(dest, 'rb').read() == data:
            continue
        os.makedirs(os.path.dirname(dest) or APP_DIR, exist_ok=True)
        with open(dest, 'wb') as f:
            f.write(data)
        changed.append(rel)
    return changed


def main():
    quiet = '--quiet' in sys.argv
    try:
        rsha = remote_sha()
    except urllib.error.URLError as e:
        _log(f'no update check (offline?): {e}')
        return 0
    lsha = local_sha()
    if rsha == lsha:
        if not quiet:
            _log('up to date')
        return 0
    _log(f'update available: {lsha[:7] or "none"} -> {rsha[:7]}')
    try:
        z = _req(f'https://api.github.com/repos/{REPO}/zipball/{BRANCH}').read()
        changed = apply_zip(z)
    except Exception as e:
        _log(f'update FAILED: {e}')
        return 1
    open(SHA_FILE, 'w').write(rsha)
    _log(f'updated {len(changed)} file(s): {", ".join(changed) or "none"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
