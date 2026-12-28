# Semantic fact search

Semantic search is served from PostgreSQL. With the `store:` block and
`semantic:` set, `PostgresIndex` (`src/cairn/projection/pg_index.py`) keeps
each fact's vectors in the catalogue's own database: one state row with the
pooled body vector in `cairn_index.fact_state`, and one row per distinct
clause unit in `cairn_index.fact_chunk`, keyed by fact id. Neither holds a
second authoritative fact body. The catalogue still decides authority,
corrections, visibility and final ranking; the frozen v1 contract and
`IndexAdapter` are unchanged. Configuration, the embedding drift check,
question vectors and statement vectors are in [Cairn on PostgreSQL](postgres-store.md).

A configuration without `store:` is refused (`store_required`). Cairn v3.0.0
removed Graphiti and FalkorDB, the index a SQLite catalogue used to have.
A configuration with a `graphiti:` block is refused at load (`graphiti_removed`).

The pinned provider model, its retirement date and the procedure for
changing it are in [pinned-models.md](pinned-models.md).

## Representation

A body is split, without overlap, normalisation or special-token handling,
at the longest Unicode-scalar prefix within the recipe's input limit (2048
UTF-8 bytes by default). Each chunk's vector is L2-normalised; its UTF-8
byte length weights a float64 mean, and the pooled vector is L2-normalised
and quantised to float32. Clause units (`cairn.fact-local-vector/v5`) cover
every byte of the body in non-overlapping units, split at punctuation,
whitespace and Unicode-scalar boundaries. Every
provider batch is validated before anything is written, and a fact's rows
are replaced in one transaction.

Semantic search is eventually consistent and never switched off by a fact:
a fact without rows, or whose rows belong to another embedding identity, is
simply not scored until delivery writes them. A fact that cannot be indexed is
retried in turn with the others and does not hold up newer facts; while new
facts arrive faster than they are delivered, its retries wait.

## Graded memory recall

Memory `recall`, `recall-page` and `suggest` rank admitted facts that
pass the trust filter, and for the two recalls the author filter, with `fused/v2` when PostgreSQL's staged semantic source answered (it
supplies pooled whole-body grades; an answer holding none is still
`fused/v2`, its vector list scoring nothing) and with `fused/v1` otherwise
(`cairn.authority.recall_pipeline`). Each fuses up to
three lists, each keeping ranks up to 256 (facts sharing a rank are kept
together). `fused/v1` uses reciprocal rank fusion, k 60 and equal weights.
`fused/v2` uses a convex combination of each list's score over its best:
shared identifier keys, BM25, and the pooled whole-body grade, weighted
identifiers 0, words 3, vectors 2. On PostgreSQL, `fused/v2` also reads the
descriptors (author and derived alike, of `descriptors/v1` only among the
derived recipes) of the facts the caller may read:
their identifiers join the identifier keys, and their subjects and
questions join the fact's body-words document, so BM25 reads body and
descriptors as one text with statistics over every allowed fact. Three
independent conditions change the full policy string, which `suggest` returns
(`recall` and `recall-page` name the family and the lists only): when the query has a
content token and some allowed fact has a descriptor subject or question,
it names body words "over body and descriptors" and a descriptor-words
list that orders nothing and confers no eligibility of its own (the label is
kept for clients' closed policy check); when the query has an
identifier and some allowed fact has descriptor identifiers, it names the
identifier list "identifiers (body and descriptors)"; and when
`semantic.statement_vectors` is on, it names the body vectors "(pooled cosine,
the best 512 raised half-way to their best statement, depth 256)" where it otherwise says
"(pooled cosine, depth 256)". No other path reads
descriptors or statement vectors. Question vectors are
written when `semantic.question_vectors` is on, but ranking does not read them.

