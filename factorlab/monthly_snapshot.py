"""Read one raw-input PostgreSQL snapshot for one completed monthly period.

Never reads legacy universe_snapshots/factor_values, opens an inherited transaction,
uses a reconnecting wrapper, fetches vendors, or writes. Connection ownership is
explicit and closed on every outcome. No source-completeness certification implied.
"""
from dataclasses import dataclass
from datetime import date, timedelta
import math
import re
import time

from .monthly_producer import (CORE_FACTORS, FIELDS, PRODUCER_VERSION, FrozenMonthlyInputs,
                               canonical_json, day, require, instant, number)


@dataclass(frozen=True)
class CaptureBudget:
    """Optional refusal bounds for a complete capture, never sampling limits.

    Bytes are serialized logical payload bytes, not a hard process RSS limit.
    Source rows are accounted as they arrive in small server-cursor batches;
    the final frozen payload, including evidence, must also fit max_bytes.
    Connection factories remain responsible for a finite connect timeout.
    """
    max_scope: int
    max_rows: int
    max_bytes: int
    max_seconds: float

    def __post_init__(self):
        require(all(type(value) is int and 0 < value <= limit for value, limit in (
            (self.max_scope, 100000), (self.max_rows, 5000000),
            (self.max_bytes, 256 * 1024 * 1024))), 'invalid_capture_budget')
        require(type(self.max_seconds) in (int, float)
                and 0 < self.max_seconds <= 300 and math.isfinite(self.max_seconds),
                'invalid_capture_budget')


class _Budget:
    BATCH_ROWS = 32

    def __init__(self, limits):
        self.limits = limits
        self.deadline = time.monotonic() + limits.max_seconds
        self.rows = 0
        self.bytes = 0
        self.query_count = 0
        self.inherited_statement_ms = 0

    def _remaining_ms(self):
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, 'capture_deadline_exceeded')
        return max(1, math.ceil(remaining * 1000))

    def bind(self, cur):
        milliseconds = self._remaining_ms()
        # Read and cap the inherited timeout in one small catalog statement.
        # Do not lengthen an already tighter caller-supplied timeout.
        cur.execute("""SELECT setting::bigint,
            set_config('statement_timeout',
                LEAST(%s, COALESCE(NULLIF(setting::bigint,0),%s))::text,true)
            FROM pg_settings WHERE name='statement_timeout'""",
            (milliseconds, milliseconds))
        self.inherited_statement_ms = int(cur.fetchone()[0])
        self.check()

    def check(self, cur=None):
        milliseconds = self._remaining_ms()
        if self.inherited_statement_ms:
            milliseconds = min(milliseconds, self.inherited_statement_ms)
        if cur is not None:
            # A FETCH or DECLARE must be bounded while PostgreSQL is executing,
            # not only by a client check after an arbitrarily long query.
            cur.execute("SELECT set_config('statement_timeout',%s,true)",
                        (str(milliseconds),))

    def value(self, value, *, rows=0):
        self.check()
        self.rows += rows
        require(self.rows <= self.limits.max_rows, 'capture_row_limit_exceeded')
        self.bytes += len(canonical_json(value).encode('utf-8'))
        require(self.bytes <= self.limits.max_bytes, 'capture_byte_limit_exceeded')
        self.check()

    def frozen(self, snapshot):
        self.check()
        require(len(snapshot.payload_json.encode('utf-8')) <= self.limits.max_bytes,
                'capture_byte_limit_exceeded')
        self.check()


def prior_month(period):
    require(isinstance(period, str) and re.fullmatch(r'\d{4}-\d{2}', period), 'invalid_monthly_period')
    try:
        end = date.fromisoformat(period + '-01')
    except ValueError:
        raise ValueError('invalid_monthly_period') from None
    return (end - timedelta(days=1)).replace(day=1), end


