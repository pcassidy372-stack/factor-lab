"""Synthetic scheduler controls. No live provider, production connection, or real orders."""
from datetime import date
from types import SimpleNamespace

import pytest

from factorlab import refresh_guard as rg, fmp_client as fmp, ingest
from factorlab.job_health import JobFailure, execute_job, safe_error, checked_script
from scripts import estimates_snapshot as est, incremental as inc
from test_publication_postgres import database, query
from test_monthly_producer_postgres import seed, run_monthly_period, REVISION


def profile(symbol="S1", **kw):
    return dict(dict(symbol=symbol, cik="000123", currency="USD", sector="Tech",
                     exchange="NYSE", industry="Synthetic", country="US",
                     isActivelyTrading=True, isEtf=False, isFund=False, isAdr=False), **kw)


ASOF = date(2020, 8, 31)
DAY = date(2020, 9, 3)


@pytest.mark.parametrize("change", [{"isAdr": None}, {"isFund": 0}, {"cik": "987"},
    {"symbol": "OTHER"}, {"currency": "usd"}, {"ipoDate": "2026-01-01"}, {"sector": ""}])
def test_profile_rejects_unknown_or_mismatched_fields(change):
    with pytest.raises(JobFailure):
        rg.profile([profile(**change)], 1, "S1", "123", DAY)


@pytest.mark.parametrize("bad", [None, 0, -1, "1", True, float("inf"), float("nan")])
def test_invalid_cap(bad):
    with pytest.raises(JobFailure):
        rg.cap([dict(symbol="S1", date=str(ASOF), marketCap=bad)], 1, "S1", ASOF)


def test_cap_session_and_duplicates():
    r = dict(symbol="S1", date=str(ASOF), marketCap=12)
    assert rg.cap([r, r], 1, "S1", ASOF)[2] == 12
    for rows in ([], [dict(r, date=str(DAY))], [r, dict(r, marketCap=15)], [dict(r, symbol="S2")]):
        with pytest.raises(JobFailure):
            rg.cap(rows, 1, "S1", ASOF)


@pytest.mark.parametrize("details", [
    {}, {"prices": {"expected": 0}}, {"prices": {"expected": 20, "nodata": 20}},
    {"prices": {"expected": 2, "ok": 1}}, {"prices": {"expected": 2, "ok": 1, "error": 1}}])
def test_daily_rejects_bad_totals(details):
    final = []
    assert not execute_job(None, "daily", "x", lambda db: details, claim=lambda *a: True,
                           finish=lambda *a: final.append(a[3]), emit=lambda s: None)
    assert final == ["error"]


def test_provider_status_and_transport(monkeypatch, tmp_path):
    monkeypatch.setattr(fmp, "ART", tmp_path)
    monkeypatch.setattr(fmp, "RESOLUTION_FILE", tmp_path / "cache")
    c = fmp.FMPClient(api_key="SYNTHETIC_PRIVATE_INPUT", min_interval=0)
    monkeypatch.setattr(fmp.time, "sleep", lambda *_: None)
    def failing(*a, **kw):
        raise fmp.requests.exceptions.ConnectionError("SYNTHETIC_PRIVATE_INPUT")
    monkeypatch.setattr(fmp.requests, "get", failing)
    assert c._call("/synthetic", {}) == (0, None)
    for code, tag in [(0, "transport"), (401, "http401"), (403, "http403"),
                      (429, "http429"), (503, "server")]:
        monkeypatch.setattr(c, "_call", lambda *a: (code, None))
        with pytest.raises(fmp.FMPError) as err:
            c.get("profile", symbol="S1", allow_empty=True)
        assert safe_error(err.value)["error_code"] == "provider_" + tag
        assert "SYNTHETIC" not in str(safe_error(err.value))


def test_child_redaction():
    with pytest.raises(JobFailure) as err:
        checked_script(inc.ROOT, "scripts/estimates_snapshot.py", 60,
                       runner=lambda *a, **k: SimpleNamespace(returncode=1,
                           stdout='{"error": 1, "url": "SECRET", "secret": 4}'))
    assert err.value.detail["estimates"] == {"error": 1}


def test_no_backdating_and_no_unqualified_monthly(monkeypatch):
    monkeypatch.setattr(rg, "utc_day", lambda: DAY)
    with pytest.raises(JobFailure, match="historical_refresh_forbidden"):
        rg.refresh(None, None, "2020-08")
    with pytest.raises(Exception, match="sue_use_production_resolution_unavailable"):
        inc.job_monthly(None, "2020-09")


@pytest.mark.postgres
def test_estimates_duplicate_replay_and_rollback(database, monkeypatch):
    monkeypatch.setattr(ingest, "conn", database)
    db = ingest.RDB()
    r = dict(symbol="S1", date="2020-12-31", epsAvg=1.1, numAnalystsEps=5)
    records = est.normalize([r, dict(reversed(list(r.items())))], DAY, 1, "S1")
    assert len(records) == 1
    for _ in range(2):
        db.atomic(lambda cur: est.persist(cur, records))
    with pytest.raises(JobFailure, match="duplicate_conflict"):
        est.normalize([r, dict(r, epsAvg=1.2)], DAY, 1, "S1")
    changed = est.normalize([dict(r, epsAvg=1.2), dict(r, date="2021-12-31")], DAY, 1, "S1")
    with pytest.raises(JobFailure, match="readback_conflict"):
        db.atomic(lambda cur: est.persist(cur, changed))
    assert query(database, "SELECT eps_avg::float FROM estimates_snapshots") == [(1.1,)]


