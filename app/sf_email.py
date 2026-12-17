"""sf_email.py — Dummy-site installer email pipeline.

Fetch per site:
  site_id -> address_details   -> {site_address_line1/line2}
          -> access_details     -> PV Installer (company_name)
          -> gateway tasks/data -> earliest itk-tagged initiator (installer_email)
          -> users.js?sSearch_1 -> company page -> support email (company_email, CC)

Salesforce (classic my.salesforce.com sid — API-scoped):
  resolve_site_from_case(case_number) -> Site_Num__c
  send_email(to, cc, subject, body, related_case_id=None) via actions/emailSimple

CLI:
  python sf_email.py fetch <site_id>           # show extracted record
  python sf_email.py render <site_id>          # show rendered email (dry)
  python sf_email.py case <case_number>        # resolve site id from case
  python sf_email.py send <site_id> [--dry]    # fetch + render + send
"""

import os, re, sys, json, time
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scraper
from bs4 import BeautifulSoup

BASE   = 'https://enlighten.enphaseenergy.com'
_SF_SESS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'salesforce_session.json')
ENPHASE_DOMAINS = ('@enphaseenergy.com', '@enphase.com')

# ── Template ────────────────────────────────────────────────
SUBJECT_TMPL = 'Site #{site_id} - Battery Commissioning Action Required'

BODY_TMPL = """Hi {greeting},

Greetings from Enphase Energy.

We are reaching out regarding Site #{site_id} located at:

{site_address}

During a recent review of the system, we found that Enphase R4 batteries have been installed at the site; however, the commissioning process has not been completed, and the batteries have not yet been reported to Enlighten.

We attempted to contact you to confirm whether the battery DC (PCU) connectors have been disconnected.

To help prevent the batteries from discharging and potentially reaching a low-voltage state, we kindly ask that you verify whether the PCU connectors are disconnected. If commissioning is still incomplete and the connectors remain connected, please arrange a site visit as soon as possible to disconnect them.

IMPORTANT NOTE:
Even if the battery DC switch is turned off, the PCUs (microinverters) can still draw power from the battery. For this reason, the PCU DC connectors must be unplugged whenever a battery system remains uncommissioned.

Process to Safely Disconnect DC (PCU) Connectors from Enphase R4 Batteries:
1) Turn off all battery DC switches.
2) Turn off the AC breaker supplying power to the batteries.
3) Open the battery access panels.
4) Check the cell pack voltage:
-If the cell pack voltage is below 75 VDC, please attempt to charge the battery.
-If the cell pack voltage is above 75 VDC, disconnect the DC connectors from both the IQBL and IQBN PCUs.
5) Carefully disconnect the DC connectors from both battery PCUs.
6) Secure and isolate the disconnected connectors.

Your prompt attention to this matter will help ensure the batteries remain in a healthy state until commissioning can be completed.

If commissioning has already been completed, or if you require any assistance, please let us know. You may also contact our Technical Support team at (877) 797-4743.

Thank you for your attention to this matter and for your continued partnership with Enphase. We appreciate your cooperation and look forward to your response.
"""


# ══ Enlighten fetches ════════════════════════════════════════
def _init_scraper():
    scraper.set_log(lambda m: None)
    if not scraper.load_session():
        raise RuntimeError('No Enlighten session. Run: python enlighten_cli.py login')

def fetch_address(site_id):
    r = scraper.sess.get(f'{BASE}/admin/sites/{site_id}/address_details', timeout=20)
    lines = [l.strip() for l in BeautifulSoup(r.text, 'html.parser')
             .get_text(separator='\n').splitlines() if l.strip()]
    for i, l in enumerate(lines):
        if l == 'Location':
            seg, j = [], i + 1
            while j < len(lines) and lines[j] not in ('Lat:', 'Long:', 'TZ:'):
                seg.append(lines[j]); j += 1
            # drop country lines + junk fragments like 'PA 18974, USA'
            seg = [x for x in seg
                   if x and x not in ('United States', 'USA')
                   and not x.endswith(', USA')]
            deduped = list(dict.fromkeys(seg))
            return '\n'.join(deduped)
    return ''

