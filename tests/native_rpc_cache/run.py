#!/usr/bin/env python3
"""Exercise the packaged RPC graph-cache fix against a pristine local CPU worker."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ARCHIVE_SHA256 = '35eff1ee2e3cd367c2edced7344d374bb28d73fab354d6c255c61d0723063871'
COMMIT = '27ded53d092fdcefcae41209805c6c3ff285b058'
RPC_RECEIPT = {
    'ggml/src/ggml-rpc/ggml-rpc.cpp': 'ad138176dee944dcac01aae189ac6a6c64486928dda42eb5223e01b2e9cf9ce6',
    'ggml/src/ggml-rpc/CMakeLists.txt': 'e4d2d69cb8d74478d9192d791dfe7fbd75ef3477b88c9cb8eef522b516618c99',
    'ggml/src/ggml-rpc/transport.cpp': '236fde41d95e89c805b512bafc7ae9ac19425fb362bdbf9c7903a9c0f809010a',
    'ggml/src/ggml-rpc/transport.h': '5859ae198de5c8df1d7184eb7eca13adab5cf2d5548910052756ad6d0ef53cc7',
    'ggml/src/ggml-rpc/log.cpp': '8a8d787eec2e4e8bbeb31d169fffd871a3ccf298be502a23aaaff790dfc77d2b',
    'ggml/src/ggml-rpc/log.h': 'a295b4ba734c10d036d10c733f7c785bfee6296184197e45cb9697045d8d8664',
    'ggml/include/ggml-rpc.h': '2dc62ceea2ffb1bc2123bdd567dc384f18494cb69122cd6b5902e9264d7850e0',
    'tools/rpc/rpc-server.cpp': '0bef22416395b1abe4e84046e7a1ffc0a89ab6bf04d3e6bf468f87a82f453ba0',
}


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def prepare_source(provided, work):
    if provided.is_file():
        if digest(provided) != ARCHIVE_SHA256:
            raise ValueError('Source archive SHA-256 does not match the pinned b12827 release')
        with tarfile.open(provided, 'r:gz') as archive:
            archive.extractall(work, filter='data')
        source = work / 'llama.cpp-b12827-mix-034de92'
    else:
        if (provided / '.git').exists():
            commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=provided, text=True).strip()
            changes = subprocess.check_output(['git', 'status', '--porcelain'], cwd=provided, text=True)
            if commit != COMMIT or changes:
                raise ValueError('Source checkout must be clean at ' + COMMIT)
        source = work / 'llama-source'
        shutil.copytree(provided, source, ignore=shutil.ignore_patterns('.git', 'build', '__pycache__'))
    receipt = json.loads((ROOT / 'tests/native_dfly2/source-sha256.json').read_text())
    receipt.update(RPC_RECEIPT)
    for name, expected in receipt.items():
        path = source / name
        if not path.is_file() or digest(path) != expected:
            raise ValueError('Source SHA-256 mismatch for ' + name)
    return source


def run_logged(command, log):
    with log.open('w') as stream:
        result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        print(log.read_text(errors='replace'), file=sys.stderr)
        result.check_returncode()


def run_case(worker_binary, client_binary, mode, work, *, expect_failure=False):
    env = dict(os.environ, GGML_RPC_DEBUG='2', GGML_NO_BACKTRACE='1')
    env.pop('GGML_RPC_NO_GRAPH_CACHE', None)
    env.pop('GGML_RPC_NO_HASH_CACHE', None)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    endpoint = '127.0.0.1:' + str(port)
    worker_log = work / (mode + '-worker.log')
    client_log = work / (mode + '-client.log')
    command = [str(worker_binary), '-H', '127.0.0.1', '-p', str(port), '-t', '2']
    if mode == 'cross-device': command += ['-d', 'CPU,CPU']
    with worker_log.open('w') as worker_output:
        worker = subprocess.Popen(command, cwd=work, env=env, stdout=worker_output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.2): break
                except OSError:
                    if time.monotonic() >= deadline or worker.poll() is not None:
                        raise RuntimeError('RPC worker failed to listen on loopback')
                    time.sleep(.02)
            with client_log.open('w') as client_output:
                result = subprocess.run([str(client_binary), endpoint, mode], cwd=work, env=env,
                                        stdout=client_output, stderr=subprocess.STDOUT, timeout=90)
        finally:
            worker.terminate()
            try: worker.wait(timeout=5)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
    host = client_log.read_text(errors='replace')
    server = worker_log.read_text(errors='replace')
    if expect_failure:
        if result.returncode == 0 or 'graph with uid 1 not found' not in server:
            raise RuntimeError('Unpatched client did not reproduce the missing-UID failure')
        print('PASS unpatched negative control: missing UID after buffer free')
        return
    if result.returncode or 'PASS ' + mode + ' across buffer free' not in host:
        raise RuntimeError(f'{mode}: client failed ({result.returncode})\n{host[-6000:]}\n{server[-6000:]}')
    uid = 501 if mode == 'eviction' else 1
    states = re.findall(r'\[graph_compute\] device: 0, uid: ' + str(uid) + r', n_nodes: \d+, reuse: (yes|no)', host)
    if states != ['no', 'yes', 'no', 'yes']:
        raise RuntimeError(f'{mode}: unexpected cache reuse sequence {states}')
    if mode in ('capacity', 'eviction') and ('clearing graph cache for device 0 (1024 entries)' not in host or 'clearing graph cache for device 0 (1024 entries)' not in server):
        raise RuntimeError(mode + ': expected 1024-entry eviction was not observed on both sides')
    if mode == 'cross-device' and not re.search(r'\[alloc_buffer\] device: 1, size: 128 B', server):
        raise RuntimeError('cross-device: scratch buffer was not allocated on the other device')
    if 'graph with uid' in server and 'not found' in server:
        raise RuntimeError(mode + ': worker reported a missing graph UID')
    print('PASS ' + mode + ': graph reuse and invalidation verified')


def run(provided, jobs, check_unpatched):
    sys.path.insert(0, str(ROOT))
    from dual_spark.fastload import patch_rpc_source
    with tempfile.TemporaryDirectory(prefix='native-rpc-cache-') as directory:
        work = Path(directory)
        source = prepare_source(provided, work)
        build = work / 'build'
        run_logged(['cmake', '-S', HERE, '-B', build, '-D', 'LLAMA_SOURCE_DIR=' + str(source),
                    '-D', 'CMAKE_BUILD_TYPE=Release'], work / 'configure.log')
        targets = ['rpc_cache_worker', 'rpc_cache_client'] if check_unpatched else ['rpc_cache_worker']
        run_logged(['cmake', '--build', build, '--config', 'Release', '--target', *targets,
                    '--parallel', str(jobs)], work / 'before-build.log')
        worker = build / 'bin/rpc_cache_worker'
        client = build / 'bin/rpc_cache_client'
        if check_unpatched:
            run_case(worker, client, 'reuse', work, expect_failure=True)
        rpc_source = source / 'ggml/src/ggml-rpc/ggml-rpc.cpp'
        rpc_source.write_text(patch_rpc_source(rpc_source.read_text()))
        run_logged(['cmake', '--build', build, '--config', 'Release', '--target', 'rpc_cache_client',
                    '--parallel', str(jobs)], work / 'after-build.log')
        for mode in ('reuse', 'capacity', 'eviction', 'cross-device'):
            run_case(worker, client, mode, work)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path, help='Pinned source release archive or clean source directory')
    parser.add_argument('--jobs', type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument('--check-unpatched', action='store_true', help='Also verify the original client reproduces the failure')
    args = parser.parse_args()
    if args.jobs < 1: parser.error('--jobs must be positive')
    source = args.source.resolve()
    if not source.exists(): parser.error('Pinned source path does not exist')
    try:
        run(source, args.jobs, args.check_unpatched)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
