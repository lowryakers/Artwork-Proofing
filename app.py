import os
import io
import json
import re
import time
import urllib.parse
import urllib.request
import openpyxl
from datetime import datetime
from flask import (Flask, render_template, request, redirect,
                   url_for, flash, jsonify, send_file, g)

import proof_engine

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'prodough-proof-site-2024-local')
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500 MB

# Railway injects RAILWAY_GIT_COMMIT_SHA automatically at runtime
_raw_sha = os.environ.get('RAILWAY_GIT_COMMIT_SHA', '')
_GIT_SHA = _raw_sha[:7] if _raw_sha else 'unknown'

_DEPLOY_TIME = datetime.now().strftime('%Y-%m-%d %H:%M UTC')


@app.before_request
def _inject_version():
    g.git_sha     = _GIT_SHA
    g.deploy_time = _DEPLOY_TIME

BASE_DIR              = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR            = os.path.join(BASE_DIR, 'uploads')
GTIN_STORE_PATH       = os.path.join(UPLOAD_DIR, 'gtin_store.json')
GTIN_SHEET_CFG_PATH   = os.path.join(UPLOAD_DIR, 'gtin_sheet_config.json')
os.makedirs(UPLOAD_DIR, exist_ok=True)

_sheet_cache: dict = {'rows': None, 'fetched_at': 0.0, 'url': ''}
_SHEET_CACHE_TTL = 300  # seconds

ALLOWED_EXTS = {'.pdf', '.ai', '.png', '.jpg', '.jpeg', '.tiff', '.tif', '.eps'}

CHECK_LABELS = {
    'gtin':     'GTIN / Barcode',
    'netwt':    'Nutrition Panel vs Net Weight',
    'nfp':      'Nutrition Facts Panel',
    'front_callout': 'Front Call-Outs vs NFP',
    'eyemark':  'Eyemark Contrast',
    'spelling': 'Spelling / Brand Name',
    'fda':      'FDA Audit Risk',
    'prep':     'Prep Block Type',
    'ingredients': 'Ingredient Statement Changes',
    'claims':   'Claims Review',
    'wind':     'Wind Direction',
    'specs':    'Print Specs',
    'item_reference': 'Converter Item Reference vs SKU',
}


@app.template_filter('basename_filter')
def basename_filter(path):
    return os.path.basename(path) if path else ''


# ── GTIN store ────────────────────────────────────────────────────────────────

def _load_gtin_store():
    if os.path.exists(GTIN_STORE_PATH):
        try:
            with open(GTIN_STORE_PATH) as f:
                return json.load(f)
        except Exception:
            pass
    return None


def _save_gtin_store(rows: list, source_filename: str) -> dict:
    for row in rows:
        gtin = str(row.get('gtin', ''))
        if not gtin:
            row['_valid'] = False
            row['_error'] = 'Missing GTIN'
        elif not gtin.isdigit():
            row['_valid'] = False
            row['_error'] = 'Non-numeric characters'
        elif len(gtin) != 12:
            row['_valid'] = False
            row['_error'] = f'{len(gtin)} digits (expect 12)'
        else:
            row['_valid'] = True
            row['_error'] = None
    store = {
        'uploaded_at': datetime.now().isoformat(),
        'filename': source_filename,
        'row_count': len(rows),
        'error_count': sum(1 for r in rows if not r.get('_valid')),
        'rows': rows,
    }
    with open(GTIN_STORE_PATH, 'w') as f:
        json.dump(store, f)
    return store


# ── Master-list source (env-authoritative — no Google Sheet fallback) ─────────
#
# There is exactly one correct source for master SKU data: GTIN_SHEET_URL,
# pointed at ReadyDoc's master.csv. A cached runtime file (written by the UI,
# or by a successful sync) used to be allowed to WIN over that env var — so
# changing GTIN_SHEET_URL in Railway silently did nothing until a redeploy
# wiped the file, with no log line saying so. Same failure shape as the
# READYDOC_TOKEN 401: a configuration change that appears to work and doesn't.

MASTER_ALLOW_EXTERNAL = os.environ.get('MASTER_ALLOW_EXTERNAL', 'false').strip().lower() in ('1', 'true', 'yes')

# The known ReadyDoc host, used only when READYDOC_URL isn't set. Run c2beb887
# rejected GTIN_SHEET_URL=app.powder-ops.com/... outright because READYDOC_URL
# wasn't configured on that service — "no host to verify against" refused the
# one host that should always be accepted. A hardcoded guess would be worse
# (silently wrong the day ReadyDoc moves), so this is a narrow, named fallback,
# not a replacement for setting READYDOC_URL.
_READYDOC_HOST_FALLBACK = 'app.powder-ops.com'


def _redact_token(url: str) -> str:
    """A url safe to print — any ?token=/&token= value replaced with ***."""
    return re.sub(r'([?&]token=)[^&]*', r'\1***', url or '')


def _url_host(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or '').lower()
    except Exception:
        return ''


def _allowed_master_host() -> str:
    """The host a master-list URL must be on. Derived from READYDOC_URL so the
    allowlist is never a hardcoded guess; falls back to the known ReadyDoc host
    only when READYDOC_URL itself isn't set, so that omission doesn't block the
    one URL that should always be accepted."""
    return _url_host(os.environ.get('READYDOC_URL', '')) or _READYDOC_HOST_FALLBACK


def _is_readydoc_host(url: str) -> bool:
    """True when `url` is on the allowed master-list host (see
    _allowed_master_host)."""
    return _url_host(url) == _allowed_master_host()


def _load_sheet_config() -> dict:
    """Resolve the master-list URL. Returns {'sheet_url': ...} on success,
    {'rejected_url': ..., 'reject_reason': ...} when a configured URL fails
    the ReadyDoc-host check, or {} when nothing is configured at all.
    """
    # 1. Environment is authoritative. A deploy-time config change must take
    #    effect immediately; a cached runtime file must never override it.
    env_url = os.environ.get('GTIN_SHEET_URL', '').strip()
    if env_url:
        if not MASTER_ALLOW_EXTERNAL and not _is_readydoc_host(env_url):
            return {'rejected_url': env_url, 'reject_reason': (
                f'GTIN_SHEET_URL ({_url_host(env_url) or "unparseable host"}) is not on the '
                'ReadyDoc host and MASTER_ALLOW_EXTERNAL is not set.')}
        cfg = {'sheet_url': env_url}
        # Carry forward sync metadata from the runtime file, never the URL.
        try:
            if os.path.exists(GTIN_SHEET_CFG_PATH):
                with open(GTIN_SHEET_CFG_PATH) as f:
                    old = json.load(f)
                for k in ('last_synced', 'row_count'):
                    if k in old:
                        cfg[k] = old[k]
        except Exception:
            pass
        return cfg
    # 2. Runtime file (set via the UI) only when no environment value exists.
    if os.path.exists(GTIN_SHEET_CFG_PATH):
        try:
            with open(GTIN_SHEET_CFG_PATH) as f:
                cfg = json.load(f)
            if cfg.get('sheet_url'):
                if not MASTER_ALLOW_EXTERNAL and not _is_readydoc_host(cfg['sheet_url']):
                    return {'rejected_url': cfg['sheet_url'], 'reject_reason': (
                        f'The saved sheet URL ({_url_host(cfg["sheet_url"]) or "unparseable host"}) is '
                        'not on the ReadyDoc host and MASTER_ALLOW_EXTERNAL is not set.')}
                return cfg
        except Exception:
            pass
    # 3. No baked default any more.
    return {}


def _save_sheet_config(cfg: dict):
    """Persist ONLY sync metadata (last_synced, row_count) into the runtime
    file, merged into whatever is already there. The URL is configuration,
    not state — persisting it is what created the stale-override trap."""
    existing = {}
    try:
        if os.path.exists(GTIN_SHEET_CFG_PATH):
            with open(GTIN_SHEET_CFG_PATH) as f:
                existing = json.load(f)
    except Exception:
        pass
    for k in ('last_synced', 'row_count'):
        if k in cfg:
            existing[k] = cfg[k]
    with open(GTIN_SHEET_CFG_PATH, 'w') as f:
        json.dump(existing, f)


def _log_host_check_once(candidate_url: str) -> None:
    """Log the master-URL host-allowlist comparison once per run, so 'why is
    the master list empty' is a two-second answer instead of a guess (run
    c2beb887: the guard was silently refusing the correct host)."""
    cand_host = _url_host(candidate_url)
    allowed_host = _allowed_master_host()
    verdict = 'allowed' if cand_host == allowed_host else 'rejected'
    print(f'[master] host check: GTIN_SHEET_URL host={cand_host}')
    print(f'         READYDOC_URL host={allowed_host}  -> {verdict}')