def fetch_site_name(site_id):
    """Site display name (the big heading on the admin site page).
    Differs from owner name on e.g. lease sites."""
    r = scraper.sess.get(f'{BASE}/admin/sites/{site_id}', timeout=20)
    s = BeautifulSoup(r.text, 'html.parser')
    for tag in s.find_all(['h1', 'h2']):
        t = tag.get_text(strip=True)
        if t and t.lower() not in ('systems', 'dashboard', 'admin'):
            return t
    m = re.search(r'<title>(.*?)</title>', r.text, re.S | re.I)
    return m.group(1).strip() if m else ''


def fetch_access_block(site_id):
    """access_details partial -> {installer_name, owner_label, host_label, type}"""
    r = scraper.sess.get(f'{BASE}/admin/sites/{site_id}/access_details', timeout=20)
    txt = BeautifulSoup(r.text, 'html.parser').get_text(separator='\n')
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    out = {'installer_name': '', 'owner_label': '', 'host_label': '', 'type': ''}
    for i, l in enumerate(lines):
        nxt = lines[i+2] if i + 2 < len(lines) else ''
        if l == 'PV Installer':
            out['installer_name'] = lines[i+2] if lines[i+1] == ':' else lines[i+1]
        elif l == 'Owner':
            out['owner_label'] = lines[i+2] if lines[i+1] == ':' else lines[i+1]
        elif l == 'System Host':
            out['host_label'] = lines[i+2] if lines[i+1] == ':' else lines[i+1]
        elif l == 'Type':
            out['type'] = lines[i+2] if lines[i+1] == ':' else lines[i+1]
        elif l.startswith('Type:'):
            v = l.split(':', 1)[1].strip()
            out['type'] = v if v else (lines[i+1] if i+1 < len(lines) else '')
    return out

def fetch_installer_name(site_id):
    return fetch_access_block(site_id)['installer_name']

def fetch_access_users(site_id):
    """Parse /access form -> owner + system host user IDs (selected options)."""
    r = scraper.sess.get(f'{BASE}/admin/sites/{site_id}/access', timeout=20)
    raw = r.text
    out = {'owner_id': None, 'host_id': None}
    for field, key in (('owner_id', 'owner_id'), ('system_host_id', 'host_id')):
        # <select ... name="site[owner_id]" ...><option selected value="5699536">
        m = re.search(
            r'name="site\[' + field + r'\]".*?<option[^>]*selected[^>]*value="(\d+)"',
            raw, re.S)
        if m:
            out[key] = m.group(1)
    return out

def fetch_user_email(user_id):
    """User profile page -> Email field."""
    r = scraper.sess.get(f'{BASE}/admin/users/{user_id}', timeout=20)
    txt = BeautifulSoup(r.text, 'html.parser').get_text(separator='\n')
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    for i, l in enumerate(lines):
        if l == 'Email' and i + 1 < len(lines):
            return lines[i+1]
    return None


def fetch_activator_email(site_id):
    """'Activation entered by' email on /admin/site_activations/{id}.
    Kept for re-enable; NOT used in cc_list (stale-company risk on retrofits)."""
    r = scraper.sess.get(f'{BASE}/admin/site_activations/{site_id}', timeout=20)
    m = re.search(r'Activation entered by\s+(\S+@\S+)', r.text, re.I)
    if not m:
        m = re.search(r'entered by[^<]*?([\w.\-+]+@[\w.\-]+)', r.text, re.I)
    return m.group(1).strip('.,;<>') if m else None


def fetch_installer_email(site_id):
    """Earliest itk-tagged external initiator from gateway tasks."""
    gws = scraper.fetch_gateway_list(site_id)
    active = list(gws[0]) if isinstance(gws, tuple) else [g for g in gws if not g.get('retired')]
    # prefer IQ Combiner 6C gateway
    gw = next((g for g in active if 'IQ Combiner 6C' in (g.get('part_number') or '')
                        or '800-02409' in (g.get('part_number') or '')),
              active[0] if active else None)
    if not gw or not gw.get('envoy_id'):
        return None, None
    r = scraper.sess.get(
        f'{BASE}/admin/sites/{site_id}/envoys/{gw["envoy_id"]}/tasks/data',
        params={'iDisplayStart': 0, 'iDisplayLength': 100, 'sEcho': 1}, timeout=20)
    itk, ext = [], []
    for row in r.json().get('aaData', []):
        if len(row) < 5:
            continue
        by = re.sub(r'<[^>]+>', '', str(row[4])).strip()   # 'Created By' col
        m = re.search(r'([\w.+-]+@[\w-]+\.[\w.]+)\s*\(([^)]*)\)', by)
        if not m or m.group(1).lower().endswith(ENPHASE_DOMAINS):
            continue
        (itk if 'itk' in m.group(2).lower() else ext).append((row[0], m.group(1), m.group(2)))
    pick = itk[-1] if itk else (ext[-1] if ext else None)   # rows newest-first -> last = earliest
    return (pick[1] if pick else None), gw.get('serial')

