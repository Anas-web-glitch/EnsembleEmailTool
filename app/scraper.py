# ============================================================
# Enphase Enlighten Scraper — MODULE VERSION (for app.py)
# All scraping logic extracted here; no input() at module level.
# Changes from standalone script:
#   - print() → _log() throughout (ANSI codes stripped for WebSocket)
#   - run_deep_dive() returns site_record dict
#   - render_site_card() added — card HTML for one site (used by app.py)
#   - generate_html_report() uses render_site_card() internally
# ============================================================

import os, re, time, json, html as _html, requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup


try:
    from colorama import init, Fore, Style
    init(autoreset=True)
    _HAS_COLORAMA = True
except ImportError:
    _HAS_COLORAMA = False

h = _html.escape

# ── ANSI escape stripper ───────────────────────────────────
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')

def _strip_ansi(text):
    return _ANSI_RE.sub('', str(text))

# ── Log callback (replaceable by app.py) ──────────────────
_log_fn = print

def set_log(fn):
    global _log_fn
    _log_fn = fn

def _log(*args):
    text = " ".join(str(a) for a in args)
    _log_fn(_strip_ansi(text))

# ── CONSTANTS ─────────────────────────────────────────────
_script_dir      = os.path.dirname(os.path.abspath(__file__))
BASE_URL         = "https://enlighten.enphaseenergy.com"
sess             = None
AC_MIN           = 5.0
AC_MAX           = 260.0
BATTERY_NEW_DAYS = 14

HTTP_MAX_RETRIES     = 3
HTTP_RETRY_DELAYS    = [2, 4, 8]
HTTP_RATE_LIMIT_WAIT = 60

BATT_REVISION_MAP = {
    "830-00703": "R1",
    "830-00750": "R2",
    "836-00750": "R2",
    "836-01828": "R3",
    "836-01829": "R3",
    "839-01926": "R3",  # IQ Battery R3 - 5P
    "836-22250": "R4",  # IQ Battery R4
    "836-22350": "R4",  # IQ Battery R4 (alt part number)
}

PCU_SCOLS = (
    "checkbox,serial_num,part_num,phase,id_for_url,sku_id,"
    "inv_assembly_part_num,status,sub_status,signal_strength,"
    "created_at,last_report,inv_procload,inv_paramtbl,lifetime_energy,"
    "device_group_member,reporting_emu,health,health_status,status_since,"
    "energy_produced,ac_voltage,ac_frequency,dc_voltage,dc_current,"
    "temperature,errored_secs,max_errored_cycles,power_w,pcu_setpoint,"
    "energy_Wh,joules_consumed_Wh,power_factor"
)
ENC_SCOLS = (
    "checkbox,serial_num,part_num,phase,id_for_url,status,"
    "created_at,last_report,ens_dmir,ens_procload,sku_id,"
    "inv_assembly_part_num,current_charge,charge_cycles,reporting_emu"
)

# ── COLOUR HELPERS (terminal output only) ─────────────────
def red(t):
    if _HAS_COLORAMA: return Fore.RED    + str(t) + Style.RESET_ALL
    return str(t)

def yellow(t):
    if _HAS_COLORAMA: return Fore.YELLOW + str(t) + Style.RESET_ALL
    return str(t)

def green(t):
    if _HAS_COLORAMA: return Fore.GREEN  + str(t) + Style.RESET_ALL
    return str(t)

def colour_status(s):
    sl = s.lower()
    if any(w in sl for w in ["error","not reporting","unknown"]): return red(s)
    if any(w in sl for w in ["warning","partial","issue"]):       return yellow(s)
    if any(w in sl for w in ["normal","ok","activated","ready"]): return green(s)
    return s

# ── TIMESTAMP / LAG HELPERS ───────────────────────────────
def parse_enphase_ts(ts):
    try:
        return datetime.strptime(re.sub(r'\s*\([A-Z]+\)\s*$','',ts.strip()),
                                 "%Y/%m/%d %H:%M:%S %z")
    except (ValueError, AttributeError):
        return None

def parse_site_local_dt(system_date, local_time):
    try:
        tc = re.sub(r'\s*\([A-Z]+\)\s*$','',local_time.strip())
        return datetime.strptime(f"{system_date} {tc}", "%Y/%m/%d %H:%M:%S %z")
    except (ValueError, AttributeError):
        return None

def hours_behind(ts, ref_dt):
    if not ref_dt: return None
    dt = parse_enphase_ts(ts)
    if not dt: return None
    return round((ref_dt - dt).total_seconds() / 3600, 1)

def lag_flag(ts, ref_dt):
    hb = hours_behind(ts, ref_dt)
    return yellow(f"  ⚠️  {hb:.1f} hrs behind") if hb is not None and hb > 6 else ""

def battery_age_days(created_str, system_date_str):
    if not system_date_str or not system_date_str.strip():
        _log(yellow("  ⚠️  battery_age_days: system_date is empty — age check skipped"))
        return None
    try:
        sys_dt = datetime.strptime(system_date_str.strip(), "%Y/%m/%d").date()
        clean  = re.sub(r'\s*\([A-Z]+\)\s*$','',created_str.strip())
        return (sys_dt - datetime.strptime(clean[:10], "%Y/%m/%d").date()).days
    except ValueError as e:
        _log(yellow(f"  ⚠️  battery_age_days: could not parse dates — {e}"))
        return None

def is_retired(status):
    return "retired" in str(status).lower()