def _log_master_source_once(gtin_rows: list) -> None:
    """One line per run stating exactly which master-list source was used —
    env, runtime file, rejected, or none — token redacted. Answers 'which
    feed am I actually reading' in a second instead of an afternoon."""
    cfg = _load_sheet_config()
    candidate = cfg.get('sheet_url') or cfg.get('rejected_url')
    if candidate:
        _log_host_check_once(candidate)
    if cfg.get('rejected_url'):
        print(f'[master] source=rejected url={_redact_token(cfg["rejected_url"])} '
             f'reason="{cfg.get("reject_reason", "")}"')
        return
    url = cfg.get('sheet_url', '')
    if not url:
        print('[master] source=none (GTIN_SHEET_URL unset, no runtime config on file)')
        return
    env_url = os.environ.get('GTIN_SHEET_URL', '').strip()
    source = 'env' if env_url and url == env_url else 'runtime_file'
    print(f'[master] source={source}  url={_redact_token(url)}  rows={len(gtin_rows)}')




def _sheet_url_to_csv(url: str) -> str:
    """Resolve a master-list URL to something that returns CSV.

    Handles Google Sheets in any of its share/edit/published shapes, and also a
    plain endpoint that already serves CSV — which is what ReadyDoc's
    /api/products/master.csv is. Before, anything that was not a Google Sheets
    link raised unless it happened to contain 'output=csv', so pointing this at
    ReadyDoc silently fell back to the last cached copy.
    """
    import re
    url = (url or '').strip()
    if not url:
        raise ValueError('No master list URL is configured.')
    if 'export?format=csv' in url or 'output=csv' in url:
        return url
    # Published-to-web format: /spreadsheets/d/e/LONG_KEY/pubhtml
    m = re.search(r'(https://docs\.google\.com/spreadsheets/d/e/[a-zA-Z0-9_-]+)/pub', url)
    if m:
        return f'{m.group(1)}/pub?output=csv'
    # Standard share/edit format: /spreadsheets/d/SHEET_ID/...
    m = re.search(r'/spreadsheets/d/([a-zA-Z0-9_-]+)', url)
    if m and m.group(1) != 'e':
        sheet_id = m.group(1)
        gid_m = re.search(r'[#&?]gid=(\d+)', url)
        gid_part = f'&gid={gid_m.group(1)}' if gid_m else ''
        return f'https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv{gid_part}'
    # Not Google Sheets. Accept it if it plausibly serves CSV directly; the
    # fetch will fail loudly enough on its own if it does not.
    path = re.sub(r'[?#].*$', '', url)
    if url.startswith(('http://', 'https://')) and (path.endswith('.csv') or '/master.csv' in path):
        return url
    raise ValueError(
        'Not a recognized master list URL. Paste a Google Sheets share URL, '
        'or a link that serves CSV directly (ending in .csv).')


def _fetch_sheet_rows(csv_url: str) -> list:
    """Download and parse the Master SKU Google Sheet CSV.
    Returns unified rows used for both GTIN checking and spec validation.
    """
    req = urllib.request.Request(csv_url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=15) as resp:
        content = resp.read().decode('utf-8-sig')
    return _parse_master_csv(content)


# Spec-column values that mean "does not apply to this SKU".
_NA_SENTINELS = frozenset({'na', 'n/a', 'n.a.', 'none', 'not applicable', '-', '—', '–'})


def _parse_master_csv(content: str) -> list:
    """Validate and parse a master-list CSV body into unified rows. Split from
    the download so a test can stub the fetch with a local file and still run
    the exact parser production uses."""
    import csv as _csv
    # A 200 response is not proof of a good feed. The master feed has answered
    # "Not authenticated" (a plain-text 200, no HTTP error) and served login HTML;
    # parsing either yields zero rows with no exception, so a broken feed looked
    # exactly like an empty master list. Reject non-CSV bodies loudly so the
    # failure surfaces instead of silently degrading every downstream check.
    _head = content.lstrip()[:300].lower()
    if not content.strip():
        raise ValueError('Master feed returned an empty response.')
    if _head.startswith(('<!doctype', '<html', '{', '[')):
        raise ValueError('Master feed returned HTML/JSON, not CSV — likely a login or '
                         'error page. Check the master list URL and access token.')
    for _marker in ('not authenticated', 'unauthorized', 'access denied',
                    'permission denied', 'sign in', 'error 401', 'error 403'):
        if _marker in _head:
            raise ValueError(f'Master feed responded "{_marker}" — check the ReadyDoc '
                             'token / master list URL.')

    reader = _csv.DictReader(io.StringIO(content))
    rows = []
    for row in reader:
        d = {k.strip().lower(): (v.strip() if v else '') for k, v in row.items() if k}

        def _get(*keys):
            for k in keys:
                v = d.get(k, '')
                if v and v.lower() != 'nan':
                    return v
            return ''

        # "NA" in a spec column is a positive statement — this check does not
        # apply to the SKU (a shrink sleeve has no eyemark) — not a value and
        # not a gap. Read as a value it became a colour: "spec requires NA ...
        # change the eyemark fill to pure NA (#000000)" on every sleeve (run
        # 142db86d). Each such field is recorded and the engine marks the
        # check NOT_APPLICABLE. A blank is NOT a sentinel: for a required
        # value like fill weight it means missing data.
        not_applicable = set()

        def _spec(field, *keys):
            v = _get(*keys)
            if v.strip().lower() in _NA_SENTINELS:
                not_applicable.add(field)
                return ''
            return v

        flavor   = _get('flavor', 'product name', 'name', 'updated naming', 'product title')
        sku      = _get('sku', 'variant sku')
        gtin_raw = _get('gtin/barcode', 'gtin/barcode#', 'gtin / upc', 'gtin/upc',
                        'gtin', 'upc', 'barcode')
        pkg      = _get('packaging type', 'package', 'type')
        mat      = _spec('material', 'material', 'material order', 'substrate')
        zipper   = _spec('zipper', 'zipper')
        print_p  = _spec('print_process', 'print', 'print process')

        # A spec value that is present but cannot be parsed must never vanish
        # into None — downstream that reads exactly like "not on file", and a
        # check that silently doesn't compare is a false pass. Record the raw
        # value per field so the engine can say "could not evaluate".
        unparseable = {}

        def _to_float(v, field=None):
            if not v:
                return None
            # Strip common unit suffixes before converting (e.g. "254mm" → 254.0)
            v_clean = re.sub(r'\s*(?:mm|cm|in|inch(?:es)?|ft|g|oz|lbs?)\s*$', '',
                             str(v).strip(), flags=re.IGNORECASE)
            try:
                return float(v_clean) if v_clean else None
            except (ValueError, TypeError):
                # NA sentinels never reach here (_spec); "TBD" is not "not
                # applicable", it is a value nobody has supplied yet.
                if field:
                    unparseable[field] = str(v).strip()
                return None

        # The live master list heads these "Trim length (mm)" / "Trim width (mm)";
        # without those spellings the trim columns were never read at all.
        trim_length = _to_float(_spec('trim_length_mm', 'trim length (mm)', 'trim length', 'length mm', 'trim l',
                                     'height mm', 'trim h'), 'trim_length_mm')
        trim_width  = _to_float(_spec('trim_width_mm', 'trim width (mm)', 'trim width', 'width mm', 'trim w', 'w mm'),
                                'trim_width_mm')
        gusset      = _to_float(_spec('gusset_mm', 'gusset dimension', 'gusset'), 'gusset_mm')
        front_panel = _to_float(_spec('front_panel_mm', 'front panel dimension', 'front panel'), 'front_panel_mm')

        wind_raw    = _spec('wind_direction', 'wind direction', 'wind', 'winding')
        wind        = re.sub(r'[^\d]', '', wind_raw)[:1]

        # Actual fill weight per the production formula — the external truth the
        # nutrition-panel-vs-net-weight check reconciles against. Not on the
        # artwork; it belongs here in the master list next to the rest of the SKU
        # data. Absent for a SKU → that check degrades to UNVERIFIED.
        # Which formula the fill weight belongs to. Compared with the approved
        # panel's formula before the fill weight is trusted (formula provenance).
        formula_ref     = _get('formula ref', 'formula reference', 'formula', 'formula id')
        formula_version = _get('formula version', 'formula ver', 'formula rev')

        # Not a _spec field: every food SKU has a fill weight, so "NA" here is a
        # bad value (could not evaluate), never "does not apply".
        fill_weight = _to_float(_get('fill weight (g)', 'fill weight', 'fill weight g',
                                     'fill wt (g)', 'fill wt', 'fill_weight_g',
                                     'net fill weight', 'net fill (g)'), 'fill_weight_g')

        # Approved servings-per-container from the current, approved NFP — lets the
        # superseded-NFP check catch artwork embedding an old panel. Optional.
        approved_servings = _to_float(_get('approved servings per container',
                                           'approved servings', 'nfp servings per container',
                                           'servings per container (approved)'),
                                      'approved_servings_per_container')

        pms_colors  = _spec('pms_spot_colors', 'pms spot colors', 'pms colors', 'spot colors', 'pantone')
        hex_colors  = _spec('hex_spot_colors', 'hex spot colors', 'hex colors')
        eye_mark    = _spec('eye_mark_color', 'eye mark color', 'eye mark', 'eyemark color', 'eyemark')
        # Blank eyemark = no eyemark requirement for this SKU (78 of 156 rows).
        if not eye_mark:
            not_applicable.add('eye_mark_color')

        die_raw      = _spec('die_line_required', 'die line required', 'die line', 'die lines').strip().lower()
        die_required = die_raw in ('yes', 'y', 'true', '1')

        # Normalize GTIN — Excel stores long integers as floats (e.g. 850012345678.0)
        gtin_str = str(gtin_raw).strip().replace(' ', '')
        if '.' in gtin_str and gtin_str.replace('.', '').isdigit():
            try:
                gtin_str = str(int(float(gtin_str)))
            except (ValueError, OverflowError):
                pass

        if not flavor and not gtin_str:
            continue  # skip blank rows

        gtin_valid = bool(gtin_str) and gtin_str.isdigit() and len(gtin_str) == 12

        rows.append({
            'flavor':            str(flavor).strip().lower(),
            'sku':               str(sku).strip(),
            'gtin':              gtin_str,
            '_valid':            gtin_valid,
            '_error':            None if gtin_valid else (
                'Missing GTIN'       if not gtin_str else
                f'{len(gtin_str)} digits (expect 12)' if gtin_str.isdigit() else
                'Non-numeric'
            ),
            'packaging_type':    pkg,
            'material':          mat,
            'zipper':            zipper,
            'print_process':     print_p,
            'trim_length_mm':    trim_length,
            'trim_height_mm':    trim_length,   # alias — proof_engine uses trim_height_mm
            'trim_width_mm':     trim_width,
            'gusset_mm':         gusset,
            'front_panel_mm':    front_panel,
            'fill_weight_g':     fill_weight,
            'formula_ref':       formula_ref,
            'formula_version':   formula_version,
            'approved_servings_per_container': approved_servings,
            'wind_direction':    wind,
            'pms_spot_colors':   pms_colors,
            'hex_spot_colors':   hex_colors,
            'eye_mark_color':    eye_mark,
            'die_line_required': die_required,
            '_unparseable':      unparseable,
            '_not_applicable':   sorted(not_applicable),
        })
    return rows


