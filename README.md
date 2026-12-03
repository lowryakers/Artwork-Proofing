# Artwork Proofing

ProDough packaging proofs. Upload a PDF, the service runs the check suite, and
by default files the finished job into ReadyDoc (a new artwork version, the
check results, and the preview).

Live site: <https://www.artproof.live>. `GET /version` returns the running
commit and when that process started:

```bash
curl -sS https://www.artproof.live/version
# {"sha":"ad60f8b","deployed":"2026-11-17 22:47 UTC"}
```

`sha` is the first 7 characters of `RAILWAY_GIT_COMMIT_SHA`. Compare it to
`main` to see what is live.

## Don't file (`file_to_readydoc: false`)

A per-job switch. **The default is `true`** — the job files, as it does today.
`false` is a check-only run for a read-only back-check of artwork that is
already released.

The checks still run. ReadyDoc is not contacted at all: no version is created,
no results are posted, no notes, no status change, no panel lookup, and no
snapshot read from ReadyDoc. That covers the background publish thread as
well as the lookups the checks would otherwise make. There is no webhook
from this service into ReadyDoc, and the ReadyDoc client has no retry loop;
every request goes through one of three functions, and all three refuse
before opening a socket when the job is check-only. A prior snapshot already
stored on this service can still be used.

The catalogue pull (`GTIN_SHEET_URL`, often ReadyDoc's `master.csv`) still
runs. That is the spec the checks compare against, not a filing.

The job stores `file_to_readydoc`. The result page, the history list, and the
API say **Not filed to ReadyDoc (check only)** so a check-only result cannot
be mistaken for a filed one.

The same switch is a checkbox on the ProDough and Brand submit forms (leave
it unchecked to file) and a field on `POST /upload` and `POST /brand/upload`.

### Submit a check-only job with a PDF

```bash
curl -sS -F "artwork=@label.pdf" -F "file_to_readydoc=false" \
  https://www.artproof.live/api/proof
```

`file_to_readydoc` may be a multipart field or a query parameter
(`POST /api/proof?file_to_readydoc=false`). Accepted false values are
`false`, `0`, `no`, and `off` (and JSON `false`). Anything omitted files.

The response is `202` with `job_id`, `file_to_readydoc`, `readydoc_filing`,
and links:

| URL | What it is |
|---|---|
| `GET /api/status/<job_id>` | Progress. Includes `file_to_readydoc` and `readydoc_filing`. |
| `GET /api/result/<job_id>` | The full job, including the check-only label when it applies. |
| `GET /summary/<job_id>.json` | One row per file per check, for download. |
| `GET /result/<job_id>` | The result page. |

### Downloaded results

Each summary row has:

- `result` — `pass`, `fail`, `warn`, `review`, `not_run`, or `not_applicable`
- `state` — the same words a person reads. A check that did not run has
  `state` **`not checked`**. That is never `pass`.
- `measured` — the values the check recorded (barcode, weights, dimensions,
  and so on), omitting findings and long OCR text

`readydoc_filing` on the summary is `Not filed to ReadyDoc (check only)` when
the job did not file, and `null` when it did.

## Deploy

Railway project **spectacular-ambition**, service **Artwork-Proofing**,
environment **production**, public host **<https://www.artproof.live>**.

The GitHub app `railway-app` deploys commits that land on `main`. Merging to
`main` auto-deploys that service. A pull request does not change the live
site until it is merged. Confirm the live commit with `GET /version`.
