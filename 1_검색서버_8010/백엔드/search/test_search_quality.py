from datetime import date
from html import escape, unescape
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock

import pytest

from search import app, engine


def test_core_query_seeds_three_required_terms_by_frequency_before_publisher_filter(mock_search_queries):
    conn, queries = mock_search_queries
    queries.return_value.fetchall.side_effect = [
        [{'word': '수요', 'n': 16385}, {'word': '전력', 'n': 16385}, {'word': '예비율', 'n': 73}],
        [{'id': 17, 'title_core': True}],
    ]
    params = {**engine.validate_params({'q': '전력 수요 예비율', 'keywords': '전력'}),
              '_automatic_question': True}
    terms = {word: (engine.term_title_pattern(word), False) for word in ('전력', '수요', '예비율')}
    assert engine.find_core_articles(conn, params, None, terms) == {17: True}
    lookup, _ = queries.call_args_list[0].args
    sql, values = queries.call_args_list[1].args
    assert 'LIMIT 262145' in lookup
    candidates, _, matched = sql.partition('), matched AS MATERIALIZED')
    assert '%예%비%율%' in values and ['예비율'] in values
    assert 'k.article_id=a.id' in matched
    assert 'article_sources' not in candidates and 'article_sources' in matched
    assert sql.count('%s') == len(values)


@pytest.mark.parametrize('automatic', [True, False])
def test_common_core_terms_use_keyword_sets_and_keep_title_matches(mock_search_queries, automatic):
    conn, queries = mock_search_queries
    counts = {'미국': 219920, '기업': 124345, '투자': 68100}
    queries.return_value.fetchall.side_effect = [
        [{'word': word, 'n': n} for word, n in counts.items()],
        [{'id': 1, 'title_core': True}, {'id': 2, 'title_core': False}],
    ]
    params = {**engine.validate_params({'q': '미국 기업 투자', 'keywords': '미국 기업 투자'}),
              '_automatic_question': automatic, 'required_terms': list(counts),
              'date_from': '2026-01-01', 'publisher': '동아일보', '_duplicate_article_ids': [42]}
    terms = engine.core_terms(params)
    assert engine.find_core_articles(conn, params, None, terms) == {1: True, 2: False}
    sql, values = queries.call_args_list[-1].args
    assert values[:4] == ('%투%자%', terms['투자'][0], '2026-01-01', '동아일보')
    assert values[4] == ['투자']
    assert sql.count('a.id IN (') == sql.count('OR a.title ~* %s') == 2
    assert 'p.anchor_title AND a.title ~* %s AND a.title ~* %s' in sql
    assert values[5:11] == (terms['기업'][0], terms['미국'][0], ['기업'], terms['기업'][0],
                            ['미국'], terms['미국'][0])
    assert values[-3:] == ('2026-01-01', '동아일보', [42])
    assert sql.count('%s') == len(values)


def test_common_core_terms_respect_title_only_terms_and_rare_boundary():
    params = engine.validate_params({'q': '미국 기업 투자 확대', 'keywords': '미국 기업 투자 확대'})
    terms = {word: (engine.term_title_pattern(word), word in ('기업', '확대'))
             for word in ('미국', '기업', '투자', '확대')}
    frequencies = dict.fromkeys(terms, 20001)
    sql, values = engine.core_article_query(params, None, terms, frequencies=frequencies)
    assert sql.count('a.id IN (') == 2
    assert ['기업'] not in values and ['확대'] not in values
    assert sql.count('%s') == len(values)
    frequencies['투자'] = 20000
    sql, _ = engine.core_article_query(params, None, terms, frequencies=frequencies)
    assert 'a.id IN (' not in sql and 'k.article_id=a.id' in sql


@pytest.mark.parametrize(('ask', 'expected'), [
    ('총선 2025 결과', ('2025-01-01', '2025-12-31')),
    ('지방선거 2026 결과', ('2026-01-01', '2026-12-08')),
    ('코스피 3000 돌파', None),
    ('전기차 202601 등록', None),
])
def test_standalone_publication_year(ask, expected):
    assert engine.explicit_question_period(ask, date(2026, 12, 8)) == expected


@pytest.mark.parametrize('topic', ['가장 큰 산불 뉴스', '주요 부동산 대책', '경제와 정치 주요 뉴스'])
def test_period_overview_keeps_specific_topics(topic):
    assert engine.news_digest_category(topic) is None


@pytest.mark.parametrize(('source', 'required'), [
    ('삼성 vs SK하이닉스 HBM 경쟁', ['삼성', 'SK하이닉스', 'HBM']),
    ('삼성 대 SK 하이닉스 HBM 대결', ['삼성', 'SK하이닉스', 'HBM']),
    ('아이폰 갤럭시 배터리 수명 비교해 줘', ['아이폰', '갤럭시', '배터리']),
    ('서울 부산 집값 차이', ['서울', '부산', '집값']),
])
def test_comparisons_keep_two_subjects_and_one_scope(source, required):
    params = {'q': source, 'keywords': ['삼성'] if '삼성' in source else ['아이폰']}
    raw = {'required_terms': ['경쟁', '비교'], 'supporting_terms': []}
    partition = engine.question_term_partition(raw, params, source)
    assert partition['required_terms'] == required
    final = {**params, **partition}
    assert list(engine.core_terms(final)) == required


def test_topic_summary_preserves_domain_after_name_and_affiliation():
    source = '박민수 위원회 전력 수요 대책 정리'
    params = {'q': source, 'keywords': ['박민수', '위원회']}
    raw = {'required_terms': ['박민수', '위원회'], 'supporting_terms': ['대책']}
    partition = engine.question_term_partition(raw, params, source)
    assert '전력' in partition['required_terms']
    assert '대책' in partition['supporting_terms']


def test_event_end_title_prioritizes_the_event_actor():
    topic = '화물기사 파업 언제 끝나'
    pattern = engine.event_actor_title_pattern({'q': topic, 'required_terms': ['화물기사', '파업']})
    assert pattern
    assert re.search(pattern, '화물기사들 17일부터 파업')
    assert not re.search(pattern, '노조 무기한 파업 “화물기사 처우 개선해야”')


@pytest.mark.parametrize('question', ['그 사건 어떻게 됐어', '요즘 뭐가 이슈야?', '그것은 어떤 내용이야?'])
def test_question_without_a_subject_requests_a_topic_before_model_call(monkeypatch, question):
    monkeypatch.setattr(engine, 'list_publishers', lambda: [])
    chat = Mock(side_effect=AssertionError('검색 대상 없이 해석을 요청함'))
    monkeypatch.setattr(engine, 'chat_json', chat)
    with pytest.raises(engine.SearchError, match='관심 주제를 적어'):
        engine.search({'ask': question})
    chat.assert_not_called()


@pytest.mark.parametrize(('text', 'expected'), [
    ('반도채 수출', {'반도채': '반도체'}),
    ('엔디비아', {'엔디비아': '엔비디아'}),  # 검색은 원래 표기로 하고, 기사가 드물면 제안만 한다.
    ('반도채 업황', {'반도채': '반도체'}),
    ('삼성전지 실적', {'삼성전지': '삼성전자'}),  # 둘 다 흔한 후보는 실제 빈도로 비교한다.
    ('코스피 지숫', {'지숫': '지수'}),  # 두 글자는 기사가 하나도 없을 때만 제안한다.
    ('반도체 수출 어떻게 되고 있어?', {}),  # 활용형 '되고'는 '최고'로 제안하지 않는다.
    ('국민연굼 개혁', {'국민연굼': '국민연금'}),
    ('삼성전쟈 주가', {'삼성전쟈': '삼성전자'}),  # '전+지+어' 활용형으로 갈라져도 네 글자 이상은 오타 후보다.
    ('정상어', {}),
    ('셈플명', {}),
])
def test_spelling_only_changes_to_a_dominant_dictionary_match(monkeypatch, text, expected):
    counts = {'반도체': 350, '엔디비아': 12, '엔비디아': 380, '정상어': 43, '삼성전자': 5000, '삼성전기': 534, '코스피': 5000, '지수': 5000,
              '수출': 5000, '최고': 5000, '국민연금': 5000, '개혁': 5000,
              '샘플명': 38, '섬플명': 36}
    monkeypatch.setattr(engine, 'keyword_frequencies',
                        lambda words, **_: {word: counts[word] for word in words if word in counts})
    assert engine.question_spelling_corrections(text) == expected


def test_genitive_analysis_preserves_competing_whole_noun_and_retains_intent():
    source = '의정 갈등 전공의 복귀'
    raw = {'required_terms': ['의정', '전공'], 'supporting_terms': ['갈등']}
    params = {'q': source, 'keywords': ['전공']}
    terms = engine.question_term_partition(raw, params, source)
    assert '전공의' in terms['required_terms'] and '전공' not in terms['required_terms']
    assert '복귀' in {*terms['required_terms'], *terms['supporting_terms']}
    assert engine.ground_query_term('정부', '정부의 대응') == '정부'


def test_result_intent_uses_outcome_headlines_and_preserves_search_subject():
    source = '지방선거 결과'
    raw = {'required_terms': ['지방선거', '결과'], 'supporting_terms': []}
    partition = engine.question_term_partition(raw, {'q': source, 'keywords': ['지방선거']}, source)
    assert partition['required_terms'] == ['지방선거']
    assert partition['supporting_terms'] == ['결과']
    pattern = engine.supporting_title_pattern('결과')
    assert re.search(pattern, '지방선거 최종 개표, 시장 당선 확정')
    assert not re.search(pattern, '지방선거 결과 예측 여론조사')
    assert not re.search(pattern, '탄핵 선고일 발표 예정')
    params = {**engine.validate_params({'q': source, 'keywords': ['지방선거']}), **partition}
    sql, values = engine.candidate_query(params, '[1]', [1])
    assert '(a.title ~* %s)::int' in sql and sql.count('%s') == len(values)


def test_outcome_headline_may_omit_the_procedure_name():
    source = '시의원 선거무효 심판 결과'
    words = ['시의원', '선거무효', '심판']
    raw = {'required_terms': words, 'supporting_terms': []}
    partition = engine.question_term_partition(raw, {'q': source, 'keywords': words}, source)
    assert partition['required_terms'] == ['시의원', '선거무효']
    assert partition['supporting_terms'] == ['결과']


def test_discharge_modifier_is_not_an_independent_subject():
    source = '가수 군 제대 복귀'
    words = ['가수', '군', '제대', '복귀']
    partition = engine.question_term_partition({'required_terms': words, 'supporting_terms': []},
                                               {'q': source, 'keywords': words}, source)
    assert '군' not in partition['required_terms']
    assert '제대' in partition['required_terms']


def test_response_ranking_keeps_the_actor_and_accepts_specific_actions():
    source = '지진 발생 이후 시청 대응'
    required = ['지진', '발생', '시청', '대응']
    partition = engine.question_term_partition({'required_terms': required, 'supporting_terms': []},
                                               {'q': source, 'keywords': required}, source)
    assert {'지진', '시청'} <= set(partition['required_terms'])
    assert '대응' in partition['supporting_terms'] and '대응' not in partition['required_terms']
    params = {**engine.validate_params({'q': source, 'keywords': partition['required_terms']}), **partition}
    sql, values = engine.candidate_query(params, '[1]', [2])
    assert '(a.title ~* %s AND a.title ~* %s)' in sql and sql.count('%s') == len(values)
    assert re.search(engine.supporting_title_pattern('대응'), '긴급 복구안 의결')


def test_sports_context_distinguishes_competitions_with_the_same_name():
    assert engine.national_team_sports('월드컵 예선 한국 대표팀') == ['축구']
    assert engine.national_team_sports('농구 월드컵 예선 한국 대표팀') == ['농구']
    assert engine.national_team_sports('월드컵 예선') == []


def test_comparison_headline_requires_the_subject_after_the_comparative_clause():
    terms = dict.fromkeys(('교통', '요금', '협상'))
    assert engine.title_uses_topic_as_comparison('교통 요금 협상보다 어렵네, 도로 공사 협상', terms)
    assert not engine.title_uses_topic_as_comparison('공사보다 어렵다, 교통 요금 협상 난항', terms)


@pytest.mark.parametrize(('question', 'club', 'action'), [
    ('2026년 기아 야구선수 계약 어떻게 진행?', '기아', '계약'),
    ('KIA 타이거즈 야구선수 계약', '기아', '계약'),
    ('LG 야구선수 계약', 'LG', '계약'),
    ('롯데 FA 계약', '롯데', 'FA'),
    ('SK 야구 트레이드', 'SK', '트레이드'),
    ('한화 투수 영입 2026년', '한화', '영입'),
])
def test_club_contract_resolution_preserves_year_and_skips_model(monkeypatch, question, club, action):
    chat = Mock(side_effect=AssertionError('구단과 요청의 뜻이 명시됨'))
    monkeypatch.setattr(engine, 'chat_json', chat)
    result = engine.convert_question(question, date(2026, 12, 8))
    assert {club, action} <= set(result['required_terms'])
    assert not {'진행', '어떻게'} & set(result['keywords'])
    assert result['date_from'] == ('2026-01-01' if '2026년' in question else None)
    assert result['date_to'] == ('2026-12-08' if '2026년' in question else None)
    chat.assert_not_called()


@pytest.mark.parametrize(('raw', 'topic', 'expected'), [
    ('기아,계약 진행', '야구선수', ['기아', '계약']),
    ('LG,계약 어떻게 진행', '야구선수', ['LG', '계약']),
    ('환경, 오염 피해', '', ['환경', '오염', '피해']),
    ('진행', '', ['진행']),
])
def test_manual_required_keywords_drop_procedural_words_only_with_content(raw, topic, expected):
    params = engine.validate_params({'keywords': raw, 'q': topic})
    assert params['keywords'] == expected


@pytest.mark.parametrize(('topic', 'club', 'headlines'), [
    ('야구선수', '기아', ['조상우, KIA와 FA 계약', '기아 타이거즈, 투수 영입', '양현종 기아 잔류']),
    ('야구선수', 'LG', ['박해민, LG 남는다', 'LG 트윈스와 계약', '트윈스 우승']),
    ('야구 트레이드', 'SK', ['SK 와이번스가 트레이드', '와이번스 시절 트레이드']),
])
def test_club_aliases_and_context_filter_apply_to_core_and_event_articles(topic, club, headlines):
    action = '트레이드' if club == 'SK' else '계약 진행'
    params = engine.validate_params({'q': topic, 'keywords': f'{club},{action}'})
    terms = engine.core_terms(params)
    pattern, required = terms[club]
    assert required
    assert all(re.search(pattern, title, re.IGNORECASE) for title in headlines)
    assert not re.search(pattern, 'LG전자 SK하이닉스 기아차', re.IGNORECASE)
    filter_sql, values = engine.club_context_filter(params)
    assert 'article_categories' in filter_sql
    assert not re.search(values[1], '더 기아 PV5 계약 시작')
    assert re.search(values[0].replace(r'\m', r'\b').replace(r'\M', r'\b'), '프로농구 LG, 정인덕과 FA 계약')
    sql, sql_values = engine.core_article_query(params, '[1]', terms)
    assert filter_sql in sql and sql.count('%s') == len(sql_values)
    assert engine.timeline_context_filter(params)[0].count(filter_sql) == 1


@pytest.mark.parametrize('topic', ['현대 자동차 계약', '삼성 반도체 계약', '김도영', '이재명 대통령 방미'])
def test_club_search_does_not_apply_to_other_domains(topic):
    assert engine.club_context_filter(engine.validate_params({'q': topic})) == ('', ())


@pytest.mark.parametrize(('topic', 'entity', 'aspect'), [
    ('이재명 대통령 방미', '이재명', '방미'),
    ('현대 자동차 계약', '현대', '계약'),
])
def test_question_partition_keeps_explicit_event_when_model_omits_it(topic, entity, aspect):
    params = {'keywords': [entity], 'q': topic}
    raw = {'required_terms': [entity], 'supporting_terms': []}
    assert aspect in engine.question_term_partition(raw, params, topic)['required_terms']


@pytest.mark.parametrize(('season', 'start', 'end'), [
    ('여름', '2025-06-01', '2025-08-31'),
    ('겨울', '2025-12-01', '2026-02-28'),
])
def test_explicit_year_and_season_set_the_date_scope(season, start, end):
    topic = f'2025년 {season} 피해'
    result = engine.ground_question_filters({'keywords': ['피해'], 'q': topic}, topic, date(2026, 12, 8))
    assert (result['date_from'], result['date_to']) == (start, end)
    assert season in result['q']


def test_club_search_ranks_only_confirmed_core_ids(mock_search_queries, monkeypatch):
    conn, queries = mock_search_queries
    queries.return_value.fetchall.return_value = []
    params = engine.validate_params({'q': '야구선수', 'keywords': 'LG, 계약 진행'})
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_args: {42: True})
    for name in ('keyword_candidate_ids', 'related_article_ids', 'load_topic_candidates'):
        monkeypatch.setattr(engine, name, Mock(side_effect=AssertionError('구단 문맥 밖 후보 조회')))
    engine._search_db(conn, params, '[1]', stats_mode='deferred')
    calls = [call.args for call in queries.call_args_list]
    sql, values = next((sql, values) for sql, values in calls if 'core_match DESC' in sql)
    assert [42] in values and 'support_matches' not in sql


