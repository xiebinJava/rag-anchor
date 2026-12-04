from typing import Any

import httpx
import pytest

from rag_anchor.sources.cloud_docs import CloudDocsClient, CloudSourceError
from rag_anchor.sources.cloud_docs_config import CloudApproval, CloudDocsSettings

APPROVAL = CloudApproval(
    knowledge_base_id="test-kb",
    namespace="test-tenant",
    share_host="share.example.test",
    space_id="123",
    root_node_id="root",
    reader_group_id="approved-chat",
    link_types=("docx", "wiki"),
)
CONFIG = CloudDocsSettings(
    api_origin="https://api.example.test",
    app_id="test-app",
    app_secret="test-secret",
    gateway_key="synthetic-gateway-fixture-key-9f4acc",
    approvals=(APPROVAL,),
)


def node(key: str, *, parent: str = "root", **fields: str) -> dict[str, str]:
    return {
        "space_id": "123",
        "node_token": key,
        "obj_token": "document" if key == "main" else key,
        "obj_type": "docx",
        "parent_node_token": parent,
        "node_type": "origin",
        **fields,
    }


def block(
    key: str,
    *,
    parent: str = "document",
    text: str = "",
    kind: str = "text",
    children: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "block_id": key,
        "parent_id": parent,
        "children": children or [],
        kind: {"elements": [{"text_run": {"content": text}}]},
    }


def provider(
    request: httpx.Request,
    *,
    members: list[dict[str, str]] | None = None,
    reversed_cursor: bool = False,
    metadata_version: int = 1,
) -> httpx.Response:
    assert request.url.host == "api.example.test"
    endpoint = request.url.path.rsplit("/", 1)[-1]
    if endpoint == "internal":
        return httpx.Response(
            200, json={"code": 0, "tenant_access_token": "runtime-token"}
        )
    assert request.headers.get("Authorization") == "Bearer runtime-token"
    if endpoint == "get_node":
        token = request.url.params["token"]
        nodes = {
            "document": node("main"),
            "main": node("main"),
            "root": node("root", parent=""),
            "other": node("other", parent=""),
            "outside": node("outside", parent="other", obj_token="document"),
            "alias": node(
                "alias",
                node_type="shortcut",
                obj_token="document",
                origin_space_id="123",
                origin_node_token="main",
            ),
            "badalias": node(
                "badalias",
                node_type="shortcut",
                obj_token="document",
                origin_space_id="123",
                origin_node_token="outside",
            ),
        }
        response = {"node": nodes[token]}
    elif endpoint == "members":
        response = {
            "items": members
            if members is not None
            else [
                {
                    "member_id": "approved-chat",
                    "member_type": "openchat",
                    "perm": "view",
                }
            ]
        }
    elif endpoint == "blocks":
        if request.url.params.get("page_token") == "next":
            response = {
                "items": [
                    block("document", kind="page", parent="", children=["h", "b"]),
                    block("h", text="章节", kind="heading1"),
                ],
                "has_more": reversed_cursor,
                "page_token": "next" if reversed_cursor else "",
            }
        else:
            response = {
                "items": [block("b", text="第二段，123。")],
                "has_more": True,
                "page_token": "next",
            }
    else:
        assert endpoint == "document"
        response = {
            "document": {
                "document_id": "document",
                "revision_id": metadata_version,
                "title": "测试文档",
            }
        }
    return httpx.Response(200, json={"code": 0, "data": response})


@pytest.mark.parametrize("link", ["docx/document", "wiki/main", "wiki/alias"])
def test_aliases_resolve_to_the_same_scoped_object_and_keep_block_order(link: str):
    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(provider)
    ) as client:
        target = client.resolve(
            f"https://share.example.test/{link}?share=value#fragment"
        )
        snapshot = client.read(target)
    assert target.object_id == "document"
    assert target.node_id == "main"
    assert target.url == "https://share.example.test/wiki/main"
    assert [s.heading_path for s in snapshot.sections] == [("章节",), ("章节",)]
    assert [s.text for s in snapshot.sections] == ["章节", "第二段，123。"]
    assert snapshot.sections[-1].source_location == {
        "kind": "cloud_docs",
        "block_ids": ["b"],
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://share.example.test/wiki/main",
        "https://share.example.test.evil.test/wiki/main",
        "https://other.example.test@share.example.test/wiki/main",
        "https://share.example.test:444/wiki/main",
        "https://share.example.test/wiki/%2e%2e",
        "https://share.example.test/sheets/main",
    ],
)
def test_invalid_links_never_contact_the_provider(url: str):
    def unexpected(_request: httpx.Request) -> httpx.Response:
        pytest.fail("invalid link should be rejected before a request")

    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(unexpected)
    ) as client:
        with pytest.raises(ValueError, match="unsupported cloud document link"):
            client.resolve(url)


