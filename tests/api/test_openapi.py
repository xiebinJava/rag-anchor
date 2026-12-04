# OpenAPI documents are untyped dict trees; keep assertions, relax Unknown*.
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false, reportUnknownMemberType=false, reportAttributeAccessIssue=false, reportGeneralTypeIssues=false
import json
from typing import Any, Protocol, cast

from fastapi.testclient import TestClient

from rag_anchor.app import create_app


class ResponseLike(Protocol):
    def json(self) -> Any: ...


class ClientLike(Protocol):
    def get(self, url: str) -> ResponseLike: ...


def resolve_local_ref(
    value: dict[str, Any], document: dict[str, Any]
) -> dict[str, Any]:
    current: Any = value
    while "$ref" in current:
        reference = cast(str, current["$ref"])
        assert reference.startswith("#/")
        target: Any = document
        for part in reference[2:].split("/"):
            target = cast(dict[str, Any], target)[part]
        current = target
    return cast(dict[str, Any], current)


def assert_local_refs_resolve(value: Any, document: dict[str, Any]) -> None:
    if isinstance(value, dict):
        if "$ref" in value:
            resolve_local_ref(cast(dict[str, Any], value), document)
        typed_value = cast(dict[str, Any], value)
        for child in typed_value.values():
            assert_local_refs_resolve(child, document)
    elif isinstance(value, list):
        for child in cast(list[Any], value):
            assert_local_refs_resolve(child, document)


def test_openapi_documents_the_public_health_contract() -> None:
    client = cast(ClientLike, TestClient(create_app()))

    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)
    operation = schema["paths"]["/health"]["get"]

    assert operation["tags"] == ["system"]
    assert operation["summary"] == "Check service health"
    assert operation["security"] == []

    response_schema = operation["responses"]["200"]["content"]["application/json"][
        "schema"
    ]

    envelope_schema = resolve_local_ref(response_schema, schema)

    assert envelope_schema["type"] == "object"
    assert set(envelope_schema["properties"]) >= {
        "code",
        "msg",
        "trace_id",
        "data",
    }
    assert envelope_schema["properties"]["code"]["type"] == "integer"
    assert envelope_schema["properties"]["msg"]["type"] == "string"
    assert envelope_schema["properties"]["trace_id"]["type"] == "string"

    data_schema = cast(dict[str, Any], envelope_schema["properties"]["data"])
    data_branches = cast(list[dict[str, Any]], data_schema["anyOf"])
    health_ref = next(branch for branch in data_branches if "$ref" in branch)
    health_schema = resolve_local_ref(health_ref, schema)
    assert health_schema["properties"]["status"]["type"] == "string"
    assert "#/$defs/" not in json.dumps(schema)


