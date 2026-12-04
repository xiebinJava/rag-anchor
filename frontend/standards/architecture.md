# 工程架构与技术栈

本次是冻结产品路线图 P2 前端工作的重建：在可运行基础上逐步恢复显式授权的页面，
后端业务和管理 API 继续作为事实源。历史迁移文档的工程保留条件已被本次
用户批准的重建任务替代；产品、权限和 API 边界延续既有路线图。

## 技术栈

| 能力 | 参考应用 | RAG 采纳 |
|---|---|---|
| UI | React 18.3.1 / ReactDOM | React 18.3.1 |
| 类型 | TypeScript 5.6.2 strict | TypeScript 5.6.3 strict |
| 构建 | Vite 5.4.8 + React 插件 | Vite 8 + 对应 React 插件；保留 Vite 技术，更新开发构建工具链 |
| 路由 | React Router 6.26.2 | React Router 7.18.5（修复旧版审计问题）；basename=/console |
| HTTP | Axios 1.7.7 | Axios 1 当前修订版；统一实例/Envelope/错误边界 |
| 图标 | Lucide 0.446.0 | Lucide 0.446.0，与参考图标视觉一致 |
| 样式 | 原生 CSS / CSS Variables | 同技术，Token 中立化，单一入口和组件所有权 |
| 状态 | hooks + Context | 同技术；按领域拆模块，当前无 TanStack/Zustand 全局缓存 |
| 包管理 | pnpm | npm；复用现有 RAG CI 的命令与 lockfile |
| 质量工具 | tsc + build | ESLint、OpenAPI TS；Vitest 公共函数/HTTP 边界测试、Playwright 契约与隔离真实链路测试 |
| 富文本/图表 | MDXEditor/ECharts/Markdown | 记录为按需依赖，本期不安装这些业务扩展 |

依赖精确版本以 package.json + package-lock.json 为准。Node 使用 22.12+ 或 24 LTS，
与 Vite 要求对齐；本地开发和 CI 使用同一 package-lock。

## 模块分层

```text
src/
  app/                  # App、路由、Provider 组装、最小启动入口
  layouts/              # AppShell，只负责结构
  components/ui/        # 无业务依赖的视觉与交互组件
  contexts/             # 全局主题等应用上下文
  features/             # 后续领域页面/API/映射/hooks
  lib/api/              # Axios、Envelope、错误、生成类型
  lib/auth/             # 管理员会话读写
  styles/               # tokens → base → components → layout
  vite-env.d.ts
standards/              # 唯一设计与架构规范
```

数据方向：页面/feature hook → lib/api/client → /api/v1 → FastAPI。
UI 基础组件只通过 props 接收数据。页面数据请求必须取消过期请求，避免旧响应覆盖
新筛选；请求 hook 与错误/空状态组件在具体页面任务中一同实现。

## 路由与入口

当前 /console/login 提供本地管理员登录；/console/ 按会话状态跳转至登录页或
/console/knowledge-bases。知识库主页使用 lazy/Suspense，包含列表、搜索、
状态筛选、创建、详情链接及停用确认。
知识问答入口为 /console/ask。页面通过管理员查询接口提交所选知识库 ID，服务端应用知识库试用配置。
回答引用通过管理员接口核对文档版本与分片，跳转到现有原文定位路由。
同一登录会话内从原文返回时恢复最后一次问答，切换知识库时清除旧回答。

详情路由为 /console/knowledge-bases/:id，默认进入 documents；其下包含 documents/:documentId、
upload、chunking、indexes、retrieval、jobs，各功能 lazy 加载。全局侧栏仅注册知识库，内部功能使用路由导航。
详情实现及后续开发顺序见 [详情工作区](knowledge-base-detail.md)。

## API 与认证

所有调用同源。开发由 Vite 代理 /api、/health、/ready 到后端 8000；
前端配置不承载密钥。公开请求不附带管理员 Token。
管理调用显式 auth=true，从 sessionStorage 读取 Bearer，并检查 expires_at。
401 清除失效会话并派发事件，由 AuthProvider 与路由守卫返回登录页；基础请求层不负责导航。
每次请求在内存保留其发送的 Token，避免迟到的旧会话 401 清掉新会话。
API 无自动写请求重试。超时/取消/网络故障与 HTTP/业务错误保持可区分。