_MASTER_FETCH_ATTEMPTS = 3
_MASTER_FETCH_BACKOFF_S = (1.0, 2.0, 4.0)


def _is_transient_fetch_error(exc: Exception) -> bool:
    """A 5xx, a connection/timeout failure, or a reset is worth retrying; a 4xx
    (bad token, wrong URL) or a non-CSV body (our own ValueError) is not —
    retrying those only delays the same answer."""
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, ValueError):
        return False
    return isinstance(exc, (urllib.error.URLError, OSError, TimeoutError))


def _fetch_sheet_rows_with_retry(csv_url: str) -> list:
    """Fetch the master list, retrying a transient failure up to three times
    with backoff before declaring it unavailable. Run 9ffb350f lost its whole
    master list — and with it every fill weight and spec value — to a single
    HTTP 502, which is usually transient. Raises the last error if every
    attempt fails, so the caller's 'unavailable' path still fires."""
    last = None
    for attempt in range(_MASTER_FETCH_ATTEMPTS):
        try:
            return _fetch_sheet_rows(csv_url)
        except Exception as exc:
            last = exc
            if not _is_transient_fetch_error(exc) or attempt == _MASTER_FETCH_ATTEMPTS - 1:
                raise
            wait = _MASTER_FETCH_BACKOFF_S[min(attempt, len(_MASTER_FETCH_BACKOFF_S) - 1)]
            print(f'[master] fetch attempt {attempt + 1}/{_MASTER_FETCH_ATTEMPTS} failed '
                  f'({exc}); retrying in {wait:g}s')
            time.sleep(wait)
    raise last  # pragma: no cover — loop always returns or raises


def _master_list_blocker(gtin_rows: list, used_upload: bool):
    """Why this run must NOT proceed, or None. A configured master list that
    returned nothing (unavailable after retries, or a rejected URL) is an
    infrastructure failure, not a proofing result — emitting per-file verdicts
    on top of it produced run 9ffb350f's CLEAN files with no fill weights, no
    spec values and nothing read from their panels."""
    if used_upload or gtin_rows:
        return None
    cfg = _load_sheet_config()
    if cfg.get('rejected_url'):
        return ('Run aborted — the master list URL is rejected: '
                f'{cfg.get("reject_reason", "not on the ReadyDoc host")} '
                'No per-file verdicts were produced.')
    if cfg.get('sheet_url'):
        return ('Run aborted — the master list is UNAVAILABLE after '
                f'{_MASTER_FETCH_ATTEMPTS} attempts ({_sheet_cache.get("last_error") or "no rows"}). '
                'An infrastructure failure is not a proofing result; no per-file verdicts were '
                'produced. Fix the feed and re-run.')
    return None


def _get_sheet_gtin_rows(force: bool = False) -> list:
    """Return GTIN rows from the synced master list, with a 5-minute in-memory
    cache. A rejected (non-ReadyDoc) URL surfaces as an error, same as a fetch
    failure — never silently returns [] as if nothing were configured."""
    global _sheet_cache
    cfg = _load_sheet_config()
    if cfg.get('rejected_url'):
        _sheet_cache['last_error'] = cfg.get('reject_reason', 'master URL rejected')
        return []
    url = cfg.get('sheet_url', '')
    if not url:
        return []
    now = time.time()
    if (not force and _sheet_cache['url'] == url
            and _sheet_cache['rows'] is not None
            and now - _sheet_cache['fetched_at'] < _SHEET_CACHE_TTL):
        return _sheet_cache['rows']
    try:
        csv_url = _sheet_url_to_csv(url)
        rows = _fetch_sheet_rows_with_retry(csv_url)
        _sheet_cache = {'rows': rows, 'fetched_at': now, 'url': url}
        cfg['last_synced'] = datetime.now().isoformat()
        cfg['row_count'] = len(rows)
        _save_sheet_config(cfg)
        return rows
    except Exception as exc:
        _sheet_cache['last_error'] = str(exc)
        return _sheet_cache['rows'] if _sheet_cache['rows'] is not None else []


def _master_feed_status(gtin_rows: list, from_upload: bool = False) -> dict:
    """Health of the SKU master list for THIS proof run, so a broken or empty feed
    can never masquerade as a clean run. A failed feed used to degrade silently:
    GTIN, spec, and (now) fill-weight/net-weight checks simply had nothing to match
    against, with no visible cause. This makes that state loud."""
    cfg = _load_sheet_config()
    has_url = bool(cfg.get('sheet_url'))
    rejected = cfg.get('rejected_url')
    err = _sheet_cache.get('last_error')
    n = len(gtin_rows or [])
    source = ('uploaded GTIN file' if from_upload
              else 'synced master list' if has_url else 'none')

    if rejected and not from_upload:
        level = 'rejected'
        _reason = cfg.get('reject_reason') or 'the configured URL is not on the ReadyDoc host'
        msg = (f'Master list REJECTED — {_reason} '
               '0 rows loaded. Every GTIN, spec and fill-weight check was skipped.')
    elif not from_upload and not has_url:
        level = 'none'
        msg = ('Master list NOT CONFIGURED — GTIN_SHEET_URL is unset on this service. '
               '0 rows loaded. Every GTIN, spec and fill-weight check was skipped.')
    elif err and n == 0:
        level = 'error'
        msg = (f'Master list UNAVAILABLE ({err}) — proofed against 0 SKU rows. GTIN, spec, '
               'and net-weight checks could not match. Fix the feed and re-proof.')
    elif err and n > 0:
        level = 'stale'
        msg = (f'Master list refresh FAILED ({err}) — proofed against {n} cached rows, which '
               'may be stale. Verify the feed, then re-proof for current data.')
    elif n == 0:
        level = 'empty'
        msg = ('Master list returned 0 rows — GTIN, spec, and net-weight checks had nothing '
               'to match against. Confirm the feed is serving data.')
    else:
        level = 'ok'
        msg = f'Master list OK — {n} SKU rows from {source}.'

    return {'ok': level == 'ok', 'level': level, 'row_count': n,
            'error': err, 'source': source, 'message': msg}


# ── Pages ─────────────────────────────────────────────────────────────────────

@app.route('/')
def landing():
    proof_engine.load_jobs_from_disk()
    return render_template('landing.html', jobs=proof_engine.list_jobs())


@app.route('/proof')
def prodough_proof():
    return render_template('proof.html', jobs=proof_engine.list_jobs())


@app.route('/brand')
def brand_page():
    return render_template('brand.html', jobs=proof_engine.list_jobs())


@app.route('/gtin')
def gtin_page():
    store = _load_gtin_store()
    sheet_cfg = _load_sheet_config()
    # If a sheet is configured, show the live sheet rows in the table
    if sheet_cfg.get('sheet_url') and not store:
        rows = _get_sheet_gtin_rows()
        if rows:
            store = _save_gtin_store(rows, 'Google Sheets (auto-synced)')
        elif _sheet_cache.get('last_error'):
            flash(f'Sheet sync failed: {_sheet_cache["last_error"]}', 'danger')
    env_url = os.environ.get('GTIN_SHEET_URL', '')
    return render_template('gtin.html', store=store, sheet_cfg=sheet_cfg, env_sheet_url=env_url)


@app.route('/specs')
def specs_page():
    return redirect(url_for('gtin_page'))


