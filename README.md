# DocVec

DocVec은 사내 문서를 올리면 사용자의 권한에 맞춰 검색하고, 근거 문서를 붙여 답변하는 문서 RAG 플랫폼입니다. 문서 권한과 보안 등급, 답변 추적 기록을 검색과 답변 단계에 기본으로 넣는 것을 목표로 합니다. 고객사 서버에 직접 설치하는 온프레미스 배포를 전제로 합니다.

이 저장소는 v3 개발본입니다. docvec-v2(Project_2)의 커밋 `1254b7a`에서 갈라져 나왔습니다. Project_2는 운영과 데모의 기준점으로 동결되어 버그 수정만 받습니다. v3의 제품 요구사항은 `.claude/prds/agentic-rag-governance-v3.prd.md`에 있습니다.

## 이름의 뜻

초기 기획 문서(`docs/plan/MASTER_INTEGRATED_KO_UPDATED (1).md`)는 DocVec을 Document Structuring Solution으로 소개합니다.

## 주요 기능

- **권한 기반 검색:** 그룹, 문서별 접근 허용, 보안 등급 3단계로 검색 범위를 정합니다. 권한이 없는 문서는 검색과 답변에 쓰이지 않습니다.
- **근거 추적:** 답변마다 참조한 문서와 청크를 기록하고, 이 기록으로 AI 기본법 관련 근거 자료를 만듭니다. 민감정보가 든 원문은 관리자 승인을 받은 사용자에게만 기간을 정해 열어 줍니다.
- **문서 처리 워크플로우:** PDF, DOCX, HWP, HWPX, XLSX, PPTX, CSV, TXT, MD, HTML, 이미지를 받습니다. 정제, 사전 적용, 개인정보 탐지, 청킹, 임베딩 단계를 워크플로우 편집기에서 연결해 구성합니다.
- **하이브리드 검색:** 키워드 색인과 벡터 검색을 함께 쓰고, bge-reranker-v2-m3로 결과를 다시 정렬합니다. 질문을 나눠 찾는 심층 검색은 사용자가 골라서 쓰는 옵션입니다.
- **로컬 우선 답변:** 로컬 LLM(Qwen2.5 3B, 7B)으로 답합니다. 외부 모델은 문서의 보안 등급이 허용하는 경우에만 씁니다. 답변은 스트리밍으로 전달됩니다.
- **사내 계정 연동:** AD(LDAP) 로그인, OIDC 로그인, 파일 서버(SMB)와 서버 로컬 폴더 커넥터를 지원합니다. OIDC는 아직 실제 로그인 서버와 연동해 시험하지 않았습니다.
- **외부 에이전트 연결(MCP):** `/api/v1/mcp` 엔드포인트에 개인 접근 토큰으로 접속합니다. 기본값은 꺼져 있으며 `MCP_ENABLED=true`로 켭니다. 하루 호출 상한은 `MCP_CALLS_PER_DAY`로 정합니다(기본 20,000회).
- **문서 버전과 품질 평가:** 문서 버전의 수명주기를 관리하고, 골든 쿼리로 검색과 답변 품질을 회귀 평가합니다.
- **운영 기능:** 알림, Prometheus 형식 지표(`/api/v1/admin/metrics`), 백업 스크립트(`scripts/backup.sh`)를 제공합니다.

## 구성 요소

| 서비스 | 역할 | 기술 | 호스트 포트 |
|---|---|---|---|
| `caddy` | HTTPS 리버스 프록시. 외부 접속의 유일한 입구입니다. | Caddy 2.8.4 | 13443(HTTPS), 13080(HTTP) |
| `frontend` | 화면 정적 빌드 | React 18.3, Vite 6, TypeScript, nginx | 없음 |
| `api` | REST API 서버 | FastAPI, SQLAlchemy 2, Alembic, Python 3.11 | 127.0.0.1:18001 |
| `worker` | 일반 처리 블록 워커 | Celery 5.4 | 없음 |
| `worker-embed` | GPU 작업 워커(임베딩, LLM 호출) | Celery 5.4, BGE-M3 | 없음 |
| `worker-extract` | 텍스트 추출 워커(PDF 등) | Docling, EasyOCR, pypdfium2 | 없음 |
| `beat` | 주기 작업 스케줄러 | Celery beat | 없음 |
| `flower` | Celery 모니터링 화면 | Flower | 127.0.0.1:15556 |
| `postgres` | 메타데이터, 권한, 감사 기록 | PostgreSQL 16 | 127.0.0.1:15433 |
| `redis` | 작업 큐, 캐시, 호출 제한 | Redis 7.2 | 127.0.0.1:16380 |
| `qdrant` | 벡터와 키워드 색인 | Qdrant 1.18 | 127.0.0.1:16335, 16336 |
| `objectstore` | 원본 파일과 미리보기 저장소 | SeaweedFS(S3 호환) | 127.0.0.1:19002 |
| `llm` | 로컬 LLM 추론 서버 | Ollama 0.40 | 없음(내부 네트워크) |

