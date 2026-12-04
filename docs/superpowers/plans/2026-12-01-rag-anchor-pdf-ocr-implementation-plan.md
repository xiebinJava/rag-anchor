# RAGAnchor 扫描 PDF 自动 OCR TDD 实施计划

2026-12-01 · P2 文档导入扩展

[设计与接口约定](../specs/2026-12-01-rag-anchor-pdf-ocr-design.md) · [现有多格式入库验收](2026-11-27-rag-anchor-document-ingestion-tdd-plan.md)

每步先用真实调用入口跑出失败，再实现该步所需行为，最后重跑回归并审查差异。测试的主要入口是 PDF 解析子进程、容器间 OCR 接口、管理 HTTP 接口、Worker 领取和浏览器上传流程。以下复选框记录实施和本地验收状态。

## 开发前探针

- Debian Bookworm 的 Linux arm64 验证使用 OCRmyPDF `14.0.1+dfsg1-1` 和 Tesseract `5.3.0-2`，已确认简体中文和英文语言包。使用设计中的 CLI 选项对第 2 页执行 OCR。
- 双页合成 PDF 的 CLI 试跑通过。第一页为原生文字，第二页为扫描图片。前后均可定位两个原页，第一页提取结果一致，第二页可读取预期中文与编号。容器使用非 root 用户、禁网、只读根文件系统和受限临时文件系统。
- 两个设置 `network_mode: none` 的临时容器已通过私有连接探针。服务端以 UID 10001 监听共享命名卷里的 Unix 套接字，客户端只读挂载卷并发出 HTTP 请求。新卷填充另外验证了镜像中预建目录的 UID 和 `0700` 权限。
- OCR 引擎探针使用短期 Docker 镜像与合成资料。目标部署的长文档性能、实际 Job 耗时和浏览器端到端验收由 T6 完成。

## T1 · PDF 逐页提取与扫描页识别

- [x] **红**。通过有界解析入口读取三页合成 PDF。第 1 页为原文字，第 2 页是扫描页，第 3 页为空页。断言页数、候选页号、实际文字页号和跳过原因。对全扫描 PDF，关掉 OCR 策略时仍返回 `ocr_required`。可直接读取的 PDF 结果及默认切分与当前基线对齐。
- [x] **绿**。在 `uploads/binary.py` 的现有子进程入口加入 PDF 读取结果类型和读取模式。读取阶段产出页框、旋转、签名、带物理页码的文字及扫描候选。仅在现有 PDF 预检策略通过时建立候选。沿用受限输入、子进程时限和输出额度。OCR 策略缺省时沿用原接口行为。
- [x] **复查**。验证加密、损坏、超限、全空白、签名字段和含文字的页内图片归类。覆盖内联图像和嵌套 Form XObject，给资源遍历加循环和上限检查。固定 PDF 样例放在公开测试目录，记录合成方式。现有 `test_pdf_page_location_survives_import_and_retrieval` 与扫描失败用例继续通过。

文件 `src/rag_anchor/uploads/binary.py` 和 `tests/integration/test_document_import.py`。新增解析级回归放在 `tests/uploads/test_pdf_ocr_input.py`。

## T2 · 隔离 OCR 执行与停止

- [x] **红**。用测试容器的 Unix 套接字执行一次合成 PDF 转换，验证 OCR 工具与语言包可用、返回有效 PDF，以及 200 响应的字节范围。增加占用中、请求取消、长时间不结束、超限响应和服务重启测试。测试关闭连接后子进程组与临时文件被回收。
- [x] **绿**。加入 `src/rag_anchor/uploads/ocr_worker.py` 私有应用和 `uploads/pdf_ocr.py` Worker 客户端。部署采用 Compose 覆盖文件。Dockerfile 增加 OCR 镜像构建目标，安装前置探针验证的 Debian 工具。服务端提供 `GET /ready` 与 `POST /ocr`，执行固定 CLI 参数、独立进程组和每请求有界临时目录。客户端由同一导入处理方法调用，使用固定的 UDS 地址，在等待响应时按现有租约接口检查取消和租约。
- [x] **复查**。验证只读根文件系统、临时文件系统和 Worker 只读套接字卷的行为。核对 OCR 容器隔离状态与 API 容器的卷挂载。验证断开、超时和进程退出的清理。用镜像健康检查确认所需语言及接口可用。检查引擎失败只写入稳定错误码和统计。

