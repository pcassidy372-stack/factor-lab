# Exact-month publication readiness

`factorlab.monthly_readiness.monthly_readiness` is a read-only observation of the
existing immutable publication protocol. For `period="2026-12"`, the required
month is **November 1 inclusive to December 1 exclusive**. The selected asof is
the last date in that month with at least 100 raw price rows, matching the current
producer's broad-market session rule. It never selects an older month.

The helper resolves required source relations before reading them. Missing
schema produces `source_schema_unavailable`; an existing but empty required-month
calendar produces `missing_required_month_price_calendar`. In that same read-only,
repeatable-read snapshot, the helper selects the latest published generation for
the exact date whose immutable receipt is available at or before the information
cutoff. It matches the consumer's order by seal time, then generation ID, and never
filters away an incompatible latest generation to choose an older match.

`PublicationStore.readiness_for_generation` validates that selected immutable ID
without selecting again. Immutable payload readback can safely use a fresh
connection. The store's existing complete-payload validation and legitimate
missingness rules remain authoritative. The existing `readiness(asof, cutoff)` API
remains backward compatible. Neither path confirms an unreceipted generation.

## Explicit producer and consumer choice

Both `source_contract` and `expected_consumer_contract` are required arguments.

| Source contract | Expected consumer contract | Result |
| --- | --- | --- |
| `immutable_publications_v1` | `immutable_publications_v1` | Read the required immutable publication. |
| `immutable_publications_v1` | `legacy_snapshots_v1` | Report a source/consumer contract mismatch before connecting. |
| `legacy_snapshots_v1` | `immutable_publications_v1` | Report a source/consumer contract mismatch before connecting. |
| `legacy_snapshots_v1` | `legacy_snapshots_v1` | Report that this monthly-publication helper requires an immutable source. |

The reviewed producer emits immutable publications. It does not populate legacy
`universe_snapshots` or `factor_values`. A legacy/legacy selection is therefore not
an alternate implementation of this helper. No contract is inferred from table
presence, and no missing immutable publication triggers a legacy fallback.

## Usage and report

This increment exposes a Python module, not a credential-discovering command.
An existing application may supply its explicit fresh, idle connection factory:

```python
from factorlab.monthly_readiness import monthly_readiness

report = monthly_readiness(
    connect,
    "2026-12",
    "2026-12-09T23:07:00Z",
    source_contract="immutable_publications_v1",
    expected_consumer_contract="immutable_publications_v1",
    monthly_job_status="ok",  # Optional context; never a readiness verdict.
    mktcap_cells=0,           # Newly topped-up cells; not total source coverage.
)
```

The report contains `report_version=1`, `scope="monthly_publication"`, an outcome
and stable reason codes, required month bounds, selected asof, information cutoff,
both selected contracts and structured evidence. `selected_asof` stays null until
an exact-date publication passes the cutoff and existing store validation. The
calendar's selected date appears separately as `evidence.required_asof`.

`publication_ready` means that this structural publication check succeeded for the
reported source snapshot. It does not certify that a consumer scan is ready: the
consumer must still perform its own exact-asof and complete contract checks in its
own decision snapshot. Nor does it mean that an MT3 scan ran or admitted a candidate.
MT3's separate `consumer_scan` report distinguishes scans with and without candidates.
`source_incompatible` means the chosen contracts cannot be served by this helper;
`source_unavailable` covers unavailable schema, access and failed reads;
`source_not_ready` covers an absent required-month calendar or acceptable
publication. SQL text, connection strings and arbitrary exception messages are
excluded from failure reports.

All reads use connections owned and closed by `PublicationStore` or this helper.
Schema availability, the exact calendar and selected publication ID use one source
snapshot, recorded in `evidence.database_snapshot` with `source_observed_at`.
The calendar query is bounded to the required month; immutable payload validation
uses the existing store. The caller must configure suitable
connection and statement timeouts. No production connection is opened by import,
and the helper does not read environment credentials, call a provider, run jobs,
install schema, write receipts or modify data.

## Limits retained

An `ok` monthly job and a count of newly fetched market-cap cells are optional,
caller-supplied evidence only; this helper does not query `job_log`. Zero new cells
does not establish that all stored caps are absent. A positive
count also cannot prove complete source coverage. Neither changes the verdict.

The observation uses the currently retained raw-price calendar. It does not prove
that those source rows or revised provider values were historically available.
The publication receipt remains the actual post-commit availability boundary:
a later publication cannot satisfy an earlier cutoff. The helper preserves
`source_completeness_certified=false` and `trading_authority=false` on every result.

Production SUE resolution still refuses execution. This helper does not qualify
SUE evidence, relax the producer's SUE/benchmark/coverage gates, create a generation,
or authorize the monthly scheduler. A same-code generation reused by the scheduler
must independently pass this exact-asof report before being considered ready for
the selected consumer. A report alone is not runtime source attestation or a
production deployment approval.
