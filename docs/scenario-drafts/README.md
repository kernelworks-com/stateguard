# Scenario draft results

One live run of `scripts/draft_scenarios.py` on 2026-12-10 with the default
model, `muse-spark-1.3-contributor`, on the Meta Model API: all 15 built-in
scenarios, two attempts allowed each. The whole run, with every request result
and reply, is in [`drafts.json`](drafts.json); the kept traces are the
`.sgtrace` files beside it. The script is described in the
[technical reference](../REFERENCE.md#scenario-drafts-experimental).

| Scenario | Requested result | Checker result | Outcome | Output tokens | Request time |
|---|---|---|---|---|---|
| [`cancel-waits`](cancel-waits.sgtrace) | clean | clean | kept | 4,231 | 41 s |
| [`cancel-reclaims`](cancel-reclaims.sgtrace) | violation, `premature_reclaim` | violation: `premature_reclaim` | kept | 6,382 | 55 s |
| [`timeout-waits`](timeout-waits.sgtrace) | clean | clean | kept | 5,370 | 48 s |
| [`timeout-reclaims`](timeout-reclaims.sgtrace) | violation, `premature_reclaim` | violation: `premature_reclaim` | kept | 1,998 | 16 s |
| [`consumer-still-reading`](consumer-still-reading.sgtrace) | violation, `premature_reclaim` | violation: `premature_reclaim` | kept | 2,883 | 23 s |
| [`two-consumers-released`](two-consumers-released.sgtrace) | clean | clean | kept | 3,089 | 25 s |
| [`stale-generation`](stale-generation.sgtrace) | violation, `stale_generation` | violation: `stale_generation` | kept | 2,532 | 23 s |
| [`write-after-publish`](write-after-publish.sgtrace) | violation, `write_through_shared_immutable_state` | violation: `write_through_shared_immutable_state` | kept | 3,837 | 35 s |
| [`failed-load-published`](failed-load-published.sgtrace) | violation, `failed_write_publication` | violation: `failed_write_publication` | kept | 3,745 | 32 s |
| [`failed-load-retried`](failed-load-retried.sgtrace) | clean | clean | kept | 4,555 | 37 s |
| [`wrong-descriptor`](wrong-descriptor.sgtrace) | violation, `incompatible_semantic_reuse` | violation: `incompatible_semantic_reuse` | kept | 2,206 | 17 s |
| [`reconnect-late-completion`](reconnect-late-completion.sgtrace) | clean | clean | kept | 3,579 | 27 s |
| `reconnect-misattributed` | violation, `misattributed_completion` | no reply | request refused | 0 | |
| [`missing-evidence`](missing-evidence.sgtrace) | inconclusive, `incomplete_evidence` | inconclusive: `incomplete_evidence` | kept | 3,819 | 31 s |
| [`lost-events`](lost-events.sgtrace) | inconclusive | inconclusive: `incomplete_evidence`, `premature_reclaim` | kept | 3,392 | 28 s |

Kept: 14 of 15 scenarios, all on the first attempt. Every one of
the 14 drafts parsed and got the requested result. The run used
47,805 input and 51,618 output tokens, $0.0151 at $0.10 and
$0.20 per million.

`reconnect-misattributed` produced no draft: the endpoint answered its request
with HTTP 400, `content_policy_violation` ("the prompt triggering our content
management policy"). It did the same in an earlier run that day, so this is
not a one-off. That earlier run was made before the script recorded refused
requests; it stopped there and saved nothing, and its other 14 scenarios had
also been kept on the first attempt. The scenario text was not reworded to get
past the filter.

The 14 kept traces were read by hand afterwards: each one is a reasonable
rendering of its sentence, and none repeats an example from the format
document. That reading is not part of the script.

Limits of this result: one run; the scenarios are short and each asks for a
finding the checker's documentation describes, so they exercise known rules
and found no checker defect. A kept draft shows that the checker gives that
trace that result, not that the checker is right about it. The drafts are
traces, not host code, so they cannot be given to the fix loop
(`scripts/agent_fix.py`), which repairs source.
