import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError

DEFAULT_CONFIG_PATH = Path("/etc/cairn/config.yaml")
MAX_CONFIG_BYTES = 256 * 1024
OPENAI_API_KEY_FILE = "openai-api-key"
_SEMANTIC_PROVIDER_FIELDS = frozenset(
    {
        "base_url",
        "model",
        "model_revision",
        "response_model",
        "native_dimension",
        "dimension",
        "dimension_mode",
        "retrieve_similarity_floor",
        "query_prefix",
        "document_prefix",
        "max_input_bytes",
        "max_batch_texts",
        "max_batch_bytes",
        "credential_file",
        "tls_ca_file",
    }
)
# Serialised only when supplied: the provider fields, question_vectors and
# statement_vectors, which need no provider and so are not among them.
_SEMANTIC_OPTIONAL_FIELDS = _SEMANTIC_PROVIDER_FIELDS | {
    "question_vectors",
    "statement_vectors",
}
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "::1", "0.0.0.0"})
_SAFE_ERROR_FIELDS = frozenset(
    {
        "schema_version",
        "instance_id",
        "mode",
        "http",
        "http.host",
        "http.port",
        "paths",
        "paths.data",
        "paths.credentials",
        "attic",
        "attic.enabled",
        "graphiti",
        "semantic",
        "semantic.enabled",
        "semantic.question_vectors",
        "semantic.statement_vectors",
        "mcp",
        "mcp.instructions_realm",
        "store",
        "store.host",
        "store.port",
        "store.database",
        "store.user",
        "store.password_file",
        "store.sslmode",
        "store.sslrootcert",
        "descriptor_provider",
        "descriptor_provider.base_url",
        "descriptor_provider.model",
        "descriptor_provider.credential_file",
        "descriptor_provider.tls_ca_file",
        "dreaming",
        "dreaming.report",
        "dreaming.at",
        "dreaming.statements",
        "dreaming.statements.realm",
        "dreaming.statements.principal",
        "dreaming.statements.send_to",
        "dreaming.statements.nightly_requests",
        "dreaming.statements.monthly_requests",
    }
) | frozenset(f"semantic.{field}" for field in _SEMANTIC_PROVIDER_FIELDS)
_ABSOLUTE_PATH_FIELDS = frozenset(
    {"paths.data", "paths.credentials", "store.password_file", "store.sslrootcert"}
)
# Closed refusals for the store and semantic blocks. Each custom error's
# context may name the field involved.
_BLOCK_REFUSALS = frozenset(
    {
        "store_host_invalid",
        "store_tls_required",
        "store_sslrootcert_required",
        "store_value_invalid",
        "graphiti_removed",
        "store_required",
        "semantic_endpoint_invalid",
        "semantic_provider_requires_base_url",
        "semantic_provider_field_required",
        "semantic_identifier_invalid",
        "semantic_prefix_invalid",
        "semantic_file_invalid",
        "semantic_http_requires_loopback",
        "semantic_http_forbids_credentials",
        "semantic_http_forbids_ca",
        "semantic_dimension_incompatible",
        "semantic_batch_limit_incompatible",
        "semantic_input_limit_incompatible",
        "descriptor_provider_endpoint_invalid",
        "descriptor_provider_http_requires_loopback",
        "descriptor_provider_identifier_invalid",
        "descriptor_provider_file_invalid",
        "descriptor_provider_http_forbids_credentials",
        "descriptor_provider_http_forbids_ca",
        "dreaming_statements_require_provider",
        "dreaming_statements_provider_not_acknowledged",
        "dreaming_statements_require_statement_vectors",
    }
)


# Cairn v3.0.0 removed Graphiti and FalkorDB (Operator's ruling of 16 December
# 2026, with no compatibility period). A configuration that
# still has a ``graphiti:`` block is refused at load, whatever the block
# says, rather than read as if the index it asked for were there.
GRAPHITI_REMOVED_HINT = (
    "Graphiti was removed in Cairn v3.0.0. Semantic search is served from "
    "PostgreSQL: configure store: and semantic:, and remove the graphiti: block."
)

