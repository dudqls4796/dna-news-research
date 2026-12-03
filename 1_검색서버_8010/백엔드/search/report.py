"""검색 통계와 타임라인 자료를 목차에 맞춰 보고서로 구성한다."""

from datetime import date
from itertools import zip_longest
import math
import re
import unicodedata

try:
    from . import llm_openai, prompts
    from .engine import term_title_pattern, unique_articles
except ImportError:
    import llm_openai
    import prompts
    from engine import term_title_pattern, unique_articles


SECTION_TYPES = {'개요': 'overview', '월별 보도 추이': 'monthly', '주요 사건 타임라인': 'timeline',
                 '쟁점': 'issues', '후속 취재 아이디어': 'followups'}
MAX_SECTIONS = 12
MAX_TITLE_LENGTH = 80
MAX_EVIDENCE = 60
TIMELINE_MIN_SENTENCES = 3
TIMELINE_MAX_SENTENCES = 5
TIMELINE_PHASES = ('초반', '중반', '후반')
TIMELINE_OPENING = re.compile(r'^(\d{4}년 (?:초반|중반|후반)에는|이후에는),?\s+(?=\S)')
TIMELINE_SENTENCE_BREAK = re.compile(r'[.!?。！？][”’」』)]*\s+\S')
TIMELINE_DATE = re.compile(
    r'(?<!\d)(?:\d{4}|[’\x27]?\d{2})\s*년'
    r'|(?<!\d)(?:0?[1-9]|1[0-2])\s*월'
    r'|(?<!\d)\d{4}\s*[-./]\s*(?:0?[1-9]|1[0-2])(?!\d)'
)
COVERAGE_NOTE = '취재 지원 지표는 수집된 보도를 비교하고 원문을 대조할 때 쓰는 참고 정보이며, 사실 판정에 사용하지 않습니다.'
REPRESENTATIVE_BASIS = '대표 기사: 제목에 필수 키워드가 있는 사건 중 그달 보도 언론사 수가 가장 많은 사건'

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


def monthly_representatives(items: list[dict], article_url, keywords=()) -> dict:
    winners = {}
    patterns = [re.compile(term_title_pattern(word), re.IGNORECASE) for word in keywords]
    for item in items:
        by_month = {}
        for article in unique_articles(item['articles']):
            if day := article.get('published_date'):
                by_month.setdefault(day[:7], []).append(article)
        for month, reports in by_month.items():
            reports.sort(key=lambda article: (article['published_date'], article.get('id') or 0))
            eligible = [article for article in reports if all(pattern.search(article.get('title') or '')
                                                               for pattern in patterns)]
            if not eligible:
                continue
            publishers = {a['publisher'] for a in reports if a.get('publisher')}
            scores = [value for source in (item, *item.get('matches', []), *reports)
                      for key in ('similarity', 'score', 'relevance_score')
                      if isinstance((value := source.get(key)), (int, float)) and not isinstance(value, bool)
                      and math.isfinite(value)]
            rank = (-len(publishers), -len(reports), -max(scores, default=float('-inf')),
                    reports[0]['published_date'], item['group_id'])
            if month in winners and rank >= winners[month][0]:
                continue
            # 동아일보 기사가 있으면 기존 대표를 우선하고, 그달의 동아일보 보도 중 가장 이른 기사로 대체한다.
            donga = [article for article in eligible if article.get('publisher') == '동아일보']
            representative = (next((a for a in donga if a.get('id') == item['representative'].get('id')), donga[0])
                              if donga else eligible[0])
            indicators = {'article': report_article(representative, article_url),
                          'publisher_count': len(publishers), 'article_count': len(reports)}
            winners[month] = (rank, indicators, [representative, *(a for a in reports if a is not representative)])
    return {month: (indicators, articles) for month, (_, indicators, articles) in winners.items()}


def report_evidence(months: dict, article_url) -> tuple[list[dict], dict]:
    groups = [[a for a in articles if type(a.get('id')) is int and article_url(a)]
              for _, articles in months.values()]
    # 각 달의 대표 기사를 먼저 담고, 나머지는 달마다 번갈아 선택한다.
    evidence, selected = {}, [[] for _ in months]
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
    events = []
    for (month, (indicators, _)), articles in zip(months.items(), selected):
        if articles:
            article_id = indicators['article']['article_id']
            events.append({'month': month, 'articles': articles,
                           'publisher_count': indicators['publisher_count'], 'article_count': indicators['article_count'],
                           **({'representative_article_id': article_id} if article_id in evidence else {})})
    return events, evidence


