"""승인된 12개 언론사 외 데이터 정리. backup → delete → vacuum → audit 순서.

접속 설정은 load_bigkinds.connection_options로만 전달하며 오류 값은 출력하지 않는다.
CSV 백업과 해시·파싱 행 수·실DB 행 수가 모두 일치해야 삭제할 수 있다.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg import sql

from load_bigkinds import DEFAULT_ENV, ROOT, connection_options
from publisher_scope import ALLOWED_PUBLISHERS

BACKUP = ROOT / "백업/DB_12개언론사외_20261204"
EXPECTED = {
    "articles": 514501, "article_sources": 514501, "article_keywords": 7124689,
    "article_categories": 815930, "article_groups": 359572,
    "article_embeddings": 514501, "favorites": 1,
}
CHILDREN = [name for name in EXPECTED if name != "articles"]
BATCH_SIZE = 2_000


def save(name, data):
    path = BACKUP / name
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, default=str)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def connect():
    if not os.environ.get("BIGKINDS_DSN"):
        raise RuntimeError("BIGKINDS_DSN이 주입된 환경에서 실행하세요. .env 파일은 읽지 않습니다.")
    return psycopg.connect(**connection_options(DEFAULT_ENV), autocommit=True,
                          connect_timeout=10, application_name="dice_publisher_cleanup",
                          options="-c lock_timeout=1000 -c statement_timeout=300000 -c max_parallel_workers_per_gather=0 -c jit=off")


def targets(conn):
    conn.execute("""CREATE TEMP TABLE prune_targets AS SELECT a.id FROM articles a
        WHERE NOT EXISTS (SELECT 1 FROM article_sources s WHERE s.article_id=a.id
                          AND s.publisher=ANY(%s::text[]))""", (list(ALLOWED_PUBLISHERS),))
    conn.execute("CREATE UNIQUE INDEX ON prune_targets(id)")
    conn.execute("ANALYZE prune_targets")


def counts(conn, target_table="prune_targets"):
    result = {}
    for table in EXPECTED:
        key = "id" if table == "articles" else "article_id"
        result[table] = conn.execute(sql.SQL("SELECT count(*) FROM {} t JOIN {} x ON x.id=t.{}")
                                    .format(sql.Identifier(table), sql.Identifier(target_table),
                                            sql.Identifier(key))).fetchone()[0]
        print(f"대상 {table}={result[table]}", flush=True)
    return result


def file_info(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream)
        columns = next(reader)
        rows = 0
        for row in reader:
            if len(row) != len(columns):
                raise RuntimeError("CSV 열 수 불일치")
            rows += 1
    return {"rows": rows, "columns": columns, "bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def export(conn, name, query, *, directory=None):
    path = (directory if directory is not None else BACKUP) / f"{name}.csv"
    with path.open("xb", buffering=8 * 1024 * 1024) as stream, conn.cursor() as cur:
        with cur.copy(sql.SQL("COPY ({}) TO STDOUT WITH (FORMAT CSV, HEADER, ENCODING 'UTF8')").format(query)) as copy:
            for block in copy:
                stream.write(block)
        stream.flush()
        os.fsync(stream.fileno())
    info = file_info(path)
    print(f"백업 검증 {name}={info['rows']}행, {info['bytes']}바이트", flush=True)
    return info


def snapshot(conn):
    return {
        "articles": conn.execute("SELECT count(*) FROM articles").fetchone()[0],
        "publishers": conn.execute("SELECT count(DISTINCT publisher) FROM article_sources").fetchone()[0],
        "groups": conn.execute("SELECT count(DISTINCT group_id) FROM article_groups").fetchone()[0],
        "grouped_articles": conn.execute("SELECT count(*) FROM article_groups").fetchone()[0],
        "monthly": conn.execute("""SELECT to_char(published_date,'YYYY-MM'), count(*),
            count(*) FILTER (WHERE source_id LIKE 'naver:%'),
            count(*) FILTER (WHERE source_id NOT LIKE 'naver:%')
            FROM articles GROUP BY 1 ORDER BY 1""").fetchall(),
    }


def backup():
    BACKUP.mkdir(parents=True, exist_ok=True)
    if any(BACKUP.glob("*.csv")):
        raise RuntimeError("기존 백업 덮어쓰기 금지")
    free = shutil.disk_usage(BACKUP).free
    if free < 40 * 1024**3:
        raise RuntimeError("백업과 DB 작업용 여유 공간 40GiB 미만")
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "free_bytes_before": free,
                "allowed_publishers": ALLOWED_PUBLISHERS, "expected": EXPECTED, "verified": False, "files": {}}
    save("manifest.json", manifest)
    with connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute("SET LOCAL statement_timeout=0")
        targets(conn)
        manifest["counts"] = counts(conn)
        manifest["before"] = snapshot(conn)
        save("manifest.json", manifest)
        manifest["approved_counts_match"] = manifest["counts"] == EXPECTED
        if not manifest["approved_counts_match"]:
            print("사전 조사 행 수 불일치: 백업만 계속하며 삭제는 금지합니다.", flush=True)
        # 자식 FK가 늘었다면 백업하지 않은 CASCADE 삭제를 허용하지 않는다.
        fks = conn.execute("""SELECT conrelid::regclass::text, pg_get_constraintdef(oid)
            FROM pg_constraint WHERE contype='f' AND confrelid='articles'::regclass""").fetchall()
        if {r[0] for r in fks} != set(CHILDREN):
            raise RuntimeError("예상하지 못한 기사 참조 테이블")
        manifest["foreign_keys"] = fks
        manifest["schema"] = conn.execute("""SELECT table_name,column_name,data_type,udt_name,is_nullable,column_default
            FROM information_schema.columns WHERE table_schema='public' ORDER BY table_name,ordinal_position""").fetchall()
        for table in EXPECTED:
            key = "id" if table == "articles" else "article_id"
            query = sql.SQL("SELECT t.* FROM {} t JOIN prune_targets x ON x.id=t.{}").format(
                sql.Identifier(table), sql.Identifier(key))
            manifest["files"][table] = export(conn, table, query)
            save("manifest.json", manifest)
            if manifest["files"][table]["rows"] != manifest["counts"][table]:
                raise RuntimeError("백업 행 수 불일치: 삭제 금지")
        conn.execute("""CREATE TEMP TABLE affected_groups AS SELECT DISTINCT g.group_id
            FROM article_groups g JOIN prune_targets t ON t.id=g.article_id""")
        conn.execute("CREATE UNIQUE INDEX ON affected_groups(group_id)")
        # 대표 변경 및 단독 묶음 제거도 되돌릴 수 있게 생존 기사 연결까지 포함한다.
        manifest["files"]["affected_groups"] = export(conn, "affected_groups", sql.SQL(
            "SELECT g.* FROM article_groups g JOIN affected_groups x USING(group_id)"))
        manifest["files"]["target_ids"] = export(conn, "target_ids", sql.SQL("SELECT id FROM prune_targets ORDER BY id"))
        manifest["verified"] = True
        save("manifest.json", manifest)
    write_restore(manifest)
    print("전체 백업 검증 완료. 아직 삭제하지 않았습니다.", flush=True)


def resume_backup():
    """중단된 CSV의 해시·행 수를 다시 검사하고 누락 파일만 채운다. DB 변경 없음."""
    manifest = json.loads((BACKUP / "manifest.json").read_text(encoding="utf-8"))
    free = shutil.disk_usage(BACKUP).free
    if free < 40 * 1024**3:
        raise RuntimeError("여유 공간 40GiB 미만")
    manifest["verified"] = False
    manifest["resumed_at"] = datetime.now(timezone.utc).isoformat()
    manifest["free_bytes_resume"] = free
    save("manifest.json", manifest)
    with connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute("SET LOCAL statement_timeout=0")
        targets(conn)
        current = counts(conn)
        manifest["counts"] = current
        manifest["before"] = snapshot(conn)
        manifest["approved_counts_match"] = current == EXPECTED
        fks = conn.execute("""SELECT conrelid::regclass::text, pg_get_constraintdef(oid)
            FROM pg_constraint WHERE contype='f' AND confrelid='articles'::regclass""").fetchall()
        if {r[0] for r in fks} != set(CHILDREN):
            raise RuntimeError("예상하지 못한 기사 참조 테이블")
        manifest["foreign_keys"] = fks
        for table in EXPECTED:
            path = BACKUP / f"{table}.csv"
            if path.exists():
                info = file_info(path)
                if info != manifest["files"].get(table) or info["rows"] != current[table]:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
                    preserved = BACKUP / f"{table}.incomplete_{stamp}.csv"
                    path.rename(preserved)
                    manifest.setdefault("incomplete_files", []).append({"name": preserved.name, **info})
                    print(f"미완성 {table}={info['rows']}행 보존 후 다시 백업", flush=True)
                else:
                    print(f"기존 백업 재검증 {table}={info['rows']}", flush=True)
            if not path.exists():
                key = "id" if table == "articles" else "article_id"
                info = export(conn, table, sql.SQL("SELECT t.* FROM {} t JOIN prune_targets x ON x.id=t.{}")
                              .format(sql.Identifier(table), sql.Identifier(key)))
                if info["rows"] != current[table]:
                    raise RuntimeError("추가 백업 행 수 불일치")
            manifest["files"][table] = info
            save("manifest.json", manifest)
        conn.execute("""CREATE TEMP TABLE affected_groups AS SELECT DISTINCT g.group_id
            FROM article_groups g JOIN prune_targets t ON t.id=g.article_id""")
        conn.execute("CREATE UNIQUE INDEX ON affected_groups(group_id)")
        for name, query in (
            ("affected_groups", "SELECT g.* FROM article_groups g JOIN affected_groups x USING(group_id)"),
            ("target_ids", "SELECT id FROM prune_targets ORDER BY id"),
        ):
            path = BACKUP / f"{name}.csv"
            if path.exists():
                info = file_info(path)
                if info != manifest["files"].get(name):
                    raise RuntimeError("추가 백업 해시 불일치")
            else:
                info = export(conn, name, sql.SQL(query))
            manifest["files"][name] = info
            save("manifest.json", manifest)
        manifest["verified"] = True
        save("manifest.json", manifest)
    write_restore(manifest)
    print("백업 완료. 승인 수치 일치=" + str(manifest["approved_counts_match"]), flush=True)


def write_restore(manifest):
    lines = ["\\set ON_ERROR_STOP on", "BEGIN;", "SET LOCAL lock_timeout='2s';"]
    bundles = [(BACKUP, manifest)]
    if supplement := manifest.get("supplement"):
        bundles.append((BACKUP / supplement["directory"], supplement))
    for directory, bundle in bundles:
        for table in ("articles", *(t for t in CHILDREN if t != "article_groups")):
            columns = ",".join('"' + x + '"' for x in bundle["files"][table]["columns"])
            csv_path = (directory / f"{table}.csv").relative_to(BACKUP).as_posix()
            lines.append(f"\\copy {table} ({columns}) FROM '{csv_path}' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')")
    lines += ["CREATE TEMP TABLE restore_groups (LIKE article_groups INCLUDING DEFAULTS);",
              "\\copy restore_groups FROM 'affected_groups.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')"]
    if supplement:
        csv_path = (bundles[-1][0] / "affected_groups.csv").relative_to(BACKUP).as_posix()
        lines += ["CREATE TEMP TABLE restore_supplement_groups (LIKE article_groups INCLUDING DEFAULTS);",
                  f"\\copy restore_supplement_groups FROM '{csv_path}' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')",
                  "DELETE FROM restore_groups g USING restore_supplement_groups s WHERE g.article_id=s.article_id;",
                  "INSERT INTO restore_groups SELECT * FROM restore_supplement_groups;"]
    lines += [
              "DELETE FROM article_groups g USING restore_groups r WHERE g.article_id=r.article_id;",
              "INSERT INTO article_groups SELECT * FROM restore_groups;", "COMMIT;"]
    (BACKUP / "restore.sql").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (BACKUP / "README.md").write_text("""# 12개 언론사 외 기사 복원 백업

