# RAGAnchor 四项功能实施验收

2026-12-03 · [设计](../specs/2026-12-03-rag-anchor-next-four-features-design.md) · [实施计划](2026-12-03-rag-anchor-next-four-features-implementation-plan.md)

## 实现与自查

| 功能 | 本地实现与已验证边界 | 控制台入口 |
| --- | --- | --- |
| 问答反馈与评测回流 | 反馈凭据绑定原答卷和来源。重复提交去重，草稿按修订号保存，发布追加正式版本。文档撤权后限制旧反馈、草稿和派生评测题。新版评测和评分 Worker 具有独立配置指纹。 | 知识问答的回答下方，质量评测的「待复核」 |
| 自动拆分 | 单库、批准报告和当前索引共同限制开启。沿用原问题与 Top 5 合并，在模型调用前后检查试用代际与证据。规划超时时走原问题，关闭开关后迟到的候选不返回。 | 知识库详情的「召回测试」 |
| 问答历史与同库追问 | 显式开始会话，固定知识库。重复提交回读同一回合，并发请求冲突可见。历史引用复核当前权限，缺少指代进入澄清，回合重新检索。 | 「知识问答」中的「问答历史」 |
| 飞书知识源同步 | 合成 Wiki 验证分页、精确增量发布、正文未变跳过、目录中断与明确撤权。手动和定时共享运行队列，已批准范围、Worker 资格及发布租约共同约束执行。 | 知识库详情的「飞书同步」 |

浏览器复核定位了草稿发布请求方法和保存状态的两个问题，已修正并复验。来源复核增加了历史派生证据、同步来源实时查读以及候选版本的发布前比较。飞书目录请求与字段以官方 SDK 为依据。[列举节点请求](https://raw.githubusercontent.com/larksuite/oapi-sdk-python/v2_main/lark_oapi/api/wiki/v2/model/list_space_node_request.py) · [节点定义](https://raw.githubusercontent.com/larksuite/oapi-sdk-python/v2_main/lark_oapi/api/wiki/v2/model/node.py)

## 验收记录

- 后端全量回归 790 项通过，含 RAGAS、文档替换和 PDF OCR。四项功能相关用例单独复跑 45 项通过，随后新增的多轮传递撤权用例单独通过。首次回归使用缓存环境里的旧解析子进程，复测使用当前项目解释器并加载缓存的 RAGAS 依赖。

- 隔离 PostgreSQL 从空库迁移到 `20261203_0032`。从 `20261202_0027` 带合成记录升级、回滚、再升级均通过。
- 浏览器契约 78 项全部通过。[浏览器契约报告](../../../.artifacts/management-acceptance/rag-anchor-acceptance-4a1d7b3a74ab/public/summary.json)
- 隔离 Compose 真实前后端基础路径 14 项通过。[联动报告](../../../.artifacts/management-acceptance/rag-anchor-acceptance-b33c93b4083e/public/summary.json)
- 独立浏览器使用隔离后端验证反馈提交、复核发布、会话刷新、澄清与删除。回归覆盖撤回首次来源后隐藏后续派生答卷。
- 前端 TypeScript、ESLint、38 个单元测试与生产构建通过。
- 真实模型的两库留出评测、真实飞书租户联调待验收，生产试用开关默认关闭。

## 启用与回滚

先迁移数据库，再统一升级 API、普通 Worker 和评测 Worker。升级前排空旧版本的评测与评分任务。控制台读取已有授权记录可独立于新写入开关。

- 反馈通过 `RAG_ANCHOR_QUERY_FEEDBACK_ENABLED` 开启。签名配置为 `RAG_ANCHOR_QUERY_FEEDBACK_SIGNING_KEYS` 与 `RAG_ANCHOR_QUERY_FEEDBACK_ACTIVE_KEY_ID`。各 API 实例使用相同的活动密钥 ID 和轮换密钥集合。
- 会话新写入通过 `RAG_ANCHOR_ASK_CONVERSATIONS_ENABLED` 开启。关闭后可继续查阅或删除授权历史。
- 自动拆分需配置单个试用库与正式通过报告。把评测审批 JSON 读权限授予 API 容器运行账号，在 `RAG_ANCHOR_QUERY_AUTO_SPLIT_REPORT` 指明容器内只读报告路径，`RAG_ANCHOR_QUERY_AUTO_SPLIT_APPROVAL` 写入匹配的审批对象。报告结构见 `GateReport`，仅在同库、当前索引、候选摘要、两库留出结果和耗时达标时开启。直接在控制台关停会推进代际。
- 飞书在只读测试应用和已批准 Wiki 范围内验证列举、修订、读者组、撤权及错误恢复后，可开启 `RAG_ANCHOR_CLOUD_SYNC_ENABLED`。启用前升级或下线旧普通 Worker。暂停计划停止定时入队，需要停止在途任务时使用取消。
- 已发布的反馈派生评测集和已纳管飞书文档需要继续使用支持其权限复核的镜像。回滚到更旧的版本应先按设计暂停受影响读写。

## 真实自动拆分验收入口

`scripts/prepare_automatic_subquery_plans.py` 接收冻结题目并输出结构化规划，供回归检查。`scripts/run_automatic_split_acceptance.py` 在已准备的独立回环测试库中通过真实管理员问答接口交错运行基线和候选。脚本要求两库各 16 题、各库固定索引和语料摘要。输出为隔离评测的私有答卷记录，逐问核对引用、拒答和错拆以后才能形成生产报告。验收注入仅存在于脚本中，生产镜像不包含此脚本。
