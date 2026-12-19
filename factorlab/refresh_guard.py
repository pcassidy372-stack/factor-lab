"""Candidate only. Refresh forward inputs with the same scope as monthly capture."""
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import re

from psycopg2.extras import execute_values

from .job_health import JobFailure, safe_error
from .monthly_snapshot import prior_month, _price_calendar, _month_scope, capture_month
from .monthly_producer import fingerprint


def utc_day():
    return datetime.now(timezone.utc).date()


def _required(ok, code):
    if not ok:
        raise JobFailure(code)


def profile(rows, sec, symbol, cik, observed):
    _required(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict),
              'profile_cardinality')
    r = rows[0]
    identity = str(cik or '').lstrip('0')
    _required(re.fullmatch(r'[1-9][0-9]{0,9}', identity) and r.get('symbol') == symbol
              and str(r.get('cik') or '').lstrip('0') == identity, 'profile_identity')
    flags = ('isActivelyTrading', 'isAdr', 'isEtf', 'isFund')
    _required(all(type(r.get(k)) is bool for k in flags), 'profile_flags')
    _required(re.fullmatch('[A-Z]{3}', r.get('currency') or ''), 'profile_currency')
    _required(all(isinstance(r.get(k), str) and r[k].strip()
                  for k in ('sector', 'industry', 'exchange', 'country')), 'profile_classification')
    ipo = date.fromisoformat(r['ipoDate']) if r.get('ipoDate') else None
    _required(not ipo or ipo <= observed, 'future_ipo')
    # Store the source fields used, excluding mutable intraday quotes and unrelated data.
    raw = {k: r.get(k) for k in flags + ('symbol', 'cik', 'sector', 'industry', 'country',
                                         'exchange', 'currency', 'ipoDate')}
    return (sec, observed, symbol, r['sector'], r['industry'], r['exchange'],
            r['isActivelyTrading'], r['isAdr'], r['country'], r['currency'], ipo,
            json.dumps(raw, sort_keys=True, allow_nan=False))


def cap(rows, sec, symbol, asof):
    _required(isinstance(rows, list), 'cap_format')
    values = set()
    for r in rows:
        _required(isinstance(r, dict) and r.get('symbol') == symbol, 'cap_identity')
        if date.fromisoformat(r['date']) != asof:
            continue
        v = r.get('marketCap')
        _required(type(v) in (int, float) and Decimal(str(v)).is_finite() and v > 0, 'cap_value')
        values.add(Decimal(str(v)))
    _required(len(values) == 1, 'cap_conflict' if values else 'cap_missing_session')
    return (asof, sec, values.pop())


def scope(cur, period):
    begin, end = prior_month(period)
    asof = _price_calendar(cur, begin, end)[-1]['d']
    ids = [r['security_id'] for r in _month_scope(cur, begin, asof)]
    _required(0 < len(ids) <= 100000 and None not in ids and len(set(ids)) == len(ids),
              'invalid_month_scope')
    cur.execute("""SELECT sm.security_id, sm.symbol, i.cik
        FROM symbol_map sm JOIN securities s USING (security_id)
        JOIN issuers i USING (issuer_id)
        WHERE sm.security_id=ANY(%s) AND sm.valid_to IS NULL
          AND sm.valid_from<=%s AND s.status='active' ORDER BY sm.security_id""", (ids, asof))
    targets = cur.fetchall()
    _required([r[0] for r in targets] == ids and len(set(r[1] for r in targets)) == len(ids)
              and all(r[1] and r[2] for r in targets), 'month_scope_identity')
    return asof, targets


def store(cur, caps, profiles):
    execute_values(cur, """INSERT INTO mktcap_m(asof, security_id, mktcap)
        VALUES %s ON CONFLICT (asof,security_id) DO NOTHING""", caps)
    execute_values(cur, """INSERT INTO profile_snapshots(security_id, asof, symbol, sector,
        industry, exchange, is_active, is_adr, country, currency, ipo_date, raw)
        VALUES %s ON CONFLICT (security_id,asof) DO NOTHING""", profiles)
    cur.execute("""SELECT asof, security_id, mktcap FROM mktcap_m
        WHERE asof=%s AND security_id=ANY(%s) ORDER BY security_id""",
                (caps[0][0], [r[1] for r in caps]))
    _required(cur.fetchall() == caps, 'cap_readback_conflict')
    cur.execute("""SELECT security_id, asof, symbol, sector, industry, exchange, is_active,
        is_adr, country, currency, ipo_date, raw FROM profile_snapshots
        WHERE asof=%s AND security_id=ANY(%s) ORDER BY security_id""",
                (profiles[0][1], [r[0] for r in profiles]))
    _required(cur.fetchall() == [r[:-1] + (json.loads(r[-1]),) for r in profiles],
              'profile_readback_conflict')


def _identity(asof, observed, caps, profiles):
    return fingerprint([asof, observed, sorted(caps), sorted(profiles)])


def checked_capture(receipt, connect, period, **kw):
    # Bind the separately captured, immutable producer payload to what was verified.
    frozen = capture_month(connect, period, **kw)
    data = frozen.unpack()
    asof, observed = receipt['cap_session'], receipt['observed']
    caps = [(r['security_id'], Decimal(str(r['mktcap'])).normalize())
            for r in data['caps'] if r['asof'] == asof]
    profiles = [(r['security_id'], r['sector'], r['is_adr'])
                for r in data['profiles'] if r['asof'] == observed]
    _required(data['asof'] == asof and len(data['security_ids']) == receipt['expected']
              and sorted(data['security_ids']) == sorted(r[0] for r in caps)
              and _identity(asof, observed, caps, profiles) == receipt['verified_inputs'],
              'monthly_capture_drift')
    return frozen


def refresh(db, client, period):
    observed = utc_day()
    _required(period == observed.strftime('%Y-%m'), 'historical_refresh_forbidden')
    asof, targets = db.atomic(lambda cur: scope(cur, period))
    caps, profiles = [], []
    counts = Counter(expected=len(targets))
    for sec, symbol, cik in targets:
        try:
            rows = client.get('mktcap_hist', symbol=symbol, limit=60,
                              date_from=asof.isoformat(), date_to=asof.isoformat(), allow_empty=True)
            caps.append(cap(rows, sec, symbol, asof))
            raw = client.get('profile', symbol=symbol, allow_empty=True)
            profiles.append(profile(raw, sec, symbol, cik, observed))
            if raw[0]['isEtf'] or raw[0]['isFund'] or not raw[0]['isActivelyTrading']:
                counts['instrument_review'] += 1
        except Exception as exc:
            reason = safe_error(exc)
            counts[reason.get('error_code', reason['error_type'])] += 1
            counts['failed'] += 1
    counts.update(mktcap_cells=len(caps), profiles=len(profiles))
    if (not targets or counts['failed'] or counts['instrument_review'] or
            len(caps) != len(targets) or len(profiles) != len(targets)):
        raise JobFailure('incomplete_monthly_refresh', dict(counts))
    def commit(cur):
        _required(scope(cur, period) == (asof, targets), 'scope_changed')
        _required(utc_day() == observed, 'observation_day_changed')
        store(cur, caps, profiles)
    db.atomic(commit)
    identity = _identity(asof, observed, [(r[1], r[2].normalize()) for r in caps],
                         [(r[0], r[3], r[7]) for r in profiles])
    return dict(counts, cap_session=asof.isoformat(), observed=observed.isoformat(),
                verified_inputs=identity)