def fetch_company_email(installer_email):
    """installer email -> users.js -> company -> support email (CC). Returns dict."""
    comp = {'company_name': None, 'company_id': None, 'company_email': None}
    if not installer_email:
        return comp
    r = scraper.sess.get(f'{BASE}/admin/users.js',
        params={'sSearch_1': installer_email, 'iDisplayStart': 0,
                'iDisplayLength': 10, 'sEcho': 1}, timeout=30)
    rows = r.json().get('aaData', [])
    if not rows:
        return comp
    cell = rows[0][2] if len(rows[0]) > 2 else ''
    m = re.search(r'/admin/companies/(\d+)', cell)
    comp['company_name'] = re.sub(r'<[^>]+>', '', cell).strip() or None
    comp['company_id'] = m.group(1) if m else None
    if not comp['company_id']:
        return comp
    comp['company_email'] = _company_support_email(comp['company_id'])
    return comp


def _company_support_email(company_id):
    """company edit page -> support_email / mongo email (never @enphase)."""
    r2 = scraper.sess.get(f'{BASE}/admin/companies/{company_id}/edit', timeout=20)
    s2 = BeautifulSoup(r2.text, 'html.parser')
    for inp in s2.find_all('input'):
        n, v = inp.get('name', ''), (inp.get('value') or '').strip()
        # only genuine company-facing emails; never enphase account manager/sponsor
        if n in ('company[support_email]', 'company_mongo[email]') and v \
                and not v.lower().endswith(ENPHASE_DOMAINS):
            return v
    return None


def fetch_company_by_name(company_name):
    """Fallback: find the installer company by name via companies.js,
    then pull its support email. Only picks a row whose text actually
    matches the name — wrong-company CC is worse than no CC."""
    comp = {'company_name': None, 'company_id': None, 'company_email': None}
    if not company_name:
        return comp
    try:
        r = scraper.sess.get(f'{BASE}/admin/companies.js',
            params={'sSearch_0': company_name, 'iDisplayStart': 0,
                    'iDisplayLength': 10, 'sEcho': 1}, timeout=30)
        rows = r.json().get('aaData', [])
    except Exception:
        return comp
    matches = []
    for row in rows:
        raw = ' '.join(str(c) for c in row)
        m = re.search(r'/admin/companies/(\d+)', raw)
        text = re.sub(r'<[^>]+>', ' ', raw)
        if m and company_name.lower() in text.lower():
            matches.append((m.group(1), 'duplicate' in text.lower()
                            or 'replaced with' in text.lower()))
    if matches:
        cid = next((c for c, dup in matches if not dup), matches[0][0])
        comp['company_id'] = cid
        comp['company_name'] = company_name
        comp['company_email'] = _company_support_email(cid)
    return comp


def resolve_company_by_name(rec):
    """When GW tasks had no installer email, resolve the installer company
    by name so To/CC still gets the company contact."""
    if not rec.get('company_email') and rec.get('installer_name'):
        comp = fetch_company_by_name(rec['installer_name'])
        if comp.get('company_email'):
            rec['company_email'] = comp['company_email']
        if comp.get('company_id'):
            rec['company_id'] = comp['company_id']
    return rec


def installer_to(rec):
    """To: for installer (Dummy) emails — itk installer email, falling
    back to the company support email when GW tasks had no initiator."""
    return rec.get('installer_email') or rec.get('company_email')


def fetch_activator_email(site_id):
    """'Activation entered by <email>' from the activation page — site creator."""
    r = scraper.sess.get(f'{BASE}/admin/site_activations/{site_id}', timeout=20)
    m = re.search(r'Activation entered by\s+([\w.+-]+@[\w-]+\.[\w.]+)', r.text)
    email = m.group(1) if m else None
    if email and email.lower().endswith(ENPHASE_DOMAINS):
        return None
    return email


