"""The backup manifest's audit boundary reader and restore refusal type."""

from typing import TypeGuard

from cairn.operations.backup_common import AuditChainHead

_SHA256_HEX = 64


class RestoreError(Exception):
    """A manifest's audit boundary refused: ``manifest_invalid``, which
    the PostgreSQL restore reports as its own."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"restore error: {code}")


def _validated_boundary(value: object) -> tuple[AuditChainHead, ...]:
    if not isinstance(value, list):
        raise RestoreError("manifest_invalid")
    boundary: list[AuditChainHead] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise RestoreError("manifest_invalid")
        chain_kind = entry.get("chain_kind")
        chain_identity = entry.get("chain_identity")
        sequence = entry.get("sequence")
        head_digest = entry.get("head_digest")
        if (
            type(chain_kind) is not str
            or type(chain_identity) is not str
            or type(sequence) is not int
            or sequence < 0
            or not _hex_digest(head_digest)
        ):
            raise RestoreError("manifest_invalid")
        boundary.append(
            AuditChainHead(
                chain_kind=chain_kind,
                chain_identity=chain_identity,
                sequence=sequence,
                head_digest=head_digest,
            )
        )
    return tuple(boundary)


def _hex_digest(value: object) -> TypeGuard[str]:
    return (
        type(value) is str
        and len(value) == _SHA256_HEX
        and all(character in "0123456789abcdef" for character in value)
    )
