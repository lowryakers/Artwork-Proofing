"""Check-only jobs (file_to_readydoc false) make no ReadyDoc request.

    python3 tests/test_file_to_readydoc.py

A finished job files into ReadyDoc unless the job says not to. With the flag
off, the checks still produce a downloadable result, the result says
"Not filed to ReadyDoc (check only)", and neither the proof thread nor the
background publisher opens a socket. The default stays filing.

Exits non-zero on any failure. No test framework required.
"""
import io
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import proof_engine as pe  # noqa: E402
import readydoc as rd  # noqa: E402

LABEL = 'Not filed to ReadyDoc (check only)'


def _run():
    fails = []

    def check(name, cond):
        print(f'[{"ok  " if cond else "FAIL"}] {name}')
        if not cond:
            fails.append(name)

    calls = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"version_id":"v-test"}'

    real_urlopen = rd.urllib.request.urlopen

    def fake_urlopen(req, timeout=None):
        calls.append(getattr(req, 'full_url', str(req)))
        return _Resp()

    saved_env = {k: os.environ.get(k) for k in ('READYDOC_URL', 'READYDOC_TOKEN', 'GTIN_SHEET_URL')}
    os.environ['READYDOC_URL'] = 'https://readydoc.test'
    os.environ['READYDOC_TOKEN'] = 'test-token'
    os.environ.pop('GTIN_SHEET_URL', None)
    rd.urllib.request.urlopen = fake_urlopen

    def _result(name='label.pdf'):
        return {
            'filename': name,
            'checks': {
                'gtin': {'status': 'OK', 'issues': [], 'found_gtins': ['850079939233']},
                'netwt': {'status': 'NOT_RUN', 'issues': [], 'notes': ['NOT RUN — serving not read'],
                          'serving_size_g': None},
                'eyemark': {'status': 'NOT_APPLICABLE', 'issues': []},
                'nfp': {'status': 'OK', 'issues': [], 'calories': 130, 'protein_g': 20},
            },
            'matched_spec': {'sku': 'BEF-BTL-TFC'},
            'severity': 'incomplete',
            'critical_count': 0,
            'warning_count': 0,
            'info_count': 0,
            'snapshot': {'ingredients': ['whey protein']},
        }

    def _wait_quiet(seconds=0.4):
        time.sleep(seconds)

    try:
        # ── the flag itself ────────────────────────────────────────────────
        filed_id = pe.create_job(['a.pdf'])
        filed = pe.get_job(filed_id)
        check('default job files (file_to_readydoc true)', filed.get('file_to_readydoc') is True)
        check('default job has no check-only label', filed.get('readydoc_filing') is None)

        only_id = pe.create_job(['b.pdf'], file_to_readydoc=False)
        only = pe.get_job(only_id)
        check('flag false is stored on the job', only.get('file_to_readydoc') is False)
        check('job carries the check-only label', only.get('readydoc_filing') == LABEL)

        # ── HTTP primitives refuse when the context says check-only ────────
        before = len(calls)
        token = rd.set_calls_allowed(False)
        try:
            raised = False
            try:
                rd._post('/api/artwork/ingest', {'job_id': 'x'})
            except rd.ReadyDocSkipped:
                raised = True
            check('check-only _post raises before any socket', raised)
            try:
                rd._get('/api/artwork/snapshot', {'gtin': '1'})
            except rd.ReadyDocSkipped:
                pass
            try:
                rd._post_multipart('/api/artwork/ingest/v/files', {'kind': 'preview'},
                                   '/no/such/file.png')
            except rd.ReadyDocSkipped:
                pass
            panel, reason = rd.fetch_approved_panel('850079939233', 'BEF-BTL-TFC')
            check('check-only panel fetch does not request', panel is None and reason == 'check_only')
            check('check-only snapshot fetch does not request',
                  rd.fetch_prior_snapshot('850079939233', 'BEF-BTL-TFC') is None)
        finally:
            rd.reset_calls_allowed(token)
        check('context-blocked ReadyDoc calls made zero requests', len(calls) == before)

        # Explicit flag on the engine wrappers, even if the context would allow a call.
        before = len(calls)
        panel, reason = pe._fetch_approved_panel('850079939233', 'BEF-BTL-TFC', file_to_readydoc=False)
        snap = pe._fetch_prior_snapshot('850079939233', 'BEF-BTL-TFC', file_to_readydoc=False)
        prior = pe._fetch_prior_panel_version('850079939233', 'BEF-BTL-TFC', file_to_readydoc=False)
        check('engine skips the panel GET when the flag is off', panel is None and reason == 'check_only')
        check('engine skips the snapshot GET when the flag is off', snap is None or 'ingredients' not in (snap or {}))
        check('engine skips the prior-version GET when the flag is off', prior is None)
        check('flag-off fetches made zero ReadyDoc requests', len(calls) == before)

        # A panel that was not looked up is not a pass.
        blocked = pe._check_approved_panel({}, {}, '', None, None, fetch_reason='check_only')
        check('check-only panel is PANEL_UNAVAILABLE, not VERIFIED',
              blocked.get('status') == 'PANEL_UNAVAILABLE')
        check('an unrun panel check is not_run, never pass',
              pe._check_result(blocked) == 'not_run'
              and pe._public_check_state(pe._check_result(blocked)) == 'not checked')

        # ── a whole job with the flag off ──────────────────────────────────
        def fake_proof(pdf_path, *a, **k):
            # What the real proof does: ask ReadyDoc, then return checks.
            rd.fetch_approved_panel('850079939233', 'BEF-BTL-TFC')
            rd.fetch_prior_snapshot('850079939233', 'BEF-BTL-TFC')
            rd.fetch_prior_panel_version('850079939233', 'BEF-BTL-TFC')
            # A check-only worker must not be able to post either, even if a
            # check tried. Default jobs leave posting to publish_job.
            if k.get('file_to_readydoc', True) is False:
                for call in (lambda: rd._post('/api/artwork/ingest', {'job_id': 'x'}),
                             lambda: rd._get('/api/products/nutrition-panel', {'sku': 'BEF-BTL-TFC'})):
                    try:
                        call()
                    except rd.ReadyDocSkipped:
                        pass
            res = _result(os.path.basename(pdf_path))
            res['checks']['panel'] = blocked
            return res

        orig_proof = pe._proof_single
        pe._proof_single = fake_proof
        work = tempfile.mkdtemp(prefix='checkonly_')
        try:
            before = len(calls)
            off_id = pe.create_job(['label.pdf'], file_to_readydoc=False)
            pe._process_job(off_id, [os.path.join(work, 'label.pdf')], [], work)
            _wait_quiet()
            off_calls = calls[before:]
            check('check-only job made zero ReadyDoc requests', off_calls == [])
            off_job = pe.get_job(off_id)
            check('check-only job finished', off_job and off_job['status'] == 'done')
            check('check-only job still shows the label after it runs',
                  off_job.get('readydoc_filing') == LABEL and off_job.get('file_to_readydoc') is False)

            # Direct publish of that job id, as a late retry or a stray worker
            # with a fresh (allowed) context would do. Still no request.
            before = len(calls)
            allow = rd.set_calls_allowed(True)
            try:
                rd.publish_job(off_id, off_job['results'])
                rd.publish_job_async(off_id, off_job['results'])
                _wait_quiet(0.3)
            finally:
                rd.reset_calls_allowed(allow)
            check('republish of a check-only job makes zero requests', len(calls) == before)

            # ── default job still files ─────────────────────────────────────
            before = len(calls)
            on_id = pe.create_job(['label.pdf'])
            pe._process_job(on_id, [os.path.join(work, 'label.pdf')], [], work)
            deadline = time.time() + 3
            while time.time() < deadline and not any('/api/artwork/ingest' in u for u in calls[before:]):
                time.sleep(0.02)
            on_calls = calls[before:]
            check('default job still posts an artwork version',
                  any('/api/artwork/ingest' in u and '/files' not in u.split('?')[0] for u in on_calls))
            on_job = pe.get_job(on_id)
            check('default job does not wear the check-only label',
                  on_job.get('file_to_readydoc') is True and on_job.get('readydoc_filing') is None)
        finally:
            pe._proof_single = orig_proof

        # ── downloaded JSON: states and measured values ─────────────────────
        summary = pe.run_summary(pe.get_job(off_id))
        rows = {(r['file'], r['check'], r['element']): r for r in summary['rows']}
        net = rows[('label.pdf', 'netwt', None)]
        gtin = rows[('label.pdf', 'gtin', None)]
        nfp = rows[('label.pdf', 'nfp', None)]
        eye = rows[('label.pdf', 'eyemark', None)]
        check('summary names the check-only job', summary.get('readydoc_filing') == LABEL
              and summary.get('file_to_readydoc') is False)
        check('a check that did not run says not checked, never pass',
              net['result'] == 'not_run' and net['state'] == 'not checked' and net['result'] != 'pass'
              and net['state'] != 'pass')
        check('a check that passed still says pass', nfp['result'] == 'pass' and nfp['state'] == 'pass')
        check('a failing-shaped critical would be fail',
              pe._public_check_state('fail') == 'fail' and pe._public_check_state('not_run') == 'not checked')
        check('not-applicable is not reported as a pass',
              eye['result'] == 'not_applicable' and eye['state'] == 'not applicable' and eye['state'] != 'pass')
        check('measured values travel with the check',
              gtin['measured'].get('found_gtins') == ['850079939233']
              and nfp['measured'].get('calories') == 130
              and nfp['measured'].get('protein_g') == 20)
        check('summary JSON has no pass for the unrun check',
              net['state'] == 'not checked' and 'pass' != net['result'])

        # ── form and API ────────────────────────────────────────────────────
        import app as A
        A.GTIN_SHEET_CFG_PATH = os.path.join(tempfile.mkdtemp(), 'sheet.json')
        A._sheet_cache = {'rows': None, 'fetched_at': 0.0, 'url': ''}
        client = A.app.test_client()

        page = client.get('/proof')
        html = page.get_data(as_text=True)
        check('submit form has the don\'t-file checkbox',
              page.status_code == 200 and 'name="file_to_readydoc"' in html
              and 'value="false"' in html and 'Don\'t file to ReadyDoc' in html)
        brand = client.get('/brand').get_data(as_text=True)
        check('brand submit form has the same checkbox', 'name="file_to_readydoc"' in brand)

        orig_start = pe.start_job

        def fake_start(job_id, paths, rows, work_dir, brand_config=None, spec_rows=None):
            res = _result('label.pdf')
            res['checks']['panel'] = blocked
            pe._update_job(
                job_id, status='done', progress=100, results=[res],
                summary={'total_files': 1, 'total_critical_issues': 0, 'total_warning_issues': 0,
                         'severity_counts': {'clean': 0}, 'errored_count': 0,
                         'not_fully_verified_count': 1, 'verification_line': 'not fully verified'},
            )

        pe.start_job = fake_start
        try:
            pdf = (io.BytesIO(b'%PDF-1.1\n%\xe2\xe3\xcf\xd3\n'), 'label.pdf')
            resp = client.post('/api/proof', data={
                'artwork': pdf,
                'file_to_readydoc': 'false',
            }, content_type='multipart/form-data')
            body = resp.get_json()
            check('API accepts file_to_readydoc false',
                  resp.status_code == 202 and body and body.get('file_to_readydoc') is False
                  and body.get('readydoc_filing') == LABEL)
            job_id = body['job_id']
            result = client.get(f'/api/result/{job_id}').get_json()
            check('API result shows the check-only label',
                  result.get('readydoc_filing') == LABEL and result.get('file_to_readydoc') is False)
            status = client.get(f'/api/status/{job_id}').get_json()
            check('API status shows the check-only label', status.get('readydoc_filing') == LABEL)
            summary_resp = client.get(f'/summary/{job_id}.json')
            sj = summary_resp.get_json()
            states = {row['state'] for row in sj['rows'] if row.get('check') == 'netwt'}
            check('downloaded summary says not checked and names the job',
                  summary_resp.status_code == 200 and sj.get('readydoc_filing') == LABEL
                  and states == {'not checked'})
            report = client.get(f'/result/{job_id}').get_data(as_text=True)
            visible, _, _script = report.partition('function buildReport')
            check('result page shows the check-only label',
                  'Not filed to ReadyDoc (check only)' in visible and 'checkOnlyBanner' in visible)

            # Omitted flag files, same as today.
            pdf2 = (io.BytesIO(b'%PDF-1.1\n'), 'other.pdf')
            resp2 = client.post('/api/proof', data={'artwork': pdf2},
                                content_type='multipart/form-data')
            body2 = resp2.get_json()
            check('API default still files',
                  resp2.status_code == 202 and body2.get('file_to_readydoc') is True
                  and body2.get('readydoc_filing') is None)
            visible_on, _, _ = client.get(f'/result/{body2["job_id"]}').get_data(as_text=True).partition('function buildReport')
            check('a filed result page does not show the check-only banner',
                  'checkOnlyBanner' not in visible_on)

            # The form posts the same field.
            pdf3 = (io.BytesIO(b'%PDF-1.1\n'), 'form.pdf')
            form = client.post('/upload', data={
                'artwork': pdf3,
                'file_to_readydoc': 'false',
                'proof_type': 'press',
            }, content_type='multipart/form-data', follow_redirects=False)
            loc = form.headers.get('Location', '')
            check('form checkbox starts a job', form.status_code in (302, 303) and '/result/' in loc)
            form_id = loc.rstrip('/').split('/')[-1]
            form_job = pe.get_job(form_id)
            check('form checkbox stores file_to_readydoc false',
                  form_job and form_job.get('file_to_readydoc') is False
                  and form_job.get('readydoc_filing') == LABEL)

            # Query-string form of the same switch, for a bot that already posts files.
            pdf4 = (io.BytesIO(b'%PDF-1.1\n'), 'query.pdf')
            resp4 = client.post('/api/proof?file_to_readydoc=false', data={'artwork': pdf4},
                                content_type='multipart/form-data')
            check('query file_to_readydoc=false is accepted',
                  resp4.status_code == 202 and resp4.get_json().get('file_to_readydoc') is False)
        finally:
            pe.start_job = orig_start

    finally:
        rd.urllib.request.urlopen = real_urlopen
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print()
    if fails:
        print('FAILURES:', *fails, sep='\n  - ')
        return 1
    print('All check-only ReadyDoc checks pass.')
    return 0


if __name__ == '__main__':
    sys.exit(_run())