@pytest.mark.parametrize(('question', 'required'), [
    ('NC 다이노스 감독 선임', ['NC다이노스', '감독', '선임']),
    ('키움 히어로즈 외국인 선수', ['키움히어로즈', '외국인', '선수']),
])
def test_full_club_name_counts_as_one_required_term(monkeypatch, question, required):
    monkeypatch.setattr(engine, 'chat_json', Mock(side_effect=AssertionError('정식 구단명 확인')))
    conversion = engine.convert_question(question, date(2026, 12, 8))
    assert conversion['required_terms'] == required
    assert conversion['keywords'] == required
    params = {**engine.validate_params({'keywords': conversion['keywords'], 'q': conversion['q']}), **conversion}
    terms = engine.core_terms(params)
    club, = engine.baseball_club_terms(params['q'], tuple(params['keywords']))[0]
    assert terms[club][1] and required[1] in terms
    sql, values = engine.core_article_query(params, '[1]', terms)
    assert sql.count('%s') == len(values) and engine.club_context_filter(params)[0] in sql


@pytest.mark.parametrize('exists', [True, False])
def test_english_localization_requires_database_evidence(monkeypatch, exists):
    monkeypatch.setattr(engine, 'chat_json', Mock(return_value=(
        {'q': '현대자동차 실적', 'keywords': ['현대자동차', '실적']}, 3)))
    monkeypatch.setattr(engine, 'keyword_frequencies',
                        lambda words: {word: 37 for word in words if exists or word not in {'현대자동차', '현대차'}})
    assert engine.localized_question('Hyundai Motor earnings', date(2026, 12, 8)) == (
        ('현대자동차 실적', 3) if exists else None)


def test_english_club_translation_does_not_leave_mascot_as_required_word(monkeypatch):
    monkeypatch.setattr(engine, 'chat_json', Mock(return_value=(
        {'q': '기아 타이거즈', 'keywords': ['기아타이거즈']}, 3)))
    conversion = engine.convert_question('KIA Tigers', date(2026, 12, 7))
    assert conversion['localized_query'] == '기아타이거즈'
    assert conversion['required_terms'] == ['기아타이거즈']
    assert conversion['keywords'] == ['기아타이거즈']
    params = engine.validate_params({'q': conversion['q'], 'keywords': conversion['keywords']})
    sql, values = engine.core_article_query(params, '[1]', engine.core_terms(params))
    titles, context = sql.split(') SELECT a.id, true AS title_core')
    assert 'matched_titles AS MATERIALIZED' in titles and 'article_sources' not in titles
    assert 'article_categories' in context and 'article_sources' in context
    assert sql.count('%s') == len(values)


def test_unconfirmed_automatic_terms_do_not_trigger_partial_or_semantic_search(mock_search_queries, monkeypatch):
    conn, queries = mock_search_queries
    params = {**engine.validate_params({'q': '가상 행사 가짜어'}), '_automatic_question': True,
              'required_terms': ['가상', '행사', '가짜어']}
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {})
    for name in ('related_article_ids', 'keyword_candidate_ids', 'load_topic_candidates'):
        monkeypatch.setattr(engine, name, Mock(side_effect=AssertionError('핵심 근거 없는 후보 조회')))
    result = engine._search_db(conn, params, '[1]', stats_mode='deferred')
    assert not (result['events'] or result['related_events'] or result.get('incomplete'))
    assert result['stats']['basis'] == '필수어가 함께 일치하는 기사 없음'
    queries.assert_not_called()


@pytest.mark.parametrize(('topic', 'keyword', 'partition'), [
    ('배출량', '배출량', {}),
    ('이재명 대통령', '이재명', {'required_terms': ['이재명'], 'person_names': ['이재명'],
                           'supporting_terms': ['대통령'], 'target_category': '정치'}),
])
def test_broad_single_topic_ranks_a_bounded_subset_of_exact_core_matches(
        mock_search_queries, monkeypatch, topic, keyword, partition):
    conn, queries = mock_search_queries
    params = {**engine.validate_params({'q': topic, 'keywords': keyword}), '_automatic_question': True,
              **partition}
    exact_core = dict.fromkeys(range(1, 21), True)
    shortlist = list(range(5, 21))
    monkeypatch.setattr(engine, 'VECTOR_CANDIDATES', 2)
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: exact_core)
    for name in ('keyword_candidate_ids', 'load_topic_candidates'):
        monkeypatch.setattr(engine, name, Mock(side_effect=AssertionError('검증된 핵심 후보로 충분함')))
    queries.side_effect = [Mock(**{'fetchall.return_value': [{'id': ident} for ident in shortlist]}),
                           Mock(**{'fetchall.return_value': []})]
    result = engine._search_db(conn, params, '[1]', stats_mode='deferred')
    assert result['_stats_plan'][1] == exact_core
    (select, arguments), (ranking, values) = [call.args for call in queries.call_args_list]
    assert 'a.published_date DESC' in select and arguments[0] == list(exact_core) and arguments[-1] == 16
    supporting = partition.get('supporting_terms', [])
    assert ('AS support_matches' in ranking) == bool(supporting)
    assert arguments[1:-1] == tuple(value for word in supporting for value in
                                   (engine.supporting_title_pattern(word), engine.core_keyword_forms(word)))
    assert 'core_match DESC' in ranking and shortlist in values and list(exact_core) not in values


def test_duplicate_scan_looks_up_publishers_only_for_matching_day_and_title():
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [{'id': 2}]
    assert engine.article_duplicate_ids(conn, '2026-03-01', '2026-03-31') == [2]
    sql, values = conn.execute.call_args.args
    scoped, ranking = sql.split('), ranked AS', 1)
    assert 'article_sources' not in scoped
    assert 'PARTITION BY published_date ORDER BY title_key' in scoped
    assert 'PARTITION BY r.published_date, r.title_key, s.publisher ORDER BY r.id' in ranking
    assert f'publisher IN ({engine.ALLOWED_PUBLISHERS_SQL})' in ranking
    assert values == ('2026-03-01', '2026-03-31')


def test_one_syllable_support_keeps_calendar_context():
    assert not engine.useful_supporting_term('전', '한동훈 전 대표')
    assert engine.useful_supporting_term('봄', '봄 이사철')
    assert engine.useful_supporting_term('설', '설 연휴 귀성길')


@pytest.mark.parametrize(('title', 'editorial'), [
    ('[새로운 연재] 변화에 대한 생각', True),
    ('뉴스를 읽는 방법 [새 연재]', True),
    ('[단독] 기업 심사 결과 공개', False),
    ('[현장 화보] 대표단이 회담 장소에 도착했다', False),
    ('대표단이 회담 장소에 도착했다[취재사진관]', False),
    ('기업 심사 결과 공개', False),
])
def test_editorial_title_uses_format_without_a_list_of_series(title, editorial):
    assert bool(re.search(engine.EDITORIAL_TITLE, title)) == editorial


@pytest.mark.parametrize('mode', ['keyword', 'topic', 'combined'])
def test_supporting_evidence_is_available_to_all_candidate_paths(mode):
    params = {**engine.validate_params({'q': '직업 변호사'}), 'mode': mode,
              'keywords': ['김도영'], 'supporting_terms': ['변호사']}
    sql, values = engine.candidate_query(params, '[1]', [1], core={1: True})
    assert 'AS support_matches' in sql and sql.count('%s') == len(values)


@pytest.mark.parametrize('question, name', [
    ('기아타이거즈 야구 순위', '기아타이거즈'),
    ('기아 타이거즈 순위', '기아타이거즈'),
    ('기업인 김도영', '김도영'),
    ('정치인 김도영', '김도영'),
    ('삼성 라이온즈 순위', '삼성라이온즈'),
    ('삼성전자 실적', '삼성전자'),
])
def test_recognized_queries_skip_llm(monkeypatch, question, name):
    chat = Mock(side_effect=AssertionError('불필요한 LLM 호출'))
    monkeypatch.setattr(engine, 'chat_json', chat)
    result = engine.convert_question(question, date(2026, 11, 18))
    assert result['keywords'] == [name] and result['q'] == question and result['llm_ms'] == 0
    chat.assert_not_called()


@pytest.mark.parametrize('topic', ['이도현: 회사 순위', '이도: 기업인', '기업인 이도현 발표', '기업 이도현'])
def test_unverified_topics_fall_back_to_question(topic):
    assert engine.grounded_topic(topic, '기업인 이도현') == '기업인 이도현'
    assert engine.grounded_topic('이도현', '기업인 이도현') == '이도현'


def test_aliases_preserve_intersection_and_disambiguate_company():
    params = engine.validate_params({'keywords': '기아 타이거즈, 야구, LG', 'q': '기아타이거즈 야구 순위'})
    assert params['keywords'] == ['기아타이거즈', 'LG']
    sql, values = engine.keyword_source(params['keywords'], params['q'])
    assert 'UNION' in sql and 'INTERSECT' in sql and 'KIA' in values[0]
    assert '기아' not in values[0] and values[-2] == ['LG', 'lg']
    assert re.search(values[-1], 'LG는 승리했다') and not re.search(values[-1], 'ALGORITHM')
    assert engine.query_entities('KIA 전기차 판매') == []
    assert engine.query_entities('삼성전자 실적') == ['삼성전자']
    for sql, values in (engine.candidate_query(params, '[]', [1]), engine.keyword_timeline_query(params, '[]')):
        assert 'rank_score' in sql and sql.count('%s') == len(values)


def test_named_title_threshold_and_context_adjusted_sort():
    assert engine.passes_result_filter({'score': .8, 'name_match': True}, .85)
    assert not engine.passes_result_filter({'score': .8, 'name_match': True, 'wrong_context': True}, .85)
    assert not engine.passes_result_filter({'score': .8, 'name_match': False}, .85)
    assert engine.passes_result_filter({'score': None, 'name_match': True, 'context_match': True}, .85)
    events = [dict(group_id=1, score=.8, rank_score=1.0, latest_match='2026-01-01', article_count=3),
              dict(group_id=2, score=.9, rank_score=.9, latest_match='2026-01-02', article_count=1)]
    assert engine.sort_result_events(events, 'combined', similarity=True) == events
    assert engine.sort_result_events(events, 'combined') == events[::-1]


def test_similarity_search_ranks_by_displayed_score_before_the_result_limit(monkeypatch, mock_search_queries):
    params = engine.validate_params({'keywords': '누리호', 'q': '누리호', 'limit': 3})
    rows = [
        dict(id=1, published_date='2026-10-09', score=None, rank_score=1.1),
        dict(id=2, published_date='2026-10-07', score=.86, rank_score=.9),
        dict(id=3, published_date='2026-10-08', score=.86, rank_score=.87),
        dict(id=4, published_date='2026-10-06', score=.85, rank_score=.85),
    ]
    details = [dict(id=row['id'], published_date=row['published_date'],
                    title=f"누리호 위성 {row['id']}호", publisher='동아일보') for row in rows]
    monkeypatch.setattr(engine, 'can_share_core_keyword_candidates', lambda *_: False)
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {1: True, 2: False, 3: False, 4: False})
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [1, 2, 3, 4])
    monkeypatch.setattr(engine, 'event_articles', lambda *_: {})

    def search(sort):
        conn, queries = mock_search_queries
        queries.side_effect = [
            Mock(**{'fetchall.return_value': [dict(row, group_id=None, ranked_candidate_count=4) for row in rows]}),
            Mock(**{'fetchall.return_value': [dict(article) for article in details]}),
        ]
        return engine._search_db(conn, params, '[1]', sort=sort, stats_mode='deferred')['events']

    ranked = search('similarity')
    assert [(item['representative']['id'], item['score']) for item in ranked] == [(3, .86), (2, .86), (4, .85)]
    params['limit'] = 4
    assert search('similarity')[-1]['representative']['score'] == .8
    monkeypatch.setattr(app, 'search', lambda *_args, **_options: {'params': params, 'events': search('latest')})
    result, status = app.handle_query('kw=test&q=test&sort=latest&stats=0', as_json=True)
    assert status == 200
    latest = result['events']
    assert [item['representative']['id'] for item in latest] == [1, 3, 2, 4]
    assert latest[0]['score'] is None


def test_response_merges_nearby_normalized_titles_and_recounts_unique_reports():
    title = '더 완벽해진 누리호 위성 14기 우주 배송'

    def report(ident, day, publisher, headline):
        return dict(id=ident, title=headline, published_date=f'2026-10-{day:02d}', publisher=publisher)

    first = report(1, 8, '동아일보', title)
    duplicate = report(2, 11, '동아일보', '[종합] 더 완벽해진 누리호 위성 14기 ‘우주배송’')
    shared = report(3, 9, '한국일보', '누리호 탑재 위성 14기')
    unique = report(4, 11, '한겨레', '누리호 위성이 우주로')
    distant = report(5, 15, '동아일보', title)
    unrelated = report(6, 12, '동아일보', '누리호 발사장 점검')
    overlapping = report(7, 10, '경향신문', '(현장) 더 완벽해진 누리호 위성 14기 “우주 배송”')

    def event(rep, reports, tier='core'):
        dates = [article['published_date'] for article in reports]
        return dict(group_id=rep['id'], grouped=True, representative=rep, articles=reports, matches=[rep],
                    article_count=len(reports), publishers=[article['publisher'] for article in reports],
                    date_from=min(dates), date_to=max(dates), latest_match=max(dates), tier=tier)

    sources = [event(first, [first, shared]), event(distant, [distant]),
               event(duplicate, [duplicate, unique], 'related'), event(overlapping, [overlapping, shared], 'related'),
               event(unrelated, [unrelated, first])]
    merged = engine.consolidate_result_events(sources)
    assert [event['representative']['id'] for event in merged] == [1, 5, 6]
    first_event = merged[0]
    assert (first_event['date_from'], first_event['date_to'], first_event['latest_match']) == (
        '2026-10-08', '2026-10-11', '2026-10-11')
    assert first_event['article_count'] == 5 and first_event['publisher_count'] == 4
    assert [item['id'] for item in merged[2]['articles']] == [6]
    assert merged[2]['article_count'] == 1 and merged[2]['date_from'] == '2026-10-12'
    ids = [article['id'] for event in merged for article in event['articles']]
    assert len(ids) == len(set(ids)) == 7


def test_timeline_uses_the_merged_report_list_for_monthly_counts():
    day = '2026-10-08'
    first = dict(id=1, title='누리호 위성 배송', published_date=day, publisher='동아일보')
    second = dict(first, id=2, title='[단독] 누리호 위성 ‘배송’', published_date='2026-10-11', publisher='한국일보')
    shared = dict(first, id=3, title='누리호 위성 운송')
    later = dict(first, id=4, title='누리호 후속 소식', published_date='2026-10-13')
    items = [dict(group_id=i, grouped=True, date_from=day, date_to=rep['published_date'], date_label=day,
                  representative=rep, matches=[rep], article_count=2, publishers=[rep['publisher']],
                  sub_events=[dict(group_id=i, grouped=True, representative=rep, date_to=rep['published_date'])])
             for i, rep in enumerate((first, second), 1)]
    reports = {(True, 1): [first, shared], (True, 2): [second, shared]}
    followups = {engine.followup_key(items[1]): [shared, later]}
    params = engine.validate_params({'keywords': '누리호'})
    result = app.timeline_json({'items': items}, params, reports, followups)
    event, = result['items']
    assert event['article_count'] == 3 and event['publisher_count'] == 2
    assert {article['id'] for article in event['articles']} == {1, 2, 3}
    assert event['followups'] == [later]
    assert [(m['event_count'], m['article_count']) for m in result['months']] == [(1, 3)]


@pytest.mark.parametrize(('query', 'title', 'unrelated'), [
    ('AI', '생성형 ai가 바꾼 업무', 'OpenAI와 AIG'),
    ('BTS', 'BTS의 새 음반', 'XBTS2 출시'),
    ('오징어게임', '오징어 게임 시즌 3', '오징어 양식법'),
])
def test_bare_title_terms_use_exact_lookup(monkeypatch, query, title, unrelated):
    chat = Mock(side_effect=AssertionError('불필요한 LLM 호출'))
    monkeypatch.setattr(engine, 'chat_json', chat)
    result = engine.convert_question(query)
    assert result['keywords'] == [query]
    params = engine.validate_params({'keywords': result['keywords'], 'q': result['q']})
    sql, bindings = engine.keyword_source(params['keywords'], params['q'])
    assert 'UNION SELECT id FROM articles WHERE title ~* %s' in sql
    assert re.search(bindings[-1], title, re.IGNORECASE)
    assert not re.search(bindings[-1], unrelated, re.IGNORECASE)
    ranked_sql, ranked_values = engine.candidate_query(params, '[1]', [1])
    assert 'context_match DESC' in ranked_sql and ranked_sql.count('%s') == len(ranked_values)
    chat.assert_not_called()


def test_scoped_abbreviation_survives_model_omission(monkeypatch):
    monkeypatch.setattr(engine, 'chat_json', lambda *_: ({'keywords': [], 'q': '뉴스'}, 1.0))
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: '')
    result = engine.convert_question('어제 ai 뉴스', date(2026, 11, 20))
    assert (result['keywords'], result['q'], result['date_from'], result['date_to']) == (
        ['ai'], 'ai', '2026-11-19', '2026-11-19')


@pytest.mark.parametrize(('topic', 'keyword', 'focused', 'unrelated'), [
    ('트럼프 관세', '트럼프', '트럼프 관세 논의', '트럼프 취임식 참석'),
    ('국민의힘 전당대회', '국민의힘', '국민의힘 전당 대회에서 대표 선출', '국민의힘 최고위원 회의'),
    ('인공지능 규제', '인공지능', 'AI 규제기관 신설 논의', '인공지능 투자 발표'),
])
def test_compound_topic_prioritizes_added_title_evidence(topic, keyword, focused, unrelated):
    params = engine.validate_params({'keywords': keyword, 'q': topic})
    subject, context, _, _ = engine.topic_title_focus(topic)
    assert re.search(subject, focused, re.IGNORECASE) and re.search(context, focused)
    assert not re.search(context, unrelated)
    sql, values = engine.candidate_query(params, '[1]', [1])
    assert 'context_match DESC' in sql and 'context_match AS aspect_match' in sql
    assert sql.count('%s') == len(values) and context in values
    assert engine.passes_result_filter({'score': .9}, .85)


