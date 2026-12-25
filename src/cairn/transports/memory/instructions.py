"""The connector conventions, sent as the MCP ``instructions`` field.

Guidance text only. Scope stays an explicit, authorised argument on every
call; the configured realm is named here and never used as a default.
``docs/operations/browser-connectors.md`` carries the same block for
clients that ignore server instructions, and a test pins the two together.
"""

REALM_PLACEHOLDER = "<realm>"

TEMPLATE = """\
Always pass scope {"realm": "<realm>", "segments": []}.
Use classification "internal" on tools that take one.
Never send secrets. Name them by a safe label.
Use a fresh UUIDv4 idempotency_key per new write. After an uncertain result, retry with the same key and identical arguments, never a new key.
Call recall before answering about something the user may have told you. Use a statement-shaped query. Set intent to lookup for IDs or history for replaced facts. A miss proves nothing.
Call remember when asked to save: only facts the user stated, one self-contained fact per item. To replace one you read, put supersedes (its ID) and supersede_reason inside the new fact, keep still-valid details and add only what the user stated. An old end does not carry over: set valid_to only if the user stated it."""

SCOPE_DESCRIPTION = "Pass an explicit scope; the server never defaults it."


def connector_instructions(realm: str | None) -> str | None:
    """The instructions for ``realm``, or none when no realm is configured."""
    if realm is None:
        return None
    return TEMPLATE.replace(REALM_PLACEHOLDER, realm)