def fetch_site_record(site_id):
    """Full per-site record for the email pipeline."""
    rec = {'site_id': site_id, 'site_name': '', 'address': '', 'installer_name': '',
           'installer_email': None, 'activator_email': None,
           'company_name': None, 'company_id': None,
           'company_email': None, 'gateway_serial': None,
           'owner_label': '', 'host_label': '', 'site_type': '',
           'owner_email': None, 'host_email': None, 'error': None}
    try:
        rec['site_name'] = fetch_site_name(site_id)
        rec['address'] = fetch_address(site_id)
        acc = fetch_access_block(site_id)
        rec['installer_name'] = acc['installer_name']
        rec['owner_label'] = acc['owner_label']
        rec['host_label'] = acc['host_label']
        rec['site_type'] = acc['type']
        rec['installer_email'], rec['gateway_serial'] = fetch_installer_email(site_id)
        # activator_email intentionally not fetched (stale-company risk on retrofits)
        comp = fetch_company_email(rec['installer_email'])
        rec.update(comp)
        # company_name from access_details PV Installer is the canonical display name
        if not rec['company_name']:
            rec['company_name'] = rec['installer_name']
        # owner / system host emails (homeowner mode)
        ids = fetch_access_users(site_id)
        if ids['owner_id']:
            rec['owner_email'] = fetch_user_email(ids['owner_id'])
        if ids['host_id']:
            rec['host_email'] = fetch_user_email(ids['host_id'])
    except Exception as e:
        rec['error'] = str(e)
    return rec


def homeowner_to(rec):
    """To: for homeowner mode.
    Type 'Residential Lease/PPA' -> System Host; otherwise -> Owner."""
    t = (rec.get('site_type') or '').lower()
    if 'lease' in t or 'ppa' in t:
        return rec.get('host_email') or rec.get('owner_email'), 'system_host'
    return rec.get('owner_email') or rec.get('host_email'), 'owner'


def cc_list(rec, mode='installer'):
    """CC recipients.
    installer mode: company support email only.
    homeowner mode: PV installer chain — itk installer email + company email.
    Never duplicates To:, never @enphase domains.
    (Activator email intentionally excluded — on retrofit sites the original
    site creator may be a different/stale company.)"""
    seen, ccs = set(), []
    to = ((installer_to(rec) or '') if mode == 'installer'
          else (homeowner_to(rec)[0] or '')).lower()
    pool = (rec.get('company_email'),) if mode == 'installer' else \
           (rec.get('installer_email'), rec.get('company_email'))
    for e in pool:
        if e and e.lower() not in seen and e.lower() != to \
                and not e.lower().endswith(ENPHASE_DOMAINS):
            seen.add(e.lower())
            ccs.append(e)
    return ccs


# ══ Salesforce ═══════════════════════════════════════════════
def _sf():
    """Return (session, api_base). Prefers OAuth token (kind='oauth');
    falls back to classic sid cookie."""
    info = json.load(open(_SF_SESS))
    s = requests.Session()
    if info.get('token'):
        s.headers['Authorization'] = f"Bearer {info['token']}"
    else:
        s.headers['Authorization'] = f"Bearer {info['sid']}"
        s.cookies.set('sid', info['sid'], domain='enphase.my.salesforce.com')
    return s, info.get('instance', 'https://enphase.my.salesforce.com') + '/services/data/v59.0'

def sf_query(soql):
    s, api = _sf()
    r = s.get(api + '/query/', params={'q': soql}, timeout=30)
    if r.status_code == 401:
        raise RuntimeError('Salesforce session expired — re-run login')
    r.raise_for_status()
    return r.json().get('records', [])

def resolve_site_from_case(case_number):
    recs = sf_query(
        f"SELECT Id, CaseNumber, Site_Num__c, Subject FROM Case "
        f"WHERE CaseNumber='{case_number}'")
    if not recs:
        return None, None
    c = recs[0]
    sid_val = c.get('Site_Num__c')
    return (str(int(sid_val)) if isinstance(sid_val, (int, float)) else str(sid_val or '')), c['Id']

SF_FROM = 'support@enphaseenergy.com'

_ORG15 = None