# ── SESSION BUILDER ───────────────────────────────────────
def build_session(driver):
    global sess
    cookies = {c["name"]: c["value"] for c in driver.get_cookies()}
    csrf    = driver.execute_script(
        "var m=document.querySelector('meta[name=\"csrf-token\"]');"
        "return m?m.content:'';"
    )
    sess = requests.Session()
    sess.cookies.update(cookies)
    sess.headers.update({
        "accept":           "text/html,application/xhtml+xml,*/*;q=0.9",
        "x-requested-with": "XMLHttpRequest",
        "x-csrf-token":     csrf,
        "user-agent":       "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    })

# ── SESSION PERSISTENCE (file-based for CLI reuse) ────────
_SESSION_FILE = os.path.join(_script_dir, "enphase_session.json")

def save_session():
    """Save current session cookies to disk for reuse across CLI invocations."""
    if sess is None:
        return
    try:
        data = {
            "cookies": dict(sess.cookies),
            "csrf":    sess.headers.get("x-csrf-token", ""),
            "saved_at": datetime.now().isoformat(),
        }
        with open(_SESSION_FILE, "w") as f:
            json.dump(data, f)
    except Exception as e:
        _log(f"  Warning: Could not save session: {e}")

def load_session():
    """Load cookies from disk and rebuild session. Returns True if file exists."""
    global sess
    if not os.path.exists(_SESSION_FILE):
        return False
    try:
        with open(_SESSION_FILE) as f:
            data = json.load(f)
        sess = requests.Session()
        sess.cookies.update(data.get("cookies", {}))
        sess.headers.update({
            "accept":           "text/html,application/xhtml+xml,*/*;q=0.9",
            "x-requested-with": "XMLHttpRequest",
            "x-csrf-token":     data.get("csrf", ""),
            "user-agent":       "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        })
        return True
    except Exception as e:
        _log(f"  Warning: Could not load session file: {e}")
        return False

def test_session(site_id):
    """
    Make a lightweight request to verify the loaded session is still valid.
    Returns True if Enphase responds with a real page (not a login redirect).
    """
    if sess is None:
        return False
    try:
        r = sess.get(f"{BASE_URL}/admin/sites/{site_id}", timeout=15)
        if r.status_code == 200 and "/login" not in r.url and 'action="/login"' not in r.text[:2000]:
            # Session valid — also grab a fresh CSRF token while we're here
            soup = BeautifulSoup(r.text, "html.parser")
            m    = soup.find("meta", attrs={"name": "csrf-token"})
            if m and m.get("content"):
                sess.headers["x-csrf-token"] = m["content"]
            return True
        return False
    except Exception:
        return False

def refresh_csrf(site_id):
    try:
        r    = sess.get(f"{BASE_URL}/admin/sites/{site_id}", timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")
        m    = soup.find("meta", attrs={"name": "csrf-token"})
        if m and m.get("content"):
            sess.headers["x-csrf-token"] = m["content"]
    except requests.RequestException as e:
        _log(yellow(f"  ⚠️  refresh_csrf failed: {e}"))

# ── HTTP RELIABILITY WRAPPER ──────────────────────────────
def _http_get(url, **kwargs):
    last_exc  = None
    last_resp = None
    for attempt in range(1, HTTP_MAX_RETRIES + 1):
        try:
            r = sess.get(url, **kwargs)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", HTTP_RATE_LIMIT_WAIT))
                _log(yellow(f"  ⚠️  Rate limited (429) — waiting {wait}s (attempt {attempt}/{HTTP_MAX_RETRIES})"))
                time.sleep(wait)
                last_resp = r
                continue
            if r.status_code >= 500:
                _log(yellow(f"  ⚠️  HTTP {r.status_code} attempt {attempt}/{HTTP_MAX_RETRIES} — retrying in {HTTP_RETRY_DELAYS[attempt-1]}s"))
                time.sleep(HTTP_RETRY_DELAYS[attempt - 1])
                last_resp = r
                continue
            return r
        except (requests.Timeout, requests.ConnectionError) as e:
            last_exc = e
            if attempt < HTTP_MAX_RETRIES:
                _log(yellow(f"  ⚠️  {type(e).__name__} attempt {attempt}/{HTTP_MAX_RETRIES} — retrying in {HTTP_RETRY_DELAYS[attempt-1]}s"))
                time.sleep(HTTP_RETRY_DELAYS[attempt - 1])
        except requests.RequestException:
            raise
    if last_exc:
        raise last_exc
    return last_resp

# ── HTTP FETCH HELPERS ────────────────────────────────────
def fetch_soup(url, referer=None):
    headers = {"referer": referer} if referer else {}
    try:
        r = _http_get(url, headers=headers, timeout=20)
        if r.status_code == 200:
            if "/login" in r.url or 'action="/login"' in r.text[:2000]:
                _log(red("  ❌ SESSION EXPIRED — Enphase redirected to login page."))
                return None
            return BeautifulSoup(r.text, "html.parser")
        _log(yellow(f"    ⚠️  HTTP {r.status_code} — {url}"))
    except requests.RequestException as e:
        _log(red(f"    ❌ fetch failed: {e}"))
    return None

def soup_label(soup, *labels, log_miss=False):
    for label in labels:
        for tag in soup.find_all(["label","td","th"]):
            if label.lower() in tag.get_text().lower():
                nxt = tag.find_next_sibling()
                if nxt:
                    t = nxt.get_text(strip=True)
                    if t and t.strip().lower() != label.strip().lower(): return t
                p = tag.parent
                if p:
                    full = p.get_text(separator=" ", strip=True)
                    val  = re.sub(re.escape(tag.get_text(strip=True)),"",
                                  full, flags=re.I).strip(": ").strip()
                    if val and len(val) < 300 and "\n" not in val: return val
                nxt_td = tag.find_next("td")
                if nxt_td:
                    t = nxt_td.get_text(strip=True)
                    if t and t.strip().lower() != label.strip().lower(): return t
    if log_miss:
        _log(yellow(f"    ⚠️  soup_label: could not find field {labels!r}"))
    return ""

# ── ADMIN PAGE ────────────────────────────────────────────
def fetch_admin_page(site_id):
    soup = fetch_soup(f"{BASE_URL}/admin/sites/{site_id}")
    if not soup: return {}

    def lv(*labels, log_miss=False): return soup_label(soup, *labels, log_miss=log_miss)

    status = ""
    img = soup.find("img", class_=re.compile("status_icon"))
    if img: status = img.get("title","").strip()

    return {
        "system_date":     lv("System Date",               log_miss=True),
        "local_time":      lv("Local Time",                log_miss=True),
        "site_status":     status or lv("Status",          log_miss=True),
        "site_stage":      lv("Stage"),
        "iq_battery_mode": lv("System Profile", "IQ Battery Mode", "Battery Mode"),
        "aggregate_soc":   lv("Aggregate IQ Battery SoC", "Aggregate SoC"),
        "reserved_soc":    lv("Reserved SoC Setpoint", "Reserved SoC"),
    }

# ── GATEWAY FETCHERS ──────────────────────────────────────
def fetch_gateway_list(site_id):
    """Fetch the devices page and return gateways parsed from the soup."""
    soup = fetch_soup(f"{BASE_URL}/admin/sites/{site_id}/devices")
    if not soup: return [], []

    # ── Gateways ──────────────────────────────────────────
    gw_h2 = None
    for h2 in soup.find_all("h2"):
        if h2.get_text(strip=True).lower() == "gateway":
            gw_h2 = h2; break

    table = gw_h2.find_next("table") if gw_h2 else None
    if not table:
        _log(yellow("  ⚠️  Gateway h2/table not found on devices page"))

    gateways  = []
    seen_envs = set()

    if table:
        for row in table.find_all("tr")[1:]:
            cells = row.find_all("td")
            if len(cells) < 2: continue

            serial_cell = cells[0]
            envoy_id    = ""
            a = serial_cell.find("a", href=re.compile(r"/envoys/\d+"))
            if a:
                m = re.search(r'/envoys/(\d+)', a["href"])
                if m: envoy_id = m.group(1)

            serial_text = serial_cell.get_text(separator=" ", strip=True)
            serial      = serial_text.split()[0] if serial_text else ""

            if not serial or envoy_id in seen_envs: continue
            seen_envs.add(envoy_id or serial)

            status = cells[2].get_text(strip=True) if len(cells) > 2 else ""

            gateways.append({
                "serial":         serial,
                "part_number":    cells[1].get_text(strip=True) if len(cells) > 1 else "",
                "status":         status,
                "last_report":    cells[3].get_text(strip=True) if len(cells) > 3 else "",
                "created":        cells[4].get_text(strip=True) if len(cells) > 4 else "",
                "envoy_id":       envoy_id,
                "sw_version":     "",
                "data_caught_up": "",
                "usb_count":      0,
                "retired":        is_retired(status),
            })

    return gateways

def fetch_gateway_detail(site_id, envoy_id):
    referer = f"{BASE_URL}/admin/sites/{site_id}/envoys/{envoy_id}"
    base    = f"{BASE_URL}/admin/sites/{site_id}/envoys/{envoy_id}"
    result  = {"sw_version":"","last_report":"","data_caught_up":"","created":"","usb_count":0}

    soup_sm = fetch_soup(f"{base}/summary", referer=referer)
    if soup_sm:
        emu = soup_sm.find("div", class_="emu") or soup_sm
        def _lbl(*labels):
            for label in labels:
                for tag in emu.find_all("label"):
                    if label.lower() in tag.get_text().lower():
                        sp = tag.find_next_sibling()
                        if sp:
                            t = sp.get_text(strip=True)
                            if t: return t
            return ""
        result["created"]        = _lbl("Created")
        result["last_report"]    = _lbl("Last Report")
        result["data_caught_up"] = _lbl("Data caught up to","Data caught up")
        result["sw_version"]     = _lbl("SW Version")
        for field, val in [("last_report", result["last_report"]),
                           ("sw_version",  result["sw_version"]),
                           ("data_caught_up", result["data_caught_up"])]:
            if not val:
                _log(yellow(f"    ⚠️  gateway detail: could not find '{field}' on summary page"))

    soup_ec = fetch_soup(f"{base}/envoy_config", referer=referer)
    if soup_ec:
        usb_count = 0
        for label in soup_ec.find_all("label"):
            txt = label.get_text(strip=True)
            if re.match(r"USB Slot \d+", txt):
                span = label.find_next_sibling("span")
                if span and span.get_text(strip=True):
                    usb_count += 1
        result["usb_count"] = usb_count

    return result

# ── STANDING ALARMS ───────────────────────────────────────
def fetch_standing_alarms(site_id, device_id, device_type="envoys"):
    url = f"{BASE_URL}/admin/sites/{site_id}/{device_type}/{device_id}/standing_alarms"
    p   = {
        "sEcho":"1","iColumns":"4",
        "sColumns":"model,model,model,model",
        "iDisplayStart":"0","iDisplayLength":"10",
        "mDataProp_0":"0","mDataProp_1":"1","mDataProp_2":"2","mDataProp_3":"3",
        "sSearch":"","bRegex":"false",
        "sSearch_0":"","bRegex_0":"false","bSearchable_0":"true",
        "sSearch_1":"","bRegex_1":"false","bSearchable_1":"true",
        "sSearch_2":"","bRegex_2":"false","bSearchable_2":"true",
        "sSearch_3":"","bRegex_3":"false","bSearchable_3":"true",
        "iSortCol_0":"0","sSortDir_0":"asc","iSortingCols":"1",
        "bSortable_0":"false","bSortable_1":"false",
        "bSortable_2":"false","bSortable_3":"false",
        "in_mobile_view":"false",
        "visible_columns":"model,model,model,model",
        "eDeviceID": device_id,
    }
    try:
        r = _http_get(url, params=p,
                     headers={
                         "accept":           "application/json, text/javascript, */*; q=0.01",
                         "x-requested-with": "XMLHttpRequest",
                         "referer":          f"{BASE_URL}/admin/sites/{site_id}",
                     },
                     timeout=15)
        if r.status_code != 200 or r.text.strip().startswith("<!"):
            return []
        rows = r.json().get("aaData", [])
    except Exception:
        return []

    alarms = []
    for row in rows:
        if len(row) < 3: continue
        img        = BeautifulSoup(str(row[0]), "html.parser").find("img")
        impact     = img.get("title","") if img else ""
        device     = BeautifulSoup(str(row[1]), "html.parser").get_text(strip=True)
        event_type = BeautifulSoup(str(row[2]), "html.parser").get_text(strip=True)
        started    = str(row[3]).strip() if len(row) > 3 else ""
        if event_type:
            alarms.append({"impact":impact,"device":device,
                           "event_type":event_type,"started":started})
    return alarms

# ── BATTERY VENDOR DATA ───────────────────────────────────
def _find_vendor_url(row):
    for val in row:
        s = str(val) if val is not None else ""
        if "vendor_data" in s and "href" in s.lower():
            a = BeautifulSoup(s, "html.parser").find("a", href=True)
            if a:
                href = a["href"]
                return BASE_URL + href if href.startswith("/") else href
    return None

def _detect_format(vurl):
    return "5P" if vurl and "battery_script=r4" in vurl.lower() else "3T"

def _parse_vendor_popup(text, fmt):
    result = {
        "soc":"—",
        "cell_pack":"—", "after_fuse":"—",
        "after_charge_fet":"—", "after_discharge_fet":"—",
        "bmu_state":"—", "error_code":"—",
        "pack_voltage":"—", "dc_switch_status":"—",
        "bmuf_error_code":"—", "bmul_error_code":"—",
        "vendor_flagged": False,
    }

    m = re.search(r"\bSo[CH]:\s*([\d.]+)\s*%", text, re.I)
    if m: result["soc"] = m.group(1)

    if fmt == "5P":
        m = re.search(r"Pack Voltage:\s*([\d.]+)\s*V", text, re.I)
        if m: result["pack_voltage"] = m.group(1).strip()
        m = re.search(r"DC Switch Status:\s*(\d+)", text, re.I)
        if m: result["dc_switch_status"] = m.group(1).strip()
        m = re.search(r"BMUF Error Code:\s*(\d+)", text, re.I)
        if m: result["bmuf_error_code"] = m.group(1).strip()
        m = re.search(r"BMUL Error Code:\s*(\d+)", text, re.I)
        if m: result["bmul_error_code"] = m.group(1).strip()

        pv   = result["pack_voltage"]
        dc   = result["dc_switch_status"]
        bmuf = result.get("bmuf_error_code", "—")
        bmul = result.get("bmul_error_code", "—")
        result["vendor_flagged"] = (
            (pv != "—" and pv in ("0.0", "0")) or
            dc not in ("—", "1") or
            bmuf not in ("—", "0") or
            bmul not in ("—", "0")
        )
    else:
        for key, pattern in [
            ("cell_pack",           r"Cell Pack:\s*([\d.]+)\s*V"),
            ("after_fuse",          r"After Fuse:\s*([\d.]+)\s*V"),
            ("after_charge_fet",    r"After Charge FET:\s*([\d.]+)\s*V"),
            ("after_discharge_fet", r"After Discharge FET:\s*([\d.]+)\s*V"),
        ]:
            m = re.search(pattern, text, re.I)
            if m: result[key] = m.group(1).strip()

        m = re.search(r"State,Error Code:\s*[\n\r]*\s*(\d+)[,\s]+(\w+)", text, re.I)
        if m:
            result["bmu_state"]  = m.group(1).strip()
            result["error_code"] = m.group(2).strip()

        no_data = all(result[k] == "—" for k in
                      ("cell_pack","after_fuse","after_charge_fet","after_discharge_fet",
                       "bmu_state","error_code"))
        if no_data:
            result["vendor_flagged"] = False
        else:
            bmu_ok  = result["bmu_state"]  in ("1","—")
            err_ok  = result["error_code"] in ("0001","—")
            pack_ok = result["cell_pack"]  not in ("0.0","0")
            result["vendor_flagged"] = not (bmu_ok and err_ok and pack_ok)

    return result

def fetch_battery_vendor_data(site_id, device_id):
    result = {
        "soc":"—", "cell_pack":"—", "after_fuse":"—",
        "after_charge_fet":"—", "after_discharge_fet":"—",
        "bmu_state":"—", "error_code":"—",
        "pack_voltage":"—", "dc_switch_status":"—",
        "bmuf_error_code":"—", "bmul_error_code":"—",
        "vendor_flagged": False,
    }

    url     = f"{BASE_URL}/admin/sites/{site_id}/devices/{device_id}/intervals.js"
    referer = {"referer": f"{BASE_URL}/admin/sites/{site_id}/devices/{device_id}"}
    n       = 25

    def _base_params(sort_dir):
        p = {
            "sEcho":"1","iColumns":str(n),"iDisplayStart":"0","iDisplayLength":"1",
            "iSortCol_0":"1","sSortDir_0":sort_dir,"iSortingCols":"1",
            "bRegex":"false","sSearch":"","in_mobile_view":"false",
            "visible_columns":"end_date,state_of_charge,parsed_vendor_data",
        }
        for i in range(n):
            p[f"mDataProp_{i}"]   = str(i)
            p[f"sSearch_{i}"]     = ""
            p[f"bRegex_{i}"]      = "false"
            p[f"bSearchable_{i}"] = "true"
            p[f"bSortable_{i}"]   = "false" if i==0 else "true"
        return p

    def _vendor_date(row):
        """Extract and parse the date= value from a row's vendor URL."""
        vu = _find_vendor_url(row)
        if not vu: return None
        m = re.search(r'date=([^&]+)', vu)
        if not m: return None
        ds = m.group(1).replace('%2F','/').replace('%3A',':').replace('+',' ')
        for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try: return datetime.strptime(ds[:19], fmt)
            except ValueError: pass
        return None

    try:
        # Fetch 1 row descending and 1 row ascending — both tiny requests.
        # Compare vendor URL dates and keep whichever is more recent.
        # Completely independent of Enphase's current sort state.
        r_desc = _http_get(url, params=_base_params("desc"), headers=referer, timeout=20)
        r_asc  = _http_get(url, params=_base_params("asc"),  headers=referer, timeout=20)

        if r_desc.text.strip().startswith("<!"):
            _log(yellow(f"    ⚠️  intervals.js returned HTML — invalid device_id?"))
            return result

        rows_desc = r_desc.json().get("aaData", [])
        rows_asc  = r_asc.json().get("aaData",  [])

        if not rows_desc and not rows_asc:
            return result

        row_desc = rows_desc[0] if rows_desc else None
        row_asc  = rows_asc[0]  if rows_asc  else None
        dt_desc  = _vendor_date(row_desc) if row_desc else None
        dt_asc   = _vendor_date(row_asc)  if row_asc  else None

        # Pick whichever row has the more recent vendor date
        if dt_desc and dt_asc:
            row = row_desc if dt_desc >= dt_asc else row_asc
        elif dt_desc:
            row = row_desc
        elif dt_asc:
            row = row_asc
        else:
            row = row_desc or row_asc  # fallback: no dates parseable

    except Exception as e:
        _log(yellow(f"    ⚠️  intervals.js error: {e}"))
        return result

    try:
        raw_soc = row[6] if len(row) > 6 and row[6] is not None else None
        if raw_soc is not None:
            result["soc"] = str(int(float(str(raw_soc))))
    except (ValueError, TypeError) as e:
        _log(yellow(f"    ⚠️  SoC parse failed for value {row[6]!r}: {e}"))

    vurl = _find_vendor_url(row)
    if not vurl:
        return result

    fmt = _detect_format(vurl)

    try:
        vr = _http_get(vurl, timeout=15,
                      headers={"referer":f"{BASE_URL}/admin/sites/{site_id}/devices/{device_id}"})
        if vr.status_code != 200: return result
        text = BeautifulSoup(vr.text, "html.parser").get_text(separator="\n", strip=True)
    except Exception as e:
        _log(yellow(f"    ⚠️  vendor_data fetch error: {e}"))
        return result

    parsed = _parse_vendor_popup(text, fmt)
    result.update(parsed)
    result["vendor_format"] = fmt   # persist so renderer picks correct template
    return result

# ── API HELPERS ───────────────────────────────────────────
def _dt_params(site_id, scols, n_cols, sort_col):
    p = {
        "site":site_id,"sEcho":"1","iColumns":str(n_cols),
        "sColumns":scols,"iDisplayStart":"0","iDisplayLength":"1000",
        "sSearch":"","bRegex":"false",
        "iSortCol_0":str(sort_col),"sSortDir_0":"asc",
        "iSortingCols":"1","in_mobile_view":"false",
    }
    for n in range(n_cols):
        p[f"mDataProp_{n}"]   = str(n)
        p[f"sSearch_{n}"]     = ""
        p[f"bRegex_{n}"]      = "false"
        p[f"bSearchable_{n}"] = "true"
        p[f"bSortable_{n}"]   = "false" if n==0 else "true"
    return p

def _check_col_count(rows, expected, label, name_map=None, sanity_checks=None):
    """
    Layer 2 alerting: reports column count changes AND optionally validates
    named field values so breakage surfaces immediately with actionable detail.

    name_map      : list of column name strings matching the declared sColumns order
    sanity_checks : list of (col_name, validator_fn, description) tuples
                    validator_fn(value) -> True means value looks correct
    """
    if not rows: return
    actual = len(rows[0])
    offset = actual - expected          # 0 now; was 2 before Enphase's change
    if offset != 0:
        _log(yellow(
            f"    ⚠️  [{label}] column count changed — "
            f"declared {expected} cols, server returned {actual} (offset={offset:+d}). "
            f"Auto-offset applied; verify named fields below are still correct."
        ))
    # Named-field sanity checks (Layer 2)
    if name_map and sanity_checks and rows:
        row = rows[0]
        for col_name, validator, description in sanity_checks:
            try:
                idx = name_map.index(col_name)
                actual_idx = idx if idx < 3 else idx + offset
                val = row[actual_idx] if len(row) > actual_idx else None
                if not validator(val):
                    _log(yellow(
                        f"    ⚠️  [{label}] field '{col_name}' (row[{actual_idx}]) "
                        f"failed sanity check '{description}' — got {val!r}. "
                        f"Column layout may have changed."
                    ))
            except (ValueError, IndexError):
                _log(yellow(f"    ⚠️  [{label}] field '{col_name}' not found in name_map."))

def _clean_serial(cell_html):
    soup = BeautifulSoup(str(cell_html), "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    return re.split(r'Data\s*\|', text)[0].strip()

def _parse_ac(val):
    try:
        v = float(val)
        return v if v >= 0 else None
    except (ValueError, TypeError):
        return None

def _extract_device_id(cell_html):
    soup = BeautifulSoup(str(cell_html), "html.parser")
    for a in soup.find_all("a", href=True):
        m = re.search(r'/devices/(\d+)', a["href"])
        if m:
            return m.group(1)
    return ""

def _part_num_to_revision(raw_pn):
    if not raw_pn or not isinstance(raw_pn, str):
        return "Unknown"
    prefix = raw_pn.strip()[:9]
    return BATT_REVISION_MAP.get(prefix, "Unknown")

def fetch_encharge_data(site_id):
    url    = f"{BASE_URL}/admin/sites/{site_id}/devices/encharge_datatable.js"
    params = _dt_params(site_id, ENC_SCOLS, 15, sort_col=5)
    params["visible_columns"] = "serial_num,part_num,status,created_at,last_report,id_for_url"
    try:
        resp = _http_get(url, params=params,
                        headers={"referer":f"{BASE_URL}/admin/sites/{site_id}/devices"},
                        timeout=20)
        rows = resp.json().get("aaData",[])
        result = []
        for row in rows:
            ncols = len(row)
            if ncols >= 17:
                _id_col, _st_col, _cr_col, _lr_col = 6, 7, 8, 9
            else:
                _id_col, _st_col, _cr_col, _lr_col = 4, 5, 6, 7

            device_id = _extract_device_id(row[1] if len(row)>1 else "")
            if not device_id:
                raw_id = str(row[_id_col]) if len(row)>_id_col and row[_id_col] else ""
                device_id = raw_id if raw_id.isdigit() else ""

            _pn  = str(row[2]).strip() if len(row)>2 and row[2] else ""
            _rev = _part_num_to_revision(_pn)
            result.append({
                "serial":        _clean_serial(row[1] if len(row)>1 else ""),
                "part_num":      _pn,
                "batt_revision": _rev,
                "device_id":     device_id,
                "status":        str(row[_st_col]) if len(row)>_st_col and row[_st_col] else "",
                "created":       str(row[_cr_col]) if len(row)>_cr_col and row[_cr_col] else "",
                "last_report":   str(row[_lr_col]) if len(row)>_lr_col and row[_lr_col] else "",
                "sub_units":     [],
                "vendor":        {},
            })
        return result
    except Exception as e:
        _log(red(f"    ❌ encharge API: {e}")); return []

# ── IQ SYSTEM CONTROLLER ─────────────────────────────────
ENP_SCOLS = (
    "checkbox,serial_num,part_num,id_for_url,status,"
    "created_at,last_report,ens_dmir,ens_procload,sku_id,"
    "inv_assembly_part_num,reporting_emu"
)
ENP_INTERVAL_SCOLS = (
    "channel_id,end_date,created_at_date,stat_duration,"
    "grid_ac_volatage_l1_volt,grid_ac_volatage_l2_volt,"
    "grid_ac_freq_hertz,ats_temperature,e3_temperature,"
    "mgrid_ac_volatage_l1_volt,mgrid_ac_volatage_l2_volt,"
    "mgrid_ac_freq_hertz,mgrid_ac_imb,gen_ac_volatage_l1_l2_volt,"
    "gen_ac_volatage_l1_volt,gen_ac_volatage_l2_volt,gen_ac_freq_hertz,"
    "gen_relay_close_ct,gen_relay_open_ct,enp_grid_relay_st,"
    "is_sync_possible,enpower_error_flags,enpower_warning_flags,"
    "enpower_current_state,enpower_relay_state,regulatory_flags,"
    "ep_rssi_24_ghz,ep_rssi_sub_ghz,offgrid_reason_flags,gen_ac_thd,"
    "nft_l1,nft_n,gid_l1,gid_l2,ec1_l1,ec1_l2,ec2_l1,ec2_l2,"
    "mid_stuck,ec1_stuck,ec2_stuck,gid_stuck,nft_stuck,i2c_init,"
    "adc_init,nft_temp,ats_temp,e3_temp,crc_mismatch,v_imbalance,"
    "regulatory,reconnecting,AI,pv_ac_volatage_l1_l2_volt,pv_ac_frequency_hertz"
)
_ENP_N_COLS = 12
_ENP_INT_N  = 55

def fetch_enpower_list(site_id):
    url    = f"{BASE_URL}/admin/sites/{site_id}/devices/enpower_datatable.js"
    params = _dt_params(site_id, ENP_SCOLS, _ENP_N_COLS, sort_col=4)
    params["visible_columns"] = "serial_num,part_num,id_for_url,status,created_at,last_report,ens_dmir,ens_procload"
    try:
        resp = _http_get(url, params=params,
                        headers={"referer": f"{BASE_URL}/admin/sites/{site_id}/devices"},
                        timeout=20)
        rows = resp.json().get("aaData", [])
        result = []
        for row in rows:
            serial        = _clean_serial(row[1] if len(row) > 1 else "")
            did_from_link = _extract_device_id(row[1] if len(row) > 1 else "")
            if did_from_link:
                device_id = did_from_link
            else:
                raw = str(row[3]).strip() if len(row) > 3 and row[3] else ""
                device_id = raw if raw.isdigit() else ""
            result.append({
                "serial":          serial,
                "part_num":        str(row[2]).strip() if len(row) > 2 and row[2] else "",
                "device_id":       device_id,
                "status":          str(row[4]) if len(row) > 4 and row[4] else "",
                "created":         str(row[5]) if len(row) > 5 and row[5] else "",
                "last_report":     str(row[6]) if len(row) > 6 and row[6] else "",
                "intervals":       {},
                "standing_alarms": [],
            })
        return result
    except Exception as e:
        _log(red(f"    ❌ enpower_datatable API: {e}")); return []

def fetch_enpower_intervals(site_id, device_id):
    result = {"grid_l1":"—","grid_l2":"—","error_flags":"—","warning_flags":"—"}
    n   = _ENP_INT_N
    url = f"{BASE_URL}/admin/sites/{site_id}/devices/{device_id}/intervals.js"

    def _base_params(sort_dir):
        p = {
            "sEcho":"1","iColumns":str(n),
            "sColumns":ENP_INTERVAL_SCOLS,
            "iDisplayStart":"0","iDisplayLength":"1",
            "sSearch":"","bRegex":"false",
            "iSortCol_0":"1","sSortDir_0":sort_dir,
            "iSortingCols":"1","in_mobile_view":"false",
            "visible_columns":"channel_id,end_date,stat_duration,grid_ac_volatage_l1_volt,grid_ac_volatage_l2_volt,enpower_error_flags,enpower_warning_flags",
        }
        for i in range(n):
            p[f"mDataProp_{i}"]   = str(i)
            p[f"sSearch_{i}"]     = ""
            p[f"bRegex_{i}"]      = "false"
            p[f"bSearchable_{i}"] = "true"
            p[f"bSortable_{i}"]   = "false" if i == 0 else "true"
        return p

    def _parse_end_date(row):
        """Parse end_date string from col 1 for comparison."""
        raw = row[1] if len(row) > 1 else None
        if not raw: return None
        s = str(raw).strip()
        for fmt in ("%Y/%m/%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                return datetime.strptime(re.sub(r'\s*\([A-Z]+\)\s*$','',s)[:19], fmt[:len(fmt)])
            except (ValueError, AttributeError):
                pass
        # fallback: lexicographic comparison still works for ISO-like strings
        return s

    try:
        referer = {"referer": f"{BASE_URL}/admin/sites/{site_id}/devices/{device_id}"}
        r_desc = _http_get(url, params=_base_params("desc"), headers=referer, timeout=20)
        r_asc  = _http_get(url, params=_base_params("asc"),  headers=referer, timeout=20)

        if r_desc.text.strip().startswith("<!"):
            _log(yellow(f"    ⚠️  enpower intervals.js returned HTML"))
            return result

        rows_desc = r_desc.json().get("aaData", [])
        rows_asc  = r_asc.json().get("aaData",  [])

        if not rows_desc and not rows_asc:
            return result

        row_desc = rows_desc[0] if rows_desc else None
        row_asc  = rows_asc[0]  if rows_asc  else None
        dt_desc  = _parse_end_date(row_desc) if row_desc else None
        dt_asc   = _parse_end_date(row_asc)  if row_asc  else None

        # Pick whichever row has the more recent end_date
        if dt_desc and dt_asc:
            row = row_desc if dt_desc >= dt_asc else row_asc
        elif dt_desc:
            row = row_desc
        elif dt_asc:
            row = row_asc
        else:
            row = row_desc or row_asc

        def _safe(idx):
            v = row[idx] if len(row) > idx else None
            if v is None: return "—"
            s = str(v).strip()
            return s if s not in ("","None") else "—"

        result["grid_l1"]       = _safe(4)
        result["grid_l2"]       = _safe(5)
        result["error_flags"]   = _safe(21)
        result["warning_flags"] = _safe(22)

    except Exception as e:
        _log(yellow(f"    ⚠️  enpower intervals error: {e}"))
    return result



def fetch_battery_subunits(site_id, battery_device_id):
    url    = f"{BASE_URL}/admin/sites/{site_id}/devices/pcu_datatable.js"
    params = _dt_params(site_id, PCU_SCOLS, 33, sort_col=8)
    params["device_id"]       = battery_device_id
    params["is_encharge"]     = "true"
    params["eDeviceID"]       = battery_device_id
    params["visible_columns"] = "serial_num,part_num,status,created_at,last_report,ac_voltage,temperature"
    try:
        resp = _http_get(url, params=params,
                        headers={"referer":f"{BASE_URL}/admin/sites/{site_id}/devices/{battery_device_id}"},
                        timeout=20)
        rows = resp.json().get("aaData",[])

        # ── Layer 1: auto-detect column offset ───────────────
        # Enphase previously inserted 2 hidden columns at positions 3-4,
        # making all data columns from index 3 onwards sit +2 higher than
        # their PCU_SCOLS position. They removed those in Apr 2026.
        # _col() computes the correct row index regardless of how many
        # hidden columns Enphase adds or removes in future deployments.
        _pcu_names = [s.strip() for s in PCU_SCOLS.split(',')]
        _offset    = len(rows[0]) - len(_pcu_names) if rows else 0

        def _col(name):
            """Return actual row index for a named PCU_SCOLS column."""
            i = _pcu_names.index(name)
            return i if i < 3 else i + _offset

        # Layer 2 sanity checks passed into _check_col_count
        _pcu_sanity = [
            ("status",     lambda v: isinstance(v, str) and len(v) > 0,           "non-empty string"),
            ("ac_voltage", lambda v: v is None or isinstance(v, (int, float)),     "numeric or null"),
            ("created_at", lambda v: v is None or (isinstance(v, str) and "/" in v), "date string or null"),
        ]
        _check_col_count(rows, 33, "pcu_datatable",
                         name_map=_pcu_names, sanity_checks=_pcu_sanity)

        result = []
        for row in rows:
            _ac_idx = _col('ac_voltage')
            ac_val  = _parse_ac(row[_ac_idx] if len(row) > _ac_idx else None)
            flagged = ac_val is not None and not (AC_MIN <= ac_val <= AC_MAX)
            _st_idx = _col('status')
            _cr_idx = _col('created_at')
            _lr_idx = _col('last_report')
            result.append({
                "serial":      _clean_serial(row[1]       if len(row) > 1       else ""),
                "status":      str(row[_st_idx])           if len(row) > _st_idx and row[_st_idx] else "",
                "created":     str(row[_cr_idx])           if len(row) > _cr_idx and row[_cr_idx] else "",
                "last_report": str(row[_lr_idx])           if len(row) > _lr_idx and row[_lr_idx] else "",
                "avg_ac":      ac_val,
                "no_data":     ac_val is None,
                "flagged_ac":  flagged,
            })
        return result
    except Exception as e:
        _log(red(f"    ❌ sub-unit API: {e}")); return []

# ── BATTERY ROLLUP (7-day charge / discharge) ─────────────
def _parse_rollup_date(date_str):
    try:
        return datetime.strptime(date_str.strip(), "%m/%d/%Y").date()
    except (ValueError, AttributeError):
        return None

def fetch_battery_rollup(site_id, device_id):
    url  = f"{BASE_URL}/admin/sites/{site_id}/devices/{device_id}/rollup"
    soup = fetch_soup(url, referer=f"{BASE_URL}/admin/sites/{site_id}/devices/{device_id}")
    if not soup:
        return []
    try:
        table = soup.find("table", class_="tablesorter")
        if not table:
            _log(yellow(f"    ⚠️  rollup: table not found for device {device_id}"))
            return []
        rows   = table.find_all("tr")[1:]
        result = []
        for row in rows[:7]:
            cells = row.find_all("td")
            if len(cells) < 3:
                continue
            date_str   = cells[0].get_text(strip=True)
            produced_j = float(cells[1].get_text(strip=True) or 0)
            charged_j  = float(cells[2].get_text(strip=True) or 0)
            result.append({
                "date_str":       date_str,
                "discharged_kwh": round(produced_j / 3_600_000, 4),
                "charged_kwh":    round(charged_j  / 3_600_000, 4),
                "discharged_j":   int(produced_j),
                "charged_j":      int(charged_j),
            })
        return result
    except Exception as e:
        _log(yellow(f"    ⚠️  rollup fetch error for device {device_id}: {e}"))
        return []

def _build_rollup_chart_html(batt):
    rollup   = batt.get("rollup", [])
    chart_id = "rc_" + re.sub(r'[^a-zA-Z0-9]', '_', batt.get("serial","unknown"))

    rollup_by_date = {}
    for day in rollup:
        d = _parse_rollup_date(day["date_str"])
        if d:
            rollup_by_date[d] = day

    today  = datetime.now(timezone.utc).date()
    window = [today - timedelta(days=i) for i in range(6, -1, -1)]

    last_rpt_dt = parse_enphase_ts(batt.get("last_report", ""))
    last_rpt_d  = last_rpt_dt.date() if last_rpt_dt else None

    if not rollup_by_date and not last_rpt_d:
        return (
            '<div style="display:flex;align-items:center;justify-content:center;'
            'height:160px;color:#aaa;font-size:0.74rem">No activity data</div>'
        )

    COL_CHARGE    = "#3b6d11"
    COL_DISCHARGE = "#ba7517"
    COL_NO_ACT    = "#b4b2a9"

    labels, c_vals, d_vals, c_cols, d_cols, states = [], [], [], [], [], []
    j_c_vals, j_d_vals = [], []

    for d in window:
        try:
            lbl   = d.strftime("%b %d").lstrip()
            parts = lbl.split()
            lbl   = f"{parts[0]} {int(parts[1])}" if len(parts) == 2 else lbl
        except Exception:
            lbl = str(d)

        if d in rollup_by_date:
            row   = rollup_by_date[d]
            c_kwh = row["charged_kwh"]
            d_kwh = row["discharged_kwh"]
            j_c   = row.get("charged_j", 0)
            j_d   = row.get("discharged_j", 0)
            state = "no_activity" if c_kwh == 0.0 and d_kwh == 0.0 else "active"
        else:
            c_kwh, d_kwh, j_c, j_d = 0.0, 0.0, 0, 0
            state = "no_activity"

        labels.append(lbl)
        states.append(state)
        j_c_vals.append(j_c)
        j_d_vals.append(j_d)

        if state == "active":
            c_vals.append(c_kwh)
            d_vals.append(-d_kwh if d_kwh > 0 else 0.0)
            c_cols.append(COL_CHARGE)
            d_cols.append(COL_DISCHARGE)
        else:
            c_vals.append(None)
            d_vals.append(0.0)
            c_cols.append(COL_NO_ACT)
            d_cols.append("transparent")

    real_vals = sorted(
        abs(v) for v, s in zip(c_vals + d_vals, states + states)
        if v is not None and abs(v) > 0 and s == "active"
    )
    if real_vals:
        p90_idx = max(0, int(len(real_vals) * 0.9) - 1)
        y_max   = max(round(real_vals[p90_idx] * 1.25, 4), 0.05)
    else:
        y_max = 0.3

    sentinel = round(y_max * 0.06, 4)
    c_vals   = [v if v is not None else sentinel for v in c_vals]

    labels_j = json.dumps(labels)
    c_vals_j = json.dumps(c_vals)
    d_vals_j = json.dumps(d_vals)
    c_cols_j = json.dumps(c_cols)
    d_cols_j = json.dumps(d_cols)
    states_j = json.dumps(states)
    j_c_j    = json.dumps(j_c_vals)
    j_d_j    = json.dumps(j_d_vals)

    legend = (
        f'<span style="display:flex;align-items:center;gap:3px">'
        f'<span style="width:8px;height:8px;border-radius:1px;background:{COL_CHARGE};display:inline-block"></span>'
        f'<span style="font-size:0.66rem;color:#6b7280">Charged</span></span>'
        f'<span style="display:flex;align-items:center;gap:3px">'
        f'<span style="width:8px;height:8px;border-radius:1px;background:{COL_DISCHARGE};display:inline-block"></span>'
        f'<span style="font-size:0.66rem;color:#6b7280">Discharged</span></span>'
        f'<span style="display:flex;align-items:center;gap:3px">'
        f'<span style="width:8px;height:8px;border-radius:1px;background:{COL_NO_ACT};display:inline-block"></span>'
        f'<span style="font-size:0.66rem;color:#6b7280">No activity</span></span>'
    )

    chart_data = {
        "labels": labels, "c_vals": c_vals, "d_vals": d_vals,
        "c_cols": c_cols, "d_cols": d_cols, "states": states,
        "j_c": j_c_vals, "j_d": j_d_vals, "y_max": y_max
    }

    html = f"""<div style="display:flex;flex-direction:column;height:100%">
  <div style="font-size:0.68rem;font-weight:700;color:#6b7280;text-transform:uppercase;
              letter-spacing:0.06em;margin-bottom:4px">7-day charge / discharge</div>
  <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:5px">{legend}</div>
  <div style="position:relative;width:100%;height:220px">
    <canvas id="{chart_id}"></canvas>
  </div>
</div>"""

    return html, chart_id, chart_data

# ── CHECKPOINT ────────────────────────────────────────────
_checkpoint_file = None

def _checkpoint_path(site_ids, mode):
    key = "_".join(sorted(site_ids)) + f"_{mode}"
    return os.path.join(_script_dir, f"enphase_checkpoint_{key}.json")

def _json_default(obj):
    if isinstance(obj, datetime): return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

def _read_checkpoint():
    if not _checkpoint_file or not os.path.exists(_checkpoint_file): return {}
    try:
        raw = open(_checkpoint_file).read().strip()
        return json.loads(raw) if raw else {}
    except Exception:
        return {}

def checkpoint_save(site_id, record):
    if not _checkpoint_file: return
    try:
        data = _read_checkpoint()
        data.setdefault("completed", {})[site_id] = record
        open(_checkpoint_file, "w").write(json.dumps(data, default=_json_default))
    except Exception as e:
        _log(yellow(f"  ⚠️  Checkpoint write failed: {e}"))

def checkpoint_clear():
    if _checkpoint_file and os.path.exists(_checkpoint_file):
        try: os.remove(_checkpoint_file)
        except Exception: pass

# ── HTML REPORT HELPERS ───────────────────────────────────
def _status_badge(status):
    s = status.lower()
    if "not reporting" in s: bg,fg = "f3e5f5","6a1b9a"
    elif "error"  in s:      bg,fg = "fdecea","c0392b"
    elif "normal" in s:      bg,fg = "e8f5e9","1a7a3f"
    elif "retire" in s:      bg,fg = "f0f0f0","888888"
    else:                    bg,fg = "fff3e0","c96000"
    return (f'<span style="display:inline-block;padding:2px 9px;border-radius:12px;'
            f'font-size:0.75rem;font-weight:700;background:#{bg};color:#{fg}">{h(status)}</span>')

def _irow(label, value, extra=""):
    return (f'<tr><td style="color:#6b7280;font-size:0.76rem;padding:3px 10px 3px 0;'
            f'white-space:nowrap;font-weight:500;vertical-align:top;width:140px;min-width:140px">{label}</td>'
            f'<td style="font-size:0.80rem;padding:3px 0;color:#1a1f2e">{value}{extra}</td></tr>')

def _short_sw(sw):
    if not sw or sw == "—": return sw
    m = re.search(r'(\d+\.\d+\.\d+)', sw)
    return m.group(1) if m else sw

def _vendor_copy(label, value, unit="V"):
    if value in ("—", None): return None
    return f"{label}: {value} {unit}".strip()

def _vendor_row(label, value, flagged=False, copy_val=None):
    color    = "#c0392b" if flagged else "#1a1f2e"
    weight   = "700"     if flagged else "400"
    icon     = "⚠️ "    if flagged else ""
    copy_btn = ""
    if copy_val and copy_val not in ("—",):
        safe = copy_val.replace("'", "\\'")
        copy_btn = (f'&nbsp;<span onclick="copyVal(this,\'{safe}\')" title="Copy" '
                    f'style="cursor:pointer;font-size:0.82rem">📋</span>')
    return (f'<tr><td style="color:#6b7280;font-size:0.74rem;padding:2px 10px 2px 0;'
            f'white-space:nowrap;font-weight:500">{label}</td>'
            f'<td style="font-size:0.78rem;padding:2px 0;color:{color};font-weight:{weight}">'
            f'{icon}{value}{copy_btn}</td></tr>')

# ── FLAG ENGINE ───────────────────────────────────────────
def _get_site_flags(site):
    flags       = []
    system_date = site.get("system_date","")

    for gw in site.get("gateways",[]):
        if gw.get("retired"): continue
        sndt = gw.get("site_now_dt")
        h1   = hours_behind(gw.get("last_report",""), sndt)
        if h1 and h1 > 6:
            flags.append({"check":"Check 1",
                "msg":f"Gateway <b>{h(gw['serial'])}</b> last report <b>{h1:.1f} hrs</b> behind system time."})
        gldt = parse_enphase_ts(gw.get("last_report",""))
        h2   = hours_behind(gw.get("data_caught_up",""), gldt)
        if h2 and h2 > 6:
            flags.append({"check":"Check 2",
                "msg":f"Gateway <b>{h(gw['serial'])}</b> Data Caught Up <b>{h2:.1f} hrs</b> behind Last Report."})

    for batt in site.get("batteries",[]):
        age = battery_age_days(batt.get("created",""), system_date)
        if age is not None and 0 <= age <= BATTERY_NEW_DAYS:
            flags.append({"check":"Check 4",
                "msg":f"Battery <b>{h(batt['serial'])}</b> installed <b>{age} day(s)</b> ago."})

        vd = batt.get("vendor",{})
        if vd.get("vendor_flagged"):
            bmu = vd.get("bmu_state","—")
            err = vd.get("error_code","—")
            cp  = vd.get("cell_pack","—")
            if bmu not in ("1","—"):
                flags.append({"check":"Check 5",
                    "msg":f"Battery <b>{h(batt['serial'])}</b> BMU State <b>{h(str(bmu))}</b> (abnormal)."})
            if err not in ("0001","—"):
                flags.append({"check":"Check 5",
                    "msg":f"Battery <b>{h(batt['serial'])}</b> Error Code <b>{h(str(err))}</b>."})
            if cp in ("0.0","0"):
                flags.append({"check":"Check 5",
                    "msg":f"Battery <b>{h(batt['serial'])}</b> Cell Pack <b>0.0 V</b> — cells disconnected."})

    site_now_dt = None
    for gw in site.get("gateways",[]):
        if gw.get("site_now_dt"):
            site_now_dt = gw.get("site_now_dt"); break

    for ctrl in site.get("controllers",[]):
        hc = hours_behind(ctrl.get("last_report",""), site_now_dt)
        if hc and hc > 6:
            flags.append({"check":"Check 6",
                "msg":f"IQ System Controller <b>{h(ctrl['serial'])}</b> last report <b>{hc:.1f} hrs</b> behind system time."})
        iv = ctrl.get("intervals",{})
        ef = iv.get("error_flags","—")
        wf = iv.get("warning_flags","—")
        if ef not in ("—","0","0x0","0x00",""):
            flags.append({"check":"Check 6",
                "msg":f"IQ System Controller <b>{h(ctrl['serial'])}</b> Error Flags: <b>{h(str(ef))}</b>."})
        if wf not in ("—","0","0x0","0x00",""):
            flags.append({"check":"Check 6",
                "msg":f"IQ System Controller <b>{h(ctrl['serial'])}</b> Warning Flags: <b>{h(str(wf))}</b>."})
        for al in ctrl.get("standing_alarms",[]):
            flags.append({"check":"Check 6",
                "msg":f"IQ System Controller <b>{h(ctrl['serial'])}</b> alarm: <b>{h(al['event_type'])}</b> ({h(al['started'])})."})

    return flags

# ── SITE CARD RENDERER (single card, used by app + report) ──
def render_site_card(site, flags, collapsed=True):
    """Returns (html_string, chart_configs_dict).
    chart_configs_dict: {canvas_id: {labels,c_vals,...}} — sent separately over WebSocket.
    For the standalone HTML report, chart data is embedded via script tags instead.
    """
    sid         = site["site_id"]
    local_time  = site.get("local_time","—")
    system_date = site.get("system_date","")
    site_status = site.get("site_status","—")
    flag_count  = len(flags)
    top_border  = "#e74c3c" if flag_count else "#2e7d32"
    hdr_bg      = "#fff5f5" if flag_count else "#f0faf4"
    flag_badge  = (
        f'<span style="background:#fdecea;color:#c0392b;padding:3px 12px;border-radius:12px;'
        f'font-size:0.75rem;font-weight:700;margin-left:auto">🚨 {flag_count} Flag{"s" if flag_count!=1 else ""}</span>'
        if flag_count else
        f'<span style="background:#e8f5e9;color:#1a7a3f;padding:3px 12px;border-radius:12px;'
        f'font-size:0.75rem;font-weight:700;margin-left:auto">✅ Clean</span>'
    )

    # Site info panel
    site_info = f"""
    <div style="flex:0 0 210px;min-width:180px">
      <div class="pt">Site Information</div>
      <table style="border-collapse:collapse;width:100%">
        {_irow("Site ID",      f"<b>{sid}</b>")}
        {_irow("Local Time",   h(local_time))}
        {_irow("Status",       _status_badge(site_status))}
        {_irow("Stage",        h(site.get("site_stage","—")))}
        {_irow("Battery Mode", h(site.get("iq_battery_mode") or "—"))}
        {_irow("Aggregate SoC",h(site.get("aggregate_soc")   or "—"))}
        {_irow("Reserved SoC", h(site.get("reserved_soc")    or "—"))}
      </table>
    </div>"""

    # Gateways panel
    gw_html = ""
    for gw in site.get("gateways",[]):
        retired = gw.get("retired", False)
        gws     = gw.get("status","—")
        sw      = _short_sw(gw.get("sw_version","—") or "—")
        bc      = "#aaaaaa" if retired else ("#c0392b" if "error" in gws.lower() else "#1a7a3f")
        gw_alarms = gw.get("standing_alarms", [])
        alarm_html_gw = "".join(
            (lambda copy_str:
                f'<div style="margin-top:6px;background:#fff8e1;border-radius:5px;'
                f'padding:3px 6px 3px 9px;display:flex;align-items:center;gap:4px">'
                f'<span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;'
                f'white-space:nowrap;font-size:0.74rem;color:#92580a">'
                f'🔔 <b>{h(al["event_type"])}</b>'
                f'<span style="color:#b8860b;margin-left:6px;font-size:0.68rem">{h(al["started"])}</span>'
                f'</span>'
                f'<span onclick="copyVal(this,\'{copy_str}\')" title="Copy alarm" '
                f'style="cursor:pointer;font-size:0.82rem;flex-shrink:0">📋</span>'
                f'</div>'
            )(al["event_type"].replace("'", "\\'") + " — " + al["started"].replace("'", "\\'"))
            for al in gw_alarms
        )

        if retired:
            gw_html += f"""
            <div style="border:1px solid #dde3ec;border-left:3px solid {bc};border-radius:8px;
                        padding:10px 12px;margin-bottom:8px;opacity:0.55;background:#f9f9f9">
              <div style="display:flex;align-items:center;gap:8px;margin-bottom:7px;flex-wrap:wrap">
                <span style="font-family:monospace;font-weight:700;color:#888;font-size:0.82rem">{gw['serial']}</span>
                {_status_badge(gws)}
                <span style="font-size:0.68rem;color:#aaa;font-style:italic">No checks applied</span>
              </div>
              <table style="border-collapse:collapse;width:100%">
                {_irow("Part Number", f'<span style="color:#aaa">{h(gw.get("part_number","—"))}</span>')}
                {_irow("Created",     f'<span style="color:#aaa">{h(gw.get("created","—"))}</span>')}
              </table>
            </div>"""
        else:
            sndt  = gw.get("site_now_dt")
            h1    = hours_behind(gw.get("last_report",""), sndt)
            lag1  = (f' <span style="color:#c0392b;font-size:0.7rem">⚠️ {h1:.1f}h behind</span>'
                     if h1 and h1>6 else "")
            gldt  = parse_enphase_ts(gw.get("last_report",""))
            h2    = hours_behind(gw.get("data_caught_up",""), gldt)
            lag2  = (f' <span style="color:#c0392b;font-size:0.7rem">⚠️ {h2:.1f}h behind</span>'
                     if h2 and h2>6 else "")
            cpbtn = (f'&nbsp;<span onclick="copyVal(this,\'{sw}\')" title="Copy SW Version" '
                     f'style="cursor:pointer;font-size:0.85rem">📋</span>')
            gw_html += f"""
            <div style="border:1px solid #dde3ec;border-left:3px solid {bc};border-radius:8px;padding:10px 12px;margin-bottom:8px">
              <div style="display:flex;align-items:center;gap:8px;margin-bottom:7px;flex-wrap:wrap">
                <span style="font-family:monospace;font-weight:700;color:#0f1b2d;font-size:0.82rem">{gw['serial']}</span>
                {_status_badge(gws)}
              </div>
              <table style="border-collapse:collapse;width:100%">
                {_irow("Part Number",    h(gw.get("part_number","—")))}
                {_irow("Last Report",    h(gw.get("last_report","—")),   lag1)}
                {_irow("Data Caught Up", h(gw.get("data_caught_up","—")),lag2)}
                {_irow("SW Version",     f'<span style="font-family:monospace">{h(sw)}</span>', cpbtn)}
                {_irow("Created",        h(gw.get("created","—")))}
                {_irow("USB Slots",      str(gw.get("usb_count",0)))}
              </table>
              {alarm_html_gw}
            </div>"""

    gw_panel = f"""
    <div style="flex:1;min-width:280px">
      <div class="pt">Gateways</div>
      {gw_html or '<span style="color:#aaa;font-size:0.8rem">No gateways found</span>'}
    </div>"""

    # IQ System Controllers
    ctrl_blocks = ""
    for ctrl in site.get("controllers", []):
        _cs = ctrl.get("status","—")
        _bc = "#c0392b" if "error" in _cs.lower() else ("#aaaaaa" if "retire" in _cs.lower() else "#1a7a3f")
        iv  = ctrl.get("intervals", {})
        _l1 = iv.get("grid_l1","—")
        _l2 = iv.get("grid_l2","—")
        _ef = iv.get("error_flags","—")
        _wf = iv.get("warning_flags","—")

        # Days no report badge
        _ctrl_no_rpt = ""
        _ctrl_lr_ts  = parse_enphase_ts(ctrl.get("last_report",""))
        if _ctrl_lr_ts and system_date and system_date.strip():
            try:
                _sys_d2   = datetime.strptime(system_date.strip(), "%Y/%m/%d").date()
                _days_c   = (_sys_d2 - _ctrl_lr_ts.date()).days
                if _days_c > 1:
                    _ctrl_no_rpt = (
                        f'<span style="background:#fdecea;color:#c0392b;padding:2px 8px;'
                        f'border-radius:10px;font-size:0.7rem;font-weight:700">'
                        f'⚠️ {_days_c}d no report</span>'
                    )
            except (ValueError, AttributeError):
                pass

        # Flag error/warning
        _ef_flagged = _ef not in ("—","0","0x0","0x00","")
        _wf_flagged = _wf not in ("—","0","0x0","0x00","")

        def _enp_cpbtn(label, val):
            if val in ("—",): return ""
            safe = (label + ": " + val).replace("'","\\'")
            return (f'&nbsp;<span onclick="copyVal(this,\'{safe}\')" title="Copy" '
                    f'style="cursor:pointer;font-size:0.82rem">📋</span>')

        # Standing alarms
        ctrl_alarms = ctrl.get("standing_alarms", [])
        ctrl_alarm_html = "".join(
            (lambda cs:
                f'<span title="{h(al["event_type"])} — {h(al["started"])}" '
                f'style="display:inline-flex;align-items:center;max-width:340px;vertical-align:middle;'
                f'margin:2px 4px 2px 0;background:#fff8e1;border-radius:5px;padding:2px 6px 2px 8px">'
                f'<span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;'
                f'font-size:0.72rem;color:#92580a">'
                f'🔔 <b>{h(al["event_type"])}</b>'
                f'<span style="color:#b8860b;margin-left:5px;font-size:0.68rem">{h(al["started"])}</span>'
                f'</span>'
                f'<span onclick="copyVal(this,\'{cs}\')" title="Copy alarm" '
                f'style="cursor:pointer;font-size:0.82rem;flex-shrink:0;margin-left:4px">📋</span>'
                f'</span>'
            )(al["event_type"].replace("'","\\'") + " — " + al["started"].replace("'","\\'"))
            for al in ctrl_alarms
        )

        ctrl_blocks += f"""
        <div style="border:1px solid #dde3ec;border-left:3px solid {_bc};border-radius:8px;
                    padding:12px 14px;margin-bottom:10px">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:3px">
            <span style="font-family:monospace;font-weight:700;color:#0f1b2d;font-size:0.85rem">{h(ctrl.get('serial','—'))}</span>
            {_status_badge(_cs)}
            {_ctrl_no_rpt}
          </div>
          <div style="font-size:0.72rem;color:#9ca3af;margin-bottom:6px">
            Created: {h(ctrl.get('created','—'))} &nbsp;|&nbsp; Last Report: {h(ctrl.get('last_report','—'))}
          </div>
          {f'<div style="margin-bottom:8px">{ctrl_alarm_html}</div>' if ctrl_alarm_html else ''}
          <div style="background:#f8fffe;border:1px solid #dde3ec;border-radius:8px;
                      padding:10px 12px;display:inline-block;min-width:260px">
            <div style="font-size:0.7rem;font-weight:700;color:#0f1b2d;text-transform:uppercase;
                        letter-spacing:0.06em;margin-bottom:8px">📡 Latest Reading</div>
            <table style="border-collapse:collapse">
              {_vendor_row("Grid AC L1", f"{_l1} V" if _l1 != "—" else "—", False,
                           copy_val=_vendor_copy("Grid AC L1", _l1))}
              {_vendor_row("Grid AC L2", f"{_l2} V" if _l2 != "—" else "—", False,
                           copy_val=_vendor_copy("Grid AC L2", _l2))}
              {_vendor_row("Error Flags",   _ef, _ef_flagged,
                           copy_val=_vendor_copy("Error Flags",   _ef, ""))}
              {_vendor_row("Warning Flags", _wf, _wf_flagged,
                           copy_val=_vendor_copy("Warning Flags", _wf, ""))}
            </table>
          </div>
        </div>"""

    ctrl_section = ""
    if ctrl_blocks:
        ctrl_section = f"""
    <div style="margin-top:18px">
      <div class="pt">IQ System Controllers</div>
      {ctrl_blocks}
    </div>"""

    # Batteries
    chart_configs = {}   # {canvas_id: data_dict} — returned alongside HTML
    batt_blocks = ""
    for batt in site.get("batteries",[]):
        age = battery_age_days(batt.get("created",""), system_date)
        new_badge = (
            f'<span style="background:#fff3e0;color:#c96000;padding:2px 8px;'
            f'border-radius:10px;font-size:0.7rem;font-weight:700">🆕 {age}d old</span>'
            if age is not None and 0 <= age <= BATTERY_NEW_DAYS else ""
        )

        _brev = batt.get("batt_revision", "Unknown")
        if _brev and _brev != "Unknown":
            _rev_safe  = _brev.replace("'", "\\'")
            _rev_badge = (
                f'<span style="background:#e8edf5;color:#374151;padding:2px 8px;'
                f'border-radius:10px;font-size:0.7rem;font-weight:700;'
                f'font-family:monospace">{h(_brev)}</span>'
                f'&nbsp;<span onclick="copyVal(this,\'{_rev_safe}\')" title="Copy revision" '
                f'style="cursor:pointer;font-size:0.82rem">📋</span>'
            )
        else:
            _rev_badge = ""

        batt_alarms = batt.get("standing_alarms", [])

        # Days since last report badge
        _no_rpt_badge = ""
        _lr_ts = parse_enphase_ts(batt.get("last_report", ""))
        if _lr_ts and system_date and system_date.strip():
            try:
                _sys_d    = datetime.strptime(system_date.strip(), "%Y/%m/%d").date()
                _days_beh = (_sys_d - _lr_ts.date()).days
                if _days_beh > 1:
                    _no_rpt_badge = (
                        f'<span style="background:#fdecea;color:#c0392b;padding:2px 8px;'
                        f'border-radius:10px;font-size:0.7rem;font-weight:700">'
                        f'⚠️ {_days_beh}d no report</span>'
                    )
            except (ValueError, AttributeError):
                pass

        vd      = batt.get("vendor",{})
        _brev_vd = batt.get("batt_revision", "Unknown")
        soc_v  = vd.get("soc","—")
        cp_v   = vd.get("cell_pack","—")
        af_v   = vd.get("after_fuse","—")
        acf_v  = vd.get("after_charge_fet","—")
        adf_v  = vd.get("after_discharge_fet","—")
        bmu_v  = vd.get("bmu_state","—")
        err_v  = vd.get("error_code","—")
        pv_v   = vd.get("pack_voltage","—")
        dc_v   = vd.get("dc_switch_status","—")
        vflag  = vd.get("vendor_flagged", False)
        vbg    = "#fff5f5" if vflag else "#f8fffe"
        vbord  = "#e74c3c" if vflag else "#dde3ec"

        soc_bar = ""
        try:
            pct    = int(float(soc_v))
            barcol = "#c0392b" if pct<20 else ("#f39c12" if pct<50 else "#1a7a3f")
            soc_bar = (f'<div style="background:#e8ecf0;border-radius:4px;height:6px;'
                       f'margin-top:4px;width:120px">'
                       f'<div style="background:{barcol};width:{pct}%;height:6px;border-radius:4px"></div></div>')
        except (ValueError, TypeError):
            pass

        if vd.get("vendor_format","3T") == "5P":
            bmuf_v = vd.get("bmuf_error_code","—")
            bmul_v = vd.get("bmul_error_code","—")
            _detail_cols = (
                f'<div>'
                f'<div style="font-size:0.68rem;color:#6b7280;margin-bottom:4px">Pack / DC Switch</div>'
                f'<table style="border-collapse:collapse">'
                f'{_vendor_row("Pack Voltage",     f"{pv_v} V", pv_v in ("0.0","0"), copy_val=_vendor_copy("Pack Voltage", pv_v))}'
                f'{_vendor_row("DC Switch Status", dc_v,        dc_v not in ("—","1"), copy_val=_vendor_copy("DC Switch Status", dc_v, ""))}'
                f'{_vendor_row("BMUF Error Code",  bmuf_v, bmuf_v not in ("—","0"), copy_val=_vendor_copy("BMUF Error Code", bmuf_v, ""))}'
                f'{_vendor_row("BMUL Error Code",  bmul_v, bmul_v not in ("—","0"), copy_val=_vendor_copy("BMUL Error Code", bmul_v, ""))}'
                f'</table></div>'
            )
        else:
            _detail_cols = (
                f'<div>'
                f'<div style="font-size:0.68rem;color:#6b7280;margin-bottom:4px">Pack Voltages</div>'
                f'<table style="border-collapse:collapse">'
                f'{_vendor_row("Cell Pack",           f"{cp_v} V",  cp_v in ("0.0","0"),  copy_val=_vendor_copy("Cell Pack", cp_v))}'
                f'{_vendor_row("After Fuse",          f"{af_v} V",  False,                copy_val=_vendor_copy("After Fuse", af_v))}'
                f'{_vendor_row("After Charge FET",    f"{acf_v} V", False,                copy_val=_vendor_copy("After Charge FET", acf_v))}'
                f'{_vendor_row("After Discharge FET", f"{adf_v} V", False,                copy_val=_vendor_copy("After Discharge FET", adf_v))}'
                f'</table></div>'
                f'<div>'
                f'<div style="font-size:0.68rem;color:#6b7280;margin-bottom:4px">BMU / Status</div>'
                f'<table style="border-collapse:collapse">'
                f'{_vendor_row("BMU State",  bmu_v, bmu_v not in ("1","—"),    copy_val=_vendor_copy("BMU State",  bmu_v, ""))}'
                f'{_vendor_row("Error Code", err_v, err_v not in ("0001","—"), copy_val=_vendor_copy("Error Code", err_v, ""))}'
                f'</table></div>'
            )

        vendor_panel = f"""
        <div style="background:{vbg};border:1px solid {vbord};border-radius:8px;padding:10px 12px;height:100%;box-sizing:border-box">
          <div style="font-size:0.7rem;font-weight:700;color:#0f1b2d;text-transform:uppercase;
                      letter-spacing:0.06em;margin-bottom:8px">📊 Latest Battery Reading</div>
          <div style="display:flex;gap:24px;flex-wrap:wrap;align-items:flex-start">
            <div>
              <div style="font-size:0.68rem;color:#6b7280;margin-bottom:2px">State of Charge</div>
              <div style="font-size:1.1rem;font-weight:700;color:#0f1b2d">{soc_v}%&nbsp;<span onclick="copyVal(this,'SoC: {soc_v}%')" title="Copy SoC" style="cursor:pointer;font-size:0.82rem;font-weight:400">📋</span></div>
              {soc_bar}
            </div>
            {_detail_cols}
          </div>
        </div>"""

        # Alarm badges — truncated to one line, copy button always visible
        alarm_html_batt = "".join(
            (lambda copy_str:
                f'<span title="{h(al["event_type"])} — {h(al["started"])}" '
                f'style="display:inline-flex;align-items:center;max-width:340px;vertical-align:middle;'
                f'margin:2px 4px 2px 0;background:#fff8e1;border-radius:5px;padding:2px 6px 2px 8px">'
                f'<span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;'
                f'font-size:0.72rem;color:#92580a">'
                f'🔔 <b>{h(al["event_type"])}</b>'
                f'<span style="color:#b8860b;margin-left:5px;font-size:0.68rem">{h(al["started"])}</span>'
                f'</span>'
                f'<span onclick="copyVal(this,\'{copy_str}\')" title="Copy alarm" '
                f'style="cursor:pointer;font-size:0.82rem;flex-shrink:0;margin-left:4px">📋</span>'
                f'</span>'
            )(al["event_type"].replace("'", "\\'") + " — " + al["started"].replace("'", "\\'"))
            for al in batt.get("standing_alarms", [])
        )

        # Sub-unit cards
        su_items = ""
        for su in batt.get("sub_units", []):
            av  = su.get("avg_ac")
            fg  = su.get("flagged_ac", False)
            nd  = su.get("no_data", False)
            ndr = su.get("no_data_reason") or "NOT REPORTING"
            if nd:
                su_items += (
                    f'<div style="background:#f8f9fa;border:1px solid #dde3ec;border-radius:7px;padding:7px 10px">'
                    f'<div style="font-family:monospace;font-weight:700;font-size:0.72rem;color:#6b7280">{h(su["serial"])}</div>'
                    f'<div style="color:#9ca3af;font-size:0.72rem;margin-top:3px">{h(ndr)}</div></div>'
                )
            else:
                cbg = "#fff5f5" if fg else "#f8fffe"
                cbd = "#e74c3c" if fg else "#dde3ec"
                acc = "#c0392b" if fg else "#1a7a3f"
                aic = "⚠️" if fg else "✅"
                val = f'{av:.1f} V' if av is not None else "N/A"
                su_items += (
                    f'<div style="background:{cbg};border:1px solid {cbd};border-radius:7px;padding:7px 10px">'
                    f'<div style="font-family:monospace;font-weight:700;font-size:0.72rem;color:#0f1b2d;margin-bottom:3px">{h(su["serial"])}</div>'
                    f'<div style="color:{acc};font-size:0.75rem">{aic} <b>{val}</b></div></div>'
                )

        su_grid = (
            f'<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:6px">{su_items}</div>'
            if su_items else
            '<div style="color:#aaa;font-size:0.78rem">No sub-units found</div>'
        )

        batt_blocks += f"""
        <div style="border:1px solid #dde3ec;border-radius:8px;padding:12px 14px;margin-bottom:10px">
          <!-- Header -->
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:3px">
            <span style="font-family:monospace;font-weight:700;color:#0f1b2d;font-size:0.85rem">{h(batt.get('serial','—'))}</span>
            {_status_badge(batt.get('status','—'))}
            {_rev_badge}
            {new_badge}
            {_no_rpt_badge}
          </div>
          <div style="font-size:0.72rem;color:#9ca3af;margin-bottom:6px">
            Created: {h(batt.get('created','—'))} &nbsp;|&nbsp; Last Report: {h(batt.get('last_report','—'))}
          </div>
          <!-- Alarms: one line each, truncated, full text on hover -->
          {f'<div style="margin-bottom:8px">{alarm_html_batt}</div>' if alarm_html_batt else ''}
          <!-- ROW: vendor panel left (auto-width) | chart right (fills remaining) -->
          <div style="display:flex;gap:12px;margin-top:4px;align-items:stretch">
            <div style="flex:0 0 auto">
              {vendor_panel}
            </div>
            <div style="flex:1;min-width:260px;display:flex;flex-direction:column">
              {(lambda t: (chart_configs.update({t[1]: t[2]}) or t[0]))(
                  _build_rollup_chart_html(batt)
              )}
            </div>
          </div>
          <!-- Sub-units full width below both columns -->
          <div style="margin-top:12px">
            <div style="font-size:0.68rem;font-weight:700;color:#6b7280;text-transform:uppercase;
                        letter-spacing:0.06em;margin-bottom:7px">Sub-units (AC voltage)</div>
            {su_grid}
          </div>
        </div>"""

    batt_section = f"""
    <div style="margin-top:18px">
      <div class="pt">IQ Batteries</div>
      {batt_blocks or '<span style="color:#aaa;font-size:0.8rem">No batteries found</span>'}
    </div>"""

    # R4 badge for site header (visible in collapsed state)
    has_r4_site  = any(b.get("batt_revision") == "R4" for b in site.get("batteries", []))
    r4_hdr_badge = (
        '<span style="background:#0f1b2d;color:#e2e8f0;padding:2px 9px;border-radius:10px;'
        'font-size:0.7rem;font-weight:700;font-family:monospace;letter-spacing:0.05em">R4</span>'
        if has_r4_site else ""
    )

    display = "none" if collapsed else "block"
    icon    = "▶" if collapsed else "▼"

    html = f"""
<div style="background:#fff;border:1px solid #dde3ec;border-top:3px solid {top_border};
            border-radius:12px;margin-bottom:14px;box-shadow:0 2px 8px rgba(0,0,0,0.05);overflow:hidden">
  <div onclick="toggleCard('card_{sid}')"
       style="background:{hdr_bg};padding:13px 18px;cursor:pointer;display:flex;
              align-items:center;gap:12px;flex-wrap:wrap;user-select:none">
    <span style="font-size:1.05rem;font-weight:700;color:#0f1b2d;font-family:'IBM Plex Mono',monospace">{sid}</span>
    {_status_badge(site_status)}
    {r4_hdr_badge}
    <span style="font-size:0.77rem;color:#6b7280;font-family:monospace">{local_time}</span>
    {flag_badge}
    <span id="icon_card_{sid}" style="color:#0f1b2d;font-size:0.85rem">{icon}</span>
  </div>
  <div id="card_{sid}" style="display:{display};padding:16px 18px">
    <div style="display:flex;gap:20px;flex-wrap:wrap">{site_info}{gw_panel}</div>
    {ctrl_section}
    {batt_section}
  </div>
</div>"""
    return html, chart_configs

# ── HTML REPORT (full standalone file) ───────────────────
def generate_html_report(all_sites_data, output_dir=None):
    ts       = datetime.now().strftime("%Y%m%d_%H%M%S")
    base     = output_dir or _script_dir
    filename = os.path.join(base, f"enphase_deepdive_{ts}.html")

    scored      = [(s, _get_site_flags(s)) for s in all_sites_data]
    scored.sort(key=lambda x: len(x[1]), reverse=True)
    total_sites = len(scored)
    total_flags = sum(len(f) for _,f in scored)
    clean_sites = sum(1 for _,f in scored if not f)

    cards_html = ""
    for site, flags in scored:
        card_html, chart_configs = render_site_card(site, flags, collapsed=True)
        # Embed chart data as script tags for standalone report
        script_tags = "".join(
            f'<script type="application/json" id="cfg_{cid}">{json.dumps(cdata)}</script>'
            for cid, cdata in chart_configs.items()
        )
        cards_html += card_html + script_tags

    run_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Enphase Deep Dive — {run_ts}</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=DM+Sans:wght@400;500;600;700&display=swap');
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{font-family:'DM Sans',sans-serif;background:#f0f4f8;color:#1a1f2e;padding:32px 24px}}
  .pt{{font-size:0.7rem;font-weight:700;color:#0f1b2d;text-transform:uppercase;letter-spacing:0.07em;
       margin-bottom:10px;padding-bottom:6px;border-bottom:2px solid #0f1b2d}}
</style>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<script>
function _buildChartFromCanvas(el){{
  if(!el||!window.Chart)return;
  var raw=el.getAttribute('data-chart');
  if(!raw)return;
  var d=JSON.parse(raw);
  el.removeAttribute('data-chart');
  new Chart(el,{{
    type:'bar',
    data:{{
      labels:d.labels,
      datasets:[
        {{label:'Charged',data:d.c_vals,backgroundColor:d.c_cols,
          borderRadius:{{topLeft:2,topRight:2,bottomLeft:0,bottomRight:0}},
          barPercentage:0.6,categoryPercentage:0.8,stack:'e',stateData:d.states,joulesData:d.j_c}},
        {{label:'Discharged',data:d.d_vals,backgroundColor:d.d_cols,
          borderRadius:{{topLeft:0,topRight:0,bottomLeft:2,bottomRight:2}},
          barPercentage:0.6,categoryPercentage:0.8,stack:'e',stateData:d.states,joulesData:d.j_d}}
      ]
    }},
    options:{{
      responsive:true,maintainAspectRatio:false,
      plugins:{{
        legend:{{display:false}},
        tooltip:{{mode:'index',intersect:false,
          filter:function(item){{
            var st=item.dataset.stateData?item.dataset.stateData[item.dataIndex]:'active';
            if(st==='no_activity'&&item.datasetIndex===1)return false;
            return true;
          }},
          callbacks:{{
            label:function(ctx){{
              var st=ctx.dataset.stateData?ctx.dataset.stateData[ctx.dataIndex]:'active';
              if(st==='no_activity')return ' No activity';
              var v=Math.abs(ctx.parsed.y);
              var jArr=ctx.dataset.joulesData;
              var j=jArr?Math.abs(jArr[ctx.dataIndex]):Math.round(v*3600000);
              return ' '+ctx.dataset.label+': '+v.toFixed(3)+' kWh ('+j.toLocaleString()+' J)';
            }}
          }}
        }}
      }},
      scales:{{
        x:{{stacked:true,grid:{{color:'rgba(0,0,0,0.05)'}},
           ticks:{{font:{{size:9}},maxRotation:45,minRotation:45,autoSkip:false,color:'#999'}}}},
        y:{{stacked:true,min:-d.y_max,max:d.y_max,
           grid:{{color:'rgba(0,0,0,0.05)'}},
           ticks:{{font:{{size:9}},color:'#999',
             callback:function(v){{return v===0?'0':(v>0?'+':'')+Math.abs(v).toFixed(2);}}}},
           title:{{display:true,text:'kWh',color:'#999',font:{{size:9}}}}}}
      }}
    }}
  }});
}}
function _initCharts(root){{
  if(!window.Chart)return;
  (root||document).querySelectorAll('script[type="application/json"][id^="cfg_"]').forEach(function(s){{
    var card=s.closest('[id^="card_"]');
    if(card&&card.style.display==='none')return;
    var canvasId=s.id.replace(/^cfg_/,'');
    var el=(root||document).getElementById(canvasId);
    if(!el)return;
    try{{
      var d=JSON.parse(s.textContent);
      var existing=Chart.getChart(el);
      if(existing)existing.destroy();
      _buildChartFromCanvas_data(el,d);
    }}catch(e){{}}
  }});
}}
function _buildChartFromCanvas_data(el,d){{
  new Chart(el,{{
    type:'bar',
    data:{{
      labels:d.labels,
      datasets:[
        {{label:'Charged',data:d.c_vals,backgroundColor:d.c_cols,
          borderRadius:{{topLeft:2,topRight:2,bottomLeft:0,bottomRight:0}},
          barPercentage:0.6,categoryPercentage:0.8,stack:'e',stateData:d.states,joulesData:d.j_c}},
        {{label:'Discharged',data:d.d_vals,backgroundColor:d.d_cols,
          borderRadius:{{topLeft:0,topRight:0,bottomLeft:2,bottomRight:2}},
          barPercentage:0.6,categoryPercentage:0.8,stack:'e',stateData:d.states,joulesData:d.j_d}}
      ]
    }},
    options:{{
      responsive:true,maintainAspectRatio:false,
      plugins:{{legend:{{display:false}},tooltip:{{mode:'index',intersect:false,
        filter:function(item){{
          var st=item.dataset.stateData?item.dataset.stateData[item.dataIndex]:'active';
          if(st==='no_activity'&&item.datasetIndex===1)return false;
          return true;
        }},
        callbacks:{{label:function(ctx){{
          var st=ctx.dataset.stateData?ctx.dataset.stateData[ctx.dataIndex]:'active';
          if(st==='no_activity')return ' No activity';
          var v=Math.abs(ctx.parsed.y);
          var j=ctx.dataset.joulesData?Math.abs(ctx.dataset.joulesData[ctx.dataIndex]):Math.round(v*3600000);
          return ' '+ctx.dataset.label+': '+v.toFixed(3)+' kWh ('+j.toLocaleString()+' J)';
        }}}}}}}},
      scales:{{
        x:{{stacked:true,grid:{{color:'rgba(0,0,0,0.05)'}},ticks:{{font:{{size:9}},maxRotation:45,minRotation:45,autoSkip:false,color:'#999'}}}},
        y:{{stacked:true,min:-d.y_max,max:d.y_max,grid:{{color:'rgba(0,0,0,0.05)'}},
           ticks:{{font:{{size:9}},color:'#999',callback:function(v){{return v===0?'0':(v>0?'+':'')+Math.abs(v).toFixed(2);}}}},
           title:{{display:true,text:'kWh',color:'#999',font:{{size:9}}}}}}
      }}
    }}
  }});
}}
function toggleCard(id){{var b=document.getElementById(id),ic=document.getElementById('icon_'+id),o=b.style.display!=='none';b.style.display=o?'none':'block';if(ic)ic.textContent=o?'▶':'▼';if(!o)setTimeout(function(){{_initCharts();}},50);}}
function expandAll(){{document.querySelectorAll('[id^="card_"]').forEach(function(el){{el.style.display='block';var ic=document.getElementById('icon_'+el.id);if(ic)ic.textContent='▼';}});setTimeout(function(){{_initCharts();}},50);}}
function collapseAll(){{document.querySelectorAll('[id^="card_"]').forEach(function(el){{el.style.display='none';var ic=document.getElementById('icon_'+el.id);if(ic)ic.textContent='▶';}});}}
function copyVal(el,text){{navigator.clipboard.writeText(text).then(function(){{var o=el.innerHTML;el.innerHTML='✅';setTimeout(function(){{el.innerHTML=o;}},1500);}});}}
function downloadReport(){{
  var html=document.documentElement.outerHTML;
  var blob=new Blob([html],{{type:'text/html'}});
  var a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download='enphase_deepdive_{run_ts}.html'.replace(/[: ]/g,'_');
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(a.href);
}}
</script>
</head>
<body>
<div style="margin-bottom:24px;padding-bottom:20px;border-bottom:2px solid #dde3ec;display:flex;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;gap:12px">
  <div>
    <div style="font-size:1.6rem;font-weight:700;color:#0f1b2d">Enphase Deep Dive Report</div>
    <div style="font-family:'IBM Plex Mono',monospace;font-size:0.7rem;color:#7a8599;margin-top:4px">
      GENERATED: {run_ts} | Sites: {total_sites} | Flags: {total_flags} | Clean: {clean_sites}
    </div>
  </div>
  <button onclick="downloadReport()" style="padding:8px 18px;background:#0f1b2d;color:#fff;border:none;
          border-radius:6px;cursor:pointer;font-size:0.8rem;font-weight:600;white-space:nowrap;
          display:flex;align-items:center;gap:6px;flex-shrink:0">
    ⬇ Download Report
  </button>
</div>
<div style="display:flex;gap:8px;margin-bottom:16px">
  <button onclick="expandAll()"   style="padding:7px 16px;border:1px solid #0f1b2d;background:#fff;border-radius:6px;cursor:pointer;font-size:0.8rem;font-weight:600">Expand All</button>
  <button onclick="collapseAll()" style="padding:7px 16px;border:1px solid #0f1b2d;background:#fff;border-radius:6px;cursor:pointer;font-size:0.8rem;font-weight:600">Collapse All</button>
</div>
{cards_html}
</body>
</html>"""

    with open(filename, "w", encoding="utf-8") as f:
        f.write(html)
    _log(f"\n  📄 HTML report: {filename}")
    return filename

def generate_html_bytes(all_sites_data) -> bytes:
    """Return the report HTML as bytes — nothing written to disk.
    Used by app.py's /download-report endpoint so exports only happen
    on explicit user request and never persist as files."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        path = generate_html_report(all_sites_data, output_dir=tmpdir)
        with open(path, "rb") as f:
            return f.read()

# ── RUN DEEP DIVE ─────────────────────────────────────────
def run_deep_dive(site_id, index, total):
    _log(f"\n{'='*52}\n  [DEEP DIVE] [{index}/{total}] Site ID: {site_id}\n{'='*52}")

    site_record = {
        "site_id":site_id, "local_time":"", "system_date":"",
        "site_status":"UNKNOWN", "site_stage":"",
        "iq_battery_mode":"", "aggregate_soc":"", "reserved_soc":"",
        "gateways":[], "controllers":[], "batteries":[],
    }

    refresh_csrf(site_id)

    admin       = fetch_admin_page(site_id)
    system_date = admin.get("system_date","")
    local_time  = admin.get("local_time","")
    site_now_dt = parse_site_local_dt(system_date, local_time)

    _log(f"  System Date : {system_date}")
    _log(f"  Local Time  : {local_time}")
    _log(f"  Site Status : {admin.get('site_status','—')}")
    _log(f"  Site Stage  : {admin.get('site_stage','—')}")
    _log(f"  Battery Mode: {admin.get('iq_battery_mode','—')}  |  SoC: {admin.get('aggregate_soc','—')}  |  Reserved: {admin.get('reserved_soc','—')}")

    site_record.update({
        "local_time":      (f"{system_date} {local_time}".strip()
                            if local_time and not re.match(r'\d{4}/\d{2}/\d{2}', local_time.strip())
                            else local_time.strip()),
        "system_date":     system_date,
        "site_status":     admin.get("site_status","UNKNOWN"),
        "site_stage":      admin.get("site_stage",""),
        "iq_battery_mode": admin.get("iq_battery_mode",""),
        "aggregate_soc":   admin.get("aggregate_soc",""),
        "reserved_soc":    admin.get("reserved_soc",""),
    })

    _log(f"\n  GATEWAY DETAILS")
    gateways = fetch_gateway_list(site_id)
    if len(gateways) > 3:
        _log(f"  ⚠️  {len(gateways)} gateways found")
    for gw in gateways:
        envoy_id = gw.get("envoy_id","")
        retired  = gw.get("retired", False)
        if retired:
            _log(f"  Serial : {gw['serial']}  [{gw['status']}]  (Retired — detail fetch skipped)")
        elif envoy_id:
            detail = fetch_gateway_detail(site_id, envoy_id)
            gw.update(detail)
            gw["standing_alarms"] = fetch_standing_alarms(site_id, envoy_id, "envoys")
            lf1 = lag_flag(gw.get("last_report",""), site_now_dt)
            lf2 = lag_flag(gw.get("data_caught_up",""), parse_enphase_ts(gw.get("last_report","")))
            _log(f"  Serial     : {gw['serial']}  {gw['status']}")
            _log(f"  Last Rpt   : {gw.get('last_report','—')}{lf1}")
            _log(f"  Data Up    : {gw.get('data_caught_up','—')}{lf2}")
            _log(f"  SW Version : {_short_sw(gw.get('sw_version','—'))}  |  USB: {gw.get('usb_count',0)}")
            for al in gw["standing_alarms"]:
                _log(yellow(f"  Alarm      : {al['event_type']}  ({al['started']})"))
        else:
            _log(yellow(f"  ⚠️  No envoy_id for {gw['serial']}"))
        gw["site_now_dt"] = site_now_dt
        site_record["gateways"].append(gw)

    _log(f"\n  IQ SYSTEM CONTROLLER DATA")
    controllers = fetch_enpower_list(site_id)
    if not controllers:
        _log(f"  No IQ System Controllers found")

    def _fetch_one_controller(ctrl):
        did = ctrl.get("device_id")
        if not did: return ctrl
        ctrl["intervals"]       = fetch_enpower_intervals(site_id, did)
        ctrl["standing_alarms"] = fetch_standing_alarms(site_id, did, "devices")
        return ctrl

    _log(f"\n  IQ BATTERY DATA")
    batteries = fetch_encharge_data(site_id)
    if not batteries:
        _log(yellow("  ⚠️  No batteries returned"))

    for batt in batteries:
        age_d = battery_age_days(batt.get("created",""), system_date)
        age_s = f"  NEW ({age_d}d old)" if age_d is not None and 0 <= age_d <= BATTERY_NEW_DAYS else ""
        _rev_s = f"  ({batt.get('batt_revision','')})" if batt.get('batt_revision','Unknown') != 'Unknown' else ""
        _log(f"  Battery : {batt['serial']}  [{batt['status']}]{age_s}{_rev_s}")
        _log(f"  Created : {batt['created']}  |  Last Report: {batt['last_report']}")

    def _fetch_one_battery(batt):
        did = batt.get("device_id")
        if not did: return batt
        batt["sub_units"]       = fetch_battery_subunits(site_id, did)
        batt["vendor"]          = fetch_battery_vendor_data(site_id, did)
        batt["standing_alarms"] = fetch_standing_alarms(site_id, did, "devices")
        batt["rollup"]          = fetch_battery_rollup(site_id, did)

        # Fetch device summary page and extract revision from the Part Number field.
        # e.g. "839-01965-r06 (IQ Battery R3 - 5P)" → "R3"
        # Uses <label> tag lookup (same pattern as fetch_gateway_detail) because
        # Enphase device pages use <label> elements for field names, not plain <td>s.
        # Falls back silently to whatever BATT_REVISION_MAP already set if anything fails.
        try:
            dev_soup = fetch_soup(f"{BASE_URL}/admin/sites/{site_id}/devices/{did}")
            if dev_soup:
                raw_pn = ""
                # Enphase device pages use <label> tags for field names (same pattern
                # as fetch_gateway_detail). Searching <label> avoids false matches
                # against <th>Part Number</th> column headers in the PCU datatable.
                for lbl in dev_soup.find_all("label"):
                    if lbl.get_text(strip=True).lower() == "part number":
                        nxt = lbl.find_next_sibling()
                        if nxt:
                            raw_pn = nxt.get_text(strip=True)
                            break
                if raw_pn:
                    m = re.search(r'\(IQ Battery (R\d)', raw_pn, re.IGNORECASE)
                    if m:
                        batt["batt_revision"] = m.group(1).upper()
        except Exception as e:
            _log(yellow(f"    ⚠️  revision fetch failed for device {did}: {e}"))

        return batt

    active_ctrl  = [c for c in controllers if c.get("device_id")]
    active_batt  = [b for b in batteries if b.get("device_id")]
    skipped = [b for b in batteries if not b.get("device_id")]
    for b in skipped:
        _log(yellow(f"  ⚠️  No device_id for {b['serial']}"))

    max_workers = min(len(active_batt) + len(active_ctrl), 8)
    if max_workers > 0:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {}
            for b in active_batt:
                futures[pool.submit(_fetch_one_battery, b)] = b
            for c in active_ctrl:
                futures[pool.submit(_fetch_one_controller, c)] = c
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as e:
                    _log(yellow(f"  ⚠️  Device data fetch error: {e}"))

    for ctrl in controllers:
        iv = ctrl.get("intervals",{})
        ef = iv.get("error_flags","—")
        wf = iv.get("warning_flags","—")
        ef_s = red(f"  ⚠️  {ef}") if ef not in ("—","0","0x0","0x00","") else "  OK"
        wf_s = yellow(f"  ⚠️  {wf}") if wf not in ("—","0","0x0","0x00","") else "  OK"
        _log(f"  Controller : {ctrl['serial']}  [{ctrl['status']}]")
        _log(f"  Grid L1: {iv.get('grid_l1','—')} V  |  L2: {iv.get('grid_l2','—')} V")
        _log(f"  Error Flags: {ef}{ef_s}  |  Warning Flags: {wf}{wf_s}")
        for al in ctrl.get("standing_alarms",[]):
            _log(yellow(f"  Alarm: {al['event_type']}  ({al['started']})"))

    site_record["controllers"] = controllers

    _log(f"\n  BATTERY SUB-UNITS")
    for batt in batteries:
        if not batt.get("device_id"): continue
        sub_units = batt.get("sub_units", [])
        live      = [s for s in sub_units if s.get("avg_ac") is not None]
        flagged   = [s for s in sub_units if s.get("flagged_ac")]
        no_data   = [s for s in sub_units if s.get("no_data")]
        _log(f"  Battery {batt['serial']} → {len(sub_units)} sub-units | AC live: {len(live)} | Flagged: {len(flagged)} | No reading: {len(no_data)}")
        for s in flagged:
            _log(red(f"    ⚠️  {s['serial']} → {s['avg_ac']:.1f}V"))

    _log(f"\n  BATTERY VENDOR DATA")
    for batt in batteries:
        if not batt.get("device_id"): continue
        vd     = batt.get("vendor", {})
        flag_s = "  ⚠️  FLAGGED" if vd.get("vendor_flagged") else "  OK"

        # ── Revision fallback: if still Unknown after all fetch paths,
        # infer from vendor_format (set by _detect_format via battery_script param).
        # vendor_format "5P" → battery_script=r4 in vendor URL → R4.
        # This covers cases where BATT_REVISION_MAP has no entry and the device
        # page <label> scrape returned nothing.
        if batt.get("batt_revision", "Unknown") == "Unknown":
            vfmt = vd.get("vendor_format", "")
            if vfmt == "5P":
                batt["batt_revision"] = "R4"
                _log(yellow(f"  ℹ️  {batt['serial']}: batt_revision inferred as R4 from vendor_format=5P"))
            else:
                _log(yellow(f"  ⚠️  {batt['serial']}: batt_revision Unknown — part_num={batt.get('part_num','?')!r}  vendor_format={vfmt!r}"))

        _brev_c = batt.get("batt_revision", "Unknown")
        _log(f"  Battery : {batt['serial']}{flag_s}  (revision={_brev_c})")
        _log(f"    SoC : {vd.get('soc','—')}%")
        if _brev_c == "R4":
            _log(f"    Pack Voltage : {vd.get('pack_voltage','—')} V")
            _log(f"    DC Switch    : {vd.get('dc_switch_status','—')}")
        else:
            _log(f"    Cell Pack    : {vd.get('cell_pack','—')} V")
            _log(f"    BMU State    : {vd.get('bmu_state','—')}")
            _log(f"    Error Code   : {vd.get('error_code','—')}")

    _log(f"\n  BATTERY STANDING ALARMS")
    for batt in batteries:
        if not batt.get("device_id"): continue
        alarms = batt.get("standing_alarms", [])
        if alarms:
            for al in alarms:
                _log(yellow(f"  {batt['serial']} : {al['event_type']}  ({al['started']})"))
        else:
            _log(f"  {batt['serial']} : No standing alarms")

    site_record["batteries"] = batteries
    _log(f"\n  ✅ [{index}/{total}] Site {site_id} complete (Deep Dive)")
    return site_record