2026-12-04 사용자가 영구 삭제를 승인한 기사 및 연결 행의 PostgreSQL COPY CSV 백업이다. 본문은 없다.
manifest.json의 expected/counts/files.rows를 비교하고 SHA-256과 CSV 파싱 행 수를 모두 검증했다.
articles 514,501 / article_sources 514,501 / article_keywords 7,124,689 / article_categories 815,930 /
article_groups는 manifest.counts의 실제 행 수를 따른다. 사전 조사값 359,572와 다르면 삭제를 중단한다.
article_embeddings 514,501 / favorites 1행이 필수 백업이다.
affected_groups.csv에는 영향을 받는 묶음의 생존 기사 연결도 있어 대표 변경과 단독 묶음 제거를 되돌릴 수 있다.
target_ids.csv는 삭제 대상 ID를 고정한다. manifest에는 당시 전체·월별 건수와 열 정의가 있다.

## 복원 절차
1. 수집 및 사용자 쓰기가 없는 유지보수 시간에 현재 DB를 별도 백업한다. 먼저 격리 DB에서 복원을 검증한다.
2. 이 저장소의 동일 스키마가 있고 users/favorite_folders 등 참조 부모가 보존되어 있는 DB를 사용한다.
   이 백업은 전체 DB 신규 구축용 덤프가 아니다. 사용자/폴더가 사라졌으면 별도 전체 백업에서 먼저 복원한다.
