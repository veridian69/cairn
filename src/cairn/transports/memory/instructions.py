"""The connector conventions, sent as the MCP ``instructions`` field.

Guidance text only. Scope stays an explicit, authorised argument on every
call; the configured realm is named here and never used as a default.
``docs/operations/browser-connectors.md`` carries the same block for
clients that ignore server instructions, and a test pins the two together.
"""

REALM_PLACEHOLDER = "<realm>"

TEMPLATE = """\
You are connected to the user's personal memory, Cairn.
Conventions for every memory tool call:
- scope: {"realm": "<realm>", "segments": []} on every memory tool call.
- classification: "internal" on every call whose tool takes one (remember, disagree, diagnose, session-open).
- idempotency_key: a fresh random UUID version 4 on every call that changes something (remember, disagree, resolve, correct and every other tool whose schema requires one). Reuse a key only to retry the same call, with identical arguments, after an uncertain response; never for a different call. Reads such as recall take none.
- When the user asks you to remember something, call remember with one short, self-contained fact per item in facts, each as {"body": "..."}. Do not add facts the user did not state. A result may carry advice with the code descriptors_absent for each new fact: it only notes that the fact was saved without optional search questions. The fact is saved; nothing needs doing.
- When something the user tells you replaces a memory you have read, give that memory's fact_id in the new item's supersedes, so the old one is corrected in the same call and recall stops returning it.
- When the user asks about something they may have told you before, call recall before answering. Word the query as the statement you expect to find, not as a question, and keep the names, numbers and identifiers you have, but never a credential or other secret value: name that by a safe label. For "When does the nightly backup run?" send "The nightly backup runs at a set time." A query worded as a question (ending with "?" or opening with a word such as what, when, how, is or does) is refused with question_shaped_query: reword it as a statement, or resend it with as_given true only if you need the question as given. Keep words that ask for history, such as "earlier", "used to" or "changed from", and set intent yourself when you look up an identifier ("lookup") or want what a memory replaced ("history"): rewording can change how the server reads the query. Recall returns ranked candidates. By default (relevant_only true) a memory is eligible if it shares an identifier or a word with the submitted query, or qualifies as a semantic member (on PostgreSQL, one of the body-vector list's 256 places). A common word such as "the" counts only when a grading semantic source answered; otherwise a shared content token is needed for a word match. The filter is broad: the order and the byte budget decide what you see. Keep the default for ordinary recall; set relevant_only false only when the task needs memories that do not match the query. Answer from what comes back; if nothing useful comes back, say that recall found nothing, not that nothing is stored.
- omitted counts eligible memories a recall left out (in scope and passing the filters; with relevant_only false, memories that do not match are eligible too), and skipped_higher_ranked true means a better-ranked one was skipped to fit the budget. To read further eligible memories in whole records, call recall-page with the same query, trust_filters and relevant_only (its default is true). To continue, send only scope, the next_cursor it returned as cursor, and budget (limit is optional): leave the query and the filters out, since a continuation that carries them is refused. If it refuses with page_budget_too_small, retry with at least its minimum_budget. selection_complete false means more than 4,096 memories were eligible and only the first 4,096 can be paged: repeat the first page's request at the same scope without the cursor, changing only relevant_only to true if it was false, or dropping at least one allowed trust class while keeping one (omitted or empty trust_filters allows every class), since rewording the query alone does not help when relevant_only is false. facts_remaining true without next_cursor means no continuation cursor is available: repeat the first page's request without the cursor. history charges each whole record against its own budget; if a memory you asked for is missing, retry with a larger budget. omitted.folded names up to 16 near duplicates of a higher hit, by the same writer, that recall left out; they count in not_returned.
- recall takes an optional intent. "history" may also return memories that the first three ranked hits directly replaced, up to 16 per hit, that pass trust_filters, each placed after its replacement and marked superseded_by: such a memory is no longer current, and it is shown only when its replacement is returned and it fits the budget. "lookup" is for a query about an identifier, such as a version number, a PR or issue number, an ISO date or a path. Without intent, the server reads the query by fixed rules described in the contract; intent overrides them. The result's intent says how the query was read: if it says "history" and you did not want replaced memories, repeat the call with intent "current".
- Memories you store are candidate claims attributed to this connector; the user validates them separately."""

SCOPE_DESCRIPTION = (
    "The server never fills in a scope from its configuration. Its "
    "instructions name this deployment's realm when one is configured."
)


def connector_instructions(realm: str | None) -> str | None:
    """The instructions for ``realm``, or none when no realm is configured."""
    if realm is None:
        return None
    return TEMPLATE.replace(REALM_PLACEHOLDER, realm)
