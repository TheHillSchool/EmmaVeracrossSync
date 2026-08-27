# Emma <-> Veracross Sync

Daily integration between **Veracross** (student information system) and
**Emma** (communication platform) for The Hill School.

Veracross is the source of truth for people and their attributes. Emma opt-out
state (unsubscribes, bounces, spam complaints) flows back to Veracross so staff
do not re-mail people who have opted out.

**Status:** configuration and connectivity are complete, and live reads from
Veracross work. Nothing is written to either platform yet.

---

## Layout

```
EmmaVeracrossSync/
├── main.py               check / discover / fetch / push commands
├── config.py             YAML loading and validation
├── discovery.py          Profiles raw records into a field map
├── mapping.py            Veracross records -> Emma member payloads
├── logging_setup.py      Rotating logs + secret redaction
├── clients/
│   ├── base.py           Shared session, retries, timeouts, error types
│   ├── veracross.py      API v3, OAuth2, header paging, value_lists
│   └── emma.py           API v1, HTTP Basic, start/end paging
├── tests/                Config validation and redaction tests
├── config.example.yaml   Copy to config.yaml and fill in
└── requirements.txt
```

---

## Setup

### macOS (development)

```bash
cd ~/PycharmProjects/EmmaVeracrossSync
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml
```

### Windows Server (production)

```bat
cd C:\Apps\EmmaVeracrossSync
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy config.example.yaml config.yaml
```

Then lock the file down so only the service account can read it:

```bat
icacls config.yaml /inheritance:r /grant:r "HILLNET\svc_emmasync:(R)" /grant:r "BUILTIN\Administrators:(F)"
```

---

## Configuration

Everything lives in `config.yaml`, which is gitignored and holds live
credentials. `config.example.yaml` documents every key.

Two properties of the loader are worth knowing:

- **Unknown keys are errors**, not silently ignored. A stale key left over from
  an older example file is otherwise invisible.
- **Bad query parameters are caught before they reach the API.** Veracross
  paginates through `X-Page-Number` / `X-Page-Size` request headers and rejects
  unknown query parameters with a 400, so putting `page` or `page_size` in a
  population's `params` fails at load time with an explanation.

### Populations

Each entry under `veracross.populations` names an endpoint and the scope it
needs. **Scopes are derived from the enabled populations**, so the scope request
and the endpoints actually called cannot drift apart. `extra_scopes` is where
the phase 2 write scope will go.

| Population | Endpoint | Scope |
|---|---|---|
| `students` | `students` | `students:list` |
| `parents` | `parents` | `parents:list` |
| `contact_info` | `contact_info` | `contact_info:list` |
| `alumni` | `alumni/demographics` | `alumni.demographics:list` |
| `households` | `households` | `households:list` |

`contact_info` is account-wide — one row per person with flat home/mobile/
business fields, joined to the other populations on the person id. It is
deliberately not narrowed by role, because this integration needs contact rows
for students, parents and alumni alike, which also makes it the largest
population by far.

---

## Commands

### `check` — verify configuration and access

```bash
.venv/bin/python main.py check
```

Authenticates to both platforms, reconciles requested against granted scopes,
and probes each population with a one-record page. Emma probes use `count=true`,
so no personal data is retrieved just to prove the connection works.

### `discover` — see what Veracross actually returns

```bash
.venv/bin/python main.py discover --limit-pages 2
```

Pulls each population and prints a field map: every field, its fill rate, its
type, and the code lists it uses. This is what the phase 2 field mapping is
built from.

Output is PII-aware. Values are printed only for low-cardinality code lists
(`grade_level`, `enrollment_status`, `gender`); anything that looks like a name,
email, phone or address is described but never quoted. `--show-samples` adds one
example per field, still masked (`s***@***.org`, `T***  (len 4)`).

### `fetch` — pull populations

```bash
.venv/bin/python main.py fetch
.venv/bin/python main.py fetch --population students --snapshot
```

`--snapshot` writes each population to `paths.data_dir` as JSON, including the
`value_lists` block. **These files are student and parent PII**; the directory is
gitignored and files are written owner-only where the filesystem supports it.
Keep that directory off any synced or backed-up location.

Useful flags on both `discover` and `fetch`: `--population NAME` (repeatable) and
`--limit-pages N` for a quick sample against live data.

### `push` — map a population into an Emma group