def test_converted_compound_terms_are_optional_title_evidence(monkeypatch):
    topic = '트럼프 관세 협상'
    raw = {'keywords': topic.split(), 'q': topic}
    postprocess = engine.postprocess_question
    monkeypatch.setattr(engine, 'chat_json', lambda *_: (raw, 1.0))
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: '')
    monkeypatch.setattr(engine, 'postprocess_question', lambda payload: postprocess(
        payload, lookup=lambda words: dict.fromkeys(words, 1)))
    assert engine.convert_question(topic, date(2026, 11, 20))['keywords'] == ['트럼프']
    manual = engine.validate_params({'keywords': topic.split(), 'q': topic})
    assert manual['keywords'] == topic.split()
    generic = engine.validate_params({'keywords': '반도체', 'q': '반도체 수출 기사'})
    assert engine.additional_title_pattern(generic) == '수출'


@pytest.mark.parametrize(('keyword', 'topic', 'extra'), [
    ('SK하이닉스', '실적 SK 하이닉스 SK', '실적'),
    ('SK하이닉스', 'SK하이닉스 실적', '실적'),
    ('LG전자', 'LG 전자 매출', '매출'),
    ('LG전자', 'LG디스플레이 실적', ''),
])
def test_additional_title_weight_ignores_parts_of_required_name(keyword, topic, extra):
    assert engine.additional_title_pattern({'q': topic, 'keywords': [keyword]}) == extra


def test_hynix_earnings_uses_title_evidence_for_the_company():
    conversion = engine.convert_question('SK하이닉스 실적')
    assert conversion['q'] == 'SK하이닉스 실적' and conversion['keywords'] == ['SK하이닉스']
    subject, positive, negative, focus = engine.topic_title_focus('실적 SK 하이닉스')
    for title in ('SK하이닉스 영업익 37.6조', 'SK하이닉스 영업이익 두 배',
                  'SK 하이닉스, 매출 104조', 'SK하닉 2분기 사상 최대'):
        assert re.search(subject, title) and re.search(positive, title)
    assert re.search(focus, '영업이익 매년 두배')
    assert not re.search(positive, 'SK 하이닉스, 직원용 임대아파트 위치 윤곽')
    assert not re.search(positive, 'SK스퀘어, 영업익 7조9406억 하이닉스 현금배당 효과')
    assert re.search(negative, '[기업] SK스퀘어, 영업익 7조9406억')


def test_missing_mixed_script_company_is_restored_as_one_word(monkeypatch):
    raw = {'keywords': [], 'q': '실적', 'publisher': '동아일보'}
    monkeypatch.setattr(engine, 'chat_json', lambda *_: (raw, 1.0))
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: '')
    conversion = engine.convert_question('지난달 동아일보 SK하이닉스 실적', date(2026, 11, 20))
    assert conversion['q'] == '실적 SK하이닉스' and conversion['publisher'] == '동아일보'


@pytest.mark.parametrize('question', ['삼성 주가', '삼성의 주가'])
def test_samsung_price_resolves_to_samsung_electronics(question):
    conversion = engine.convert_question(question)
    assert conversion['keywords'] == ['삼성전자'] and conversion['q'] == '삼성전자 주가'
    saved = engine.validate_params({'keywords': '삼성', 'q': question})
    assert saved['keywords'] == ['삼성전자'] and saved['q'] == '삼성전자 주가'
    for other_topic in ['삼성 실적', '삼성 주가조작', '삼성생명 주가', '삼성 라이온즈 경기']:
        assert engine.standardize_question(other_topic) == other_topic
    assert engine.validate_params({'keywords': '삼성생명', 'q': question})['keywords'] == ['삼성생명']


def test_short_caption_does_not_outrank_report(monkeypatch, mock_search_queries):
    day = '2026-11-19'
    rows = [
        dict(id=1, group_id=None, score=.94, published_date=day, short_title=True, ranked_candidate_count=2),
        dict(id=2, group_id=None, score=.91, published_date=day, short_title=False, ranked_candidate_count=2),
    ]
    details = [dict(id=row['id'], title=title, published_date=day, publisher='동아일보')
               for row, title in zip(rows, ('반등한 코스피', '외국인 순매수 전환에 코스피 4,000선 회복'))]
    conn, queries = mock_search_queries
    queries.side_effect = [Mock(**{'fetchall.return_value': rows}), Mock(**{'fetchall.return_value': details})]
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {1: True, 2: True})
    monkeypatch.setattr(engine, 'collect_core_stats', lambda *_: {})
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [1, 2])
    monkeypatch.setattr(engine, 'event_articles', lambda *_: {})
    params = engine.validate_params({'keywords': '코스피', 'q': '코스피'})
    result = engine._search_db(conn, params, '[1]')
    assert [event['representative_id'] for event in result['events']] == [2, 1]


def test_digest_defaults_to_major_events_and_supports_latest(monkeypatch):
    params = engine.validate_params({'q': '뉴스', 'date_from': '2026-11-19', 'date_to': '2026-11-20'})
    events = [{'latest_match': '2026-11-19'}, {'latest_match': '2026-11-20'}]
    result = {'params': params, **engine.empty_search_result('기간'), 'events': events}
    monkeypatch.setattr(app, 'search', lambda *_, **__: result)
    query = urlencode({'q': '뉴스', 'date_from': '2026-11-19', 'date_to': '2026-11-20'})
    assert app.handle_query(query, as_json=True)[0]['events'] == events
    assert app.handle_query(query + '&sort=latest', as_json=True)[0]['events'] == events[::-1]


def test_shared_search_uses_saved_conditions(monkeypatch):
    search = Mock(return_value={})
    monkeypatch.setattr(app, 'search', search)
    query = dict(ask='기아 타이거즈 순위', kw='KIA', q='순위', date_from='2026-01-01',
                 date_to='2026-03-31', publisher='동아일보', sort='latest', _resolved=True)
    url = app.result_url(query)
    assert parse_qs(urlsplit(url).query)['ask'] == [query['ask']]
    assert app.handle_query(urlsplit(url).query, as_json=True)[1] == 200
    expected = {key: query[key] for key in ('q', 'date_from', 'date_to', 'publisher')}
    search.assert_called_once_with({'keywords': 'KIA', **expected}, sort='latest')


def test_full_reports_followups_and_csv_metadata():
    def report(ident, title, day, publisher='동아일보'):
        return dict(id=ident, title=title, published_date=day, publisher=publisher,
                    url='https://example.com/news', categories=[], score=.82, body='기사 본문')

    reports = [report(i, '제목이 같은 기사', '2026-01-01') for i in range(1, 7)]
    item = dict(group_id=1, grouped=True, representative=reports[0], date_label='2026-01-01',
                date_from='2026-01-01', date_to='2026-01-01', article_count=6,
                publishers=['동아일보', '신문사'], score=.82, matches=[reports[0]])
    timeline = dict(items=[item], months=[], llm_ms=0, model='test')
    followups = {engine.followup_key(item): [report(7, '동아일보 후속 기사', '2026-01-02')],
                 (2, '2026-01-01'): [report(8, '다른 사건의 후속 기사', '2026-01-02', '신문사')]}
    panel = app.render_timeline(timeline, [], {(True, 1): reports}, followups)
    report_lists = re.findall(r'<ol class="article-list">(.*?)</ol>', panel, re.S)
    assert '관련 보도 6건' in panel and [rows.count('<li>') for rows in report_lists] == [6, 1]
    assert '동아일보 외 1개 언론사' in panel
    assert '동일 보도 보기' in panel and '후속 기사 보기' in panel and '동아일보 후속 기사' in panel
    assert '다른 사건의 후속 기사' not in panel and '다른 언론사 보도' not in panel
    assert '이 기간(종료 후 60일) 동아일보 후속 보도 없음' in app.render_timeline(
        timeline, [], {(True, 1): reports})
    card = app.render_card(dict(item, articles=reports), 1)
    assert card.count('data-csv=') == 6 and 'data-score="0.8200"' in card
    assert 'title="AI가 산정한 참고용 유사도' in card and '기사 본문' not in card + panel


def test_csv_marks_only_core_cards_even_after_latest_sort():
    article = dict(id=1, title='핵심', published_date='2026-01-01', publisher='언론사', categories=[])
    event = dict(representative=article, matches=[article], score=.9,
                 date_from='2026-01-01', date_to='2026-01-01', latest_match='2026-01-01')
    related_article = dict(article, id=2, title='연관', published_date='2026-02-01')
    related = dict(event, representative=related_article, matches=[related_article],
                   latest_match='2026-02-01', tier='related')
    result = dict(events=[event], related_events=[related], params=dict(mode='topic', keywords=[], q='주제'),
                  candidate_count=2, elapsed_ms=1, result_min_cos=.85, timings={}, stats=dict(monthly=[], basis=''))
    html = app.render_page({'sort': 'latest'}, result)
    assert 'data-core="true" data-rank="1"' in html
    assert 'data-core="false" data-rank="2"' in html
    assert '[data-core="true"] [data-csv]' in html
    assert 'id="download-csv"' not in app.render_page({}, dict(result, events=[]))


def test_followup_gap_and_other_publishers_use_each_event_end_date():
    rep = dict(id=1, title='김도영 기사', publisher='동아일보')
    second = dict(id=2, title='김도영 다른 사건', publisher='동아일보')
    members = [dict(group_id=1, grouped=True, date_to='2026-06-07', representative=rep),
               dict(group_id=2, grouped=False, date_to='2026-06-09', representative=second)]
    item = dict(members[0], date_from='2026-06-07', date_to='2026-06-09', date_label='2026-06-07',
                publishers=['동아일보'], sub_events=members, event_count=2)
    followups = {
        engine.followup_key(item): [
            dict(title='6월 후속', published_date='2026-06-23', publisher='다른신문'),
            dict(title='7월 후속', published_date='2026-07-10', publisher='다른신문'),
        ],
        engine.followup_key(members[0]): [dict(title='하위 사건 후속', published_date='2026-06-20', publisher='동아일보')],
    }
    panel = app.render_timeline(dict(items=[item], months=[], llm_ms=0, model='test'), [], {}, followups)
    assert '동아일보 후속 보도 없음' not in panel
    assert panel.count('하위 사건 후속') == 1
    assert panel.index('하위 사건 후속') < panel.index('6월 후속')
    assert panel.index('6월 후속') < panel.index('다음 보도까지 17일') < panel.index('7월 후속')
    assert '다음 보도까지 13일' not in panel
    without_donga = app.render_timeline(dict(items=[item], months=[], llm_ms=0, model='test'), [], {},
                                        {engine.followup_key(item): followups[engine.followup_key(item)]})
    assert without_donga.count('동아일보 후속 보도 없음') == 1


def test_followup_targets_prefer_player_over_team_and_preserve_search_rules():
    params = engine.validate_params({'keywords': '기아타이거즈', 'q': '기아타이거즈 야구 순위'})
    targets, wrong = engine.followup_targets(
        'KIA 김도영 멀티포 폭발, 시즌 18호 오스틴 제치고 단독 선두', ['KIA', '선두', '김도영', '오스틴'], params)
    assert targets == ['김도영']
    assert wrong == engine.AUTO_CONTEXT
    params = engine.validate_params({'keywords': '삼성전자', 'q': '삼성전자 주가'})
    assert engine.followup_targets('삼성 전자 장중 급락', [], params) == (['삼성전자'], '')
    params = engine.validate_params({'keywords': '김도영'})
    assert engine.followup_targets('카카오, ‘AI’-‘미래 투자’로 나눈다',
                                   ['카카오', 'AI', '투자', '대표', '미래'], params) == (['카카오', 'AI', '투자'], '')


def test_team_timeline_filters_candidates_and_group_representatives():
    params = engine.validate_params({'keywords': 'KIA'})
    rule, args = engine.timeline_context_filter(params)
    assert re.search(args[0], '[오늘의 날씨] 2026년 3월 26일')
    assert re.search(args[1].replace(r'\m', r'\b').replace(r'\M', r'\b'), 'KIA 전기차 판매')
    assert re.search(args[2], 'KIA 김도영 홈런')
    sql, values = engine.keyword_timeline_query(params, None)
    assert sql.count(rule) == 2 and values[-9:-5] == args and values[-5:-1] == args
    assert sql.count('%s') == len(values) and 'ORDER BY subject_headlines DESC, publisher_count DESC, article_count DESC' in sql
    assert re.search(values[0], 'KIA 김도영 홈런') and re.search(values[0], '기아 타이거즈 승리')
    assert not re.search(values[0], '류현진, 한미통산 200승 축포')


def test_timeline_prefers_subject_headlines_and_only_fills_unused_slots():
    indirect = dict(group_id=1, article_count=20, subject_headlines=False, relevance=2, score=.95,
                    date_from='2026-05-24', date_to='2026-05-25')
    direct = dict(indirect, group_id=2, article_count=3, subject_headlines=True, relevance=1, score=.85)
    result = dict(events=[indirect, direct], params={'q': 'KIA 야구'})
    assert engine.select_timeline_events(result, result['events'], limit=1) == [direct]
    assert engine.select_timeline_events(result, result['events'], limit=2) == [indirect, direct]
    assert engine.timeline_subject_pattern({'keywords': ['김도영']})
    assert not engine.timeline_subject_pattern({'keywords': ['삼성전자', '러브버그']})


def test_followup_lookup_batches_representatives_and_keeps_distinct_end_dates():
    conn = Mock()
    conn.execute.side_effect = [
        Mock(**{'fetchall.return_value': [{'article_id': 1, 'keywords': ['김도영']},
                                         {'article_id': 2, 'keywords': ['이의리']}]}),
        Mock(**{'fetchall.return_value': [
            dict(representative_id=1, end_date=date(2026, 6, 9), id=4, title='KIA 김도영',
                 published_date=date(2026, 6, 10)),
            dict(representative_id=2, end_date=date(2026, 6, 10), id=5, title='KIA 이의리',
                 published_date=date(2026, 6, 11)),
        ]}),
    ]
    first = dict(representative=dict(id=1, title='KIA 김도영 멀티포'), date_to='2026-06-07')
    second = dict(representative=dict(id=2, title='KIA 이의리 복귀'), date_to='2026-06-10')
    params = engine.validate_params({'keywords': '기아타이거즈', 'q': '기아타이거즈 야구', 'publisher': '동아일보'})
    params['excluded_categories'] = engine.excluded_categories(params['q'])
    results = engine.event_followups(conn, [first, second, dict(first, date_to='2026-06-09'), first], params)
    assert conn.execute.call_count == 2
    _, (ids,) = conn.execute.call_args_list[0].args
    sql, (first_day, window, last_day, payload, occupied, *criteria) = conn.execute.call_args.args
    assert ids == [1, 2]
    assert [(r['article_id'], r['end_date'], r['terms'], r['patterns']) for r in json.loads(payload)] == [
        (1, '2026-06-07', ['%김도영%'], []), (2, '2026-06-10', ['%이의리%'], []),
        (1, '2026-06-09', ['%김도영%'], [])]
    condition, context_values = engine.timeline_context_filter(params)
    assert context_values[0] == ['경제'] and sql.count(condition) == 1
    assert first_day is last_day is None and window == 60
    assert occupied == [1, 2]
    assert criteria == [*context_values, '동아일보', .85]
    assert 'AND s.publisher=%s' in sql
    assert sql.count('%s') == 5 + len(criteria)
    assert 'published_date > w.start_after' in sql and 'published_date <= w.last_date' in sql
    assert 'AS evidence_keywords FROM followups later' in sql
    assert results[(1, '2026-06-09')][0]['published_date'] == '2026-06-10'
    assert results[(2, '2026-06-10')][0]['id'] == 5


def test_followups_assign_each_article_to_highest_similarity_then_nearest_event(monkeypatch):
    params = engine.validate_params({'keywords': '누리호'})
    events = [dict(representative=dict(id=ident, title='누리호 발사'), date_to=f'2026-10-{day:02d}', articles=reports)
              for ident, day, reports in ((1, 1, [{'id': 8}]), (2, 3, []), (3, 7, []))]

    def candidate(event, ident, similarity):
        rep, end = engine.followup_key(event)
        return dict(representative_id=rep, end_date=end, id=ident, event_similarity=similarity,
                    title='누리호 위성 배송', published_date='2026-10-08', query_similarity=.86,
                    candidate_rank=2 if ident == 11 else 1)

    monkeypatch.setattr(engine, 'FOLLOWUP_OTHER_LIMIT', 1)
    conn = Mock()
    conn.execute.side_effect = [
        Mock(**{'fetchall.return_value': []}),
        Mock(**{'fetchall.return_value': [candidate(event, ident, score)
                 for event, ident, score in ((events[0], 10, .96), (events[1], 10, .9), (events[2], 10, .93),
                                             (events[0], 11, .9), (events[1], 11, .9), (events[2], 11, .9),
                                             (events[0], 2, .95), (events[2], 8, .97), (events[2], 9, .99))]}),
    ]
    result = engine.event_followups(conn, events, params, vector='[1]', occupied_ids=[9])
    assert {key: [article['id'] for article in articles] for key, articles in result.items()} == {
        engine.followup_key(events[0]): [10], engine.followup_key(events[2]): [11],
    }
    assert all(article['relevance_score'] == .86 for articles in result.values() for article in articles)
    sql, values = conn.execute.call_args.args
    assert 'event_similarity' in sql and sql.count('%s') == len(values)
    assert values[4:6] == ('[1]', [1, 2, 3, 8, 9])
    title_matches = sql.split('title_matches AS MATERIALIZED', 1)[1].split('), scored_matches AS', 1)[0]
    assert f's.publisher IN ({engine.ALLOWED_PUBLISHERS_SQL})' in title_matches
    assert all("'" + publisher + "'" in title_matches for publisher in engine.ALLOWED_PUBLISHERS)


