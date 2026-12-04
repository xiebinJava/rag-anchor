# 样式与架构提取记录

提取日期：2026-11-13。依据是用户指定的参考信息聚合应用的当前本地源码，
而非旧 RAG 页面截图或历史迁移规范。公开文档只记录通用标准和相对源码位置。

| 标准 | 参考源码依据 | 采纳结果 |
|---|---|---|
| 技术依赖 | package.json | React 18 / TypeScript / Vite / Router 6 / Axios / Lucide |
| 语义颜色、深色、字体 | src/styles/base.css:1 | 数值提取到中立的 --app-* Token |
| 正文字号 | src/styles/base.css 的 body | 14px、1.5 行高；纠正旧 RAG 的 13px 正文 |
| 字体来源 | base.css 的 font-family；项目资源目录 | Inter 优先的系统回退栈；参考项目没有捆绑 Inter 字体文件，不能声称所有设备必然用 Inter |
| 页面壳 | src/styles/layout.css:1、386 | 全宽 62px 顶栏、236px 侧栏、独立滚动内容区 |
| 内容容器 | src/styles/layout.css:486 | 最大 1460px，内边距 31px 34px 24px |
| 响应式 | src/styles/layout.css:497、507 | 1080px 顶栏压缩；800px 导航抽屉与移动间距 |
| 标题、按钮、反馈 | src/styles/components.css | 标题 24px/720，按钮 36px/13px/650，卡片白底细边框轻阴影 |
| 输入与计数 | src/styles/pages/feedback.css 的 form-field、focus、character-count | 灰边、浅底、主色聚焦边线、右下角计数；参考原有 3px/10% 光晕，RAG 按用户 2026-11-13 的要求移除 |
| 表格、分页、弹窗 | src/styles/pages/shared.css | 头部浅底、按列对齐、右侧分页、标题/正文/操作分层 |
| 路由与页面加载 | src/App.tsx | BrowserRouter、Outlet、lazy/Suspense |
| 请求层 | src/lib/api.ts | Axios 实例、超时、统一错误、Envelope 解包 |
| 全局与局部状态 | src/contexts/、components/ui.tsx | Context 管主题等全局状态，页面 hook 管请求状态 |

## 适配决策

- 源码中的颜色、排版与壳布局保留为提取基线；Token 名称统一中立化。
- 原项目使用 pnpm；RAG 继续使用 npm/package-lock，与现有 GitHub Actions 对齐。
- 工具链使用当前可安装的修订版本并锁定，版本见 package.json/package-lock。
  技术栈复用不等于复制旧依赖锁文件；Vite 的版本调整见 architecture.md。
- 原项目的认证、内容领域、品牌资源、全局搜索和 Agent 不属于可移植基础。
  RAG 保留现有 Bearer Token、sessionStorage 和 /console/ 边界。
- 原项目的巨型 AppShell、全量 apiClient 与页面 CSS 特例拆为小模块；
  不把整份私有业务代码或不断追加的 CSS 覆盖层复制进来。
- 全局基础选择器使用低优先级；表单 focus/error/disabled 由共享组件独占，
  解决旧前端中通用 input 选择器压过焦点边框的问题。
- 本期实现组件列表见 components.md；表格、分页和业务组件先冻结契约，
  待业务页面任务实施。不存在的能力不注册导航或伪造数据。

## 实施顺序与完成条件

1. 提取事实与适配决策：设计系统、组件、架构均可追溯到参考源码。
2. 工程骨架：依赖可安装，严格类型与别名、/console 基路径配置正确。
3. 共享基础：单一 Token、基础控件、AppShell、主题和 API 适配可复用。
4. 启动收口：lint/typecheck/build 通过，浏览器实际渲染，深色与窄屏可用。
5. 后续页面：另按产品路线图制定任务，禁止把启动骨架当作业务功能验收。

## 参考源码快照

以下散列用于确认以后对比的是同一份样式输入；不包含参考项目的品牌或业务内容。

| 参考文件 | SHA-256 |
|---|---|
| package.json | `71a48a4ba5863bf6afee446465486736755ee7f018004737fa55da08aad30e80` |
| src/styles/base.css | `78246b41c8b0a18cb2a3942fec8a561a48ad4bb534a1d35c70ff24bcc8446bc6` |
| src/styles/layout.css | `184dac7ead79404c1d16f73fb0519804210aebf634f122d16629eb9d6be6c4db` |
| src/styles/components.css | `ee5a39358200b5558801a6ac2d80af3b854affd2953dfb60f6440a322a54847f` |
| src/styles/pages/feedback.css | `cc1f180284af7868a179d71f6908fd651cbdd543fd357c1f7c57f1488a76fc71` |
| src/styles/pages/shared.css | `21d219d2659c6980cb2bcaebb97a66993f17bfa85074c180d9191c7e2241d927` |