def verified_sentences(values, evidence: dict, limit: int) -> list[dict]:
    if not isinstance(values, list):
        return []
    sentences = []
    for entry in values:
        if not isinstance(entry, dict):
            continue
        text, ids = entry.get('text'), entry.get('article_ids')
        if not isinstance(text, str) or not text.strip() or not isinstance(ids, list):
            continue
        valid_ids = list(dict.fromkeys(i for i in ids if type(i) is int and i in evidence))
        if valid_ids:
            sentences.append({'text': text.strip(), 'sources': [evidence[i] for i in valid_ids]})
            if len(sentences) == limit:
                break
    return sentences


def verified_timeline(values, evidence: dict) -> list[dict]:
    if not isinstance(values, list):
        return []
    sentences = []
    previous_date = date.min
    previous_period = ''
    for entry in values:
        if not isinstance(entry, dict):
            continue
        text, ids = entry.get('text'), entry.get('article_ids')
        if not isinstance(text, str) or not isinstance(ids, list) or not ids:
            continue
        text = text.strip()
        opening = TIMELINE_OPENING.match(text)
        if not opening:
            continue
        content = unicodedata.normalize('NFKC', text[opening.end():])
        if TIMELINE_DATE.search(content) or TIMELINE_SENTENCE_BREAK.search(content):
            continue
        if any(type(i) is not int or i not in evidence for i in ids):
            continue
        sources = [evidence[i] for i in dict.fromkeys(ids)]
        # 앞선 보도를 비교 근거로 다시 인용해도 문장의 기준 시점은 가장 최근 기사다.
        try:
            latest_date = max(date.fromisoformat(str(source['published_date'])) for source in sources)
        except ValueError:
            continue
        period = timeline_period_label(latest_date)
        if opening[1] != period and (opening[1] != '이후에는' or period != previous_period):
            continue
        if latest_date < previous_date:
            return []
        previous_date = latest_date
        previous_period = period
        sentences.append({'text': text, 'sources': sources})
        if len(sentences) == TIMELINE_MAX_SENTENCES:
            break
    return sentences if len(sentences) >= TIMELINE_MIN_SENTENCES else []


def generate_sentences(sections: dict, monthly: list[dict], winners: dict, article_url) -> str:
    if not sections:
        return 'not_requested'
    if llm_openai.configuration_error():
        return 'configuration_required'
    groups, evidence = report_evidence(winners, article_url)
    if not evidence:
        return 'no_evidence'
    schema = {'type': 'object', 'properties': {
        key: {'type': 'array', 'items': SENTENCE_SCHEMA} for key in sections
    }, 'required': list(sections), 'additionalProperties': False}
    data = {'sections': {key: section['title'] for key, section in sections.items()},
            'monthly_counts': [{key: row[key] for key in ('month', 'count')} for row in monthly], 'events': groups}
    try:
        raw, _ = llm_openai.chat_json(prompts.TREND_REPORT, data, schema)
    except llm_openai.LLMError:
        return 'failed'
    for key, section in sections.items():
        if section['type'] == 'timeline':
            section['sentences'] = verified_timeline(raw.get(key), evidence)
        else:
            section['sentences'] = verified_sentences(raw.get(key), evidence, 3)
    return 'complete' if any(section['sentences'] for section in sections.values()) else 'no_evidence'


def korean_month(month: str) -> str:
    year, number = month.split('-')
    return f'{year}년 {int(number)}월'


def quoted_title(title: str) -> str:
    return f'「{title}」'


