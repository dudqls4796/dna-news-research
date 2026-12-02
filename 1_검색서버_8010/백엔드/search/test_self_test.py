from search import app, engine


def test_engine_self_test():
    engine.self_test()


def test_app_self_test():
    app.self_test()


def test_timeline_openai_combined():
    import json
    from collections import OrderedDict
    from io import BytesIO
    from unittest.mock import patch

    from search import llm_openai

    event = dict(group_id=1, date_from='2026-01-01', date_to='2026-01-02', article_count=9,
                 publishers=['동아일보', '다른신문'], representative=dict(title='강선우 1심 판결', publisher='동아일보', url='https://example.com'),
                 matches=[dict(title='강선우 2년 구형')])
    result = dict(events=[event], params=dict(keywords=['강선우'], q='', limit=20))
    summary_inputs = [dict(title='강선우 공천헌금 1억 수사 시작', other_titles=['강선우 “혐의 부인” 2년 6개월 구형'])]
    # OpenAI 응답 파싱부터 월 문장·요약 검사까지 통합 경로를 확인한다. 실패해도 재호출하지 않는다.
    context = '계좌 거래 내역'
    grounded_lead = '강선우 공천헌금 사건의 주요 단서는 계좌 거래 내역을 추적하면서 확보한 것으로 보도됐다.'
    combined_event = dict(event, date_from='2026-01-30', date_to='2026-03-01', summary=grounded_lead,
                          representative=dict(event['representative'], title=' '.join(
                              [summary_inputs[0]['title'], *summary_inputs[0]['other_titles']])))
    combined_result = dict(result, events=[combined_event])
    for summary_text, status in ((grounded_lead, '통과'), ('짧음', '생략')):
        combined = {'lead': summary_text, 'context': context}

        def combined_http(request, timeout):
            payload = json.loads(request.data)
            assert request.full_url.endswith('/v1/chat/completions')
            assert set(payload['response_format']['json_schema']['schema']['properties']) == {'lead', 'context'}
            summary_input = json.loads(payload['messages'][1]['content'])
            assert summary_input['events'] == [f'{combined_event["representative"]["title"]} — {grounded_lead}']
            assert 'flow' not in summary_input
            assert '날짜·기사 번호·인용은 쓰지 않는다' in payload['messages'][0]['content']
            return BytesIO(json.dumps({'choices': [{'finish_reason': 'stop',
                                                    'message': {'content': json.dumps(combined)}}]}).encode())

        with patch.dict(vars(engine), _timeline_cache=OrderedDict(), timeline_centers=lambda _e: {},
                        timeline_keywords=lambda *_a: {}, keyword_timeline_candidates=lambda _p: [combined_event]), \
                patch.object(llm_openai, 'urlopen', side_effect=combined_http) as http:
            combined_timeline = engine.generate_timeline(combined_result)
        assert http.call_count == combined_timeline['llm_calls'] == 1
        assert combined_timeline['model'] == 'mock-model'
        assert combined_timeline['summary_status'] == status and combined_timeline['summary_attempts'] == 1
        assert combined_timeline['months'][0]['text'] == engine.clean_month_title(combined_event['representative']['title'])
        assert combined_timeline['months'][0]['source'] == '제목'