def test_openapi_documents_the_query_contract() -> None:
    client = cast(ClientLike, TestClient(create_app()))

    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)
    operation = schema["paths"]["/api/v1/query"]["post"]

    assert operation["tags"] == ["query"]
    assert operation["summary"] == "Query the knowledge base"
    assert {"CloudQueryGateway": []} in operation["security"]
    assert {} in operation["security"]
    protected = schema["paths"]["/api/v1/admin/query"]["post"]
    assert protected["security"] == [{"Bearer": []}]
    assert "401" in protected["responses"]
    assert protected["requestBody"] == operation["requestBody"]
    scoped = schema["paths"]["/api/v1/admin/query/scoped"]["post"]
    assert scoped["security"] == [{"Bearer": []}]
    console_request = resolve_local_ref(
        scoped["requestBody"]["content"]["application/json"]["schema"],
        schema,
    )
    document_ids = console_request["properties"]["document_ids"]
    assert document_ids["type"] == "array"
    assert document_ids["minItems"] == 1
    assert document_ids["maxItems"] == 50
    assert document_ids["uniqueItems"] is True
    assert "document_ids" in console_request["required"]

    gateway = schema["components"]["securitySchemes"]["CloudQueryGateway"]
    assert gateway["type"] == "apiKey"
    assert gateway["in"] == "header"
    assert gateway["name"] == "X-RAG-Anchor-Cloud-Gateway"

    request_schema = resolve_local_ref(
        operation["requestBody"]["content"]["application/json"]["schema"],
        schema,
    )
    assert set(request_schema["properties"]) >= {"question", "top_k"}
    assert request_schema["properties"]["question"]["minLength"] == 1
    assert request_schema["properties"]["question"]["maxLength"] == 2000
    assert request_schema["properties"]["top_k"]["minimum"] == 1
    assert request_schema["properties"]["top_k"]["maximum"] == 5
    assert "document_ids" not in request_schema["properties"]

    response_schema = resolve_local_ref(
        operation["responses"]["200"]["content"]["application/json"]["schema"],
        schema,
    )
    assert set(response_schema["properties"]) >= {
        "code",
        "msg",
        "trace_id",
        "data",
    }
    query_data_schema = resolve_local_ref(
        next(
            branch
            for branch in response_schema["properties"]["data"]["anyOf"]
            if "$ref" in branch
        ),
        schema,
    )
    assert set(query_data_schema["properties"]) == {
        "answer",
        "citations",
        "no_answer",
    }
    citation_schema = resolve_local_ref(
        query_data_schema["properties"]["citations"]["items"],
        schema,
    )
    assert set(citation_schema["properties"]) == {
        "document_id",
        "title",
        "source_url",
        "chunk_id",
        "position",
        "snippet",
    }

    validation_response = resolve_local_ref(
        operation["responses"]["422"]["content"]["application/json"]["schema"],
        schema,
    )
    validation_data = resolve_local_ref(
        next(
            branch
            for branch in validation_response["properties"]["data"]["anyOf"]
            if "$ref" in branch
        ),
        schema,
    )
    assert set(validation_data["properties"]) == {"errors"}
    validation_issue = resolve_local_ref(
        validation_data["properties"]["errors"]["items"],
        schema,
    )
    assert set(validation_issue["properties"]) == {"loc", "msg", "type"}


def test_openapi_documents_ready_and_query_error_contracts() -> None:
    client = cast(ClientLike, TestClient(create_app()))

    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)

    ready = schema["paths"]["/ready"]["get"]
    assert ready["tags"] == ["system"]
    assert ready["summary"] == "Check query readiness"
    assert "409" not in ready["responses"]
    assert "503" in ready["responses"]
    assert "404" in ready["responses"]

    query = schema["paths"]["/api/v1/query"]["post"]
    for code in ("404", "409", "502", "503"):
        assert code in query["responses"]


def test_openapi_logout_uses_single_bearer() -> None:
    client = cast(ClientLike, TestClient(create_app()))
    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    operation = schema["paths"]["/api/v1/auth/logout"]["post"]
    security = operation.get("security")
    assert security == [{"Bearer": []}], security


def test_openapi_documents_admin_job_sync_ops_error_contracts() -> None:
    """Admin, job, sync, and ops routes declare auth and resource error responses."""

    client = cast(ClientLike, TestClient(create_app()))
    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)
    paths = schema["paths"]

    cases: list[tuple[str, str, set[str]]] = [
        ("/api/v1/admin/knowledge-bases", "get", {"401"}),
        ("/api/v1/admin/knowledge-bases", "post", {"401", "422", "409"}),
        ("/api/v1/admin/jobs/{job_id}", "get", {"401", "404"}),
        ("/api/v1/admin/jobs/{job_id}/cancel", "post", {"401", "404", "409", "422"}),
        (
            "/api/v1/admin/knowledge-bases/{knowledge_base_id}/sync",
            "post",
            {"401", "404", "409", "422"},
        ),
        (
            "/api/v1/admin/knowledge-bases/{knowledge_base_id}/sync-runs",
            "get",
            {"401", "404"},
        ),
        ("/api/v1/admin/sync-runs/{sync_run_id}", "get", {"401", "404"}),
        ("/api/v1/admin/ops/status", "get", {"401"}),
        (
            "/api/v1/admin/knowledge-bases/{knowledge_base_id}/source-bindings",
            "put",
            {"401", "404", "422"},
        ),
    ]
    for path, method, expected in cases:
        assert path in paths, path
        operation = paths[path][method]
        responses = set(operation["responses"])
        missing = expected - responses
        assert not missing, f"{method.upper()} {path} missing responses: {missing}"


