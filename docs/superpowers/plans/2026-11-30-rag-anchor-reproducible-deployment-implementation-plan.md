# RAGAnchor 可复现部署验收实施计划

日期 2026-11-30

按启动、同源入口、首次使用、重建、恢复、CI 的顺序实现。每一步先让新增的公开行为断言或操作检查在对应缺口上失败，再作最小修改并复跑。保存实际通过记录，区分基础设施失败与行为回归。[部署验收设计](../specs/2026-11-30-rag-anchor-reproducible-deployment-design.md)

## 开工准备

- 使用当前 RAGAnchor 工作树。检查相关现有差异，接续现有代码与文档。新验收从独立 Compose 项目开始，登记当前开发实例的项目名和卷作为隔离检查依据。
- 记录 Git SHA、Docker Engine 与 Compose 版本。运行验收需要 Docker、Python 3.12/uv、Node 22.12+ 或 24+ 及 Playwright Chromium。仅启动发布栈时，由 Dockerfile 安装应用与前端构建依赖。
- 工作树内的验收入口继续用 `scripts/run_management_acceptance.py`。增加 `--suite deployment`，命令使用现有的 run ID 格式。以原 `all` 套件作为管理闭环的兼容验证。

```bash
uv run python scripts/run_management_acceptance.py run --suite deployment
# Recover an interrupted acceptance run using its recorded run ID.
uv run python scripts/run_management_acceptance.py cleanup --run-id "$release_acceptance_id"
```

## T1 启动拓扑与开发入口（E01）

文件涉及 `docker-compose.yml`、新 `docker-compose.dev.yml`、`.env.example`、`.dockerignore`、`scripts/dev_bootstrap.sh`、新 `tests/acceptance/test_deployment_runner.py` 和 README。

- [ ] 写一项配置检查，读取 Compose 渲染后的拓扑，验证发布项目只有 console 发布回环端口，PostgreSQL 的卷归属于项目，迁移、API、Worker 共享一个镜像，迁移成功才启动应用。开发覆盖后的 API 与 PostgreSQL 端口应为回环绑定。
- [ ] 增加 console 服务，迁移服务提供后端镜像构建定义，API 和 Worker 以 `pull_policy: never` 消费同一项目镜像标签。定义 `RAG_ANCHOR_APP_IMAGE`、`RAG_ANCHOR_CONSOLE_IMAGE`、`RAG_ANCHOR_CONSOLE_PORT`、`RAG_ANCHOR_COMPOSE_DB_PASSWORD`。应用容器统一走 `postgres:5432`，保留现有卷键及开发默认数据库和角色。
- [ ] 移除固定容器名。开发脚本以主配置加开发覆盖调用 `up -d --wait --wait-timeout 120 postgres`，由 Compose 服务健康检查确认 PostgreSQL。更新 Vite、直连数据库和后端测试的 README 命令。
- [ ] 将 `.env*` 排除在后端 Docker 构建上下文外，验证 `.env.deploy` 被 Git 忽略。用合成私有配置渲染两套 Compose。空项目用 `up -d --build` 干净构建，检查迁移退出码为 0，并比较迁移、API 和 Worker 实际使用的镜像 ID。

```bash
docker compose --env-file .env.example -f docker-compose.yml config --quiet
docker compose --env-file .env.example -f docker-compose.yml -f docker-compose.dev.yml config --quiet
bash -n scripts/dev_bootstrap.sh
```

## T2 同源入口与空环境问答（E01、E02）

文件涉及 `frontend/nginx.conf`、`deploy/nginx-api-gateway.conf`、`scripts/ci_nginx_console_smoke.py`、新 `docker-compose.deployment-acceptance.yml`、`scripts/run_management_acceptance.py`、`frontend/playwright.config.ts`、`tests/api/test_preview_body_limit_middleware.py` 和新 `frontend/e2e/release.deployment.spec.ts`。