def _rows(cur, query, params=(), *, budget=None, scope=False):
    if budget is None:
        cur.execute(query, params)
        keys = [d.name for d in cur.description]
        return [dict(zip(keys, row)) for row in cur.fetchall()]
    budget.query_count += 1
    output = []
    # An ordinary psycopg cursor can buffer the full result at execute(). Use
    # a server portal for bounded capture, on this SAME read-only snapshot.
    with cur.connection.cursor(name='fl_monthly_capture_%d' % budget.query_count) as stream:
        budget.check(cur)
        stream.execute(query, params)
        while True:
            budget.check(cur)
            count = min(budget.BATCH_ROWS, budget.limits.max_rows - budget.rows + 1)
            if scope:
                count = min(count, budget.limits.max_scope - len(output) + 1)
            batch = stream.fetchmany(count)
            budget.check()
            if not batch:
                break
            # Named-cursor description becomes available after the first FETCH.
            keys = [d.name for d in stream.description]
            for row in batch:
                if scope:
                    require(len(output) < budget.limits.max_scope, 'capture_scope_limit_exceeded')
                item = dict(zip(keys, row))
                budget.value(item, rows=1)
                output.append(item)
    return output


# Walk each distinct leading index key once without scanning its price history.
# This relation is lazy: a calendar witness query can stop as soon as 100 raw
# rows have been found. It is not restricted to current-month securities and
# has no auxiliary historical-key cap. NULL keys are handled separately below
# so the optimized queries retain the old raw-row semantics even without the
# normal prices_raw_d primary-key constraints.
_PRICE_KEYS_SQL = '''WITH RECURSIVE price_keys(security_id) AS (
    (SELECT security_id FROM prices_raw_d WHERE security_id IS NOT NULL
     ORDER BY security_id LIMIT 1)
    UNION ALL
    SELECT next_key.security_id FROM price_keys k CROSS JOIN LATERAL
      (SELECT p.security_id FROM prices_raw_d p
       WHERE p.security_id > k.security_id ORDER BY p.security_id LIMIT 1) next_key
)'''

_CALENDAR_WITNESS_SQL = _PRICE_KEYS_SQL + '''
SELECT count(*) AS threshold_witness_rows FROM (
    SELECT 1 FROM (
        SELECT 1 FROM price_keys k CROSS JOIN LATERAL
          (SELECT 1 FROM prices_raw_d p
           WHERE p.security_id=k.security_id AND p.d=%s LIMIT 100) hit
        UNION ALL
        SELECT 1 FROM prices_raw_d WHERE security_id IS NULL AND d=%s
    ) raw_rows LIMIT 100
) witnesses'''

_MONTH_SCOPE_SQL = _PRICE_KEYS_SQL + '''
SELECT security_id FROM (
    SELECT k.security_id FROM price_keys k WHERE EXISTS (
        SELECT 1 FROM prices_raw_d p WHERE p.security_id=k.security_id
        AND p.d >= %s AND p.d <= %s)
    UNION ALL
    SELECT NULL::integer WHERE EXISTS (
        SELECT 1 FROM prices_raw_d WHERE security_id IS NULL
        AND d >= %s AND d <= %s)
) month_scope ORDER BY security_id'''


def _price_calendar(cur, begin, end, *, budget=None):
    """Exact last >=100-raw-row session in every one of the 13 required months.

    Probe dates backwards using the existing (security_id,d) access path.
    Witness counts are bounded internal control results, not captured payload
    rows. Only the chosen 13 calendar rows consume the same row/byte budget as
    before; there is no client-side materialization of historical price keys.
    Every probe still obeys the remaining and inherited statement deadline.
    """
    month_end, reverse_grid = end, []
    for _ in range(13):
        month_start = (month_end - timedelta(days=1)).replace(day=1)
        candidate = month_end - timedelta(days=1)
        while candidate >= month_start:
            if budget is not None:
                budget.check(cur)
            cur.execute(_CALENDAR_WITNESS_SQL, (candidate, candidate))
            witnesses = cur.fetchone()[0]
            if budget is not None:
                budget.check()
            if witnesses == 100:
                row = {'d': candidate}
                if budget is not None:
                    budget.value(row, rows=1)
                reverse_grid.append(row)
                break
            candidate -= timedelta(days=1)
        else:
            require(False, 'missing_monthly_price_calendar')
        month_end = month_start
    calendar = list(reversed(reverse_grid))
    require(len(calendar) == 13 and calendar[-1]['d'] >= begin,
            'missing_monthly_price_calendar')
    return calendar