_FILE_FALSE = {'0', 'false', 'no', 'off', 'n'}
_FILE_TRUE = {'1', 'true', 'yes', 'on', 'y'}


def _coerce_file_to_readydoc(raw, present: bool) -> bool:
    """Default is file (True), which is today's behavior.

    Accepted false values: false / 0 / no / off, and JSON false.
    Anything absent stays True so an old client keeps filing.
    """
    if not present or raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in _FILE_FALSE:
        return False
    if s in _FILE_TRUE or s == '':
        return True
    return True


def _request_file_to_readydoc() -> bool:
    """Form field, JSON body, or query. First one that carries the key wins."""
    if request.is_json:
        body = request.get_json(silent=True) or {}
        if isinstance(body, dict) and 'file_to_readydoc' in body:
            return _coerce_file_to_readydoc(body.get('file_to_readydoc'), True)
    if 'file_to_readydoc' in request.form:
        return _coerce_file_to_readydoc(request.form.get('file_to_readydoc'), True)
    if 'file_to_readydoc' in request.args:
        return _coerce_file_to_readydoc(request.args.get('file_to_readydoc'), True)
    return True


def _launch_prodough_job(file_to_readydoc: bool):
    """Save the uploaded artwork and start a ProDough proof.

    Returns (job_id or None, list of (category, message)). job_id is None when
    the run must not start. Callers flash the messages (the form) or return
    them as JSON (the API).
    """
    notes = []
    artwork_files = request.files.getlist('artwork')
    gtin_file     = request.files.get('gtin_list')

    if not artwork_files or all(f.filename == '' for f in artwork_files):
        notes.append(('danger', 'Please select at least one artwork file.'))
        return None, notes

    # GTIN data: uploaded file takes priority; fall back to synced Google Sheet
    gtin_rows = []
    _used_upload = False
    if gtin_file and gtin_file.filename:
        try:
            gtin_rows = _parse_gtin_list(gtin_file.read(), gtin_file.filename)
            if gtin_rows:
                _save_gtin_store(gtin_rows, gtin_file.filename)
                _used_upload = True
            else:
                notes.append(('warning', 'The uploaded GTIN file appears empty — falling back to synced sheet data.'))
        except Exception as exc:
            notes.append(('warning', f'Could not read the uploaded GTIN file ({exc}) — falling back to synced sheet data.'))

    if not gtin_rows:
        gtin_rows = _get_sheet_gtin_rows()  # use cache; background-refresh below
        if not gtin_rows and _sheet_cache.get('last_error'):
            notes.append(('danger', f'Master list fetch failed: {_sheet_cache["last_error"]}'))

    _blocker = _master_list_blocker(gtin_rows, _used_upload)
    if _blocker:
        print('[master] ' + _blocker)
        notes.append(('danger', _blocker))
        return None, notes

    # Kick off a background sheet refresh so the *next* proof run has fresh data
    # without blocking this one on a network round-trip.
    if _load_sheet_config().get('sheet_url'):
        import threading as _t
        _t.Thread(target=_get_sheet_gtin_rows, kwargs={'force': True}, daemon=True).start()

    if not gtin_rows:
        notes.append(('warning',
            'No SKU data available. Connect your Master SKU Sheet on the SKU Master page '
            'so the barcode and spec checks have a master list to match against.'))

    wind_direction = request.form.get('wind_direction', '').strip()
    proof_type     = request.form.get('proof_type', 'press').strip()
    prodough_config = {
        'brand_mode':    'prodough',
        'wind_direction': wind_direction,
        'proof_type':    proof_type,
    }

    spec_rows = gtin_rows  # unified sheet — same rows serve both checks

    job_id  = proof_engine.create_job([f.filename for f in artwork_files if f.filename],
                                      brand_config=prodough_config,
                                      file_to_readydoc=file_to_readydoc)
    if not _used_upload:
        _log_master_source_once(gtin_rows)
    proof_engine._update_job(job_id, master_feed=_master_feed_status(gtin_rows, _used_upload))
    job_dir = os.path.join(UPLOAD_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)

    saved, skipped = [], []
    for f in artwork_files:
        if not f.filename:
            continue
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in ALLOWED_EXTS:
            skipped.append(f.filename)
            continue
        safe = _safe_name(f.filename)
        dest = os.path.join(job_dir, safe)
        f.save(dest)
        saved.append(dest)

    if skipped:
        notes.append(('warning', f'Skipped unsupported file(s): {", ".join(skipped)}'))
    if not saved:
        notes.append(('danger', 'No supported artwork files were uploaded.'))
        return None, notes

    proof_engine.start_job(job_id, saved, gtin_rows, job_dir, brand_config=prodough_config,
                           spec_rows=spec_rows)
    return job_id, notes


@app.route('/upload', methods=['POST'])
def upload():
    job_id, notes = _launch_prodough_job(_request_file_to_readydoc())
    for category, msg in notes:
        flash(msg, category)
    if not job_id:
        return redirect(url_for('prodough_proof'))
    return redirect(url_for('result', job_id=job_id))


@app.route('/api/proof', methods=['POST'])
def api_proof():
    """Submit a proof job. Multipart field `artwork` is one or more PDFs.

    `file_to_readydoc` defaults to true (file into ReadyDoc, as today).
    false runs every check and makes no ReadyDoc call. The same field is
    accepted on the /upload form and as a query parameter.
    """
    file_to_readydoc = _request_file_to_readydoc()
    job_id, notes = _launch_prodough_job(file_to_readydoc)
    if not job_id:
        return jsonify({
            'error': notes[-1][1] if notes else 'could not start job',
            'messages': [{'level': c, 'message': m} for c, m in notes],
        }), 400
    job = proof_engine.get_job(job_id) or {}
    return jsonify({
        'job_id': job_id,
        'file_to_readydoc': bool(job.get('file_to_readydoc', True)),
        'readydoc_filing': job.get('readydoc_filing'),
        'status_url': url_for('api_status', job_id=job_id),
        'result_url': url_for('api_result', job_id=job_id),
        'summary_url': url_for('summary_json', job_id=job_id),
        'report_url': url_for('result', job_id=job_id),
        'messages': [{'level': c, 'message': m} for c, m in notes],
    }), 202


@app.route('/brand/upload', methods=['POST'])
def brand_upload():
    brand_name    = request.form.get('brand_name', '').strip()
    packaging_type = request.form.get('packaging_type', 'other')
    artwork_files = request.files.getlist('artwork')
    gtin_file     = request.files.get('gtin_list')

    if not artwork_files or all(f.filename == '' for f in artwork_files):
        flash('Please select at least one artwork file.', 'danger')
        return redirect(url_for('brand_page'))

    if not gtin_file or not gtin_file.filename:
        flash('A GTIN list is required for Brand Proof. Please upload your brand\'s SKU & GTIN spreadsheet.', 'danger')
        return redirect(url_for('brand_page'))

    try:
        gtin_rows = _parse_gtin_list(gtin_file.read(), gtin_file.filename)
    except Exception as exc:
        flash(f'Could not read the GTIN file: {exc}', 'danger')
        return redirect(url_for('brand_page'))

    if not gtin_rows:
        flash('The uploaded GTIN file appears empty. Please check the file and try again.', 'warning')

    wind_direction = request.form.get('wind_direction', '').strip()
    proof_type     = request.form.get('proof_type', 'press').strip()
    brand_config = {
        'brand_mode':      'generic',
        'brand_name':      brand_name,
        'packaging_type':  packaging_type,
        'wind_direction':  wind_direction,
        'proof_type':      proof_type,
    }

    spec_rows = gtin_rows  # unified sheet — same rows serve both checks

    job_id  = proof_engine.create_job([f.filename for f in artwork_files if f.filename],
                                      brand_config=brand_config,
                                      file_to_readydoc=_request_file_to_readydoc())
    proof_engine._update_job(job_id, master_feed=_master_feed_status(gtin_rows, from_upload=True))
    job_dir = os.path.join(UPLOAD_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)

    saved, skipped = [], []
    for f in artwork_files:
        if not f.filename:
            continue
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in ALLOWED_EXTS:
            skipped.append(f.filename)
            continue
        safe = _safe_name(f.filename)
        dest = os.path.join(job_dir, safe)
        f.save(dest)
        saved.append(dest)

    if skipped:
        flash(f'Skipped unsupported file(s): {", ".join(skipped)}', 'warning')
    if not saved:
        flash('No supported artwork files were uploaded.', 'danger')
        return redirect(url_for('brand_page'))

    proof_engine.start_job(job_id, saved, gtin_rows, job_dir, brand_config=brand_config,
                           spec_rows=spec_rows)
    return redirect(url_for('result', job_id=job_id))


