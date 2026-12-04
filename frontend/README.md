# RAGAnchor 前端基础工程

先阅读 [标准入口](standards/README.md)，再创建组件或页面。
当前提供本地管理员登录、知识库主页与详情工作区。
详情包含文档搜索/版本分片、上传预览入库、分片配置、索引记录和任务跟踪。
后续功能与顺序见 [详情工作区规划](standards/knowledge-base-detail.md)。

```sh
npm ci
npm run dev
npm run typecheck
npm run lint
npm run build
npm run preview
```

默认地址 http://127.0.0.1:5173/console/。端口冲突时创建本地 .env.local：

```dotenv
VITE_DEV_PORT=5175
API_PROXY_TARGET=http://127.0.0.1:8000
```

开发代理覆盖 /api、/health、/ready。管理登录 Token 仅能放在 sessionStorage。
前端可独立启动；登录和知识库数据需要后端运行，连接失败由页面明确反馈。
Node 版本要求见 package.json 和 .nvmrc。
当前工作区通过本地 .env.local 使用 5175 端口；默认端口定义仍是 5173。

更新 API 类型：在仓库根运行 `uv run python scripts/export_openapi.py`，
再在本目录运行 `npm run api:types`。使用生产构建时由同源网关代理 API。
详细部署、依赖决策及目录分层见 [工程架构](standards/architecture.md)。

## 登录入口

访问 /console/login，使用现有后端管理员账号；登录请求通过开发代理访问 auth/login。
本期新增了真实登录、退出和会话过期处理。账号初始化仍由后端现有流程完成。

## 自动化验收

```sh
npm run test -- --run
npm run format:check
npx playwright install --with-deps chromium
npm run e2e:contract
npm run e2e:live
npm run e2e
```

三个 e2e 命令均委托仓库根目录的隔离运行器。contract 只启动真实 Nginx 静态站，
通过 HTTP 边界构造异常响应；live 创建自己的 PostgreSQL/API/独立 Worker/Nginx，
通过真实页面和 API 验证上传、索引和引用。不会复用开发库、管理员和 5175/8000 端口。
测试凭据由运行器生成；不要为这些命令填写固定账号或现有 API 地址。

运行器要求 Docker Compose v2 或更新版本、Python 3.12/uv、Node 与已安装的 Chromium。
报告只有 `.artifacts/management-acceptance/<run_id>/public/` 可共享，
本地文档和详细使用方式见[部署、开发与运维手册](../docs/operations.md#frontend-quality-and-isolated-management-acceptance)。
发生中断时，按非秘密 manifest 中的 run_id 执行归属校验后的 cleanup。
不能直接以裸 `npx playwright test` 指向开发环境，也不再使用历史 E2E 管理员重置脚本。
