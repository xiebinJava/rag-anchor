# RAGAnchor

**一个可自部署的开源文档知识库与问答服务。** 上传文档后即可建立索引，在全库或指定文档内提问，并从答案里的引用回到原文。内置召回测试和质量评测，方便核对索引、检索策略或模型变更的效果。

[快速开始](#快速开始) · [登录控制台](#登录控制台) · [配置大模型](#配置大模型) · [核心能力](#核心能力) · [架构](#架构) · [开发与验收](#开发与验收) · [运维手册](./docs/operations.md)

![RAGAnchor 知识问答和引用来源。选择知识库、提交问题并查看带原文入口的引用。](./docs/screenshots/knowledge-qa.png)

*控制台演示截图，使用合成数据。*

<a name="compose-release-stack"></a>

## 快速开始

准备 Docker Compose v2 和 Python 3。初次构建会下载依赖镜像及软件包。体验流程使用内置演示模型，无需模型密钥。

```bash
git clone --branch master https://github.com/xiebinJava/rag-anchor.git
cd rag-anchor
if [ ! -e .env.deploy ]; then cp .env.example .env.deploy; fi
docker compose --env-file .env.deploy -p rag-anchor-release up -d --build --wait
```

### 初始化管理员

控制台地址默认为 `http://127.0.0.1:8080/console/`。确认同端口的 `/health` 返回 HTTP 200 后，在终端创建首个管理员。用户名和密码由你输入。若调整过控制台端口，请同步修改脚本中的 `8080`。

```bash
python3 -c '
import getpass
import json
from urllib.request import Request, urlopen

credentials = {
    "username": input("管理员用户名："),
    "password": getpass.getpass("管理员密码："),
}
request = Request(
    "http://127.0.0.1:8080/api/v1/auth/bootstrap",
    data=json.dumps(credentials).encode("utf-8"),
    headers={"Content-Type": "application/json"},
)
with urlopen(request, timeout=20) as response:
    print("管理员初始化结果", response.status)
'
```

### 登录控制台

打开 [本地控制台](http://127.0.0.1:8080/console/)，输入管理员用户名和密码，再点击「登录」。

| 登录项 | 填写内容 |
| --- | --- |
| 用户名 | 在[初始化管理员](#初始化管理员)时输入的用户名，例如 `demo-admin`。 |
| 密码 | 同一次初始化中自行设置的密码，至少 12 个字符。 |

项目没有预设的管理员账号或密码。初始化返回 HTTP 409 表示数据库里已有管理员，直接用原账号登录即可。

### 导入文档并提问

1. 创建知识库，上传 [RAGAnchor 中文概览](./fixtures/knowledge/rag-anchor-zh-overview.md)，确认文档预览并入库。
2. 在文档行点击「启动解析」，再点击「确认启动」，等待索引发布成功。
3. 打开「知识问答」，选择刚创建的知识库，提问「RAGAnchor 如何使用 PostgreSQL 和 pgvector？」。在回答下点击引用标题，核对定位到的原文分片。

首次发布 `default` 知识库的索引前，`/ready` 可能返回 HTTP 503。可以先按上面步骤体验新建知识库的问答。正式部署、备份恢复和回滚详见[运维手册](./docs/operations.md#compose-release-stack)。

## 核心能力

| 场景 | 当前能力 |
| --- | --- |
| 文档入库 | 上传 Markdown、TXT，预览和管理分片。启用文档导入后可处理 Word（DOCX）、Excel（XLSX）和带文字层的 PDF。扫描版 PDF 可通过可选 OCR 服务处理。 |
| 知识库管理 | 单篇解析，管理文档版本、分片配置和索引发布，支持文档停用与软删除。 |
| 知识问答 | 结合向量和关键词检索，可限定到指定文档。答案提供原文引用，证据不足时返回无答案。 |
| 召回与评测 | 用单个问题查看检索结果，或用版本化题集运行批量评测和 A/B 对比。启用评分后可查看 RAGAS 忠实度和答案正确性。 |
| 运行与部署 | 查看 Worker 与队列状态。Compose 统一启动，提供数据库迁移、备份恢复和冷回滚验收流程。 |

![知识库管理页面，显示文档、分片和 Token 统计以及各知识库的索引状态。](./docs/screenshots/knowledge-bases.png)

## 配置

### 配置大模型

需要配置两种模型。Embedding 模型把文档和问题转成向量，用于检索。回答模型根据检索到的原文组织答案。

使用 Docker Compose 时，在仓库根目录的本地 `.env.deploy` 中替换已有的同名设置。下面以 OpenAI 的 `text-embedding-3-large`（3072 维）和 `gpt-4.1-mini` 为例。

```dotenv
RAG_ANCHOR_EMBEDDING_PROVIDER=openai
RAG_ANCHOR_EMBEDDING_ENDPOINT=https://api.openai.com/v1/embeddings
RAG_ANCHOR_EMBEDDING_MODEL_KEY=text-embedding-3-large
RAG_ANCHOR_EMBEDDING_VERSION=text-embedding-3-large-v1
RAG_ANCHOR_EMBEDDING_DIMENSIONS=3072
RAG_ANCHOR_EMBEDDING_TOKEN=

RAG_ANCHOR_ANSWER_PROVIDER=openai
RAG_ANCHOR_ANSWER_ENDPOINT=https://api.openai.com/v1/responses
RAG_ANCHOR_ANSWER_MODEL_KEY=gpt-4.1-mini
RAG_ANCHOR_ANSWER_VERSION=gpt-4.1-mini-v1
RAG_ANCHOR_ANSWER_TOKEN=
```

在本地填入两个 `_TOKEN` 值。若同一密钥有权调用两个接口，可以分别填入同一个值。`_VERSION` 是用于记录配置的版本标签。兼容网关需要填完整接口地址、可用的模型 ID 和网关密钥，回答接口需支持 Responses API 与结构化输出。[OpenAI 向量文档](https://developers.openai.com/api/docs/guides/embeddings) · [回答模型能力](https://developers.openai.com/api/docs/models/gpt-4.1-mini)

保存后重启 API 和 Worker 以读取新配置。先前在终端导出过同名变量时，建议在新终端运行。

```bash
docker compose --env-file .env.deploy -p rag-anchor-release up -d --no-deps --force-recreate --wait api worker
```

已有知识库切换 Embedding 模型、维度或版本后，进入「索引记录」，点击「全部重新解析」，等新索引发布后再提问。若已启用评测，也用同一份配置重建评测 Worker。[评测 Worker 配置](./docs/operations.md#质量评测控制台)

开发模式可将相同设置写入本地 `.env`，在两个终端分别启动 API 和 Worker。

```bash
uv run --env-file .env uvicorn rag_anchor.app:app --host 127.0.0.1 --port 8000
uv run --env-file .env rag-anchor-worker
```

真实密钥只填在本地 `.env` 或 `.env.deploy`。仓库中的 [.env.example](./.env.example) 只保留可公开的模板。[完整模型配置和 HTTP JSON 网关说明](./docs/operations.md#providers-m31)

### 其他配置

以 [环境变量示例](./.env.example) 为起点，按需在本机的 `.env.deploy` 启用对应能力。

| 能力 | 设置方式 |
| --- | --- |
| 控制台端口 | 默认 `8080`，可通过 `RAG_ANCHOR_CONSOLE_PORT` 调整。 |
| Word、Excel 和 PDF 导入 | 设置 `RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED=1`，并以相同配置运行 API 和 Worker。 |
| 扫描版 PDF | 加载 OCR Compose 配置，再按[扫描版 PDF 部署步骤](./docs/operations.md#optional-ocr-for-scanned-pdf-uploads)启用 OCR。 |
| 质量评测 | 启用 Compose 的 `evaluation` profile，并在评测 Worker 就绪后打开 `RAG_ANCHOR_EVALUATION_ENABLED`。详见[评测与评分配置](./docs/operations.md#质量评测控制台)。 |

分片的目标大小、重叠大小和上下限可在知识库详情的「分片配置」中调整。保存后应用于后续上传及新解析的文档版本。

![知识库分片配置页面，显示目标大小、重叠大小、最小和最大分片大小。](./docs/screenshots/chunk-settings.png)

## 架构

```mermaid
flowchart LR
    User["用户或 API 客户端"] --> Console["Nginx / React 控制台"]
    Console --> API["FastAPI"]
    API --> DB[("PostgreSQL + pgvector")]
    Worker["后台 Worker"] --> DB
    API --> Models["Embedding 与回答模型"]
    Worker --> Embedding["Embedding 适配器"]
```

API 负责请求和任务提交。Worker 从 PostgreSQL 领取任务，负责解析与索引发布。评测可启用独立 Worker。默认部署使用 PostgreSQL 保存文档元数据、索引和任务队列。

公开查询接口为 `POST /api/v1/query`。本地控制台的 OpenAPI 数据可从 `/openapi.json` 获取。

## 开发与验收

后端使用 Python 3.12、uv 和 FastAPI，前端使用 React、TypeScript 和 Vite。运行隔离验收需准备 Docker Compose v2、Node.js 22.12 或更新的 22.x 版本，或 Node.js 24 及以上版本，以及 Playwright Chromium。

```bash
uv sync --dev
npm --prefix frontend ci
(cd frontend && npx playwright install chromium)
uv run python scripts/check_project_policy.py
uv run python scripts/run_management_acceptance.py run --suite deployment
```

Linux 若缺少 Chromium 的系统依赖，可在 `frontend/` 下运行 `npx playwright install --with-deps chromium`。

- [可复现部署验收记录](./docs/superpowers/acceptance/2026-11-30-rag-anchor-reproducible-deployment.md)
- [文档接入与云文档配置](./docs/superpowers/plans/2026-11-27-rag-anchor-document-ingestion-tdd-plan.md)
- [后端开发规范](./docs/agents/project-standards.md) · [前端规范](./frontend/standards/README.md)

<a name="project-boundaries"></a>

## 参与贡献

欢迎提交 Issue 或 Pull Request。公开示例、测试夹具和截图使用合成数据。组织标识、真实来源文档、内部地址和密钥保存在各自的私有环境中。模型和知识源通过可选适配器接入。[项目边界](./docs/adr/0007-vendor-neutral-open-source-core.md)

## 许可证

[Apache License 2.0](./LICENSE)
