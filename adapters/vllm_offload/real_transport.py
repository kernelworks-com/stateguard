"""Run the store-timeout scenario on a pinned vLLM checkout with a real NIXL write.

Linux with the `nixl` package only. A second process holds the peer's memory;
the write crosses UCX (TCP unless UCX_TLS is set). Run from the Stateguard
root: python -m adapters.vllm_offload.real_transport --help
"""
import argparse
from importlib import metadata
import json
import multiprocessing
import os
from pathlib import Path
import platform
import signal
import sys
import time

from . import instrument
from .regression import PEER, PINS, Engine, check, load_helpers

# 'stalled': the peer process is stopped while the host gives up on the write,
# so the write cannot finish before the slot is asked for again.
# 'racing': nothing is stopped; the write is only as slow as the transport.
SCENARIOS = ('timeout-stalled', 'timeout-racing')
FIRST, SECOND = 0x55, 0x33  # every byte of the first and of the second chunk


def receive(connection, seconds=120):
    if not connection.poll(seconds):
        raise TimeoutError('the peer process did not answer')
    answer = connection.recv()
    if isinstance(answer, Exception):
        raise answer
    return answer


def target(checkout, size, connection):
    """The peer: one registered block that the host's write lands in."""
    try:
        sys.path.insert(0, checkout)
        import numpy as np
        from vllm.v1.kv_offload.tiering.p2p.data.nixl import NixlTransport
        array = np.zeros((1, size), dtype=np.int8)
        transport = NixlTransport(f'stateguard-target-{os.getpid()}', memoryview(array))
        if not transport.available:
            raise RuntimeError('NIXL is not available in the peer process')
        connection.send((transport.get_agent_metadata(), transport.base_addr))
        transport._agent.add_remote_agent(connection.recv())
        connection.send('ready')
    except Exception as error:
        connection.send(RuntimeError(repr(error)))
        return
    while connection.recv() == 'count':
        connection.send({'first': int(np.count_nonzero(array == FIRST)),
                         'second': int(np.count_nonzero(array == SECOND)),
                         'untouched': int(np.count_nonzero(array == 0))})
    transport.close()


def nixl_state(transport, transfer):
    """NIXL's own answer for a posted write, read beside the hooks."""
    entry = transport._inflight.get(transfer)
    if entry is None:
        return 'released'
    try:
        return str(transport._agent.check_xfer_state(entry.handle))
    except Exception as error:
        return f'error: {error!r}'


def until(condition, step, seconds, what):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError(what)
        step()
        time.sleep(0.005)


def scenario(helpers, checkout, name, size, number):
    """One slot, one real write from it, a store timeout, then a second request.

    The driver never frees a slot or releases a pin. As the GPU worker would,
    it fills the slot with the chunk the engine stored there: the first chunk's
    bytes, and the second chunk's bytes once vLLM hands the slot to it.
    """
    import numpy as np
    from vllm.v1.kv_offload.tiering.p2p.data.nixl import NixlTransport
    spawn = multiprocessing.get_context('spawn')
    here, there = spawn.Pipe()
    peer = spawn.Process(target=target, args=(str(checkout), size, there))
    peer.start()
    transport = None
    try:
        peer_metadata, peer_address = receive(here)
        array = np.zeros((1, size), dtype=np.int8)
        view = memoryview(array)
        transport = NixlTransport(f'stateguard-source-{os.getpid()}-{number}', view)
        if not transport.available:
            raise RuntimeError('NIXL is not available')
        here.send(transport.get_agent_metadata())
        receive(here)
        engine = Engine(helpers, view=view, transport=transport)
        with instrument(engine.primary, transport) as capture:
            connect = helpers.ConnectMsg
            engine.connect(**{connect.AGENT_METADATA: peer_metadata, connect.BASE_ADDR: peer_address,
                              connect.NUM_BLOCKS: 1, connect.BLOCK_LEN: size})
            until(lambda: PEER in transport._remote_dlists, engine.step, 60, 'peer registration')
            first = engine.request('first', 'req-1')
            assert engine.store('k1', first)
            array[:] = FIRST
            if name == 'timeout-stalled':
                os.kill(peer.pid, signal.SIGSTOP)
            engine.fetch('k1', 'req-1', block=0)
            if len(transport._inflight) != 1:
                raise RuntimeError(f'expected one posted write, found {len(transport._inflight)}')
            (transfer,) = transport._inflight
            server = engine.tier._sessions[PEER]._server
            for job in server._store_jobs:
                server._store_jobs[job] -= 60.0  # as upstream's tests age a job
            engine.step()
            state = {'nixl_state_after_timeout': nixl_state(transport, transfer)}
            second = engine.request('second')
            reused = engine.store('k2', second)
            state['slot_reused_in_flight'] = reused
            state['nixl_state_after_second_request'] = nixl_state(transport, transfer)
            if reused:
                array[:] = SECOND
            if name == 'timeout-stalled':
                os.kill(peer.pid, signal.SIGCONT)
            until(lambda: not capture.pending, engine.step, 300, 'end of the write')
            if not reused:
                for _ in range(200):
                    reused = engine.store('k2', second)
                    if reused:
                        break
                    time.sleep(0.005)
            state['slot_reused_at_end'] = reused
            here.send('count')
            state['peer_bytes'] = receive(here)
            trace = capture.writer.end()
        return trace, state
    finally:
        if peer.is_alive():
            try:
                os.kill(peer.pid, signal.SIGCONT)
                here.send('quit')
            except OSError:
                pass
            peer.join(10)
        if peer.is_alive():
            peer.kill()
            peer.join()
        if transport is not None:
            try:
                transport.close()
            except Exception as error:  # the run is over; keep its result
                print(f'transport close failed: {error!r}', file=sys.stderr)


