"""Read-only, exact-month publication readiness for an explicit consumer contract.

This is an observation of the existing publication protocol, not a monthly job,
source-completeness certificate, publication confirmation or legacy-table repair.
Connection ownership and immutable payload validation stay in PublicationStore.
No connection, environment lookup or provider request occurs on import.
"""
from __future__ import annotations

import re

from .monthly_snapshot import prior_month
from .publication_contract import PublicationError, day, instant
from .publications import PublicationStore


IMMUTABLE_PUBLICATIONS = "immutable_publications_v1"
LEGACY_SNAPSHOTS = "legacy_snapshots_v1"
SOURCE_CONTRACTS = frozenset((IMMUTABLE_PUBLICATIONS, LEGACY_SNAPSHOTS))

# The existing store reads these relations. Resolve their names before querying
# them so unavailable schema is not reported as an empty publication history.
REQUIRED_RELATIONS = (
    "prices_raw_d", "fl_published_datasets", "fl_dataset_generations",
    "fl_publication_requests", "fl_publication_receipts",
    "fl_publication_outcomes", "fl_universe_generations", "fl_factor_generations",
)


def _unavailable(report, reason, *, outcome="source_not_ready"):
    report["outcome"] = outcome
    report["reason_codes"] = [reason]
    return report


def _safe_failure(exc):
    """Expose stable codes, never database text, connection strings or payloads."""
    state = getattr(exc, "pgcode", None)
    if state == "42P01":
        return "source_schema_unavailable"
    if state in ("42703", "42804", "42883"):
        return "source_schema_incompatible"
    if state == "42501":
        return "source_access_unavailable"
    if state in ("57014", "55P03"):
        return "source_read_timed_out"
    if isinstance(exc, PublicationError):
        code = str(exc)
        if re.fullmatch(r"[a-z][a-z0-9_]{0,127}", code):
            return code
    return "source_read_failed"


