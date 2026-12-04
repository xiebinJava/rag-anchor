# 设计系统

本标准从参考信息聚合应用提取。运行时唯一 Token 源为
[src/styles/tokens.css](../src/styles/tokens.css)。改数值时同步修改本规范。

## 颜色与表面

| 语义 | 浅色值 | 用途 |
|---|---|---|
| primary / primary-hover / primary-soft | #0a5dc2 / #0847a0 / #eaf2fc | 主操作、链接、选中导航 |
| background / surface | #f7f8fa / #ffffff | 应用底色、卡片/顶栏/侧栏 |
| surface-muted / surface-strong | #f8fafc / #edf1f6 | 输入背景、表头、次级分组 |
| border / border-strong | #e1e6ed / #cbd4df | 分隔线、控件边框 |
| text / text-muted / text-faint | #18212e / #5d6b7e / #8895a7 | 正文、辅助、元信息 |
| success / success-soft | #087a4e / #ecfdf5 | 成功、可用 |
| warning / warning-soft | #a95a08 / #fff8e8 | 待处理、需注意 |
| danger / danger-soft | #bc3038 / #fff1f2 | 失败、危险操作 |
| info / info-soft | #1f61bc / #edf5ff | 中立提示 |

深色覆写表面：background #0d131d，surface #131c28，muted #101823，
strong #1c2939，border #263649，strong-border #3a4c62，text #edf3fa，
muted-text #a9b7c8，faint-text #76869a，primary-soft #14345f。
状态浅底同步覆写。主色不要铺成大面积装饰背景，状态必须同时有文本含义。

独立文字和图标使用 --app-primary-text / success-text / warning-text / danger-text /
info-text；浅色主题分别引用对应基础色。深色值依次为 #8dbbff / #6ee7b7 /
#fcd34d / #fda4af / #93c5fd，匹配深色表面和状态底色。
基础色继续用于实心按钮背景、边框及控件强调，不得直接用深色文字色替换按钮填充。
新增状态组合须在实际渲染的背景上核对可读性。
统计和知识库图标可使用 primary-soft 小面积底块；卡片标题区使用 surface-muted，
以既有 Token 区分层次，不新增页面专属颜色。

## 字体与数字

字体栈：Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
"Hiragino Sans GB", "Microsoft YaHei", sans-serif。
源码没有捆绑 Inter，按设备回退；本期不依赖公网字体。未来引入字体需本地托管
并明确字重/许可。技术 ID 使用 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace。

| 层级 | 字号 | 字重 | 行高 |
|---|---|---|---|
| 页面标题 | 24px | 720 | 1.25 |
| 二级标题 | 18px | 700 | 1.35 |
| 区块标题 | 16px | 700 | 1.5 |
| 正文 | 14px | 400 | 1.5 |
| 控件/表格内容/导航 | 13px | 正文 400、导航 560、按钮 650 | 1.5 |
| 标签/辅助 | 12px | 普通 400、标签 680 | 1.5 |
| 元信息 | 11px | 400 | 1.5 |
| 品牌副标题 | 10.5px | 400 | 1.12 |

参考源码的细分值保留专用 Token：导航分组 11.5px/750，表头 --app-font-table-heading 为 10.5px/750，
弹窗/表单标签 12.5px/680。不要把所有字体都改成同一个字号或字重。
系统字体若只提供离散字重，浏览器会映射到最近的可用字重。
统计/分页数字使用 tabular-nums；长标题可截断并保留 title，正文允许换行。
日期使用用户可读格式；技术 ID 不占主视觉层级。
页头长名称和连续无空格描述允许 anywhere 换行；详情单列 Grid 使用 minmax(0, 1fr)
并允许子项收缩。表格宽内容只在表格容器内滚动，不得把页面或 main 撑宽。

## 间距与对齐

共享尺度：4 / 8 / 12 / 16 / 20 / 24 / 32 / 40 / 48px。
参考组件专用值注册为语义 Token：按钮内间距 7px，表单标签间距 6px，
卡片内边距 20px，页面头部下间距 24px、下内边距 20px。

