# 📌 DNA (DICE News Archive)

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?style=flat-square&logo=postgresql&logoColor=white)
![React](https://img.shields.io/badge/React-61DAFB?style=flat-square&logo=react&logoColor=black)
![Vite](https://img.shields.io/badge/Vite-646CFF?style=flat-square&logo=vite&logoColor=white)
![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-06B6D4?style=flat-square&logo=tailwindcss&logoColor=white)
![n8n](https://img.shields.io/badge/n8n-EA4B71?style=flat-square&logo=n8n&logoColor=white)

## 📖 프로젝트 소개
이 프로젝트는 **동아일보 기자의 후속 취재를 위한 AI 뉴스 검색·이슈 타임라인** 서비스입니다.

기억나는 키워드나 사건을 질문으로 입력하면 관련 기사를 찾고, 같은 사건의 보도를 묶어 연·월별 흐름을 보여 줍니다. 검색 결과로 트렌드 분석 보고서를 만들어 PDF로 저장할 수 있습니다.

- 데이터 규모(2026-12-04 기준) — 빅카인즈와 네이버 뉴스에서 수집한 주요 일간지 12곳의 기사 약 169만 건(1,694,679건), 사건 묶음 약 21만 개
- 수집: 빅카인즈와 네이버 뉴스. 저장소의 n8n 워크플로는 주요 일간지 12곳을 매시간 수집합니다.
- 검색과 집계에는 기사 제목·키워드·언론사·보도일·원문 링크 등 메타데이터를 사용합니다.

## 🛠 기술 스택
- **Backend**: Python, FastAPI, Uvicorn, psycopg 3
- **Database**: PostgreSQL + pgvector, 의미 검색용 HNSW 인덱스
- **AI/NLP**: OpenAI API(GPT), multilingual-e5-base 제목 임베딩(768차원, sentence-transformers), Kiwi 형태소 분석
- **Frontend**: React 19, Vite 6, Tailwind CSS 4
- **Data Pipeline**: n8n(네이버 뉴스 검색 API, 매시간), Docker
- **외부 접속**: Tailscale Funnel

## 🚀 실행 방법

### 1️⃣ 저장소 클론
```bash
git clone https://github.com/dudqls4796/dna-news-research.git
```

### 2️⃣ 프로젝트 폴더 이동
```bash
cd dna-news-research
```

### 3️⃣ 패키지 설치
```bash
# 백엔드 (Python 가상환경)
cd 1_검색서버_8010/백엔드
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# 프론트엔드
cd ../../6_프론트엔드_소스
npm install
npm run build -- --configLoader runner   # dist 폴더 생성
```

### 4️⃣ DB·OpenAI 연결 설정
`.env.example`을 `.env`로 복사한 뒤 DB 접속 정보, `OPENAI_API_KEY`, `OPENAI_MODEL`을 설정합니다. 설정 파일은 로컬에 보관합니다.

### 5️⃣ 서버 실행
```powershell
# 검색 서버 (8010)
$env:SEARCH_PORT='8010'; $env:FRONTEND_DIST='<6_프론트엔드_소스\dist 경로>'; $env:REQUIRE_LOGIN='1'
.venv\Scripts\python.exe -X utf8 search\app.py

# 임베딩·사건 묶음 서버 (8011) — vbs는 같은 백엔드 폴더의 .venv를 쓰므로 3_임베딩서버_8011\백엔드에도 3️⃣처럼 .venv를 만든다
wscript 3_임베딩서버_8011\백엔드\db\start_embed_server.vbs

```
12개 언론사 필터를 적용하려면 이 저장소의 `n8n/naver_news_csv_workflow.json`을 n8n의 **Import from File**로 가져옵니다. 새 워크플로에서 네이버 API·PostgreSQL 자격 증명과 임베딩 요청 주소를 확인하고, 트리거의 시간대가 `Asia/Seoul`, 표현식이 `0 * * * *`인지 확인합니다. 기존 워크플로를 비활성화하고 진행 중인 실행이 끝나면 새 워크플로를 활성화합니다. 다음 정각 실행에서 **DB 저장** 노드의 성공과 적재 언론사를 확인합니다.

### 6️⃣ 브라우저 접속
브라우저에서 실행한 검색 서버의 8010 포트로 접속합니다. 외부 공유에는 Tailscale Funnel을 사용합니다. 회원가입 후 로그인하면 검색과 북마크를 이용할 수 있습니다.

## 📂 프로젝트 구조
```bash
📦 dna-news-research
 ┣ 📂 1_검색서버_8010          # 공유 검색 서버 (FastAPI, 8010)
 ┃ ┗ 📂 백엔드
 ┃   ┣ 📂 search
 ┃   ┃ ┣ 📜 app.py             # API 라우트·로그인 게이트·화면 제공
 ┃   ┃ ┣ 📜 engine.py          # 검색·사건 묶음 조회·타임라인·월별 통계·캐시
 ┃   ┃ ┣ 📜 accounts.py        # 회원가입·로그인·북마크 API
 ┃   ┃ ┣ 📜 prompts.py         # 검색어 별칭·질문 해석 규칙
 ┃   ┃ ┣ 📜 cli.py             # 명령줄 검색
 ┃   ┃ ┗ 📜 test_*.py          # 테스트
 ┃   ┣ 📂 db                   # DB 접속·임베딩 공용 모듈
 ┃   ┣ 📜 requirements.txt
 ┃   ┗ 📜 .env.example
 ┣ 📂 2_화면_8010              # 8010이 내보내는 빌드 결과 (index.html + assets)
 ┣ 📂 3_임베딩서버_8011         # 임베딩·사건 묶음 트리거 서버 (8011)
 ┃ ┗ 📂 백엔드/db
 ┃   ┣ 📜 embed_server.py      # POST /embed → 임베딩 → 사건 묶음 → 검색 캐시 준비
 ┃   ┣ 📜 embed_articles.py    # 제목 임베딩 계산
 ┃   ┣ 📜 group_events.py      # 사건 묶음 (코사인 0.92 이상, 3일 이내)
 ┃   ┣ 📜 load_bigkinds.py     # 빅카인즈 파일 적재
 ┃   ┗ 📜 start_embed_server.vbs
 ┣ 📂 4_n8n_네이버수집           # n8n 워크플로·전처리 코드·DB 저장 SQL
 ┣ 📂 5_DB스키마               # schema.sql, migrations
 ┣ 📂 6_프론트엔드_소스          # React 원본
 ┃ ┣ 📂 src
 ┃ ┃ ┣ 📂 assets               # 로고·폰트
 ┃ ┃ ┣ 📜 App.jsx              # 화면 전체 (검색·타임라인·추이·관련 기사·북마크)
 ┃ ┃ ┣ 📜 search.js            # 검색 API 호출·결과 정리
 ┃ ┃ ┣ 📜 account.js           # 로그인·북마크 API 호출
 ┃ ┃ ┣ 📜 TrendReport.jsx       # 트렌드 분석 보고서 목차·생성 결과
 ┃ ┃ ┣ 📜 articlePrint.js      # PDF 저장
 ┃ ┃ ┗ 📜 main.jsx
 ┃ ┣ 📜 index.html
 ┃ ┣ 📜 vite.config.js
 ┃ ┗ 📜 package.json
 ┣ 📂 docs                     # 실행 화면 이미지
 ┗ 📜 README.md
```

### 데이터 흐름
1. n8n이 매시간 네이버 뉴스 검색 API에서 기사 메타데이터를 받아 PostgreSQL에 저장합니다.
2. 임베딩 서버가 제목 임베딩과 사건 묶음을 계산하고 검색 캐시를 준비합니다.
3. 자연어 질문은 OpenAI API로 검색 조건을 추출합니다. 질문에 맞게 필수어와 보조어, 날짜 조건을 보정합니다.
4. PostgreSQL에서 키워드·기간·언론사 조건과 제목 벡터 유사도를 함께 조회합니다. pgvector HNSW 인덱스로 의미 검색 후보를 찾습니다.
5. 사건 묶음과 월별 집계를 화면에 표시합니다. 타임라인과 보고서의 문장 생성에는 OpenAI API를 사용합니다. OpenAI 요청에는 질문, 기사 제목·키워드와 기능에 필요한 발행일·언론사·기사 식별자·집계 등 메타데이터가 포함됩니다.

## 📌 주요 라이브러리
- fastapi, uvicorn
- psycopg 3, pgvector
- sentence-transformers, torch (임베딩)
- kiwipiepy (형태소 분석)
- react, react-dom, vite, tailwindcss

## ✨ 주요 기능
- 회원가입·로그인 (로그인해야 이용 가능)
- 자연어 질문 및 세부 검색, 질문 해석 보정과 pgvector HNSW 의미 검색
- 같은 사건 보도 묶음 (동일 보도·후속 기사 보기)
- 이슈 타임라인 (월별 주요 사건 최대 3개, ‘기사가 몰린 달’에서 해당 월로 이동)
- 월별 트렌드 (연도별 보도량 그래프, 동일 보도를 포함한 기사 수, 그달 보도 언론사가 가장 많은 주요 이슈)
- 트렌드 분석 보고서 (목차 선택·추가, 근거 기사 각주, PDF 저장)
- 모바일 화면 (검색·타임라인·관련 기사에 맞춘 세로 배치)
- 관련 기사 최신순·관련도순 정렬, 결과 내 검색
- 북마크 (검색어별 폴더, 일괄 저장·해제)
- CSV·PDF(원문 링크 포함) 저장, 원문 링크 복사

## 📸 실행 화면
‘김도영’ 검색 결과입니다.

**이슈 타임라인 · 기사가 몰린 달**

![이슈 타임라인](docs/timeline.jpg)

**월별 트렌드 · 월별 기사 수와 주요 이슈**

![월별 트렌드](docs/trend.jpg)

**관련 기사 · 결과 내 검색 및 동일 보도**

![관련 기사](docs/articles.jpg)

**트렌드 분석 보고서 · 목차와 생성 결과**

![트렌드 분석 보고서](docs/report.jpg)

## 👩‍💻 개발자
| 이름 | 역할 |
|---|---|
| 이영빈 (팀장) | 총괄/PM, 백엔드 |
| 김요나 | 텍스트 처리, 주제 분석·분류 |
| 김현수 | 테스트 |
| 박준범 | 유사 기사 묶기 및 검증 |
| 임정현 | UI 및 UX |