@app.route('/result/<job_id>')
def result(job_id):
    job = proof_engine.get_job(job_id)
    if not job:
        flash('Job not found.', 'danger')
        return redirect(url_for('landing'))
    # Build verify_map inline — items that say "verify" or "manually" in their message
    verify_map = {}
    for r in job.get('results', []):
        items = []
        for check_name, check in r.get('checks', {}).items():
            for issue in check.get('issues', []):
                msg = issue.get('message', '')
                if 'verify' in msg.lower() or 'manually' in msg.lower():
                    items.append({'check_label': CHECK_LABELS.get(check_name, check_name),
                                  'severity': issue['severity'], 'message': msg})
            for note in check.get('notes', []):
                if 'verify' in note.lower() or 'manually' in note.lower():
                    items.append({'check_label': CHECK_LABELS.get(check_name, check_name),
                                  'severity': 'info', 'message': note})
        verify_map[r['filename']] = items
    return render_template('result.html', job=job, job_id=job_id, verify_map=verify_map)


@app.route('/debug/ocr/<job_id>/<path:filename>')
def debug_ocr(job_id, filename):
    """Show the raw OCR text extracted from a specific file in a job."""
    job = proof_engine.get_job(job_id)
    if not job:
        return 'Job not found', 404
    for r in job.get('results', []):
        if r.get('filename') == filename:
            ocr = r.get('ocr_text', '(not stored)')
            return f'<pre style="white-space:pre-wrap;font-size:13px;padding:1rem">' \
                   f'FILE: {filename}\nJOB: {job_id}\nOCR LENGTH: {len(ocr)} chars\n\n' \
                   f'{"="*60}\n{ocr}\n{"="*60}</pre>'
    return f'File {filename!r} not found in job {job_id}', 404


@app.route('/debug/ocr/<job_id>')
def debug_ocr_list(job_id):
    """List all files in a job with links to their OCR text."""
    job = proof_engine.get_job(job_id)
    if not job:
        return 'Job not found', 404
    links = ''.join(
        f'<li><a href="/debug/ocr/{job_id}/{r["filename"]}">{r["filename"]}</a></li>'
        for r in job.get('results', []) if not r.get('error')
    )
    return f'<ul>{links}</ul>'


@app.route('/viewer/<job_id>')
def viewer(job_id):
    return redirect(url_for('result', job_id=job_id))


@app.route('/summary/<job_id>.json')
def summary_json(job_id):
    """Machine-readable run summary (SKU, check, result, path used) for the
    tracker. Computed from the stored results, so it reflects dismissals."""
    job = proof_engine.get_job(job_id)
    if not job:
        return jsonify({'error': 'job not found'}), 404
    return jsonify(proof_engine.run_summary(job))


@app.route('/summary/<job_id>')
def summary(job_id):
    job = proof_engine.get_job(job_id)
    if not job:
        flash('Job not found.', 'danger')
        return redirect(url_for('landing'))
    if job['status'] != 'done':
        return redirect(url_for('result', job_id=job_id))
    return render_template('summary.html', job=job, job_id=job_id,
                           feedback_patterns=proof_engine.get_feedback_patterns())


@app.route('/history')
def history():
    proof_engine.load_jobs_from_disk()
    jobs = proof_engine.list_jobs()
    return render_template('history.html', jobs=jobs)



# ── API ───────────────────────────────────────────────────────────────────────

@app.route('/version')
def version():
    return jsonify({'sha': _GIT_SHA, 'deployed': _DEPLOY_TIME})


@app.route('/api/status/<job_id>')
def api_status(job_id):
    job = proof_engine.get_job(job_id)
    if not job:
        return jsonify({'error': 'not found'}), 404
    filed = bool(job.get('file_to_readydoc', True))
    return jsonify({
        'status':       job['status'],
        'progress':     job['progress'],
        'current_file': job['current_file'],
        'error':        job['error'],
        'file_to_readydoc': filed,
        'readydoc_filing': None if filed else proof_engine.READYDOC_CHECK_ONLY_LABEL,
    })


@app.route('/api/result/<job_id>')
def api_result(job_id):
    job = proof_engine.get_job(job_id)
    if not job:
        return jsonify({'error': 'not found'}), 404
    payload = dict(job)
    filed = bool(job.get('file_to_readydoc', True))
    payload['file_to_readydoc'] = filed
    payload['readydoc_filing'] = None if filed else proof_engine.READYDOC_CHECK_ONLY_LABEL
    return jsonify(payload)


@app.route('/api/gtin-sheet', methods=['POST'])
def api_gtin_sheet_save():
    # GTIN_SHEET_URL is now the sole, authoritative source (see _load_sheet_config).
    # This route can no longer set the master-list URL -- persisting a URL here
    # is exactly the stale-override trap this precedence change eliminates. Saying
    # {'ok': True} while quietly doing nothing would be the same silent-failure
    # shape as the bug being fixed, so it refuses instead.
    if os.environ.get('GTIN_SHEET_URL', '').strip():
        return jsonify({'ok': False, 'error': (
            'GTIN_SHEET_URL is set in the environment and is now the only source for '
            'the master list. Change it in Railway instead; this UI can no longer '
            'override it.')}), 400
    return jsonify({'ok': False, 'error': (
        'Setting the master-list URL from this UI is no longer supported. Set '
        'GTIN_SHEET_URL in the environment instead.')}), 400


@app.route('/api/gtin-sheet/sync', methods=['POST'])
def api_gtin_sheet_sync():
    cfg = _load_sheet_config()
    if cfg.get('rejected_url'):
        return jsonify({'ok': False, 'error': cfg.get('reject_reason', 'master URL rejected')}), 400
    if not cfg.get('sheet_url'):
        return jsonify({'ok': False, 'error': 'No sheet URL configured'}), 400
    try:
        rows = _get_sheet_gtin_rows(force=True)
        if rows:
            _save_gtin_store(rows, 'Google Sheets (auto-synced)')
        cfg = _load_sheet_config()
        return jsonify({'ok': True, 'row_count': len(rows), 'last_synced': cfg.get('last_synced', '')})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500



