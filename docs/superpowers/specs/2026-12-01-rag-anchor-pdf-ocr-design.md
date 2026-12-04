# RAGAnchor 扫描 PDF 自动 OCR 设计

2026-12-01 · P2 文档导入扩展

管理员上传扫描 PDF 后，系统在后台识别文字并生成分片预览。确认入库后，文档按现有索引流程发布，召回和问答引用指向原 PDF 页码。预览和文档版本均可下载带文字层的副本。原件与副本分别保存。范围覆盖本地上传的扫描 PDF 和由文字页、扫描页组成的混合 PDF，语言为简体中文和英文。[能力路线图](../plans/2026-11-04-rag-anchor-core-capabilities-roadmap.md) · [现有多格式导入契约](2026-11-27-rag-anchor-document-ingestion-design.md)

## 1. 处理方式

逐页提取原文字，再对缺少可提取文字且含图像的页执行 OCR。这种分流沿用了成熟 PDF 解析器优先利用原文字的做法。首版按物理页处理。含少量可提取文字的页面按文字页处理，适用于按页混合的文档。分片预览展示本次识别的范围与未读页。带文字层的副本用标准 PDF 输出，并按原页码校验。[OCRmyPDF 原理](https://ocrmypdf.readthedocs.io/en/latest/introduction.html) · [Debian Bookworm 命令手册](https://manpages.debian.org/bookworm/ocrmypdf/ocrmypdf.1.en.html)

```mermaid
flowchart LR
    Upload["上传 PDF"] --> Job["现有后台导入任务"]
    Job --> Read["有界子进程逐页读取原 PDF"]
    Read --> Choice{"有扫描页"}
    Choice -->|有| OCR["隔离容器补文字层"]
    Choice -->|沿用文字页| Preview["按原页码生成分片预览"]
    OCR --> Copy["校验带文字层的副本"]
    Copy --> Preview
    Copy --> Download["下载文字版 PDF"]
    Preview --> Confirm["确认入库"]
    Confirm --> Publish["启动解析并发布索引"]
    Publish --> Cite["召回、问答和引用"]
```

| 单页情况 | 取文策略 | 页面结果 |
| --- | --- | --- |
| 可提取文字 | 使用原 PDF 提取到的文字 | 保留实际页码 |
| 无可提取文字且含图像 | 标为 OCR 候选。在有界子进程中检查页面实际绘制的图像，涵盖图像 XObject、内联图像及页面调用的 Form XObject | 标注已识别页和未识别页 |
| 空页或提取失败 | 记录实际页码和原有提示 | 与相邻分片保留页码间隔 |
| 整份加密、结构无效或页数超限 | 由原 PDF 预检给出对应错误 | 停在上传状态页 |

有可读页且部分扫描页仍缺文字时，预览列出具体页码，管理员核对后可确认入库。副本在至少一个候选页识别到文字且通过校验时提供下载。实际执行 OCR 后整份文档仍无可用文字时标记 `ocr_no_text`。OCR 服务整体失败时保留失败状态。需要 OCR 且含已填签名值的 PDF 返回 `ocr_signed_pdf`，检查只需识别签名字段是否已填写。空签名字段按普通 PDF 处理，已有文字且无需 OCR 的签名 PDF 走原文字路径。

## 2. 接入位置与队列

沿用 `parse_document_import`、`DocumentImportService.create_file`、`run_document_import` 和 `make_document_preview`。首次接收 PDF 时，API 根据部署开关在 Job 载荷里保存 `pdf_ocr_policy: auto-v1`。开关关闭或历史任务缺少该字段时执行已有 PDF 路径。相同请求键继续复用先前任务与策略，原来用于判断请求是否相同的指纹值延续既有计算方式。[上传和 Worker 实现](../../../src/rag_anchor/uploads/imports.py)

`auto-v1` PDF 的读取在现有解析子进程中增加结构化结果，返回页数、页框与旋转、带页码的文字段、扫描页号、跳过原因和签名信息。Worker 在解析阶段使用这个结果决定是否调用 OCR。有扫描页时通过短事务锁定现有 Job，并在结果中记录尝试编号和 `processing_phase=ocr`。状态接口只在任务为 running 且尝试编号一致时展示该阶段。

执行 OCR 前结束现有数据库事务。Worker 通过 HTTPX 异步 UDS 请求等待，定期调用 `ExecutionContext.checkpoint()` 续租并检查取消。取消、过期、失去租约或 Worker 中途退出会关闭请求。最终保存前，按 Job、导入记录的顺序重新加锁并核对尝试编号、Worker 归属、租约、取消状态及导入期限。一个 Job 的有效尝试同批保存副本、摘要、预览和指纹。按原页码合并原文与 OCR 段，复用现有 8 MiB 预览大小、4,000 个分片上限和引用缺页处理。[任务租约](../../../src/rag_anchor/jobs/lease.py) · [预览构建](../../../src/rag_anchor/uploads/binary.py)

## 3. 本地 OCR 容器

部署使用可选 `docker-compose.pdf-ocr.yml`。普通 Worker 通过共享卷中的 Unix 套接字调用 OCR 容器。OCR 容器使用 `network_mode: none` 和非 root 用户，根文件系统只读，挂载私有临时文件系统与套接字卷，并启用 `cap_drop: [ALL]` 和 `no-new-privileges`。卷目录权限为 `0700`，OCR 容器与调用 Worker 使用 UID 10001，Worker 只读挂载并配置 `nocopy: true`。OCR 容器环境仅包含 OCR 配置。首次启动由镜像内预建目录填充卷并提供所有者和权限。通过 UDS 健康检查后再启动挂载该卷的 Worker。容器重启时只清理已失效的旧套接字文件。[现有运行镜像](../../../Dockerfile) · [OCRmyPDF 隔离说明](https://ocrmypdf.readthedocs.io/en/latest/pdfsecurity.html)

| 接口或限制 | 约定 |
| --- | --- |
| 私有接口 | 仅通过 Unix 套接字监听。`GET /ready` 检查工具与语言包。`POST /ocr` 接收 `application/pdf` 原始字节及 `X-OCR-Pages`。页码是 1 到 200 间递增且不重复的整数，以逗号分隔。服务端校验页码确在文档范围内。成功返回 200、`application/pdf` 和 `X-OCR-Engine`，版本格式为 `ocrmypdf/<version>+tesseract/<version>` |
| 运行工具 | Debian Bookworm 的 `ocrmypdf`、`tesseract-ocr-chi-sim`、`tesseract-ocr-eng`。以 Debian 工具的绝对路径启动 CLI，独立于 API 的 Python 虚拟环境 |
| 进程限制 | 一个 OCR 容器同时执行一份文件，使用一个 OCR 进程任务及 `OMP_THREAD_LIMIT=1`。建议初始容器限额为 2 vCPU、1 GiB 内存、64 个进程和 512 MiB 临时文件系统 |
| 数据和时间 | Compose 将同一个 `RAG_ANCHOR_PREVIEW_MAX_BYTES` 传给 API、普通 Worker、OCR 容器与控制台网关，默认 10 MiB。网关为 multipart 请求另留 1 MiB。输出上限为 20 MiB。页数沿用 200 页上限。单页限时 35 秒，整次 OCR 最长 300 秒且受本次导入剩余期限约束。扫描像素上限与临时空间同时限制 |
| 停止与清理 | Worker 取消等待时关闭 UDS 请求。OCR 容器收齐受限请求体后监听连接断开和超时。取消时先停止进程组并等待，必要时强制终止。即使连接断开与服务端超时相继发生，也在子进程回收后清理临时文件并释放 OCR 并发槽 |
| 并发与不可用 | 基础 Compose 配置用一个普通 Worker 串行领取任务。OCR 容器忙碌返回 503，Worker 按现有 Job 退避处理忙碌及暂时不可达。含有原文字且无扫描候选的 PDF 直接生成预览 |

CLI 固定使用 `--output-type pdf --optimize 0 --skip-text --pages <候选页> --jobs 1 --tesseract-timeout 35 --skip-big 40 --max-image-mpixels 40 --pdf-renderer sandwich -l chi_sim+eng`。OCR 容器以固定参数启动进程组，临时文件名由容器生成。服务端和客户端均累计限制响应的实际字节数。私有 HTTP 错误体只携带稳定的 `reason`。请求不合规用 400，尺寸超限用 413，引擎或校验失败用 422，忙碌用 503，执行超时用 504。退出码和响应错误映射到稳定原因，应用日志仅记录任务标识、版本、时长、页数、字节数及错误码。[Debian 包](https://packages.debian.org/bookworm/ocrmypdf) · [OCR 选项](https://manpages.debian.org/bookworm/ocrmypdf/ocrmypdf.1.en.html) · [中文语言包](https://tesseract-ocr.github.io/tessdoc/Data-Files.html)

输出需通过 PDF 签名、页数、页面可见尺寸和旋转校验，尺寸允许 0.01 点的表示误差。Worker 重新从副本读取候选页。已有文字页的提取结果应与原页一致，按页对照时沿用既有证据空白归一规则。CLI 可能在单页超时或跳过过大的页面后仍成功退出，最终以重新提取到的页为准。

## 4. 数据、下载与界面

在 `document_imports` 和 `document_revision_inputs` 分别增加可空的 `searchable_pdf_bytes` 与 `searchable_pdf_sha256`。数据库约束要求两列同时为空或同时有值，副本仅关联 PDF 且满足字节上限。字节列延迟读取。原件继续由 `content_bytes` 与既有摘要记录。执行过 OCR 的预览增加 `pdf_ocr`，包含工具版本、候选页、已读页和未读扫描页。只有 OCR 分支把策略、元数据和副本摘要纳入确认指纹。旧指纹序列化排除新增字段，保留原有空值与云文档快照规则。确认前核对副本的实际摘要。

确认入库时，复用已加锁的导入确认事务。把副本及其摘要复制到该文档版本的输入记录，与原件和正常化后的段落一同提交。成功后按现有入库回执逻辑清理临时副本。提交重放返回既有回执。启动解析和重建索引使用已入库的版本及分片，OCR 只在上传导入阶段运行。取消、丢弃、过期清理均清除临时副本。停用或软删除时保留版本输入、关闭副本下载。版本记录被物理清理时，现有外键级联回收对应版本输入。[导入确认](../../../src/rag_anchor/uploads/imports.py) · [版本输入模型](../../../src/rag_anchor/db/models.py) · [文档状态](../../../src/rag_anchor/admin/service.py)

| 接口 | 约定 |
| --- | --- |
| 能力接口 | `GET /api/v1/admin/document-imports/capabilities?knowledge_base_id=...` 增加可选 `pdf_ocr_enabled`，由 API 开关、后台导入开关和知识库活跃状态决定 |
| 导入状态与版本 | 导入状态添加可选 `processing_phase`、`pdf_ocr` 和 `has_searchable_pdf`。文档版本公开可下载标志，导入响应内不嵌入 PDF 字节 |
| 预览下载 | `GET /api/v1/admin/document-imports/{import_id}/searchable-pdf` 要求导入归属当前管理员、知识库活跃、状态为 `preview_ready`、在有效期内且副本存在 |
| 版本下载 | `GET /api/v1/admin/documents/{document_id}/searchable-pdf?revision_id=...` 要求管理员文档读权限、知识库活跃、版本属于该文档、版本已确认且可查看。查询同时校验文档未退役、版本状态及附件存在。下载可用性由授权和附件状态决定，独立于新任务接收开关 |
| 下载响应 | 成功返回 `application/pdf` 附件，带 `Cache-Control: private, no-store` 与 `X-Content-Type-Options: nosniff`。缺失、越界或退役返回 404，鉴权失败返回 401，错误体使用既有 Envelope |

上传页启用时显示「扫描页将自动识别文字」。轮询到 OCR 阶段显示「正在识别文字」，继续提供取消。预览展示已识别页数与未读页码，已有分片确认入口承载审核。版本页展示所选版本的「下载文字版 PDF」，沿用管理员 Bearer 鉴权。两条成功下载路由作为明确的二进制响应例外记录于 ADR，并纳入生成的 OpenAPI 和前端类型。[详情工作区规范](../../../frontend/standards/knowledge-base-detail.md)

## 5. 错误和发布

| 失败原因 | 行为 |
| --- | --- |
| `ocr_required` | 策略关闭时沿用现有文字层提示 |
| `ocr_signed_pdf` 或 `ocr_no_text` | 终止本次导入，说明签名限制或未识别到文字 |
| `ocr_timeout`、`ocr_input_too_large` 或 `ocr_output_too_large` | 达到硬限制后终止本次导入。输入与生成副本超限分别提示 |
| `ocr_unavailable` | OCR 容器忙碌或暂不可达时由队列按既有次数重试，耗尽后在上传页展示原因 |
| `ocr_failed` | 引擎失败、响应协议错误、已收到响应头但响应体截断，或副本校验未通过。终止本次导入并展示安全提示 |
| 用户取消、过期或租约变更 | 停止等待并回收 OCR 工作，旧尝试退出写回 |

API 在任务终止时读取 `Job.result_json.failure_reason`。沿用现有可重试与永久失败分类。临时异常退避后的最后一次失败也须写入稳定原因。`RAG_ANCHOR_PDF_OCR_ENABLED` 是 API 接收新 OCR 策略的开关，默认关闭。`RAG_ANCHOR_PDF_OCR_SOCKET` 由可选 Compose 配置注入普通 Worker。部署先应用追加式迁移并更新 API、普通 Worker 和控制台，再确认同队列的旧普通 Worker 已退出且 OCR 容器健康，最后打开 API 开关。旧版普通 Worker 会领取普通导入任务，所以以**版本更新完成**作为开启条件。[领取规则](../../../src/rag_anchor/jobs/queue.py) · [任务失败处理](../../../src/rag_anchor/jobs/runner.py)

关闭功能时先关闭 API 开关，完成或取消已受理的 `auto-v1` 任务，再停止 OCR 容器。冷回滚到旧 API 之前，已生成 OCR 预览的导入须确认、丢弃或过期，以便在相应版本完成预览指纹校验。冷回滚保留升级后数据库和已确认副本，迁移服务使用识别当前数据库版本的镜像。现有导入数据的可读性和回滚顺序在本地 CI 验证。

## 6. 验收与实施依据

- 有文字 PDF、纯扫描 PDF、混合 PDF 和无可用文字样本均有覆盖。验证原件摘要、副本可检索文本、页数及页框、预览状态、未读页提示、召回和问答引用页码。
- 回归取消、租约过期和重领、工具不可达及重试耗尽、清理和越权下载。验证开关关闭及旧导入回执的兼容性。
- 用中英固定合成样本做离线回归。实际 45 页扫描件已有手动加文字层后通过现有解析器的证据。目标部署使用授权样本记录准确性、处理时长、峰值资源与关键页码，据实校准首版的批量扫描额度。
- 实施顺序、测试入口和启用门槛见 [TDD 实施计划](../plans/2026-12-01-rag-anchor-pdf-ocr-implementation-plan.md)。