@pytest.mark.postgres
def test_weekly_real_sql_and_claims(database, monkeypatch):
    monkeypatch.setattr(ingest, "conn", database)
    db = ingest.RDB()
    query(database, """INSERT INTO symbol_map(security_id,symbol,valid_from,source)
                       VALUES (1,'S1','2018-01-01','synthetic')""")
    assert inc.claim(db, "weekly", "synthetic")
    query(database, "UPDATE job_log SET ran_at=now()-interval '10 hours'")
    assert not inc.claim(db, "weekly", "synthetic")
    common = dict(date="2020-06-30", symbol="S1", cik="123", period="Q2",
                  fiscalYear=2020, reportedCurrency="USD")
    feeds = dict(income_q=[dict(common, revenue=123, weightedAverageShsOutDil=10)],
                 balance_q=[dict(common, totalAssets=22)], cashflow_q=[dict(common, operatingCashFlow=4)])
    monkeypatch.setattr(inc, "FMPClient", lambda **kw: SimpleNamespace(get=lambda key, **k: feeds[key]))
    child = SimpleNamespace(stdout='{"ok":1,"expected":1,"cells":2}')
    monkeypatch.setattr(inc, "checked_script", lambda *a: child)
    assert inc.job_weekly(db)["statements"]["new_vintages"] == 1
    assert inc.job_weekly(db)["statements"]["unchanged"] == 1
    feeds["income_q"][0]["revenue"] = 124
    assert inc.job_weekly(db)["statements"]["live_restatements"] == 1
    child.stdout = '{}'
    with pytest.raises(JobFailure, match="invalid_estimates_receipt"):
        inc.job_weekly(db)
    child.stdout = '{"ok":1,"expected":1,"cells":2}'
    feeds["balance_q"].clear()
    with pytest.raises(JobFailure, match="incomplete_weekly"):
        inc.job_weekly(db)
    feeds["income_q"].clear()
    feeds["cashflow_q"].clear()
    ok = execute_job(db, "weekly", "second", inc.job_weekly, claim=inc.claim, finish=inc.finish)
    assert not ok
    assert query(database, "SELECT status FROM job_log WHERE period_key='second'") == [("error",)]
    assert query(database, "SELECT count(DISTINCT source_hash) FROM fundamentals_q") == [(2,)]
    db.close()


@pytest.mark.postgres
def test_monthly_failure_retry_and_publication(database, monkeypatch):
    seed(database)
    monkeypatch.setattr(ingest, "conn", database)
    monkeypatch.setattr(rg, "utc_day", lambda: DAY)
    db = ingest.RDB()
    # Disposable fixture only. Retain the older profiles for a history check.
    query(database, "DELETE FROM mktcap_m")
    state = {"bad": "empty"}
    def get(key, symbol, **kw):
        if symbol == "S2":
            if state["bad"] == "empty":
                return []
            if state["bad"] == "provider":
                raise fmp.FMPError("redact", categories=("http401",))
        if key == "profile":
            return [profile(symbol, isEtf=state["bad"] == "fund" and symbol == "S2")]
        return [dict(symbol=symbol, date=str(ASOF), marketCap=400000000 + int(symbol[1:]) * 1000000)]
    client = SimpleNamespace(get=get)
    def refresh():
        return rg.refresh(db, client, "2020-09")
    for state["bad"] in ("empty", "provider", "fund"):
        with pytest.raises(JobFailure, match="incomplete_monthly_refresh") as exc:
            run_monthly_period(database, "2020-09", REVISION, refresh=refresh)
        assert exc.value.detail["expected"] == 100
        if state["bad"] == "provider":
            assert exc.value.detail["provider_http401"] == 1
        assert query(database, "SELECT count(*) FROM mktcap_m") == [(0,)]
        assert query(database, "SELECT count(*) FROM fl_dataset_generations") == [(0,)]
    state["bad"] = None
    receipt = {}
    def capture(*a, **kw):
        return rg.checked_capture(receipt, *a, **kw)
    def drift():
        receipt.update(refresh())
        query(database, "UPDATE profile_snapshots SET sector='Drift' WHERE asof=%s", (DAY,))
    with pytest.raises(JobFailure, match="monthly_capture_drift"):
        run_monthly_period(database, "2020-09", REVISION, refresh=drift, capture=capture)
    assert query(database, "SELECT count(*) FROM fl_dataset_generations") == [(0,)]
    query(database, "UPDATE profile_snapshots SET sector='Tech' WHERE asof=%s", (DAY,))
    result = run_monthly_period(database, "2020-09", REVISION,
                                refresh=lambda: receipt.update(refresh()), capture=capture)
    assert result["status"] == "published"
    assert refresh()["mktcap_cells"] == 100
    assert query(database, "SELECT count(*) FROM profile_snapshots WHERE asof=%s AND is_active", (DAY,)) == [(100,)]
    assert query(database, "SELECT count(*) FROM profile_snapshots") == [(200,)]
    assert run_monthly_period(database, "2020-09", REVISION,
        refresh=lambda: pytest.fail("unexpected re-fetch"))["status"] == "reused"
    query(database, "UPDATE profile_snapshots SET is_adr=NULL WHERE security_id=1 AND asof=%s", (DAY,))
    query(database, "DELETE FROM mktcap_m WHERE security_id=2")
    with pytest.raises(JobFailure, match="profile_readback_conflict"):
        refresh()
    assert query(database, "SELECT count(*) FROM mktcap_m") == [(99,)]
    db.close()
