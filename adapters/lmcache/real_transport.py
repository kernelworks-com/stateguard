"""Run static puts through a real NIXL transport and check the captures.

Needs the fixed LMCache pin as a source checkout with its extension built, the
`nixl` package, and a built stateguard-check. Linux only.

Run from the Stateguard root: python -m adapters.lmcache.real_transport --help
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback

from . import instrument

FIXED = '217b1d8248fdf63e1c6eede75a3ac5cde998a7b7'
WAIT_SECONDS = 60


def check(checker, text):
    done = subprocess.run([str(checker), '--json', '-'], input=text, text=True,
                          capture_output=True, timeout=120)
    try:
        report = json.loads(done.stdout)
    except ValueError:
        report = {'unparsed': done.stdout[-400:], 'stderr': done.stderr[-400:]}
    return done.returncode, report


class Engine:
    """One real static backend on its own event loop and scratch directory."""

    def __init__(self, checkout, backend_name, device, pool_size):
        import torch
        from lmcache.utils import CacheEngineKey
        from lmcache.v1.config import LMCacheEngineConfig
        from lmcache.v1.metadata import LMCacheMetadata
        from lmcache.v1.storage_backend import CreateStorageBackends
        from lmcache.v1.transfer_channel.transfer_utils import get_correct_device

        self.torch = torch
        self.key_type = CacheEngineKey
        self.dtype = torch.bfloat16
        self.directory = tempfile.mkdtemp(prefix='stateguard_nixl_')
        config = LMCacheEngineConfig.from_file(checkout / 'tests/v1/data/nixl.yaml')
        config.nixl_buffer_device = device
        config.extra_config['nixl_backend'] = backend_name
        config.extra_config['nixl_pool_size'] = pool_size
        config.extra_config['nixl_path'] = self.directory
        config.extra_config['enable_cuda'] = device != 'cpu'
        if device == 'cpu':
            config.max_local_cpu_size = 0.5
        else:
            config.nixl_buffer_size = 256 * 1024 * 1024
        metadata = LMCacheMetadata(
            model_name='stateguard-real-transport', world_size=1, local_world_size=1,
            worker_id=0, local_worker_id=0, kv_dtype=self.dtype,
            kv_shape=torch.Size([4, 2, 256, 8, 128]))
        self.shape = metadata.get_shapes()[0]
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.backends = CreateStorageBackends(
            config, metadata, self.loop,
            dst_device=get_correct_device(config.nixl_buffer_device, metadata.worker_id))
        self.backend = self.backends['NixlStorageBackend']
        self.next_key = 0

    def key(self):
        self.next_key += 1
        return self.key_type(model_name='stateguard-real-transport', world_size=1, worker_id=0,
                             chunk_hash=0x51a7e000 + self.next_key, dtype=self.dtype)

    def source(self, seed):
        obj = self.backend.memory_allocator.allocate(self.shape, self.dtype)
        if obj is None or obj.tensor is None:
            raise RuntimeError('allocator returned no page')
        generator = self.torch.Generator().manual_seed(seed)
        values = self.torch.rand(tuple(self.shape), generator=generator).to(self.dtype)
        obj.tensor.copy_(values.to(obj.tensor.device))
        return obj

    def source_bytes(self, obj):
        return obj.tensor.detach().cpu().contiguous().view(self.torch.uint8).numpy().tobytes()

    def files(self):
        """Size and digest of every pool file, read through a separate descriptor."""
        found = {}
        for index, fd in enumerate(getattr(self.backend.pool, 'fds', [])):
            with open(os.readlink(f'/proc/self/fd/{fd}'), 'rb') as stream:
                data = stream.read()
            found[index] = (len(data), hashlib.sha256(data).hexdigest())
        return found

    def file_bytes(self, index):
        with open(os.readlink(f'/proc/self/fd/{self.backend.pool.fds[index]}'), 'rb') as stream:
            return stream.read()

    def drain(self):
        deadline = time.monotonic() + WAIT_SECONDS
        while self.backend.progress_set:
            if time.monotonic() > deadline:
                raise TimeoutError('put did not finish')
            time.sleep(0.001)
        # Barrier: the put task's finally block has run on the loop.
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), self.loop).result(timeout=WAIT_SECONDS)

    def close(self):
        try:
            for backend in self.backends.values():
                backend.close()
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=10)
            shutil.rmtree(self.directory, ignore_errors=True)


def success(engine, checker):
    """Two puts, the caller drops its references, a third put evicts one key."""
    backend = engine.backend
    capture = instrument(backend, clock=True)
    try:
        keys = [engine.key() for _ in range(3)]
        objects = [engine.source(seed) for seed in (1, 2, 3)]
        expected = [engine.source_bytes(obj) for obj in objects]
        stored = None
        for batch in ([0, 1], [2]):
            backend.batched_submit_put_task([keys[i] for i in batch], [objects[i] for i in batch])
            for i in batch:
                objects[i].ref_count_down()
            engine.drain()
            if batch == [0, 1] and hasattr(backend.pool, 'fds'):
                # Before the third put evicts a key and reuses its slot.
                stored = [engine.file_bytes(backend.key_dict[keys[i]].index)[:len(expected[i])]
                          == expected[i] for i in batch]
        visible = [backend.contains(key) for key in keys]
        text = capture.writer.end()
    finally:
        capture.close()
    code, report = check(checker, text)
    return {'exit': code, 'verdict': report.get('verdict', report.get('status')),
            'stored_bytes_match': stored, 'visible': visible, 'events': text.count('\n'),
            'report': report}, text


def failure(engine, checker, settle):
    """One put whose write is refused by the kernel (file size limit of zero)."""
    backend = engine.backend
    agent = backend.agent
    seen = {}
    original_post, original_release = agent.post_blocking, agent.release_handle

    def post(handle):
        try:
            return original_post(handle)
        except Exception as error:
            seen['reported_ns'] = time.monotonic_ns()
            seen['error'] = f'{type(error).__name__}: {error}'
            seen['files_at_report'] = engine.files()
            raise

    def release(handle):
        try:
            result = original_release(handle)
        except Exception as error:
            seen['release'] = f'{type(error).__name__}: {error}'
            raise
        seen['release'] = 'ok'
        seen['release_ns'] = time.monotonic_ns()
        return result

    agent.post_blocking, agent.release_handle = post, release
    capture = None
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    try:
        capture = instrument(backend, clock=True)
        key, obj = engine.key(), engine.source(7)
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, hard))
        try:
            backend.batched_submit_put_task([key], [obj])
            engine.drain()
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        after_rollback = engine.files()
        # The page is still ours (the caller's reference); a transport that
        # still reads it would now carry this pattern into a pool file.
        obj.tensor.fill_(1.0)
        time.sleep(settle)
        settled = engine.files()
        visible = backend.contains(key)
        slots_free = backend.pool.get_num_available_descs()
        obj.ref_count_down()
        text = capture.writer.end()
    finally:
        if capture is not None:
            capture.close()
        agent.post_blocking, agent.release_handle = original_post, original_release
    code, report = check(checker, text)
    reported = 'error' in seen
    return {'failure_reported': reported, 'error': seen.get('error'),
            'release_after_failure': seen.get('release'),
            'report_to_release_ns': (seen['release_ns'] - seen['reported_ns']
                                     if reported and 'release_ns' in seen else None),
            'files_changed_after_report': (seen.get('files_at_report') != after_rollback
                                           or after_rollback != settled) if reported else None,
            'file_sizes': sorted(size for size, _ in settled.values()),
            'visible': visible, 'slots_free': slots_free, 'exit': code,
            'verdict': report.get('verdict', report.get('status')),
            'coverage_gap': 'unproven-failed-transfer-completion' in text,
            'report': report}, text


def environment(checkout):
    import torch
    found = {'python': platform.python_version(), 'platform': platform.platform(),
             'torch': torch.__version__, 'cuda': torch.cuda.is_available(),
             'gpu': torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
             'lmcache': subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'],
                                                text=True).strip()}
    try:
        from importlib.metadata import version
        found['nixl'] = version('nixl')
    except Exception as error:
        found['nixl'] = f'unknown ({error})'
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--checkout', type=Path, required=True, help='fixed-pin LMCache checkout')
    parser.add_argument('--checker', type=Path, required=True, help='stateguard-check binary')
    parser.add_argument('--output', type=Path, required=True, help='scratch directory for results')
    parser.add_argument('--backend', default='POSIX')
    parser.add_argument('--device', default='cpu', choices=('cpu', 'cuda'))
    parser.add_argument('--repeat', type=int, default=5, help='success runs')
    parser.add_argument('--failures', type=int, default=50, help='failed-put trials')
    parser.add_argument('--settle', type=float, default=0.25,
                        help='seconds to watch the pool files after each failure')
    args = parser.parse_args()
    if not sys.platform.startswith('linux'):
        parser.error('the real transport run needs Linux')
    checkout = args.checkout.resolve()
    sys.path.insert(0, str(checkout))
    import lmcache
    if Path(lmcache.__file__).resolve().parent != checkout / 'lmcache':
        parser.error('LMCache imported from outside the selected checkout')
    record = {'backend': args.backend, 'device': args.device, 'environment': environment(checkout),
              'success': [], 'failure': [], 'errors': []}
    if record['environment']['lmcache'] != FIXED:
        parser.error('checkout must be the fixed pin')
    args.output.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)

    def run(kind, count, scenario):
        engine = None
        try:
            engine = Engine(checkout, args.backend, args.device, pool_size=2)
            for index in range(count):
                result, text = scenario(engine)
                record[kind].append(result)
                (args.output / f'{kind}-{index}.sgtrace').write_text(text)
        except Exception:
            record['errors'].append({'phase': kind, 'after': len(record[kind]),
                                     'traceback': traceback.format_exc()[-3000:]})
        finally:
            if engine is not None:
                try:
                    engine.close()
                except Exception:
                    record['errors'].append({'phase': f'{kind} close',
                                             'traceback': traceback.format_exc()[-1500:]})

    # A fresh engine per success run: the capture must start on an empty backend.
    for _ in range(args.repeat):
        run('success', 1, lambda engine: success(engine, args.checker))
    run('failure', args.failures, lambda engine: failure(engine, args.checker, args.settle))

    (args.output / 'record.json').write_text(json.dumps(record, indent=1))
    good = record['success']
    bad = record['failure']
    reported = [r for r in bad if r['failure_reported']]
    print(f"== real transport: {args.backend} on {args.device}")
    print('environment: ' + json.dumps(record['environment']))
    print(f"success runs: {len(good)}/{args.repeat} completed, exit codes "
          f"{sorted(set(r['exit'] for r in good))}, stored bytes match "
          f"{sum(1 for r in good if r['stored_bytes_match'] and all(r['stored_bytes_match']))}")
    print(f"failed puts: {len(bad)}/{args.failures} completed, {len(reported)} reported a failure, "
          f"exit codes {sorted(set(r['exit'] for r in bad))}, "
          f"coverage gap recorded in {sum(1 for r in bad if r['coverage_gap'])}")
    print(f"  pool files changed after the failure was reported: "
          f"{sum(1 for r in reported if r['files_changed_after_report'])} of {len(reported)} "
          f"(watched {args.settle}s each)")
    print(f"  handle release after failure: "
          f"{sorted(set(str(r['release_after_failure']) for r in reported))}")
    print(f"  key visible after failure: {sum(1 for r in bad if r['visible'])}, "
          f"errors: {sorted(set(str(r['error']) for r in reported))}")
    gaps = sorted(r['report_to_release_ns'] for r in reported if r['report_to_release_ns'] is not None)
    if gaps:
        print(f"  failure report to handle release: median {gaps[len(gaps) // 2]} ns, max {gaps[-1]} ns")
    for error in record['errors']:
        print(f"ERROR in {error['phase']}:\n{error['traceback']}")
    for name, results in (('success', good), ('failed put', bad)):
        if results:
            print(f'first {name} report: ' + json.dumps(results[0]['report'])[:700])
    return 1 if record['errors'] or len(good) != args.repeat or len(bad) != args.failures else 0


if __name__ == '__main__':
    sys.exit(main())