def test_followup_candidates_share_date_scan_and_apply_publisher_priority_after_scoring():
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []
    params = engine.validate_params({'keywords': '방미', 'q': '이재명 대통령 방미', 'date_to': '2026-09-15'})
    params['_duplicate_article_ids'] = [41, 42]
    events = [dict(representative=dict(id=ident, title='이재명 대통령 방미'), date_to=f'2026-08-{day:02d}')
              for ident, day in ((1, 2), (2, 3))]

    engine.event_followups(conn, events, params, vector='[1]', occupied_ids=[9])

    sql, values = conn.execute.call_args.args
    windows, candidates = sql.split('), title_matches AS MATERIALIZED', 1)
    candidates, scoring = candidates.split('), scored_matches AS', 1)
    scoring, ranking = scoring.split('), followups AS', 1)
    assert 'FROM wanted GROUP BY terms, patterns, wrong_context' in windows
    assert 'LIKE ANY(w.alias_terms)' in candidates
    assert candidates.count('FROM articles a') == 1
    assert 'a.published_date >= lower(w.days)' in candidates and 'a.published_date < upper(w.days)' in candidates
    assert candidates.count('a.id NOT IN (SELECT unnest(%s::bigint[]))') == 2
    assert 'a.published_date > w.start_after AND a.published_date <= w.last_date' in scoring
    assert 'SELECT embedding FROM article_embeddings WHERE article_id=a.id OFFSET 0' in candidates
    assert 'a.embedding <=> w.embedding AS distance' in scoring
    assert 'WHERE scored.distance <= 1.0 - %s' in scoring
    assert "bool_or(a.publisher='동아일보') OVER (PARTITION BY w.article_id, w.end_date)" in scoring
    assert "WHERE (a.publisher='동아일보') = a.has_donga" in ranking
    assert 'LIMIT' not in scoring + ranking
    assert values[4:6] == ('[1]', [1, 2, 9])
    assert values[-2:] == ([41, 42], engine.FOLLOWUP_MIN_COS)
    assert sql.count('%s') == len(values)


@pytest.mark.parametrize('first_day, last_day', [
    ('2026-06-01', '2026-06-09'), ('2026-06-01', None), (None, '2026-06-09'),
])
def test_followup_date_bounds_apply_before_both_publisher_limits(first_day, last_day):
    params = engine.validate_params({'keywords': '삼성전자', 'date_from': first_day, 'date_to': last_day})
    event = dict(representative=dict(id=1, title='삼성전자 주가'), date_to='2026-06-07')
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []

    assert engine.event_followups(conn, [event], params) == {}

    sql, values = conn.execute.call_args.args
    assert values[:3] == (first_day, engine.FOLLOWUP_WINDOW_DAYS, last_day)
    assert 'greatest(end_date, %s::date - 1) AS start_after' in sql
    assert 'least(end_date + %s, %s::date) AS last_date' in sql
    assert 'WHERE w.start_after < w.last_date' in sql
    assert 'daterange(start_after, last_date, \'(]\')' in sql
    assert 'a.published_date > w.start_after AND a.published_date <= w.last_date' in sql
    assert sql.count('%s') == len(values)


def test_result_refinement_share_keeps_base_search_and_escapes_controls(monkeypatch):
    article = dict(id=1, title='반도체 수출', published_date='2026-11-12', publisher='동아일보', categories=[])
    event = dict(representative=article, matches=[article], articles=[dict(article, id=2, publisher='한겨레')],
                 score=.90, date_from='2026-11-12', date_to='2026-11-12')
    params = dict(mode='topic', keywords=[], q='아보하 아주 보통의 하루')
    result = dict(events=[event], params=params, candidate_count=1, elapsed_ms=1, result_min_cos=.85,
                  timings={}, stats=dict(monthly=[], basis=''))
    search = Mock(return_value=result)
    monkeypatch.setattr(app, 'search', search)
    monkeypatch.setattr(app, 'configuration_error', lambda: None)
    monkeypatch.setattr(app, 'list_publishers', lambda: [
        {'publisher': '동아일보', 'article_count': 2000}, {'publisher': '한겨레', 'article_count': 1000}])
    fields = dict(ask='아보하 관련 기사', q=params['q'], resolved='1', web_term='아보하', web_name='아주 보통의 하루',
                  within='반도체', without='"<script>', within_from='2026-11-01', within_to='2026-11-19',
                  publisher='한겨레', sort='latest')
    html, status = app.handle_query(urlencode(fields))
    assert status == 200 and '결과 내 검색' in html
    search.assert_called_once_with({'keywords': '', 'q': params['q'], 'publisher': '한겨레'},
                                   sort='latest', web_alias={'term': '아보하', 'canonical': '아주 보통의 하루'})
    assert 'value="&quot;&lt;script&gt;"' in html and 'value="한겨레" selected' in html
    assert 'data-representative="1"' in html and html.count('data-csv=') == 2
    url = app.result_url({**fields, '_resolved': True, '_web_alias': search.call_args.kwargs['web_alias']})
    assert parse_qs(urlsplit(url).query) == {key: [value] for key, value in fields.items()}


@pytest.mark.parametrize(('params', 'present', 'expected'), [
    ({'q': '코스피', 'publisher': '동아일보', 'date_from': '2026-11-09'}, [False], 'scope_empty'),
    ({'q': '트럼프 관세 협상', 'publisher': '연합뉴스'}, [True], None),
    ({'q': '트럼프 관세 협상'}, [], None),
])
def test_article_coverage_checks_only_scope(params, present, expected):
    conn = Mock()
    conn.execute.return_value.fetchone.side_effect = [{'present': value} for value in present]
    params = engine.validate_params(params)
    assert engine.missing_article_coverage(conn, params) == expected
    assert conn.execute.call_count == len(present)
    for call in conn.execute.call_args_list:
        sql, values = call.args
        assert sql.count('%s') == len(values) and 'SELECT EXISTS' in sql
    if expected:
        html = app.render_page({}, {'params': params, **engine.empty_search_result('범위'),
                                    'elapsed_ms': 0, 'data_absence': expected})
        assert app.DATA_ABSENCE_MESSAGES[expected] in html and 'id="timeline-slot"' not in html


@pytest.mark.parametrize(('topic', 'keywords', 'headline', 'unrelated'), [
    ('이재명 재판 결과', '이재명', '이재명 대통령 재판 중단', '이재명 캠프 인사들 1심 무죄'),
    ('월드컵 한국 경기 일정', '월드컵', '홍명보호 월드컵 첫 경기 일정', '여자 농구 대표팀 월드컵 경기'),
])
def test_focused_headlines_keep_specific_events_above_semantic_cutoff(topic, keywords, headline, unrelated):
    params = engine.validate_params({'q': topic, 'keywords': keywords})
    patterns = engine.title_signals(params)
    sql, values = engine.candidate_query(params, '[]', [1])
    assert sql.count('%s') == len(values) and 'rank_score' in sql
    for title, expected in ((headline, True), (unrelated, False)):
        row = {key: bool(re.search(pattern, title)) for key, pattern in
               zip(('name_match', 'context_match', 'wrong_context', 'focus_match'), patterns)}
        assert engine.passes_result_filter({**row, 'score': .70}, .85, use_title_context=True) is expected


def test_latest_api_order_keeps_same_results(monkeypatch):
    events = [{'group_id': 1, 'latest_match': '2026-01-01'}, {'group_id': 2, 'latest_match': '2026-01-02'}]
    search = Mock(return_value={'events': events})
    monkeypatch.setattr(app, 'search', search)
    assert app.handle_query(urlencode({'q': '주제'}), as_json=True)[0]['events'] == events
    assert app.handle_query(urlencode({'q': '주제', 'sort': 'latest'}), as_json=True)[0]['events'] == events[::-1]
    assert search.call_args_list[0].args == search.call_args_list[1].args
    assert search.call_args_list[1].kwargs == {'sort': 'latest'}


def test_bare_registered_person_uses_required_keyword_without_topic(monkeypatch):
    chat = Mock(side_effect=AssertionError('불필요한 LLM 호출'))
    monkeypatch.setattr(engine, 'chat_json', chat)
    assert engine.convert_question('김도영')['keywords'] == ['김도영']
    assert engine.convert_question('김도영')['q'] == ''
    assert engine.validate_params({'q': '김도영'}) == engine.validate_params({'keywords': '김도영'})
    assert engine.validate_params({'q': '야구선수 김도영'})['keywords'] == ['김도영']
    chat.assert_not_called()


@pytest.mark.parametrize(('counts', 'expected'), [([20, 10], 2), ([20, 1], 0)])
def test_person_branches_use_scoped_search_and_require_two_meaningful_groups(monkeypatch, counts, expected):
    search = Mock(side_effect=[{'event_count': count} for count in counts])
    monkeypatch.setattr(engine, '_search_db', search)
    monkeypatch.setattr(engine, 'query_embedding', lambda topic: topic)
    params = engine.validate_params({'keywords': '김도영', 'publisher': '동아일보', 'date_from': '2026-05-01'})
    conn = Mock()
    branches = engine.person_result_branches(conn, params)
    assert len(branches) == expected
    for call, context in zip(search.call_args_list, ('야구선수', '기업인')):
        db, scoped, vector = call.args
        assert db is conn and scoped == {
            **params, 'mode': 'combined', 'q': f'{context} 김도영',
            'excluded_categories': ['경제'] if context == '야구선수' else ['스포츠'],
        }
        assert vector == scoped['q'] and call.kwargs == {'count_only': True}


def test_person_branch_links_preserve_share_conditions_and_omit_generic_keywords():
    params = engine.validate_params({'keywords': '김도영', 'date_from': '2026-05-01', 'publisher': '동아일보'})
    branches = [{'topic': '야구선수 김도영', 'count': 20}, {'topic': '기업인 김도영', 'count': 10}]
    values = {'ask': '김도영', 'sort': 'latest', 'within': '대표', '_resolved': True}
    nav = app.render_person_branches({'params': params, 'person_branches': branches}, values)
    assert '야구선수 김도영 20건' in nav and '기업인 김도영 10건' in nav and 'aria-current="page">전체' in nav
    links = [parse_qs(urlsplit(unescape(url)).query) for url in re.findall(r'href="([^"]+)"', nav)]
    common = {'kw': ['김도영'], 'sort': ['latest'], 'date_from': ['2026-05-01'],
              'publisher': ['동아일보'], 'within': ['대표']}
    assert links == [{**common, 'q': [branch['topic']]} for branch in branches] + [common]
    assert '전체' in app.render_person_branches({'params': dict(params, q='기업인 김도영')}, values)
    assert not app.render_person_branches({'params': params}, values)
    for term in ('삼성전자', '러브버그'):
        assert not app.render_person_branches({'params': dict(params, keywords=[term])}, values)


@pytest.mark.parametrize('topic, excluded', [
    ('기업인 김도영', ['스포츠']), ('김도영 CEO', ['스포츠']), ('가수 김도영', ['스포츠']),
    ('기아타이거즈 야구 순위', ['경제']), ('삼성전자', []), ('변호사 김도영', []),
    ('의원실 소식', []), ('기업인 대 야구 선수', []),
])
def test_fixed_context_exclusions(topic, excluded):
    assert engine.excluded_categories(topic) == excluded


@pytest.mark.parametrize(('topic', 'keywords', 'sport'), [
    ('국대 축구 불화설', [], '축구'), ('야구 국가대표팀', [], '야구'),
    ('농구 대표팀의 소식', [], '농구'), ('배구 선수 명단', ['대표팀'], '배구'),
])
def test_national_team_context_partitions_candidates_and_filters_stats(topic, keywords, sport):
    params = engine.validate_params({'q': topic, 'keywords': keywords})
    assert params['keywords'] == ['국가대표']
    assert engine.national_team_sports(topic, keywords) == [sport]
    assert engine.national_team_sports('국가대표 AI 애국가') == []
    condition, (other_sports, own_sport, nonsport) = engine.required_title_flag(params)
    assert own_sport == engine.SPORT_TITLE_PATTERNS[sport]
    assert own_sport not in other_sports and all(
        pattern in other_sports for key, pattern in engine.SPORT_TITLE_PATTERNS.items() if key != sport)
    assert "a.title !~* %s AND ((a.title ~* %s AND a.title !~* %s) OR EXISTS" in condition
    assert "='스포츠'" in condition
    candidates, values = engine.candidate_query(params, '[]', [1, 2])
    assert condition in candidates and 'PARTITION BY person_context_match' in candidates
    assert (other_sports, own_sport) in tuple(zip(values, values[1:]))
    stats, values = engine.stats_query(params['keywords'], params=params)
    assert condition in stats and 'ARRAY(SELECT article_id FROM dated)' in stats
    _, source_values = engine.keyword_source(params['keywords'], topic)
    assert stats.count('FROM context_matched') == 2
    assert values[len(source_values):][:3] == (other_sports, own_sport, nonsport)
    timeline, values = engine.keyword_timeline_query(params, '[]')
    assert timeline.count(condition) == 2 and timeline.count('%s') == len(values)


def test_llm_context_uses_only_fixed_categories_and_penalizes(monkeypatch):
    chat = Mock(return_value=({'keywords': [], 'q': '변호사 김도영', 'person_names': ['김도영'],
                              'person_category': '사회', 'required_terms': ['김도영'],
                              'supporting_terms': ['변호사']}, 24.0))
    monkeypatch.setattr(engine, 'chat_json', chat)
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: '')
    monkeypatch.setattr(engine, '_ask_cache', engine.OrderedDict())
    monkeypatch.setattr(engine, '_category_cache', engine.OrderedDict())
    result = engine.convert_question('변호사 김도영')
    assert result['keywords'] == ['김도영'] and result['target_category'] == '사회'
    assert result['q'] == '변호사 김도영' and result['llm_ms'] == 24.0
    assert chat.call_count == 1
    assert chat.call_args.args[2]['properties']['person_category']['enum'] == [None, *engine.MAJOR_CATEGORIES]
    chat.return_value = ({'name': '김도영', 'category': '법률'}, 24.0)
    assert engine.infer_person_context('노무사 김도영') is None
    chat.return_value = ({'name': '외부이름', 'category': '사회'}, 24.0)
    assert engine.infer_person_context('세무사 김도영') is None
    chat.side_effect = engine.LLMUnavailable('OpenAI 연결 안 됨')
    assert engine.infer_person_context('회계사 김도영') is None

    params = engine.validate_params({'keywords': '김도영', 'q': result['q']})
    sql, values = engine.candidate_query({**params, 'target_category': result['target_category']}, '[]', [1, 2])
    assert 'PARTITION BY category_excluded' not in sql
    assert 'score - 0.12 * category_mismatch::int' in sql and '<> ALL' in sql
    assert ['사회', '미분류'] in values and sql.count('%s') == len(values)

    params['target_category'] = result['target_category']
    sql, values = engine.keyword_timeline_query(params, '[]')
    assert 'score - 0.12 * category_mismatch::int' in sql
    assert 'ORDER BY rank_score DESC NULLS LAST' in sql and sql.count('%s') == len(values)
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []
    event = dict(grouped=False, group_id=1, date_to='2026-06-07', representative=dict(id=1, title='변호사 김도영'))
    engine.event_articles(conn, [event], params, '[]', timeline=True)
    sql, values = conn.execute.call_args.args
    assert ' - 0.12 * ' in sql and values[-1] == ['사회', '미분류'] and sql.count('%s') == len(values)
    engine.event_followups(conn, [event], params)
    sql, values = conn.execute.call_args.args
    assert sql.count('a.event_similarity - 0.12 * ') == 1 and values.count(['사회', '미분류']) == 1
    assert sql.count('%s') == len(values)


def test_timeline_fragment_uses_resolved_context_for_relevance_flow_and_reports(monkeypatch):
    topic = '기업인 김도영'
    params = engine.validate_params({'q': topic})
    rep = dict(id=1, title='제주개발공사 김도영 사장 지명', publisher='동아일보', url='')
    event = dict(group_id=1, grouped=True, date_from='2026-03-01', date_to='2026-03-01',
                 representative=rep, matches=[rep], publishers=['동아일보'], article_count=1,
                 summary='맥락 밖 묶음 요약: 김도영 시즌 첫 홈런')
    result = dict(params=params, excluded_categories=['스포츠'], events=[event])
    monkeypatch.setattr(app, 'handle_query', Mock(return_value=(result, 200)))
    lookup = Mock(return_value=[event])
    monkeypatch.setattr(engine, 'keyword_timeline_candidates', lookup)
    monkeypatch.setattr(engine, 'timeline_representative_vectors', lambda _: {(True, 1): [1., 0.]})
    monkeypatch.setattr(engine, 'query_embedding', lambda _: '[1,0]')
    monkeypatch.setattr(engine, 'timeline_centers', lambda *_: {})
    monkeypatch.setattr(engine, 'timeline_keywords', lambda *_: {})
    monkeypatch.setattr(engine, '_timeline_cache', engine.OrderedDict())
    chat = Mock(side_effect=[({'1': 2}, 1), ({'months': [], 'summary': ''}, 1)])
    monkeypatch.setattr(engine, 'chat_json', chat)
    reports = Mock(return_value=({}, {}))
    monkeypatch.setattr(app, 'timeline_articles', reports)

    html, status = app.handle_timeline(urlencode({'kw': '김도영', 'q': topic, 'fragment': '1'}))
    assert status == 200 and '<h2>기업인 김도영 · 2026.03 ~ 2026.03</h2>' in html
    assert rep['title'] in html and '홈런' not in html
    scoped = {**params, 'excluded_categories': ['스포츠']}
    assert lookup.call_args.args == (scoped,) and reports.call_args.args[1] == scoped
    assert chat.call_count == 2
    relevance, flow = [call.args[1] for call in chat.call_args_list]
    assert topic in relevance and flow['question'] == topic and '홈런' not in str((relevance, flow))
    condition, context_values = engine.context_filter(scoped)
    sql, values = engine.keyword_timeline_query(scoped, '[1,0]')
    assert sql.count(condition) == 2 and values[-2 - 2 * len(context_values):-2] == context_values * 2
    lookup.return_value = []
    html, status = app.handle_timeline(urlencode({'ask': topic, 'fragment': '1'}))
    assert status == 200 and '기업인 김도영 관련 사건이 없습니다' in html


