"""검색 통계와 타임라인 자료를 목차에 맞춰 보고서로 구성한다."""

from itertools import zip_longest

try:
    from . import llm_openai, prompts
    from .engine import unique_articles
except ImportError:
    import llm_openai
    import prompts
    from engine import unique_articles


SECTION_TYPES = {'개요': 'overview', '월별 보도 추이': 'monthly', '주요 사건 타임라인': 'timeline',
                 '쟁점': 'issues', '후속 취재 아이디어': 'followups'}
MAX_SECTIONS = 12
MAX_TITLE_LENGTH = 80
MAX_EVIDENCE = 60
COVERAGE_NOTE = '취재 지원 지표는 수집된 보도를 비교하고 원문을 대조할 때 쓰는 참고 정보이며, 사실 판정에 사용하지 않습니다.'
TIMELINE_BASIS = '월별 대표 사건(보도 언론사 수 기준)'

SENTENCE_SCHEMA = {'type': 'object', 'properties': {
    'text': {'type': 'string'},
    'article_ids': {'type': 'array', 'items': {'type': 'integer'}},
}, 'required': ['text', 'article_ids'], 'additionalProperties': False}


def report_outline(value) -> list[str]:
    if (not isinstance(value, list) or not 1 <= len(value) <= MAX_SECTIONS
            or not all(isinstance(title, str) and 1 <= len(title.strip()) <= MAX_TITLE_LENGTH for title in value)):
        raise ValueError('목차에 80자 이내의 항목을 1~12개 선택하거나 입력하세요.')
    titles = [title.strip() for title in value]
    if len(set(titles)) != len(titles):
        raise ValueError('목차에서 중복된 항목을 제거하세요.')
    return titles


def report_article(article: dict, article_url) -> dict:
    return {'article_id': article.get('id'), 'title': article['title'], 'publisher': article.get('publisher'),
            'published_date': article.get('published_date'), 'url': article_url(article)}


def event_indicators(item: dict, article_url) -> dict:
    reports = unique_articles(item['articles'])
    dated = sorted((a for a in reports if a.get('published_date')), key=lambda a: (a['published_date'], a.get('id') or 0))
    return {
        'title': item['representative']['title'],
        'publisher_count': len({a['publisher'] for a in reports if a.get('publisher')}),
        'article_count': len(reports),
        'first_report': report_article(dated[0], article_url) if dated else None,
        'latest_report': report_article(dated[-1], article_url) if dated else None,
    }


def report_evidence(items: list[dict], article_url) -> tuple[list[dict], dict]:
    groups = []
    for item in items:
        reports = unique_articles([*item['articles'], *item['followups']])
        reports = [a for a in reports if type(a.get('id')) is int and article_url(a)]
        groups.append(reports)
    # 보도가 많은 사건 하나가 입력 한도를 차지하지 않도록 사건별로 번갈아 선택한다.
    evidence, selected = {}, [[] for _ in groups]
    for row in zip_longest(*groups):
        for index, article in enumerate(row):
            if article is None or len(evidence) >= MAX_EVIDENCE:
                continue
            source = report_article(article, article_url)
            if source['article_id'] in evidence:
                continue
            evidence[source['article_id']] = source
            match = article.get('match_reason') or {}
            selected[index].append({key: value for key, value in source.items() if key != 'url'} | {
                'keywords': list(dict.fromkeys([*match.get('keywords', []), *match.get('title', [])])),
            })
        if len(evidence) >= MAX_EVIDENCE:
            break
    return [{'articles': articles} for articles in selected if articles], evidence


def verified_sentences(values, evidence: dict) -> list[dict]:
    if not isinstance(values, list):
        return []
    sentences = []
    for entry in values[:3]:
        if not isinstance(entry, dict):
            continue
        text, ids = entry.get('text'), entry.get('article_ids')
        if not isinstance(text, str) or not text.strip() or not isinstance(ids, list):
            continue
        valid_ids = list(dict.fromkeys(i for i in ids if type(i) is int and i in evidence))
        if valid_ids:
            sentences.append({'text': text.strip(), 'sources': [evidence[i] for i in valid_ids]})
    return sentences


def generate_sentences(sections: dict, monthly: list[dict], items: list[dict], article_url) -> str:
    if not sections:
        return 'not_requested'
    if llm_openai.configuration_error():
        return 'configuration_required'
    groups, evidence = report_evidence(items, article_url)
    if not evidence:
        return 'no_evidence'
    schema = {'type': 'object', 'properties': {
        key: {'type': 'array', 'items': SENTENCE_SCHEMA} for key in sections
    }, 'required': list(sections), 'additionalProperties': False}
    data = {'sections': {key: section['title'] for key, section in sections.items()},
            'monthly_counts': monthly, 'events': groups}
    try:
        raw, _ = llm_openai.chat_json(prompts.TREND_REPORT, data, schema)
    except llm_openai.LLMError:
        return 'failed'
    for key, section in sections.items():
        section['sentences'] = verified_sentences(raw.get(key), evidence)
    return 'complete' if any(section['sentences'] for section in sections.values()) else 'no_evidence'


def build_report(outline: list[str], result: dict, items: list[dict], article_url) -> dict:
    stats = result.get('stats', {})
    monthly = [{'month': row['month'], 'count': row['count']} for row in stats.get('monthly', [])]
    selected = {}
    for item in items:
        indicator = event_indicators(item, article_url)
        first = indicator['first_report']
        if not first:
            continue
        month = first['published_date'][:7]
        rank = (-indicator['publisher_count'], -indicator['article_count'], first['published_date'], item['group_id'])
        if month not in selected or rank < selected[month][0]:
            selected[month] = (rank, item, indicator)
    chosen = [selected[month] for month in sorted(selected)]
    items = [entry[1] for entry in chosen]
    sections, prose = [], {}
    for index, title in enumerate(outline):
        kind = SECTION_TYPES.get(title, 'custom')
        section = {'type': kind, 'title': title}
        if kind == 'monthly':
            section.update(basis=stats.get('basis'), months=monthly)
        elif kind == 'timeline':
            section.update(basis=TIMELINE_BASIS, events=[entry[2] for entry in chosen])
        else:
            section['sentences'] = []
            prose[f'section_{index}'] = section
        sections.append(section)
    return {'sections': sections, 'coverage_note': COVERAGE_NOTE,
            'generation_status': generate_sentences(prose, monthly, items, article_url),
            'notice': result.get('data_absence_message') or ''}
