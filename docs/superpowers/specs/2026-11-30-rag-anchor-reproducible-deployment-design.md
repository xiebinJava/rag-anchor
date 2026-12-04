# RAGAnchor 可复现部署验收设计

日期 2026-11-30

对应 M3 发布验收与工作包 E。通过一个 Compose 项目启动控制台、API、Worker 和 PostgreSQL，从空卷完成首次使用，并从数据库备份恢复出可登录、可问答、可打开原文引用的实例。[实施计划](../plans/2026-11-30-rag-anchor-reproducible-deployment-implementation-plan.md)

## 当前基础

| 已有能力 | 本阶段要验证的缺口 |
| --- | --- |
| 主 Compose 启动 PostgreSQL、迁移、API 与 Worker，API 与数据库分别发布宿主端口 | 把生产前端放进同一启动命令，并提供明确的开发端口入口 |
| 隔离管理闭环已在 Nginx、PostgreSQL 和独立 Worker 上运行，问答引用另有契约测试 | 用实际发布 Compose 从空卷启动，在浏览器完成上传、问答与原文引用 |
| Alembic 管理模式，文档、版本、分片、向量、导入输入与管理员状态存于 PostgreSQL | 证明 Compose 重建保留数据库，并从逻辑备份恢复这些可用能力 |
| CI 已定义后端质量、离线评估、前端质量、管理浏览器验收和 Nginx 冒烟 | 增加独立发布验收，并用同一发布版本的远端 CI 结果收口 |

## Compose 统一启动

| 服务 | 构建与依赖 | 访问方式 |
| --- | --- | --- |
| `postgres` | 沿用 PostgreSQL 16 + pgvector，使用项目内命名卷 `rag_anchor_pgdata`，通过 TCP `pg_isready` 检查就绪 | Compose 网络内 `postgres:5432` |
| `migrate` | 构建后端镜像，等数据库 healthy 后执行一次 `alembic upgrade head` | 退出码为 0 才允许 API 和 Worker 启动 |
| `api` | 使用迁移服务构建的同一应用镜像，容器健康检查使用 `GET /health` | Compose 网络内 `api:8000` |
| `worker` | 使用同一应用镜像执行 `rag-anchor-worker`，沿用数据库租约、心跳和异步任务 | 通过受保护的运维接口确认新鲜心跳，通过任务完成验证消费 |
| `console` | 由 `frontend/Dockerfile` 构建，等待 API healthy | 默认仅发布 `127.0.0.1:8080`，通过 `RAG_ANCHOR_CONSOLE_PORT` 配置端口 |

沿用仓库的主 Compose 与前端 Dockerfile。[Compose 文件](../../../docker-compose.yml) · [前端 Dockerfile](../../../frontend/Dockerfile)

主文件为 `docker-compose.yml`。容器、网络和卷由 Compose 项目名隔离，取消固定容器名。应用镜像与前端镜像使用项目名限定的默认标签，可用 `RAG_ANCHOR_APP_IMAGE` 和 `RAG_ANCHOR_CONSOLE_IMAGE` 指定已有构建。后端镜像由 `migrate` 构建，`api` 与 `worker` 通过 `pull_policy: never` 复用本地镜像。已有发布镜像用 `up -d --no-build` 启动。空环境验收要求无本项目应用和前端镜像时，一次 `up -d --build` 成功。

从干净检出的工作目录启动时，操作者可以单独准备部署配置。

```bash
if [ ! -e .env.deploy ]; then cp .env.example .env.deploy; fi
docker compose --env-file .env.deploy -p rag-anchor-release up -d --build
curl --retry 10 --retry-delay 2 --retry-connrefused --max-time 5 -fsS http://127.0.0.1:8080/health
```