def test_category_exclusion_does_not_pad_or_reintroduce_related_reports(monkeypatch, mock_search_queries):
    params = dict(engine.validate_params({'q': '기업인 김도영', 'publisher': '동아일보'}),
                  excluded_categories=['스포츠'])
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {1: True, 4: True})
    monkeypatch.setattr(engine, 'collect_core_stats', lambda *_: {'basis': '핵심 결과', 'monthly': []})
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [1, 2, 3, 4, 5])
    monkeypatch.setattr(engine, 'result_min_cos', lambda: .85)

    def candidate(ident, score, **flags):
        return dict(id=ident, group_id=10, published_date=f'2026-01-0{ident}', score=score,
                    rank_score=score, ranked_candidate_count=5) | flags

    def report(row, title, categories):
        return dict(id=row['id'], published_date=row['published_date'], title=title, categories=categories,
                    publisher='동아일보', url='https://example.com/news')

    mixed = candidate(1, .95, person_context_match=True)
    sport = candidate(2, .96, category_excluded=True)
    weak = candidate(3, .70)
    unclassified = candidate(4, .92, category_unclassified=True, person_context_match=True)
    misleading = candidate(5, .91, wrong_context=True, rank_score=.61)
    details = [report(mixed, '기업인 소식', ['경제', '스포츠']), report(sport, '야구 소식', ['스포츠']),
               report(unclassified, '분류 없이 일치한 기사', ['미분류'])]
    conn, queries = mock_search_queries
    queries.side_effect = [
        Mock(**{'fetchall.return_value': [mixed, sport, weak, unclassified, misleading]}),
        Mock(**{'fetchall.return_value': [
            dict(group_id=10, article_count=2, date_from=mixed['published_date'],
                 date_to=unclassified['published_date'], representative_id=2, publishers=['동아일보'])]}),
        Mock(**{'fetchall.return_value': details}),
        Mock(**{'fetchall.return_value': [dict(details[i], grouped=True, group_id=10) for i in (0, 2)]}),
    ]
    result = engine._search_db(conn, params, '[]')
    event, = result['events']
    assert event['representative']['id'] == 1 and event['latest_match'] == unclassified['published_date']
    assert {article['id'] for article in event['articles']} == {1, 4}
    assert [article['id'] for article in result['excluded_articles']] == [2]
    assert result['excluded_candidate_count'] == 2 and not result['result_filter_relaxed']
    for call in queries.call_args_list:
        sql, values = call.args
        assert sql.count('%s') == len(values)
    sql, values = queries.call_args_list[0].args
    assert 'PARTITION BY category_excluded' in sql and 'bool_and' in sql and ['스포츠'] in values
    assert "btrim(c.major)" in sql and "WHEN 'IT_과학' THEN 'IT·과학'" in sql
    for index in (1, 3):
        assert 'AND NOT COALESCE' in queries.call_args_list[index].args[0]

    html = app.render_page({'ask': '기업인 김도영', 'sort': 'latest'}, {
        'params': params, 'elapsed_ms': 0, **result,
    })
    before, after = html.split('<details id="other-results" class="panel"><summary>다른 김도영 기사 1건 (스포츠)</summary>')
    assert '기업인 김도영 관련 기사 1건' in before and '야구 소식' not in before
    assert 'data-latest="2026-01-04"' in before and '2026-01-01 · 최신 일치 2026-01-04' in before
    assert '야구 소식' in after


@pytest.mark.parametrize('topic, categories, has_title', [
    ('기업인 김도영', ['스포츠'], True), ('경영인 김도영', ['스포츠'], True),
    ('정치인 김도영', ['스포츠'], True), ('가수 김도영', ['스포츠'], False),
    ('삼성전자', [], False), ('기아타이거즈 야구 순위', [], False),
])
def test_stats_scope_preserves_search_ids_and_shares_context_sql(topic, categories, has_title):
    params = dict(engine.validate_params({'q': topic, 'date_from': '2026-02-01', 'publisher': '동아일보'}),
                  excluded_categories=engine.excluded_categories(topic))
    conn = Mock()
    months = [dict(month='2026-02', count=0, top_keywords=[])]
    conn.execute.return_value.fetchone.return_value = dict(monthly=months, article_ids=[1, 2])
    stats, ids = engine.collect_stats(conn, params)
    sql, values = conn.execute.call_args.args
    assert ids == [1, 2] and 'ARRAY(SELECT article_id FROM dated)' in sql
    assert sql.count('%s') == len(values) and ('2026-02-01', '동아일보') == values[2:4]
    assert stats['monthly'] == ([] if categories else months)
    assert ('직함 단서' in stats['basis']) == has_title
    if categories:
        condition, context_values = engine.context_filter({**params, 'excluded_categories': categories})
        category_sql, _ = engine.category_filter(params)
        assert category_sql in condition and condition in sql and context_values[0] == categories
        assert values[4:-1] == context_values and sql.count('FROM context_matched') == 2
        assert f'맥락({topic.split()[0]}) 적용 · 스포츠 분류 제외' in stats['basis']
    elif topic.startswith('기아타이거즈'):
        assert stats['aspects'] == ['야구', '순위']
        assert sql.count('FROM context_matched') == 2 and '맥락(' not in stats['basis']
    else:
        assert 'context_matched' not in sql and '맥락(' not in stats['basis']


@pytest.mark.parametrize('topic, keyword, aspects, samples', [
    ('SK하이닉스 실적', 'SK하이닉스', ['실적'],
     [('3분기 영업익', True), ('매출 발표', True), ('작년 연봉 공개', False), ('성과급 분기 지급', False)]),
    ('삼성전자 주가', '삼성전자', ['주가'],
     [('코스피 급락', True), ('주식 순매수', True), ('주식회사 출범', False)]),
    ('현대차 미국 관세', '현대차', ['미국', '관세'],
     [('미국의 관세를 피했다', True), ('미국 신규 공장', False), ('관세율 인상', False)]),
    ('손흥민 이적', '손흥민', ['이적'], [('임대이적했다', True), ('선발 출전', False)]),
])
def test_monthly_stats_applies_aspects_to_counts_and_keyword_baseline(topic, keyword, aspects, samples):
    params = engine.validate_params({'q': topic, 'keywords': [keyword], 'date_from': '2026-01-01'})
    filters = engine.stats_aspects(params)
    assert list(filters) == aspects
    for title, expected in samples:
        assert all(re.search(pattern, title, re.IGNORECASE) for pattern in filters.values()) == expected

    conn = Mock()
    months = [dict(month='2026-01', count=0, top_keywords=[])]
    conn.execute.return_value.fetchone.return_value = dict(monthly=months, article_ids=[1, 2])
    stats, ids = engine.collect_stats(conn, params)
    sql, values = conn.execute.call_args.args
    assert conn.execute.call_count == 1 and sql.count('%s') == len(values)
    assert ids == [1, 2] and 'ARRAY(SELECT article_id FROM dated)' in sql
    assert stats['aspects'] == aspects and stats['monthly'] == months
    assert '각 관점이 제목 또는 제공 키워드에 일치' in stats['basis']
    assert '주제(q)' not in stats['basis']
    assert sql.count('a.title ~* %s OR EXISTS') == sql.count('ak.keyword ~* %s') == len(aspects)
    assert sql.count('OFFSET 0\n            ))') == len(aspects)
    assert 'FROM context_matched GROUP BY month' in sql
    assert 'FROM context_matched d CROSS JOIN LATERAL' in sql
    assert 'FROM keyword_sums' in sql and 'sum(mention_sum) OVER (PARTITION BY keyword)' in sql
    for word, pattern in filters.items():
        if word == '실적':
            pattern = engine.EARNINGS_ASPECT_CUES
        assert values.count(pattern) == 2
    if '실적' in aspects:
        assert 'a.title !~* %s' in sql and 'ak.keyword !~* %s' in sql
        assert values.count(engine.EARNINGS_ADJACENT) == 2
    assert set(aspects).issubset(values[-1])
    assert f'관점 적용 ({" · ".join(aspects)})' in app.render_stats(stats)


@pytest.mark.parametrize('topic, keyword, category', [
    ('요즘 러브버그 관련 뉴스', '러브버그', None),
    ('기업인 김도영', '김도영', None),
    ('변호사 김도영', '김도영', '사회'),
])
def test_monthly_stats_omits_fillers_and_person_roles(topic, keyword, category):
    params = dict(engine.validate_params({'q': topic, 'keywords': [keyword]}), target_category=category)
    assert not engine.stats_aspects(params)
    sql, _ = engine.stats_query(params['keywords'], params=params)
    assert 'ak.keyword ~* %s' not in sql
    assert '관점 적용' not in app.render_stats(dict(basis='필수 키워드', monthly=[]))


@pytest.mark.parametrize('title, matches', [
    ('김도영 의원, 예산안 발의', True), ('전 장관 김도영, 총선 출마', True),
    ('민주당 후보 김도영, 선거 운동 시작', True), ('김도영 도지사, 정책 발표', True),
    ('김도영 시장, 시정 브리핑', True), ('김도영 서울시장이 발표했다', True),
    ('민주당 김도영, 정책 간담회 참석', True), ('박지원 의원 “KIA 김도영이 해냈다”', False),
    ('제주개발공사 김도영 신임 시장 취임', False),
    ('김도영 前 상무, 제주개발공사 사장 후보 지명', False),
    ('카카오 CA협의체 공동의장에 김도영', False), ('김도영 감독 시장 진출', False),
    ('김도영 시장조사 부문 신임 이사', False),
])
def test_political_title_evidence(title, matches):
    params = dict(engine.validate_params({'q': '정치인 김도영'}), excluded_categories=['스포츠'])
    _, (pattern,) = engine.person_title_flag(params)
    assert bool(re.search(pattern, title)) == matches


@pytest.mark.parametrize('match_exists', [False, True])
def test_political_results_only_count_context_matches(monkeypatch, match_exists, mock_search_queries):
    params = dict(engine.validate_params({'q': '정치인 김도영'}), excluded_categories=['스포츠'])
    titles = ['김도영 의원, 예산안 발의', '김도영 CTS기독교TV 사장', 'KIA 김도영, 홈런']
    details = [dict(id=i, title=title, publisher='동아일보', published_date='2026-01-01',
                    categories=[], url='https://example.com/news') for i, title in enumerate(titles, 1)]
    months = [dict(month='2026-01', count=1, top_keywords=[])] if match_exists else []
    stats = dict(basis='맥락(정치인) 적용 · 스포츠 분류 제외', monthly=months)
    monkeypatch.setattr(engine, 'find_core_articles', lambda *_: {1: True} if match_exists else {})
    monkeypatch.setattr(engine, 'collect_core_stats', lambda *_: stats)
    monkeypatch.setattr(engine, 'keyword_candidate_ids', lambda *_: [1, 2, 3])
    monkeypatch.setattr(engine, 'result_min_cos', lambda: .85)
    candidates = [dict(id=i, group_id=None, published_date='2026-01-01', rank_score=.9,
                       ranked_candidate_count=3, score=None if i == 1 else .9,
                       category_excluded=i == 3, person_context_match=i == 1) for i in (1, 2, 3)]
    visible_candidates = candidates if match_exists else candidates[1:]
    monkeypatch.setattr(engine, 'related_article_ids', lambda *_: [])
    conn, queries = mock_search_queries
    queries.side_effect = [
        Mock(**{'fetchall.return_value': visible_candidates}),
        Mock(**{'fetchall.return_value': details if match_exists else details[1:]}),
        Mock(**{'fetchall.return_value': [dict(details[0], grouped=False, group_id=1)]}),
    ]
    result = engine._search_db(conn, params, '[]')
    assert [e['representative']['id'] for e in result['events']] == ([1] if match_exists else [])
    assert [a['id'] for a in result['other_articles']] == [2]
    assert [a['id'] for a in result['excluded_articles']] == [3]
    sql, values = queries.call_args_list[0].args
    assert 'NOT category_excluded AND person_context_match' in sql and sql.count('%s') == len(values)
    page = app.render_page({'ask': params['q']}, {'params': params, 'elapsed_ms': 0, **result})
    before, after = page.split('<summary>다른 김도영 기사 2건</summary>')
    assert ('정치인 김도영 관련 기사 1건' in before) == match_exists
    assert ('정치인 김도영 기사를 찾지 못했습니다' in before) != match_exists
    assert ('정치인 김도영 관련 사건이 없습니다' in before) != match_exists
    assert ('집계할 기사가 없습니다.' in before) != match_exists
    assert ('id="timeline-slot"' in before) == match_exists
    assert titles[1] in after and titles[2] in after


@pytest.mark.parametrize('word', ['올림픽', 'AI', '2026', 'R&D', 'A"B'])
def test_monthly_keyword_guide_skips_fragments_and_omits_empty_example(word):
    monthly = [dict(month='2026-01', count=1, top_keywords=[
                   dict(keyword='U-', mention_sum=162, lift=6.5),
                   dict(keyword='대표…', mention_sum=25, lift=4)]),
               dict(month='2026-02', count=1, top_keywords=[
                   dict(keyword='팀', mention_sum=20, lift=3),
                   dict(keyword=word, mention_sum=1592, lift=7.5)])]
    html = app.render_stats(dict(basis='전체', monthly=monthly))
    header = html.split('<thead>', 1)[1].split('</thead>', 1)[0]
    label = escape(word)
    assert ('주요 키워드</span><span class="keyword-guide" title="그 달에 평소보다 유난히 많이 나온 단어 최대 4개'
            f' · 예: {label}(1,592, ×7.5) = 그 달 1,592번 언급, 평소의 7.5배'
            ' · 검색어와 흔한 단어는 뺌">평소보다 많이 나온 단어 (언급 수, 평소 대비 배수)</span>') in header
    table = html.split('<tbody>', 1)[1]
    assert f'{label}(1,592, ×7.5)' in table and '팀(20, ×3.0)' in table
    assert 'U-' not in html and '대표…' not in html
    assert '그 달에 평소(검색 기간 전체)' not in html
    empty = app.render_stats(dict(basis='전체', monthly=monthly[:1]))
    assert '예:' not in empty and '<td>—</td>' in empty


def test_monthly_keyword_frequency_fallback_and_lift_display():
    sql, values = engine.stats_query(['코스피'], params={'keywords': ['코스피']})
    assert '코스피' in values[-1]
    assert '(SELECT count(*) FROM monthly_counts) > 1' in sql
    assert 'ORDER BY mention_sum DESC, keyword COLLATE "C"' in sql
    assert 'NOT EXISTS (SELECT 1 FROM top_keywords t WHERE t.month=keyword_sums.month)' in sql
    assert 'FROM frequency_ranked WHERE rank <= 4' in sql
    fallback = [dict(keyword=word, mention_sum=count, lift=None) for word, count in
                [('증시', 12), ('상승', 8), ('투자', 5), ('시장', 2)]]
    html = app.render_stats(dict(basis='검색', monthly=[
        dict(month='2026-10', count=3, top_keywords=[dict(keyword='거래', mention_sum=4, lift=2.0)]),
        dict(month='2026-11', count=14, top_keywords=fallback),
    ]))
    assert '거래(4, ×2.0)' in html and '증시(12)' in html
    assert '상승(8)' in html and '투자(5)' in html and '시장(2)' in html
    assert '기준 비교 불가 또는 조건 미충족 · 많이 나온 순' in html
    assert '예: 거래(4, ×2.0)' in html


def test_timeline_keeps_each_event_inside_its_month_including_months_without_summary():
    titles = ['홍명보호 32강 실패', '대표팀 귀국', '홍명보 자진사퇴', '축구협회 압수수색']
    dates = ['2026-06-24', '2026-06-30', '2026-08-18', '2026-10-22']
    items = [dict(date_label=day, group_id=index, article_count=index,
                  representative=dict(title=title, published_date=day, publisher='동아일보'))
             for index, (day, title) in enumerate(zip(dates, titles), 1)]
    items[1].update(date_from=dates[1], date_to='2026-07-02')
    months = [dict(month='2026-06', text='대표팀의 월드컵 도전이 마무리됐다', source='AI')]
    timeline = dict(items=items, months=months, model='mock-model', llm_ms=1,
                    summary_status='통과', lead='국가대표팀 주요 사건을 정리했다.')
    panel = app.render_timeline(timeline, ['국가대표'])
    flow, after_flow = panel.split('</ul><p class="hint flow-notice">', 1)
    _, june, august, october = flow.split('<details class="flow-month-details">')
    assert '>6월</strong>' in june and '>흐름 요약</small>' in june and '(사건 2 · 보도 3건)' in june
    assert '>8월</strong>' in august and '>대표 제목</small>' in august and '>10월</strong>' in october
    for month, expected in ((june, titles[:2]), (august, titles[2:3]), (october, titles[3:])):
        summary, events = month.split('</summary>', 1)
        assert 'timeline-event' not in summary
        assert events.count('class="timeline-event"') == len(expected)
        assert events.count('동일 보도 보기') == events.count('후속 기사 보기') == len(expected)
        assert all((title in events) == (title in expected) for title in titles)
    assert 'timeline-event' not in after_flow and '펼쳐서 더보기' not in panel
    assert 'AI 요약 보기' in after_flow and '요약 검사: 통과' in after_flow

    single_month = app.render_timeline(dict(timeline, items=items[:2]), ['국가대표'])
    assert single_month.count('<details class="flow-month-details">') == 1
    assert single_month.count('class="timeline-event"') == 2


