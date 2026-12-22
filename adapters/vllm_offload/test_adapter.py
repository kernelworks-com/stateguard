"""Dependency-free capture checks; CLI conformance checks use --checker."""
import argparse
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
import unittest

from .adapter import instrument
from .trace import TraceWriter

import stateguard_trace

CHECKER = None
PollResult = namedtuple('PollResult', 'done failed')


class Primary:
    """The slot pool of vLLM's CPU primary tier, with one pin count per key."""

    def __init__(self, slots=1):
        self.slots = slots
        self._num_allocated_chunks = 0
        self._free_list = []
        self.chunks = {}

    def get_kv_memoryview(self):
        return SimpleNamespace(strides=(64, 1))

    def _allocate_chunks(self, keys):
        chunks = []
        for _ in keys:
            if self._num_allocated_chunks < self.slots:
                index = self._num_allocated_chunks
                self._num_allocated_chunks += 1
            else:
                index = self._free_list.pop()
            chunks.append(SimpleNamespace(chunk_id=index, pins=0))
        return chunks

    def _free_chunk(self, chunk):
        self._free_list.append(chunk.chunk_id)

    def reset_cache(self):
        self.chunks.clear()
        self._free_list.clear()
        self._num_allocated_chunks = 0

    def store(self, key):
        """Like prepare_store: evict an unpinned chunk if the pool is full."""
        if self._num_allocated_chunks == self.slots and not self._free_list:
            victim = next((k for k, chunk in self.chunks.items() if not chunk.pins), None)
            if victim is None:
                return False
            self._free_chunk(self.chunks.pop(victim))
        (self.chunks[key],) = self._allocate_chunks([key])
        return True


