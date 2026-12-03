"""
File finished proofing jobs into ReadyDoc.

Why this exists: ReadyDoc holds the artwork version history the QA team reads —
which revision is current, what the checks said, who released it. That history
should not depend on anyone remembering to record it. This service already
receives every file Shaun sends and every proof Mike returns, and already
rasterises and checks them, so it is the natural place for the record to come
from. The version files itself as a side effect of the check.

Entirely optional and fails quietly. With READYDOC_URL or READYDOC_TOKEN unset,
publish_job() is a no-op and proofing behaves exactly as it did before. A
network error is logged and swallowed — a ReadyDoc outage must never fail a
proofing run that otherwise succeeded.

A check-only job (file_to_readydoc false) contacts ReadyDoc for nothing: no
version, no results, no file attach, no notes, no status change, and no panel
or snapshot read. Every outbound request goes through _get / _post /
_post_multipart — there is no other client, no webhook, and no retry loop —
and those three refuse before opening a socket when the job is check-only.
publish_job_async is the background filer; it does not start that thread for
a check-only job, and publish_job checks the job id again in case something
calls it later.

Env:
  READYDOC_URL    base URL, e.g. https://start.powder-ops.com
  READYDOC_TOKEN  same value as PRODUCT_MASTER_TOKEN on the ReadyDoc service
"""
import contextvars
import json
import mimetypes
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

_TIMEOUT = 15

# Map this engine's check keys onto names a human reads in the QA queue.
_CHECK_LABEL = {
    'gtin': 'GTIN / barcode',
    'netwt': 'Nutrition panel vs net weight',
    'nfp': 'Nutrition Facts panel',
    'front_callout': 'Front call-outs vs nutrition panel',
    'panel': 'Nutrition panel vs approved (ReadyDoc)',
    'eyemark': 'Eyemark',
    'spelling': 'Spelling & brand names',
    'fda': 'FDA compliance',
    'prep': 'Prep block type',
    'ingredients': 'Ingredient statement changes',
    'claims': 'Claims review',
    'specs': 'Print specs & dimensions',
    'wind': 'Wind direction',
    'item_reference': 'Converter item reference vs SKU',
}

# The engine grades issues critical / warning / suspect / review / info;
# ReadyDoc stores only pass / fail / warn (server clamps anything else to warn
# anyway). Info is a note, not a finding, so it does not travel. suspect and
# review are real findings — "the tool's read is doubtful" or "needs a human
# look" — and must never be silently dropped into a false pass.
_SEVERITY = {'critical': 'fail', 'warning': 'warn', 'suspect': 'warn', 'review': 'warn'}

# Check-block statuses that mean "not evaluated" — must file as warn, never
# pass, even when the block carries no graded issues. PANEL_MISSING/
# PANEL_NOT_APPROVED/PANEL_SUPERSEDED/PANEL_UNAVAILABLE are the
# approved-nutrition-panel gate: none of them says the artwork is wrong, only
# that nothing outside the artwork has confirmed it yet — that must never
# read as a pass either.
_UNVERIFIED_STATUSES = {'UNVERIFIED', 'UNKNOWN', 'UNCLASSIFIED', 'NOT_RUN', 'SUSPECT', 'PANEL_NO_VALUES',
                        'PANEL_MISSING', 'PANEL_NOT_APPROVED', 'PANEL_SUPERSEDED',
                        'PANEL_UNAVAILABLE'}


def enabled() -> bool:
    return bool(os.environ.get('READYDOC_URL') and os.environ.get('READYDOC_TOKEN'))


# Check-only jobs. The context var covers the proof thread and the file-level
# worker pool (ThreadPoolExecutor copies the submitting context). The job-id
# set covers the background publish thread, which starts with a fresh context,
# and any later call that only has the job id.
_calls_allowed = contextvars.ContextVar('readydoc_calls_allowed', default=True)
_suppressed_jobs = set()
_suppressed_lock = threading.Lock()


class ReadyDocSkipped(Exception):
    """Raised instead of opening a socket for a check-only job."""


def set_calls_allowed(allowed: bool):
    """Block (False) or allow ReadyDoc HTTP on the current context. Returns a reset token."""
    return _calls_allowed.set(bool(allowed))


