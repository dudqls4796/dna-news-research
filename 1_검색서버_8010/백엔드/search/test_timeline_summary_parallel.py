from collections import OrderedDict
from threading import Event
from time import monotonic

import pytest

from search import engine, llm_openai


def monthly_result(count):
    months = {}
    for i in range(1, count + 1):
        year, month = divmod((i - 1) // 3, 12)
        day = f'{2025 + year}-{month + 1:02}-{(i - 1) % 3 + 1:02}'
        article = {'id': i, 'title': f'신제품 {i}호 공개', 'published_date': day}
        months.setdefault(day[:7], []).append({
            'group_id': i, 'date_from': day, 'date_to': day, 'publishers': ['동아일보'], 'representative': article,
        })
    return {'params': {'q': '', 'keywords': ['신제품']}, 'events': [], 'timeline_month_candidates': months}


def test_parallel_summaries_keep_order_and_previous_citations(monkeypatch):
    last_ready = Event()
    deadlines = {}

    def chat(system, data, schema, deadline):
        ids = list(map(int, data['events']))
        first = ids[0]
        deadlines[first] = deadline
        assert system == engine.prompts.TIMELINE_EVENT_SUMMARY
        assert ids == list(range(first, min(first + engine.TIMELINE_EVENT_SUMMARY_BATCH, 46)))
        spec = schema['properties']['events']
        assert spec['minItems'] == spec['maxItems'] == len(ids)
        if first == 1:
            assert 'previous_event' not in data and last_ready.wait(5)
        else:
            assert list(data['previous_event']) == [str(first - 1)]
        rows = [{'article_id': i, 'sentences': [{'text': f'신제품 {i}호를 공개했다.',
                 'article_ids': [i, i - 1] if i > 1 else [i]}]} for i in reversed(ids)]
        if ids[-1] == 45:
            last_ready.set()
        return {'events': rows}, 10

    monkeypatch.setattr(engine, '_timeline_cache', OrderedDict())
    monkeypatch.setattr(engine, 'chat_json', chat)
    timeline = engine.generate_timeline(monthly_result(45))
    starts = list(range(1, 46, engine.TIMELINE_EVENT_SUMMARY_BATCH))
    assert sorted(deadlines) == starts and timeline['llm_calls'] == len(starts)
    assert len(set(deadlines.values())) == 1 and deadlines[1] is not None
    assert timeline['summary_status'] == '통과'
    assert [item['group_id'] for item in timeline['items']] == list(range(1, 46))
    for i, item in enumerate(timeline['items'], 1):
        assert item['summary'] == f'신제품 {i}호를 공개했다.'
        assert [a['id'] for a in item['summary_sentences'][0]['articles']] == ([i, i - 1] if i > 1 else [i])


def test_failed_batch_keeps_all_titles_without_caching(monkeypatch):
    def chat(_system, data, _schema, _deadline):
        if '13' in data['events']:
            raise engine.LLMUnavailable('모의 연결 실패')
        return {'events': [{'article_id': int(key), 'sentences': [{'text': '제품을 공개했다.', 'article_ids': [int(key)]}]}
                           for key in data['events']]}, 10

    monkeypatch.setattr(engine, '_timeline_cache', OrderedDict())
    monkeypatch.setattr(engine, 'chat_json', chat)
    timeline = engine.generate_timeline(monthly_result(25))
    assert timeline['ai_error'] == '모의 연결 실패' and timeline['summary_status'] == '생략'
    assert [item['title'] for item in timeline['items']] == [f'신제품 {i}호 공개' for i in range(1, 26)]
    assert all(item['summary'] is None and 'summary_sentences' not in item for item in timeline['items'])
    assert not engine._timeline_cache


def test_openai_slot_limit_and_acquire_timeout():
    slots = llm_openai._lock
    acquired = 0
    try:
        for _ in range(10):
            assert slots.acquire(blocking=False)
            acquired += 1
        assert slots.locked()
        with pytest.raises(TimeoutError):
            llm_openai.chat_message([], schema={}, deadline=monotonic() + 0.05)
    finally:
        for _ in range(acquired):
            slots.release()
    assert not slots.locked()