def _org15():
    """15-char org Id for the E2C thread token."""
    global _ORG15
    if not _ORG15:
        s, api = _sf()
        inst = api.split('/services')[0]
        r = s.get(inst + '/services/oauth2/userinfo', timeout=15)
        if r.status_code == 200 and r.json().get('organization_id'):
            _ORG15 = r.json()['organization_id'][:15]
        else:
            # session tokens start with the 15-char org id (e.g. 00DA...)
            info = json.load(open(_SF_SESS))
            _ORG15 = (info.get('token') or info.get('sid', ''))[:15]
    return _ORG15


def _ref_encode(id18):
    """Salesforce E2C ref-tag compressed id: for the 15-char id
    g1(5) + g2(5) + g3(5) -> g1 + g2[-2:] + g3.lstrip('0').
    Verified against real EmailMessage tokens in the org."""
    id15 = id18[:15]
    return id15[:5].rstrip('0') + id15[5:10][-2:] + id15[10:].lstrip('0')


def _thread_token(case_id):
    """ref:!org.!case:ref — makes recipient replies thread onto the case."""
    return f'ref:!{_ref_encode(_org15())}.!{_ref_encode(case_id)}:ref'


def log_email_on_case(case_id, to, cc, subject, body):
    """Insert an EmailMessage (Status=3 sent) so the email appears in the
    case's email thread. emailSimple's relatedRecordId/logEmailOnSend do
    NOT create one in this org — this is the reliable way.
    Thread token is appended to body so replies thread onto the case."""
    s, api = _sf()
    rec = {'ParentId': case_id, 'RelatedToId': case_id,
           'Status': '3', 'Incoming': False,
           'FromAddress': SF_FROM, 'FromName': 'Support@enphaseenergy.com',
           'Subject': subject,
           'ToAddress': '; '.join(to if isinstance(to, list) else [to]),
           'TextBody': body.rstrip() + '\n' + _thread_token(case_id),
           'MessageDate': time.strftime('%Y-%m-%dT%H:%M:%S.000+0000',
                                        time.gmtime())}
    if cc:
        rec['CcAddress'] = '; '.join(cc if isinstance(cc, list) else [cc])
    r = s.post(api + '/sobjects/EmailMessage', json=rec, timeout=30)
    if r.status_code == 401:
        raise RuntimeError('Salesforce session expired — re-run login')
    return r.status_code, r.json() if r.text else {}


def send_email(to, cc_list, subject, body, related_case_id=None):
    """Send via emailSimple (From support@ org-wide). If related_case_id is
    given: the ref thread token is appended to the outbound body (replies
    thread onto the case) and an EmailMessage is inserted so the sent mail
    shows in the case's email thread. Returns (code, resp)."""
    s, api = _sf()
    if related_case_id:
        body = body.rstrip() + '\n' + _thread_token(related_case_id)
    inp = {'emailAddresses': ','.join(to if isinstance(to, list) else [to]),
           'emailSubject': subject,
           'emailBody': body,
           'useLineBreaks': True,
           'senderType': 'OrgWideEmailAddress',
           'senderAddress': SF_FROM}
    if cc_list:
        inp['ccRecipientAddressList'] = ','.join(
            cc_list if isinstance(cc_list, list) else [cc_list])
    r = s.post(api + '/actions/standard/emailSimple',
               json={'inputs': [inp]}, timeout=30)
    if r.status_code == 401:
        raise RuntimeError('Salesforce session expired — re-run login')
    resp = r.json() if r.text else {}
    ok = r.status_code == 200 and (not resp or resp[0].get('isSuccess'))
    if ok and related_case_id:
        code2, resp2 = log_email_on_case(related_case_id, to, cc_list,
                                         subject, body)
        if isinstance(resp, list) and resp:
            resp[0]['caseLog'] = {'code': code2, 'resp': resp2}
    return r.status_code, resp


def find_case_for_site(site_id):
    """Newest Dummy Site case for this site. Falls back to newest case if none found."""
    recs = sf_query(
        f"SELECT Id, CaseNumber, Subject, CreatedDate FROM Case "
        f"WHERE Site_Num__c='{site_id}' ORDER BY CreatedDate DESC")
    if not recs:
        return None, None
    # prefer a Dummy Site case
    for r in recs:
        if 'dummy' in (r.get('Subject') or '').lower():
            return r['Id'], r['CaseNumber']
    # fallback: newest case (log a warning)
    print(f'[WARN] No Dummy Site case found for {site_id}, using {recs[0]["CaseNumber"]}')
    return recs[0]['Id'], recs[0]['CaseNumber']


