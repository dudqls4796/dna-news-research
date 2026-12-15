"""검색 최적화 시 빈도 판정과 사건별 한도를 확인한다."""

from collections import OrderedDict
from datetime import date
from threading import Event
from unittest.mock import Mock, call

import pytest

from search import engine
from search.engine import keyword_frequencies  # 공통 오프라인 대역 대신 실제 캐시를 검사한다.


@pytest.fixture
def counts(monkeypatch):
    monkeypatch.setattr(engine, '_rule_counts', OrderedDict())
    read = Mock(side_effect=lambda words, limit, _: {
        word: min(limit, count) for word, count in {'수출': 80, '방산': 12}.items() if word in words
    })
    monkeypatch.setattr(engine, '_read_frequencies', read)
    return read


def test_frequency_cache_batches_misses_and_preserves_caps(counts):
    assert keyword_frequencies(['수출', '방산', '없음', '수출'], limit=20) == {'수출': 20, '방산': 12}
    assert keyword_frequencies(['없음', '수출'], limit=5, timeout_ms=400) == {'수출': 5}
    assert engine.keyword_cooccurrence(('방산',), limit=30) == 12
    assert keyword_frequencies(['방산', '수출', '없음', '추가'], limit=100) == {'방산': 12, '수출': 80}
    assert counts.call_args_list == [call(['수출', '방산', '없음'], 20, 10000), call(['수출', '추가'], 100, 10000)]


def test_frequency_cache_expiry_capacity_and_db_scope(monkeypatch, counts):
    clock = Mock(return_value=10)
    monkeypatch.setattr(engine, 'monotonic', clock)
    monkeypatch.setattr(engine, '_RULE_CAPACITY', 2)
    keyword_frequencies(['수출', '방산'])
    clock.return_value += engine._RULE_TTL - 1
    keyword_frequencies(['수출'])
    assert counts.call_count == 1
    clock.return_value += 1
    keyword_frequencies(['수출'])
    assert counts.call_count == 2
    keyword_frequencies(['없음'])
    keyword_frequencies(['방산'])
    assert counts.call_count == 4 and len(engine._rule_counts) == 2
    monkeypatch.setenv('BIGKINDS_ENV_FILE', 'another-db')
    keyword_frequencies(['방산'])
    assert counts.call_count == 5


def test_overlap_cache_respects_range_and_does_not_cache_cancellation(monkeypatch, counts):
    read = Mock(side_effect=[engine.psycopg.errors.QueryCanceled(), 2, 1])
    monkeypatch.setattr(engine, '_keyword_count', read)
    with pytest.raises(engine.psycopg.errors.QueryCanceled):
        engine.keyword_cooccurrence(('수출', '방산'))
    assert engine.keyword_cooccurrence(('수출', '방산')) == 2
    assert engine.keyword_cooccurrence(('방산', '수출'), limit=1) == 1
    assert engine.keyword_cooccurrence_in_range(('수출', '방산'), '2026-01-01', None) == 1
    assert read.call_count == 3


def test_early_stop_counts_distinct_events_in_both_tiers():
    rows = [{'id': 1, 'group_id': 10}, {'id': 2, 'group_id': 10, 'partial_match': True},
            {'id': 3, 'group_id': None, 'partial_match': False},
            {'id': 4, 'group_id': 12, 'partial_match': True, 'person_context_match': False}]
    assert not engine._enough_ranked_events(rows, {1}, 1)
    rows.append({'id': 10, 'group_id': None, 'partial_match': True})
    assert engine._enough_ranked_events(rows, {1}, 1)
    assert not engine._enough_ranked_events(rows, {1}, 2)


@pytest.mark.parametrize('limit, calls', [(1, 0), (2, 1)])
def test_semantic_expansion_only_for_unfilled_lists(monkeypatch, mock_search_queries, limit, calls):
    conn, queries = mock_search_queries
    params = {**engine.validate_params({'q': '방산 수출', 'keywords': '방산'}),
              '_automatic_question': True, 'required_terms': ['방산', '수출'], 'limit': limit}
    rows = [dict(id=i, group_id=None, score=.91, published_date='2026-11-10', partial_match=True) for i in (1, 2)]
    details = [dict(id=i, title=f'방산 보도 {i}', publisher='동아일보', published_date='2026-11-10') for i in (1, 2)]
    queries.return_value.fetchall.side_effect = [rows, details]
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {1: True})
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [1, 2])
    monkeypatch.setattr(engine, 'event_articles', lambda *_: {})
    semantic = Mock(return_value=[])
    monkeypatch.setattr(engine, 'load_topic_candidates', semantic)
    result = engine._search_db(conn, params, '[1]', stats_mode='deferred')
    assert semantic.call_count == calls
    assert len(result['events']) == len(result['related_events']) == 1


def test_model_error_joins_prefetch_and_releases_slot(monkeypatch):
    started, finish = Event(), Event()

    def prefetch(source):
        started.set()
        assert finish.wait(3)
        raise OSError('선조회 실패')

    def failed_model(*args):
        assert started.wait(3)
        finish.set()
        raise engine.LLMUnavailable('모델 시간 초과')

    monkeypatch.setattr(engine, '_worker_slots', engine.BoundedSemaphore(1))
    monkeypatch.setattr(engine, '_ask_cache', OrderedDict())
    monkeypatch.setattr(engine, '_prefetch_question', prefetch)
    monkeypatch.setattr(engine, 'chat_json', failed_model)
    monkeypatch.setattr(engine, 'list_publishers', lambda: [])
    with pytest.raises(engine.LLMUnavailable, match='모델 시간 초과'):
        engine.convert_question('방산 수출', date(2026, 12, 15))
    with engine._background_lookup(lambda: 1) as pending:
        assert pending.result() == 1


def test_saturated_pool_uses_synchronous_path(monkeypatch):
    monkeypatch.setattr(engine, '_worker_slots', engine.BoundedSemaphore(0))
    work = Mock()
    with engine._background_lookup(work) as pending:
        assert pending is None
    work.assert_not_called()


def test_cancelled_parallel_keywords_keep_stage_marker(monkeypatch):
    from contextlib import nullcontext

    worker = Mock(transaction=nullcontext)
    monkeypatch.setattr(engine, 'search_db_connection', lambda **_: nullcontext(worker))
    monkeypatch.setattr(engine, 'keyword_candidate_ids', Mock(side_effect=engine.psycopg.errors.QueryCanceled()))
    assert engine._parallel_keywords('test', {}) == ([], ['keywords'])
    worker.execute.side_effect = engine.psycopg.OperationalError()
    assert engine._parallel_keywords('test', {}) is None


def test_prefetch_timeout_retries_during_postprocessing(monkeypatch, counts):
    counts.side_effect = [engine.psycopg.errors.QueryCanceled(), {'수출': 21, '방산': 31}]
    monkeypatch.setattr(engine, 'keyword_frequencies', keyword_frequencies)
    monkeypatch.setattr(engine, 'question_spelling_corrections', lambda _: {})
    assert engine._prefetch_question('방산 수출') == {}
    assert keyword_frequencies(['방산', '수출']) == {'방산': 31, '수출': 21}
    assert counts.call_count == 2