def _month_scope(cur, begin, asof, *, budget=None):
    """All raw IDs in begin..asof, independently of published membership."""
    return _rows(cur, _MONTH_SCOPE_SQL, (begin, asof, begin, asof),
                 budget=budget, scope=True)


class _BoundedControlCursor:
    """Bound a fixed benchmark reader using a distinct timeout-control cursor."""
    def __init__(self, cursor, control, budget):
        self.cursor, self.control, self.budget = cursor, control, budget

    def __getattr__(self, name):
        return getattr(self.cursor, name)

    def execute(self, query, params=()):
        self.budget.check(self.control)
        result = self.cursor.execute(query, params)
        self.budget.check()
        return result

    def fetchone(self):
        self.budget.check(self.control)
        row = self.cursor.fetchone()
        self.budget.check()
        return row

    def fetchall(self):
        self.budget.check(self.control)
        rows = self.cursor.fetchall()
        self.budget.check()
        return rows


def _bounded_selection(cur, period, selection_event, vintage_id, budget):
    from .benchmark_vintages import read_selection
    budget.check(cur)
    # Size/count metadata is read in the SAME snapshot before materializing
    # either bytea header or the benchmark values. A post-fetch validator alone
    # would not bound those ordinary cursor reads.
    cur.execute('''SELECT octet_length(h.document),octet_length(h.payload),
        (SELECT count(*) FROM public.benchmark_vintage_values v WHERE v.vintage_id=h.vintage_id)
        FROM public.benchmark_vintage_selections s
        JOIN public.benchmark_vintages h USING(vintage_id,period)
        WHERE s.event_id=%s AND s.period=%s AND s.vintage_id=%s''',
        (selection_event, period, vintage_id))
    sizes = cur.fetchone()
    budget.check()
    require(sizes is not None, 'explicit_selection_not_found')
    require(len(sizes) == 3 and all(type(value) is int and value >= 0 for value in sizes),
            'capture_benchmark_header_invalid')
    document_bytes, payload_bytes, value_rows = sizes
    require(document_bytes <= 262144 and payload_bytes <= 5242880,
            'capture_benchmark_payload_limit_exceeded')
    require(value_rows <= 13, 'capture_benchmark_value_limit_exceeded')
    require(budget.bytes + document_bytes + payload_bytes <= budget.limits.max_bytes,
            'capture_byte_limit_exceeded')
    require(budget.rows + value_rows <= budget.limits.max_rows,
            'capture_row_limit_exceeded')
    with cur.connection.cursor() as reader:
        selected = read_selection(_BoundedControlCursor(reader, cur, budget),
                                  period, selection_event, vintage_id)
    budget.value(selected, rows=len(selected['rows']))
    return selected


