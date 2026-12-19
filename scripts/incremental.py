"""Session 10: the self-feeding loop. Run hourly by Railway cron; each job
claims its period_key in job_log (idempotent), does its work, records detail.

daily   (weekdays >= 23:00 UTC): dividend/split calendars -> corp_actions;
        per-active-security price append; TR extension (R16-class jumps are
        flagged to job_log, never auto-repaired without an oracle).
weekly  (Sat >= 12:00 UTC): statement observations append NEW VINTAGES;
        estimates snapshot. Historical value availability remains uncertified.
monthly (day >= 2, >= 13:00 UTC): mktcap top-up, one frozen raw-input
        snapshot, canonical-five computation and immutable publication.
        Separate durable monthly attempts; legacy job_log is preserved.
Force locally: python scripts/incremental.py --force daily|weekly|monthly
"""
import argparse
import hashlib
import json
import os
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from psycopg2.extras import execute_values

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from factorlab.fmp_client import FMPClient
from factorlab.ingest import RDB
from factorlab.tr_precision import gross_return, advance, persist, number, TRInputError
from factorlab.db import conn
from factorlab.monthly_scheduler import run_monthly_period
from factorlab.job_health import (JobFailure, checked_script, due_jobs,
                                  execute_job, require_complete, safe_error)
from factorlab.weekly_fundamentals import ingest_security
from factorlab.refresh_guard import refresh, checked_capture
from factorlab.job_health import estimate_counts

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime.now(timezone.utc)
TODAY = NOW.date().isoformat()


def claim(db, job, key):
    def unit(cur):
        # A stale claim requires reconciliation. Age alone is not proof of a dead writer.
        cur.execute("""INSERT INTO job_log (job, period_key, status)
                       VALUES (%s,%s,'running') ON CONFLICT DO NOTHING""", (job, key))
        return cur.rowcount == 1
    return db.safe(unit)


def finish(db, job, key, status, detail):
    db.safe(lambda cur: cur.execute(
        """UPDATE job_log SET status=%s, detail=%s, ran_at=now()
           WHERE job=%s AND period_key=%s""",
        (status, json.dumps(detail, default=str), job, key)))


def active_secs(db):
    return db.safe(lambda cur: (cur.execute("""
        SELECT DISTINCT ON (sm.security_id) sm.security_id, sm.symbol
        FROM symbol_map sm JOIN securities s USING (security_id)
        WHERE sm.valid_to IS NULL AND s.status='active'
        ORDER BY sm.security_id, sm.valid_from DESC"""), cur.fetchall())[1])


