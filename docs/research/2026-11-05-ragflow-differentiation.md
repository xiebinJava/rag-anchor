# RAGAnchor 如何与 RAGFlow 形成差异化

> 调研日期：2026-11-05  
> 研究范围：RAGFlow 官方 GitHub 仓库、官方文档、官方架构与特性说明；当前仓库的冻结路线图和核心代码仅作内部产品状态核对。  
> 研究目的：确定 RAGAnchor 的产品定位、避战边界、可形成优势的具体场景，以及接下来三个可验收的里程碑。

## 结论先行

RAGFlow 和 RAGAnchor 不应该被做成两个争夺同一功能清单的产品。

- **RAGFlow 的主航道**是“复杂文档理解 + 高级检索 + Knowledge Compilation + Agent/Context 平台”：它把解析、检索、聊天、Agent、记忆、工具和多种知识组织方式放进一个完整平台。
- **RAGAnchor 的主航道**应该是“证据优先、厂商中立、轻量自托管的 RAG 基础设施”：它不追求支持最多格式或拥有最复杂的 Agent，而是把每次回答的证据、版本、模型、索引、错误和变更都做成可验证、可复现、可审计的契约。

建议将 RAGAnchor 的一句话定位冻结为：

> **RAGAnchor：一个证据优先、版本可复现、接口稳定、部署轻量的厂商中立 RAG 服务。**

这不是声称 RAGFlow 做不到这些事情，而是决定 RAGAnchor 把哪些事情放进核心产品契约，哪些事情交给可选适配器或暂不建设。

## 1. 研究方法和证据边界

### 1.1 外部来源

本研究只使用 RAGFlow 官方一手来源：

1. 官方 GitHub 仓库 README、官方仓库内的基础文档、用户指南和发布说明；
2. RAGFlow 官方文档站的 Dataset、Retrieval、Chat、Agent、数据源和部署文档；
3. RAGFlow 官方 FAQ 对部署依赖、文档引擎、资源和运行方式的说明。

没有使用博客、媒体报道、社区测评、第三方 Benchmark 或竞品评论。因此，本文关于 RAGFlow 优势的表述是“官方产品能力的证据汇总”，不是独立性能排名；本文没有据此声称任何一方在真实数据集上的准确率更高。