def capture_month(connect, period, *, selection_event, vintage_id, sue_evidence=None,
                  research_cutoff=None, capture_budget=None, cutoff_mode='requested',
                  capture_report=None):
    """Capture the complete canonical source; optional diagnostics change no defaults.

    ``requested`` preserves the existing caller-supplied research cutoff exactly.
    ``observed`` explicitly creates a NEW observed-research snapshot whose cutoff
    is its actual final DB observation clock, and requalifies its evidence there.
    The caller keeps the initial evidence cutoff in a separate pilot report.
    Neither mode edits retained evidence, prior snapshots or publication receipts.
    An optional fresh ``capture_report`` mapping receives actual transaction
    settings and the final DB clock separately from immutable snapshot bytes.
    """
    from .sue_use_contract import assess, require_snapshot, utc
    require(capture_budget is None or isinstance(capture_budget, CaptureBudget), 'invalid_capture_budget')
    require(cutoff_mode in ('requested', 'observed'), 'invalid_capture_cutoff_mode')
    require(capture_report is None or (type(capture_report) is dict and not capture_report),
            'invalid_capture_report')
    budget = _Budget(capture_budget) if capture_budget is not None else None
    require(sue_evidence is not None, 'sue_use_evidence_required')
    qualification = assess(sue_evidence, research_cutoff)
    if budget is not None:
        budget.value(sue_evidence)
    from psycopg2.extensions import STATUS_READY
    from .benchmark_vintages import identifier, read_selection
    identifier(selection_event); identifier(vintage_id)
    begin, end = prior_month(period)
    if budget is not None:
        budget.check()
    cx = connect()
    try:
        require(not cx.closed and cx.status == STATUS_READY, 'snapshot_requires_idle_connection')
        cx.set_session(readonly=True, autocommit=False, isolation_level='REPEATABLE READ')
        with cx.cursor() as cur:
            if budget is not None:
                budget.bind(cur)
                budget.check(cur)
            explicit_observation = budget is not None or cutoff_mode == 'observed' or capture_report is not None
            if explicit_observation:
                cur.execute("SELECT current_setting('transaction_read_only'), "
                            "clock_timestamp(), current_setting('transaction_isolation')")
                readonly, now, isolation = cur.fetchone()
                require(readonly == 'on' and isolation == 'repeatable read',
                        'capture_readonly_snapshot_required')
                if capture_report is not None:
                    capture_report.update(transaction_read_only=readonly, transaction_isolation=isolation)
            else:
                cur.execute("SELECT current_setting('transaction_read_only'), clock_timestamp()")
                readonly, now = cur.fetchone()
            now = instant(now)
            require(readonly == 'on' and end <= now.date(), 'completed_month_required')
            # Preserve the legacy broad-market >=100-price session definition.
            # Do not select an arbitrary previous month when the requested one is absent.
            calendar = _price_calendar(cur, begin, end, budget=budget)
            asof = calendar[-1]['d']
            # Scope is independently queried before reading any payload rows.
            scope = _month_scope(cur, begin, asof, budget=budget)
            ids = [r['security_id'] for r in scope]
            require(0 < len(ids) <= 100000, 'empty_or_oversized_month_scope')
            payload = dict(producer_version=PRODUCER_VERSION, asof=asof, month_grid=[r['d'] for r in calendar],
                           security_ids=ids, expected_universe=len(ids))
            payload['prices'] = _rows(cur, '''SELECT s.security_id, p.d, p.close, p.volume
                FROM unnest(%s::int[]) s(security_id) CROSS JOIN LATERAL
                (SELECT d,close,volume FROM prices_raw_d WHERE security_id=s.security_id AND d<=%s
                 ORDER BY d DESC LIMIT 63) p ORDER BY s.security_id,p.d''', (ids, asof), budget=budget)
            payload['caps'] = _rows(cur, '''SELECT security_id,asof,mktcap FROM mktcap_m
                WHERE security_id=ANY(%s) AND asof >= %s AND asof <= %s ORDER BY security_id,asof''',
                (ids, begin, asof), budget=budget)
            payload['profiles'] = _rows(cur, '''SELECT DISTINCT ON (security_id)
                security_id,asof,sector,is_adr FROM profile_snapshots
                WHERE security_id=ANY(%s) AND asof<=%s ORDER BY security_id,asof DESC''', (ids, now.date()), budget=budget)
            payload['symbols'] = _rows(cur, '''SELECT security_id,symbol,valid_from,valid_to FROM symbol_map
                WHERE security_id=ANY(%s) AND valid_from<=%s ORDER BY security_id,symbol,valid_from''',
                (ids, now.date()), budget=budget)
            payload['adr_history'] = _rows(cur, '''SELECT security_id,asof,is_adr FROM profile_snapshots
                WHERE security_id=ANY(%s) AND asof<=%s AND is_adr ORDER BY security_id,asof''', (ids, now.date()), budget=budget)
            payload['fundamentals'] = _rows(cur, '''SELECT security_id,fiscal_period_end,vintage_id,
                accepted_date,observed_at,timing_pit,value_pit,source_hash,mapping_version,currency,'''
                + ','.join(FIELDS) + ''' FROM fundamentals_q WHERE security_id=ANY(%s)
                AND timing_pit AND accepted_date IS NOT NULL AND fiscal_period_end<=%s
                ORDER BY security_id,fiscal_period_end,vintage_id''', (ids, asof), budget=budget)
            payload['returns'] = _rows(cur, '''SELECT security_id,d,tr,method_version FROM tr_index_d
                WHERE security_id=ANY(%s) AND d=ANY(%s::date[]) ORDER BY security_id,d''',
                (ids, payload['month_grid']), budget=budget)
            payload['surprises'] = _rows(cur, '''SELECT security_id,report_date,eps_actual,eps_est,sue
                FROM surprises WHERE security_id=ANY(%s) AND report_date >= %s AND report_date <= %s
                ORDER BY security_id,report_date''', (ids, asof - timedelta(days=140), asof), budget=budget)
            payload['sue_history'] = _rows(cur, '''SELECT security_id,report_date,eps_actual,eps_est,sue
                FROM surprises WHERE security_id=ANY(%s) AND report_date<=%s ORDER BY security_id,report_date''', (ids,asof), budget=budget)
            require_snapshot(sue_evidence,research_cutoff,payload['surprises'],payload['sue_history'],ids,asof)
            payload['sue_evidence'] = sue_evidence
            payload['research_cutoff'] = utc(research_cutoff)
            benchmark = (read_selection(cur, period, selection_event, vintage_id)
                         if budget is None else
                         _bounded_selection(cur, period, selection_event, vintage_id, budget))
            payload['benchmark_identity'] = benchmark
            payload['benchmarks'] = benchmark['rows']
            payload['registry'] = _rows(cur, '''SELECT factor_id,version,formula_hash,params,frozen
                FROM factor_definitions WHERE factor_id=ANY(%s) ORDER BY factor_id''', (list(CORE_FACTORS),), budget=budget)
            # Benchmark is a required upstream review input, not a sixth factor.
            require({r['asof'] for r in payload['benchmarks']} == {d.isoformat() for d in payload['month_grid']},
                    'incomplete_benchmark_grid')
            require(all(r['tr'] is not None and number(r['tr']) > 0
                        for r in payload['benchmarks']), 'invalid_benchmark_value')
            if budget is not None:
                budget.check(cur)
            cur.execute('SELECT clock_timestamp(), pg_current_snapshot()::text')
            payload['observed_at'], payload['database_snapshot'] = cur.fetchone()
            if capture_report is not None:
                capture_report['observed_at'] = utc(payload['observed_at'])
            if cutoff_mode == 'observed':
                observed = instant(payload['observed_at'])
                require(now <= observed, 'capture_observation_clock_order')
                payload['research_cutoff'] = utc(observed)
                qualification = require_snapshot(
                    sue_evidence, payload['research_cutoff'], payload['surprises'],
                    payload['sue_history'], ids, asof)
                require(instant(qualification['not_before']) <= observed,
                        'sue_use_snapshot_availability')
        if budget is not None:
            budget.check()
        snapshot = FrozenMonthlyInputs.freeze(payload)
        if budget is not None:
            budget.frozen(snapshot)
        return snapshot
    except Exception:
        # A server-side statement timeout at the overall deadline is reported
        # as the same finite budget refusal as a between-batch expiry.
        if budget is not None and time.monotonic() >= budget.deadline:
            require(False, 'capture_deadline_exceeded')
        raise
    finally:
        cx.close()
