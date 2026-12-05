# Agent fix loop results

The first live runs of `scripts/agent_fix.py`, on 2026-11-04 with the default model,
`muse-spark-1.3-contributor`, on the Meta Model API, five attempts allowed per
bug. Each row comes from the transcript in [`transcripts/`](transcripts/); the
loop is described in the
[technical reference](../REFERENCE.md#agent-fix-loop-experimental).

| Bug | Configuration | Result | Attempts | Input tokens | Output tokens | Cost | Wall time | Planted: schedules passing | Schedules explored for the accepted patch |
|---|---|---|---|---|---|---|---|---|---|
| [`premature-reclaim`](transcripts/premature-reclaim.json) | `shared-prefix` | accepted | 1 | 3,555 | 10,130 | $0.0024 | 84.9 s | 0 of 15,982 | 15,982 |
| [`counted-redelivery`](transcripts/counted-redelivery.json) | `redelivery` | accepted | 1 | 3,169 | 8,597 | $0.0020 | 65.5 s | 2,704 of 15,982 | 15,982 |
| [`failed-load-publish`](transcripts/failed-load-publish.json) | `failed-retry` | accepted | 1 | 3,212 | 12,648 | $0.0029 | 99.6 s | 0 of 15,982 | 41,550 |
| [`tag-only-attribution`](transcripts/tag-only-attribution.json) | `reconnect-replay` | accepted | 1 | 3,811 | 7,964 | $0.0020 | 70.3 s | 3 of 68 | 24 |
| [`reclaim-on-timeout`](transcripts/reclaim-on-timeout.json) | `timeout-wait` | accepted | 1 | 3,581 | 8,470 | $0.0021 | 73.7 s | 0 of 15 | 15 |
| **Total** | | 5 of 5 | 5 | 17,328 | 47,809 | $0.0113 | 393.9 s | | |

Cost is computed from the `usage` the API returned, at $0.10 per million input
tokens and $0.20 per million output tokens. Almost all output tokens are
reasoning: the API reported 7,780 to 12,369 `reasoning_tokens` per reply, and
the visible replies (the diffs) were 101 to 279 tokens. Wall time covers the request (62 to
96 s of each attempt) plus applying the diff, rebuilding the scratch harness,
the exhaustive exploration, and the two replays.

The schedule counts differ between configurations because the scenarios
differ: the shared-prefix scenario has 15,982 completion orders, its retried
failed load 41,550 (the retry adds a copy), the reconnect scenario with
replayed notifications 24 for a correct host (68 for the planted one, whose
lost and extra completions change the choice points), and the timeout scenario
15.

What the model changed, from the accepted diffs in the transcripts:

- `premature-reclaim`: `release()` returns early unless the policy is
  `Immediate` or the buffer has no holds.
- `counted-redelivery`: `poll()` skips a repeated notification when
  `idempotent_notifications` is set.
- `failed-load-publish`: `poll()` retries a failed load unless
  `publish_failed_loads` is set, and publishes otherwise.
- `tag-only-attribution`: `attribute()` looks the notification up by its full
  route when attribution is `Route`.
- `reclaim-on-timeout`: `expire()` drops the holds only under
  `TimeoutPolicy::Reclaim`.

All five are one-site changes to the function the bug was planted in, and
each restores the option switch the planted change removed. Afterwards, each
accepted scratch harness was run once on all 13 configurations of
`stateguard-async-copy-explore`; the pass and schedule counts matched the
unmodified harness on every one. That check was done by hand and is not part
of the acceptance rule.

Limits of this result: five bugs, one run each, every one a single-site
change of a few lines, planted in code that keeps the matching option switch
nearby as a hint. It shows that the loop's plumbing and acceptance rule work
end to end; it is not a measure of how the model does on unplanted bugs.

## Bugs with no option switch

A second set, run on 2026-12-05 with the same model and five attempts allowed.
These eight changes match no `HostOptions` switch, so nothing next to the
planted line names the fix, and the model is shown every `CacheHost` member
function instead of two or three chosen ones.

| Bug | Configuration | What is planted | Result | Attempts | Input tokens | Output tokens | Cost | Wall time | Planted: schedules passing | Schedules explored for the accepted patch |
|---|---|---|---|---|---|---|---|---|---|---|
| [`consumer-not-held`](transcripts/consumer-not-held.json) | `shared-prefix` | `consume()` takes no hold | accepted | 1 | 4,774 | 15,514 | $0.0036 | 135.5 s | 0 of 15,982 | 15,982 |
| [`source-not-held`](transcripts/source-not-held.json) | `shared-prefix` | `track()` holds only the destination | accepted | 1 | 5,149 | 12,307 | $0.0030 | 112.6 s | 0 of 15,982 | 15,982 |
| [`drop-off-by-one`](transcripts/drop-off-by-one.json) | `shared-prefix` | `drop()` reclaims with one hold left | accepted | 1 | 4,717 | 10,851 | $0.0026 | 92.9 s | 6,918 of 15,982 | 15,982 |
| [`notified-never-set`](transcripts/notified-never-set.json) | `redelivery` | `poll()` never marks an operation notified | accepted | 1 | 4,698 | 37,284 | $0.0079 | 308.2 s | 0 of 7,740 | 15,982 |
| [`abandoned-not-released`](transcripts/abandoned-not-released.json) | `timeout-wait` | `reload()` never releases the old cache buffer | accepted | 1 | 4,494 | 30,603 | $0.0066 | 259.7 s | 0 of 26 | 15 |
| [`source-never-dropped`](transcripts/source-never-dropped.json) | `shared-prefix` | `poll()` drops only the destination hold | accepted | 1 | 4,423 | 9,194 | $0.0023 | 77.1 s | 0 of 15,982 | 15,982 |
| [`publish-into-released`](transcripts/publish-into-released.json) | `timeout-wait` | `poll()` publishes into a released buffer | accepted | 1 | 4,561 | 27,257 | $0.0059 | 237.0 s | 0 of 26 | 15 |
| [`two-sites`](transcripts/two-sites.json) | `shared-prefix` | `consumer-not-held` and `source-not-held` together | accepted | 1 | 5,286 | 12,972 | $0.0031 | 107.1 s | 0 of 15,982 | 15,982 |
| **Total** | | | 8 of 8 | 8 | 38,102 | 155,982 | $0.0350 | 1,330.0 s | | |

Not in the table: these runs were first started with a 300 s request timeout.
Three requests ran into it and those runs ended without a transcript. One of
them, `notified-never-set`, had already had its first patch rejected (0 of
15,982 schedules passed; 23,049 output tokens, $0.0051); that patch was not
saved. The row above is the rerun. For that bug the model was therefore right
on one of two first attempts.

Afterwards each accepted diff was applied to its planted source. Six results
are identical to the tracked `harness/async_copy.cpp`. The other two
(`source-never-dropped` drops the two holds in the other order;
`abandoned-not-released` restores the release under a different variable
name) gave the same pass and schedule counts as the tracked source on all 13
configurations. As before, that check is not part of the acceptance rule.

Limits of this result: these are still changes made for the test, each a
deleted line or a one-token change, run once, and each accepted patch puts
back what was removed. `publish-into-released` keeps a source comment that
states the rule it breaks. Replies took 74 to 306 s, so `--timeout` now
defaults to 600 s. This is a harder test than the first table; it is not a
measure of how the model does on bugs nobody planted.

Replay a run without calling the API:

```sh
python3 scripts/agent_fix.py --replay docs/agent-fix/transcripts/premature-reclaim.json
```
