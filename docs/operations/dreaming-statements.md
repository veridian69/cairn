# Statements for new facts, written at night

Cairn's search finds a long fact more reliably once the fact has
[statements](postgres-store.md#statement-vectors): short sentences that
each stand alone. `cairn derive-descriptors` writes them with the server
stopped. With the block below, the running server writes them itself, once a
night, for the long facts recorded since the night before.

To do that it sends the text of those facts to a language model. It is off
unless you turn it on, and the block is your approval: it names the provider
and the most that may be sent.

## What is sent, and to whom

- Each request holds one fact's text and a fixed instruction. Nothing else of
  the store is sent.
- It goes to the provider in the `descriptor_provider` block, the one `cairn
  derive-descriptors` uses, with that block's model and credential.
- Only facts classified `public` or `internal` are sent. A `restricted` fact
  never is.
- Only live facts of 400 bytes or more that have no statements yet are sent.
  A fact is checked again just before its text goes out, so one that was
  invalidated or ran out during the night is not sent.
- The statements go to your embedding provider afterwards, as the facts'
  own text already does.

The answer is checked as the offline command checks it. A statement with an
identifier the fact does not hold, such as a version, a path or an issue
number, is dropped. A secret in a statement that would be kept refuses the
whole answer. Each kept row has its audit event. The check does not prove
that a statement is true: a model can still add a plain word or number the
fact does not have. The rows are
permanent: see
[Undo](semantic-fact-search.md#derived-descriptors-cairn-derive-descriptors).

## Turn it on

You need `semantic.statement_vectors: true` and a `descriptor_provider` block
first: see [Statement vectors](postgres-store.md#statement-vectors).
Back up the store before the first night: the rows are permanent. Then add
this to the instance's `config.yaml` and restart Cairn:

```yaml
dreaming:
  at: "02:00"
  statements:
    realm: <realm>
    principal: <principal-uuid>
    send_to: models.example.org
    nightly_requests: 24
    monthly_requests: 300
```

| Setting | Default | Meaning |
|---|---|---|
| `at` | `"03:00"` | The time of day in UTC, shared with [the nightly report](dreaming-report.md) |
| `realm` | none | The realm whose facts get statements |
| `principal` | none | An existing principal. The rows and their audit events name it |
| `send_to` | none | The provider's host, as in `descriptor_provider.base_url`, without port |
| `nightly_requests` | `24` | The most requests one night sends |
| `monthly_requests` | none | The most requests a calendar month sends, in UTC. A night stops when its month ends |

Cairn refuses to start if `send_to` is not the provider's host, if there is
no `descriptor_provider` block or if statement vectors are off. The refusal
names the setting. The block works with or without `report: true`.

One request is one fact. As a guide to the cost, a fact of 2,000 bytes is
about 800 tokens in and 400 out with the instruction, so 300 requests a month
are about 360,000 tokens. Multiply by your provider's prices.

The server must be allowed to write the rows, and on a store that this
release serves it is. If nights are logged as failed with `DeriveError`,
check first that the realm and principal exist and that the provider's
credential and CA files can be read. If they can, the permission may be
missing: `cairn store migrate` grants it again.

## What a night does

It starts with the facts of the last seven days, oldest first, and goes on
each night from where it stopped. A fact whose answer was refused is not
asked about again by the server, and neither are older facts: `cairn
derive-descriptors` covers both, and `long_without_statements` in
[the nightly report](dreaming-report.md) counts what is left.

A fact whose validity starts later than its night is passed over, like a
refused one, and left to the offline command.

A fact recorded in the last 15 minutes before the run waits for the next
night. A write that takes longer than that to finish can be passed over for
good; it too is left to the offline command.

The night stops at `nightly_requests`, at the month's ceiling, at the end of
the month, or when the provider fails. After a provider failure the next
night starts with the same fact. If the request for that fact fails again, the
server passes it: a provider can refuse one fact for ever, for its length or
its content. A provider that cannot be reached at all passes no fact.

A stopping server waits for the request in hand, 30 seconds at most.

Each fact that got statements is queued for the search index in the same
step. Delivery embeds its statements at its next pass
(`delivery.interval_seconds`), and they count in recall from then on. No
restart and no `repair-index` is needed.

## Read what it did

The log has one line a night. `dreaming_statements_completed` carries these
figures:

| Figure | Counts |
|---|---|
| `candidates` | Facts chosen for the night |
| `requests` | Requests that left the server |
| `described` | Facts that got statements |
| `refused` | Answers that were not kept, and facts that were no longer live or whose text could not be read |
| `month_requests` | Requests sent this month so far |
| `month_ceiling_reached` | 1 if the month's ceiling stopped the night before it began |

`dreaming_statements_failed` with an `adapter_code` is a provider failure;
it carries the same figures for what was done before it. With an
`exception_type` it is anything else, without figures: the count in the
state file then covers the whole night. No line holds a fact's text, its ID or a statement.

A server that is stopping ends the night without a line.

## The state file

`dreaming/statements-state.json` in the data directory holds the month's
count, the place the next night starts from (a time and a fact ID) and the
ID of the fact a provider failure stopped on. It is not part of a backup.

- If it is lost, the month's count starts at zero and the next night goes
  back seven days. Facts that have statements are not asked about again.
- A night with nothing to ask about writes no file.
- The count is written before a night sends anything, as if the whole night
  were used, and corrected when the night ends. A server that is killed
  during the night, or loses the store to another server, leaves the count
  too high. Only the gap under [Limits](#limits) can leave it too low.
- A clock set back into an earlier month does not start a new count.
- A file Cairn cannot read fails every night until you remove it.

## Limits

Every check here comes before the thing it guards, and something can change
in between.

After its last checks the server still has to connect to the provider before
a fact's text leaves. That is normally an instant and at most the 30 seconds
a request may take. In that time:

- A fact that is invalidated or runs out is still sent.
- A request that starts as the month ends is sent in the new month and counts
  to the month that ended.
- A server that loses the store to another server still sends that one
  request. It writes nothing afterwards.

The state file is written twice a night, before the first request and at the
end. Each time the server looks at its lease with the file ready and only its
renaming left. If another server takes over the store and writes its own
count in the instant between that look and the renaming, its count is
replaced.

## Turn it off

Remove the `statements` block and restart. The rows written stay, and so do
their vectors. A release before v3.7.0 does not know the block and refuses
to start with it.
