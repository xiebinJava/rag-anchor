"""Kubernetes retrieval vocabulary for isolated shadow experiments.

The caller opts in for the Kubernetes test knowledge base. Rewrites apply to
individual search lanes only. The original question is still used for the
original retrieval lane and for answer generation.
"""

import re

_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.:/-]*", re.IGNORECASE)
_KNOWN_TERMS = {
    "deployment",
    "pod",
    "pods",
    "complete",
    "terminating",
    "status",
    "yaml",
    "service",
    "ready",
    "endpoint",
    "endpointslice",
}
_SPECIFIC_CONTEXT = re.compile(
    r"实际|生产|线上|命名空间|集群|昨晚|昨天|上周|上月|日志|监控|"
    r"(?:没(?:有)?|未|不).{0,4}(?:完成|成功)|失败|"
    r"清理|删除|丢失|故障|回滚|还是|导出|下载|比较|分别"
)
_OLD_REVISION = re.compile(
    r"旧版|上一版|上一个版本|老版本|之前版本|以前版本|原来那版|上一次"
)
_OLD_REPLICA = re.compile(r"旧副本|老副本|旧的一批副本")
_ROLLOUT_COMPLETE = re.compile(r"(上线|发布|更新).{0,14}(完成|成功|complete)|更新完")
_TERMINATING = re.compile(
    r"正在终止|终止中|处于终止|还在终止|terminating|还没完全退掉|关停|正在退出"
)
_COLLOQUIAL_TERMINATION = re.compile(r"还没完全退掉|尚未退掉|正在关停")
_COUNT = re.compile(r"数量|副本数|实例数|有多少|几个|几只|数出|统计")


def rewrite_kubernetes_retrieval_query(query: str) -> str:
    """Use documentation terms only when the lane's lookup intent is clear."""
    normalized = query.casefold()
    terms = set(_IDENTIFIER.findall(normalized))
    if terms - _KNOWN_TERMS or _SPECIFIC_CONTEXT.search(normalized):
        return query

    if (
        "deployment" in terms
        and any(word in normalized for word in ("字段", "哪一项", "哪项"))
        and _TERMINATING.search(normalized)
        and _COUNT.search(normalized)
    ):
        return "Deployment 状态字段：如何统计正在终止的副本数？"

    if (
        {"service", "ready"} <= terms
        and ("端点" in normalized or terms.intersection({"endpoint", "endpointslice"}))
        and _COLLOQUIAL_TERMINATION.search(normalized)
    ):
        return "Service 正在终止的 Pod 对应端点是否就绪 ready"

    refers_to_old_revision = bool(_OLD_REVISION.search(normalized))
    if (
        _ROLLOUT_COMPLETE.search(normalized)
        and ("运行" in normalized or "在跑" in normalized)
        and (
            _OLD_REPLICA.search(normalized)
            or (refers_to_old_revision and "副本" in normalized)
        )
    ):
        subject = "Deployment " if "deployment" in terms else "工作负载"
        return f"{subject}上线完成状态 旧版本的副本仍在运行吗"

    if (
        refers_to_old_revision
        and "配置" in normalized
        and any(word in normalized for word in ("查", "找", "哪里", "存储", "保存"))
    ):
        if "deployment" in terms:
            return "Deployment 的修订历史记录：修订版本配置保存在哪里？"
        return "发布修订历史 旧版本配置的存储位置"
    return query