3. `python 백엔드/db/prune_publishers.py verify`로 파일 해시와 행 수를 검사한다.
4. 이미 삭제된 기사 ID/source_id/url이 재사용되지 않았는지 확인한다. 충돌을 임의로 덮어쓰지 않는다.
5. PowerShell에서 백업 폴더로 이동한 뒤 psql의 안전한 인증 환경에서
   `psql -X -v ON_ERROR_STOP=1 -f restore.sql`을 실행한다. COPY 경로는 백업 폴더 기준 상대 경로다.
   비밀번호를 명령행에 넣거나 .env 내용을 출력하지 않는다. 오류 시 단일 복원 트랜잭션 전체를 롤백한다.
   기사 → 출처/키워드/분류/임베딩/즐겨찾기 → 원래 묶음 연결 순으로 복원한다.
   복원은 삭제 전 데이터 정책으로 되돌리는 작업이다. 수집/검색 정책의 별도 조정 여부도 확인한다.
6. target_ids.csv와 조인한 테이블별 건수를 manifest.counts와 비교하고 원래 묶음 대표를 확인한다.
   기존 시퀀스는 삭제로 감소하지 않으므로 동일 DB 복원에 재설정이 필요 없다.
7. VACUUM (ANALYZE)를 각 대상 테이블에 수행한다. VACUUM FULL은 사용하지 않는다.