- 相邻区块默认 24px，同组控件 8–12px，卡片网格 12–16px。
- PageHeader compact 移除自身的下边线与额外下间距，由页面的 24px 区块间距统一控制。
- 导航组下间距 17px，组标题下间距 7px，导航项上下外边距 2px，左右内边距/图标间距 10px。
- 工具栏使用 Grid/Flex；输入标签位于控件上方，按钮/复选框按控件底边对齐。
- 复选框的 input 与文本同一横排；不要对所有 label 设置 display:grid。
- 卡片标题与操作对齐；统计数值等高，脚注占独立行。
- 表头和数据列共享列结构；时间、状态、操作保持稳定宽度，长文本列允许收缩。
- 分页放表格之后，桌面右对齐，窄屏换行且不横向溢出。

## 页面壳

顶栏跨越整个应用宽度，高 62px；侧栏在其下方，宽 236px。
侧栏背景为 surface、右边线为 border；顶部栏只有底边线。不要出现顶栏内
单独延伸到品牌右侧的竖线。页面主体独立滚动，侧栏导航独立滚动。
内容宽度上限 1460px，桌面内边距 31px 34px 24px，水平居中。
全局页头、侧栏、内容壳各有唯一实现，不把状态判断塞进壳组件。

断点：1080px 顶栏紧凑化；800px 侧栏转抽屉，内容内边距 23px 18px 44px；
560px 控件组和弹窗操作可堆叠；移动交互目标至少 44px。桌面按钮/输入
视觉高度 36px、导航 38px、图标按钮 36px，保持参考项目的信息密度。
抽屉在手机上最大宽度受视口约束；关闭后恢复触发按钮焦点。

## 边框、圆角、阴影、图标、动效

1px 边框。圆角：小徽章 4px，输入 5px，按钮/导航 6px，卡片 8px，弹窗 8px。
轻阴影：0 1px 2px rgb(16 34 63 / 4%), 0 2px 8px rgb(16 34 63 / 4%)。
浮层阴影：0 10px 30px rgb(16 34 63 / 10%)。
深色用 tokens.css 的独立阴影值。图标统一 Lucide，常规 16/17/18px，
状态图标 22–27px；装饰图标 aria-hidden，纯图标按钮有可访问名称。
动画 160ms（控件）/180ms（抽屉）；遵循 prefers-reduced-motion。
弹窗默认宽 520px，宽版 880px，标题 15px，头部内边距 15px 17px，正文 17px。
层级为本项目收敛后的通用基线：顶栏30、侧栏20、遮罩40、抽屉50、弹窗100、提示120。

## 交互状态

输入常态灰边、浅底；hover 加深灰边；focus 仅保留 1px 主色边框，box-shadow:none、outline:none，不显示光晕。error 使用危险色边框，同样不显示光晕；错误文本通过 aria-describedby 关联。禁用控件不可编辑、降低对比度。

此项按用户 2026-11-13 的明确要求覆盖参考项目中的光晕效果，后续不得重新引入。

输入状态优先级为：错误态 → 聚焦态 → 悬停态 → 常态。悬停规则仅作用于未聚焦、未禁用且非错误的控件；鼠标停留在已聚焦控件上时，边框仍保持主色。悬停状态选择器使用 :where() 控制优先级，避免覆盖焦点和错误边框。

非表单按钮/链接使用 3px/28% 聚焦圈、offset 2px，保留键盘导航可见性。
文本框字数计数与 maxLength 一致，右下角显示并预留底部内边距。

外部链接只接受 http/https 后才可跳转；本地文件/内部 source URI 展示文本。
动态内容通过 React 文本节点渲染，状态不能只靠颜色区分。

弹窗 footer 的分隔线与操作内边距，以及原生 dialog 的焦点管理，是本项目为统一交互补齐的适配；
弹窗尺寸、标题和正文参数按参考项目值提取。

## RAG 新增登录布局（不是参考页面的提取项）

参考应用通过 SSO 跳转，没有本地登录页面。以下是本次为 RAG 新设计的布局参数，不能用来证明与参考页面一比一一致。

登录卡片最大宽度 416px、内边距 32px、品牌图标 52px；复用既有 surface、
border、8px 圆角和轻阴影。卡片居中于顶栏下方内容区，窄屏保持 18px 安全边距。
认证表单用 large 尺寸（44px），其余控件保持原规范尺寸；聚焦不叠加第二层描边。