# ══ Dashboard ("Ensemble issue") cases ═══════════════════════
DB_SUBJECT_PREFIX = 'Ensemble issue'
DB_POC_CC = 'zmohammed@enphaseenergy.com'   # Zeeshan — replies routed to him

DB_SUBJECT_TMPL = 'Re: Case {case_number} — {issue_type} | Site {site_id}'
DB_BODY_TMPL = """Hi {greeting},

Greetings from Enphase Energy.

We are following up on case {case_number} ({issue_type}) for site {site_id} located at:

{site_address}

[Your message here]

Thank you,
Enphase Support
"""


def parse_db_issue_type(subject):
    """'Ensemble issue | Enlighten Site ID: 6065571 | iq_meter_collar_issue'
    -> 'iq_meter_collar_issue'"""
    parts = [p.strip() for p in (subject or '').split('|')]
    return parts[2] if len(parts) > 2 else ''


def find_db_case_for_site(site_id):
    """Find open 'Ensemble issue' case(s) for a site.
    Returns {case_id, case_number, issue_type, open_count}.
    Only when open_count == 1 are case_id/number/issue_type filled —
    caller should skip sites with 0 or 2+ open DB cases."""
    recs = sf_query(
        f"SELECT Id, CaseNumber, Subject, Status, IsClosed, CreatedDate FROM Case "
        f"WHERE Site_Num__c='{site_id}' AND Subject LIKE '{DB_SUBJECT_PREFIX}%' "
        f"ORDER BY CreatedDate DESC")
    open_recs = [r for r in recs
                 if not r.get('IsClosed')
                 and (r.get('Status') or '').strip().lower() != 'closed']
    out = {'case_id': None, 'case_number': '', 'issue_type': '',
           'scheduling_link': '', 'open_count': len(open_recs)}
    if len(open_recs) == 1:
        c = open_recs[0]
        out['case_id'] = c['Id']
        out['case_number'] = c.get('CaseNumber') or ''
        out['issue_type'] = parse_db_issue_type(c.get('Subject'))
        out['scheduling_link'] = fetch_scheduling_link(c['Id'])
    return out


def fetch_scheduling_link(case_id):
    """Auto_Scheduling_Link__c on the Case — customer appointment link.
    Value is stored as an <a href> anchor wrapped in Outlook safelinks;
    unwrap to the real URL (plain URL — Outlook auto-hyperlinks it)."""
    try:
        recs = sf_query(
            f"SELECT Auto_Scheduling_Link__c FROM Case WHERE Id='{case_id}'")
        raw = (recs[0].get('Auto_Scheduling_Link__c') or '') if recs else ''
    except Exception:
        return ''
    return _clean_scheduling_link(raw)


def _clean_scheduling_link(raw):
    if not raw:
        return ''
    from urllib.parse import urlparse, parse_qs
    m = re.search(r'href="([^"]+)"', raw)
    url = m.group(1) if m else raw.strip()
    if 'safelinks.protection.outlook.com' in url:
        url = parse_qs(urlparse(url).query).get('url', [url])[0]
    return url


def db_cc_list(rec):
    """CC for DB-case emails: installer + company (homeowner chain) + POC."""
    ccs = cc_list(rec, 'homeowner')
    if DB_POC_CC.lower() not in {c.lower() for c in ccs}:
        ccs.append(DB_POC_CC)
    return ccs


# ══ Universal recipient resolution ════════════════════════════
def _dedup(emails):
    """Dedup case-insensitive, drop empty + @enphase. Keeps order."""
    out, seen = [], set()
    for e in emails:
        e = (e or '').strip()
        # must look like an email — parsed labels like 'Company' are not
        if e and '@' in e and e.lower() not in seen \
                and not e.lower().endswith(ENPHASE_DOMAINS):
            seen.add(e.lower()); out.append(e)
    return out


def resolve_to(rec, to_kind):
    """Universal To resolver.
    to_kind: 'installer'|'homeowner'|'<custom email>'."""
    if to_kind == 'installer':
        return _dedup([installer_to(rec)])
    if to_kind == 'homeowner':
        return _dedup([homeowner_to(rec)[0]])
    return _dedup([to_kind])           # custom free-text email


