"""Exact-month readiness orchestration; all external I/O is explicitly replaced."""
from datetime import date, datetime, timedelta, timezone
import json

import pytest

from factorlab import monthly_readiness as readiness


UTC = timezone.utc
CUTOFF = datetime(2026, 12, 9, 23, 7, tzinfo=UTC)


@pytest.fixture
def source(monkeypatch):
    state = {
        "present": [True] * len(readiness.REQUIRED_RELATIONS),
        "calendar": date(2026, 11, 30),
        "generation_id": "11111111-1111-1111-1111-111111111111",
        "connections": [], "queries": [], "publication_reads": [],
        "publication": {
            "status": "ready", "asof": date(2026, 11, 30),
            "generation_id": "11111111-1111-1111-1111-111111111111",
            "request_id": "a" * 64, "available_at": CUTOFF,
            "universe_sha256": "b" * 64, "factors_sha256": "c" * 64,
            "factor_coverage": {"gp_a": {"rows": 2, "nonnull": 1,
                                         "missing": {"not_applicable": 1}}},
        },
    }

    class Connection:
        closed = False

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, params=()):
            state["queries"].append((sql, params))
            assert sql.startswith("SELECT "), "readiness attempted a write"
            if "query_error" in state:
                raise state["query_error"]
            if sql.startswith("SELECT clock_timestamp()"):
                self.result = (CUTOFF + timedelta(days=2), "10:11:", *state["present"])
            elif sql.startswith("SELECT max(d)"):
                assert "GROUP BY d HAVING count(*) >= 100" in sql
                self.result = (state["calendar"],)
            else:
                assert "JOIN fl_publication_outcomes" in sql
                assert "factor_contract" not in sql
                assert "ORDER BY g.sealed_at DESC,g.generation_id DESC LIMIT 1" in sql
                self.result = ((state["generation_id"],) if state["generation_id"] is not None else None)

        def fetchone(self):
            return self.result

        def close(self):
            self.closed = True

    def open_readonly(self, *, readonly=False):
        assert readonly is True
        cx = Connection()
        state["connections"].append(cx)
        return cx

    def existing_readiness(self, generation_id, *, asof, cutoff):
        state["publication_reads"].append((generation_id, asof, cutoff))
        return state["publication"]

    monkeypatch.setattr(readiness.PublicationStore, "_open", open_readonly)
    monkeypatch.setattr(readiness.PublicationStore, "readiness_for_generation", existing_readiness)
    monkeypatch.setattr(readiness.PublicationStore, "select",
                        lambda *a: pytest.fail("snapshot-selected ID must not be reselected"))
    yield state
    assert all(cx.closed for cx in state["connections"])


def report(**kwargs):
    return readiness.monthly_readiness(
        lambda: pytest.fail("unmocked database connection"), "2026-12", CUTOFF,
        source_contract=readiness.IMMUTABLE_PUBLICATIONS,
        expected_consumer_contract=readiness.IMMUTABLE_PUBLICATIONS, **kwargs)


def test_exact_november_publication_with_equal_receipt_cutoff_is_ready(source):
    result = report(monthly_job_status="ok", mktcap_cells=0)
    assert result["report_version"] == 1
    assert result["scope"] == "monthly_publication"
    assert result["outcome"] == "publication_ready" and result["reason_codes"] == []
    assert result["required_month_start"] == "2026-11-01"
    assert result["required_month_end"] == "2026-12-01"
    assert result["selected_asof"] == "2026-11-30"
    assert result["information_cutoff_ts"] == CUTOFF.isoformat()
    assert source["queries"][1][1] == (date(2026, 11, 1), date(2026, 12, 1))
    assert source["publication_reads"] == [(source["generation_id"], date(2026, 11, 30), CUTOFF)]
    assert len(source["connections"]) == 1
    assert result["evidence"]["database_snapshot"] == "10:11:"
    assert result["evidence"]["consumer_readiness_required"] is True
    assert result["evidence"]["publication"]["available_at"] == CUTOFF.isoformat()
    assert result["evidence"]["publication"]["factor_coverage"]["gp_a"]["nonnull"] == 1
    assert result["evidence"]["mktcap_cells"] == 0
    assert result["source_completeness_certified"] is result["trading_authority"] is False
    json.dumps(result)  # The report is safe to persist without a custom serializer.


@pytest.mark.parametrize("status,cells", [("ok", 0), ("error", 0), ("absent", 500), (None, None)])
def test_job_status_and_topup_count_are_evidence_only(source, status, cells):
    result = report(monthly_job_status=status, mktcap_cells=cells)
    assert result["outcome"] == "publication_ready"
    assert result["evidence"]["job_status_is_readiness"] is False
    assert result["evidence"]["top_up_count_is_readiness"] is False


def test_nominal_monthly_ok_does_not_hide_missing_required_month(source):
    source["calendar"] = None
    result = report(monthly_job_status="ok", mktcap_cells=0)
    assert result["outcome"] == "source_not_ready"
    assert result["reason_codes"] == ["missing_required_month_price_calendar"]
    assert result["selected_asof"] is None
    assert source["publication_reads"] == []
    assert len(source["queries"]) == 2  # No older-month or legacy-table fallback.


