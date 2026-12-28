# The nightly dreaming report

Cairn can count, once a day, what could be tidied in its store: long facts
without statements, near duplicates and progress notes that pile up on one
subject. It only counts. It changes no
fact and no search result, and it calls no provider.

The report is off unless you turn it on.

## Turn it on

Add this block to the instance's `config.yaml` and restart Cairn:

```yaml
dreaming:
  report: true
  at: "03:00"
```

| Setting | Default | Meaning |
|---|---|---|
| `report` | `false` | Whether the report runs |
| `at` | `"03:00"` | The time of day in UTC, 24-hour, in quotation marks |

Cairn refuses to start with a malformed time. The refusal names the setting.

The time is always UTC, so on a local clock it moves with summer time: 02:00 UTC
is 03:00 in Zurich in winter and 04:00 in summer. A report's date is the UTC
date. If Cairn is not running at the hour, that day has no report.

To turn it off, set `report: false` or remove the block, and restart. A release
before v3.7.0 does not know the block and refuses to start with it: remove it
before going back to one.

## Read it

Each run writes one file, `dreaming/report-YYYY-MM-DD.json`, in the data
directory (`paths.data`; `/var/lib/cairn` in the container). The directory has to
exist and Cairn has to be able to write there, as it can in the container. The
newest 30 reports are kept; if an old one cannot be deleted, it stays until a
later night can. In a
[Compose deployment](compose-deployment.md#step-10-day-to-day), with its helpers
loaded:

```bash
compose exec -T cairn sh -c 'cat "$(ls /var/lib/cairn/dreaming/report-*.json | tail -n 1)"'
```

A file holds numbers and the principal IDs of the facts' writers. It never
holds a fact's text, subject, scope or ID. The files are not part of a backup,
and nothing depends on them: you may delete them.

The log has one line for each run. `dreaming_report_completed` carries the
figures for the whole store and the time taken. `dreaming_report_failed`
carries the kind of error, and the next night tries again. A run that has
taken more than five minutes when its file is ready to be put in place, or
earlier, stops and is logged as `DreamingTimeout`. One that finds more than
16 MiB of fact text is logged as `DreamingTooLarge`. One that a stopping server
ends leaves neither a file nor a line.

## What the figures mean

`periods` has the same figures three times: for the whole store (`all`) and
for facts recorded in the last 30 and 7 days. Only live facts count: not
superseded, not invalidated and within their validity.

| Figure | Counts |
|---|---|
| `facts` | Live facts |
| `unreadable` | Those whose text is not valid UTF-8. `cairn verify` names them |
| `long` | Those of 400 bytes or more |
| `long_without_statements` | Long ones that have no statements, neither from `cairn derive-descriptors` nor from [the nightly step](dreaming-statements.md) |
| `duplicates_same_writer` | Facts with an earlier near duplicate in the same scope by the same writer. Recall already folds these near the top of its results, except promoted facts |
| `duplicates_other_writer` | The same, but only by another writer. Recall shows both |
| `progress_groups` | Groups of three or more facts in one scope that name the same issue or PR number first and have a status word such as "open", "next" or "merged" in their first 400 characters |
| `progress_facts` | Facts of the period in those groups |
| `largest_progress_group` | Facts in the largest of those groups, whenever recorded |
| `possibly_outdated` | Facts in those groups that are not the newest of their group and have no `valid_to` |
| `writers` | For each writer: facts, long ones, and those that the writer gave no subject or no questions. Ones that `cairn derive-descriptors` added later do not count |

The report does not say which facts the search index lacks. Cairn looks for those
at every start, unless `delivery.repair_cap` is 0, and `cairn repair-index --dry-run` counts them: see
[Rebuild and targeted repair](semantic-fact-search.md#rebuild-and-targeted-repair-i-99).

The progress figures come from a simple rule that reads English status words
only. Take them as candidates to look at. Two projects that number their
issues alike and share a scope can end up in one group.