class Transport:
    def __init__(self):
        self.next_id = 0
        self.running = set()
        self.done, self.failed = [], []
        self.error = None

    def write_blocks(self, peer_id, local_idxs, remote_idxs):
        if self.error is not None:
            raise self.error
        if peer_id != 'peer':
            return None
        self.next_id += 1
        self.running.add(self.next_id)
        return self.next_id

    def end(self, transfer, success=True):
        self.running.discard(transfer)
        (self.done if success else self.failed).append(transfer)

    def poll(self, peer_id=None):
        result = PollResult(self.done, self.failed)
        self.done, self.failed = [], []
        return result

    def cancel(self, transfer_ids, mode='immediate'):
        return [transfer for transfer in transfer_ids if mode == 'wait' and transfer in self.running]

    def close(self):
        pass


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.primary, self.transport = Primary(), Transport()

    def capture(self, **options):
        capture = instrument(self.primary, self.transport, **options)
        self.addCleanup(capture.close)
        return capture

    def start(self, **options):
        """A stored, pinned chunk with one posted write."""
        capture = self.capture(**options)
        self.assertTrue(self.primary.store('k1'))
        self.primary.chunks['k1'].pins = 1
        return capture, self.transport.write_blocks('peer', [0], [5])

    def verdict(self, trace, code, *categories):
        if CHECKER:
            report = stateguard_trace.check(trace, checker=str(CHECKER))
            self.assertEqual(report['exit_code'], code, report)
            for category in categories:
                self.assertIn(category, str(report))

    def test_write_ends_before_reuse(self):
        capture, transfer = self.start()
        self.assertFalse(self.primary.store('k2'))
        self.transport.end(transfer)
        self.assertEqual(self.transport.poll('peer').done, [transfer])
        self.primary.chunks['k1'].pins = 0
        self.assertTrue(self.primary.store('k2'))
        trace = capture.writer.end()
        self.assertEqual(trace, 'STATEGUARD_TRACE|1\nallocate|slot-0|1|64|cpu\n'
                         'submit|write-1|p2p-store|r:slot-0:1|\ncomplete|write-1\n'
                         'retire|slot-0|1\nreclaim|slot-0|1\nallocate|slot-0|2|64|cpu\nend|complete\n')
        self.verdict(trace, 0)

    def test_pin_released_while_write_runs(self):
        capture, transfer = self.start()
        self.primary.chunks['k1'].pins = 0  # the store timed out
        self.assertTrue(self.primary.store('k2'))
        self.transport.end(transfer)
        self.transport.poll('peer')
        self.verdict(capture.writer.end(), 1, 'premature_reclaim')

    def test_unfinished_write_alone_is_not_a_violation(self):
        capture, _ = self.start()
        self.primary.chunks['k1'].pins = 0
        self.transport.poll('peer')
        self.verdict(capture.writer.end(), 2)

    def test_failed_write_needs_acknowledgement(self):
        for transport, line, code in ((None, 'coverage_gap|unproven-failed-transfer-completion', 2),
                                      ('fake', 'complete|write-1|failed', 0)):
            with self.subTest(transport=transport):
                self.setUp()
                capture, transfer = self.start(quiescent_transport=transport)
                self.transport.end(transfer, success=False)
                self.transport.poll('peer')
                trace = capture.writer.end()
                self.assertIn(line, trace)
                self.verdict(trace, code)

    def test_wait_cancel(self):
        for transport, line in ((None, 'coverage_gap|unproven-failed-transfer-completion'),
                                ('fake', 'complete|write-1|failed')):
            with self.subTest(transport=transport):
                self.setUp()
                capture, transfer = self.start(quiescent_transport=transport)
                self.assertEqual(self.transport.cancel([transfer], mode='wait'), [transfer])
                self.assertNotIn(line, capture.writer.getvalue())
                self.transport.running.clear()
                # An iterator must still reach the transport intact.
                self.assertEqual(self.transport.cancel(iter([transfer]), mode='wait'), [])
                self.assertIn(line, capture.writer.end())

    def test_immediate_cancel_never_ends_a_write(self):
        capture, transfer = self.start(quiescent_transport='fake')
        self.assertEqual(self.transport.cancel([transfer]), [])
        self.primary.chunks['k1'].pins = 0
        self.assertTrue(self.primary.store('k2'))
        trace = capture.writer.end()
        self.assertIn('expire|write-1|force-released', trace)
        self.assertNotIn('complete|write-1', trace)
        self.verdict(trace, 1, 'premature_reclaim')

    def test_cancel_ignores_unknown_transfers(self):
        capture = self.capture()
        self.transport.cancel([99])
        self.transport.cancel([99], mode='wait')
        self.assertEqual(capture.writer.end(), 'STATEGUARD_TRACE|1\nend|complete\n')

    def test_close_never_ends_a_write(self):
        capture, _ = self.start(quiescent_transport='fake')
        self.transport.close()
        trace = capture.writer.end()
        self.assertIn('expire|write-1|transport-closed', trace)
        self.verdict(trace, 2)

    def test_refused_write(self):
        capture = self.capture()
        self.primary.store('k1')
        self.assertIsNone(self.transport.write_blocks('stranger', [0], [5]))
        self.assertTrue(self.primary.store('k2'))
        trace = capture.writer.end()
        self.assertIn('complete|write-1|failed', trace)
        self.verdict(trace, 0)

    def test_raising_write_is_unproven(self):
        capture = self.capture(quiescent_transport='fake')
        self.primary.store('k1')
        self.transport.error = RuntimeError('injected post failure')
        with self.assertRaises(RuntimeError):
            self.transport.write_blocks('peer', [0], [5])
        trace = capture.writer.end()
        self.assertIn('coverage_gap|unproven-failed-transfer-completion', trace)
        self.verdict(trace, 2)

    def test_write_from_freed_slot(self):
        capture = self.capture()
        self.primary.store('k1')
        self.primary._free_chunk(self.primary.chunks.pop('k1'))
        self.transport.write_blocks('peer', [0], [5])
        trace = capture.writer.end()
        self.assertLess(trace.index('reclaim|slot-0|1'), trace.index('submit|write-1'))
        self.verdict(trace, 1)

    def test_untracked_slot_and_transfer(self):
        capture = self.capture()
        self.transport.write_blocks('peer', [7], [5])
        self.transport.end(99)
        self.transport.poll()
        trace = capture.writer.end()
        self.assertIn('coverage_gap|untracked-slot', trace)
        self.assertIn('coverage_gap|untracked-transfer', trace)
        self.verdict(trace, 2)

    def test_multi_slot_write(self):
        self.primary = Primary(slots=2)
        capture = self.capture()
        self.primary.store('k1')
        self.primary.store('k2')
        self.transport.write_blocks('peer', [0, 1], [5, 6])
        self.assertIn('submit|write-1|p2p-store|r:slot-0:1;r:slot-1:1|', capture.writer.end())

    def test_reset_reclaims_every_live_slot(self):
        for drained, code in ((True, 0), (False, 1)):
            with self.subTest(drained=drained):
                self.setUp()
                capture, transfer = self.start()
                if drained:
                    self.transport.end(transfer)
                    self.transport.poll()
                self.primary.reset_cache()
                self.assertTrue(self.primary.store('k2'))
                self.transport.end(transfer)
                if not drained:
                    self.transport.poll()
                trace = capture.writer.end()
                self.assertIn('allocate|slot-0|2|64|cpu', trace)
                self.verdict(trace, code)

    def test_restoration(self):
        before = dict(self.primary.__dict__), dict(self.transport.__dict__)
        self.primary._free_chunk = kept = self.primary._free_chunk
        with self.assertRaises(ValueError):  # an existing instance override looks instrumented
            instrument(self.primary, self.transport)
        self.assertIs(self.primary._free_chunk, kept)
        del self.primary._free_chunk
        with instrument(self.primary, self.transport):
            with self.assertRaises(ValueError):
                instrument(self.primary, self.transport)
            self.assertIn('_free_chunk', self.primary.__dict__)
        self.assertEqual((self.primary.__dict__, self.transport.__dict__), before)
        self.assertNotIn('_free_chunk', Primary().__dict__)

    def test_install_needs_empty_primary(self):
        self.primary.store('k1')
        with self.assertRaises(ValueError):
            instrument(self.primary, self.transport)
        self.assertNotIn('_free_chunk', self.primary.__dict__)

    def test_options(self):
        for options in ({'clock': 'yes'}, {'clock': True, 'writer': TraceWriter()},
                        {'quiescent_transport': True}, {'quiescent_transport': 'a|b'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                instrument(self.primary, self.transport, **options)
        capture = self.capture(clock=True)
        self.primary.store('k1')
        self.assertIn('time|monotonic|', capture.writer.end())


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--checker', type=Path)
    args, rest = parser.parse_known_args()
    CHECKER = args.checker.resolve() if args.checker else None
    unittest.main(argv=['test_adapter', *rest])