# Cairn v3.0.0 runs on PostgreSQL only (Operator, 17 December 2026). A
# configuration without a ``store:`` block, which Cairn 2.x read as SQLite
# under ``paths.data``, is refused at load, by every command.
STORE_REQUIRED_HINT = (
    "Cairn v3.0.0 runs on PostgreSQL only: configure store:. Install with the "
    "guided installer (docs/operations/guided-installation.md); move a SQLite "
    "installation with cairn store-move on Cairn v2.0.x "
    "(docs/install.md#deprecated-sqlite-graphiti-and-falkordb)."
)
_CONFIG_HINTS = {
    "graphiti_removed": GRAPHITI_REMOVED_HINT,
    "store_required": STORE_REQUIRED_HINT,
}


# The one environment variable a start refuses
# (``store_environment_override``; Operator, 28 November 2026): it makes libpq
# read a service file, which can supply keywords that have no neutral value
# to pin, a SCRAM key pair taking precedence over the configured password
# among them. A ConfigError may name it, and nothing else, never a value.
REFUSED_ENVIRONMENT = "PGSERVICE"


class ConfigError(Exception):
    def __init__(
        self, code: str, field: str | None = None, *, variable: str | None = None
    ) -> None:
        self.code = code
        self.field = field if field in _SAFE_ERROR_FIELDS else None
        self.variable = variable if variable == REFUSED_ENVIRONMENT else None
        # Fixed text this module owns, keyed by the closed code.
        self.hint = _CONFIG_HINTS.get(code)
        detail = f"configuration error: {code}"
        if self.field is not None:
            detail = f"{detail} ({self.field})"
        if self.variable is not None:
            detail = f"{detail} ({self.variable})"
        if self.hint is not None:
            detail = f"{detail}: {self.hint}"
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class _ConfigFailure:
    code: str
    field: str | None


class HttpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    host: str
    port: int = Field(ge=1, le=65535)

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        if value not in _ALLOWED_HOSTS:
            raise ValueError("host is not permitted")
        return value


class PathConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    data: Path
    credentials: Path

    @field_validator("data", "credentials")
    @classmethod
    def validate_absolute_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("absolute path required")
        return value


class AtticConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    enabled: bool