```bash
.venv/bin/python main.py push --limit 10
.venv/bin/python main.py push --limit 10 --commit
```

**Emma keys members on email address.** It is the primary key of the member
record, not an attribute of it, so a Veracross person with no email cannot
become an Emma member at all — first and last name alone are not enough. Those
records are skipped and counted, never silently dropped.

Without `--commit` the run previews only, regardless of `options.dry_run`. The
preview is legible by default because it is the sanity check before sending;
pass `--mask` when screen-sharing.

Everything that can be validated is checked before the single irreversible
write:

| Preflight | Failure |
|---|---|
| Emma group exists | exit 1, nothing sent |
| Every `field_map` target exists in the account | exit 2, lists the valid `shortcut_name` values |
| Records without an email | skipped and reported |
| Records sharing an address | collapsed, first kept |

The import itself is asynchronous: Emma returns an `import_id`, and `push`
polls until it completes, then reports adds/updates/errors and the group's new
member count.

#### Testing against the live account safely

`emma.email_override` rewrites every address before it reaches Emma, so no real
student can be added or mailed:

```yaml
email_override: "tquimby+vc{id}@thehill.org"
```

Plus-addressing lands every test member in one real inbox. Supports `{local}`,
`{domain}` and `{id}`. **Keep `{id}` in the pattern** — without it every record
maps to the same address and dedupe collapses them into a single member (there
is a test pinning this).

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | A check or fetch failed |
| 2 | Configuration missing or invalid |
| 130 | Interrupted |

---

## Scheduling the daily run

Task Scheduler launches with an arbitrary working directory, so use absolute
paths. All paths in the app resolve against the project directory regardless.

```bat
schtasks /create /tn "EmmaVeracrossSync" /sc daily /st 02:00 ^
  /ru "HILLNET\svc_emmasync" /rp * ^
  /tr "C:\Apps\EmmaVeracrossSync\.venv\Scripts\python.exe C:\Apps\EmmaVeracrossSync\main.py check --quiet"
```

---

## Security notes

- **Secrets are never in source.** Everything sensitive is in `config.yaml`.
- **Logs are redacted.** Every record passes through a filter that scrubs the
  configured secrets plus anything token-shaped — bearer tokens, Basic auth
  headers, and `access_token` / `client_secret` / `password` JSON fields.
- **`urllib3` request logging is suppressed** so query strings carrying
  identifiers do not reach the log.
- **Retries are limited to idempotent methods** (GET/HEAD/OPTIONS). When phase 2
  begins writing records, an automatic retry on a write whose response was lost
  would create duplicate contacts; writes must handle their own retries.
- **Truncated pulls are loud.** Hitting a population's `max_pages` ceiling is
  reported as `TRUNCATED` and logged as an error, never passed off as a
  complete result.
- **`dry_run` defaults to true.**

---

## Testing

```bash
.venv/bin/python -m unittest discover -s tests -v
```

---

## Related projects

- `ZoomStudentSync` — the closest sibling and the source of this project's
  config conventions and Veracross API behaviour notes.
- `IAM-Student/School_Hybrid_IAM_v5_Enterprise/veracross.py` — an earlier
  Veracross v3 client. This one caches the token for its stated lifetime rather
  than re-minting per page.
- `EmmaPython/` — a clone of the abandoned official `myemma/EmmaPython` wrapper.
  Python 2 only, pinned to `requests==1.1.0`, will not import on Python 3.13.
  `clients/emma.py` replaces it; reference material only.

---

## Phase 2 — not yet built

1. **Identity matching.** Recommended: store the Veracross `person_pk` in a
   dedicated Emma custom field and match on that, with email as a fallback only
   for first-time linking. Email is not stable or unique — shared parent
   addresses and address changes will corrupt an email-keyed match.
2. **Field mapping.** Which Veracross fields populate which Emma custom fields,
   and which Emma groups correspond to which populations. Run `discover` first.
3. **Opt-out writeback target.** Which Veracross field receives Emma's
   unsubscribe/bounce state, and the write scope it needs in `extra_scopes`.
4. **Deletion policy.** What happens in Emma when a person leaves Veracross.
   Deletion is irreversible in Emma, so this needs an explicit decision.
5. **Change detection.** Whether to diff against the previous run's snapshot to
   avoid pushing unchanged records.
6. **Failure alerting.** Email on failure, following `IAM-Student/.../alerting.py`.