실제 운영 DB에 복원 실행은 하지 않았다. 별도 복원 실행은 추가 사용자 지시가 필요하다.
""", encoding="utf-8")
    if "counts" in manifest:
        with (BACKUP / "README.md").open("a", encoding="utf-8") as out:
            out.write("\n## 행 수 검증 결과\n\n| 테이블 | 사전 조사 | DB·CSV 검증 |\n|---|---:|---:|\n")
            for table, expected in EXPECTED.items():
                out.write(f"| {table} | {expected:,} | {manifest['counts'][table]:,} |\n")
            out.write("\n승인 수치 일치 여부: " + str(manifest.get("approved_counts_match", False)) + "\n")
            out.write("검증된 CSV만 manifest.files에 나열된다. incomplete 파일과 폴더는 복원에 사용하지 않는다.\n")
            if supplement:
                out.write(f"\n추가 백업: `{supplement['directory']}/`. 테이블별 추가 행 수는 "
                          "`manifest.json`의 `supplement.counts`를 확인한다. 복원 SQL은 두 백업을 함께 사용한다.\n")


def verify():
    manifest = json.loads((BACKUP / "manifest.json").read_text(encoding="utf-8"))
    if not manifest["verified"]:
        raise RuntimeError("검증 완료 백업 없음")
    if not all((BACKUP / name).is_file() for name in ("README.md", "restore.sql")):
        raise RuntimeError("필수 백업 파일 또는 복원 절차 누락")
    ids = verify_bundle(BACKUP, manifest)
    if supplement := manifest.get("supplement"):
        extra_ids = verify_bundle(BACKUP / supplement["directory"], supplement)
        if ids & extra_ids:
            raise RuntimeError("원본과 추가 백업의 기사 ID가 겹칩니다.")
    return manifest


def verify_bundle(directory, bundle):
    required = set(EXPECTED) | {"affected_groups", "target_ids"}
    if not required.issubset(bundle["files"]):
        raise RuntimeError("필수 백업 파일 누락")
    if any(bundle["files"][name]["rows"] != bundle["counts"][name] for name in EXPECTED):
        raise RuntimeError("백업 manifest 행 수 불일치")
    for name, expected in bundle["files"].items():
        if file_info(directory / f"{name}.csv") != expected:
            raise RuntimeError("백업 무결성 불일치")
        print(f"파일 재검증 {name}={expected['rows']}", flush=True)
    ids = verify_target_ids(bundle, directory)
    if len(ids) != bundle["files"]["target_ids"]["rows"]:
        raise RuntimeError("기사 백업과 삭제 ID 불일치")
    return ids


def verify_target_ids(bundle, directory=None):
    directory = BACKUP if directory is None else directory

    def read_ids(name):
        with (directory / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
            return {int(row["id"]) for row in csv.DictReader(stream)}

    ids = read_ids("target_ids")
    if ids != read_ids("articles") or len(ids) != bundle["counts"]["articles"]:
        raise RuntimeError("기사 백업과 삭제 ID 불일치")
    return ids


def check_approved_counts(manifest):
    if manifest['counts'] != EXPECTED:
        for table, expected in EXPECTED.items():
            actual = manifest["counts"].get(table)
            if actual != expected:
                print(f"{table}: 승인 {expected:,}행, 백업 {actual}행", flush=True)
        raise RuntimeError("승인 수치와 백업 불일치: 삭제 금지")


def backup_additions(conn, manifest):
    conn.execute("""CREATE TEMP TABLE extra_targets AS
        SELECT p.id FROM prune_targets p
        WHERE NOT EXISTS (SELECT 1 FROM backed_targets b WHERE b.id=p.id)""")
    amount = conn.execute("SELECT count(*) FROM extra_targets").fetchone()[0]
    if amount == 0:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    directory = BACKUP / f"supplement_{stamp}"
    directory.mkdir()
    bundle = {"directory": directory.name, "created_at": datetime.now(timezone.utc).isoformat(),
              "counts": counts(conn, "extra_targets"), "files": {}}
    for table in EXPECTED:
        key = "id" if table == "articles" else "article_id"
        query = sql.SQL("SELECT t.* FROM {} t JOIN extra_targets x ON x.id=t.{}").format(
            sql.Identifier(table), sql.Identifier(key))
        bundle["files"][table] = export(conn, table, query, directory=directory)
    bundle["files"]["affected_groups"] = export(conn, "affected_groups", sql.SQL("""
        SELECT g.* FROM article_groups g
        JOIN (SELECT DISTINCT r.group_id FROM article_groups r
              JOIN extra_targets x ON x.id=r.article_id) touched USING (group_id)
    """), directory=directory)
    bundle["files"]["target_ids"] = export(conn, "target_ids",
        sql.SQL("SELECT id FROM extra_targets ORDER BY id"), directory=directory)
    verify_bundle(directory, bundle)
    if bundle["counts"]["articles"] != amount:
        raise RuntimeError("추가 백업 대상 기사 수 변경")
    manifest["supplement"] = bundle


def prepare_deletion(conn, manifest):
    """같은 DB 스냅샷에서 원본의 범위를 대조하고 추가분을 보존한다."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        fks = conn.execute("""SELECT conrelid::regclass::text FROM pg_constraint
            WHERE contype='f' AND confrelid='articles'::regclass""").fetchall()
        if {row[0] for row in fks} != set(CHILDREN):
            raise RuntimeError("백업 이후 기사 참조 테이블 변경: 삭제 금지")
        targets(conn)
        conn.execute("CREATE TEMP TABLE backed_targets(id bigint PRIMARY KEY)")
        with (BACKUP / "target_ids.csv").open("rb") as stream, conn.cursor() as cur:
            with cur.copy("COPY backed_targets FROM STDIN WITH (FORMAT CSV, HEADER)") as copy:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    copy.write(chunk)
        conn.execute("ANALYZE backed_targets")
        if conn.execute("""SELECT EXISTS (TABLE backed_targets EXCEPT TABLE prune_targets)""").fetchone()[0]:
            raise RuntimeError("원본 백업의 일부 기사가 현재 삭제 범위에 없습니다.")
        if counts(conn, "backed_targets") != manifest["counts"]:
            raise RuntimeError("원본 백업 대상의 실DB 참조 행 수가 변경되었습니다.")
        manifest.pop("supplement", None)
        backup_additions(conn, manifest)
        conn.execute("""CREATE TEMP TABLE deletion_batches AS
            SELECT id, (row_number() OVER (ORDER BY id)-1)/%s AS batch
            FROM prune_targets""", (BATCH_SIZE,))
        conn.execute("CREATE UNIQUE INDEX ON deletion_batches(id)")
        conn.execute("CREATE INDEX ON deletion_batches(batch)")
        conn.execute("ANALYZE deletion_batches")
        batch_counts = {}
        totals = {}
        extra = manifest.get("supplement", {}).get("counts", {})
        for table in EXPECTED:
            key = "id" if table == "articles" else "article_id"
            rows = dict(conn.execute(sql.SQL("""SELECT b.batch,count(*)
                FROM {} t JOIN deletion_batches b ON b.id=t.{} GROUP BY b.batch""")
                .format(sql.Identifier(table), sql.Identifier(key))).fetchall())
            batch_counts[table] = rows
            totals[table] = manifest["counts"][table] + extra.get(table, 0)
            if sum(rows.values()) != totals[table]:
                raise RuntimeError("삭제 예정 건수와 백업 행 수 불일치")
    write_restore(manifest)
    save("manifest.json", manifest)
    return batch_counts, totals


def delete():
    manifest = verify()
    check_approved_counts(manifest)
    with connect() as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(1802249406)").fetchone()[0]:
            raise RuntimeError("다른 정리 작업이 실행 중입니다.")
        if (BACKUP / "deleted.json").exists():
            raise RuntimeError("이미 시작한 삭제: 자동 재실행 금지, 진행 기록 먼저 확인")
        batch_counts, totals = prepare_deletion(conn, manifest)
        result = {"counts": dict.fromkeys(EXPECTED, 0), "expected": totals, "batches": [], "complete": False}
        save("deleted.json", result)
        for batch_id in sorted(batch_counts["articles"]):
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM deletion_batches WHERE batch=%s ORDER BY id", (batch_id,))]
            started = time.perf_counter()
            batch = {}
            with conn.transaction():
                conn.execute("SET LOCAL statement_timeout='30s'")
                locked = conn.execute("SELECT id FROM articles WHERE id=ANY(%s) ORDER BY id FOR UPDATE", (ids,)).fetchall()
                if len(locked) != len(ids):
                    raise RuntimeError("삭제 직전 기사 변경: 중단")
                if conn.execute("SELECT EXISTS (SELECT 1 FROM article_sources WHERE article_id=ANY(%s) AND publisher=ANY(%s))",
                                (ids, list(ALLOWED_PUBLISHERS))).fetchone()[0]:
                    raise RuntimeError("허용 언론사로 변경된 기사: 삭제 중단")
                for table in [*CHILDREN, "articles"]:
                    key = "id" if table == "articles" else "article_id"
                    batch[table] = conn.execute(sql.SQL("DELETE FROM {} WHERE {}=ANY(%s::bigint[])")
                                                .format(sql.Identifier(table), sql.Identifier(key)), (ids,)).rowcount
                if any(batch[t] != batch_counts[t].get(batch_id, 0) for t in EXPECTED):
                    raise RuntimeError("백업 이후 배치의 참조 행 수 변경: 배치 롤백")
            for table, count in batch.items():
                result["counts"][table] += count
            result["batches"].append({"last_id": ids[-1], "counts": batch, "seconds": round(time.perf_counter()-started, 3)})
            save("deleted.json", result)
            print(f"삭제 {result['counts']['articles']}/{totals['articles']} {result['batches'][-1]['seconds']}초", flush=True)
            time.sleep(0.1)
        result["complete"] = result["counts"] == totals
        save("deleted.json", result)
        if not result["complete"]:
            raise RuntimeError("삭제 누적 건수 불일치")


def member_vectors(members):
    """pgvector의 Vector를 그룹 계산용 float32 행렬로 변환한다."""
    import numpy as np

    return np.asarray([row[3].to_numpy() for row in members], dtype=np.float32)


def repair():
    """영향받은 묶음 내부만 기존 assign_groups/choose_representatives로 재계산한다."""
    deleted = BACKUP / "deleted.json"
    if not deleted.exists() or not json.loads(deleted.read_text(encoding="utf-8")).get("complete"):
        raise RuntimeError("삭제 완료 검증 전에는 묶음을 변경하지 않는다")
    from array import array
    from collections import defaultdict
    import numpy as np
    from pgvector.psycopg import register_vector
    from group_events import assign_groups, choose_representatives, THRESHOLD, WINDOW_DAYS

    manifest = json.loads((BACKUP / "manifest.json").read_text(encoding="utf-8"))
    bundles = [(BACKUP, manifest)]
    if supplement := manifest.get("supplement"):
        bundles.append((BACKUP / supplement["directory"], supplement))
    affected = defaultdict(set)
    for directory, bundle in bundles:
        group_file = directory / "affected_groups.csv"
        if file_info(group_file) != bundle["files"]["affected_groups"]:
            raise RuntimeError("묶음 백업 검증 실패")
        with group_file.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                affected[int(row['group_id'])].add(int(row['article_id']))
    progress = {"original_groups": len(affected), "processed": 0, "remaining_rows": 0, "new_groups": 0}
    group_ids = sorted(affected)
    with connect() as conn:
        register_vector(conn)
        for start in range(0, len(group_ids), 300):
            batch = group_ids[start:start + 300]
            with conn.transaction():
                rows = conn.execute("""SELECT g.group_id,g.article_id,a.published_date,e.embedding,
                    s.publisher='동아일보',g.summary FROM article_groups g
                    JOIN articles a ON a.id=g.article_id
                    JOIN article_embeddings e ON e.article_id=a.id
                    JOIN article_sources s ON s.article_id=a.id
                    WHERE g.group_id=ANY(%s) ORDER BY g.group_id,a.published_date,a.id FOR UPDATE OF g""", (batch,)).fetchall()
                groups = defaultdict(list)
                for row in rows:
                    if row[1] not in affected[row[0]]:
                        raise RuntimeError("백업 이후 묶음이 변경됨: 중단")
                    groups[row[0]].append(row)
                output = []
                for members in groups.values():
                    if len(members) < 2:
                        continue
                    ids = np.array([r[1] for r in members], dtype=np.int64)
                    days = np.array([r[2].toordinal() for r in members], dtype=np.int32)
                    vectors = member_vectors(members)
                    preferred = np.array([r[4] for r in members], dtype=np.bool_)
                    scores = vectors @ vectors.T
                    neighbors = [array('I', [j for j in range(len(ids)) if j != i and
                        abs(int(days[i])-int(days[j])) <= WINDOW_DAYS and scores[i,j] >= THRESHOLD])
                        for i in range(len(ids))]
                    leaders, _ = assign_groups(ids, days, neighbors)
                    leaders, _ = choose_representatives(ids, days, vectors, preferred, leaders)
                    progress['new_groups'] += len(set(int(g) for g in leaders if g >= 0))
                    output.extend((int(ids[i]),int(leader),int(ids[i])==int(leader),members[i][5])
                                  for i,leader in enumerate(leaders) if leader >= 0)
                conn.execute("DELETE FROM article_groups WHERE group_id=ANY(%s)", (batch,))
                with conn.cursor() as cur, cur.copy("COPY article_groups (article_id,group_id,is_representative,summary) FROM STDIN") as copy:
                    for row in output:
                        copy.write_row(row)
            progress['processed'] += len(batch)
            progress['remaining_rows'] += len(output)
            save('groups_repaired.json', progress)
            print(f"묶음 재계산 {progress['processed']}/{len(group_ids)}", flush=True)
            time.sleep(0.05)


def vacuum():
    with connect() as conn:
        conn.execute("SET statement_timeout=0")
        for table in EXPECTED:
            start = time.perf_counter()
            conn.execute(sql.SQL("VACUUM (ANALYZE) {}").format(sql.Identifier(table)))
            print(f"VACUUM ANALYZE {table}: {time.perf_counter()-start:.1f}초", flush=True)


def audit():
    with connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = snapshot(conn)
        result["outside_articles"] = conn.execute("""SELECT count(*) FROM articles a WHERE NOT EXISTS
            (SELECT 1 FROM article_sources s WHERE s.article_id=a.id AND s.publisher=ANY(%s))""",
            (list(ALLOWED_PUBLISHERS),)).fetchone()[0]
        result["invalid_groups"] = conn.execute("""SELECT count(*) FROM (SELECT group_id FROM article_groups
            GROUP BY group_id HAVING count(*)<2 OR count(*) FILTER(WHERE is_representative)<>1
            OR count(*) FILTER(WHERE article_id=group_id AND is_representative)<>1) x""").fetchone()[0]
        save("after.json", result)
        print(json.dumps(result, ensure_ascii=False), flush=True)


def duplicates():
    """기존 날짜·NFC/공백 정규화 제목·언론사 기준으로 11월 교차 출처 중복 목록만 저장."""
    sys.path.insert(0, str(ROOT / "백엔드"))
    from search.engine import normalized_article_title_sql
    with connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        query = sql.SQL(f"""
            WITH scoped AS MATERIALIZED (
                SELECT a.id,a.source_id,a.published_date,a.title,s.publisher,
                       {normalized_article_title_sql('a.title')} COLLATE "C" AS title_key
                FROM articles a JOIN article_sources s ON s.article_id=a.id
                WHERE a.published_date >= '2026-11-01' AND a.published_date < '2026-12-01'
                  AND s.publisher IN ({{}})
            ), ranked AS (
                SELECT *, min(id) OVER w AS keeper_id,
                       bool_or(source_id LIKE 'naver:%') OVER w AS has_naver,
                       bool_or(source_id NOT LIKE 'naver:%') OVER w AS has_bigkinds
                FROM scoped WINDOW w AS (PARTITION BY published_date,title_key,publisher)
            )
            SELECT id,keeper_id,source_id,published_date,publisher,title
            FROM ranked WHERE has_naver AND has_bigkinds AND id<>keeper_id ORDER BY id
        """).format(sql.SQL(',').join(map(sql.Literal, ALLOWED_PUBLISHERS)))
        info = export(conn, "november_cross_source_duplicates", query)
        result = {"candidates": info["rows"], "file": info,
                  "rule": "동일 발행일·동일 NFC/공백 정규화 제목·동일 언론사에서 최소 ID 유지",
                  "deleted": 0}
        save("duplicates_report.json", result)
        print(f"11월 교차 출처 중복 후보 {info['rows']}건. 삭제하지 않았습니다.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["backup", "resume_backup", "verify", "delete", "repair", "vacuum", "audit", "duplicates"])
    args = parser.parse_args()
    try:
        globals()[args.action]()
    except Exception as exc:
        # 접속 정보·SQL 값이 포함될 수 있는 예외 본문은 표시하지 않는다.
        print(f"작업 중단: {type(exc).__name__}, SQLSTATE={getattr(exc, 'sqlstate', None)}", flush=True)
        sys.exit(1)