def verify(kind, name, size, code, report, state):
    received = state['peer_bytes']
    assert state['slot_reused_at_end'], state
    assert received['first'] + received['second'] == size, state
    if kind == 'fixed':
        # A wait-mode cancel that finds the write over is recorded as a
        # coverage gap, so inconclusive is possible here; a violation is not.
        assert code in (0, 2), report
        assert not state['slot_reused_in_flight'] and received['first'] == size, state
        return
    assert code == 1 and 'premature_reclaim' in report, report
    assert state['slot_reused_in_flight'], state
    if name == 'timeout-stalled':
        assert state['nixl_state_after_second_request'] in ('PROC', 'PEND'), state
        assert received['second'] > 0, state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, required=True)
    parser.add_argument('--upstream-tests', type=Path, required=True,
                        help='fixed checkout tests/v1/kv_offload/tiering/p2p/test_sessions.py')
    parser.add_argument('--checker', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repeat', type=int, default=5)
    parser.add_argument('--mib', type=int, default=512, help='size of the one slot')
    args = parser.parse_args()
    if args.repeat < 1 or args.mib < 1:
        parser.error('repeat and mib must be positive')
    os.environ.setdefault('UCX_TLS', 'tcp')  # before NIXL loads, here and in the peer
    checkout = args.checkout.resolve()
    revision, helpers = load_helpers(checkout, args.upstream_tests.resolve())
    kind = PINS[revision]
    checker = args.checker.resolve()
    size = args.mib << 20
    args.output.mkdir(parents=True, exist_ok=True)
    records, mismatches = [], []
    for name in SCENARIOS:
        for repetition in range(args.repeat):
            trace, state = scenario(helpers, checkout, name, size, len(records))
            code, report = check(checker, trace)
            (args.output / f'{name}-{repetition}.sgtrace').write_text(trace)
            record = {'scenario': name, 'returncode': code, 'state': state, 'report': report}
            try:
                verify(kind, name, size, code, report, state)
            except AssertionError as error:
                record['unexpected'] = str(error)[:400]
                mismatches.append(f'{name}-{repetition}')
            records.append(record)
            print(f'{name}-{repetition}: exit {code}, {json.dumps(state)}', flush=True)
    import torch
    result = {'revision': revision, 'kind': kind, 'slot_bytes': size, 'records': records,
              'environment': {'platform': platform.platform(), 'python': platform.python_version(),
                              'torch': torch.__version__, 'nixl': metadata.version('nixl'),
                              'UCX_TLS': os.environ['UCX_TLS']}}
    (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(f'{revision} ({kind}), slot {args.mib} MiB, UCX_TLS={os.environ["UCX_TLS"]}')
    print(next(record['report'] for record in records).strip())
    if mismatches:
        print('unexpected: ' + ', '.join(mismatches))
        sys.exit(1)


if __name__ == '__main__':
    main()
