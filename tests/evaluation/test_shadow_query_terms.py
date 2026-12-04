import pytest

from rag_anchor.evaluation.shadow_query_terms import rewrite_kubernetes_retrieval_query


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "发布显示完成后，旧副本还能有在跑的吗？",
            "工作负载上线完成状态 旧版本的副本仍在运行吗",
        ),
        (
            "想回头查旧版本配置该去哪里找？",
            "发布修订历史 旧版本配置的存储位置",
        ),
        (
            "Deployment 的发布状态已经是 Complete 时，旧的一批副本还在运行吗？",
            "Deployment 上线完成状态 旧版本的副本仍在运行吗",
        ),
        (
            "发布中，从 Deployment 的哪个字段查看处于终止状态的 Pod 数量？",
            "Deployment 状态字段：如何统计正在终止的副本数？",
        ),
        (
            "老 Pod 正在退出，Deployment 状态哪一项可以数出这批还在终止的副本？",
            "Deployment 状态字段：如何统计正在终止的副本数？",
        ),
        (
            "Deployment 的发布状态已经是 Complete 时，之前版本的配置从哪里查？",
            "Deployment 的修订历史记录：修订版本配置保存在哪里？",
        ),
        (
            "Service 会把还没完全退掉的老实例的端点标成 ready 吗？",
            "Service 正在终止的 Pod 对应端点是否就绪 ready",
        ),
        (
            "Deployment 的 status 哪个字段能看还没完全退掉的实例有多少？",
            "Deployment 状态字段：如何统计正在终止的副本数？",
        ),
    ],
)
def test_shadow_normalizes_unambiguous_kubernetes_retrieval_terms(
    query: str, expected: str
) -> None:
    assert rewrite_kubernetes_retrieval_query(query) == expected


@pytest.mark.parametrize(
    "query",
    [
        "发布显示完成后，昨晚生产集群实际还有几个旧副本在运行？",
        "Deployment 的 .status.availableReplicas 能否统计终止中的 Pod 数量？",
        "Deployment 从哪个字段统计已经终止的旧 Pod 数量？",
        "Service 对应的旧 Pod 正在终止时，端点是否仍会被视为 ready？",
        "网关上次发版按 maxSurge 默认值，实际多运行了几个 Pod？",
        "Pod 未配置容器重启策略时，默认的重启策略是什么？",
        "Deployment 滚动未结束又换镜像，先前还在扩容的 ReplicaSet 怎么处理？",
        "发布还没完成时，旧副本还能继续运行吗？",
        "发布尚未真正完成时，老副本还能继续运行吗？",
        "生产 Service 是否还会把还没完全退掉的 Pod 端点标为 ready？",
        "删除旧版本后还能去哪里查配置？",
        "旧版本配置是保存在 Deployment 还是 StatefulSet？",
    ],
)
def test_shadow_term_rewrite_preserves_other_intents(query: str) -> None:
    assert rewrite_kubernetes_retrieval_query(query) == query
