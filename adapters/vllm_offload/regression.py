"""Run P2P store scenarios on a pinned vLLM checkout with upstream's fake transport.

Run from the Stateguard root: python -m adapters.vllm_offload.regression --help
"""
import argparse
import importlib.util
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

from . import instrument

PINS = {'5d88c034f605fa10f4620f0c9c1322bfce9615ab': 'vulnerable',
        'e2aabc8b1521aad382b439e6be4e740d8e8211eb': 'fixed'}
HELPERS = 'tests/v1/kv_offload/tiering/p2p/test_sessions.py'
PEER = 'peer:8000'

# What the host does while the write is still running, then how the write ends.
# 'waiting' is the control: nothing gives up on the write.
SCENARIOS = ('waiting-done', 'timeout-done', 'timeout-failed', 'timeout-cancelled',
             'abort-done', 'abort-expired-done')


def load_helpers(checkout, tests):
    revision = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()
    if revision not in PINS:
        raise ValueError('checkout must be one of the documented pins')
    if subprocess.check_output(['git', '-C', str(checkout), 'status', '--porcelain',
                                '--untracked-files=no'], text=True).strip():
        raise ValueError('checkout has modified tracked files')
    # The helper file must be byte-identical to the fixed pin, also when the
    # vulnerable checkout runs. Never import an installed vLLM.
    fixed = next(k for k, v in PINS.items() if v == 'fixed')
    expected = subprocess.check_output(['git', '-C', str(tests.parent), 'show', f'{fixed}:{HELPERS}'])
    if tests.read_bytes() != expected:
        raise ValueError('upstream helper differs from the fixed pin')
    sys.path.insert(0, str(checkout))
    spec = importlib.util.spec_from_file_location('stateguard_upstream_helpers', tests)
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    import vllm
    if Path(vllm.__file__).resolve().parent != checkout / 'vllm':
        raise ValueError('vLLM imported from outside the selected checkout')
    return revision, helpers


class Control:
    """Control transport that hands over one inbound peer connection."""

    def __init__(self, connection):
        self.incoming = [connection]

    def poll(self):
        incoming, self.incoming = self.incoming, []
        return incoming

    def close(self):
        pass


class Engine:
    """Upstream's tiering manager, primary tier, P2P tier, and session.

    Replaced: the data transport and control connection (upstream's fakes) and
    the shared memory region (a one-slot array). The driver plays the scheduler
    and the GPU worker: it offers chunks and reports GPU copies as done.
    """

    def __init__(self, helpers, view=None, transport=None):
        import numpy as np
        from vllm.v1.kv_offload import base
        from vllm.v1.kv_offload.tiering import manager as tiering
        from vllm.v1.kv_offload.tiering.p2p import manager as p2p
        self.base = base
        self.helpers = helpers
        if view is None:
            view = memoryview(np.zeros((1, 4096), dtype=np.int8))
        region = SimpleNamespace(create_kv_memoryview=lambda: view, cleanup=lambda: None)
        self.primary = tiering.CPUPrimaryTierOffloadingManager(num_chunks=1, mmap_region=region)
        self.transport = transport or helpers.FakeDataTransport(num_blocks=1, block_len=4096)
        self.connection = helpers.FakeConnection(peer_id=PEER)
        spec = SimpleNamespace(
            config=SimpleNamespace(parallel=SimpleNamespace(data_parallel_index=0)), blocks_per_chunk=1)
        # Constructor inputs only, as upstream's own manager tests do; the
        # module attributes are restored before anything runs.
        with mock.patch.object(p2p, 'NixlTransport', lambda *a, **k: self.transport), \
             mock.patch.object(p2p, 'ZmqTransport', lambda *a, **k: Control(self.connection)), \
             mock.patch.object(p2p.FileMapper, 'from_offloading_spec',
                               lambda **k: SimpleNamespace(get_run_config=lambda: {})):
            self.tier = p2p.P2PSecondaryTierManager(offloading_spec=spec, primary_kv_view=view)
        self.tier._hash_seed = helpers._DEFAULT_HASH_SEED
        self.manager = tiering.TieringOffloadingManager(self.primary, [self.tier])

    def step(self):
        self.manager.on_schedule_end(self.base.ScheduleEndContext(new_req_ids=(), preempted_req_ids=()))

    def request(self, name, kv_request_id=None):
        params = {'remote_decoder': {'kv_request_id': kv_request_id}} if kv_request_id else None
        context = self.base.ReqContext(req_id=name, kv_transfer_params=params)
        self.manager.on_new_request(context)
        return context

    def store(self, name, context):
        """One scheduler step offering one chunk; True if it got a slot."""
        key = self.base.make_offload_key(name.encode(), 0)
        output = self.manager.prepare_store([key], context)  # polls the tiers first
        if output is not None:
            self.manager.complete_store([key], context)
        self.step()
        return output is not None

    def connect(self, **fields):
        messages = self.helpers
        self.connection.enqueue({**messages._peer_connect_msg(peer_id=PEER), **fields})
        self.connection.enqueue({messages.TYPE_KEY: messages.ConnectAckMsg.TYPE,
                                 messages.ConnectAckMsg.PEER_ID: PEER})
        self.step()

    def fetch(self, name, kv_request_id, block=5):
        fetch = self.helpers.FetchMsg
        self.connection.enqueue({
            self.helpers.TYPE_KEY: fetch.TYPE, fetch.ROUND_SEQ: 0, fetch.KV_REQUEST_ID: kv_request_id,
            fetch.KEYS: [self.base.make_offload_key(name.encode(), 0)], fetch.BLOCK_INDEXES: [block]})
        self.step()

    def abort(self, kv_request_id):
        abort = self.helpers.AbortFetchMsg
        self.connection.enqueue({self.helpers.TYPE_KEY: abort.TYPE, abort.ROUND_SEQ: 0,
                                 abort.KV_REQUEST_ID: kv_request_id})
        self.step()

    def acked(self):
        return any(message[self.helpers.TYPE_KEY] == self.helpers.AbortAckMsg.TYPE
                   for message in self.connection._sent)