def test_long_question_keeps_model_subjects_instead_of_every_word():
    source = '요즘 반도체 주가가 많이 오르던데 삼성전자랑 SK하이닉스 중에 어디가 실적이 더 좋았는지 알려줘'
    raw = {'keywords': ['삼성전자', 'SK하이닉스', '실적'], 'required_terms': ['삼성전자', 'SK하이닉스', '실적'],
           'supporting_terms': ['반도체', '주가'], 'person_names': [], 'q': '삼성전자 SK하이닉스 실적 비교'}
    params = engine.validate_params({'q': raw['q'], 'keywords': raw['keywords']})
    result = engine.question_term_partition(raw, params, source)
    assert {'삼성전자', 'SK하이닉스', '실적'} <= set(result['required_terms'])
    assert not {'많이', '오르던데', '중에', '어디가', '좋았는지'} & set(result['required_terms'])


def test_foreign_question_uses_translated_model_terms():
    source = "What happened with the Korean president's visit to the US?"
    raw = {'keywords': ['대통령', '미국', '방문'], 'required_terms': ['한국', '대통령', '미국', '방문'],
           'supporting_terms': [], 'person_names': [], 'q': '한국 대통령 미국 방문'}
    params = engine.validate_params({'q': raw['q'], 'keywords': raw['keywords']})
    result = engine.question_term_partition(raw, params, source)
    assert result['required_terms'] == ['한국', '대통령', '미국']
    assert not {'What', 'happened', 'the'} & set(result['required_terms'])


@pytest.mark.parametrize(('ask', 'expected'), [('축구 빼고 야구 소식', '야구 소식'), ('삼성 말고 LG 스마트폰', 'LG 스마트폰'),
                                               ('민주당이 아닌 국민의힘 입장', '국민의힘 입장'), ('코로나 이외 감염병', '감염병'),
                                               ('정치 뉴스 말고 경제 뉴스', '경제 뉴스'), ('국내외 증시', '국내외 증시')])
def test_question_drops_excluded_topic(ask, expected):
    assert ' '.join(engine.QUESTION_EXCLUDED_TOPIC.sub(' ', ask).split()) == expected


def test_spaced_company_joins_when_joined_keyword_dominates(monkeypatch):
    counts = {'현대모비스': 1364, '현대': 5000, '모비스': 57, '네이버웹툰': 214, '네이버': 5000, '웹툰': 1889}
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {w: counts.get(w, 0) for w in words})
    assert engine.ground_query_term('현대모비스', '현대 모비스 농구') == '현대모비스'
    assert engine.ground_query_term('네이버웹툰', '네이버 웹툰 상장') == '네이버 웹툰'


@pytest.mark.parametrize(('ask', 'expected'), [
    ('작년 대비 올해 집값', '올해 집값'),
    ('작년보다 올해 관광객', '올해 관광객'),
    ('전년 동기 대비 영업이익', '영업이익'),
    ('작년 같은 기간 대비 매출', '매출'),
    ('올해와 작년 물가 비교', '올해 물가 비교'),
    ('다가오는 설 연휴', '설 연휴'),
    ('작년 이맘때 환율', '작년 이맘때 환율'),
    ('전주보다 광주 집값', '전주보다 광주 집값'),  # 전주는 도시 이름이기도 하다.
])
def test_period_baseline_is_not_search_period(ask, expected):
    stripped = engine.PERIOD_BASELINE.sub(lambda match: match[1] or ' ', ask)
    assert ' '.join(stripped.split()) == expected


def test_few_recent_days_and_announced_modifier_are_normalized():
    assert engine.FEW_RECENT_DAYS.sub('최근 일주일', '요 며칠 미세먼지') == '최근 일주일 미세먼지'
    assert engine.FEW_RECENT_DAYS.sub('최근 일주일', '며칠 전 화재') == '최근 일주일 화재'
    assert engine.NATIVE_DAYS_AGO.sub(r'최근 \1', '열흘 전 지진') == '최근 열흘 지진'
    assert engine.DURATION_PHRASE.sub(' ', '10년 만의 한파').split() == ['한파']
    assert engine.DURATION_PHRASE.sub(' ', '사흘 동안 폭설').split() == ['폭설']
    assert engine.DURATION_PHRASE.sub(' ', '만에 하나 사고') == '만에 하나 사고'
    assert engine.DURATION_PHRASE.sub(' ', '지난 나흘 동안 증시') == '지난 나흘 동안 증시'
    for ask, rest in [('반년 만에 반등', ['반등']), ('오랜만에 흑자', ['흑자']),
                      ('보름 넘게 이어진 장마', ['이어진', '장마']), ('하루 만에 철회', ['철회'])]:
        assert engine.DURATION_PHRASE.sub(' ', ask).split() == rest
    assert engine.ANNOUNCED_MODIFIER.sub('나온', '어제 발표된 정책') == '어제 나온 정책'
    assert engine.ANNOUNCED_MODIFIER.sub('나온', '발표회 일정') == '발표회 일정'


def test_spaced_special_self_governing_province_is_joined():
    assert engine.SPACED_SPECIAL_PROVINCE.sub(r'\1특별자치도', '강원도 특별자치도 출범') == '강원특별자치도 출범'


def test_short_this_year_early_is_normalized():
    assert engine.THIS_YEAR_EARLY.sub('올해 초', '올 초 독감 올초 유행') == '올해 초 독감 올해 초 유행'
    assert engine.THIS_YEAR_EARLY.sub('올해 초', '올초기 대응') == '올초기 대응'


def test_short_period_words_are_normalized():
    assert engine.THIS_YEAR_SO_FAR.sub('올해 들어', '올 들어 수출') == '올해 들어 수출'
    assert engine.THIS_MONTH_SHORT.sub('이번 달', '이달 초 폭설') == '이번 달 초 폭설'
    assert engine.THIS_MONTH_SHORT.sub('이번 달', '이달의 소녀') == '이달의 소녀'
    assert engine.normalize_period_words('3개월간 금리') == '최근 3개월 금리'
    assert engine.normalize_period_words('지난 3개월간 금리') == '지난 3개월간 금리'
    assert engine.normalize_period_words('1년 새 집값 반년간 전세') == '최근 1년 집값 최근 6개월 전세'
    assert engine.normalize_period_words('2025년 새 정부') == '2025년 새 정부'
    assert engine.normalize_period_words('어제오늘 증시') == '최근 2일 증시'
    assert engine.normalize_period_words('어젯밤 화재 오늘 아침 사고') == '어제 화재 오늘 사고'


def test_snow_weather_word_maps_to_heavy_snow():
    assert engine.SNOWFALL.sub('폭설', '눈 언제 와') == '폭설 언제 와'
    assert engine.SNOWFALL.sub('폭설', '눈이 내려') == '폭설 내려'
    assert engine.SNOWFALL.sub('폭설', '눈 건강') == '눈 건강'
    assert engine.SNOWFALL.sub('폭설', '첫눈 오는 날') == '첫눈 오는 날'
    assert engine.STRONG_WIND.sub('강풍', '바람 세게 분대') == '강풍 세게 분대'
    assert engine.STRONG_WIND.sub('강풍', '한류 바람 분다') == '한류 바람 분다'
    hot_cold = lambda ask: engine.HOT_COLD.sub(lambda m: '폭염' if m[1] else '한파', ask)
    assert hot_cold('올해 여름 얼마나 더웠어') == '올해 여름 얼마나 폭염'
    assert hot_cold('왜 이렇게 추워?') == '왜 이렇게 한파?'
    assert hot_cold('이번 겨울 춥대') == '이번 겨울 한파'
    assert hot_cold('더운 나라 여행') == '더운 나라 여행'
    assert hot_cold('추위 대비') == '추위 대비'
    amp = lambda ask: engine.AMP_ACRONYM.sub(lambda m: m[0].upper(), ask)
    assert amp('m&a 대형') == 'M&A 대형'
    assert amp('r&d 투자') == 'R&D 투자'
    assert amp('AT&T') == 'AT&T'
    gtx = lambda ask: engine.GTX_LINE.sub(lambda m: 'GTX-' + m[1].upper(), ask)
    assert gtx('GTX B노선 착공') == 'GTX-B 착공'
    assert gtx('gtx-c 노선') == 'GTX-C'
    assert gtx('GTX 요금') == 'GTX 요금'
    assert engine.HIDDEN_CAMERA.sub('몰카', '몰래 카메라 설치') == '몰카 설치'
    assert engine.SPACED_PRICE.sub(' 가격', '달걀 값 올랐어?') == '달걀 가격 올랐어?'
    assert engine.SPACED_PRICE.sub(' 가격', '값싼 항공권') == '값싼 항공권'
    assert engine.SHORT_SPACED_PRICE.sub(r'\1값', '금 값 최고') == '금값 최고'


def test_registered_alias_is_not_predicate():
    assert not engine.adverb_or_predicate('감')
    assert engine.inflected_term_stem('감') == '감'


def test_spaced_registered_company_is_joined_in_source_partition():
    raw = {'keywords': ['한국투자증권'], 'required_terms': ['한국투자증권'], 'supporting_terms': []}
    partition = engine.source_question_partition('한국 투자증권', {}, engine.question_nouns('한국 투자증권'), raw, [])
    assert partition is None or partition[0] == ['한국투자증권']


def test_model_term_ending_in_in_is_not_adnominal_modifier():
    raw = {'keywords': ['스테이블코인', '규제'], 'required_terms': ['스테이블코인', '규제'], 'supporting_terms': []}
    partition = engine.source_question_partition('스테이블코인 규제', {}, engine.question_nouns('스테이블코인 규제'), raw, [])
    assert partition is None or '스테이블코인' in partition[0]


def test_bare_donga_means_donga_ilbo():
    assert engine.split_question_publisher('동아 부동산 기사') == ('부동산 기사', '동아일보')
    assert engine.split_question_publisher('동아시아 정세')[1] is None


def test_single_latin_letter_is_not_question_subject():
    assert not engine.has_question_subject('a')
    assert engine.news_digest_category('사건사고') == '사회'


def test_spaced_foreign_person_name_stays_whole():
    source = '엔비디아 젠슨 황 방한'
    raw = {'keywords': ['엔비디아', '젠슨 황', '방한'], 'required_terms': ['엔비디아', '젠슨 황', '방한'],
           'supporting_terms': [], 'person_names': ['젠슨 황'], 'q': source}
    result = engine.question_term_partition(raw, {'keywords': ['엔비디아', '젠슨'], 'q': source}, source)
    assert '젠슨' not in result['required_terms']
    assert '젠슨 황' in result['required_terms'] and '방한' in result['required_terms']
    assert result['person_names'] == ['젠슨 황']


def test_spaced_foreign_person_name_uses_surname_when_title_form_is_short():
    source = '일론 머스크 테슬라 보상안'
    raw = {'keywords': [], 'required_terms': ['일론 머스크', '테슬라', '보상안'], 'supporting_terms': [],
           'person_names': ['일론 머스크'], 'q': source}
    result = engine.question_term_partition(raw, {'keywords': ['일론'], 'q': source}, source)
    assert result['required_terms'] == ['머스크', '테슬라', '보상안']


def test_split_foreign_person_name_drops_given_name():
    source = '도널드 트럼프 관세'
    raw = {'keywords': ['도널드', '트럼프', '관세'], 'required_terms': ['도널드', '트럼프', '관세'],
           'supporting_terms': [], 'person_names': ['도널드 트럼프'], 'q': source}
    result = engine.question_term_partition(raw, {'keywords': raw['keywords'], 'q': source}, source)
    assert result['required_terms'] == ['트럼프', '관세']


@pytest.mark.parametrize(('source', 'required', 'office'), [
    ('민주당 원내대표 선거', ['민주당', '선거'], '원내대표'),
    ('국회의장 선출', ['선출'], '국회의장'),
    ('교육감 선거', ['선거'], '교육감'),
])
def test_question_recovers_unqualified_office_as_evidence(source, required, office):
    raw = {'keywords': required, 'q': source, 'required_terms': required, 'supporting_terms': []}
    result = engine.question_term_partition(raw, {'keywords': required, 'q': source}, source)
    assert set(required) <= set(result['required_terms'])
    assert office in result['required_terms'] + result['supporting_terms']
    assert result['person_names'] == []


@pytest.mark.parametrize(('source', 'person', 'office', 'action'), [
    ('이재명 대통령 방미', '이재명', '대통령', '방미'),
    ('김철수 대표 선출', '김철수', '대표', '선출'),
])
def test_persons_title_does_not_become_required(source, person, office, action):
    raw = {'keywords': [person, office, action], 'q': source, 'required_terms': [person, office, action],
           'supporting_terms': [], 'person_names': [person]}
    result = engine.question_term_partition(raw, {'keywords': [person, action], 'q': source}, source)
    assert result['required_terms'] == [person, action]
    assert office not in engine.core_terms({**result, 'q': source, 'keywords': [person, action]})


@pytest.mark.parametrize(('ask', 'expected'), [
    ('한겨레가 쓴 노동 기사', '한겨레가 노동'),
    ('동아일보 12월 기사 중 부동산', '동아일보 12월 부동산'),
    ('조선일보에 실린 금리 기사', '조선일보에 금리'),
])
def test_question_drops_article_meta_words(ask, expected):
    cleaned = engine.QUESTION_ARTICLE_SUBSET.sub(' ', engine.QUESTION_REPORTING_VERB.sub(' ', ask))
    assert ' '.join(engine.QUESTION_ARTICLE_REQUEST.sub(' ', cleaned).split()) == expected


def test_unknown_word_keeps_final_i_when_keyword_uses_it(monkeypatch):
    engine.keeps_final_i.cache_clear()
    counts = {'부린이': 2, '부린': 2, '한국은행이': 0, '한국은행': 900}
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {w: counts.get(w, 0) for w in words})
    try:
        assert engine.keeps_final_i('부린이', '부린')
        assert not engine.keeps_final_i('한국은행이', '한국은행')
    finally:
        engine.keeps_final_i.cache_clear()


@pytest.mark.parametrize(('word', 'title'), [('폭락', '2차전지株 급락'), ('폭등', '방산주 급등')])
def test_extreme_price_direction_matches_milder_titles(word, title):
    assert re.search(engine.CORE_CUES[word], title)


@pytest.mark.parametrize(('ask', 'years'), [('의대 정원 동결 2027', ['2027']), ('2030년 탄소중립', ['2030'])])
def test_future_year_stays_as_supporting_term(monkeypatch, ask, years):
    monkeypatch.setattr(engine, 'convert_question_topic',
                        lambda topic, today: {'q': topic, 'required_terms': ['의대'], 'supporting_terms': []})
    result = engine.convert_question(ask, date(2026, 12, 8))
    assert result['supporting_terms'] == years


def test_year_with_do_suffix_is_normalized(monkeypatch):
    seen = []
    monkeypatch.setattr(engine, 'convert_question_topic',
                        lambda topic, today: seen.append(topic) or {'q': topic, 'supporting_terms': []})
    engine.convert_question('2025년도 의대 정원', date(2026, 12, 8))
    assert seen == ['2025년 의대 정원']


def test_sparse_required_terms_drop_context_that_blocks_overlap(monkeypatch):
    overlap = {('배달의민족', '수수료', '인상'): 9}
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: overlap.get(words, len(words) < 4 and 1 or 0))
    required = ['배달의민족', '수수료', '인상', '자영업자', '반발']
    assert engine.sparse_required_demotions(required, {'배달의민족'}) == {'자영업자', '반발'}
    overlap[tuple(required)] = 5
    assert engine.sparse_required_demotions(required, {'배달의민족'}) == set()


def test_three_terms_without_overlap_keep_the_most_overlapping_pair(monkeypatch):
    overlap = {('응급실', '뺑뺑이'): 50, ('의료대란', '응급실'): 5}
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: overlap.get(words, 0))
    assert engine.sparse_required_demotions(['의료대란', '응급실', '뺑뺑이'], set(), floor=2, minimum=1) == {'의료대란'}


@pytest.mark.parametrize('ask', ['가장 많이 보도된 사건', '제일 많이 나온 뉴스'])
def test_most_reported_request_becomes_overview(ask):
    assert engine.QUESTION_MOST_REPORTED.sub('주요', ask).startswith('주요 ')


@pytest.mark.parametrize(('word', 'stem'), [
    ('반등했나', '반등'), ('인하될까', '인하'), ('올렸어', None), ('끝나', None), ('반등', '반등'), ('LG', 'LG'), ('전세사기', '전세사기'),
])
def test_inflected_required_term_is_reduced_to_noun(monkeypatch, word, stem):
    engine.inflected_term_stem.cache_clear()
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {'사면': 2000}.get(words[0]) and {'사면': 2000} or {})
    try:
        assert engine.inflected_term_stem(word) == stem
        assert engine.inflected_term_stem('사면') == '사면'
    finally:
        engine.inflected_term_stem.cache_clear()


def test_joined_company_name_keeps_other_question_terms(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 5)
    source = '네이버 웹툰 미국 상장'
    params = {'q': source, 'keywords': ['네이버웹툰', '미국상장']}
    raw = {'required_terms': ['네이버웹툰', '미국', '상장'], 'supporting_terms': [], 'keywords': ['네이버웹툰', '미국상장']}
    required = engine.question_term_partition(raw, params, source)['required_terms']
    assert {'네이버', '웹툰', '상장'} <= set(required)


