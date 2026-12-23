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
├── roles.py              Role precedence and filtering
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
| `staff_faculty` | `staff_faculty` | `staff_faculty:list` |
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

To trace one person end to end — the raw Veracross record, the roles parsed
from it, and the exact payload Emma receives or why it was dropped:

```bash
.venv/bin/python main.py push --explain aagnew@thehill.org
```

Useful flags on both `discover` and `fetch`: `--population NAME` (repeatable) and
`--limit-pages N` for a quick sample against live data.

### `push` — map populations into Emma

```bash
.venv/bin/python main.py push
.venv/bin/python main.py push --commit
.venv/bin/python main.py push --population staff_faculty --limit 20
```

Pushes every enabled population that carries a **role rule**, merged into one
set of Emma members. Populations without a role rule (`contact_info`, `alumni`,
`households`) are readable by `fetch` and `discover` but never pushed.

**Emma keys members on email address.** It is the primary key of the member
record, not an attribute of it, so a Veracross person with no email cannot
become an Emma member at all. Those records are skipped and counted.

Without `--commit` the run previews only, regardless of `options.dry_run`. The
preview is legible by default; pass `--mask` when screen-sharing.

#### Roles

Each pushed population declares how its Role is decided:

| Population | Rule | Result |
|---|---|---|
| `students` | `emma_role: Student` | Every record is a Student |
| `parents` | `role_priority: [Parent]` | Current families only |
| `staff_faculty` | `role_priority: [Faculty, Staff, Coach, Staff-Other, Staff-Anc]` | Highest match wins; anyone holding none is filtered out |

`role_priority` does two jobs: it picks one role when a person holds several,
and it excludes records holding none of them. Matching is exact once case and
punctuation are normalized — `Parent` matches `Parent`, never `Prnt of Alum`.

That exactness is the entire parents filter. The endpoint returns three labels
— `Parent` for a current family, `Prnt of Alum` and `Prnt of Frmr Stud` for
families whose children have left — and requiring `Parent` drops the other two
on its own.

> **`role_exclude` is deliberately not used here.** It disqualifies a record
> outright and *beats* `role_priority`, matching as a substring. Applied to
> parents it also dropped every current family that happened to have a
> graduated child, since those carry **both** `Parent` and a qualifier —
> about 130 people. Holding a qualifier is not disqualifying; holding `Parent`
> is what qualifies. The mechanism is still available for a role that must veto
> a record whatever else it holds.

Every push prints the role labels it actually saw in Veracross
(`roles present in Veracross: Parent=6, Prnt of Alum=2, ...`), so a filter that
matches everything or nothing is visible rather than silent. Matching ignores case, spaces,
hyphens and underscores, so `Staff-Anc`, `staff anc` and `STAFF_ANC` are the
same role, and the spelling written to Emma is always the one in the config.
Coded integers are resolved through the response's `value_lists`.

Veracross returns this tenant's `roles` as **one delimited string**
(`"Faculty, Coach"`), not a JSON list, so labels are split on `,`, `;` and `|`
before matching. Both shapes are supported.

Normalizing handles punctuation, not abbreviation. Veracross returns
**`Staff-Oth`** where the role is called Staff-Other, and those differ by more
than spacing, so `role_aliases` spells the connection out:

```yaml
role_priority: [Faculty, Staff, Coach, Staff-Other, Staff-Anc]
role_aliases:
  Staff-Other: [Staff-Oth]
```

The alias is what matches; the `role_priority` entry is what Emma stores.
Matching by prefix instead would be worse — `Staff` is a prefix of
`Staff-Other`. An alias key that is not already in `role_priority` is a config
error, because a typo there would silently match nobody, which is the exact
failure aliases exist to prevent.

#### One person, one member

Employees are pulled **before** parents, so a faculty member who is also a
parent is pushed once under their employee role and their parent row is
dropped. That ordering is enforced in code, not by the order of keys in the
config.

Duplicates are matched on **Veracross person id as well as email**, so the rule
still holds when the same person carries a work address on the employee record
and a personal one on the parent record — email alone would make them two
members. Every drop is reported with the population that claimed the person
first.

#### Groups

`emma.group_id` is optional. Left empty, members are added to the account with
no group, and you segment on the Role field. Set it (or pass `--group-id`) to
also add everyone to one group; `--group-id 0` forces no group.

#### Field maps per population

`emma.field_map` is shared by every pushed population, and a population may
override it with its own `field_map`. Endpoints do not always name fields the
same way, and a map pointing at a name an endpoint does not use produces
members that import carrying **nothing but their email address** — which looks
like a contact with no information attached.

`push` guards against this: if every mapped field (other than the email echo,
which is populated by construction) is empty on every member of a population,
it reports the mismatch and refuses to commit. A single always-empty field is
treated as ordinary sparse data, not a mismatch. Override with
`--allow-empty-fields` if you really mean it.

To find an endpoint's real field names:

```bash
.venv/bin/python main.py discover --population staff_faculty --limit-pages 1
```

#### Preflight

Everything that can be validated is checked before the first write:

| Preflight | Failure |
|---|---|
| Group exists, when one is configured | exit 1, nothing sent |
| Every mapped Emma field exists | exit 2, lists the valid `shortcut_name` values |
| Any population fails to read | exit 1, nothing sent |
| Records with no email | skipped and reported |
| Records holding no configured role | filtered and reported |
| Every mapped field empty for a population | exit 2, nothing sent |

Imports are sent in batches of `emma.import_batch_size` (default 1000) and each
is polled to completion. If a later batch fails, the output says how many
members earlier batches already sent.

#### Testing against the live account safely

`emma.email_override` rewrites every address before it reaches Emma, so no real
person can be added or mailed:

```yaml
email_override: "tquimby+vc{id}@thehill.org"
```

Supports `{local}`, `{domain}` and `{id}`. **Keep `{id}`** — without it every
record maps to the same address and dedupe collapses them into a single member.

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
