"""Exact calendar/scope parity and bounded indexed reads in disposable PostgreSQL."""
from contextlib import contextmanager
from datetime import date, timedelta

import pytest

pytest.importorskip('psycopg2')
from psycopg2.extras import execute_values

from factorlab import monthly_snapshot as capture
from factorlab.publication_contract import PublicationError
from test_publication_postgres import database


pytestmark = pytest.mark.postgres
BEGIN, END = date(2020, 8, 1), date(2020, 9, 1)
GRID_BEGIN = date(2019, 8, 1)


def month_ends():
    end, days = END, []
    for _ in range(13):
        day = end - timedelta(days=1)
        days.append(day)
        end = day.replace(day=1)
    return list(reversed(days))


@pytest.fixture
def prices(database):
    """Shadow only this owned session's prices, including non-PK edge cases."""
    cx = database()
    with cx.cursor() as cur:
        cur.execute('CREATE TEMP TABLE prices_raw_d (security_id integer, d date)')
        cur.execute('CREATE INDEX ON prices_raw_d (security_id,d)')
    try:
        yield cx
    finally:
        cx.close()


def insert(cx, rows):
    with cx.cursor() as cur:
        execute_values(cur, 'INSERT INTO prices_raw_d VALUES %s', rows)


@contextmanager
def snapshot(cx):
    cx.commit()  # Fixture preparation ends before the read-only transaction.
    cx.set_session(readonly=True, autocommit=False, isolation_level='REPEATABLE READ')
    with cx.cursor() as cur:
        yield cur
    cx.rollback()


def original_calendar(cur):
    cur.execute('''SELECT max(d) AS d FROM
        (SELECT d FROM prices_raw_d WHERE d >= %s AND d < %s
         GROUP BY d HAVING count(*) >= 100) sessions
        GROUP BY date_trunc('month',d) ORDER BY 1''', (GRID_BEGIN, END))
    return [{'d': row[0]} for row in cur.fetchall()]


def original_scope(cur, asof):
    cur.execute('''SELECT DISTINCT security_id FROM prices_raw_d
        WHERE d >= %s AND d <= %s ORDER BY security_id''', (BEGIN, asof))
    return [{'security_id': row[0]} for row in cur.fetchall()]


def state(**changes):
    return capture._Budget(capture.CaptureBudget(**{
        'max_scope': 100, 'max_rows': 113, 'max_bytes': 32768,
        'max_seconds': 30, **changes,
    }))


def ordinary_history(cx):
    insert(cx, [(sec, day) for day in month_ends() for sec in range(1, 101)])


def test_sparse_latest_dates_and_historical_ids_match_original_calendar_and_scope(prices):
    days = month_ends()
    # Past broad dates depend on IDs absent from the required month's universe.
    insert(prices, [(sec, day) for day in days[:-1] for sec in range(1001, 1101)])
    valid = days[-1] - timedelta(days=3)
    insert(prices, [(sec, valid) for sec in range(1, 101)])
    # A later 99-row day is not the month end and must not enlarge its scope.
    insert(prices, [(sec, days[-1]) for sec in range(9001, 9100)])
    with snapshot(prices) as cur:
        expected = original_calendar(cur)
        actual = capture._price_calendar(cur, BEGIN, END)
        assert actual == expected and len(actual) == 13
        assert actual[-1] == {'d': valid}
        assert capture._month_scope(cur, BEGIN, valid) == original_scope(cur, valid)
        assert capture._month_scope(cur, BEGIN, valid) == [
            {'security_id': sec} for sec in range(1, 101)]


@pytest.mark.parametrize('latest_ids', [
    [1] * 100,  # Count raw rows, not distinct security IDs.
    [None] * 100,
    list(range(1, 100)) + [None],
])
def test_hundred_raw_rows_include_duplicates_and_null_keys(prices, latest_ids):
    days = month_ends()
    insert(prices, [(sec, day) for day in days[:-1] for sec in range(1, 101)])
    insert(prices, [(sec, days[-1]) for sec in latest_ids])
    with snapshot(prices) as cur:
        calendar = capture._price_calendar(cur, BEGIN, END)
        assert calendar == original_calendar(cur) and len(calendar) == 13
        assert capture._month_scope(cur, BEGIN, days[-1]) == original_scope(cur, days[-1])


