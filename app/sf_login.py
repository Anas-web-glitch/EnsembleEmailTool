"""sf_login.py — browser login flows for SfEmailTool.

Enlighten:  opens enlighten /login, waits for manual SSO, builds scraper session.
Salesforce: opens myapps.microsoft.com -> user clicks Salesforce tile ->
            waits for a *working* my.salesforce.com sid (verified via REST API),
            saves salesforce_session.json.
"""

import json, os, time
import scraper

_DIR = os.path.dirname(os.path.abspath(__file__))
_SF_SESS = os.path.join(_DIR, 'salesforce_session.json')


def _chrome():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    o = Options()
    o.add_argument('--start-maximized')
    d = webdriver.Chrome(options=o)
    d.set_page_load_timeout(60)
    return d


def enlighten_login(log=print, test_site='4848028'):
    """Manual Enlighten login; saves enphase_session.json. Returns True/False."""
    log('Opening Chrome for Enlighten login... (log in, window closes automatically)')
    try:
        d = _chrome()
    except Exception as e:
        log(f'Could not start Chrome: {e}')
        return False
    try:
        try:
            d.get(scraper.BASE_URL + '/login')
        except Exception:
            pass
        t0 = time.time()
        while time.time() - t0 < 180:
            try:
                if '/login' not in d.current_url and 'login' not in d.title.lower():
                    break
            except Exception:
                log('Browser closed before login.')
                return False
            time.sleep(1)
        try:
            d.get(scraper.BASE_URL + f'/admin/sites/{test_site}')
        except Exception:
            pass  # page-load timeouts are fine; cookies already set
        time.sleep(2)
        scraper.build_session(d)
        scraper.save_session()
        log('Enlighten session saved.')
        return True
    except Exception as e:
        log(f'Enlighten login failed: {e}')
        return False
    finally:
        try: d.quit()
        except Exception: pass


def _sid_check(sid):
    """-> (ok, detail). sid must be an API-scoped classic session."""
    import requests
    s = requests.Session()
    s.cookies.set('sid', sid)  # hostless — sent to every domain
    s.cookies.set('sid', sid, domain='.my.salesforce.com')
    s.cookies.set('sid', sid, domain='enphase.my.salesforce.com')
    s.headers['User-Agent'] = 'Mozilla/5.0'
    try:
        r = s.get('https://enphase.my.salesforce.com/services/data/v59.0/query',
                  params={'q': 'SELECT Id FROM User LIMIT 1'}, timeout=15,
                  allow_redirects=False)
        if r.status_code == 200:
            return True, 'ok'
        body = ''
        try:
            body = r.json()[0].get('errorCode', '') if r.text else ''
        except Exception:
            body = r.text[:80]
        return False, f'HTTP {r.status_code} {body}'
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'


def _sid_ok(sid):
    return _sid_check(sid)[0] if sid else False


def salesforce_login(log=print):
    """OAuth flow: user signs in (classic), then we silently request an
    API token via the PlatformCLI connected app. The classic UI sid is
    UI-scoped (API 401s) — only the OAuth token works for REST.
    Returns True/False."""
    import re
    from urllib.parse import quote
    log('Opening Chrome -> Salesforce. Complete your SSO sign-in.')
    log('(After you land on Salesforce we auto-request an API token.)')
    try:
        d = _chrome()
    except Exception as e:
        log(f'Could not start Chrome: {e}')
        return False
    try:
        try:
            d.get('https://enphase.my.salesforce.com/home/home.jsp')
        except Exception:
            pass
        # ── phase 1: wait for real classic page ──
        t0 = time.time()
        last_note = 0
        while time.time() - t0 < 300:
            try:
                url = d.current_url
            except Exception:
                log('Browser closed.')
                return False
            if url.startswith('https://enphase.my.salesforce.com/') \
                    and 'login' not in url and 'verification' not in url:
                break
            if time.time() - last_note > 15:
                last_note = time.time()
                log(f'waiting for sign-in... (current page: {url[:80]})')
            time.sleep(1)
        else:
            log('Timed out waiting for Salesforce sign-in.')
            return False
        time.sleep(2)
        log('Signed in — requesting API token...')
        # ── phase 2: OAuth implicit via PlatformCLI connected app ──
        auth = ('https://enphase.my.salesforce.com/services/oauth2/authorize'
                '?response_type=token&client_id=PlatformCLI'
                '&redirect_uri=' + quote('http://localhost:1717/OauthRedirect')
                + '&scope=api')
        try:
            d.get(auth)
        except Exception:
            pass
        token = None
        t0 = time.time()
        while time.time() - t0 < 120:
            try:
                url = d.current_url
            except Exception:
                log('Browser closed.')
                return False
            if 'access_token=' in url:
                token = re.search(r'access_token=([^&]+)', url).group(1)
                break
            if 'error=' in url:
                log(f'OAuth denied: {url[:160]}')
                return False
            time.sleep(1)
        if not token:
            log('No token returned (approve screen may have timed out).')
            return False
        from urllib.parse import unquote
        token = unquote(token)
        # verify
        import requests
        r = requests.get('https://enphase.my.salesforce.com/services/data/v59.0/query',
                         params={'q': 'SELECT Id FROM User LIMIT 1'},
                         headers={'Authorization': f'Bearer {token}'}, timeout=15)
        if r.status_code != 200:
            log(f'Token captured but API check failed: HTTP {r.status_code}')
            return False
        json.dump({'token': token,
                   'instance': 'https://enphase.my.salesforce.com',
                   'kind': 'oauth',
                   'saved_at': time.strftime('%Y-%m-%d %H:%M:%S')},
                  open(_SF_SESS, 'w'))
        log('Salesforce API session captured and verified.')
        return True
    finally:
        try: d.quit()
        except Exception: pass


def sf_session_valid():
    """Quick check that saved SF session (oauth token or sid) still works."""
    if not os.path.exists(_SF_SESS):
        return False
    try:
        info = json.load(open(_SF_SESS))
        if info.get('token'):
            import requests
            r = requests.get('https://enphase.my.salesforce.com/services/data/v59.0/query',
                             params={'q': 'SELECT Id FROM User LIMIT 1'},
                             headers={'Authorization': f"Bearer {info['token']}"},
                             timeout=15)
            return r.status_code == 200
        return _sid_ok(info.get('sid'))
    except Exception:
        return False


def enlighten_session_valid(test_site='4848028'):
    """Load saved cookies and verify against a site page."""
    if not scraper.load_session():
        return False
    try:
        return scraper.test_session(test_site)
    except Exception:
        return False
