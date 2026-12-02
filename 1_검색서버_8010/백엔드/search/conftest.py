from urllib.error import URLError

import pytest

from search import engine, llm_openai


@pytest.fixture(autouse=True)
def offline_openai(monkeypatch):
    """검색 테스트가 실제 OpenAI 키나 네트워크를 사용하지 않게 한다."""
    monkeypatch.setenv('OPENAI_API_KEY', 'mock-key')
    monkeypatch.setenv('OPENAI_MODEL', 'mock-model')
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: '')

    def offline(*_args, **_kwargs):
        raise URLError('테스트에서는 OpenAI 네트워크를 사용하지 않는다')

    monkeypatch.setattr(llm_openai, 'urlopen', offline)
