# RAGAnchor 前端标准入口

状态：2026-11-13 从参考信息聚合应用的当前源码提取，作为重建前端的唯一标准。
本目录取代历史前端迁移规范；旧文档属于历史记录，不再决定新前端的样式。

| 工作 | 必读规范 | 实现入口 |
|---|---|---|
| 颜色、字体、间距、布局、主题 | [设计系统](design-system.md) | src/styles/tokens.css、base.css、layout.css |
| 按钮、输入、弹窗、卡片、状态 | [组件契约](components.md) | src/components/ui/、src/styles/components.css |
| 技术栈、目录、路由、请求、部署 | [工程架构](architecture.md) | package.json、src/app/、src/lib/api/ |
| 知识库详情、文档、上传、配置、索引和任务 | [详情工作区](knowledge-base-detail.md) | src/features/knowledge-bases/ |
| 了解提取依据和适配决策 | [提取记录](extraction.md) | 参考源码位置及差异表 |

## 使用顺序

1. 先确认页面任务和真实 API 能力，再选择已有组件。
2. 用已注册的语义 Token 组合布局；修改规则时同步更新其所属规范。
3. 筛选框与操作按钮按控件底边对齐，表格内容与表头按列对齐。
4. 核对加载、空、错误、禁用、聚焦、深色和窄屏状态。
5. 完成类型检查、lint、构建和实际浏览器检查，记录检查范围。

## 当前交付范围

当前已完成标准提取、工程骨架、主题、共享基础组件、API 类型与请求边界、
本地管理员登录、[知识库主页](knowledge-base-workspace.md)与
[详情工作区](knowledge-base-detail.md)。详情已接入文档列表/版本分片、上传预览入库、
分片配置、索引记录/整库重建、召回测试和任务跟踪。
外部知识源管理及文档退役维护按规划逐步建设。

本次截图仅参考布局；设计元素始终沿用本目录的规范与现有共享组件。
以后新增页面时，样式与组件从这里派生，API 从后端 OpenAPI 派生。
执行证据与边界见 [检查记录](verification.md)。
