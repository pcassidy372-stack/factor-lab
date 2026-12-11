"""Engine checks for the optional snapshot bounds; disposable target only."""
import pytest

psycopg2 = pytest.importorskip('psycopg2')

from factorlab.monthly_snapshot import CaptureBudget, _Budget, _rows, capture_month
from factorlab.publication_contract import PublicationError
from test_publication_postgres import database, query
from test_monthly_producer_postgres import seed, legacy_state
from sue_use_samples import CUTOFF

pytestmark = pytest.mark.postgres


def options(database):
    return dict(selection_event=database.selection_event, vintage_id=database.vintage_id,
                sue_evidence=database.sue_evidence, research_cutoff=CUTOFF)


def budget(**kw):
    return CaptureBudget(**dict({'max_scope': 100, 'max_rows': 50000,
        'max_bytes': 32 * 1024 * 1024, 'max_seconds': 60}, **kw))


def test_real_named_cursors_capture_all_inputs_without_changes(database):
    seed(database)
    before = legacy_state(database)
    ordinary = capture_month(database, '2020-09', **options(database)).unpack()
    bounded = capture_month(database, '2020-09', **options(database),
        capture_budget=budget(), cutoff_mode='observed').unpack()
    assert bounded['observed_at'] == bounded['research_cutoff']
    assert ordinary['research_cutoff'] == CUTOFF
    for field in ('observed_at', 'database_snapshot', 'research_cutoff'):
        ordinary.pop(field)
        bounded.pop(field)
    assert bounded == ordinary
    assert len(bounded['prices']) == 6300 and len(bounded['security_ids']) == 100
    assert legacy_state(database) == before
    assert query(database, 'SELECT count(*) FROM fl_dataset_generations') == [(0,)]


def test_real_scope_limit_refuses_instead_of_publishing_a_subset(database):
    seed(database)
    before = legacy_state(database)
    with pytest.raises(PublicationError, match='capture_scope_limit_exceeded'):
        capture_month(database, '2020-09', **options(database),
            capture_budget=CaptureBudget(99, 50000, 32 * 1024 * 1024, 60))
    assert legacy_state(database) == before
    assert query(database, 'SELECT count(*) FROM fl_dataset_generations') == [(0,)]


def test_remaining_deadline_cancels_postgres_while_fetch_is_executing(database):
    cx = database()
    try:
        cx.set_session(readonly=True, autocommit=False, isolation_level='REPEATABLE READ')
        state = _Budget(CaptureBudget(1, 10, 4096, .05))
        with cx.cursor() as cur:
            state.bind(cur)
            with pytest.raises(psycopg2.errors.QueryCanceled):
                _rows(cur, 'SELECT pg_sleep(1) AS waited', budget=state)
    finally:
        cx.close()
