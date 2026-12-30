# vLLM P2P offload capture (experimental)

This optional Python adapter captures a trace from vLLM's KV-offload P2P tier
(`vllm/v1/kv_offload/tiering/p2p`), which sends chunks from the CPU primary tier
to another vLLM instance with NIXL writes. It reproduces the lifetime bug fixed
by [vLLM PR #59790](https://github.com/vllm-project/vllm/pull/59790). It adds no
Python, torch, vLLM, or NIXL dependency to the C++ library or its build. Its
hooks are internal methods at these commits, **not a stable vLLM API**:

| Commit | Role |
| --- | --- |
| `5d88c034f605fa10f4620f0c9c1322bfce9615ab` | Before the fix |
| `e2aabc8b1521aad382b439e6be4e740d8e8211eb` | Merged fix and test helpers |

The bug: each P2P store pins its primary-tier slots so that they are not evicted
while a write reads them. Before the fix, a store that waited 30 s was reported
failed even if its write was still running, and a peer's abort failed the
round's stores at once. Either report releases the pins, so the slot can be
evicted and filled with another chunk while the write still reads it. The fix
keeps the pins until the transport reports that the write has ended.

## Setup and reproduction

Make two source checkouts. For each commit, initialize an empty directory with
`git init`, add `https://github.com/vllm-project/vllm.git` as `origin`, fetch the
full SHA with `git fetch --depth 1 origin <sha>`, then use
`git checkout --detach FETCH_HEAD`. Do not modify tracked files: the runner
checks this, and checks the test helper's bytes against the fixed commit.

vLLM itself is neither installed nor built. Its Python modules are imported from
the checkout, which needs torch, pytest, and much of `requirements/common.txt`
in a scratch virtual environment. The verified environment used Python 3.12.7,
torch 2.16.0, numpy 2.3.5, and transformers 5.19.0 on macOS arm64; the other
dependencies are not locked. NIXL is not needed.

Build the Stateguard CLI using the [quick start](../README.md). From the
Stateguard root, using that Python environment, run this once per checkout:

```sh
python -m adapters.vllm_offload.regression \
  --checkout /path/to/checkout \
  --upstream-tests /path/to/fixed-checkout/tests/v1/kv_offload/tiering/p2p/test_sessions.py \
  --checker build/stateguard-check \
  --output /path/to/scratch-results --repeat 5
```

It exits nonzero if a verdict differs from the one expected at that commit, and
writes each trace and a JSON record to the output directory. The upstream suite
runs on its own from each checkout (for the earlier commit, copy the fixed
commit's test file into a separate copy of the checkout):

```sh
PYTHONPATH=. python -m pytest --noconftest tests/v1/kv_offload/tiering/p2p/test_sessions.py
```

Dependency-free adapter checks run separately:

```sh
python3 -m adapters.vllm_offload.test_adapter --checker build/stateguard-check
```

## Hooks and events

`instrument(primary, transport, writer=None, *, clock=False,
quiescent_transport=None)` returns a context manager that restores the instance
hooks on exit; its `writer` attribute is the writer in use. `primary` is the
`CPUPrimaryTierOffloadingManager`, and `transport` is the `DataTransport` of the
P2P tier on top of it. Install before any chunk is stored. Only these two
instances are changed, never a vLLM module or class.

| vLLM call | Trace events |
| --- | --- |
| `primary._allocate_chunks` returns a slot | `allocate` of `slot-N` with the next generation |
| `primary._free_chunk` (eviction, failed store) | `retire` and `reclaim` |
| `primary.reset_cache` | `retire` and `reclaim` of every live slot |
| `transport.write_blocks` | `submit` with a read lease on each local slot, recorded before the call |
| `write_blocks` returns `None` | `complete`, failed: nothing was posted |
| `write_blocks` raises | `coverage_gap`: the write may have been posted |
| `transport.poll` lists a transfer as done | `complete` |
| `transport.poll` lists a transfer as failed | `coverage_gap`, or `complete`, failed (see below) |
| `transport.cancel(mode="wait")` no longer lists it as running | same as a failed poll |
| `transport.cancel(mode="immediate")` | `expire`, `force-released`: the handle is dropped, the write may go on |
| `transport.close` with writes outstanding | `expire`, `transport-closed` |

Pins, store results, timeouts, and abort acknowledgements are not hooked and
produce no events. An early pin release is therefore not a finding by itself;
the checker reports `premature_reclaim` only when the slot is actually freed
while a write from it has no observed end.

`quiescent_transport` names a transport for which a failed poll and a confirmed
wait-mode cancel prove that the write no longer reads its slots. The regression
passes `'fake'`, because upstream's fake transport accesses no memory. It is an
acknowledgement, not a check. Do not set it for real NIXL without evidence for
the backend in use: enabled wrongly, a write that is still running looks ended
and the result can be clean. In particular, before the fix a wait-mode cancel
released the handle of a running write, which the fix's own comments say does
not stop it. The [LMCache contract](LMCACHE.md#quiescence-contract) describes
the same requirement in detail.

At these commits the hooked methods run on vLLM's scheduler thread. The adapter
takes the writer lock around each recorded group of events and never holds it
across a transport call. Other threading is untested.

## What the regression runs

Real vLLM code: `TieringOffloadingManager`, `CPUPrimaryTierOffloadingManager`
with its LRU policy, `P2PSecondaryTierManager`, and `P2PSession`. Replaced: the
data transport and control connection (upstream's `FakeDataTransport` and
`FakeConnection`), and the shared memory region (an array with one slot). The
P2P manager's constructor inputs are patched while it is built, as upstream's
manager tests do.

The driver plays the scheduler, the GPU worker, and the peer:

1. A request stores a chunk in the only slot, the peer fetches it, and vLLM
   posts one write. The fake transport reports the write as running.
2. The host gives up on it: the store job's start time is moved back 60 s, or
   the peer sends an abort (in one scenario also moved past the 10 s drain
   deadline). The control scenario skips this step.
3. A second request asks for a slot. Whether that evicts the first chunk is
   vLLM's decision; the driver never frees a slot or releases a pin.
4. The write ends as done, failed, or cancelled, and the second request tries
   again if it was refused.

Before the fix, step 3 evicts the chunk and reuses its slot. After it, step 3 is
refused and the slot is reused only after step 4. The control is refused in step
3 at both commits. Counts are in [REFERENCE.md](REFERENCE.md#vllm-p2p-offload-adapter).

## Real transport run

`adapters/vllm_offload/real_transport.py` runs the store-timeout scenario with
vLLM's own `NixlTransport` in place of the fake. A second process registers the
peer's block, and the host posts one real NIXL write of the whole slot to it over
UCX (TCP unless `UCX_TLS` is set). It needs Linux and the `nixl` package.
`scripts/colab_vllm_offload_real.sh [ref]` builds the checker, fetches both
commits, installs the packages into the current Python, and runs both; use it
only on a throwaway runtime.

The driver also plays the GPU worker: it fills the slot with the first chunk's
bytes (`0x55`), and with the second chunk's bytes (`0x33`) once vLLM hands the
slot to the second request. Beside the hooks, it reads NIXL's own state for the
write and asks the peer process which bytes arrived.

- `timeout-stalled`: the peer process is stopped (`SIGSTOP`) before the write is
  posted and continued after the second request, so the write cannot finish early.
- `timeout-racing`: nothing is stopped.

One run, 2026-12-30, Colab CPU runtime (2 cores, 12.7 GiB, Ubuntu 24.04.5,
kernel 6.6.159+, Python 3.13.18, NIXL 1.6.0, torch 2.14.1+cpu, `UCX_TLS=tcp`),
slot of 512 MiB, at Stateguard commit `412f276`:

| | Before fix (`5d88c03`) | Fixed (`e2aabc8`) |
| --- | --- | --- |
| `timeout-stalled` | 5/5 `premature_reclaim` | 3/5 clean, 2/5 inconclusive |
| `timeout-racing` | 5/5 `premature_reclaim` | 4/5 clean, 1/5 inconclusive |
| NIXL state when the second request asked for the slot | `PROC` in 10/10 | `PROC` in 10/10 |
| Slot given to the second request while the write ran | 10/10 | 0/10 |
| Peer bytes from the second chunk | 98.6% to 99.5% of the block in each run | none in 10/10 |

Before the fix the peer asked for the first chunk and received a block that was
almost entirely the second chunk. After it, all 536,870,912 bytes were the first
chunk in every run.

The three inconclusive results at the fixed commit were not examined: the
runtime was deleted with their traces. The likely cause is the adapter's own
rule that a wait-mode cancel which finds the write over is a coverage gap, since
the adapter cannot tell a finished write from a stopped one there.

Limits of this run: one host, TCP loopback, CPU memory, one run of five
repetitions per scenario. No RDMA, no GPU memory, no serving load. The driver,
not a model worker, wrote the chunk bytes. NIXL 1.6.0 is newer than the 1.4.1
the upstream fix was validated with.

## Not shown

- The fake-transport regression involves no real transfer; the real one is the
  single run above. No GPU memory or RDMA network was involved anywhere.
- Times are moved, not waited for.
- The fake-transport runs used macOS arm64 only; the real run used one Linux
  runtime.
- The peer's destination blocks are not in the trace. Before the fix, an abort
  past the drain deadline was also acknowledged while the write was running,
  which lets the peer reuse them; the runner records that acknowledgement in its
  JSON output, not as a trace event.
- Loads from a peer, symmetric lookups, copies between GPU and CPU, other
  secondary tiers, and chunk contents are not captured. The trace has no state,
  `publish`, or `consume` events, so it checks slot lifetime only.
- Other vLLM commits are untested.
