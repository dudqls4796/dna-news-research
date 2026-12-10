"""뉴스 검색 JSON 및 빌드 결과의 HTTP 계약을 소켓 없이 검사한다."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import date
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from urllib.error import URLError
from urllib.parse import urlencode

import pytest

from search import llm_openai, app, engine, report


@pytest.mark.parametrize(('counts', 'expected'), [
    ([1, 11], {}),
    ([0, 0, 0], {}),
    ([0, 11, 0], {}),
    ([2, 4, 1], {'2026-02': 2}),
    ([1, 0, 0, 11, 0], {'2026-04': 11}),
    ([10, 10, 10, 10, 2, 2, 2, 2, 2], {'2026-04': 5, '2026-03': 5, '2026-02': 5}),
])
def test_timeline_article_spikes_use_visible_months_median_and_top_three(counts, expected):
    rows = [{'month': f'2026-{index:02d}', 'count': count} for index, count in enumerate(counts, 1)]
    assert list(app.timeline_spike_months(rows).items()) == list(expected.items())


def test_spike_articles_rank_by_article_then_publisher_count_and_use_only_metadata():
    events = []
    for ident, articles, publishers in [(1, 3, 3), (2, 4, 2), (3, 4, 2), (4, 5, 1), (5, 4, 3)]:
        day = f'2026-11-0{ident}'
        article = dict(id=ident, title=f'기사 {ident}', publisher='언론사', published_date=day,
                       url=f'https://example.com/{ident}')
        events.append(dict(representative=article, article_count=articles, publisher_count=publishers, date_to=day))
    articles = app.timeline_spike_articles(events)
    assert [article['id'] for article in articles] == [4, 5, 3]
    assert set(articles[0]) == {'id', 'title', 'publisher', 'published_date', 'url'}


def test_monthly_report_source_counts_each_scoped_report_in_its_publication_month():
    params = engine.validate_params({'keywords': '크리스마스 송년회', 'date_from': '2026-10-01',
                                     'date_to': '2026-11-30', 'publisher': '동아일보'})
    params['_duplicate_article_ids'] = [13]
    source, values = engine.monthly_report_source(params, [1, 4, 7])
    # 쓰기 없이 VALUES로 검증한다. PostgreSQL의 배열 입력과 날짜 형변환만 SQLite 문법으로 바꾼다.
    seed_sql = 'SELECT article_id FROM unnest(%s::bigint[]) AS seed(article_id)'
    duplicate_sql = 'SELECT unnest(%s::bigint[])'
    source = (source.replace(seed_sql, 'SELECT value AS article_id FROM json_each(?)')
              .replace(duplicate_sql, 'SELECT value FROM json_each(?)')
              .replace('::date', '').replace(' OFFSET 0', '').replace('%s', '?'))
    with sqlite3.connect(':memory:') as conn:
        rows = conn.execute(f"""
            WITH article_groups(article_id, group_id) AS (
                VALUES (1, 101), (2, 101), (3, 101), (4, 102), (5, 102), (6, 102),
                       (7, 103), (8, 103), (9, 103), (10, 103), (11, 103),
                       (12, 101), (13, 103), (14, 102), (15, 103), (16, 104)
            ), articles AS (
                SELECT article_id AS id, CASE article_id
                    WHEN 12 THEN '2026-10-31' WHEN 15 THEN '2026-12-01'
                    ELSE '2026-11-01' END AS published_date
                FROM article_groups
            ), article_sources AS (
                SELECT article_id, CASE article_id WHEN 14 THEN '다른 언론사' ELSE '동아일보' END AS publisher
                FROM article_groups
            ), matched AS ({source})
            SELECT substr(published_date, 1, 7), count(*)
            FROM matched JOIN articles ON id=article_id GROUP BY 1 ORDER BY 1
        """, (json.dumps(values[0]), *values[1:-1], json.dumps(values[-1]))).fetchall()
    assert len(values[0]) == 3
    assert rows == [('2026-10', 1), ('2026-11', 11)]


def test_frontend_dist_environment_variable(fixture_dir):
    pytest.importorskip('httpx')
    release = fixture_dir / 'release'
    release.mkdir()
    (release / 'index.html').write_text('release build', encoding='utf-8')
    script = "from fastapi.testclient import TestClient; from search.app import app; " \
             "response = TestClient(app).get('/'); assert response.status_code == 200; " \
             "assert response.text == 'release build'"
    env = {**os.environ, 'FRONTEND_DIST': str(release)}
    env.pop('SEARCH_PASSWORD', None)
    subprocess.run([sys.executable, '-X', 'utf8', '-c', script], env=env, check=True)


@pytest.fixture
def fixture_dir():
    with TemporaryDirectory(prefix='dice-search-test-', dir=Path(__file__).resolve().parent) as directory:
        yield Path(directory)


@pytest.fixture
def client(monkeypatch, fixture_dir):
    pytest.importorskip('httpx')
    from fastapi.testclient import TestClient

    monkeypatch.setattr(app, 'FRONTEND_DIST', fixture_dir / 'dist')
    monkeypatch.setattr(app, '_requests', {})
    monkeypatch.delenv('SEARCH_PASSWORD', raising=False)
    # TestClient의 lifespan을 시작하지 않아 모델을 로드하지 않는다.
    http = TestClient(app.app)
    try:
        yield http
    finally:
        http.close()


@pytest.fixture
def news_result():
    rep = {'id': 5, 'title': '삼성전자 주가 상승', 'publisher': '동아일보',
           'url': 'https://example.com/5', 'published_date': '2026-10-03'}
    report = {**rep, 'id': 6, 'publisher': '한국일보', 'url': 'https://example.com/6'}
    follow = {**rep, 'id': 7, 'title': '삼성전자 주가 후속 보도', 'published_date': '2026-10-04'}
    event = {
        'group_id': 1, 'grouped': True, 'score': 0.9, 'date_from': '2026-10-03', 'date_to': '2026-10-03',
        'latest_match': '2026-10-03', 'representative': rep, 'publishers': ['동아일보', '한국일보'],
        'articles': [rep, report], 'article_count': 2,
    }
    params = engine.validate_params({
        'keywords': '삼성전자', 'q': '삼성전자 주가', 'date_from': '2026-10-01', 'date_to': '2026-10-31',
    })
    return {'params': params, 'events': [event], 'other_articles': [follow],
            'stats': {'basis': '관점 일치 기사', 'aspects': ['주가'],
                      'monthly': [{'month': '2026-10', 'count': 2,
                                   'top_keywords': [{'keyword': '코스피', 'mention_sum': 3, 'lift': 1.5}]}]}}


def test_search_ask_and_optional_followups(client, monkeypatch, news_result):
    def search(params, *, include_followups=False):
        assert params['ask'] == '지난달 삼성전자 주가'
        result = {**news_result, 'conversion': {'q': '삼성전자 주가', 'keywords': ['삼성전자']}}
        if include_followups:
            result['events'] = [{**news_result['events'][0], 'followups': news_result['other_articles']}]
        return result

    monkeypatch.setattr(app, 'search', search)
    query = {'ask': '지난달 삼성전자 주가'}
    legacy = client.get('/api/search', params=query)
    assert legacy.status_code == 200
    assert 'followups' not in legacy.json()['events'][0]
    response = client.get('/api/search', params={**query, 'followups': 1})
    assert response.status_code == 200
    data = response.json()
    assert data['conversion']['keywords'] == data['params']['keywords'] == ['삼성전자']
    assert data['events'][0]['representative']['url'] == 'https://example.com/5'
    assert data['events'][0]['score'] == 0.9
    assert data['events'][0]['articles'][1]['publisher'] == '한국일보'
    assert data['events'][0]['followups'] == data['other_articles']
    assert data['stats']['monthly'][0]['top_keywords'][0]['keyword'] == '코스피'
    assert data['stats']['aspects'] == ['주가']


@pytest.fixture
def report_request(monkeypatch, news_result):
    criteria = {'ask': '삼성전자 주가', 'kw': '삼성전자', 'q': '삼성전자 주가', 'resolved': '1',
                'date_from': '2026-10-01', 'date_to': '2026-10-31', 'publisher': '동아일보'}
    event = news_result['events'][0]
    first, latest = event['articles']
    first.update(match_reason={'title': ['삼성전자'], 'keywords': []}, content='전송하면 안 되는 본문')
    latest.update(published_date='2026-10-05')
    event.update(tier='core', date_to='2026-10-05', article_count=3)
    result = {**news_result, 'params': {**news_result['params'], 'publisher': criteria['publisher']},
              'related_events': [], 'timeline_month_candidates': {'2026-10': [event]}}
    search = Mock(return_value=result)
    monkeypatch.setattr(app, 'search', search)
    monkeypatch.setattr(engine, 'timeline_centers', lambda *_: {})
    monkeypatch.setattr(engine, 'timeline_keywords', lambda *_: {})
    monkeypatch.setattr(engine, 'timeline_representative_vectors', lambda _: {})
    monkeypatch.setattr(engine, 'query_embedding', lambda _: [1.0])
    monkeypatch.setattr(engine, 'judge_timeline_relevance', Mock(side_effect=AssertionError('타임라인 AI 판정 호출')))
    monkeypatch.setattr(engine, 'summarize_timeline', Mock(side_effect=AssertionError('타임라인 AI 요약 호출')))
    monkeypatch.setattr(app, 'timeline_articles', lambda *_, report_only: ({(True, 1): [latest, first, latest]}, {}))
    return {'criteria': criteria, 'outline': ['개요', '월별 보도 추이', '주요 사건 타임라인', '쟁점']}, search


@pytest.mark.parametrize('missing', ['OPENAI_API_KEY', 'OPENAI_MODEL'])
def test_report_builds_data_without_openai(client, monkeypatch, report_request, missing):
    body, search = report_request
    monkeypatch.setenv(missing, '')
    generate = Mock()
    monkeypatch.setattr(llm_openai, 'chat_json', generate)
    response = client.post('/api/report', json=body)
    assert response.status_code == 200
    search.assert_called_once_with({'keywords': '삼성전자', 'q': '삼성전자 주가', 'date_from': '2026-10-01',
                                    'date_to': '2026-10-31', 'publisher': '동아일보'}, timeline=True, cover_months=True)
    data = response.json()
    assert data['generation_status'] == 'configuration_required'
    overview, monthly, timeline, issues = data['sections']
    assert monthly['representative_basis'] == '대표 기사: 제목에 필수 키워드가 있는 사건 중 그달 보도 언론사 수가 가장 많은 사건'
    month, = monthly['months']
    representative = month['representative']
    assert (month['month'], month['count']) == ('2026-10', 2)
    assert (representative['article_count'], representative['publisher_count']) == (2, 2)
    assert representative['article']['url'] == 'https://example.com/5'
    criteria, peak, article = overview['sentences']
    assert '삼성전자 · 삼성전자 주가 · 동아일보' in criteria['text']
    assert '2026-10-01 ~ 2026-10-31에 해당하는 기사는 총 2건' in criteria['text']
    assert '2026년 10월의 기사는 2건' in peak['text']
    assert article == {'text': '그달 대표 기사는 「삼성전자 주가 상승」입니다.', 'citations': [1]}
    assert timeline['sentences'] == [{
        'text': '2026년 후반에는 「삼성전자 주가 상승」 관련 보도가 2개 언론사에서 2건 나왔습니다.', 'citations': [1],
    }]
    assert 'spike_months' not in timeline
    assert not issues['sentences']
    assert data['footnotes'] == [{'number': 1, **representative['article']}]
    assert '사실 판정' in data['coverage_note']
    generate.assert_not_called()


def test_report_spikes_share_timeline_counts_and_reuse_month_description(client, monkeypatch, report_request):
    body, search = report_request
    result = search.return_value
    rows = [{'month': month, 'count': count} for month, count in [
        ('2026-08', 1), ('2026-09', 1), ('2026-10', 8), ('2026-11', 1), ('2026-12', 6),
    ]]
    result['stats'] = {**result['stats'], 'monthly': rows}
    body['criteria'] = {'kw': '삼성전자', 'q': '삼성전자 주가', 'publisher': '동아일보'}
    result['params'].update(date_from=None, date_to=None)
    event, = result['timeline_month_candidates']['2026-10']
    december = {**event, 'date_to': '2026-12-01', 'publisher_count': 1,
                'representative': {**event['representative'], 'id': 20, 'title': '삼성전자 새 보도',
                                   'published_date': '2026-12-01'}}
    result['timeline_overview_candidates'] = {'2026-12': [december]}
    monkeypatch.setattr(engine, '_timeline_cache', engine.OrderedDict())
    review = Mock(return_value=({'2026-10': [2]}, 0))
    summarize = Mock(return_value=({event['representative']['id']: [
        {'text': '삼성전자 주가 상승 보도가 이어졌습니다.', 'articles': []},
    ]}, 0))
    monkeypatch.setattr(engine, 'review_timeline_months', review)
    monkeypatch.setattr(engine, 'summarize_timeline', summarize)
    get_articles = app.timeline_articles
    monkeypatch.setattr(app, 'timeline_articles', lambda *args, **_: get_articles(*args, report_only=True))
    generate = Mock(return_value=({}, 0))
    monkeypatch.setattr(llm_openai, 'chat_json', generate)

    cold_report = client.post('/api/report', json=body)
    assert cold_report.status_code == 200
    october, _ = cold_report.json()['sections'][2]['spike_months']
    assert october['article']['title'] == event['representative']['title'] and 'text' not in october
    review.assert_not_called()
    summarize.assert_not_called()

    timeline_response = client.get('/api/timeline', params=body['criteria'])
    assert timeline_response.status_code == 200
    response = client.post('/api/report', json=body)
    assert response.status_code == 200
    spikes = response.json()['sections'][2]['spike_months']

    def counts(values):
        return [(row['month'], row['article_count'], row['ratio']) for row in values]

    assert counts(spikes) == counts(timeline_response.json()['spike_months']) == [('2026-10', 8, 8), ('2026-12', 6, 6)]
    october, december = spikes
    assert october['text'] == timeline_response.json()['spike_months'][0]['text'] == '삼성전자 주가 상승 보도가 이어졌습니다.'
    assert 'article' not in october
    assert december['article']['title'] == '삼성전자 새 보도'
    assert all('articles' not in row for row in spikes)
    review.assert_called_once()
    summarize.assert_called_once()
    assert generate.call_count == 2


def test_report_selects_by_publication_month_and_breaks_ties_deterministically(monkeypatch):
    def event(group_id, day, publishers):
        articles = [{'id': group_id * 100 + i, 'title': str(group_id), 'publisher': publisher,
                     'published_date': day, 'url': f'https://example.com/{group_id}/{i}'}
                    for i, publisher in enumerate(publishers)]
        return {'group_id': group_id, 'representative': articles[0], 'articles': articles, 'followups': []}

    cross_month = event(9, '2025-12-21', ['동아일보', 'A', 'B', 'C', 'D'])
    february = event(91, '2026-02-02', ['A', '동아일보', 'B'])['articles']
    february[1]['published_date'] = '2026-02-03'
    cross_month['articles'] += february + [february[1]]
    cross_month['followups'] = event(92, '2026-03-02', ['A', 'B'])['articles']
    tied_with_duplicates = event(4, '2026-01-02', ['A', 'B', 'C', 'A'])
    tied_with_duplicates['articles'] *= 2
    items = [cross_month, event(8, None, ['A', 'B', 'C']),
             event(7, '2026-01-01', ['A', 'B', 'A', 'A', 'B']), event(6, '2026-01-02', ['A', 'B', 'C']),
             event(5, '2026-01-03', ['A', 'B', 'C', 'A']), tied_with_duplicates,
             event(3, '2026-01-02', ['A', 'B', 'C', 'A']), event(10, '2026-02-01', ['X', 'Y'])]
    generate = Mock()
    monkeypatch.setattr(report.llm_openai, 'chat_json', generate)
    monkeypatch.setenv('OPENAI_API_KEY', '')
    stats = {'monthly': [{'month': month, 'count': count} for month, count in (
        ('2026-03', 0), ('2026-02', 5), ('2026-01', 10), ('2025-12', 5),
    )]}
    result = report.build_report(['월별 보도 추이', '주요 사건 타임라인'], {'stats': stats}, items, lambda a: a['url'])
    monthly, timeline = result['sections']
    assert [row['month'] for row in monthly['months']] == ['2025-12', '2026-01', '2026-02', '2026-03']
    december, january, february, march = [row['representative'] for row in monthly['months']]
    assert december['article']['article_id'] == 900
    assert january['article']['article_id'] == 300
    assert february['article']['article_id'] == 9101
    assert (february['article_count'], february['publisher_count']) == (3, 3)
    assert march is None
    assert [sentence['text'].split(' 「')[0] for sentence in timeline['sentences']] == [
        '2025년 후반에는', '2026년 초반에는', '2026년 초반에는',
    ]
    assert [sentence['citations'] for sentence in timeline['sentences']] == [[1], [2], [3]]
    assert [item['article_id'] for item in result['footnotes']] == [900, 300, 9101]
    generate.assert_not_called()


def test_report_requires_all_keywords_in_a_title_and_uses_relevance_for_ties(monkeypatch):
    def event(group_id, month, title, score, publisher='A'):
        article = {'id': group_id, 'title': title, 'publisher': publisher,
                   'published_date': f'2026-{month}-01', 'url': f'https://example.com/{group_id}'}
        return {'group_id': group_id, 'representative': article, 'articles': [article], 'score': score}

    unrelated = event(1, '01', '인사 소식', .99)
    weak = event(2, '01', '누리호 발사 준비', .3, '동아일보')
    strong = event(3, '01', '누리호 발사 성공', .8)
    strong['articles'].append({**strong['articles'][0], 'id': 30, 'title': '다른 제목', 'publisher': 'A'})
    weak['articles'].append({**weak['articles'][0], 'id': 20, 'title': '다른 제목', 'publisher': '동아일보'})
    missing = event(4, '02', '누리호만 언급', .9)
    generate = Mock(return_value=({'section_1': [], 'section_2': []}, 0))
    monkeypatch.setattr(llm_openai, 'chat_json', generate)
    stats = {'monthly': [{'month': '2026-01', 'count': 5}, {'month': '2026-02', 'count': 1}]}
    result = report.build_report(['월별 보도 추이', '개요', '주요 사건 타임라인'],
                                 {'stats': stats, 'params': {'keywords': ['누리호', '발사']}},
                                 [unrelated, weak, strong, missing], lambda a: a['url'])
    monthly, _, timeline = result['sections']
    assert monthly['months'][0]['representative']['article']['article_id'] == 3
    assert monthly['months'][1]['representative'] is None
    assert [sentence['citations'] for sentence in timeline['sentences']] == [[1], [2]]
    assert [row['month'] for row in generate.call_args.args[1]['events']] == ['2026-01']
    assert 4 not in [a['article_id'] for e in generate.call_args.args[1]['events'] for a in e['articles']]
    topic_only = report.monthly_representatives([missing], lambda a: a['url'], [])
    assert topic_only['2026-02'][0]['article']['article_id'] == 4
    mixed = event(5, '03', '관련 없는 소식', .5, '동아일보')
    mixed['articles'].append({**mixed['articles'][0], 'id': 50, 'title': '누리호가 발사 성공', 'publisher': 'A'})
    selected = report.monthly_representatives([mixed], lambda a: a['url'], ['누리호', '발사'])
    assert selected['2026-03'][0]['article']['article_id'] == 50
    mixed['articles'][1]['title'] = '누리호 소식'
    mixed['articles'].append({**mixed['articles'][0], 'id': 51, 'title': '발사 소식'})
    assert report.monthly_representatives([mixed], lambda a: a['url'], ['누리호', '발사']) == {}


@pytest.mark.parametrize('title', ['‘누리호’ 발사', '누리호 발사”', '"누리호"', "'누리호'", '누리호 발사'])
def test_report_fallback_title_quotes_preserve_title(title):
    article = {'article_id': 1, 'title': title, 'url': 'https://example.com/1', 'published_date': '2026-01-01'}
    indicators = {'article': article, 'publisher_count': 1, 'article_count': 1}
    timeline = report.timeline_fallback({'2026-01': (indicators, [])})[0]['text']
    overview = report.overview_fallback({}, [{'month': '2026-01', 'count': 1,
                                              'representative': indicators}])[-1]['text']
    expected = f'「{title}」'
    assert f'에는 {expected} 관련' in timeline
    assert f'기사는 {expected}입니다' in overview


def test_report_ignores_blank_search_criteria(client, report_request):
    body, search = report_request
    body['criteria'] = {'kw': '삼성전자', 'q': '삼성전자 주가', 'mode': '', 'ask': '',
                        'date_from': '', 'date_to': '', 'publisher': ''}
    body['outline'] = ['월별 보도 추이']
    response = client.post('/api/report', json=body)
    assert response.status_code == 200
    search.assert_called_once_with({'keywords': '삼성전자', 'q': '삼성전자 주가'}, timeline=True, cover_months=True)


def test_stats_monthly_issues_match_report_representatives_without_openai(client, monkeypatch, report_request):
    body, search = report_request
    body['outline'] = ['월별 보도 추이']
    stats = search.return_value['stats']
    stats['monthly'] += [{'month': '2026-11', 'count': 1, 'top_keywords': []},
                         {'month': '2026-12', 'count': 0, 'top_keywords': []}]
    chat = Mock(side_effect=AssertionError('월별 주요 이슈에 OpenAI를 호출하지 않는다'))
    monkeypatch.setattr(llm_openai, 'chat_json', chat)
    monkeypatch.setattr(engine, 'chat_json', chat)

    response = client.get('/api/stats', params={**body['criteria'], 'monthly_issues': 1})
    report_response = client.post('/api/report', json=body)
    assert response.status_code == report_response.status_code == 200
    data = response.json()
    months = data['stats']['monthly']
    report_months = report_response.json()['sections'][0]['months']
    assert [{key: row[key] for key in ('month', 'count', 'representative')} for row in months] == report_months
    assert [row['representative'] for row in months[1:]] == [None, None]
    representative = months[0]['representative']
    assert (representative['publisher_count'], representative['article_count']) == (2, 2)
    assert representative['article']['url'] == 'https://example.com/5'
    assert months[0]['top_keywords'] == stats['monthly'][0]['top_keywords']
    assert 'representative' not in stats['monthly'][0]
    assert 'events' not in data and 'content' not in representative['article']
    assert data['timings']['monthly_issues_ms'] >= 0
    assert search.call_count == 2
    assert search.call_args_list[0] == search.call_args_list[1]
    chat.assert_not_called()


def test_stats_monthly_issues_require_resolved_question_without_calling_search(client, monkeypatch):
    search = Mock()
    monkeypatch.setattr(app, 'search', search)
    response = client.get('/api/stats', params={'ask': '삼성전자 주가', 'monthly_issues': 1})
    assert response.status_code == 400
    search.assert_not_called()


def test_report_sends_one_structured_request_and_keeps_only_selected_grounded_sentences(client, monkeypatch, report_request):
    body, _ = report_request
    body['outline'] = ['개요', '기사 간 차이', '후속 취재 아이디어', '주요 사건 타임라인']
    generate = Mock(return_value=({
        'section_0': [{'text': '주가 상승을 보도했다.', 'article_ids': [5, 9999, 5]},
                      {'text': '자료에 없는 문장', 'article_ids': [9999]}],
        'section_1': [{'text': '한국일보도 상승 소식을 보도했다.', 'article_ids': [6]}],
        'section_2': [{'text': '어떤 자료를 근거로 상승 원인을 설명했는가?', 'article_ids': [5]}],
        'section_3': [{'text': '2026년 후반에는 동아일보가 주가 상승을 보도했다.', 'article_ids': [5]},
                      {'text': '이후에는 한국일보도 주가 상승을 보도했다.', 'article_ids': [6]},
                      {'text': '이후에는 두 언론사에서 상승 소식이 확인됐다.', 'article_ids': [5, 6]}],
        'section_4': [{'text': '제외된 항목', 'article_ids': [5]}],
    }, 1.2))
    monkeypatch.setattr(llm_openai, 'chat_json', generate)
    response = client.post('/api/report', json=body)
    assert response.status_code == 200
    data = response.json()
    assert data['generation_status'] == 'complete'
    assert [section['title'] for section in data['sections']] == body['outline']
    overview, custom, followups, timeline = data['sections']
    sentence, = overview['sentences']
    assert sentence['text'] == '주가 상승을 보도했다.'
    assert sentence['citations'] == [1]
    assert custom['sentences'][0]['citations'] == [2]
    assert followups['sentences'][0]['citations'] == [1]
    assert timeline['sentences'] == [
        {'text': '2026년 후반에는 동아일보가 주가 상승을 보도했다.', 'citations': [1]},
        {'text': '이후에는 한국일보도 주가 상승을 보도했다.', 'citations': [2]},
        {'text': '이후에는 두 언론사에서 상승 소식이 확인됐다.', 'citations': [1, 2]},
    ]
    assert [(source['number'], source['url']) for source in data['footnotes']] == [
        (1, 'https://example.com/5'), (2, 'https://example.com/6'),
    ]
    generate.assert_called_once()
    _, payload, schema = generate.call_args.args
    assert set(schema['properties']) == {'section_0', 'section_1', 'section_2', 'section_3'}
    assert schema['properties']['section_0']['items']['required'] == ['text', 'article_ids']
    assert schema['properties']['section_3']['items']['required'] == ['text', 'article_ids']
    assert payload['monthly_counts'] == [{'month': '2026-10', 'count': 2}]
    event, = payload['events']
    assert set(event) == {'month', 'representative_article_id', 'publisher_count', 'article_count', 'articles'}
    assert event['representative_article_id'] == 5
    articles = event['articles']
    assert {a['article_id'] for a in articles} == {5, 6}
    assert all(set(a) == {'article_id', 'title', 'publisher', 'published_date', 'keywords'} for a in articles)
    assert next(a for a in articles if a['article_id'] == 5)['keywords'] == ['삼성전자']


def test_report_timeline_keeps_grounded_flow_and_rejects_dates_and_invalid_citations(monkeypatch):
    months = ['2025-12', *(f'2026-{number:02d}' for number in range(1, 10))]
    stats = {'monthly': [{'month': month, 'count': 2} for month in reversed(months)]}
    items = []
    for number, month in enumerate(months, start=1):
        article = {'id': number, 'title': f'{number}단계 준비', 'publisher': '동아일보',
                   'published_date': f'{month}-01', 'url': f'https://example.com/{number}'}
        additional = {**article, 'id': number + 10, 'publisher': '한국일보', 'url': f'https://example.com/{number + 10}'}
        items.append({'group_id': number, 'representative': article, 'articles': [article, additional]})

    def row(text, ids):
        return {'text': text, 'article_ids': ids}

    generate = Mock(return_value=({'section_0': [
        row('2025년 후반에는 동아일보가 준비 소식을 보도했다.', [1]),
        row('이후에는 해가 바뀌었지만 연도 표현이 없다.', [2]),
        row('2025년 후반에는 다른 해 기사를 인용했다.', [2]),
        row('초반에는 연도 표현 없이 준비 소식을 전했다.', [2]),
        row('2026년 초반에는 11월께 준비가 이어졌다.', [2]),
        row('2026년 초반에는 2026-11에 준비가 이어졌다.', [3]),
        row('2026년 초반에는 4월 보도를 언급했다.', [4]),
        row('2026년 초반에는 과거를 언급했다. 다음 문장의 시기가 없다.', [4]),
        row('2026년 초반에는 입력에 없는 기사도 인용했다.', [4, 9999]),
        row('2026년 초반에는 여러 단계의 준비 소식이 이어졌다.', [1, 5, 1]),
        row('이후에는 시기가 바뀌었지만 같은 시기로 표시했다.', [6]),
        row('2026년 초반에는 다른 시기의 기사를 인용했다.', [6]),
        row('2026년 중반에는 후속 준비가 시작됐다.', [6]),
        row('이후에는 한국일보가 후속 준비를 전했다.', [19]),
        row('2026년 후반에는 새 소식이 전해졌다.', [10]),
    ]}, 0))
    monkeypatch.setattr(llm_openai, 'chat_json', generate)
    data = report.build_report(['주요 사건 타임라인'], {'stats': stats}, items, lambda a: a['url'])
    section, = data['sections']
    assert data['generation_status'] == 'complete'
    assert section['sentences'] == [
        {'text': '2025년 후반에는 동아일보가 준비 소식을 보도했다.', 'citations': [1]},
        {'text': '2026년 초반에는 여러 단계의 준비 소식이 이어졌다.', 'citations': [1, 2]},
        {'text': '2026년 중반에는 후속 준비가 시작됐다.', 'citations': [3]},
        {'text': '이후에는 한국일보가 후속 준비를 전했다.', 'citations': [4]},
        {'text': '2026년 후반에는 새 소식이 전해졌다.', 'citations': [5]},
    ]
    assert [source['article_id'] for source in data['footnotes']] == [1, 5, 6, 19, 10]
    generate.assert_called_once()

    generate.return_value = ({'section_0': [row('최근 준비 보도', [19]), row('초반 준비 보도', [1])]}, 0)
    items[0]['representative']['title'] = '2026년 1월 준비 상황'
    fallback = report.build_report(['주요 사건 타임라인'], {'stats': stats}, items, lambda a: a['url'])
    sentences = fallback['sections'][0]['sentences']
    assert len(sentences) == 5
    for sentence in sentences:
        opening = report.TIMELINE_OPENING.match(sentence['text'])
        assert opening and not report.TIMELINE_DATE.search(sentence['text'][opening.end():])
    assert sentences[0]['text'].startswith('2025년 후반에는 관련 보도가')
    assert sentences[-1]['text'].startswith('2026년 후반에는')
    assert [a['article_id'] for a in fallback['footnotes']] == [1, 3, 5, 7, 10]
    assert generate.call_count == 2

def test_report_preserves_data_when_openai_fails_and_skips_call_for_data_only(client, monkeypatch, report_request):
    body, _ = report_request
    generate = Mock(side_effect=llm_openai.LLMUnavailable('모의 연결 오류'))
    monkeypatch.setattr(llm_openai, 'chat_json', generate)
    failed = client.post('/api/report', json=body).json()
    generate.assert_called_once()
    assert failed['generation_status'] == 'failed'
    overview, monthly, timeline, issues = failed['sections']
    assert overview['sentences']
    assert timeline['sentences'] == [{
        'text': '2026년 후반에는 「삼성전자 주가 상승」 관련 보도가 2개 언론사에서 2건 나왔습니다.', 'citations': [1],
    }]
    assert issues['sentences'] == []
    body['outline'] = ['월별 보도 추이']
    data_only = client.post('/api/report', json=body).json()
    assert data_only['generation_status'] == 'not_requested'
    assert data_only['sections'] == [monthly]
    assert data_only['footnotes'] == []
    generate.assert_called_once()


def test_report_uses_search_authentication(client, monkeypatch, report_request):
    body, search = report_request
    monkeypatch.setenv('REQUIRE_LOGIN', '1')
    monkeypatch.setattr(app, 'session_ok', lambda _: False)
    assert client.post('/api/report', json=body).status_code == 401
    monkeypatch.setattr(app, 'session_ok', lambda _: True)
    monkeypatch.setenv('SEARCH_PASSWORD', 'fixture-password')
    response = client.post('/api/report', json=body)
    assert response.status_code == 401 and 'www-authenticate' in response.headers
    search.assert_not_called()


def test_stats_endpoint_and_fast_search_options(client, monkeypatch, news_result):
    def search(params, *, include_followups=False, stats_mode='full'):
        assert params == {'keywords': '삼성전자', 'q': '삼성전자 주가'}
        assert include_followups
        if stats_mode == 'only':
            return {'stats': news_result['stats'], 'timings': {}, 'cache_hit': False}
        return {key: value for key, value in news_result.items() if key != 'stats' or stats_mode == 'full'}

    monkeypatch.setattr(app, 'search', search)
    query = {'kw': '삼성전자', 'q': '삼성전자 주가', 'followups': 1}
    legacy = client.get('/api/search', params=query).json()
    first = client.get('/api/search', params={**query, 'stats': 0}).json()
    stats = client.get('/api/stats', params=query).json()
    assert 'stats' not in first
    assert {**first, 'stats': stats['stats']} == legacy
    assert 'events' not in stats


def test_search_cache_uses_normalized_input_and_snapshot_and_reuses_stats_plan(client, monkeypatch, news_result):
    connection = Mock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchone.return_value = {'transaction_read_only': 'on'}
    monkeypatch.setattr(engine.psycopg, 'connect', lambda **_: nullcontext(connection))
    monkeypatch.setattr(engine, 'connection_options', lambda _: {})
    monkeypatch.setattr(engine, 'query_embedding', lambda _: 'vector')
    monkeypatch.setattr(engine, 'infer_person_context', lambda _: None)
    monkeypatch.setattr(engine, '_search_result_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, 'with_article_duplicates', lambda _, params, **__: params)
    snapshot = Mock(return_value=(('duplicates',), ('results',)))
    monkeypatch.setattr(engine, 'article_data_snapshot', snapshot)
    clock = Mock(return_value=10)
    monkeypatch.setattr(engine, 'monotonic', clock)
    expected_plan = (news_result['params'], {5: True}, {'삼성전자': ('삼성전자', False)}, {})
    collect = Mock(return_value=news_result['stats'])
    monkeypatch.setattr(engine, 'collect_core_stats', collect)
    search_db = Mock(side_effect=lambda *_args, **_kwargs: {
        'events': news_result['events'], 'timings': {}, '_stats_plan': expected_plan,
    })
    monkeypatch.setattr(engine, 'search_snapshot_results', search_db)
    query = {'kw': '삼성전자', 'q': ' 삼성전자 주가 '}
    first = client.get('/api/search', params={**query, 'stats': 0}).json()
    again = client.get('/api/search', params={**query, 'q': '삼성전자 주가', 'stats': 0}).json()
    assert not first['cache_hit'] and again['cache_hit'] and search_db.call_count == 1
    assert 'stats' not in first and '_stats_plan' not in first
    assert first['events'] == again['events']
    collect.assert_not_called()

    stats = client.get('/api/stats', params=query).json()
    assert stats['stats'] == news_result['stats']
    assert client.get('/api/stats', params=query).json()['cache_hit']
    collect.assert_called_once_with(connection, *expected_plan[:3])
    assert search_db.call_count == 1

    snapshot.return_value = (('duplicates',), ('keyword-update',))
    assert not client.get('/api/search', params={**query, 'stats': 0}).json()['cache_hit']
    monkeypatch.setattr(engine, 'QUERY_REVISION', 'test-revision')
    assert not client.get('/api/search', params={**query, 'stats': 0}).json()['cache_hit']
    clock.return_value += engine.SEARCH_RESULT_CACHE_SECONDS
    assert not client.get('/api/search', params={**query, 'stats': 0}).json()['cache_hit']
    assert search_db.call_count == 4


def test_timeline_and_report_share_monthly_search_until_article_snapshot_changes(client, monkeypatch, news_result):
    connection = Mock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchone.return_value = {'transaction_read_only': 'on'}
    monkeypatch.setattr(engine.psycopg, 'connect', lambda **_: nullcontext(connection))
    monkeypatch.setattr(engine, 'connection_options', lambda _: {})
    monkeypatch.setattr(engine, '_search_result_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, 'with_article_duplicates', lambda _, params, **__: params)
    snapshot = Mock(return_value=(('duplicates',), ('initial',)))
    monkeypatch.setattr(engine, 'article_data_snapshot', snapshot)
    search = Mock(side_effect=lambda *_args, **_kwargs: {
        'events': [], 'related_events': [], 'stats': news_result['stats'], 'timings': {},
        'timeline_month_candidates': {},
    })
    monkeypatch.setattr(engine, 'search_snapshot_results', search)
    criteria = {'kw': '삼성전자', 'date_from': '2026-10-01', 'date_to': '2026-10-31'}
    body = {'criteria': criteria, 'outline': ['월별 보도 추이']}
    assert client.get('/api/timeline', params=criteria).status_code == 200
    first = client.post('/api/report', json=body)
    assert first.status_code == 200
    assert first.json()['sections'][0]['months'] == [{'month': '2026-10', 'count': 2, 'representative': None}]
    search.assert_called_once()
    snapshot.return_value = (('duplicates',), ('updated',))
    news_result['stats']['monthly'][0]['count'] = 3
    updated = client.post('/api/report', json=body)
    assert updated.json()['sections'][0]['months'][0]['count'] == 3
    assert search.call_count == 2


def test_login_search_shares_warmup_cache_under_uncommitted_article_write(client, monkeypatch, news_result):
    monkeypatch.setenv('REQUIRE_LOGIN', '1')
    monkeypatch.setattr(app, 'accounts_has_session', lambda request: request.cookies.get('session') == 'valid')
    monkeypatch.setattr(engine, '_article_version_server', None)
    monkeypatch.setattr(engine, '_article_pending_writers', {})
    monkeypatch.setattr(engine, '_article_commit_versions', [0] * 6)
    monkeypatch.setattr(engine, '_duplicate_snapshot', None)
    monkeypatch.setattr(engine, '_search_result_cache', engine.OrderedDict())
    versions = {'enabled': True, 'server': ['db'], 'last_article': 1858189, 'last_embedding': 1858189,
                'versions': [[index, index, 10, 0, 0] for index in range(6)],
                'pending_writers': [[5866767, table] for table in (0, 1, 2, 4)]}
    connections = []

    def connect(**_):
        conn = Mock()
        conn.transaction.side_effect = nullcontext
        connections.append(conn)

        def execute(sql, *_bindings):
            cursor = Mock()
            if sql.startswith('SHOW'):
                cursor.fetchone.return_value = {'transaction_read_only': 'on'}
            elif 'pg_stat_get_tuples_inserted' in sql:
                # 같은 쓰기 트랜잭션이 네 테이블을 잠근 8020 로그를 재현한다.
                unsafe = [False] * 6 if 'pg_visible_in_snapshot' in sql else [True, True, True, False, True, False]
                cursor.fetchone.return_value = {**versions, 'unsafe': unsafe}
            return cursor

        conn.execute.side_effect = execute
        return nullcontext(conn)

    monkeypatch.setattr(engine.psycopg, 'connect', connect)
    monkeypatch.setattr(engine, 'connection_options', lambda _: {})
    monkeypatch.setattr(engine, 'query_embedding', lambda _: 'vector')
    monkeypatch.setattr(engine, 'infer_person_context', lambda _: None)
    duplicates = Mock(return_value=[17])
    monkeypatch.setattr(engine, 'article_duplicate_ids', duplicates)
    search = Mock(return_value={'events': news_result['events'], 'stats': news_result['stats'], 'timings': {}})
    monkeypatch.setattr(engine, 'search_snapshot_results', search)
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(engine.warm_duplicate_snapshot).result(timeout=5)

    assert client.get('/api/search', params={'q': '관세'}).status_code == 401
    client.cookies.set('session', 'valid')
    first = client.get('/api/search', params={'q': '관세'})
    again = client.get('/api/search', params={'q': '관세'})
    assert first.status_code == again.status_code == 200
    assert not first.json()['cache_hit'] and again.json()['cache_hit']
    assert first.json()['events'] == again.json()['events']
    assert first.json()['stats'] == again.json()['stats']
    assert len(connections) == 3
    duplicates.assert_called_once_with(connections[0])
    search.assert_called_once()
    assert search.call_args.args[1]['_duplicate_article_ids'] == [17]


@pytest.mark.parametrize('failure', [URLError('연결 실패'), TimeoutError('시간 초과')])
def test_question_model_failure_is_reported_and_not_cached(client, monkeypatch, failure):
    monkeypatch.setattr(engine, '_ask_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: '')
    monkeypatch.setattr(engine, 'question_publisher_pattern', lambda: engine.re.compile(r'(?!)'))
    request = Mock(side_effect=failure)
    monkeypatch.setattr(llm_openai, 'urlopen', request)
    monkeypatch.setattr(engine.psycopg, 'connect', Mock(side_effect=AssertionError('DB 접근 금지')))

    for path in ('/api/search', '/api/timeline'):
        response = client.get(path, params={'ask': '대표 갈등'})
        assert response.status_code == 503
        assert '질문을 해석하지 못했습니다' in response.json()['error']
    # 연결 실패는 요청마다 한 번 다시 묻는다.
    tries = 2 if isinstance(failure, URLError) else 1
    assert request.call_count == 2 * tries
    assert not engine._ask_cache
    with pytest.raises(engine.QuestionConversionError):
        engine.search({'ask': '대표 갈등'})
    assert request.call_count == 3 * tries


def test_empty_question_still_returns_empty_search(client):
    response = client.get('/api/search', params={'ask': ' '})
    assert response.status_code == 200
    assert response.json()['params']['mode'] == 'empty'


@pytest.mark.parametrize('field', ['q', 'ask'])
@pytest.mark.parametrize('query', ['!!@@##', '가나다라마바사아자차카타파하', 'ㄱㄴㄷ', '어떻게 알려줘?', '요즘', '다음 달'])
def test_meaningless_search_returns_no_events_without_database_or_model(client, monkeypatch, field, query):
    connect = Mock(side_effect=AssertionError('DB 접근 금지'))
    convert = Mock(side_effect=AssertionError('질문 변환 호출 금지'))
    embed = Mock(side_effect=AssertionError('임베딩 호출 금지'))
    monkeypatch.setattr(engine.psycopg, 'connect', connect)
    monkeypatch.setattr(engine, 'convert_question', convert)
    monkeypatch.setattr(engine, 'query_embedding', embed)

    response = client.get('/api/search', params={field: query, 'stats': 0})
    assert response.status_code == 200
    data = response.json()
    assert data['params']['mode'] == 'empty'
    assert data['events'] == data['related_events'] == []
    connect.assert_not_called()
    convert.assert_not_called()
    embed.assert_not_called()


@pytest.mark.parametrize('query', ['AI', 'Samsung', '삼성 전자', '폭염', '젠슨 황', '김도영 MVP'])
def test_short_topic_still_has_searchable_core_terms(query):
    params = engine.validate_params({'q': query})
    assert params['q'] == query and params['mode'] in ('topic', 'combined')
    assert engine.core_terms(params)


def test_search_q_uses_clean_stock_topic_and_date_bounds_for_core_events(client, monkeypatch, news_result):
    monkeypatch.setattr(engine, 'search_date', lambda: date(2026, 11, 30))
    connection = Mock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchone.return_value = {'transaction_read_only': 'on'}
    monkeypatch.setattr(engine.psycopg, 'connect', lambda **_: nullcontext(connection))
    monkeypatch.setattr(engine, 'connection_options', lambda _: {})
    monkeypatch.setattr(engine, 'article_data_snapshot', lambda _: (None, None))
    monkeypatch.setattr(engine, 'with_article_duplicates', lambda _, params, **__: params)
    embed = Mock(return_value='vector')
    monkeypatch.setattr(engine, 'query_embedding', embed)

    def snapshot(_, params, vector, **options):
        assert params == news_result['params']
        terms = engine.core_terms(params)
        assert set(terms) == {'삼성전자', '주가'}
        sql, bindings = engine.core_article_query(params, vector, terms)
        assert 'published_date >= %s::date' in sql and 'published_date <= %s::date' in sql
        assert params['date_from'] in bindings and params['date_to'] in bindings
        return {**news_result, 'related_events': [], 'timings': {}}

    monkeypatch.setattr(engine, 'search_snapshot_results', snapshot)
    response = client.get('/api/search', params={'q': '지난달 삼성전자 주가는 어떻게 움직였어?'})
    assert response.status_code == 200
    assert response.json()['events'] == news_result['events']
    embed.assert_called_once_with('삼성전자 주가')


@pytest.fixture
def readonly_search_connection(monkeypatch):
    connection = Mock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchone.return_value = {'transaction_read_only': 'on'}
    monkeypatch.setattr(engine.psycopg, 'connect', lambda **_: nullcontext(connection))
    monkeypatch.setattr(engine, 'connection_options', lambda _: {})
    monkeypatch.setattr(engine, 'article_data_snapshot', lambda _: (None, None))
    monkeypatch.setattr(engine, 'with_article_duplicates', lambda _, params, **__: params)
    monkeypatch.setattr(engine, 'query_embedding', lambda _: 'vector')
    return connection


@pytest.mark.parametrize(('filters', 'period', 'sort'), [
    ({}, (None, None), 'latest'),
    ({'date_from': '2025-01-01'}, ('2025-01-01', None), 'latest'),
    ({'date_from': '2025-01-01', 'date_to': '2025-12-31'}, ('2025-01-01', '2025-12-31'), 'latest'),
    ({'sort': 'similarity'}, (None, None), 'similarity'),
])
def test_trend_ask_uses_core_terms_and_respects_detail_filters(
        monkeypatch, readonly_search_connection, filters, period, sort):
    monkeypatch.setattr(engine, 'list_publishers', lambda: [])
    monkeypatch.setattr(engine, '_ask_cache', engine.OrderedDict())
    raw = {'q': '트렌드', 'keywords': ['트렌드'], 'required_terms': ['트렌드'], 'supporting_terms': [],
           'date_from': '2026-01-01', 'date_to': '2026-12-03'}
    chat = Mock(return_value=(raw, 1))
    monkeypatch.setattr(engine, 'chat_json', chat)
    postprocess = engine.postprocess_question
    monkeypatch.setattr(engine, 'postprocess_question', lambda raw: postprocess(raw, lambda words: dict.fromkeys(words, 1)))

    def snapshot(conn, params, vector, **options):
        assert conn is readonly_search_connection
        assert (params['date_from'], params['date_to']) == period
        assert options['sort'] == sort
        terms = engine.core_terms(params)
        assert list(terms) == ['일본', '여행']
        sql, values = engine.core_article_query(params, vector, terms)
        assert ('published_date >= %s::date' in sql) == bool(period[0])
        assert ('published_date <= %s::date' in sql) == bool(period[1])
        assert all(value in values for value in period if value)
        return {**engine.empty_search_result('정상 처리'), 'events': [
            {'latest_match': '2025-06-01'}, {'latest_match': '2025-12-01'},
        ]}

    monkeypatch.setattr(engine, 'search_snapshot_results', snapshot)
    result, status = app.handle_query(urlencode({'ask': '올해 일본여행 트렌드는 뭐야?', **filters}), as_json=True)
    assert status == 200 and result['term_partition']['required_terms'] == ['일본', '여행']
    assert result['events'][0]['latest_match'] == ('2025-12-01' if sort == 'latest' else '2025-06-01')
    chat.assert_called_once()


def test_resolved_search_removes_stale_company_person_name(client, monkeypatch, readonly_search_connection):
    def snapshot(conn, params, vector, **options):
        assert options['stats_mode'] == 'deferred'
        terms = engine.core_terms(params)
        assert params['person_names'] == []
        assert all(not title_required for _, title_required in terms.values())
        return engine.empty_search_result('정상 처리')

    monkeypatch.setattr(engine, 'search_snapshot_results', snapshot)
    partition = {'required_terms': ['테슬라', '주가'], 'supporting_terms': ['하락'],
                 'person_names': ['테슬라'], 'term_source': 'model'}
    response = client.get('/api/search', params={
        'ask': '테슬라 주가가 왜 떨어졌어?', 'q': '테슬라 주가 하락 원인', 'kw': '테슬라',
        'resolved': 1, 'term_partition': json.dumps(partition), 'followups': 1, 'stats': 0,
    })
    assert response.status_code == 200
    assert response.json()['term_partition'] == {**partition, 'person_names': []}


@pytest.mark.parametrize('core_ids', [{1}, {1, 2}])
def test_deferred_keyword_search_reads_monthly_counts_only_to_limit_a_tier(monkeypatch, core_ids, mock_search_queries):
    params = engine.validate_params({'keywords': ['반도체'], 'limit': 1})
    articles = [{'id': ident, 'title': f'반도체 기사 {ident}', 'publisher': '동아일보',
                 'published_date': f'2026-10-0{ident}'} for ident in (1, 2)]
    candidates = [{**article, 'group_id': None, 'score': None, 'partial_match': True} for article in articles]
    conn, queries = mock_search_queries
    queries.side_effect = [Mock(**{'fetchall.return_value': rows}) for rows in (candidates, articles)]
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: dict.fromkeys(core_ids, True))
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [1, 2])
    monkeypatch.setattr(engine, 'event_articles', lambda *_: {})
    monthly = Mock(return_value=[])
    collect = Mock()
    monkeypatch.setattr(engine, 'monthly_counts_for_selection', monthly)
    monkeypatch.setattr(engine, 'collect_core_stats', collect)

    result = engine._search_db(conn, params, None, stats_mode='deferred')

    assert 'stats' not in result and result['timings']['stats_ms'] == 0
    assert len(result['events']) == 1 and len(result['related_events']) == 2 - len(core_ids)
    collect.assert_not_called()
    if len(core_ids) > params['limit']:
        monthly.assert_called_once_with(conn, params, dict.fromkeys(core_ids, True))
    else:
        monthly.assert_not_called()


def test_wide_single_keyword_preserves_event_selection_and_full_monthly_counts(monkeypatch, mock_search_queries):
    conn, queries = mock_search_queries
    params = {**engine.validate_params({'keywords': 'AI', 'limit': 2}), '_explicit_keywords': True,
              '_duplicate_article_ids': [99]}
    article_ids = list(range(1, 13))
    core = {article_id: bool(article_id % 2) for article_id in article_ids[:-2]}
    monthly = Mock(return_value=[{'month': '2026-10', 'count': 100}, {'month': '2026-11', 'count': 5}])
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: core)
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: article_ids)
    monkeypatch.setattr(engine, 'monthly_counts_for_selection', monthly)
    monkeypatch.setattr(engine, 'event_articles', lambda *_: {})
    reports, ranked = {}, []
    for article_id in article_ids:
        day = date(2026, 10 + article_id % 2, article_id)
        title = f'AI 관련 기사 {article_id}'
        reports[article_id] = dict(id=article_id, published_date=day, title=title,
                                   url=f'https://example.test/{article_id}', publisher='동아일보')
        ranked.append(dict(id=article_id, published_date=day, candidate_title=title,
                           group_id=10 if article_id in (1, 3) else None, score=None,
                           publisher=None if article_id in (1, 3) else '동아일보',
                           short_title=article_id < 10, routine_title=False, partial_match=article_id != 12))
    group = dict(group_id=10, representative_id=3, article_count=5, date_from=date(2026, 11, 1),
                 date_to=date(2026, 11, 4), publishers=['동아일보', '한겨레'], summary=None)

    def select(sql, values):
        assert sql.count('%s') == len(values)
        if 'AS candidate_title' in sql:
            if 'c.is_core' not in sql:
                return Mock(fetchall=lambda: [dict(row) for row in ranked])
            assert values[-2:] == (article_ids, [ident in core for ident in article_ids])
            assert 'short_title' not in sql and 'routine_title' not in sql and 'allowed_source' not in sql
            rows = [{key: value for key, value in row.items() if key not in ('short_title', 'routine_title')}
                    for row in ranked]
            for row in rows:
                if row['id'] in core:
                    row['partial_match'] = None
            return Mock(fetchall=lambda: rows)
        if 'AS article_count' in sql:
            assert values == ([10], [99])
            if 'GROUP BY g.group_id' in sql:
                assert 's.publisher IN' in sql and 'CROSS JOIN LATERAL' not in sql
            return Mock(fetchall=lambda: [dict(group)])
        assert 'AS evidence_keywords' in sql
        details = [dict(reports[ident]) for ident in values[-1]]
        if 'AS short_title' in sql:
            assert values[-1] == [1, 3, 10, 11]
            for detail in details:
                row = ranked[detail['id'] - 1]
                detail.update({key: row[key] for key in ('short_title', 'routine_title', 'partial_match')})
        return Mock(fetchall=lambda: details)

    queries.side_effect = select
    regular = engine._search_db(conn, params, None, stats_mode='deferred')
    monkeypatch.setattr(engine, 'VECTOR_CANDIDATES', 1)
    queries.reset_mock()
    wide = engine._search_db(conn, params, None, stats_mode='deferred')

    assert any('c.is_core' in call.args[0] for call in queries.call_args_list)
    assert any('GROUP BY g.group_id' in call.args[0] for call in queries.call_args_list)
    assert {key: value for key, value in regular.items() if key != 'timings'} == {
        key: value for key, value in wide.items() if key != 'timings'}
    assert wide['candidate_count'] == len(article_ids) and wide['candidate_limit'] is None
    assert monthly.call_count == 2 and monthly.call_args.args == (conn, params, core)


@pytest.mark.parametrize('keyword', ['AI', '경제'])
def test_wide_keyword_query_binds_title_and_arrays_in_sql_order(keyword):
    params = engine.validate_params({'keywords': keyword})
    sql, values = engine.candidate_query(params, None, [10, 20], core={10: False}, wide_keyword=True)
    assert sql.count('%s') == len(values) == 4
    assert re.findall(r'%s(?:::(\w+\[\]))?', sql) == ['', 'text[]', 'bigint[]', 'boolean[]']
    title_pattern, keyword_forms, article_ids, core_flags = values
    assert isinstance(title_pattern, str)
    assert keyword_forms and all(isinstance(word, str) for word in keyword_forms)
    assert article_ids == [10, 20] and all(type(value) is int for value in article_ids)
    assert core_flags == [True, False] and all(type(value) is bool for value in core_flags)


@pytest.mark.parametrize(('query', 'raw_terms', 'required', 'supporting', 'period'), [
    ('요즘 반도체 업황이 어때?', ['요즘', '업황이'], '반도체', ['업황'], (None, None)),
    ('다음 달 누리호', ['다음 달', '다음', '달'], '누리호', [], (None, None)),
    ('다음 주 누리호', ['다음 주', '다음', '주'], '누리호', [], (None, None)),
    ('3년 전 누리호', ['3년 전', '3년', '전'], '누리호', [], ('2023-01-01', '2023-12-31')),
    ('3년 뒤 누리호', ['3년 뒤', '3년', '뒤'], '누리호', [], (None, None)),
    ('이맘때 누리호', ['이맘때', '이맘', '때'], '누리호', [], (None, None)),
])
def test_ask_search_grounds_periods_and_subjects(
        client, monkeypatch, readonly_search_connection, query, raw_terms, required, supporting, period):
    monkeypatch.setattr(engine, 'search_date', lambda: date(2026, 11, 30))
    monkeypatch.setattr(engine, 'question_publisher_pattern', lambda: engine.re.compile(r'(?!)'))
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: None)
    monkeypatch.setattr(engine, '_ask_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, 'question_spelling_corrections', lambda _: {})
    raw = {'keywords': raw_terms, 'q': query, 'required_terms': raw_terms, 'supporting_terms': [required],
           'date_from': '2025-10-01', 'date_to': '2025-10-31'}
    monkeypatch.setattr(engine, 'chat_json', lambda *_: (raw, 1))
    postprocess = engine.postprocess_question
    monkeypatch.setattr(engine, 'postprocess_question',
                        lambda terms: postprocess(terms, lambda words: dict.fromkeys(words, 10)))

    def snapshot(conn, params, vector, **options):
        assert conn is readonly_search_connection
        assert options['include_followups'] and options['stats_mode'] == 'deferred'
        assert list(engine.core_terms(params)) == [required]
        sql, values = engine.core_article_query(params, vector, engine.core_terms(params))
        assert ('published_date >= %s::date' in sql) == bool(period[0])
        if period[0]:
            assert all(day in values for day in period)
        return engine.empty_search_result('정상 처리')

    monkeypatch.setattr(engine, 'search_snapshot_results', snapshot)
    response = client.get('/api/search', params={'ask': query, 'followups': 1, 'stats': 0})
    assert response.status_code == 200
    data = response.json()
    params = data['params']
    assert (params['date_from'], params['date_to']) == period
    assert params['keywords'] == data['term_partition']['required_terms'] == [required]
    assert data['term_partition']['supporting_terms'] == supporting
    if required == '누리호':
        assert params['q'] == '누리호'
    else:
        assert '반도체' in params['q'] and '업황' in params['q'] and '요즘' not in params['q']


def test_subjectless_question_reports_input_error(client, monkeypatch):
    monkeypatch.setattr(engine, 'list_publishers', lambda: [])
    response = client.get('/api/search', params={'ask': '요즘 뭐가 이슈야?', 'stats': 0})
    assert response.status_code == 400
    assert '관심 주제를 적어' in response.json()['error']


@pytest.mark.parametrize('ask', ['다음주 일정', '다음 달 주요 스케줄이 뭐야?', '내일 행사',
                                 '2027년 1월 2일 계획', '2027년 일정'])
def test_subjectless_future_question_skips_model_and_database(client, monkeypatch, ask):
    monkeypatch.setattr(engine, 'search_date', lambda: date(2026, 12, 8))
    for name in ('list_publishers', 'question_tokens', 'chat_json', 'query_embedding', 'connection_options'):
        monkeypatch.setattr(engine, name, Mock(side_effect=AssertionError(name)))

    response = client.get('/api/search', params={'ask': ask, 'followups': 1, 'stats': 0})

    assert response.status_code == 400
    assert response.json() == {'error': engine.QUESTION_SUBJECT_MESSAGE}


@pytest.mark.parametrize('query_filters', [{}, {'date_from': '2026-12-01', 'date_to': '2026-12-08'}])
def test_future_schedule_with_coverage_or_manual_dates_uses_existing_search(
        client, monkeypatch, readonly_search_connection, query_filters):
    monkeypatch.setattr(engine, 'search_date', lambda: date(2026, 12, 8))
    monkeypatch.setattr(engine, 'list_publishers', lambda: [])
    monkeypatch.setattr(engine, '_ask_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, 'question_spelling_corrections', lambda _: {})
    monkeypatch.setattr(engine, 'chat_json', lambda *_: ({'q': '국회 일정', 'keywords': ['국회'],
                        'required_terms': ['국회'], 'supporting_terms': ['일정']}, 1))
    postprocess = engine.postprocess_question
    monkeypatch.setattr(engine, 'postprocess_question', lambda raw: postprocess(raw, lambda _: {'국회': 10}))
    snapshot = Mock(return_value=engine.empty_search_result('정상 처리'))
    monkeypatch.setattr(engine, 'search_snapshot_results', snapshot)
    notice = Mock(return_value={'data_coverage': {'date_from': date(2024, 1, 1), 'date_to': date(2026, 12, 14)}})
    monkeypatch.setattr(engine, 'article_coverage_notice', notice)

    response = client.get('/api/search', params={'ask': '다음주 국회 일정', 'followups': 1, 'stats': 0, **query_filters})

    assert response.status_code == 200
    assert response.json()['term_partition']['required_terms'] == ['국회', '일정']
    conn, params, vector = snapshot.call_args.args
    assert conn is readonly_search_connection and vector == 'vector'
    assert (params['date_from'], params['date_to']) == (query_filters.get('date_from'), query_filters.get('date_to'))
    assert notice.call_count == (0 if query_filters else 1)


def test_uncovered_next_week_schedule_skips_conversion_and_search(client, monkeypatch, readonly_search_connection):
    monkeypatch.setattr(engine, 'search_date', lambda: date(2026, 12, 8))
    for name in ('question_tokens', 'convert_question', 'query_embedding', 'with_article_duplicates',
                 'search_snapshot_results'):
        monkeypatch.setattr(engine, name, Mock(side_effect=AssertionError(name)))
    conn = readonly_search_connection
    conn.execute.return_value.fetchone.return_value = {'date_from': date(2024, 1, 1), 'date_to': date(2026, 12, 8)}

    response = client.get('/api/search', params={'ask': '다음주 국회 일정', 'followups': 1, 'stats': 0})

    assert response.status_code == 200
    data = response.json()
    assert data['events'] == data['related_events'] == []
    assert (data['params']['date_from'], data['params']['date_to']) == ('2026-12-14', '2026-12-20')
    assert data['data_absence'] == 'scope_empty'
    assert '2024-01-01~2026-12-08' in data['data_absence_message']
    assert conn.read_only is True and 'incomplete' not in data and 'stats' not in data


@pytest.mark.parametrize(('ask', 'period', 'category'), [
    ('지난달 가장 큰 뉴스', ('2026-11-01', '2026-11-30'), ''),
    ('이번 주 굵직한 경제 뉴스', ('2026-12-07', '2026-12-08'), '경제'),
    ('작년 이맘때 무슨 일', ('2025-12-01', '2025-12-31'), ''),
    ('재작년 이맘 때 어떤 일이 있었나요?', ('2024-12-01', '2024-12-31'), ''),
    ('오늘 주요 뉴스', ('2026-12-08', '2026-12-08'), ''),
])
def test_period_overview_uses_existing_digest_without_model(
        client, monkeypatch, readonly_search_connection, ask, period, category):
    monkeypatch.setattr(engine, 'search_date', lambda: date(2026, 12, 8))
    monkeypatch.setattr(engine, 'chat_json', Mock(side_effect=AssertionError('해석 모델 호출')))
    monkeypatch.setattr(engine, 'query_embedding', Mock(side_effect=AssertionError('임베딩 모델 호출')))

    def snapshot(conn, params, vector, **options):
        assert conn is readonly_search_connection
        assert vector is None and options['stats_mode'] == 'deferred'
        assert params['mode'] == 'digest'
        assert engine.news_digest_category(params['q']) == category
        return engine.empty_search_result('기간 내 주요 사건')

    monkeypatch.setattr(engine, 'search_snapshot_results', snapshot)
    response = client.get('/api/search', params={'ask': ask, 'followups': 1, 'stats': 0})
    assert response.status_code == 200
    data = response.json()
    params = data['params']
    assert (params['date_from'], params['date_to']) == period
    assert params['keywords'] == data['term_partition']['required_terms'] == []


@pytest.mark.parametrize('extra', [{}, {'q': '수출 동향'}, {'date_from': '2026-10-01'}])
def test_missing_explicit_keyword_returns_notice_without_related_search(
        client, monkeypatch, readonly_search_connection, extra):
    monkeypatch.setattr(engine, 'missing_article_coverage', lambda *_: None)
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {})
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [])
    monkeypatch.setattr(engine, 'related_article_ids', Mock(side_effect=AssertionError('연관 조회 호출')))
    monkeypatch.setattr(engine, 'query_embedding', lambda _: '[1]')

    response = client.get('/api/search', params={'kw': '미등록표기xyz', 'followups': 1, 'stats': 0, **extra})

    assert response.status_code == 200
    data = response.json()
    assert data['events'] == data['related_events'] == []
    assert '미등록표기xyz' in data['data_absence_message']
    assert 'incomplete' not in data and 'stats' not in data
    engine.related_article_ids.assert_not_called()


def test_multi_term_search_prefilters_related_title_regexes(
        client, monkeypatch, readonly_search_connection):
    connection = readonly_search_connection
    execute = connection.execute
    execute.return_value.fetchall.return_value = []
    query = '삼성전자랑 SK하이닉스 HBM 경쟁'
    monkeypatch.setattr(engine, 'find_core_articles', lambda *args: {})
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *args: [])
    monkeypatch.setattr(engine, 'missing_article_coverage', lambda *args: None)

    response = client.get('/api/search', params={'q': query, 'followups': 1, 'stats': 0})

    assert response.status_code == 200
    data = response.json()
    terms = engine.core_terms({**data['params'], **data.get('term_partition', {})})
    assert set(terms) == {'삼성전자', 'SK하이닉스', 'HBM', '경쟁'}
    [(sql, values)] = [call.args for call in execute.call_args_list if 'FROM possible p' in call.args[0]]
    assert sql.count('CASE WHEN ') == 4
    assert 'lower(a.title COLLATE "C") NOT LIKE %s' in sql and '%h%b%m%' in values
    assert any(isinstance(value, list) and '%하%이%닉%스%' in value for value in values)
    assert 'CROSS JOIN LATERAL' not in sql
    assert sql.count('%s') == len(values)


@pytest.mark.parametrize(('error_type', 'message'), [
    (engine.psycopg.errors.InsufficientPrivilege, '검색 실패: 로컬 모델 캐시·CUDA·DB 연결·읽기 권한을 확인하세요.'),
    (engine.psycopg.errors.QueryCanceled, '검색 시간이 초과되었습니다. 기간이나 검색어를 좁혀 다시 시도하세요.'),
])
def test_search_logs_original_exception_without_exposing_it(
        client, monkeypatch, caplog, readonly_search_connection, error_type, message):
    error = error_type('DB 원본 오류')
    monkeypatch.setattr(engine, 'article_data_snapshot', Mock(side_effect=error))

    response = client.get('/api/search', params={'kw': '대표 갈등'})

    assert response.status_code == 400
    assert response.json() == {'error': message}
    assert any(record.name == engine.__name__ and record.exc_info and record.exc_info[1] is error
               for record in caplog.records)


@pytest.mark.parametrize('slow_stage', ['core', 'related', 'semantic', 'ranking', 'coverage', 'details', 'followups'])
def test_ask_returns_available_events_after_a_subquery_timeout(client, monkeypatch, slow_stage):
    query_error = engine.psycopg.errors.QueryCanceled
    rollbacks = []
    article = {'id': 1, 'title': '이마트 매출 증가', 'published_date': '2026-11-30', 'publisher': '동아일보'}
    candidate = {**article, 'group_id': None, 'score': .98, 'partial_match': True}

    @contextmanager
    def transaction():
        try:
            yield
        except query_error:
            rollbacks.append(True)
            raise

    def execute(sql, _values=None):
        if sql == slow_stage or (slow_stage == 'details' and 'AS evidence_keywords' in sql):
            raise query_error()
        rows = []
        if sql == 'ranking':
            rows = [candidate.copy()]
        elif sql == 'lexical_ranking':
            rows = [{**candidate, 'score': None, 'category_mismatch': False}]
        elif 'WHERE a.id=ANY' in sql:
            rows = [article.copy()]
        return Mock(**{'fetchall.return_value': rows, 'fetchone.return_value': {'transaction_read_only': 'on'}})

    def candidates(params, *_args, **_kwargs):
        if params['mode'] == 'keyword':
            return 'lexical_ranking', ()
        stage = 'semantic' if params['mode'] == 'topic' else 'ranking'
        return stage, ()

    conn = Mock(execute=Mock(side_effect=execute))
    conn.transaction.side_effect = transaction
    monkeypatch.setattr(engine.psycopg, 'connect', lambda **_: nullcontext(conn))
    monkeypatch.setattr(engine, 'connection_options', lambda _: {})
    monkeypatch.setattr(engine, 'article_data_snapshot', lambda _: (None, None))
    monkeypatch.setattr(engine, 'with_article_duplicates', lambda _, params, **__: params)
    monkeypatch.setattr(engine, 'missing_article_coverage', Mock(side_effect=query_error if slow_stage == 'coverage' else None,
                                                               return_value=None))
    single_term = slow_stage in {'core', 'related'}
    monkeypatch.setattr(engine, 'convert_question', lambda _: {
        'keywords': ['이마트'], 'q': '이마트' if single_term else '이마트 실적',
        'required_terms': ['이마트'] if single_term else ['이마트', '실적'], 'supporting_terms': [],
        **({'keywords': [], 'target_category': '경제'} if slow_stage == 'ranking' else {}),
        **({'date_from': '2026-11-01'} if slow_stage == 'coverage' else {}),
    })
    monkeypatch.setattr(engine, 'query_embedding', lambda _: '[1]')
    monkeypatch.setattr(engine, 'find_core_articles', Mock(
        side_effect=query_error if slow_stage == 'core' else None,
        return_value={} if slow_stage in {'core', 'related'} else {1: True},
    ))
    monkeypatch.setattr(engine, 'related_article_ids', Mock(
        side_effect=query_error if slow_stage == 'related' else None, return_value=[1],
    ))
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [1])
    monkeypatch.setattr(engine, 'candidate_query', candidates)
    monkeypatch.setattr(engine, 'event_articles', lambda *_: {})
    monkeypatch.setattr(engine, 'event_followups', Mock(side_effect=query_error if slow_stage == 'followups' else None,
                                                      return_value={}))

    response = client.get('/api/search', params={'ask': '이마트 실적', 'followups': 1, 'stats': 0})
    assert response.status_code == 200
    data = response.json()
    assert data['incomplete'] == [slow_stage]
    assert 'stats' not in data and data['timings']['stats_ms'] == 0
    assert rollbacks == [True]
    events = data['related_events'] if slow_stage in {'core', 'related'} else data['events']
    assert [event['representative']['title'] for event in events] == [article['title']]
    if slow_stage == 'followups':
        assert data['followups_error']


@pytest.mark.parametrize('path', ['/api/timeline', '/api/report'])
@pytest.mark.parametrize('semantic_timeout', [False, True])
def test_yearly_search_returns_events_with_or_without_semantic_timeout(
        client, monkeypatch, readonly_search_connection, news_result, path, semantic_timeout):
    conn = readonly_search_connection
    article = news_result['events'][0]['representative']
    candidate = {**article, 'group_id': None, 'score': .96}
    timeout = 10_000
    savepoints = 0
    canceled = False
    rollbacks = []

    @contextmanager
    def transaction():
        nonlocal timeout, savepoints, canceled
        previous_timeout = timeout
        savepoints += 1
        try:
            yield
        except engine.psycopg.errors.QueryCanceled:
            assert savepoints == 2 and canceled
            rollbacks.append(timeout)
            timeout = previous_timeout
            canceled = False
            raise
        finally:
            savepoints -= 1

    def execute(sql, values=None):
        nonlocal timeout, canceled
        assert not canceled
        rows = []
        if "set_config('statement_timeout'" in sql:
            timeout = int(values[0])
        elif 'SET LOCAL statement_timeout' in sql:
            timeout = 10_000
        elif sql.startswith('SET LOCAL hnsw.ef_search'):
            assert sql == 'SET LOCAL hnsw.ef_search = 800' and savepoints == 2 and timeout == 3300
        elif 'FROM ann JOIN articles' in sql:
            assert values[:4] == ('[1]', 800, '2026-01-01', '2026-12-03')
            assert timeout == 3300
            if semantic_timeout:
                canceled = True
                raise engine.psycopg.errors.QueryCanceled('canceling statement due to statement timeout')
            rows = [candidate.copy(), *({**candidate, 'id': article['id'] + i, 'score': .1}
                                        for i in range(1, engine.VECTOR_CANDIDATES))]
        elif 'FROM eligible ORDER BY distance LIMIT' in sql:
            pytest.fail('충분한 ANN 후보가 있으면 정확 검색을 실행하지 않는다')
        elif 'ranked_candidate_count' in sql:
            rows = [candidate.copy()]
        elif 'WHERE a.id=ANY' in sql:
            rows = [article.copy()]
        return Mock(**{'fetchall.return_value': rows, 'fetchone.return_value': {'transaction_read_only': 'on'}})

    conn.execute.side_effect = execute
    conn.transaction.side_effect = transaction
    monkeypatch.setattr(engine, 'article_data_snapshot', lambda _: ('duplicates', 'articles'))
    monkeypatch.setattr(engine, '_search_result_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, '_timeline_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, 'query_embedding', lambda _: '[1]')
    monkeypatch.setattr(engine, 'convert_question', lambda _: {
        'q': '삼성전자 주가', 'keywords': ['삼성전자', '주가'], 'required_terms': ['삼성전자', '주가'],
        'supporting_terms': [], 'date_from': '2026-01-01', 'date_to': '2026-12-03',
    })
    monkeypatch.setattr(engine, 'missing_article_coverage', lambda *_: None)
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {article['id']: True})
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [article['id']])
    monkeypatch.setattr(engine, 'collect_core_stats', lambda *_args, **_kwargs: {
        'basis': 'core', 'monthly': [{'month': '2026-10', 'count': 1}],
        'monthly_event_candidates': [{
            'month': '2026-10', 'group_id': article['id'], 'grouped': False,
            'date_from': article['published_date'], 'date_to': article['published_date'],
            'article_count': 1, 'publishers': [article['publisher']], 'representative_id': article['id'],
            'article_ids': [article['id']],
        }],
    })
    monkeypatch.setattr(engine, 'timeline_centers', lambda *_: {})
    monkeypatch.setattr(engine, 'timeline_keywords', lambda *_: {})
    monkeypatch.setattr(engine, 'timeline_representative_vectors', lambda _: {(False, article['id']): [1]})
    monkeypatch.setattr(engine, 'review_timeline_months', lambda *_: ({'2026-10': [2]}, 0))
    monkeypatch.setattr(engine, 'summarize_timeline', lambda *_args, **_kwargs: ({}, 0))
    monkeypatch.setattr(app, 'timeline_articles', lambda *_args, **_kwargs: ({}, {}))
    query = {'ask': '올해 삼성전자 주가 어땠어?'}
    for _ in range(2 if semantic_timeout else 1):
        if path == '/api/timeline':
            response = client.get(path, params=query)
        else:
            response = client.post(path, json={'criteria': query, 'outline': ['월별 보도 추이']})
        assert response.status_code == 200
        data = response.json()
        if semantic_timeout:
            assert data['incomplete'] == ['semantic']
            assert '검색 시간 제한' in data['notice']
        else:
            assert 'incomplete' not in data
        if path == '/api/timeline':
            assert data['items'][0]['representative']['title'] == article['title']
        else:
            assert data['sections'][0]['months'][0]['representative']['article']['title'] == article['title']
    assert rollbacks == ([3300, 3300] if semantic_timeout else []) and timeout == 10_000
    if semantic_timeout:
        assert not engine._search_result_cache and not engine._timeline_cache


def test_followups_use_current_read_only_search_and_keep_results_on_timeout(monkeypatch, news_result):
    connection = Mock()
    connection.transaction.side_effect = nullcontext
    connection.execute.return_value.fetchone.return_value = {'transaction_read_only': 'on'}
    connection.execute.return_value.fetchall.return_value = []
    monkeypatch.setattr(engine.psycopg, 'connect', lambda **_: nullcontext(connection))
    monkeypatch.setattr(engine, 'connection_options', lambda _: {})
    monkeypatch.setattr(engine, 'query_embedding', lambda _: 'vector')
    monkeypatch.setattr(engine, 'infer_person_context', lambda _: None)
    monkeypatch.setattr(engine, 'missing_article_coverage', lambda *_: None)
    monkeypatch.setattr(engine, '_search_db', lambda *_args, **_kwargs: {
        'events': [dict(news_result['events'][0])], 'timings': {},
    })
    event = news_result['events'][0]
    params = {'keywords': '삼성전자', 'q': '삼성전자 주가'}
    followups = Mock(return_value={engine.followup_key(event): news_result['other_articles']})
    monkeypatch.setattr(engine, 'event_followups', followups)
    assert 'followups' not in engine.search(params)['events'][0]
    followups.assert_not_called()
    result = engine.search(params, include_followups=True)
    assert result['read_only'] and connection.read_only is True
    assert result['events'][0]['followups'] == news_result['other_articles']
    assert followups.call_args.args[0] is connection
    followups.side_effect = engine.psycopg.errors.QueryCanceled()
    result = engine.search(params, include_followups=True)
    assert result['events'][0]['representative'] == event['representative']
    assert 'followups_error' in result


def test_timeline_json_and_classic_fragment(client, monkeypatch, news_result):
    search = Mock(return_value=news_result)
    monkeypatch.setattr(app, 'search', search)
    event = {**news_result['events'][0], 'event_index': 0, 'event_count': 1, 'date_label': '2026-10-03',
             'source_label': '동아일보 외 1개 언론사'}
    checks = [{'attempt': 1, 'reasons': []}]
    generated = {'items': [event], 'lead': '기사 제목 변경과 코스피 상승을 보도했다.', 'model': 'mock-model',
                 'llm_ms': 200.5, 'llm_calls': 2, 'cached': False, 'summary_status': '통과', 'summary_checks': checks,
                 'months': [{'month': '2026-10', 'source': '규칙', 'text': '초 삼성전자 상승', 'checks': []}]}
    monkeypatch.setattr(app, 'generate_timeline', lambda _: generated)
    monkeypatch.setattr(app, 'timeline_articles', lambda *_: (
        {(True, 1): event['articles']}, {engine.followup_key(event): news_result['other_articles']},
    ))
    query = {'ask': '지난달 삼성전자 주가', 'kw': '삼성전자', 'q': '삼성전자 주가', 'resolved': 1}
    response = client.get('/api/timeline', params=query)
    assert response.status_code == 200
    params = search.call_args.args[0]
    assert params == {'keywords': '삼성전자', 'q': '삼성전자 주가'}
    assert search.call_args.kwargs == {'timeline': True, 'cover_months': True}
    data = response.json()
    assert data['header'] == '삼성전자 주가 · 2026-10 ~ 2026-10'
    assert data['months'] == [{**generated['months'][0], 'event_count': 1, 'article_count': 2}]
    assert data['items'][0]['date_label'] == '2026-10-03'
    assert data['items'][0]['source_label'] == '동아일보 외 1개 언론사'
    assert data['items'][0]['articles'] == event['articles']
    assert data['items'][0]['followups'] == news_result['other_articles']
    assert data['lead'] == generated['lead'] and data['summary_checks'] == checks
    assert data['llm_ms'] == 200.5 and data['llm_calls'] == 2
    del generated['months']
    fallback = client.get('/api/timeline', params=query).json()['months'][0]
    assert fallback['source'] == '제목' and '삼성전자' in fallback['text']
    html = client.get('/timeline', params={**query, 'fragment': 1})
    assert html.status_code == 200
    assert search.call_args.kwargs == {'timeline': True}
    assert '동일 보도 보기' in html.text and '후속 기사 보기' in html.text and '<!doctype' not in html.text


def test_search_errors_and_empty_timeline(client, monkeypatch, news_result):
    for path in ('/api/search', '/api/timeline'):
        response = client.get(path, params={'q': '가' * 201})
        assert response.status_code == 400
        assert response.json()['error']

    result = {**news_result, 'data_absence': 'scope_empty', 'events': []}
    monkeypatch.setattr(app, 'search', lambda *_args, **_kwargs: result)
    query = {'q': '삼성전자', 'publisher': '__others__'}
    assert client.get('/api/search', params=query).json()['data_absence'] == 'scope_empty'
    data = client.get('/api/timeline', params=query).json()
    assert data['months'] == data['items'] == []
    assert data['notice'] == app.DATA_ABSENCE_MESSAGES['scope_empty']
    del result['data_absence']
    result['ai_error'] = 'OpenAI에 연결하지 못했습니다.'
    response = client.get('/api/timeline', params=query)
    assert response.status_code == 503
    assert response.json() == {'error': result['ai_error']}


def test_publishers_and_existing_authentication(client, monkeypatch):
    rows = [{'publisher': '동아일보', 'article_count': 30}, {'publisher': '한국일보', 'article_count': 50},
            {'publisher': 'KBS', 'article_count': 40}]
    monkeypatch.setattr(app, 'list_publishers', lambda: rows)
    monkeypatch.setenv('SEARCH_PASSWORD', '시험용')
    guarded = ['/api/publishers', '/api/search', '/api/timeline', '/classic', '/timeline', '/']
    for path in guarded:
        response = client.get(path)
        assert response.status_code == 401
        assert response.headers['www-authenticate'].startswith('Basic ')
    token = base64.b64encode('user:시험용'.encode()).decode()
    response = client.get('/api/publishers', headers={'Authorization': f'Basic {token}'})
    assert response.status_code == 200
    assert response.json() == {'publishers': [
        {'value': '동아일보', 'label': '동아일보'}, {'value': '한국일보', 'label': '한국일보'},
    ]}
    monkeypatch.delenv('SEARCH_PASSWORD')
    assert client.get('/api/search').json()['events'] == []


def test_frontend_assets_and_classic_fallback(client, monkeypatch, fixture_dir):
    monkeypatch.setattr(app, 'configuration_error', lambda: None)
    monkeypatch.setattr(app, 'list_publishers', lambda: [])
    assert 'action="/"' in client.get('/').text
    assert 'action="/classic"' in client.get('/classic').text
    dist = app.FRONTEND_DIST
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('<div id="root"></div>', encoding='utf-8')
    (dist / 'assets' / 'index-a1.js').write_text('void 0', encoding='utf-8')
    (dist / 'dice-logo-horizontal.png').write_bytes(b'logo fixture')
    (fixture_dir / 'private.txt').write_text('private fixture', encoding='utf-8')
    monkeypatch.setenv('SEARCH_PASSWORD', '시험용')
    response = client.get('/', params={'ask': '삼성전자'})
    assert response.status_code == 200 and '<div id="root">' in response.text
    assert "script-src 'self'" in response.headers['content-security-policy']
    assert "img-src 'self'" in response.headers['content-security-policy']
    script = client.get('/assets/index-a1.js')
    assert script.text == 'void 0' and script.headers['content-type'].startswith('text/javascript')
    assert client.get('/dice-logo-horizontal.png').content == b'logo fixture'
    assert client.head('/assets/index-a1.js').content == b''
    assert client.get('/classic').status_code == 401
    assert client.get('/api/publishers').status_code == 401
    monkeypatch.delenv('SEARCH_PASSWORD')
    for path in ('/assets/missing.js', '/assets/%2e%2e/index.html', '/assets/%2e%2e/%2e%2e/private.txt',
                 '/assets/%2e%2e%5cindex.html', '/assets/index-a1.js%3Aother'):
        assert client.get(path).status_code == 404


def test_search_api_accepts_event_limit(monkeypatch):
    calls = []
    monkeypatch.setattr(app, 'search', lambda params, **_: calls.append(params) or {'events': [], 'params': params})
    app.handle_query('kw=a&limit=50', as_json=True)
    assert calls[-1]['limit'] == 50
    assert app.handle_query('kw=a&limit=x', as_json=True)[1] == 400