def test_ninety_nine_rows_cannot_fill_a_missing_month(prices):
    days = month_ends()
    missing = days[5]
    insert(prices, [(sec, day) for day in days if day != missing for sec in range(1, 101)])
    insert(prices, [(sec, missing) for sec in range(1, 100)])
    with snapshot(prices) as cur:
        assert len(original_calendar(cur)) == 12
        with pytest.raises(PublicationError, match='missing_monthly_price_calendar'):
            capture._price_calendar(cur, BEGIN, END)


def test_empty_prices_refuse_a_calendar(prices):
    with snapshot(prices) as cur:
        assert original_calendar(cur) == []
        with pytest.raises(PublicationError, match='missing_monthly_price_calendar'):
            capture._price_calendar(cur, BEGIN, END)


def test_auxiliary_history_keys_do_not_consume_monthly_scope_or_payload_budget(prices):
    ordinary_history(prices)
    insert(prices, [(sec, date(2010, 1, 1)) for sec in range(1001, 12001)])
    expected_calendar = [{'d': day} for day in month_ends()]
    expected_scope = [{'security_id': sec} for sec in range(1, 101)]
    exact_bytes = sum(len(capture.canonical_json(row).encode())
                      for row in expected_calendar + expected_scope)
    with snapshot(prices) as cur:
        budget = state(max_bytes=exact_bytes)
        budget.bind(cur)
        assert capture._price_calendar(cur, BEGIN, END, budget=budget) == expected_calendar
        assert capture._month_scope(cur, BEGIN, month_ends()[-1], budget=budget) == expected_scope
        assert budget.rows == 113 and budget.bytes == exact_bytes


@pytest.mark.parametrize('changes,reason', [
    ({'max_scope': 99}, 'capture_scope_limit_exceeded'),
    ({'max_rows': 112}, 'capture_row_limit_exceeded'),
    ({'max_bytes': 1}, 'capture_byte_limit_exceeded'),
])
def test_existing_capture_bounds_refuse_without_a_truncated_result(prices, changes, reason):
    ordinary_history(prices)
    with snapshot(prices) as cur:
        budget = state(**changes)
        budget.bind(cur)
        with pytest.raises(PublicationError, match=reason):
            capture._price_calendar(cur, BEGIN, END, budget=budget)
            capture._month_scope(cur, BEGIN, month_ends()[-1], budget=budget)


def plan_nodes(plan):
    yield plan
    for child in plan.get('Plans', []):
        yield from plan_nodes(child)


def test_existing_composite_index_avoids_reading_full_price_history(prices):
    # A real PostgreSQL plan over 200k irrelevant history rows, not an assertion
    # about SQL spelling. This proves the fixture's access shape, not production
    # timing or capacity. No planner settings are overridden.
    with prices.cursor() as cur:
        cur.execute('''INSERT INTO prices_raw_d
            SELECT sec, date '2010-01-01' + bar
            FROM generate_series(1,400) sec CROSS JOIN generate_series(0,499) bar''')
        cur.execute("INSERT INTO prices_raw_d SELECT sec,date '2020-08-31' FROM generate_series(1,100) sec")
        cur.execute('ANALYZE prices_raw_d')
    with snapshot(prices) as cur:
        for sql, params in (
            (capture._CALENDAR_WITNESS_SQL, (date(2020,8,31),) * 2),
            (capture._MONTH_SCOPE_SQL, (BEGIN, date(2020,8,31)) * 2),
        ):
            cur.execute('EXPLAIN (ANALYZE, FORMAT JSON) ' + sql, params)
            plan = cur.fetchone()[0][0]['Plan']
            scans = [node for node in plan_nodes(plan) if node.get('Relation Name') == 'prices_raw_d']
            assert scans and all('Index' in node['Node Type'] for node in scans)
            visited = sum(node['Actual Rows'] * node['Actual Loops'] for node in scans)
            assert visited < 5000