def job_daily(db):
    c = FMPClient(min_interval=0.1)
    detail = {}
    # 1. events via calendars (last 5 days covers weekends/retries)
    f = (NOW.date() - timedelta(days=5)).isoformat()
    sym2sec = {sym: sec for sec, sym in active_secs(db)}
    acts = []
    for logical, kind in (("dividends_calendar", "div_cash"), ("splits_calendar", "split")):
        try:
            rows = FMPClient(min_interval=0.1).get(logical, date_from=f, date_to=TODAY,
                                                   allow_empty=True)
        except Exception as e:
            detail[logical] = safe_error(e)
            detail["source_errors"] = detail.get("source_errors", 0) + 1
            rows = []
        for r in rows:
            sec = sym2sec.get(r.get("symbol"))
            d = r.get("date")
            if not sec or not d:
                continue
            if kind == "split":
                num, den = r.get("numerator"), r.get("denominator")
                ratio = (float(num) / float(den)) if num and den else None
                if ratio:
                    acts.append((sec, d, "split", ratio, None, "calendar"))
            else:
                amt = r.get("dividend") or r.get("adjDividend")
                if amt:
                    acts.append((sec, d, "div_cash", None, float(amt), "calendar"))
    require_complete("daily", detail)
    if acts:
        db.safe(lambda cur: execute_values(cur, """INSERT INTO corp_actions
            (security_id, ex_date, action_type, ratio, amount, source) VALUES %s
            ON CONFLICT (security_id, ex_date, action_type) DO NOTHING""", acts))
    detail["events"] = len(acts)

    # 2. price append + TR extension, parallel
    lasts = db.safe(lambda cur: (cur.execute("""
        SELECT security_id, max(d) FROM prices_raw_d GROUP BY 1"""),
        dict(cur.fetchall()))[1])
    targets = [(sec, sym, str(lasts.get(sec, date(2011, 1, 1)))) for sec, sym in active_secs(db)]
    counts = defaultdict(int)
    lock = threading.Lock()

    def one(c, wdb, sec, sym, last_d):
        if last_d >= TODAY:
            return "current"
        f2 = (date.fromisoformat(last_d) + timedelta(days=1)).isoformat()
        rows = c.get("prices_unadjusted", symbol=sym, date_from=f2, date_to=TODAY,
                     allow_empty=True)
        new = sorted((r["date"], float(r.get("adjOpen") or 0) or None,
                      float(r.get("adjHigh") or 0) or None, float(r.get("adjLow") or 0) or None,
                      float(r["adjClose"]), float(r.get("volume") or 0))
                     for r in rows if r.get("date") and r.get("adjClose") and r["date"] > last_d)
        if not new:
            return "nodata"

        def unit(cur):
            cur.execute("""SELECT d, tr FROM tr_index_d WHERE security_id=%s
                           ORDER BY d DESC LIMIT 1""", (sec,))
            r0 = cur.fetchone()
            cur.execute("SELECT close FROM prices_raw_d WHERE security_id=%s AND d=%s",
                        (sec, last_d))
            base = cur.fetchone()
            if not r0 or not base:
                raise TRInputError("missing_TR_seed_or_price")
            level, prev_close = persist(r0[1]), number(base[0])
            seed_date, price_date = r0[0], last_d
            cur.execute("""SELECT ex_date, action_type, ratio, amount FROM corp_actions
                           WHERE security_id=%s AND ex_date > %s""", (sec, last_d))
            ev = {}
            for d_, t_, ra, am in cur.fetchall():
                ev.setdefault(str(d_), {}).update({t_: ra if t_ == "split" else am})
            tr_rows = []
            for d_, _, _, _, close, _ in new:
                e = ev.get(d_, {})
                gross = gross_return(prev_close, close, e.get("split", 1), e.get("div_cash", 0))
                ret = float(gross) - 1.0
                if abs(ret) > 2.0 and "split" not in e:
                    with lock:
                        counts["JUMP-FLAG"] += 1
                level = advance(level, gross, seed_date=seed_date,
                                price_date=price_date, next_date=d_)
                tr_rows.append((sec, d_, level, "tr-v2-window-priority"))
                prev_close = close
                seed_date = price_date = d_
            execute_values(cur, """INSERT INTO prices_raw_d
                (security_id, d, open, high, low, close, volume) VALUES %s
                ON CONFLICT (security_id, d) DO NOTHING""",
                [(sec,) + r for r in new])
            if tr_rows:
                execute_values(cur, """INSERT INTO tr_index_d
                    (security_id, d, tr, method_version) VALUES %s
                    ON CONFLICT (security_id, d) DO NOTHING""", tr_rows)
        wdb.safe(unit)
        return "ok"

    def work(batch):
        wc = FMPClient(min_interval=0.12)
        wdb = RDB()
        for sec, sym, last_d in batch:
            tag = "error"
            try:
                tag = one(wc, wdb, sec, sym, last_d)
            except Exception as exc:
                with lock:
                    err = safe_error(exc)
                    counts["error_" + err.get("error_code", err["error_type"])] += 1
            with lock:
                counts[tag] += 1
        wdb.close()

    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(work, [targets[i::6] for i in range(6)]))
    detail["prices"] = dict(counts, expected=len(targets))
    return detail