def scenario(helpers, name, quiescent_transport='fake'):
    """One slot, one P2P write from it, then a second request that wants the slot.

    The driver never frees a slot. It calls prepare_store for the second
    request; whether that evicts the first chunk is vLLM's decision.
    """
    engine = Engine(helpers)
    transport = engine.transport
    with instrument(engine.primary, transport, quiescent_transport=quiescent_transport) as capture:
        engine.connect()
        first = engine.request('first', 'req-1')
        assert engine.store('k1', first)
        engine.fetch('k1', 'req-1')
        (transfer,) = transport._transfers  # exactly one write was posted
        server = engine.tier._sessions[PEER]._server
        transport._cancel_still_inflight.add(transfer)  # a wait-mode cancel cannot stop it yet
        if name.startswith('timeout'):
            for job in server._store_jobs:
                server._store_jobs[job] -= 60.0  # as upstream's tests age a job
            engine.step()
        elif name.startswith('abort'):
            engine.abort('req-1')
            if name.startswith('abort-expired'):
                for key in server._pending_aborts:
                    server._pending_aborts[key] -= 60.0
                engine.abort('req-1')  # a repeated abort runs another drain attempt
        # The write has not ended: the fake transport has reported nothing.
        second = engine.request('second')
        reused = engine.store('k2', second)
        state = {'slot_reused_in_flight': reused, 'abort_acked_in_flight': engine.acked()}
        # Now the write ends.
        transport._cancel_still_inflight.clear()
        if name == 'timeout-cancelled':
            time.sleep(0.15)  # the fixed pin retries a cancel every 0.1 s
            engine.step()
        if capture.pending:
            # Not settled by a cancel, and not force-released by the engine.
            (transport._poll_failed if name == 'timeout-failed' else transport._poll_done).append(transfer)
            engine.step()
        state['cancel_calls'] = [mode for _, mode in transport._cancel_calls]
        if not reused:
            reused = engine.store('k2', second)
        state['slot_reused_at_end'] = reused
        return capture.writer.end(), state


def check(checker, trace):
    with tempfile.TemporaryDirectory(prefix='stateguard-vllm-') as directory:
        path = Path(directory) / 'capture.sgtrace'
        path.write_text(trace)
        result = subprocess.run([str(checker), str(path)], capture_output=True, text=True)
    if result.returncode not in (0, 1, 2):
        raise RuntimeError(result.stderr or result.stdout)
    return result.returncode, result.stdout


def verify(kind, name, code, report, state):
    assert state['slot_reused_at_end'], state
    if kind == 'fixed' or name == 'waiting-done':
        assert code == 0, report
        assert not state['slot_reused_in_flight'] and not state['abort_acked_in_flight'], state
    else:
        assert code == 1 and 'premature_reclaim' in report, report
        assert state['slot_reused_in_flight'], state
        assert state['abort_acked_in_flight'] == (name == 'abort-expired-done'), state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, required=True)
    parser.add_argument('--upstream-tests', type=Path, required=True, help=f'fixed checkout {HELPERS}')
    parser.add_argument('--checker', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repeat', type=int, default=5)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error('repeat must be positive')
    revision, helpers = load_helpers(args.checkout.resolve(), args.upstream_tests.resolve())
    kind = PINS[revision]
    checker = args.checker.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    records = []
    for name in SCENARIOS:
        for repetition in range(args.repeat):
            trace, state = scenario(helpers, name)
            code, report = check(checker, trace)
            (args.output / f'{name}-{repetition}.sgtrace').write_text(trace)
            verify(kind, name, code, report, state)
            records.append({'scenario': name, 'returncode': code, 'state': state, 'report': report})
    # Without the acknowledgement a failed write proves nothing.
    trace, state = scenario(helpers, 'timeout-failed', quiescent_transport=None)
    code, report = check(checker, trace)
    (args.output / 'timeout-failed-unproven.sgtrace').write_text(trace)
    assert code != 0 and 'unproven-failed-transfer-completion' in trace, report
    records.append({'scenario': 'timeout-failed-unproven', 'returncode': code, 'state': state,
                    'report': report})
    import torch
    result = {'revision': revision, 'kind': kind, 'records': records,
              'environment': {'platform': platform.platform(), 'python': platform.python_version(),
                              'torch': torch.__version__}}
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(f'{revision} ({kind})')
    for name in dict.fromkeys(record['scenario'] for record in records):
        rows = [record for record in records if record['scenario'] == name]
        print(f"{name}: {len(rows)} run(s), exit {sorted({row['returncode'] for row in rows})}, "
              f"{json.dumps(rows[0]['state'])}")
        print('  ' + rows[0]['report'].strip().replace('\n', '\n  '))


if __name__ == '__main__':
    main()