class SemanticConfig(BaseModel):
    """The PostgreSQL index and, optionally, a compatible embedding route."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    enabled: bool
    base_url: str | None = None
    model: str | None = None
    model_revision: str | None = None
    response_model: str | None = None
    native_dimension: int | None = Field(default=None, ge=1, le=16000)
    dimension: int | None = Field(default=None, ge=1, le=16000)
    dimension_mode: Literal["exact", "leading"] = "exact"
    retrieve_similarity_floor: float | None = Field(default=None, gt=0, lt=1)
    query_prefix: str = ""
    document_prefix: str = ""
    max_input_bytes: int = Field(default=2048, ge=512, le=2304)
    max_batch_texts: int = Field(default=32, ge=1, le=32)
    max_batch_bytes: int = Field(default=16384, ge=512, le=16384)
    credential_file: str | None = None
    tls_ca_file: str | None = None
    # Embed each fact's descriptor questions beside its body (recall v2).
    # Off by default; part of no identity, so switching it never
    # re-embeds a body, and switching it off keeps the rows for later.
    question_vectors: bool = False
    # Embed each long fact's derived statements (recipe statements/v1)
    # beside its body, on the same terms and apart from question_vectors.
    statement_vectors: bool = False

    @model_serializer(mode="wrap")
    def serialise_supplied_fields(
        self, serialise: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        # Omitted response_model pins the request name. An explicit null
        # permits a reply without a model. Preserve the distinction.
        # A setting left at its default is not written back either.
        values = cast(dict[str, object], serialise(self))
        for field in _SEMANTIC_OPTIONAL_FIELDS - self.model_fields_set:
            values.pop(field, None)
        return values

    @field_validator("base_url")
    @classmethod
    def validate_endpoint(cls, value: str | None) -> str:
        canonical = _canonical_embedding_url(value) if value is not None else None
        if canonical is None:
            raise _semantic_refusal("semantic_endpoint_invalid", "base_url")
        return canonical

    @field_validator("model", "model_revision", "response_model")
    @classmethod
    def validate_identifier(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,255}", value
        ):
            raise _semantic_refusal("semantic_identifier_invalid", info.field_name)
        return value

    @field_validator("query_prefix", "document_prefix")
    @classmethod
    def validate_prefix(cls, value: str, info: ValidationInfo) -> str:
        if (
            _INVALID_PREFIX.search(value) is not None
            or len(value.encode("utf-8")) > 256
        ):
            raise _semantic_refusal("semantic_prefix_invalid", info.field_name)
        return value

    @field_validator("credential_file", "tls_ca_file")
    @classmethod
    def validate_basename(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}", value)
            or value == OPENAI_API_KEY_FILE
        ):
            raise _semantic_refusal("semantic_file_invalid", info.field_name)
        return value

    @model_validator(mode="after")
    def validate_provider(self) -> "SemanticConfig":
        if self.base_url is None:
            if self.model_fields_set & _SEMANTIC_PROVIDER_FIELDS:
                raise _semantic_refusal(
                    "semantic_provider_requires_base_url", "base_url"
                )
            return self
        for field in (
            "model",
            "model_revision",
            "native_dimension",
            "dimension",
            "retrieve_similarity_floor",
        ):
            if getattr(self, field) is None:
                raise _semantic_refusal("semantic_provider_field_required", field)
        if self.base_url.startswith("http://"):
            if self.credential_file is not None:
                raise _semantic_refusal(
                    "semantic_http_forbids_credentials", "credential_file"
                )
            if self.tls_ca_file is not None:
                raise _semantic_refusal("semantic_http_forbids_ca", "tls_ca_file")
        assert self.native_dimension is not None and self.dimension is not None
        if (
            self.dimension_mode == "exact"
            and self.native_dimension != self.dimension
            or self.dimension_mode == "leading"
            and self.native_dimension <= self.dimension
        ):
            raise _semantic_refusal("semantic_dimension_incompatible", "dimension")
        if self.max_batch_bytes < self.max_input_bytes:
            raise _semantic_refusal(
                "semantic_batch_limit_incompatible", "max_batch_bytes"
            )
        if self.max_input_bytes < 512 + len(self.document_prefix.encode("utf-8")):
            raise _semantic_refusal(
                "semantic_input_limit_incompatible", "max_input_bytes"
            )
        return self


def _semantic_refusal(code: str, field: str | None) -> PydanticCustomError:
    return PydanticCustomError(code, code, {"field": f"semantic.{field}"})


class DescriptorProviderConfig(BaseModel):
    """The text-generation endpoint the offline derivation pass uses
    (``cairn derive-descriptors``): an OpenAI-compatible base URL whose
    ``/chat/completions`` the pass calls, the model and the files, under
    the ``semantic:`` block's rules. Validated wherever a configuration
    file is loaded into ``CairnConfig``, so every command that loads one
    refuses an invalid block; ``cairn store secrets`` and ``cairn store
    bootstrap`` load none and do not. Only the pass uses it."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    base_url: str
    model: str
    credential_file: str | None = None
    tls_ca_file: str | None = None

    @field_validator("base_url")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        try:
            canonical = _canonical_embedding_url(value)
        except PydanticCustomError as error:
            raise _provider_refusal(
                "descriptor_provider_http_requires_loopback", "base_url"
            ) from error
        if canonical is None or canonical.lower().endswith("/chat/completions"):
            raise _provider_refusal("descriptor_provider_endpoint_invalid", "base_url")
        return canonical

    @field_validator("model")
    @classmethod
    def validate_model(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,255}", value):
            raise _provider_refusal("descriptor_provider_identifier_invalid", "model")
        return value

    @field_validator("credential_file", "tls_ca_file")
    @classmethod
    def validate_basename(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}", value)
            or value == OPENAI_API_KEY_FILE
        ):
            raise _provider_refusal("descriptor_provider_file_invalid", info.field_name)
        return value

    @model_validator(mode="after")
    def validate_plain_http(self) -> "DescriptorProviderConfig":
        if self.base_url.startswith("http://"):
            if self.credential_file is not None:
                raise _provider_refusal(
                    "descriptor_provider_http_forbids_credentials", "credential_file"
                )
            if self.tls_ca_file is not None:
                raise _provider_refusal(
                    "descriptor_provider_http_forbids_ca", "tls_ca_file"
                )
        return self