@app.route('/api/dismiss/<job_id>', methods=['POST'])
def api_dismiss(job_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': 'no data'}), 400
    ok = proof_engine.set_dismissal(
        job_id,
        data.get('filename', ''),
        data.get('check', ''),
        int(data.get('index', 0)),
        bool(data.get('dismissed', True)),
    )
    if not ok:
        return jsonify({'error': 'job not found'}), 404
    return jsonify({'ok': True})


@app.route('/api/confirm/<job_id>', methods=['POST'])
def api_confirm(job_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': 'no data'}), 400
    ok = proof_engine.set_confirmation(
        job_id,
        data.get('filename', ''),
        data.get('check', ''),
        int(data.get('index', 0)),
        bool(data.get('confirmed', True)),
    )
    if not ok:
        return jsonify({'error': 'job not found'}), 404
    return jsonify({'ok': True})


@app.route('/report/<job_id>')
def download_report(job_id):
    job = proof_engine.get_job(job_id)
    if not job or job['status'] != 'done':
        flash('Report not ready — job must complete first.', 'danger')
        return redirect(url_for('landing'))
    brand_name = job.get('brand_config', {}).get('brand_name', 'ProDough')
    buf = _generate_report(job, brand_name=brand_name)
    safe_brand = _safe_name(brand_name).replace(' ', '_')
    fname = f'{safe_brand}_Proof_{job_id}.xlsx'
    return send_file(
        buf, download_name=fname, as_attachment=True,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@app.route('/image/<job_id>/<path:filename>')
def serve_image(job_id, filename):
    job_dir  = os.path.realpath(os.path.join(UPLOAD_DIR, job_id))
    img_path = os.path.realpath(os.path.join(job_dir, filename))
    if not img_path.startswith(job_dir):
        return 'Forbidden', 403
    if not os.path.exists(img_path):
        return 'Not found', 404
    return send_file(img_path, mimetype='image/png')


# ── Helpers ───────────────────────────────────────────────────────────────────

def _safe_name(name: str) -> str:
    keep = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._- ')
    return ''.join(c if c in keep else '_' for c in name)


def _parse_gtin_list(data: bytes, filename: str) -> list:
    rows = []
    if filename.lower().endswith('.csv'):
        import csv
        reader = csv.DictReader(io.TextIOWrapper(io.BytesIO(data), errors='replace'))
        for row in reader:
            rows.append({k.strip().lower(): v.strip() for k, v in row.items()})
    else:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
        for ws in wb.worksheets:
            headers = None
            for row in ws.iter_rows(values_only=True):
                if headers is None:
                    if row and any(row):
                        headers = [str(c).strip().lower() if c else '' for c in row]
                    continue
                if not any(row):
                    continue
                d = dict(zip(headers, row))
                gtin_raw = d.get('gtin/barcode#') or d.get('gtin') or d.get('barcode') or d.get('upc') or ''
                flavor   = d.get('flavor') or d.get('product name') or d.get('name') or ''
                sku      = d.get('sku') or ''
                # Excel stores long numbers as floats (e.g. 850012345678.0) — convert via int first
                if isinstance(gtin_raw, (int, float)):
                    gtin_str = str(int(gtin_raw))
                else:
                    gtin_str = str(gtin_raw).strip().replace(' ', '')
                    if '.' in gtin_str and gtin_str.replace('.', '').replace('-', '').isdigit():
                        try:
                            gtin_str = str(int(float(gtin_str)))
                        except (ValueError, OverflowError):
                            pass
                rows.append({
                    'gtin':   gtin_str,
                    'flavor': str(flavor).strip().lower(),
                    'sku':    str(sku).strip(),
                })
    return [r for r in rows if r.get('gtin') and r['gtin'] not in ('', 'nan')]


def _generate_report(job: dict, brand_name: str = 'ProDough') -> io.BytesIO:
    from openpyxl.styles import Font, PatternFill, Alignment

    dismissals = job.get('dismissals', {})

    def is_dismissed(filename, check_name, idx):
        return dismissals.get(f"{filename}|{check_name}|{idx}", False)

    hdr_font  = Font(bold=True, color='FFFFFF')
    hdr_blue  = PatternFill('solid', fgColor='1A56A0')
    hdr_gray  = PatternFill('solid', fgColor='6C757D')
    fill_crit = PatternFill('solid', fgColor='FFD0D0')
    fill_warn = PatternFill('solid', fgColor='FFF3CD')
    fill_ok   = PatternFill('solid', fgColor='D4EDDA')
    wrap      = Alignment(wrap_text=True, vertical='top')
    center    = Alignment(horizontal='center', vertical='top')

    wb = openpyxl.Workbook()

    # ── Sheet 1: Summary ──────────────────────────────────────────────────────
    ws1 = wb.active
    ws1.title = 'Summary'
    ws1.merge_cells('A1:E1')
    ws1['A1'] = f'{brand_name} Artwork Proof Report'
    ws1['A1'].font = Font(bold=True, size=14)
    ws1['A2'] = f'Job: {job["id"]}'
    ws1['B2'] = f'Date: {job["created"][:10]}'
    ws1['C2'] = f'Files proofed: {len(job["results"])}'
    # Verification completeness — one line: how many SKUs were fully checked.
    _vline = (job.get('summary') or {}).get('verification_line')
    if _vline:
        cvl = ws1.cell(row=2, column=4, value=_vline)
        cvl.alignment = Alignment(wrap_text=True, vertical='center')
        if (job.get('summary') or {}).get('not_fully_verified_count'):
            cvl.font = Font(bold=True, color='9C4200')
    # Approved-panel verification — its own one line: how many SKUs were
    # checked against a signed-off panel of record in ReadyDoc.
    _pline = (job.get('summary') or {}).get('panel_verification_line')
    if _pline:
        cpl = ws1.cell(row=2, column=5, value=_pline)
        cpl.alignment = Alignment(wrap_text=True, vertical='center')
        if (job.get('summary') or {}).get('panel_not_verified_count'):
            cpl.font = Font(bold=True, color='9C4200')
    # ReadyDoc panel-FEED status: what actually happened on the lookups
    # themselves (succeeded / not configured / 404 / rejected / down), as
    # distinct from panel_verification_line above (which SKUs verified). A
    # genuinely broken feed gets the loud banner below instead — shown here
    # only for the quieter cases (worked fine, no panel records filed) so the
    # same sentence doesn't appear twice.
    _pfeed_summary = (job.get('summary') or {}).get('panel_feed_status') or {}
    _pfeed_line = _pfeed_summary.get('message')
    if _pfeed_line and _pfeed_summary.get('ok'):
        cpf = ws1.cell(row=2, column=6, value=_pfeed_line)
        cpf.alignment = Alignment(wrap_text=True, vertical='center')
    # Master-feed + ReadyDoc panel-feed health banner — a broken/empty SKU feed,
    # or a uniform panel-lookup failure (a rejected token, a down service), must
    # be loud, not silent. Stacked in the same banner row when both apply.
    _mf = job.get('master_feed')
    _pfeed = (job.get('summary') or {}).get('panel_feed_status') or {}
    _mf_bad = bool(_mf and not _mf.get('ok'))
    _pfeed_bad = bool(_pfeed and not _pfeed.get('ok') and _pfeed.get('message'))
    if _mf_bad or _pfeed_bad:
        ws1.merge_cells('A3:E3')
        _lines = []
        if _mf_bad:
            _lines.append('⚠  MASTER LIST — ' + _mf.get('message', ''))
        if _pfeed_bad:
            _lines.append('⚠  ' + _pfeed.get('message', ''))
        c = ws1.cell(row=3, column=1, value='\n'.join(_lines))
        c.font = Font(bold=True, color='FFFFFF')
        _level = (_mf or {}).get('level') if _mf_bad else _pfeed.get('level')
        c.fill = PatternFill('solid',
                             fgColor='C0392B' if _level in ('error', 'none', 'unauthorized',
                                                            'server_error', 'network', 'disabled')
                             else 'B8860B')
        c.alignment = Alignment(wrap_text=True, vertical='center')
        ws1.row_dimensions[3].height = 30 * len(_lines)
    else:
        ws1.append([])
    for col, hdr in enumerate(['File', 'Overall Status', 'Critical', 'Warnings', 'Notes',
                               'Checks run', 'Checks skipped', 'Checks disabled / not applicable'], 1):
        c = ws1.cell(row=4, column=col, value=hdr)
        c.font = hdr_font
        c.fill = hdr_blue
        c.alignment = center

    fill_incomplete = PatternFill('solid', fgColor='FFE5B4')
    for r in job['results']:
        _run = r.get('checks_run') or []
        _skipped = r.get('checks_skipped') or r.get('unverified_checks') or []
        _disabled = r.get('checks_disabled') or []
        _na = r.get('checks_not_applicable') or []
        ws1.append([r['filename'], r.get('severity', 'error').upper(),
                    r.get('critical_count', 0), r.get('warning_count', 0), r.get('info_count', 0),
                    f'{len(_run)}: ' + ', '.join(_run) if _run else '0',
                    f'{len(_skipped)}: ' + ', '.join(_skipped) if _skipped else '0',
                    '; '.join(x for x in (
                        ', '.join(_disabled) + ' (by configuration)' if _disabled else '',
                        ', '.join(_na) + ' (not applicable to this SKU)' if _na else '') if x)])
        sev = r.get('severity', 'error')
        f = (fill_crit if sev == 'critical' else fill_warn if sev == 'warning'
             else fill_ok if sev == 'clean' else fill_incomplete if sev == 'incomplete' else None)
        if f:
            for col in range(1, 9):
                ws1.cell(row=ws1.max_row, column=col).fill = f
        if _skipped:
            ws1.cell(row=ws1.max_row, column=7).font = Font(bold=True, color='9C4200')

    ws1.column_dimensions['A'].width = 45
    for col in ['B', 'C', 'D', 'E']:
        ws1.column_dimensions[col].width = 14
    ws1.column_dimensions['F'].width = 40
    ws1.column_dimensions['G'].width = 40
    ws1.column_dimensions['H'].width = 40

    # ── Reader Provenance — which reader produced each panel field ────────────
    # Run 9ffb350f could not tell a value read cleanly from the panel crop from
    # one scraped off the whole page, or from one never read at all. This sheet
    # makes that distinction visible per file, per field. A page_regex value is
    # a warning, not data: it was deliberately NOT used by any check.
    _PROV_FIELDS = ('serving_size_g', 'serving_size_cups', 'servings_per_container',
                    'serving_size_desc', 'declared_net_weight_g', 'unit_count')
    _PROV_LABEL = {'nfp_crop': 'nfp_crop (isolated panel crop)',
                   'vision_struct': 'vision_struct (full-page vision)',
                   'page_regex': 'PAGE_REGEX — not used by any check', None: 'absent — NOT RUN'}
    wsp = wb.create_sheet('Reader Provenance', 1)
    wsp.merge_cells('A1:H1')
    wsp['A1'] = 'READER PROVENANCE — which reader produced each panel field'
    wsp['A1'].font = Font(bold=True, size=12)
    wsp['A2'] = ('nfp_crop = read from the isolated, geometrically-located Nutrition Facts crop '
                 '(authoritative). vision_struct = full-page vision structured read. '
                 'PAGE_REGEX = scraped from the whole-page OCR and NOT used by any check. '
                 'A full-page vision serving read the crop did not confirm is likewise NOT used. '
                 'absent = never read; dependent checks report NOT RUN.')
    wsp['A2'].alignment = wrap
    wsp.merge_cells('A2:H2')
    wsp.row_dimensions[2].height = 45
    _FRONT_FIELDS = ('declared_net_weight_g', 'unit_count')
    # Front call-out rings, one column per NFP field a ring can declare: the
    # number, the caption it was bound to, the reader, and the verdict.
    _RING_COLS = (('calories', 'Calories'), ('protein_g', 'Protein'), ('added_sugar_g', 'Added Sugars'))
    _hdrs = (['File'] + [f'{k} (front panel)' if k in _FRONT_FIELDS else k for k in _PROV_FIELDS]
             + ['Unused candidates (page regex; vision without crop)', 'Panel crop read (why)']
             + [f'Front ring: {lbl}' for _, lbl in _RING_COLS]
             + ['Front rings not compared', 'Front ring read (why)'])
    for col, hdr in enumerate(_hdrs, 1):
        c = wsp.cell(row=4, column=col, value=hdr)
        c.font = hdr_font
        c.fill = hdr_blue
        c.alignment = center
    fill_prov_warn = PatternFill('solid', fgColor='FFF3CD')
    fill_prov_absent = PatternFill('solid', fgColor='FFE5B4')
    for ridx, r in enumerate([x for x in job['results'] if not x.get('error')], start=5):
        wsp.cell(row=ridx, column=1, value=r.get('filename', '')).alignment = wrap
        prov = r.get('panel_provenance') or {}
        vals = r.get('panel_values') or {}
        for cidx, k in enumerate(_PROV_FIELDS, start=2):
            src = prov.get(k)
            v = vals.get(k)
            c = wsp.cell(row=ridx, column=cidx,
                         value=(f'{v} — {_PROV_LABEL.get(src, src)}' if v not in (None, '')
                                else _PROV_LABEL[None]))
            c.alignment = wrap
            if src == 'page_regex':
                c.fill = fill_prov_warn
                c.font = Font(bold=True, color='9C4200')
            elif v in (None, ''):
                c.fill = fill_prov_absent
        pr = r.get('panel_page_regex') or {}
        vu = r.get('panel_vision_unconfirmed') or {}
        wsp.cell(row=ridx, column=len(_PROV_FIELDS) + 3,
                 value=' | '.join(r.get('nfp_crop_diag') or [])).alignment = wrap
        c = wsp.cell(row=ridx, column=len(_PROV_FIELDS) + 2,
                     value='; '.join(x for x in (
                         ', '.join(f'{k}={v}' for k, v in pr.items()),
                         ', '.join(f'{k}={v} (full-page vision, crop unconfirmed)' for k, v in vu.items()),
                     ) if x))
        pr = pr or vu
        c.alignment = wrap
        if pr:
            c.fill = fill_prov_warn
        # Front rings. Each cell says what was read, from which ring, by which
        # reader — or why nothing was (run eccfd9c9 could not tell).
        rings = r.get('front_rings') or []
        fc_check = (r.get('checks') or {}).get('front_callout') or {}
        col0 = len(_PROV_FIELDS) + 4
        for j, (field, _lbl) in enumerate(_RING_COLS):
            mine = [x for x in rings if x.get('field') == field]
            if mine:
                val = '; '.join(
                    f'{x.get("number") or "?"} — bound to "{x.get("caption") or "?"}" — {x.get("reader")} — '
                    f'{x.get("verdict")}' + (f' (NFP {x.get("nfp_value")} — {x.get("nfp_reader") or "reader not recorded"})'
                       if x.get('nfp_value') is not None else '')
                    for x in mine)
            else:
                val = ('no such ring' if fc_check.get('status') in ('OK', 'FAIL', 'UNVERIFIED', 'NOT_APPLICABLE')
                       else f'not read — {fc_check.get("status") or "check absent"}')
            c = wsp.cell(row=ridx, column=col0 + j, value=val)
            c.alignment = wrap
            if any(x.get('verdict') == 'MISMATCH' for x in mine):
                c.fill = PatternFill('solid', fgColor='F8D7DA')
                c.font = Font(bold=True, color='842029')
            elif any(x.get('verdict') == 'NOT EVALUATED' for x in mine) or val.startswith('not read'):
                c.fill = fill_prov_absent
        others = [x for x in rings if not x.get('field')]
        wsp.cell(row=ridx, column=col0 + len(_RING_COLS), value='; '.join(
            f'{x.get("number") or "?"} / {x.get("caption") or "?"} — {x.get("verdict")}' for x in others
        )).alignment = wrap
        wsp.cell(row=ridx, column=col0 + len(_RING_COLS) + 1, value=' | '.join(
            [f'status {fc_check.get("status") or "check absent"}'] + list(r.get('front_crop_diag') or [])
        )).alignment = wrap
    wsp.column_dimensions['A'].width = 42
    for col in 'BCDEFG':
        wsp.column_dimensions[col].width = 30
    wsp.column_dimensions['H'].width = 44
    for col in 'IJKLMN':
        wsp.column_dimensions[col].width = 36

    # ── Errored files — their own section, never grey info rows ────────────────
    # A file that crashed produced no checks. It must not read like a clean file
    # with a note; it needs the exception text and its own place in the report.
    _err = [r for r in job['results'] if r.get('error')]
    if _err:
        wse = wb.create_sheet('Errored Files', 1)
        wse.merge_cells('A1:B1')
        wse['A1'] = f'ERRORED FILES — {len(_err)} file(s) produced NO checks (not clean)'
        wse['A1'].font = Font(bold=True, size=12, color='FFFFFF')
        wse['A1'].fill = PatternFill('solid', fgColor='C0392B')
        wse['A1'].alignment = Alignment(vertical='center')
        wse.row_dimensions[1].height = 24
        for col, hdr in enumerate(['File', 'Error'], 1):
            c = wse.cell(row=3, column=col, value=hdr)
            c.font = hdr_font
            c.fill = hdr_blue
            c.alignment = center
        for ridx, r in enumerate(_err, start=4):
            wse.cell(row=ridx, column=1, value=r.get('filename', '')).alignment = wrap
            c = wse.cell(row=ridx, column=2, value=str(r.get('error', '')))
            c.alignment = wrap
            c.fill = fill_crit
        wse.column_dimensions['A'].width = 40
        wse.column_dimensions['B'].width = 90

    # ── Sheet 2: Nutrition Panel vs Net Weight ────────────────────────────────
    # Placed directly after the summary — this class of error outranks everything
    # except a wrong barcode. One row per SKU with the full reconciliation.
    def _g(v):
        return '' if v in (None, '') else (f'{v:g}' if isinstance(v, (int, float)) else v)

    nw_rows = [(r['filename'], r.get('checks', {}).get('netwt'))
               for r in job['results'] if r.get('checks', {}).get('netwt')]
    if nw_rows:
        wsn = wb.create_sheet('Net Weight', 1)
        n_crit = sum(1 for _, nw in nw_rows if nw.get('status') == 'CRITICAL')
        n_susp = sum(1 for _, nw in nw_rows if nw.get('status') == 'SUSPECT')
        n_unv  = sum(1 for _, nw in nw_rows if nw.get('status') == 'UNVERIFIED')
        n_rev  = sum(1 for _, nw in nw_rows if nw.get('status') == 'REVIEW')
        wsn.merge_cells('A1:H1')
        wsn['A1'] = 'NUTRITION PANEL vs NET WEIGHT (must reconcile before print)'
        wsn['A1'].font = Font(bold=True, size=12)
        # UNVERIFIED here means the panel did not READ — not that fill weight was
        # missing. Word it to match the actual condition.
        _parts = []
        if n_crit:
            _parts.append(f'{n_crit} SKU(s) DO NOT reconcile')
        if n_susp:
            _parts.append(f'{n_susp} suspect read(s) to re-check')
        if n_unv:
            _parts.append(f'{n_unv} could not be reconciled — the nutrition panel did not read')
        if n_rev:
            _parts.append(f'{n_rev} overfill(s) worth confirming (not a defect)')
        banner = ('; '.join(_parts) + '.') if _parts else 'All panels reconcile to actual fill weight.'
        wsn.merge_cells('A2:H2')
        wsn['A2'] = banner
        hdrs = ['File', 'Serving (g)', 'Servings/Container', 'Implied Total (g)',
                'Declared Net (g)', 'Actual Fill (g)', 'Status', 'Diagnosis / Notes']
        for col, hdr in enumerate(hdrs, 1):
            c = wsn.cell(row=4, column=col, value=hdr)
            c.font = hdr_font
            c.fill = hdr_blue
            c.alignment = center
        row_idx = 5
        for fname, nw in nw_rows:
            diag = nw.get('diagnosis') or (nw.get('notes') or [''])[0]
            vals = [fname, _g(nw.get('serving_size_g')), _g(nw.get('servings_per_container')),
                    _g(nw.get('implied_total_g')), _g(nw.get('declared_net_weight_g')),
                    _g(nw.get('actual_fill_weight_g')), nw.get('status', ''), diag]
            for col, val in enumerate(vals, 1):
                c = wsn.cell(row=row_idx, column=col, value=val)
                c.alignment = wrap if col == 8 else center
            st = nw.get('status')
            # 'FAIL' never matches — _check_net_weight returns 'CRITICAL' — so a
            # critical net-weight row rendered with no fill at all until this line
            # named the status net_weight actually uses. REVIEW (a >=5% overfill
            # worth a glance, not a defect) gets the same amber as UNVERIFIED —
            # a green row here must mean "reconciles," never "reconciles, but…".
            fillc = (fill_crit if st == 'CRITICAL'
                    else fill_warn if st in ('UNVERIFIED', 'REVIEW', 'SUSPECT')
                    else fill_ok)
            for col in range(1, 9):
                wsn.cell(row=row_idx, column=col).fill = fillc
            row_idx += 1
        for col, w in zip('ABCDEFGH', [40, 11, 16, 15, 14, 13, 12, 70]):
            wsn.column_dimensions[col].width = w

    # ── Sheet: Approved Nutrition Panel (ReadyDoc) ────────────────────────────
    # The nutrition source of truth once a panel is approved — created LAST so
    # index=1 lands it right after Summary, ahead of Net Weight: a panel that
    # was never approved, or that the artwork contradicts, is the more
    # dangerous state (every value can be internally consistent and still be
    # wrong, transcribed from the wrong product) than a net-weight mismatch.
    panel_rows = [(r['filename'], r.get('checks', {}).get('panel'))
                 for r in job['results'] if r.get('checks', {}).get('panel')]
    if panel_rows:
        wsp = wb.create_sheet('Approved Nutrition Panel', 1)
        p_missing = sum(1 for _, p in panel_rows if p.get('status') == 'PANEL_MISSING')
        p_unavail = sum(1 for _, p in panel_rows if p.get('status') == 'PANEL_UNAVAILABLE')
        p_draft   = sum(1 for _, p in panel_rows if p.get('status') == 'PANEL_NOT_APPROVED')
        p_crit    = sum(1 for _, p in panel_rows if p.get('status') == 'CRITICAL')
        p_super   = sum(1 for _, p in panel_rows if p.get('status') == 'PANEL_SUPERSEDED')
        p_ok      = sum(1 for _, p in panel_rows if p.get('status') == 'VERIFIED')
        wsp.merge_cells('A1:E1')
        wsp['A1'] = 'ARTWORK vs APPROVED NUTRITION PANEL (source of truth outside the artwork)'
        wsp['A1'].font = Font(bold=True, size=12)
        _pparts = []
        if p_crit:
            _pparts.append(f'{p_crit} SKU(s) DIFFER from the approved panel')
        if p_missing:
            _pparts.append(f'{p_missing} have NO approved panel on file — NOT VERIFIED')
        if p_unavail:
            _pparts.append(f'{p_unavail} could not be looked up (ReadyDoc unavailable — '
                           'a config/connectivity problem, not missing data)')
        if p_draft:
            _pparts.append(f'{p_draft} panel(s) still a DRAFT — blocks print release')
        if p_super:
            _pparts.append(f'{p_super} superseded — panel revised since last proof, re-confirm')
        pbanner = ('; '.join(_pparts) + '.') if _pparts else f'All {p_ok} SKU(s) verified against an approved panel.'
        wsp.merge_cells('A2:E2')
        wsp['A2'] = pbanner
        for col, hdr in enumerate(['File', 'Status', 'Panel Version', 'Findings', 'Notes'], 1):
            c = wsp.cell(row=4, column=col, value=hdr)
            c.font = hdr_font
            c.fill = hdr_blue
            c.alignment = center
        row_idx = 5
        for fname, p in panel_rows:
            findings = '; '.join(i.get('message', '') for i in (p.get('issues') or [])
                                 if i.get('severity') == 'critical')
            pnotes = ' '.join(p.get('notes') or [])
            vals = [fname, p.get('status', ''), _g(p.get('panel_version')), findings, pnotes]
            for col, val in enumerate(vals, 1):
                c = wsp.cell(row=row_idx, column=col, value=val)
                c.alignment = wrap if col in (4, 5) else center
            st = p.get('status')
            fillc = (fill_crit if st == 'CRITICAL'
                    else fill_warn if st in ('PANEL_MISSING', 'PANEL_NOT_APPROVED',
                                             'PANEL_SUPERSEDED', 'PANEL_UNAVAILABLE')
                    else fill_ok if st == 'VERIFIED' else None)
            if fillc:
                for col in range(1, 6):
                    wsp.cell(row=row_idx, column=col).fill = fillc
            row_idx += 1
        for col, w in zip('ABCDE', [40, 20, 14, 60, 50]):
            wsp.column_dimensions[col].width = w

    # ── Sheet: Prep Block Classification ──────────────────────────────────────
    # Per-serving prep must be revised on a serving-size change; batch prep must
    # not. This tells the designer which SKUs actually need prep-copy edits.
    prep_rows = [(r['filename'], r.get('checks', {}).get('prep'))
                 for r in job['results'] if r.get('checks', {}).get('prep')]
    if prep_rows:
        wsp = wb.create_sheet('Prep Blocks')
        wsp.merge_cells('A1:C1')
        wsp['A1'] = 'PREP BLOCK CLASSIFICATION'
        wsp['A1'].font = Font(bold=True, size=12)
        for col, hdr in enumerate(['File', 'Type', 'Detail'], 1):
            c = wsp.cell(row=3, column=col, value=hdr)
            c.font = hdr_font
            c.fill = hdr_blue
            c.alignment = center
        ridx = 4
        for fname, prep in prep_rows:
            cls = (prep.get('classification') or 'undetermined')
            detail = (prep.get('notes') or [''])[0]
            for col, val in enumerate([fname, cls.upper(), detail], 1):
                c = wsp.cell(row=ridx, column=col, value=val)
                c.alignment = wrap if col == 3 else center
            ridx += 1
        for col, w in zip('ABC', [40, 14, 90]):
            wsp.column_dimensions[col].width = w

    # ── Sheets: revision-comparison findings (ingredients, claims) ────────────
    def _findings_sheet(title, heading, check_key):
        rows = []
        for r in job['results']:
            chk = r.get('checks', {}).get(check_key)
            if not chk:
                continue
            lines = ([f'[{i["severity"].upper()}] {i["message"]}' for i in chk.get('issues', [])]
                     + list(chk.get('notes', [])))
            for line in lines:
                rows.append((r['filename'], line))
        if not rows:
            return
        ws = wb.create_sheet(title)
        ws.merge_cells('A1:B1')
        ws['A1'] = heading
        ws['A1'].font = Font(bold=True, size=12)
        for col, hdr in enumerate(['File', 'Finding'], 1):
            c = ws.cell(row=3, column=col, value=hdr)
            c.font = hdr_font
            c.fill = hdr_blue
            c.alignment = center
        ridx = 4
        for fname, line in rows:
            ws.cell(row=ridx, column=1, value=fname).alignment = center
            c = ws.cell(row=ridx, column=2, value=line)
            c.alignment = wrap
            if line.startswith('[CRITICAL]'):
                c.fill = fill_crit
            elif line.startswith('[WARNING]'):
                c.fill = fill_warn
            ridx += 1
        ws.column_dimensions['A'].width = 40
        ws.column_dimensions['B'].width = 100

    _findings_sheet('Ingredient Changes', 'INGREDIENT STATEMENT CHANGES', 'ingredients')
    _findings_sheet('Claims Review', 'CLAIMS REVIEW', 'claims')

    # ── Sheet: Issues to Fix (non-dismissed) ──────────────────────────────────
    ws2 = wb.create_sheet('Issues to Fix')
    for col, hdr in enumerate(['File', 'Check', 'Severity', 'Issue / Required Action'], 1):
        c = ws2.cell(row=1, column=col, value=hdr)
        c.font = hdr_font
        c.fill = hdr_blue
        c.alignment = center

    row_idx = 2
    for r in job['results']:
        for check_name, check in r.get('checks', {}).items():
            for i, issue in enumerate(check.get('issues', [])):
                sev = issue['severity']
                dismissed = is_dismissed(r['filename'], check_name, i)
                # A CRITICAL is never hidden — even if a human dismissed it, it stays
                # visible here (annotated), and is never routed to "Reviewed OK".
                if dismissed and sev != 'critical':
                    continue
                msg = issue['message']
                if dismissed and sev == 'critical':
                    msg = '[MARKED REVIEWED — still shown: a critical cannot be dismissed away] ' + msg
                vals = [r['filename'], CHECK_LABELS.get(check_name, check_name), sev.upper(), msg]
                for col, val in enumerate(vals, 1):
                    c = ws2.cell(row=row_idx, column=col, value=val)
                    c.fill = fill_crit if sev == 'critical' else fill_warn if sev == 'warning' else PatternFill()
                    c.alignment = wrap
                row_idx += 1

    ws2.column_dimensions['A'].width = 40
    ws2.column_dimensions['B'].width = 22
    ws2.column_dimensions['C'].width = 12
    ws2.column_dimensions['D'].width = 80

    # ── Sheet 3: Reviewed / Dismissed ─────────────────────────────────────────
    if dismissals:
        ws3 = wb.create_sheet('Reviewed OK')
        for col, hdr in enumerate(['File', 'Check', 'Severity', 'Issue (Reviewed — No Action Needed)'], 1):
            c = ws3.cell(row=1, column=col, value=hdr)
            c.font = hdr_font
            c.fill = hdr_gray
            c.alignment = center

        row_idx = 2
        for r in job['results']:
            for check_name, check in r.get('checks', {}).items():
                for i, issue in enumerate(check.get('issues', [])):
                    if not is_dismissed(r['filename'], check_name, i):
                        continue
                    # A CRITICAL never lands in Reviewed OK — it stays in Issues to Fix.
                    if issue['severity'] == 'critical':
                        continue
                    vals = [r['filename'], CHECK_LABELS.get(check_name, check_name),
                            issue['severity'].upper(), issue['message']]
                    for col, val in enumerate(vals, 1):
                        ws3.cell(row=row_idx, column=col, value=val).alignment = wrap
                    row_idx += 1

        ws3.column_dimensions['A'].width = 40
        ws3.column_dimensions['B'].width = 22
        ws3.column_dimensions['C'].width = 12
        ws3.column_dimensions['D'].width = 80

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