def test_model_supporting_rare_word_without_overlap_stays_supporting(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 0)
    source = '부린이 청약'
    params = {'q': source, 'keywords': ['청약']}
    raw = {'required_terms': ['청약'], 'supporting_terms': ['부린이']}
    partition = engine.question_term_partition(raw, params, source)
    assert partition['required_terms'] == ['청약']
    assert '부린이' in partition['supporting_terms']


def test_incident_compound_matches_either_word():
    assert {'사건', '사고'} <= set(engine.core_keyword_forms('사건사고'))


def test_after_marker_word_moves_to_supporting_when_terms_rarely_overlap(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 2 if len(words) == 3 else 50)
    source = '한강 노벨문학상 이후 출판계'
    params = {'q': source, 'keywords': ['한강', '노벨문학상', '출판계']}
    raw = {'required_terms': ['한강', '노벨문학상', '출판계'], 'supporting_terms': []}
    partition = engine.question_term_partition(raw, params, source)
    assert partition['required_terms'] == ['한강', '출판계']
    assert '노벨문학상' in partition['supporting_terms']


def test_biggest_news_superlative_is_digest_request():
    assert engine.QUESTION_BIGGEST_NEWS.sub('주요', '올해 가장 큰 사건사고') == '올해 주요 사건사고'
    assert engine.QUESTION_BIGGEST_NEWS.sub('주요', '가장 큰 피해') == '가장 큰 피해'


def test_long_digest_uses_grouped_events_and_count_only_stats():
    wide = {'mode': 'digest', 'date_from': '2026-01-01', 'date_to': '2026-12-09'}
    assert engine.wide_digest(wide)
    assert not engine.wide_digest({**wide, 'date_from': '2026-11-01', 'date_to': '2026-11-30'})
    assert not engine.wide_digest({**wide, 'mode': 'topic'})
    sql, _ = engine.candidate_query({**wide, 'q': '주요 뉴스', 'keywords': [], 'publisher': None}, None)
    assert 'top_groups' in sql


def test_undated_most_reported_category_is_recent_digest(monkeypatch):
    monkeypatch.setattr(engine, 'chat_json', Mock(side_effect=AssertionError('요약 요청은 모델 없이 처리')))
    result = engine.convert_question('가장 많이 보도된 정치 뉴스', date(2026, 12, 9))
    assert (result['keywords'], result['required_terms']) == ([], [])
    assert (result['date_from'], result['date_to']) == ('2026-11-10', '2026-12-09')


@pytest.mark.parametrize(('question', 'period'), [
    ('올 가을 독감 유행', ('2026-09-01', '2026-11-30')),
    ('작년 여름 폭염 피해', ('2025-06-01', '2025-08-31')),
    ('2025년 겨울 한파', ('2025-12-01', '2026-02-28')),
    ('올 겨울 난방비 인상', ('2026-09-01', '2026-12-09')),
])
def test_relative_year_season_is_three_month_period(question, period):
    assert engine.explicit_question_period(question, date(2026, 12, 9)) == period


def test_recent_digest_accepts_recent_cue(monkeypatch):
    monkeypatch.setattr(engine, 'chat_json', Mock(side_effect=AssertionError('요약 요청은 모델 없이 처리')))
    result = engine.convert_question('요즘 가장 화제가 된 뉴스', date(2026, 12, 9))
    assert (result['keywords'], result['date_from']) == ([], '2026-11-10')


def test_season_word_does_not_block_digest_category():
    assert engine.news_digest_category('여름 주요 사건') is not None


def test_frequent_keyword_compound_is_not_split(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, limit=5: 50)
    assert engine.split_question_compounds('중대재해처벌법 적용 사례') == '중대재해처벌법 적용 사례'


@pytest.mark.parametrize(('question', 'period'), [
    ('지난 여름 주요 뉴스', ('2026-06-01', '2026-08-31')),
    ('지난 겨울 한파', ('2025-12-01', '2026-02-28')),
])
def test_last_season_is_latest_finished_season(question, period):
    assert engine.explicit_question_period(question, date(2026, 12, 9)) == period


def test_political_role_without_name_stays_required():
    assert '국회의원' not in engine.PERSON_CONTEXT_WORDS - engine.POLITICAL_CONTEXT_WORDS


def test_two_char_common_noun_after_role_is_not_person():
    assert engine.fixed_person_name('배우 사망') is None
    assert engine.news_digest_category('주요 IT 뉴스') == 'IT·과학'


def test_sparse_demotion_prefers_generic_word(monkeypatch):
    overlap = {('AI', '디지털교과서'): 40, ('AI', '철회'): 127}
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: overlap.get(words, 0))
    monkeypatch.setattr(engine, 'keyword_frequencies',
                        lambda words, timeout_ms=0: {'AI': 50001, '디지털교과서': 49, '철회': 5441})
    assert engine.sparse_required_demotions(['AI', '디지털교과서', '철회'], {'AI'}, floor=2, minimum=1) == {'철회'}


def test_greetings_have_no_subject_and_cjk_questions_do():
    assert not engine.has_question_subject('안녕하세요') and not engine.has_question_subject('도와줘')
    assert engine.has_question_subject('안녕하세요 삼성전자 주가')
    assert engine.has_question_subject('韓国 大統領') and engine.has_question_subject('三星电子 股价')
    assert not engine.has_question_subject('hello') and not engine.has_question_subject('Thank you!')
    assert engine.MIXED_ENGLISH_WORD.search('이재명 tariff') and not engine.MIXED_ENGLISH_WORD.search('삼성 HBM')


def test_keyword_inflected_like_predicate_stays_required(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {w: 2000 for w in words if w == '사면'})
    assert not engine.adverb_or_predicate('사면')
    assert engine.normalize_required_terms(['조국', '사면'], [], '조국 사면') == ['조국', '사면']


def test_three_terms_with_single_overlap_drop_generic_word(monkeypatch):
    overlap = {('춘천', '레고랜드', '사태'): 1, ('춘천', '레고랜드'): 50, ('레고랜드', '사태'): 37, ('춘천', '사태'): 500}
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: overlap.get(words, 0))
    monkeypatch.setattr(engine, 'keyword_frequencies',
                        lambda words, timeout_ms=0: {'춘천': 4096, '레고랜드': 227, '사태': 5000})
    raw = {'keywords': ['춘천', '레고랜드', '사태'], 'required_terms': ['춘천', '레고랜드', '사태'],
           'supporting_terms': [], 'subject_names': []}
    result = engine.question_term_partition(raw, {'keywords': [], 'q': '춘천 레고랜드 사태'}, '춘천 레고랜드 사태')
    assert '레고랜드' in result['required_terms'] and len(result['required_terms']) == 2


def test_dated_two_terms_drop_trailing_context_when_sparse(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 50)
    counts = {('한파', '특보'): 1, ('한파',): 10}
    monkeypatch.setattr(engine, 'keyword_cooccurrence_in_range', lambda words, start, end, **_: counts.get(words, 0))
    raw = {'keywords': ['한파'], 'required_terms': ['한파', '특보'], 'supporting_terms': [], 'subject_names': []}
    params = {'keywords': [], 'q': '이번 주 한파 특보', 'date_from': '2026-12-07', 'date_to': '2026-12-11'}
    result = engine.question_term_partition(raw, params, '이번 주 한파 특보')
    assert result['required_terms'] == ['한파'] and '특보' in result['supporting_terms']
    counts[('한파', '특보')] = 3
    engine_result = engine.question_term_partition(raw, params, '이번 주 한파 특보')
    assert engine_result['required_terms'] == ['한파', '특보']


def test_lone_season_word_becomes_required(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 50)
    raw = {'keywords': [], 'required_terms': ['이벤트'], 'supporting_terms': ['연말'], 'subject_names': []}
    result = engine.question_term_partition(raw, {'keywords': [], 'q': '연말 이벤트'}, '연말 이벤트')
    assert result['required_terms'] == ['이벤트', '연말']


def test_stock_price_aspect_needs_word_start():
    pattern = engine.TOPIC_ASPECTS['주가']
    assert not re.search(pattern, '호주가 옳았다') and not re.search(pattern, '자사주가 늘었다')
    assert re.search(pattern, '쿠팡 주가 하락')


def test_country_initial_is_not_required(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 5)
    raw = {'keywords': ['한화오션', '미해군'], 'required_terms': ['한화오션', '미', '해군'],
           'supporting_terms': [], 'subject_names': ['한화오션', '미 해군']}
    result = engine.question_term_partition(raw, {'keywords': [], 'q': '한화오션 미 해군'}, '한화오션 미 해군')
    assert result['required_terms'] == ['한화오션', '해군']


def test_oil_price_cue_skips_reason_word():
    pattern = engine.term_title_pattern('유가')
    assert not re.search(pattern, '다시 그림을 그릴 이유가 됐죠') and not re.search(pattern, '마음의 여유가 없다')
    assert not re.search(pattern, '이태원 유가족 기자회견') and not re.search(pattern, '유가증권시장 상장')
    assert re.search(pattern, '국제유가 급등') and re.search(pattern, '고유가 시대')


def test_cue_patterns_skip_unrelated_compounds():
    cues = engine.CORE_CUES
    for word, title in (('코스', '증시 롤러코스터'), ('코스', '홀로코스트 추모'), ('코스', '코스닥 급등'),
                        ('이적', '일반이적 혐의'), ('유가', '정보 공유가 늘었다')):
        assert not re.search(cues[word], title), (word, title)
    assert re.search(cues['코스'], '가을 산책 코스') and re.search(cues['이적'], '손흥민 이적')


def test_question_words_and_plurals():
    assert engine.pronoun_led('뭐가') and engine.pronoun_led('거야') and engine.pronoun_led('언제부터')
    assert not engine.pronoun_led('환율') and not engine.pronoun_led('대책')
    assert ('의사들이', '의사', False) in engine.question_nouns('의사들이 파업')
    assert not any(word == '거야' for _, word, _ in engine.question_nouns('왜 환율이 오르는 거야'))
    assert engine.ground_query_term('교사', '교사들 시위') == '교사'
    assert re.search(engine.title_entity_pattern(('교사',), ignore_spacing=True), '교사들, 거리로')


def test_verb_form_action_nouns():
    assert ('파업하는', '파업', False) in engine.question_nouns('의사들이 파업하는 이유')
    assert ('인상된', '인상', False) in engine.question_nouns('금리 인상된 이후')
    assert engine.ground_query_term('투자', '삼성 반도체 투자한 곳') == '투자'
    assert engine.fixed_person_name('배우 은퇴했다') is None


def test_predicate_words_not_source_targets():
    for word in ('늘어난', '어려운', '들어'):
        assert engine.question_tokens(word)[0].tag.startswith('V')
    assert not engine.question_tokens('층간소음')[0].tag.startswith('V')


def test_low_cost_carrier_and_fruit_price_aliases():
    assert 'LCC' in engine.CORE_KEYWORD_ALIASES['저가항공']
    assert engine.QUERY_COMPOUND_ALIASES['저가항공'][0] == '저가 항공'
    assert '사과 값' in engine.QUERY_COMPOUND_ALIASES['사과값']


def test_railway_is_not_season_word():
    assert engine.web_word_forms('철도') == {'철도'}
    assert engine.without_query_context('철도') == '철도'
    assert engine.without_query_context('여름 철') == '여름'
    assert engine.QUERY_COMPOUND_ALIASES['전기차'] == ('전기 차',)
    assert '주 52시간' in engine.QUERY_COMPOUND_ALIASES['주52시간']
    assert engine.QUERY_COMPOUND_ALIASES['대만해협'] == ('대만 해협',)
    assert engine.QUERY_COMPOUND_ALIASES['직접고용'] == ('직접 고용',)


def test_adverb_is_not_specific_term():
    assert [token.tag for token in engine.question_tokens('설마')] == ['MAG']


def test_source_partition_keeps_model_target_when_trimming():
    source = '나이 든 부모님 요양원 비용'
    raw = {'required_terms': ['요양원', '비용'], 'supporting_terms': ['나이 든', '부모님'], 'keywords': ['요양원', '비용']}
    result = engine.source_question_partition(source, {}, engine.question_nouns(source), raw, [])
    assert result and result[0][0] == '요양원' and '나이' not in result[0]


def test_colloquial_fillers_dropped():
    assert {'요새', '얘기'} <= engine.TOPIC_FILLER


def test_adverbs_and_predicates_are_not_terms():
    assert engine.adverb_or_predicate('솔직히') and engine.adverb_or_predicate('그래서')
    assert engine.adverb_or_predicate('받을')
    assert not engine.adverb_or_predicate('국민연금') and not engine.adverb_or_predicate('은퇴')


def test_earnings_title_scan_splits_lookahead():
    pattern = engine.TOPIC_ASPECTS['실적']
    sql, values = engine.title_scan_check('실적', pattern)
    assert '!~*' in sql
    cue, excluded = values
    assert re.search(cue, '삼성전자 영업이익 급증') and re.search(excluded, '성과급 잔치')
    assert not cue.startswith('^(?!')


def test_proper_noun_ending_like_particle_is_kept():
    stems = {surface: noun for surface, noun, _ in engine.question_nouns('김정은 방러')}
    assert stems['김정은'] == '김정은'
    assert {surface: noun for surface, noun, _ in engine.question_nouns('서울은 추워')}['서울은'] == '서울'
    assert '신고' not in {noun for _, noun, _ in engine.question_nouns('강남 아파트 신고가')}


def test_surname_split_as_determiner_is_joined():
    nouns = {surface: noun for surface, noun, _ in engine.question_nouns('한동훈은 뭐 하고 있어')}
    assert nouns['한동훈은'] == '한동훈'
    assert '한' not in {noun for _, noun, _ in engine.question_nouns('한 사람')}


def test_person_role_question_strips_particle():
    assert engine.fixed_person_name('진종오는 국회의원') == '진종오'
    assert engine.fixed_person_name('진종오 국회의원') == '진종오'


def test_ongoing_season_period():
    from datetime import date
    assert engine.explicit_question_period('이번 겨울 한파 언제까지', date(2026, 12, 10)) == ('2026-09-01', '2026-12-10')
    assert engine.explicit_question_period('이번 겨울 한파', date(2027, 1, 15)) == ('2026-09-01', '2027-01-15')
    assert engine.explicit_question_period('올여름 휴가', date(2026, 4, 10)) is None
    assert engine.explicit_question_period('작년 겨울 폭설', date(2026, 12, 10)) == ('2025-12-01', '2026-02-28')


def test_fragment_of_another_required_term_is_dropped(monkeypatch):
    monkeypatch.setattr(engine, 'ground_query_term', lambda word, source, names: word)
    assert engine.normalize_required_terms(['에코프로', '주가', '에코프'], [], '에코프로 주가') == ['에코프로', '주가']
    assert engine.normalize_required_terms(['반도체', '반도체법'], [], '반도체 수출과 반도체법') == ['반도체', '반도체법']


def test_treaty_and_tax_aliases():
    assert engine.standardize_question('파리 기후협약 탈퇴') == '파리협정 탈퇴'
    assert engine.standardize_question('EU 탄소국경세') == 'EU 탄소국경조정제도'
    assert 'CBAM' in engine.CORE_KEYWORD_ALIASES['탄소국경조정제도']


def test_four_syllable_noun_compound_is_split(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, limit=50: 50 if words == ('기준금리',) else 0)
    assert engine.split_question_compounds('TSMC 미국공장') == 'TSMC 미국 공장'
    assert engine.split_question_compounds('전세사기') == '전세사기'
    assert engine.split_question_compounds('기준금리') == '기준금리'


def test_broad_question_keeps_field_after_places():
    raw = {'required_terms': ['미국', '중국', '반도체', '갈등'], 'supporting_terms': []}
    source = '미국 중국 반도체 갈등'
    required, supporting = engine.source_question_partition(source, {}, engine.question_nouns(source), raw, [])
    assert required[:3] == ['미국', '중국', '반도체'] and '갈등' in supporting


def test_glued_publisher_name_is_split():
    assert engine.split_question_publisher('동아일보스포츠뉴스') == ('스포츠뉴스', '동아일보')
    assert engine.split_question_publisher('중앙일보부동산') == ('부동산', '중앙일보')
    assert engine.split_question_publisher('동아일보에서 반도체') == ('반도체', '동아일보')


def test_model_piece_of_glued_nouns_is_grounded(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, limit=50: 50 if words == ('반도체법',) else 0)
    assert engine.glued_noun_part('스포츠', '스포츠뉴스')
    assert engine.glued_noun_part('서울', '서울집값 급등')
    assert not engine.glued_noun_part('반도체', '반도체법 통과')
    assert engine.normalize_required_terms(['서울', '집값', '서울집값'], [], '서울집값 급등') == ['서울', '집값']


def test_glued_piece_with_prefix_or_number(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, limit=50: 0)
    assert engine.glued_noun_part('저출산', '저출산대책발표')
    assert engine.glued_noun_part('코스피', '코스피3000돌파')
    assert not engine.glued_noun_part('출산대', '저출산대책발표')


def test_more_spacing_mistakes(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, limit=50: 0)
    assert engine.glued_noun_part('금값', '요즘금값왜올라')
    assert engine.glued_noun_part('손흥민', '손흥민골넣었어')
    assert engine.glued_noun_part('반도체', 'AI반도체수출')
    assert not engine.glued_noun_part('넣었', '손흥민골넣었어')
    assert engine.adverb_or_predicate('에서')
    assert engine.ground_query_term('코스피', '코 스피 하락') == '코스피'


def test_split_syllable_fragment_becomes_word():
    assert engine.normalize_required_terms(['지지율', '통령'], ['대통령'], '대 통령 지지율')[:2] == ['지지율', '대통령']


