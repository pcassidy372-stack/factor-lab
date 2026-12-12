"""Optional complete-capture bounds and explicit observed-research clocks."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
from types import SimpleNamespace

import pytest

from factorlab import monthly_snapshot as capture
from factorlab.monthly_producer import FrozenMonthlyInputs, canonical_json
from factorlab.publication_contract import PublicationError
from monthly_samples import monthly_sample
from sue_use_samples import CUTOFF, attach, change


INITIAL = datetime(2020, 9, 2, 14, tzinfo=timezone.utc)
FINAL = INITIAL + timedelta(microseconds=123456)
SELECTION = '11111111-1111-1111-1111-111111111111'
VINTAGE = '22222222-2222-2222-2222-222222222222'


class Cursor:
    def __init__(self, connection, name=None):
        self.connection, self.name = connection, name
        self.description = None
        self.closed = False
        self.position = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def execute(self, sql, args=()):
        self.connection.queries.append((' '.join(sql.split()), args, self.name))
        if 'FROM pg_settings' in sql:
            old = self.connection.statement_ms
            current = min(args[0], old) if old else args[0]
            self.connection.statement_ms = current
            self.connection.timeout_values.append(current)
            self.rows = [(old, str(current))]
            self.names = ['setting', 'set_config']
        elif "set_config('statement_timeout'" in sql:
            current = int(args[0])
            self.connection.statement_ms = current
            self.connection.timeout_values.append(current)
            self.rows, self.names = [(str(current),)], ['set_config']
        elif "current_setting('transaction_read_only')" in sql:
            if 'transaction_isolation' in sql:
                self.rows, self.names = [('on', INITIAL, 'repeatable read')], ['read_only', 'clock', 'isolation']
            else:
                self.rows, self.names = [('on', INITIAL)], ['read_only', 'clock']
        elif 'octet_length(h.document)' in sql:
            self.rows, self.names = [self.connection.benchmark_sizes], ['document_bytes', 'payload_bytes', 'value_rows']
        elif 'pg_current_snapshot()' in sql:
            self.rows, self.names = [(self.connection.final, '77:77:')], ['clock', 'snapshot']
        elif 'AS threshold_witness_rows' in sql:
            count = 100 if args[0].isoformat() in self.connection.payload['month_grid'] else 0
            self.rows, self.names = [(count,)], ['threshold_witness_rows']
        else:
            rows = self.connection.source_rows(sql)
            self.names = list(rows[0]) if rows else []
            self.rows = [tuple(row[key] for key in self.names) for row in rows]
        self.position = 0
        # A real named cursor has no description until FETCH.
        self.description = None if self.name else [SimpleNamespace(name=key) for key in self.names]

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        assert self.name is None, 'bounded source used fetchall'
        return self.rows

    def fetchmany(self, count):
        assert self.name is not None and 0 < count <= 32
        self.connection.fetch_sizes.append(count)
        self.description = [SimpleNamespace(name=key) for key in self.names]
        rows = self.rows[self.position:self.position + count]
        self.position += len(rows)
        if self.connection.after_fetch:
            self.connection.after_fetch()
        return rows


class Connection:
    status = 1  # psycopg2.extensions.STATUS_READY

    def __init__(self, payload, *, final=FINAL):
        self.payload = deepcopy(payload)
        self.final = final
        self.closed = False
        self.sessions, self.queries, self.cursors = [], [], []
        self.fetch_sizes, self.timeout_values = [], []
        self.statement_ms = 1000
        self.benchmark_sizes = (100, 200, 13)
        self.after_fetch = None

    def cursor(self, name=None):
        result = Cursor(self, name)
        self.cursors.append(result)
        return result

    def set_session(self, **kwargs):
        self.sessions.append(kwargs)

    def close(self):
        self.closed = True

    def source_rows(self, sql):
        if 'SELECT max(d) AS d' in sql:
            return [dict(d=date.fromisoformat(value)) for value in self.payload['month_grid']]
        if ') month_scope ORDER BY security_id' in sql:
            return [dict(security_id=value) for value in self.payload['security_ids']]
        if 'CROSS JOIN LATERAL' in sql:
            return self.payload['prices']
        for table, field in (
            ('mktcap_m', 'caps'), ('symbol_map', 'symbols'),
            ('fundamentals_q', 'fundamentals'), ('tr_index_d', 'returns'),
            ('factor_definitions', 'registry'),
        ):
            if 'FROM ' + table in sql:
                return self.payload[field]
        if 'FROM profile_snapshots' in sql:
            return self.payload['adr_history' if 'AND is_adr' in sql else 'profiles']
        if 'FROM surprises' in sql:
            return self.payload['surprises' if 'report_date >=' in sql else 'sue_history']
        raise AssertionError(sql)


@pytest.fixture
def source(monkeypatch):
    payload = monthly_sample(2)
    evidence = attach(payload)
    benchmark = dict(
        mode='benchmark-vintage-v1', selection_event_id=SELECTION, vintage_id=VINTAGE,
        rows=payload['benchmarks'], period='2020-09',
    )
    monkeypatch.setattr('factorlab.benchmark_vintages.read_selection',
                        lambda *args: deepcopy(benchmark))
    opened = []

    def connect():
        cx = Connection(payload)
        opened.append(cx)
        return cx

    def run(**kwargs):
        return capture.capture_month(
            connect, '2020-09', selection_event=SELECTION, vintage_id=VINTAGE,
            sue_evidence=evidence, research_cutoff=CUTOFF, **kwargs)

    return SimpleNamespace(payload=payload, evidence=evidence, opened=opened,
                           connect=connect, run=run)


def budget(**changes):
    return capture.CaptureBudget(**{
        'max_scope': 100, 'max_rows': 10000, 'max_bytes': 4 * 1024 * 1024,
        'max_seconds': 30, **changes,
    })


def test_optional_budget_preserves_complete_default_snapshot_bytes(source):
    ordinary = source.run()
    bounded = source.run(capture_budget=budget())
    assert bounded.payload_json == ordinary.payload_json
    # Recorded by executing c4d515fc35b0413a159e77dae06664fa0d21fcfd's
    # original capture against the same inputs and fixed DB clocks. The real
    # synthetic-acquisition lifecycle gives evidence a fresh nonce; compare
    # those supplied bytes verbatim and pin the remaining stable projection.
    projection = ordinary.unpack()
    assert projection.pop('sue_evidence') == source.evidence
    assert hashlib.sha256(canonical_json(projection).encode()).hexdigest() == (
        'd5229b6d76818fd5de783c66347124b79434eef88f9e98fe242dbf9392b8396c')
    assert ordinary.unpack()['research_cutoff'] == CUTOFF
    assert bounded.unpack()['expected_universe'] == 2
    assert len(bounded.unpack()['prices']) == 126
    assert len(bounded.unpack()['sue_history']) == len(source.payload['sue_history'])
    assert not any(cur.name for cur in source.opened[0].cursors)
    assert any(cur.name for cur in source.opened[1].cursors)
    assert max(source.opened[1].fetch_sizes) <= 32
    # Even a 30s capture may not lengthen an inherited 1s statement timeout.
    assert max(source.opened[1].timeout_values) <= 1000
    for cx in source.opened:
        assert cx.closed and all(cur.closed for cur in cx.cursors)
        assert cx.sessions == [dict(readonly=True, autocommit=False, isolation_level='REPEATABLE READ')]


@pytest.mark.parametrize('limits,reason', [
    ({'max_scope': 1}, 'capture_scope_limit_exceeded'),
    ({'max_rows': 14}, 'capture_row_limit_exceeded'),
    ({'max_bytes': 1}, 'capture_byte_limit_exceeded'),
])
def test_limits_refuse_the_whole_capture_without_a_partial_snapshot(source, limits, reason):
    with pytest.raises(PublicationError, match=reason):
        source.run(capture_budget=budget(**limits))
    assert all(cx.closed for cx in source.opened)
    assert all(cur.closed for cx in source.opened for cur in cx.cursors)
    if 'max_bytes' in limits:
        assert not source.opened  # Qualified evidence alone exceeds this budget.
    else:
        assert not any('SELECT s.security_id, p.d, p.close, p.volume' in text
                       for text, _, _ in source.opened[0].queries)


def test_final_serialized_snapshot_must_fit_not_only_fetched_source_rows(source):
    ordinary = source.run()
    with pytest.raises(PublicationError, match='capture_byte_limit_exceeded'):
        source.run(capture_budget=budget(max_bytes=len(ordinary.payload_json.encode()) - 1))
    assert source.opened[-1].closed


def test_observed_mode_uses_exact_final_database_clock_and_preserves_evidence(source):
    before = deepcopy(source.evidence)
    observation = {}
    observed = source.run(capture_budget=budget(), cutoff_mode='observed', capture_report=observation).unpack()
    assert observed['observed_at'] == FINAL.isoformat()
    assert observed['research_cutoff'] == FINAL.isoformat()
    assert observed['research_cutoff'] != CUTOFF
    assert source.evidence == before
    assert observation == dict(transaction_read_only='on',
                               transaction_isolation='repeatable read', observed_at=FINAL.isoformat())
    assert 'capture_report' not in observed
    requested = source.run().unpack()
    assert requested['research_cutoff'] == CUTOFF
    assert source.evidence == before


@pytest.mark.parametrize('delta,accepted', [(0, True), (1, False)])
def test_new_cutoff_requalifies_real_package_at_exact_microsecond_boundary(source, delta, accepted):
    change(source.evidence, 'policy',
           lambda item: item.update(available_at=(FINAL + timedelta(microseconds=delta)).isoformat()))
    if accepted:
        assert source.run(cutoff_mode='observed').unpack()['research_cutoff'] == FINAL.isoformat()
    else:
        # Initial 2099 cutoff qualifies it; actual final DB observation does not.
        with pytest.raises(ValueError, match='sue_use_after_cutoff'):
            source.run(cutoff_mode='observed')
    assert source.opened[-1].closed


def test_observed_clock_must_not_move_backwards(source):
    def connect():
        cx = Connection(source.payload, final=INITIAL - timedelta(microseconds=1))
        source.opened.append(cx)
        return cx

    with pytest.raises(PublicationError, match='capture_observation_clock_order'):
        capture.capture_month(connect, '2020-09', selection_event=SELECTION,
            vintage_id=VINTAGE, sue_evidence=source.evidence,
            research_cutoff=CUTOFF, cutoff_mode='observed')
    assert source.opened[-1].closed


def test_deadline_between_batches_refuses_and_closes_snapshot(source, monkeypatch):
    clock = [0.]
    monkeypatch.setattr(capture.time, 'monotonic', lambda: clock[0])

    def connect():
        cx = Connection(source.payload)
        source.opened.append(cx)
        cx.after_fetch = lambda: clock.__setitem__(0, 2.)
        return cx

    with pytest.raises(PublicationError, match='capture_deadline_exceeded'):
        capture.capture_month(connect, '2020-09', selection_event=SELECTION,
            vintage_id=VINTAGE, sue_evidence=source.evidence, research_cutoff=CUTOFF,
            capture_budget=budget(max_seconds=1))
    assert source.opened[-1].closed
    assert len(source.opened[-1].fetch_sizes) == 1


def test_calendar_control_queries_obey_capture_deadline(source, monkeypatch):
    clock = [0.]
    monkeypatch.setattr(capture.time, 'monotonic', lambda: clock[0])
    fetchone = Cursor.fetchone

    def timed_fetchone(cur):
        row = fetchone(cur)
        if cur.names == ['threshold_witness_rows']:
            clock[0] += .25
        return row

    monkeypatch.setattr(Cursor, 'fetchone', timed_fetchone)
    with pytest.raises(PublicationError, match='capture_deadline_exceeded'):
        source.run(capture_budget=budget(max_seconds=1))
    cx = source.opened[-1]
    assert cx.closed and all(cur.closed for cur in cx.cursors)
    assert sum('AS threshold_witness_rows' in text for text, _, _ in cx.queries) == 4
    assert not any(') month_scope ORDER BY security_id' in text for text, _, _ in cx.queries)
    assert max(cx.timeout_values) <= 1000


def test_statement_deadline_shrinks_before_server_fetches(source, monkeypatch):
    clock = [0.]
    monkeypatch.setattr(capture.time, 'monotonic', lambda: clock[0])
    cx = Connection(source.payload)
    cx.statement_ms = 10000
    cx.after_fetch = lambda: clock.__setitem__(0, clock[0] + .1)
    state = capture._Budget(budget(max_seconds=3))
    with cx.cursor() as cur:
        state.bind(cur)
        values = capture._rows(cur, 'SELECT d FROM prices_raw_d CROSS JOIN LATERAL x', budget=state)
    assert len(values) == 126
    assert max(cx.timeout_values) <= 3000
    assert min(cx.timeout_values) < 3000
    assert all(left >= right for left, right in zip(cx.timeout_values, cx.timeout_values[1:]))


def test_capture_closes_connection_when_freezing_fails(source, monkeypatch):
    def fail(cls, payload):
        raise ValueError('freeze_failure')

    monkeypatch.setattr(FrozenMonthlyInputs, 'freeze', classmethod(fail))
    with pytest.raises(ValueError, match='freeze_failure'):
        source.run(capture_budget=budget())
    assert source.opened[-1].closed


@pytest.mark.parametrize('sizes,limits,reason', [
    ((262145, 1, 13), {}, 'capture_benchmark_payload_limit_exceeded'),
    ((1, 5242881, 13), {}, 'capture_benchmark_payload_limit_exceeded'),
    ((1, 1, 14), {}, 'capture_benchmark_value_limit_exceeded'),
    ((300, 300, 13), {'max_bytes': 500}, 'capture_byte_limit_exceeded'),
    ((1, 1, 13), {'max_rows': 12}, 'capture_row_limit_exceeded'),
])
def test_benchmark_sizes_and_count_refused_before_header_or_values_are_read(source, monkeypatch, sizes, limits, reason):
    def forbidden(*args):
        raise AssertionError('oversized benchmark was materialized')

    monkeypatch.setattr('factorlab.benchmark_vintages.read_selection', forbidden)
    cx = Connection(source.payload)
    cx.benchmark_sizes = sizes
    state = capture._Budget(budget(**limits))
    with cx.cursor() as cur:
        state.bind(cur)
        with pytest.raises(PublicationError, match=reason):
            capture._bounded_selection(cur, '2020-09', SELECTION, VINTAGE, state)
    assert len(cx.cursors) == 1  # The ordinary benchmark payload reader was not opened.


def test_benchmark_budget_proxy_refreshes_timeout_before_each_operation(source, monkeypatch):
    clock = [0.]
    monkeypatch.setattr(capture.time, 'monotonic', lambda: clock[0])

    class Reader:
        def execute(self, query, params=()):
            clock[0] += .1

        def fetchone(self):
            clock[0] += .1
            return ('header',)

        def fetchall(self):
            clock[0] += .1
            return [('value',)]

    cx = Connection(source.payload)
    cx.statement_ms = 0
    state = capture._Budget(budget(max_seconds=1))
    with cx.cursor() as cur:
        state.bind(cur)
        reader = capture._BoundedControlCursor(Reader(), cur, state)
        reader.execute('header')
        assert reader.fetchone() == ('header',)
        reader.execute('values')
        assert reader.fetchall() == [('value',)]
    assert len(cx.timeout_values) == 5
    assert cx.timeout_values[0] == 1000
    assert cx.timeout_values[-1] <= 701


@pytest.mark.parametrize('change_', [
    {'max_scope': True}, {'max_scope': 100001}, {'max_rows': 0},
    {'max_rows': 5000001}, {'max_bytes': 256 * 1024 * 1024 + 1},
    {'max_seconds': float('nan')}, {'max_seconds': float('inf')},
    {'max_seconds': True}, {'max_seconds': 0}, {'max_seconds': 301},
    {'max_seconds': 10 ** 10000},
])
def test_budget_validation_occurs_at_construction(change_):
    with pytest.raises(PublicationError, match='invalid_capture_budget'):
        budget(**change_)


def test_invalid_capture_options_and_unqualified_evidence_open_no_connection(source):
    with pytest.raises(PublicationError, match='invalid_capture_budget'):
        source.run(capture_budget={})
    with pytest.raises(PublicationError, match='invalid_capture_cutoff_mode'):
        source.run(cutoff_mode='automatic')
    with pytest.raises(PublicationError, match='invalid_capture_report'):
        source.run(capture_report={'stale_success': True})
    source.evidence['manifest'] = '{}'
    with pytest.raises(ValueError):
        source.run(capture_budget=budget())
    assert not source.opened