文件 `Dockerfile`、`docker-compose.pdf-ocr.yml`、`src/rag_anchor/uploads/ocr_worker.py`、`src/rag_anchor/uploads/pdf_ocr.py`、`tests/integration/test_pdf_ocr_worker.py`。

## T3 · 上传任务接入、进度和副本持久化

- [x] **红**。在真实上传 API 中提交扫描 PDF，通过既有普通 JobWorker 领取。用隔离可控的 OCR 服务返回带页码锚点的副本。轮询应先看到 OCR 阶段，再返回可预览结果、原页码、准确的候选和识别页集合。测试混合文件、原件及副本摘要、迟到的旧尝试和相同请求键重放。
- [x] **绿**。在 API 接收 PDF 时记录策略。Worker 先按页读 PDF，再按设计表决定是否调用服务，并以原文字段与副本识别字段构建预览。使用现有 Job 写屏障记录 `processing_phase`，只显示当前运行尝试。复用任务失败分类，在 `finalize_job_failure` 将终止的 OCR 失败原因写入 `result_json`。迁移以当前 `20261201_0023` 为父版本并新增可空副本列。开发时以当前唯一 head 为准。旧预览指纹继续可提交，新增 OCR 路径把策略、页集、引擎和副本摘要纳入确认指纹。
- [x] **逐项回归**。文字 PDF 在 OCR 容器停止时仍能预览。OCR 非零退出及校验失败没有可确认预览，可读但识别不完整的页码有提示。覆盖取消、租约丢失、重领和过期。测试连续排队的两份 PDF，验证普通 Worker 依次识别。测试暂不可达的退避以及重试耗尽时的稳定原因。相同请求键得到同一策略与导入 ID。预览、临时副本字节、摘要和校验指纹只由取得锁的有效尝试提交。
- [x] **复查**。在独立空库走全量迁移，在带已有文档、已成功、待领取和刚过期导入的库执行增量迁移。独立测试库验证升降级。用新增字段前保存的文字、Word 或云文档预览指纹分别确认入库。核对回滚后的旧 API 能读取基础普通文档。

文件 `src/rag_anchor/config.py`、`src/rag_anchor/uploads/imports.py`、`src/rag_anchor/jobs/runner.py`、`src/rag_anchor/db/models.py`、`alembic/versions/`、`src/rag_anchor/api/admin.py` 和 `tests/integration/test_pdf_ocr_import.py`。示例部署配置写入 `.env.example`。

## T4 · 确认入库和授权下载

- [x] **红**。上传完成后下载预览附件，确认入库，再下载指定版本的附件。独立验收字节摘要与原件摘要、响应头和文件页数。新增导入所有者不匹配、知识库不存在、版本不属于该文档、退役、导入已丢弃或过期的下载回归。
- [x] **绿**。在确认事务把副本写到对应 `DocumentRevisionInput`，预览端清掉临时副本。复用管理员鉴权、导入归属和文档版本检查。只为符合下载条件的记录读取字节列。遵循设计中的两条下载接口和 MIME 契约，为二进制下载成功响应补 ADR。取消、丢弃、过期与物理删除版本路径覆盖副本清理。
- [x] **复查**。确认重复 `commit` 返回相同回执，下载指定版本得到相同摘要。查看几个版本时各自匹配其副本。非法指纹返回现有冲突。关闭新 OCR 任务后，按授权下载已有版本。停用或软删除文档后下载返回 404。下载头使用固定附件名。打开 OpenAPI，核对两条接口成功类型、鉴权和原有错误模式。检查列表、详情和分片接口只返回新增的可下载标志或 OCR 元数据，文件字节通过专用下载路由返回。

文件 `src/rag_anchor/uploads/imports.py`、`src/rag_anchor/admin/service.py` 和 `src/rag_anchor/api/admin.py`。接口和 OpenAPI 回归沿用 `tests/api/` 和 `tests/integration/test_pdf_ocr_import.py`。新增 ADR 使用下一可用编号。

## T5 · 控制台预览和版本下载