def monthly_readiness(connect, period, information_cutoff_ts, *, source_contract,
                      expected_consumer_contract, monthly_job_status=None,
                      mktcap_cells=None):
    """Report the required prior-month publication without modifying any state.

    Both contract choices are mandatory. A legacy consumer cannot consume this
    producer's immutable publications; selecting legacy never causes a fallback
    to ``universe_snapshots``. Operational job status and new top-up cell counts
    are optional evidence only, never inputs to the readiness verdict.

    ``connect`` has the same new-idle-connection requirement as PublicationStore.
    The calendar and latest exact-date generation are selected in one read-only
    repeatable-read snapshot. The existing store then validates the selected
    immutable payload by ID; it does not reselect or create a receipt.
    The caller retains responsibility for connection/query timeouts.
    """
    begin, end = prior_month(period)
    cutoff = instant(information_cutoff_ts)
    if monthly_job_status is not None and monthly_job_status not in (
            "ok", "error", "running", "absent", "unknown"):
        raise ValueError("invalid_monthly_job_status")
    if mktcap_cells is not None and (type(mktcap_cells) is not int or mktcap_cells < 0):
        raise ValueError("invalid_mktcap_cells")
    report = {
        "report_version": 1,
        "scope": "monthly_publication",
        "outcome": "source_not_ready",
        "reason_codes": [],
        "required_month_start": begin.isoformat(),
        "required_month_end": end.isoformat(),
        "selected_asof": None,
        "information_cutoff_ts": cutoff.isoformat(),
        "source_contract": source_contract,
        "expected_consumer_contract": expected_consumer_contract,
        "evidence": {
            "period_key": period,
            "monthly_job_status": monthly_job_status,
            "mktcap_cells": mktcap_cells,
            "job_status_is_readiness": False,
            "top_up_count_is_readiness": False,
            "operational_evidence_source": "caller_supplied",
            "consumer_readiness_required": True,
        },
        "source_completeness_certified": False,
        "trading_authority": False,
    }
    if source_contract not in SOURCE_CONTRACTS or expected_consumer_contract not in SOURCE_CONTRACTS:
        return _unavailable(report, "unknown_source_contract", outcome="source_incompatible")
    if source_contract != expected_consumer_contract:
        return _unavailable(report, "source_consumer_contract_mismatch", outcome="source_incompatible")
    if source_contract != IMMUTABLE_PUBLICATIONS:
        return _unavailable(report, "monthly_publication_requires_immutable_source",
                            outcome="source_incompatible")

    try:
        store = PublicationStore(connect)
        cx = store._open(readonly=True)
        try:
            with cx.cursor() as cur:
                cur.execute("SELECT clock_timestamp(), pg_current_snapshot()::text, " + ",".join(
                    "to_regclass(%s) IS NOT NULL" for _ in REQUIRED_RELATIONS), REQUIRED_RELATIONS)
                observed_at, snapshot, *present = cur.fetchone()
                report["evidence"]["source_observed_at"] = instant(observed_at).isoformat()
                report["evidence"]["database_snapshot"] = snapshot
                missing = [name for name, exists in zip(REQUIRED_RELATIONS, present) if not exists]
                report["evidence"]["missing_relations"] = missing
                if missing:
                    return _unavailable(report, "source_schema_unavailable", outcome="source_unavailable")
                # Identical broad-market session definition to capture_month.
                # An October publication cannot satisfy a December request.
                cur.execute("""SELECT max(d) FROM
                    (SELECT d FROM prices_raw_d WHERE d >= %s AND d < %s
                     GROUP BY d HAVING count(*) >= 100) sessions""", (begin, end))
                required_asof = cur.fetchone()[0]
                if required_asof is None:
                    return _unavailable(report, "missing_required_month_price_calendar")
                required_asof = day(required_asof)
                if not begin <= required_asof < end:
                    return _unavailable(report, "required_month_calendar_mismatch")
                report["evidence"]["required_asof"] = required_asof.isoformat()
                # Match the consumer's latest visible generation choice. Do not
                # filter by factor contract and silently choose an older match.
                cur.execute("""SELECT g.generation_id FROM fl_dataset_generations g
                    JOIN fl_publication_requests r USING(request_id)
                    JOIN fl_publication_receipts p USING(generation_id)
                    JOIN fl_publication_outcomes o ON o.attempt_id=g.generation_id
                        AND o.generation_id=g.generation_id AND o.status='published'
                    WHERE g.asof=%s AND p.available_at<=%s
                    ORDER BY g.sealed_at DESC,g.generation_id DESC LIMIT 1""", (required_asof, cutoff))
                selected = cur.fetchone()
                if selected is None:
                    return _unavailable(report, "no_exact_date_publication_before_cutoff")
                generation_id = selected[0]
        finally:
            cx.close()

        # Reuse immutable readback and structural validation rather than interpreting a
        # job_log 'ok', counting receipts, or treating top-up counts as coverage.
        publication = store.readiness_for_generation(generation_id, asof=required_asof, cutoff=cutoff)
        if publication["status"] != "ready":
            return _unavailable(report, _safe_failure(PublicationError(publication["reason"])))
        if day(publication["asof"]) != required_asof:
            return _unavailable(report, "publication_required_asof_mismatch")
        if instant(publication["available_at"]) > cutoff:
            return _unavailable(report, "publication_after_information_cutoff")
        report["evidence"]["publication"] = {
            "generation_id": str(publication["generation_id"]),
            "request_id": str(publication["request_id"]),
            "available_at": instant(publication["available_at"]).isoformat(),
            "universe_sha256": publication["universe_sha256"],
            "factors_sha256": publication["factors_sha256"],
            "factor_coverage": publication["factor_coverage"],
        }
        report["selected_asof"] = required_asof.isoformat()
        report["outcome"] = "publication_ready"
        return report
    except Exception as exc:
        return _unavailable(report, _safe_failure(exc), outcome="source_unavailable")