外部能力结论以官方仓库 `main` 和官方文档 `v1.0.0-rc3` 的公开内容为准。官方发布说明显示，`v1.0.0-rc3` 于 2026-10-30 发布，并包含 Agentic、知识编译、数据源和文档引擎等持续演进内容。[RAGFlow 官方发布说明](https://ragflow.io/docs/v1.0.0-rc3/release_notes)

### 1.2 当前仓库核对范围

本仓库只读核对了：

- [冻结路线图](../superpowers/plans/2026-11-04-rag-anchor-core-capabilities-roadmap.md) 的定位、当前状态、非目标、技术路线和 P2 边界；
- [README](../../README.md) 的运行方式、API、Provider、评估和部署说明；
- [文档解析器](../../src/rag_anchor/documents/parsers.py)、[分块器](../../src/rag_anchor/documents/chunking.py)、[Embedding 抽象](../../src/rag_anchor/embeddings/provider.py)、[混合检索](../../src/rag_anchor/rag/hybrid_retrieval.py)、[引用校验](../../src/rag_anchor/generation/citations.py)、数据库模型和 Docker Compose。

仓库治理上有一个需要后续单独处理的状态漂移：路线图快照仍把独立 React/Vite 前端列为“尚未具备”，但当前仓库已经存在 `frontend/` 工程。本文按“前端代码已经存在，但路线图状态尚未同步”的事实解读，不在本调研中修改冻结路线图。

## 2. RAGFlow 已经覆盖的能力

| 能力域 | 官方来源中已明确的能力 | 对 RAGAnchor 的含义 |
|---|---|---|
| 复杂文档理解 | DeepDoc 处理 PDF、扫描件，结合 OCR、表格结构识别和版面识别；官方快速开始还列出 Word、PowerPoint、Excel、图片、PDF、扫描件、结构化数据和网页等格式。[DeepDoc 与术语说明](https://github.com/infiniflow/ragflow/blob/main/docs/references/glossary.mdx) · [Quickstart](https://github.com/infiniflow/ragflow/blob/main/docs/quickstart.mdx) | 不应把“支持更多文件扩展名”当作 RAGAnchor 的第一竞争点。 |
| 可配置入库流水线 | Parser → Transformer → Chunker → Compiler → Indexer；Transformer 可以补充摘要、关键词、问题、标签和元数据。[官方入库流水线说明](https://github.com/infiniflow/ragflow/blob/main/docs/guides/agent/ingestion_pipeline/understand_core_ingestion_pipeline_components.md) | RAGFlow 的优势是入库能力的广度和可视化编排；RAGAnchor 应先把解析、分块、索引的行为契约和回归证据做深。 |
| 分块和人工干预 | 模板化分块、分片结果预览、手工编辑 Chunk、添加关键词或问题来改善检索。[官方 Quickstart](https://github.com/infiniflow/ragflow/blob/main/docs/quickstart.mdx) | RAGAnchor 不需要复刻全部编辑器，但应提供更强的配置版本、前后差异和评估反馈闭环。 |
| 基础检索 | 向量检索、全文检索、混合检索、RRF、Top N、相似度阈值、元数据过滤、跨语言检索。[官方术语表](https://github.com/infiniflow/ragflow/blob/main/docs/references/glossary.mdx) · [Retrieval Testing](https://github.com/infiniflow/ragflow/blob/main/docs/guides/dataset/retrieval_testing.md) | “有混合检索”本身不是差异化；差异应落在可复现、可解释、可回归。 |
| 高级检索 | Reranker、关键词分析、语义扩展、问题拆分/合并、证据检查，以及 Agentic Retrieval 的多轮检索和推理。[官方 Retrieval Testing](https://github.com/infiniflow/ragflow/blob/main/docs/guides/dataset/retrieval_testing.md) · [官方 Agent Context Engine 说明](https://github.com/infiniflow/ragflow/blob/main/docs/basics/agent_context_engine.md) | 不宜现在正面堆叠所有高级检索旋钮；先明确每个新增策略对评估指标、延迟和成本的影响。 |
| 知识编译 | 可把文档或 Dataset 编译成 Wiki、Graph、Tree、PageIndex、Mindmap、Timeline 和 Skills。[官方 README](https://github.com/infiniflow/ragflow/blob/main/README.md) · [官方术语表](https://github.com/infiniflow/ragflow/blob/main/docs/references/glossary.mdx) | 这是 RAGFlow 的知识组织和上下文工程方向，RAGAnchor 不应在短期内复制。 |
| Chat / Search / Agent | Search 面向直接检索；Chat 支持知识库问答、引用、关键词分析、多轮对话、跨语言和网页搜索；Agent 面向分支、工具调用、数据处理和多步编排。[Search 与 Chat FAQ](https://github.com/infiniflow/ragflow/blob/main/docs/faq.mdx) · [Chat 功能说明](https://ragflow.io/docs/v1.0.0-rc3/chat_feature_overview_and_creation) · [Agent 工作流说明](https://ragflow.io/docs/v1.0.0-rc3/agent_overview) | RAGFlow 已经是完整应用平台，不是单纯检索库；RAGAnchor 应保持“可嵌入的后端服务”定位。 |
| 记忆和工具上下文 | 官方 Agent Context Engine 说明把 Knowledge Core、Memory Layer、Tool Orchestrator 作为统一上下文引擎的三部分。[官方 Agent Context Engine](https://github.com/infiniflow/ragflow/blob/main/docs/basics/agent_context_engine.md) | RAGAnchor 当前不进入长期记忆、工具编排和 Agent 平台竞争。 |
| 数据源同步 | 官方文档覆盖数据源连接、测试连接、绑定 Dataset、同步、刷新、删除同步和同步日志；官方数据源配置文档列出多类外部来源。[数据源同步](https://ragflow.io/docs/v1.0.0-rc3/add_data_source/add_to_knowledge_base_and_sync) · [数据源配置](https://ragflow.io/docs/v1.0.0-rc3/add_data_source/data_source_configuration) | RAGFlow 的优势是连接器广度；RAGAnchor 应优先建立权限边界、显式范围和安全同步语义。 |
| 模型和 API | 支持配置 LLM、Embedding、Rerank 等模型；提供 HTTP API；Chat 和 Agent 支持流式与非流式响应。[官方 Quickstart](https://github.com/infiniflow/ragflow/blob/main/docs/quickstart.mdx) · [官方 FAQ](https://github.com/infiniflow/ragflow/blob/main/docs/faq.mdx) | RAGAnchor 的差异不应是“支持更多模型”，而应是 Provider 可替换且切换不破坏索引和 HTTP 契约。 |
| 运维和部署 | 官方默认部署使用 Docker Compose；文档说明默认文档引擎为 Elasticsearch，也支持 Infinity；官方 FAQ 说明系统包含解析、索引、任务、元数据、缓存和对象存储等多个组件。[官方 README](https://github.com/infiniflow/ragflow/blob/main/README.md) · [官方 FAQ](https://ragflow.io/docs/v1.0.0-rc3/faq) | 这说明 RAGFlow 选择了完整平台能力；RAGAnchor 可以用更小的部署面形成优势。 |

## 3. RAGFlow 的强项和产品取舍

### 3.1 强项

#### 强项一：复杂非结构化文档的“质量入口”

RAGFlow 的产品逻辑是“先把复杂文档理解好，再做检索和生成”。DeepDoc、OCR、表格结构识别、版面识别、模板分块和 Chunk 可视化，使它适合 PDF、扫描件、表格、演示文稿等结构复杂内容。[官方术语表](https://github.com/infiniflow/ragflow/blob/main/docs/references/glossary.mdx) 明确把 DeepDoc 定义为复杂文档理解能力；[官方 README](https://github.com/infiniflow/ragflow/blob/main/README.md) 将复杂格式文档理解列为核心特性。

这是一条很强的产品路线，因为很多 RAG 失败并非发生在向量检索，而是发生在原始文档没有被正确解析、表格关系被破坏或结构信息在分块时丢失。

#### 强项二：把检索调试和应用配置放进同一个工作台

RAGFlow 的 Dataset 页面同时提供文件管理、分片、Retrieval Testing、日志和配置；官方 Retrieval Testing 文档还建议先验证目标 Chunk 是否被召回，再区分是解析、分片、元数据、检索参数还是模型问题。[官方 Dataset Overview](https://ragflow.io/docs/v1.0.0-rc3/dataset_overview) · [官方 Retrieval Testing](https://github.com/infiniflow/ragflow/blob/main/docs/guides/dataset/retrieval_testing.md)

这让 RAGFlow 对知识库管理员和应用搭建者很友好：可以在一个 UI 中完成导入、调参、测试和上线。

#### 强项三：从 RAG 走向上下文工程和 Agent

RAGFlow 官方定位已经从 RAG 引擎扩展到 Agent Context Engine，包含 Knowledge Core、Memory Layer 和 Tool Orchestrator；Agent 工作流支持条件、分类、循环、HTTP、数据库、MCP 和自定义代码等多步编排。[官方 Agent Context Engine](https://github.com/infiniflow/ragflow/blob/main/docs/basics/agent_context_engine.md) · [官方 Agent 工作流说明](https://ragflow.io/docs/v1.0.0-rc3/agent_overview)

这让 RAGFlow 不只解决“从文档找一段文字”，而是解决“如何为 Agent 动态组装上下文并完成任务”。

#### 强项四：连接器和格式覆盖带来的上手价值

官方文档提供多种数据源连接和同步流程，且强调连接测试、同步状态和删除同步；对希望快速接入已有知识来源的团队，这种覆盖范围本身就是产品价值。[官方数据源同步文档](https://ragflow.io/docs/v1.0.0-rc3/add_data_source/add_to_knowledge_base_and_sync)

### 3.2 产品取舍

下面是基于官方文档的产品推断，不是 RAGFlow 官方对自身的负面评价。

1. **能力广度换取更高的运行和认知成本。** 官方 FAQ 说明 RAGFlow 需要处理文档解析、Embedding、全文和向量索引、任务、元数据、缓存和对象存储等组件；官方 Quickstart 给出的推荐起始配置是 4 CPU、16 GB RAM、50 GB 磁盘。[官方 FAQ](https://ragflow.io/docs/v1.0.0-rc3/faq) · [官方 Quickstart](https://github.com/infiniflow/ragflow/blob/main/docs/quickstart.mdx) 这意味着它适合需要完整平台能力的部署，但不一定是“只想在一个应用旁边嵌入 RAG API”的最小选择。

2. **更强的推理能力换取额外延迟和模型调用。** 官方文档说明 Agentic 模式适合跨文档调查和比较，但一般会更慢并调用模型更多；官方 Retrieval Testing 也说明启用 Rerank 可能增加检索延迟。[官方术语表](https://github.com/infiniflow/ragflow/blob/main/docs/references/glossary.mdx) · [官方 Retrieval Testing](https://github.com/infiniflow/ragflow/blob/main/docs/guides/dataset/retrieval_testing.md) 因此，RAGFlow 的“更强”通常需要用更高的计算、模型调用和调参成本换取。

3. **完整平台换取更大的产品表面积。** Dataset、Chat、Search、Agent、Knowledge Compilation、Memory、数据源、模型中心和运维组件共同组成完整平台。这适合希望少写业务胶水代码的用户，但也意味着升级、配置、故障定位和部署适配的决策面更大。这一判断是由官方能力矩阵和部署架构推导出的产品取舍，不是对实现质量的判断。

4. **RAGFlow 优先优化“应用完成度”，RAGAnchor 可以优先优化“基础设施确定性”。** RAGFlow 的官方主叙事是把复杂数据变成可用的 Chat/Agent/Context；RAGAnchor 的路线图则把 HTTP 契约、版本、引用、评估和安全发布放在第一优先级。两者可以互补，不需要追求同一层的产品形态。

## 4. 当前 RAGAnchor 的能力基线

### 4.1 已经形成的可差异化基础

根据当前路线图和代码，RAGAnchor 已经具备以下适合继续放大的基础：

| 能力 | 当前证据 | 可形成的产品方向 |
|---|---|---|
| 完整证据链 | 路线图定义“解析 → 分块 → 索引 → 检索 → 受证据约束回答 → 可追溯引用”；[引用校验器](../../src/rag_anchor/generation/citations.py) 按 Chunk、Revision 和 active 版本校验引用。 | 将 Citation 从展示字段提升为回答发布前的硬约束和审计对象。 |
| 原子版本发布 | 路线图定义 Revision 和 IndexVersion；新索引完成后才切换 active，失败保留旧 active。数据库模型和索引服务已经有对应字段与发布逻辑。 | 做“可回滚、可比较、可复现”的知识变更，而不只是“重新跑一次解析”。 |
| 混合检索基线 | 当前实现使用关键词 + pgvector 向量 + RRF，无重排；路线图明确要求记录原始分数、融合分数、Chunk 身份和 active Revision 身份。 | 做透明的检索诊断和评估回归，不以参数数量取胜。 |
| 评估和 CI | 路线图已有版本化评估集、Recall、Citation、No-answer 和 latency 指标；README 保留 v1/v2 baseline、Fake/fixed-vector/lexical 评估方式。 | 把“能解释质量变化”做成核心体验，服务开发团队而非只服务最终问答用户。 |
| Provider 可替换且 fail-closed | [EmbeddingProvider](../../src/rag_anchor/embeddings/provider.py) 和 Answer Provider 通过接口隔离；默认 Fake，`http_json` 可选；Provider/index 不匹配时是稳定错误，不伪装成 `no_answer`。 | 形成模型供应商中立、可迁移和可测试的接入层。 |
| 部署面较小 | [pyproject.toml](../../pyproject.toml) 的核心运行依赖集中在 FastAPI、SQLAlchemy、PostgreSQL/pgvector、Alembic 和 Uvicorn；[Docker Compose](../../docker-compose.yml) 只要求 Postgres、API、Worker 和一次性迁移服务，不要求 Redis。 | 服务可以作为现有应用的后端组件，而不是必须单独运营的一整套平台。 |
| 受控同步语义 | 路线图要求显式 SourceScope、权限/范围不明时默认拒绝、同步不完整时保留旧 active、明确删除才下线。 | 把“知识变更安全”做成可测试的产品承诺。 |

### 4.2 当前不应掩盖的差距

RAGAnchor 当前仍明显弱于 RAGFlow 的地方包括：

- 当前 Parser 只支持 `.md`、`.markdown` 和 `.txt`，[解析器](../../src/rag_anchor/documents/parsers.py) 没有 DeepDoc 级别的 OCR、表格和版面理解；
- 当前检索有关键词、向量和混合检索，但没有 Reranker；
- 当前没有 Knowledge Compilation、Graph、Tree、Memory、Agent Canvas、流式多轮 Chat；
- 当前 Provider 的真实网络适配是可选能力，Fake 仍是默认，真实语义召回不能用 Fake baseline 证明；
- 路线图仍把高级前端、多模态、图谱、层级检索、长期记忆和重排序放在 P2 或更后面。

这些不是需要立即补齐的缺陷，而是当前差异化策略必须承认的边界。差异化不是假装已经拥有 RAGFlow 的能力，而是选择另一套更适合目标用户的产品承诺。

## 5. RAGAnchor 不应正面竞争的方向

### 5.1 不以“格式数量”竞争

不建议把路线图改成“尽快支持 PDF、DOCX、XLSX、图片、扫描件、视频等全部格式”。RAGFlow 已经把 DeepDoc、OCR、表格结构和版面识别作为成熟能力；正面追赶会把 RAGAnchor 拉入模型资产、原生库、GPU/CPU、版面解析和复杂回归数据的长期投入。

建议：

- 核心继续保持 Markdown/TXT 和通用 Parser/Chunker 契约；
- 复杂格式通过可选 Parser 适配器接入；
- 每增加一种格式，必须同时增加“解析正确性、分片可解释性、引用回跳和评估集”验收；
- 不把“支持格式数量”作为首页主指标。

### 5.2 不以“Agent 功能数量”竞争

RAGFlow 已经覆盖 Agentic Retrieval、视觉工作流、工具调用、分支、循环、记忆和上下文编排。RAGAnchor 如果复制 Agent Canvas，产品会从 RAG 基础设施变成第二个全栈 Agent 平台，既失去轻量优势，也会削弱核心质量门禁。

建议：先提供清晰的 Retrieval/Answer API 和可观测的证据对象，让其他 Agent 或业务应用把 RAGAnchor 当作一个可信知识服务调用。

### 5.3 不以“连接器数量”竞争

RAGFlow 的官方数据源体系已经覆盖多种外部来源。RAGAnchor 不应建立一个连接器目录作为主要增长指标，而应优先完成：

- 显式同步范围；
- 权限查询失败默认拒绝；
- 增量同步可重放；
- 不完整同步不误删；
- 明确删除才下线；
- 同步前后差异可审计。

一个安全、可测试、可复用的 SourceAdapter，优先级高于十个无法证明权限和删除语义的连接器。

### 5.4 不以“UI 功能总量”竞争

RAGFlow 已经是面向知识库管理员、Chat 用户和 Agent 构建者的完整平台。RAGAnchor 的 UI 应该服务于三类高价值任务：上传/版本发布、检索诊断、任务和证据审计；不应为了追求页面数量加入不属于核心契约的复杂工作台。

### 5.5 不以“换一个更大的检索引擎”竞争

RAGFlow 官方文档说明其默认使用 Elasticsearch，并支持 Infinity；这条路线适合需要全文、向量、短语和高级排序能力的完整平台。RAGAnchor 的第一实现已经选择 PostgreSQL + pgvector，并通过 VectorStore 接口隔离。除非评估集和规模指标证明 PostgreSQL 成为瓶颈，否则不应为了对齐 RAGFlow 立即引入专用文档引擎、分布式向量数据库或更多必选基础设施。

## 6. RAGAnchor 可以形成优势的具体场景

下面的场景不是“RAGFlow 无法做到”，而是 RAGAnchor 可以把它们做成更明确、更低摩擦的默认体验。

### 场景一：RAG 质量工程和 CI 回归

**目标用户：** 正在开发知识问答应用的后端团队、RAG 工程师、开源项目维护者。  
**用户痛点：** 调整分片、Embedding、检索器或提示词后，不知道质量到底变好了还是只是人工感觉不同。  
**RAGAnchor 的优势：** 版本化评估集、固定向量/词法 baseline、Recall/Citation/No-answer/Latency 指标、Provider 元数据和 CI 门禁组合成“可提交、可回归”的质量链路。  
**产品切入点：** `rag-anchor eval`、评估报告 diff、失败 Case 详情、每条答案的 Revision/Index/Provider 追踪。  
**边界：** RAGFlow 也有 Retrieval Testing；差异不在“有没有测试页面”，而在 RAGAnchor 将评估结果作为 API/CI 契约，而不只作为交互式调参工具。[RAGFlow Retrieval Testing](https://github.com/infiniflow/ragflow/blob/main/docs/guides/dataset/retrieval_testing.md)

### 场景二：小型自托管部署和现有应用嵌入

**目标用户：** 需要在本地、单机或现有 Docker 环境中嵌入 RAG 的开发团队。  
**用户痛点：** 不希望为一个 RAG 能力额外运维多套搜索、缓存、对象存储和任务基础设施。  
**RAGAnchor 的优势：** PostgreSQL + pgvector 是第一实现，默认 Fake Provider 可以离线运行，API/Worker/数据库边界清楚，查询契约稳定。  
**产品切入点：** 一条命令启动、可复制的 Compose、健康/就绪探针、OpenAPI、稳定错误码、可选 Provider。  
**边界：** 这不是“RAGAnchor 永远适合大规模数据”。超大规模、复杂格式和高并发检索仍应优先评估成熟平台或专用引擎。

### 场景三：需要证据、版本和回滚的受控知识库

**目标用户：** 管理规范、技术手册、产品文档、版本化知识等对来源准确性有要求的团队。  
**用户痛点：** 文档更新后回答引用了哪个版本不清楚；索引失败可能把半成品发布出去；同步中断可能误删内容。  
**RAGAnchor 的优势：** `DocumentRevision`、`IndexVersion`、active 指针、CitationValidator、构建后发布和失败保留旧 active 共同提供可追溯发布语义。  
**产品切入点：** 发布前检查、版本 diff、回滚、引用回跳、同步 dry-run、变更审计。  
**边界：** 当前默认不是多用户/组织级 ACL，也不是 SSO 平台。它适合受控共享知识范围和本地管理员模型，不应包装成完整企业身份权限系统。

### 场景四：模型供应商变化频繁的应用

**目标用户：** 需要在本地模型、云模型或不同 Embedding 服务之间切换的团队。  
**用户痛点：** 模型替换牵连业务代码、索引格式、查询契约和回归结果。  
**RAGAnchor 的优势：** Provider 通过 Protocol 隔离，`model_key`、`embedding_version`、维度和 active index 兼容性可验证；配置不完整时 fail-closed，不静默回退。  
**产品切入点：** 新 Provider 先跑离线评估，再构建新 IndexVersion，最后原子切换；旧版本保持可回滚。

### 场景五：作为业务系统的 RAG 基础服务，而不是最终应用平台

**目标用户：** 已有门户、客服、开发者工具或业务应用，只需要一个可控的检索/回答后端。  
**用户痛点：** 不希望把产品 UI、用户体系和 Agent 编排全部绑定到某一个 RAG 平台。  
**RAGAnchor 的优势：** 清晰的 HTTP API、统一 Envelope、Swagger、可替换适配器和较小的核心包。  
**产品切入点：** 把 RAGAnchor 定位成“知识检索与证据服务”，让上层应用自己决定会话、用户体验和 Agent 工作流。

## 7. 建议冻结的差异化原则

1. **证据优先：** 没有可解析、版本一致的证据，就不能发布有事实断言的答案。
2. **版本优先：** 文档、分片、Embedding、Index 和 Provider 都应有可追踪身份；新版本失败时旧 active 继续服务。
3. **评估优先：** 任何检索策略、分片规则或 Provider 变化，都先在固定评估集上比较，再进入默认配置。
4. **部署克制：** 默认路径保持 PostgreSQL + pgvector + API/Worker；新增基础设施必须有规模或能力证据。
5. **适配器优先：** 复杂格式、真实模型和外部知识源通过可替换适配器接入，不能污染核心领域模型。
6. **安全变更：** 权限范围不明、同步不完整、索引不完整和 Provider 不兼容时默认拒绝或保留旧 active。
7. **面向开发者的可观测性：** 每个结果都能解释“用了什么版本、召回了什么、为什么没有答案、耗时在哪里”。

## 8. 接下来三个里程碑和验收指标

以下三个里程碑建议作为现有冻结路线图中 P2 的实施切片，而不是立即新增顶层里程碑。每个切片仍应遵循“设计文档 → TDD 计划 → 实现 → 验收记录”的流程；如要改变路线图范围，先更新路线图再编码。

### D1 / P2-A：Evidence Contract & Quality Gate

**目标：** 把“可验证证据链”从当前后端能力和诊断页提升为 RAGAnchor 的第一核心产品体验。

**主要工作：**

- 固化 Retrieval/Answer/Citation 的证据对象，至少包含 `document_id`、`revision_id`、`chunk_id`、`index_version_id`、`retriever_version`、Embedding/Answer Provider 元数据和 trace_id；
- 诊断接口明确区分关键词、向量、融合结果；如果某个通道分数不可得，必须显式返回“不可用”，不能伪造；
- 完善 ChunkConfig、文档版本、索引版本和引用回跳的 UI；
- 将评估 Case、baseline、失败样例和 latency 报告接入 CI；
- 增加“无答案”“Provider/index 不兼容”“证据失效”“旧版本回滚”等可复现 Case。

**验收指标：**

- 评估集至少 30 个 Case，其中至少 6 个无答案、至少 6 个中英文混合或标识符问题；
- `recall@3` 不低于现有路线图基线 80%，且新增检索策略不能让现有 baseline 下降超过 3 个百分点；
- `citation_resolution_rate = 100%`：每条已发布引用都能解析到当前 active Revision/Chunk；
- `no_answer_precision ≥ 95%`，且服务故障、Provider 不兼容和索引未就绪不能被映射为 `no_answer`；
- 对同一固定向量和同一 IndexVersion 重复运行 20 次，结果排序和证据身份 20/20 一致；
- 每个诊断结果都可以通过 trace_id 定位到检索器版本、索引版本、Provider 版本和延迟分解；
- CI 必须在无外部模型凭证、无外部知识源的情况下完成门禁。

**通过后的产品承诺：** 用户可以回答“这句话来自哪个文档版本”“为什么这个 Chunk 排在前面”“为什么这次返回无答案”，而不是只能看到一个回答文本。

### D2 / P2-B：Operator-light Deployment & Stable API

**目标：** 把低运维门槛和稳定集成能力做成对 RAGFlow 完整平台路线的互补优势。

**主要工作：**

- 提供清晰的一条命令启动、迁移、健康检查、就绪检查和最小示例数据流程；
- 保持默认运行路径只依赖 PostgreSQL + pgvector、API、Worker 和一次性迁移服务；不新增 Redis、Elasticsearch、对象存储等必选依赖；
- 生成 OpenAPI 类型，保留手写适配层处理 Envelope、错误、认证和重试语义；
- 完成 Python/HTTP 调用示例，以及 Fake Provider 下完全离线的开发路径；
- 为 schema、迁移、active index、Worker 重启和旧版本回滚补充部署 smoke test。

**验收指标：**

- 从干净 checkout、仅使用项目默认配置和本地 Docker，能够启动数据库、迁移、API、Worker，并通过 `/health`、`/ready` 和一次带引用查询；
- 默认演示流程不需要外部模型密钥、不需要外部知识源凭证、不访问公网；
- 默认 Compose 的长期运行服务不超过 PostgreSQL、API、Worker 三类，迁移服务完成后退出；
- OpenAPI 生成文件与运行时 Schema 无差异；兼容性测试中现有查询 Envelope、错误码和 `202 + job_id` 契约 100% 保持；
- Worker 重启、Provider 失败和索引构建失败的 smoke test 都证明旧 active 索引不被污染；
- 在参考开发机上，从启动到首个 `/ready=200` 的目标时间不超过 5 分钟（不含首次下载基础镜像的网络时间）；
- CI 不连接任何用户数据库、真实模型或真实知识源。

**通过后的产品承诺：** RAGAnchor 可以被当作应用依赖启动和调用，而不要求使用者先运营一套完整的上下文平台。

### D3 / P2-C：Permission-aware Knowledge Change & Sync

**目标：** 不追求连接器数量，而是把知识来源范围、权限失败、增量变化、删除和回滚做成可信的同步契约。

**主要工作：**

- 固化 `SourceScope`、绑定、同步计划、同步差异和 dry-run 结果模型；
- 以一个通用录制适配器和一个公开/合成数据源样例验证添加、更新、明确删除、移出范围、权限失败、分页中断和重复执行；
- 权限查询失败、范围不明确、分页不完整时默认保留旧 active，不把“本次没看到”当成远端删除；
- 明确删除或明确移出范围才生成 inactive 变更；
- 每次同步记录 source scope、输入快照摘要、变更数量、被拒绝原因、Job、Revision、IndexVersion 和 trace_id；
- 支持失败重试、差异预览和上一版本回滚，不把连接器细节暴露到核心领域模型。

**验收指标：**

- 至少覆盖 8 类同步 Case：新增、更新、无变化、明确删除、移出范围、权限失败、分页中断、重复执行；全部进入自动化测试；
- 权限失败和范围不明的 Case 中，越权文档进入 active 索引的数量为 0；
- 分页中断或同步失败时，旧 active IndexVersion 保持不变，已服务文档不被批量误下线；
- 明确删除/移出范围后，相关文档在下一次完整发布后不再参与检索，引用不会指向 inactive Revision；
- 相同输入重复同步两次，新增 Document、Revision、Chunk 和 Embedding 不产生重复记录；
- 100% 的同步变更都能通过 Job/trace_id 回溯到源范围和发布的 IndexVersion；
- 失败重试和回滚不会改变 HTTP 查询契约，也不会把同步错误变成“无答案”。

**通过后的产品承诺：** RAGAnchor 的优势不是“连接了多少来源”，而是用户可以相信知识更新不会因为一次权限故障或不完整同步而悄悄改变可见事实。

## 9. 三个里程碑的顺序和取舍

建议顺序是 **D1 → D2 → D3**：

1. 先把证据和质量契约做成核心，避免后续部署和同步只是把不可解释的结果扩大化；
2. 再把轻量部署和 API 稳定性做成可复制交付，降低试用和集成门槛；
3. 最后扩展知识源同步，把权限和变更安全建立在已经可观测、可评估的索引发布机制上。

如果资源只够做一个里程碑，应选择 D1。它最直接地把 RAGAnchor 与 RAGFlow 的“平台广度”竞争，转化为“证据确定性和质量工程”竞争。

## 10. 最终产品判断

RAGFlow 更像一个完整的 RAG/Agent/Context 应用平台，适合希望通过一个产品完成复杂文档解析、知识库管理、检索调参、Chat 和 Agent 编排的用户。[官方 README](https://github.com/infiniflow/ragflow/blob/main/README.md) 和 [官方 Agent Context Engine 说明](https://github.com/infiniflow/ragflow/blob/main/docs/basics/agent_context_engine.md) 都明确表达了这个方向。

RAGAnchor 不应把自己描述成“更轻量的 RAGFlow”，也不应承诺很快补齐 RAGFlow 的所有能力。更准确的差异化是：

> **RAGFlow 负责把复杂知识和 Agent 能力做成完整平台；RAGAnchor 负责把可验证的知识检索和证据发布做成可嵌入、可测试、可回滚的基础服务。**

因此，下一步不应先增加更多页面或更多连接器，而应先从 D1 建立 Evidence Contract & Quality Gate 的设计文档和 TDD 实施计划，并在实施前同步冻结路线图中的前端状态。

## 参考资料

### RAGFlow 官方一手来源

- [RAGFlow 官方 GitHub 仓库](https://github.com/infiniflow/ragflow)
- [RAGFlow 官方 README](https://github.com/infiniflow/ragflow/blob/main/README.md)
- [RAGFlow Quickstart](https://github.com/infiniflow/ragflow/blob/main/docs/quickstart.mdx)
- [RAGFlow Basics: RAG](https://github.com/infiniflow/ragflow/blob/main/docs/basics/rag.md)
- [RAGFlow Basics: Agent Context Engine](https://github.com/infiniflow/ragflow/blob/main/docs/basics/agent_context_engine.md)
- [RAGFlow 官方术语表](https://github.com/infiniflow/ragflow/blob/main/docs/references/glossary.mdx)
- [RAGFlow 官方入库流水线组件说明](https://github.com/infiniflow/ragflow/blob/main/docs/guides/agent/ingestion_pipeline/understand_core_ingestion_pipeline_components.md)
- [RAGFlow 官方 Retrieval Testing](https://github.com/infiniflow/ragflow/blob/main/docs/guides/dataset/retrieval_testing.md)
- [RAGFlow Dataset Overview](https://ragflow.io/docs/v1.0.0-rc3/dataset_overview)
- [RAGFlow Chat 功能说明](https://ragflow.io/docs/v1.0.0-rc3/chat_feature_overview_and_creation)
- [RAGFlow Agent 工作流说明](https://ragflow.io/docs/v1.0.0-rc3/agent_overview)
- [RAGFlow 数据源同步](https://ragflow.io/docs/v1.0.0-rc3/add_data_source/add_to_knowledge_base_and_sync)
- [RAGFlow 数据源配置](https://ragflow.io/docs/v1.0.0-rc3/add_data_source/data_source_configuration)
- [RAGFlow FAQ](https://ragflow.io/docs/v1.0.0-rc3/faq)
- [RAGFlow v1.0.0-rc3 发布说明](https://ragflow.io/docs/v1.0.0-rc3/release_notes)

### 当前仓库内部依据

- [核心能力建设路线图](../superpowers/plans/2026-11-04-rag-anchor-core-capabilities-roadmap.md)
- [项目 README](../../README.md)
- [项目 ADR：厂商中立开源核心](../adr/0007-vendor-neutral-open-source-core.md)
- [项目解析器](../../src/rag_anchor/documents/parsers.py)
- [项目 Embedding Provider 抽象](../../src/rag_anchor/embeddings/provider.py)
- [项目引用校验](../../src/rag_anchor/generation/citations.py)
- [项目 Docker Compose](../../docker-compose.yml)