- [x] **红**。在现有 Playwright 上传契约中覆盖扫描 PDF 的自动识别提示、OCR 状态、未读页码、预览下载、确认后版本下载、文件过期及后台撤销。验证从 OCR 预览确认入库后仍可走「启动解析」。用键盘操作取消和下载，并验证窄屏和深色主题。
- [x] **绿**。重新导出 OpenAPI 和 TypeScript 类型。沿用 `AsyncImportPanel`、上传与版本页组件以及当前状态轮询。复用客户端的 Bearer 会话读取方式，加有界 Blob 下载及 URL 回收。导入 ID 或版本切换时取消在途下载。开关、阶段、失败和预览信息均来自后端响应。
- [x] **复查**。检查缺省字段的旧接口响应、服务重载期间的读取、部分 OCR 警告和状态文案。以实际浏览器确认弹窗和任务进度。按本文档同步详情工作区规范。

文件 `frontend/src/features/knowledge-bases/{UploadPage,AsyncImportPanel,DocumentPage}.tsx`、该 feature 的 `api.ts`、`frontend/src/lib/api/client.ts`、`frontend/e2e/upload-contract.spec.ts` 和生成的契约文件。

```bash
uv run python scripts/export_openapi.py
npm --prefix frontend run api:types
npm --prefix frontend run typecheck
npm --prefix frontend run lint
npm --prefix frontend run format:check
npm --prefix frontend run test -- --run
npm --prefix frontend run build
uv run python scripts/run_management_acceptance.py run --suite contract
```

## T6 · 部署、回滚和 CI

- [x] 在 `scripts/run_management_acceptance.py` 为部署套件加入 `--with-pdf-ocr`。在空环境追加 OCR Compose 配置。使用含固定页码锚点的纯扫描和混合 PDF，走完登录、上传、OCR、预览、下载、确认、启动解析、召回与打开引用。重复发布能从已确认分片重建索引。在另一个空库验证无召回与无答案。真实 OCR 使用隔离 Linux 容器。Embedding 与回答沿用 Fake 验收配置。
- [x] 扩展 `scripts/check_management_reports.py` 和 CI 门禁。普通质量任务用可控替身覆盖 API 和状态机。现有 CI 部署任务叠加 OCR 配置并实际构建 Linux 镜像，验证纯扫描和混合样例的中英文及编号锚点。原有管理闭环、部署和评测门禁继续执行。报告记录 OCR 场景和命令结果，关键步骤失败或缺结果时门禁失败。
- [x] 验收重启及备份恢复。正在识别时重启 Worker 触发正常重领，旧尝试失权。重启 OCR 容器验证旧套接字处理。备份并恢复到新卷后，核对原件、文字版的已知摘要及引用页码。
- [x] 演练开关与回滚。先迁移并替换同队列全部普通 Worker。验证 OCR 健康后开启。停用时关闭新入场并排空旧 `auto-v1`。冷回滚前确认、丢弃或自然清理所有未确认 OCR 预览，再使用旧 API 和 Worker 及能够识别当前迁移的迁移镜像。保留已升级数据库卷，回切新版后重复读取文字版。
- [x] 将冷回滚纳入部署验收。由 Git 中固定的 OCR 前基线构建旧 API 和 Worker，保留升级后的数据库卷并使用新版迁移镜像。验证旧 API 读取已确认版本和旧 Worker 的新心跳。回切后对照原件与文字版的摘要。报告要求旧镜像标识与独立的冷回滚结果。可通过 `--pdf-ocr-rollback-ref` 指定待验收旧发行版的完整提交 SHA。
- [x] 在有代表性的约 45 页扫描 PDF 上实测。使用授权样本或合成同类样本。记录页数、识别页数、关键中文和数字抽检、耗时、峰值内存、失败原因和引用定位。验收设定的正文与编号锚点均可检索并定位。超过预算时先根据采样校准限制和目标部署规格，再复跑验收。

实现后在隔离 Compose 项目中分两次启动。先为该项目设定唯一的 `OCR_COMPOSE_PROJECT` 与空闲的 `RAG_ANCHOR_CONSOLE_PORT`。第一次验证迁移、各服务健康和普通 Worker 版本。常规部署沿用此顺序。

