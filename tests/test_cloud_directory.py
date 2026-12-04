"""Cloud directory scans fail closed on partial or ambiguous scopes."""

from dataclasses import replace

import pytest

from rag_anchor.sources.cloud_directory import (
    WikiNode,
    WikiPage,
    scan_directory,
)
from rag_anchor.sources.cloud_docs import CloudSourceError
from rag_anchor.sources.cloud_docs_config import CloudApproval

APPROVAL = CloudApproval(
    knowledge_base_id="wiki",
    namespace="fixture",
    share_host="docs.example.test",
    space_id="11",
    root_node_id="root",
    reader_group_id="reader",
    link_types=("wiki",),
)
ROOT = WikiNode("11", "root", "root-doc", "docx", "origin", None, True)
CHILD = WikiNode("11", "child", "child-doc", "docx", "origin", "root", False)
SHORTCUT = WikiNode("22", "elsewhere", "other", "docx", "shortcut", "root", True)


class Directory:
    def __init__(self, pages: dict[tuple[str | None, str | None], WikiPage]) -> None:
        self.pages = pages
        self.calls: list[tuple[str | None, str | None]] = []

    def wiki_root(self) -> WikiNode | None:
        return ROOT

    def wiki_children(self, parent: str | None, cursor: str | None) -> WikiPage:
        self.calls.append((parent, cursor))
        return self.pages[parent, cursor]


def test_bounded_directory_skips_shortcuts_and_checkpoints_pages() -> None:
    directory = Directory(
        {
            ("root", None): WikiPage((CHILD, SHORTCUT), "next"),
            ("root", "next"): WikiPage(
                (
                    replace(
                        CHILD, node_id="second", object_id="second-doc", has_child=True
                    ),
                ),
                None,
            ),
            ("second", None): WikiPage(
                (
                    replace(
                        CHILD, node_id="leaf", parent_id="second", object_id="leaf-doc"
                    ),
                ),
                None,
            ),
        }
    )
    snapshots: list[dict[str, object]] = []
    scan = scan_directory(
        directory,
        APPROVAL,
        checkpoint=lambda state: snapshots.append(state.model_dump()),
    )
    assert list(scan.targets) == ["root-doc", "child-doc", "second-doc", "leaf-doc"]
    assert scan.skipped == 1
    assert directory.calls == [("root", None), ("root", "next"), ("second", None)]
    assert snapshots[0]["pending"]
    assert snapshots[-1]["pending"] == []


@pytest.mark.parametrize(
    "pages",
    [
        {
            ("root", None): WikiPage((CHILD,), "repeat"),
            ("root", "repeat"): WikiPage((), "repeat"),
        },
        {("root", None): WikiPage((CHILD, replace(CHILD, node_id="ambiguous")), None)},
        {("root", None): WikiPage((replace(CHILD, parent_id="unrelated"),), None)},
    ],
)
def test_incomplete_and_ambiguous_scans_never_return_full_targets(
    pages: dict[tuple[str | None, str | None], WikiPage],
) -> None:
    with pytest.raises(CloudSourceError, match="source_unavailable"):
        scan_directory(Directory(pages), APPROVAL)
