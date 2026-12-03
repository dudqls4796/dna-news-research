from contextlib import nullcontext
from unittest.mock import Mock
from urllib.error import URLError

import pytest

from search import engine, llm_openai


@pytest.fixture
def mock_search_queries():
    """설정 SQL을 제외한 조회에만 테스트의 모의 응답을 적용한다."""
    queries = Mock()

    def execute(sql, *args):
        if sql.startswith(("SELECT set_config('statement_timeout'", "SET LOCAL statement_timeout",
                           "SET LOCAL hnsw.ef_search")):
            return None
        return queries(sql, *args)

    return Mock(execute=execute, transaction=nullcontext), queries


@pytest.fixture(autouse=True)
def offline_openai(monkeypatch):
    """검색 테스트가 실제 OpenAI 키나 네트워크를 사용하지 않게 한다."""
    monkeypatch.setenv('OPENAI_API_KEY', 'mock-key')
    monkeypatch.setenv('OPENAI_MODEL', 'mock-model')
    monkeypatch.setattr(engine, 'tavily_api_key', lambda: '')

    def offline(*_args, **_kwargs):
        raise URLError('테스트에서는 OpenAI 네트워크를 사용하지 않는다')

    monkeypatch.setattr(llm_openai, 'urlopen', offline)