```bash
ocr_compose=(
  docker compose -p "${OCR_COMPOSE_PROJECT:?请设置隔离项目名}"
  -f docker-compose.yml -f docker-compose.pdf-ocr.yml
)
export RAG_ANCHOR_CONSOLE_PORT="${RAG_ANCHOR_CONSOLE_PORT:?请设置空闲端口}"
"${ocr_compose[@]}" build migrate console pdf-ocr
RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED=1 RAG_ANCHOR_PDF_OCR_ENABLED=0 \
  "${ocr_compose[@]}" up -d --wait --wait-timeout 120 postgres pdf-ocr api worker console

# 确认同一导入队列的所有普通 Worker 已升级后，开启新 PDF 的 OCR 策略。
RAG_ANCHOR_DOCUMENT_IMPORTS_ENABLED=1 RAG_ANCHOR_PDF_OCR_ENABLED=1 \
  "${ocr_compose[@]}" up -d --wait --wait-timeout 120 --no-deps api
```

OCR 启用值随部署配置保存。Compose 验收套件自动使用隔离项目和卷。以下命令在实现部署入口后运行。

```bash
uv sync --dev --frozen --extra scoring
uv run ruff format --check .
uv run ruff check .
uv run --frozen --extra scoring pyright
uv run --frozen --extra scoring pytest
uv run python scripts/run_management_acceptance.py run --suite deployment --with-evaluation --with-pdf-ocr
```

后端 pytest 连接隔离 PostgreSQL，先迁移到当前 head。上线前必须具备方案所列的权限、完整引用、取消、备份恢复和冷回滚证据。部署前使用现有 `.env.example` 约定确认 API 开关、Worker 的套接字和当前文件额度。

## 自审核对

| 检查 | 当前计划的判断与约束 |
| --- | --- |
| 用户路径 | 上传后的识别是同一个导入任务，并以预览、确认和引用为验收入口 |
| 混合 PDF | 逐页保留来源和实际页号，校验副本并报告未读页 |
| 旧数据与发布 | 对照现有指纹实现，明确排除空新增字段。更新全部普通 Worker 后开放入口，降回旧 API 前处理完待确认 OCR 预览 |
| 文件生命周期 | 明确预览和版本下载权限、摘要、旧调用重放和关闭后访问。停用或软删除立即停止下载，物理回收沿用版本输入的生命周期 |
| 调用隔离 | 验证了禁网容器的真实 OCR、共享卷权限和 UDS 连通性。T2 和 T3 检查超时、取消、进程组和租约 |
| 可开发与可上线 | 依赖和关键前提均有核对，计划可从 T1 执行。目标环境的长文档质量和部署门禁在 T6 验收 |

## 实施验收记录

2026-12-02 完成 T1 到 T6 的本地验收。迁移版本为 `20261202_0024`。

- 先迁移全新的 PostgreSQL，再运行完整后端套件，681 项通过。最后一轮 OCR 和验收报告定向复测 42 项通过。Ruff 和 Pyright 通过。
- 前端类型、Lint、格式、构建和 33 项 Vitest 通过。54 项浏览器契约通过，OCR 下载在 375 px 深色界面用键盘再次验证。
- 用 Linux 容器中的真实 OCR 引擎完成纯扫描和混合 PDF 的浏览器上传、预览下载、确认入库、版本下载、启动解析、召回和问答引用定位。停止 Worker 后，扫描任务由第二次尝试完成。OCR 容器重启、整套服务重启和新库恢复后，核对了原件、副本摘要与引用。评测部署场景同时通过。
- 在隔离库中用旧 API 生成预览，再升降迁移和升级，验证旧预览指纹仍能确认。关闭新入口后，用旧 API 读取升级库中的文档版本，切回新 API 核对既有副本摘要。
- 45 张重复的合成扫描页在 2 vCPU、1 GiB 规格下约用时 16 秒。全部页检出文字和编号，过程内存峰值约 244 MiB。实际扫描件的耗时取决于分辨率、内容和页数。
- 本地 Compose 验收复用了缓存的运行基础镜像。无缓存构建遇到运行依赖下载超时。GitHub Actions 已加入 OCR 检查，等待远端代码发布触发。
