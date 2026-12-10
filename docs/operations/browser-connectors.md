# Browser connectors

claude.ai and ChatGPT reach Cairn through the edge mapper described in
[the edge runbook](cairn-edge.md). Each connector gets its own Cairn
principal, so its writes are attributable in the audit chain.

In the URLs below, replace `<cairn-host>` with the public hostname your
tunnel serves Cairn on.

## Cloudflare prerequisites

Make these changes in your own Cloudflare account before creating either
connector.

If existing relays still reach Cairn through `/mcp` with service tokens, cover
only `/chatgpt/mcp` in steps 1 and 5 at first. Move every relay to
`/memory/v2/mcp` (see [the relay guide](cairn-mcp-relay.md)), then add `/mcp`
to the application and its ingress row: the browser-path application and the
edge both refuse service tokens.

1. Access application for the browser paths. Create a self-hosted application
   covering `<cairn-host>/mcp` and `<cairn-host>/chatgpt/mcp`. Its only policy
   includes the single email given as `allowed_email` in `edge.json`, with no
   service-token rule.
2. Managed OAuth on that application, with dynamic client registration
   enabled. Leave `allow_any_on_localhost` and `allow_any_on_loopback` off.
3. Callback allow-list: the application's dynamic client registration
   `allowed_uris` holds the claude.ai and claude.com callbacks, and, once
   created, the ChatGPT callback (see [ChatGPT](#chatgpt)). The list is per
   application, so claude.ai cannot log in unless it is on this application.
4. AUD tag: copy the application's AUD tag into `edge.json` as `audience`.
   `team_domain` is the lowercase `<team>.cloudflareaccess.com` host.
5. Tunnel ingress, in this order, before the existing catch-all:

   | Hostname | Path | Service |
   |----------|------|---------|
   | `<cairn-host>` | `^/mcp$` | `http://127.0.0.1:${CAIRN_EDGE_HOST_PORT}` |
   | `<cairn-host>` | `^/chatgpt/mcp$` | `http://127.0.0.1:${CAIRN_EDGE_HOST_PORT}` |
   | `<cairn-host>` | `^/memory/` | `http://127.0.0.1:${CAIRN_HOST_PORT}` |

   `/memory/` is for service-token clients such as the relay. It sits behind
   an Access application with explicit service-token entries, not the browser
   policy. Substitute the real port values; Cloudflare does not expand them.

## claude.ai

Add a custom connector with the URL `https://<cairn-host>/mcp`. Choose OAuth
and leave the client id empty. The connector hands off to Cloudflare Access,
which signs the user in; the edge then maps the `/mcp` path to the `claude-ai`
principal.

## ChatGPT

ChatGPT registers by dynamic client registration, and Access refuses a
registration whose callback is not already allowed. The callback URI only
exists once the connector does, so the order is loosen, create, then pin:

1. In the browser-path application, temporarily loosen the callback allow-list
   (a wildcard prefix or an empty list, whichever Access accepts for ChatGPT's
   registration).
2. Enable developer mode in ChatGPT, add a connector with the URL
   `https://<cairn-host>/chatgpt/mcp`, and choose OAuth.
3. Copy the callback URI ChatGPT generates for the connector. It has the form
   `https://chatgpt.com/connector/oauth/<callback-id>`.
4. Restrict the allow-list to exactly the claude.ai, claude.com and ChatGPT
   callbacks, removing the loosened entry. Retest ChatGPT login, and confirm a
   callback not on the list is refused.

The edge maps `/chatgpt/mcp` to the `chatgpt` principal.

## Connector instructions

The server sends this exact text as its MCP `instructions`, with `<realm>`
replaced, when its configuration sets `mcp.instructions_realm` to the realm the
connector principals were issued under (`scripts/cutover_principals.py --realm`).
It is guidance only: the edge fills in nothing and the server never defaults a
scope, so callers still supply the arguments each tool requires.
Claude Code, claude.ai and Codex use the server instructions; ChatGPT web does
not, so it needs the text pasted, with `<realm>` replaced. ChatGPT has no
per-connector instructions field: put it in
Settings → Personalization → Custom instructions, or in a Project's instructions
if Cairn is used only there. Without it ChatGPT guesses the scope and is refused.
A test pins this block to the server's text.

```text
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
- Memories you store are candidate claims attributed to this connector; the user validates them separately.
```

## What the browser can and cannot do

A browser connector can write candidate facts and read `internal` memory. It
cannot promote, invalidate or read the audit chain, because neither browser
principal holds `promote`, `invalidate`, `audit-read` or `grant-manage`.

Browser statements are candidates on purpose. The chat model writes the memory
in its own words, so it is a claim of the `claude-ai` or `chatgpt` principal,
not the user's validated word. Giving a browser principal `promote` would let a
hijacked chat session mint validated facts in the user's voice, so the user ratifies
facts separately through their own principal.

## Failures

The edge answers with a status code and no detail: `401` for a missing or
invalid Access assertion, `403` for any identity other than the user's, `404` or
`405` for a wrong path or method (only `POST` is accepted), `503` while the
Access keys are unavailable. See the decision chain in
[the edge runbook](cairn-edge.md#decision-chain).
