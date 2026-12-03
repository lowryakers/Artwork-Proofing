"""
ProDough Artwork Proofing Engine
Processes packaging PDFs through 5 checks:
  1. GTIN/barcode detection
  2. Front call-out vs Nutrition Facts Panel consistency
  3. Eyemark contrast
  4. Spelling / brand-name errors
  5. FDA compliance flags

Multi-brand support: pass brand_config={'brand_mode': 'generic', ...} to
run a lighter check set suitable for any brand's packaging artwork.
"""
import os
import re
import json
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional

# Tesseract's OpenMP build starts one thread per core per process. Files are
# proofed concurrently (_BATCH_WORKERS), so two or more Tesseract processes at
# once oversubscribe the CPU so badly that every OCR pass hits its 90s timeout
# — measured on the real pancake layflats: 2-8s per pass alone, 90s timeouts on
# every pass with just two files in parallel. One thread per process restores
# 2-13s passes under the same concurrency. Inherited by every subprocess.
os.environ.setdefault('OMP_THREAD_LIMIT', '1')

try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

try:
    import pdfplumber as _pdfplumber
    PDFPLUMBER_AVAILABLE = True
except ImportError:
    PDFPLUMBER_AVAILABLE = False

try:
    from pyzbar.pyzbar import decode as _pyzbar_decode
    PYZBAR_AVAILABLE = True
except ImportError:
    PYZBAR_AVAILABLE = False

try:
    import anthropic as _anthropic
    ANTHROPIC_AVAILABLE = bool(os.environ.get('ANTHROPIC_API_KEY'))
except ImportError:
    ANTHROPIC_AVAILABLE = False

try:
    import die_templates as _die_templates
    DIE_TEMPLATES_AVAILABLE = True
except ImportError:
    DIE_TEMPLATES_AVAILABLE = False

_UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads')

# Check-block statuses that mean "not evaluated" — a file carrying one of these
# on any check is not fully_verified, regardless of severity. PANEL_MISSING/
# PANEL_NOT_APPROVED/PANEL_SUPERSEDED are the approved-nutrition-panel gate:
# none of them says the artwork is wrong, only that nothing outside the artwork
# has confirmed it yet, which must never read as "checked and fine" either.
_NOT_VERIFIED_STATUSES = ('UNVERIFIED', 'UNKNOWN', 'NOT_RUN', 'PANEL_MISSING',
                          'PANEL_NOT_APPROVED', 'PANEL_SUPERSEDED', 'PANEL_UNAVAILABLE',
                          'PANEL_NO_VALUES')

# Checks switched off by configuration. Disabled is not the same as failed: a
# disabled check is listed in the report as such and does NOT block CLEAN;
# a check that was attempted and could not complete (NOT_RUN etc.) does.
# Both default off after runs 73096882 / 7f8ce432 — 76 CRITICALs between them,
# every one false (see _check_print_specs). Set to "true" to re-enable.
def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ('1', 'true', 'yes', 'on')


CHECK_SPOT_COLOR = _env_flag('CHECK_SPOT_COLOR', False)
CHECK_TRIM_DIMENSION = _env_flag('CHECK_TRIM_DIMENSION', False)


def _disabled_checks() -> list:
    return ([] if CHECK_SPOT_COLOR else ['spot_color']) + \
           ([] if CHECK_TRIM_DIMENSION else ['trim_dimension'])


# A check that does not apply to this SKU (its master-list spec reads "NA"):
# listed alongside the disabled checks, never skipped, never blocks CLEAN.
_NOT_APPLICABLE = 'NOT_APPLICABLE'

# Master-list spec field -> (check it switches off as a whole, label).
_NA_SPEC_CHECK = {
    'eye_mark_color': ('eyemark', 'eyemark colour'),
    'wind_direction': ('wind', 'wind direction'),
}


def _not_applicable_checks(checks: dict) -> list:
    return [k for k, c in (checks or {}).items()
            if isinstance(c, dict) and str(c.get('status', '')).upper() == _NOT_APPLICABLE]


def _apply_not_applicable_spec(checks: dict, matched_spec: dict) -> None:
    """Replace each check whose spec the master row marks "NA" with a
    NOT_APPLICABLE block: no finding, no scan, no message built from the
    sentinel as if it were a value."""
    for field in ((matched_spec or {}).get('_not_applicable') or []):
        key, label = _NA_SPEC_CHECK.get(field, (None, None))
        if key and key in checks:
            checks[key] = {'status': _NOT_APPLICABLE, 'issues': [], 'notes': [
                f'Not applicable to this SKU — the master list gives no {label} requirement.']}


def _completeness(checks: dict) -> tuple:
    """(checks_run, checks_skipped) for one file's check blocks. A check whose
    status says "not evaluated" (NOT_RUN, UNVERIFIED, UNKNOWN, PANEL_*) was
    skipped, whatever its issue list says. CLEAN is only earned when
    checks_skipped is empty — zero findings from zero checks is not a pass
    (run 9ffb350f: a file whose nutrition panel was never read filed CLEAN)."""
    run, skipped = [], []
    for k, c in (checks or {}).items():
        if not isinstance(c, dict) or str(c.get('status', '')).upper() == _NOT_APPLICABLE:
            continue
        (skipped if str(c.get('status', '')).upper() in _NOT_VERIFIED_STATUSES else run).append(k)
    return run, skipped


def _file_severity(crit, warns, suspect, review, infos, checks_skipped) -> str:
    """Severity precedence. SUSPECT READ ranks below WARNING and can never be
    critical — it means "the tool's read is doubtful," not "the label is
    wrong." INCOMPLETE replaces what would otherwise be clean/info when any
    check did not run: it is not CLEAN (nothing confirmed the file is right)
    and not SUSPECT (which implies a check ran and was unsure)."""
    if crit:
        return 'critical'
    if warns:
        return 'warning'
    if suspect:
        return 'suspect'
    if review:
        return 'review'
    if checks_skipped:
        return 'incomplete'
    if infos:
        return 'info'
    return 'clean'

# ── In-memory job store ───────────────────────────────────────────────────────

_jobs: dict = {}
_jobs_lock = threading.Lock()

# Shown on the job, the result page, and the API whenever a job did not file.
# Exact wording — a check-only result must not be readable as a filed one.
READYDOC_CHECK_ONLY_LABEL = 'Not filed to ReadyDoc (check only)'


def create_job(filenames: list, brand_config: dict = None, file_to_readydoc: bool = True) -> str:
    job_id = str(uuid.uuid4())[:8]
    # Default True: today's behavior, file the finished job into ReadyDoc.
    file_to_readydoc = bool(file_to_readydoc)
    with _jobs_lock:
        _jobs[job_id] = {
            'id': job_id,
            'status': 'pending',
            'created': datetime.now().isoformat(),
            'filenames': filenames,
            'progress': 0,
            'current_file': '',
            'results': [],
            'summary': {},
            'error': None,
            'dismissals': {},
            'confirmations': {},
            'brand_config': brand_config or {},
            'file_to_readydoc': file_to_readydoc,
            'readydoc_filing': None if file_to_readydoc else READYDOC_CHECK_ONLY_LABEL,
        }
    return job_id


def get_job(job_id: str) -> Optional[dict]:
    with _jobs_lock:
        return dict(_jobs[job_id]) if job_id in _jobs else None


def list_jobs() -> list:
    with _jobs_lock:
        return [dict(j) for j in sorted(_jobs.values(), key=lambda x: x['created'], reverse=True)]


def set_dismissal(job_id: str, filename: str, check_name: str,
                  issue_index: int, dismissed: bool) -> bool:
    with _jobs_lock:
        if job_id not in _jobs:
            return False
        key = f"{filename}|{check_name}|{issue_index}"
        if dismissed:
            _jobs[job_id]['dismissals'][key] = True
            _jobs[job_id].setdefault('confirmations', {}).pop(key, None)
        else:
            _jobs[job_id]['dismissals'].pop(key, None)
    _save_job_to_disk(job_id)
    _append_feedback_log(job_id, filename, check_name, issue_index, 'dismissed' if dismissed else 'unreviewed')
    return True


def set_confirmation(job_id: str, filename: str, check_name: str,
                     issue_index: int, confirmed: bool) -> bool:
    with _jobs_lock:
        if job_id not in _jobs:
            return False
        key = f"{filename}|{check_name}|{issue_index}"
        if confirmed:
            _jobs[job_id].setdefault('confirmations', {})[key] = True
            _jobs[job_id].get('dismissals', {}).pop(key, None)
        else:
            _jobs[job_id].setdefault('confirmations', {}).pop(key, None)
    _save_job_to_disk(job_id)
    _append_feedback_log(job_id, filename, check_name, issue_index, 'confirmed' if confirmed else 'unreviewed')
    return True


def _append_feedback_log(job_id: str, filename: str, check_name: str,
                         issue_index: int, action: str):
    """Persist confirm/dismiss decisions for learning analysis."""
    log_file = os.path.join(_UPLOAD_DIR, 'feedback_log.json')
    entry = {
        'timestamp': datetime.now().isoformat(),
        'action': action,
        'job_id': job_id,
        'filename': filename,
        'check': check_name,
        'issue_index': issue_index,
    }
    try:
        if os.path.exists(log_file):
            with open(log_file) as f:
                data = json.load(f)
        else:
            data = {'entries': []}
        data['entries'].append(entry)
        with open(log_file, 'w') as f:
            json.dump(data, f)
    except Exception:
        pass


def get_feedback_patterns() -> list:
    """Return patterns from feedback log — frequent dismissals suggest false positives."""
    log_file = os.path.join(_UPLOAD_DIR, 'feedback_log.json')
    if not os.path.exists(log_file):
        return []
    try:
        with open(log_file) as f:
            data = json.load(f)
        entries = data.get('entries', [])
    except Exception:
        return []

    from collections import Counter
    dismissed = Counter(e['check'] for e in entries if e.get('action') == 'dismissed')
    confirmed = Counter(e['check'] for e in entries if e.get('action') == 'confirmed')
    _labels = {
        'gtin': 'GTIN / Barcode', 'nfp': 'NFP', 'front_callout': 'Front Call-Outs', 'eyemark': 'Eyemark',
        'spelling': 'Spelling', 'fda': 'FDA Audit Risk',
        'wind': 'Wind Direction', 'specs': 'Print Specs',
    }
    patterns = []
    for check, count in dismissed.items():
        if count >= 3:
            patterns.append({
                'check': check,
                'label': _labels.get(check, check),
                'dismissed': count,
                'confirmed': confirmed.get(check, 0),
            })
    return sorted(patterns, key=lambda x: x['dismissed'], reverse=True)


def _update_job(job_id: str, **kwargs):
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(kwargs)


def start_job(job_id: str, pdf_paths: list, gtin_rows: list, work_dir: str,
              brand_config: dict = None, spec_rows: list = None):
    t = threading.Thread(
        target=_process_job,
        args=(job_id, pdf_paths, gtin_rows, work_dir, brand_config, spec_rows),
        daemon=True,
    )
    t.start()


# ── Disk persistence ──────────────────────────────────────────────────────────

def _save_job_to_disk(job_id: str):
    with _jobs_lock:
        if job_id not in _jobs:
            return
        job = dict(_jobs[job_id])
    job_file = os.path.join(_UPLOAD_DIR, job_id, 'job.json')
    try:
        with open(job_file, 'w') as f:
            json.dump(job, f)
    except Exception:
        pass


def load_jobs_from_disk():
    """Load previously saved jobs from disk. Called once at startup."""
    if not os.path.exists(_UPLOAD_DIR):
        return
    for entry in os.listdir(_UPLOAD_DIR):
        job_file = os.path.join(_UPLOAD_DIR, entry, 'job.json')
        if not os.path.exists(job_file):
            continue
        try:
            with open(job_file) as f:
                job = json.load(f)
            with _jobs_lock:
                if job.get('id') and job['id'] not in _jobs:
                    _jobs[job['id']] = job
        except Exception:
            pass


# Load history on import
load_jobs_from_disk()


# ── Main processing loop ──────────────────────────────────────────────────────

# How many files to proof concurrently. Each file is mostly I/O wait (the Claude
# Vision API call) interleaved with CPU-bound Tesseract; 4 overlaps the network
# latency well without oversubscribing CPU with a stampede of tesseract processes.
# Parallelism is at the FILE level only — _proof_single stays internally
# sequential (a prior nested ThreadPoolExecutor inside it caused a hang).
_BATCH_WORKERS = 4


def _public_check_state(result: str) -> str:
    """Words a person reads on a downloaded result. A check that did not run
    says 'not checked' — never 'pass'."""
    if result == 'not_run':
        return 'not checked'
    if result == 'not_applicable':
        return 'not applicable'
    return result


def _measured_values(c: dict) -> dict:
    """Scalar and small structured values the check actually recorded.

    Issues, notes, and label-copy rows are findings, not measurements, and
    long blobs (OCR) are left out so the download stays a result, not a dump.
    """
    skip = {'issues', 'notes', 'label_copy', 'status', 'skipped', 'path'}
    out = {}
    for k, v in (c or {}).items():
        if k in skip or str(k).startswith('_'):
            continue
        if isinstance(v, (str, int, float, bool)) or v is None:
            if isinstance(v, str) and len(v) > 500:
                continue
            out[k] = v
        elif isinstance(v, (list, dict)):
            try:
                blob = json.dumps(v, default=str)
            except Exception:
                continue
            if len(blob) <= 4000:
                out[k] = v
    return out


def _check_result(c: dict) -> str:
    """One word for a check block, for the tracker: fail / warn / review /
    not_run / not_applicable / pass. Never 'pass' for a check that did not run."""
    sev = {i.get('severity') for i in (c.get('issues') or [])}
    status = str(c.get('status', '')).upper()
    if 'critical' in sev:
        return 'fail'
    if sev & {'warning', 'suspect'}:
        return 'warn'
    if status == _NOT_APPLICABLE:
        return 'not_applicable'
    if status in _NOT_VERIFIED_STATUSES or c.get('skipped'):
        return 'not_run'
    if 'review' in sev:
        return 'review'
    return 'pass'


def run_summary(job: dict) -> dict:
    """Machine-readable run summary: one row per file per check (and per
    label-copy element), so the tracker can be updated without retyping:
    {sku, gtin, file, check, element, result, path, panel_version, panel_source,
    findings}. Derived from the stored results, so it reflects dismissals."""
    rows = []
    for r in job.get('results') or []:
        if not r:
            continue
        sku = (r.get('matched_spec') or {}).get('sku')
        gtins = ((r.get('checks') or {}).get('gtin') or {}).get('found_gtins') or []
        base = {'sku': sku, 'gtin': gtins[0] if len(set(gtins)) == 1 else None, 'file': r.get('filename'),
                'live_text': (r.get('live_text') or {}).get('mode', 'none')}
        if r.get('error'):
            rows.append(dict(base, check=None, element=None, result='error', state='error', path=None,
                             findings=[str(r['error'])[:300]]))
            continue
        paths = r.get('check_paths') or {}
        for k, c in (r.get('checks') or {}).items():
            if not isinstance(c, dict):
                continue
            result = _check_result(c)
            rows.append(dict(base, check=k, element=None, result=result,
                             state=_public_check_state(result),
                             measured=_measured_values(c),
                             path=paths.get(k, c.get('path')), panel_version=c.get('panel_version'),
                             panel_source=c.get('panel_source'),
                             findings=[f'{i.get("severity")}: {i.get("message")}' for i in (c.get('issues') or [])
                                       if i.get('severity') in ('critical', 'warning', 'suspect', 'review')]))
            for e in c.get('label_copy') or []:
                rows.append(dict(base, check=k, element=e['element'], result=e['result'],
                                 state=_public_check_state(e['result']) if e['result'] in ('not_run', 'not_applicable') else e['result'],
                                 path=e['path'],
                                 panel_version=c.get('panel_version'), panel_source=c.get('panel_source'),
                                 findings=[e.get('detail')] if e.get('detail') else []))
    filed = bool(job.get('file_to_readydoc', True))
    return {'job_id': job.get('id'), 'created': job.get('created'), 'files': len(job.get('results') or []),
            'file_to_readydoc': filed,
            'readydoc_filing': None if filed else READYDOC_CHECK_ONLY_LABEL,
            'rows': rows}


def _process_job(job_id: str, pdf_paths: list, gtin_rows: list, work_dir: str,
                 brand_config: dict = None, spec_rows: list = None):
    _update_job(job_id, status='running')
    _job0 = get_job(job_id) or {}
    # Missing flag (jobs saved before the switch) keeps today's behavior: file.
    _file_to_readydoc = bool(_job0.get('file_to_readydoc', True))
    _rd_token = None
    if not _file_to_readydoc:
        # Before any check thread or the publish thread exists. suppress_job
        # is what the background filer reads; the context var is what the
        # file workers inherit, so panel/snapshot GETs never leave the process.
        try:
            import readydoc
            readydoc.suppress_job(job_id)
            _rd_token = readydoc.set_calls_allowed(False)
        except Exception as exc:
            print(f'[readydoc] check-only gate not installed: {exc}')
    # Log the panel-lookup endpoint (or "not configured") once for the whole
    # run, token redacted — a GTIN/SKU key mismatch or a wrong base URL is
    # otherwise invisible in the per-SKU noise. Check-only logs that it will
    # not call, and does not call.
    try:
        import readydoc
        readydoc.log_panel_endpoint_once()
    except Exception:
        pass
    # Live-text companions (X_live.pdf next to X.pdf) ride along with their
    # print file instead of being proofed as artworks of their own.
    _pairs, _unpaired = {}, []
    if LIVE_TEXT_ENABLED:
        try:
            import live_text as _lt
            pdf_paths, _pairs, _unpaired = _lt.pair_files(list(pdf_paths))
        except Exception as _e:
            print(f'[live-text] pairing skipped: {_e}')
    total = len(pdf_paths)
    results = [None] * total          # order-safe: fill by index, never append
    _done = {'n': 0}
    _progress_lock = threading.Lock()

    def _proof_one(i, pdf_path):
        fname = os.path.basename(pdf_path)
        # The pool thread does not inherit the job thread's context, so the
        # check-only ban has to be installed here too. Every ReadyDoc call
        # this file makes — lookups, a retry, a direct _post — hits it.
        _worker_token = None
        if not _file_to_readydoc:
            try:
                import readydoc
                _worker_token = readydoc.set_calls_allowed(False)
            except Exception as exc:
                print(f'[readydoc] check-only gate not installed for {fname}: {exc}')
        try:
            res = _proof_single(pdf_path, gtin_rows, work_dir, brand_config=brand_config,
                                spec_rows=spec_rows, live_pdf=_pairs.get(pdf_path),
                                file_to_readydoc=_file_to_readydoc)
            if pdf_path in _unpaired:
                res.setdefault('live_text', {})['unpaired'] = (
                    'named as a live-text companion, but no print file of that name was uploaded; '
                    'proofed as an artwork in its own right')
        except Exception as exc:
            res = {
                'filename': fname,
                'error': str(exc),
                'checks': {},
                'severity': 'error',
                'critical_count': 0,
                'warning_count': 0,
                'info_count': 0,
                'img_web': None,
            }
        results[i] = res
        with _progress_lock:
            _done['n'] += 1
            _update_job(job_id, current_file=fname,
                        progress=int(_done['n'] / max(1, total) * 90))
        if _worker_token is not None:
            try:
                import readydoc
                readydoc.reset_calls_allowed(_worker_token)
            except Exception:
                pass

    try:
        workers = min(_BATCH_WORKERS, max(1, total))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_proof_one, i, p) for i, p in enumerate(pdf_paths)]
            for f in as_completed(futures):
                f.result()  # surface any unexpected error from the worker wrapper

        # Cross-file passes: duplicate ingredient statements (Check 7.4) and
        # front-value collisions across SKUs (Check E). Run once all files are in.
        _flag_duplicate_ingredients(results)
        _flag_cross_sku_collisions(results)
        _flag_allergen_consistency(results)

        summary = _build_summary(results)
        _update_job(job_id, status='done', progress=100,
                    results=results, summary=summary, current_file='')
        try:
            with _jobs_lock:
                _job = dict(_jobs.get(job_id) or {})
            with open(os.path.join(work_dir, 'summary.json'), 'w') as _f:
                json.dump(run_summary(_job), _f, indent=1, default=str)
        except Exception as _e:
            print(f'[summary] summary.json not written: {_e}')
        # File the results into ReadyDoc's artwork history. Off unless
        # READYDOC_URL/READYDOC_TOKEN are set, and asynchronous either way — a
        # ReadyDoc outage must not fail a proofing run that already succeeded.
        # Check-only: publish_job_async returns without starting the thread
        # and without a request. The checks above already ran.
        try:
            from readydoc import publish_job_async
            publish_job_async(job_id, results)
        except Exception as exc:
            print(f'[readydoc] publish skipped: {exc}')
    except Exception as exc:
        _update_job(job_id, status='error', error=str(exc), progress=0)
    finally:
        if _rd_token is not None:
            try:
                import readydoc
                readydoc.reset_calls_allowed(_rd_token)
            except Exception:
                pass

    _save_job_to_disk(job_id)


# ── Film vs pouch detection ───────────────────────────────────────────────────

_FILM_KEYWORDS  = {'stick', 'sachet', 'flow', 'rollstock', 'film', 'sleeve',
                   'wrapper', 'wrap', 'stickpack', 'stick_pack', 'stick-pack'}
_POUCH_KEYWORDS = {'pouch', 'bag', 'zip', 'mylar', 'doypack', 'doypak',
                   'standup', 'stand_up', 'stand-up', 'canister', 'jar',
                   'bottle', 'tub', 'container'}

# Bottle shrink-sleeve is its own format: reverse-printed clear FILM (so it gets
# the film-style vision/mirror reads) but wrapping a BOTTLE — so it must never be
# confused with a stick, and its trim comes from the locked die template.
_BOTTLE_SLEEVE_PHRASES = ('shrink sleeve', 'shrink-sleeve', 'shrinksleeve',
                          'shrink_sleeve', 'bottle sleeve', 'bottle-sleeve')
_BTL_TOKEN = re.compile(r'(?:^|[-_])btl(?:$|[-_])', re.IGNORECASE)


def _is_bottle_sleeve(fname: str, ocr_text: str = '', packaging_type: str = '') -> bool:
    """True when the file is a ProDough bottle shrink sleeve.

    Triggers on the -BTL- SKU token (every live bottle draft is WHY/PLT/BEF-BTL-*),
    an explicit shrink/bottle-sleeve phrase, or a packaging_type that says so.
    Filename/packaging_type win; OCR text is only a fallback hint.
    """
    name = (fname or '').lower()
    pt = (packaging_type or '').lower()
    if _BTL_TOKEN.search(name) or _BTL_TOKEN.search(pt):
        return True
    for phrase in _BOTTLE_SLEEVE_PHRASES:
        if phrase in name or phrase in pt:
            return True
    if 'shrink' in pt and 'sleeve' in pt:
        return True
    text = (ocr_text or '').lower()
    return any(phrase in text for phrase in _BOTTLE_SLEEVE_PHRASES)


def _is_film_rollstock(fname: str, ocr_text: str = '') -> bool:
    """Return True only when the design is clearly identified as film/rollstock.
    Defaults to False (skip eyemark check) when format is ambiguous — the check
    is meaningless on pouches and should not produce false positives.
    """
    name = fname.lower()
    text = ocr_text.lower()

    # Bottle shrink sleeves are reverse-printed clear film — treat as film so the
    # vision/mirror reads apply, and so the "bottle" keyword below never routes
    # them to the pouch (no-eyemark) branch.
    if _is_bottle_sleeve(fname, ocr_text):
        return True

    # Explicit pouch/bag indicators → not film
    for kw in _POUCH_KEYWORDS:
        if kw in name:
            return False

    # Explicit film/stick-pack indicators → apply eyemark
    for kw in _FILM_KEYWORDS:
        if kw in name:
            return True

    # Fall back to OCR text hints
    if any(kw in text for kw in _POUCH_KEYWORDS):
        return False
    if any(kw in text for kw in _FILM_KEYWORDS):
        return True

    # Cannot determine — default to skipping so pouches don't generate false positives.
    # Rename the file to include "stick", "sachet", or "film" to enable this check.
    return False


# ── Spec row matching ─────────────────────────────────────────────────────────

_SPEC_GENERIC = {
    'whey', 'protein', 'powder', 'stick', 'sticks', 'pouch', 'pouches',
    'bag', 'bags', 'bar', 'bars', 'single', 'prodough', 'pro', 'dough',
    'pack', 'sachet', 'sachets', 'blend', 'mix', 'sport', 'sports',
    'the', 'a', 'an', 'and', 'of', 'with', 'for', 'to',
}


def _spec_format(row: dict) -> str:
    """'bottle_sleeve', 'film', 'pouch' or '' — which physical format a spec row
    describes."""
    blob = ' '.join(str(row.get(k, '') or '')
                    for k in ('packaging_type', 'flavor', 'sku')).lower()
    # Bottle shrink sleeve is checked first — it is film wrapping a bottle, so it
    # would otherwise be caught by both the 'bottle' (pouch) and 'sleeve' (film)
    # keywords and mis-classified.
    if _is_bottle_sleeve('', packaging_type=blob) or ('shrink' in blob and 'sleeve' in blob):
        return 'bottle_sleeve'
    # Pouch words are tested next: a row labelled "Stick pack" contains "pack",
    # which is harmless, but "Pouch" must never be read as film.
    if any(kw in blob for kw in _POUCH_KEYWORDS):
        return 'pouch'
    if any(kw in blob for kw in _FILM_KEYWORDS):
        return 'film'
    return ''


def _match_spec_row(gtin_list: list, fname: str, spec_rows: list) -> dict:
    """Match a spec row by GTIN first, then by filename keyword matching.

    Filename matching cannot be trusted on its own to pick a FORMAT. Flavour
    keywords are compared with the format words stripped out (_SPEC_GENERIC
    holds both 'pouch' and 'stick'), so a stick file and a pouch file for the
    same flavour reduce to identical keyword sets. This used to return whichever
    row came first, which meant a stick could be checked against pouch trim
    dimensions and fail confidently for the wrong reason.

    So: collect every candidate, then split them on format. When the filename
    does not say which format it is and the candidates would be checked
    differently, return nothing — no spec check beats a wrong one, and the
    caller already treats an empty spec as "skip those checks".
    """
    if not spec_rows:
        return {}

    # 1. Exact GTIN match. A decoded barcode is unambiguous; nothing below is.
    for gtin in (gtin_list or []):
        gtin_str = str(gtin).strip()
        for row in spec_rows:
            if str(row.get('gtin', '')).strip() == gtin_str:
                return row

    # 2. Keyword match against the filename — every candidate, not the first.
    fname_lower = fname.lower()
    candidates = []
    for row in spec_rows:
        flavor = str(row.get('flavor', '')).strip().lower()
        if not flavor:
            continue
        flavor_words = re.findall(r'[a-z0-9]+', flavor)
        keywords = [w for w in flavor_words if w not in _SPEC_GENERIC and len(w) > 1]
        if not keywords:
            continue
        if all(kw in fname_lower for kw in keywords):
            candidates.append(row)

    # Bottle shrink sleeves must never be checked against stick/film trim. A
    # -BTL- file carries the "sleeve" keyword, which could otherwise pull it onto
    # a stick row (both are _spec_format=='film'). Drop stick/film rows outright
    # for a bottle-sleeve file — a wrong trim check is worse than none.
    file_is_bottle_sleeve = _is_bottle_sleeve(fname)
    if file_is_bottle_sleeve:
        candidates = [r for r in candidates if _spec_format(r) != 'film']

    if not candidates:
        return {}
    if len(candidates) == 1:
        return candidates[0]

    # 3. Several flavour matches — separate them by format.
    want = ''
    if file_is_bottle_sleeve:
        want = 'bottle_sleeve'
    elif any(kw in fname_lower for kw in _POUCH_KEYWORDS):
        want = 'pouch'
    elif any(kw in fname_lower for kw in _FILM_KEYWORDS):
        want = 'film'
    if want:
        # A bottle-sleeve file accepts a row tagged bottle_sleeve OR the generic
        # bottle (pouch) format — same physical product, different sheet wording.
        ok = {'bottle_sleeve', 'pouch'} if want == 'bottle_sleeve' else {want}
        same = [r for r in candidates if _spec_format(r) in ok]
        if len(same) == 1:
            return same[0]
        if same:
            candidates = same

    # 4. Still ambiguous. If the survivors would all check identically, any of
    # them will do; otherwise decline rather than guess.
    def _shape(r):
        return (r.get('trim_length_mm'), r.get('trim_width_mm'),
                r.get('gusset_mm'), r.get('wind_direction'), r.get('material'))

    if len({_shape(r) for r in candidates}) == 1:
        return candidates[0]
    return {}


def _select_die_template(fname: str, ocr_text: str = '', matched_spec: dict = None,
                         brand_config: dict = None):
    """Return the locked die template for a job, or None.

    A bottle shrink-sleeve job (by -BTL- token / sleeve keyword, a matched spec
    row of that format, or an explicit format=Bottle from the UI picker) loads
    the one registered die so its trim, panel map and mm constants are reused for
    every flavor without re-measuring. Flavor swaps never recalibrate."""
    if not DIE_TEMPLATES_AVAILABLE:
        return None
    matched_spec = matched_spec or {}
    brand_config = brand_config or {}
    fmt = str(brand_config.get('format') or brand_config.get('packaging_type') or '').lower()
    is_sleeve = (
        _is_bottle_sleeve(fname, ocr_text, matched_spec.get('packaging_type', ''))
        or _spec_format(matched_spec) == 'bottle_sleeve'
        or fmt in ('bottle', 'bottle_sleeve', 'sleeve', 'shrink sleeve', 'shrink_sleeve')
    )
    if is_sleeve:
        return _die_templates.get('prodough_bottle_shrink_sleeve')
    return None


def _tesseract_text(pil_img, psm: int = 6) -> str:
    """Run Tesseract on a PIL image via a temp PNG. '' on any failure.

    Matches the engine's other Tesseract calls (--oem 3, -l eng); only the input
    plumbing differs (an in-memory crop rather than a saved page)."""
    import tempfile
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as fh:
            tmp = fh.name
        pil_img.save(tmp)
        out = subprocess.run(
            ['tesseract', tmp, 'stdout', '--oem', '3', '--psm', str(psm), '-l', 'eng'],
            capture_output=True, text=True, timeout=90,
        )
        return out.stdout or ''
    except Exception:
        return ''
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# The serving-size line, anchored on the literal phrase and requiring the gram
# figure to sit inside the parentheses that follow the measure ("3/4 Cup (83g)",
# "4 Cupcakes (63g)"). A lazy 50-character window used to take the first
# "<digits>g" that landed anywhere near the words "serving size" — from ANY
# column of a multi-column layflat — which is where run 9ffb350f's 65g and 43g
# came from. 65 cannot match this: it is not inside a parenthesis that follows a
# measure word.
_SERVING_LINE_RE = re.compile(
    r'serving\s+size\s*[:\-]?\s*((?:\d+\s+\d+\s*/\s*\d+|\d+\s*/\s*\d+|\d+(?:\.\d+)?)\s*'
    r'(cups?|scoops?|sachets?|sticks?|bottles?|packets?|tbsp|tsp|'
    r'cupcakes?|crepes?|pancakes?|waffles?|cookies?|muffins?|bars?)\s*\(\s*([\d.]+)\s*g\s*\))')
_SERVINGS_PER_RE = (
    re.compile(r'(?:about\s+)?(\d+(?:\.\d+)?)\s+servings?\s+per\s+container'),
    re.compile(r'servings?\s+per\s+container[:\s]+(?:about\s+)?(\d+(?:\.\d+)?)'),
)


def _expects_nutrition_panel(brand_config: dict) -> bool:
    """Does this file carry a Nutrition or Supplement Facts panel? Every
    ProDough SKU does, and so does every food/supplement label a Brand Proof
    run handles, so the answer is yes unless a caller explicitly says the file
    has no panel (brand_config['has_nutrition_panel'] = False — e.g. a shipper
    or a die template)."""
    return (brand_config or {}).get('has_nutrition_panel', True) is not False


def _should_run_vision(pre_claude_text: str, front_ocr: str, fname: str,
                       expects_panel: bool = True) -> bool:
    """Decide whether to escalate to Claude Vision. A panel-bearing file always
    goes to vision: the isolated, geometrically-located panel crop is the ONLY
    reader allowed to supply panel fields, so there is exactly one reader path.

    This gate used to escalate on "a fill weight is on file" / "an approved
    panel is on file". Both are CONSUMERS of the panel read, not evidence about
    whether the panel is legible — so a master-list 502 (fill weight None,
    panels not yet filed) switched the panel reader off and a whole-page regex
    silently supplied 65g / 43g / 7 servings to every check (run 9ffb350f). On
    the real ProDough corpus the panel is outlined, small on a 254mm layflat
    and reverse-printed on clear film: neither pdftotext nor full-page
    Tesseract finds the words "serving size" at all, so there is no working
    page read to preserve. A file with no panel still escalates when a
    non-panel compliance read (allergens, eyemark) is incomplete.
    Pure function so the gate is unit-testable."""
    if expects_panel:
        return True
    return bool(
        _ocr_needs_vision(pre_claude_text, front_text=front_ocr)          # front callouts missing
        or _is_film_rollstock(fname, pre_claude_text)                     # eyemark read
        or not re.search(r'\bcontains?\s*:', pre_claude_text.lower())     # FALCPA line missing
    )


def _claude_vision_ocr(img_path: str) -> dict:
    """Use Claude Sonnet vision to read press-ready PDFs where text is outlined or
    reverse/mirror-printed (Tesseract returns garbage or backwards words).

    Returns a dict:
      {
        'raw_text': '<all readable text>',
        'front_callout': {'calories': int|None, 'protein_g': int|None, 'added_sugar_g': int|None},
        'nfp':           {'calories': int|None, 'protein_g': int|None, 'added_sugar_g': int|None},
      }
    The structured front/NFP values let the NFP check compare the two panels
    directly instead of regex-parsing a blob (which can't tell front from back).
    """
    _empty = {'raw_text': '', 'front_callout': {}, 'nfp': {}, 'allergens': {}, 'eyemark': {}, 'status': ''}
    if not ANTHROPIC_AVAILABLE:
        return dict(_empty, status='unavailable (ANTHROPIC_API_KEY not set or anthropic not installed)')
    try:
        import base64, io

        def _enc(pim):
            # Encode a PIL image to base64 JPEG, capped at ~1.1MP (the vision API's
            # effective processing resolution) so each view keeps maximum detail.
            im = pim
            _cap = 1_140_000
            _mp = im.width * im.height
            if _mp > _cap:
                _s = (_cap / float(_mp)) ** 0.5
                im = im.resize((max(1, int(im.width * _s)), max(1, int(im.height * _s))))
            _b = io.BytesIO()
            # High quality — JPEG artifacts on small NFP digits cause misreads
            # (e.g. 130→180, 26→24). PNG would be lossless but much larger; q95
            # preserves digit edges well within the payload budget.
            im.save(_b, format='JPEG', quality=95)
            return base64.standard_b64encode(_b.getvalue()).decode('utf-8')

        _img_b64_list = []
        if PIL_AVAILABLE:
            _base = Image.open(img_path).convert('RGB')
            # View 1: the whole package (layout + large front-callout badges).
            _img_b64_list.append(_enc(_base))
            # Views 2..N: higher-resolution slices so small text (NFP values, the
            # FDA disclaimer, ingredients) stays legible. A whole pouch squashed to
            # ~1MP renders the NFP fine print unreadable — slicing the long axis
            # multiplies effective resolution on each region.
            _W, _H = _base.size
            _longer, _shorter = max(_W, _H), min(_W, _H)
            if _longer >= 1.5 * _shorter:
                _n = min(3, max(2, round(_longer / float(_shorter))))
                _ov = 0.08
                if _H >= _W:
                    _step = _H / float(_n)
                    for _i in range(_n):
                        _y0 = max(0, int(_i * _step - _ov * _step))
                        _y1 = min(_H, int((_i + 1) * _step + _ov * _step))
                        _img_b64_list.append(_enc(_base.crop((0, _y0, _W, _y1))))
                else:
                    _step = _W / float(_n)
                    for _i in range(_n):
                        _x0 = max(0, int(_i * _step - _ov * _step))
                        _x1 = min(_W, int((_i + 1) * _step + _ov * _step))
                        _img_b64_list.append(_enc(_base.crop((_x0, 0, _x1, _H))))
        else:
            with open(img_path, 'rb') as _f:
                _img_b64_list.append(base64.standard_b64encode(_f.read()).decode('utf-8'))

        _content = [
            {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': _b64}}
            for _b64 in _img_b64_list
        ]
        _content.append({'type': 'text', 'text': (
            'These images are multiple views of ONE single food/supplement package '
            'artwork proof: the FIRST image is the whole package; any additional images '
            'are higher-resolution slices of that same package (top-to-bottom or '
            'left-to-right). They are NOT different products — combine them into one '
            'reading, and rely on the slices to read small text precisely. '
            'Some text may be mirror-reversed (print film) — read it correctly oriented.\n\n'
            'Return ONLY a JSON object (no markdown, no commentary) with this exact shape:\n'
            '{\n'
            '  "raw_text": "<every readable line of text on the package, newline-separated, '
            'including brand name, flavor, full ingredient list, allergen declarations, and '
            'any FDA disclaimer such as \\"These statements have not been evaluated...\\">",\n'
            '  "front_callout": {"calories": <number or null>, "protein_g": <number or null>, '
            '"added_sugar_g": <number or null>},\n'
            '  "nfp": {"calories": <number or null>, "protein_g": <number or null>, '
            '"added_sugar_g": <number or null>},\n'
            '  "allergens": {"contains_statement": "<exact text after the word Contains, '
            'e.g. \\"Milk\\", or null if no Contains: declaration is printed>", '
            '"detected": ["<lowercase FALCPA allergens present in the ingredients/declarations: '
            'milk, egg, fish, shellfish, tree nut, peanut, wheat, soybean, sesame>"]},\n'
            '  "eyemark": {"present": <true or false>, "color": "<black, white, or other, '
            'or null if none>"},\n'
            '  "panel": {"serving_size_g": <grams in the serving-size line, e.g. 98 from '
            '"3/4 Cup (98g)", or null>, "serving_size_desc": "<the unit portion, e.g. '
            '\\"3/4 Cup\\", \\"2 Cupcakes\\", \\"4 crepes\\", or null>", '
            '"serving_size_cups": <the cup quantity as a decimal if the serving is given in cups, '
            'e.g. 0.75 for 3/4 cup, else null>, "servings_per_container": <number, e.g. 7; parse '
            '"about 4.5" as 4.5, or null>, "net_weight_g": <grams from the front Net Wt line, e.g. '
            '454 from "Net Wt 1lb (16oz) 454g", or null>, "unit_count": <number from a front '
            '"Makes N ..." yield, e.g. 24 from "Makes 24 Cupcakes", or null>, '
            '"net_weight_from_conversion": <true only if you converted net_weight_g from oz/lb '
            'because no gram figure was printed, else false>},\n'
            '  "nfp_bbox": [<x0>, <y0>, <x1>, <y1>],  // bounding box of the Nutrition Facts '
            '(or Supplement Facts) panel in the FIRST image, as fractions of width/height in '
            '[0,1] (top-left origin): x0,y0 = top-left corner, x1,y1 = bottom-right. null if no '
            'panel is visible.\n'
            '  "dshea_disclaimer": <true or false>  // true if the pack prints the FDA/DSHEA '
            'disclaimer "These statements have not been evaluated by the Food and Drug '
            'Administration. This product is not intended to diagnose, treat, cure, or prevent any '
            'disease." (or close wording); false otherwise.\n'
            '}\n\n'
            'front_callout = the big circular badge numbers on the FRONT of the pack '
            '(e.g. "130 Calories Per Serving", "25G Protein Per Serving", "0G Added Sugar"). '
            'IGNORE marketing percentages like "100% Grass-Fed Whey" — that is NOT calories.\n'
            'nfp = the values inside the Nutrition Facts / Supplement Facts panel — read these '
            'digits CAREFULLY from the highest-resolution slice (e.g. "Calories 130", '
            '"Protein 26g", "Added Sugars 0g"). Front and NFP protein can legitimately differ '
            'by 1g — report exactly what each panel prints, do not assume they match. IGNORE any '
            'separate "protein options" / reconstituted-serving strip near the panel (e.g. '
            '"19G as packaged / 23G replace water with milk / 29G replace water with milk and add '
            'an egg") — that is a serving-suggestion menu, NOT part of the Nutrition Facts table, '
            'even when printed directly above, below, or beside it. nfp.protein_g must come only '
            'from the panel\'s own "Protein" row.\n'
            'allergens.contains_statement = the FALCPA "Contains:" line exactly as printed '
            '(whey IS milk — if you see whey, milk is an allergen). '
            'allergens.detected = list ONLY the FALCPA major allergens that are present as '
            'ACTUAL INGREDIENTS in the ingredient list (or named in a printed "Contains:" line). '
            'Include one only if it, or a clear source of it (whey/casein/milk powder → milk), '
            'literally appears in the ingredients. EXCLUDE allergens that appear only in a '
            '"may contain", "may also contain", or "manufactured/produced in a facility that also '
            'processes ..." cross-contact advisory — those are NOT ingredient allergens. Do NOT '
            'list allergens defensively or to be safe: a plant / pea / rice protein with no dairy, '
            'egg, soy, wheat, peanut, or tree-nut ingredient must return an EMPTY list. '
            'Coconut is not a tree nut and is not an allergen (FDA food allergen guidance, '
            'Jan 2025; Lowry, 12/3/2026): coconut, coconut milk, coconut milk powder, and '
            'coconut oil must not be listed, and must not make you report tree nut or require '
            'a Contains line. Almond, cashew, walnut, pecan, hazelnut, pistachio, macadamia, '
            'and the other real tree nuts still count.\n'
            'eyemark = a small SOLID-FILLED square or rectangle (the photo-eye registration '
            'mark) printed near a CORNER or EDGE of the package, separate from the barcode and '
            'from any text/logo. It is usually solid black or solid white. Report whether one is '
            'present and its fill color. This is NOT the barcode and NOT a color swatch — it is a '
            'single small filled block at the trim edge. If you cannot clearly see one, set '
            'present=false and color=null.\n'
            'panel = the serving-size line and container size, read precisely from the CURRENT '
            'Nutrition Facts panel (ignore any faint/old panel underneath) and the front '
            'net-weight declaration. serving_size_g = the grams in parentheses on the "Serving '
            'size" line (e.g. 98 from "3/4 Cup (98g)"). servings_per_container = the number on '
            'the line that literally reads "servings per container" — take ONLY the number '
            'immediately before that phrase; keep decimals and drop "about" (so "About 4.5 '
            'servings per container" → 4.5). This is NOT the "Makes N" unit count, NOT the prep '
            'block yield, and NOT any other number on the pack — if you cannot see the literal '
            '"servings per container" line, return null. net_weight_g = the metric net weight '
            'printed on the front. If the line prints a gram figure — "Net Wt. 1.23 oz (35g)" — '
            'return THAT number verbatim (35), never a conversion of the ounce figure. Convert '
            'from oz or lb ONLY when no gram figure is printed (1 oz = 28.35g, 1 lb = 453.6g), and '
            'set net_weight_from_conversion true when you do. unit_count = only from an explicit '
            'front "Makes N" yield. Return null for any panel value you cannot actually read — '
            'never guess a typical value for the product type; a guessed number is worse than null.\n'
            'nfp_bbox = locate the Nutrition Facts / Supplement Facts panel in the FIRST image '
            '(the whole-package view) and give its bounding box as fractions of the image width '
            'and height in [0,1], top-left origin: [x0, y0, x1, y1]. Be generous rather than '
            'tight. This box is used to crop and re-read the panel, so getting its location right '
            'matters more than reading its small digits here. null if no panel is visible.\n'
            'Use null for any value not visible. Numbers only (no units) for nutrition.'
        )})

        _client = _anthropic.Anthropic(api_key=os.environ['ANTHROPIC_API_KEY'])
        # Sonnet, not Haiku — this is a compliance tool and digit-reading accuracy
        # on small NFP text matters more than the per-image cost difference.
        _msg = _client.messages.create(
            model='claude-sonnet-4-6',
            max_tokens=1500,
            # Extraction, not generation: the same label must read the same way
            # every run. Unset, sampling ran at 1.0 and the same Contains line,
            # Added Sugars row and prep block read differently between runs.
            # extra_body: anthropic 1.x dropped the keyword (a TypeError), the
            # API still honours it on claude-sonnet-4-6.
            extra_body={'temperature': 0},
            messages=[{'role': 'user', 'content': _content}],
        )
        # Pick the first content block that actually carries text (a future model
        # could return a thinking/tool block first; .text on it would raise).
        _txt = ''
        for _blk in (_msg.content or []):
            if getattr(_blk, 'text', None):
                _txt = _blk.text
                break
        _out = _parse_vision_json(_txt)
        # Surface a parse failure instead of masquerading as a clean read — if the
        # JSON didn't parse, the structured fields are empty and a caller must know.
        _out['status'] = 'ok' if _out.get('_parsed') else 'parse_error (raw text only)'
        _out.pop('_parsed', None)
        return _out
    except Exception as _e:
        return dict(_empty, status='error: {}: {}'.format(type(_e).__name__, str(_e)[:160]))


def _parse_vision_json(txt: str) -> dict:
    """Parse the JSON object returned by Claude Vision, tolerating stray markdown."""
    _empty = {'raw_text': '', 'front_callout': {}, 'nfp': {}, 'allergens': {}, 'eyemark': {}}
    if not txt:
        return _empty
    try:
        # Decode from the first '{' with raw_decode rather than a greedy /\{.*\}/
        # match — greedy matching spans to the LAST '}' anywhere in the response,
        # which mis-parses when raw_text contains braces or the model appends prose.
        _start = txt.find('{')
        if _start < 0:
            return dict(_empty, raw_text=txt)
        _data, _ = json.JSONDecoder().raw_decode(txt[_start:])

        def _clean(panel):
            out = {}
            for k in ('calories', 'protein_g', 'added_sugar_g'):
                v = panel.get(k) if isinstance(panel, dict) else None
                if isinstance(v, (int, float)):
                    out[k] = int(v)
                elif isinstance(v, str) and v.strip().isdigit():
                    out[k] = int(v.strip())
            return out

        def _clean_allergens(a):
            if not isinstance(a, dict):
                return {}
            out = {}
            cs = a.get('contains_statement')
            if isinstance(cs, str) and cs.strip() and cs.strip().lower() not in ('null', 'none', 'n/a'):
                out['contains_statement'] = cs.strip()
            det = a.get('detected')
            if isinstance(det, list):
                # Coconut is not an allergen (FDA, Jan 2025; Lowry, 12/3/2026).
                # Drop it if the model lists it. A real tree nut stays.
                out['detected'] = [x for x in (str(v).strip().lower() for v in det if str(v).strip())
                                   if not _is_coconut_not_allergen(x)]
            return out

        def _clean_eyemark(e):
            if not isinstance(e, dict):
                return {}
            # Honor an explicit present:false — the model sometimes names a color
            # it considered then rejected; treating that as a confirmed eyemark
            # would let it override the pixel scan with a phantom mark.
            if e.get('present') is False:
                return {'present': False}
            out = {}
            col = e.get('color')
            if isinstance(col, str) and col.strip().lower() in ('black', 'white', 'other'):
                out['color'] = col.strip().lower()
            out['present'] = bool(e.get('present')) or ('color' in out)
            return out

        def _clean_panel(p):
            if not isinstance(p, dict):
                return {}
            out = {}
            for k in ('serving_size_g', 'serving_size_cups', 'servings_per_container',
                      'net_weight_g', 'unit_count'):
                v = p.get(k)
                if isinstance(v, (int, float)):
                    out[k] = float(v)
                elif isinstance(v, str):
                    m = re.search(r'-?\d+(?:\.\d+)?', v)
                    if m:
                        out[k] = float(m.group(0))
            desc = p.get('serving_size_desc')
            if isinstance(desc, str) and desc.strip() and desc.strip().lower() not in ('null', 'none'):
                out['serving_size_desc'] = desc.strip()
            # Whether net_weight_g was converted from an oz/lb figure rather than
            # read verbatim off a printed gram figure — lets the oz/gram
            # self-consistency check below trust a verbatim read over a
            # conversion when both are present.
            out['net_weight_from_conversion'] = bool(p.get('net_weight_from_conversion'))
            return out

        def _clean_bbox(b):
            # Normalized [x0,y0,x1,y1] in [0,1] with x0<x1, y0<y1. Reject anything else.
            if not isinstance(b, (list, tuple)) or len(b) != 4:
                return None
            try:
                x0, y0, x1, y1 = (float(v) for v in b)
            except (TypeError, ValueError):
                return None
            if not all(0.0 <= v <= 1.0 for v in (x0, y0, x1, y1)):
                return None
            if x1 - x0 < 0.02 or y1 - y0 < 0.02:
                return None
            return [x0, y0, x1, y1]

        return {
            'raw_text': str(_data.get('raw_text', '')) or txt,
            'front_callout': _clean(_data.get('front_callout', {})),
            'nfp': _clean(_data.get('nfp', {})),
            'allergens': _clean_allergens(_data.get('allergens', {})),
            'eyemark': _clean_eyemark(_data.get('eyemark', {})),
            'panel': _clean_panel(_data.get('panel', {})),
            'nfp_bbox': _clean_bbox(_data.get('nfp_bbox')),
            'dshea_disclaimer': bool(_data.get('dshea_disclaimer')),
            '_parsed': True,
        }
    except Exception:
        # Fall back to treating the whole response as raw text
        return dict(_empty, raw_text=txt)


# Every field the durable crop read is asked for, beyond serving/servings
# (handled separately). Field names match the ReadyDoc approved-panel contract
# exactly (PROMPT_2 Part A) so the artwork read and the approved panel diff
# without any renaming — see _PANEL_AMOUNT_FIELDS / _PANEL_DV_GROUPS below.
_NFP_CROP_FIELDS = (
    'serving_size_g', 'serving_size_cups', 'servings_per_container', 'calories',
    'protein_g', 'total_carbohydrate_g', 'total_carbohydrate_dv', 'dietary_fiber_g',
    'dietary_fiber_dv', 'sugar_alcohol_g', 'total_sugars_g', 'added_sugar_g',
    'added_sugars_dv', 'total_fat_g', 'total_fat_dv', 'saturated_fat_g',
    'saturated_fat_dv', 'trans_fat_g', 'cholesterol_mg', 'cholesterol_dv',
    'sodium_mg', 'sodium_dv', 'vitamin_d_mcg', 'vitamin_d_dv', 'calcium_mg',
    'calcium_dv', 'iron_mg', 'iron_dv', 'potassium_mg', 'potassium_dv',
)

_FRONT_CROP_PROMPT = (
    'These images are overlapping tiles of ONE food package artwork. Find the call-out badges on '
    'its FRONT panel: each is a big number with a short caption printed with it, inside the same '
    'ring or circle (e.g. "130" with "Calories Per Serving"). For each badge, read the number and '
    'the caption from that same badge as one unit, and report each badge ONCE, from the tile '
    'where it is fully visible. Return ONLY this JSON object:\n'
    '{"rings": [{"position": "<where the badge sits among the badges, e.g. \\"top-left\\">", '
    '"number": "<the big number exactly as printed, with any unit or % sign, e.g. \\"130\\", '
    '\\"26G\\", \\"100%\\"; null if you cannot read it>", "caption": "<the caption printed in '
    'that same badge, exactly as printed, e.g. \\"Calories Per Serving\\"; null if you cannot read '
    'it>"}], "disclaimer": "<the full text of any disclaimer that begins \\"These statements have '
    'not been evaluated\\", copied exactly as printed anywhere on the artwork (it may be small or '
    'upside down); null if none is printed>"}\n'
    'Transcribe only. Do NOT correct, infer or reconcile any number against anything else on the '
    'package (including the Nutrition Facts panel): a badge that prints 100 is "100" even if you '
    'believe it should be something else. Return {"rings": [], "disclaimer": null} if there are no '
    'badges and no disclaimer.')

# Ring caption -> the NFP field it declares. "Sugar" alone does not say added
# or total, so it binds to nothing (NOT EVALUATED) rather than to a guess.
_RING_FIELDS = (('calories', r'\bcal(?:orie)?s?\b'), ('protein_g', r'\bprotein\b'),
                ('added_sugar_g', r'\badded\s+sugars?\b'))
_RING_FIELD_LABEL = {'calories': 'Calories', 'protein_g': 'Protein', 'added_sugar_g': 'Added Sugars'}
_NUTRIENT_WORDS = r'\b(?:cal(?:orie)?s?|protein|sugars?|fat|carb(?:ohydrate)?s?|fiber|sodium)\b'


def _parse_ring(r: dict) -> dict:
    """One transcribed badge -> a ring record: the number and caption as
    printed, the NFP field its OWN caption binds it to, and its value.

      kind 'nutrient'  caption names an NFP field; number read -> compared
      kind 'claim'     not a nutrient call-out ("100% Grass-Fed") -> not compared
      kind 'no_caption' / 'no_number' / 'ambiguous' -> NOT EVALUATED"""
    num = str(r.get('number') or '').strip()
    cap = str(r.get('caption') or '').strip()
    if num.lower() in ('null', 'none'):
        num = ''
    if cap.lower() in ('null', 'none'):
        cap = ''
    rec = {'position': str(r.get('position') or '').strip(), 'number': num, 'caption': cap,
           'field': None, 'value': None, 'kind': None}
    m = re.match(r'^(<)?\s*(\d+(?:\.\d+)?)\s*(%|g|mg|cal)?\b', num, re.I)
    if m and m.group(3) == '%':
        rec['kind'] = 'claim'                     # "100% Grass-Fed", "50% Less Sugar"
        return rec
    field = next((f for f, pat in _RING_FIELDS if re.search(pat, cap, re.I)), None)
    if not cap:
        rec['kind'] = 'no_caption'
    elif field is None:
        rec['kind'] = 'ambiguous' if re.search(_NUTRIENT_WORDS, cap, re.I) else 'claim'
    elif not m:
        rec.update(field=field, kind='no_number')
    else:
        rec.update(field=field, kind='nutrient',
                   value=('<' + m.group(2)) if m.group(1) else float(m.group(2)))
    return rec


def _same_amount(a, b) -> bool:
    """Ring vs NFP amount. "<1" equals only "<1"; numbers compare as numbers."""
    if isinstance(a, str) or isinstance(b, str):
        return str(a).replace(' ', '') == str(b).replace(' ', '')
    return _num_or_none(a) == _num_or_none(b)


def _check_front_callout(front_read, full_page_front: dict, nfp_vals: dict,
                         vision_ran: bool, diag: list = None, *, nfp_sources: dict) -> dict:
    """Front call-out rings vs the Nutrition Facts panel, ring by ring.

    Each ring is read as a unit (number + caption from the same badge) and is
    compared only with the NFP field its own caption names — never by position
    or by order of appearance, never against a field another ring names.

      caption + number read, values differ  -> CRITICAL
      caption + number read, values match  -> pass
      number unreadable / caption unreadable / caption ambiguous / NFP field
        unread                              -> NOT EVALUATED for that ring
      no rings on the artwork               -> NOT_APPLICABLE
      ring read did not run or failed       -> NOT_RUN
      NFP value not from the panel crop     -> NOT EVALUATED for that ring

    nfp_sources: {field: reader} for every value in nfp_vals. Only an
    'nfp_crop' value is compared; anything else is NOT EVALUATED, never a
    match. Run aa5b6042: three files whose crop read nothing reported
    "match (NFP 120)" from a value the full-page pass supplied. Each ring
    records the NFP side's reader as nfp_reader.

    Calories is a do-not-exceed nutrient (21 CFR 101.9(g)(5)); a front call-out
    is a declaration. Run 142db86d / eccfd9c9: Toffee Cream's "100 Calories"
    ring against NFP 130."""
    nfp_vals = nfp_vals or {}
    full = {k: v for k, v in (full_page_front or {}).items() if v is not None}
    notes, issues = [], []
    why = ' | '.join(diag or [])
    if not vision_ran:
        return {'status': 'NOT_RUN', 'issues': [], 'rings': [], 'notes': [
            'NOT RUN — the front call-out rings are read by vision, which did not run on this file.']}
    if not front_read:
        return {'status': 'NOT_RUN', 'issues': [], 'rings': [], 'notes': [
            f'NOT RUN — the front ring read returned nothing ({why or "no reason recorded"}).'
            + (f' The full-page pass saw call-outs {full}; they are not compared.' if full else '')]}
    rings = [_parse_ring(r) for r in (front_read.get('rings') or []) if isinstance(r, dict)]
    if not rings:
        if full:
            return {'status': 'NOT_RUN', 'issues': [], 'rings': [], 'notes': [
                f'NOT RUN — the ring read found no badges, but the full-page pass saw call-outs {full}. '
                'Not compared; check the front call-outs by eye.']}
        return {'status': 'NOT_APPLICABLE', 'issues': [], 'rings': [], 'notes': [
            'Not applicable — no front call-out rings on this artwork.']}

    # The same field read twice with different numbers is a conflict, not a choice.
    by_field = {}
    for rec in rings:
        if rec['kind'] == 'nutrient':
            by_field.setdefault(rec['field'], set()).add(str(rec['value']))
    unevaluated = 0
    for rec in rings:
        label = f'"{rec["number"] or "?"}" / "{rec["caption"] or "?"}"'
        f = rec['field']
        if rec['kind'] == 'claim':
            rec['verdict'] = 'not compared (claim)'
            continue
        if rec['kind'] in ('no_caption', 'no_number', 'ambiguous'):
            reason = {'no_caption': 'its caption could not be read',
                      'no_number': 'its number could not be read',
                      'ambiguous': 'its caption does not name one Nutrition Facts field'}[rec['kind']]
            rec['verdict'] = 'NOT EVALUATED'
            unevaluated += 1
            issues.append({'severity': 'review', 'message': (
                f'NOT EVALUATED — front ring {label}: {reason}, so it was not compared with the '
                'Nutrition Facts panel. Check this ring by eye.')})
            continue
        if len(by_field.get(f, ())) > 1:
            rec['verdict'] = 'NOT EVALUATED'
            unevaluated += 1
            issues.append({'severity': 'review', 'message': (
                f'NOT EVALUATED — front ring {label}: the ring read returned more than one number for '
                f'{_RING_FIELD_LABEL[f]} ({", ".join(sorted(by_field[f]))}). Check the ring by eye.')})
            continue
        nv = nfp_vals.get(f)
        rec['nfp_value'] = nv
        rec['nfp_reader'] = (nfp_sources or {}).get(f) if nv is not None else None
        if nv is None:
            rec['verdict'] = 'NOT EVALUATED'
            unevaluated += 1
            issues.append({'severity': 'review', 'message': (
                f'NOT EVALUATED — front ring {label}: the Nutrition Facts {_RING_FIELD_LABEL[f]} value '
                'was not read, so there is nothing to compare it with.')})
            continue
        if rec['nfp_reader'] != 'nfp_crop':
            rec['verdict'] = 'NOT EVALUATED'
            unevaluated += 1
            issues.append({'severity': 'review', 'message': (
                f'NOT EVALUATED — front ring {label}: the panel crop did not read the Nutrition Facts '
                f'{_RING_FIELD_LABEL[f]}; the only value ({nv}) came from '
                f'{rec["nfp_reader"] or "an unrecorded reader"}, which is not trusted for this '
                'comparison. Check the ring against the panel by eye.')})
            continue
        if _same_amount(rec['value'], nv):
            rec['verdict'] = 'match'
            continue
        rec['verdict'] = 'MISMATCH'
        _rv = rec['value'] if isinstance(rec['value'], str) else f'{rec["value"]:g}'
        _nv = nv if isinstance(nv, str) else f'{_num_or_none(nv):g}'
        if f == 'calories':
            msg = (f'Front call-out calories do not match the Nutrition Facts panel: the "{rec["caption"]}" '
                   f'ring reads {_rv}, the panel declares {_nv} calories. A front call-out is a '
                   'declaration, and calories are a do-not-exceed nutrient (21 CFR 101.9(g)(5)). '
                   'Correct the ring or the panel before print.')
        elif f == 'protein_g':
            msg = (f'Front call-out protein does not match the Nutrition Facts panel: the "{rec["caption"]}" '
                   f'ring reads {_rv}g, the panel declares {_nv}g protein. Correct the ring or the '
                   'panel before print.')
        else:
            msg = (f'Front call-out added sugars do not match the Nutrition Facts panel: the '
                   f'"{rec["caption"]}" ring reads {_rv}g, the panel declares {_nv}g Added Sugars. FDA '
                   'permits rounding to 0g only below 0.5g, so a panel printing a non-zero or "<1g" value '
                   'contradicts a 0g claim.')
        issues.append({'severity': 'critical', 'message': msg})

    # A nutrient call-out the full page saw and the ring read did not.
    seen = {rec['field'] for rec in rings if rec['field']}
    for f, v in full.items():
        if f in _RING_FIELD_LABEL and f not in seen:
            unevaluated += 1
            rings.append({'position': '', 'number': f'{v}', 'caption': '', 'field': f, 'value': None,
                          'kind': 'unconfirmed', 'verdict': 'NOT EVALUATED', 'reader': 'vision_struct'})
            issues.append({'severity': 'review', 'message': (
                f'NOT EVALUATED — front {_RING_FIELD_LABEL[f]} call-out: only the full-page pass saw it '
                f'({v}); the ring read did not, so it was not compared. Check it by eye.')})
    for rec in rings:
        rec.setdefault('reader', 'front_ring_read')
    notes.append(f'{len(rings)} front ring(s) read; '
                 + '; '.join(f'{r["number"] or "?"} / {r["caption"] or "?"} -> '
                             f'{_RING_FIELD_LABEL.get(r["field"], "not compared")}: {r["verdict"]}'
                             for r in rings))
    mismatched = any(r.get('verdict') == 'MISMATCH' for r in rings)
    return {'status': 'UNVERIFIED' if unevaluated else 'FAIL' if mismatched else 'OK',
            'issues': issues, 'notes': notes, 'rings': rings}


def _read_front_callouts(img_path: str, nfp_bbox=None, diag: list = None) -> dict:
    """Front call-out rings, transcribed number + caption together, from the
    artwork with the Nutrition Facts panel masked out. The full-page pass reads
    the rings next to the panel and can report a ring as the panel's value:
    run 142db86d read Toffee Cream's "100 Calories" ring as 130, the NFP value,
    and the mismatch went unreported.

    The panel is masked by its exact white rectangle (_locate_nfp_rect), and
    the whole artwork is read — never a vision-estimated ring box: on the
    bottle sleeves that box landed half on the back panel, and masking with
    vision's rough panel box erased the left ring column (CI runs 38305043657,
    38308802272). Returns {'rings': [<badge as transcribed>, ...] (exact
    duplicates from overlapping tiles removed), 'disclaimer': <the DSHEA
    disclaimer copied verbatim, or None>} or {} on failure, and records why in
    `diag`. Never raises. _check_front_callout binds and compares."""
    diag = diag if diag is not None else []
    if not (ANTHROPIC_AVAILABLE and PIL_AVAILABLE):
        diag.append('not attempted: vision unavailable')
        return {}
    try:
        import base64, io
        from PIL import ImageDraw as _Draw, ImageChops as _Chops
        im = Image.open(img_path).convert('RGB')
        W, H = im.size
        # Masked only where the panel's exact rectangle is found. A guessed
        # region is worse than none: it can erase the rings themselves. The
        # read's main guard is its prompt — badges only, transcribed — where
        # the full-page pass asked for ring and panel values in one answer.
        rect = _locate_nfp_rect(im, nfp_bbox)
        if rect:
            _Draw.Draw(im).rectangle(rect, fill='white')
        # Drop the white page margins so the rings keep their size after the
        # resize to the API's pixel budget.
        content = _Chops.difference(im.convert('L'), Image.new('L', im.size, 255)).point(
            lambda p: 255 if p > 24 else 0).getbbox()
        crop = im.crop(content) if content else im
        diag.append(f'artwork {crop.width}x{crop.height}px of {W}x{H}; '
                    + (f'panel masked at {rect}' if rect else
                       'panel NOT masked (not located)' if nfp_bbox else 'no panel box from vision'))
        # 2x2 overlapping tiles: one image of a 14,000 px pouch, shrunk to the
        # API's pixel budget, left ring captions a few pixels tall (CI run
        # 38312701844: "0G / Sugar", "100% / Gluten Free Flour").
        tiles = _jpeg_tiles(crop)
        _client = _anthropic.Anthropic(api_key=os.environ['ANTHROPIC_API_KEY'])
        _msg = _client.messages.create(
            model='claude-sonnet-4-6', max_tokens=800, extra_body={'temperature': 0},
            messages=[{'role': 'user', 'content': [
                {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg',
                                             'data': base64.standard_b64encode(tb).decode('utf-8')}}
                for tb in tiles] + [{'type': 'text', 'text': _FRONT_CROP_PROMPT}]}])
        _sent = sum(len(tb) for tb in tiles)
        _stop = getattr(_msg, 'stop_reason', None)
        _txt = next((blk.text for blk in (_msg.content or []) if getattr(blk, 'text', None)), '')
        _start = _txt.find('{')
        if _stop == 'max_tokens' or _start < 0:
            diag.append(f'{len(tiles)} tiles {_sent}B sent; stop={_stop}, reply {len(_txt)} chars, no usable JSON')
            return {}
        data, _ = json.JSONDecoder().raw_decode(_txt[_start:])
        rings, seen = [], set()
        for r in (data.get('rings') or []):
            if not isinstance(r, dict):
                continue
            key = (str(r.get('number')).strip().lower(), str(r.get('caption')).strip().lower())
            if key in seen:                  # the same badge reported from two tiles
                continue
            seen.add(key)
            rings.append(r)
        disclaimer = data.get('disclaimer') if isinstance(data.get('disclaimer'), str) else None
        diag.append(f'{len(tiles)} tiles {_sent}B sent; stop={_stop}; {len(rings)} rings: '
                    + ', '.join(f'{r.get("position") or "?"}: {r.get("number")} / {r.get("caption")}'
                                for r in rings)
                    + f'; disclaimer {"read" if disclaimer else "none"}')
        # The same high-resolution read also copies the DSHEA disclaimer: the
        # full-page pass missed it intermittently on the pouch back panels.
        return {'rings': rings, 'disclaimer': disclaimer}
    except Exception as _e:
        diag.append(f'error: {type(_e).__name__}: {_e}')
        print(f'[vision] front-callout crop read failed: {_e}')
        return {}


_NFP_ROW_PROMPT = (
    'This image is a crop of ONE Nutrition Facts panel. It may be MIRROR-REVERSED or rotated; '
    'read it correctly oriented. Read ONLY the "<ROW>" row of the table. Return ONLY this JSON '
    'object: {"row_amount": <the amount printed on that row, a number without its unit, or null>, '
    '"row_dv": <the % Daily Value printed on that row, an integer, or null if that cell is empty or '
    'you cannot read it>}. Copy what is printed; never correct it.')


_NFP_RING_FIELDS_PROMPT = (
    'This image is a crop of ONE Nutrition Facts panel. It may be MIRROR-REVERSED or rotated; '
    'read it correctly oriented. Read ONLY these rows of the bordered Nutrition Facts table — '
    'ignore any "protein options" strip with preparation text beside it. Return ONLY this JSON '
    'object: {"calories": <number or null>, "protein_g": <grams on the Protein row, or null>, '
    '"added_sugar_g": <grams on the Includes ... Added Sugars row, or null>}. Return null for '
    'any value you cannot clearly read; never guess.')


_NFP_CROP_PROMPT = (
    'This image is a crop of ONE Nutrition Facts (or Supplement Facts) panel and nothing '
    'else. It may be MIRROR-REVERSED or rotated (these are film/pouch back panels printed '
    'through clear film); read it correctly oriented. If the crop also caught part of an '
    'adjacent "protein options" / reconstituted-serving strip (multiple gram values paired '
    'with preparation text like "replace water with milk" or "add an egg") — IGNORE that '
    'strip entirely; it is not the Nutrition Facts panel, even if it shares the crop. Read '
    'protein_g, and every other field, only from the bordered Nutrition/Supplement Facts '
    'table itself. Return ONLY this JSON object:\n'
    '{"serving_size_text": "<the Serving size line copied character for character as printed, '
    'e.g. \\"3/4 Cup (98g)\\", or null>", '
    '"serving_size_g": <grams in the Serving size line, e.g. 98 from "3/4 Cup (98g)", or '
    'null>, "serving_size_desc": "<unit portion, e.g. \\"3/4 Cup\\", \\"4 Cupcakes\\", or '
    'null>", "serving_size_cups": <cup quantity as a decimal if given in cups, else null>, '
    '"servings_per_container": <the number on the line that literally reads "servings per '
    'container"; keep decimals, drop "about"; null if absent>, '
    '"calories": <number or null>, '
    '"total_fat_g": <number or null>, "total_fat_dv": <the %DV integer for Total Fat, or '
    'null>, "saturated_fat_g": <number or null>, "saturated_fat_dv": <%DV integer, or '
    'null>, "trans_fat_g": <number or null>, '
    '"cholesterol_mg": <number, or the string "<5" if the panel prints "<5mg", or null>, '
    '"cholesterol_dv": <%DV integer, or null>, '
    '"sodium_mg": <number or null>, "sodium_dv": <%DV integer, or null>, '
    '"total_carbohydrate_g": <number or null>, "total_carbohydrate_dv": <%DV integer, or '
    'null>, "dietary_fiber_g": <number, or the string "<1" if the panel prints "<1g", or '
    'null>, "dietary_fiber_dv": <%DV integer, or null>, '
    '"sugar_alcohol_g": <grams of sugar alcohols / erythritol, or null>, '
    '"total_sugars_g": <number or null>, '
    '"added_sugar_g": <number or null>, "added_sugars_dv": <%DV integer, or null>, '
    '"protein_g": <number or null>, '
    '"vitamin_d_mcg": <number or null>, "vitamin_d_dv": <%DV integer, or null>, '
    '"calcium_mg": <number or null>, "calcium_dv": <%DV integer, or null>, '
    '"iron_mg": <number or null>, "iron_dv": <%DV integer, or null>, '
    '"potassium_mg": <number or null>, "potassium_dv": <%DV integer, or null>, '
    '"other_vitamins_minerals": [every other vitamin or mineral row the panel prints (e.g. '
    'Magnesium, Zinc, Vitamin C), each {"name": "<as printed>", "amount": <number>, "unit": '
    '"<mg, mcg or g as printed>", "dv": <%DV integer, or null>}; [] if none]}\n'
    'The % Daily Value column: every *_dv field is the integer printed in that row\'s % Daily '
    'Value cell; the string "blank" if the row prints an amount but its % Daily Value cell is '
    'EMPTY (nothing printed where the percentage would go); null only if you cannot read it. Also '
    'return "dv_header": true if the "% Daily Value" column header is printed, else false.\n'
    'Take servings-per-container ONLY from the literal "servings per container" line — '
    'never a "Makes N" count. Read every row you can actually see. Numbers only, no units, '
    'EXCEPT: a value printed as a threshold form ("<1", "<5", etc. — below the FDA rounding '
    'threshold) must be returned as that exact string ("<1", "<5"), never coerced to 0 or to '
    'the threshold number itself; those are three different, real declarations.\n'
    'CRITICAL: return null for any value you cannot clearly read FROM THIS IMAGE. Do NOT '
    'guess a typical or common value for the product type — a guessed "typical panel" '
    'number is a failure, not a fallback. If the crop is blurry, cut off, or unreadable, '
    'null is the correct answer for the fields you cannot see.')


def _num_or_none(v):
    """Coerce a panel amount to a float. Tolerates the '<1' / '<5' / '< 1 g' forms
    that appear on real panels and that the approved-panel contract returns as
    strings. Returns None when there is no number to read — never raises. A bare
    int() at a call site that merges vision-read amounts took down a whole file
    (job 8109022a: 'Includes <1g Added Sugars') instead of just one check."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r'-?\d+(?:\.\d+)?', str(v))
    return float(m.group(0)) if m else None


def _is_below(v) -> bool:
    """True when the amount was declared as a '<' bound rather than an exact
    value. '<1g Added Sugars' is NOT the same claim as '0g' — FDA permits
    rounding to 0g only below 0.5g, so a panel printing '<1g' is stating the
    true value is somewhere in [0, 1), which a front '0G Added Sugar' callout
    does not necessarily match. Treating '<1' as equal to 0 would silently
    agree with a label that may be self-contradicting."""
    return isinstance(v, str) and '<' in v


def _parse_nfp_amount(v):
    """Parse one NFP amount from vision JSON. Numbers stay numbers; a '<1' / '<5'
    threshold form (a real value below the FDA rounding threshold) is kept as
    that exact string — coercing it to 0 or to the threshold number would
    misrepresent what the panel actually prints, and an approved-panel diff
    that did that could manufacture or hide a real mismatch."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        s = v.strip()
        m = re.fullmatch(r'<\s*(\d+(?:\.\d+)?)', s)
        if m:
            return '<' + m.group(1)
        m = re.search(r'-?\d+(?:\.\d+)?', s)
        if m:
            return float(m.group(0))
    return None


def _panel_rules(img, width: int = 900):
    """The Nutrition Facts panel's horizontal rules in `img`: [(y, x0, x1)] in
    the coordinates of `img` scaled to `width` px wide, that scale, and the
    scaled grey image. A rule is a dark run with the panel's white ground at
    both ends — the artwork around a panel is not white, so runs there never
    qualify — and the panel's rules all end at its right inner edge, so the
    largest set sharing a right end is the panel (the crop may be far wider:
    the chocolate pancake's panel is a fifth of its crop). Thin rules are
    thickened before the downscale so they survive it."""
    g = img.convert('L')
    sc = min(1.0, width / float(g.width))
    size = (max(1, int(g.width * sc)), max(1, int(g.height * sc)))
    # Binarise at full resolution, then shrink: a cell is dark if any pixel
    # in it is, white only if all are — a one-pixel rule survives any shrink.
    dark = g.point(lambda v: 255 if v < 110 else 0).resize(size, Image.BOX)
    white = g.point(lambda v: 255 if v > 200 else 0).resize(size, Image.BOX)
    if sc == 1.0:
        g_out = g
    else:
        g_out = dark.point(lambda v: 0 if v > 0 else 255)
    W, H = size
    dk, wt = dark.load(), white.load()
    runs, min_run = [], max(20, 0.06 * W)
    for y in range(H):
        run, start = 0, 0
        for x in range(W):
            if dk[x, y] > 0:
                if run == 0:
                    start = x
                run += 1
            else:
                # Every qualifying run, not only the row's longest: light
                # lettering on dark artwork bounds runs too, but those end
                # all over the place, and the grouping below leaves them out.
                # White within a few pixels of each end: the edge pixel itself
                # is anti-aliased grey.
                if run >= min_run and start > 0 \
                        and any(wt[i, y] >= 250 for i in range(x, min(W, x + 4))) \
                        and any(wt[i, y] >= 250 for i in range(max(0, start - 4), start)):
                    runs.append((y, start, x))
                run = 0
    g = g_out
    # A rule is printed on the panel's white ground: going up and going down
    # from it, across its length, the first pixel that is not dark is white.
    # A run of dark artwork between light letters has more artwork above and
    # below it (Blueberry Muffin: navy runs ending at the ingredient text's
    # left margin all share a right end, and outnumber the panel's rules).
    def _on_white(y, x0, x1):
        good = 0
        for i in range(9):
            x = x0 + (x1 - x0) * (i + 0.5) / 9
            x = int(x)
            ok = True
            for step in (-1, 1):
                yy = y
                while 0 <= yy < H and dk[x, yy] > 0 and abs(yy - y) < 60:
                    yy += step
                edge = [yy + step * k for k in range(4) if 0 <= yy + step * k < H]
                if not edge or not any(wt[x, e] >= 250 for e in edge):   # past a grey edge
                    ok = False
            good += ok
        return good >= 7
    runs = [r for r in runs if _on_white(*r)]
    tol = max(3, int(0.01 * W))
    groups = {}
    for r in runs:
        key = next((k for k in groups if abs(k - r[2]) <= tol), r[2])
        groups.setdefault(key, []).append(r)

    def _distinct(rs):
        ys = sorted({r[0] for r in rs})
        return sum(1 for i, y in enumerate(ys) if i == 0 or y - ys[i - 1] > 1)
    rules = max(groups.values(), key=_distinct, default=[])
    # A panel's rules span most of it: drop short underlines from the group's width.
    if rules:
        span = max(r[2] for r in rules) - min(r[1] for r in rules)
        rules = sorted(r for r in rules if r[2] - r[1] >= 0.4 * span)
    if _distinct(rules) < 4:
        rules = []
    return rules, sc, g


def _nfp_rect_from_rules(img):
    """The Nutrition Facts panel's rectangle in `img` (px), from its rules,
    padded for the title above the first rule and the footnote below the last;
    None without at least four rules. CI run 38818908500: vision boxed the
    chocolate pancake's panel with the instructions beside it, the crop came
    out 4709x2907 px, and the Protein and Added Sugars rows were too small to
    read once it was shrunk to the API's budget."""
    try:
        rules, sc, _g = _panel_rules(img, width=min(900, img.width))
        if not rules:
            return None
        x0, x1 = min(r[1] for r in rules) / sc, max(r[2] for r in rules) / sc
        y0, y1 = rules[0][0] / sc, rules[-1][0] / sc
        w, h = x1 - x0, y1 - y0
        return (max(0, int(x0 - 0.04 * w)), max(0, int(y0 - 0.18 * h)),
                min(img.width, int(x1 + 0.04 * w)), min(img.height, int(y1 + 0.16 * h)))
    except Exception:
        return None


def _dv_column_ink(img):
    """(text lines with ink in the % Daily Value strip, text lines) between the
    Nutrition Facts panel's first and last horizontal rule, or None when the
    rules are not found. `img` is the upright panel crop as read.

    The %DV strip is the right 16% of the rules' width. A populated column
    puts ink there on every nutrient row (14 on the whey bottles); an empty
    one only on the serving size, calories and header lines (3 on Blueberry
    Muffin)."""
    try:
        rules, _sc, g = _panel_rules(img)
        if not rules:
            return None
        px = g.load()
        left, right = min(r[1] for r in rules), max(r[2] for r in rules)
        s0 = right - int((right - left) * 0.16)
        rule_rows = {r[0] for r in rules}
        lines, cur = [], None
        for y in range(rules[0][0], rules[-1][0] + 1):
            inked = y not in rule_rows and any(px[x, y] < 110 for x in range(left, right))
            if inked:
                r = any(px[x, y] < 110 for x in range(s0, right - 1))
                cur = [y, y, r] if cur is None else [cur[0], y, cur[2] or r]
            elif cur is not None:
                lines.append(cur)
                cur = None
        if cur is not None:
            lines.append(cur)
        lines = [l for l in lines if l[1] - l[0] >= 3]
        return sum(1 for l in lines if l[2]), len(lines)
    except Exception:
        return None


def _largest_white_region_bbox_frac(im, white_threshold: int = 238, min_frac: float = 0.15,
                                    max_cells: int = 90):
    """Bounding box of the largest connected near-white region within `im` (a
    PIL Image), as (x0, y0, x1, y1) fractions of im's own width/height — or
    None if nothing covering at least `min_frac` of the area is found.

    The Nutrition/Supplement Facts panel on a ProDough layflat is printed on
    its own white-filled rectangle, geometrically distinguishable from the
    surrounding artwork. A loose vision-reported bounding box, padded for
    safety, can pull in an adjacent block (a protein-options strip sitting
    just outside the panel) — this tightens that padded box down to the
    panel's actual extent, which the adjacent strip (printed on a colored or
    bordered ground) sits outside of.

    Uses a connected-component flood fill, not "largest solid rectangle" — a
    real Nutrition Facts panel is crossed by black rule lines and text, which
    would shatter a solid-rectangle search into disconnected slivers between
    the rules. A flood fill treats those as holes in one region and still
    recovers the panel's true outer extent, as long as the rules don't reach
    the panel's own white margin (true for every ProDough layout this
    targets). Downsamples to at most `max_cells` cells on the long axis — a
    geometric find, not a pixel-precise one."""
    try:
        g = im.convert('L')
        W, H = g.size
        if W < 4 or H < 4:
            return None
        scale = min(1.0, max_cells / float(max(W, H)))
        sw, sh = max(2, int(W * scale)), max(2, int(H * scale))
        g = g.resize((sw, sh))
        px = g.load()
        mask = [[px[x, y] >= white_threshold for x in range(sw)] for y in range(sh)]
        visited = [[False] * sw for _ in range(sh)]

        best_area, best_bbox = 0, None
        for sy in range(sh):
            for sx in range(sw):
                if not mask[sy][sx] or visited[sy][sx]:
                    continue
                stack = [(sx, sy)]
                visited[sy][sx] = True
                minx = maxx = sx
                miny = maxy = sy
                while stack:
                    x, y = stack.pop()
                    if x < minx: minx = x
                    if x > maxx: maxx = x
                    if y < miny: miny = y
                    if y > maxy: maxy = y
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        nx, ny = x + dx, y + dy
                        if 0 <= nx < sw and 0 <= ny < sh and mask[ny][nx] and not visited[ny][nx]:
                            visited[ny][nx] = True
                            stack.append((nx, ny))
                bbox_area = (maxx - minx + 1) * (maxy - miny + 1)
                if bbox_area > best_area:
                    best_area = bbox_area
                    best_bbox = (minx, miny, maxx + 1, maxy + 1)
        if best_bbox is None or best_area < min_frac * sw * sh:
            return None
        x0, y0, x1, y1 = best_bbox
        return (x0 / sw, y0 / sh, x1 / sw, y1 / sh)
    except Exception:
        return None


def _upright(im):
    """Rotate a panel crop upright before vision reads it. The pancake pouches
    print the back panel upside down; sent as it lies, vision still recovered
    enough fields to skip the orientation retries and misread the small rows
    (Cinnamon Swirl's "Includes 0g Added Sugars" as 9g, then 6g; Buttermilk's
    Contains line not at all). Tesseract's orientation detection is local,
    free and repeatable; it cannot see mirroring, so the flip retries stay.
    Returns the image unchanged when detection fails or is unsure."""
    try:
        import tempfile as _tf
        with _tf.NamedTemporaryFile(suffix='.png', delete=False) as fh:
            tmp = fh.name
        im.save(tmp)
        out = subprocess.run(['tesseract', tmp, 'stdout', '--psm', '0'],
                             capture_output=True, text=True, timeout=60).stdout
        os.remove(tmp)
        rot = re.search(r'Rotate:\s*(\d+)', out)
        conf = re.search(r'Orientation confidence:\s*([\d.]+)', out)
        if rot and conf and float(conf.group(1)) >= 2.0 and int(rot.group(1)) in (90, 180, 270):
            # "Rotate: N" = turn N degrees clockwise to read; PIL rotates counter-clockwise.
            return im.rotate(-int(rot.group(1)), expand=True)
    except Exception as _e:
        print(f'[vision] orientation detection skipped: {_e}')
    return im


def _locate_nfp_rect(im, bbox):
    """The Nutrition Facts panel's own white rectangle in `im`, in pixels
    (x0, y0, x1, y1), from vision's approximate box padded 15% and tightened
    geometrically to the white-filled panel. None without a usable box. The
    same geometry the panel crop reads from — vision's box alone is too rough
    to mask with (CI run 38308802272)."""
    if not bbox:
        return None
    W, H = im.size
    x0, y0, x1, y1 = bbox
    pw, ph = (x1 - x0) * 0.15, (y1 - y0) * 0.15
    px0, py0 = max(0, int((x0 - pw) * W)), max(0, int((y0 - ph) * H))
    px1, py1 = min(W, int((x1 + pw) * W)), min(H, int((y1 + ph) * H))
    if px1 - px0 < 8 or py1 - py0 < 8:
        return None
    refined = _largest_white_region_bbox_frac(im.crop((px0, py0, px1, py1)))
    if not refined:
        return None
    rx0, ry0, rx1, ry1 = refined
    # A white region filling the padded box is not a panel found — it is white
    # background, and masking it could erase whatever else is in the box.
    if (rx1 - rx0) * (ry1 - ry0) > 0.75:
        return None
    cw, ch = px1 - px0, py1 - py0
    return (px0 + int(rx0 * cw), py0 + int(ry0 * ch), px0 + int(rx1 * cw), py0 + int(ry1 * ch))


def _grams_in_serving_text(text) -> float:
    """Grams declared in a transcribed serving line: "1 bottle (37g)" -> 37.0.
    The gram figure is the one followed by "g" (preferring a parenthesised
    one); None when the line declares no grams."""
    if not isinstance(text, str):
        return None
    t = text.replace(',', '.')
    m = (re.search(r'\(\s*(\d+(?:\.\d+)?)\s*g\b[^)]*\)', t, re.I)
         or re.search(r'(\d+(?:\.\d+)?)\s*g(?:rams?)?\b', t, re.I))
    return float(m.group(1)) if m else None


def _settle_serving_g(first: dict, reread, diag: list) -> dict:
    """The serving size the crop read gives as a number (the model's own
    extraction) is checked against the grams parsed from its verbatim copy of
    the serving line. Agree -> kept. Disagree -> one independent re-read of
    the same crop, and a value is accepted only where two readings agree;
    otherwise serving_size_g is left unread (dependent checks say NOT RUN) and
    the conflict is recorded. CI run 38294631493: the crop returned 370 for a
    panel that prints "1 bottle (37g)".

    `reread` is a zero-argument callable returning another read dict."""
    num, txt = first.get('serving_size_g'), _grams_in_serving_text(first.get('serving_size_text'))
    if txt is None or num is None or _num_or_none(num) == txt:
        if num is None and txt is not None:
            first = dict(first, serving_size_g=txt)
        return first
    second = reread() or {}
    num2 = second.get('serving_size_g')
    txt2 = _grams_in_serving_text(second.get('serving_size_text'))
    readings = [_num_or_none(num), txt, _num_or_none(num2), txt2]
    agreed = [v for v in readings if v is not None and readings.count(v) >= 2]
    choice = agreed[0] if agreed and len(set(agreed)) == 1 else None
    diag.append(f'serving size readings disagreed — number {num}, text "{first.get("serving_size_text")}"; '
                f're-read number {num2}, text "{second.get("serving_size_text")}" -> '
                + (f'{choice:g}g (two readings agree)' if choice is not None else 'left unread (no two agree)'))
    out = dict(first)
    if choice is None:
        out.pop('serving_size_g', None)
    else:
        out['serving_size_g'] = choice
    return out


def _implausible_tightened_crop(rw, rh, bw, bh):
    """Why a tightened panel rectangle (rw x rh px) is not the Nutrition Facts
    panel vision boxed (bw x bh px), or None if it is plausible. The panel's
    white rectangle sits inside vision's box and has its shape: a vertical
    panel stays tall, a tabular one stays wide. Run aa5b6042: three bottles
    tightened to 904x433 / 951x433 letterboxes of tall panels (1046x3094 on the
    same sheet geometry) and read nothing; CI run 38789924924: 1643x439."""
    if rw < 0.5 * bw or rh < 0.5 * bh:
        return 'kept under half of the box width or height'
    if rh and bh:
        ra, ba = rw / rh, bw / bh
        if ra > 2 * ba or ra < 0.5 * ba:
            return f'aspect {ra:.2f} vs the box\'s {ba:.2f}'
    return None


def _read_nfp_panel(img_path: str, bbox, diag: list = None) -> dict:
    """Durable NFP read: crop the Nutrition/Supplement Facts panel to its own image
    (using the bbox from the first vision pass) and read that rectangle in isolation.
    Isolated + upscaled, the small NFP digits are legible instead of lost in a
    full-package pass.

    ProDough back panels are printed on clear film and read MIRRORED, so a straight
    crop is unreadable — try the crop normal, then horizontally flipped, then rotated
    180°, and keep the orientation that reads the most fields. Returns {} on any
    failure — the caller degrades to the full-page reads. Never raises.

    `diag`, when given, collects one line per step — panel located or not, crop
    size, bytes sent, stop reason, reply length, fields recovered, or the error
    — so a read that comes back empty says why (run 142db86d: one of four
    identical sleeves read nothing, with no trace of the reason)."""
    diag = diag if diag is not None else []
    if not (ANTHROPIC_AVAILABLE and PIL_AVAILABLE):
        diag.append('not attempted: vision unavailable')
        return {}
    try:
        import base64, io
        im = Image.open(img_path).convert('RGB')
        W, H = im.size
        if bbox:
            x0, y0, x1, y1 = bbox
            # Pad generously so a slightly-off or tight box still contains the
            # panel — sideways most: vision's box is often shifted a column's
            # width (Neapolitan: its whole %DV column fell outside a 15% pad).
            # The crop is narrowed back to the panel's own rules below.
            pw, ph = (x1 - x0) * 0.30, (y1 - y0) * 0.15
            px0, py0 = max(0, int((x0 - pw) * W)), max(0, int((y0 - ph) * H))
            px1, py1 = min(W, int((x1 + pw) * W)), min(H, int((y1 + ph) * H))
            if px1 - px0 < 8 or py1 - py0 < 8:
                diag.append(f'panel box {bbox} too small to crop')
                return {}
            candidate = im.crop((px0, py0, px1, py1))
            # Tighten the padded box to the panel's own white-filled rectangle,
            # located geometrically — excludes an adjacent strip or other
            # artwork the padding can otherwise pull into the crop.
            refined = _largest_white_region_bbox_frac(candidate)
            # A tightened rectangle that kept under half of vision's box height
            # or width found some other white region, not the panel (CI run
            # 38789924924: a 1643x439 strip of a tall panel; nothing read).
            if refined:
                bw, bh = (x1 - x0) * W, (y1 - y0) * H
                cw, ch = candidate.size
                rw, rh = (refined[2] - refined[0]) * cw, (refined[3] - refined[1]) * ch
                _why = _implausible_tightened_crop(rw, rh, bw, bh)
                if _why:
                    diag.append(f'tightened region {int(rw)}x{int(rh)}px rejected (vision box '
                                f'{int(bw)}x{int(bh)}px): {_why} — not the panel; falling back to the '
                                'untightened box')
                    refined = None
            if refined:
                rx0, ry0, rx1, ry1 = refined
                tx0, ty0 = px0 + int(rx0 * cw), py0 + int(ry0 * ch)
                tx1, ty1 = px0 + int(rx1 * cw), py0 + int(ry1 * ch)
                crop = im.crop((tx0, ty0, tx1, ty1)) if (tx1 - tx0 >= 8 and ty1 - ty0 >= 8) else candidate
            else:
                crop = candidate
            diag.append(f'panel located by vision {[round(v, 3) for v in bbox]}; crop {crop.width}x{crop.height}px'
                        f'{" (tightened to white panel)" if refined else ""}')
        else:
            # No bbox — vision couldn't locate the panel. Fall back to the whole
            # image with the focused prompt + orientation flips; better than leaving
            # the panel unread, and still degrades to {} if nothing legible comes back.
            crop = im
            diag.append(f'panel NOT located by vision — reading the whole page {W}x{H}px')
        def _prep(c):
            c = _upright(c)
            # Upscale small crops so digits are large; then cap to the API's ~1.1MP.
            _long = max(c.width, c.height)
            if _long < 1600:
                s = min(3.0, 1600.0 / _long)
                c = c.resize((int(c.width * s), int(c.height * s)))
            _cap = 1_140_000
            if c.width * c.height > _cap:
                s = (_cap / float(c.width * c.height)) ** 0.5
                c = c.resize((max(1, int(c.width * s)), max(1, int(c.height * s))))
            return c

        # A crop much larger than the panel its rules outline is narrowed to
        # it, so the rows keep their size once shrunk to the API's budget.
        _rect = _nfp_rect_from_rules(crop)
        _clipped = _rect is not None and (_rect[0] == 0 or _rect[1] == 0 or _rect[2] == crop.width
                                          or _rect[3] == crop.height)
        # No panel rules in the crop, or they run into its edge: vision's box
        # sits off the panel (Neapolitan: a column to the left; the chocolate
        # pancake: short of the panel's lower half, Protein included). Look
        # again, wider, up to twice; take the panel where it is whole.
        for _grow in ((0.6, 1.2) if bbox else ()):
            if _rect is not None and not _clipped:
                break
            _why = 'panel rules run into the crop\'s edge' if _clipped else 'no panel rules in the crop'
            _wide = im.crop((max(0, int((x0 - (x1 - x0) * _grow) * W)), max(0, int((y0 - (y1 - y0) * _grow) * H)),
                             min(W, int((x1 + (x1 - x0) * _grow) * W)), min(H, int((y1 + (y1 - y0) * _grow) * H))))
            _wrect = _nfp_rect_from_rules(_wide)
            if _wrect:
                diag.append(f'{_why} — found them in a wider box {_wide.width}x{_wide.height}px')
                crop, _rect = _wide, _wrect
                _clipped = (_rect[0] == 0 or _rect[1] == 0 or _rect[2] == crop.width or _rect[3] == crop.height)
        if _rect and (_rect[2] - _rect[0]) * (_rect[3] - _rect[1]) < 0.5 * crop.width * crop.height:
            diag.append(f'crop {crop.width}x{crop.height}px narrowed to the panel\'s rules '
                        f'{_rect[2] - _rect[0]}x{_rect[3] - _rect[1]}px')
            crop = crop.crop(_rect)
        _untightened = candidate if bbox and crop is not candidate else None
        crop = _prep(crop)

        _client = _anthropic.Anthropic(api_key=os.environ['ANTHROPIC_API_KEY'])

        def _read_crop(pim, label, prompt=_NFP_CROP_PROMPT):
            _b = io.BytesIO()
            pim.save(_b, format='JPEG', quality=95)
            b64 = base64.standard_b64encode(_b.getvalue()).decode('utf-8')
            _sent = len(_b.getvalue())
            # The prompt asks for ~37 fields; a full panel's JSON runs past 400
            # tokens, and a cut-off reply fails to parse (run 37844252128: every
            # pancake panel). 1200 leaves room for a pretty-printed object.
            _msg = _client.messages.create(
                model='claude-sonnet-4-6', max_tokens=1200, extra_body={'temperature': 0},
                messages=[{'role': 'user', 'content': [
                    {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': b64}},
                    {'type': 'text', 'text': prompt}]}])
            _stop = getattr(_msg, 'stop_reason', None)
            if _stop == 'max_tokens':
                diag.append(f'{label}: {pim.width}x{pim.height}px {_sent}B sent; reply cut off at max_tokens')
                raise ValueError('reply cut off at max_tokens — panel JSON incomplete')
            _txt = ''
            for _blk in (_msg.content or []):
                if getattr(_blk, 'text', None):
                    _txt = _blk.text
                    break
            _start = _txt.find('{')
            if _start < 0:
                diag.append(f'{label}: {pim.width}x{pim.height}px {_sent}B sent; stop={_stop}, '
                            f'reply {len(_txt)} chars with no JSON: {_txt[:80]!r}')
                return {}
            data, _ = json.JSONDecoder().raw_decode(_txt[_start:])
            out, dv_blank = {}, []
            for k in _NFP_CROP_FIELDS + ('row_amount', 'row_dv'):
                if k.endswith('_dv') and str(data.get(k)).strip().lower() == 'blank':
                    dv_blank.append(k)        # printed empty — not the same as unread
                    continue
                v = _parse_nfp_amount(data.get(k))
                if v is not None:
                    out[k] = v
            d = data.get('serving_size_desc')
            if isinstance(d, str) and d.strip() and d.strip().lower() not in ('null', 'none'):
                out['serving_size_desc'] = d.strip()
            st = data.get('serving_size_text')
            if isinstance(st, str) and st.strip() and st.strip().lower() not in ('null', 'none'):
                out['serving_size_text'] = st.strip()
            diag.append(f'{label}: {pim.width}x{pim.height}px {_sent}B sent; stop={_stop}, '
                        f'reply {len(_txt)} chars, {len(out)} fields read'
                        + (f', %DV printed empty on {len(dv_blank)} rows' if out and dv_blank else '')
                        + ('' if out else ' (model returned the panel as unreadable)'))
            # Column marks ride along only with a real read, so an empty read
            # stays falsy and still triggers the untightened fallback.
            if out:
                out['dv_blank'] = dv_blank
                _vm = []
                for _o in data.get('other_vitamins_minerals') or []:
                    if isinstance(_o, dict) and isinstance(_o.get('name'), str):
                        _vm.append({'name': _o['name'].strip(), 'amount': _parse_nfp_amount(_o.get('amount')),
                                    'unit': str(_o.get('unit') or '').strip().lower(),
                                    'dv': _parse_nfp_amount(_o.get('dv'))})
                out['other_vm'] = _vm
                if isinstance(data.get('dv_header'), bool):
                    out['dv_header'] = data['dv_header']
            return out

        def _score(d):
            # How much of the panel this read recovered (fields that drive checks).
            return sum(1 for k in ('serving_size_g', 'servings_per_container', 'calories',
                                   'protein_g', 'total_carbohydrate_g') if d.get(k) is not None)

        # Straight read first; only try flipped/rotated orientations if it is sparse,
        # to keep the call count down. Mirror (left-right) is the common film case.
        def _read_all(c, tag=''):
            b, b_img = _read_crop(c, tag + 'straight'), c
            if _score(b) < 3:
                for _t, _lbl in ((Image.FLIP_LEFT_RIGHT, 'mirrored'), (Image.ROTATE_180, 'rotated 180')):
                    alt_img = c.transpose(_t)
                    alt = _read_crop(alt_img, tag + _lbl)
                    if _score(alt) > _score(b):
                        b, b_img = alt, alt_img
                    if _score(b) >= 3:
                        break
            return b, b_img

        best, best_img = _read_all(crop)
        # The geometric tightening can still pick the wrong white region; when
        # the tightened crop reads nothing, read the panel's padded box instead.
        if not best and _untightened is not None:
            diag.append('tightened crop read nothing — re-reading the untightened box')
            best, best_img = _read_all(_prep(_untightened), 'untightened ')
        best = _settle_serving_g(best, lambda: _read_crop(best_img, 're-read'), diag)
        # The values the front rings are compared with must come from this
        # crop (front_callout trusts nothing else). A full read that left one
        # out gets one focused re-read of the same image (CI run 38808063967:
        # the chocolate pancake's 4521x2907 panel read 22 fields, no protein).
        # Whether the %DV column is empty is decided from the pixels, never by
        # vision alone: a weak read returns no %DV and a count of 0 on a full
        # column, and a read asked to list the column invents one on an empty
        # one (CI runs 38814047567, 38818908500). Only when no %DV was read.
        if best and not any(best.get(g) is not None for g in _NFP_CROP_FIELDS if g.endswith('_dv')):
            _ink = _dv_column_ink(best_img)
            best['dv_column_empty'] = bool(_ink and _ink[0] <= 4 and _ink[1] >= 10)
            if not best['dv_column_empty']:
                best['dv_blank'] = []      # blank cells the pixels do not bear out
            diag.append('%DV column ink test: ' + (
                f'{_ink[0]} of {_ink[1]} text lines print in the %DV strip -> '
                + ('EMPTY' if best['dv_column_empty'] else 'populated' if _ink[0] >= 8 else 'inconclusive')
                if _ink else 'panel rules not found -> inconclusive'))
        # A printed %DV the declared amount cannot produce is re-read, row by
        # row, before it is reported: a misread digit must not become a CRITICAL.
        if best:
            _mm = [r for r in _check_dv_recompute(best, best)[1] if r.get('result') == 'mismatch']
            for _r in _mm:
                _key = next(k for k, lbl, *_x in _dv_rows(best, best) if lbl == _r['nutrient'])
                _again = _read_crop(best_img, f'{_r["nutrient"]} row re-read',
                                    _NFP_ROW_PROMPT.replace('<ROW>', _r['nutrient']))
                best.setdefault('dv_confirm', {})[_key] = {'amount': _again.get('row_amount'),
                                                           'dv': _again.get('row_dv')}
                diag.append(f'%DV recompute: {_r["nutrient"]} {_r["amount"]}{_r["unit"]} at '
                            f'{_r["printed"]}% re-read as {best["dv_confirm"][_key]}')
        _ring = [k for k in ('calories', 'protein_g', 'added_sugar_g') if best.get(k) is None]
        if best and _ring:
            _again = _read_crop(best_img, 'ring-field re-read', _NFP_RING_FIELDS_PROMPT)
            _got = {k: _again[k] for k in _ring if _again.get(k) is not None}
            best.update(_got)
            diag.append(f'ring-field re-read for {_ring}: ' + (f'read {_got}' if _got else 'nothing'))
        best.pop('serving_size_text', None)
        return best
    except Exception as _e:
        diag.append(f'error: {type(_e).__name__}: {_e}')
        print(f'[vision] nfp-crop read failed: {_e}')
        return {}


# ── Single-file proofing ──────────────────────────────────────────────────────

_CONTAINS_CROP_PROMPT = (
    'This image is a crop of a food package back panel around its Nutrition Facts table. It '
    'may be upside down, rotated or MIRROR-REVERSED; read it correctly oriented. Find the '
    'FALCPA allergen declaration, the line that begins with the word "Contains" followed by '
    'allergen names (e.g. "Contains: Milk, Wheat"). Ignore "contains less than 2% of" in the '
    'ingredient list; that is not the declaration. Return ONLY this JSON object:\n'
    '{"contains_statement": "<the text after Contains, exactly as printed, e.g. \\"Milk, '
    'Wheat\\", or null if no such line is visible in this image>"}\n'
    'Do NOT infer allergens from the ingredients: return only what the Contains line prints, '
    'and null if you cannot clearly read one.')


_API_PIXELS = 1_140_000


def _jpeg_tiles(img, overlap: float = 0.15) -> list:
    """`img` as JPEG bytes, whole if it fits the API's pixel budget, else as a
    2x2 grid of overlapping tiles, each within the budget. Shrinking a large
    crop (a 14,500 px pouch proof) to one budget-sized image leaves small print
    a few pixels tall; tiles keep about twice the resolution."""
    import io
    def _fit(t):
        if t.width * t.height > _API_PIXELS:
            sc = (_API_PIXELS / float(t.width * t.height)) ** 0.5
            t = t.resize((max(1, int(t.width * sc)), max(1, int(t.height * sc))))
        b = io.BytesIO()
        t.save(b, format='JPEG', quality=92)
        return b.getvalue()
    if img.width * img.height <= _API_PIXELS * 1.5:
        return [_fit(img)]
    w, h = img.size
    out = []
    for ty in (0, 1):
        for tx in (0, 1):
            x0 = max(0, int((tx * 0.5 - overlap / 2) * w)); x1 = min(w, int(((tx + 1) * 0.5 + overlap / 2) * w))
            y0 = max(0, int((ty * 0.5 - overlap / 2) * h)); y1 = min(h, int(((ty + 1) * 0.5 + overlap / 2) * h))
            out.append(_fit(img.crop((x0, y0, x1, y1))))
    return out


def _jpeg_bands(img, max_long: int = 1400, overlap: float = 0.12) -> list:
    """`img` as JPEG bytes in full-width horizontal bands, top to bottom, each
    within the API's pixel budget. For copying text: a 2x2 grid splits every
    printed line at the vertical seam and the read copies half of each (CI run
    38814047567: "SteviaLe", "CocoaPow"); a band never cuts a line across."""
    import io
    if img.width > max_long:
        s = max_long / float(img.width)
        img = img.resize((max_long, max(1, int(img.height * s))))
    w, h = img.size
    band_h = max(1, min(h, int(_API_PIXELS / w)))
    n = max(1, -(-h // band_h))
    if n > 1:
        n = max(1, -(-int(h * (1 + overlap)) // band_h))
    out = []
    for i in range(n):
        y0 = max(0, int(i * h / n - overlap * band_h / 2))
        y1 = min(h, y0 + band_h)
        b = io.BytesIO()
        img.crop((0, y0, w, y1)).save(b, format='JPEG', quality=92)
        out.append(b.getvalue())
    return out


def _read_near_panel(img_path: str, bbox, prompt: str, accept, max_tokens: int = 300,
                     bands: bool = False, pad_x: float = 0.6):
    """Ask about the text around the Nutrition Facts panel — a padded crop of
    the panel's box, turned upright, tried as is, rotated 180 and mirrored.
    `accept(data)` returns the answer to keep from the reply JSON, or None to
    try the next orientation. None when nothing is accepted. Never raises."""
    if not (ANTHROPIC_AVAILABLE and PIL_AVAILABLE and bbox):
        return None
    try:
        import base64, io
        im = Image.open(img_path).convert('RGB')
        W, H = im.size
        x0, y0, x1, y1 = bbox
        pw, ph = (x1 - x0) * pad_x, (y1 - y0) * 0.6
        box = (max(0, int((x0 - pw) * W)), max(0, int((y0 - ph) * H)),
               min(W, int((x1 + pw) * W)), min(H, int((y1 + ph) * H)))
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            return None
        crop = _upright(im.crop(box))
        _client = _anthropic.Anthropic(api_key=os.environ['ANTHROPIC_API_KEY'])
        for _t in (None, Image.ROTATE_180, Image.FLIP_LEFT_RIGHT):
            pim = crop if _t is None else crop.transpose(_t)
            tiles = _jpeg_bands(pim) if bands else _jpeg_tiles(pim)
            _lead = ([{'type': 'text', 'text': (
                'These images are overlapping horizontal bands of one crop, top to bottom; a line '
                'in the overlap appears twice — copy it once.' if bands else
                'These images are overlapping tiles of one crop.')}] if len(tiles) > 1 else [])
            _msg = _client.messages.create(
                model='claude-sonnet-4-6', max_tokens=max_tokens, extra_body={'temperature': 0},
                messages=[{'role': 'user', 'content': _lead + [
                    {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg',
                                                 'data': base64.standard_b64encode(tb).decode('utf-8')}}
                    for tb in tiles] + [{'type': 'text', 'text': prompt}]}])
            if getattr(_msg, 'stop_reason', None) == 'max_tokens':
                continue
            _txt = next((b.text for b in (_msg.content or []) if getattr(b, 'text', None)), '')
            _start = _txt.find('{')
            if _start < 0:
                continue
            data, _ = json.JSONDecoder().raw_decode(_txt[_start:])
            got = accept(data)
            if got:
                return got
        return None
    except Exception as _e:
        print(f'[vision] near-panel read failed: {_e}')
        return None


def _settle_contains_statement(full_page, crop):
    """Which Contains line to trust.

    The full-page pass both misses this line (run 37975487968, the buttermilk
    pouch) and invents allergens on it (CI 47187434377 and 47185969092: the
    same pouch's line is "Milk", the ingredient statement has no wheat, and
    the full-page read added Wheat). The crop of the panel is the reader for
    that line. Use it when it returns a statement; otherwise keep the
    full-page text.
    Returns (statement or None, source 'crop'/'vision'/None).
    """
    if crop:
        return crop, 'crop'
    if full_page:
        return full_page, 'vision'
    return None, None


def _read_contains_crop(img_path: str, bbox):
    """The FALCPA "Contains:" line, re-read from a crop around the Nutrition
    Facts panel. The full-page vision pass misses it on small, upside-down back
    panels (run 37975487968: the buttermilk pouch read no Contains line, so a
    record declaring Wheat could not be checked). The declaration sits beside
    the panel with the ingredients, so a padded crop of the panel's box holds
    it. Returns the statement text, or None. Never raises."""
    def _accept(data):
        cs = data.get('contains_statement')
        if isinstance(cs, str) and cs.strip() and cs.strip().lower() not in ('null', 'none', 'n/a') \
                and any(_canonical_allergen(p) for p in re.split(r'[,;/&]|\band\b', cs)):
            return re.sub(r'(?i)^\s*contains\s*:?\s*', '', cs.strip())
        return None
    return _read_near_panel(img_path, bbox, _CONTAINS_CROP_PROMPT, _accept)


_DISCLAIMER_CROP_PROMPT = (
    'This image is a crop of a food package back panel around its Nutrition Facts table. It may be '
    'upside down, rotated or MIRROR-REVERSED; read it correctly oriented. Is there a disclaimer that '
    'begins "These statements have not been evaluated" (often in a small box, with an asterisk)? '
    'Return ONLY this JSON object:\n'
    '{"disclaimer": "<the disclaimer copied exactly as printed, or null if none is visible in this image>"}')


def _read_disclaimer_crop(img_path: str, bbox):
    """The DSHEA disclaimer, read from the area around the Nutrition Facts panel
    (where the pancake pouches print it, upside down and small — the full-page
    pass and the tiled whole-artwork read each missed it on 3 of 4 pouches, CI
    run 38789924924). Returns the text only if it carries the disclaimer's own
    wording. Never raises."""
    def _accept(data):
        t = data.get('disclaimer')
        if isinstance(t, str) and re.search(r'statements\s+have\s+not\s+been\s+evaluated', t, re.I):
            return t.strip()
        return None
    return _read_near_panel(img_path, bbox, _DISCLAIMER_CROP_PROMPT, _accept)


_INGREDIENTS_VERBATIM_PROMPT = (
    'This image is a crop of a food package back panel around its Nutrition Facts table. It may be '
    'upside down, rotated or MIRROR-REVERSED; read it correctly oriented. Find the ingredient '
    'statement (it begins "Ingredients:"). Copy it CHARACTER FOR CHARACTER, ONE PRINTED LINE PER '
    'ARRAY ENTRY, exactly as the lines break on the label: keep every space and every missing '
    'space. If two words are printed with no space between them (e.g. "SteviaLeaf"), or a comma '
    'has no space after it (e.g. "Powder,Salt"), copy them that way. Do NOT join lines, correct, '
    'normalise or reflow anything. Return ONLY this JSON object:\n'
    '{"lines": ["<first printed line of the statement, starting after Ingredients:>", '
    '"<second line>", ...]} or {"lines": null} if no statement is visible in this image.')


def _read_ingredients_verbatim(img_path: str, bbox):
    """The ingredient statement copied character for character from the area
    around the Nutrition Facts panel, line by line as printed, spacing kept.
    The full-page transcription reflows text and silently repairs a missing
    space, so it cannot show "SteviaLeaf" or "Powder,Himalayan" (run aa5b6042:
    eight of sixteen files). Lines are kept apart: a line break is a space, and
    a read that joined "Monk" / "Fruit" across one reported "MonkFruit" (CI run
    38808063967). Returns the lines joined by newlines, or None. Never raises."""
    def _accept(data):
        lines = data.get('lines')
        if isinstance(lines, list) and all(isinstance(x, str) for x in lines):
            text = '\n'.join(x.strip() for x in lines if x.strip())
            if text.count(',') >= 2:
                return re.sub(r'(?i)^\s*ingredients?\s*:?\s*', '', text)
        return None
    # Bands, not a 2x2 grid, so no printed line is cut; the statement sits
    # above or below the panel at about its width, so a narrow side margin
    # keeps the text large.
    return _read_near_panel(img_path, bbox, _INGREDIENTS_VERBATIM_PROMPT, _accept, max_tokens=1200,
                            bands=True, pad_x=0.15)


# Live-text path: on hold until live-text PDFs are confirmed available from the
# designer. Off, no file is paired or read through its text layer and every
# check takes the OCR path. Set LIVE_TEXT_ENABLED=true to turn it on.
LIVE_TEXT_ENABLED = _env_flag('LIVE_TEXT_ENABLED', False)


def _acquire_live_text(pdf_path: str, live_pdf: str = None) -> dict:
    """The file's live text, if any: its own text layer when it carries label
    copy ('own'), else a paired companion live-text PDF ('companion', with its
    layout comparison). None when neither, or when the path is switched off
    (LIVE_TEXT_ENABLED) — the OCR path."""
    if not LIVE_TEXT_ENABLED:
        return None
    try:
        import live_text as _lt
    except Exception:
        return None
    if _lt.has_label_text(pdf_path):
        return {'mode': 'own', 'source': os.path.basename(pdf_path), 'lt': _lt.extract(pdf_path),
                'layout': 'n/a', 'note': 'label copy read from the print file\'s own text layer'}
    if not live_pdf:
        return None
    src = os.path.basename(live_pdf)
    if not _lt.has_label_text(live_pdf):
        return {'mode': 'rejected', 'source': src, 'lt': None, 'layout': 'n/a',
                'note': f'{src} was supplied as the live-text PDF but carries no label copy in its text layer'}
    state, detail = _lt.compare_layout(pdf_path, live_pdf)
    if state == 'mismatch':
        return {'mode': 'rejected', 'source': src, 'lt': None, 'layout': state,
                'note': f'{src} is not the same artwork as the print file ({detail}); its text was not used'}
    return {'mode': 'companion', 'source': src, 'lt': _lt.extract(live_pdf), 'layout': state, 'note': detail}


def _dv_number(v):
    m = re.match(r'^\s*(\d+(?:\.\d+)?)\s*%?\s*$', str(v))
    if not m:
        return v
    f = float(m.group(1))
    return int(f) if f.is_integer() else f


def _label_copy_from_live(live: dict, ingredients_raw, allergen_contains, artwork_panel) -> dict:
    """Label-copy inputs, taking each element from the live text where it can
    be trusted and from the OCR reads otherwise. A companion file's element is
    trusted only where it agrees in content with the print file's own read (or,
    with no such read, where the two layouts matched)."""
    import live_text as _lt
    lc = _label_copy_from_reads(ingredients_raw, allergen_contains, artwork_panel)
    if not live or live['mode'] == 'rejected':
        if live:
            lc['note'] = live['note']
        return lc
    own, lt = live['mode'] == 'own', live['lt']
    layout_ok = live.get('layout') == 'match'
    who = f'the live-text file {live["source"]}'

    def _take(key, live_val, ocr_val, same):
        el = lc[key]
        if own:
            el.update(text=live_val, path='live_text', absent=live_val is None)
        elif live_val is None and ocr_val is None:
            el.update(text=None, path='live_text', absent=True)
        elif live_val is not None and ocr_val is not None:
            if same(live_val, ocr_val):
                el.update(text=live_val, path='live_text')
            else:
                diffs = _lt.char_diff(live_val, ocr_val, width=30)[:3]
                where = '; '.join(f'live "…{d["context"]}…" vs print file "{d["approved"]}"' for d in diffs)
                el.update(unverified=(f'{who} and the print file disagree ({where}) — confirm which one '
                                      'is going to press'), path='live_text vs ocr')
        elif live_val is not None and layout_ok:
            el.update(text=live_val, path='live_text')
        elif live_val is not None:
            el.update(unverified=(f'the print file\'s own {key} could not be read to confirm the text in '
                                  f'{who} belongs to it ({live.get("note")})'), path='live_text vs ocr')
        # live_val None but the print file has one: keep the OCR read.

    stmt = _lt.ingredient_statement(lt)
    _take('ingredients', stmt, _strip_label(ingredients_raw, r'^ingredients?\s*:\s*') or None,
          lambda a, b: _normalize_stmt(a) == _normalize_stmt(b) or _lt.content_equal(a, b))
    _take('contains', _lt.contains_line(lt), lc['contains']['text'],
          lambda a, b: _lt.content_equal(a, b))

    live_dv = {f'{k}_dv': _dv_number(v) for k, v in (_lt.dv_column(lt) or {}).items()}
    crop_dv = lc['dv']['values']
    used, unverified = dict(crop_dv), {}
    for k, v in live_dv.items():
        c = crop_dv.get(k)
        if own or (c is not None and _amounts_equal(c, v)) or (c is None and layout_ok):
            used[k] = v
        elif c is not None:
            unverified[k] = f'{who} reads {v}% but the print file reads {c}% — confirm which is going to press'
        else:
            unverified[k] = f'the print file\'s own %DV could not be read to confirm {who}'
    if live_dv:
        lc['dv'] = {'values': used, 'path': 'live_text', 'unverified': unverified}
    lc['note'] = live['note']
    return lc


# How each check reads the artwork, when it does not depend on the text path.
_FIXED_CHECK_PATH = {'gtin': 'barcode', 'specs': 'pdf', 'eyemark': 'image', 'item_reference': 'ocr',
                     'front_callout': 'vision', 'netwt': 'vision_crop', 'nfp': 'vision_crop'}


def _check_paths(checks: dict, live: dict) -> dict:
    """{check: path} — which reader each check used: 'live_text' or 'ocr' for
    checks that read label copy, the fixed reader for the rest; the approved-
    panel check reports 'live_text', 'ocr' or 'mixed' from its label-copy
    elements. Stamped on each check as checks[k]['path'] too."""
    text_path = 'live_text' if live and live.get('mode') == 'own' else 'ocr'
    out = {}
    for k, c in (checks or {}).items():
        if not isinstance(c, dict):
            continue
        if k == 'panel' and c.get('label_copy'):
            ps = {e['path'] for e in c['label_copy']}
            out[k] = ps.pop() if len(ps) == 1 else 'mixed'
        else:
            out[k] = _FIXED_CHECK_PATH.get(k, text_path)
        c['path'] = out[k]
    return out


def _proof_single(pdf_path: str, gtin_rows: list, work_dir: str,
                  brand_config: dict = None, spec_rows: list = None, live_pdf: str = None,
                  file_to_readydoc: bool = True) -> dict:
    brand_config = brand_config or {}
    fname = os.path.basename(pdf_path)
    # Live text first: the print file's own text layer, or a paired companion.
    _live = _acquire_live_text(pdf_path, live_pdf)
    if LIVE_TEXT_ENABLED:
        print(f'[live-text] {fname} ' + (f'{_live["mode"]} ({_live["source"]}): {_live["note"]}' if _live
                                         else 'none — OCR path'))
    # Prefix intermediate filenames with a short unique token so that files which
    # happen to share a stem (same name, re-upload) cannot collide on their
    # _ocr*.png temp paths — required for safe concurrent processing.
    stem = uuid.uuid4().hex[:8] + '_' + Path(pdf_path).stem

    # ── Convert PDF → PNG ────────────────────────────────────────────────────
    img_prefix = os.path.join(work_dir, stem)
    subprocess.run(
        ['pdftoppm', '-r', '400', '-png', '-singlefile', pdf_path, img_prefix],
        capture_output=True, check=True, timeout=120,
    )
    img_path = img_prefix + '.png'
    if not os.path.exists(img_path):
        candidates = sorted(
            f for f in os.listdir(work_dir)
            if f.startswith(stem) and f.endswith('.png')
        )
        if not candidates:
            raise FileNotFoundError(f'pdftoppm produced no PNG for {fname}')
        img_path = os.path.join(work_dir, candidates[0])

    # ── Load image + preprocess for OCR ─────────────────────────────────────
    # Load first so we can enhance before running Tesseract
    img = None
    img_ocr_base = None  # auto-cropped version used for all OCR passes
    img_for_ocr = img_path  # default: use raw PNG if PIL unavailable
    if PIL_AVAILABLE:
        try:
            from PIL import ImageEnhance, ImageFilter, ImageChops as _IChops
            img = Image.open(img_path).convert('RGB')

            # Auto-crop to the packaging die cut — removes the white bleed/border
            # that pdftoppm adds around the artwork. Without this, the packaging
            # content occupies only a fraction of the rendered image and OCR
            # resolution per character is too low for small label text.
            img_ocr_base = img
            try:
                _gray_c = img.convert('L')
                _white_ref = Image.new('L', img.size, 255)
                _diff_c = _IChops.difference(_gray_c, _white_ref)
                _bbox_c = _diff_c.getbbox()
                if _bbox_c:
                    _pad_c = max(20, int(min(img.width, img.height) * 0.015))
                    _box_c = (
                        max(0, _bbox_c[0] - _pad_c),
                        max(0, _bbox_c[1] - _pad_c),
                        min(img.width,  _bbox_c[2] + _pad_c),
                        min(img.height, _bbox_c[3] + _pad_c),
                    )
                    _cw = _box_c[2] - _box_c[0]
                    _ch = _box_c[3] - _box_c[1]
                    # Only crop when the artwork noticeably smaller than the full page
                    if _cw < img.width * 0.88 or _ch < img.height * 0.88:
                        img_ocr_base = img.crop(_box_c)
            except Exception:
                pass

            # Grayscale + contrast boost + sharpen → significantly improves
            # Tesseract accuracy on small label text and mixed backgrounds
            _gray = img_ocr_base.convert('L')
            _gray = ImageEnhance.Contrast(_gray).enhance(1.8)
            _gray = ImageEnhance.Sharpness(_gray).enhance(2.5)
            _enhanced_path = img_prefix + '_ocr.png'
            _gray.save(_enhanced_path)
            img_for_ocr = _enhanced_path
        except Exception:
            pass

    # ── Native text: pdfplumber (column-aware, spatially sorted) ────────────
    # pdfplumber crops the page into left/right halves before extracting text,
    # so the NFP column and ingredient column are never interleaved.
    pdfplumber_text = ''
    if PDFPLUMBER_AVAILABLE:
        try:
            with _pdfplumber.open(pdf_path) as _plumb_doc:
                for _pg in _plumb_doc.pages:
                    _pw, _ph = _pg.width, _pg.height
                    _left_crop  = _pg.crop((0,       0, _pw / 2, _ph))
                    _right_crop = _pg.crop((_pw / 2, 0, _pw,     _ph))
                    pdfplumber_text += (_left_crop.extract_text()  or '') + '\n'
                    pdfplumber_text += (_right_crop.extract_text() or '') + '\n'
        except Exception:
            pass

    # ── Native text: PyMuPDF fallback ────────────────────────────────────────
    native_text = ''
    page_rotation = 0
    try:
        import fitz as _fitz
        _doc = _fitz.open(pdf_path)
        native_text = '\n'.join(_doc[i].get_text() for i in range(len(_doc)))
        page_rotation = _doc[0].rotation if len(_doc) > 0 else 0
        _doc.close()
    except Exception:
        pass

    # ── OCR: region-based (left half + right half) with PSM 6 ───────────────
    # Replaces the old PSM 3 full-page pass. PSM 3 interleaved columns and
    # cut off the bottom of the ingredient column ("Contains: Milk" was lost).
    # PSM 6 (uniform block) on each half reads each column independently.
    # Every OCR pass that fails is recorded on the result, not swallowed: a
    # Tesseract timeout used to leave that pass's text empty with no trace, so
    # a file proofed on no OCR at all looked exactly like a file whose OCR
    # simply found nothing.
    ocr_failures = []

    def _ocr_failed(label, exc):
        msg = f'{label}: {type(exc).__name__}: {str(exc)[:120]}'
        ocr_failures.append(msg)
        print(f'[ocr] {fname} pass failed — {msg}')

    ocr_left = ocr_right = ''
    if PIL_AVAILABLE:
        try:
            _ocr_full = Image.open(img_for_ocr)
            _ow, _oh  = _ocr_full.size
            _left_img  = _ocr_full.crop((0,        0, _ow // 2, _oh))
            _right_img = _ocr_full.crop((_ow // 2, 0, _ow,      _oh))
            _left_path  = img_prefix + '_ocr_left.png'
            _right_path = img_prefix + '_ocr_right.png'
            _left_img.save(_left_path)
            _right_img.save(_right_path)
            _rl = subprocess.run(
                ['tesseract', _left_path,  'stdout', '--oem', '3', '--psm', '6', '-l', 'eng'],
                capture_output=True, text=True, timeout=90,
            )
            ocr_left = _rl.stdout
            _rr = subprocess.run(
                ['tesseract', _right_path, 'stdout', '--oem', '3', '--psm', '6', '-l', 'eng'],
                capture_output=True, text=True, timeout=90,
            )
            ocr_right = _rr.stdout
        except Exception as _e:
            _ocr_failed('psm6 halves', _e)

    # If the cheap reads (native text + PSM 6 columns) already show this is an
    # outlined press-ready file — no nutrition anchors — the 4 remaining Tesseract
    # passes will only produce garbage that Claude Vision overrides anyway. Skip
    # them when vision is available to supply the values (halves CPU per outlined
    # file). When vision is NOT configured, keep every pass — they're all we have.
    _early_text = pdfplumber_text + '\n' + native_text + '\n' + ocr_left + '\n' + ocr_right
    _skip_extra_ocr = ANTHROPIC_AVAILABLE and _ocr_lacks_nutrition(_early_text)

    # ── OCR: PSM 11 sparse — full-page catchall ──────────────────────────────
    # Catches any isolated text the region passes miss (e.g. single-column
    # layouts, rotated text, corner stamps).
    ocr_sparse = ''
    if not _skip_extra_ocr:
        try:
            r2 = subprocess.run(
                ['tesseract', img_for_ocr, 'stdout', '--oem', '3', '--psm', '11', '-l', 'eng'],
                capture_output=True, text=True, timeout=90,
            )
            ocr_sparse = r2.stdout
        except Exception as _e:
            _ocr_failed('psm11 sparse', _e)

    # ── OCR: inverted halves — catches white text on colored backgrounds ────────
    # ProDough badge callouts (e.g. "117 Calories", "25G Protein") use white
    # text inside colored circles. We invert both halves independently so badges
    # on either the front or back panel are captured.
    ocr_inv_left = ocr_inv_right = ''
    if PIL_AVAILABLE and not _skip_extra_ocr:
        try:
            from PIL import ImageOps as _ImageOps
            _inv_left = _ImageOps.invert(_left_img.convert('RGB'))
            _inv_left_path = img_prefix + '_ocr_inv_left.png'
            _inv_left.save(_inv_left_path)
            _ri = subprocess.run(
                ['tesseract', _inv_left_path, 'stdout', '--oem', '3', '--psm', '11', '-l', 'eng'],
                capture_output=True, text=True, timeout=90,
            )
            ocr_inv_left = _ri.stdout
        except Exception as _e:
            _ocr_failed('inverted left', _e)
        try:
            _inv_right = _ImageOps.invert(_right_img.convert('RGB'))
            _inv_right_path = img_prefix + '_ocr_inv_right.png'
            _inv_right.save(_inv_right_path)
            _rr2 = subprocess.run(
                ['tesseract', _inv_right_path, 'stdout', '--oem', '3', '--psm', '11', '-l', 'eng'],
                capture_output=True, text=True, timeout=90,
            )
            ocr_inv_right = _rr2.stdout
        except Exception as _e:
            _ocr_failed('inverted right', _e)

    # ── OCR: binary threshold — gives Tesseract the cleanest possible input ───
    # Adaptive thresholding converts the image to pure B&W which Tesseract reads
    # more reliably than grayscale on gradient/complex backgrounds.
    ocr_binary = ''
    if PIL_AVAILABLE and img_ocr_base is not None and not _skip_extra_ocr:
        try:
            _bin_img = img_ocr_base.convert('L')
            _bin_img = _bin_img.point(lambda p: 255 if p > 140 else 0, '1').convert('L')
            _bin_path = img_prefix + '_ocr_bin.png'
            _bin_img.save(_bin_path)
            _rb = subprocess.run(
                ['tesseract', _bin_path, 'stdout', '--oem', '3', '--psm', '11', '-l', 'eng'],
                capture_output=True, text=True, timeout=90,
            )
            ocr_binary = _rb.stdout
        except Exception as _e:
            _ocr_failed('binary', _e)

    # Barcode + spec match up front: the net-weight reconciliation is the flagship
    # check and must NOT ride on a flaky Tesseract-only serving read. When a fill
    # weight is on file (a net-weight verdict is in play), Claude Vision is forced
    # on below so the panel comes from the reliable isolated crop, not OCR guesswork.
    barcode_gtins = _scan_barcodes(img_path)
    matched_spec = _match_spec_row(barcode_gtins, fname, spec_rows or [])
    _fill_weight = (matched_spec.get('fill_weight_g') if matched_spec else None)
    if _fill_weight is None:
        _fill_weight = brand_config.get('fill_weight_g')

    # Same reasoning, same source of truth pattern, one step further: an
    # approved nutrition panel in ReadyDoc puts a verdict in play too, and that
    # exact-match diff must not rest on a Tesseract-only read either. Computed
    # up front (before the vision gate) so its presence can force vision on,
    # same as fill weight above.
    _gtin_lookup = barcode_gtins[0] if (barcode_gtins and len(set(barcode_gtins)) == 1) else None
    _sku_lookup = matched_spec.get('sku') if matched_spec else None
    _approved_panel, _panel_fetch_reason = _fetch_approved_panel(
        _gtin_lookup, _sku_lookup, file_to_readydoc=file_to_readydoc)
    # Is the master fill weight for the approved formula? Withheld if not.
    _formula_prov = _formula_provenance(matched_spec, _approved_panel) if matched_spec else None
    _fill_for_netwt = None if (_formula_prov or {}).get('state') == 'mismatch' else _fill_weight
    _prior_panel_version = _fetch_prior_panel_version(
        _gtin_lookup, _sku_lookup, file_to_readydoc=file_to_readydoc)

    ocr_claude = ''
    vision_nutrition = None
    vision_allergens = None
    vision_eyemark = None
    vision_panel = None
    vision_nfp_bbox = None
    vision_dshea = False
    nfp_read = {}
    _dv_marks = {}
    _nfp_crop_diag = []
    _front_crop_diag = []
    _front_read, _full_front = None, {}
    _vision_diag = ''
    # Gate Claude Vision on whether the nutrition content actually came through —
    # not raw word count. Outlined-text PDFs yield garbage; reverse/mirror-printed
    # film yields readable-but-backwards words ("seirolaC", "noissimrep") that fool
    # a word-count gate. Both cases lack the real nutrition anchor words, so use
    # those as the trigger. pdfplumber/PyMuPDF native text is checked first so we
    # skip the API call when the PDF still carries live text.
    _pre_claude_text = (
        pdfplumber_text + '\n' + native_text + '\n' +
        ocr_left + '\n' + ocr_right + '\n' + ocr_sparse + '\n' +
        ocr_inv_left + '\n' + ocr_inv_right + '\n' + ocr_binary
    )
    _front_ocr = ocr_left + '\n' + ocr_inv_left + '\n' + ocr_inv_right
    # Every panel-bearing file goes to vision — the isolated panel crop is the
    # only reader allowed to supply panel fields (see _should_run_vision).
    _run_vision = _should_run_vision(_pre_claude_text, _front_ocr, fname,
                                     expects_panel=_expects_nutrition_panel(brand_config))
    if not ANTHROPIC_AVAILABLE:
        _vision_diag = 'vision: skipped — ANTHROPIC_API_KEY not set / anthropic not installed'
    elif not _run_vision:
        _vision_diag = 'vision: not needed — no nutrition panel expected; Tesseract read allergens and (n/a) eyemark'
    else:
        _vision = _claude_vision_ocr(img_path)
        ocr_claude = _vision.get('raw_text', '')
        vision_nutrition = {
            'front_callout': _vision.get('front_callout', {}),
            'nfp': _vision.get('nfp', {}),
        }
        vision_allergens = _vision.get('allergens', {})
        vision_eyemark = _vision.get('eyemark', {})
        vision_panel = _vision.get('panel', {})
        vision_nfp_bbox = _vision.get('nfp_bbox')
        vision_dshea = bool(_vision.get('dshea_disclaimer'))
        # Durable read: re-read the Nutrition Facts panel from an isolated crop so
        # its small digits are legible instead of squashed in the full-page pass.
        nfp_read = _read_nfp_panel(img_path, vision_nfp_bbox, diag=_nfp_crop_diag)
        # %DV column marks are not panel values: keep them out of every value map.
        _dv_marks = {k: nfp_read.pop(k) for k in ('dv_blank', 'dv_header', 'dv_column_empty',
                                                       'other_vm', 'dv_confirm') if k in nfp_read}
        print(f'[nfp-crop] {fname} ' + ('OK ' if nfp_read else 'NOTHING READ ') + ' | '.join(_nfp_crop_diag))
        # Front call-out rings: only the isolated read (panel masked) may supply
        # them. The full-page values are kept as unconfirmed — reported, never
        # compared (run 142db86d: the full page read a 100-cal ring as 130).
        _front_read = _read_front_callouts(img_path, vision_nfp_bbox, diag=_front_crop_diag)
        print(f'[front-crop] {fname} ' + ('OK ' if _front_read else 'NOTHING READ ')
              + ' | '.join(_front_crop_diag) + f' | full-page front={_vision.get("front_callout", {})}')
        _full_front = dict(vision_nutrition.get('front_callout') or {})
        # Downstream consumers (approved-panel diff, snapshot) see only values a
        # ring read bound through its own caption.
        vision_nutrition['front_callout'] = {
            r['field']: r['value'] for r in map(_parse_ring, _front_read.get('rings') or [])
            if r['kind'] == 'nutrient'}
        # The Contains line is read from a crop of the panel whenever that
        # crop returns one. The full-page pass is only the fallback: it misses
        # the line on this pouch and, on other runs of the same file, adds
        # Wheat to a line that says Milk.
        _page_cs = (vision_allergens or {}).get('contains_statement')
        if vision_nfp_bbox and (_page_cs or _approved_allergens(_approved_panel)):
            _crop_cs = _read_contains_crop(img_path, vision_nfp_bbox)
            _cs, _cs_src = _settle_contains_statement(_page_cs, _crop_cs)
            if _cs and _cs_src == 'crop':
                vision_allergens = dict(vision_allergens or {}, contains_statement=_cs,
                                        contains_source='crop')
                if _page_cs and _page_cs.strip().lower() != _cs.strip().lower():
                    print(f'[contains] {fname} full-page {_page_cs!r} replaced by crop {_cs!r}')
        _vision_diag = 'vision: {} | front={} nfp={} allergens={} eyemark={} panel={} bbox={} nfp_crop={}'.format(
            _vision.get('status', '?'),
            _vision.get('front_callout', {}),
            _vision.get('nfp', {}),
            _vision.get('allergens', {}),
            _vision.get('eyemark', {}),
            _vision.get('panel', {}),
            vision_nfp_bbox,
            nfp_read,
        )

    combined_text = (
        pdfplumber_text + '\n' +
        native_text     + '\n' +
        ocr_left        + '\n' +
        ocr_right       + '\n' +
        ocr_sparse      + '\n' +
        ocr_inv_left    + '\n' +
        ocr_inv_right   + '\n' +
        ocr_binary      + '\n' +
        ocr_claude
    )

    # Consumer-label text only — excludes the production print-spec sidebar
    # (dielines, seal dimensions, CMYK separations, material, unwind, approver,
    # phone/part numbers) that Tesseract reads off press-ready proofs. That sidebar
    # is relevant ONLY to Wind Direction and Print Specs; feeding it into the
    # content/compliance checks caused false positives (e.g. a print code matching
    # an "artificial ingredient" marker). When Claude Vision read the artwork its
    # raw_text IS the clean label, so use it; otherwise (live-text labels with no
    # vision pass) fall back to the full OCR, which carries the label itself.
    label_text = ocr_claude if len(ocr_claude.strip()) > 40 else combined_text
    # A print file that carries its own live label copy is read from it.
    if _live and _live['mode'] == 'own':
        label_text = _live['lt']['text']

    # barcode_gtins and matched_spec were computed up front (before the vision gate).
    brand_mode = brand_config.get('brand_mode', 'prodough')

    # Wind direction: form override > spec sheet > nothing
    effective_wind = brand_config.get('wind_direction', '').strip()
    if not effective_wind and matched_spec.get('wind_direction'):
        effective_wind = matched_spec['wind_direction']

    # Required eyemark color: spec sheet > brand_config
    required_eyemark = (
        matched_spec.get('eye_mark_color') or
        matched_spec.get('eyemark color') or
        matched_spec.get('eyemark_color') or
        matched_spec.get('eye mark color') or
        matched_spec.get('eyemark') or
        brand_config.get('required_eyemark_color', '')
    ).strip().lower() if matched_spec else brand_config.get('required_eyemark_color', '').strip().lower()

    # Nutrition-panel reconciliation inputs: the OCR text read overlaid with the
    # authoritative vision panel, plus the external fill weight from the master list
    # (spec sheet > brand_config). Fill weight absent → the check runs UNVERIFIED.
    _panel = _merge_panel(_parse_panel_from_text(label_text), vision_panel)
    # The isolated NFP-crop read is the most reliable source for the panel fields —
    # it wins over the full-page vision structured read. Only overwrite with
    # values it actually returned. Every field carries its reader in _src
    # ('nfp_crop' | 'vision_struct' | 'page_regex' | None) so the report can tell
    # a value read cleanly from the panel crop from one scraped off the page.
    _SERVING_FIELDS = ('serving_size_g', 'serving_size_cups', 'servings_per_container', 'serving_size_desc')
    for _k in _SERVING_FIELDS:
        if nfp_read.get(_k) is not None:
            _panel[_k] = nfp_read[_k]
            _panel['_src'][_k] = 'nfp_crop'
    # The crop ran but recovered no serving line (a failed or unreadable read).
    # The full-page structured read is NOT a stand-in for it: on run 37844252128
    # it read the pancake panels as 65g / 7 servings (true 83g / 5) and raised a
    # false serving CRITICAL on every one. Quarantine those values, as page-regex
    # reads are, so the serving checks report not evaluated instead.
    _vision_unconfirmed = {}
    if vision_panel is not None and not any(nfp_read.get(_k) is not None for _k in _SERVING_FIELDS):
        for _k in _SERVING_FIELDS:
            if _panel['_src'].get(_k) == 'vision_struct' and _panel.get(_k) is not None:
                _vision_unconfirmed[_k] = _panel.pop(_k)
                _panel['_src'].pop(_k, None)
    _PANEL_FIELDS = ('serving_size_g', 'serving_size_cups', 'servings_per_container',
                     'serving_size_desc', 'declared_net_weight_g', 'unit_count')
    _panel_provenance = {k: (_panel['_src'].get(k) if _panel.get(k) is not None else None)
                         for k in _PANEL_FIELDS}
    _panel_values = {k: _panel.get(k) for k in _PANEL_FIELDS}
    print('[reader] ' + fname + ' ' + ' '.join(
        f'{k}={_panel_values[k]!r}<{_panel_provenance[k] or "absent"}>' for k in _PANEL_FIELDS)
        + (f' page_regex_only={_panel["_page_regex"]}' if _panel.get('_page_regex') else '')
        + (f' vision_unconfirmed={_vision_unconfirmed}' if _vision_unconfirmed else ''))
    # Feed the crop's NFP calories/protein into the front-vs-NFP comparison, and
    # keep its carb components for the net-carb recompute.
    if nfp_read:
        vision_nutrition = dict(vision_nutrition or {})
        _nfp_vals = dict(vision_nutrition.get('nfp') or {})
        if nfp_read.get('calories') is not None:
            _nfp_vals['calories'] = _num_or_none(nfp_read['calories'])
        if nfp_read.get('protein_g') is not None:
            _nfp_vals['protein_g'] = _num_or_none(nfp_read['protein_g'])
        if nfp_read.get('added_sugar_g') is not None:
            _nfp_vals['added_sugar_g'] = _num_or_none(nfp_read['added_sugar_g'])
        # Carry the crop's carb components too, so the net-carb recompute reads the
        # same reliable source as the serving size (not a stale full-page read).
        for _ck in ('total_carbohydrate_g', 'dietary_fiber_g', 'sugar_alcohol_g'):
            if nfp_read.get(_ck) is not None:
                _nfp_vals[_ck] = nfp_read[_ck]
        vision_nutrition['nfp'] = _nfp_vals

    # A protein-options strip ("19G as packaged / 23G replace water with milk /
    # 29G ... add an egg") sits close to the NFP on the back panel, and its
    # as-prepared values can be picked up as the panel's own protein read (job
    # c2beb887). Correct it here, once, regardless of which read produced it —
    # before it reaches any check. Every downstream consumer (front-vs-NFP,
    # approved-panel diff, the protein-claims scan, cross-SKU collision) reads
    # this same value.
    if vision_nutrition and (vision_nutrition.get('nfp') or {}).get('protein_g') is not None:
        _protein_g = vision_nutrition['nfp']['protein_g']
        _corrected_protein, _protein_note = _correct_protein_from_strip(_protein_g, label_text)
        if _protein_note:
            print(f'[nfp] {_protein_note}')
            vision_nutrition = dict(vision_nutrition, nfp=dict(vision_nutrition['nfp'],
                                                                protein_g=_corrected_protein))
            if nfp_read.get('protein_g') is not None:
                nfp_read = dict(nfp_read, protein_g=_corrected_protein)

    # Was the serving/servings that a net-weight verdict rests on actually read by
    # VISION (the isolated crop, the vision panel, or vision's transcription that
    # label_text uses) — or only by Tesseract? A fill-weight PASS must never rest on
    # a Tesseract-only serving read (that is the arithmetic-twin false-PASS hole).
    _label_is_vision = len(ocr_claude.strip()) > 40
    _netwt_vision_backed = (
        _label_is_vision
        or any(nfp_read.get(k) is not None for k in ('serving_size_g', 'servings_per_container'))
        or any((vision_panel or {}).get(k) is not None
               for k in ('serving_size_g', 'servings_per_container')))

    # _fill_weight, _approved_panel, and _prior_panel_version were all computed
    # up front (before the vision gate). _gtin_lookup/_sku_lookup likewise.

    # Revision comparison (Checks 7 & 8): snapshot this label's content and pull
    # the prior proofed version for this SKU from stored history (ReadyDoc → local).
    _snapshot = _build_label_snapshot(label_text, _panel, vision_nutrition,
                                      reader_source='vision' if _label_is_vision else 'ocr')
    # DSHEA disclaimer: any of three reads — the label text, vision's structured
    # flag, or the Tesseract passes (which include the upside-down back-panel
    # reads). Vision alone missed it intermittently on the pancake pouches, all
    # four of which print it (CI run 38784993759): a correct REVIEW that came
    # and went between runs of the same file.
    _dshea_re = r'statements\s+have\s+not\s+been\s+evaluated'
    _snapshot['dshea_disclaimer'] = (bool(_snapshot.get('dshea_disclaimer')) or vision_dshea
                                     or bool(re.search(_dshea_re, combined_text, re.I))
                                     or bool(re.search(_dshea_re, (_front_read or {}).get('disclaimer') or '', re.I)))
    # Not found yet: a targeted, upright read of the panel's surroundings, where
    # back-panel disclaimers sit. Only then — most files already have an answer.
    if not _snapshot['dshea_disclaimer'] and vision_nfp_bbox:
        _snapshot['dshea_disclaimer'] = bool(_read_disclaimer_crop(img_path, vision_nfp_bbox))
    print(f'[dshea] {fname} disclaimer {"present" if _snapshot["dshea_disclaimer"] else "not found"}')
    _prior_snapshot = _fetch_prior_snapshot(
        _gtin_lookup, _sku_lookup, file_to_readydoc=file_to_readydoc)

    # Approved-nutrition-panel comparison (the outside-the-artwork source of
    # truth): combine the isolated NFP-crop read (the full FDA field set) with
    # the merged panel's more authoritative serving_size_g/servings_per_container
    # and the settled calories/protein/added-sugar the front-vs-NFP check uses.
    _artwork_panel_values = dict(nfp_read)
    for _k in ('serving_size_g', 'servings_per_container'):
        if _panel.get(_k) is not None:
            _artwork_panel_values[_k] = _panel[_k]
    _nfp_best = (vision_nutrition or {}).get('nfp') or {}
    for _k in ('calories', 'protein_g', 'added_sugar_g'):
        if _nfp_best.get(_k) is not None:
            _artwork_panel_values[_k] = _nfp_best[_k]
    _front_artwork_values = dict((vision_nutrition or {}).get('front_callout') or {})
    _front_nc = _front_net_carbs_g(label_text)
    if _front_nc is not None:
        _front_artwork_values['net_carbs_g'] = _front_nc
    _label_copy = _label_copy_from_live(
        _live, _snapshot.get('ingredients_raw'), (vision_allergens or {}).get('contains_statement'),
        _artwork_panel_values)
    _panel_check = _check_approved_panel(
        _artwork_panel_values, _front_artwork_values, _snapshot.get('ingredients_raw'),
        (vision_allergens or {}).get('contains_statement'),
        _approved_panel, prior_panel_version=_prior_panel_version, fetch_reason=_panel_fetch_reason,
        label_copy=_label_copy)
    if _label_copy.get('note') and _live and _live['mode'] == 'rejected':
        _panel_check.setdefault('issues', []).append({'severity': 'review', 'message': (
            f'Live-text PDF not used — {_label_copy["note"]}. Label copy was compared on the OCR path.')})

    # Locked die template (bottle shrink sleeve, …): registered once and reused
    # for every flavor on that die, so a proof never re-measures. Selected by the
    # -BTL- token, sleeve keywords, a matching spec row, or a format=Bottle picker.
    _die_template = _select_die_template(fname, combined_text, matched_spec, brand_config)

    if brand_mode == 'generic':
        is_film = brand_config.get('packaging_type', 'other') == 'stick'
        brand_name = brand_config.get('brand_name', '')
        checks = {
            'gtin':     _check_gtin(combined_text, fname, gtin_rows, barcode_gtins),
            'netwt':    _check_net_weight(_panel, fill_weight_g=_fill_for_netwt, fname=fname, serving_vision_backed=_netwt_vision_backed, prior_snapshot=_prior_snapshot),
            'eyemark':  _check_eyemark(img, is_film, fname, required_eyemark, vision_eyemark=vision_eyemark),
            'spelling': _check_spelling_generic(label_text, brand_name),
            'fda':      _check_fda_light(label_text, fname),
            'prep':     _check_prep_block(label_text, _panel),
            'ingredients': _check_ingredient_drift(_snapshot, _prior_snapshot),
            'claims':   _check_claims(_snapshot, _prior_snapshot),
            'specs':    _check_print_specs(pdf_path, brand_config, matched_spec, template=_die_template, img_path=img_path),
        }
        if is_film:
            checks['wind'] = _check_wind_direction(combined_text, effective_wind)
    else:
        is_film = _is_film_rollstock(fname, combined_text)
        proof_type = brand_config.get('proof_type', 'press')
        checks = {
            'gtin':     _check_gtin(combined_text, fname, gtin_rows, barcode_gtins),
            'panel':    _panel_check,
            'netwt':    _check_net_weight(_panel, fill_weight_g=_fill_for_netwt, fname=fname, serving_vision_backed=_netwt_vision_backed, prior_snapshot=_prior_snapshot),
            'nfp':      _check_nfp(label_text, vision_nutrition=vision_nutrition),
            'eyemark':  _check_eyemark(img, is_film, fname, required_eyemark, vision_eyemark=vision_eyemark),
            'spelling': _check_spelling(label_text, fname),
            'fda':      _check_fda(label_text, fname, vision_allergens=vision_allergens),
            'prep':     _check_prep_block(label_text, _panel),
            'ingredients': _check_ingredient_drift(_snapshot, _prior_snapshot),
            'claims':   _check_claims(_snapshot, _prior_snapshot),
        }
        # Print Specs and Wind Direction are press-proof checks — skip for art proofs
        if proof_type != 'art':
            checks['specs'] = _check_print_specs(pdf_path, brand_config, matched_spec, template=_die_template, img_path=img_path)
            if effective_wind:
                checks['wind'] = _check_wind_direction(combined_text, effective_wind)

    # Front call-out rings vs the NFP — its own check, on every file, so the
    # report always says whether it ran (run eccfd9c9 could not tell).
    # Which reader supplied each NFP value: the crop overrides the full-page
    # pass wherever it read the field, so a value the crop lacks is full-page.
    _nfp_for_front = (vision_nutrition or {}).get('nfp') or {}
    _nfp_sources = {f: ('nfp_crop' if nfp_read.get(f) is not None else 'vision_full_page')
                    for f in _RING_FIELD_LABEL if _nfp_for_front.get(f) is not None}
    checks['front_callout'] = _check_front_callout(
        _front_read, _full_front, _nfp_for_front, vision_ran=_front_read is not None,
        diag=_front_crop_diag, nfp_sources=_nfp_sources)
    for _r in checks['front_callout'].get('rings', []):
        print(f'[front-callout] {fname} ring {_r.get("position") or "?"}: "{_r.get("number")}" bound to '
              f'"{_r.get("caption")}" -> {_r.get("field") or "not compared"}; NFP {_r.get("nfp_value")}'
              f'<{_r.get("nfp_reader") or "absent"}> -> {_r.get("verdict")}')
    if not checks['front_callout'].get('rings'):
        print(f'[front-callout] {fname} {checks["front_callout"]["status"]}: '
              + ' '.join(checks['front_callout'].get('notes', [])))

    # Front-callout traceability (net carbs, Check D), superseded-NFP (Fix 7a),
    # and whole-label protein claims (Check I) attach to the front-vs-NFP check
    # card when present.
    if 'nfp' in checks and isinstance(checks['nfp'], dict):
        # NFP protein reference for the whole-label protein-claims scan — same
        # reliability order as everywhere else (isolated crop > vision panel >
        # a single regex-detected NFP value), so it never rests on a weaker
        # read than the number it's checking against.
        _nfp_protein_ref = nfp_read.get('protein_g')
        if _nfp_protein_ref is None:
            _nfp_protein_ref = (vision_nutrition or {}).get('nfp', {}).get('protein_g')
        if _nfp_protein_ref is None:
            _regex_nfp_proteins = checks['nfp'].get('nfp_data', {}).get('proteins') or []
            if len(_regex_nfp_proteins) == 1:
                _nfp_protein_ref = _regex_nfp_proteins[0]
        _dvr_issues, _dvr_rows = _check_dv_recompute(nfp_read, _dv_marks)
        checks['nfp']['dv_recompute'] = _dvr_rows
        _dvr_ne = [f'{r["nutrient"]} ({r["why"]})' for r in _dvr_rows if r.get('result') == 'not_evaluated']
        checks['nfp'].setdefault('notes', []).append(
            '%DV recompute NOT EVALUATED — the panel crop read nothing.' if not nfp_read else
            f'%DV recomputed from the declared amount on {sum(r.get("result") == "ok" for r in _dvr_rows)} '
            f'row(s)' + (f'; NOT EVALUATED: {", ".join(_dvr_ne)}' if _dvr_ne else '') + '.')
        print(f'[dv-recompute] {fname} ' + '; '.join(
            f'{r["nutrient"]} {r["amount"]}{r["unit"]} @ {r["printed"]}% -> {r.get("result")}'
            + (f' (legal {r.get("legal")})' if r.get('legal') else '') for r in _dvr_rows))
        extra = (_dvr_issues + _check_dv_populated(nfp_read, _dv_marks)
                 + _check_net_carbs(label_text, _panel.get('serving_size_g'), nfp_read)
                 + _check_superseded_nfp(_panel, matched_spec)
                 + _check_protein_claims(label_text, _nfp_protein_ref))
        if extra:
            checks['nfp'].setdefault('issues', []).extend(extra)

    # Inject spec GTIN so the UI can show detected-vs-spec comparison
    if matched_spec:
        checks['gtin']['spec_gtin'] = str(matched_spec.get('gtin', '')).strip()
        _check_gtin_vs_spec_row(checks['gtin'], matched_spec)
        _apply_unparseable_spec(checks, matched_spec)
        _apply_not_applicable_spec(checks, matched_spec)
        _apply_formula_provenance(checks.get('netwt'), _formula_prov)

    # Converter's item reference vs the SKU the artwork's own barcode resolves to.
    _item_ref_check = _check_item_reference(combined_text, barcode_gtins, gtin_rows)
    if _item_ref_check is not None:
        checks['item_reference'] = _item_ref_check

    # FALCPA vs the approved record: an allergen the approved panel of record
    # declares must appear in the artwork's own "Contains:" line.
    _allergen_declared = _approved_allergens(_approved_panel)
    if 'fda' in checks and isinstance(checks['fda'], dict):
        _allergen_issues = _check_contains_vs_approved(
            (vision_allergens or {}).get('contains_statement'), _approved_panel, label_text)
        for _ai in _allergen_issues:
            _ai['kind'] = _FALCPA_ISSUE_KIND
        checks['fda'].setdefault('issues', []).extend(_allergen_issues)
        # An allergen declared that no ingredient accounts for (run aa5b6042).
        checks['fda']['issues'].extend(_check_declared_without_source(_allergen_profile(
            _snapshot.get('ingredients_raw'), (vision_allergens or {}).get('contains_statement'))))
    else:
        _allergen_issues = None
    # Ingredient-statement spacing, from a verbatim read of the back panel —
    # the full-page transcription repairs exactly what this looks for.
    if 'spelling' in checks and isinstance(checks['spelling'], dict) and brand_mode == 'prodough':
        _verbatim = _read_ingredients_verbatim(img_path, vision_nfp_bbox) if vision_nfp_bbox else None
        _snapshot['ingredients_verbatim'] = _verbatim
        if _verbatim:
            checks['spelling']['issues'].extend(_ingredient_whitespace_issues(_verbatim))
        else:
            checks['spelling'].setdefault('notes', []).append(
                'Ingredient-statement spacing not checked — the verbatim back-panel read returned no '
                'statement' + ('' if vision_nfp_bbox else ' (panel not located)') + '.')
        print(f'[ingredients-verbatim] {fname} {_verbatim!r}')
    # A check this consequential never returns nothing without saying why.
    print(f'[allergen] {fname} record={"yes" if _approved_panel else "none"} '
          f'({_panel_fetch_reason}) declared={_allergen_declared} '
          f'artwork_contains={(vision_allergens or {}).get("contains_statement")!r} '
          f'source={(vision_allergens or {}).get("contains_source", "vision" if (vision_allergens or {}).get("contains_statement") else "text")} '
          + ('fda check absent — allergen comparison NOT RUN' if _allergen_issues is None else
             f'findings={[(i["severity"], i["message"][:60]) for i in _allergen_issues]}'))

    # A SUSPECT READ anywhere on this file means its extraction is doubted —
    # a confident CRITICAL from a different value-comparison check on the same
    # file inherits that doubt (job c2beb887). Must run before severity/counts.
    _downgrade_criticals_on_suspect_file(checks)

    all_issues = [i for c in checks.values() if isinstance(c, dict) for i in c.get('issues', [])]
    crit    = [i for i in all_issues if i.get('severity') == 'critical']
    warns   = [i for i in all_issues if i.get('severity') == 'warning']
    suspect = [i for i in all_issues if i.get('severity') == 'suspect']
    review  = [i for i in all_issues if i.get('severity') == 'review']
    infos   = [i for i in all_issues if i.get('severity') == 'info']

    # A check that could not be evaluated (NOT_RUN without a crop-sourced
    # serving read, net weight with no fill weight, prep type UNKNOWN, no
    # approved panel) is skipped, and a file with any skipped check is
    # INCOMPLETE rather than CLEAN — "not checked" must never read as
    # "checked and fine."
    checks_run, unverified_checks = _completeness(checks)
    severity = _file_severity(crit, warns, suspect, review, infos, unverified_checks)

    # Locked-die metadata: recorded on the result so the job record and the
    # ReadyDoc ingest summary both carry which die a flavor was proofed against.
    _die_meta = None
    if _die_template:
        _die_meta = {
            'template_id': _die_template.get('template_id'),
            'template_version': _die_template.get('template_version'),
            'format': _die_template.get('format'),
            'die_product_id': _die_template.get('die_product_id'),
            'die_sha256': (_die_templates.die_sha256(_die_template)
                           if DIE_TEMPLATES_AVAILABLE else None),
            'mm_constants': (_die_templates.mm_constants(_die_template)
                             if DIE_TEMPLATES_AVAILABLE else None),
        }

    return {
        'filename': fname,
        'img_path': img_path,
        'img_web': img_path,
        # Source print PDF — so a version filed to ReadyDoc can attach the actual
        # press file (kind=print_pdf), not just the rendered preview PNG.
        'pdf_path': pdf_path,
        'format': (_die_template.get('format') if _die_template else None),
        'die_template': _die_meta,
        # The approved-panel version this file was proofed against (None when
        # no approved panel exists) — recorded so a later run can detect
        # PANEL_SUPERSEDED once the panel is revised.
        'panel_version': _panel_check.get('panel_version'),
        # Why the approved-panel lookup came back empty, when it did — 'ok'
        # means it succeeded (a status of PANEL_MISSING/PANEL_UNAVAILABLE is
        # then read off checks['panel']['status'] itself). Aggregated job-wide
        # in _build_summary so a run of uniform 401s reports as one
        # configuration-failure line, not 38 "missing panel" lines.
        'panel_fetch_reason': _panel_fetch_reason,
        'ocr_preview': ('[' + _vision_diag + ']\n\n' + combined_text)[:3000] if _vision_diag else combined_text[:3000],
        'ocr_text': combined_text,
        'checks': checks,
        # Which reader each check used, and the live text (if any) behind them.
        'check_paths': _check_paths(checks, _live),
        'live_text': ({k: v for k, v in _live.items() if k != 'lt'} if _live else {'mode': 'none'}),
        'severity': severity,
        'critical_count': len(crit),
        'warning_count': len(warns),
        'suspect_count': len(suspect),
        'review_count': len(review),
        'info_count': len(infos),
        'fully_verified': not unverified_checks,
        'unverified_checks': unverified_checks,
        'checks_run': checks_run,
        'checks_skipped': unverified_checks,
        # Switched off by configuration — listed, never counted as skipped, and
        # never a reason to withhold CLEAN. Only meaningful where the print-
        # spec check (which owns both sub-checks) actually ran.
        'checks_disabled': _disabled_checks() if 'specs' in checks else [],
        # Does not apply to this SKU (master list reads "NA") — likewise listed,
        # never skipped, never a reason to withhold CLEAN.
        'checks_not_applicable': _not_applicable_checks(checks),
        # Which reader produced each panel field ('nfp_crop' / 'vision_struct' /
        # 'page_regex' / None), plus the whole-page regex candidates that were
        # deliberately NOT used — rendered on the Reader Provenance sheet.
        'panel_values': _panel_values,
        'panel_provenance': _panel_provenance,
        # Why the isolated panel-crop read returned what it did (see _read_nfp_panel).
        'nfp_crop_diag': _nfp_crop_diag,
        'front_crop_diag': _front_crop_diag,
        # Every front ring as read: number, the caption it was bound to, the NFP
        # field and value it was compared with, the verdict, and the reader.
        'front_rings': (checks.get('front_callout') or {}).get('rings', []),
        'panel_page_regex': dict(_panel.get('_page_regex') or {}),
        # Full-page vision serving reads set aside because the panel crop did
        # not confirm them — likewise deliberately NOT used.
        'panel_vision_unconfirmed': _vision_unconfirmed,
        # Vision's structured allergen read (Contains line + detected), so a
        # missed or misread declaration can be traced from the result.
        'vision_allergens': dict(vision_allergens or {}),
        'ocr_failures': ocr_failures,
        'error': None,
        'matched_spec': matched_spec,
        'snapshot': _snapshot,
        'page_rotation': page_rotation,
    }


# ── Barcode scanning ─────────────────────────────────────────────────────────

def _scan_barcodes(img_path: str) -> list:
    """Decode UPC-A / EAN-13 barcode stripes directly from the rendered PNG.
    Works on print-ready PDFs where text is outlined — reads the bar pattern,
    not OCR text.  Returns a list of 12-digit GTIN strings.
    """
    if not PYZBAR_AVAILABLE or not PIL_AVAILABLE:
        return []
    try:
        img = Image.open(img_path).convert('RGB')
        decoded = _pyzbar_decode(img)
        gtins = []
        for d in decoded:
            raw = d.data.decode('utf-8', errors='replace').strip()
            if not raw.isdigit():
                continue
            if len(raw) == 13 and raw.startswith('0'):
                raw = raw[1:]   # EAN-13 with leading zero → UPC-A 12-digit
            if len(raw) == 12:
                gtins.append(raw)
        return list(dict.fromkeys(gtins))  # deduplicate, preserve order
    except Exception:
        return []


# ── Check 1: GTIN / barcode ───────────────────────────────────────────────────

def _check_gtin(ocr_text: str, fname: str, gtin_rows: list,
                scanned_gtins: list = None) -> dict:
    issues, notes = [], []
    scanned_gtins = scanned_gtins or []

    # Primary: direct barcode-stripe decode (works on all PDFs, outlined or not)
    if scanned_gtins:
        found = scanned_gtins
        notes.append(
            f'Barcode decoded directly from artwork image: {", ".join(found)}. '
            'This reads the actual barcode stripes, not OCR text.'
        )
    else:
        # Fallback: OCR text search for human-readable digits below barcode
        raw12 = re.findall(r'\b(\d{12})\b', ocr_text)
        partial = re.findall(r'\b(\d{5,7})\s+(\d{4,7})\b', ocr_text)
        for a, b in partial:
            combined = a + b
            if len(combined) in (11, 12):
                raw12.append(combined)

        found = list({g for g in raw12 if g[:3] in ('850', '840', '860', '870', '880', '890', '012', '075', '049')})
        if not found:
            found = list(set(raw12))

        if found:
            notes.append(
                f'GTIN(s) found via OCR of human-readable digits: {", ".join(found)}. '
                'Barcode stripe scanning was unavailable or did not detect a barcode — '
                'verify this number matches the actual barcode on the artwork.'
            )
        else:
            issues.append({
                'severity': 'warning',
                'message': (
                    'No barcode detected on this artwork. The barcode scanner could not read the stripes '
                    'and no 12-digit number was found via OCR. Possible causes: barcode is very small, '
                    'heavily styled, cropped to the edge, or missing entirely. '
                    'Verify the barcode is present and correct on the actual artwork file.'
                ),
            })

    if gtin_rows and found:
        gtin_lookup = {str(r.get('gtin', '')).strip(): str(r.get('flavor', '')).strip().lower()
                       for r in gtin_rows if r.get('gtin')}
        # Search the actual PDF text content, not the filename
        pdf_text_lower = ocr_text.lower()
        # Generic words that carry no flavor/format identity
        _GENERIC = {
            'whey', 'protein', 'powder', 'stick', 'sticks', 'pouch', 'pouches',
            'bag', 'bags', 'bar', 'bars', 'single', 'prodough', 'pro', 'dough',
            'pack', 'sachet', 'sachets', 'blend', 'mix', 'sport', 'sports',
            'plant', 'based', 'vegan',
            'the', 'a', 'an', 'and', 'of', 'with', 'for', 'to',
        }
        # Common abbreviations found in filenames — expand before keyword matching
        _ABBREVS = {
            'pb':   'peanut butter',
            'choc': 'chocolate',
            'van':  'vanilla',
            'straw': 'strawberry',
            'lem':  'lemon',
            'cinn': 'cinnamon',
            'bday': 'birthday',
            'btrscotch': 'butterscotch',
        }

        for gtin in found:
            if gtin in gtin_lookup:
                expected_flavor = gtin_lookup[gtin]
                if not expected_flavor:
                    continue
                # Extract meaningful keywords from the master-list flavor name
                flavor_words = re.findall(r'[a-z0-9]+', expected_flavor)
                keywords = [w for w in flavor_words if w not in _GENERIC and len(w) > 1]
                if not keywords:
                    continue  # nothing meaningful to match against

                # Expand abbreviations in filename before matching.
                # Replace underscores/hyphens with spaces first so \b word boundaries
                # work correctly (regex treats _ as a word character).
                fname_lower = fname.lower()
                fname_expanded = re.sub(r'[_\-]+', ' ', fname_lower)
                for abbr, expansion in _ABBREVS.items():
                    fname_expanded = re.sub(r'\b' + re.escape(abbr) + r'\b', expansion, fname_expanded)

                matched = [kw for kw in keywords
                           if kw in pdf_text_lower or kw in fname_lower or kw in fname_expanded]
                required = (len(keywords) + 1) // 2  # majority threshold — ceil(N/2)
                if len(matched) < required:
                    missing = [kw for kw in keywords
                               if kw not in pdf_text_lower and kw not in fname_lower and kw not in fname_expanded]
                    # 0 of N matched → almost certainly the wrong SKU → critical
                    # Some matched → possible mismatch or OCR gap → warning
                    sev = 'critical' if len(matched) == 0 else 'warning'
                    issues.append({
                        'severity': sev,
                        'message': (
                            f'GTIN {gtin} is listed under "{expected_flavor}" in the master list, '
                            f'but only {len(matched)} of {len(keywords)} identifying keyword(s) '
                            f'("{", ".join(missing)}" missing) were found. '
                            + ('This barcode appears to be for a different SKU — verify before printing.'
                               if sev == 'critical' else 'Confirm this is the correct SKU.')
                        ),
                    })
                # Majority matched — flavor lines up, no issue raised
            else:
                issues.append({
                    'severity': 'warning',
                    'message': f'GTIN {gtin} was not found in the uploaded master list. Verify it belongs to this SKU.',
                })

    if found and not gtin_rows:
        # A decoded barcode with nothing to verify it against is a read, not a
        # check. Run 9ffb350f lost its master list to a 502 and every file
        # still "passed" GTIN; with no master list the check did not run.
        notes.append('NOT RUN — no master list rows were available, so the decoded GTIN '
                     'could not be verified against the SKU it belongs to.')
        return {'found_gtins': found, 'issues': issues, 'notes': notes, 'status': 'NOT_RUN'}
    return {'found_gtins': found, 'issues': issues, 'notes': notes}


def _check_gtin_vs_spec_row(gtin_check: dict, matched_spec: dict) -> None:
    """The artwork was matched to its master row by FILENAME (the barcode did
    not match any row's GTIN) — so the row's GTIN is the one this artwork is
    supposed to carry. A decoded barcode that differs from it is the wrong
    barcode on the right artwork: the most expensive GTIN failure there is, and
    it used to read as a mild "not found in the master list" warning. Upgrades
    that warning to a CRITICAL naming both numbers, in place."""
    spec_gtin = str((matched_spec or {}).get('gtin', '')).strip()
    found = [str(g).strip() for g in (gtin_check or {}).get('found_gtins') or []]
    if not spec_gtin or not found or spec_gtin in found:
        return
    sku = (matched_spec or {}).get('sku') or (matched_spec or {}).get('flavor') or 'this SKU'
    kept = [i for i in gtin_check.get('issues', [])
            if 'was not found in the uploaded master list' not in i.get('message', '')]
    kept.append({'severity': 'critical', 'message': (
        f'Barcode GTIN {", ".join(found)} does not match the master list GTIN {spec_gtin} for '
        f'{sku}. The artwork carries the wrong barcode — correct it before printing.')})
    gtin_check['issues'] = kept


# Master-list fields -> (check that consumes it, human label). A spec value that
# was present but unparseable is reported on the check that needed it.
_SPEC_FIELD_CONSUMER = {
    'fill_weight_g': ('netwt', 'fill weight (g)'),
    'approved_servings_per_container': ('nfp', 'approved servings per container'),
    'trim_length_mm': ('specs', 'trim length (mm)'),
    'trim_width_mm': ('specs', 'trim width (mm)'),
    'gusset_mm': ('specs', 'gusset (mm)'),
    'front_panel_mm': ('specs', 'front panel (mm)'),
}


def _apply_unparseable_spec(checks: dict, matched_spec: dict) -> None:
    """A master-list value that is present but can't be parsed (app records it
    in the row's _unparseable) must surface as "could not evaluate", never
    quietly drop out of the comparison — which reads as a pass, or as "not on
    file", which is a different problem with a different fix. The net-weight
    check becomes NOT_RUN (its fill weight is unusable). Trim fields are
    reported only while the trim check is enabled; a disabled check reads
    nothing."""
    for field, raw in ((matched_spec or {}).get('_unparseable') or {}).items():
        key, label = _SPEC_FIELD_CONSUMER.get(field, ('specs', field))
        if key == 'specs' and not CHECK_TRIM_DIMENSION:
            continue
        chk = checks.get(key)
        if not isinstance(chk, dict):
            continue
        chk.setdefault('issues', []).append({'severity': 'review', 'message': (
            f'Could not evaluate — spec value "{raw}" for {label} is not a valid number. Correct it '
            'in the master list.')})
        if key == 'netwt':
            chk['status'] = 'NOT_RUN'
            chk['notes'] = [n for n in chk.get('notes', []) if not str(n).startswith('NOT VERIFIED')]


def _norm_formula(ref, ver) -> tuple:
    """(REF, version) normalised for comparison: case and whitespace off the
    ref, a leading "v" off the version, "1.20" == "1.2"."""
    r = re.sub(r'\s+', '', str(ref or '')).upper()
    v = re.sub(r'^[vV]\s*', '', str(ver or '').strip())
    try:
        v = repr(float(v)) if v else ''
    except ValueError:
        pass
    return r, v


def _formula_provenance(matched_spec: dict, approved: dict) -> dict:
    """Does the master-list fill weight belong to the formula the artwork was
    approved against? A fill weight from a superseded formula reads like a
    real one: the beef bottles' live export still carried pre-reformulation
    fill weights, four false net-weight CRITICALs.

      match         approved record and master row name the same formula
      mismatch      the approved record names a formula; the master row names
                    a different one, or none — the fill weight cannot be used
      not_recorded  the approved record names no formula (ReadyDoc does not
                    carry the field yet) — compared as before, and said so

    Enforcement is per SKU and automatic: a SKU becomes binding as soon as its
    approved record carries a formula ref. No flag, no flag day."""
    approved = approved or {}
    a_ref = approved.get('formula_ref') or (approved.get('panel') or {}).get('formula_ref')
    a_ver = approved.get('formula_version') or (approved.get('panel') or {}).get('formula_version')
    m_ref, m_ver = (matched_spec or {}).get('formula_ref'), (matched_spec or {}).get('formula_version')
    _fmt = lambda r, v: (f'{r} v{re.sub(r"^[vV]", "", str(v))}' if v else str(r)) if r else 'no formula recorded'
    if not a_ref:
        return {'state': 'not_recorded', 'note': (
            'Fill-weight provenance not recorded — the approved panel record names no formula, so '
            f'the master-list fill weight ({_fmt(m_ref, m_ver)}) could not be confirmed to belong '
            'to the approved formula. Compared as supplied.')}
    if _norm_formula(a_ref, a_ver) == _norm_formula(m_ref, m_ver):
        return {'state': 'match', 'note': (
            f'Fill-weight provenance: master list and approved panel both name {_fmt(a_ref, a_ver)}.')}
    return {'state': 'mismatch', 'note': (
        f'Could not evaluate — reference data predates the formula: the master-list fill weight '
        f'is recorded against {_fmt(m_ref, m_ver)}, but the artwork was approved against '
        f'{_fmt(a_ref, a_ver)}. A fill weight from another formula proves nothing about this '
        'label. Update the master row\'s formula and fill weight, then re-proof.')}


def _apply_formula_provenance(netwt: dict, prov: dict) -> None:
    """Record the provenance on the net-weight check. On a mismatch the fill
    weight was withheld from the comparison; the check is NOT_RUN (blocks
    CLEAN) and says why, instead of "no fill weight supplied"."""
    if not isinstance(netwt, dict) or not prov:
        return
    netwt['formula_provenance'] = prov['state']
    if prov['state'] == 'mismatch':
        netwt['status'] = 'NOT_RUN'
        netwt['notes'] = [prov['note']] + [n for n in netwt.get('notes', [])
                                           if not str(n).startswith('NOT VERIFIED')]
    else:
        netwt.setdefault('notes', []).append(prov['note'])


_ITEM_REF_RE = re.compile(r'cust(?:omer)?\.?\s*item\s*ref(?:erence)?\.?\s*[:#]?\s*([A-Z0-9][A-Z0-9_\-]{2,})',
                          re.I)


# Characters OCR swaps for each other on the converter's technical block
# (measured on the 30 whey bottle proofs: "WHY-BTL-OC" read as "WHY-BTL-0C").
_OCR_FOLD = str.maketrans({'0': 'O', '1': 'I', '5': 'S', '8': 'B'})


def _check_item_reference(text: str, barcode_gtins: list, gtin_rows: list):
    """The converter's "Cust. Item Ref" (in the proof sheet's technical block)
    vs the SKU the artwork's OWN barcode resolves to in the master list.
    Catches the one failure class nothing else can see — right artwork, wrong
    product association: the 7 Oct whey Double Chocolate proof was internally
    perfect (whey barcode, whey panel, Contains: Milk) but filed as
    BEF-BTL-DCH, so a future beef order could pull whey artwork.

    `text` is every text source for the file: on the whey bottle proofs the
    whole sheet, technical block included, is outlined (no text layer at all),
    so the reference only exists in the OCR passes. Every reading is
    collected, and a single OCR character confusion (O/0, I/1, S/5, B/8) is
    folded before comparing — a misread must never become a CRITICAL. A real
    swap (BEF vs WHY) differs after folding and still does.

    Returns None when no item reference is found (nothing to check — not every
    converter prints one), NOT_RUN when there is one but the barcode doesn't
    resolve to a master row, else OK / a CRITICAL on mismatch."""
    refs = [m.group(1).upper() for m in _ITEM_REF_RE.finditer(text or '')]
    if not refs:
        return None
    ref = max(set(refs), key=refs.count)
    by_gtin = {str(r.get('gtin', '')).strip(): str(r.get('sku', '')).strip()
               for r in (gtin_rows or []) if r.get('gtin') and r.get('sku')}
    hits = [(g, by_gtin[str(g).strip()]) for g in (barcode_gtins or []) if str(g).strip() in by_gtin]
    if not hits:
        return {'status': 'NOT_RUN', 'issues': [], 'item_ref': ref, 'notes': [
            f'NOT RUN — the proof sheet is filed as "{ref}", but the artwork\'s barcode did not '
            'resolve to a master-list SKU to compare it against.']}
    gtin, sku = hits[0]
    want = sku.upper().translate(_OCR_FOLD)
    if any(r.translate(_OCR_FOLD) == want for r in refs):
        ref = sku.upper()
        return {'status': 'OK', 'issues': [], 'item_ref': ref, 'notes': [
            f'Item reference "{ref}" matches the SKU the artwork\'s barcode ({gtin}) resolves to.']}
    return {'status': 'CRITICAL', 'item_ref': ref, 'notes': [], 'issues': [{
        'severity': 'critical', 'message': (
            f'Item-reference mismatch — the proof sheet is filed as "{ref}" but the artwork\'s '
            f'barcode ({gtin}) is {sku}. The converter may file or reorder this artwork against '
            'the wrong product.')}]}


# ── Check 2: Front call-outs vs NFP ──────────────────────────────────────────

def _check_nfp(ocr_text: str, vision_nutrition: dict = None) -> dict:
    """The Nutrition Facts panel: present, and its calorie / protein / added
    sugar values as read (isolated crop > full-page vision > page regex). The
    front call-out rings are compared with these in their own check,
    _check_front_callout."""
    issues, notes = [], []
    tl = ocr_text.lower()

    # Use multi-signal detection — outlined-text PDFs often OCR row labels/numbers
    # even when the "Nutrition Facts" header text doesn't render. Avoid false flags
    # on sparse (all-outlined) files where nothing OCRs at all.
    sparse = _ocr_is_sparse(ocr_text)

    _nfp_row_signals = [r'\btotal\s*fat\b', r'\bsodium\b', r'\bcarbohydrate\b',
                        r'\bdietary\s*fiber\b', r'\b%\s*dv\b', r'%\s*daily\s*value',
                        r'\bserving\s*size\b', r'\bservings?\s*per\b',
                        r'\btotal\s*carb\b', r'\bsaturated\s*fat\b',
                        r'\btrans\s*fat\b', r'\bcholesterol\b', r'\bsugars?\b']

    # Claude Vision structured read (set when Tesseract couldn't parse outlined /
    # reverse-printed art). Normalize up-front so it feeds NFP-presence detection.
    _vnfp = (vision_nutrition or {}).get('nfp') or {}
    _vision_has_nfp = _vnfp.get('calories') is not None or _vnfp.get('protein_g') is not None

    has_nfp_header  = 'nutrition facts' in tl or 'supplement facts' in tl
    has_nfp_numbers = bool(re.search(r'\bcalories?\b', tl)) or bool(re.search(r'\bprotein\b', tl))
    nfp_row_hits    = sum(1 for p in _nfp_row_signals if re.search(p, tl))
    has_nfp         = has_nfp_header or has_nfp_numbers or nfp_row_hits >= 1 or _vision_has_nfp

    if not has_nfp:
        if sparse:
            notes.append(
                'Nutrition Facts panel could not be verified via OCR — text appears to be converted '
                'to outlines (standard for print-ready files). Verify the NFP is present directly on '
                'the artwork.'
            )
        else:
            issues.append({
                'severity': 'warning',
                'message': (
                    'Nutrition Facts (or Supplement Facts) panel not detected via OCR. '
                    'Verify the NFP is present and correctly formatted on the artwork.'
                ),
            })

    # NFP-format patterns: label BEFORE value ("Calories 120", "Protein 25g")
    nfp_cal_hits  = re.findall(r'calories\s+(\d+)', tl)
    nfp_calories  = sorted({int(c) for c in nfp_cal_hits  if 30 <= int(c) <= 800})
    nfp_prot_hits = re.findall(r'protein\s+(\d+)\s*g', tl)
    nfp_proteins  = sorted({int(p) for p in nfp_prot_hits if 0 < int(p) < 120})
    nfp_zero_sugar = bool(re.search(r'added\s+sugars?\s+0\s*g|added\s+sugars?\s*\n?\s*0', tl))

    _vnfp_cal = _vnfp.get('calories')
    if _vnfp_cal is not None:
        nfp_calories = [_num_or_none(_vnfp_cal)]
    if _vnfp.get('protein_g') is not None:
        nfp_proteins = [_num_or_none(_vnfp['protein_g'])]
    if _vnfp.get('added_sugar_g') is not None:
        _as_nfp = _vnfp['added_sugar_g']
        nfp_zero_sugar = (_num_or_none(_as_nfp) == 0 and not _is_below(_as_nfp))

    return {
        'has_nfp': has_nfp,
        'has_nfp_header': has_nfp_header,
        'calories': nfp_calories,
        'proteins': nfp_proteins,
        'nfp_data': {
            'calories': nfp_calories,
            'proteins': nfp_proteins,
            'zero_sugar': nfp_zero_sugar,
        },
        'issues': issues,
        'notes': notes + ([
            'NOT RUN — no calorie or protein value was read from the Nutrition Facts panel.']
            if not (nfp_calories or nfp_proteins) else []),
        # Zero findings from a panel that read nothing is not a pass.
        'status': 'NOT_RUN' if not (nfp_calories or nfp_proteins) else 'OK',
    }


# ── Check: Nutrition panel reconciles to net weight ───────────────────────────
# The highest-value check. Serving size, servings-per-container, and net weight
# can all agree with each other on the printed panel yet describe a bag that is
# not the one being filled — internally consistent, invisible to visual review.
# The only way to catch it is arithmetic against a REAL fill weight sourced from
# outside the artwork (the master-list FILL WEIGHT column).
#
#     implied_total = serving_size_g × servings_per_container
#
# compared against declared net weight (internal consistency) AND actual fill
# weight (the dangerous case). Any mismatch beyond tolerance is CRITICAL.

_NETWT_TOL = 0.05          # 5% — separates real 50-100% errors from FDA serving rounding
# ProDough dry blends run 105–130 g per cup. The four real pancake panels are
# 83, 88, 88 and 93g per 3/4 cup (111–124 g/cup); a single ~130 g/cup norm
# flagged a correct panel at the low end once extraction was fixed.
_CUP_G_MIN = 105.0
_CUP_G_MAX = 130.0


_VULGAR = {'¼': '1/4', '½': '1/2', '¾': '3/4', '⅓': '1/3', '⅔': '2/3',
           '⅛': '1/8', '⅜': '3/8', '⅝': '5/8', '⅞': '7/8', '⅕': '1/5',
           '⅖': '2/5', '⅗': '3/5', '⅘': '4/5', '⅙': '1/6', '⅚': '5/6'}


def _normalize_fractions(s: str) -> str:
    """Replace typographic vulgar-fraction glyphs (¾ ½ ⅓ …) with ASCII (3/4 …),
    inserting a space before a glyph that abuts a digit ("1½" → "1 1/2") so mixed
    numbers parse. Without this, '¾ Cup (98g)' silently lost its fraction and a
    correct 130.7 g/cup density read as a phantom error."""
    if not s:
        return s
    out = []
    for ch in s:
        if ch in _VULGAR:
            if out and out[-1].isdigit():
                out.append(' ')
            out.append(_VULGAR[ch])
        else:
            out.append(ch)
    return ''.join(out)


def _frac_to_float(s):
    """Parse '3/4', '1 1/2', '¾', '0.75' → float; None if unparseable."""
    s = _normalize_fractions((s or '').strip())
    m = re.match(r'^(\d+)\s+(\d+)\s*/\s*(\d+)$', s)      # mixed number "1 1/2"
    if m:
        return int(m.group(1)) + int(m.group(2)) / int(m.group(3))
    m = re.match(r'^(\d+)\s*/\s*(\d+)$', s)              # simple fraction "3/4"
    if m and int(m.group(2)):
        return int(m.group(1)) / int(m.group(2))
    try:
        return float(s)
    except ValueError:
        return None


def _parse_panel_from_text(text: str) -> dict:
    """Best-effort read of the serving/net-weight fields from OCR text — a
    fallback for when Claude Vision did not supply the structured panel block."""
    tl = _normalize_fractions((text or '').lower())
    out = {}

    # Serving size — anchored on the literal line, gram figure required inside
    # the parentheses that follow the measure (see _SERVING_LINE_RE). These
    # three fields are recorded for provenance only: _merge_panel never lets a
    # whole-page regex carry serving_size_g / serving_size_cups /
    # servings_per_container into a check.
    m = _SERVING_LINE_RE.search(tl)
    if m:
        out['serving_size_g'] = float(m.group(3))
        if re.fullmatch(r'cups?', m.group(2)):
            _c = _frac_to_float(re.match(r'\s*(\S+(?:\s+\d+\s*/\s*\d+)?)', m.group(1)).group(1))
            if _c:
                out['serving_size_cups'] = _c
    # Servings per container ("about 7 servings per container", either order).
    ms = next((mm for rx in _SERVINGS_PER_RE for mm in [rx.search(tl)] if mm), None)
    if ms:
        out['servings_per_container'] = float(ms.group(1))
    # Net weight — prefer an explicit gram figure, else convert oz/lb.
    mn = re.search(r'net\s*wt\.?[^\n]{0,40}?(\d{1,4}(?:\.\d+)?)\s*g\b', tl)
    if mn:
        out['net_weight_g'] = float(mn.group(1))
    else:
        moz = re.search(r'net\s*wt\.?[^\n]{0,30}?(\d{1,3}(?:\.\d+)?)\s*oz\b', tl)
        mlb = re.search(r'net\s*wt\.?[^\n]{0,30}?(\d{1,2}(?:\.\d+)?)\s*lbs?\b', tl)
        if moz:
            out['net_weight_g'] = round(float(moz.group(1)) * 28.35, 1)
        elif mlb:
            out['net_weight_g'] = round(float(mlb.group(1)) * 453.6, 1)

    # Both figures printed on the same line must agree. Declared grams win; the
    # ounce figure is the one that is usually stale (e.g. "Net Wt. 1.20 oz
    # (35g)" — 1.20 oz is 34.0g, not 35). A gap under 0.6g absorbs normal
    # rounding on a two-decimal oz declaration; anything more is worth a look.
    _moz_check = re.search(r'net\s*wt\.?[^\n]{0,30}?(\d{1,3}(?:\.\d+)?)\s*oz\b', tl)
    if _moz_check and out.get('net_weight_g') and not out.get('net_weight_from_conversion'):
        _oz_g = float(_moz_check.group(1)) * 28.3495
        if abs(_oz_g - out['net_weight_g']) > 0.6:
            out['net_weight_oz_mismatch'] = (float(_moz_check.group(1)), round(_oz_g, 1))
    # Front unit yield ("Makes 24 Cupcakes", "Makes about 21 Pancakes").
    mu = re.search(r'makes\s+(?:about\s+)?(\d{1,3})\s+[a-z]', tl)
    if mu:
        out['unit_count'] = float(mu.group(1))
    return out


def _merge_panel(text_panel: dict, vision_panel: dict) -> dict:
    """Combine OCR-parsed and vision-parsed panels.

    Vision is authoritative for layout-y fields (net weight, unit count) it reads
    off the front. But its STRUCTURED serving-size / servings-per-container fields
    proved unreliable — it returns the "Makes N" unit count, the prep yield, or a
    superseded panel's figure instead of the line that literally reads "servings
    per container". For those anchored fields the deterministic text parse of the
    same text (anchored to the literal phrase) is more trustworthy, so it wins;
    vision only fills a gap the text parse left empty."""
    PANEL_ONLY = ('serving_size_g', 'serving_size_cups', 'servings_per_container')
    out, src, page_regex = {}, {}, {}
    for k, v in (text_panel or {}).items():
        if v is None:
            continue
        if k in PANEL_ONLY:
            # A whole-page regex is not good enough to carry the fields that
            # feed net weight, prep-block classification and the approved-
            # panel comparison (run 9ffb350f: 65g / 43g scraped from the wrong
            # column). Quarantine them for the provenance sheet; never a value.
            page_regex[k] = v
            continue
        out[k] = v
        src[k] = 'page_regex'
    for k, v in (vision_panel or {}).items():
        if v is None:
            continue
        out[k] = v
        src[k] = 'vision_struct'
    # Normalize the key the check expects for declared net weight.
    if 'net_weight_g' in out and 'declared_net_weight_g' not in out:
        out['declared_net_weight_g'] = out['net_weight_g']
        src['declared_net_weight_g'] = src.get('net_weight_g')
    out['_src'] = src
    out['_page_regex'] = page_regex
    return out


def _pct_off(a, b):
    """Relative difference of a from reference b, or None if not computable."""
    if not a or not b:
        return None
    return abs(a - b) / float(b)


_OVERFILL_REVIEW_PCT = 5.0   # below this, an overfill is ordinary practice, not a finding


def _fda_round_servings(n):
    """Round a servings-per-container figure per 21 CFR 101.9(b)(8): nearest
    0.5 for 2-5 servings, nearest whole number above 5 (ProDough's range never
    reaches the nearest-10-above-100 band, so that case isn't needed here).
    "About N" is the permitted declaration of a rounded figure — a panel
    whose true serving count rounds this way is not understated, it is
    correctly labeled."""
    if n is None or n <= 0:
        return None
    if 2 <= n <= 5:
        return round(n * 2) / 2.0
    return float(round(n))


def _check_net_weight(panel: dict, fill_weight_g=None, fname: str = '',
                      serving_vision_backed: bool = True, prior_snapshot: dict = None) -> dict:
    """Reconcile the nutrition panel against net weight and real fill weight.

    panel: serving_size_g, serving_size_desc, servings_per_container,
           declared_net_weight_g, unit_count, serving_size_cups (any may be None).
    fill_weight_g: actual fill per the production formula (external truth) or None.
    prior_snapshot: the last proofed version's label snapshot for this SKU, if
           any (serving_size_g / servings_per_container) — lets a reconciliation
           failure name WHICH field moved without its partner, instead of just
           reporting that the arithmetic doesn't work.

    Returns the usual {issues, notes, ...} plus structured fields the report and
    UI card render. Status is PASS / FAIL / UNVERIFIED.
    """
    issues, notes = [], []

    ss   = panel.get('serving_size_g')
    spc  = panel.get('servings_per_container')
    dnw  = panel.get('declared_net_weight_g')

    # A net-weight line that contradicts itself — "Net Wt. 1.20 oz (35g)", where
    # 1.20 oz is actually 34.0g — is a free find: no fill weight needed, just the
    # printed line disagreeing with its own math. Usually the oz figure is stale
    # from a prior revision.
    _oz_mismatch = panel.get('net_weight_oz_mismatch')
    if _oz_mismatch:
        _oz_val, _oz_as_g = _oz_mismatch
        issues.append({'severity': 'warning', 'message': (
            f'Net weight line is self-contradicting: printed as {_oz_val:g} oz ({dnw:g}g), but '
            f'{_oz_val:g} oz is actually {_oz_as_g:g}g. One of the two printed figures is stale — '
            'verify against the current fill weight before going to press.')})
    fill = fill_weight_g
    unit_count = panel.get('unit_count')
    cups = panel.get('serving_size_cups')
    desc = (panel.get('serving_size_desc') or '').strip()

    implied = round(ss * spc) if (ss and spc) else None   # integer grams for exact compare

    def _within(a, b):
        d = _pct_off(a, b)
        return d is not None and d <= _NETWT_TOL

    def _g(v):
        # Belt-and-braces number format: a message must never crash on a None value.
        # A wrong-looking message is recoverable; a crash discards the whole file.
        return '—' if v is None else f'{v:g}'

    verified = fill is not None
    statuses = []   # sub-verdicts; overall status = the most severe

    # ── Check B — back-calculation detector (no fill weight required) ─────────
    # Net weight is a MEASUREMENT of package contents, not a calculation. A
    # correctly measured multi-serving net weight almost never equals serving ×
    # servings exactly, because both are rounded — so exact equality is the
    # signature of a value derived from the panel rather than weighed.
    # EXCEPTION: a single-serving pack (a stick/sachet, servings = 1) has net
    # weight == serving size BY DEFINITION — the whole pack is one serving — so
    # that equality is correct, not a back-calculation. Only flag when spc > 1.
    if dnw and ss and spc and spc > 1 and abs(dnw - round(ss * spc)) < 0.5:
        issues.append({'severity': 'critical', 'message': (
            f'Net weight appears DERIVED from the panel, not measured: declared {_g(dnw)}g equals '
            f'serving × servings exactly ({_g(ss)} × {_g(spc)} = {_g(round(ss * spc))}). Net weight is a '
            'measurement of contents — this exact match is the fingerprint of a back-calculated '
            '(and typically wrong) figure. Verify against actual fill weight.')})
        statuses.append('CRITICAL')

    # ── Check A — declared net weight vs ACTUAL fill (EXACT, no tolerance) ────
    # A measurement does not get a tolerance. Overstatement is materially worse.
    declared_matches_fill = None
    if verified and dnw is not None:
        diff = dnw - fill
        declared_matches_fill = abs(diff) < 0.5
        if not declared_matches_fill:
            pct = abs(diff) / fill * 100
            if diff > 0:
                issues.append({'severity': 'critical', 'message': (
                    f'Net weight OVERSTATED — declared {_g(dnw)}g but bags fill at {_g(fill)}g '
                    f'({pct:.1f}% over). Overstating net contents is materially worse than '
                    'understating — it is a short-measure / misbranding exposure. Correct the '
                    'declared net weight to the actual fill.')})
                statuses.append('CRITICAL')
            elif pct >= _OVERFILL_REVIEW_PCT:
                issues.append({'severity': 'review', 'message': (
                    f'Overfill worth confirming — declared {_g(dnw)}g but the formula fills at '
                    f'{_g(fill)}g ({pct:.1f}% more than declared). A container holding more than '
                    'it declares is the safe direction and normal fill practice, so this is not a '
                    'labeling defect. A gap this size is worth confirming is intended rather than '
                    'a stale declared weight.')})
                statuses.append('REVIEW')
            # Under the threshold: ordinary overfill. Say nothing.

    # ── Check C — panel reconciles to fill (±5%, absorbs the rounding artifact)
    _fda_rounding_handled = False
    # When Check A already reported the declared net weight as OVERSTATED and
    # the panel reconciles to that declared weight (within 5%, or within the
    # FDA servings-per-container rounding of it), the panel is consistent with
    # the label — the one error is the declared weight vs the fill, already
    # reported. A second CRITICAL for the same fact would double-count it.
    _overstated = verified and dnw is not None and dnw - fill >= 0.5
    _panel_matches_declared = bool(
        _overstated and implied is not None and ss
        and (_within(implied, dnw)
             or (spc is not None and _fda_round_servings(dnw / ss) is not None
                 and abs(_fda_round_servings(dnw / ss) - spc) < 0.01)))
    if _panel_matches_declared and not _within(implied, fill):
        notes.append(
            f'Serving × servings ({_g(ss)} × {_g(spc)} = {_g(implied)}g) is consistent with the '
            f'declared {_g(dnw)}g, so the panel itself is not the error — the overstated declared net '
            f'weight vs the {_g(fill)}g fill (reported above) is. Correcting the net weight will also '
            'require re-checking servings per container.')
    elif verified and implied is not None and not _within(implied, fill):
        # A declared servings-per-container figure is itself rounded per 21
        # CFR 101.9(b)(8) ("About N servings") -- net ÷ serving routinely does
        # not land on that rounded whole/half number even on a correctly
        # filled, correctly labeled pack (e.g. net 454g / serving 83g = 5.47
        # servings, which rounds to the declared "About 5"). That gap is
        # expected and legal, not a misread or a label error -- check it
        # before any of the misread/error branches below can fire on it.
        _exact_servings = (fill / ss) if ss else None
        _fda_rounded_servings = _fda_round_servings(_exact_servings)
        if (_fda_rounded_servings is not None and spc is not None
                and abs(_fda_rounded_servings - spc) < 0.01):
            _fda_rounding_handled = True
            notes.append(
                f'Serving × servings ({_g(ss)} × {_g(spc)} = {_g(implied)}g) does not land within '
                f'5% of fill ({_g(fill)}g), but this is expected: net ÷ serving = '
                f'{_exact_servings:.2f} servings, which rounds to the declared {_g(spc)} under 21 '
                'CFR 101.9(b)(8) servings-per-container rounding. Not a labeling defect.')
        elif declared_matches_fill:
            # The measured net weight is right; serving × servings does not
            # reconcile — the serving-size or servings read is the suspect, not
            # the label. Never assert a CRITICAL on a likely misread.
            issues.append({'severity': 'suspect', 'message': (
                f'SUSPECT READ — net weight ({_g(dnw)}g) matches the fill, but serving × servings '
                f'({_g(ss)} × {_g(spc)} = {_g(implied)}g) does not reconcile to it. The serving-size or '
                '"servings per container" value was probably misread — re-check those fields.')})
            statuses.append('SUSPECT')
        else:
            ratio = implied / fill
            clean_factor = (any(abs(ratio - f) <= 0.12 for f in (2, 3, 4))
                            or any(abs(ratio - 1.0 / f) <= 0.05 for f in (2, 3, 4)))
            _implied_pct = abs(implied - fill) / fill * 100
            if clean_factor and dnw is None:
                issues.append({'severity': 'suspect', 'message': (
                    f'SUSPECT READ — serving × servings ({implied:g}g) is ~{ratio:.2g}× the real '
                    f'fill ({fill:g}g), a clean multiple that usually means a misread of the '
                    'serving-size or servings-per-container field rather than a true label error.')})
                statuses.append('SUSPECT')
            elif ratio < 1.0 and not clean_factor and _implied_pct < 15.0:
                # Same asymmetry as Check A: serving × servings implying LESS than
                # the real fill is the safe direction (the package holds more than
                # the panel adds up to) — ordinary overfill, not a misread or a
                # labeling defect, as long as the gap is modest. A large gap (a
                # clean 2x/3x/4x factor, or the 40-60%/135-170% carryover shapes
                # below) still means a misread and is handled separately.
                if _implied_pct >= _OVERFILL_REVIEW_PCT:
                    issues.append({'severity': 'review', 'message': (
                        f'Overfill worth confirming — serving × servings ({ss:g} × {spc:g} = '
                        f'{implied:g}g) implies less than the actual fill ({fill:g}g, '
                        f'{_implied_pct:.1f}% more). A container holding more than the panel adds '
                        'up to is the safe direction and normal fill practice, so this is not a '
                        'labeling defect — worth confirming it is intended rather than a stale '
                        'servings-per-container value.')})
                    statuses.append('REVIEW')
                # Under the threshold: ordinary overfill. Say nothing.
            else:
                msg = (f'Panel does not reconcile to fill — serving × servings '
                       f'({ss:g} × {spc:g} = {implied:g}g) vs actual fill {fill:g}g.')
                # Name the actual cause when it's visible: the serving size
                # moved from the last proofed version of this SKU but the
                # servings-per-container didn't follow it (or vice versa) —
                # "does not reconcile" is the symptom; this is the diagnosis.
                _prior_ss = (prior_snapshot or {}).get('serving_size_g')
                _prior_spc = (prior_snapshot or {}).get('servings_per_container')
                if (_prior_ss is not None and _prior_spc is not None
                        and ss is not None and spc is not None
                        and abs(_prior_ss - ss) > 0.01 and abs(_prior_spc - spc) <= 0.01):
                    msg += (f' Serving size changed {_prior_ss:g}g → {ss:g}g since the last proof, '
                            f'but servings per container is unchanged at {spc:g}. One of the two '
                            'did not follow the other.')
                elif (_prior_ss is not None and _prior_spc is not None
                      and ss is not None and spc is not None
                      and abs(_prior_spc - spc) > 0.01 and abs(_prior_ss - ss) <= 0.01):
                    msg += (f' Servings per container changed {_prior_spc:g} → {spc:g} since the '
                            f'last proof, but serving size is unchanged at {ss:g}g. One of the two '
                            'did not follow the other.')
                elif 0.40 <= ratio <= 0.60:
                    msg += (f' Serving weight looks understated ~{round(fill / implied, 1):g}× — '
                            'EVERY per-serving value on the panel is understated by that factor.')
                elif 1.35 <= ratio <= 1.70:
                    msg += (f' Implied is ~{ratio:.2g}× fill — servings-per-container likely '
                            f'carried over from a prior revision (should be ~{round(fill / ss, 1):g}).')
                issues.append({'severity': 'critical', 'message': msg})
                statuses.append('CRITICAL')

    # ── Cross-check (Fix C) — for a unit-declared serving ("4 Cupcakes"), the
    # units per serving × servings-per-container should equal the front "Makes N"
    # yield. A disagreement means one of those reads is wrong, so a clean-multiple
    # reconciliation must not stand as PASS — downgrade to SUSPECT.
    _ups = None
    _um = re.match(r'\s*(\d+)\s+[a-z]', desc.lower())
    if _um:
        _ups = int(_um.group(1))
    if _ups and spc and unit_count and abs(_ups * spc - unit_count) > 0.5:
        issues.append({'severity': 'suspect', 'message': (
            f'SUSPECT READ — {_ups} per serving × {spc:g} servings = {_ups * spc:g}, but the '
            f'front declares "Makes {unit_count:g}". One of the serving-size, servings-per-'
            'container, or unit-count reads is wrong — do not treat the reconciliation as clean.')})
        statuses.append('SUSPECT')

    # ── Unverified — no fill weight, so Checks A & C cannot run ───────────────
    if not verified:
        statuses.append('UNVERIFIED')
        if implied is not None and dnw is not None:
            notes.append(
                f'NOT VERIFIED — no fill weight supplied for this SKU. The panel is self-'
                f'consistent (implied {implied:g}g vs declared {dnw:g}g), which is exactly the '
                'condition this check cannot evaluate without a real fill weight. Add FILL '
                'WEIGHT (g) to the master list.')
        else:
            _missing = [n for n, v in (('serving size (g)', ss),
                                       ('servings per container', spc),
                                       ('fill weight', fill)) if not v]
            notes.append('NOT VERIFIED — could not obtain ' + ', '.join(_missing)
                         + '. Verify net weight against actual fill manually.')

    # Overall status = most severe sub-verdict. PASS is only earned when the panel
    # reconciliation actually ran (implied computable). An empty statuses list with
    # nothing computed means "no check could run" — UNVERIFIED, never PASS. "Nothing
    # evaluated" must never read as "evaluated and fine."
    _reconciles_note = None  # set below if a confident PASS reconciliation note is written
    _rank = {'CRITICAL': 4, 'SUSPECT': 3, 'UNVERIFIED': 2, 'NOT_RUN': 2, 'REVIEW': 1.5, 'PASS': 1}
    if statuses:
        status = max(statuses, key=lambda s: _rank.get(s, 0))
    elif implied is not None and verified and not serving_vision_backed:
        # It reconciles, but the serving/servings came from Tesseract only (vision
        # couldn't read the panel). A fill-weight verdict must not rest on an
        # OCR-only serving read — that is the arithmetic-twin false-PASS hole
        # (32×12 and 63×6 both reconcile). Do not award PASS.
        status = 'SUSPECT'
        issues.append({'severity': 'suspect', 'message': (
            f'SUSPECT READ — the panel reconciles ({ss:g}g × {spc:g} = {implied:g}g ≈ fill '
            f'{fill:g}g) but the serving size / servings-per-container were read by OCR only; '
            'Claude Vision could not read this panel, so the values are not verified. Two wrong '
            'figures can reconcile to the fill by coincidence — re-check the serving line.')})
    elif implied is not None:
        status = 'PASS'
        # When the FDA-rounding exception above already explained the gap,
        # the generic "(within 5%)" note would be false — it explicitly
        # isn't within 5%, it's within the legal rounding of "About N
        # servings." That note was already written where it belongs.
        if verified and not _fda_rounding_handled:
            _reconciles_note = (
                f'Reconciles: net {dnw:g}g = fill {fill:g}g; {ss:g}g × {spc:g} = {implied:g}g '
                f'(within 5% of fill).' if dnw is not None else
                f'Reconciles: {ss:g}g × {spc:g} = {implied:g}g ≈ fill {fill:g}g (within 5%).')
            notes.append(_reconciles_note)
    else:
        # Could not compute serving × servings: the serving size and/or servings
        # per container never arrived from an isolated panel crop (a whole-page
        # regex is not allowed to supply them). The reconciliation did not run —
        # say NOT RUN, naming the missing field, never a verdict either way.
        status = 'NOT_RUN'
        _missing = ', '.join(n for n, v in (('serving size', ss),
                                            ('servings per container', spc)) if not v)
        _tail = (f' Declared net weight ({dnw:g}g) matches fill, but that alone is not a '
                 'reconciliation.' if (verified and dnw is not None and abs(dnw - fill) < 0.5) else '')
        notes.append(
            f'NOT RUN — no crop-sourced {_missing} read for this panel, so the '
            f'panel-versus-net-weight reconciliation was not computed.{_tail} Re-check the '
            'panel read (see Reader Provenance).')

    # ── Sub-check: grams of dry mix per declared unit ────────────────────────
    # Anchor on actual fill only — never derive g/unit from a front claim and use
    # it to validate that same claim (circular; the count is itself unverified).
    g_per_unit = None
    if unit_count and fill:
        g_per_unit = round(fill / unit_count, 1)
        notes.append(
            f'{fill:g}g fill ÷ {unit_count:g} declared units = {g_per_unit:g}g dry mix per unit.')

    # ── Sub-check: cup → gram density (~130 g/cup) ───────────────────────────
    implied_density = None
    if ss and cups:
        implied_density = round(ss / cups, 1)
        if not (_CUP_G_MIN <= implied_density <= _CUP_G_MAX):
            # A density that is a clean ~1.5×/2× off the band almost always means
            # the cup FRACTION was misread (e.g. 3/4 read as 1/2), not that the
            # label is wrong. Report SUSPECT READ, not a WARNING asserting an error.
            # Measure the multiple against the nearer band edge.
            _edge = _CUP_G_MAX if implied_density > _CUP_G_MAX else _CUP_G_MIN
            _dr = implied_density / _edge
            if any(abs(_dr - f) <= 0.15 for f in (0.5, 0.667, 1.5, 2.0)):
                issues.append({'severity': 'suspect', 'message': (
                    f'SUSPECT READ — serving {desc or f"{cups:g} cup(s)"} = {ss:g}g implies '
                    f'{implied_density:g} g/cup vs the {_CUP_G_MIN:g}–{_CUP_G_MAX:g} g/cup ProDough '
                    f'band (~{_dr:.2g}× off). A clean multiple like this usually means the cup '
                    'fraction was misread (e.g. 3/4 read as 1/2). Re-check the serving-size cup '
                    'value before treating it as a label error.')})
                statuses.append('SUSPECT')
            else:
                issues.append({'severity': 'warning', 'message': (
                    f'Serving declared as {desc or f"{cups:g} cup(s)"} = {ss:g}g implies '
                    f'{implied_density:g}g per cup, but ProDough dry blends run '
                    f'{_CUP_G_MIN:g}–{_CUP_G_MAX:g}g/cup. The grams can be right while the printed '
                    'cup figure is wrong — and the cup figure is what goes into the back-panel '
                    'prep instructions.')})
            # Re-evaluate overall status if the density check raised the severity.
            _rank2 = {'CRITICAL': 4, 'SUSPECT': 3, 'UNVERIFIED': 2, 'NOT_RUN': 2, 'PASS': 1}
            status = max([status] + statuses, key=lambda s: _rank2.get(s, 0))
            # A SUSPECT serving-size read means the "Reconciles" note already
            # written above (when status still looked like a confident PASS)
            # computed a reconciliation from an input now known to be doubtful.
            # The arithmetic is right and the input may be invented — a reader
            # skimming the sheet must never see "Reconciles" next to a row
            # that is not evaluated. Replace it, naming the suspect input.
            if status != 'PASS' and _reconciles_note is not None and _reconciles_note in notes:
                notes.remove(_reconciles_note)
                notes.append(
                    f'NOT EVALUATED — the serving size read ({ss:g}g) is flagged as suspect, so '
                    'the panel-versus-net-weight reconciliation was not computed. Re-check the '
                    'serving size.')

    return {
        'status': status,
        'serving_size_g': ss,
        'serving_size_desc': desc,
        'servings_per_container': spc,
        'declared_net_weight_g': dnw,
        'actual_fill_weight_g': fill,
        'implied_total_g': implied,
        'unit_count': unit_count,
        'g_per_unit': g_per_unit,
        'serving_size_cups': cups,
        'implied_density': implied_density,
        'issues': issues,
        'notes': notes,
    }


# ── Check: Prep block — per-serving or batch ──────────────────────────────────
# Before anyone reports that a prep block needs revision after a serving-size
# change, classify it. Per-serving quantities scale with the NFP serving size (a
# serving-size change DOES require prep-copy edits). Batch quantities are fixed by
# a yield and are independent of the serving declaration (a serving-size-only
# change does NOT touch them). Getting this wrong sends the designer work that
# isn't needed, or misses work that is.
#   Heuristic: a "Makes N ..." yield, or a mix quantity that does not match the
#   serving size, means batch; otherwise per-serving.

# Header patterns, ordered so the block starts at the section that carries the
# recipe/yield. "What you('ll) need" is the actual header on every ProDough back
# panel and MUST be here — the yield statement ("Makes 12 cupcakes") sits under it,
# above "Instructions". We take the EARLIEST header match, not the first pattern
# that hits, so we don't start the capture at "Instructions" and miss the yield.
_PREP_HEADERS = (r'what\s+you(?:\'ll)?\s+need|directions?|to\s+prepare|preparation|'
                 r'mixing\s+instructions?|how\s+to\s+(?:make|prepare|use)|'
                 r'ingredients\s+you\s+need|instructions?|recipe')


def _check_prep_block(text: str, panel: dict = None) -> dict:
    """Classify the prep block (batch / per-serving / single-serve). Advisory:
    it tells a person whether a serving-size change needs prep-copy edits, so
    a block it reads but cannot classify completes as UNCLASSIFIED (a note)
    rather than blocking CLEAN. Only a genuine NOT RUN still does."""
    issues, notes = [], []
    panel = panel or {}
    tl = _normalize_fractions((text or '').lower())

    # Locate the prep block at the EARLIEST header match (so the yield line, which
    # sits under "What You Need" above "Instructions", is inside the captured text).
    block = ''
    starts = [m.start() for m in re.finditer(r'(?:' + _PREP_HEADERS + r')\b', tl)]
    if starts:
        block = tl[min(starts): min(starts) + 500]
    else:
        m2 = re.search(r'((?:\bmix\b|combine|whisk|blend|stir|add\s+\d).{0,400})', tl, re.DOTALL)
        block = m2.group(1) if m2 else ''
    if not block.strip():
        notes.append('No prep / directions block detected to classify.')
        return {'classification': 'UNKNOWN', 'yield': None, 'issues': issues, 'notes': notes}

    # Signal 1 — an explicit yield statement ("Makes 12 cupcakes", "Makes 24 Crepes").
    yield_m = re.search(r'\bmakes\s+(?:about\s+)?(\d+)\s+([a-z]+)', block)

    # Signal 2 — mix quantity that does not correspond to a single serving. Allow
    # one or two words between "cup(s)" and "mix" — real copy reads "1 1/2 cups
    # cupcake mix" / "1 cup crepe mix", not "1 cup mix".
    mix_cups = None
    mm = re.search(r'(\d+\s+\d+\s*/\s*\d+|\d+\s*/\s*\d+|\d+(?:\.\d+)?)\s*cups?\s+'
                   r'(?:of\s+)?(?:[a-z]+\s+){0,2}(?:mix|powder|blend)\b', block)
    if mm:
        mix_cups = _frac_to_float(mm.group(1))
    serving_cups = panel.get('serving_size_cups')
    quantity_mismatch = (
        mix_cups is not None and serving_cups
        and abs(mix_cups - serving_cups) / serving_cups > 0.25
    )

    # Signal 3 — a serving declared in UNITS ("2 Crepes", "4 Cupcakes") has no cup
    # measure, yet the prep block is measured in cups. The two are incommensurable,
    # which is itself the tell that the prep is a batch recipe, not per-serving.
    unit_declared = bool(re.search(r'\b\d+\s+(?:crepes?|cupcakes?|cookies?|muffins?|pancakes?|bars?)\b',
                                   (panel.get('serving_size_desc') or '').lower()))
    # A unit-declared serving whose prep is measured in cups is a batch recipe —
    # the units are incommensurable. Fire this even when the exact mix quantity
    # didn't OCR (just the word "cup" in the block is enough), so two identical
    # crepe layouts classify the same way instead of one landing on UNKNOWN.
    prep_uses_cups = bool(re.search(r'\bcups?\b', block))
    unit_vs_cup_batch = unit_declared and prep_uses_cups and not serving_cups

    # A single-serve container has no batch/per-serving distinction — the whole
    # container is one serving, so its directions carry no mix quantity and no
    # yield. That is a complete answer, not a failed read.
    _spc = panel.get('servings_per_container')
    try:
        _single_serve = _spc is not None and float(_spc) == 1
    except (TypeError, ValueError):
        _single_serve = False

    prep_status = None
    if yield_m or quantity_mismatch or unit_vs_cup_batch:
        classification = 'batch'
        if yield_m:
            why = f'it states a fixed yield ("{yield_m.group(0)}")'
        elif quantity_mismatch:
            why = (f'its mix quantity ({mix_cups:g} cup) makes several servings, not one '
                   f'({serving_cups:g} cup)')
        else:
            _mc = f' ({mix_cups:g} cup)' if mix_cups is not None else ''
            why = (f'the serving is declared in units ("{panel.get("serving_size_desc")}") while '
                   f'the prep is measured in cups{_mc} — a batch recipe')
        notes.append(
            f'Prep block is a BATCH recipe — {why}. Batch quantities are independent of the '
            'serving declaration, so a serving-size-only change does NOT require prep-copy edits.')
    elif (re.search(r'\b(?:1|one)\s+(?:scoop|stick|packet|sachet)\b', block)
          or (mix_cups is not None and serving_cups)):
        # A single-dose prep ("mix 1 scoop into water") or a cup measure that
        # matches one serving → per-serving; it scales with the serving size.
        classification = 'per-serving'
        notes.append(
            'Prep block is PER-SERVING — quantities scale with the NFP serving size, so a '
            'serving-size change DOES require updating these quantities (and the back-panel '
            'prep copy).')
    elif _single_serve and mix_cups is None and not yield_m:
        # The container IS the serving — a single-serve bottle's directions
        # (e.g. "Add water or milk to dotted line") carry no mix quantity and
        # no yield because there is nothing to measure. Neither BATCH nor
        # PER-SERVING describes that; UNKNOWN would misreport a complete,
        # correct answer as a failed read.
        classification = 'single-serve'
        notes.append(
            'Prep block is SINGLE-SERVE — the container is one serving, so the directions '
            'carry no mix quantity and no yield statement. Nothing in this block scales with '
            'a serving-size change.')
    else:
        classification = 'UNKNOWN'
        if not (serving_cups or _spc or panel.get('serving_size_desc')):
            # The classification needed the panel's serving declaration and none
            # arrived from a panel crop — the check did not run. Not UNKNOWN
            # (which says "read it, couldn't classify"), NOT RUN.
            prep_status = 'NOT_RUN'
            notes.append(
                'NOT RUN — no crop-sourced serving size / servings per container read for this '
                'panel, so the prep block could not be classified against the serving '
                'declaration. Re-check the panel read (see Reader Provenance).')
        else:
            # Read, but neither signal is there. Never default to a value that looks
            # like a verdict — and never let this advisory read block CLEAN either:
            # the check ran and its honest result is "unclassified", reported as a
            # note for a person. (A genuine NOT RUN, above, still blocks CLEAN.)
            prep_status = 'UNCLASSIFIED'
            notes.append(
                'Prep block UNCLASSIFIED — could not read a yield statement or a comparable mix '
                'quantity. Classify manually before assuming a serving-size change does or does '
                'not require prep-copy edits.')

    # Structural check on the numbered instruction list (repeated/out-of-sequence
    # steps, duplicated lines) — layout damage, independent of the classification.
    issues.extend(_check_instruction_steps(text))

    return {
        'classification': classification,
        'status': ('OK' if classification != 'UNKNOWN'
                   else prep_status if prep_status else 'UNKNOWN'),
        'yield': (yield_m.group(0) if yield_m else None),
        'mix_cups': mix_cups,
        'serving_cups': serving_cups,
        'issues': issues,
        'notes': notes,
    }


# ── Label content snapshot (for revision comparison) ──────────────────────────
# Checks 7 & 8 compare a panel against its prior proofed version. That comparison
# needs the label CONTENT preserved, not just the check verdicts — so each proof
# stores this compact snapshot, which is filed to history and read back next time.

_COMPARATIVE_PATTERNS = [
    r'\b(?:\d+\s*(?:g|grams?|%)?\s*)?(?:more|less|fewer|extra|higher|lower|reduced|added|increased|most)\s+'
    r'(?:protein|calcium|fiber|fibre|iron|calories|vitamin)\b',
    r'\b(?:protein|fiber|calcium)\s+(?:packed|boost(?:ed)?)\b',
]


# Which reader produced a stored ingredient statement. Bump the version
# whenever _ingredient_statements changes what it captures: a baseline taken by
# an older reader is a statement about that reader, not about the artwork, and
# diffing against it reports reader improvements as label changes (run
# 142db86d: Double Chocolate's baseline had swept in the brand paragraph).
INGREDIENT_READER_VERSION = 2


def _ingredient_statement(text: str) -> str:
    """The raw text of the (first) ingredient declaration, if present."""
    found = _ingredient_statements(text)
    return found[0] if found else ''


def _split_ingredients(statement: str) -> list:
    """Split an ingredient statement on top-level commas (respecting parentheses,
    so "Enzyme Blend (Protease, Lipase)" stays one item)."""
    out, buf, depth = [], '', 0
    for ch in statement:
        if ch in '([':
            depth += 1
        elif ch in ')]':
            depth = max(0, depth - 1)
        if ch == ',' and depth == 0:
            if buf.strip():
                out.append(buf.strip())
            buf = ''
        else:
            buf += ch
    if buf.strip():
        out.append(buf.strip())
    return out


def _norm_ing(s: str) -> str:
    """Normalize an ingredient name for comparison: lowercase, drop parenthetical
    detail, collapse whitespace, strip a leading "less than 2% of" preamble."""
    s = re.sub(r'\([^)]*\)', '', s or '').lower()
    s = re.sub(r'contains?\s+less\s+than\s+\d+\s*(?:%|percent\b)?\s*(?:of)?\s*:?', '', s)
    return re.sub(r'[^a-z0-9 ]', ' ', s).strip()


def _build_label_snapshot(text: str, panel: dict, vision_nutrition: dict,
                          reader_source: str = None) -> dict:
    """Compact record of the label content used for revision comparison.
    `reader_source` ('vision' / 'ocr') is stored with the reader version as the
    baseline's provenance."""
    tl = (text or '').lower()
    stmt = _ingredient_statement(text)
    sf = []
    for p in _SF_CLAIM_PATTERNS:
        for m in re.finditer(p, tl):
            sf.append(m.group(0).strip())
    # Comparative claims are marketing copy, not ingredient names. Scan the label
    # text with the ingredient statement REMOVED, so a standard ingredient like
    # "Reduced Iron" (a form of elemental iron) is never read as "reduced ... iron"
    # comparative language. Also drop known ingredient forms outright.
    _non_ing = tl.replace(stmt.lower(), ' ') if stmt else tl
    _ING_FORMS = ('reduced iron', 'reduced lactose')
    comp = []
    for p in _COMPARATIVE_PATTERNS:
        for m in re.finditer(p, _non_ing):
            phrase = m.group(0).strip()
            if any(f in phrase for f in _ING_FORMS):
                continue
            comp.append(phrase)
    vn = vision_nutrition or {}
    _ings, _minor_from = [], None
    for x in _split_ingredients(stmt):
        if _norm_ing(x):
            if _minor_from is None and re.search(r'less\s+than\s+\d+\s*(?:%|percent\b)', x, re.I):
                _minor_from = len(_ings)
            _ings.append(_norm_ing(x))
    return {
        'ingredients_raw': stmt,
        'ingredients_reader': {'version': INGREDIENT_READER_VERSION, 'source': reader_source},
        'ingredients': _ings,
        # Index in `ingredients` where the "contains less than 2% of:" group
        # starts (None without one). Crossing that line is a formula change.
        'ingredients_minor_from': _minor_from,
        'has_less_than_2pct': bool(re.search(r'less\s+than\s+\d+\s*(?:%|percent\b)', stmt.lower())),
        'front_callout': vn.get('front_callout', {}) or {},
        'nfp': vn.get('nfp', {}) or {},
        'nfp_extra_columns': _detect_extra_nfp_columns(tl),
        'serving_size_g': (panel or {}).get('serving_size_g'),
        'servings_per_container': (panel or {}).get('servings_per_container'),
        'structure_function_claims': sorted(set(sf)),
        'comparative_claims': sorted(set(comp)),
        'dshea_disclaimer': bool(re.search(
            r'these\s+statements\s+have\s+not\s+been\s+evaluated\s+by\s+the\s+(?:food\s+and\s+drug|fda)',
            tl)),
    }


def _check_net_carbs(text: str, serving_g=None, nfp_vals: dict = None) -> list:
    """Check D (derived value) — recompute Total Net Carbs from the CURRENT NFP
    (total carbohydrate − dietary fiber − sugar alcohols) and compare to the front
    'Net Carbs' claim. A derived callout must trace to the panel it ships with, not
    to the previous artwork. Degrades to a REVIEW note if a component can't be read.

    A derived CRITICAL inherits the confidence of its least reliable input — so if
    a component read looks wrong (sugar alcohols 0 while erythritol leads the
    ingredients, or total carbohydrate implausible against the serving weight), it
    is downgraded to SUSPECT READ rather than asserting a label error."""
    issues = []
    tl = (text or '').lower()
    fm = re.search(r'(\d+(?:\.\d+)?)\s*g?\s*(?:total\s+)?net\s+carbs?', tl) \
        or re.search(r'net\s+carbs?\s*[:\-]?\s*(\d+(?:\.\d+)?)', tl)
    if not fm:
        return issues  # no net-carb callout on this SKU
    front_nc = float(fm.group(1))

    def _grab(*pats):
        for p in pats:
            m = re.search(p, tl)
            if m:
                return float(m.group(1))
        return None
    # Use ONLY the isolated NFP-crop read's structured components for a CRITICAL —
    # regex over the full-page text is exactly the unreliable read the crop replaced,
    # and a derived CRITICAL can carry no more confidence than its inputs. Track
    # where each component came from so a text-fallback recompute can never assert
    # a label error.
    nfp_vals = nfp_vals or {}
    tc_from_crop = nfp_vals.get('total_carbohydrate_g') is not None
    total_carb = nfp_vals.get('total_carbohydrate_g')
    if total_carb is None:
        total_carb = _grab(r'total\s+carb\w*\s*(\d+(?:\.\d+)?)\s*g')
    fiber = nfp_vals.get('dietary_fiber_g')
    if fiber is None:
        fiber = _grab(r'(?:dietary\s+)?fib(?:er|re)\s*(\d+(?:\.\d+)?)\s*g') or 0.0
    sa_from_crop = nfp_vals.get('sugar_alcohol_g') is not None
    sugar_alc = nfp_vals.get('sugar_alcohol_g')
    if sugar_alc is None:
        sugar_alc = _grab(r'sugar\s+alcohols?\s*(\d+(?:\.\d+)?)\s*g',
                          r'erythritol\s*(\d+(?:\.\d+)?)\s*g') or 0.0
    has_sa_ingredient = bool(re.search(r'erythritol|sugar\s+alcohol|maltitol|xylitol|sorbitol', tl))

    if total_carb is None:
        issues.append({'severity': 'review', 'message': (
            f'Front "Net Carbs" claim ({front_nc:g}g) could not be verified — the NFP total '
            'carbohydrate did not read. Recompute net carbs (total carb − fiber − sugar alcohols) '
            'from THIS panel and confirm the front figure.')})
        return issues
    recomputed = round(total_carb - fiber - sugar_alc, 1)
    if abs(recomputed - front_nc) <= 0.5:
        return issues  # reconciles — nothing to report

    # Mismatch — but a CRITICAL is only warranted when the inputs are the reliable
    # crop read AND individually plausible. Otherwise it is a SUSPECT READ.
    _suspect = []
    if not tc_from_crop:
        _suspect.append('the total carbohydrate came from the full-page read, not the isolated '
                        'panel crop')
    if sugar_alc == 0 and has_sa_ingredient:
        _suspect.append('sugar alcohols read as 0 while the ingredients list a sugar alcohol '
                        '(e.g. erythritol)')
    # Plausibility (robust to a mirrored, unreadable ingredient list): if the front
    # net carbs sit below total carbohydrate minus fiber, sugar alcohols MUST be
    # present to reach that figure — reading them as ~0 is a missed line, not a
    # label error. This is the common failure: the sugar-alcohol row didn't crop.
    if sugar_alc <= 0.5 and front_nc < (total_carb - fiber) - 0.5:
        _suspect.append('sugar alcohols read as 0, but the front value is below total '
                        'carbohydrate minus fiber — a sugar-alcohol line was almost certainly '
                        'missed')
    if serving_g and total_carb > serving_g:
        _suspect.append(f'total carbohydrate ({total_carb:g}g) exceeds the serving weight '
                        f'({serving_g:g}g)')
    if _suspect:
        issues.append({'severity': 'suspect', 'message': (
            f'SUSPECT READ — front "Net Carbs" ({front_nc:g}g) does not match a recompute of '
            f'{recomputed:g}g, but the recompute is unreliable: {"; ".join(_suspect)}. '
            'Re-read the total carbohydrate, dietary fiber, and sugar alcohol lines from the '
            'panel before treating the front claim as wrong.')})
        return issues

    issues.append({'severity': 'critical', 'message': (
        f'Net Carbs mismatch: front shows {front_nc:g}g but the current NFP recomputes to '
        f'{recomputed:g}g (total carb {total_carb:g} − fiber {fiber:g} − sugar alcohol '
        f'{sugar_alc:g}). Recompute the derived front claim from this panel — it appears to '
        'quote a prior revision.')})
    return issues


# A protein value's nearby text describing reconstitution ("replace water
# with...", "add an egg", "with milk", "as prepared") states a PREPARED food's
# protein content, not the food in the package — FDA nutrition labeling is for
# the food as packaged, and a protein-options strip ("20G Just Add Water /
# 24G Replace water with milk / 30G Replace water with milk & add an egg") is
# not a labeling error, it's a serving-suggestion menu. Only the unqualified
# (or explicitly as-packaged: "just add water", "per serving", "as packaged")
# figure is a real declaration of the food in the box.
_AS_PREPARED_RE = re.compile(
    r'replace\s+water\s+with|add\s+an?\s+egg|with\s+milk|as\s+prepared', re.I)
_PROTEIN_ANCHOR_RE = re.compile(r'\bprotein\b', re.I)
# A value whose own caption names another nutrient is that nutrient's value,
# never a protein claim, however close it sits to a "protein" mention.
_OTHER_NUTRIENT_RE = re.compile(
    r'\b(?:added\s+sugars?|sugars?|calories?|cal\b|carb(?:ohydrate)?s?|net\s+carbs?|fat|fiber|'
    r'fibre|sodium|cholesterol|grass[\s-]*fed|whey|collagen|creatine|caffeine)', re.I)
_PROTEIN_VALUE_RE = re.compile(r'(\d{1,3})\s*[Gg]\b\s*([^/\n]{0,80})')


def _extract_protein_value_chain(text: str) -> list:
    """Parse a slash- or newline-chained "<N>G <description>" list starting at
    the front of `text` — e.g. "20G Just Add Water / 24G Replace water with
    milk / 30G Replace water with milk & add an egg" (slash-separated), or:
        19G  as packaged
        23G  Replace water with milk
        29G  Replace water with milk & add an egg
    (newline-separated — job c2beb887's actual layout; the slash-only
    separator used to stop the chain after the first line, so only the first
    value was ever checked). Stops at the first segment that doesn't fit the
    shape, so it can never run on into unrelated later text — no length cap
    needed, the shape itself bounds it. Returns [(value, description), ...]."""
    out = []
    pos = 0
    while True:
        m = _PROTEIN_VALUE_RE.match(text, pos)
        if not m:
            break
        out.append((int(m.group(1)), m.group(2).strip(' /')))
        pos = m.end()
        sep = re.match(r'\s*(?:/|\n)\s*', text[pos:pos + 12])
        if not sep:
            break
        pos += sep.end()
    return out


def _detect_protein_strip(text: str):
    """Find a 'protein options' strip — a chain of two or more "<N>G
    <description>" values where at least one carries an as-prepared qualifier
    (the reconstituted-serving menu) and at least one does not (the
    as-packaged figure). Returns {'as_packaged': <value>, 'as_prepared':
    [<values>]} or None if no such strip is present. Shares the exact anchor
    and chain logic _check_protein_claims uses, so 'is there a strip here'
    and 'what does the strip say' can never disagree."""
    tl = text or ''
    for anchor in _PROTEIN_ANCHOR_RE.finditer(tl):
        head = tl[anchor.end(): anchor.end() + 40]
        first = _PROTEIN_VALUE_RE.search(head)
        if not first or first.start() > 25:
            continue
        chain_start = anchor.end() + first.start()
        chain = _extract_protein_value_chain(tl[chain_start:])
        if len(chain) < 2:
            continue
        prepared = [v for v, d in chain if _AS_PREPARED_RE.search(d)]
        unqualified = [v for v, d in chain if not _AS_PREPARED_RE.search(d)]
        if prepared and unqualified:
            return {'as_packaged': unqualified[0], 'as_prepared': prepared}
    return None


def _correct_protein_from_strip(nfp_protein_g, label_text: str):
    """Job c2beb887: the panel read NFP protein as 29g — the strip's "replace
    water with milk & add an egg" (as-prepared) figure — when the panel's own
    Protein line, and the strip's own as-packaged figure, both actually read
    19g. The protein-options strip sits close to the Nutrition Facts panel on
    the back, and its values can be picked up as panel values.

    If a read NFP protein value exactly matches one of a detected strip's
    AS-PREPARED values rather than its as-packaged figure, the read almost
    certainly grabbed the strip instead of the panel. Returns (corrected
    value, note) — note is None when nothing looks wrong, so the caller only
    logs when it actually changed something."""
    if nfp_protein_g is None:
        return nfp_protein_g, None
    strip = _detect_protein_strip(label_text)
    if not strip:
        return nfp_protein_g, None
    if nfp_protein_g in strip['as_prepared'] and nfp_protein_g != strip['as_packaged']:
        note = (f'NFP protein read as {nfp_protein_g:g}g matches the as-prepared protein-options '
                f'strip, not the panel itself — corrected to the as-packaged figure '
                f'{strip["as_packaged"]:g}g.')
        return strip['as_packaged'], note
    return nfp_protein_g, None


def _check_protein_claims(text: str, nfp_protein_g) -> list:
    """Check I — scan the WHOLE label (not just the front callout badge, which
    _check_nfp already verifies against the NFP and is left untouched here)
    for every stated protein value. A back-panel "protein options" strip
    listing reconstituted values is common on single-serve bottles and is not
    itself a defect; only an unqualified (or as-packaged) value that
    disagrees with the NFP is — and FDA labeling holds it to exact agreement,
    the same standard the front badge is already held to."""
    issues = []
    if nfp_protein_g is None:
        return issues
    tl = text or ''
    seen = set()
    for anchor in _PROTEIN_ANCHOR_RE.finditer(tl):
        # The value list must start close after the anchor (room for a short
        # header word like "OPTIONS" or a colon) — not an unrelated later
        # number that merely happens to follow a "protein" mention somewhere
        # earlier in the ingredients or elsewhere on the label.
        head = tl[anchor.end(): anchor.end() + 40]
        first = _PROTEIN_VALUE_RE.search(head)
        if not first or first.start() > 25:
            continue
        chain_start = anchor.end() + first.start()
        for val, desc in _extract_protein_value_chain(tl[chain_start:]):
            if not (0 < val < 100):
                continue
            key = (chain_start, val, desc)
            if key in seen:
                continue
            seen.add(key)
            if _AS_PREPARED_RE.search(desc):
                continue  # describes a prepared food, not the food in the package
            if _OTHER_NUTRIENT_RE.search(desc):
                # Bound to a different caption — "1G Added Sugar" sits next to
                # "25G Protein Per Serving" on the front rings (Apple Pie, run
                # 7f8ce432: two false CRITICALs comparing added sugar to NFP
                # protein while naming "Added Sugar" in the message). Each
                # call-out is compared like-to-like by _check_nfp; here it is
                # simply not a protein value.
                continue
            if val == nfp_protein_g:
                continue  # agrees with the NFP — nothing to report
            issues.append({'severity': 'critical', 'message': (
                f'Protein value {val}G on the label ("{desc[:60]}") does not match the NFP '
                f'protein of {nfp_protein_g:g}g. A protein value with no as-prepared qualifier '
                '(or stated as-packaged) must equal the Nutrition Facts panel exactly.')})
    return issues


def _check_superseded_nfp(panel: dict, matched_spec: dict) -> list:
    """Fix 7a — artwork embedding an OLD nutrition panel. Compares the servings-
    per-container read from the artwork against the approved value on the master
    list. A mismatch points at the root cause (a net weight derived from a stale
    panel), not just the symptom. Degrades to nothing if no approved value exists."""
    issues = []
    spc = (panel or {}).get('servings_per_container')
    approved = None
    for k in ('approved_servings_per_container', 'approved servings per container',
              'approved servings', 'nfp servings per container',
              'servings per container (approved)'):
        v = (matched_spec or {}).get(k)
        if v not in (None, ''):
            try:
                approved = float(re.sub(r'[^\d.]', '', str(v)))
                break
            except ValueError:
                pass
    if spc is not None and approved and abs(spc - approved) > 0.05 * max(approved, 1):
        issues.append({'severity': 'critical', 'message': (
            f'Artwork is using a SUPERSEDED nutrition panel — it shows {spc:g} servings per '
            f'container, but the approved NFP for this SKU is {approved:g}. A stale panel is the '
            'root cause of a back-calculated net weight; drop in the current approved NFP.')})
    return issues


# ── Approved nutrition panel (ReadyDoc source of truth) ───────────────────────
#
# Everything above compares the artwork to ITSELF (front vs its own NFP, its own
# arithmetic). That catches a panel that contradicts itself, but not the more
# dangerous case: a panel where every value is internally consistent and every
# value is wrong, because it was transcribed from the wrong product. This check
# compares the artwork to something OUTSIDE the artwork — the approved panel of
# record in ReadyDoc — the same principle fill weight gave the net-weight check.

# (engine field, approved-panel field, label, unit) — amount-only, no %DV row.
_PANEL_AMOUNT_FIELDS = (
    ('serving_size_g', 'serving_size_g', 'Serving size', 'g'),
    ('servings_per_container', 'servings_per_container', 'Servings per container', ''),
    ('calories', 'calories', 'Calories', ''),
    ('trans_fat_g', 'trans_fat_g', 'Trans Fat', 'g'),
    ('total_sugars_g', 'total_sugars_g', 'Total Sugars', 'g'),
    ('protein_g', 'protein_g', 'Protein', 'g'),
)
# (amount engine field, amount approved field, dv engine field, dv approved field,
#  label, unit) — amount + %DV reported together. added_sugar_g (singular) is
# the engine's existing internal name; the approved-panel contract uses the
# plural added_sugars_g — mapped here rather than renamed everywhere it's used.
_PANEL_DV_GROUPS = (
    ('total_fat_g', 'total_fat_g', 'total_fat_dv', 'total_fat_dv', 'Total Fat', 'g'),
    ('saturated_fat_g', 'saturated_fat_g', 'saturated_fat_dv', 'saturated_fat_dv',
     'Saturated Fat', 'g'),
    ('cholesterol_mg', 'cholesterol_mg', 'cholesterol_dv', 'cholesterol_dv', 'Cholesterol', 'mg'),
    ('sodium_mg', 'sodium_mg', 'sodium_dv', 'sodium_dv', 'Sodium', 'mg'),
    ('total_carbohydrate_g', 'total_carbohydrate_g', 'total_carbohydrate_dv',
     'total_carbohydrate_dv', 'Total Carbohydrate', 'g'),
    ('dietary_fiber_g', 'dietary_fiber_g', 'dietary_fiber_dv', 'dietary_fiber_dv',
     'Dietary Fiber', 'g'),
    ('added_sugar_g', 'added_sugars_g', 'added_sugars_dv', 'added_sugars_dv', 'Added Sugars', 'g'),
    ('vitamin_d_mcg', 'vitamin_d_mcg', 'vitamin_d_dv', 'vitamin_d_dv', 'Vitamin D', 'mcg'),
    ('calcium_mg', 'calcium_mg', 'calcium_dv', 'calcium_dv', 'Calcium', 'mg'),
    ('iron_mg', 'iron_mg', 'iron_dv', 'iron_dv', 'Iron', 'mg'),
    ('potassium_mg', 'potassium_mg', 'potassium_dv', 'potassium_dv', 'Potassium', 'mg'),
)


def _fmt_amt(v) -> str:
    """Format an amount for a message: '<5' stays '<5'; 25.0 -> '25'; 0.2 -> '0.2'."""
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        s = f'{float(v):.2f}'.rstrip('0').rstrip('.')
        return s or '0'
    return str(v)


def _amounts_equal(a, b) -> bool:
    """Exact match, no tolerance — both sides are declaring the same number.
    A '<5' threshold form only equals another '<5' (never a bare 5), so a real
    change across the rounding threshold is never masked as a match."""
    if a is None or b is None:
        return False
    if isinstance(a, str) or isinstance(b, str):
        return str(a).strip().lower() == str(b).strip().lower()
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return a == b


# ── %DV recomputed from the declared amount ──────────────────────────────────
# Daily Values for adults and children 4 and over (21 CFR 101.9(c)(8)(iv),
# (c)(9)); the unit is the one the panel declares the amount in.
_DAILY_VALUES = {
    'total_fat': (78, 'g'), 'saturated_fat': (20, 'g'), 'cholesterol': (300, 'mg'),
    'sodium': (2300, 'mg'), 'total_carbohydrate': (275, 'g'), 'dietary_fiber': (28, 'g'),
    'added_sugars': (50, 'g'), 'vitamin_d': (20, 'mcg'), 'calcium': (1300, 'mg'),
    'iron': (18, 'mg'), 'potassium': (4700, 'mg'), 'magnesium': (420, 'mg'),
    'zinc': (11, 'mg'), 'vitamin_c': (90, 'mg'), 'vitamin_a': (900, 'mcg'),
    'vitamin_e': (15, 'mg'), 'vitamin_k': (120, 'mcg'), 'thiamin': (1.2, 'mg'),
    'riboflavin': (1.3, 'mg'), 'niacin': (16, 'mg'), 'vitamin_b6': (1.7, 'mg'),
    'folate': (400, 'mcg'), 'vitamin_b12': (2.4, 'mcg'), 'biotin': (30, 'mcg'),
    'pantothenic_acid': (5, 'mg'), 'phosphorus': (1250, 'mg'), 'iodine': (150, 'mcg'),
    'selenium': (55, 'mcg'), 'copper': (0.9, 'mg'), 'manganese': (2.3, 'mg'),
    'chromium': (35, 'mcg'), 'molybdenum': (45, 'mcg'), 'chloride': (2300, 'mg'),
    'choline': (550, 'mg'),
}
# Rounded to the nearest 1% of DV; vitamins and minerals by 101.9(c)(8).
_DV_MACROS = ('total_fat', 'saturated_fat', 'cholesterol', 'sodium', 'total_carbohydrate',
              'dietary_fiber', 'added_sugars')
_DV_LABEL = {'total_fat': 'Total Fat', 'saturated_fat': 'Saturated Fat', 'cholesterol': 'Cholesterol',
             'sodium': 'Sodium', 'total_carbohydrate': 'Total Carbohydrate', 'dietary_fiber': 'Dietary Fiber',
             'added_sugars': 'Added Sugars', 'vitamin_d': 'Vitamin D'}


def _half_up(x: float, step: float) -> float:
    import math
    return math.floor(x / step + 0.5 + 1e-9) * step


def _declarations(key: str, x: float) -> set:
    """Every declaration 21 CFR 101.9(c) permits for an actual amount `x`: the
    nearest increment, plus the optional forms below a threshold ("0", "<1",
    "<5") — optional, so the nearest increment stays legal too. Apple Pie
    declares 1g Added Sugars at 1%: 0.5-1.5g rounds to 1g (nearest gram),
    0.5g is 1% of 50g (CI run 39687608227)."""
    if key in ('total_fat', 'saturated_fat'):           # (c)(2)
        out = {_half_up(x, 0.5) if x < 5 else _half_up(x, 1)}
        if x < 0.5:
            out.add(0.0)
    elif key == 'cholesterol':                          # (c)(3)
        out = {_half_up(x, 5)}
        if x < 2:
            out.add(0.0)
        elif x < 5:
            out.add('<5')
    elif key == 'sodium':                               # (c)(4)
        out = {_half_up(x, 5) if x <= 140 else _half_up(x, 10)}
        if x < 5:
            out.add(0.0)
    else:   # total carbohydrate, dietary fiber, added sugars: (c)(6)
        out = {_half_up(x, 1)}
        if x < 0.5:
            out.add(0.0)
        if x < 1:
            out.add('<1')
    return {round(v, 6) if not isinstance(v, str) else v for v in out}


def _amount_band(key: str, amount):
    """(low, high): the unrounded amounts that declare as `amount`, or None.
    Macronutrients by every declaration their FDA rule permits; vitamins and minerals by the
    precision printed (Iron 1.1mg -> 1.05-1.15), widened to the 10 mg step
    for a calcium or potassium amount printed as a multiple of 10."""
    from decimal import Decimal
    if key in _DV_MACROS:
        if isinstance(amount, str):
            target = amount.replace(' ', '')
            if target not in ('<1', '<5'):
                return None
        else:
            target = float(amount)
        hi_guess = (float(amount.strip('<')) if isinstance(amount, str) else float(amount)) * 1.5 + 12
        n, xs = 24000, []
        want = target if isinstance(target, str) else round(target, 6)
        for i in range(n + 1):
            x = hi_guess * i / n
            if want in _declarations(key, x):
                xs.append(x)
        return (min(xs), max(xs)) if xs else None
    if isinstance(amount, str):
        return None
    dec = Decimal(repr(float(amount))).normalize()
    places = max(0, -dec.as_tuple().exponent)
    half = 0.5 * 10 ** -places
    if key in ('calcium', 'potassium') and places == 0 and amount >= 10 and amount % 10 == 0:
        half = 5.0
    return max(0.0, float(amount) - half), float(amount) + half - 1e-9


def _dv_round(key: str, pct: float) -> int:
    if key in _DV_MACROS:
        return int(_half_up(pct, 1))
    step = 2 if pct <= 10 else 5 if pct <= 50 else 10       # 101.9(c)(8)
    return int(_half_up(pct, step))


def _dv_legal(key: str, band) -> tuple:
    """(legal printed %DVs, low %, high %) over the amount band. A vitamin or
    mineral under 2% of its DV may also be declared 0%."""
    dv = _DAILY_VALUES[key][0]
    lo, hi = band
    legal = set()
    for i in range(401):
        pct = (lo + (hi - lo) * i / 400) / dv * 100
        legal.add(_dv_round(key, pct))
        if key not in _DV_MACROS and pct < 2:
            legal.add(0)
    return sorted(legal), lo / dv * 100, hi / dv * 100


def _vm_key(name: str):
    n = re.sub(r'[^a-z0-9 ]', '', (name or '').lower()).strip()
    n = {'vitamin b 6': 'vitamin b6', 'vitamin b 12': 'vitamin b12', 'folic acid': 'folate',
         'pantothenate': 'pantothenic acid'}.get(n, n)
    k = n.replace(' ', '_')
    return k if k in _DAILY_VALUES else None


def _dv_rows(panel_read: dict, marks: dict) -> list:
    """The panel's rows with an established DV: (key, label, amount, unit, printed %DV)."""
    rows = []
    for a_amt, _p, a_dv, _pd, label, unit in _PANEL_DV_GROUPS:
        key = a_dv[:-3]
        printed = 'blank' if a_dv in set((marks or {}).get('dv_blank') or ()) else panel_read.get(a_dv)
        rows.append((key, label, panel_read.get(a_amt), unit, printed))
    for o in (marks or {}).get('other_vm') or []:
        key = _vm_key(o.get('name'))
        if key and key not in [r[0] for r in rows]:
            unit = (o.get('unit') or '').replace('µ', 'mc').replace('μ', 'mc').replace('ug', 'mcg')
            amt = o.get('amount') if unit == _DAILY_VALUES[key][1] else None
            rows.append((key, o.get('name') or key, amt, _DAILY_VALUES[key][1], o.get('dv')))
    return rows


def _check_dv_recompute(panel_read: dict, marks: dict) -> tuple:
    """(issues, rows): every printed %DV recomputed from its declared amount
    (21 CFR 101.9(d)(7)(ii)). The amount is rounded, so it stands for a band of
    actual amounts and a range of legal %DVs; a CRITICAL only when no amount in
    the band yields the printed value. Chocolate Mousse (14 and 19 Oct) printed
    Iron 1.1mg at 4%: 1.05-1.15mg is 5.83%-6.39% of 18mg, 6% everywhere.

    A row whose amount or %DV was not read is NOT EVALUATED, never passed. A
    mismatch is re-read from the panel crop first (marks['dv_confirm']); a
    re-read that does not reproduce both numbers makes it NOT EVALUATED."""
    marks = marks or {}
    confirm = marks.get('dv_confirm') or {}
    issues, rows = [], []
    for key, label, amount, unit, printed in _dv_rows(panel_read, marks):
        row = {'nutrient': label, 'amount': amount, 'unit': unit, 'printed': printed}
        rows.append(row)
        if amount is None:
            if printed not in (None, 'blank'):
                row.update(result='not_evaluated', why='amount not read')
            else:
                row.update(result='not_evaluated', why='row not read')
            continue
        if printed == 'blank':
            row.update(result='not_evaluated', why='%DV printed empty (see the %DV column finding)')
            continue
        if printed is None or isinstance(printed, str):
            row.update(result='not_evaluated', why='%DV not read' if printed is None else f'%DV printed as {printed}%')
            continue
        band = _amount_band(key, amount)
        if band is None:
            row.update(result='not_evaluated', why=f'amount {amount} has no rounding band')
            continue
        legal, lo, hi = _dv_legal(key, band)
        row.update(low=round(lo, 2), high=round(hi, 2), legal=legal)
        if int(round(float(printed))) in legal:
            row['result'] = 'ok'
            continue
        c = confirm.get(key)
        if c is not None and not (_amounts_equal(c.get('amount'), amount) and _amounts_equal(c.get('dv'), printed)):
            row.update(result='not_evaluated', why=(
                f'the panel read gave {_fmt_amt(amount)}{unit} / {_fmt_amt(printed)}%, a re-read gave '
                f'{_fmt_amt(c.get("amount"))}{unit} / {_fmt_amt(c.get("dv"))}% — not trusted either way'))
            continue
        row['result'] = 'mismatch'
        expected = ' or '.join(f'{v}%' for v in legal)
        issues.append({'severity': 'critical', 'message': (
            f'Panel declares {label} {_fmt_amt(amount)}{unit} with %DV {_fmt_amt(printed)}%. The declared '
            f'amount yields {lo:.2f}%-{hi:.2f}%, which rounds to {expected}. No value in the rounding band '
            f'produces {_fmt_amt(printed)}%.')})
    return issues, rows


def _check_dv_populated(panel_read: dict, marks: dict) -> list:
    """The %DV column must be populated. Every nutrient row with an established
    Daily Value that declares an amount must print its %DV (21 CFR 101.9(d)(7)).
    Run aa5b6042: Blueberry Muffin printed the "% Daily Value*" header and every
    amount, and not one percentage — the panel read cleanly and nothing fired.

    marks: {'dv_blank': [*_dv fields the panel read saw printed EMPTY],
    'dv_header': bool, 'dv_column_empty': the pixel test found no %DV
    column ink (_dv_column_ink)}. Only a cell read as printed empty counts; an unreadable
    cell is not evidence. A column whose header is printed and whose every row
    is empty is ONE finding naming the column."""
    marks = marks or {}
    blank_keys = set(marks.get('dv_blank') or ())
    # The pixels show an empty column and the read found no %DV value: the
    # whole column is empty (Blueberry Muffin). Never when one value was read.
    if marks.get('dv_column_empty') and not any(
            panel_read.get(g[2]) is not None for g in _PANEL_DV_GROUPS):
        blank_keys |= {g[2] for g in _PANEL_DV_GROUPS}
    rows = [(label, panel_read.get(a_amt), unit, a_dv in blank_keys, panel_read.get(a_dv) is not None)
            for a_amt, _p, a_dv, _pd, label, unit in _PANEL_DV_GROUPS
            if panel_read.get(a_amt) is not None]
    blank = [(label, amt, unit) for label, amt, unit, is_blank, _f in rows if is_blank]
    if not blank:
        return []
    filled = [r for r in rows if r[4]]
    if len(blank) >= 3 and not filled and marks.get('dv_header') is not False:
        return [{'severity': 'critical', 'message': (
            'Nutrition panel prints the % Daily Value column header but the column is empty — '
            f'{", ".join(f"{label} {_fmt_amt(amt)}{unit}" for label, amt, unit in blank)} all '
            'declare an amount with no % Daily Value. %DV is required for nutrients with an '
            'established DV.')}]
    return [{'severity': 'critical', 'message': (
        f'Nutrition panel declares {label} {_fmt_amt(amt)}{unit} with no % Daily Value. %DV is '
        'required for nutrients with an established DV.')} for label, amt, unit in blank]


def _diff_panel_fields(artwork: dict, approved_panel: dict, version) -> tuple:
    """Field-level diff between the artwork's read nutrition values and the
    approved panel. Returns (issues, gap_notes):
      - issues: one CRITICAL per field (or amount+%DV group) that both sides
        declare and disagree on.
      - gap_notes: (label, approved_value) pairs the approved panel declares
        but the artwork could not read — a coverage gap, not a mismatch. Never
        silently dropped: the caller surfaces these as 'review' issues so an
        incomplete comparison can never pass as a clean VERIFIED.
    """
    issues, gaps = [], []
    artwork = artwork or {}
    approved_panel = approved_panel or {}

    serving_diff = {}
    for a_key, p_key, label, unit in _PANEL_AMOUNT_FIELDS:
        p_val = approved_panel.get(p_key)
        if p_val is None:
            continue
        a_val = artwork.get(a_key)
        if a_val is None:
            gaps.append((label, p_val))
            continue
        if not _amounts_equal(a_val, p_val):
            if a_key in ('serving_size_g', 'servings_per_container'):
                serving_diff[a_key] = (a_val, p_val)
                continue
            issues.append({'severity': 'critical', 'message': (
                f'{label}: artwork reads {_fmt_amt(a_val)}{unit}, '
                f'approved panel v{version} says {_fmt_amt(p_val)}{unit}')})
    # Serving size and servings per container are one declaration: when both
    # disagree they are the same error (the panel was built for a different
    # serving), so report it once, both figures side by side.
    if len(serving_diff) == 2:
        (a_ss, p_ss), (a_spc, p_spc) = serving_diff['serving_size_g'], serving_diff['servings_per_container']
        issues.insert(0, {'severity': 'critical', 'message': (
            f'Serving declaration: artwork reads {_fmt_amt(a_ss)}g, {_fmt_amt(a_spc)} servings per '
            f'container; approved panel v{version} says {_fmt_amt(p_ss)}g, {_fmt_amt(p_spc)} servings '
            'per container')})
    elif serving_diff:
        (key, (a_val, p_val)), = serving_diff.items()
        label, unit = (('Serving size', 'g') if key == 'serving_size_g'
                       else ('Servings per container', ''))
        issues.insert(0, {'severity': 'critical', 'message': (
            f'{label}: artwork reads {_fmt_amt(a_val)}{unit}, '
            f'approved panel v{version} says {_fmt_amt(p_val)}{unit}')})

    for a_amt_key, p_amt_key, a_dv_key, p_dv_key, label, unit in _PANEL_DV_GROUPS:
        p_amt, p_dv = approved_panel.get(p_amt_key), approved_panel.get(p_dv_key)
        a_amt, a_dv = artwork.get(a_amt_key), artwork.get(a_dv_key)
        if p_amt is None and p_dv is None:
            continue
        if p_amt is not None and a_amt is None:
            gaps.append((label, p_amt))
        if p_dv is not None and a_dv is None and a_amt is not None:
            gaps.append((f'{label} %DV', p_dv))

        amt_mismatch = p_amt is not None and a_amt is not None and not _amounts_equal(a_amt, p_amt)
        dv_mismatch  = p_dv  is not None and a_dv  is not None and not _amounts_equal(a_dv, p_dv)

        if amt_mismatch:
            # The amount itself differs — report the whole row (amount + %DV as
            # printed on each side), even if the %DV component happens to match,
            # so the designer sees the row exactly as it appears on each panel.
            a_dv_txt = f' {_fmt_amt(a_dv)}%' if a_dv is not None else ''
            p_dv_txt = f' {_fmt_amt(p_dv)}%' if p_dv is not None else ''
            issues.append({'severity': 'critical', 'message': (
                f'{label}: artwork reads {_fmt_amt(a_amt)}{unit}{a_dv_txt}, '
                f'approved panel v{version} says {_fmt_amt(p_amt)}{unit}{p_dv_txt}')})
        elif dv_mismatch:
            # Amount agrees (or wasn't compared) but the declared %DV itself
            # differs — %DV can be wrong independently of the amount.
            issues.append({'severity': 'critical', 'message': (
                f'{label} %DV: artwork reads {_fmt_amt(a_dv)}%, '
                f'approved panel v{version} says {_fmt_amt(p_dv)}%')})

    return issues, gaps


def _front_net_carbs_g(text: str):
    """Front 'Net Carbs' callout number, or None. Same pattern _check_net_carbs
    uses to find the claim — its own tiny helper so this check can read the
    front value without depending on _check_net_carbs's recompute logic."""
    tl = (text or '').lower()
    m = (re.search(r'(\d+(?:\.\d+)?)\s*g?\s*(?:total\s+)?net\s+carbs?', tl)
        or re.search(r'net\s+carbs?\s*[:\-]?\s*(\d+(?:\.\d+)?)', tl))
    return float(m.group(1)) if m else None


def _diff_front_callouts(front_artwork: dict, approved_front: dict) -> tuple:
    """Front call-outs have been wrong independently of the panel on this line
    (protein, calories, net weight) — they get their own comparison rather than
    being inferred from the NFP diff above."""
    issues, gaps = [], []
    front_artwork = front_artwork or {}
    approved_front = approved_front or {}
    for key, label in (('calories', 'Front Calories'), ('protein_g', 'Front Protein'),
                       ('added_sugar_g', 'Front Added Sugar')):
        p_val = approved_front.get(key)
        if p_val is None:
            continue
        a_val = front_artwork.get(key)
        if a_val is None:
            gaps.append((label, p_val))
            continue
        if not _amounts_equal(a_val, p_val):
            issues.append({'severity': 'critical', 'message': (
                f'{label}: artwork reads {_fmt_amt(a_val)}, approved panel says {_fmt_amt(p_val)}')})
    # net_carbs_g is a derived front claim with no universal rule — the approved
    # panel states it explicitly or states null; null means skip, never invent one.
    p_nc = approved_front.get('net_carbs_g')
    if p_nc is not None:
        a_nc = front_artwork.get('net_carbs_g')
        if a_nc is None:
            gaps.append(('Front Net Carbs', p_nc))
        elif not _amounts_equal(a_nc, p_nc):
            issues.append({'severity': 'critical', 'message': (
                f'Front Net Carbs: artwork reads {_fmt_amt(a_nc)}, approved panel says {_fmt_amt(p_nc)}')})
    return issues, gaps


def _normalize_stmt(s: str) -> str:
    """Normalize an ingredient/allergen statement for comparison: lowercase,
    collapse whitespace, ensure a space after commas, strip a trailing period.
    A missing space after a comma must not read as a wholesale mismatch."""
    if not s:
        return ''
    s = re.sub(r'\s+', ' ', s.strip().lower())
    s = re.sub(r',(?!\s)', ', ', s)
    return s.rstrip('.').strip()


def _diff_text_statement(label: str, artwork_raw, approved_raw, version) -> list:
    """One CRITICAL if the normalized statements genuinely differ in content; a
    lighter REVIEW note if only whitespace/punctuation differs — still reported
    (several of these are in market) but not treated as a wholesale mismatch."""
    if not approved_raw:
        return []
    if not artwork_raw:
        return [{'severity': 'review', 'message': (
            f'{label} could not be read from the artwork to compare against the approved '
            f'panel v{version}. Approved panel says: "{str(approved_raw).strip()[:300]}".')}]
    norm_a, norm_p = _normalize_stmt(artwork_raw), _normalize_stmt(approved_raw)
    if norm_a == norm_p:
        if str(artwork_raw).strip() != str(approved_raw).strip():
            return [{'severity': 'review', 'message': (
                f'{label} matches the approved panel v{version} in content, but the exact '
                'formatting differs (whitespace/punctuation) — worth a cleanup pass.')}]
        return []
    return [{'severity': 'critical', 'message': (
        f'{label} differs from the approved panel v{version}. Artwork: '
        f'"{str(artwork_raw).strip()[:300]}" — Approved: "{str(approved_raw).strip()[:300]}"')}]


def _label_copy_from_reads(ingredients_raw, allergen_contains, artwork_panel) -> dict:
    """Label-copy inputs from the OCR/vision reads — the path every file takes
    when it has no live text."""
    return {
        'ingredients': {'text': ingredients_raw or None, 'path': 'ocr', 'unverified': None},
        'contains': {'text': f'Contains: {allergen_contains}' if allergen_contains else None,
                     'path': 'ocr', 'unverified': None},
        'dv': {'values': {k: v for k, v in (artwork_panel or {}).items() if k.endswith('_dv')},
               'path': 'ocr', 'unverified': {}},
    }


def _strip_label(text, label_re):
    return re.sub(label_re, '', str(text or '').strip(), count=1, flags=re.I).strip()


def _diff_label_element(label: str, el: dict, approved_raw, version) -> tuple:
    """(issues, element) for one label-copy text element against the approved
    panel. On the live-text path the comparison is character for character and
    the finding shows the characters that differ: a difference in content is
    CRITICAL, one only in case, spacing or punctuation is REVIEW. On the OCR path
    only content can be compared (an OCR read cannot vouch for a comma)."""
    path = el.get('path')
    element = {'element': label, 'path': path, 'result': None, 'detail': ''}
    if not approved_raw:
        element.update(result='no_reference', detail='the approved panel carries no value for this')
        return [], element
    if el.get('unverified'):
        element.update(result='not_evaluated', detail=el['unverified'])
        return [{'severity': 'review', 'message': f'NOT EVALUATED — {label}: {el["unverified"]}'}], element
    art = el.get('text')
    if not art and path == 'live_text' and el.get('absent'):
        # The text layer is the artwork's own copy: no such text is a finding,
        # not a failed read.
        element.update(result='mismatch', detail='absent from the artwork')
        return [{'severity': 'critical', 'message': (
            f'{label} is missing from the artwork (live text has none); the approved panel '
            f'v{version} says: "{str(approved_raw).strip()[:300]}".')}], element
    if not art:
        element.update(result='not_evaluated', detail='not read from the artwork')
        return [{'severity': 'review', 'message': (
            f'{label} could not be read from the artwork to compare against the approved panel '
            f'v{version}. Approved panel says: "{str(approved_raw).strip()[:300]}".')}], element
    appr = str(approved_raw).strip()
    if path == 'live_text':
        import live_text as _lt
        if art == appr:
            element.update(result='match', detail='identical, character for character')
            return [], element
        diffs = _lt.char_diff(art, appr)
        shown = '; '.join(f'at {d["at"]}: artwork "{d["artwork"]}" vs approved "{d["approved"]}" '
                          f'(…{d["context"]}…)' for d in diffs[:6])
        more = f' (+{len(diffs) - 6} more)' if len(diffs) > 6 else ''
        element['diffs'] = diffs
        if _normalize_stmt(art) == _normalize_stmt(appr) or _lt.content_equal(art, appr):
            element.update(result='format_diff', detail=f'{len(diffs)} character difference(s)')
            return [{'severity': 'review', 'message': (
                f'{label} matches the approved panel v{version} in content, but not character for '
                f'character (live text): {shown}{more}.')}], element
        element.update(result='mismatch', detail=f'{len(diffs)} character difference(s)')
        return [{'severity': 'critical', 'message': (
            f'{label} differs from the approved panel v{version} (live text, character for '
            f'character): {shown}{more}. Artwork: "{art[:300]}" — Approved: "{appr[:300]}"')}], element
    issues = _diff_text_statement(label, art, appr, version)
    element.update(result='mismatch' if any(i['severity'] == 'critical' for i in issues)
                   else 'format_diff' if issues else 'match',
                   detail='compared in content (OCR path cannot vouch for punctuation)')
    return issues, element


def _break_crossings(a: dict, p: dict) -> list:
    """Ingredients on both statements that sit on opposite sides of the "less
    than 2%" break: (name as printed on the artwork, side on the artwork). A
    set comparison sees no difference; the order is the quantitative claim."""
    side_p = {}
    for side in ('major', 'minor'):
        for x in p.get(side) or []:
            side_p.setdefault(_norm_ing(x), side)
    out = []
    for side in ('major', 'minor'):
        for x in a.get(side) or []:
            other = side_p.get(_norm_ing(x))
            if other and other != side:
                out.append((re.sub(r'\s+', ' ', x).strip(' .'), side))
    return out


def _break_element(art_stmt, appr_stmt, path) -> tuple:
    """(element, message) for the "contains less than 2% of:" break: how many
    ingredients precede it on the artwork vs the approved statement, and which
    ingredients cross it. Run aa5b6042, Apple Pie: Natural Flavors before the
    break on the artwork, after it on the approved panel — same ingredient set."""
    import live_text as _lt
    a, p = _lt.two_percent_break(art_stmt or ''), _lt.two_percent_break(appr_stmt or '')
    el = {'element': '2% break position', 'path': path, 'result': None, 'detail': ''}
    desc = lambda b: (f'after ingredient {b["position"]} ("{b["after"]}")' if b else 'no "less than 2%" group')
    if not appr_stmt:
        el.update(result='no_reference', detail='the approved panel carries no ingredient statement')
        return el, ''
    if not art_stmt:
        el.update(result='not_evaluated', detail='ingredient statement not read')
        return el, ''
    if bool(a) != bool(p) or (a and p and (a['position'] != p['position']
                                             or _normalize_stmt(a['after']) != _normalize_stmt(p['after']))):
        crossed = _break_crossings(a, p) if a and p else []
        el.update(result='mismatch', detail=f'artwork {desc(a)}; approved {desc(p)}', crossed=[c[0] for c in crossed])
        msg = f'The "less than 2%" break is {desc(a)} on the artwork, {desc(p)} on the approved panel.'
        if crossed:
            msg = ' '.join(
                f'{name} is {"above" if side == "major" else "below"} the "less than 2%" break on the artwork '
                f'({"2% or more" if side == "major" else "less than 2%"}) and '
                f'{"below" if side == "major" else "above"} it on the approved panel '
                f'({"less than 2%" if side == "major" else "2% or more"}).'
                for name, side in crossed) + (
                ' Ingredients are listed by predominance: crossing the break is a quantitative claim, '
                f'not formatting. ({msg})')
        return el, msg
    if a and p and a['wording'] != p['wording'] and path == 'live_text':
        el.update(result='format_diff', detail=f'wording "{a["wording"]}" vs approved "{p["wording"]}"')
        return el, ''
    el.update(result='match', detail=desc(a))
    return el, ''


def _check_approved_panel(artwork_panel: dict, front_artwork: dict, ingredients_raw: str,
                          allergen_contains, approved, prior_panel_version=None,
                          fetch_reason: str = 'not_found', label_copy: dict = None) -> dict:
    """Compare the artwork against the APPROVED nutrition panel of record in
    ReadyDoc (Products -> Nutrition panels). Once a panel is approved, this diff
    IS the nutrition source of truth; the front-vs-NFP self-consistency check
    (checks['nfp']) keeps running regardless as a backstop, since it catches a
    different failure (the artwork contradicting itself) that this cannot.

    Exact match, no tolerance — both sides are declaring the same number.
    Amounts printed as "<1" / "<5" compare as those exact strings, never
    coerced to 0 or the threshold number.

    Status (never CLEAN unless VERIFIED):
      PANEL_MISSING      — a genuine 404: no panel record in ReadyDoc for this
                           product. No diff runs — there is nothing to diff
                           against. Points at whoever files panels (Matt).
      PANEL_UNAVAILABLE  — the lookup itself failed (integration disabled, the
                           token was rejected, a ReadyDoc server error, or a
                           network failure) — NOT evidence the panel doesn't
                           exist. Points at ops, not the panel owner: run
                           cd4a2150 reported PANEL_MISSING on all 38 SKUs when
                           every lookup was actually a 401 (token rejected),
                           costing an hour of looking at the wrong thing.
      PANEL_NOT_APPROVED — a panel exists but is still a draft. The full diff
                           still runs against it (draft data is real, checkable
                           data — just not yet authoritative enough to release
                           on), with every finding prefixed to say it's against
                           a draft. Status never escalates past this regardless
                           of what the diff finds: it blocks print release
                           whether the artwork matches the draft or not.
      CRITICAL           — the artwork differs from an APPROVED panel.
      PANEL_SUPERSEDED   — matches, but the panel was revised since this SKU's
                           last recorded proof; re-confirm before trusting it.
      VERIFIED           — matches the current approved panel. The only status
                           that permits release.
    """
    if approved is None:
        # The three different 404s each point at a different fix (run
        # 7f8ce432: every SKU reported "no panel records found" when every one
        # actually had an approved, file-only panel with no typed values).
        if fetch_reason == 'no_panel_values':
            return {'status': 'PANEL_NO_VALUES', 'issues': [], 'panel_version': None, 'notes': [
                'Panel on file but it carries no typed values (file-only approval) — nutrition '
                'cannot be verified against it. Values need loading in ReadyDoc.']}
        if fetch_reason == 'product_not_found':
            return {'status': 'PANEL_MISSING', 'issues': [], 'panel_version': None, 'notes': [
                'No product in ReadyDoc for this GTIN/SKU.']}
        if fetch_reason == 'no_panel':
            return {'status': 'PANEL_MISSING', 'issues': [], 'panel_version': None, 'notes': [
                'Product found; no nutrition panel on file. File the panel in ReadyDoc '
                '(Products → Nutrition panels).']}
        if fetch_reason == 'not_found':
            return {'status': 'PANEL_MISSING', 'issues': [], 'panel_version': None, 'notes': [
                'PANEL MISSING — ReadyDoc returned 404 for this GTIN/SKU without saying whether the '
                'product, the panel, or the panel\'s values are missing. Nutrition cannot be '
                'verified against a source of truth outside the artwork.']}
        # disabled / unauthorized / server_error / network: the lookup itself
        # failed. This is not evidence the panel is missing — it means nothing
        # was learned either way — so it gets its own status and points at ops.
        _reason_msg = {
            'check_only': 'this job is check-only and did not contact ReadyDoc',
            'disabled': 'the ReadyDoc panel integration is not configured on this service '
                        '(READYDOC_URL / READYDOC_TOKEN unset)',
            'unauthorized': 'ReadyDoc rejected the request (401/403 — token rejected). '
                            'READYDOC_TOKEN on this service is likely stale or does not match '
                            'PRODUCT_MASTER_TOKEN on ReadyDoc',
            'server_error': 'ReadyDoc returned a server error',
            'network': 'the request to ReadyDoc failed (network/timeout)',
        }.get(fetch_reason, 'the panel lookup did not complete')
        return {'status': 'PANEL_UNAVAILABLE', 'issues': [], 'panel_version': None, 'notes': [
            f'PANEL UNAVAILABLE — {_reason_msg}. This is a configuration or connectivity '
            'problem, not missing panel data — nutrition cannot be verified until the '
            'integration is fixed. This is an ops fix, not a panel-filing one.']}

    version = approved.get('version')
    is_approved = str(approved.get('status', '')).strip().lower() == 'approved'
    approved_panel = approved.get('panel') or {}
    approved_front = approved.get('front_callouts') or {}

    # Label copy — ingredient statement, Contains line, %DV column, 2% break —
    # from the live-text path when the file has one, else the OCR reads. Each
    # element records the path it used (run summary + report).
    lc = label_copy or _label_copy_from_reads(ingredients_raw, allergen_contains, artwork_panel)
    elements = []
    dv = lc['dv']
    artwork_panel = {k: v for k, v in (artwork_panel or {}).items() if not k.endswith('_dv')}
    artwork_panel.update({k: v for k, v in dv['values'].items() if k not in dv.get('unverified', {})})

    issues, gaps = _diff_panel_fields(artwork_panel, approved_panel, version)
    fc_issues, fc_gaps = _diff_front_callouts(front_artwork, approved_front)
    issues += fc_issues
    gaps += fc_gaps

    appr_ingr = _strip_label(approved_panel.get('ingredients'), r'^ingredients?\s*:\s*') or None
    ingr_el = dict(lc['ingredients'], text=_strip_label(lc['ingredients'].get('text'), r'^ingredients?\s*:\s*') or None)
    ingr_issues, ingr_elem = _diff_label_element('Ingredient statement', ingr_el, appr_ingr, version)
    brk_elem, brk_msg = _break_element(ingr_el['text'] if not ingr_el.get('unverified') else None,
                                       appr_ingr, ingr_el['path'])
    if brk_msg:
        crit = next((i for i in ingr_issues if i['severity'] == 'critical'), None)
        if crit:
            crit['message'] += ' ' + brk_msg
        else:
            ingr_issues.append({'severity': 'critical', 'message': f'{brk_msg} (approved panel v{version})'})
    issues += ingr_issues
    elements += [ingr_elem, brk_elem]

    appr_contains = approved_panel.get('allergen_statement')
    if appr_contains and not re.match(r'^\s*contains\b', str(appr_contains), re.I):
        appr_contains = f'Contains: {str(appr_contains).strip()}'
    _allergen_diff, cont_elem = _diff_label_element('Allergen statement', lc['contains'], appr_contains, version)
    for _ad in _allergen_diff:
        _ad['kind'] = _FALCPA_ISSUE_KIND   # never softened by the suspect downgrade
    issues += _allergen_diff
    elements.append(cont_elem)

    # %DV column: compared above with the amounts; summarised here per path.
    appr_dv = {g[3]: approved_panel.get(g[3]) for g in _PANEL_DV_GROUPS if approved_panel.get(g[3]) is not None}
    dv_bad = sorted(k for k, v in appr_dv.items() if k in artwork_panel and not _amounts_equal(artwork_panel[k], v))
    dv_missing = sorted(k for k in appr_dv if k not in artwork_panel)
    for k, why in sorted(dv.get('unverified', {}).items()):
        issues.append({'severity': 'review', 'message': f'NOT EVALUATED — {k.replace("_dv", "").replace("_", " ")} %DV: {why}'})
    elements.append({'element': '%DV column', 'path': dv['path'],
                     'result': ('no_reference' if not appr_dv else 'mismatch' if dv_bad
                                else 'not_evaluated' if dv_missing else 'match'),
                     'detail': (f'differs: {", ".join(dv_bad)}' if dv_bad else
                                f'not read: {", ".join(dv_missing)}' if dv_missing else
                                f'{len(appr_dv)} rows compared')})
    issues += [{'severity': 'review', 'message': (
        f'{label} could not be read from the artwork to cross-check against the approved '
        f'panel v{version} ({_fmt_amt(p_val)}) — verify manually.')} for label, p_val in gaps]

    # A panel value seeded in bulk (PANEL_SEED.csv) has not been checked
    # against its source yet; say so on every finding against it.
    _seed = approved.get('source') or approved.get('seed_source')
    if _seed:
        for i in issues:
            i['message'] += f' [approved value seeded from {_seed} — confirm against the source before acting]'
            i['seeded'] = True

    if not is_approved:
        # Draft data is still real, comparable data — the useful middle state
        # is "good enough to check against, not yet authoritative enough to
        # release on." Run the same diff so a genuine mismatch surfaces early
        # instead of waiting for approval to find out, but prefix every
        # finding so it can never be mistaken for a match against the
        # approved record, and never let the status move past
        # PANEL_NOT_APPROVED — a draft is not a release clearance no matter
        # what the diff finds.
        for i in issues:
            i['message'] = f'vs DRAFT panel v{version} — {i["message"]}'
        return {'status': 'PANEL_NOT_APPROVED', 'issues': issues, 'panel_version': version,
                'label_copy': elements, 'panel_source': _seed, 'notes': [
            f'PANEL NOT APPROVED — the nutrition panel on file for this product (v{version}) '
            'is still a draft. Approving it in ReadyDoc is what lets artwork be released to '
            'print against it; this blocks print release whether or not the artwork itself '
            'is correct.']}

    if any(i['severity'] == 'critical' for i in issues):
        return {'status': 'CRITICAL', 'issues': issues, 'panel_version': version,
                'label_copy': elements, 'panel_source': _seed, 'notes': []}

    if prior_panel_version is not None and version is not None and prior_panel_version < version:
        return {'status': 'PANEL_SUPERSEDED', 'issues': issues, 'panel_version': version,
                'label_copy': elements, 'panel_source': _seed, 'notes': [
            f'PANEL SUPERSEDED — this file was last proofed against panel v{prior_panel_version}; '
            f'the approved panel is now v{version}. Today’s values still match, but re-confirm '
            'this reflects an intentional re-approval before relying on it.']}

    return {'status': 'VERIFIED', 'issues': issues, 'panel_version': version,
            'label_copy': elements, 'panel_source': _seed,
            'notes': [f'Matches the approved nutrition panel v{version}.']}


def _detect_extra_nfp_columns(tl: str) -> list:
    """Names of secondary NFP columns beyond the plain per-serving column
    ("As Prepared", "Protein Plus", "Dry Mix" dual columns)."""
    cols = []
    for pat, name in [
        (r'as\s+prepared', 'As Prepared'),
        (r'when\s+prepared', 'When Prepared'),
        (r'protein\s+plus', 'Protein Plus'),
        (r'as\s+packaged', 'As Packaged'),
        (r'dry\s+mix', 'Dry Mix'),
    ]:
        if re.search(pat, tl):
            cols.append(name)
    return cols


# ── Prior-version sourcing (stored job history) ───────────────────────────────

def _result_gtin_sku(res: dict):
    """The single decoded GTIN and matched SKU that identify a stored result."""
    g = (res.get('checks', {}).get('gtin', {}) or {}).get('found_gtins') or []
    uniq = {str(x).strip() for x in g if str(x).strip()}
    gtin = uniq.pop() if len(uniq) == 1 else None
    sku = (res.get('matched_spec') or {}).get('sku')
    return gtin, (str(sku).strip().lower() if sku else None)


def _find_prior_snapshot(gtin=None, sku=None, exclude_job_id=None) -> dict:
    """Most recent prior label snapshot for this SKU/GTIN from stored job history
    (the on-disk job store loaded at startup). None if this is the first proof."""
    gtin = str(gtin).strip() if gtin else None
    sku = str(sku).strip().lower() if sku else None
    if not gtin and not sku:
        return None
    with _jobs_lock:
        jobs = list(_jobs.values())
    for job in sorted(jobs, key=lambda j: j.get('created', ''), reverse=True):
        if exclude_job_id and job.get('id') == exclude_job_id:
            continue
        for res in job.get('results', []):
            snap = res.get('snapshot')
            if not snap:
                continue
            r_gtin, r_sku = _result_gtin_sku(res)
            if (gtin and r_gtin == gtin) or (sku and r_sku == sku):
                return snap
    return None


def _fetch_prior_snapshot(gtin=None, sku=None, file_to_readydoc: bool = True) -> dict:
    """Prior label snapshot for revision comparison. Prefers ReadyDoc (the QA
    team's canonical artwork history); falls back to the local job store. Never
    raises — a missing prior version just means the comparison is skipped.

    Check-only does not call ReadyDoc. Local history is still used so a
    revision comparison can run on what this service already stored; that
    read is not a ReadyDoc request.
    """
    if not file_to_readydoc:
        return _find_prior_snapshot(gtin, sku)
    try:
        import readydoc
        snap = readydoc.fetch_prior_snapshot(gtin, sku)
        if snap:
            return snap
    except Exception as _e:
        print(f'[readydoc] prior-snapshot fetch skipped: {_e}')
    return _find_prior_snapshot(gtin, sku)


def _fetch_approved_panel(gtin=None, sku=None, file_to_readydoc: bool = True):
    """The nutrition panel of record from ReadyDoc's Products -> Nutrition
    panels tab. Returns (data, reason) — see readydoc.fetch_approved_panel for
    the reason codes ('ok'/'disabled'/'not_found'/'unauthorized'/
    'server_error'/'network'); _check_approved_panel uses the reason to tell a
    genuinely unfiled panel (PANEL_MISSING) apart from a configuration or
    connectivity failure (PANEL_UNAVAILABLE). Never raises — an import failure
    here degrades to ('network'-flavored) unavailability, same fail-soft
    contract as every other ReadyDoc call. Check-only returns check_only
    without a request — the panel check then reports not verified, never pass."""
    if not file_to_readydoc:
        return None, 'check_only'
    try:
        import readydoc
        return readydoc.fetch_approved_panel(gtin, sku)
    except Exception as _e:
        print(f'[readydoc] approved-panel fetch skipped: {_e}')
        return None, 'network'


def _fetch_prior_panel_version(gtin=None, sku=None, file_to_readydoc: bool = True):
    """The panel version this SKU was last proofed against, or None. Feeds
    PANEL_SUPERSEDED. Never raises. Check-only does not call ReadyDoc."""
    if not file_to_readydoc:
        return None
    try:
        import readydoc
        return readydoc.fetch_prior_panel_version(gtin, sku)
    except Exception as _e:
        print(f'[readydoc] prior panel-version fetch skipped: {_e}')
        return None


# Checks whose CRITICAL findings are built by comparing extracted numeric
# values against each other or against a reference — the same channel a
# SUSPECT READ in _check_net_weight is doubting. A spelling, eyemark, or
# allergen-text finding doesn't share that failure mode, so it's left alone.
# Not front_callout: a ring read and the panel read are independent reads, and
# a front calorie call-out that contradicts the panel is a declaration error
# (21 CFR 101.9(g)(5)) — a doubtful number elsewhere on the file must not
# soften it (runs 142db86d / eccfd9c9).
_VALUE_COMPARISON_CHECKS = {'netwt', 'nfp', 'panel'}
# Tag on FALCPA allergen findings: exempt from the suspect downgrade by issue,
# whatever check key carries them.
_FALCPA_ISSUE_KIND = 'falcpa_allergen'
_SUSPECT_FIELD_LABEL = {'netwt': 'serving size', 'nfp': 'an NFP value', 'panel': 'a panel value'}


def _downgrade_criticals_on_suspect_file(checks: dict) -> None:
    """Job c2beb887: the same file carried a correctly-hedged SUSPECT READ on
    serving size (a 3/4-cup misread implying 2x the real density) alongside
    three confident CRITICALs built from a different misread on the same
    file, with no hedging at all. A tool that is uncertain about one number on
    a page and certain about another number on the same page is telling the
    reader something it does not know.

    If ANY check on this file flagged a SUSPECT READ, every CRITICAL from a
    value-comparison check is downgraded to SUSPECT in place, so a single
    doubted extraction can never coexist with confident criticals built on the
    same unreliable read."""
    if not isinstance(checks, dict):
        return
    suspect_source = None
    for key, c in checks.items():
        if isinstance(c, dict) and any(i.get('severity') == 'suspect' for i in c.get('issues', [])):
            suspect_source = key
            break
    if suspect_source is None:
        return
    field_label = _SUSPECT_FIELD_LABEL.get(suspect_source, 'a value')
    for key, c in checks.items():
        if key not in _VALUE_COMPARISON_CHECKS or not isinstance(c, dict):
            continue
        for issue in c.get('issues', []):
            if issue.get('severity') != 'critical':
                continue
            # A missing allergen is a set-membership test against the record
            # of truth; it rests on no extracted number, so a doubted number
            # elsewhere on the file can never soften it.
            if issue.get('kind') == _FALCPA_ISSUE_KIND:
                continue
            issue['severity'] = 'suspect'
            issue['message'] = (
                f'SUSPECT — downgraded from CRITICAL because another value read from this file '
                f'({field_label}) was flagged as a suspect read. Re-check the extraction before '
                f'treating this as a label error. Original finding: {issue["message"]}')


def _recount_result(res: dict) -> None:
    """Recompute a result's severity and issue counts from its checks — used after
    a cross-file pass appends issues post-hoc."""
    checks = res.get('checks') or {}
    _downgrade_criticals_on_suspect_file(checks)
    all_issues = [i for c in checks.values() if isinstance(c, dict) for i in c.get('issues', [])]
    crit    = [i for i in all_issues if i.get('severity') == 'critical']
    warns   = [i for i in all_issues if i.get('severity') == 'warning']
    suspect = [i for i in all_issues if i.get('severity') == 'suspect']
    review  = [i for i in all_issues if i.get('severity') == 'review']
    infos   = [i for i in all_issues if i.get('severity') == 'info']
    res['critical_count'] = len(crit)
    res['warning_count'] = len(warns)
    res['suspect_count'] = len(suspect)
    res['review_count'] = len(review)
    res['info_count'] = len(infos)
    res['checks_run'], res['unverified_checks'] = _completeness(checks)
    res['checks_not_applicable'] = _not_applicable_checks(checks)
    res['checks_skipped'] = res['unverified_checks']
    res['fully_verified'] = not res['unverified_checks']
    res['severity'] = _file_severity(crit, warns, suspect, review, infos, res['unverified_checks'])


def _flag_cross_sku_collisions(results: list) -> None:
    """Check E — a front call-out that matches ANOTHER SKU's NFP but not its own is
    a value copied between files. When a file's front value contradicts its own NFP
    (already a CRITICAL), name the sibling whose NFP equals that front value so the
    designer knows where the copy came from (e.g. Pancake Chocolate's front 320 is
    Buttermilk's calorie value)."""
    snaps = [(r, r.get('snapshot') or {}) for r in results or [] if r.get('snapshot')]
    for r, s in snaps:
        fc = s.get('front_callout') or {}
        nf = s.get('nfp') or {}
        for field, label in (('calories', 'calorie'), ('protein_g', 'protein')):
            fv, nv = fc.get(field), nf.get(field)
            if fv is None or nv is None or fv == nv:
                continue  # front agrees with its own NFP (or unreadable) — no collision
            for r2, s2 in snaps:
                if r2 is r:
                    continue
                if (s2.get('nfp') or {}).get(field) == fv:
                    chk = r.setdefault('checks', {}).setdefault('nfp', {'issues': [], 'notes': []})
                    chk.setdefault('issues', []).append({'severity': 'critical', 'message': (
                        f'Cross-SKU value collision: this front {label} ({fv}) matches '
                        f'{r2.get("filename")}\'s NFP {label} ({fv}) but not its own NFP ({nv}). '
                        f'The value was likely copied from {r2.get("filename")}.')})
                    _recount_result(r)
                    break


# A pack can carry several independent numbered lists (e.g. PANCAKE INSTRUCTIONS
# and WAFFLE INSTRUCTIONS), each correctly numbered 1..N. A header, or a step
# number that restarts at 1, begins a NEW list — not a repeat of the previous one.
_INSTR_HEADER = re.compile(
    r'\b([A-Z][A-Za-z]*\s+)?(?:instructions?|directions?|to\s+prepare|preparation|'
    r'how\s+to\s+(?:make|prepare|use)|for\s+(?:pancakes?|waffles?|crepes?))\b', re.I)


def _check_instruction_steps(text: str) -> list:
    """Fix 7b — structural check on numbered instruction lists: repeated step
    numbers, out-of-sequence numbering, identical consecutive steps. Evaluates each
    list independently (split on section headers and on any restart to step 1), so
    two legitimately separate lists — pancake + waffle — are not read as one
    duplicated [1,2,3,1,2,3]."""
    issues = []
    lines = [ln.strip() for ln in (text or '').splitlines() if ln.strip()]

    # Segment into independent lists: a recognized header line, or a step
    # numbered 1 after a higher step, starts a new list. An intervening line
    # that is neither a step nor a recognized header (a header phrased in a
    # way _INSTR_HEADER doesn't match, a blank description line, OCR noise)
    # must NOT erase the "we were inside a numbered list" state the
    # restart-at-1 split depends on -- it used to reset prev_n to None,
    # which silently disabled the restart split whenever anything sat
    # between two lists' headers and their first step, reading two
    # correctly-numbered lists (pancake 1-3, waffle 1-3) as one damaged
    # [1,2,3,1,2,3] list.
    lists, cur, prev_n = [], [], None
    for ln in lines:
        if _INSTR_HEADER.search(ln) and not re.match(r'^\d{1,2}[.)]', ln):
            if cur:
                lists.append(cur); cur = []
            prev_n = None
            continue
        m = re.match(r'^(\d{1,2})[.)]\s+(.+)', ln)
        if m:
            n = int(m.group(1))
            if n == 1 and prev_n is not None and prev_n >= 1:
                lists.append(cur); cur = []      # restart → new list
            cur.append((n, m.group(2).strip().lower()))
            prev_n = n
        # else: leave prev_n unchanged -- see comment above.
    if cur:
        lists.append(cur)

    for steps in lists:
        nums = [n for n, _ in steps]
        if not nums:
            continue
        repeated = sorted({n for n in nums if nums.count(n) > 1})
        if repeated:
            issues.append({'severity': 'warning', 'message': (
                f'Repeated instruction step number(s) within one list: {", ".join(map(str, repeated))}. '
                'A step number appearing twice in the same list is layout damage — renumber it.')})
        seq = [n for n in nums if 1 <= n <= 20]
        if seq and seq != sorted(seq):
            issues.append({'severity': 'warning', 'message': (
                f'Instruction steps out of sequence within one list: read {seq}. Verify the numbering.')})
        # Identical consecutive steps within a single list.
        for (a_n, a_t), (b_n, b_t) in zip(steps, steps[1:]):
            if a_t == b_t and len(a_t) > 12:
                issues.append({'severity': 'warning', 'message': (
                    f'Duplicated consecutive step text in the instructions: "{a_t[:60]}". '
                    'Often layout damage from removing a block — verify the step list.')})
                break
    return issues


# Ingredients that indicate a genuine flavor identity — as opposed to the
# generic "Natural Flavors" / "Organic & Natural Flavors" phrasing every
# flavor on a shared-base line legitimately carries. Finding one of these in a
# SKU whose own flavor name does not suggest it is the actual signal a
# duplicate-statement match exists to surface — not the duplication itself,
# which is the EXPECTED case on a flavor line built from one base.
_NAMED_FLAVOR_INGREDIENTS = {
    'cocoa powder':  {'chocolate', 'cocoa', 'neapolitan', 'mocha', 'fudge', 'brownie', 'oreo'},
    'cocoa':         {'chocolate', 'cocoa', 'neapolitan', 'mocha', 'fudge', 'brownie', 'oreo'},
    'cinnamon':      {'cinnamon', 'snickerdoodle', 'churro', 'pumpkin', 'apple', 'horchata'},
    'peanut butter': {'peanut'},
    'almond butter': {'almond'},
    'cashew butter': {'cashew'},
    'strawberry':    {'strawberry', 'neapolitan'},
    'banana':        {'banana', 'monkey'},
    'blueberry':     {'blueberry'},
    'pumpkin':       {'pumpkin'},
    'maple':         {'maple'},
    'vanilla bean':  {'vanilla'},
    'coconut':       {'coconut'},
    'coffee':        {'coffee', 'mocha', 'latte', 'cafe', 'espresso'},
    'espresso':      {'coffee', 'mocha', 'latte', 'cafe', 'espresso'},
}


def _sku_flavor_name(fname: str) -> str:
    """A rough flavor-name string derived from the filename, for matching
    against _NAMED_FLAVOR_INGREDIENTS — lowercased, extension and common
    brand/format prefixes stripped, separators turned to spaces."""
    base = re.sub(r'\.[a-z0-9]+$', '', (fname or '').lower())
    base = re.sub(r'^(pd|prodough|why|plt|bef)[-_]*(btl|stk|bottle|stick)?[-_]*', '', base)
    return re.sub(r'[-_]+', ' ', base).strip()


def _named_flavor_mismatches(ingredients: list, flavor_name: str) -> list:
    """Named flavor-defining ingredients present in `ingredients` that
    `flavor_name` does not suggest. Order-preserving, de-duplicated."""
    out = []
    for ing in ingredients:
        for phrase, keywords in _NAMED_FLAVOR_INGREDIENTS.items():
            if phrase in ing and not any(kw in flavor_name for kw in keywords) and ing not in out:
                out.append(ing)
                break
    return out


# Ingredients often mistaken for an allergen source. Coconut is not one of
# them: FDA's food allergen guidance (Q&A, 5th ed., Jan 2025) removed it from
# the tree-nut list, and Lowry (12/3/2026) ruled the proof must never flag
# coconut, coconut milk powder, or coconut oil as a tree nut or allergen, and
# must never require a Contains statement for it. Nutmeg, shea, water chestnut,
# and butternut are still not tree nuts. Cocoa butter and coconut milk are not
# milk.
_ALLERGEN_LOOKALIKES = {
    'tree nut': r'\b(?:nutmeg|shea|water\s+chestnut|butternut)\b',
    'milk': r'\b(?:coconut\s+milk|cocoa\s+butter|lactic\s+acid|lactate|cream\s+of\s+tartar)\b',
    'wheat': r'\bbuckwheat\b',
    'egg': r'\beggplant\b',
}


_ALLERGEN_LABEL = {'tree nut': 'Tree Nuts', 'peanut': 'Peanuts', 'egg': 'Eggs'}

# Coconut, and the forms the labels actually print. Not a major allergen.
# FDA food allergen guidance, Jan 2025; Lowry, 12/3/2026.
_COCONUT_NOT_ALLERGEN = re.compile(
    r'coconuts?(?:\s+(?:milk|oil|cream|flour|water))?(?:\s+powder)?')


def _is_coconut_not_allergen(name: str) -> bool:
    """True when the whole phrase is coconut or a coconut ingredient, not a
    real tree nut that happens to share the letters."""
    n = re.sub(r'\s+', ' ', (name or '').strip().lower())
    return bool(n) and _COCONUT_NOT_ALLERGEN.fullmatch(n) is not None


def _allergen_label(a: str) -> str:
    return _ALLERGEN_LABEL.get(a, a.title())


def _allergen_profile(ingredients_raw: str, contains_statement) -> dict:
    """What one file says about allergens: {'items': {ingredient: [allergens
    its own name or sub-ingredients source]}, 'declared': [allergens on the
    Contains line], 'unsourced': [declared, but no ingredient sources it]}.
    None without an ingredient statement of at least three items."""
    items = {}
    for x in _split_ingredients(ingredients_raw or ''):
        name = _norm_ing(x)
        if name:
            items.setdefault(name, sorted(_ingredient_allergens(
                [p for p in re.split(r'[,;()\[\]]', x.lower()) if p.strip()])))
    if len(items) < 3:
        return None
    declared = []
    for part in re.split(r'[,;/&]|\band\b', re.sub(r'(?i)^\s*contains\s*:?', '', contains_statement or '')):
        c = _canonical_allergen(part)
        if c and c not in declared:
            declared.append(c)
    sourced = {a for v in items.values() for a in v}
    return {'items': items, 'declared': declared, 'unsourced': [a for a in declared if a not in sourced]}


def _check_declared_without_source(profile) -> list:
    """An allergen the Contains line declares that no ingredient accounts for.
    Run aa5b6042: Coconut Cream whey declares "Milk, Tree Nuts"; its only
    candidate is Coconut Milk Powder. Coconut is not a tree nut (FDA food
    allergen guidance, Jan 2025; Lowry, 12/3/2026), so that declaration has no
    source. The warning is about the Contains line, not about coconut. A
    question, not a verdict: the statement may have been read short, or the
    declaration may be wrong."""
    if not profile:
        return []
    return [{'severity': 'warning', 'message': (
        f'The Contains line declares {_allergen_label(a)}, but no ingredient in the statement is a '
        f'{a} source. Confirm the declaration against the formula: either an ingredient is missing '
        'from the statement or the allergen is declared in error.'
        + (' (Coconut is not a tree nut — FDA food allergen guidance, Jan 2025; Lowry, 12/3/2026.)'
           if a == 'tree nut' and any('coconut' in i for i in profile['items']) else ''))}
        for a in profile['unsourced']]


def _flag_allergen_consistency(results: list) -> None:
    """Two files in one run carrying the same ingredient and treating it
    differently on the Contains line -> a WARNING on each, naming the other
    file and the ingredient. Either the ingredient maps to an allergen one
    declares and the other does not, or one file declares an allergen that
    only a look-alike shared ingredient could account for. Coconut never
    qualifies: it is not a tree nut (FDA, Jan 2025; Lowry, 12/3/2026), so two
    files that share coconut milk powder do not get an allergen warning for
    it. Almond, cashew, and the other real tree nuts still do."""
    prof = []
    for res in results or []:
        snap = res.get('snapshot') or {}
        p = _allergen_profile(snap.get('ingredients_raw'),
                              (res.get('vision_allergens') or {}).get('contains_statement'))
        if p:
            prof.append((res, p))
    found = {}   # (filename, ingredient, allergen) -> [other filenames]
    for i in range(len(prof)):
        for j in range(i + 1, len(prof)):
            (ra, pa), (rb, pb) = prof[i], prof[j]
            if ra.get('filename') == rb.get('filename'):
                continue
            for ing in set(pa['items']) & set(pb['items']):
                cand = set(pa['items'][ing]) | set(pb['items'][ing])
                # An allergen a file declares with no source is attributed to
                # the shared ingredient only when that ingredient is a known
                # look-alike (nutmeg for a tree nut, not coconut — Lowry,
                # 12/3/2026) — not to every shared "Natural Flavors".
                for p_ in (pa, pb):
                    cand |= {a for a in p_['unsourced']
                             if re.search(_ALLERGEN_LOOKALIKES.get(a, r'(?!)'), ing)}
                for a in cand:
                    if (a in pa['declared']) != (a in pb['declared']):
                        for r, o in ((ra, rb), (rb, ra)):
                            found.setdefault((r.get('filename'), ing, a), []).append(o)
    by_name = {r.get('filename'): r for r, _ in prof}
    for (fname, ing, a), others in found.items():
        res = by_name[fname]
        mine = a in next(p for r, p in prof if r is res)['declared']
        names = ', '.join(dict.fromkeys(o.get('filename') for o in others))
        chk = res.setdefault('checks', {}).setdefault('fda', {'issues': [], 'notes': []})
        chk.setdefault('issues', []).append({'severity': 'warning', 'message': (
            f'Allergen declaration differs across this run for {ing.title()}: {fname} '
            f'{"declares" if mine else "does not declare"} {_allergen_label(a)}, while {names} '
            f'{"does not" if mine else "does"} — both carry {ing.title()}. A different declaration '
            'for the same ingredient is a question whichever side is right; confirm against the '
            'formula.')})
        _recount_result(res)


def _flag_duplicate_ingredients(results: list) -> None:
    """Check 7.4 — two distinct SKUs in the same batch with identical (or
    nearly identical) ingredient statements.

    On a flavor line built from one base where the flavor comes entirely from
    "Natural Flavors", identical statements are the EXPECTED case, not the
    exception — flagging every one as a WARNING produced 13 findings on one
    run, 12 of them the normal state of the product line. The actual signal is
    a NAMED flavor-defining ingredient (cocoa powder, ground cinnamon, a fruit
    powder, a nut butter) present in a SKU whose own flavor name does not
    suggest it — that stays a WARNING and names the ingredient. A shared
    statement whose only difference from a sibling is flavor-descriptor
    wording or ingredient order, with no such named-ingredient anomaly,
    downgrades to INFO.

    Order is part of the statement: ingredients are listed by predominance
    (21 CFR 101.4(a)(1)), so the same ingredients in a different order are a
    different formula, not a duplicate (run eccfd9c9: Toffee Cream and Double
    Chocolate, Cocoa Powder third in one and in the sub-2% group of the other,
    were reported "identical apart from ingredient order"). Only statements
    whose shared ingredients run in the same order are compared."""
    entries = []
    for res in results or []:
        snap = res.get('snapshot') or {}
        ings = snap.get('ingredients') or []
        if len(ings) >= 3:
            entries.append((res, ings))
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            res_a, a = entries[i]
            res_b, b = entries[j]
            if res_a.get('filename') == res_b.get('filename'):
                continue
            sa, sb = set(a), set(b)
            overlap = len(sa & sb) / max(1, len(sa | sb))
            if overlap < 0.92:
                continue
            # Same ingredients in a different order = a different formula.
            if [x for x in a if x in sb] != [x for x in b if x in sa]:
                continue
            detail = 'identical' if a == b else 'nearly identical'

            # The named-flavor check runs on what each SKU actually carries —
            # the question is whether THIS SKU's own flavor name explains
            # what's in ITS panel, not just what the two share.
            flavor_a = _sku_flavor_name(res_a.get('filename', ''))
            flavor_b = _sku_flavor_name(res_b.get('filename', ''))
            mismatch_a = _named_flavor_mismatches(a, flavor_a)
            mismatch_b = _named_flavor_mismatches(b, flavor_b)

            for res, other, flavor_self, mismatches_self, mismatches_other in (
                (res_a, res_b, flavor_a, mismatch_a, mismatch_b),
                (res_b, res_a, flavor_b, mismatch_b, mismatch_a),
            ):
                chk = res.setdefault('checks', {}).setdefault(
                    'ingredients', {'issues': [], 'notes': []})
                # The signal is an ingredient the SIBLING's flavor explains and
                # this one's does not: the statement was probably copied from
                # there. An ingredient neither flavor names (Coconut Milk
                # Powder, the fat and creamer base of the whole beef line) is a
                # functional ingredient, and asking whether it matches the
                # flavor name would fire on every one of them, forever.
                copied = [ing for ing in mismatches_self if ing not in mismatches_other]
                if copied:
                    for ing in copied:
                        chk.setdefault('issues', []).append({'severity': 'warning', 'message': (
                            f'{res.get("filename")} and {other.get("filename")} carry {detail} '
                            f'ingredient statements, both including {ing.title()}. {ing.title()} is '
                            f'expected in a flavor like {other.get("filename")}; confirm it belongs '
                            f'in this {flavor_self or "flavor"}.')})
                else:
                    chk.setdefault('issues', []).append({'severity': 'info', 'message': (
                        f'Ingredient statement is {detail} to {other.get("filename")}. Expected '
                        'on a flavor line built from one base where the difference is entirely '
                        'in "Natural Flavors" — no action needed unless the base itself should '
                        'differ.')})
                _recount_result(res)


# ── Check: Ingredient statement drift between revisions ───────────────────────

def _check_ingredient_drift(current: dict, prior: dict) -> dict:
    """Compare the current ingredient statement against the prior proofed version.
    Order changes and dropped descriptors are reported as questions, not verdicts —
    either the formula changed or one of the two statements is wrong."""
    issues, notes = [], []
    cur = (current or {}).get('ingredients') or []
    old = (prior or {}).get('ingredients') or []
    if not old:
        notes.append('No prior proofed version on file for this SKU — ingredient drift '
                     'comparison skipped (duplicate-across-flavors is still checked).')
        return {'issues': issues, 'notes': notes, 'compared': False}
    if not cur:
        notes.append('Could not read an ingredient statement to compare against the prior version.')
        return {'issues': issues, 'notes': notes, 'compared': False}
    # A baseline is only comparable when the same reader captured it.
    _cr = (current or {}).get('ingredients_reader') or {}
    _pr = (prior or {}).get('ingredients_reader') or {}
    if _cr and _pr != _cr:
        _desc = lambda r: (f'reader v{r.get("version")} ({r.get("source") or "unknown source"})'
                           if r else 'an unrecorded (older) reader')
        notes.append(
            f'Could not evaluate — the prior baseline was captured by {_desc(_pr)}, this read by '
            f'{_desc(_cr)}. A difference between them would describe the readers, not the '
            'artwork, so ingredient drift was not compared. This proof becomes the new baseline.')
        return {'issues': issues, 'notes': notes, 'compared': False}

    # 1. Headline order changes — an ingredient among the first three that moves.
    for i, ing in enumerate(old[:3]):
        if ing in cur:
            j = cur.index(ing)
            if abs(j - i) >= 2:
                issues.append({'severity': 'warning', 'message': (
                    f'Ingredient "{ing}" moved from #{i + 1} to #{j + 1} versus the prior '
                    'version. Ingredients are listed by weight — either the formula changed '
                    'or one of the two statements is wrong. Verify.')})

    # 2. Dropped descriptors — the same ingredient with one or more qualifying
    #    words removed anywhere in the name ("Organic Brown Rice Flour" → "Brown
    #    Rice Flour", "Non-Fat Dried Milk Powder" → "Non-Fat Milk Powder"). Match a
    #    current ingredient whose words are a proper subset of the prior's.
    cur_set = set(cur)
    cur_wordsets = [(c, set(c.split())) for c in cur]
    for oing in old:
        if oing in cur_set:
            continue
        ow = set(oing.split())
        best = None
        for c, cw in cur_wordsets:
            if cw and cw < ow and (best is None or len(cw) > len(best[1])):
                best = (c, cw)
        if best:
            dropped_words = ow - best[1]
            dropped = ' '.join(w for w in oing.split() if w in dropped_words)
            is_claim = 'organic' in dropped_words
            sev = 'critical' if is_claim else 'warning'
            issues.append({'severity': sev, 'message': (
                f'Descriptor "{dropped}" dropped: "{oing}" → "{best[0]}". '
                + ('A dropped "Organic" is either a lost claim or an unsupported one still '
                   'printing elsewhere on-pack — resolve before print.'
                   if is_claim else
                   'Either the ingredient changed or a qualifier was lost. Verify.'))})

    # 2b. An ingredient crossing the "less than 2%" line. Order is predominance
    #     (21 CFR 101.4(a)(1)); moving into or out of the sub-2% group is the
    #     boundary that means the amount changed materially. Only where both
    #     snapshots recorded the group (older baselines did not).
    if 'ingredients_minor_from' in (current or {}) and 'ingredients_minor_from' in (prior or {}):
        def _minor(lst, k, ing):
            return k is not None and lst.index(ing) >= k
        for ing in old:
            if ing in cur:
                was = _minor(old, prior['ingredients_minor_from'], ing)
                now = _minor(cur, current['ingredients_minor_from'], ing)
                if was != now:
                    issues.append({'severity': 'warning', 'message': (
                        f'"{ing}" moved {"into" if now else "out of"} the "contains less than 2% of" '
                        'group versus the prior proofed version. Ingredients are listed by '
                        'predominance — that is a formulation change, or one of the two statements '
                        'is wrong. Verify against the formula.')})

    # 3. Format change — introduction/removal of "contains less than 2% of".
    if bool(current.get('has_less_than_2pct')) != bool(prior.get('has_less_than_2pct')):
        added = current.get('has_less_than_2pct')
        notes.append(
            f'The "contains less than 2%" construction was {"added" if added else "removed"} '
            'versus the prior version — confirm the reformatting is intentional.')

    if not issues and not notes:
        notes.append('Ingredient statement matches the prior proofed version.')
    return {'issues': issues, 'notes': notes, 'compared': True}


# ── Check: Claims that lose substantiation ────────────────────────────────────

def _check_claims(current: dict, prior: dict = None) -> dict:
    """Structure/function claims, comparative nutrition language, and front callouts
    that quoted an NFP column dropped in the revision."""
    issues, notes = [], []
    cur = current or {}

    # 1. A front callout that quoted a now-removed second NFP column → CRITICAL.
    #    The prior panel had an extra column (e.g. "Protein Plus"); the revision is
    #    single-column and the front protein no longer matches the panel.
    if prior:
        fc = (cur.get('front_callout') or {}).get('protein_g')
        nfp = (cur.get('nfp') or {}).get('protein_g')
        prior_cols = prior.get('nfp_extra_columns') or []
        cur_cols = cur.get('nfp_extra_columns') or []
        dropped_cols = [c for c in prior_cols if c not in cur_cols]
        if fc is not None and nfp is not None and fc != nfp and dropped_cols:
            issues.append({'severity': 'critical', 'message': (
                f'Front callout "{fc}G Protein" no longer matches the NFP ({nfp}g). The prior '
                f'version had a second column ({", ".join(dropped_cols)}) that the revision '
                'dropped — the callout appears to quote that removed column and is now '
                'unsubstantiated. Requantify the callout against the single-column panel.')})

    # 2. Structure/function claims — surface for human labeling review (REVIEW,
    #    not a verdict). On a conventional food these must derive from nutritive value.
    sf = cur.get('structure_function_claims') or []
    if sf:
        issues.append({'severity': 'review', 'message': (
            'Structure/function claim(s) for labeling review (substantiation NOT checked by this '
            'tool): ' + '; '.join(f'"{c}"' for c in sf) + '. On a conventional food these must '
            'derive from nutritive value.')})

    # 3. DSHEA disclaimer (Check H) — flag for review, not as an error. It is
    #    required only on dietary supplements making structure/function claims;
    #    ProDough products are conventional foods, so it is not required here.
    if cur.get('dshea_disclaimer'):
        issues.append({'severity': 'review', 'message': (
            'DSHEA disclaimer present ("These statements have not been evaluated by the FDA…"). '
            'Required only on dietary SUPPLEMENTS making structure/function claims; it is not '
            'required on a conventional food. Confirm it belongs on this product.')})

    # 4. Comparative nutrition language — nutrient content claims with requirements.
    comp = cur.get('comparative_claims') or []
    for c in comp:
        issues.append({'severity': 'warning', 'message': (
            f'Comparative nutrition language detected: "{c}". A comparison ("more/extra/higher") '
            'is a nutrient content claim with its own FDA requirements (reference food, '
            'quantified difference). An unquantified prep suggestion is fine; a comparison is not.')})

    if not issues and not notes:
        notes.append('No structure/function, comparative, DSHEA, or dropped-column claim concerns detected.')
    return {'issues': issues, 'notes': notes}


# ── Check 3: Eyemark color ────────────────────────────────────────────────────
# Rule: eyemark MUST be solid black (#000000) or solid white (#FFFFFF).
# Any other color will cause unreliable photo-eye detection on the production line.

def _check_eyemark(img, is_film: bool = False, fname: str = '',
                   required_color: str = '', vision_eyemark: dict = None) -> dict:
    issues, notes = [], []

    if not is_film:
        notes.append(
            'Eyemark check skipped — not identified as film/rollstock. '
            'Include "stick", "sachet", "film", or "rollstock" in the filename to enable.'
        )
        return {'issues': issues, 'notes': notes, 'eyemark_color': None, 'skipped': True}

    # A required colour must be black or white to compare against. Anything else
    # is reported as unreadable — never echoed into a sentence that treats it as
    # a colour ("spec requires NA ... pure NA (#000000)", run 142db86d).
    _req_raw = (required_color or '').strip()
    if _req_raw and _req_raw.lower() not in ('black', 'white'):
        issues.append({'severity': 'review', 'message': (
            f'Could not evaluate — the master list\'s eyemark colour "{_req_raw}" is not black or '
            'white. Correct it in the master list (or mark it NA if this SKU carries no eyemark).')})
        return {'issues': issues, 'notes': notes, 'eyemark_color': None, 'status': 'NOT_RUN'}

    # Claude Vision is the authoritative source for the eyemark when it could read
    # one: the registration square is small and often the same size as (or smaller
    # than) the pixel-scan tile, so the heuristic below misses it and falls back to
    # WHITE. Vision identifies the solid corner square reliably.
    _ve = vision_eyemark or {}
    _ve_color = _ve.get('color') if _ve.get('color') in ('black', 'white') else None

    if img is None:
        if not _ve_color:
            issues.append({
                'severity': 'warning',
                'message': 'Image unavailable — eyemark color check could not be performed.',
            })
            return {'issues': issues, 'notes': notes, 'eyemark_color': None}
        # No pixels to scan, but vision identified the eyemark — decide from it.
        req = required_color.lower().strip() if required_color else ''
        if req and _ve_color != req:
            issues.append({
                'severity': 'critical',
                'message': (
                    f'Wrong eyemark color — detected {_ve_color.upper()} but spec requires '
                    f'{req.upper()}. The production line photo-eye sensor is calibrated for a '
                    f'{req.upper()} eyemark. Change the eyemark fill to pure {req.upper()} '
                    f'(#{"FFFFFF" if req == "white" else "000000"}) before going to press.'
                ),
            })
        else:
            notes.append(f'✔ {_ve_color.upper()} eyemark detected by vision — OK.')
        return {'issues': issues, 'notes': notes, 'eyemark_color': _ve_color, 'required_color': req}

    # The render sits on a white page with margins around the die cut. If we scan
    # the full image, the border strips are just white page background — so the
    # scan always reports WHITE and never reaches the artwork edge where the
    # eyemark actually lives. Crop to the non-white bounding box (the die cut)
    # first so the border scan sees the real artwork edges.
    if PIL_AVAILABLE:
        try:
            from PIL import ImageChops as _EMChops
            _emg = img.convert('L')
            _emdiff = _EMChops.difference(_emg, Image.new('L', img.size, 255))
            _embb = _emdiff.getbbox()
            if _embb:
                _empad = max(2, int(min(img.width, img.height) * 0.005))
                _embox = (
                    max(0, _embb[0] - _empad), max(0, _embb[1] - _empad),
                    min(img.width, _embb[2] + _empad), min(img.height, _embb[3] + _empad),
                )
                # Only crop if it meaningfully shrinks the frame (real margins present)
                if (_embox[2] - _embox[0]) < img.width * 0.95 or \
                   (_embox[3] - _embox[1]) < img.height * 0.95:
                    img = img.crop(_embox)
        except Exception:
            pass

    w, h = img.size

    # Detect barcode location so we can exclude it from the eyemark scan.
    # Barcode white spaces score identically to a solid white patch — we must
    # mask the barcode region or we'll always mis-detect it as the eyemark.
    _barcode_zones = []  # list of (x0, y0, x1, y1) exclusion rectangles
    if PYZBAR_AVAILABLE:
        try:
            _bc_decoded = _pyzbar_decode(img.convert('RGB'))
            for _bc in _bc_decoded:
                _r = _bc.rect
                _margin = max(30, int(min(w, h) * 0.06))
                _barcode_zones.append((
                    max(0,  _r.left  - _margin),
                    max(0,  _r.top   - _margin),
                    min(w,  _r.left  + _r.width  + _margin),
                    min(h,  _r.top   + _r.height + _margin),
                ))
        except Exception:
            pass

    def _in_barcode(xx, yy):
        """Return True if tile at (xx,yy) overlaps any barcode exclusion zone."""
        for zx0, zy0, zx1, zy1 in _barcode_zones:
            if xx < zx1 and xx + tw > zx0 and yy < zy1 and yy + tw > zy0:
                return True
        return False

    tw = max(25, int(min(w, h) * 0.055))   # tile side length
    bx = max(tw, int(w  * 0.16))            # left/right border scan depth
    by = max(tw, int(h  * 0.13))            # top/bottom border scan depth
    step = max(tw // 2, 12)

    gray = img.convert('L')
    best_black = 0   # best score for a solid-dark tile
    best_white = 0   # best score for a solid-light tile
    avg_luma = 128   # fallback for the "else" color description branch

    def _em_score(px):
        if len(px) < 4:
            return 0, None
        mn, mx = min(px), max(px)
        # Pixel range > 90 → mixed content (barcode, graphics) — not a solid eyemark
        if mx - mn > 90:
            return 0, None
        avg = sum(px) / len(px)
        uniformity = 1.0 - (mx - mn) / 90.0
        if avg < 45:
            return (1.0 - avg / 45.0) * uniformity, 'black'
        if avg > 210:
            return ((avg - 210.0) / 45.0) * uniformity, 'white'
        return 0, None

    def _scan_zone(x0, y0, x1, y1):
        nonlocal best_black, best_white, avg_luma
        for yy in range(y0, max(y0 + 1, y1 - tw + 1), step):
            for xx in range(x0, max(x0 + 1, x1 - tw + 1), step):
                px = list(gray.crop((xx, yy, min(xx + tw, x1), min(yy + tw, y1))).getdata())
                sc, col = _em_score(px)
                if col == 'black' and sc > best_black:
                    # Allow black anywhere — a striped barcode cannot produce a
                    # solid-black tile (bars+gaps exceed the range threshold), so a
                    # solid black square next to the barcode IS the eyemark, not the
                    # code. Excluding the barcode zone here was hiding eyemarks
                    # printed in the corner beside the UPC.
                    best_black = sc
                    avg_luma = sum(px) / max(1, len(px))
                elif col == 'white' and sc > best_white:
                    # White spaces between barcode bars score like a solid white
                    # patch — only here do we need the barcode exclusion.
                    if _in_barcode(xx, yy):
                        continue
                    best_white = sc

    _scan_zone(0,       0,       w,      by)       # top strip
    _scan_zone(0,       h - by,  w,      h)        # bottom strip
    _scan_zone(0,       0,       bx,     h)        # left strip
    _scan_zone(w - bx,  0,       w,      h)        # right strip

    # Asymmetric decision: solid dark patches in the artwork border are rare and
    # almost always intentional (eyemark, crop mark). White regions are common
    # (paper background, NFP label). Prefer black; only report white if there is
    # no dark candidate at all and the white signal is very strong.
    if best_black >= 0.20:
        eyemark_color = 'black'
    elif best_white >= 0.85 and best_black < 0.10:
        eyemark_color = 'white'
    else:
        eyemark_color = 'none'

    # Vision wins when it identified a clear black/white eyemark — the pixel scan
    # cannot reliably catch a registration square smaller than its tile.
    if _ve_color:
        eyemark_color = _ve_color
        notes.append(f'Eyemark color read by vision: {_ve_color.upper()}.')

    req = required_color.lower().strip() if required_color else ''

    if eyemark_color in ('black', 'white'):
        if req and eyemark_color != req:
            # Detected color doesn't match what the spec requires
            issues.append({
                'severity': 'critical',
                'message': (
                    f'Wrong eyemark color — detected {eyemark_color.upper()} '
                    f'but spec requires {req.upper()}. '
                    f'The production line photo-eye sensor is calibrated for a {req.upper()} eyemark. '
                    f'Change the eyemark fill to pure {req.upper()} (#{"FFFFFF" if req=="white" else "000000"}) '
                    'before going to press.'
                ),
            })
        else:
            notes.append(
                f'✔ {eyemark_color.upper()} eyemark detected — OK. '
                'Solid eyemark provides reliable photo-eye detection.'
            )
    else:
        # Describe the actual color so the designer knows exactly what to fix
        if avg_luma < 85:
            color_desc = f'dark grey or a dark color (avg brightness {avg_luma:.0f}/255)'
        elif avg_luma < 170:
            color_desc = f'medium grey or a spot color (avg brightness {avg_luma:.0f}/255)'
        else:
            color_desc = f'light grey or a light color (avg brightness {avg_luma:.0f}/255)'

        issues.append({
            'severity': 'critical',
            'message': (
                f'Eyemark is not solid black or solid white — detected as {color_desc}. '
                'The production line photo-eye sensor requires a solid BLACK (#000000) '
                'or solid WHITE (#FFFFFF) eyemark. A colored or grey eyemark WILL cause '
                'missed or false triggers on the bagger/sealer. '
                'Change the eyemark to pure black or pure white before going to press.'
            ),
        })

    return {'issues': issues, 'notes': notes, 'eyemark_color': eyemark_color, 'required_color': req}


# ── Check 4: Spelling / brand name ───────────────────────────────────────────

_MISSPELLINGS = {
    # Only check for the space variant — OCR can't reliably read the ® symbol
    # from outlined-text PDFs, so the (?!®) check produces constant false positives.
    r'pro\s+dough':              'ProDough (should be one word, no space)',
    r'\bcheescake\b':            'cheesecake',
    r'\bbanna\b':                'banana',
    r'\bchoclate\b':             'chocolate',
    r'\bvanila\b':               'vanilla',
    r'\bcarmel\b':               'caramel',
    r'\bcinamon\b':              'cinnamon',
    r'\bstrwberry\b':            'strawberry',
    r'\brasberry\b':             'raspberry',
    r'\braspbery\b':             'raspberry',
    r'\bprotien\b':              'protein',
    r'\bingrediant\b':           'ingredient',
    r'\bartifical\b':            'artificial',
    r'\bnatrual\b':              'natural',
    r'\bexellent\b':             'excellent',
    r'\bnutrional\b':            'nutritional',
}


def _check_spelling(ocr_text: str, fname: str) -> dict:
    issues, notes = [], []

    for pattern, correction in _MISSPELLINGS.items():
        if re.search(pattern, ocr_text, re.IGNORECASE):
            issues.append({
                'severity': 'warning',
                'message': (
                    f'Possible misspelling detected → should be "{correction}". '
                    'OCR on outlined-text PDFs can produce false positives; verify on the actual artwork file.'
                ),
            })

    if re.search(r'\bflavour\b', ocr_text, re.IGNORECASE):
        notes.append('UK spelling "flavour" detected. US market labels should use "flavor".')

    notes.append(
        'ProDough® wordmark check: verify capital P, capital D, no space, and the ® symbol appear correctly. '
        'Social handles (@prodoughshop) and website URLs (prodoughshop.com) are excluded from this check.'
    )

    _tl_spell = ocr_text.lower()
    _brand_found = bool(re.search(r'\bprodough\b', _tl_spell))
    return {'issues': issues, 'notes': notes, 'brand_found': _brand_found}


# Legitimate lower->upper inside a word: pH, McIntosh / MacX surnames.
_CAMEL_OK = re.compile(r'^(?:pH|Mc[A-Z]\w*|Mac[A-Z]\w*)$')
# Units a number legitimately runs into: 20mg, 5g, 1st.
_NUM_UNIT_OK = re.compile(r'\d(?:mg|mcg|g|kg|iu|oz|ml|st|nd|rd|th)\b', re.I)
_SPACING_RULES = (
    (lambda t: re.search(r'[a-z][A-Z]', t) and not _CAMEL_OK.match(t.strip(',.;:()')),
     'no space between words'),
    (lambda t: re.search(r',(?=[A-Za-z(])', t), 'no space after the comma'),
    (lambda t: re.search(r'\w&|&\w', t), 'no space at the "&"'),
    (lambda t: re.search(r'[a-z]\d', t)
     or (re.search(r'\d[A-Za-z]{2,}', t) and not _NUM_UNIT_OK.search(t)), 'no space between number and word'),
    (lambda t: re.search(r'\)[A-Za-z]', t), 'no space after the bracket'),
)


def _ingredient_whitespace_issues(statement: str) -> list:
    """Missing spaces in the ingredient statement, as printed: two words run
    together ("SteviaLeaf"), a comma with no space after it ("Powder,Himalayan"),
    a glued "&" ("A& Reb M"), a number run into a word ("Amylase300", "300DU",
    "2percent"), a character straight after a bracket ("ALU)v"). One WARNING
    listing every instance. `statement` must be a verbatim read, one printed
    line per line: a token is never joined across a line break."""
    if not statement:
        return []
    found = []
    for line in statement.split('\n'):
        for tok in line.split():
            for test, why in _SPACING_RULES:
                if test(tok):
                    found.append(f'"{tok.rstrip(",.;")}" ({why})')
                    break
    if not found:
        return []
    return [{'severity': 'warning', 'message': (
        'Ingredient statement spacing: ' + '; '.join(dict.fromkeys(found)) + '. Read from the '
        'statement copied character for character from the back panel — confirm on the artwork '
        'and correct before print.')}]


# ── Generic brand spelling check ─────────────────────────────────────────────

# Generic food misspellings — same as _MISSPELLINGS but without ProDough-specific patterns
_GENERIC_MISSPELLINGS = {
    r'\bcheescake\b':  'cheesecake',
    r'\bbanna\b':      'banana',
    r'\bchoclate\b':   'chocolate',
    r'\bvanila\b':     'vanilla',
    r'\bcarmel\b':     'caramel',
    r'\bcinamon\b':    'cinnamon',
    r'\bstrwberry\b':  'strawberry',
    r'\brasberry\b':   'raspberry',
    r'\braspbery\b':   'raspberry',
    r'\bprotien\b':    'protein',
    r'\bingrediant\b': 'ingredient',
    r'\bartifical\b':  'artificial',
    r'\bnatrual\b':    'natural',
    r'\bexellent\b':   'excellent',
    r'\bnutrional\b':  'nutritional',
}


def _check_spelling_generic(ocr_text: str, brand_name: str) -> dict:
    issues, notes = [], []

    for pattern, correction in _GENERIC_MISSPELLINGS.items():
        if re.search(pattern, ocr_text, re.IGNORECASE):
            issues.append({
                'severity': 'warning',
                'message': (
                    f'Possible misspelling detected → should be "{correction}". '
                    'OCR on outlined-text PDFs can produce false positives; verify on the actual artwork file.'
                ),
            })

    if re.search(r'\bflavour\b', ocr_text, re.IGNORECASE):
        notes.append('UK spelling "flavour" detected. US market labels should use "flavor".')

    if brand_name:
        notes.append(
            f"verify brand name '{brand_name}' is spelled correctly throughout"
        )

    return {'issues': issues, 'notes': notes}


# ── Module-level FDA regex (shared between _check_fda and _check_fda_light) ───

# Primary disclaimer pattern (well-formatted text)
_DISCLAIMER_RE = re.compile(
    r'(?:this\s+)?statement[s]?\s+ha(?:s|ve)\s+not\s+been\s+evaluated'
    r'.{0,400}?'
    r'not\s+intended\s+to\s+diagnose.{0,120}disease',
    re.IGNORECASE | re.DOTALL,
)
# Fallback: catch OCR-garbled disclaimer — the second sentence alone is distinctive
_DISCLAIMER_TAIL_RE = re.compile(
    r'not\s+intended\s+to\s+diagnose[,.]?\s*treat[,.]?\s*cure[,.]?\s*'
    r'(?:or\s+)?prevent\s+any\s+disease',
    re.IGNORECASE | re.DOTALL,
)

# ── Check 5: FDA compliance ───────────────────────────────────────────────────

_DISEASE_CLAIM_PATTERNS = [
    # Negative lookahead blocks the FDA disclaimer "treat, cure, or prevent any disease"
    # (where "treat" is immediately followed by ", cure" or ", or prevent")
    (r'\btreat[s]?\b(?!\s*[,;.]?\s*(?:cure|prevent|or\s+prevent)).{0,40}(?:disease|disorder|condition|syndrome)',
     'disease treatment claim — prohibited on food/supplement labels without FDA approval'),
    # "cure" in the disclaimer is always followed by ", or prevent" — exclude that
    (r'\bcure[s]?\b(?!\s*[,;.]?\s*(?:or\s+)?prevent).{0,40}(?:disease|disorder|cancer|diabetes)',
     'disease cure claim — prohibited without FDA approval'),
    # Only match specific named diseases, not "any disease" (the disclaimer wording)
    (r'\bprevent[s]?\b.{0,30}(?:cancer\b|diabetes\b|heart\s+disease\b|stroke\b)',
     'disease prevention claim — prohibited without FDA approval (or an approved health claim)'),
    (r'lower[s]?\s+(?:your\s+)?cholesterol\b',
     '"lowers cholesterol" — authorized health claim requiring specific FDA-approved language (21 CFR 101.75)'),
    (r'reduc[es]+\s+.{0,20}risk\s+of\s+(?:cancer|diabetes|heart|stroke)',
     'disease risk-reduction claim — requires an FDA-approved health claim (21 CFR 101.14)'),
    # "diagnose" in the disclaimer is always followed by ", treat" — exclude that
    (r'\bdiagnose[s]?\b(?!\s*[,;.]?\s*(?:treat|cure|prevent)).{0,30}(?:disease|disorder)',
     'diagnostic claim — prohibited on food/supplement labels'),
]

_SF_CLAIM_PATTERNS = [
    r'supports?\s+(muscle|digestion|immunity|gut\s+health|joint|bone|brain|cognitive|energy|weight\s+management)',
    r'promotes?\s+(muscle|recovery|digestion|immunity|gut|joint|bone|brain|lean\s+muscle)',
    r'helps?\s+maintain\s+(muscle|energy|immunity|weight|gut)',
    r'improves?\s+(recovery|performance|endurance|strength|focus)',
    r'boosts?\s+(metabolism|energy|immunity|performance|focus)',
    r'enhances?\s+(performance|recovery|endurance)',
]


def _ocr_is_sparse(ocr_text: str) -> bool:
    # Count only purely alphabetic tokens of ≥4 chars — actual English words.
    # Rejects OCR garbage like "L-]", "2le=223|0", "S|Pac|ek", "ZZ", "[3022".
    real_words = [w for w in ocr_text.split() if re.match(r'^[A-Za-z]{4,}$', w)]
    return len(real_words) < 40


def _ocr_lacks_nutrition(ocr_text: str) -> bool:
    """True when the nutrition content did NOT come through OCR readably.

    Catches two failure modes that both warrant the Claude Vision fallback:
      • outlined-text PDFs → Tesseract returns garbage, no anchors present
      • reverse/mirror-printed film → readable but backwards words, anchors absent
    When fewer than 2 nutrition anchor words appear, the panel/callouts didn't
    read and we should escalate to vision OCR.
    """
    tl = ocr_text.lower()
    anchors = [
        'calorie', 'nutrition facts', 'supplement facts', 'protein',
        'serving size', 'servings per', 'total fat', 'added sugar',
        'ingredient', 'amount per',
    ]
    hits = sum(1 for a in anchors if a in tl)
    return hits < 2


def _ocr_needs_vision(combined_text: str, front_text: str = '') -> bool:
    """Decide whether to escalate to Claude Vision for nutrition extraction.

    Anchor WORDS reading is not enough — Check 2 needs the actual numeric
    VALUES from both panels. On these designs the front-callout badges are
    circular outlined graphics that Tesseract never reads, and the NFP values
    are frequently outlined too. We escalate unless Tesseract already produced
    a complete numeric read of BOTH panels:
        • NFP:   "Calories 130" + "Protein 26g"   (label-before-value)
        • Front: "130 ... Calories" + "25g ... Protein" (badge: value-first)
    Missing any of the four → run vision. Also escalates on the no-anchor
    outlined / mirror-printed case (lacks nutrition entirely).
    """
    if _ocr_lacks_nutrition(combined_text):
        return True
    tl = combined_text.lower()
    nfp_cal  = re.search(r'calories?\s+\d{2,3}\b', tl)
    nfp_prot = re.search(r'protein\s+\d{1,2}\s*g\b', tl)
    fl = (front_text or combined_text).lower()
    # Front badge: a number followed (within a few chars / next line) by the label
    front_cal  = re.search(r'\b\d{2,3}\b[^a-z0-9]{0,12}cal(?:ories?)?', fl)
    front_prot = re.search(r'\b\d{1,2}\s*g?\b[^a-z0-9]{0,12}protein', fl)
    return not (nfp_cal and nfp_prot and front_cal and front_prot)


# FALCPA major allergens (incl. sesame, FASTER Act) -> the words that declare
# each one in a "Contains:" line.
_FALCPA_SYNONYMS = {
    'milk': ('milk', 'dairy', 'whey', 'casein'),
    'egg': ('egg',),
    'wheat': ('wheat',),
    'soy': ('soy',),
    'peanut': ('peanut',),
    # Not coconut, coconut milk, coconut milk powder, or coconut oil. FDA's
    # food allergen guidance (Q&A, 5th ed., Jan 2025) removed coconut from the
    # tree-nut list. Lowry, 12/3/2026: never flag those as a tree nut or
    # allergen, and never require a Contains statement for them. Almond,
    # cashew, and the other tree nuts still declare as tree nut.
    'tree nut': ('tree nut', 'almond', 'cashew', 'walnut', 'pecan', 'hazelnut', 'pistachio',
                 'macadamia'),
    'fish': ('fish',),
    'shellfish': ('shellfish', 'crustacean', 'shrimp', 'crab', 'lobster'),
    'sesame': ('sesame',),
}


# ── Allergen presence: ingredient statement only, by source ──────────────────
# FALCPA keys on an ingredient's SOURCE, and the source is usually the
# modifier: wheat flour, whey protein isolate, soy lecithin, almond flour. So a
# source word anywhere in an ingredient name counts — except in compounds where
# that word names something else. "Coconut milk" is coconut, "cocoa butter" is
# cocoa, "peanut butter" is peanut (not milk). Those are rewritten to their real
# source before matching.
_ALLERGEN_SOURCE_TERMS = {
    'milk':      r'\b(?:milk|buttermilk|whey|caseins?|caseinates?|lactose|lactalbumin|butter(?:fat|milk)?|'
                 r'cream|cheeses?|yog(?:h)?urt|ghee|curds?|dairy)\b',
    'egg':       r'\b(?:eggs?|albumin|albumen|ovalbumin|meringue)\b',
    'wheat':     r'\b(?:wheat|durum|semolina|spelt|farina|farro|einkorn|kamut|triticale)\b',
    'soy':       r'\b(?:soy|soya|soybeans?|edamame|tofu)\b',
    'peanut':    r'\b(?:peanuts?|groundnuts?)\b',
    # Coconut, coconut milk powder, and coconut oil are not tree nuts
    # (FDA food allergen guidance, Jan 2025; Lowry, 12/3/2026).
    'tree nut':  r'\b(?:almonds?|cashews?|walnuts?|pecans?|hazelnuts?|filberts?|pistachios?|'
                 r'macadamias?|brazil\s+nuts?|pine\s+nuts?|tree\s+nuts?)\b',
    'fish':      r'\b(?:fish|anchov(?:y|ies)|salmon|tuna|pollock|cod|tilapia|sardines?|mackerel)\b',
    'shellfish': r'\b(?:shellfish|crustaceans?|shrimp|crab|lobster|prawns?|crayfish|crawfish)\b',
    'sesame':    r'\b(?:sesame|tahini)\b',
}
# Compound -> what it really is, applied before matching.
_ALLERGEN_FALSE_FRIENDS = (
    (r'\b(coconut|oat|rice|hemp|pea|flax)\s+(?:milk|cream|beverage)\b', r'\1'),
    (r'\b(almond|cashew|soy|peanut)\s+(?:milk|butter|cream|beverage)\b', r'\1'),
    (r'\b(cocoa|cacao|shea|apple|nut|seed|sunflower)\s+butter\b', r'\1'),
    (r'\bcream\s+of\s+tartar\b', 'tartar'),
    (r'\b(?:dairy|milk|egg|gluten|soy|nut)[\s-]+free\b', ''),
    (r'\blactase\b', 'enzyme'),           # a microbial enzyme, not a milk ingredient
    (r'\blact(?:ase|ose)\s*\d+\s*alu\b', 'enzyme'),  # OCR of "Lactase 20 ALU"
)

# "Ingredients:" — or the word opening a line, when OCR drops the colon. Not
# "All Natural Ingredients" in a claim line.
_INGREDIENTS_START = re.compile(r'\bingredients?\s*[:;]\s*|^[ \t]*ingredients?\b[ \t]*\.?[ \t]*', re.I | re.M)
# Where an ingredient statement ends. "Contains less than 2% of:" is INSIDE the
# statement; "Contains: Milk" and everything after it are not.
_INGREDIENTS_END = re.compile(
    r'\bcontains?\b(?!\s+(?:less|\d|<|up\s+to|2%))|\bmay\s+(?:also\s+)?contain|\ballergen|'
    r'\b(?:manufactured|distributed|produced|packed|made)\s+(?:in|by|for|on)\b|'
    r'\b(?:nutrition|supplement)\s+facts\b|\bdirections?\b|\bstep\s*\d|\bstore\b|\bstorage\b|'
    r'\bbest\s+(?:by|before)\b|\bnet\s+wt\b|\bkeep\b|\bthese\s+statements\b|'
    r'\.(?=\s|$)(?<!\d\.)', re.I)
# A wrapped ingredient line nearly always carries a comma, bracket, colon or %;
# six or more words with none of them is prose — the brand paragraph that sits
# under the statement on the bottle back panels (run 142db86d, Double
# Chocolate: the baseline had swept it in as part of the last ingredient).
_PROSE_LINE = re.compile(r'^(?!.*[,():;%\[\]])\s*(?:\S+\s+){5,}\S+\s*$')


def _ingredient_statements(text: str) -> list:
    """The raw text of each ingredient statement on the label, located once —
    used by the allergen scan and the revision snapshot alike, so neither can
    read prep copy, advisories or marketing paragraphs as ingredients."""
    out = []
    for m in _INGREDIENTS_START.finditer(text or ''):
        body = text[m.end(): m.end() + 1200]
        e = _INGREDIENTS_END.search(body)
        body = body[:e.start()] if e else body
        kept = []
        for i, line in enumerate(body.split('\n')):
            if i and line.strip() and _PROSE_LINE.match(line):
                break
            kept.append(line)
        stmt = re.sub(r'\s+', ' ', ' '.join(kept)).strip(' .')
        if stmt:
            out.append(stmt)
    return out


def _ingredient_list(text: str) -> list:
    """The individual ingredients named in the label's ingredient statement(s),
    lower-cased, sub-ingredients split out. Empty when no statement is found —
    the caller must then say the scan did not run, not report no allergens."""
    out = []
    for body in _ingredient_statements(text):
        for part in re.split(r'[,;()\[\]]|\band\b|&', body.lower()):
            part = re.sub(r'^\s*(?:contains\s+)?(?:less\s+than\s+\d+\s*(?:%|percent\b)|\d+\s*(?:%|percent\b)'
                          r'\s+or\s+less)(?:\s+of)?(?:\s+each\s+of)?(?:\s+the\s+following)?\s*:?\s*', '', part)
            part = re.sub(r'\s+', ' ', part).strip(' .:*-')
            if part:
                out.append(part)
    return out


def _ingredient_allergens(ingredients: list) -> dict:
    """{allergen: the ingredient that names its source} for ingredient names."""
    hits = {}
    for ing in ingredients or []:
        src = ing
        for pat, repl in _ALLERGEN_FALSE_FRIENDS:
            src = re.sub(pat, repl, src)
        for allergen, pat in _ALLERGEN_SOURCE_TERMS.items():
            if allergen not in hits and re.search(pat, src):
                hits[allergen] = ing
    return hits


def _canonical_allergen(name: str):
    n = (name or '').strip().lower()
    for canon, words in _FALCPA_SYNONYMS.items():
        if any(w in n for w in words):
            return canon
    return None


def _approved_allergens(approved: dict) -> list:
    """The FALCPA allergens the approved panel of record declares, canonical
    names, in order. Accepts a list (panel['allergens']) or the record's
    allergen_statement text."""
    if not approved:
        return []
    panel = approved.get('panel') or {}
    raw = panel.get('allergens') or approved.get('allergens')
    if isinstance(raw, str):
        raw = re.split(r'[,;/&]|\band\b', re.sub(r'(?i)^\s*contains\s*:?', '', raw))
    if not raw:
        stmt = panel.get('allergen_statement') or ''
        raw = re.split(r'[,;/&]|\band\b', re.sub(r'(?i)^\s*contains\s*:?', '', stmt)) if stmt else []
    out = []
    for item in raw or []:
        c = _canonical_allergen(str(item))
        if c and c not in out:
            out.append(c)
    return out


def _check_contains_vs_approved(contains_statement, approved: dict, label_text: str = '') -> list:
    """Every allergen the APPROVED record declares must be declared in the
    artwork's own "Contains:" line. A missing FALCPA allergen is the
    highest-consequence defect this tool exists to catch, and the artwork can
    be internally consistent (no wheat in its Contains line, no wheat it can
    see in its ingredients) while the formula of record says otherwise — only
    a source of truth outside the artwork catches that. Read the artwork side
    from vision's structured Contains line, falling back to the label text."""
    declared = _approved_allergens(approved)
    if not declared:
        return []
    stmt = (contains_statement or '').strip()
    if not stmt:
        # The declaration, not the first "contains" in the text: ingredient
        # lists say "contains less than 2% of: ...", which read as a Contains
        # line declaring no allergens and flagged every approved one missing.
        # Take the first "Contains" that names an allergen; failing that, the
        # first one written as a declaration ("Contains:").
        _cands = [(m.group(2).strip(), m.group(1) is not None)
                  for m in re.finditer(r'\bcontains\s*([:\-])?\s*([^\n.]{2,120})', label_text or '', re.I)
                  if not re.match(r'(?i)less\s+than\b', m.group(2).strip())]
        _named = [t for t, _ in _cands
                  if any(_canonical_allergen(p) for p in re.split(r'[,;/&]|\band\b', t))]
        _declared = [t for t, colon in _cands if colon]
        stmt = (_named or _declared or [''])[0]
    if not stmt:
        return [{'severity': 'review', 'message': (
            'The approved record declares ' + ', '.join(a.title() for a in declared) + ', but no '
            '"Contains:" line could be read from the artwork to verify it — check the allergen '
            'declaration manually.')}]
    on_artwork = {_canonical_allergen(p) for p in re.split(r'[,;/&]|\band\b', stmt)} - {None}
    missing = [a for a in declared if a not in on_artwork]
    return [{'severity': 'critical', 'message': (
        f'Allergen missing from the "Contains:" line — the approved record declares {a.title()}, '
        f'but the artwork reads "Contains: {stmt}". Every FALCPA allergen in the formula must be '
        'declared on the label (21 U.S.C. 343(w)).')} for a in missing]


def _check_fda(ocr_text: str, fname: str, vision_allergens: dict = None) -> dict:
    issues, notes = [], []
    tl = ocr_text.lower()

    # Claude Vision structured allergen read (set when Tesseract couldn't parse
    # outlined / reverse-printed art). Authoritative when present.
    _va = vision_allergens or {}
    _va_contains = (_va.get('contains_statement') or '').strip()
    _va_detected = [str(x).lower() for x in (_va.get('detected') or [])]

    # A product with a Nutrition Facts panel is a conventional food, not a dietary
    # supplement — the 21 CFR 101.93 structure/function disclaimer requirement does
    # not apply to it. Only treat as a supplement when "Supplement Facts" appears
    # and "Nutrition Facts" does not (avoids a false S/F-disclaimer critical when
    # vision/OCR text happens to mention both).
    is_supplement = 'supplement facts' in tl and 'nutrition facts' not in tl
    sparse = _ocr_is_sparse(ocr_text)

    if sparse:
        notes.append(
            'Low OCR yield — this PDF likely uses text converted to outlines (standard for print-ready files). '
            'The absence-based checks below (NFP, ingredients, allergens, manufacturer info) cannot be reliably '
            'automated on outlined-text PDFs. Use the Manual Review page to zoom in and verify each element '
            'directly on the rendered artwork image.'
        )

    # ── Required label elements (absence-based — unreliable on outlined PDFs) ─
    # Only flag these if OCR has meaningful yield; otherwise they are noise.

    # Initialize here so they're always defined — used inside the 'if not sparse' block below
    _has_nfp_text    = False
    _has_nfp_numbers = False
    _nfp_row_hits    = 0

    if not sparse:
        # NFP: accept explicit text OR numerical signals that only appear inside an NFP
        # (calories + protein both present → panel almost certainly exists even if
        #  "Nutrition Facts" header text was outlined and OCR-unreadable)
        _has_nfp_text    = 'nutrition facts' in tl or 'supplement facts' in tl
        # Either word alone is strong signal — outlined text often drops the "Facts" header
        # but OCR still reads nutritional values / row labels from the panel
        _has_nfp_numbers = (
            bool(re.search(r'\bcalories?\b', tl)) or
            bool(re.search(r'\bprotein\b', tl))
        )
        # Any single typical NFP row label is sufficient evidence the panel exists
        _nfp_row_signals = [r'\btotal\s*fat\b', r'\bsodium\b', r'\bcarbohydrate\b',
                            r'\bdietary\s*fiber\b', r'\b%\s*dv\b', r'%\s*daily\s*value',
                            r'\bserving\s*size\b', r'\bservings?\s*per\b',
                            r'\btotal\s*carb\b', r'\bsaturated\s*fat\b',
                            r'\btrans\s*fat\b', r'\bcholesterol\b', r'\bsugars?\b']
        _nfp_row_hits = sum(1 for p in _nfp_row_signals if re.search(p, tl))
        if not _has_nfp_text and not _has_nfp_numbers and _nfp_row_hits == 0:
            issues.append({
                'severity': 'warning',
                'message': (
                    'Nutrition Facts (or Supplement Facts) panel not detected via OCR. '
                    'Required on all packaged food and dietary supplement labels (21 CFR 101.9 / 101.36). '
                    'Verify manually on the actual artwork.'
                ),
            })

        # Ingredients: accept explicit label OR common ingredient words that only
        # appear inside an ingredient declaration on a food label
        _ingredient_signals = [
            r'\bingredient',
            r'\bwhey\b', r'\blecithin\b', r'\bstevia\b', r'\bsucralose\b',
            r'\bsunflower\b', r'\bcitric\s+acid\b', r'\bxanthan\b',
            r'\bnatural\s+flavor', r'\bartificial\s+flavor',
            r'\bmilk\s+powder\b', r'\bnon.fat\s+milk\b', r'\bskim\s+milk\b',
            r'\bcocoa\b', r'\bpotassium\b', r'\bvitamin\b',
            r'\bprotein\s+isolate\b', r'\bprotein\s+concentrate\b',
            r'\bmct\s+oil\b', r'\bguar\s+gum\b', r'\bsea\s+salt\b',
            r'\bmonk\s+fruit\b', r'\bstevia\s+leaf\b', r'\bcoconut\s+(milk|powder|flour|oil)\b',
            r'\bcinnamon\b', r'\btumeric\b|\bturmeric\b',
            r'\bless\s+than\s+\d', r'\bcontains\s+less\s+than\b',
        ]
        _has_ingredients = any(re.search(p, tl) for p in _ingredient_signals)
        # Suppress the absence warning when the NFP is detected — on multi-panel flat
        # layouts (pouches, bags) the ingredient text is often outlined or positioned
        # outside the OCR region, but if we can read the NFP the ingredient list is
        # almost certainly present. A missing ingredient panel is a visual defect that
        # human review catches immediately.
        _nfp_found = _has_nfp_text or _has_nfp_numbers or _nfp_row_hits >= 2
        if not _has_ingredients and not _nfp_found:
            issues.append({
                'severity': 'warning',
                'message': (
                    'Ingredient list not detected via OCR. '
                    'Required on virtually all packaged food labels (21 CFR 101.4). '
                    'Verify manually on the actual artwork.'
                ),
            })
    else:
        # Collapsed note for sparse OCR — avoid flooding the report with absence warnings
        notes.append(
            'Required label elements (NFP, ingredients, allergens, manufacturer info, net weight) '
            'could not be verified via OCR due to outlined text. '
            'Verify each of these is present and correctly formatted directly on the artwork file.'
        )

    # ── Allergen declaration ───────────────────────────────────────────────────
    # "Contains:" is the FALCPA-required declaration. "Allergy Warning" / "may contain"
    # are voluntary cross-contact advisories — they do NOT satisfy the FALCPA requirement.
    # Require "contains" immediately followed by a known allergen word so that
    # ingredient phrases like "contains less than 2% of..." don't give false passes.
    _ALLERGEN_WORDS = (
        r'milk|dairy|whey|wheat|peanut|soy|egg|fish|shellfish|'
        r'tree\s*nut|sesame|almond|cashew|walnut|pecan|hazelnut|pistachio|macadamia'
    )
    # Primary: standard "Contains: [allergen]" — accept colon, semicolon, comma, dash, or nothing
    # (OCR commonly misreads colons as semicolons or drops them entirely)
    has_contains_stmt = bool(re.search(
        r'\bcontains?\s*[:.;,\-]?\s*(?:' + _ALLERGEN_WORDS + r')', tl
    ))
    # Fallback 1: "contains" within 6 non-letter characters of allergen word —
    # catches OCR artifacts like "contains|milk", "contains—milk", stray glyphs, etc.
    if not has_contains_stmt:
        has_contains_stmt = bool(re.search(
            r'\bcontains?[^a-z]{0,6}(?:' + _ALLERGEN_WORDS + r')', tl
        ))
    # Fallback 2: match "ontains: [allergen]" (without leading "C") —
    # multi-column label layouts cause Tesseract to corrupt the "C" in "Contains"
    # with adjacent NFP column text (e.g., OCR reads "r|30 ontains: Milk")
    if not has_contains_stmt:
        has_contains_stmt = bool(re.search(
            r'\bontains?\s*[:.;,\-]?\s*(?:' + _ALLERGEN_WORDS + r')', tl
        ))
    has_advisory = bool(re.search(
        r'\ballergy\b|\ballergen\b|allergy\s+info|allergy\s+warning|may\s+contain', tl
    ))

    fname_tl = fname.lower() + ' ' + tl

    # Filename-based product-type signals (primary: filename is authoritative for product type)
    # Product-type signals come from the FILENAME only. Read from the label text,
    # an ingredient made the file "a tree-nut product", and Fallback 5 then took
    # the allergen's presence as proof a Contains line existed — so an
    # undeclared almond was never flagged.
    is_whey_product     = bool(re.search(r'\bwhey\b', fname.lower()))
    is_non_dairy_milk   = bool(re.search(  # only suppresses the milk-specific check
        r'\bbeef\b|\bcollagen\b|\bbovine\b|\bplant\b|\bpea\s+protein\b|\brice\s+protein\b|\bvegan\b',
        fname_tl))
    is_wheat_product    = bool(re.search(r'\bpancake\b|\bflour\b|\bbreading\b', fname.lower()))
    is_peanut_product   = bool(re.search(r'\bpeanut\b|\bpb\b', fname.lower()))
    # Filename only, and not coconut (FDA, Jan 2025; Lowry, 12/3/2026).
    _TREE_NUTS = r'\balmond\b|\bcashew\b|\bwalnut\b|\bpecan\b|\bhazelnut\b|\bpistachio\b|\bmacadamia\b'
    is_tree_nut_product = bool(re.search(_TREE_NUTS, fname.lower()))

    # Allergen PRESENCE is read from the ingredient statement only — never the
    # whole page. Prep copy ("Add water or milk"), cross-contact advisories and
    # marketing paragraphs are not ingredients, and stripping them one pattern
    # at a time never ends (run 142db86d: "milk" from the STEP copy and from
    # "Coconut Milk Powder" on every beef bottle). See _ingredient_allergens.
    # (Contains:/advisory *declaration* detection above still scans the full text.)
    _ingredients = _ingredient_list(ocr_text)
    _ingredients_located = bool(_ingredients)
    if not _ingredients_located:
        notes.append('Ingredient statement not located in the label text — the undeclared-'
                     'allergen scan did not run (the approved-record Contains check still does).')
    _ALLERGEN_HITS = _ingredient_allergens(_ingredients)
    # Joined ingredient text, for the vision cross-check below.
    _alg_text = ', '.join(_ingredients)

    _milk_in_ocr      = 'milk' in _ALLERGEN_HITS
    _peanut_in_ocr    = 'peanut' in _ALLERGEN_HITS
    _tree_nut_in_ocr  = 'tree nut' in _ALLERGEN_HITS
    _soy_in_ocr       = 'soy' in _ALLERGEN_HITS
    _egg_in_ocr       = 'egg' in _ALLERGEN_HITS
    _fish_in_ocr      = 'fish' in _ALLERGEN_HITS
    _shellfish_in_ocr = 'shellfish' in _ALLERGEN_HITS
    _sesame_in_ocr    = 'sesame' in _ALLERGEN_HITS
    _wheat_in_ocr     = 'wheat' in _ALLERGEN_HITS

    # Vision's structured allergen list (_va_detected) is not used for presence:
    # it over-reports (facility advisories, defensive lists), and the ingredient
    # statement it would have to be confirmed against is what is scanned above.
    # Vision read the printed "Contains:" declaration directly.
    if _va_contains and re.search(_ALLERGEN_WORDS, _va_contains.lower()):
        has_contains_stmt = True

    # Any of the 9 FALCPA major allergens found anywhere in OCR text
    _any_allergen_in_ocr = (
        _milk_in_ocr or _peanut_in_ocr or _tree_nut_in_ocr or _soy_in_ocr or
        _egg_in_ocr or _fish_in_ocr or _shellfish_in_ocr or _sesame_in_ocr or _wheat_in_ocr
    )

    # ── Fallback 3: "contains:" declaration marker + allergen within 200 chars ─
    # Handles OCR fragmentation where column-layout labels split "Contains:"
    # and the allergen word across lines or OCR passes. "Contains less than X%"
    # never uses a colon, so matching "contains:" is specific to the declaration.
    if not has_contains_stmt:
        for _cm in re.finditer(r'\bcontains?\s*:\s*', tl):
            _window = tl[_cm.end():_cm.end() + 200]
            if re.search(r'(?:' + _ALLERGEN_WORDS + r')', _window):
                has_contains_stmt = True
                break

    # ── Fallback 4: "contains:" present and any allergen detected elsewhere in text ─
    # Last resort when OCR splits the declaration across pages/passes completely.
    if not has_contains_stmt and _any_allergen_in_ocr:
        if re.search(r'\bcontains?\s*:', tl):
            has_contains_stmt = True

    # ── Fallback 5: known-allergen product where that allergen IS visible in OCR ─
    # Step 1 (below) already fires a critical flag when the allergen is MISSING from
    # OCR entirely. If the allergen IS present in OCR, the ingredient list references
    # it — meaning the Contains statement very likely exists but was OCR-fragmented.
    # Suppress the general "no Contains" warning to avoid double-flagging compliant files.
    if not has_contains_stmt:
        if (is_whey_product    and not is_non_dairy_milk and _milk_in_ocr) or \
           (is_wheat_product   and _wheat_in_ocr)   or \
           (is_peanut_product  and _peanut_in_ocr)  or \
           (is_tree_nut_product and _tree_nut_in_ocr):
            has_contains_stmt = True

    # ── Step 1: Filename-based checks ─────────────────────────────────────────
    # When the filename identifies a known allergen product but OCR can't find
    # the corresponding allergen ingredient — flag that as a critical miss.
    specific_allergen_flagged = False
    # Only when the ingredient statement was located: "no wheat in a pancake's
    # ingredients" is a finding; "no ingredient statement read" is not.
    if not _ingredients_located:
        pass
    elif is_whey_product and not is_non_dairy_milk and not _milk_in_ocr and 'whey' not in tl:
        specific_allergen_flagged = True
        issues.append({
            'severity': 'critical',
            'message': (
                'Whey/milk protein product — "milk" allergen not detected in OCR. '
                'FALCPA requires a "Contains: Milk" statement. '
                'Verify the allergen declaration is present on the artwork.'
            ),
        })
    elif is_wheat_product and not _wheat_in_ocr:
        specific_allergen_flagged = True
        issues.append({
            'severity': 'critical',
            'message': (
                'Wheat-containing product — "wheat" allergen not detected in OCR. '
                'FALCPA requires a "Contains: Wheat" statement. '
                'Verify the allergen declaration appears on the artwork.'
            ),
        })
    elif is_peanut_product and not _peanut_in_ocr:
        specific_allergen_flagged = True
        issues.append({
            'severity': 'critical',
            'message': (
                'Peanut product — "peanut" allergen not detected in OCR. '
                'FALCPA requires a "Contains: Peanuts" statement. '
                'Verify the allergen declaration appears on the artwork.'
            ),
        })
    elif is_tree_nut_product and not _tree_nut_in_ocr:
        specific_allergen_flagged = True
        issues.append({
            'severity': 'critical',
            'message': (
                'Tree nut product — tree nut allergen not detected in OCR. '
                'FALCPA requires a "Contains: Tree Nuts" statement. '
                'Verify the allergen declaration appears on the artwork.'
            ),
        })

    # ── Step 2: Contains: declaration check for ALL products ──────────────────
    # If any FALCPA major allergen is found in OCR (from ingredient list), the
    # product MUST have an explicit "Contains: [allergen]" statement.
    # This check runs regardless of product type — not just filename-identified ones.
    # If no allergen is found in OCR at all, we can't determine allergen status
    # (could be allergen-free product), so only flag advisory mismatches.
    if not sparse and not specific_allergen_flagged and not has_contains_stmt:
        if _any_allergen_in_ocr:
            # Named-product checks above (Step 1) have a filename signal behind
            # them and stay CRITICAL. This generic one does not — it is a regex
            # match on label text with no way to distinguish a genuine
            # undeclared ingredient from a false hit on prep copy or a
            # non-allergen term, and it has produced 16 false criticals across
            # two runs and zero true ones. Downgraded to REVIEW, and the
            # message now names its own evidence so a false hit is obvious on
            # sight instead of requiring a re-read of the whole label.
            _ev = ', '.join(f'"{v}" ({k})' for k, v in sorted(_ALLERGEN_HITS.items()))
            issues.append({
                'severity': 'review',
                'message': (
                    f'Possible undeclared allergen — matched {_ev} in the label text, but no '
                    '"Contains:" declaration was found. This check cannot tell an undeclared '
                    'ingredient from a false match on prep copy or a non-allergen term, so '
                    'confirm against the printed ingredient statement before acting.'
                ),
            })
        elif has_advisory:
            issues.append({
                'severity': 'critical',
                'message': (
                    'Cross-contact advisory detected (e.g., "Allergy Warning" / "Made in a facility...") '
                    'but no "Contains:" allergen declaration found. The advisory does NOT satisfy FALCPA — '
                    'a "Contains: [allergens]" statement is still required. Add the declaration.'
                ),
            })

    # ── Manufacturer / distributor info ───────────────────────────────────────
    # Multi-signal: any ONE of these is sufficient evidence of a manufacturer block.
    # OCR frequently garbles small bottom-of-label text, so cast a wide net.
    if not sparse:
        _mfr_phrases = [
            'manufactured by', 'distributed by', 'produced by', 'manufactured for',
            'distributed for', 'packed by', 'bottled by', 'made by',
        ]
        _mfr_entity_words = [
            'llc', 'inc.', 'inc', 'corp.', 'corp', 'company', 'co.',
            'group', 'enterprises', 'nutrition', 'foods', 'labs', 'ops',
            'industries', 'international', 'brands', 'holdings',
        ]
        _US_STATES = (
            r'\b(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|'
            r'MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|'
            r'TN|TX|UT|VT|VA|WA|WV|WI|WY)\b'
        )
        has_mfr_phrase = any(ind in tl for ind in _mfr_phrases)
        has_entity     = any(ind in tl for ind in _mfr_entity_words)
        has_zip        = bool(re.search(r'\b\d{5}\b', ocr_text))
        has_state_zip  = bool(re.search(_US_STATES + r'\s*\d{5}', ocr_text))
        has_street     = bool(re.search(
            r'\b\d+\s+[NSEW]\.?\s+\d+|\b\d+\s+\w+\s+(st|ave|blvd|dr|rd|ln|way|pkwy|court|ct)\b', tl
        ))

        _mfr_signals = sum([has_mfr_phrase, has_entity, has_zip, has_state_zip, has_street])
        if _mfr_signals == 0:
            issues.append({
                'severity': 'warning',
                'message': (
                    'Manufacturer or distributor name/address not detected via OCR. '
                    'Verify the manufacturer name and place of business appear on the artwork.'
                ),
            })

    # ── Net weight ────────────────────────────────────────────────────────────
    # Accept explicit "Net Wt" text OR any weight measurement. Also accept unit-only
    # patterns (e.g. "lb" / "oz" without a preceding number) — outlined display text
    # often OCRs partially, returning the unit but not the number.
    _has_net_wt = (
        bool(re.search(r'net\s*wt\.?|net\s*weight', tl)) or
        bool(re.search(r'\b\d+\.?\d*\s*(?:oz|lbs?|pounds?|kg|g)\b', tl)) or
        bool(re.search(r'\b(?:oz|lbs?|pounds?)\b', tl))
    )
    if not sparse and not _has_net_wt:
        issues.append({
            'severity': 'warning',
            'message': (
                'No "Net Wt" declaration or weight measurement detected. '
                'Verify the net weight appears on the artwork.'
            ),
        })
    elif re.search(r'net\s*wt\.?|net\s*weight', tl):
        has_g   = bool(re.search(r'net\s*wt.{0,20}\d+\s*g\b', tl))
        has_oz  = bool(re.search(r'\d+\.?\d*\s*oz\b', tl))
        has_lbs = bool(re.search(r'\d+\.?\d*\s*lbs?\b', tl))
        if has_g and not has_oz and not has_lbs:
            notes.append(
                'Net weight appears in grams only. '
                'US regulations generally require both metric (g) and US customary (oz) units. '
                'Verify with your legal/regulatory team.'
            )

    # ── % Daily Values footnote ───────────────────────────────────────────────
    if re.search(r'%\s*daily\s*value', tl) and 'based on a 2,000 calorie' not in tl and '2,000 calorie diet' not in tl:
        notes.append(
            '% Daily Values listed but the required footnote — '
            '"Percent Daily Values are based on a 2,000 calorie diet" — '
            'was not detected (21 CFR 101.9(d)(9)).'
        )

    # ── Disease claims ────────────────────────────────────────────────────────
    # Detect the FDA required disclaimer in full or any OCR-garbled fragment.
    # When detected, skip disease claim scanning entirely — the disclaimer by
    # definition means the label is NOT making disease claims. Scanning after
    # stripping is unreliable because OCR can drop words (e.g. "treat any disease"
    # without "cure" still triggers the pattern even after partial stripping).
    _disclaimer_fragments = [
        _DISCLAIMER_RE,
        _DISCLAIMER_TAIL_RE,
        re.compile(r'not\s+intended\s+to\s+(?:diagnose|treat|cure|prevent)', re.IGNORECASE),
        re.compile(r'has\s+not\s+been\s+evaluated\s+by', re.IGNORECASE),
        re.compile(r'these\s+statements?\s+ha(?:s|ve)\s+not\s+been\s+evaluated', re.IGNORECASE),
        re.compile(r'food\s+and\s+drug\s+administration', re.IGNORECASE),
    ]
    disclaimer_present = any(p.search(tl) for p in _disclaimer_fragments)

    if disclaimer_present:
        notes.append(
            'FDA required disclaimer detected — disease claim scanning skipped '
            '(the disclaimer indicates no disease claims are being made).'
        )
    else:
        for pattern, description in _DISEASE_CLAIM_PATTERNS:
            if re.search(pattern, tl, re.IGNORECASE):
                issues.append({
                    'severity': 'critical',
                    'message': (
                        f'Potential unauthorized disease claim detected: {description}. '
                        'Unapproved disease claims are prohibited (21 CFR 101.14 / FD&C Act 403(r)).'
                    ),
                })

    # ── Structure/function claims + disclaimer ────────────────────────────────
    sf_found = [p for p in _SF_CLAIM_PATTERNS if re.search(p, tl)]
    if sf_found and is_supplement:
        if not disclaimer_present:
            issues.append({
                'severity': 'critical',
                'message': (
                    'Structure/function claims detected on a Supplement Facts product '
                    'but the required FDA disclaimer is missing. '
                    'Per 21 CFR 101.93, labels must include: '
                    '"These statements have not been evaluated by the Food and Drug Administration. '
                    'This product is not intended to diagnose, treat, cure, or prevent any disease."'
                ),
            })
    elif sf_found and not is_supplement:
        notes.append(
            'Structure/function-style claims ("supports...", "promotes...", etc.) on a conventional food label. '
            'Generally permissible but must not imply treatment or prevention of disease.'
        )

    # ── "All Natural" / "Natural" claim ──────────────────────────────────────
    if re.search(r'\ball\s+natural\b|\bnatural\s+ingredients?\b|\b100%\s+natural\b', tl):
        # Scan ONLY the ingredient list for an artificial ingredient — a marker
        # elsewhere on the label (print-spec codes, the FDA disclaimer, unrelated
        # text) must not fire this. A product whose color comes from beet root /
        # natural sources is compliant. Word boundaries also prevent short markers
        # (bha/bht/tbhq) from matching inside other words.
        _ing_m = re.search(
            r'ingredients?\s*:(.*?)(?:\bcontains?\s*:|these\s+statements|'
            r'manufactured|distributed|net\s+wt|\Z)',
            tl, re.DOTALL,
        )
        _ing_region = _ing_m.group(1) if _ing_m else ''
        artificial_markers = [
            r'artificial', r'synthetic', r'fd\s*&\s*c', r'acesulfame', r'sucralose',
            r'aspartame', r'sodium\s+benzoate', r'bht', r'bha', r'tbhq', r'carrageenan',
            # certified color additives — synthetic dyes by name
            r'red\s*(?:40|3|no\.?\s*\d)', r'yellow\s*(?:5|6)', r'blue\s*[12]',
        ]
        _art_re = re.compile(r'(?<![a-z0-9])(?:' + '|'.join(artificial_markers) + r')(?![a-z0-9])')
        if _ing_region and _art_re.search(_ing_region):
            issues.append({
                'severity': 'critical',
                'message': (
                    '"Natural" or "All Natural" claim appears alongside what may be an artificial ingredient. '
                    'FDA\'s informal policy considers "natural" to mean nothing artificial or synthetic has been added.'
                ),
            })
        else:
            notes.append(
                '"All Natural" or "Natural Ingredients" claim detected. '
                'Ensure no artificial flavors, colors, or synthetic preservatives are present (FDA 2018 guidance).'
            )

    # ── Gluten-Free claim ─────────────────────────────────────────────────────
    if re.search(r'gluten[\s\-]?free', tl):
        # Grains named in the ingredient statement, as whole words — never a
        # substring anywhere on the page ("rye" in "dryer"; CI run 38312701844
        # filed this CRITICAL on a gluten-free pancake with no such grain).
        _gluten_grains = sorted({m.group(0) for ing in _ingredients for m in re.finditer(
            r'\b(?:wheat|durum|semolina|spelt|farro|einkorn|kamut|barley|rye|triticale|malt)\b', ing)})
        if not _ingredients_located:
            notes.append('"Gluten-Free" claim detected, but the ingredient statement was not located — '
                         'gluten-containing grains could not be checked. Verify manually.')
        elif _gluten_grains:
            issues.append({
                'severity': 'critical',
                'message': (
                    f'"Gluten-Free" claim alongside {", ".join(_gluten_grains)} in the ingredient '
                    'statement. A gluten-free claim is prohibited on a food made with a '
                    'gluten-containing grain unless it is processed to remove gluten (21 CFR 101.91).'
                ),
            })
        else:
            notes.append(
                '"Gluten-Free" claim detected. Under 21 CFR 101.91, product must contain < 20 ppm gluten. '
                'Ensure third-party testing records are on file.'
            )

    # ── Organic claim ─────────────────────────────────────────────────────────
    # Only flag front-panel label claims, not ingredient qualifiers like
    # "Organic Brown Rice Flour" which are common and don't require the USDA seal.
    _organic_claim_pats = [
        r'\ball\s+organic\b', r'\b100%\s+organic\b', r'usda\s+organic',
        r'certified\s+organic', r'made\s+with\s+organic', r'organic\s+ingredients?\b',
    ]
    if any(re.search(p, tl) for p in _organic_claim_pats):
        if 'usda organic' not in tl and 'certified organic' not in tl:
            issues.append({
                'severity': 'warning',
                'message': (
                    '"Organic" label claim detected without apparent USDA Organic seal or '
                    '"Certified Organic" language. Organic claims require USDA NOP certification '
                    '(7 CFR Part 205).'
                ),
            })

    # ── Nutrient content claims ───────────────────────────────────────────────
    if re.search(r'high\s+protein|excellent\s+source\s+of\s+protein', tl):
        notes.append(
            '"High Protein" / "Excellent Source of Protein" claim: '
            'FDA requires ≥ 10g protein per RACC and ≥ 20% DV corrected for PDCAAS (21 CFR 101.54(e)).'
        )

    if re.search(r'good\s+source\s+of\s+protein', tl):
        notes.append('"Good Source of Protein" claim: FDA requires 10–19% DV (21 CFR 101.54(e)).')

    # ── Grass-Fed claim ───────────────────────────────────────────────────────
    if re.search(r'grass[\s\-]?fed', tl):
        notes.append(
            '"Grass-Fed" claim detected. Ensure your whey protein supplier can provide documentation. '
            'Third-party certification (e.g., AGA) is strongly recommended.'
        )

    # ── 100% protein source claim ─────────────────────────────────────────────
    if re.search(r'100%\s+(whey|plant|beef)\s+protein', tl):
        notes.append(
            '"100% [Whey/Plant/Beef] Protein" claim: verify there are no other protein sources in the formulation.'
        )

    # ── Sesame allergen (FASTER Act, Jan 2023) ────────────────────────────────
    if re.search(r'\bsesame\b|\btahini\b', tl):
        notes.append(
            'Sesame detected. Under the FASTER Act (effective Jan 1, 2023), sesame is the 9th major allergen '
            'and must be declared on US food labels (21 USC 321(qq)(2)).'
        )

    # ── Bioengineered food disclosure ─────────────────────────────────────────
    if any(re.search(p, tl) for p in [r'non[\s\-]?gmo', r'bioengineered', r'derived from bioengineering']):
        notes.append(
            'Non-GMO or Bioengineered (BE) disclosure detected. '
            'USDA\'s BE Food Disclosure Standard (7 CFR Part 66, effective Jan 2022) requires specific language. '
            '"Non-GMO" is not a compliant substitute for BE disclosure if the product is in fact BE.'
        )

    # ── "Made in USA" claim ───────────────────────────────────────────────────
    if re.search(r'made\s+in\s+(the\s+)?usa|made\s+in\s+america', tl):
        notes.append(
            '"Made in USA" claim detected. FTC requires "all or virtually all" US-origin content. '
            'If foreign-sourced ingredients are used, the claim may need to be qualified.'
        )

    # ── Caffeine / stimulants ─────────────────────────────────────────────────
    if re.search(r'\bcaffeine\b|\bguarana\b|\bgreen\s+tea\s+extract\b|\bgreen\s+coffee\b', tl):
        notes.append(
            'Caffeine or stimulant ingredient detected. '
            'Ensure caffeine amount is listed and total is within safe limits.'
        )

    _allergens_detected = []
    if _milk_in_ocr:     _allergens_detected.append('Milk/Dairy')
    if _soy_in_ocr:      _allergens_detected.append('Soy')
    if _wheat_in_ocr:    _allergens_detected.append('Wheat')
    if _egg_in_ocr:      _allergens_detected.append('Egg')
    if _peanut_in_ocr:   _allergens_detected.append('Peanuts')
    if _tree_nut_in_ocr: _allergens_detected.append('Tree Nuts')
    if _fish_in_ocr:     _allergens_detected.append('Fish')
    if _shellfish_in_ocr: _allergens_detected.append('Shellfish')
    if _sesame_in_ocr:   _allergens_detected.append('Sesame')
    return {
        'issues': issues,
        'notes': notes,
        'allergens_found': _allergens_detected,
        'has_contains': has_contains_stmt,
        'sparse': sparse,
    }


# ── Check 5 (lightweight): FDA compliance for generic brands ─────────────────

def _check_fda_light(ocr_text: str, fname: str) -> dict:
    """Lightweight FDA check for generic brands.

    Runs: sparse note, disease claim scan, S/F claim + disclaimer check,
    net weight check, gluten-free conflict check.
    Skips all absence-based checks (NFP, ingredients, allergens, mfr address,
    % DV footnote, organic, natural, etc.) to avoid noise for non-ProDough artwork.
    """
    issues, notes = [], []
    tl = ocr_text.lower()

    # A Nutrition Facts panel means conventional food, not a dietary supplement —
    # matches the refinement in _check_fda so both paths classify identically.
    is_supplement = 'supplement facts' in tl and 'nutrition facts' not in tl
    sparse = _ocr_is_sparse(ocr_text)

    if sparse:
        notes.append(
            'Low OCR yield — this PDF likely uses text converted to outlines (standard for print-ready files). '
            'Absence-based checks cannot be reliably automated on outlined-text PDFs. '
            'Verify required label elements directly on the rendered artwork image.'
        )

    # ── Disease claims ────────────────────────────────────────────────────────
    disclaimer_present = bool(_DISCLAIMER_RE.search(tl)) or bool(_DISCLAIMER_TAIL_RE.search(tl))
    tl_no_disclaimer = _DISCLAIMER_RE.sub('', tl)
    tl_no_disclaimer = _DISCLAIMER_TAIL_RE.sub('', tl_no_disclaimer)

    if disclaimer_present:
        notes.append(
            'FDA required disclaimer detected — disclaimer text excluded from disease claim scanning.'
        )

    for pattern, description in _DISEASE_CLAIM_PATTERNS:
        if re.search(pattern, tl_no_disclaimer):
            issues.append({
                'severity': 'critical',
                'message': (
                    f'Potential unauthorized disease claim detected: {description}. '
                    'Unapproved disease claims are prohibited (21 CFR 101.14 / FD&C Act 403(r)).'
                ),
            })

    # ── Structure/function claims + disclaimer ────────────────────────────────
    sf_found = [p for p in _SF_CLAIM_PATTERNS if re.search(p, tl)]
    if sf_found and is_supplement:
        if not disclaimer_present:
            issues.append({
                'severity': 'critical',
                'message': (
                    'Structure/function claims detected on a Supplement Facts product '
                    'but the required FDA disclaimer is missing. '
                    'Per 21 CFR 101.93, labels must include: '
                    '"These statements have not been evaluated by the Food and Drug Administration. '
                    'This product is not intended to diagnose, treat, cure, or prevent any disease."'
                ),
            })
    elif sf_found and not is_supplement:
        notes.append(
            'Structure/function-style claims ("supports...", "promotes...", etc.) on a conventional food label. '
            'Generally permissible but must not imply treatment or prevention of disease.'
        )

    # ── Net weight ────────────────────────────────────────────────────────────
    _has_net_wt = (
        bool(re.search(r'net\s*wt\.?|net\s*weight', tl)) or
        bool(re.search(r'\b\d+\.?\d*\s*(?:oz|lbs?|pounds?|kg|g)\b', tl))
    )
    if not sparse and not _has_net_wt:
        issues.append({
            'severity': 'warning',
            'message': (
                'No "Net Wt" declaration or weight measurement detected. '
                'Net quantity of contents is required (15 USC 1453 / 21 CFR 101.105). Verify manually.'
            ),
        })
    elif re.search(r'net\s*wt\.?|net\s*weight', tl):
        has_g   = bool(re.search(r'net\s*wt.{0,20}\d+\s*g\b', tl))
        has_oz  = bool(re.search(r'\d+\.?\d*\s*oz\b', tl))
        has_lbs = bool(re.search(r'\d+\.?\d*\s*lbs?\b', tl))
        if has_g and not has_oz and not has_lbs:
            notes.append(
                'Net weight appears in grams only. '
                'US regulations generally require both metric (g) and US customary (oz) units. '
                'Verify with your legal/regulatory team.'
            )

    # ── Gluten-Free conflict check ────────────────────────────────────────────
    if re.search(r'gluten[\s\-]?free', tl):
        if any(w in tl for w in ['wheat', 'barley', 'rye', 'triticale']):
            issues.append({
                'severity': 'critical',
                'message': (
                    '"Gluten-Free" claim detected alongside wheat/barley/rye in OCR text. '
                    'If the product contains these ingredients, the GF claim is prohibited (21 CFR 101.91).'
                ),
            })
        else:
            notes.append(
                '"Gluten-Free" claim detected. Under 21 CFR 101.91, product must contain < 20 ppm gluten. '
                'Ensure third-party testing records are on file.'
            )

    notes.append(
        'FDA audit is in lightweight mode. Full regulatory review recommended before going to print.'
    )

    return {'issues': issues, 'notes': notes}


# ── Wind Direction check ──────────────────────────────────────────────────────

_WIND_LABELS = {
    '1': 'Wind 1 — Outwound, Across roll, Top first',
    '2': 'Wind 2 — Outwound, Across roll, Bottom first',
    '3': 'Wind 3 — Outwound, Around roll, Right side first',
    '4': 'Wind 4 — Outwound, Around roll, Left side first',
    '5': 'Wind 5 — Inwound, Across roll, Top first',
    '6': 'Wind 6 — Inwound, Across roll, Bottom first',
    '7': 'Wind 7 — Inwound, Around roll, Right side first',
    '8': 'Wind 8 — Inwound, Around roll, Left side first',
}

def _check_wind_direction(ocr_text: str, required_wind: str) -> dict:
    issues, notes = [], []
    required_wind = str(required_wind).strip()

    if not required_wind or required_wind not in _WIND_LABELS:
        return {'issues': [], 'notes': ['Wind direction check skipped (not specified).']}

    req_label = _WIND_LABELS[required_wind]
    tl = ocr_text.lower()
    detected_wind = None

    # 1. Explicit "Wind N" or "Winding N" or "Winding Direction: N"
    m = re.search(r'\bwind(?:ing)?\s*(?:direction\s*)?[:\-]?\s*([1-8])\b', tl)
    if m:
        detected_wind = m.group(1)

    # 2. Winding-box phrase: "RIGHT SIDE OFF N" / "LEFT SIDE OFF N" /
    #    "TOP FIRST N" / "BOTTOM FIRST N".
    #    Use .{0,30}? between each word so we tolerate interleaved OCR text
    #    (Tesseract often reads multi-column proof forms row-by-row, mixing
    #    winding-box words with adjacent nutrition-facts column text).
    #    "RIGHT   Serving size\nSIDE    1 Stick\nOFF     130\n3" still matches.
    if not detected_wind:
        _DIR_PATTERNS = [
            r'right.{0,30}?side.{0,30}?off.{0,15}?\b([1-8])\b',
            r'left.{0,30}?side.{0,30}?off.{0,15}?\b([1-8])\b',
            r'top.{0,30}?first.{0,15}?\b([1-8])\b',
            r'bottom.{0,30}?first.{0,15}?\b([1-8])\b',
        ]
        for pat in _DIR_PATTERNS:
            m = re.search(pat, tl, re.DOTALL)
            if m:
                detected_wind = m.group(1)
                break

    # 3. "Outwound N" / "Inwound N"
    if not detected_wind:
        m = re.search(r'\b(in|out)wound\s*([1-8])\b', tl)
        if m:
            detected_wind = m.group(2)

    if detected_wind:
        if detected_wind == required_wind:
            notes.append(f'Wind direction confirmed: {req_label}.')
        else:
            issues.append({
                'severity': 'critical',
                'message': (
                    f'Wind direction mismatch — PDF specifies Wind {detected_wind} '
                    f'({_WIND_LABELS.get(detected_wind, "")}), '
                    f'but job requires {req_label}. Confirm with print supplier before going to press.'
                ),
            })
    else:
        notes.append(
            f'Wind direction not detected in PDF — verify manually that the press proof '
            f'specifies {req_label}.'
        )

    return {
        'issues': issues,
        'notes': notes,
        'detected_direction': detected_wind,
        'required_direction': required_wind,
        'required_label': req_label,
    }


# ── Check 7: Print Specifications (PDF vector data — no OCR) ──────────────────

_DIELINE_KEYWORDS = frozenset([
    'die', 'dieline', 'die line', 'die-line', 'die cut', 'diecut',
    'cutcontour', 'cut contour', 'thru-cut', 'thrucut', 'through cut',
    'score', 'perforation', 'perf', 'kiss cut', 'kisscut',
    'crease', 'fold', 'cutter guide',
])

_PROCESS_CS = frozenset([
    'cyan', 'magenta', 'yellow', 'black', 'cmyk', 'gray', 'grey',
    'none', 'all', 'devicecmyk', 'devicegray', 'devicergb',
    'registration', 'red', 'green', 'blue',
])


def _extract_spot_colors(doc) -> set:
    """
    Scan every xref object for /Separation and /DeviceN colorspace arrays
    and return a set of human-readable spot color names.
    """
    spots = set()
    for xref in range(1, doc.xref_length()):
        try:
            obj = doc.xref_object(xref, compressed=False)
        except Exception:
            continue
        # /Separation /ColorName ...
        for m in re.finditer(r'/Separation\s+/([^\s/\[\]()<>{}]+)', obj):
            name = m.group(1)
            if name.lower() not in _PROCESS_CS:
                spots.add(name)
        # /DeviceN [/Color1 /Color2 ...] — pick non-process names
        for m in re.finditer(r'/DeviceN\s+\[([^\]]+)\]', obj):
            for nm in re.finditer(r'/([^\s/\[\]()<>{}]+)', m.group(1)):
                name = nm.group(1)
                if name.lower() not in _PROCESS_CS:
                    spots.add(name)
    return spots


# The dieline/registration guide color used across ProDough print-ready files —
# not a print color, so it must never show up as a "dominant" spot color.
_DIELINE_GUIDE_HEX = (0x00, 0xAD, 0xEF)


def _hex_channels(h):
    """'#rrggbb' / 'rrggbb' / 'rgb' / 'HEX rrggbb' -> (r, g, b) ints, or None
    if unparseable. The master list's hex_spot_colors column sometimes
    carries a literal "HEX " word prefix (someone typed "HEX EE7623" into
    the sheet) -- every comparison against that value silently failed to
    parse at all, which looked identical to "the colors don't match" (job
    b172bb64: 12 false CRITICALs where the real issue was this prefix, not
    the tolerance)."""
    if not h:
        return None
    h = str(h).strip()
    h = re.sub(r'^hex\s*', '', h, flags=re.I)
    h = h.strip().lstrip('#')
    if len(h) == 3:
        h = ''.join(c * 2 for c in h)
    if len(h) != 6:
        return None
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _hex_close(a, b, tol: int = 6) -> bool:
    """Per-channel tolerance match — a render is a JPEG/rasterized approximation
    of the vector color, so an exact hex match is the wrong bar. ±6 per channel
    covers real rendering variance while still catching an actually different
    color (the Pumpkin Spice case differed by 1-2 units; a wrong color differs
    by tens)."""
    ca, cb = _hex_channels(a), _hex_channels(b)
    if not ca or not cb:
        return False
    return all(abs(x - y) <= tol for x, y in zip(ca, cb))


def _hex_channel_delta(a, b):
    """Max per-channel delta between two hex colors (0-255), or None if
    either is unparseable. A Lab/CMYK -> sRGB conversion cannot round-trip
    exactly, so the comparison against a computed color is a tiered
    tolerance on this delta, not a binary match/no-match."""
    ca, cb = _hex_channels(a), _hex_channels(b)
    if not ca or not cb:
        return None
    return max(abs(x - y) for x, y in zip(ca, cb))


def _lab_to_hex(L: float, a: float, b: float) -> str:
    """CIE L*a*b* (D50, the print-industry reference white) -> sRGB hex, via
    Bradford chromatic adaptation to D65. The standard conversion path for a
    Lab-alternate Separation's full-tint color (job 66dc8e69: these files
    define their spot colors with a Lab alternate colorspace, not CMYK)."""
    _Xn, _Yn, _Zn = 96.422, 100.0, 82.521  # D50 reference white
    fy = (L + 16) / 116
    fx = fy + a / 500
    fz = fy - b / 200

    def _finv(t):
        return t ** 3 if t ** 3 > 0.008856 else (t - 16 / 116) / 7.787

    X, Y, Z = _Xn * _finv(fx), _Yn * _finv(fy), _Zn * _finv(fz)
    X, Y, Z = X / 100.0, Y / 100.0, Z / 100.0
    # Bradford-adapted D50 -> D65 XYZ, then the standard sRGB primaries matrix.
    Xa = 0.9555766 * X - 0.0230393 * Y + 0.0631636 * Z
    Ya = -0.0282895 * X + 1.0099416 * Y + 0.0210077 * Z
    Za = 0.0122982 * X - 0.0204830 * Y + 1.3299098 * Z
    r = 3.2404542 * Xa - 1.5371385 * Ya - 0.4985314 * Za
    g = -0.9692660 * Xa + 1.8760108 * Ya + 0.0415560 * Za
    bl = 0.0556434 * Xa - 0.2040259 * Ya + 1.0572252 * Za

    def _gamma(c):
        c = max(0.0, min(1.0, c))
        return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055

    r, g, bl = _gamma(r), _gamma(g), _gamma(bl)
    return '#{:02X}{:02X}{:02X}'.format(
        max(0, min(255, round(r * 255))),
        max(0, min(255, round(g * 255))),
        max(0, min(255, round(bl * 255))))


def _extract_spot_color_hexes(doc) -> dict:
    """For each /Separation spot color, compute the color it actually defines
    at full tint, directly from its tint-transform function (/C1) — NOT from
    a rendered-pixel sample, which depends on the renderer's own color
    management and can disagree with the artwork's intended color for a
    non-CMYK alternate space. Job 66dc8e69: these files define their spot
    colors with a Lab alternate colorspace; comparing against a rendered
    sample (or assuming CMYK) produced 12 false "does not match" CRITICALs
    on artwork that was, in every case, correct.

    Returns {name: {'hex': '#rrggbb'}} for a Lab separation,
    {name: {'name_only': True, 'cmyk': [...]}} for a DeviceCMYK one, or
    {name: {'unresolved': '<why>'}} for a /C1 whose colorspace this can't
    interpret — kept distinct so the caller can say "could not evaluate"
    rather than silently falling back to a comparison that might be wrong.

    DeviceCMYK separations are deliberately NOT converted. The old naive
    conversion assumed /C1 was 0-100 and divided by 100; DeviceCMYK tints are
    0-1 (`/C1 [ 0 .857627 .99548 0 ]`), so every CMYK spot came out near-white
    (#FFFEFD) — 46 false CRITICALs across runs 73096882 / 7f8ce432. Even with
    the scale right, a profile-less CMYK->RGB conversion is too far off to
    compare against a spec hex (PANTONE 638 C at [.82 0 .16 0] -> ~#2DFFD7 vs
    00ACD8), so the caller treats these as name-match only.
    """
    out = {}
    for xref in range(1, doc.xref_length()):
        try:
            obj = doc.xref_object(xref, compressed=False)
        except Exception:
            continue
        for m in re.finditer(r'/Separation\s+/([^\s/\[\]()<>{}]+)', obj):
            name = m.group(1)
            if name.lower() in _PROCESS_CS or name in out:
                continue
            # The alternate colorspace + tint-transform function follow the
            # name in the Separation array — scope the search to a window
            # after it rather than requiring a specific key order.
            window = obj[m.end(): m.end() + 600]
            c1_m = re.search(r'/C1\s*\[\s*([^\]]+?)\s*\]', window)
            if not c1_m:
                continue
            try:
                c1 = [float(v) for v in c1_m.group(1).split()]
            except ValueError:
                continue
            range_m = re.search(r'/Range\s*\[\s*([^\]]+?)\s*\]', window)
            hex_val, reason = None, None
            if len(c1) == 4:
                out[name] = {'name_only': True, 'cmyk': c1}
                continue
            elif len(c1) == 3:
                is_lab = False
                if range_m:
                    try:
                        rng = [float(v) for v in range_m.group(1).split()]
                        # Lab's range is roughly [0 100 -128 127 -128 127] —
                        # an L channel bound well above 1 distinguishes it
                        # from a plain [0,1]-domain RGB alternate.
                        is_lab = len(rng) == 6 and rng[1] > 50
                    except ValueError:
                        pass
                if is_lab:
                    hex_val = _lab_to_hex(*c1)
                elif not range_m:
                    reason = 'unrecognized 3-component alternate colorspace (no /Range to classify it)'
                else:
                    reason = 'unrecognized 3-component alternate colorspace'
            else:
                reason = f'unrecognized colorspace ({len(c1)} components in /C1)'
            if hex_val:
                out[name] = {'hex': hex_val}
            elif reason:
                out[name] = {'unresolved': reason}
    return out


def _sample_dominant_colors(img_path: str, top_n: int = 6, min_frac: float = 0.01) -> list:
    """Dominant colors of the rendered page as '#rrggbb' hex strings, most
    common first. The proofing pipeline already rasterizes the PDF at 400 DPI
    for OCR, so this is free — no extra render. Excludes white/near-white
    (substrate/background) and the dieline guide color (registration marks,
    not a print color). Returns [] on any failure (no PIL, bad path, etc.) —
    the caller falls back to name-only matching, same as before this existed.
    """
    if not PIL_AVAILABLE:
        return []
    try:
        im = Image.open(img_path).convert('RGB')
        # Downsample — color proportions don't need full 400 DPI resolution,
        # and getcolors() is a per-pixel histogram.
        _max_dim = 500
        if max(im.size) > _max_dim:
            s = _max_dim / float(max(im.size))
            im = im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))))
        counts = im.getcolors(maxcolors=im.width * im.height)
        if not counts:
            return []
        total = sum(c for c, _ in counts)
        out = []
        for count, (r, g, b) in sorted(counts, key=lambda x: -x[0]):
            if count / float(total) < min_frac:
                break  # sorted descending — nothing after this clears the bar either
            if r > 245 and g > 245 and b > 245:
                continue  # white / near-white substrate
            if all(abs(v - g2) <= 8 for v, g2 in zip((r, g, b), _DIELINE_GUIDE_HEX)):
                continue  # dieline/registration guide color, not a print color
            out.append('#{:02x}{:02x}{:02x}'.format(r, g, b))
            if len(out) >= top_n:
                break
        return out
    except Exception:
        return []


def _norm_pantone(name: str) -> str:
    """Reduce a Pantone/PMS name to its bare number/name for comparison —
    "PANTONE 4625 C", "PMS 4625C", and a PDF separation named
    "PANTONE#204625#20C" (a literal space PDF-escaped as #20) all reduce to
    "4625"."""
    # PDF name objects encode certain characters as #XX hex escapes (a literal
    # space becomes #20) — decode those FIRST. Otherwise "PANTONE#204625#20C"
    # never reduces to "4625": the #20 sequences sit right where the
    # prefix/suffix strips below expect whitespace.
    n = re.sub(r'#([0-9A-Fa-f]{2})', lambda m: chr(int(m.group(1), 16)), name)
    # Normalize prefix: "PANTONE" and "PMS" both reduced to just the number/name
    n = re.sub(r'^(pantone|pms)\s*', '', n.strip(), flags=re.I)
    # Strip trailing finish suffix (C=coated, U=uncoated, M=matte, CP, EC, etc.)
    # — optional space before it, since "4625C" (no space) prints just as often
    # as "4625 C" and both mean the same finish.
    n = re.sub(r'\s*[CUMcum]{1,2}P?\s*$', '', n).strip()
    return n.lower()


def _spot_matches(req: str, file_colors: list) -> bool:
    """Does a required spot-color name (from the spec sheet) match any
    separation actually in the file?"""
    return _matched_spot_name(req, file_colors) is not None


def _matched_spot_name(req: str, file_colors: list):
    """The actual separation name in the file that a required spot-color name
    matches, or None. Same matching rule as _spot_matches, but returns the
    name itself so its computed color (from _extract_spot_color_hexes) can be
    looked up."""
    req_n = _norm_pantone(req)
    for c in file_colors:
        c_n = _norm_pantone(c)
        if req_n == c_n or req_n in c_n or c_n in req_n:
            return c
    return None


def _get_ocg_names(doc) -> list:
    """Return Optional Content Group (layer) names from the document."""
    names = []
    try:
        for xref in range(1, doc.xref_length()):
            try:
                obj = doc.xref_object(xref, compressed=False)
            except Exception:
                continue
            if '/Type /OCG' in obj:
                m = re.search(r'/Name\s*\(([^)]+)\)', obj)
                if not m:
                    m = re.search(r'/Name\s+<([^>]+)>', obj)  # hex string
                if m:
                    names.append(m.group(1))
    except Exception:
        pass
    return names


def _tokenize_content_stream(data: bytes) -> list:
    """Minimal but correct PDF content-stream tokenizer: numbers, names, bare
    operators, and literal/hex strings (content is skipped, not decoded — the
    only thing callers need from a string here is that it consumed the right
    span so operator parsing after it isn't corrupted). A naive split-on-
    whitespace tokenizer breaks the moment a text-showing operator's string
    argument contains something that looks like a number or a path operator —
    which any label text on a packaging PDF (the SIDE/FRONT/BACK legend,
    dimension callouts) reliably does."""
    i, n = 0, len(data)
    tokens = []
    while i < n:
        c = data[i:i + 1]
        if c in b' \t\r\n\f\x00':
            i += 1
            continue
        if c == b'%':
            j = data.find(b'\n', i)
            i = n if j < 0 else j + 1
            continue
        if c == b'(':
            depth, j = 1, i + 1
            while j < n and depth > 0:
                if data[j:j + 1] == b'\\':
                    j += 2
                    continue
                if data[j:j + 1] == b'(':
                    depth += 1
                elif data[j:j + 1] == b')':
                    depth -= 1
                j += 1
            tokens.append(('str', None))
            i = j
            continue
        if c == b'<':
            if data[i:i + 2] == b'<<':
                tokens.append(('op', '<<')); i += 2; continue
            j = data.find(b'>', i)
            i = n if j < 0 else j + 1
            tokens.append(('str', None))
            continue
        if c == b'>':
            if data[i:i + 2] == b'>>':
                tokens.append(('op', '>>')); i += 2; continue
            i += 1
            continue
        if c == b'/':
            j = i + 1
            while j < n and data[j:j + 1] not in b' \t\r\n\f()<>[]{}/%':
                j += 1
            tokens.append(('name', data[i:j].decode('latin-1')))
            i = j
            continue
        if c in b'[]{}':
            tokens.append(('op', c.decode())); i += 1; continue
        j = i
        while j < n and data[j:j + 1] not in b' \t\r\n\f()<>[]{}/%':
            j += 1
        tok = data[i:j].decode('latin-1')
        i = j
        try:
            tokens.append(('num', float(tok)))
        except ValueError:
            tokens.append(('op', tok))
    return tokens


def _find_ocg_xref(doc, layer_name: str):
    """xref of the Optional Content Group (PDF layer) with this exact name,
    or None."""
    try:
        for xref in range(1, doc.xref_length()):
            try:
                obj = doc.xref_object(xref, compressed=False)
            except Exception:
                continue
            if '/Type /OCG' in obj and f'/Name ({layer_name})' in obj:
                return xref
    except Exception:
        pass
    return None


def _extract_layer_rects(pdf_path: str, layer_name: str, page_number: int = 0) -> list:
    """Bounding boxes (mm, (x0, y0, x1, y1) in the PDF's native bottom-left-
    origin page space) of every distinct rectangle drawn under a named
    Optional Content Group (layer) — e.g. a vendor's 'Dieline' layer.

    Why this exists: a converter's die-line layout PDF often has a page/
    TrimBox sized to the full artboard (dimension callouts, a color legend,
    a "call Bill Pendleton" footer) rather than the actual trim — the real
    print/slit box only exists as vector geometry on a named layer. This
    walks the page's content stream (tracking the CTM and the marked-content
    stack, using _tokenize_content_stream so a label like "SIDE" or "197mm"
    drawn as a text string can't be mistaken for path data) and collects the
    bounding box of every closed rectangle painted while that layer is
    active — both plain `re` rectangles and 4-point polylines closed by a
    fill/stroke.

    Best-effort: returns [] on any failure (PyMuPDF not installed, the named
    layer doesn't exist, a malformed content stream, …). A die-box read is a
    precision improvement over TrimBox/MediaBox, never a reason to fail
    proofing.
    """
    try:
        import fitz
    except ImportError:
        return []
    try:
        doc = fitz.open(pdf_path)
        try:
            page = doc[page_number]
            ocg_xref = _find_ocg_xref(doc, layer_name)
            if ocg_xref is None:
                return []
            page_obj = doc.xref_object(page.xref, compressed=False)
            m = re.search(r'/Properties\s*<<(.*?)>>', page_obj, re.S)
            if not m:
                return []
            prop_key = None
            for km in re.finditer(r'/(\w+)\s+(\d+)\s+0\s+R', m.group(1)):
                if int(km.group(2)) == ocg_xref:
                    prop_key = '/' + km.group(1)
                    break
            if prop_key is None:
                return []

            tokens = _tokenize_content_stream(page.read_contents())

            def mat_mul(a, b):
                a0, a1, a2, a3, a4, a5 = a
                b0, b1, b2, b3, b4, b5 = b
                return (a0 * b0 + a1 * b2, a0 * b1 + a1 * b3,
                       a2 * b0 + a3 * b2, a2 * b1 + a3 * b3,
                       a4 * b0 + a5 * b2 + b4, a4 * b1 + a5 * b3 + b5)

            def apply_m(m, x, y):
                a, b, c, d, e, f = m
                return (a * x + c * y + e, b * x + d * y + f)

            IDENT = (1, 0, 0, 1, 0, 0)
            ctm_stack, ctm = [], IDENT
            mc_stack = []
            operands = []
            cur_subpath = []
            rects = []

            def nums(k):
                vals = [t[1] for t in operands[-k:] if t[0] == 'num']
                while len(vals) < k:
                    vals.insert(0, 0.0)
                return vals[-k:]

            for kind, val in tokens:
                if kind in ('num', 'str', 'name'):
                    operands.append((kind, val))
                    continue
                op = val
                if op == 'q':
                    ctm_stack.append(ctm)
                elif op == 'Q':
                    if ctm_stack:
                        ctm = ctm_stack.pop()
                elif op == 'cm':
                    ctm = mat_mul(tuple(nums(6)), ctm)
                elif op == 'BDC':
                    prop = operands[-1][1] if operands and operands[-1][0] == 'name' else None
                    mc_stack.append(prop)
                elif op == 'BMC':
                    mc_stack.append(None)
                elif op == 'EMC':
                    if mc_stack:
                        mc_stack.pop()
                elif op == 'm':
                    x, y = nums(2)
                    cur_subpath = [apply_m(ctm, x, y)]
                elif op == 'l':
                    x, y = nums(2)
                    cur_subpath.append(apply_m(ctm, x, y))
                elif op in ('c', 'v', 'y'):
                    vals = nums(6 if op == 'c' else 4)
                    cur_subpath.append(apply_m(ctm, vals[-2], vals[-1]))
                elif op == 're':
                    x, y, w, h = nums(4)
                    pts = [apply_m(ctm, cx, cy)
                          for cx, cy in ((x, y), (x + w, y), (x + w, y + h), (x, y + h))]
                    if prop_key in mc_stack:
                        rects.append(pts)
                    cur_subpath = []
                elif op in ('f', 'F', 'f*', 'S', 's', 'B', 'B*', 'b', 'b*', 'n'):
                    if cur_subpath and prop_key in mc_stack:
                        rects.append(cur_subpath)
                    cur_subpath = []
                operands = []

            pts_to_mm = 25.4 / 72.0
            out, seen = [], set()
            for pts in rects:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                bbox = tuple(round(v * pts_to_mm, 2) for v in
                            (min(xs), min(ys), max(xs), max(ys)))
                if bbox in seen or (bbox[2] - bbox[0]) < 1 or (bbox[3] - bbox[1]) < 1:
                    continue  # dedupe, and drop degenerate slivers (fold lines, not boxes)
                seen.add(bbox)
                out.append(bbox)
            return out
        finally:
            doc.close()
    except Exception:
        return []


# Laminate ply polymers, most specific first so "metpet" never reads as "pet".
_PLY_POLYMERS = ('metpet', 'metbopp', 'bopp', 'opp', 'lldpe', 'ldpe', 'hdpe', 'cpp',
                 'pet', 'pe', 'pp', 'foil', 'kraft', 'paper', 'nylon')


def _substrate_layers(material: str) -> list:
    """The ordered ply structure of a laminate description, e.g.
    'Karess Soft Touch Matte PET / White 48ga METPET / 3.0mil Clear LLDPE' and
    'PET / MET-PET / LLDPE - 4.5 mil' both -> ['pet', 'metpet', 'lldpe'].
    Plies are split on '/', finishes, colors and gauges are dropped, 'MET-PET'
    and 'metallized PET' normalize to 'metpet'. [] when any ply can't be read
    — never guess a structure."""
    s = (material or '').lower()
    s = re.sub(r'met(?:alli[sz]ed)?[\s\-]*(pet|bopp)', r'met\1', s)
    layers = []
    for ply in s.split('/'):
        words = re.findall(r'[a-z]+', ply)
        poly = next((p for p in _PLY_POLYMERS if p in words), None)
        if poly is None:
            return []
        layers.append(poly)
    return layers


def _check_print_specs(pdf_path: str, brand_config: dict = None,
                       matched_spec: dict = None, template: dict = None,
                       img_path: str = None) -> dict:
    """
    Read actual PDF vector data using PyMuPDF.
    Checks dimensions, bleed, spot/Pantone colors, die lines, and RGB content.
    No OCR — all results are exact.
    If matched_spec is provided (from the Master SKU Spec Sheet), its values
    override brand_config for dimension/material/spot color validation.
    If a locked die template is provided, its trim / die-line rule are the
    authoritative expectation (reused for every flavor on that die).
    img_path, when given, is the already-rendered 400 DPI page PNG — reused
    (never re-rendered) to sample the artwork's actual printed color and
    settle a spot-color name mismatch against the master list's hex value
    (see the required-spot-color check below).
    """
    issues, notes = [], []
    brand_config = brand_config or {}
    matched_spec = matched_spec or {}
    template = template or {}
    proof_type = brand_config.get('proof_type', 'press')
    pts_to_mm = 25.4 / 72

    try:
        import fitz
    except ImportError:
        return {'issues': [], 'notes': ['PDF structure check skipped — pymupdf not installed.']}

    try:
        doc = fitz.open(pdf_path)
    except Exception as e:
        return {'issues': [{'severity': 'warning',
                            'message': f'Could not open PDF for structure analysis: {e}'}], 'notes': []}

    try:
        page = doc[0]

        # ── Dimensions ────────────────────────────────────────────────────────
        mb = page.mediabox
        mb_w = round(mb.width  * pts_to_mm, 1)
        mb_h = round(mb.height * pts_to_mm, 1)

        # TrimBox — finished trim size (should always be present in print-ready files)
        tb_w = tb_h = None
        bleed_mm = None
        try:
            trim_raw = doc.xref_get_key(page.xref, 'TrimBox')
            if trim_raw and trim_raw[0] == 'array':
                pts = [float(x) for x in re.findall(r'[-\d.]+', trim_raw[1])]
                if len(pts) == 4:
                    tb_w = round((pts[2] - pts[0]) * pts_to_mm, 1)
                    tb_h = round((pts[3] - pts[1]) * pts_to_mm, 1)
                    bleed_h = round((mb_w - tb_w) / 2, 1)
                    bleed_v = round((mb_h - tb_h) / 2, 1)
                    bleed_mm = round(max(bleed_h, bleed_v), 1)
        except Exception:
            pass

        if tb_w and tb_h:
            notes.append(f'Trim size (TrimBox): {tb_w} × {tb_h} mm')
            notes.append(f'Full page (MediaBox): {mb_w} × {mb_h} mm')
            if bleed_mm and bleed_mm > 0:
                notes.append(f'Bleed: {bleed_mm} mm')
            else:
                notes.append('No bleed detected (TrimBox equals MediaBox).')
        else:
            notes.append(f'Page size (MediaBox): {mb_w} × {mb_h} mm')
            if proof_type != 'art':
                notes.append('No TrimBox found. Add a TrimBox before submitting press-ready files.')
            else:
                notes.append('No TrimBox found (art proof — no finishing panel expected). '
                             'Add a TrimBox before submitting press-ready files.')

        # Compare against expected dimensions. A locked die template wins over the
        # spec sheet, which wins over brand_config.
        tmpl_spec = template.get('spec', {})
        spec_w = tmpl_spec.get('trim_width_mm') or matched_spec.get('trim_width_mm') or brand_config.get('spec_width_mm')
        spec_h = tmpl_spec.get('trim_height_mm') or matched_spec.get('trim_height_mm') or brand_config.get('spec_height_mm')
        dim_ref = (tb_w, tb_h) if tb_w else (mb_w, mb_h)
        dim_label = 'trim' if tb_w else 'page'

        # A converter's die-line layout PDF can carry a page/TrimBox sized to
        # the full artboard (dimension callouts, a color legend, a vendor
        # footer) rather than the actual trim — the artboard is legitimate
        # overhang, not a defect. When the locked die declares where to find
        # its real print/slit box (a named vector layer), read that instead
        # of trusting TrimBox/MediaBox. Falls back to the line above,
        # unchanged, when no locator is set or no matching rectangle is found.
        _locator = template.get('die_box_locator')
        if _locator and _locator.get('ocg_layer'):
            _accepted_wh = tmpl_spec.get('accepted_trims_mm') or []
            _die_tol = 2.0
            _hit_rect = None
            for (rx0, ry0, rx1, ry1) in _extract_layer_rects(pdf_path, _locator['ocg_layer']):
                rw, rh = round(rx1 - rx0, 2), round(ry1 - ry0, 2)
                for (aw, ah) in _accepted_wh:
                    if ((abs(rw - aw) <= _die_tol and abs(rh - ah) <= _die_tol) or
                       (abs(rw - ah) <= _die_tol and abs(rh - aw) <= _die_tol)):
                        _hit_rect = (rw, rh)
                        break
                if _hit_rect:
                    break
            if _hit_rect:
                dim_ref = _hit_rect
                dim_label = f'die box ({_locator["ocg_layer"]} layer)'
                notes.append(
                    f'Die box read from the {_locator["ocg_layer"]} layer: {_hit_rect[0]:g} × '
                    f'{_hit_rect[1]:g} mm. Page/trim size ({mb_w} × {mb_h} mm) includes dimension '
                    'callouts and a vendor legend — treated as overhang, not the trim.')

        # A die may accept several valid layouts (e.g. useable print area OR the
        # full slit × cut length for a shrink sleeve). Match against any of them.
        accepted = [list(p) for p in (tmpl_spec.get('accepted_trims_mm') or [])]
        if spec_w and spec_h and [spec_w, spec_h] not in accepted:
            accepted.insert(0, [spec_w, spec_h])

        if not CHECK_TRIM_DIMENSION:
            # Disabled by configuration (runs 73096882 / 7f8ce432: 30 false
            # CRITICALs). On a converter's proof sheet every page box —
            # MediaBox, CropBox, TrimBox, BleedBox — is the full sheet (artwork
            # plus the approval block), not the artwork trim; until a proof
            # layout can be told from a press-ready file, this comparison
            # cannot be right. The measured size is still recorded as a note.
            notes.append('Trim-dimension check DISABLED by configuration (CHECK_TRIM_DIMENSION) — '
                         'a proof sheet\'s page box is not the artwork trim.')
        elif dim_ref[0] and accepted:
            tol = 2.0  # mm

            def _fits(pair):
                a, b = pair
                return ((abs(dim_ref[0] - a) <= tol and abs(dim_ref[1] - b) <= tol) or
                        (abs(dim_ref[0] - b) <= tol and abs(dim_ref[1] - a) <= tol))

            hit = next((p for p in accepted if _fits(p)), None)
            if hit:
                if template:
                    notes.append(f'Dimensions match locked die {template.get("template_id")}: '
                                 f'{hit[0]} × {hit[1]} mm ✓')
                else:
                    notes.append(f'Dimensions match spec: {hit[0]} × {hit[1]} mm ✓')
            elif spec_w and spec_h:
                # ≥1.9× scale difference indicates a multi-panel flat/die-cut layout where
                # the TrimBox captures all panels unfolded (front+back+gusset) while the spec
                # stores the finished single-panel size. Flag as a note, not a critical error.
                scale = max(dim_ref[0] / spec_w, dim_ref[1] / spec_h,
                            dim_ref[0] / spec_h, dim_ref[1] / spec_w)
                if scale >= 1.9:
                    notes.append(
                        f'File {dim_label} size ({dim_ref[0]} × {dim_ref[1]} mm) appears to be a '
                        f'multi-panel layout — spec finished size is {spec_w} × {spec_h} mm. '
                        'Verify overall layout dimensions with your print supplier.'
                    )
                else:
                    issues.append({'severity': 'critical',
                                   'message': f'Dimension mismatch — {dim_label} size is '
                                              f'{dim_ref[0]} × {dim_ref[1]} mm, '
                                              f'spec requires {spec_w} × {spec_h} mm (±2 mm). '
                                              'Verify the artwork size with your print supplier before going to press.'})

        # ── Spot / Pantone colors ─────────────────────────────────────────────
        spot_colors = sorted(_extract_spot_colors(doc))
        if spot_colors:
            notes.append(f'Spot colors in file: {", ".join(spot_colors)}')
        else:
            notes.append('No spot colors detected (process CMYK / RGB only).')

        # Validate required spot colors from spec sheet. The sheet parser emits
        # the key as 'pms_spot_colors' (app.py) — the old 'spot_colors' lookup
        # never matched, so this whole validation was silently dead. Check the
        # real key first, with the legacy spellings as fallbacks.
        req_spots_raw = (
            matched_spec.get('pms_spot_colors')
            or matched_spec.get('spot_colors')
            or matched_spec.get('pms colors')
            or ''
        )
        if req_spots_raw and not CHECK_SPOT_COLOR:
            # Disabled by configuration (runs 73096882 / 7f8ce432: 46 false
            # CRITICALs — DeviceCMYK separations read as near-white). Recorded
            # on the result as a disabled check, which does not block CLEAN.
            notes.append('Spot-colour check DISABLED by configuration (CHECK_SPOT_COLOR) — '
                         'required separations were not compared.')
        elif req_spots_raw:
            # Filter out blank/placeholder values like "PMS --", "--", "-", "N/A", "TBD"
            _PLACEHOLDER = re.compile(r'^[-–—]+$|^n/?a$|^tbd$|^none$|^pms\s*[-–—]+$', re.I)
            # ReadyDoc delimits pms_spot_colors with " | ", not ",". Splitting only
            # on comma left a multi-color cell as one unsplittable token that could
            # never match a single-color PDF separation.
            req_spots = [
                s.strip() for s in re.split(r'[,|;]', req_spots_raw)
                if s.strip() and not _PLACEHOLDER.match(s.strip())
            ]

            # Parallel to pms_spot_colors — the master list column the check
            # never read. Reading both turns "name not found" from ambiguous
            # (wrong artwork? wrong master-list entry?) into decided: a render
            # of the artwork already exists (400 DPI, from OCR) and sampling it
            # says which record the evidence favors.
            req_hex_raw = matched_spec.get('hex_spot_colors') or ''
            req_hexes = [s.strip() for s in re.split(r'[,|;]', req_hex_raw) if s.strip()]
            sampled_colors = _sample_dominant_colors(img_path) if img_path else []
            # The color each separation actually DEFINES, read from its own
            # tint-transform function (Lab- or CMYK-aware) — more precise than
            # a rendered-pixel sample, and the authoritative comparison when
            # it resolves (job 66dc8e69: these files use a Lab alternate
            # colorspace, which a rendered sample doesn't reliably reflect).
            spot_color_hexes = _extract_spot_color_hexes(doc)

            for i, req in enumerate(req_spots):
                matched_name = _matched_spot_name(req, spot_colors)
                name_ok = matched_name is not None
                req_hex = req_hexes[i] if i < len(req_hexes) else None
                computed = spot_color_hexes.get(matched_name) if matched_name else None

                if computed and computed.get('unresolved'):
                    # Neither CMYK nor Lab — say so; "does not match" would be
                    # asserting something this can't actually verify.
                    issues.append({'severity': 'review', 'message': (
                        f'Spot color "{req}" — could not evaluate this separation\'s color '
                        f'({computed["unresolved"]}). Verify the color manually against the spec '
                        f'sheet\'s hex ({req_hex}).')})
                    continue

                if req_hex and _hex_channels(req_hex) is None:
                    # A malformed spec value ("HEX F43BF", "HEX 4E2CID", "HX FF9015")
                    # must never quietly drop out of the comparison — that reads
                    # as a pass. Say it could not be evaluated, then fall back to
                    # the name match alone.
                    issues.append({'severity': 'review', 'message': (
                        f'Spot color "{req}" — could not evaluate — spec value "{req_hex}" is not a '
                        'valid hex colour. Correct it in the master list.')})
                    req_hex = None

                if computed and computed.get('name_only'):
                    # A DeviceCMYK-defined separation: a naive CMYK->RGB
                    # conversion is not good enough to compare against a spec hex
                    # (PANTONE 638 C at [.82 0 .16 0] converts to ~#2DFFD7 against
                    # 00ACD8), and no CMYK profile is wired in. Name-match only —
                    # an honest check; a bad conversion against a tight tolerance
                    # is not. Never falls back to the rendered-pixel sample either.
                    if not name_ok:
                        issues.append({'severity': 'warning', 'message': (
                            f'Required spot color "{req}" (from spec sheet) not found in the PDF. '
                            'Verify color setup with your designer before sending to print.')})
                    continue

                computed_hex = computed.get('hex') if computed else None
                color_delta = _hex_channel_delta(req_hex, computed_hex) if (computed_hex and req_hex) else None

                if name_ok and color_delta is not None:
                    # The computed hex (read directly from the separation's own
                    # tint-transform function) is the authoritative comparison
                    # when it resolves. A Lab/CMYK -> sRGB conversion cannot
                    # round-trip exactly, so this is a tiered tolerance on the
                    # delta, not a binary match/no-match — and the delta is
                    # always stated, so the size of any disagreement is visible.
                    if color_delta <= 8:
                        continue  # within conversion tolerance — pass, no finding
                    elif color_delta <= 20:
                        issues.append({'severity': 'warning', 'message': (
                            f'Spot color "{req}" — computed {computed_hex}, spec {req_hex}, max '
                            f'channel delta {color_delta}. Larger than normal Lab/CMYK conversion '
                            'rounding (±8) but not clearly a wrong ink — verify visually before '
                            'treating this as an error.')})
                    else:
                        issues.append({'severity': 'critical', 'message': (
                            f'Spot color "{req}" — computed {computed_hex}, spec {req_hex}, max '
                            f'channel delta {color_delta}. The artwork may be built in the wrong '
                            'color despite the correct label. Verify color setup with your designer '
                            'before going to press.')})
                    continue

                # No resolved computed-hex evidence (unmatched separation, or
                # the required/computed hex didn't parse) — degrade to the
                # rendered-pixel-sample comparison, same as before this existed.
                hex_ok = (any(_hex_close(req_hex, s) for s in sampled_colors)
                         if (req_hex and sampled_colors) else None)  # None = no evidence either way

                if name_ok and hex_ok is not False:
                    continue  # matches by name, and nothing contradicts it by color — silent pass

                if name_ok and hex_ok is False:
                    # The expensive case: correctly labeled, wrong ink. A designer
                    # copying a swatch's name without re-picking its color lands here.
                    issues.append({'severity': 'critical', 'message': (
                        f'Spot color "{req}" — the separation name matches, but the rendered color '
                        f'does not match the spec sheet\'s hex ({req_hex}). The artwork may be built '
                        'in the wrong color despite the correct label. Verify color setup with your '
                        'designer before going to press.')})
                elif not name_ok and hex_ok is True:
                    # The rendered color is right; only the NAME on the spec sheet is
                    # wrong. Say so plainly and point at the master list, not the designer —
                    # a finding that only reports the disagreement makes the reader do
                    # the work the tool exists to do.
                    _found = ', '.join(spot_colors) if spot_colors else 'no separations detected'
                    issues.append({'severity': 'review', 'message': (
                        f'Spot color NAME mismatch, color correct — the spec sheet requires '
                        f'"{req}", but no separation with that name is in the file (file uses: '
                        f'{_found}). The rendered color matches the spec sheet\'s own hex ({req_hex}), '
                        'so the artwork appears to be built correctly and the PMS number on the spec '
                        'sheet or brand guide is the likely error, not the artwork. Confirm the '
                        'correct PMS number against the brand guide\'s hex value.')})
                elif not name_ok and hex_ok is False:
                    issues.append({'severity': 'warning', 'message': (
                        f'Required spot color "{req}" (from spec sheet) not found in the PDF, and '
                        f'the rendered color does not match the spec sheet\'s hex ({req_hex}) either. '
                        'Verify color setup with your designer before sending to print.')})
                else:
                    # No hex on file for this slot, or no render to sample against —
                    # degrade to the original name-only finding rather than guess.
                    issues.append({'severity': 'warning', 'message': (
                        f'Required spot color "{req}" (from spec sheet) not found in the PDF. '
                        'Verify color setup with your designer before sending to print.')})

        # ── Die line detection ────────────────────────────────────────────────
        die_spots  = [c for c in spot_colors
                      if any(kw in c.lower().replace('_', ' ') for kw in _DIELINE_KEYWORDS)]
        ocg_names  = _get_ocg_names(doc)
        die_layers = [l for l in ocg_names
                      if any(kw in l.lower().replace('_', ' ') for kw in _DIELINE_KEYWORDS)]

        die_required = bool(tmpl_spec.get('die_line_required') or matched_spec.get('die_line_required'))
        if die_spots:
            notes.append(f'Die line spot color detected: {", ".join(die_spots)} ✓')
        elif die_layers:
            notes.append(f'Die line layer detected: {", ".join(die_layers)} ✓')
        else:
            die_sev = 'critical' if die_required else 'warning'
            _die_src = ('the locked die template' if tmpl_spec.get('die_line_required')
                        else 'the master spec sheet')
            issues.append({'severity': die_sev,
                           'message': 'No die line spot color or layer detected. '
                                      'Expected a spot color named "Dieline", "CutContour", "Die", '
                                      'or similar. Verify die lines are present and correctly labeled '
                                      'in the file before sending to print.'
                                      + (f' Die line is required per {_die_src}.' if die_sev == 'critical' else '')})

        # ── RGB content ───────────────────────────────────────────────────────
        has_rgb = False
        for xref in range(1, doc.xref_length()):
            try:
                obj = doc.xref_object(xref, compressed=False)
                if '/DeviceRGB' in obj or '/CalRGB' in obj:
                    has_rgb = True
                    break
            except Exception:
                continue
        if has_rgb:
            notes.append('RGB objects detected in PDF (may include ICC profiles or embedded images — '
                         'verify CMYK output intent with your print supplier if color accuracy is critical).')
        else:
            notes.append('Color mode: CMYK — no RGB content detected ✓')

        # ── Material type ─────────────────────────────────────────────────────
        # Extract from native PDF text (press proof forms list material in the
        # finishing/job info panel as editable text, so PyMuPDF reads it exactly).
        pdf_text = '\n'.join(doc[i].get_text() for i in range(len(doc)))
        material_found = None

        _MATERIAL_KWS = ['pet', 'opp', 'bopp', 'foil', 'metallocene', 'soft touch',
                         'matte', 'gloss', 'kraft', 'paper', 'film', 'substrate',
                         'label', 'liner', 'shrink', 'laminate']

        def _looks_like_material(text: str) -> bool:
            tl2 = text.lower()
            return bool(re.search(r'#\d{3,4}', text)) or any(kw in tl2 for kw in _MATERIAL_KWS)

        # First try an explicit material code like "#781 PET Soft Touch on #858..."
        m = re.search(
            r'(#\d{3,4}[^\n]{5,80}(?:pet|opp|bopp|pe|pp|foil|metallocene|'
            r'soft\s*touch|matte|gloss|kraft|paper)[^\n]{0,60})',
            pdf_text, re.IGNORECASE
        )
        if m:
            material_found = m.group(1).strip()
        else:
            # Fallback: "Material Order: ..." or "Material: ..." lines
            m = re.search(
                r'material\s*(?:order\s*)?[:\-]?\s*([^\n]{5,120})',
                pdf_text, re.IGNORECASE
            )
            if m:
                candidate = m.group(1).strip().rstrip('.,;')
                # Only accept if it actually looks like a material (reject status stamps like "APPROVED")
                if _looks_like_material(candidate):
                    material_found = candidate

        if material_found:
            # Clean up: truncate if the regex grabbed too much surrounding text
            material_found = material_found[:120].strip()
            notes.append(f'Material: {material_found}')
            # Validate against required material — spec sheet takes priority over brand_config
            req_mat = (matched_spec.get('material') or brand_config.get('required_material', '')).strip()
            # Normalize whitespace (collapse newlines/extra spaces) before comparing so that
            # a material string split across two PDF text lines still matches the spec value.
            _norm = lambda s: re.sub(r'\s+', ' ', s).strip()
            if req_mat and _norm(req_mat).lower() not in _norm(material_found).lower():
                _req_layers, _file_layers = _substrate_layers(req_mat), _substrate_layers(material_found)
                if _req_layers and _req_layers == _file_layers:
                    # Same laminate structure, described two ways — the master list
                    # names each ply with its grade/finish ("Karess Soft Touch Matte
                    # PET / White 48ga METPET / 3.0mil Clear LLDPE"), a converter
                    # sidebar abbreviates it ("PET / MET-PET / LLDPE - 4.5 mil").
                    notes.append(f'Material structure matches the spec ({" / ".join(_req_layers)}); '
                                 'the file abbreviates ply grades and finishes.')
                else:
                    issues.append({'severity': 'warning',
                                   'message': f'Material mismatch — file specifies "{material_found}", '
                                              f'but spec requires "{req_mat}". '
                                              'Confirm substrate with your print supplier before going to press.'})
        else:
            if proof_type == 'art':
                notes.append('Material type: not detected (art proof — no finishing panel expected).')
            else:
                notes.append('Material type: not detected in PDF text. '
                             'If this is a press proof, verify the material spec in the finishing section '
                             'of the proof form manually.')

        # ── Locked die template note ──────────────────────────────────────────
        if template:
            _mm = template.get('mm', {})
            _sha = None
            if DIE_TEMPLATES_AVAILABLE:
                _sha = _die_templates.die_sha256(template)
            _sha_txt = _sha[:12] if _sha else 'pending (fixture not committed)'
            _panels = '|'.join(p['name'] for p in template.get('panel_map', []))
            notes.append(
                f'Locked die: {template.get("template_id")} v{template.get("template_version")} '
                f'({template.get("die_product_id", "")}) — layflat {_mm.get("layflat")} mm, '
                f'print {_mm.get("print_w")} × {_mm.get("print_h")} mm, slit {_mm.get("slit_w")} mm. '
                f'Panels: {_panels}. Fixture sha {_sha_txt}.')

        # ── Spec sheet match note ─────────────────────────────────────────────
        if matched_spec:
            flavor_label = matched_spec.get('flavor') or matched_spec.get('sku') or 'Unknown'
            sku_part = f" · SKU {matched_spec['sku']}" if matched_spec.get('sku') and matched_spec.get('sku') != matched_spec.get('flavor') else ''
            notes.append(f'Matched spec: {flavor_label}{sku_part}')
            if matched_spec.get('wind_direction'):
                wd = matched_spec['wind_direction']
                notes.append(f'Expected wind direction from spec sheet: {_WIND_LABELS.get(wd, wd)}')

        # ── Page count ────────────────────────────────────────────────────────
        if len(doc) > 1:
            issues.append({'severity': 'warning',
                           'message': f'PDF has {len(doc)} pages. Artwork files should be '
                                      'single-page. Verify only page 1 is the artwork and '
                                      'remove any blank, template, or approval pages.'})

    except Exception as e:
        issues.append({'severity': 'warning', 'message': f'Print spec analysis error: {e}'})
    finally:
        doc.close()

    return {
        'issues': issues,
        'notes': notes,
        'spot_colors': spot_colors if 'spot_colors' in locals() else [],
        'dimensions': {
            'mediabox_mm': [mb_w, mb_h] if 'mb_w' in locals() else None,
            'trimbox_mm':  [tb_w, tb_h] if tb_w else None,
            'bleed_mm':    bleed_mm,
        },
    }


# ── Summary ───────────────────────────────────────────────────────────────────

def _build_summary(results: list) -> dict:
    total = len(results)
    counts = {'clean': 0, 'incomplete': 0, 'info': 0, 'review': 0, 'suspect': 0, 'warning': 0,
              'critical': 0, 'error': 0}
    for r in results:
        sev = r.get('severity', 'error')
        counts[sev] = counts.get(sev, 0) + 1

    total_crits = sum(r.get('critical_count', 0) for r in results)
    total_warns = sum(r.get('warning_count', 0) for r in results)

    # Errored files produced NO checks — they are not "clean," and "0 Critical"
    # is meaningless while any file crashed. Count and surface them separately so
    # the dashboard can never show green over a run that half-failed.
    errored = [r for r in results if r.get('error')]
    errored_count = len(errored)
    checked_count = total - errored_count
    if errored_count:
        run_line = (f'{total} proofed · {errored_count} errored · {checked_count} checked. '
                    f'"0 Critical" does not apply — {errored_count} file(s) produced no results.')
    else:
        run_line = f'{total} proofed · {checked_count} checked.'

    # Verification completeness — "not checked" must never read as "checked and
    # fine." A reviewer sees, in one line, how many SKUs were fully verified.
    not_verified = [r for r in results if not r.get('fully_verified', True) and not r.get('error')]
    fully_verified_count = total - len(not_verified) - counts.get('error', 0)
    if not_verified:
        # Distinct check names, friendly-labeled — not the per-file joined strings
        # (which produced "netwt, netwt, prep, prep").
        _friendly = {'netwt': 'net weight', 'prep': 'prep block', 'nfp': 'front vs NFP',
                    'panel': 'approved nutrition panel'}
        _keys = sorted({c for r in not_verified for c in r.get('unverified_checks', [])})
        _names = ', '.join(_friendly.get(k, k) for k in _keys)
        verification_line = (
            f'{fully_verified_count} of {total} SKUs fully verified; '
            f'{len(not_verified)} could NOT be fully checked '
            f'(incomplete: {_names or "see files"}). Resolve before relying on this run.')
    else:
        verification_line = f'All {total} SKUs fully verified.'

    fda_crits = []
    for r in results:
        for issue in r.get('checks', {}).get('fda', {}).get('issues', []):
            if issue['severity'] == 'critical':
                fda_crits.append({'file': r['filename'], 'message': issue['message']})

    # Approved-nutrition-panel verification — its own one-line count, separate
    # from verification_line above: how many SKUs were checked against a
    # signed-off panel of record versus how many were not (missing, still a
    # draft, differ, or superseded). Only counts files that carry the check
    # (checks['panel'] is ProDough/ReadyDoc-specific — see _proof_single).
    _panel_statuses = [r.get('checks', {}).get('panel', {}).get('status')
                       for r in results if not r.get('error') and r.get('checks', {}).get('panel')]
    panel_verified_count = sum(1 for s in _panel_statuses if s == 'VERIFIED')
    panel_not_verified_count = len(_panel_statuses) - panel_verified_count
    if _panel_statuses:
        panel_verification_line = (
            f'{panel_verified_count} of {len(_panel_statuses)} SKUs verified against an approved '
            f'nutrition panel; {panel_not_verified_count} were not '
            '(missing panel, not yet approved, differs, or superseded).')
    else:
        panel_verification_line = ''

    # Run-level panel-feed health: every fetch attempt this run, regardless of
    # whether the result made it into checks['panel'] for this brand mode. A
    # uniform failure across every SKU is the signature of a configuration
    # problem (a rejected token, a wrong URL) — not of dozens of missing panel
    # records — and the report should say so rather than leaving the reader to
    # infer it (run cd4a2150: 38 SKUs, 38 HTTP 401s, reported as PANEL_MISSING
    # on all of them; an hour went into checking whether the panels were filed
    # before anyone looked at the token). Modeled on app.py's
    # _master_feed_status for the same reason: a broken feed must never
    # masquerade as "nothing filed."
    _reasons = [r.get('panel_fetch_reason') for r in results
               if not r.get('error') and r.get('panel_fetch_reason')]
    _reason_counts = {}
    for _r in _reasons:
        _reason_counts[_r] = _reason_counts.get(_r, 0) + 1
    _n_lookups = len(_reasons)
    _n_disabled = _reason_counts.get('disabled', 0)

    if _n_lookups == 0:
        panel_feed_status = {'ok': True, 'level': 'none', 'message': ''}
    elif _n_disabled == _n_lookups:
        panel_feed_status = {'ok': False, 'level': 'disabled', 'message': (
            'ReadyDoc panel integration NOT CONFIGURED — READYDOC_URL / READYDOC_TOKEN unset '
            'on this service. 0 lookups attempted.')}
    elif _reason_counts.get('check_only') == _n_lookups:
        panel_feed_status = {'ok': True, 'level': 'check_only', 'message': (
            'Check only — ReadyDoc was not contacted. No panel lookup and no version filed.')}
    else:
        _attempted = _n_lookups - _n_disabled
        _reason_label = {
            'no_panel_values': ('a panel on file that carries no typed values (file-only '
                                'approval) — nutrition cannot be verified against it. Values need '
                                'loading in ReadyDoc'),
            'no_panel': 'a product with no nutrition panel on file',
            'product_not_found': 'no product in ReadyDoc for that GTIN/SKU',
            'not_found': '404 without saying whether the product, the panel or its values are missing',
            'unauthorized': 'HTTP 401 (token rejected)',
            'server_error': 'a server error',
            'network': 'a network/timeout failure',
            'check_only': 'check-only (ReadyDoc was not contacted)',
        }
        # The one non-'ok'/'disabled' reason, if it accounts for every attempt
        # — that uniformity is what marks this a configuration problem rather
        # than a mix of genuinely different outcomes across SKUs.
        _non_ok = {k: v for k, v in _reason_counts.items() if k not in ('ok', 'disabled')}
        if _non_ok and sum(_non_ok.values()) == _attempted and len(_non_ok) == 1:
            _reason, _count = next(iter(_non_ok.items()))
            _label = _reason_label.get(_reason, _reason)
            _is_config = _reason in ('unauthorized', 'server_error', 'network')
            _tail = (' This is a configuration problem, not missing panel data — check '
                    'READYDOC_TOKEN on this service.' if _is_config else '')
            panel_feed_status = {
                'ok': _reason in ('not_found', 'no_panel', 'product_not_found'), 'level': _reason,
                'message': (f'ReadyDoc panel integration: {_attempted} lookups attempted, '
                           f'{_count} returned {_label}.{_tail}'),
            }
        else:
            _n_ok = _reason_counts.get('ok', 0)
            _breakdown = '; '.join(f'{v} {_reason_label.get(k, k).split(" — ")[0]}'
                                   for k, v in sorted(_non_ok.items()))
            panel_feed_status = {'ok': True, 'level': 'mixed', 'message': (
                f'ReadyDoc panel integration: {_attempted} lookups attempted, '
                f'{_n_ok} returned a panel record' + (f'; {_breakdown}' if _breakdown else '') + '.')}

    return {
        'total_files': total,
        'severity_counts': counts,
        'total_critical_issues': total_crits,
        'total_warning_issues': total_warns,
        'fda_critical_issues': fda_crits,
        'fully_verified_count': fully_verified_count,
        'not_fully_verified_count': len(not_verified),
        'verification_line': verification_line,
        'panel_verified_count': panel_verified_count,
        'panel_not_verified_count': panel_not_verified_count,
        'panel_verification_line': panel_verification_line,
        'panel_feed_status': panel_feed_status,
        'errored_count': errored_count,
        'checked_count': checked_count,
        'errored_files': [{'file': r.get('filename', ''), 'error': str(r.get('error', ''))}
                          for r in errored],
        'run_line': run_line,
    }
