# Bounded monthly input pilot

This command connects the existing retained-evidence assessor to the actual monthly
input capture and canonical factor calculation. It runs one complete monthly scope,
with explicit resource limits, and reports which stages executed. It makes no
provider requests, database writes, publications, scheduler changes or production
activation. `production_resolver()` remains blocked.

## Explicit invocation

Run the module from a reviewed checkout with the project dependencies installed.
Every identity and limit below must come from the actual intended input package
and source. Place the evidence files and report destination in private directories
with mode `0700`; evidence files must have mode `0600`. The output must not exist.

```text
python -m scripts.monthly_input_pilot
  --period YYYY-MM
  --asof YYYY-MM-DD
  --evidence-root PRIVATE_DIRECTORY
  --manifest-sha256 EXACT_CONTENT_HASH
  --evidence-cutoff AWARE_TIMESTAMP
  --source-revision REVIEWED_FULL_GIT_SHA
  --selection-event EXACT_BENCHMARK_SELECTION_UUID
  --vintage-id EXACT_BENCHMARK_VINTAGE_UUID
  --expected-consumer-contract immutable_publications_v1
  --declared-input-kind retained
  --snapshot-cutoff-mode observed
  --max-scope POSITIVE_SECURITY_LIMIT
  --max-rows POSITIVE_TOTAL_ROW_LIMIT
  --max-bytes POSITIVE_TOTAL_BYTE_LIMIT
  --max-seconds POSITIVE_CAPTURE_TIME_LIMIT
  --connection-env EXPLICIT_DATABASE_ENV_NAME
  --output NEW_PRIVATE_REPORT_PATH
```

These are placeholders, not a production command. For December 2026 the required
source month is November; an October-period package cannot be relabeled to match.
An observed-history package still needs genuine retained issuer, event, accounting,
currency and share-basis backing. An input-kind flag does not supply that evidence.

The connection environment variable must contain an explicit libpq DSN with host,
port, database, user and password. SSL mode must be explicit either in the DSN or
through `--sslmode`; conflicting settings refuse. For example, an inherited URL
without a transport parameter can be used with an explicitly selected
`--sslmode require` without editing its credential. The command does not use a fallback
environment name. Credential lookup occurs only when a qualified capture calls the
connection factory. No authenticated URL, credential, private path, security ID,
benchmark UUID or evidence-package identifier appears in the stage summary.
The connector checks its actual libpq connection parameters against the explicit
request and checks TLS use when the selected mode requires it. This is route and
transport binding, not a database-UUID or server-image attestation. Fixed initial
statement, lock and idle-transaction timeouts are installed through trusted
connection options; caller-supplied DSN options are rejected. The capture applies
its remaining budget to its own queries. The new CLI connection also pins its
session search path to `pg_catalog,public,pg_temp`, so a role-specific default
cannot redirect the existing unqualified raw-source reads to another schema.
Nonempty inherited `PGHOSTADDR`, `PGSERVICE` or `PGSERVICEFILE` settings refuse
before connecting, after evidence qualification. Their values are never reported.
The command does not scrub the environment; DSN-supplied `hostaddr` and `service`
remain unsupported by its existing explicit-option allowlist.

## Execution stages

| Stage | Work performed | Failure behavior |
| --- | --- | --- |
| `request` | Validate period/asof, manifest hash, cutoff, source/benchmark identities, consumer contract, declared origin and bounds. | No evidence or credentials are read. |
| `evidence_load` | Call the existing bounded, private, content-addressed `package_from_files`. | Missing, unreadable or invalid evidence prevents all later stages. |
| `qualification` | Recompute `assess` from the original bytes and bind its period/asof to the request. | All snapshot and calculation stages remain `not_run`. |
| `snapshot` | Call the existing full-scope `capture_month` with an explicit budget and observed-cutoff mode. | No partial or truncated success; the calculation remains `not_run`. |
| `calculation` | Run pure `prepare_publication`, `plan_universe`, `calculate_factors` and output-row validation. | Preserve the canonical failure reason and any aggregate counts already established. |

The command does not call the publishing callback returned by `prepare_publication`.
That function only validates the frozen inputs and constructs an in-memory
specification. No `PublicationStore`, monthly coordinator or refresh callback is
invoked. The resulting report contains aggregate stage evidence, not the raw source
payload or a publication packet.

The capture budget covers full-scope size, accumulated source rows, serialized
logical bytes and capture time. Its byte limit also checks the final frozen
payload. A limit is a refusal boundary, never permission to drop members/history.
The source capture uses the existing calendar, benchmark, SUE row/history and
read-only snapshot rules. This is a capture budget, not a hard process-level CPU
or memory limit for the subsequent numerical calculation.

## Clock meanings

`evidence_cutoff` remains the caller's original aware timestamp used for the initial
offline assessment. It is retained unchanged in the report. It is not automatically
replaced by the current wall clock or extended into the future.

Explicit `observed` mode applies only to a newly captured snapshot. Its actual
final database observation timestamp becomes that new payload's `research_cutoff`.
The existing SUE assessment and complete row/history checks run again at that
actual boundary. The report includes both clocks. An old frozen snapshot, original
observation receipt, policy/event review time or publication receipt is never
rewritten. A later publication would still require its own actual post-commit
availability receipt; this command creates none.

## Scope, capacity and provenance

The complete independently derived monthly scope and all stored supporting SUE
history must match the evidence. No selected subset replaces the denominator.
The existing 1,000-subject evidence cap and 60% factor rule remain. The report first
shows eligible-count/capacity arithmetic from the **retained plan**, explicitly
marked as not being current-source counts. Only a completed source capture and
`plan_universe` establish the current investable count. A current minimum SUE
requirement above 1,000 refuses with `sue_evidence_subject_capacity_exceeded`.
The canonical factor calculator supplies its own factor-eligible/raw-present
coverage counts; financial exclusions in `gp_a` are preserved.

`declared_input_kind=synthetic_fixture` produces `synthetic_validation_only` after
a full successful software exercise. `declared_input_kind=retained` can produce
`input_pilot_completed` only when every execution stage passes. The label remains
a declaration, not independent factual attestation. Neither output says that a
real provider record was independently proven, a monthly publication exists, or
a deployed consumer is compatible. A missing-input refusal is not an executed
real-data pilot, even when its automated test passes.

The report records a hash manifest of selected observed implementation source files
separately from the supplied revision label. This is not a complete inventory of
loaded Python modules or third-party dependencies, and it does not claim that an
arbitrary supplied revision has been verified against those bytes. Runtime
image/commit attestation remains a separate deployment responsibility.

All outcomes retain `provenance_independently_verified=false`,
`source_completeness_certified=false`, `historical_pre_event_qualified=false`,
`trading_authority=false` and `publication_created=false`. Hashes establish byte
consistency; they do not create issuer evidence, repair mixed bases, freeze mutable
estimates or turn revised historical data into original pre-release consensus.

Exit status is `0` only after calculation completes. Refusals and report-output
failures return `2`. Reports are created exclusively as new private files; the
command never overwrites an existing report or evidence file.