def test_shortcut_does_not_grant_access_to_out_of_scope_objects():
    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(provider)
    ) as client:
        with pytest.raises(CloudSourceError, match="source_out_of_scope"):
            client.resolve("https://share.example.test/wiki/badalias")


def test_app_access_does_not_prove_the_reader_group_has_access():
    def reader_missing(request: httpx.Request) -> httpx.Response:
        assert request.url.path.rsplit("/", 1)[-1] != "blocks"
        return provider(
            request,
            members=[
                {
                    "member_id": "different-chat",
                    "member_type": "openchat",
                    "perm": "view",
                }
            ],
        )

    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(reader_missing)
    ) as client:
        target = client.resolve("https://share.example.test/wiki/main")
        with pytest.raises(CloudSourceError, match="source_access_revoked"):
            client.read(target)


@pytest.mark.parametrize("status", [302, 401, 403, 404, 429, 500])
def test_ambiguous_transport_responses_are_temporary(status: int):
    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/members"):
            return httpx.Response(
                status, headers={"location": "https://other.example.test/"}
            )
        return provider(request)

    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(server)
    ) as client:
        target = client.resolve("https://share.example.test/wiki/main")
        with pytest.raises(CloudSourceError, match="source_unavailable"):
            client.inspect(target)


def test_duplicate_pagination_token_never_returns_partial_blocks():
    transport = httpx.MockTransport(lambda r: provider(r, reversed_cursor=True))
    with CloudDocsClient(CONFIG, APPROVAL, transport=transport) as client:
        with pytest.raises(CloudSourceError, match="source_unavailable"):
            client.read(client.resolve("https://share.example.test/wiki/main"))


def test_content_changes_retry_the_entire_snapshot_once():
    versions = iter((1, 2, 2, 2))
    seen: list[str] = []

    def changing(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/blocks"):
            seen.append(request.url.params["document_revision_id"])
        if request.url.path.endswith("/documents/document"):
            return provider(request, metadata_version=next(versions))
        return provider(request)

    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(changing)
    ) as client:
        snapshot = client.read(client.resolve("https://share.example.test/wiki/main"))
    assert snapshot.revision == 2
    assert seen == ["1", "1", "2", "2"]


def test_explicit_deletion_is_distinct_from_malformed_evidence():
    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/documents/document"):
            return httpx.Response(
                404, json={"code": 1770002, "msg": "provider details"}
            )
        return provider(request)

    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(server)
    ) as client:
        with pytest.raises(CloudSourceError, match="^source_access_revoked$"):
            client.inspect(client.resolve("https://share.example.test/wiki/main"))


@pytest.mark.parametrize(
    ("code", "message"),
    [(131005, "node not found"), (131006, "node permission denied")],
)
def test_unreadable_wiki_ancestor_does_not_prove_the_target_was_revoked(
    code: int,
    message: str,
) -> None:
    def server(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("token")
        if token == "main":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"node": node("main", parent="parent")}},
            )
        if token == "parent":
            return httpx.Response(403, json={"code": code, "msg": message})
        return provider(request)

    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(provider)
    ) as client:
        target = client.resolve("https://share.example.test/wiki/main")
    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(server)
    ) as client:
        with pytest.raises(CloudSourceError, match="^source_unavailable$"):
            client.inspect(target)
        with pytest.raises(CloudSourceError, match="^source_unavailable$"):
            client.resolve("https://share.example.test/wiki/main")


@pytest.mark.parametrize(
    ("status", "code", "message", "cursor", "rejected"),
    [
        (400, 131002, "invalid page_token", "cursor", True),
        (400, 131002, "page_token expired", "cursor", True),
        (400, 131002, "invalid parent_node_token", "cursor", False),
        (400, 131002, "invalid page_token", None, False),
        (503, 131002, "invalid page_token", "cursor", False),
    ],
)
def test_only_an_explicit_wiki_page_token_error_invalidates_progress(
    status: int, code: int, message: str, cursor: str | None, rejected: bool
) -> None:
    from rag_anchor.sources.cloud_docs import WikiCursorRejected

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nodes"):
            return httpx.Response(status, json={"code": code, "msg": message})
        return provider(request)

    with CloudDocsClient(
        CONFIG, APPROVAL, transport=httpx.MockTransport(server)
    ) as client:
        with pytest.raises(CloudSourceError) as error:
            client.wiki_children("root", cursor)
    assert isinstance(error.value, WikiCursorRejected) is rejected