def test_openapi_documents_auth_error_contracts() -> None:
    """Auth routes declare 401/409/422 with project ResponseResult envelopes."""

    client = cast(ClientLike, TestClient(create_app()))
    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)
    paths = schema["paths"]

    bootstrap = paths["/api/v1/auth/bootstrap"]["post"]
    assert "409" in bootstrap["responses"]
    assert "422" in bootstrap["responses"]
    validation = resolve_local_ref(
        bootstrap["responses"]["422"]["content"]["application/json"]["schema"],
        schema,
    )
    assert set(validation["properties"]) >= {"code", "msg", "trace_id", "data"}
    # Must not fall back to FastAPI HTTPValidationError for declared 422.
    dumped = str(bootstrap["responses"]["422"])
    assert "HTTPValidationError" not in dumped

    login = paths["/api/v1/auth/login"]["post"]
    assert "401" in login["responses"]
    assert "422" in login["responses"]
    login_401 = resolve_local_ref(
        login["responses"]["401"]["content"]["application/json"]["schema"],
        schema,
    )
    assert set(login_401["properties"]) >= {"code", "msg", "trace_id", "data"}
    login_422 = resolve_local_ref(
        login["responses"]["422"]["content"]["application/json"]["schema"],
        schema,
    )
    assert set(login_422["properties"]) >= {"code", "msg", "trace_id", "data"}
    assert "HTTPValidationError" not in str(login["responses"]["422"])

    for path_key, method in (
        ("/api/v1/auth/logout", "post"),
        ("/api/v1/auth/me", "get"),
    ):
        operation = paths[path_key][method]
        assert "401" in operation["responses"], path_key
        unauthorized = resolve_local_ref(
            operation["responses"]["401"]["content"]["application/json"]["schema"],
            schema,
        )
        assert set(unauthorized["properties"]) >= {"code", "msg", "trace_id", "data"}


def test_openapi_admin_422_uses_validation_error_data() -> None:
    """Admin 422 responses must declare ResponseResult[ValidationErrorData]."""

    client = cast(ClientLike, TestClient(create_app()))
    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)
    operation = schema["paths"]["/api/v1/admin/knowledge-bases"]["post"]
    validation = resolve_local_ref(
        operation["responses"]["422"]["content"]["application/json"]["schema"],
        schema,
    )
    assert set(validation["properties"]) >= {"code", "msg", "trace_id", "data"}
    validation_data = resolve_local_ref(
        next(
            branch
            for branch in validation["properties"]["data"]["anyOf"]
            if "$ref" in branch
        ),
        schema,
    )
    assert set(validation_data["properties"]) == {"errors"}
    validation_issue = resolve_local_ref(
        validation_data["properties"]["errors"]["items"],
        schema,
    )
    assert set(validation_issue["properties"]) == {"loc", "msg", "type"}
    assert "HTTPValidationError" not in str(operation["responses"]["422"])


def test_openapi_documents_document_preview_upload_contract() -> None:
    """Preview upload/commit routes declare Bearer, multipart, and error envelopes."""

    client = cast(ClientLike, TestClient(create_app()))
    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)
    paths = schema["paths"]

    create_path = "/api/v1/admin/document-previews"
    assert create_path in paths
    create_op = paths[create_path]["post"]
    assert create_op.get("security") == [{"Bearer": []}]
    assert "401" in create_op["responses"]
    assert "413" in create_op["responses"]
    assert "422" in create_op["responses"]
    assert "409" in create_op["responses"]
    # 413 uses ValidationErrorData Envelope (same shape as middleware / 422).
    validation_413 = resolve_local_ref(
        create_op["responses"]["413"]["content"]["application/json"]["schema"],
        schema,
    )
    assert set(validation_413["properties"]) >= {
        "code",
        "msg",
        "trace_id",
        "data",
    }
    validation_413_data = resolve_local_ref(
        next(
            branch
            for branch in validation_413["properties"]["data"]["anyOf"]
            if "$ref" in branch
        ),
        schema,
    )
    assert set(validation_413_data["properties"]) == {"errors"}
    assert "HTTPValidationError" not in str(create_op["responses"]["413"])
    request_body = create_op["requestBody"]["content"]
    assert "multipart/form-data" in request_body
    multipart_schema = resolve_local_ref(
        request_body["multipart/form-data"]["schema"], schema
    )
    props = multipart_schema.get("properties", {})
    assert "file" in props
    assert "knowledge_base_id" in props

    commit_path = "/api/v1/admin/document-previews/{preview_id}/commit"
    assert commit_path in paths
    commit_op = paths[commit_path]["post"]
    assert commit_op.get("security") == [{"Bearer": []}]
    for code in ("401", "404", "409", "422"):
        assert code in commit_op["responses"], code
    # Preview commit stays synchronous 200 (not async 202).
    assert "200" in commit_op["responses"]
    assert commit_op.get("responses", {}).get("202") is None

    patch_path = "/api/v1/admin/document-previews/{preview_id}"
    assert patch_path in paths
    assert "patch" in paths[patch_path]
    assert "delete" in paths[patch_path]
    patch_op = paths[patch_path]["patch"]
    assert patch_op.get("security") == [{"Bearer": []}]
    for code in ("401", "404", "409", "422"):
        assert code in patch_op["responses"], code


