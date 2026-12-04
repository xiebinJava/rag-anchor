# 共享组件契约

共享 UI 不依赖业务接口；业务卡片位于所属 feature，通过 props 接收数据与操作。
所有组件使用同一套 --app-* Token；只在所属组件规则中修改外观。

| 组件 | 本期状态 | 核心契约 |
|---|---|---|
| Button | 已实现 | primary/secondary/ghost/danger；默认 type=button；loading 防重复提交 |
| Input | 已实现 | label、hint、error；原生属性透传；focus/invalid/disabled 统一 |
| Textarea | 已实现 | 同 Input。maxLength 或 codePointLimit 可配合 showCount，计数区不遮挡文本 |
| Select | 已实现 | 原生 select、options；与输入框同高、标签关联 |
| SurfaceCard | 已实现 | 语义 section、细边框和统一内边距。highlighted 用于突出已定位内容，同时保留状态文字 |
| PageHeader | 已实现 | eyebrow/title/description/actions，标题左、操作右；compact 用于无外层面板的紧凑页头 |
| StatusBadge | 已实现 | 由调用者显式给出 tone 和 label，不用字符串猜业务状态 |
| SegmentedControl | 已实现 | options/value/onChange；aria-pressed；点击只改变选择 |
| Modal | 已实现 | 原生 dialog；标题/正文/footer；Escape、焦点限制与恢复由原生模态提供 |
| ActionMenu | 已实现 | 更多操作触发器、真实按钮菜单项；支持箭头/Home/End、Enter、Escape、外部点击及焦点恢复；危险操作仍需确认 |
| AppShell | 已实现 | 顶栏/可选侧栏/主内容插槽；主题切换；业务导航由调用者提供 |
| SidebarNav | 已实现 | 分组导航/图标/选中态；目的路由由调用者提供；当前仅知识库菜单 |
| ThemeProvider | 已实现 | 浅/深主题，偏好仅存 localStorage，中立存储键 |
| MetricCard | 已实现 | 复用卡片 Token；接收标签、真实统计值与图标；图标使用 primary-soft 小底块，不做整卡染色 |
| SearchInput | 已实现 | 组合 Input；搜索图标、清除动作、可访问标签；沿用统一输入状态 |
| FeedbackState / InlineNotice | 已实现 | 加载/空/错误文案；错误给重试，刷新失败保留旧数据，不展示伪造列表 |
| DataTable | 已实现 | 语义 table/caption；caption 默认视觉隐藏；列标题和单元格对齐；窄屏保留语义 |
| Pagination | 已实现 | total/offset/limit；上/下页边界禁用；数字等宽；过滤变化重置 offset |
| Toast | 后续 | live region，状态文本；严重错误不瞬间消失 |
| 业务卡片/分片/引用/任务 | 后续 | 从后端契约设计，不在基础组件中发请求 |

## 页面组合规范

PageHeader → PageToolbar（页面布局）→ SurfaceCard/列表 → Pagination。
同一任务区仅一个显著主操作。刷新为次级；删除/大范围重建有明确影响说明。
创建表单使用 Modal；文档详情与分片大段内容使用独立工作区。

## 表单

Input/Select/Textarea 用 field 结构；组件通过 useId 保证标签、帮助、错误关联。
error 时设置 aria-invalid，优先播报错误；受控值由页面管理。
字段校验错误必须传给组件的 error 属性，使用 aria-describedby 关联且以 alert 播报；
不能仅显示一条总错误而让相关输入保持正常状态。前端校验失败时聚焦首个错误字段。
field 内容向顶部排列；同排字段的帮助文字行数不同，也不能把标签与输入之间的间距拉伸。
不要直接给原生 input 添加页面级焦点样式；新增输入能力扩展现有组件。
maxLength 沿用浏览器的 UTF-16 准入与计数。服务端按 Unicode 码点校验时使用 codePointLimit 显示计数，表单在提交时按相同规则校验并保留用户全部输入。两个上限属性互斥。

## 浮层

Modal 用 showModal 打开，onClose 仅通知调用者修改 open；父组件控制显示。
弹窗打开时背景不可操作，Esc 和关闭按钮具有相同行为。提交中可通过
dismissible=false 阻止误关闭。正文内可以滚动，标题和底部操作保持结构清楚。
后续复杂组件需要自定义 Portal 时继续保留上述行为，不手写第二套弱化弹窗。

## 操作菜单

ActionMenu 复用 Button、surface、border、6px 控件圆角和浮层阴影。
图标触发器提供名称及 aria-haspopup/aria-expanded/aria-controls，菜单具有可访问名称。
打开后聚焦首项；ArrowUp 从触发器打开时聚焦末项；方向键/Home/End 移动，
Escape 关闭并回到触发器，Tab 自然离开菜单，点击外部关闭。
选择操作后先恢复触发器焦点，再交由调用者执行；停用等操作继续打开确认弹窗。
菜单在卡片页脚向上展开，不能被卡片裁切，不注册虚构操作。

## 通用可访问性

按钮的图标具有适当名称；loading 使用 aria-busy。
筛选用按钮组而非伪造 Tab；真正的路由导航使用链接。
手机上表单、主操作和关闭目标至少 44px；触屏不依赖 hover。
扩展组件先增加本表契约，再实施与做渲染检查。

## 品牌与登录（RAG 新增）

BrandMark 使用本地品牌图片，表达文档检索和知识关联；不依赖外部图片服务。
参考应用没有本地登录页；当前居中布局属于 RAG 的新增设计。
登录页复用 Input/Button，卡片宽度上限 416px、内边距 32px，控件为 large（44px）。
Input 的 endAdornment 没有单独边框，密码显隐不会产生双重焦点边线。
用户名 trim 后发送；密码保留原始输入。支持 Enter、提交禁用和内联错误提示。
登录调用 auth/login，保存 token/expires_at/username 到 sessionStorage。
未认证路由返回登录页；成功进入工作台；过期及 401 清除会话并返回登录页。

## 知识库主页

参见[主页契约](knowledge-base-workspace.md)。布局参考用户截图，设计元素使用既有规范。
KnowledgeBaseCard 接收后端数据和操作回调；主操作统一使用 Button primary，
不增加页面专属渐变按钮或圆角体系。

## 详情工作区共享组件

- ButtonLink：React Router Link，复用 ui-button 的尺寸/状态样式；用于导航，支持新标签打开。
- RouteTabs：NavLink + aria-current，局部导航单行横向滚动，不模拟 button Tab 状态。
- DataTable：泛型列渲染，真实 table/th/caption；caption 默认视觉隐藏，容器内部横向滚动。
- Pagination：total/offset/limit；上一页与下一页边界禁用，加载时禁用；显示准确范围。
  数据量缩小时页面回到最后一个有效 offset，保留其他筛选条件；非法 offset 按首屏处理，
  非整页 offset 向下对齐。不得显示“2001–3”等反向范围，也不把越界响应作为真实空态。
- Checkbox：原生复选框与标签同排，状态由调用者管理，手机触控区至少44px。 表格行允许使用 hideLabel 视觉隐藏文字，保留可访问名称和完整触控区。
- 文件选择复用 Input type=file，使用统一控件边框与焦点规则，文件选择按钮样式由组件 CSS 统一管理。

详情功能、当前交付及后续顺序见 [详情工作区](knowledge-base-detail.md)。