- [ ] 给现有 Nginx 冒烟加真实网关断言。覆盖带端口的根路径跳转、`/health`、OpenAPI JSON、CSP、构建资源、缺失资源与 SPA 回退。用已有二进制样本和以空白填充至 10 MiB 的有效文本测成功。总长低于 11 MiB 时，对超过文件上限的文本预览断言 422，对二进制导入断言 413。对 multipart 总长超过 11 MiB 断言网关原生 413 经映射后返回 JSON。三类拒绝都断言 `40001` 和 `trace_id`。
- [ ] 同源 Nginx 使用相对跳转和 Docker DNS，统一文本与二进制请求体上限为 `11m`，沿用现有 JSON Envelope，配置、独立网关示例及其现有 `12m` 断言一起改为 `11m`。生产配置的代理读写超时与独立示例对齐。用网关验收断言和单容器静态检查各执行一遍。
- [ ] 复用管理验收的项目 ID、daemon / 容器 / 网络 / 卷校验、动态端口确认、命令超时、清理及报告输出。发布验收加载主 Compose，再加只含归属标签与 Worker 标识的覆盖文件。私有 env 固定 Fake 配置并启用二进制导入，将 console 端口设为 `0`，应用镜像与前端镜像使用验收项目独有标签。启动走真实的 `up -d --build` 和依赖顺序，业务请求只有已核验的 Nginx 地址。
- [ ] 通过现有初始化逻辑确认 `/health`、首次管理员、Worker 心跳、空索引与 `/ready`。额外验证建空索引前的 503/40901、第二次 bootstrap 的 409 和初始化后浏览器正常登录。
- [ ] 写部署浏览器用例，用 `frontend/e2e/helpers/liveApi.ts` 的现有登录、上传和重建流程，复用 `management-note-a.md`。新增断言覆盖正式问答界面点击引用、刷新引用链接和切换空库。以样本中的 `ORBITAL_ACCEPTANCE` 为独立原文断言。
- [ ] 在 Playwright 新增 deployment project，并把 `*.deployment.spec.ts` 从原 contract 匹配中排除。用例凭已登记 origin、阶段和私有清单启动。由运行器逐次筛选 `initial`、`restart`、`restore` 对应的用例标题，并比较实际用例结果。首次阶段保存知识库、文档、active 索引、版本、分片和引用查询参数，供后续阶段比较。凭据和该清单留在私有目录。

**本步通过条件**　同一发布栈能运行已构建页面、同源 API 和独立 Worker。实际浏览器完成首次交互，断言区分已发布的空库与从未索引的库。

## T3 重建与持久化（E03）

文件涉及部署验收分支、发布浏览器用例及 `tests/acceptance/test_deployment_runner.py`。

- [ ] 先给重建阶段写断言，要求命名卷及创建时间和已保存的业务身份一致，并观察本次启动后更新的 Worker 心跳。以新会话、真实查询和引用页面重载为通过条件。
- [ ] 在已拥有的源项目执行 `up -d --no-deps --no-build --force-recreate api`，核对 API 容器 ID 变化而 Nginx 容器 ID 保持，限时等待同源 `/health` 恢复。执行 `down`，确认原命名卷仍在，再用 `up -d --no-build` 重建整栈。等迁移、同源健康和新鲜心跳，每阶段提供明确超时错误。
- [ ] 重新读取动态端口并核验归属，更新私有浏览器清单。使用新会话重新登录，再次读取原知识库、active 索引与引用，验证结果与首次快照一致。随后提交并等待一次新任务，记录实际 Worker 响应。备份前重新保存当时的 active 索引与引用快照。
- [ ] 用本轮新建项目跑到重建阶段，退出后检查实测服务和卷身份。追加针对错误项目、意外换卷或健康超时的测试，确保失败时报告对应阶段且保留非零退出码。

## T4 逻辑备份与恢复（E04）

文件涉及部署验收分支、`tests/acceptance/test_deployment_runner.py`、发布浏览器用例与 README 恢复章节。