def timeline_period_label(day: date) -> str:
    phase = TIMELINE_PHASES[(day.month - 1) // 4]
    return f'{day.year:04d}년 {phase}에는'


def timeline_fallback(winners: dict, extra=()) -> list[dict]:
    by_article = {}
    candidates = [indicators for indicators, _ in winners.values()]
    for indicators in [*candidates, *extra]:
        article = indicators['article']
        if article['url'] and type(article['article_id']) is int:
            by_article.setdefault(article['article_id'], indicators)
    events = sorted(by_article.values(), key=lambda indicators: indicators['article'].get('published_date') or '')
    if len(events) > TIMELINE_MAX_SENTENCES:
        last = TIMELINE_MAX_SENTENCES - 1
        events = [events[index * (len(events) - 1) // last] for index in range(TIMELINE_MAX_SENTENCES)]
    sentences = []
    for indicators in events:
        article = indicators['article']
        phase = timeline_period_label(date.fromisoformat(article['published_date']))
        coverage = (f'{quoted_title(article["title"])} 관련 보도가'
                    if not TIMELINE_DATE.search(unicodedata.normalize('NFKC', article['title'])) else '관련 보도가')
        text = (f'{phase} {coverage} '
                f'{indicators["publisher_count"]:,}개 언론사에서 {indicators["article_count"]:,}건 나왔습니다.')
        sentences.append({'text': text, 'sources': [article]})
    return sentences


def overview_fallback(params: dict, monthly: list[dict]) -> list[dict]:
    conditions = list(params.get('keywords', []))
    if topic := params.get('q'):
        conditions.append(topic)
    if publisher := params.get('publisher'):
        conditions.append('기타 언론사' if publisher == '__others__' else publisher)
    criteria = ' · '.join(dict.fromkeys(conditions)) or '전체 기사'
    start, end = params.get('date_from'), params.get('date_to')
    period = (f'{start} ~ {end}' if start and end else f'{start} 이후' if start else f'{end}까지' if end else '전체 기간')
    total = sum(row['count'] for row in monthly)
    sentences = [{'text': f'검색 조건은 {criteria}이며, {period}에 해당하는 기사는 총 {total:,}건입니다.', 'sources': []}]
    busiest = max(monthly, key=lambda row: row['count'], default=None)
    if busiest and busiest['count']:
        month = korean_month(busiest['month'])
        sentences.append({'text': f'보도가 가장 많았던 {month}의 기사는 {busiest["count"]:,}건입니다.', 'sources': []})
        if representative := busiest['representative']:
            article = representative['article']
            sentences.append({'text': f'그달 대표 기사는 {quoted_title(article["title"])}입니다.', 'sources': [article]})
    return sentences


def number_footnotes(sections: list[dict]) -> list[dict]:
    footnotes = {}
    for section in sections:
        for sentence in section.get('sentences', []):
            citations = {}
            for article in sentence.pop('sources'):
                if article['url']:
                    key = article['article_id'] if article['article_id'] is not None else article['url']
                    if key not in footnotes:
                        footnotes[key] = {'number': len(footnotes) + 1, **article}
                    citations[footnotes[key]['number']] = None
            sentence['citations'] = list(citations)
    return list(footnotes.values())


def build_report(outline: list[str], result: dict, items: list[dict], article_url) -> dict:
    stats = result.get('stats', {})
    keywords = result.get('params', {}).get('keywords', ())
    selected = monthly_representatives(items, article_url, keywords)
    monthly, winners = [], {}
    for row in sorted(stats.get('monthly', []), key=lambda row: row['month']):
        month = row['month']
        if month in selected:
            winners[month] = selected[month]
        monthly.append({'month': month, 'count': row['count'],
                        'representative': winners[month][0] if month in winners else None})
    sections, prose = [], {}
    for index, title in enumerate(outline):
        kind = SECTION_TYPES.get(title, 'custom')
        section = {'type': kind, 'title': title}
        if kind == 'monthly':
            section.update(basis=stats.get('basis'), representative_basis=REPRESENTATIVE_BASIS, months=monthly)
        else:
            section['sentences'] = []
            prose[f'section_{index}'] = section
        sections.append(section)
    status = generate_sentences(prose, monthly, winners, article_url)
    for section in prose.values():
        if section['type'] == 'timeline' and not section['sentences']:
            section['sentences'] = timeline_fallback(winners)
            if len(section['sentences']) < TIMELINE_MIN_SENTENCES and len(items) > len(winners):
                extra = [indicators for item in items for month, (indicators, _) in
                         monthly_representatives([item], article_url, keywords).items() if month in winners]
                section['sentences'] = timeline_fallback(winners, extra)
        elif section['type'] == 'overview' and not section['sentences']:
            section['sentences'] = overview_fallback(result.get('params', {}), monthly)
    footnotes = number_footnotes(sections)
    return {'sections': sections, 'coverage_note': COVERAGE_NOTE,
            'footnotes': footnotes, 'generation_status': status,
            'notice': result.get('data_absence_message') or ''}
