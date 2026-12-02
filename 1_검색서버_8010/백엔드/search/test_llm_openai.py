from io import BytesIO
import json
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from search import app, engine, llm_openai, prompts


@pytest.mark.parametrize('missing', [('OPENAI_API_KEY',), ('OPENAI_MODEL',), ('OPENAI_API_KEY', 'OPENAI_MODEL')])
def test_missing_settings_are_reported_without_http(monkeypatch, missing):
    request = Mock()
    monkeypatch.setattr(llm_openai, 'urlopen', request)
    for name in missing:
        monkeypatch.setenv(name, ' ')

    with pytest.raises(llm_openai.LLMConfigurationError) as error:
        llm_openai.chat_json(prompts.QUERY_CONVERSION, '질문', engine.ASK_SCHEMA)

    assert ', '.join(missing) in str(error.value)
    assert 'mock-key' not in str(error.value)
    request.assert_not_called()


def test_dotenv_and_environment_precedence(monkeypatch, tmp_path):
    env_file = tmp_path / '.env'
    env_file.write_text('OPENAI_API_KEY=fixture-file-key\nOPENAI_MODEL=fixture-file-model\n', encoding='utf-8')
    monkeypatch.setattr(llm_openai, '_ENV_FILE', env_file)
    monkeypatch.delenv('OPENAI_API_KEY')
    monkeypatch.delenv('OPENAI_MODEL')
    assert llm_openai.configuration_error() is None
    assert llm_openai.llm_model() == 'fixture-file-model'
    monkeypatch.setenv('OPENAI_MODEL', ' chosen-model ')
    assert llm_openai.llm_model() == 'chosen-model'

    def response(request, timeout):
        assert request.full_url == 'https://api.openai.com/v1/chat/completions'
        assert request.get_method() == 'POST'
        assert request.get_header('Authorization') == 'Bearer fixture-file-key'
        assert 0 < timeout <= llm_openai.LLM_TIMEOUT
        payload = json.loads(request.data)
        assert payload == {
            'model': 'chosen-model', 'store': False,
            'messages': [{'role': 'system', 'content': prompts.QUERY_CONVERSION},
                         {'role': 'user', 'content': '{"question": "반도체 수출"}'}],
            'response_format': {'type': 'json_schema', 'json_schema': {
                'name': 'search_result', 'strict': True, 'schema': engine.ASK_SCHEMA,
            }},
        }
        return completion({'content': '{"keywords": ["반도체"], "q": "수출"}'})

    monkeypatch.setattr(llm_openai, 'urlopen', response)
    raw, elapsed = llm_openai.chat_json(prompts.QUERY_CONVERSION, {'question': '반도체 수출'}, engine.ASK_SCHEMA)
    assert raw == {'keywords': ['반도체'], 'q': '수출'} and elapsed >= 0
    assert 'OpenAI(chosen-model)' in app.render_page({})


def completion(message, reason='stop'):
    return BytesIO(json.dumps({'choices': [{'message': message, 'finish_reason': reason}]}).encode())


@pytest.mark.parametrize(('message', 'reason'), [
    ({'refusal': '비공개 원문'}, 'stop'), ({'content': '{}'}, 'length'),
    ({'content': '비공개 원문'}, 'stop'), ({'content': '[]'}, 'stop'),
])
def test_refused_truncated_or_invalid_json_is_rejected(monkeypatch, message, reason):
    monkeypatch.setattr(llm_openai, 'urlopen', lambda *_args, **_kwargs: completion(message, reason))
    with pytest.raises(llm_openai.LLMError, match='OpenAI 응답을 처리하지 못했습니다') as error:
        llm_openai.chat_json('지시', '질문', engine.ASK_SCHEMA)
    assert '비공개 원문' not in str(error.value)


@pytest.mark.parametrize(('status', 'error_class', 'text'), [
    (401, llm_openai.LLMConfigurationError, 'OPENAI_API_KEY'),
    (404, llm_openai.LLMConfigurationError, 'OPENAI_MODEL'),
    (429, llm_openai.LLMError, '요청 한도'),
    (500, llm_openai.LLMUnavailable, '연결하지 못했습니다'),
])
def test_http_errors_release_lock_without_exposing_response(monkeypatch, status, error_class, text):
    response = HTTPError('https://api.openai.com', status, '비공개 오류', {}, BytesIO(b'private'))
    request = Mock(side_effect=[response, completion({'content': '{}'})])
    monkeypatch.setattr(llm_openai, 'urlopen', request)
    with pytest.raises(error_class, match=text) as error:
        llm_openai.chat_json('지시', '질문', engine.ASK_SCHEMA)
    assert '비공개 오류' not in str(error.value) and not llm_openai._lock.locked()
    assert llm_openai.chat_json('지시', '질문', engine.ASK_SCHEMA)[0] == {}
