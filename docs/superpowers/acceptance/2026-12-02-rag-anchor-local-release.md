# RAGAnchor 当前版本本地发布验收

日期 2026-12-02。验收对象为当前工作树构建的 ARM64 本地候选版，数据库迁移目标为 `20261202_0027`。

## 构建复核

上轮构建停在 `uv sync`。用锁文件中同一份 6,852,910 字节的 wheel 复测，宿主机和容器均返回 HTTP 200，16 秒内各收到了约 181 KB 和 48 KB。原 Dockerfile 在复制源码后安装依赖，源码改动会重复触发下载。

将 uv 锁定依赖安装放在源码复制之前，并保留 BuildKit 下载缓存。OCR 工具也从不含项目源码的系统层构建，随后复制当前应用。Docker Hub 鉴权超时时，通过公开缓存获取镜像摘要完全一致的 Python 基础镜像。OCR 依赖经本次临时的 HTTPS 转发下载，APT 的签名和包校验正常执行。镜像配方及部署配置沿用原有依赖来源。

默认浏览器验收曾在报告校验阶段超时。报告校验现使用启动验收时的 Python 解释器，避免二次同步宿主机依赖。验收生命周期、部署运行器、报告检查和项目策略测试共 71 项通过。

用一份只改动 Python 源码注释的临时副本重建，锁定的 uv 安装层和 OCR 的 APT 层均命中缓存，应用包重新安装。OCR 预热构建读取 9.3 MB 的包索引用时约 5 秒，下载 64.2 MB 的包用时约 38 秒。镜像以 UID 10001 启动，OCR 套接字目录可写，中英文识别语言包齐全。

## 正式 Compose 部署

联合发布验收通过，临时源项目及恢复项目已清理。默认官方浏览器验收通过 73 项契约和 14 项真实 API 与 Worker 用例。[正式部署报告](../../../.artifacts/management-acceptance/rag-anchor-acceptance-deca26020028/public/index.html) · [默认验收报告](../../../.artifacts/management-acceptance/rag-anchor-acceptance-acce26020028/public/index.html)

| 阶段 | 耗时 | 实测结果 |
| --- | ---: | --- |
| 从空卷启动 | 14.22 秒 | Nginx、API、迁移、普通 Worker、评测 Worker 和 OCR 服务启动 |
| 首次使用 | 12.07 秒 | 初始化管理员、上传并发布、问答与原文引用、空库无答案 |
| 评测 | 12.23 秒 | 同一评测集运行、分片配置对比及查询 |
| 真实 PDF OCR | 94.46 秒 | 扫描件及混合 PDF 生成可搜索附件。Worker 被终止后重领同一任务并识别全部 12 页 |
| 重启 | 28.08 秒 | 保留原卷、原文引用与 PDF 附件摘要，新 Worker 可以接收任务 |
| 冷回退 | 34.16 秒 | 用旧应用镜像读取升级后的文档版本，再切回当前镜像，附件摘要一致 |
| 备份 | 0.46 秒 | 队列排空后生成 PostgreSQL 自定义格式归档并计算 SHA-256 |
| 独立恢复 | 19.15 秒 | 空目标卷恢复后可用原管理员登录，保留引用、评测记录和 PDF 附件，恢复 Worker 完成新任务 |

## 旧库升级与独立恢复

用已有的 `20261202_0025` 应用镜像建立合成旧库，发布文档 V1，保留 14 天原文的引用及一次 4 题评测。使用 `pg_dump` 自定义格式生成备份，核对归档目录及 SHA-256，经单事务恢复到另一独立 Compose 项目的空卷。在现有管理员、知识库、已发布索引、分片引用及评测记录均可读取后，再用新 Worker 发布 V2，并核对以下结果。

- 升级目标版本为 `20261202_0027`。原索引、分片与评测的身份及指标保持一致。
- 新版发布前仍回答 14 天，发布后回答 30 天。旧引用仍能定位到 14 天的原文，旧评测继续指向其运行时的索引。
- 源项目仍可用旧管理员查询，数据仍在 `20261202_0025`。两个合成项目及其测试卷已移除。

[旧库升级结果及校验值](../../../.artifacts/management-acceptance/local-release-20261202-uxmkb7ld/public/upgrade-evidence.json) · [旧库升级复跑脚本](../../../.artifacts/management-acceptance/local-release-20261202-uxmkb7ld/public/replay-upgrade.py)

## 发布基线与复跑

构建使用 Docker Engine 29.9.2 和 Compose 5.6.1。基础 Git HEAD 为 `5e93429`，实际候选由当前工作树构建。327 个发布输入文件的联合 SHA-256 为 `7ec5e932674aa6adcf90c739214261fd2c5910a79b367f5f6425eb440673d57a`。应用、Nginx 和 OCR 镜像使用本机标签 `release-local-20261202-uxmkb7ld-r2`。[镜像与发布输入清单](../../../.artifacts/management-acceptance/local-release-20261202-uxmkb7ld/public/release-metadata.json)

安装仓库的验收依赖后，在项目根目录执行下列命令。部署验收使用独立数据库、带 pgvector 的 PostgreSQL 和确定性模型。可安全复用本机已准备好的 Docker 层。

```bash
uv run --no-sync python scripts/run_management_acceptance.py run --suite all
uv run --no-sync python scripts/run_management_acceptance.py run --suite deployment --with-evaluation --with-pdf-ocr
```

旧库演练可在仓库根目录运行下列命令。脚本使用本机保留的旧版和候选镜像，创建独立项目并清理。

```bash
uv run --no-sync python .artifacts/management-acceptance/local-release-20261202-uxmkb7ld/public/replay-upgrade.py
```

## 自审结论

核对了不同时点的镜像摘要、镜像运行用户、源码单独变化时的缓存复用、恢复前空库以及验收资源归属。报告校验器要求评测和 OCR 的必跑项全部通过。已归档的旧库脚本从仓库根目录复跑通过。本轮数据和容器均为本机隔离验收，正式部署从空数据库开始并复用已经验证的镜像与依赖缓存。
