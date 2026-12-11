"""Harmonizer Protocol open reference validator and read-only `hzm check` CLI."""

from harmonizer_protocol.validator import (
    SCHEMA_VERSION_TO_FILE,
    ValidationResult,
    check_semantics,
    parse_json_strict,
    validate_document,
)

__version__ = "0.1.0a5.post1"

__all__ = [
    "SCHEMA_VERSION_TO_FILE",
    "ValidationResult",
    "__version__",
    "check_semantics",
    "parse_json_strict",
    "validate_document",
]
