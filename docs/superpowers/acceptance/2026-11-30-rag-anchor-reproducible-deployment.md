# RAGAnchor 可复现部署本地验收

日期 2026-11-30

本地验收通过。使用 Docker Compose 5.6.1、PostgreSQL 16 与 pgvector、Fake 模型和仓库合成样本。数据库和浏览器请求使用临时项目的回环端口。报告记录的是当前工作树构建。远端 GitHub Actions 的执行按本次约定留待发布时验证。[设计文档](../specs/2026-11-30-rag-anchor-reproducible-deployment-design.md) · [实施计划](../plans/2026-11-30-rag-anchor-reproducible-deployment-implementation-plan.md)

| 阶段 | 实测结果 |
| --- | --- |
| E01 统一启动 | 空项目执行 `up -d --build` 成功。迁移退出码为 0，API 和 Worker 使用同一镜像。浏览器与 API 通过同一个 Nginx 原点访问。验证了相对跳转、CSP、静态资源 404、SPA 回退、OpenAPI，以及文本和二进制上传边界。 |
| E02 空环境 | 首任管理员初始化成功，重复初始化返回 409。建空索引前 `/ready` 返回 503/40901。浏览器创建知识库、上传样本、等待独立 Worker 发布索引、提问和打开原文。刷新引用后仍定位到原分片，空库显示无答案。 |
| E03 重建 | 单独重建 API 时 Nginx 保持运行。整栈 `down` 与 `up` 后保留同一卷，重新登录后仍能查询原 active 索引和引用。Worker 产生新的心跳并完成新的索引任务。 |
| E04 备份恢复 | `pg_dump` 归档通过目录与 SHA-256 校验。恢复至独立 Compose 项目的空 PostgreSQL 卷，使用原管理员登录，在重建索引之前已能查看原文引用，恢复实例的 Worker 随后发布了新索引。源实例的索引与查询保持可用。 |
| E05 本地 CI | 后端回归 560 项通过，无跳过。前端单测 33 项，既有浏览器契约 33 项与管理链路 7 项，发布浏览器 3 项均通过。Ruff、Pyright、前端 lint、类型、格式和生产构建、OpenAPI 和 TS 类型漂移、四组离线评估、项目策略、Nginx 冒烟及发布证据门禁均通过。 |

## 自审修正

- 启动门禁使用 `/health`，索引可查询再用 `/ready` 验证。开发环境通过显式 Compose 覆盖提供直连端口，数据库启动脚本按服务名等候健康。
- 文本预览的文件超限沿用 422，二进制文件超限沿用 413，multipart 网关限额统一为 11 MiB。引用版本从实际定位页面验证，和上传提交返回的版本核对。
- 恢复前确认目标项目、容器和卷独立、数据库为空，并校验归档。源与恢复项目清理成功，发布报告只保留摘要及索引页。

## 证据

| 项目 | 本地运行 ID |
| --- | --- |
| 完整部署、重建与恢复 | `rag-anchor-acceptance-04c59a0d20eb` |
| 后端回归 | `rag-anchor-acceptance-5128e65b6e39` |
| 既有浏览器验收 | `rag-anchor-acceptance-c7d52a5f9f90` |

报告位于对应运行目录的 `public/`。末次发布验收的启动、首次使用、重建、备份和恢复分别用时 34.2、12.7、19.8、0.4 和 16.6 秒。以上为本轮合成样本的实测值。[启动与恢复手册](../../operations.md#compose-release-stack)
