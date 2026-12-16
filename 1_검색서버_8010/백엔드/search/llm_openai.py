"""검색 서버의 OpenAI Chat Completions 호출과 설정을 관리한다."""

from __future__ import annotations

import json
import os
from http.client import HTTPException
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import dotenv_values

LLM_TIMEOUT = 60
_ENV_FILE = Path(__file__).resolve().parents[1] / '.env'
_SETTING_NAMES = ('OPENAI_API_KEY', 'OPENAI_MODEL')
_OPTIONAL_SETTING_NAMES = ('OPENAI_REASONING_EFFORT',)
_RESPONSE_ERROR = 'OpenAI 응답을 처리하지 못했습니다. 잠시 후 다시 시도하세요.'


class _CallSlots(BoundedSemaphore):
    def locked(self) -> bool:
        """기존 잠금 상태 조회와 호환되도록 모든 호출 자리가 찼는지 반환한다."""
        if not self.acquire(blocking=False):
            return True
        self.release()
        return False


_lock = _CallSlots(10)  # 타임라인 요약 8묶음 + 다른 요청


class LLMError(Exception):
    """사용자에게 표시할 수 있는 AI 오류."""


class LLMUnavailable(LLMError):
    """OpenAI API에 연결할 수 없다."""


class LLMConfigurationError(LLMError):
    """필수 OpenAI 설정이 비어 있다."""


def _settings() -> dict[str, str]:
    file_values = {}
    names = _SETTING_NAMES + _OPTIONAL_SETTING_NAMES
    if any(name not in os.environ for name in names):
        try:
            file_values = dotenv_values(_ENV_FILE, encoding='utf-8-sig', interpolate=False)
        except (OSError, UnicodeError):
            pass
    return {name: os.environ.get(name, file_values.get(name) or '').strip() for name in names}


def llm_model() -> str | None:
    return _settings()['OPENAI_MODEL'] or None


def _missing_settings(settings: dict[str, str]) -> str | None:
    missing = [name for name in _SETTING_NAMES if not settings[name]]
    if missing:
        return f'OpenAI 설정이 없습니다. 환경변수 또는 백엔드/.env에 {", ".join(missing)} 값을 입력하세요.'
    return None


def configuration_error() -> str | None:
    return _missing_settings(_settings())


def remaining_time(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError()
    return remaining


def chat_messages(system: str, data: dict | str) -> list[dict]:
    return [{'role': 'system', 'content': system},
            {'role': 'user', 'content': json.dumps(data, ensure_ascii=False)}]


def chat_message(messages: list[dict], *, schema: dict, tools: list[dict] | None = None,
                 deadline: float | None = None) -> tuple[dict, float]:
    settings = _settings()
    if error := _missing_settings(settings):
        raise LLMConfigurationError(error)
    started = monotonic()
    deadline = deadline if deadline is not None else started + LLM_TIMEOUT
    payload = {
        'model': settings['OPENAI_MODEL'], 'messages': messages, 'store': False,
        'response_format': {'type': 'json_schema', 'json_schema': {
            'name': 'search_result', 'strict': True, 'schema': schema,
        }},
    }
    if settings['OPENAI_REASONING_EFFORT'] in ('low', 'medium', 'high', 'xhigh', 'max'):
        payload['reasoning_effort'] = settings['OPENAI_REASONING_EFFORT']
    if tools:
        payload.update(tools=tools, parallel_tool_calls=False)
    request = Request('https://api.openai.com/v1/chat/completions',
                      data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                      headers={'Content-Type': 'application/json'})
    request.add_unredirected_header('Authorization', f'Bearer {settings["OPENAI_API_KEY"]}')
    if not _lock.acquire(timeout=remaining_time(deadline)):
        raise TimeoutError()
    try:
        try:
            with urlopen(request, timeout=remaining_time(deadline)) as response:
                choice = json.loads(response.read(1_000_000))['choices'][0]
        except (HTTPError, URLError) as exc:
            # OpenAI 일시 오류(5xx·연결 끊김)는 시간이 남아 있으면 한 번 다시 묻는다.
            transient = exc.code >= 500 if isinstance(exc, HTTPError) else not isinstance(exc.reason, TimeoutError)
            if not transient or deadline - monotonic() < 4:
                raise
            if isinstance(exc, HTTPError):
                exc.close()
            with urlopen(request, timeout=remaining_time(deadline)) as response:
                choice = json.loads(response.read(1_000_000))['choices'][0]
        remaining_time(deadline)
        message = choice['message']
        if (not isinstance(message, dict) or message.get('refusal')
                or choice['finish_reason'] not in ('stop', 'tool_calls')):
            raise LLMError(_RESPONSE_ERROR)
        return message, round((monotonic() - started) * 1000, 1)
    except HTTPError as exc:
        with exc:
            status = exc.code
        if status in (401, 403, 404):
            raise LLMConfigurationError('OpenAI 인증 또는 모델 접근에 실패했습니다. '
                                        'OPENAI_API_KEY와 OPENAI_MODEL을 확인하세요.') from None
        if status == 429:
            raise LLMError('OpenAI 요청 한도를 초과했습니다. 사용량과 할당량을 확인하세요.') from None
        if status == 400:
            raise LLMError('OpenAI가 요청을 거절했습니다. OPENAI_MODEL의 구조화 출력 지원을 확인하세요.') from None
        raise LLMUnavailable('OpenAI API에 연결하지 못했습니다. 잠시 후 다시 시도하세요.') from None
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError() from None
        raise LLMUnavailable('OpenAI API에 연결하지 못했습니다. 잠시 후 다시 시도하세요.') from None
    except TimeoutError:
        raise
    except (HTTPException, OSError):
        raise LLMUnavailable('OpenAI API 응답을 받지 못했습니다. 잠시 후 다시 시도하세요.') from None
    except (IndexError, KeyError, TypeError, ValueError):
        raise LLMError(_RESPONSE_ERROR) from None
    finally:
        _lock.release()


def parse_json(message: dict) -> dict:
    try:
        output = json.loads(message['content'])
        if isinstance(output, dict):
            return output
    except (KeyError, TypeError, ValueError):
        pass
    raise LLMError(_RESPONSE_ERROR)


def chat_json(system: str, data: dict | str, schema: dict, deadline: float | None = None) -> tuple[dict, float]:
    try:
        message, elapsed = chat_message(chat_messages(system, data), schema=schema, deadline=deadline)
    except TimeoutError:
        raise LLMError('OpenAI 응답 시간이 초과되었습니다. 잠시 후 다시 시도하세요.') from None
    return parse_json(message), elapsed