포트는 같은 PC에서 Project_2와 함께 띄울 수 있도록 Project_2보다 10000 높게 잡았습니다. 자세한 값은 `.env.example` 상단을 봅니다. GPU가 한 장뿐이라면 두 스택의 `worker-embed`와 `worker-extract`를 동시에 띄우지 않습니다. CUDA 메모리가 경합해 문서 처리가 실패할 수 있습니다.

## 처음 띄우기

1. `.env.example`을 `.env`로 복사하고 값을 채웁니다. `SECRET_KEY`와 `ENCRYPTION_KEY`는 `python -c "import secrets; print(secrets.token_hex(32))"`로 만듭니다. `FLOWER_BASIC_AUTH`는 `사용자:비밀번호` 형식입니다. `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`는 `.env.example`에 없으므로 직접 추가합니다. 이름은 MinIO지만 지금은 SeaweedFS 저장소의 접속 키로 쓰입니다. Compose 파일은 이 값이 비어 있으면 기동을 거부합니다.
2. 서비스를 띄웁니다. `docker compose up -d`를 실행하면 `api`가 시작할 때 `alembic upgrade head`로 DB 마이그레이션을 먼저 적용합니다.
3. 임베딩과 재순위 모델을 받습니다. 최초 한 번만 실행하며 `model_cache` 볼륨에 남습니다. `docker compose exec worker-embed poetry run python -m app.pipeline.download_models`
4. LLM 모델을 받습니다. `docker compose exec llm ollama pull qwen2.5:3b-instruct-q4_K_M`
5. 첫 관리자 계정을 만듭니다. 사용 중인 관리자가 없을 때 `.env`의 `ADMIN_SIGNUP_CODE`를 넣고 회원가입 화면에서 코드를 입력하면 관리자로 가입됩니다. 첫 관리자를 만든 뒤에는 이 값을 비웁니다.
6. 화면에 접속합니다. `caddy/Caddyfile`에 적힌 서버 주소로 HTTPS 접속합니다. 자체 서명 인증서를 쓰므로 브라우저 경고가 뜨는 것이 정상입니다. `docker compose ps`로 서비스가 모두 떠 있는지 확인합니다.

## 테스트

백엔드 테스트는 `api` 컨테이너 안에서 실행합니다. 전체 테스트는 라인 커버리지 80% 미만이면 실패합니다.

```bash
docker compose exec -T api sh -c "cd /app && /app/.venv/bin/pytest -q -p no:cacheprovider"
```

일부 테스트는 실제 PostgreSQL이 필요합니다. 기본 주소는 `backend/tests/conftest.py`의 `TEST_DATABASE_URL`에 있습니다. Git Bash에서는 명령 앞에 `MSYS_NO_PATHCONV=1`을 붙입니다.

프런트엔드는 `frontend/` 폴더에서 실행합니다. CI와 같은 방식으로 설치합니다.

```bash
npm install --legacy-peer-deps
npx tsc --noEmit -p .
npx eslint src
npx vitest run
npm run build
```

Active Directory 연동은 개발 전용 AD DC 컨테이너로 확인할 수 있습니다. `docker-compose.dev-directory.yml`을 함께 지정하고 `dev-directory` 프로파일로 띄웁니다. 운영 배포에는 포함하지 않습니다.

## 폴더 구조

| 경로 | 내용 |
|---|---|
| `backend/` | FastAPI 앱(`app/`), Alembic 마이그레이션(`alembic/`), 테스트(`tests/`) |
| `frontend/` | React 화면 |
| `caddy/` | HTTPS 리버스 프록시 설정 |
| `scripts/` | 백업, 복원, 정리, E2E 스모크 테스트 스크립트 |
| `dev/` | 개발 전용 AD DC 이미지 |
| `docs/` | 설계서, 기술문서, 운영 가이드 |
| `docker-compose.yml` | 운영 스택 정의 |
| `.github/workflows/` | CI 정의(백엔드 테스트, 프런트엔드 검사와 빌드) |

## 문서

문서는 `docs/`에 있습니다. 처음 보는 분은 `docs/인수인계서.md`부터 읽습니다. 기능별 알고리즘은 `docs/기술문서_시스템_아키텍처.md`, 장애 대응과 운영 절차는 `docs/유지보수_가이드.md`에 있습니다. 문서 목록과 우선순위는 `docs/README.md`를 봅니다.