With `semantic.statement_vectors` on, `fused/v2` raises the best pooled grades.
It takes the request's best 512 facts by plain pooled grade among those the
caller may read, shared equally among its partitions, and reads the statement
vectors of those facts alone. The partitions are the scopes searched (the
requested one and each of its ancestors) that hold at least one such fact with
a current vector: each gives its best 512 / n facts, n being their number,
rounded down, in the order the choice of the best 256 uses. One partition gives
512, two give 256 each and 17, the most, 30 each. What a partition with fewer
facts leaves goes to no other. For such a
fact with pooled grade p whose best statement has the grade s, on the same
scale ((1 + cosine) / 2), the grade becomes p + (s - p) / 2 when s is above p,
and stays p otherwise or when the fact has no current statement vector. A fact
outside the 512 is never raised, so no statement brings it into the best 256.
The limit bounds the scoring of statement vectors, however many scopes a recall searches. The
raised grade then stands wherever this section says pooled grade: in the choice
of the best 256, in the membership that gives and in the vector score. Clause
grades and the word side do not change. The rule applies only with the setting
on; with it off no statement vector is read and ranking uses the plain pooled
grade again, with nothing to rebuild. `retrieve` always uses the plain grade.
A statement is written by a model and no recall shows it, so one that does not
fit its fact could lift that fact for unrelated queries. Only a fact already
among the 512 can gain, and it can gain at most the
vectors' share of the fused score, 0.4 of 1, whenever some fact scores on
words, and so cannot lift a fact that scores nothing on words above the fact
that is best on them. When no fact scores on words, the vectors decide alone.
Other facts can lose as well: the vector score is scaled between the lowest
and the best grade of the list, so raising one fact's grade can lower
other facts' vector scores, and a fact raised into the 256 pushes the last
one out.