- [ ] 增加针对恢复目标的测试，覆盖来源与目标同项目、目标归属不一致、存在应用表、`pg_dump` 失败与 `pg_restore` 失败。恢复目标核验失败时拒绝写入，归档失败时不标记备份完成，恢复失败后目标应用不能启动。
- [ ] 用源项目的容器内 PostgreSQL 工具将完整应用数据库写入权限为 0600 的私有归档。用带状态过滤的任务列表 `total` 确认队列排空，校验归档目录并计算 SHA-256。
- [ ] 验收管理器登记不同的恢复项目 ID、标签和独立私有 env，目标沿用源应用与前端已构建镜像。先只启动数据库，确认目标卷为本轮新建，源与目标的容器和卷均不同，`public` 中没有应用表，并复核归档 SHA-256。用单事务恢复，再启动迁移和应用，检查迁移成功与同源可访问。
- [ ] 用备份中的原管理员通过目标 UI 登录。在任何索引写操作之前验证最新 active 索引、原文引用与空库语义。随后在目标重建索引并确认新的 active ID，再回源验证备份时的索引身份及查询结果。源与目标命令始终绑定不同项目与明确 env 文件。
- [ ] 先清理目标再清理源，确保目标的清理不会删除复用的源镜像。在启动恢复资源前将父子项目关系持久化到清单，中断后沿同一 run ID 清理。清理成功后删除私有文件，清理失败时私有凭据只在本机保留，供重试。报告中只保留围绕备份生成、完整恢复、业务验证与清理的结果。

## T5 CI、README 与发布收口（E05）

文件涉及 `.github/workflows/ci.yml`、`scripts/check_management_reports.py`、`tests/acceptance/test_management_reports.py`、README。实施完成后在 `docs/superpowers/acceptance/` 落一份实际验收记录。

- [ ] 报告校验覆盖缺失阶段、浏览器跳过或重试、清理失败和私有归档误入报告目录。首次、重建、恢复三个浏览器阶段以显式用例标识运行，各阶段提交结果完整才判通过。
- [ ] 工作流新增 `deployment-acceptance`，依赖 `frontend`，与现有管理闭环并列。按现有环境安装 Python、uv、Node、项目依赖和 Chromium，分配独立运行 ID。CI 直接运行已经本地验证的部署验收命令。构建、登录、迁移、Worker 和恢复均设置阶段超时。CI 作业上限留出失败报告及清理余量。
- [ ] 用 `if: always()` 兜底清理由该运行登记且仍存在的资源，上传已脱敏的 `.artifacts/management-acceptance/<run_id>/public/`。报告校验及清理失败要让 CI 非零。产物只包含提交、镜像和阶段信息及必要的脱敏诊断。
- [ ] 保留现有后端质量和评估、OpenAPI 生成与前端类型一致性、管理验收和 Nginx 冒烟。现有 `test_failed_build_keeps_previous_active_index` 继续覆盖失败发布的回退语义。
- [ ] README 从干净检出写起，包含一条 Compose 启动命令、初始化、已索引与空库测试、开发覆盖入口、不删除卷的重建、备份到私有位置、独立恢复及失败处理。另加 Fake 与真实模型的配置方式和故障定位。
- [ ] 本地逐条执行 README，再在当前发布提交的远端工作流核对所有门禁。记录版本、镜像、E01–E05 结果以及恢复耗时。需要外部权限的步骤按当时的授权执行，远端状态未验证时如实登记。

### 收口执行矩阵

| 检查 | 执行方式 |
| --- | --- |
| 配置与文档 | `docker compose … config --quiet` 两种配置、`bash -n scripts/dev_bootstrap.sh`、`git diff --check`、`uv run python scripts/check_project_policy.py` |
| 新增回归 | `uv run pytest tests/acceptance -q`，以及 Ruff 格式与 lint、Pyright、前端 typecheck/lint/format/build |
| 管理验收 | `uv run python scripts/run_management_acceptance.py run --suite all` |
| 发布验收 | `uv run python scripts/run_management_acceptance.py run --suite deployment` |
| 远端门禁 | 核对对应提交的 quality、frontend、frontend-e2e、frontend-nginx-smoke、deployment-acceptance 作业及发布报告 |

## 文档自审记录

| 复核范围 | 已写入方案的修正 |
| --- | --- |
| 启动与兼容性 | 区分 `/health` 和 `/ready`，检查开发覆盖和脚本，避免旧容器名与端口迁移影响现有开发入口 |
| 网关与浏览器 | 核对 10 MiB 文件上限和 1 MiB multipart 余量，保留文本 422 与二进制 413 契约，并更新硬编码 12m 的既有测试计划 |
| 数据与 CI | 用独立项目与空卷验收恢复，先核对原索引再提交新任务，为中断补上可重试清理，并按发布提交核对远端 CI |