def reset_calls_allowed(token) -> None:
    _calls_allowed.reset(token)


def calls_allowed() -> bool:
    return bool(_calls_allowed.get())


def suppress_job(job_id: str) -> None:
    """Remember a check-only job id so publish cannot file it from another thread."""
    if job_id:
        with _suppressed_lock:
            _suppressed_jobs.add(str(job_id))


def job_suppressed(job_id) -> bool:
    if not job_id:
        return False
    with _suppressed_lock:
        return str(job_id) in _suppressed_jobs


def _guard() -> None:
    """Refuse before any socket. Callers that catch Exception already fail soft."""
    if not _calls_allowed.get():
        raise ReadyDocSkipped('check-only job: ReadyDoc not contacted')


def _post(path: str, payload: dict) -> dict:
    _guard()
    base = os.environ['READYDOC_URL'].rstrip('/')
    token = os.environ['READYDOC_TOKEN']
    req = urllib.request.Request(
        f'{base}{path}?token={urllib.parse.quote(token)}',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'User-Agent': 'artwork-proofing'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode('utf-8') or '{}')


def _get(path: str, params: dict) -> dict:
    _guard()
    base = os.environ['READYDOC_URL'].rstrip('/')
    token = os.environ['READYDOC_TOKEN']
    q = dict(params or {})
    q['token'] = token
    url = f'{base}{path}?' + urllib.parse.urlencode({k: v for k, v in q.items() if v})
    req = urllib.request.Request(url, headers={'User-Agent': 'artwork-proofing'}, method='GET')
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode('utf-8') or '{}')