`fused/v2` keeps two vector lists apart.
The body-vector list's 256 places (clause-graded facts and pooled members)
decide membership and eligibility. Scoring uses the 256 best pooled
whole-body grades among the facts the caller may read, chosen by grade
quantised to millionths, then newest, then identity: a fact's vector score
is its pooled grade less the lowest retained grade, over the best less that
lowest grade. With fewer than 256 pooled grades the lowest retained one is
the floor and scores 0; when every retained grade is equal, each scores in
full.
Identifiers are active when the query has one; body words when it has a
content token, by BM25 (k1 1.2, b 0.4) when semantic evidence is present and
by the count of shared content tokens without it; body vectors when semantic
evidence is present, by quantised grade, ungraded members sharing the next
rank if it is within 256. Ties go to the newer fact, then the fact UUID. With
`relevant_only` a fact is eligible if it shares an identifier with the query, is
a graded fact or member of the semantic evidence (on PostgreSQL, only if it
holds one of the body-vector list's 256 places), or shares a word. On
fused/v2 that is a content token held by at most 20 percent of the facts the
caller may read that pass `trust_filters` and `source_principal_ids`, or by at
most 50 of them when that
is more, counted once per fact over body and descriptors; on fused/v1 any raw word when a grading source answered,
otherwise a content token. Raw words and content
tokens are defined in `cairn.authority.lexical`; content tokens drop common
words and fold endings. The filter is therefore broad: the ranking and the
byte budget decide what a caller sees. Admission/currentness precedes eligible-body binding
and final ranking/budget accounting. Scores are advice, not authority.
Enabled source/envelope/coverage failure discards all semantic advice, drops
the body-vectors list, appends `semantic-unavailable` to the full policy and sets
`semantic_degraded: true`. There is no legacy-search/provider retry. Healthy
empty evidence is not degraded. To see whether embedding drift is the cause, ask
`diagnose` with `include_embedding_drift` true
([In diagnose](postgres-store.md#in-diagnose)). Existing byte budgets and whole-body disclosure
remain unchanged; this policy is not a quality or capacity guarantee.
The client checks `suggest` policies against a closed set, so an older client
refuses `fused/v2`. Upgrade in the order the
[client guide](../clients.md#upgrade-order-for-memory-predecessors) gives:
clients first only between builds serving the same memory surface version;
across the move to `/memory/v2` clients cannot go first.

## Rebuild and targeted repair (I-99)

The index is derived state. There is no automatic migration: a change of
embedding space needs a rebuild, which on PostgreSQL stages durable work
under the instance lease, with the server stopped, and leaves the embedding
to the serving instance's delivery worker:

```sh
cairn rebuild-index --config /etc/cairn/config.yaml
```

It queues a `fact-rebuild` row for every fact, including invalidated ones,
and clears the index.

A fact can still end up torn (its rows missing or defective) or absent
with no outbox row left to retry it. Both are repaired without a full
rebuild:

- At startup the delivery loop audits every catalogue partition and enqueues
  a `fact-rebuild` row for each fact that is torn or missing and has no row
  yet, if there are at most `delivery.repair_cap` of them (default 50; 0
  disables it). The normal deliverer then re-projects them. Search stays on
  throughout.
- Above the cap it enqueues nothing and logs `projection_repair_over_cap`
  (`remaining` = facts owed). It logs `projection_repair_enqueued` when it
  writes rows. If the audit itself fails it logs `projection_repair_failed`
  and retries before the next pass.
- An operator can run the same audit uncapped, with Cairn stopped. It only
  queues rows; the serving instance embeds them:

```sh
cairn repair-index --config /etc/cairn/config.yaml --dry-run   # report only
cairn repair-index --config /etc/cairn/config.yaml
```

  A dry run reports `status: partial` when it finds work. `affected`
  counts every fact the audit found torn or missing; `targets` only those
  it would give a new row, since a fact that already has a row is repaired
  by that row.
- `projection_repair_unrepairable` (`failed` = count) means some defective
  entry matches no catalogue fact. A row cannot name it, so use
  `rebuild-index`.

Re-projection calls the embedding provider for each fact it repairs.

## Derived descriptors (`cairn derive-descriptors`)

Most facts are written without `questions`, `subject` or `identifiers`.
`cairn derive-descriptors` is an offline operator pass that asks a
text-generation model to write them for facts that have none, and stores the
result as derived descriptors (`cairn.fact_derived_descriptors`), kept apart
from what authors wrote. It never runs in the write path. This pass is the one
way Cairn sends memory text to a model for generation. Besides the command, a
server whose configuration has a `dreaming.statements` block runs it for
`statements/v1` once a night: see
[Statements for new facts, written at night](dreaming-statements.md).

`--recipe` says what a run derives. It is required and has no default,
because a run's rows are permanent:

- `descriptors/v1` writes the search keys above.
- `statements/v1` rewrites each long fact as short statements that each stand
  alone (see Statements below). They are stored, verified and, with
  `semantic.statement_vectors` on, embedded and used by recall's ranking.

What follows holds for both recipes unless it names one.

Derived descriptors are read as author descriptors are: on PostgreSQL's
`fused/v2` path, the rows of `descriptors/v1` take part in
ranking beside the author's ([Graded memory recall](#graded-memory-recall)),
so they change which facts count as relevant and in what order. Rows of any
other recipe do not. Unlike author descriptors,
which `history` lists, they are never disclosed: neither recall nor
`history` shows them. The provider controls the subject and question text of
every fact it answers, so a misleading fact body or a misleading provider can
add search terms that no reader can see; once written, the rows are
permanent (see Undo). The pass sends the fact's body alone, which every
reader of the fact can already read, and keeps only the answer's validated,
screened fields (below).

**Authority.** The command's authority is local ownership of the store, as
for `cairn bootstrap` and `cairn recover`: whoever holds the offline store
login and can take the store's lease may run it. `--principal` names an
existing principal and is recorded as attribution only; no grant is
consulted. Each row's audit event names that principal with no credential
and no grant, which marks it, as bootstrap's and recover's events are
marked, as a local operator action rather than an authenticated request.
Sending `restricted` facts (`--include-restricted`) is likewise an explicit
operator choice.

**Once, after upgrading to the release that adds it.** The pass writes as the
application role, which the release grants INSERT on that table. An existing
database gets the grant when the owner runs

```sh
cairn store migrate --config /etc/cairn/config.yaml --owner-password-file <file>
```

(restore and fresh provisioning apply it too). Without it the
pass refuses with `derived_descriptor_insert_denied` before sending anything.

**Configuration.** The provider is its own block. Every command that loads
the configuration file validates it when it is present and refuses an
invalid one; `cairn store secrets` and `cairn store bootstrap` load no
configuration file and do not. Only this command uses the block.
It must offer the OpenAI-compatible `POST {base_url}/chat/completions` with
a JSON-schema `response_format`, and nothing beyond that. It is reached
directly: proxy variables have no effect on it. The rules are the
`semantic:` block's: `https` (plain `http` only to a loopback address, with
neither file), and both files are names in the credentials directory. The
credential must not be the store's password, nor, unless both providers are
on the same host, the embedding provider's credential, nor one of the files
the guided installer keeps in the credentials directory (`admin.token`,
`curl.conf`, and the captures `bootstrap.json`, `recover.json` and their
numbered retries such as `recover-2.json`), nor hold a Cairn bearer token
(`cairn1.…`). The command looks at these files when it starts, before
anything is sent, and again before each request, and holds what it finds for
the run: each file by content, by device and inode as they were at the start
and are at that request, and the store password also as the command's store
login read it when it started. A symlink, a hard link or a copy of a secret so
held is refused, as is an alias of the password file left behind when that file
is later replaced or removed. Apart from that password, the command knows a secret only by what it
finds at its path on this machine during the run. It cannot detect a copy of
any other version of a rotated embedding key: one replaced before the run
started, one replaced again between two requests, or one that exists only on
another machine.
After rotating a key, check yourself that `credential_file` holds the
descriptor provider's own.

A file with one of the installer's names is refused whatever it holds, a
provider's own key included: rename such a file and change `credential_file` to
match. The legacy `openai-api-key` file is refused by name and by device and
inode only: a copy of that key is accepted, and so is a link to one that was
put there after the start and has since been replaced or removed. If the
command cannot look at one of these files for any reason but that it does not
exist (a permission, a symlink loop, a read error), it refuses every
credential, because it cannot tell what is forbidden. A failure at the start
holds for the run; correct it and run again.

A refused credential, whether for its name, its identity, its content or a
look that failed, stops the run with `provider_key_refused` before the request
that would carry it is sent. The server's embedding client makes the same check of a compatible
provider's `semantic.credential_file` before each request, but of the files as
they are then: between requests it holds only the store password it loaded
([Variant A](compose-deployment.md#variant-a-a-compatible-provider)).

```yaml
descriptor_provider:
  base_url: https://models.example.org/v1
  model: <model id>
  credential_file: descriptor-provider-key   # optional
  tls_ca_file: descriptor-provider-ca.pem    # optional
```

**What leaves the instance.** For each selected fact, one request whose user
message is the fact's body and nothing else (no scope, metadata, evidence or
other fact), with the recipe's fixed prompt and schema. Facts classified
`public` and `internal` are sent; `restricted` facts are skipped unless the
operator adds `--include-restricted`. A body is sent only when `--send-to`
names the configured provider's host: the host alone, without the port,
compared without regard to case, an IPv6 literal given without brackets.
For comparison: the embedding path (`semantic:` with a compatible provider)
already sends every fact's body to its provider, whatever its
classification.

**What is selected.** Facts of `--realm` with no derived row of the recipe
and no invalidation, in `fact_id` order,
cut to `--limit`, then to `--max-requests` (required). `descriptors/v1` also
skips a fact with an author descriptor. `statements/v1` does not, but skips a
fact whose body is shorter than 400 UTF-8 bytes. One request per fact,
never retried within a run. Each request has one wall-clock deadline of
`--timeout` seconds (default 60, at most 300) from resolving the provider's
host name to the last byte of the answer: name resolution, every address
tried, the TLS handshake, sending the request and reading the answer all
share it. A resolver that has not answered when the deadline passes is
abandoned, not waited for. The run stops with a partial report on stdout
(`status: partial`, `stopped` names the code, exit 4) on a transport or
credential failure, a deadline passed, any HTTP status other than success
(an HTTP 400 included, since no structured signal common to compatible
providers says a 400 concerns one fact alone, while a wrong model or schema
answers 400 to every fact), or an answer that is not `application/json`, or
claims to be and is not JSON, is encoded (compressed) or exceeds the size cap.
A first Ctrl-C (SIGINT) lets
the fact in hand finish and stops before the next, with a partial report
(`stopped: interrupted`, exit 4). Two cases end without a report: a second
Ctrl-C ends the run at once, and a lease lost while the run holds it
(checked before each request and each write) stops it before the next body
is sent or the answer in hand is written. Each prints an error on stderr
(`derive_interrupted`, or the lease's code such as `data_unavailable`) and
exits 3; what was written before stays. A rerun skips what is already
described, so a run stopped either way resumes where it
stopped. Refusals are not stored, so a fact whose answer was refused is
asked again by every later run, bounded like every request by
`--max-requests`; the report cannot count such facts separately. Because
selection is in `fact_id` order, facts refused again and again early in that
order can use up a small `--max-requests` on every run and keep later facts
waiting: raise `--max-requests` or use `--limit` with that in mind.
`requests` in the report counts only requests that left the instance: those
of which at least one byte was written to the connection. A call that failed
before that (the host name not resolved, every connect refused or timed out,
the TLS handshake failed, the credential refused) is not counted.

**What is stored.** This paragraph describes `descriptors/v1`; what it says
of refusals, the audit event and `cairn verify` holds for every recipe. An
answer is kept only if, after the recipe trims list
items that break a rule (and repeats after casefolding), its subject holds no
control character or direction override (a question or identifier that holds
one is trimmed; `cairn verify` still accepts a row stored before this rule), it is a
legal descriptor under the same limits as an author's (subject up to 160
bytes, up to five questions of 8 to 200 bytes, up to 16 identifiers of up to 128
bytes, 2048 bytes in all) and every field passes the same secret screen
(`cairn.secret/v2`). The trim also drops every identifier the body does not
support. A derived identifier joins the identifier keys ranking matches
exactly, and nobody sees it, so it is kept only if every lookup key ranking
would derive from it (dotted versions, hashes, numbered references, dates,
compounds) is a key ranking derives from the body itself: `PR 123456` is not
supported by a body that says `PR 1234567`, nor `2.0.1` by `v2.0.10`, nor
`db1.example.com` by `xdb1.example.com`. An identifier with no such key is
kept only if it is a whole word of the body of at least two characters with
a letter. The subject and questions are free text, as an author's are.
`trimmed_identifiers` in the report counts the identifiers so dropped from
stored answers. The subject and total size are never repaired. A refused or
malformed answer is counted by a closed code in `refusals` and not stored.
Each kept answer is one row under the recipe and
`--principal`, written in its own transaction with one audit event
(`derive-descriptors`, the fact, and a digest binding fact, recipe,
principal and bytes). `cairn verify` accepts a derived row only of a known
recipe and with exactly one such event, at the realm's root scope, naming
the row's principal. Derived questions are never embedded, whatever
`semantic.question_vectors` says, and the coverage audit and `repair-index`
expect question rows for author questions only.

**Statements (`statements/v1`).** A long fact often says several things. This
recipe asks the model to rewrite its body as short statements, each naming
its subject in full, and stores them beside the unchanged fact. The server
embeds them only while `semantic.statement_vectors` is on (below). Ranking takes
no word or identifier from them, so a run changes no answer while the setting is
off. With it on, recall uses their vectors. No answer shows them. The
limits of a row are 1 to 16 statements of 8
to 400 UTF-8 bytes each, each with a letter or digit (a blank Hangul filler does not count), distinct after
casefolding, with no control character or direction override, and 8192
bytes in all. The trim drops a
statement that breaks a rule or repeats an earlier one, then every statement
with a lookup key (as above: versions, hashes, numbered references, dates,
compounds) that ranking does not derive from the body itself, then those past
the sixteenth, then the last while the whole is too large.
`trimmed_statements` in the report counts, over stored answers, the
statements dropped for such a key. An answer with no statement left is
refused as `answer_empty`. Every statement passes the same secret screen. The
trim compares keys, not meaning: a statement that misstates the fact in
ordinary words is stored. `cairn verify` holds each row to its own recipe's
rule, so a descriptor under `statements/v1`, or the reverse, is a finding.

**The model that writes them matters.** The trim compares keys, not meaning,
and how much statements help recall depends on the model. One measurement, on
one store of about 3,900 facts with 132 queries: against no statement
vectors, nDCG@10 rose by 0.021 with statements from a larger model and by
0.016 with those from a smaller model of the same provider, both asked for
few statements as this recipe does. With an earlier wording that did not ask
for few, the figures were 0.019 and 0.012, and the smaller model wrote ten
statements a fact instead of seven. The intervals of these figures overlap:
they show a tendency, not a ranking, and say nothing about other models. The
rows are permanent, so choose the model before the first run.

**Statement vectors (`semantic.statement_vectors`, default `false`).** With
the setting on, delivery embeds each statement of a fact on its own, as a
document, and stores one vector per statement in `cairn_index.fact_question`
under the source `statements/v1`, beside the fact's body vectors. Recall,
`recall-page` and `suggest` then raise the vector grades of the request's best
512 facts, shared equally among its partitions, half-way to that of their best
statement ([Graded memory recall](#graded-memory-recall)). Facts
without statement vectors keep their plain grade, so the setting can go on
before all of them are embedded. Turning it off returns ranking to the plain
grade at the next start. It is
independent of `semantic.question_vectors`; the rules the two share are in
[Cairn on PostgreSQL](postgres-store.md#statement-vectors). The derivation
runs with the server stopped and queues nothing, so facts already indexed
get their statement vectors through `repair-index`:

1. Back up the store: the statements rows are permanent (see Undo).
2. Stop the server and run `cairn derive-descriptors` with `--recipe
   statements/v1`: the two commands after this list, the dry run first.
3. Set `statement_vectors: true` under `semantic:`. This changes the policy
   string of `suggest`, so upgrade its clients first
   ([client guide](../clients.md#upgrade-order-for-memory-predecessors)).
4. Run `cairn repair-index --dry-run` to see the count, then `cairn
   repair-index`. It queues every fact whose statements lack current vectors,
   without a cap. The start-up repair does the same only within
   `delivery.repair_cap` (default 50 facts).
5. Start the server. Delivery embeds the statements; a body whose vectors are
   current is not sent again.

The commands of step 2:

```sh
cairn derive-descriptors --config /etc/cairn/config.yaml \
  --recipe statements/v1 \
  --realm <realm> --principal <principal-uuid> --dry-run
cairn derive-descriptors --config /etc/cairn/config.yaml \
  --recipe statements/v1 \
  --realm <realm> --principal <principal-uuid> \
  --send-to models.example.org --max-requests 500
```

The embedding cost is one embedded text per statement, so at most 16 texts and 6,400
bytes (without the configured prefix) for a fact. At the default batch limits
that is one embedding request for each fact with statements; lower limits, or
a model whose native vectors are very wide, can split it. After a later
run of step 2, repeat steps 4 and 5. These vectors hold statements of the
facts, so the embedding provider receives the statements as it already
receives the bodies.

**Running the command.** Whatever the recipe, the command takes the store's
lease, so stop the server first, as for
`repair-index`. It prints counts only: no body, descriptor or credential is
printed or logged. The commands for `descriptors/v1`, which write search keys
and no statements (those for `statements/v1` are under Statement vectors
above):

```sh
cairn derive-descriptors --config /etc/cairn/config.yaml \
  --recipe descriptors/v1 \
  --realm <realm> --principal <principal-uuid> --dry-run
cairn derive-descriptors --config /etc/cairn/config.yaml \
  --recipe descriptors/v1 \
  --realm <realm> --principal <principal-uuid> \
  --send-to models.example.org --max-requests 500
```

**Estimating the cost.** The dry run sends nothing and needs no provider
block. It prints `candidates`, `restricted_skipped`, `requests` (what a run
with the same flags would send), `estimated_input_tokens` (request bytes over
four plus 1024 framing tokens a request) and `max_output_tokens` (the
requests times the recipe's cap: 4096 for `descriptors/v1`, 8192 for
`statements/v1`). Multiply by the provider's prices:
the second figure is a ceiling. The answer itself is a few hundred tokens, but
a reasoning model also spends this cap on hidden reasoning, often 1,000 tokens
or more; an answer that reaches the cap is refused as `answer_incomplete`.

**Undo.** Derived descriptors are immutable rows, as author descriptors are:
the catalogue refuses UPDATE, DELETE and TRUNCATE on the table, and a backup
carries them. There is no command that removes them, and no switch that stops
the rows of `descriptors/v1` taking part in ranking: once written, they are
permanent input to it,
and restoring the backup taken before the run is the only undo. Take a
backup before the first run of each recipe, and try a small `--max-requests`
first.

Rows of `statements/v1` are as permanent, and they also bind the store to
releases that know the recipe. An earlier release does not, so its
verifier refuses the store (`custody_value_invalid`), in `cairn verify` and
wherever else that release verifies the whole store: its server does not
start, and its `cairn restore` refuses a bundle that holds such rows. To go back to an earlier release after a
statements run, restore the backup taken before that run; what was written
since is lost.
