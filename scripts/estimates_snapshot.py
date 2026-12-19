"""Append current estimates. Duplicate conflicts are holds, never last-row-wins."""
from decimal import Decimal
import json
import math
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

from psycopg2.extras import execute_values

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from factorlab.fmp_client import FMPClient
from factorlab.ingest import RDB
from factorlab.job_health import JobFailure, safe_error


def g(row, *keys):
    vals = [row[k] for k in keys if row.get(k) is not None]
    if any(type(v) not in (float, int) or not math.isfinite(v) or v != vals[0] for v in vals):
        raise JobFailure("estimate_invalid")
    return vals[0] if vals else None


def normalize(rows, today, sec, symbol):
    unique = {}
    for r in rows:
        if r.get("symbol") != symbol:
            raise JobFailure("estimate_symbol")
        d = date.fromisoformat(r["date"])
        if d.year < today.year:
            continue
        eps = g(r, "epsAvg", "estimatedEpsAvg")
        rev = g(r, "revenueAvg", "estimatedRevenueAvg")
        ne = g(r, "numAnalystsEps", "numberAnalystsEstimatedEps", "numberAnalystEstimatedEps")
        nr = g(r, "numAnalystsRevenue", "numberAnalystsEstimatedRevenue", "numberAnalystEstimatedRevenue")
        if (eps is None and rev is None) or any(v is not None and (type(v) != int or v < 0)
                                               for v in (ne, nr)):
            raise JobFailure("estimate_fields")
        rec = (today, sec, d, eps, ne, rev, nr, json.dumps(r, sort_keys=True, allow_nan=False))
        if unique.setdefault(d, rec) != rec:
            raise JobFailure("estimate_duplicate_conflict")
    return [unique[d] for d in sorted(unique)]


def persist(cur, records):
    execute_values(cur, """INSERT INTO estimates_snapshots
        (asof, security_id, fy_date, eps_avg, eps_n, rev_avg, rev_n, raw)
        VALUES %s ON CONFLICT (asof, security_id, fy_date) DO NOTHING""", records)
    cur.execute("""SELECT asof,security_id,fy_date,eps_avg,eps_n,rev_avg,rev_n,raw
        FROM estimates_snapshots WHERE asof=%s AND security_id=%s ORDER BY fy_date""",
                records[0][:2])
    if cur.fetchall() != [r[:3] + tuple(Decimal(str(x)) if x is not None else None for x in r[3:7])
                          + (json.loads(r[-1]),) for r in records]:
        raise JobFailure("estimate_readback_conflict")


def run(db, today):
    members = db.safe(lambda cur: (cur.execute("""
        SELECT u.security_id, sm.symbol FROM universe_snapshots u
        LEFT JOIN symbol_map sm ON sm.security_id=u.security_id AND sm.valid_to IS NULL
        WHERE u.asof=(SELECT max(asof) FROM universe_snapshots) AND u.in_universe"""),
        cur.fetchall())[1])
    if (not members or any(not sym for _, sym in members)
            or any(len({r[i] for r in members}) != len(members) for i in (0, 1))):
        raise JobFailure("estimate_scope")

    def work(batch):
        counts = Counter()
        if not batch:
            return counts
        client, worker = FMPClient(min_interval=0.15), RDB()
        try:
            for sec, sym in batch:
                try:
                    rows = client.get("estimates", symbol=sym, limit=6, allow_empty=True)
                    records = normalize(rows, today, sec, sym)
                    if datetime.now(timezone.utc).date() != today:
                        raise JobFailure("estimate_day_changed")
                    if records:
                        worker.atomic(lambda cur: persist(cur, records))
                        counts["ok"] += 1
                        counts["cells"] += len(records)
                    else:
                        counts["empty"] += 1
                except Exception as exc:
                    err = safe_error(exc)
                    counts["error"] += 1
                    counts["error_" + err.get("error_code", err["error_type"])] += 1
        finally:
            worker.close()
        return counts

    with ThreadPoolExecutor(max_workers=6) as pool:
        counts = sum(pool.map(work, [members[i::6] for i in range(6)]), Counter())
    counts["expected"] = len(members)
    if counts["error"] or not counts["ok"] or counts["ok"] + counts["empty"] != len(members):
        raise JobFailure("incomplete_estimates", dict(counts))
    return dict(counts)


def main():
    db = RDB()
    try:
        print(json.dumps(run(db, datetime.now(timezone.utc).date()), sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps(dict(getattr(exc, "detail", {}), **safe_error(exc)), sort_keys=True))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