def test_openapi_reparse_routes_describe_staging_withdrawal_and_publication() -> None:
    client = cast(ClientLike, TestClient(create_app()))
    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    paths = schema["paths"]
    document = "/api/v1/admin/documents/{document_id}"
    reparse = paths[document + "/reparse"]["post"]
    withdraw = paths[document + "/reparse/{reparse_id}/withdraw"]["post"]
    publish = paths["/api/v1/admin/knowledge-bases/{knowledge_base_id}/reindex"]["post"]
    for operation in (reparse, withdraw, publish):
        assert operation["security"] == [{"Bearer": []}]
        assert {"401", "404", "409", "422"} <= operation["responses"].keys()

    models = schema["components"]["schemas"]
    for operation, status, model in (
        (reparse, "200", "ReparsedDocumentData"),
        (withdraw, "200", "WithdrawnReparseData"),
        (publish, "202", "JobData"),
    ):
        reference = operation["responses"][status]["content"]["application/json"][
            "schema"
        ]["$ref"]
        assert models[reference.rsplit("/", 1)[-1]]["properties"]["data"]["anyOf"][
            0
        ] == {"$ref": f"#/components/schemas/{model}"}

    assert reparse["requestBody"]["required"] is True
    assert reparse["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ReparseDocumentRequest"
    }
    assert set(models["ReparseDocumentRequest"]["required"]) == {
        "expected_active_revision_id",
        "expected_chunk_config_hash",
    }
    assert "reparse_id" in models["ReparsedDocumentData"]["required"]
    assert not publish["requestBody"].get("required")
    assert {"$ref": "#/components/schemas/ReindexKnowledgeBaseRequest"} in (
        publish["requestBody"]["content"]["application/json"]["schema"]["anyOf"]
    )
    assert models["ReindexKnowledgeBaseRequest"]["required"] == ["reparse_id"]