def _provider_refusal(code: str, field: str | None) -> PydanticCustomError:
    return PydanticCustomError(code, code, {"field": f"descriptor_provider.{field}"})


class DeliveryConfig(BaseModel):
    """The background delivery loop's polling interval and batch limits."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    interval_seconds: int = Field(default=5, ge=1, le=3600)
    # Only a read size: a pass reads up to 100 rows, or this many if it is
    # larger, and projects them one by one. The name and the bounds stay for
    # existing configurations.
    chunk_size: int = Field(default=1, ge=1, le=500)
    # I-99: the most facts the startup repair re-projects without an
    # operator. Above it the pass enqueues nothing and logs
    # ``projection_repair_over_cap``; ``repair-index`` is uncapped. 0 turns
    # startup repair off.
    repair_cap: int = Field(default=50, ge=0, le=10000)


class DreamingStatementsConfig(BaseModel):
    """Statements for new long facts, written while the server runs
    (``runtime.dreaming_statements``). The block is the operator's approval
    to send fact text to ``descriptor_provider``: it names that provider's
    host, as ``cairn derive-descriptors --send-to`` does, and the most
    requests a night and a calendar month (UTC) may send. There is no
    default for the month: an approval has a figure."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    # The realm whose facts are described, and the principal the rows and
    # their audit events are attributed to; neither is defaulted.
    realm: str = Field(pattern=r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    principal: str = Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )
    send_to: str = Field(min_length=1, max_length=253)
    nightly_requests: int = Field(default=24, ge=1, le=1000)
    monthly_requests: int = Field(ge=1, le=100000)


class DreamingConfig(BaseModel):
    """What the server does once a night at ``at`` (``runtime.dreaming``):
    the report of what could be tidied in the store, if ``report`` is true,
    and statements for new long facts, if ``statements`` is there. Nothing
    runs otherwise."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    report: bool = False
    # A 24-hour time in UTC. Quote it in YAML, which reads some bare times as
    # numbers.
    at: str = Field(default="03:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    statements: DreamingStatementsConfig | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def _dreaming_refusal(code: str, field: str) -> PydanticCustomError:
    return PydanticCustomError(code, code, {"field": f"dreaming.{field}"})


class McpConfig(BaseModel):
    """The realm the memory MCP instructions name. Guidance text only;
    the server never defaults a call's scope from it. Unset sends no
    instructions."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    # The realm-id shape of ``authority.gate``; importing it here is circular.
    instructions_realm: str | None = Field(
        default=None, pattern=r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$"
    )


_DNS_NAME = re.compile(
    r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*"
)
# A database or role name as the store's login gives it to libpq: one
# word, no quote, no separator, no '=' and at most PostgreSQL's 63 bytes.
# C0 controls, DEL and the C1 controls.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_INVALID_PREFIX = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_STORE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
_LOOPBACK_V4 = ipaddress.IPv4Network("127.0.0.0/8")
_LOOPBACK_V6 = ipaddress.IPv6Address("::1")


