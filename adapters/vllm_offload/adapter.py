"""Instance-scoped hooks for vLLM's KV-offload P2P tier at the two documented pins.

Two objects are hooked: the CPU primary tier manager, whose slots P2P writes
read from, and the P2P tier's data transport, which posts, polls, and cancels
those writes. Sessions, pins, and store results are not hooked. All hooked
methods run on the scheduler thread at these pins (see docs/VLLM-OFFLOAD.md).
"""
from functools import wraps

from .trace import TraceWriter, identifier


class Capture:
    def __init__(self, primary, transport, writer, quiescent_transport=None):
        if quiescent_transport is not None:
            if not isinstance(quiescent_transport, str):
                raise ValueError('quiescent_transport must be a str naming the transport')
            identifier(quiescent_transport, 'quiescent_transport')
        self.primary = primary
        self.transport = transport
        self.writer = writer
        self.quiescent_transport = quiescent_transport
        self.undo = []
        self.generations = {}  # slot index -> latest generation
        self.live = set()      # slot indexes currently out of the free pool
        self.pending = {}      # transfer id -> operation without an observed end
        self.sequence = 0
        self.slot_bytes = 0

    def wrap(self, obj, name, factory):
        original = getattr(obj, name)
        owned = name in obj.__dict__
        setattr(obj, name, wraps(original)(factory(original)))
        self.undo.append((obj, name, original, owned))

    def slot(self, index):
        return f'slot-{index}', self.generations[index]

    # Primary tier ---------------------------------------------------------------

    def released(self, index):
        ref = self.slot(index)
        self.writer.retire(*ref)
        self.writer.reclaim(*ref)
        self.live.discard(index)

    def install_primary(self):
        def allocate(original):
            def call(keys):
                with self.writer.lock:
                    chunks = original(keys)
                    for chunk in chunks:
                        index = int(chunk.chunk_id)
                        self.generations[index] = self.generations.get(index, 0) + 1
                        self.writer.allocate(*self.slot(index), self.slot_bytes, 'cpu')
                        self.live.add(index)
                    return chunks
            return call
        self.wrap(self.primary, '_allocate_chunks', allocate)

        def free(original):
            def call(chunk):
                # Recorded before the slot is back in the free list.
                with self.writer.lock:
                    self.released(int(chunk.chunk_id))
                    return original(chunk)
            return call
        self.wrap(self.primary, '_free_chunk', free)

        def reset(original):
            def call(*args, **kwargs):
                # Frees every slot at once, without calling _free_chunk.
                with self.writer.lock:
                    result = original(*args, **kwargs)
                    for index in sorted(self.live):
                        self.released(index)
                    return result
            return call
        self.wrap(self.primary, 'reset_cache', reset)

    # Data transport -------------------------------------------------------------

    def ended(self, transfer, outcome):
        """The transport reported that this transfer is over."""
        operation = self.pending.pop(transfer, None)
        if operation is None:
            self.writer.coverage_gap('untracked-transfer')
        elif outcome == 'succeeded' or self.quiescent_transport is not None:
            self.writer.complete(operation, outcome)
        else:
            self.writer.coverage_gap('unproven-failed-transfer-completion')

    def install_transport(self):
        def write(original):
            def call(peer_id, local_idxs, remote_idxs):
                local = [int(index) for index in local_idxs]
                with self.writer.lock:
                    self.sequence += 1
                    operation = f'write-{self.sequence}'
                    known = [index for index in dict.fromkeys(local) if index in self.generations]
                    if len(known) != len(set(local)):
                        self.writer.coverage_gap('untracked-slot')
                    # The latest generation, live or not: a write posted from a
                    # slot that was already freed must stay visible.
                    self.writer.submit(operation, 'p2p-store',
                                       [('r', self.slot(index)) for index in known])
                try:
                    transfer = original(peer_id, local_idxs, remote_idxs)
                except Exception:
                    with self.writer.lock:
                        # The write may have been posted before the error.
                        self.writer.coverage_gap('unproven-failed-transfer-completion')
                    raise
                with self.writer.lock:
                    if transfer is None:
                        self.writer.complete(operation, 'failed')  # nothing was posted
                    else:
                        self.pending[transfer] = operation
                return transfer
            return call
        self.wrap(self.transport, 'write_blocks', write)

        def poll(original):
            def call(*args, **kwargs):
                result = original(*args, **kwargs)
                with self.writer.lock:
                    for transfer in result.done:
                        self.ended(transfer, 'succeeded')
                    for transfer in result.failed:
                        self.ended(transfer, 'failed')
                return result
            return call
        self.wrap(self.transport, 'poll', poll)

        def cancel(original):
            def call(transfer_ids, mode='immediate'):
                ids = list(transfer_ids)
                still = original(ids, mode=mode)
                running = set(still)
                with self.writer.lock:
                    for transfer in ids:
                        if transfer in running or transfer not in self.pending:
                            continue
                        if mode == 'wait':
                            self.ended(transfer, 'failed')
                        else:
                            # The handle is dropped without waiting; no later
                            # poll can report the end of this write.
                            self.writer.expire(self.pending.pop(transfer), 'force-released')
                return still
            return call
        self.wrap(self.transport, 'cancel', cancel)

        def shut(original):
            def call(*args, **kwargs):
                result = original(*args, **kwargs)
                with self.writer.lock:
                    for operation in self.pending.values():
                        self.writer.expire(operation, 'transport-closed')
                    self.pending.clear()
                return result
            return call
        self.wrap(self.transport, 'close', shut)

    def install(self):
        if '_free_chunk' in self.primary.__dict__ or 'write_blocks' in self.transport.__dict__:
            raise ValueError('primary tier or transport is already instrumented')
        if self.primary._num_allocated_chunks:
            raise ValueError('install on an empty primary tier')
        view = self.primary.get_kv_memoryview()
        self.slot_bytes = int(view.strides[0])
        self.install_primary()
        self.install_transport()
        return self

    def close(self):
        # Caller must have stopped the scheduler loop that drives both objects.
        for obj, name, original, owned in reversed(self.undo):
            if owned:
                setattr(obj, name, original)
            else:
                delattr(obj, name)
        self.undo.clear()
        self.generations.clear()
        self.live.clear()
        self.pending.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def instrument(primary, transport, writer=None, *, clock=False, quiescent_transport=None):
    """Instrument one primary tier and one P2P data transport until closed.

    primary is a CPUPrimaryTierOffloadingManager (TieringOffloadingManager's
    primary_tier) and transport is the DataTransport of the P2P tier on top of
    it (P2PSecondaryTierManager's _data). Install before any chunk is stored.
    writer defaults to a new TraceWriter; clock=True stamps it with monotonic
    time. The returned capture's `writer` attribute is the writer in use.

    A write that the transport reports failed, or that a wait-mode cancel
    reports stopped, is recorded as a coverage gap unless quiescent_transport
    names a transport for which those reports prove that all access has ended
    (for the upstream fake: 'fake'); see docs/VLLM-OFFLOAD.md.
    """
    if type(clock) is not bool:
        raise ValueError('clock must be a bool')
    if writer is None:
        writer = TraceWriter(clock=True if clock else None)
    elif clock and writer.clock_name is None:
        raise ValueError('clock=True needs a writer created with a clock, '
                         'for example TraceWriter(clock=True), or writer=None')
    capture = Capture(primary, transport, writer, quiescent_transport)
    try:
        return capture.install()
    except BaseException:
        capture.close()
        raise