def _post_multipart(path: str, fields: dict, file_path: str, file_field: str = 'files') -> dict:
    """POST a single file as multipart/form-data (stdlib only — no new deps).

    _guard runs before the file is read, so a check-only job does not touch
    the socket or the bytes.

    Mirrors _post's auth (READYDOC_TOKEN query param). `fields` are sent as
    plain form fields alongside the file (ReadyDoc's ingest/files route reads
    `kind` this way); `file_field` matches the multer field name on that route.
    """
    _guard()
    base = os.environ['READYDOC_URL'].rstrip('/')
    token = os.environ['READYDOC_TOKEN']
    boundary = 'readydoc-boundary-' + os.urandom(16).hex()

    with open(file_path, 'rb') as fh:
        file_bytes = fh.read()
    filename = os.path.basename(file_path)
    content_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'

    body = bytearray()
    for key, value in (fields or {}).items():
        body += f'--{boundary}\r\n'.encode()
        body += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
        body += f'{value}\r\n'.encode()
    body += f'--{boundary}\r\n'.encode()
    body += (f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\n').encode()
    body += f'Content-Type: {content_type}\r\n\r\n'.encode()
    body += file_bytes
    body += f'\r\n--{boundary}--\r\n'.encode()

    req = urllib.request.Request(
        f'{base}{path}?token={urllib.parse.quote(token)}',
        data=bytes(body),
        headers={
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'User-Agent': 'artwork-proofing',
        },
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode('utf-8') or '{}')


def _attach_file(version_id: str, kind: str, file_path) -> None:
    """Attach one file (preview PNG or print PDF) to a just-ingested version.

    Best-effort: a missing path, a 503 (ReadyDoc's R2 storage not configured),
    or any other failure is logged and swallowed — the JSON ingest already
    succeeded, and a thumbnail is a nice-to-have, never a reason to fail the
    proof run.
    """
    if not file_path or not os.path.exists(file_path):
        return
    try:
        _post_multipart(f'/api/artwork/ingest/{version_id}/files', {'kind': kind}, file_path)
    except urllib.error.HTTPError as exc:
        body = ''
        try:
            body = exc.read().decode('utf-8')[:200]
        except Exception:
            pass
        print(f'[readydoc] file attach ({kind}): HTTP {exc.code} {body}')
    except Exception as exc:
        print(f'[readydoc] file attach ({kind}): {exc}')


def fetch_prior_snapshot(gtin=None, sku=None) -> dict:
    """Return the most recent stored label snapshot for this product from
    ReadyDoc's artwork history, or None. Never raises — a ReadyDoc outage or a
    first-ever proof simply yields no prior version to compare against.

    A check-only job returns None without a request; the caller falls back to
    local history only if it chooses to.

    Endpoint assumption: GET /api/artwork/snapshot?gtin=&sku= returning
    {"snapshot": {...}} (or the snapshot object directly). Adjust here if the
    ReadyDoc read route differs.
    """
    if not calls_allowed():
        return None
    if not enabled() or (not gtin and not sku):
        return None
    try:
        data = _get('/api/artwork/snapshot', {'gtin': gtin, 'sku': sku})
    except ReadyDocSkipped:
        return None
    except Exception as exc:
        print(f'[readydoc] snapshot fetch: {exc}')
        return None
    if isinstance(data, dict):
        snap = data.get('snapshot', data)
        return snap if isinstance(snap, dict) and snap.get('ingredients') is not None else None
    return None


def log_panel_endpoint_once() -> None:
    """Print the endpoint this run will call for approved panels, once, token
    redacted. A GTIN/SKU key mismatch or a wrong base URL is otherwise
    invisible — nothing about a fetch that returns 'not_found' distinguishes
    a genuinely unfiled panel from a request that never reached the right
    route at all. Call once per run (job-level), not once per SKU."""
    if not calls_allowed():
        print('[readydoc] check-only job — ReadyDoc will not be contacted')
        return
    if not enabled():
        print('[readydoc] panel integration: NOT CONFIGURED (READYDOC_URL / READYDOC_TOKEN unset)')
        return
    base = os.environ['READYDOC_URL'].rstrip('/')
    print(f'[readydoc] panel integration: GET {base}/api/products/nutrition-panel?gtin=...&sku=...&token=***')


def fetch_approved_panel(gtin=None, sku=None):
    """The nutrition panel of record for a product, from ReadyDoc's
    Products -> Nutrition panels tab.

    Returns (data, reason) — data is the panel dict on success, else None.
    reason is one of:
      'ok'            panel record returned (draft or approved)
      'disabled'      READYDOC_URL / READYDOC_TOKEN not set
      'product_not_found'  HTTP 404 — no product in ReadyDoc for this GTIN/SKU
      'no_panel'           HTTP 404 — product found, no nutrition panel on file
      'no_panel_values'    HTTP 404 — a panel is on file but carries no typed
                           values (file-only approval)
      'not_found'     HTTP 404 whose body doesn't say which of the above
      'unauthorized'  HTTP 401/403 — the token was rejected
      'server_error'  HTTP 5xx (or any other unexpected HTTP status)
      'network'       timeout, DNS, connection reset, or any other failure
    Never raises — same fail-soft contract regardless of reason.

    These five used to collapse to the same bare None (PANEL_MISSING: "no
    approved nutrition panel found"), even though only 'not_found' actually
    means that. A rejected token is a configuration failure, not missing
    data — run cd4a2150 reported PANEL_MISSING on all 38 SKUs because every
    lookup got a 401, and an hour went into checking whether the panels were
    filed before anyone looked at the token.

    A 404 is distinct from a 200 with status:"draft" — a draft panel is a
    real record that HAS NOT been approved (PANEL_NOT_APPROVED), while a 404
    means no record exists at all (PANEL_MISSING). Both return values are
    handled by the caller; this function only tells them apart via `reason`.

    Endpoint: GET /api/products/nutrition-panel?gtin=&sku=, returning
    {"sku":, "gtin":, "version":, "status": "draft"|"approved", "panel": {...},
    "front_callouts": {...}, "formula_ref": "F-00069", "formula_version": "1.2", ...}.
    See PROMPT_2 (companion: PROMPT_1 builds this route in the ReadyDoc session)
    for the exact contract. formula_ref / formula_version name the formula the
    panel was approved against; when present, the master-list fill weight is
    used only if its row names the same formula (proof_engine._formula_provenance).
    """
    if not calls_allowed():
        return None, 'check_only'
    if not enabled() or (not gtin and not sku):
        return None, 'disabled'
    try:
        data = _get('/api/products/nutrition-panel', {'gtin': gtin, 'sku': sku})
    except ReadyDocSkipped:
        return None, 'check_only'
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            reason = _classify_panel_404(exc)
            print(f'[readydoc] nutrition-panel: 404 ({reason}) gtin={gtin} sku={sku}')
            return None, reason
        if exc.code in (401, 403):
            print(f'[readydoc] nutrition-panel fetch: HTTP {exc.code} — token rejected')
            return None, 'unauthorized'
        print(f'[readydoc] nutrition-panel fetch: HTTP {exc.code}')
        return None, 'server_error'
    except Exception as exc:
        print(f'[readydoc] nutrition-panel fetch: {exc}')
        return None, 'network'
    if isinstance(data, dict) and data:
        return data, 'ok'
    # A 200 with an empty/non-dict body is functionally "nothing filed."
    return None, 'not_found'


def _classify_panel_404(exc) -> str:
    """Tell the three different 404s apart by their body. ReadyDoc answers 404
    for "no such product", "product but no panel", and — the case that
    matters right now — "approved panel whose panel_json is empty" (a
    file-only approval, `no_panel_values`; every ProDough SKU was in that
    state on 7 Oct). All three used to read as "no panel records found",
    which sent the reader looking for a problem that did not exist.
    Returns 'no_panel_values' | 'no_panel' | 'product_not_found', or
    'not_found' when the body doesn't say which."""
    try:
        body = exc.read().decode('utf-8', 'replace').lower()
    except Exception:
        body = ''
    if 'no_panel_values' in body or 'no panel values' in body:
        return 'no_panel_values'
    if 'product_not_found' in body or re.search(r'product[^"]{0,20}not\s*found', body):
        return 'product_not_found'
    if 'no_panel' in body or 'no nutrition panel' in body or 'panel_not_found' in body:
        return 'no_panel'
    return 'not_found'


def fetch_prior_panel_version(gtin=None, sku=None):
    """The nutrition-panel version this product was last proofed against, or
    None. Detects PANEL_SUPERSEDED: the approved panel has been revised since
    this SKU's last recorded proof, so even a clean match this run deserves a
    conscious re-confirmation rather than being taken as still-current.

    Reuses the same /api/artwork/snapshot endpoint as fetch_prior_snapshot —
    ReadyDoc echoes panel_version back on that record when it was stored at
    ingest time (see publish_job's payload). Degrades to None (no history, an
    older ReadyDoc that doesn't echo it back, or an outage) — PANEL_SUPERSEDED
    simply never fires without it. Never raises.
    """
    if not calls_allowed():
        return None
    if not enabled() or (not gtin and not sku):
        return None
    try:
        data = _get('/api/artwork/snapshot', {'gtin': gtin, 'sku': sku})
    except ReadyDocSkipped:
        return None
    except Exception as exc:
        print(f'[readydoc] prior panel-version fetch: {exc}')
        return None
    if not isinstance(data, dict):
        return None
    v = data.get('panel_version')
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _checks_from_result(result: dict) -> list:
    """Flatten one file's check output into ReadyDoc's flat check list.

    Never files a false pass: an issue whose severity we don't recognize warns
    rather than vanishing, and a check block left UNVERIFIED/UNKNOWN/SUSPECT
    (no graded issues, so nothing below would otherwise fire) files as warn —
    "not evaluated" must never read as "evaluated and fine."
    """
    out = []
    for key, block in (result.get('checks') or {}).items():
        if not isinstance(block, dict):
            continue
        label = _CHECK_LABEL.get(key, key)
        issues = block.get('issues') or []
        graded = []
        for issue in issues:
            sev = issue.get('severity')
            mapped = _SEVERITY.get(sev)
            if mapped is None and sev not in (None, 'info'):
                # A severity this map doesn't know about yet is not "nothing" —
                # warn rather than let an unrecognized finding disappear.
                mapped = 'warn'
            if mapped:
                graded.append((issue, mapped))

        if graded:
            for issue, mapped in graded:
                out.append({
                    'name': f"{label} — {str(issue.get('message', ''))[:80]}",
                    'result': mapped,
                    'detail': str(issue.get('message', ''))[:1000],
                })
            continue

        if block.get('skipped'):
            continue
        # Not applicable to this SKU (eyemark "NA" on a sleeve, a pack with no
        # front call-outs) is no statement about the artwork; "pass" would claim
        # the check looked and found it fine.
        if str(block.get('status', '')).upper() == 'NOT_APPLICABLE':
            continue

        status = str(block.get('status', '')).upper()
        if status in _UNVERIFIED_STATUSES:
            # Lead with the limitation, not reassurance. Prefer the engine's own
            # "not verified" note when it left one; else a generic fallback.
            note = next((n for n in (block.get('notes') or [])
                        if 'not verified' in str(n).lower()), None)
            detail = str(note or f'{label} could not be fully evaluated — not verified.')[:1000]
            out.append({'name': label, 'result': 'warn', 'detail': detail})
            continue

        # No findings worth escalating is itself worth recording: a version
        # showing "eyemark: pass" is the evidence that it was looked at.
        out.append({'name': label, 'result': 'pass'})
    return out


def _gtin_of(result: dict):
    """The barcode actually decoded off the artwork, if there was exactly one.

    Only a single unambiguous decode is used to identify the product. Two
    different barcodes on one file is a finding, not an identification.
    """
    found = (result.get('checks', {}).get('gtin', {}) or {}).get('found_gtins') or []
    uniq = {str(g).strip() for g in found if str(g).strip()}
    return uniq.pop() if len(uniq) == 1 else None


def publish_job(job_id: str, results: list) -> None:
    """Send every identifiable file in a finished job. Never raises.

    Check-only jobs return before any request: no ingest, no file attach,
    no notes, no status change. The job-id check holds on the background
    thread, whose context var is the default (allowed).
    """
    if job_suppressed(job_id) or not calls_allowed():
        print(f'[readydoc] {job_id}: check-only — not filing')
        return
    if not enabled():
        return

    for result in results or []:
        if not isinstance(result, dict) or result.get('error'):
            continue
        gtin = _gtin_of(result)
        sku = (result.get('matched_spec') or {}).get('sku')
        # Without a barcode or a matched spec row there is nothing to attach the
        # version to. Filing it against a guess would be worse than not filing.
        if not gtin and not sku:
            continue

        payload = {
            # Per FILE, not per job: one job can carry a pouch and a stick, and
            # they are different products with different version histories.
            'job_id': f"{job_id}:{result.get('filename', '')}",
            'gtin': gtin,
            'sku': sku,
            'summary': f"Proofed {result.get('filename', '')} — severity {result.get('severity', 'unknown')}",
            'checks': _checks_from_result(result),
            # The label-content snapshot so a later revision can be compared against
            # this version (Checks 7 & 8). Additive — ignored by older ReadyDoc.
            'snapshot': result.get('snapshot'),
            # Which locked die this flavor was proofed against (template id +
            # version + fixture sha + mm constants). Additive — ignored by older
            # ReadyDoc; present only for bottle-sleeve (and future templated) jobs.
            'format': result.get('format'),
            'die_template': result.get('die_template'),
            # The approved-panel version this file was proofed against, so a
            # later run can detect PANEL_SUPERSEDED when the panel has since
            # been revised. Additive — ignored by older ReadyDoc.
            'panel_version': result.get('panel_version'),
        }
        try:
            resp = _post('/api/artwork/ingest', payload)
        except urllib.error.HTTPError as exc:
            body = ''
            try:
                body = exc.read().decode('utf-8')[:200]
            except Exception:
                pass
            print(f'[readydoc] {result.get("filename")}: HTTP {exc.code} {body}')
            continue
        except Exception as exc:
            print(f'[readydoc] {result.get("filename")}: {exc}')
            continue

        # Attach the rendered preview (and the source print PDF, when available)
        # to the version just ingested, so the Artwork board shows the actual
        # pack instead of a generic icon. Best-effort — see _attach_file.
        version_id = (resp or {}).get('version_id')
        if not version_id:
            print(f'[readydoc] {result.get("filename")}: ingest ok, no version_id '
                 f'in response — skipping file attach')
            continue
        _attach_file(version_id, 'preview', result.get('img_path'))
        _attach_file(version_id, 'print_pdf', result.get('pdf_path'))


def publish_job_async(job_id: str, results: list) -> None:
    """Fire and forget — the proofing run has already finished and been saved.

    A check-only job does not start the thread at all.
    """
    if job_suppressed(job_id) or not calls_allowed():
        print(f'[readydoc] {job_id}: check-only — not filing')
        return
    if not enabled():
        return
    threading.Thread(target=publish_job, args=(job_id, results), daemon=True).start()