统一 Envelope 为 code/msg/trace_id/data；成功码 10000。
JSON 响应先校验 Envelope，再解包。错误保存 trace_id 供排查，默认不记录原始内容。
文字版 PDF 的下载使用同源认证和有界流式读取。成功收到附件后用临时 Blob 地址触发下载并回收。
ApiError 保留服务端 data.errors 中经结构校验的 loc/msg/type，不携带原始输入值；
feature 层负责将 UTF-8、文件大小、字段规则等原因映射为界面提示。基础请求层不包含领域文案。
OpenAPI 由 scripts/export_openapi.py 导出到 openapi.json，再 api:types 生成 TS，
不手改 generated.ts。业务函数约束 request/response 的领域类型。

## CSS 架构

唯一入口 src/styles/index.css。顺序为 tokens/base/components/layout。
组件不自行重复导入全局 CSS。特性页面未来使用局部 CSS，不能覆盖组件内部样式。
基础 reset 选择器使用 :where，focus/error/disabled 规则写在组件所属文件。
禁止恢复历史的 console-system.css 尾部追加覆盖模式。

## 本地与生产

Vite base 固定 /console/，build.assetsDir=static，assetsInlineLimit=0。
默认 127.0.0.1:5173，端口被占用时通过 VITE_DEV_PORT 显式指定，strictPort=true。
生产由 Compose 的 console 服务用 frontend/Dockerfile 构建。Nginx 提供同源 API、
健康检查与 OpenAPI JSON，开发调试用 docker-compose.dev.yml。静态资源先匹配，
缺失资源真 404，其他 /console/* 进入 SPA fallback。外部字体与 CDN 非必需。
生产 CSP 保留 script-src 'self'，其余策略与现有部署 smoke 约定一致。
开发 Vite 需要 HMR，不能直接套用生产脚本 CSP。

## 基础工程验收

- npm ci、lint、typecheck、build 可执行；OpenAPI 可重新生成；
- /console/ 实际渲染，无框架错误或资源 404；后端离线仍可打开基础入口；
- /health 经代理可访问，build 的资源 URL 在 /console/static/；
- 浅/深色、窄屏、键盘焦点、基础表单状态符合规范；
- 本期仅恢复基础工程的验证，历史业务验收在相关页面重建后恢复。

2026-11-14 管理闭环工作包恢复当前前端的 Vitest/Playwright 门禁。浏览器入口统一委托
scripts/run_management_acceptance.py，禁止复用开发 API/数据库；真实模式使用独立 Worker。
JSON/JUnit 报告必须包含固定必跑用例且全部 passed。私有日志和凭据不得上传，
只共享通过脱敏的 public 子目录。本地结果与 GitHub 远端结果分别记录。

Router 版本适配：参考应用的 6.x 依赖在本次 npm audit 中被标记存在已知问题，
因此使用修复后的 7.18.5；继续复用 BrowserRouter/Outlet/组件路由方式，React 保持 18。

## 登录页面接入（2026-11-13）

本期新增 /console/login，原基础入口现在需要有效管理员会话。
登录页与应用壳复用 BrandMark，图标和 favicon 均从本地 static/brand 加载。
AuthProvider 统一负责登录、退出、过期计时和 401 会话事件，UI 不直接操作认证存储。
登录成功后进入 /console/knowledge-bases；知识库管理请求显式携带管理员 Bearer Token。
主页契约见 [知识库主页](knowledge-base-workspace.md)。

## 详情数据读取与写入

useResource 以资源身份和筛选参数绑定响应；刷新版本单独触发请求，避免刷新时清空已读数据。
旧请求使用 AbortController 取消；迟到响应不会覆盖新路由的数据。
usePolling 在读取完成且任务仍为 pending 或 running 时启用。慢请求不重叠，隐藏页面暂停。
评测详情遇到网络故障、请求超时、限流或服务端错误时保留最后确认的进度并继续轮询。
鉴权、权限或资源失效错误清除已加载的详情并停止轮询。

上传预览和配置更新均显式写入；写操作无自动重试。预览提交只使用服务端返回的 hash，
成功生成 ready 文档版本后，可在文档行启动单篇解析，也可从索引记录触发整库重建。任务提交后跳转 jobs?job=...，
终态刷新知识库摘要。请求结果不明时提示先核对文档或任务列表。
配置 PUT 的未知结果暂时锁定保存，只有显式重新读取服务端配置成功后才解除；
索引 POST 的未知结果保持提示和确认锁定，关闭并重新打开确认弹窗不得解除。
这些锁定用于当前页面中的重复提交防护，不替代后端幂等性或跨页面的任务核查。