def job_weekly(db):
    detail = {}
    members = db.safe(lambda cur: (cur.execute("""
        SELECT DISTINCT sm.security_id, sm.symbol, i.cik FROM symbol_map sm
        JOIN securities s USING (security_id) JOIN issuers i USING (issuer_id)
        WHERE sm.valid_to IS NULL AND s.status='active'
          AND sm.security_id IN (SELECT DISTINCT security_id FROM universe_snapshots
                                 WHERE in_universe)"""), cur.fetchall())[1])
    if not members:
        raise JobFailure("empty_weekly_scope", {"statements": {}})
    if (len({m[0] for m in members}) != len(members)
            or len({m[1] for m in members}) != len(members)
            or any(not m[1] for m in members)):
        raise JobFailure("ambiguous_weekly_scope", {"statements": {"expected": len(members)}})
    counts = defaultdict(int, expected=len(members), ok=0)
    lock = threading.Lock()

    def work(batch):
        wc = FMPClient(min_interval=0.12)
        wdb = RDB()
        try:
            for sec, sym, cik in batch:
                try:
                    outcomes = ingest_security(wc, wdb, sec, sym, cik, strict=True)
                    accepted = sum(outcomes[k] for k in ("new_vintages", "live_restatements", "unchanged"))
                    with lock:
                        for key, value in outcomes.items():
                            counts[key] += value
                        if accepted and not outcomes["nodata"] and not outcomes["incomplete"]:
                            counts["ok"] += 1
                        else:
                            counts["held"] += 1
                except Exception as exc:
                    error = safe_error(exc)
                    with lock:
                        counts["error"] += 1
                        counts["error_" + error.get("error_code", error["error_type"])] += 1
                        if "sqlstate" in error:
                            counts["sqlstate_" + error["sqlstate"]] += 1
        finally:
            wdb.close()

    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(work, [members[i::6] for i in range(6)]))
    detail["statements"] = dict(counts)
    # Estimates can accrue independently, but a statement error still fails the job.
    try:
        child = checked_script(ROOT, "scripts/estimates_snapshot.py", 3600)
    except JobFailure as exc:
        raise JobFailure(exc.code, dict(detail, **exc.detail)) from exc
    estimates = detail["estimates"] = estimate_counts(child.stdout)
    if (not estimates.get("ok") or estimates.get("error")
            or estimates.get("cells", 0) < estimates["ok"]
            or estimates["ok"] + estimates.get("empty", 0) != estimates.get("expected")):
        raise JobFailure("invalid_estimates_receipt", detail)
    require_complete("weekly", detail)
    if counts["ok"] != counts["expected"]:
        raise JobFailure("incomplete_weekly", detail)
    return detail


def refresh_monthly_mktcap(db, period):
    try:
        detail = refresh(db, FMPClient(min_interval=0.12), period)
    except JobFailure as exc:
        print(json.dumps(dict(job="monthly_refresh", **safe_error(exc),
                              counts=exc.detail)), flush=True)
        raise
    print(json.dumps(dict(job="monthly_refresh", counts=detail)), flush=True)
    return detail


def job_monthly(db, period=None, *, sue_evidence=None, research_cutoff=None):
    # The legacy universe/factor delete-and-rebuild scripts are no longer called.
    # Migration 015 is required before any refresh; no auto-migration occurs.
    if sue_evidence is None:
        from factorlab.sue_use_contract import production_resolver
        production_resolver()
    key = period or NOW.strftime("%Y-%m")
    receipt = {}
    return run_monthly_period(conn, key,
        os.environ.get("FACTORLAB_CODE_SHA", ""),
        selection_event=os.environ.get("FACTORLAB_BENCHMARK_SELECTION", ""),
        vintage_id=os.environ.get("FACTORLAB_BENCHMARK_VINTAGE", ""),
        sue_evidence=sue_evidence, research_cutoff=research_cutoff,
        refresh=lambda: receipt.update(refresh_monthly_mktcap(db, key)),
        capture=lambda *a, **kw: checked_capture(receipt, *a, **kw))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", choices=("daily", "weekly", "monthly"))
    args = parser.parse_args(argv)
    files = ("scripts/incremental.py", "scripts/estimates_snapshot.py",
             "factorlab/fmp_client.py", "factorlab/weekly_fundamentals.py",
             "factorlab/job_health.py", "factorlab/refresh_guard.py")
    print(json.dumps({"executing_sha256": {
        p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in files
    }}, sort_keys=True), flush=True)
    due = due_jobs(NOW, args.force)
    if not due:
        print("nothing due (utc=%s)" % NOW.isoformat())
        return 0
    db = RDB()
    jobs = {"daily": job_daily, "weekly": job_weekly, "monthly": job_monthly}
    failed = False
    try:
        for job, key in due:
            if job == "monthly":
                detail = job_monthly(db, key)
                print(json.dumps({"job": job, "period_key": key, "detail": detail},
                                 sort_keys=True), flush=True)
            elif not execute_job(db, job, key, jobs[job], claim=claim, finish=finish):
                failed = True
    except Exception as exc:
        print(json.dumps(dict(level="error", **safe_error(exc))), flush=True)
        failed = True
    finally:
        db.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