默认以 Fake Embedding 与 Fake Answer 启动。PostgreSQL 初始化和三个后端服务的容器内 DSN 共用 `RAG_ANCHOR_COMPOSE_DB_PASSWORD`，样例使用现有本地默认值。共享部署用私有配置设置随机十六进制密码。已有卷上的角色密码通过 PostgreSQL 维护，改环境变量只会影响新卷初始化与应用连接配置。开发覆盖文件 `docker-compose.dev.yml` 显式开放本地 `127.0.0.1:8000` 和 `127.0.0.1:5432`，给 Vite、直连数据库和 API 调试使用。开发启动脚本按服务名查找 Postgres。

`/console/` 提供生产资源与页面路由，`/` 和 `/console` 返回同源相对跳转。Nginx 代理 `/api/`、`/health`、`/ready` 与 `/openapi.json`，使用 Docker DNS 解析 API。代理读写超时采用现有独立网关示例的 120 秒，以覆盖默认模型请求预算。控制台 HTML 与静态资源使用现有 CSP，缺失静态资源返回 404。控制台嵌套路由保持 SPA 回退，带版本与分片参数的引用链接可以直接刷新。交互式 Swagger、ReDoc 和旧调试页通过本地开发 API 端口访问。

文本预览和二进制导入的文件上限均为 10 MiB，后端 multipart 余量为 1 MiB。网关的 multipart 请求上限统一为 `11m`，并将网关 413 映射到现有 `40001` JSON Envelope。使用同源真实上传验证合法边界和错误格式。局域网或公网共享沿用部署层认证、TLS 与配额保护，完成第一个管理员初始化后再开放访问。

## 空环境验收

1. 用新的 Compose 项目、卷和随机回环端口运行主文件。验收加载显式私有 env 文件，使用 `-p` 和 `-f` 锁定项目与配置。验收覆盖文件只补资源归属标记与验收标识。独立生成私有 env 配置，清除继承的 Compose、应用和 E2E 环境变量，显式使用 Fake 模型。API、数据库和 Worker 的验证走同一个 Nginx 入口或该项目的容器内命令。
2. 等待迁移成功与 `/health` 返回 200。此时 `default` 已存在但还未发布索引，`/ready` 的预期是 503 且业务码为 `40901`。通过 `POST /api/v1/auth/bootstrap` 初始化随机管理员，复验第二次初始化返回 409。浏览器随后使用正常登录入口。管理员密码通过私下输入或验收工具生成。
3. 从运维接口确认本项目 Worker 的心跳，提交 `default` 空索引任务。等待实际 Worker 报告成功后，`/ready` 返回 200，空库问答响应为 `answer: null`、空引用和 `no_answer: true`。另一个从未建索引的知识库应按原契约返回 409。
4. 浏览器创建合成知识库，上传仓库的 Markdown 样本，确认预览并提交，随后发起索引并等待任务成功。到「知识问答」选择该库提问，校验回答有引用，点击后验证合成原文标记以及文档、版本和分片身份。刷新引用链接后同一版本和分片仍可定位，再切换 `default` 验证空库提示。
5. 对真实 Nginx 验证根路径跳转不丢端口、CSP、已构建资源 200、缺失资源 404、OpenAPI JSON、文本与二进制上传。二进制开关仅在隔离验收配置中显式启用，API 与 Worker 同步配置。multipart 总长超过 11 MiB 时，网关返回 413。总长在限额内但文件部分超过 10 MiB 时，文本预览按现有契约返回 422，二进制导入返回 413。三种响应均检查 `40001` 和 `trace_id`。

## 重启与数据恢复

### 重建容器

先在原项目中单独重建 API，通过同一个仍在运行的 Nginx 等待 `/health` 恢复。再执行项目级 `down`（保留卷），用已构建镜像 `up -d --no-build`。验收确认命名卷及其创建时间保持、Worker 本次启动后产生新鲜心跳，使用新浏览器会话登录，查询结果与保存的知识库、文档、active 索引、引用版本和分片身份一致。恢复后再提交一个新任务，确认 Worker 可以继续消费。隔离验收会重新取得动态端口，按原引用路径和查询参数验证。

### 逻辑备份与独立恢复