@pytest.mark.parametrize(('text', 'expected'), [
    ('이영빈', '이영빈'), ('이영빈 근황', '이영빈 근황'), ('이 사건 알려줘', '사건 알려줘'),
    ('요즘 뭐가 이슈야?', '요즘 이슈야?'), ('그사람 누구', ''),
])
def test_name_starting_with_deictic_syllable_is_kept(text, expected):
    assert engine.without_question_deictics(text) == expected


def test_team_suffix_reduces_only_result_words():
    # 기사에는 '우승팀'보다 '우승'이 쓰인다. '대표팀'·'상대팀'은 그대로 둔다.
    assert [engine.team_term_stem(w) for w in ('우승팀', '준우승팀', '대표팀', '상대팀')] == ['우승', '준우승', '대표팀', '상대팀']
    # 줄인 '우승'은 질문의 '우승팀'을 근거로 필수어에 남는다.
    assert engine.normalize_required_terms(['한국시리즈', '우승'], [], '한국시리즈 우승팀은?') == ['한국시리즈', '우승']
    assert engine.ground_query_term('대표', '축구 대표팀') is None

def test_stock_theme_word_is_demoted_when_rare(monkeypatch):
    # '원전 관련주'는 함께 나온 기사가 적으면 '관련주'를 보조어로 내리고 '주가'로 순위를 매긴다.
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda terms, limit=20: 4)
    query = {'required_terms': ['원전', '관련주'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['원전', '관련주'], 'q': '원전 관련주'}, '원전 관련주')
    assert result['required_terms'] == ['원전']
    assert result['supporting_terms'][:2] == ['관련주', '주가']


def test_date_event_names_use_article_dot_form():
    # 기사 키워드는 '6·25'를 '6.25'로 쓴다. 목록에 있는 사건 이름만 되살리고 '2.5' 같은 숫자는 그대로 둔다.
    assert engine.date_event_names('6.25 전쟁 유해 발굴') == ['6.25']
    assert engine.date_event_names('기준금리 2.5 동결') == []
    assert engine.date_event_names('3.1절 기념사') == []


def test_single_core_keyword_survives_sparse_three_terms(monkeypatch):
    # '구리값 최고치 경신'에서 세 낱말이 함께 나온 기사가 없어도 모델이 꼽은 핵심 주제 '구리값'은 남긴다.
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda terms, limit=None: 0 if len(terms) == 3 else 50)
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **kw: {w: 100 for w in words})
    query = {'required_terms': ['구리값', '최고치', '경신'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['구리값'], 'q': '구리값 최고치 경신'}, '구리값 최고치 경신')
    assert '구리값' in result['required_terms']


def test_alias_pair_is_not_required_twice():
    # '국힘 전당대회'가 '국힘'과 '국민의힘'을 함께 필수어로 요구하면 0건이 된다.
    query = {'required_terms': ['국힘', '전당대회'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['국힘'], 'q': '국힘 전당대회'}, '국힘 전당대회')
    assert not {'국힘', '국민의힘'} <= set(result['required_terms'])


def test_unknown_compound_falls_back_to_frequent_tail(monkeypatch):
    # '집단휴진'은 기사 키워드에 없고 '휴진'은 있다. 뒷말로 찾고 앞말은 보조어로 둔다.
    counts = {'휴진': 21, '의협': 829}
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **kw: {w: counts.get(w, 0) for w in words})
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda terms, limit=None: 6)
    query = {'required_terms': ['의협', '집단휴진'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['의협'], 'q': '의협 집단휴진'}, '의협 집단휴진')
    assert result['required_terms'] == ['의협', '휴진'] and '집단' in result['supporting_terms']


def test_unknown_compound_prefers_head_before_one_letter_suffix(monkeypatch):
    # '저출생부'는 '저출'+'생부'(친아버지)가 아니라 '저출생'+'부'다.
    counts = {'저출생': 959, '생부': 30}
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **kw: {w: counts.get(w, 0) for w in words})
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda terms, limit=None: 6)
    query = {'required_terms': ['저출생부'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['저출생부'], 'q': '저출생부'}, '저출생부')
    assert result['required_terms'] == ['저출생']
    # 형태소 분석이 '저출생부'를 한 덩어리로 봐도 앞말은 질문에 있는 낱말로 인정한다.
    assert engine.ground_query_term('저출생', '저출생부') == '저출생'


def test_english_company_names_use_korean_keywords():
    assert engine.standardize_question('samsung electronics 실적') == '삼성전자 실적'
    assert engine.standardize_question('SK Hynix 주가') == 'SK하이닉스 주가'
    assert engine.standardize_question('Kiara 가수') == 'Kiara 가수'


def test_amount_question_word_is_not_required():
    query = {'required_terms': ['SK하이닉스', '성과급', '얼마'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['SK하이닉스'], 'q': 'SK하이닉스 성과급 얼마'},
                                            'SK하이닉스 성과급 얼마')
    assert '얼마' not in result['required_terms']


def test_rare_english_prefixed_name_falls_back_to_korean_name(monkeypatch):
    counts = {'MG새마을금고': 9, '새마을금고': 20, 'KB국민은행': 20, '국민은행': 20, '뱅크런': 20}
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **kw: {w: counts.get(w, 0) for w in words})
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda terms, limit=None: 20)
    query = {'required_terms': ['MG새마을금고', '뱅크런'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['MG새마을금고'], 'q': 'MG새마을금고 뱅크런'}, 'MG새마을금고 뱅크런')
    assert result['required_terms'] == ['새마을금고', '뱅크런'] and 'MG' in result['supporting_terms']
    query = {'required_terms': ['KB국민은행', '대출'], 'supporting_terms': []}
    result = engine.question_term_partition(query, {'keywords': ['KB국민은행'], 'q': 'KB국민은행 대출'}, 'KB국민은행 대출')
    assert 'KB국민은행' in result['required_terms']


def test_hot_news_request_is_top_news_digest():
    assert engine.QUESTION_BIGGEST_NEWS.sub('주요', '요즘 핫한 뉴스') == '요즘 주요 뉴스'
    assert engine.QUESTION_BIGGEST_NEWS.sub('주요', '화제인 이슈') == '주요 이슈'
    assert engine.QUESTION_BIGGEST_NEWS.sub('주요', '핫한 여름 축제') == '핫한 여름 축제'

def test_e_prefix_loanword_is_not_deictic():
    assert engine.without_question_deictics('이커머스 뉴스') == '이커머스 뉴스'
    assert engine.without_question_deictics('이스포츠 대회') == '이스포츠 대회'

def test_english_person_names_use_korean_keywords():
    assert engine.standardize_question('Elon Musk DOGE') == '머스크 DOGE'
    assert engine.standardize_question('OpenAI Sam Altman') == '오픈AI 올트먼'
    assert engine.standardize_question('Faker') == '페이커'

def test_bare_four_digit_year_before_half_or_quarter():
    from datetime import date
    for ask, span in (('2025 하반기 반도체', ('2025-07-01', '2025-12-31')),
                      ('2025년 3분기 실적', ('2025-07-01', '2025-09-30')),
                      ('25년 하반기 수출', ('2025-07-01', '2025-12-31'))):
        assert engine.explicit_question_period(ask, date(2026, 12, 13))[:2] == span

def test_frequent_keyword_split_by_analyzer_stays_noun(monkeypatch):
    monkeypatch.setattr(engine, 'frequent_keyword', lambda word: word == '노란봉투법')
    assert ('노란봉투법', '노란봉투법', False) in engine.question_nouns('노란봉투법 노사 갈등')

def test_four_and_half_day_week_uses_article_keyword():
    assert engine.standardize_question('주4.5일제 도입 기업') == '주4.5일 도입 기업'
    assert engine.standardize_question('주 4.5일제') == '주4.5일'

def test_model_picked_frequent_keyword_is_not_adnominal_modifier(monkeypatch):
    monkeypatch.setattr(engine, 'frequent_keyword', lambda word: word == '소버린')
    raw = {'keywords': ['소버린', 'AI'], 'required_terms': ['소버린 AI'], 'supporting_terms': []}
    result = engine.source_question_partition('소버린 AI 정책', {}, engine.question_nouns('소버린 AI 정책'), raw, [])
    assert result is None or '소버린' in result[0]

def test_noun_in_question_context_is_not_dropped_as_predicate():
    assert engine.normalize_required_terms(['비건', '식품'], [], '비건 식품') == ['비건', '식품']

def test_relative_quarter_period():
    today = date(2026, 12, 14)
    assert engine.explicit_question_period('지난 분기 삼성전자 실적', today) == ('2026-07-01', '2026-09-30')
    assert engine.explicit_question_period('지난분기 실적', date(2026, 2, 1)) == ('2025-10-01', '2025-12-31')
    assert engine.explicit_question_period('이번 분기 실적', today) == ('2026-10-01', '2026-12-14')
    assert engine.PERIOD_BASELINE.search('지난 분기 대비 매출')

def test_spelled_out_company_and_typo_aliases():
    assert engine.standardize_question('엘지 에너지 솔루션 실적') == 'LG에너지솔루션 실적'
    assert engine.standardize_question('쳇GPT 활용') == '챗GPT 활용'
    assert engine.standardize_question('에스케이 텔레콤 해킹') == 'SK텔레콤 해킹'
    assert engine.standardize_question('케이티 요금제') == 'KT 요금제'
    assert engine.standardize_question('케이티엑스 요금') == '케이티엑스 요금'


def test_hangul_spelled_acronyms_use_latin_keywords(monkeypatch):
    monkeypatch.setattr(engine, 'frequent_keyword', lambda word: word in {'IMF', 'FOMC', 'ETF', 'AI', 'EU'})
    assert engine.replace_hangul_acronyms('아이엠에프 성장률 전망') == 'IMF 성장률 전망'
    assert engine.replace_hangul_acronyms('에프오엠씨 결과') == 'FOMC 결과'
    assert engine.replace_hangul_acronyms('이티에프에 투자') == 'ETF에 투자'
    assert engine.replace_hangul_acronyms('에이아이 교과서') == 'AI 교과서'
    assert engine.replace_hangul_acronyms('이유가 뭐야') == '이유가 뭐야'


def test_spaced_latin_group_company_name_is_glued(monkeypatch):
    glued = {'GS리테일', 'OCI홀딩스', '합계출산율', '기후동행카드', '이번주'}
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {word: 100 for word in words if word in glued})
    monkeypatch.setattr(engine, 'glued_keyword', lambda parts: ''.join(parts) in glued)
    assert engine.glue_spaced_keywords('GS 리테일 실적') == 'GS리테일 실적'
    assert engine.glue_spaced_keywords('OCI 홀딩스') == 'OCI홀딩스'
    assert engine.glue_spaced_keywords('AI 반도체') == 'AI 반도체'
    assert engine.glue_spaced_keywords('합계 출산율 기후 동행 카드') == '합계출산율 기후동행카드'
    assert engine.glue_spaced_keywords('이번 주 날씨') == '이번 주 날씨'


def test_lowercase_acronym_uses_uppercase_keyword(monkeypatch):
    counts = {'JYP': 577, 'SM': 1402, 'the': 128, 'THE': 30, 'kt': 615, 'KT': 5000}
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {word: counts[word] for word in words if word in counts})
    assert engine.uppercase_acronyms('jyp 실적') == 'JYP 실적'
    assert engine.uppercase_acronyms('sm 엔터 인수') == 'SM 엔터 인수'
    assert engine.uppercase_acronyms('kt 해킹') == 'KT 해킹'
    assert engine.uppercase_acronyms('the 보이즈') == 'the 보이즈'


def test_service_nickname_aliases_and_digit_acronyms(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {word: 47 for word in words if word == 'S26'})
    assert engine.uppercase_acronyms('갤럭시 s26 출시일') == '갤럭시 S26 출시일'
    assert engine.QUERY_ALIAS_PATTERN.sub(lambda m: engine.prompts.QUERY_ALIASES[m[1]], '넷플 신작 디플 무빙2') == '넷플릭스 신작 디즈니플러스 무빙2'
    assert engine.QUERY_ALIAS_PATTERN.sub(lambda m: engine.prompts.QUERY_ALIASES[m[1]], '디플레이션 우려') == '디플레이션 우려'


def test_two_terms_without_any_overlap_demote_later_viewpoint(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 0 if len(words) == 2 else 200)
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {word: 200 for word in words})
    source = '자사고 존치'
    params = {'q': source, 'keywords': ['자사고', '존치']}
    raw = {'required_terms': ['자사고', '존치'], 'supporting_terms': []}
    partition = engine.question_term_partition(raw, params, source)
    assert partition['required_terms'] == ['자사고']
    assert '존치' in partition['supporting_terms']

def test_newspaper_section_names_map_to_categories():
    assert engine.news_digest_category('경제면 주요기사') == '경제'
    assert engine.news_digest_category('국제면 헤드라인') == '국제'
    assert engine.news_digest_category('냉면 맛집') is None

def test_broadcaster_is_topic_unless_used_as_report_source():
    assert engine.split_question_publisher('YTN 매각') == ('YTN 매각', None)
    assert engine.split_question_publisher('KBS 뉴스 오류') == ('KBS 뉴스 오류', None)
    assert engine.split_question_publisher('KBS가 보도한 반도체')[0] == '보도한 반도체'

def test_onomatopoeia_like_service_name_is_term():
    # '치지직'은 의성어 부사로 분석되지만 방송 서비스명이다.
    for name in ('치지직',):
        assert not engine.adverb_or_predicate(name)
    assert '여기어때' in engine.CORE_KEYWORD_ALIASES

def test_compound_used_as_article_keyword_is_not_split(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 19 if words == ('긴급재난지원금',) else 0)
    assert engine.split_question_compounds('긴급재난지원금') == '긴급재난지원금'

def test_unspaced_question_keeps_common_compound_and_splits_predicate(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 0)
    monkeypatch.setattr(engine, 'keyword_frequencies',
                        lambda words, **_: {word: 1344 if word == '한국시리즈' else 20 for word in words})
    assert engine.split_question_compounds('한국시리즈우승') == '한국시리즈 우승'
    assert engine.split_question_compounds('기름값오름') == '기름값 오름'

def test_company_name_ending_like_predicate_is_not_split(monkeypatch):
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 1089 if words == ('삼성바이오로직스',) else 0)
    assert engine.split_question_compounds('삼성바이오로직스') == '삼성바이오로직스'


def test_unspaced_two_common_nouns_are_split_when_whole_word_is_rare(monkeypatch):
    counts = {'택배': 1887, '파업': 5000, '구조': 900, '조정': 900, '구조조정': 735}
    monkeypatch.setattr(engine, 'keyword_cooccurrence', lambda words, **_: 0)
    monkeypatch.setattr(engine, 'keyword_frequencies', lambda words, **_: {w: counts.get(w, 0) for w in words})
    assert engine.split_question_compounds('택배파업') == '택배 파업'
    assert engine.split_question_compounds('구조조정') == '구조조정'


def test_digest_question_with_subject_particle_and_predicate():
    assert engine.news_digest_category('무슨 뉴스가 많았어') == ''
    assert engine.news_digest_category('무슨 이슈가 많았어') == ''
    assert engine.news_digest_category('무슨 경제 뉴스가 있었어') == '경제'
    assert engine.news_digest_category('삼성전자 무슨 뉴스가 있었어') is None
    assert '횟수' in engine.QUESTION_META_TERMS


def test_most_reported_person_question_is_digest():
    assert engine.news_digest_category('가장 많이 보도된 인물') == ''
    assert engine.news_digest_category('가장 화제가 된 인물') == ''
    assert engine.news_digest_category('트럼프 행정부 주요 인물') is None


def test_bare_exclusion_word_removes_excluded_topic():
    assert engine.QUESTION_EXCLUDED_TOPIC.search('서울 제외 지방 집값')[0].startswith('서울')


def test_hanja_country_abbreviation_and_particle_split_name():
    assert engine.standardize_question('中 수출 통제').split() == ['중국', '수출', '통제']
    assert engine.standardize_question('美中 갈등').split() == ['미국', '중국', '갈등']
    assert '中' in engine.standardize_question('협상 中')
    assert '中' in engine.standardize_question('협상 中 결렬')

def test_eu_and_korean_name_share_keyword_forms():
    assert 'EU' in engine.core_keyword_forms('유럽연합')
    assert '유럽연합' in engine.core_keyword_forms('EU')

def test_international_bodies_share_korean_and_acronym_forms():
    for korean, acronym in [('유엔', 'UN'), ('국제원자력기구', 'IAEA'), ('국제통화기금', 'IMF'), ('자유무역협정', 'FTA'), ('마이크로소프트', 'MS')]:
        assert acronym in engine.core_keyword_forms(korean)
        assert korean in engine.core_keyword_forms(acronym)
    assert '아세안' in engine.core_keyword_forms('동남아국가연합')

def test_company_spelling_variants_share_forms():
    assert {'앤스로픽', 'Anthropic'} <= set(engine.core_keyword_forms('앤트로픽'))
    assert '토요타' in engine.core_keyword_forms('도요타')
    assert engine.standardize_question('앤스로픽 투자').split()[0] == '앤트로픽'
    assert engine.standardize_question('Meta 라마').split()[0] == '메타'

def test_takaichi_full_name_maps_to_surname():
    assert engine.standardize_question('타카이치 사나에').strip() == '다카이치'
    assert engine.standardize_question('다카이치 사나에 총리').split() == ['다카이치', '총리']
    assert engine.standardize_question('트와이스 사나').split() == ['트와이스', '사나']

def test_old_place_names_reach_current_keywords():
    assert engine.standardize_question('키예프 폭격').split()[0] == '키이우'
    assert engine.standardize_question('북경 스모그').split()[0] == '베이징'
    assert '튀르키예' in engine.core_keyword_forms('터키')
    assert '미얀마' in engine.core_keyword_forms('버마')