def test_absent_schema_is_distinct_from_empty_month(source):
    source["present"][1] = False
    result = report(monthly_job_status="ok", mktcap_cells=0)
    assert result["outcome"] == "source_unavailable"
    assert result["reason_codes"] == ["source_schema_unavailable"]
    assert result["evidence"]["missing_relations"] == ["fl_published_datasets"]
    assert len(source["queries"]) == 1 and not source["publication_reads"]


@pytest.mark.parametrize("wrong_asof", [date(2026, 10, 30), date(2026, 11, 27)])
def test_publication_must_match_exact_required_date_even_in_correct_month(source, wrong_asof):
    source["publication"]["asof"] = wrong_asof
    result = report()
    assert result["reason_codes"] == ["publication_required_asof_mismatch"]
    assert result["selected_asof"] is None


def test_late_receipt_cannot_satisfy_earlier_information_cutoff(source):
    source["publication"]["available_at"] = CUTOFF + timedelta(microseconds=1)
    result = report()
    assert result["reason_codes"] == ["publication_after_information_cutoff"]
    assert result["selected_asof"] is None


def test_unconfirmed_or_absent_publication_keeps_store_reason(source):
    source["generation_id"] = None
    result = report(monthly_job_status="ok")
    assert result["reason_codes"] == ["no_exact_date_publication_before_cutoff"]
    assert result["evidence"]["required_asof"] == "2026-11-30"
    assert result["selected_asof"] is None
    assert not source["publication_reads"]


def test_latest_incompatible_publication_does_not_fall_back_to_older_match(source):
    source["generation_id"] = "22222222-2222-2222-2222-222222222222"
    source["publication"] = {"status": "unavailable", "reason": "factor_contract_drift"}
    result = report()
    assert result["reason_codes"] == ["factor_contract_drift"]
    assert result["selected_asof"] is None
    assert source["publication_reads"] == [(source["generation_id"], date(2026, 11, 30), CUTOFF)]


@pytest.mark.parametrize("asof,cutoff,reason", [
    ("2026-11-27", CUTOFF, "publication_required_asof_mismatch"),
    ("2026-11-30", CUTOFF - timedelta(microseconds=1), "publication_after_information_cutoff"),
])
def test_generation_specific_readiness_reuses_validation_without_reselection(monkeypatch, asof, cutoff, reason):
    store = readiness.PublicationStore(lambda: pytest.fail("database must be mocked"))
    monkeypatch.setattr(store, "load_id", lambda generation: {
        "asof": date(2026, 11, 30), "available_at": CUTOFF})
    monkeypatch.setattr(store, "select", lambda *a: pytest.fail("must not reselect"))
    result = store.readiness_for_generation("chosen-id", asof=asof, cutoff=cutoff)
    assert result["status"] == "unavailable" and result["reason"] == reason


@pytest.mark.parametrize("source_contract,consumer,reason", [
    (readiness.IMMUTABLE_PUBLICATIONS, readiness.LEGACY_SNAPSHOTS, "source_consumer_contract_mismatch"),
    (readiness.LEGACY_SNAPSHOTS, readiness.IMMUTABLE_PUBLICATIONS, "source_consumer_contract_mismatch"),
    (readiness.LEGACY_SNAPSHOTS, readiness.LEGACY_SNAPSHOTS, "monthly_publication_requires_immutable_source"),
    ("auto", readiness.IMMUTABLE_PUBLICATIONS, "unknown_source_contract"),
])
def test_explicit_contract_mismatch_refuses_before_connection(source_contract, consumer, reason):
    result = readiness.monthly_readiness(
        lambda: pytest.fail("contract mismatch opened database"), "2026-12", CUTOFF,
        source_contract=source_contract, expected_consumer_contract=consumer)
    assert result["outcome"] == "source_incompatible"
    assert result["reason_codes"] == [reason]
    assert result["source_completeness_certified"] is result["trading_authority"] is False


@pytest.mark.parametrize("sqlstate,reason", [
    ("42703", "source_schema_incompatible"),
    ("42501", "source_access_unavailable"),
    ("42P01", "source_schema_unavailable"),
    ("57014", "source_read_timed_out"),
    (None, "source_read_failed"),
])
def test_read_failures_close_connection_and_omit_secret_messages(source, sqlstate, reason):
    class ReadFailure(Exception):
        pgcode = sqlstate
    source["query_error"] = ReadFailure("password=DO_NOT_REPORT")
    result = report()
    assert result["outcome"] == "source_unavailable"
    assert result["reason_codes"] == [reason]
    assert "DO_NOT_REPORT" not in json.dumps(result)


def test_malformed_operational_counts_do_not_open_database():
    with pytest.raises(ValueError, match="invalid_mktcap_cells"):
        report(mktcap_cells=True)
