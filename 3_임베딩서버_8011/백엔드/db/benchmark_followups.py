"""운영 프로세스를 건드리지 않고 동일 DB에서 후속 기사 SQL을 읽기 전용 측정한다."""
import argparse
import json
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from search import engine
from prune_publishers import BACKUP, connect, save
from psycopg.rows import dict_row


class Capture:
    def __init__(self, conn):
        self.conn = conn
        self.queries = []

    def execute(self, query, values=()):
        self.queries.append((query, values))
        return self.conn.execute(query, values)


def capture():
    params = {**engine.validate_params({'keywords': ['방미'], 'q': '이재명 대통령 방미', 'limit': 20}),
              'required_terms': ['이재명', '방미'], 'supporting_terms': ['대통령'],
              'person_names': ['이재명'], 'term_source': 'model'}
    vector = engine.query_embedding(params['q'])
    with connect() as conn, conn.transaction():
        conn.row_factory = dict_row
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL statement_timeout='120s'; SET LOCAL work_mem='32MB'; SET LOCAL enable_parallel_hash=off")
        params = engine.with_article_duplicates(conn, params, unbounded=True)
        result = engine._search_db(conn, params, vector, stats_mode='deferred')
        events = result['events'] + result.get('related_events', [])
        occupied = sorted({article['id'] for field in ('excluded_articles','other_articles') for article in result.get(field,[])})
        data = {'params': params, 'vector': vector, 'events': events, 'occupied': occupied,
                'search_timings': result.get('timings'), 'incomplete': result.get('incomplete')}
        save('followups_input.json', data)
        print(f"후속 기사 입력: 사건 {len(events)}개, 불완전 단계 {result.get('incomplete', [])}", flush=True)
        conn.execute("SET LOCAL statement_timeout='120s'")
        proxy = Capture(conn)
        start = perf_counter()
        output = engine.event_followups(proxy, events, params, vector=vector, occupied_ids=occupied)
        elapsed = (perf_counter()-start)*1000
        save('followups_baseline.json', {'ms':elapsed, 'results': [[list(k),v] for k,v in output.items()],
                                       'queries':proxy.queries})
        print(f"기존 후속 기사 SQL: {elapsed:.1f}ms, {sum(map(len,output.values()))}건", flush=True)


def compare():
    data=json.loads((BACKUP/'followups_input.json').read_text(encoding='utf-8'))
    baseline=json.loads((BACKUP/'followups_baseline.json').read_text(encoding='utf-8'))
    trials=[]
    with connect() as conn, conn.transaction():
        conn.row_factory=dict_row
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL work_mem='32MB'; SET LOCAL enable_parallel_hash=off")
        # 동일 스냅샷·동일 입력에 대해 예전 SQL과 현재 SQL의 원시 행/최종 결과를 비교한다.
        conn.execute("SET LOCAL statement_timeout='120s'")
        old_start=perf_counter()
        old_rows=conn.execute(*baseline['queries'][-1]).fetchall()
        old_ms=(perf_counter()-old_start)*1000
        for _ in range(3):
            conn.execute("SET LOCAL statement_timeout='5500ms'")
            proxy=Capture(conn)
            start=perf_counter()
            output=engine.event_followups(proxy,data['events'],data['params'],vector=data['vector'],occupied_ids=data['occupied'])
            elapsed=(perf_counter()-start)*1000
            trials.append(elapsed)
            print(f"개선 후속 기사 SQL: {elapsed:.1f}ms",flush=True)
        conn.execute("SET LOCAL statement_timeout='120s'")
        new_rows=conn.execute(*proxy.queries[-1]).fetchall()
        # event_followups의 최종 배정도 같은 원시 행을 사용한다.
        equal=json.dumps(old_rows,sort_keys=True,default=str)==json.dumps(new_rows,sort_keys=True,default=str)
        final_equal=baseline['results']==json.loads(json.dumps([[list(k),v] for k,v in output.items()],default=str))
        report={'original_sql_ms_same_snapshot':old_ms,'optimized_ms':trials,'raw_rows_equal':equal,
                'raw_row_count':len(new_rows),'final_results_equal_to_capture':final_equal,
                'followup_articles':sum(map(len,output.values()))}
        save('followups_comparison.json',report)
        print(json.dumps(report,ensure_ascii=False),flush=True)
        if not equal or max(trials)>=5500:
            raise RuntimeError('결과/시간 검증 실패')
        for label,(query,values) in [('before',baseline['queries'][-1]),('after',proxy.queries[-1])]:
            plan=conn.execute('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) '+query,values).fetchone()
            save('followups_plan_'+label+'.json',plan)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['capture','compare'])
    args=parser.parse_args()
    globals()[args.action]()