def test_openapi_documents_catalog_extension_contracts() -> None:
    """KB detail, chunk-config, index-versions, jobs list, documents filters."""

    client = cast(ClientLike, TestClient(create_app()))
    schema = cast(dict[str, Any], client.get("/openapi.json").json())
    assert_local_refs_resolve(schema, schema)
    paths = schema["paths"]

    cases: list[tuple[str, str, set[str]]] = [
        ("/api/v1/admin/knowledge-bases/{knowledge_base_id}", "get", {"401", "404"}),
        (
            "/api/v1/admin/knowledge-bases/{knowledge_base_id}/chunk-config",
            "get",
            {"401", "404"},
        ),
        (
            "/api/v1/admin/knowledge-bases/{knowledge_base_id}/chunk-config",
            "put",
            {"401", "404", "422"},
        ),
        (
            "/api/v1/admin/knowledge-bases/{knowledge_base_id}/index-versions",
            "get",
            {"401", "404", "422"},
        ),
        ("/api/v1/admin/jobs", "get", {"401", "422"}),
        (
            "/api/v1/admin/knowledge-bases/{knowledge_base_id}/documents",
            "get",
            {"401", "404", "422"},
        ),
        (
            "/api/v1/admin/documents/{document_id}/deactivate",
            "post",
            {"401", "404", "409"},
        ),
        ("/api/v1/admin/documents/{document_id}", "delete", {"401", "404", "409"}),
    ]
    for path, method, expected in cases:
        assert path in paths, path
        operation = paths[path][method]
        assert operation.get("security") == [{"Bearer": []}], path
        responses = set(operation["responses"])
        missing = expected - responses
        assert not missing, f"{method.upper()} {path} missing responses: {missing}"

    assert "/api/v1/admin/jobs/{job_id}/retry" not in paths

    # RevisionData includes config replay fields.
    components = schema.get("components", {}).get("schemas", {})
    revision = None
    for _name, model in components.items():
        props = model.get("properties") or {}
        if "chunk_config_hash" in props and "config_replayable" in props:
            revision = model
            break
    assert revision is not None, "RevisionData schema with config fields missing"
    props = revision["properties"]
    assert "chunk_config_json" in props
    assert "config_replayable" in (revision.get("required") or []), (
        "config_replayable must be required (no default) for typegen fidelity"
    )

    def _params(path: str, method: str = "get") -> dict[str, dict[str, object]]:
        out: dict[str, dict[str, object]] = {}
        raw_params = paths[path][method].get("parameters") or []
        assert isinstance(raw_params, list)
        for item in raw_params:
            assert isinstance(item, dict)
            out[str(item["name"])] = item  # type: ignore[arg-type]
        return out

    def _desc(param: dict[str, object]) -> str:
        value = param.get("description")
        assert isinstance(value, str) and value.strip(), param
        return value

    def _has_synthetic_example(param: dict[str, object], needle: str) -> None:
        schema_obj = param.get("schema")
        schema: dict[str, object] = schema_obj if isinstance(schema_obj, dict) else {}
        examples_obj = schema.get("examples") or param.get("examples") or []
        examples = examples_obj if isinstance(examples_obj, list) else []
        assert any(needle in str(item) for item in examples), (
            f"expected synthetic example containing {needle!r} in {param}"
        )

    docs_path = "/api/v1/admin/knowledge-bases/{knowledge_base_id}/documents"
    docs = _params(docs_path)
    status_desc = _desc(docs["status"])
    assert "active_revision_status" in status_desc
    assert "empty" in status_desc.lower() or "status=" in status_desc
    assert "no active revision" in status_desc.lower()
    soft_desc = _desc(docs["include_soft_deleted"])
    soft_lower = soft_desc.lower()
    assert "explicit" in soft_lower or "independent" in soft_lower
    assert "status" in soft_desc.lower()
    for name in ("offset", "limit"):
        desc = _desc(docs[name])
        if name == "offset":
            assert ">= 0" in desc or "Zero-based" in desc
        else:
            assert "50" in desc and "100" in desc
    _has_synthetic_example(docs["knowledge_base_id"], "kb_example")
    docs_examples = (
        paths[docs_path]["get"]
        .get("responses", {})
        .get("200", {})
        .get("content", {})
        .get("application/json", {})
        .get("examples")
        or {}
    )
    assert docs_examples, "documents list must publish a synthetic response example"
    assert any(
        "kb_example" in str(example) and "doc_example" in str(example)
        for example in docs_examples.values()
    )

    index_path = "/api/v1/admin/knowledge-bases/{knowledge_base_id}/index-versions"
    index_params = _params(index_path)
    for name in ("offset", "limit", "status"):
        _desc(index_params[name])
    _has_synthetic_example(index_params["knowledge_base_id"], "kb_example")
    index_limit_desc = _desc(index_params["limit"])
    assert "50" in index_limit_desc and "100" in index_limit_desc

    jobs_params = _params("/api/v1/admin/jobs")
    for name in ("knowledge_base_id", "kind", "status", "offset", "limit"):
        _desc(jobs_params[name])
    jobs_limit_desc = _desc(jobs_params["limit"])
    assert "50" in jobs_limit_desc and "100" in jobs_limit_desc
    _has_synthetic_example(jobs_params["knowledge_base_id"], "kb_example")
    jobs_examples = (
        paths["/api/v1/admin/jobs"]["get"]
        .get("responses", {})
        .get("200", {})
        .get("content", {})
        .get("application/json", {})
        .get("examples")
        or {}
    )
    assert jobs_examples, "jobs list must publish a synthetic response example"
    assert any("job_example" in str(example) for example in jobs_examples.values())

    kb_params = _params("/api/v1/admin/knowledge-bases/{knowledge_base_id}")
    _has_synthetic_example(kb_params["knowledge_base_id"], "kb_example")
