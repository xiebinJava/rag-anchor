# RAGAnchor

RAGAnchor is a vendor-neutral retrieval-augmented generation service.
M1 covers local Markdown/TXT ingest, PostgreSQL + pgvector persistence,
deterministic Fake embeddings for offline CI, hybrid retrieval, grounded
answers with citation validation, a versioned evaluation set, a backend-hosted
minimal query page, and an M2 local admin control plane (auth, catalog,
reindex jobs, source bindings, hosted admin UI). M3 adds a Postgres-backed
job worker (lease / retry / cancel), a controlled fixture sync adapter,
observability + query rate-limit hooks, a read-only `/ops` page, and
Compose services for `api` + `worker` (no Redis).

The public HTTP contract keeps `POST /api/v1/query` with the
`{code, msg, trace_id, data}` envelope. CI and local gates never require
external model or source credentials.

## Requirements

- Python 3.12
- [`uv`](https://github.com/astral-sh/uv)
- Docker (for PostgreSQL + pgvector)

## Local demo (one command)

From a clean checkout (Docker required):

```bash
uv sync --dev
cp .env.example .env   # once
bash scripts/dev_bootstrap.sh
uv run uvicorn rag_anchor.app:app --host 127.0.0.1 --port 8000 --reload
```

Or bootstrap and start together:

```bash
bash scripts/dev_up.sh
```

Then open [http://127.0.0.1:8000/](http://127.0.0.1:8000/).

`fixtures/knowledge/` includes English and Chinese sample docs. Try:

- `Which database does RAGAnchor use?`
- `RAGAnchor 用什么数据库`
- `找不到证据时会怎样`

If a later ingest fails with inconsistent `chunk_config_hash`, reset demo data and rebuild:

```bash
RAG_ANCHOR_RESET_KB=1 bash scripts/dev_bootstrap.sh
```

## Clean setup

```bash
uv sync --dev
cp .env.example .env
```

`.env.example` uses synthetic local-only values. Never commit a real `.env`,
access token, source document, or production configuration.

## Database

Start PostgreSQL with pgvector:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --wait --wait-timeout 120 postgres
```

Apply migrations:

```bash
uv run alembic upgrade head
```

The Compose service uses image `pgvector/pgvector:pg16`.
Health checks call `pg_isready`.

Local database settings live in two places (same values):

1. **Runtime for the app:** copy `.env.example` → `.env` (gitignored). The app
   reads `RAG_ANCHOR_DATABASE_URL`.
2. **Docker Postgres itself** gets its password from
   `RAG_ANCHOR_COMPOSE_DB_PASSWORD`. The development overlay publishes its host port.

For GUI database clients, use the discrete fields
(`host` / `port` / `user` / `password` / `db_name`) instead of only a URL:

| Field | Local value |
|---|---|
| Type | PostgreSQL |
| Host | `127.0.0.1` |
| Port | `5432` |
| Database | `rag_anchor_test` |
| User | `rag_anchor` |
| Password | `rag_anchor_local_dev_only` |

These are **synthetic local-only** credentials for Docker on your machine.
Commit `.env.example` and `docker-compose.yml`; never commit a real `.env` or
production passwords. Change the password before any shared or remote use.


## API + worker (M3)

Production-shaped local runs use **two processes** against the same Postgres:

1. **API** — accepts queries and enqueues jobs (`202` + `job_id` for reindex/sync).
2. **Worker** — claims jobs with `FOR UPDATE SKIP LOCKED`, heartbeats leases, runs
   `build_index` / `sync_kb`.

Do **not** set `RAG_ANCHOR_JOBS_SYNC=1` outside tests; that flag executes jobs
inside the API process for deterministic unit/API tests only.

### Compose release stack

```bash
if [ ! -e .env.deploy ]; then cp .env.example .env.deploy; fi
docker compose --env-file .env.deploy -p rag-anchor-release up -d --build
```

Open [the console](http://127.0.0.1:8080/console/). Nginx serves the built SPA and
proxies the API through the same loopback origin. Set `RAG_ANCHOR_CONSOLE_PORT`
to use another port. The migration container must finish successfully before
the API and Worker start. The project-scoped PostgreSQL volume holds the data.

A clean release uses Fake providers from `.env.example`. Keep deployment
configuration in `.env.deploy`. Use a fresh terminal for the Fake profile if
you previously exported real model variables. For a shared deployment,
configure a separate database password before first starting the database.
An existing database role keeps its current password until you change it in
PostgreSQL. Put shared access behind TLS, authentication and a query quota.

#### Optional OCR for scanned PDF uploads

Set `RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED=1` and
`RAG_ANCHOR_PDF_OCR_ENABLED=0` in `.env.deploy`. Deploy the migration, API,
ordinary Worker, console, and local OCR service together.

```bash
docker compose --env-file .env.deploy -p rag-anchor-release \
  -f docker-compose.yml -f docker-compose.pdf-ocr.yml up -d --build --wait
```

Once every ordinary Worker on the queue runs the new version and the OCR service
is healthy, set `RAG_ANCHOR_PDF_OCR_ENABLED=1` in `.env.deploy` and recreate the API.

```bash
docker compose --env-file .env.deploy -p rag-anchor-release \
  -f docker-compose.yml -f docker-compose.pdf-ocr.yml up -d --no-deps --wait api
```

The OCR service runs with networking disabled and recognizes Simplified Chinese
and English on scanned pages. Review the identified pages and confirm the import,
then use **启动解析** in the document row to publish it. The document keeps the
original PDF
and offers the searchable copy on the confirmed revision. PostgreSQL backups
include both files.

Keep the same Compose overlay for restarts. Before a rollback, disable new OCR
submissions and confirm, discard, or let outstanding previews expire. Apply the
[legacy application rollback procedure](#legacy-application-rollback). When
returning to the current release, restore the release image settings and the OCR
overlay. Confirmed searchable copies become downloadable again.

#### First use

1. Wait for `GET /health` on the console origin to return 200. Before the first
   `default` index is published, `GET /ready` returns 503 with code 40901.
2. Initialize the first administrator once. The credentials below are read
   directly from the terminal and the bootstrap token is discarded.

   ```bash
   python3 -c '
   import getpass, json, urllib.request

   data = json.dumps({"username": input("Administrator username: "),
                      "password": getpass.getpass("Administrator password: ")})
   request = urllib.request.Request(
       "http://127.0.0.1:8080/api/v1/auth/bootstrap",
       data=data.encode(), headers={"Content-Type": "application/json"})
   with urllib.request.urlopen(request, timeout=20) as response:
       print("Bootstrap HTTP", response.status)
   '
   ```

3. Log in at `/console/`. Create a knowledge base and upload
   `frontend/e2e/fixtures-data/management-note-a.md`. Confirm the preview,
   publish the index and wait for the task to succeed. In 知识问答, select the
   library, ask `ORBITAL_ACCEPTANCE` and open the citation. Its source should
   contain the same marker and remain visible after refreshing the page.
4. Publish an empty index in `default` to exercise the empty-library answer.
   Once the Worker finishes, `/ready` returns 200 and asking in `default`
   shows the no-answer message. A second bootstrap returns 409. Use the
   existing administrator to log in again.

#### Rebuild containers and keep the database

```bash
docker compose --env-file .env.deploy -p rag-anchor-release down
docker compose --env-file .env.deploy -p rag-anchor-release up -d --no-build
```

Plain `down` keeps the named volume. After startup, log in and re-open an
existing citation. Use `ps -a` to check the migration exit code and `logs api worker`
to diagnose startup or job failures.

#### Back up and restore into a separate project

Pause incoming writes and use the authenticated
`GET /api/v1/admin/jobs?status=pending` and `?status=running` filters to wait for
both totals to reach zero. Use Bash and `shasum` to create a private archive.
Keep its companion checksum and the private deployment configuration.

```bash
set -euo pipefail
umask 077
release_backup_dir="$(mktemp -d)"
release_src() {
  docker compose -f docker-compose.yml --env-file .env.deploy -p rag-anchor-release "$@"
}

release_src exec -T postgres sh -ec \
  'exec pg_dump --format=custom --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"' \
  > "$release_backup_dir/database.dump.tmp"
release_src exec -T postgres pg_restore --list \
  < "$release_backup_dir/database.dump.tmp" > /dev/null
mv "$release_backup_dir/database.dump.tmp" "$release_backup_dir/database.dump"
(cd "$release_backup_dir" && shasum -a 256 database.dump > database.dump.sha256)
printf 'Backup saved to %s\n' "$release_backup_dir"
```

Use the source release images and the same Embedding provider, model, version
and dimensions. The commands below use the default source image tags. When
restoring elsewhere, load the published images or rebuild from the matching
version first and set the image tags accordingly. Preserve the database and
application configuration in separate private files.

```bash
release_restore_project="rag-anchor-restore-$(date +%Y%m%d%H%M%S)"
cp .env.deploy "$release_backup_dir/restore.env"
release_dst() {
  RAG_ANCHOR_CONSOLE_PORT=8081 \
    RAG_ANCHOR_APP_IMAGE=rag-anchor-release-app:local \
    RAG_ANCHOR_CONSOLE_IMAGE=rag-anchor-release-console:local \
    docker compose -f docker-compose.yml --env-file "$release_backup_dir/restore.env" \
      -p "$release_restore_project" "$@"
}

release_existing=$(docker ps -aq --filter "label=com.docker.compose.project=$release_restore_project")
release_volumes=$(docker volume ls -q --filter "label=com.docker.compose.project=$release_restore_project")
test -z "$release_existing"
test -z "$release_volumes"
(cd "$release_backup_dir" && shasum -a 256 -c database.dump.sha256)
release_dst up -d --wait --wait-timeout 120 postgres
release_table_count=$(release_dst exec -T postgres sh -ec \
  'exec psql -XqAt -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"' <<'SQL'
SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname = 'public';
SQL
)
test "$release_table_count" = 0
release_dst exec -T postgres sh -ec \
  'exec pg_restore --exit-on-error --single-transaction --no-owner --no-privileges --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"' \
  < "$release_backup_dir/database.dump"
release_dst up -d --no-build
```

After a successful restore, sign in at `http://127.0.0.1:8081/console/` with
the backed-up administrator. Verify a known answer and citation before building
another index. Submit a new task on the restored instance to check its Worker.
If restore fails, leave the target application stopped and inspect the error.
Use a fresh isolated target for a retry. Keep the source backup outside the
repository and CI artifacts.

For direct API and database access during development, use
`-f docker-compose.yml -f docker-compose.dev.yml` on each Compose command. The
overlay publishes the API on loopback port 8000 and PostgreSQL on loopback port
5432. The Vite instructions below use this database port.

### Hybrid local (Compose Postgres only)

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --wait --wait-timeout 120 postgres
uv run alembic upgrade head
uv run uvicorn rag_anchor.app:app --host 127.0.0.1 --port 8000 --reload
# separate terminal:
uv run rag-anchor-worker
```

Useful M3 admin routes (Bearer required):

- `POST /api/v1/admin/knowledge-bases/{id}/sync` → `202` + `job_id`
- `GET /api/v1/admin/knowledge-bases/{id}/sync-runs`
- `POST /api/v1/admin/jobs/{id}/cancel`
- `GET /api/v1/admin/ops/status`

Sync fixtures under `fixtures/sync/` are synthetic (`fixture://…` URLs only).

## Ingest and index (synthetic fixtures)

Stage ready revisions from a local directory (no publish):

```bash
uv run python -m rag_anchor.cli ingest \
  --path ./fixtures/knowledge \
  --knowledge-base default \
  --stage-only
```

Build Fake embeddings for the knowledge-base snapshot and publish only after
integrity checks:

```bash
uv run python -m rag_anchor.cli index --knowledge-base default
```

Fake embeddings are deterministic hash vectors for pipeline verification.
They are **not** a semantic-quality model.

## Query API

```bash
uv run uvicorn rag_anchor.app:app --reload
```

- Health: `http://127.0.0.1:8000/health` (process liveness)
- Ready: `http://127.0.0.1:8000/ready` (DB + active index readiness)
- OpenAPI: `/docs`, `/redoc`, `/openapi.json`
- Query example (requires a published active index):

```bash
curl -s http://127.0.0.1:8000/api/v1/query   -H 'content-type: application/json'   -d '{"question":"Which database does RAGAnchor use?","top_k":3}'
```

The default runtime uses PostgreSQL + pgvector hybrid retrieval against the
configured knowledge base. Without a published active index, `/ready` and
`POST /api/v1/query` return readiness errors (`40901` / `50301` / `50302`)
instead of answering from Markdown fixtures. Fixture / keyword retrieval
remains available for unit tests and evaluation helpers only.

## Query page (M1.5)

After starting the API, open `/` in a browser for the minimal hosted query UI.
The page only calls `POST /api/v1/query` and shows answers, citations, no-answer,
and distinct error states (validation / not ready / unavailable). It ships as
static files from the backend—no Node toolchain.

```bash
uv run uvicorn rag_anchor.app:app --reload
# then open http://127.0.0.1:8000/
```

Public deployments must put authentication and rate limiting in front of this
page at the gateway. The page itself does not provide internet-facing access
control.

## Admin control plane (M2)

Protected management APIs use opaque Bearer tokens. Passwords are stored with
scrypt; tokens are stored hashed. Do **not** put a usable admin password in
`.env` — create the first admin via bootstrap.

```bash
# first admin only (409 if one already exists)
curl -sS -X POST http://127.0.0.1:8000/api/v1/auth/bootstrap \
  -H 'content-type: application/json' \
  -d '{"username":"admin","password":"choose-a-strong-local-password"}'

# login
curl -sS -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H 'content-type: application/json' \
  -d '{"username":"admin","password":"choose-a-strong-local-password"}'
```

Primary operator UI: Vite console at `/console/` (see **Frontend console**
below). Legacy compatibility pages on the API process until the parity gate:
[http://127.0.0.1:8000/admin](http://127.0.0.1:8000/admin) and
[http://127.0.0.1:8000/ops](http://127.0.0.1:8000/ops)
(token in `sessionStorage` only; unauthenticated HTML shows login and no catalog
or job/sync payloads). FastAPI does **not** host `frontend/dist` in this stage.

Useful admin routes (all require `Authorization: Bearer <token>`):

- `GET/POST /api/v1/admin/knowledge-bases`
- `POST /api/v1/admin/knowledge-bases/{id}/deactivate`
- `GET /api/v1/admin/knowledge-bases/{id}/documents`
- `GET /api/v1/admin/documents/{id}`
- `POST /api/v1/admin/documents/{id}/deactivate`
- `DELETE /api/v1/admin/documents/{id}` (soft-delete / purged)
- `POST .../reindex` → `202` + `job_id`; `GET /api/v1/admin/jobs/{job_id}`
- `GET/PUT /api/v1/admin/knowledge-bases/{id}/source-bindings`

`POST /api/v1/query` stays public and accepts optional `knowledge_base_id`
(default KB when omitted).


## Frontend console (`/console`)

The authenticated control plane SPA is a **Vite** app under `frontend/` with
production `base: "/console/"` and `build.assetsDir: "static"`. It is hosted by an
**independent nginx (or twin) static server**, not by FastAPI serving
`frontend/dist` in this stage.

### Local Vite development

```bash
# Terminal A — API (fake providers are fine for UI work)
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --wait --wait-timeout 120 postgres
uv run alembic upgrade head
uv run uvicorn rag_anchor.app:app --reload --port 8000

# Terminal B — Vite (proxies /api to the API; no CORS dependency)
cd frontend
npm ci
npm run dev
# open http://127.0.0.1:5173/console/
```

With the API running, use the first-use bootstrap command with port 8000 if the development database has no administrator.

Admin token stays in `sessionStorage` only (`rag_anchor_admin_token`); it is never
written to the URL, logs, or `localStorage`. On 401 the client clears the session
and returns to login.

### Production same-origin deploy

The Compose console service builds with `frontend/Dockerfile`. Nginx serves
`/console/` and proxies `/api/`, `/health`, `/ready`, and `/openapi.json` on the
same origin. Missing `/console/static/` assets return 404. Other console paths
support browser refresh through the SPA fallback. Interactive Swagger, ReDoc,
and the legacy API pages are available through the development API port.

The production Content Security Policy restricts scripts and API requests to
the console origin. The bundled configuration applies the upload limit and
returns the API error envelope on gateway 413s.

### Uploads and public query

- Text uploads accept **`.md` / `.markdown` / `.txt`**. Set
  `RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED=1` in the API and Worker to enable background
  previews for **`.docx` / `.pdf` / `.xlsx`**. PDF import uses the embedded text layer.
- The console exposes cloud document links only for knowledge bases with an approved
  binding. The configuration and tenant acceptance steps are documented in the
  [document ingestion plan](docs/superpowers/plans/2026-11-27-rag-anchor-document-ingestion-tdd-plan.md#云文档部署与联调).
- **MIME v1 scope** (not full content sniffing / libmagic): validation is
  **扩展名 + UTF-8 + 二进制特征拒绝（NUL / `%PDF` 等）**. Client `Content-Type`
  is ignored; the server derives `media_type` from the extension after those
  checks.
- The Compose console gateway derives its request body limit from
  `RAG_ANCHOR_PREVIEW_MAX_BYTES` plus 1 MiB for multipart fields. The default
  is 10 MiB per file and 11 MiB per request. For a separately deployed gateway,
  set its body limit to the same sum. The sample `deploy/nginx-api-gateway.conf`
  uses the default. The ASGI middleware also bounds chunked uploads. The gateway
  and API both return the JSON envelope with code 40001 for HTTP 413.
- The signed-in knowledge Q&A workspace lives at `/console/ask`. The query API
  remains `POST /api/v1/query`.

### Compatibility pages until parity gate

Legacy FastAPI-hosted pages at `/admin`, `/ops`, and `/` (plus `/assets`) remain
available on the **API process** until a documented parity/removal gate. The
independent `/console` static host must **not** claim `/`, `/admin`, `/ops`, or
`/assets`. Prefer `/console/` for new operator work.

### Frontend quality and isolated management acceptance

The current frontend is in `frontend/`; shared design and interaction contracts
are in `frontend/standards/`. Tests exercise this rebuilt workspace.

```bash
cd frontend
npm ci
npm run lint
npm run typecheck
npm run format:check
npm run test -- --run
npm run api:types
npm run build
npx playwright install --with-deps chromium
npm run e2e:contract
npm run e2e:live
# Both browser suites in one disposable environment:
npm run e2e
```

Docker with Compose v2 or newer, Python 3.12/uv, Node 22.12+ or 24, and Chromium are
required. The runner builds the current Nginx console and application, creates a
unique Compose project with loopback-only dynamic ports and a private database,
and runs Fake providers with an independent Worker. It generates a temporary
administrator through the bootstrap API; tests then log in through the UI.
It ignores inherited application/E2E configuration and never uses the development
database, existing administrator, or development web ports.

```bash
# From the repository root:
uv run python scripts/run_management_acceptance.py plan --suite all
uv run python scripts/run_management_acceptance.py run --suite backend
# Full Python regression in an owned disposable PostgreSQL:
uv run python scripts/run_management_acceptance.py run --suite backend --case regression
# Recovery after an interrupted run; take the ID from its non-secret manifest:
uv run python scripts/run_management_acceptance.py cleanup --run-id <run_id>
```

The runner verifies project, nonce, daemon and resource labels before cleanup.
It removes only its containers, network, volume and image tags. Never substitute
a development URL or database. The two historical E2E startup/admin-reset scripts
are retired and exit with guidance, without reading configuration or connecting
to a database.

Only sanitized `public/` reports under
`.artifacts/management-acceptance/<run_id>/` may be shared or uploaded.
Private credentials and raw artifacts are removed after cleanup. Full acceptance
requires C01–C09, the L01/L02 journey and independent L03/L04, with no skipped,
retried or missing required cases. Targeted backend `--case` runs are TDD evidence,
not a replacement for complete acceptance. Exit codes are 0 success, 1 tests,
2 invalid/unsafe input, 3 infrastructure/deadline, 4 report/export and 5 cleanup;
an earlier failure stays nonzero after successful cleanup.

GitHub Actions retains backend quality/evaluations, frontend quality and
OpenAPI/type drift checks, adds isolated asynchronous management acceptance,
and keeps the real Nginx hosting smoke. The deployment job uses the release Compose file to verify a clean start,
rebuilds the running stack, and restores a PostgreSQL backup into a second
owned project. Run the same gate locally from the repository root.

```bash
uv run python scripts/run_management_acceptance.py run --suite deployment
```

It uses Fake providers and synthetic input. Only the deployment summary and
its HTML index are published. The report checks require all phases and
successful cleanup. The workflow also checks the report's Git SHA against the
CI checkout.

### Release quality and operations

Use a private regression manifest with `schema_version: 2`. Pin each library's
`index_id`, `corpus_digest`, and `model_config_digest` from the authenticated
`GET /api/v1/admin/query/release-corpus/{library_id}` response when approving the
baseline. Keep those values fixed while replaying it. A deliberate model or corpus
change requires a separately approved manifest. The report includes the manifest
and model configuration digests for comparison.

Each case specifies `outcome` as `grounded`, `partial`, or `refusal`. Grounded
cases require answer patterns and a list of acceptable chunk IDs for each required
citation. Each evidence group must be matched by a different citation. For partial
cases, provide `approved_partial_answers` as an array of reviewed pairs, each with
`supported` containing the grounded answer and `unsupported` containing the explicit
limitation for the other question. The complete answer must match one reviewed pair,
ignoring whitespace. A different phrasing requires review before it can pass.
Optional `document_ids` restrict the request to selected documents.

The model configuration digest identifies the configured providers, versions, and
routing. When the answer provider reports an immutable deployment identity, pin
`answer_model_fingerprint` per generated case using the
`X-RAG-Anchor-Release-Answer-Identity` response header from an approved answer
requested with `X-RAG-Anchor-Release-Proof: true`. A case without a pinned deployment
identity reports `answer_identity_verified: false`.

Keep the manifest and the local JSON file containing `username` and `password`
private. Run the check against an initialized isolated stack on a loopback port.

```bash
uv run python scripts/run_release_quality.py \
  --base-url "$ISOLATED_CONSOLE_URL" \
  --manifest "$PRIVATE_RELEASE_MANIFEST" --credentials "$PRIVATE_ADMIN_JSON"
```

A failure blocks release approval for that manifest. CI runs synthetic gates.
An optional `max_latency_ms` sets a per-case budget. Reported percentiles describe
only the submitted sample and include authenticated snapshot verification.

The console's **运行状态** page and authenticated `/api/v1/admin/ops/status`
report available ordinary and evaluation Workers separately. A live job lease
counts as availability. Scheduled retries stay separate from runnable pending
jobs. Each queue reports its oldest runnable task, outcomes over 24 hours, and
alerts for a missing required Worker or a wait of at least 60 seconds. On
`/ready`, worker-role counters complement query readiness.

To measure retrieval capacity, migrate a new disposable loopback PostgreSQL
database named `rag_anchor_capacity_*` and run:

```bash
uv run python scripts/benchmark_retrieval.py --samples 24
```

The benchmark seeds 300, 1,500 and 5,000 synthetic chunks using 3,072 dimensions,
then measures whole-library and three-document retrieval at concurrency one and
four. It verifies a known required hit and scope for every sample. It measures
database and retrieval behavior with a local Fake Embedding provider.

Scoped conversations use a fixed document selection. Choose another selection
to start a new conversation when a source is retired or loses access. A schema
downgrade requires scoped records to have expired or been cleaned under the
existing retention policy.

### Legacy application rollback

1. Keep the upgraded database volume, the current migration image, and a console
   image that loads the rollback guard. Use the same Compose project and env file
   when switching images. Use the production topology with the console as the
   only ingress.
2. Stop console ingress and all API replicas. Keep the current Workers online
   while draining **all** pending and running jobs, including scheduled and
   retried work. Disable recurring job schedules that would refill the queue.
   Stop all Worker roles after draining. Confirm zero unfinished jobs directly on
   the retained database after the last producer and consumer has stopped:

   ```sql
   SELECT count(*) FROM jobs WHERE status IN ('pending', 'running');
   ```

   If the count is nonzero, restart the current Worker roles and finish draining
   before starting any legacy Worker.
3. Set `RAG_ANCHOR_MIGRATE_IMAGE` and `RAG_ANCHOR_CONSOLE_IMAGE` to the retained
   current images. Set `RAG_ANCHOR_APP_IMAGE` to the rollback target. Start the
   base Compose file with `-f docker-compose.legacy-rollback.yml`, plus the same
   project and env-file options. Keep direct API ingress closed. Check that
   conversation history, answer feedback, and feedback drafts return HTTP 503
   through the console. Confirm ordinary document reads before reopening traffic.
4. To return to the release, stop legacy containers, restore the release images
   and normal overlays, and recreate the console without the rollback overlay.
   Verify migration status, Worker health, and scoped history access.

## 质量评测控制台

在迁移完成且 API 与 Worker 使用同一组 Embedding、回答和来源配置后，启用评测角色。
`RAG_ANCHOR_EVALUATION_ENABLED` 默认关闭。确认评测 Worker 在线后，将该变量设为 1 并重建 API 服务以接收新提交。

```bash
docker compose --profile evaluation up -d --build
RAG_ANCHOR_EVALUATION_ENABLED=1 docker compose --profile evaluation up -d --no-deps api
```

在控制台进入「质量评测」，导入题集，选择目标库并预检。记录中的分片配置来自实际发布版本。
「等待兼容的评测 Worker」表示缺少匹配角色、协议和模型配置的消费者。已有匹配租约的忙碌 Worker
仍可接受排队。任一新版 Worker 持续观察到 60 秒缺少兼容消费者时，等待中的任务标记为失败。
部署版本证据缺失时仍可阅读观测结果，可归因的差值要求对应阶段具备完整的证据和题目覆盖。

隔离部署验收使用 Fake 模型，覆盖源上传额度、发布 A/B、浏览器评测和备份恢复。

```bash
uv run python scripts/run_management_acceptance.py run --suite deployment --with-evaluation
```

### 关闭提交与冷回滚

在所有 API 实例关闭 `RAG_ANCHOR_EVALUATION_ENABLED`，等待在途评测提交结束，
再按[旧版应用回滚流程](#legacy-application-rollback)冻结入口、排空全部队列并切换镜像。
回滚后核对迁移退出状态、镜像 ID、已有知识库和普通索引任务。

## Evaluation

```bash
uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v1.yaml \
  --embedding-mode lexical \
  --json-out evals/baselines/rag-anchor-v1-lexical.json

uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v1.yaml \
  --embedding-mode fixed_vector \
  --json-out evals/baselines/rag-anchor-v1-fixed_vector.json
```

`rag-anchor-v1` remains the immutable historical baseline. Prefer
`rag-anchor-v2` (25–30 cases, at least 3 no-answer) for current quality gates.
Fake / fixed-vector / lexical results are pipeline baselines, not semantic
model quality:

```bash
uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v2.yaml \
  --embedding-mode lexical \
  --json-out evals/baselines/rag-anchor-v2-lexical.json

uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v2.yaml \
  --embedding-mode fixed_vector \
  --json-out evals/baselines/rag-anchor-v2-fixed_vector.json
```

The manifest points at `fixtures/evaluation/`. Fixed vectors are labeled
deterministic test data, not a general-purpose embedding model.
Reports include recall / citation / grounded / no-answer metrics plus
`latency_ms` (mean), `latency_ms_p50`, `latency_ms_p95`, and `latency_ms_max`.
Versioned baseline JSON under `evals/baselines/` records dataset, retriever,
embedding versions, and the run environment.

## Tests and quality gate

```bash
uv sync --dev --frozen --extra scoring
uv run ruff format --check .
uv run ruff check .
uv run pyright
uv run pytest

docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --wait --wait-timeout 120 postgres
uv run alembic upgrade head
uv run pytest tests/integration -v

uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v1.yaml \
  --embedding-mode fixed_vector
uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v1.yaml \
  --embedding-mode lexical
uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v2.yaml \
  --embedding-mode fixed_vector
uv run python -m rag_anchor.evaluation \
  --set evals/sets/rag-anchor-v2.yaml \
  --embedding-mode lexical

uv run python scripts/check_project_policy.py
docker compose config --quiet
```

Integration tests expect `RAG_ANCHOR_DATABASE_URL` (see `.env.example`) and
skip cleanly when PostgreSQL is unavailable.

## Project boundaries

Keep the repository public-safe and vendor-neutral. Do not add organization
names, private URLs, credentials, proprietary SDK imports, or real source
documents. Prefer synthetic fixtures and `example.com` / `example.org` URLs.
Provider-specific model, embedding, and knowledge-source integrations stay
behind optional adapters. See **Providers (M3.1)** below for Fake defaults and
the opt-in `http_json` contract.

## Providers (M3.1)

Default and CI use Fake providers only (`RAG_ANCHOR_EMBEDDING_PROVIDER=fake`,
`RAG_ANCHOR_ANSWER_PROVIDER=fake`). No network calls or API keys are required.

For OpenAI Embeddings, set `RAG_ANCHOR_EMBEDDING_PROVIDER=openai` and use the
full embeddings URL for `RAG_ANCHOR_EMBEDDING_ENDPOINT`. Fill in the Bearer
token, model key, local index version label, and dimensions. For
`text-embedding-3-large`, use 3072 dimensions for the full vector. The same
configuration works with a compatible endpoint that uses Bearer authentication.
[OpenAI Embeddings API](https://developers.openai.com/api/reference/resources/embeddings/methods/create)

For OpenAI answers, set `RAG_ANCHOR_ANSWER_PROVIDER=openai` and use
`https://api.openai.com/v1/responses` as `RAG_ANCHOR_ANSWER_ENDPOINT`.
Set the Answer model key, version, and Bearer token in the local environment.
The adapter uses Structured Outputs with supplied evidence and validates citation IDs
before publishing an answer.
[OpenAI Responses API documentation](https://developers.openai.com/api/reference/resources/responses/methods/create)

Opt-in `http_json` adapters POST a normalized JSON body with
`Authorization: Bearer <token>` to an external model gateway that implements
the same contract. Local configuration is authoritative for `model_key`,
`embedding_version` / `answer_version`, and Embedding `dimensions`. Missing
endpoint/token/model/dimensions fails closed at startup or provider
construction and never silently falls back to Fake.

| Role | Retries | Batching |
| --- | --- | --- |
| Embedding | at most 2 (`RAG_ANCHOR_EMBEDDING_MAX_RETRIES`) | splits by `RAG_ANCHOR_EMBEDDING_REMOTE_BATCH_SIZE` (default 32), preserves original order, aborts the full call if any sub-batch fails |
| Answer | **0** in M3.1 (no automatic 429/5xx retry) | single request per `generate()` |

Active-index compatibility: `IndexVersion` stores `model_key` and
`embedding_version` only (no dimensions column). Query validates those fields
against the configured Embedding provider; dimensions are checked via provider
config vs query vector length and existing `ChunkEmbedding` rows. An empty
active index requires model/version agreement only. Mismatch is a stable
provider/index error (not `no_answer`).

### 可选 RAGAS 评分

在已完成的评测详情中点击「开始评分」。RAGAS 分别显示忠实度和答案正确性、逐题结果及覆盖率。现有评测记录的原分片仍可读取时可直接评分。

本地安装评分依赖并重新启动评测 Worker。

```bash
uv sync --extra scoring
uv run alembic upgrade head
uv run --extra scoring rag-anchor-worker --role evaluation
```

评分设置来自部署环境。

| 配置 | 用途 |
| --- | --- |
| RAG_ANCHOR_RAGAS_ENABLED | 与评测总开关同时设为 1 以接收评分提交 |
| RAG_ANCHOR_RAGAS_JUDGE_BASE_URL | OpenAI 兼容 Chat Completions 服务地址，通常以 /v1 结尾 |
| RAG_ANCHOR_RAGAS_JUDGE_MODEL | 评审模型名 |
| RAG_ANCHOR_RAGAS_JUDGE_VERSION | 声明的评审部署版本，用于配置记录及 Worker 匹配 |
| RAG_ANCHOR_RAGAS_JUDGE_TOKEN | 评测 Worker 调用评审服务的密钥 |

在 Compose 下设置 RAG_ANCHOR_BUILD_SCORING=1，重新构建应用镜像并通过 evaluation profile 启动。评分任务使用当前 Embedding 配置计算答案语义相似度。首次联调可使用合成题集确认分数与人工复核一致。

升级评分规则前先排空旧评分任务。迁移到 `20261201_0023` 后升级 API 和评测 Worker，再开放提交。
旧分数在详情页标注规则版本变化，可按新配置重新评分。
A/B 评分分差要求评审服务提供可核实的实际部署版本。答案正确性还要求语义相似度使用的
Embedding 版本可核实。远程适配器从响应的 `model_snapshot` 读取该证据。
证据缺失或版本变化时仍可查看两侧分数及原因。

### Optional real-network evaluation

Developers may point `http_json` at a real gateway for ad-hoc quality checks.
Use the example's provider sections in your local `.env`. Each real provider
needs an endpoint, token, model key, and version. Embedding also needs the
model's vector dimension. Docker Compose passes the Embedding configuration
to the API and Worker and the Answer configuration to the API.
[Example configuration](.env.example)

That path must:

- set Embedding/Answer `http_json` env vars explicitly (never rely on CI defaults);
- keep secrets in the local environment only — never commit tokens or raw
  provider responses;
- **not** overwrite versioned `evals/baselines/rag-anchor-v2-*.json` Fake /
  fixed-vector / lexical baselines;
- stay out of GitHub Actions (CI remains Fake + MockTransport + offline v1/v2).

In a separate test environment, recreate the API and Worker after switching
providers. Rebuild the test index with the selected Embedding model before
measuring retrieval quality. Store the evaluation output outside the repository
or in a gitignored path.

## License

RAGAnchor is released under the Apache License 2.0. See [LICENSE](LICENSE).
