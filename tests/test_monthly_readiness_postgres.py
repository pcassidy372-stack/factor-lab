"""Readiness against the real immutable store in disposable PostgreSQL only."""
from datetime import timedelta, timezone

import pytest

from factorlab.monthly_readiness import IMMUTABLE_PUBLICATIONS, monthly_readiness
from factorlab.publications import PublicationStore
from publication_samples import sample
from test_monthly_producer_postgres import seed, run_monthly_period, REVISION, legacy_state
from test_publication_postgres import database, query, counts


pytestmark = pytest.mark.postgres


def check(connect, period, cutoff, **kwargs):
    return monthly_readiness(
        connect, period, cutoff, source_contract=IMMUTABLE_PUBLICATIONS,
        expected_consumer_contract=IMMUTABLE_PUBLICATIONS, **kwargs)


def test_current_producer_publication_passes_without_new_attempt_or_receipt(database):
    seed(database)
    result = run_monthly_period(database, "2020-09", REVISION)
    publication = PublicationStore(database).load_id(result["generation_id"])
    before, legacy_before = counts(database), legacy_state(database)
    report = check(database, "2020-09", publication["available_at"],
                   monthly_job_status="ok", mktcap_cells=0)
    assert report["outcome"] == "publication_ready"
    assert report["selected_asof"] == "2020-08-31"
    assert report["evidence"]["publication"]["generation_id"] == result["generation_id"]
    assert report["evidence"]["publication"]["available_at"] == publication["available_at"].astimezone(timezone.utc).isoformat()
    assert result["required_month_start"] == "2020-08-01"
    assert result["required_month_end"] == "2020-09-01"
    assert result["source_contract"] == IMMUTABLE_PUBLICATIONS
    assert counts(database) == before and legacy_state(database) == legacy_before


def test_successful_job_or_older_publication_cannot_fill_missing_required_month(database):
    seed(database)
    result = run_monthly_period(database, "2020-09", REVISION)
    publication = PublicationStore(database).load_id(result["generation_id"])
    query(database, "INSERT INTO job_log(job,period_key,status,detail) VALUES ('monthly','2020-10','ok','{}')")
    report = check(database, "2020-10", publication["available_at"],
                   monthly_job_status="ok", mktcap_cells=0)
    assert report["reason_codes"] == ["missing_required_month_price_calendar"]
    assert report["selected_asof"] is None


def test_later_receipt_does_not_create_earlier_availability(database):
    seed(database)
    result = run_monthly_period(database, "2020-09", REVISION)
    store = PublicationStore(database)
    publication = store.load_id(result["generation_id"])
    before = counts(database)
    report = check(database, "2020-09", publication["available_at"] - timedelta(microseconds=1))
    assert report["reason_codes"] == ["no_exact_date_publication_before_cutoff"]
    assert report["selected_asof"] is None and counts(database) == before
    assert store.load_id(result["generation_id"])["available_at"] == publication["available_at"]


def test_same_month_publication_on_wrong_session_is_not_ready(database):
    seed(database)
    spec, universe, factors = sample()
    spec["asof"] = "2020-08-28"
    for row in universe + factors:
        row["asof"] = spec["asof"]
    publication = PublicationStore(database).publish(spec, lambda _: (universe, factors))
    report = check(database, "2020-09", publication["available_at"])
    assert report["evidence"]["required_asof"] == "2020-08-31"
    assert report["reason_codes"] == ["no_exact_date_publication_before_cutoff"]
    assert report["selected_asof"] is None


def test_unavailable_schema_is_not_an_empty_publication_count(database):
    query(database, "DROP VIEW fl_published_datasets")  # Disposable fixture only.
    report = check(database, "2026-12", "2026-12-09T23:07:00Z", monthly_job_status="ok")
    assert report["outcome"] == "source_unavailable"
    assert report["reason_codes"] == ["source_schema_unavailable"]
    assert "fl_published_datasets" in report["evidence"]["missing_relations"]