备份对象是完整应用数据库，包含 Alembic 版本、管理员、文档及数据库中的上传输入、分片、向量和有效索引指针。部署配置和模型连接信息沿用部署方的私有配置管理。向新主机恢复时使用原发布镜像或同版本构建，保留相同的 Embedding 提供方、模型标识、版本与维度，使用 PostgreSQL 16 和兼容的 pgvector。

| 步骤 | 操作与成功条件 |
| --- | --- |
| 备份前 | 隔离写入入口，用 `GET /api/v1/admin/jobs?status=pending` 与 `status=running` 的 `total` 确认队列排空，实际演练使用仅验收工具可访问的合成实例 |
| 生成备份 | 在源 PostgreSQL 容器内运行 `pg_dump --format=custom`。以 `umask 077` 在私有目录写临时文件，命令成功后用 `pg_restore --list` 检查归档目录，再原子改名并记录 SHA-256 |
| 准备目标 | 用另一个 Compose 项目、独立配置和全新命名卷，仅启动 `postgres`。核验源/目标容器、项目名和数据库卷不同，确认目标不存在应用表，并校验备份 SHA-256 后才允许导入 |
| 导入备份 | 对目标使用 `pg_restore --exit-on-error --single-transaction --no-owner --no-privileges`。恢复失败时目标应用保持停止。完成后执行标准 `up -d --no-build`，让迁移服务按启动顺序校验版本 |
| 恢复验收 | 先用原管理员从新会话登录，直接问答并打开备份中的原文引用，核对原有 active 索引、文档版本和分片，保留 `default` 空库语义。随后在目标重建索引，验证目标 Worker 产生新的 active 索引，再回源确认源仍使用备份时的 active 索引 |

以下命令说明归档的输入输出边界。README 须补齐项目、私有配置、档案校验与空库核验步骤后，再作为操作手册提供。

```bash
# Each function binds its own explicit Compose project and private env file.
source_stack exec -T postgres sh -ec \
  'exec pg_dump --format=custom --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"' \
  > "$release_dump_tmp"
restore_stack exec -T postgres sh -ec \
  'exec pg_restore --exit-on-error --single-transaction --no-owner --no-privileges --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"' \
  < "$release_dump"
```

验收工具在分配资源之前登记两个项目及恢复目标与源的关系。清理时先核验并清理恢复项目，再处理源项目，清理可按同一 run ID 重试。清理只作用于经过登记和归属核验的临时项目、容器、网络与卷。备份是业务数据，操作员在私有目录保管，自动演练只上传脱敏结果。

## CI 与通过标准

在现有工作流中增加独立的 `deployment-acceptance` 作业，依赖 `frontend`，继续纳入既有质量、OpenAPI、v1/v2 评估、管理闭环与 Nginx 门禁。发布作业使用当前提交的生产 Dockerfile 与主 Compose、临时数据库和合成文档。默认配置无需付费模型密钥或知识源凭据。

| 编号 | 通过条件 |
| --- | --- |
| E01 统一启动 | 主 Compose 可在无应用镜像、空数据库卷的项目启动，同源访问、路由、迁移和上传边界通过 |
| E02 首次使用 | 首任管理员初始化并登录，上传样本、异步索引、提问、引用定位和空库提示通过 |
| E03 重启 | API 单独重建与整栈重建后可重新登录，使用原 active 索引及引用，Worker 恢复工作 |
| E04 恢复 | 备份可导入独立空卷，恢复实例无需重建已有索引即可问答和查看引用，且可执行新任务 |
| E05 质量与证据 | 保留已有「索引构建失败保留上一个 active」回归门禁，E01–E04 全部有结果且未跳过，资源清理成功，发布提交的远端 CI 通过 |

报告记录提交 SHA、Compose 版本、镜像标识、各阶段状态与耗时、清理结果。README 要能指导从干净检出启动与恢复。真实模型保留为部署者的可选冒烟检查，使用独立配置执行同样的问答与空库样例。