def resolve_cc(rec, cc_opts, to_emails):
    """Universal CC resolver. cc_opts keys:
    'installer' -> installer_email + company_email chain
    'homeowner' -> owner_email + host_email (both)
    'custom'    -> free-text emails (str or list)
    'extra'     -> always-include addresses (str or list, e.g. POC)
    """
    pool = []
    if cc_opts.get('installer'):
        pool += [rec.get('installer_email'), rec.get('company_email')]
    if cc_opts.get('homeowner'):
        pool += [rec.get('owner_email'), rec.get('host_email')]
    pool += [cc_opts.get('extra'), cc_opts.get('custom')]
    flat = [e for p in pool for e in (p if isinstance(p, list) else [p])]
    to_set = {e.lower() for e in to_emails}
    return [e for e in _dedup(flat) if e.lower() not in to_set]


# ══ Template render ══════════════════════════════════════════
def _clean_label(label):
    """'Mark Albert  (MyEnlighten)' -> 'Mark Albert'."""
    return re.sub(r'\s*\([^)]*\)\s*$', '', label or '').strip()


def render(rec, subject_tmpl=SUBJECT_TMPL, body_tmpl=BODY_TMPL, mode='installer'):
    if mode == 'homeowner':
        _, kind = homeowner_to(rec)
        greeting = _clean_label(rec['host_label' if kind == 'system_host'
                                   else 'owner_label']) or 'Homeowner'
    else:
        greeting = rec.get('company_name') or rec.get('installer_name') or 'there'
    fields = {
        'greeting':      greeting,
        'site_id':       rec.get('site_id', ''),
        'site_name':     rec.get('site_name', ''),
        'company_name':  rec.get('company_name') or rec.get('installer_name') or 'there',
        'installer_name': rec.get('installer_name') or rec.get('company_name') or 'there',
        'site_address':  rec.get('address', ''),
        'case_number':   rec.get('case_number', ''),
        'owner_name':    _clean_label(rec.get('owner_label')) or 'Homeowner',
        'host_name':     _clean_label(rec.get('host_label')) or _clean_label(rec.get('owner_label')) or 'Homeowner',
        'issue_type':    rec.get('issue_type', ''),
        'scheduling_link': rec.get('scheduling_link', ''),
        # Salesforce merge-field syntax resolves too: {!Case.Auto_Scheduling_Link__c}
        '!Case.Auto_Scheduling_Link__c': rec.get('scheduling_link', ''),
    }
    out = {}
    for k, tmpl in (('subject', subject_tmpl), ('body', body_tmpl)):
        txt = tmpl
        for f, v in fields.items():
            txt = txt.replace('{' + f + '}', str(v))
        out[k] = txt
    return out['subject'], out['body']


# ══ CLI ══════════════════════════════════════════════════════
if __name__ == '__main__':
    _init_scraper()
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'fetch'
    arg = sys.argv[2] if len(sys.argv) > 2 else '6471847'

    if cmd == 'case':
        site_id, case_id = resolve_site_from_case(arg)
        print(json.dumps({'case_number': arg, 'site_id': site_id, 'case_id': case_id}))
    elif cmd == 'fetch':
        print(json.dumps(fetch_site_record(arg), indent=1))
    elif cmd in ('render', 'send', 'render-ho', 'send-ho'):
        mode = 'homeowner' if cmd.endswith('-ho') else 'installer'
        rec = fetch_site_record(arg)
        case_id, case_num = find_case_for_site(arg)
        rec['case_number'] = case_num or ''
        ccs = cc_list(rec, mode)
        subj, body = render(rec, mode=mode)
        if mode == 'homeowner':
            to_email, to_kind = homeowner_to(rec)
        else:
            to_email, to_kind = rec['installer_email'], 'installer'
        print('SUBJECT:', subj)
        print(f'TO ({to_kind}):', to_email)
        print('CC:     ', ccs)
        print('TYPE:   ', rec['site_type'], '| owner:', rec['owner_label'],
              '| host:', rec['host_label'])
        print('CASE:   ', case_num, case_id)
        print('---BODY---')
        print(body[:600] + '\n...')
        if cmd.startswith('send') and '--dry' not in sys.argv:
            if not to_email:
                print('ABORT: no recipient email'); sys.exit(1)
            code, resp = send_email(to_email, ccs, subj, body,
                                    related_case_id=case_id)
            print('SEND:', code, json.dumps(resp)[:400])
    else:
        print(__doc__)