def store_host_literal(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """``host`` as an IP literal, or None when it is a DNS name. A scoped
    IPv6 literal is no literal here: its zone may hold a comma, which
    libpq would read as a second host, and it is refused by the grammar."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
        return None
    return address


def store_host_is_loopback(host: str) -> bool:
    """Decided without resolving anything: an IP literal in 127.0.0.0/8 or
    ``::1``. A name, ``localhost`` among them, is never loopback."""
    address = store_host_literal(host)
    if isinstance(address, ipaddress.IPv4Address):
        return address in _LOOPBACK_V4
    return address == _LOOPBACK_V6


def _canonical_embedding_url(value: str) -> str | None:
    # Admit only literal, unambiguous HTTP path segments. In particular,
    # different URL parsers must agree on the host and where the path starts.
    if len(value) > 2048 or not re.fullmatch(r"[\x21-\x7e]+", value):
        return None
    if any(delimiter in value for delimiter in ("?", "#", "%", "\\", "@")):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not re.fullmatch(
        r"(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+)(?::[0-9]+)?", parts.netloc
    ):
        return None
    host = parts.hostname
    if host is None or port == 0:
        return None
    literal = store_host_literal(host)
    if literal is None and not (
        len(host) <= 253
        and _DNS_NAME.fullmatch(host)
        and all(len(label) <= 63 for label in host.split("."))
    ):
        return None
    if parts.scheme == "http" and not store_host_is_loopback(host):
        raise _semantic_refusal("semantic_http_requires_loopback", "base_url")
    path = parts.path.removesuffix("/")
    segments = path.split("/")[1:] if path else []
    if (
        "//" in parts.path
        or any(segment in (".", "..") for segment in segments)
        or any(not re.fullmatch(r"[A-Za-z0-9._~-]+", segment) for segment in segments)
        or (segments and segments[-1].lower() == "embeddings")
    ):
        return None
    if isinstance(literal, ipaddress.IPv6Address):
        host = f"[{literal.compressed}]"
    default_port = 443 if parts.scheme == "https" else 80
    authority = host if port in (None, default_port) else f"{host}:{port}"
    return f"{parts.scheme}://{authority}{path}"


def validate_store_tls(host: str, sslmode: str, sslrootcert: Path | str | None) -> None:
    if sslmode != "verify-full" and not store_host_is_loopback(host):
        raise PydanticCustomError(
            "store_tls_required",
            "a host that is not loopback requires verify-full",
            {"field": "store.sslmode"},
        )
    if sslmode in {"verify-ca", "verify-full"} and not sslrootcert:
        raise PydanticCustomError(
            "store_sslrootcert_required",
            "a verified connection requires sslrootcert",
            {"field": "store.sslrootcert"},
        )


class StoreConfig(BaseModel):
    """The PostgreSQL catalogue. ``load_config``
    refuses a configuration without it (``store_required``).

    ``host`` is one TCP endpoint, an IP literal or a DNS name; a list, a
    socket directory or anything else is ``store_host_invalid``. Only an
    IP literal in 127.0.0.0/8 or ``::1`` is loopback, decided without
    resolving it; every other host requires ``verify-full``
    (``store_tls_required``). ``verify-ca`` and ``verify-full`` require
    ``sslrootcert`` (``store_sslrootcert_required``), so libpq's default
    file is never consulted for a verified connection. ``password_file``
    is a path, never a value; the file is read when a login is built
    (``runtime.ownership``). A pooler is not configurable."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    host: str
    port: int = Field(ge=1, le=65535)
    database: str
    user: str
    password_file: Path
    sslmode: Literal["disable", "require", "verify-ca", "verify-full"] = "verify-full"
    sslrootcert: Path | None = None

    @field_validator(
        "host", "database", "user", "password_file", "sslrootcert", mode="before"
    )
    @classmethod
    def validate_no_control_character(
        cls, value: object, info: ValidationInfo
    ) -> object:
        """No string or path of the block holds a control character, NUL
        above all: libpq ends a keyword's value at a NUL, so a truncated
        value would drop every keyword after it from the connection
        (``store_value_invalid``, before any other check of the field)."""
        text = str(value) if isinstance(value, (str, PurePath)) else None
        if text is not None and _CONTROL.search(text):
            raise PydanticCustomError(
                "store_value_invalid",
                "a control character in a store value",
                {"field": f"store.{info.field_name}"},
            )
        return value

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        # A DNS name is at most 253 characters; the bound also keeps the
        # grammar's match short.
        if store_host_literal(value) is None and not (
            len(value) <= 253 and _DNS_NAME.fullmatch(value)
        ):
            raise PydanticCustomError(
                "store_host_invalid", "host is not one TCP endpoint"
            )
        return value

    @field_validator("database", "user")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _STORE_NAME.fullmatch(value):
            raise ValueError("not a database or role name")
        return value

    @field_validator("password_file", "sslrootcert")
    @classmethod
    def validate_absolute_path(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("absolute path required")
        return value

    @model_validator(mode="after")
    def validate_tls(self) -> "StoreConfig":
        validate_store_tls(self.host, self.sslmode, self.sslrootcert)
        return self


class CairnConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal["cairn.config/v1"]
    instance_id: UUID
    mode: Literal["production", "test"]
    http: HttpConfig
    paths: PathConfig
    attic: AtticConfig = Field(default=AtticConfig(enabled=False))
    delivery: DeliveryConfig = Field(default=DeliveryConfig())
    mcp: McpConfig = Field(default=McpConfig())
    dreaming: DreamingConfig | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    store: StoreConfig
    semantic: SemanticConfig | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    descriptor_provider: DescriptorProviderConfig | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="before")
    @classmethod
    def validate_required_blocks(cls, data: object) -> object:
        """Report retired and missing blocks before validating field values."""
        if isinstance(data, Mapping):
            if "graphiti" in data:
                raise PydanticCustomError(
                    "graphiti_removed",
                    "Graphiti was removed in Cairn v3.0.0",
                    {"field": "graphiti"},
                )
            if data.get("store") is None:
                raise PydanticCustomError(
                    "store_required",
                    "a PostgreSQL store is required",
                    {"field": "store"},
                )
        return data

    @model_validator(mode="after")
    def validate_dreaming_statements(self) -> "CairnConfig":
        """Statements written by the server need a provider to ask, whose
        host the block names, and an index that embeds them."""
        settings = self.dreaming.statements if self.dreaming is not None else None
        if settings is None:
            return self
        provider = self.descriptor_provider
        if provider is None:
            raise _dreaming_refusal(
                "dreaming_statements_require_provider", "statements"
            )
        if settings.send_to.lower() != urlsplit(provider.base_url).hostname:
            raise _dreaming_refusal(
                "dreaming_statements_provider_not_acknowledged", "statements.send_to"
            )
        if not (
            self.semantic_enabled
            and cast(SemanticConfig, self.semantic).statement_vectors
        ):
            raise _dreaming_refusal(
                "dreaming_statements_require_statement_vectors", "statements"
            )
        return self

    @property
    def semantic_enabled(self) -> bool:
        """Whether this server keeps and serves fact vectors in PostgreSQL."""
        return self.semantic is not None and self.semantic.enabled


class _StrictSafeLoader(yaml.SafeLoader):
    pass


def _construct_mapping(
    loader: _StrictSafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        if not isinstance(key_node, yaml.ScalarNode):
            raise ConfigError("invalid_yaml")
        key = loader.construct_object(key_node, deep=deep)
        invalid_key = False
        try:
            duplicate = key in mapping
        except TypeError:
            invalid_key = True
        if invalid_key:
            raise ConfigError("invalid_yaml")
        if duplicate:
            raise ConfigError("duplicate_key", str(key))
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def resolve_config_path(cli_path: Path | None, environ: Mapping[str, str]) -> Path:
    if cli_path is not None:
        return cli_path
    selected = environ.get("CAIRN_CONFIG")
    return Path(selected) if selected else DEFAULT_CONFIG_PATH


def load_config(path: Path) -> CairnConfig:
    """The configuration at ``path``. Without ``store:`` it is refused
    (``store_required``)."""
    result = _load_config_result(path)
    del path
    if isinstance(result, CairnConfig):
        return result
    code = result.code
    field = result.field
    del result
    raise ConfigError(code, field)


def _load_config_result(path: Path) -> CairnConfig | _ConfigFailure:
    try:
        return _load_config_untrusted(path)
    except ConfigError as error:
        failure = _ConfigFailure(error.code, error.field)
    return failure


def _load_config_untrusted(path: Path) -> CairnConfig:
    raw = _read_config_bytes(path)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError("config_too_large")
    decoding_failure: ConfigError | None = None
    try:
        contents = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        decoding_failure = ConfigError("invalid_encoding")
    if decoding_failure is not None:
        raise decoding_failure
    yaml_failure: tuple[str, str | None] | None = None
    try:
        document = yaml.load(contents, Loader=_StrictSafeLoader)
    except ConfigError as error:
        yaml_failure = (error.code, error.field)
    except Exception:
        # Not only YAMLError: PyYAML's scanner and constructors let ValueError,
        # KeyError, IndexError, AttributeError and TypeError out for a value
        # that does not fit its tag, some with the value in the message.
        yaml_failure = ("invalid_yaml", None)
    if yaml_failure is not None:
        raise ConfigError(*yaml_failure)
    if not isinstance(document, dict):
        raise ConfigError("top_level_mapping_required")
    validation_failure: ConfigError | None = None
    try:
        config = CairnConfig.model_validate(_normalise_yaml_scalars(document))
    except ValidationError as error:
        validation_failure = _safe_validation_error(error)
    if validation_failure is not None:
        raise validation_failure
    return config


def _read_config_bytes(path: Path) -> bytes:
    read_failure: ConfigError | None = None
    try:
        with path.open("rb") as config_file:
            raw = config_file.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        read_failure = ConfigError("config_unreadable")
    if read_failure is not None:
        raise read_failure
    return raw


def _normalise_yaml_scalars(document: dict[object, object]) -> dict[object, object]:
    normalised = dict(document)
    instance_id = normalised.get("instance_id")
    if isinstance(instance_id, str):
        try:
            normalised["instance_id"] = UUID(instance_id)
        except ValueError:
            pass
    paths = normalised.get("paths")
    if isinstance(paths, Mapping):
        normalised_paths = dict(paths)
        for key in ("data", "credentials"):
            value = normalised_paths.get(key)
            if isinstance(value, str):
                normalised_paths[key] = Path(value)
        normalised["paths"] = normalised_paths
    store = normalised.get("store")
    if isinstance(store, Mapping):
        normalised_store = dict(store)
        for key in ("password_file", "sslrootcert"):
            value = normalised_store.get(key)
            if isinstance(value, str):
                normalised_store[key] = Path(value)
        normalised["store"] = normalised_store
    return normalised


def _safe_validation_error(error: ValidationError) -> ConfigError:
    details = error.errors(include_input=False)
    if not details:
        return ConfigError("invalid_config")
    detail = details[0]
    field = _field_from_location(detail.get("loc", ()))
    error_type = detail.get("type")
    if error_type in _BLOCK_REFUSALS:
        # The context is this module's own: the field a refusal is about.
        named = (detail.get("ctx") or {}).get("field")
        return ConfigError(error_type, named if isinstance(named, str) else field)
    if error_type == "extra_forbidden":
        return ConfigError("unknown_field", field)
    if error_type == "value_error" and field in _ABSOLUTE_PATH_FIELDS:
        return ConfigError("absolute_path_required", field)
    return ConfigError("invalid_config", field)


def _field_from_location(location: object) -> str | None:
    if not isinstance(location, tuple):
        return None
    parts = [str(part) for part in location if isinstance(part, (str, int))]
    return ".".join(parts) if parts else None
