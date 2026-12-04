"""The explicit list of published document identities for a scoped query."""

from typing import Annotated

from pydantic import AfterValidator, Field


def _validate_document_ids(values: tuple[str, ...]) -> tuple[str, ...]:
    if any(value.strip() != value or "\x00" in value for value in values):
        raise ValueError("document IDs must not be blank, padded or contain NUL")
    if len(set(values)) != len(values):
        raise ValueError("document IDs must be unique")
    return values


DocumentScope = Annotated[
    tuple[Annotated[str, Field(min_length=1, max_length=128)], ...],
    Field(
        min_length=1,
        max_length=50,
        description="Unique published document IDs within the selected knowledge base.",
        json_schema_extra={"uniqueItems": True},
    ),
    AfterValidator(_validate_document_ids),
]
