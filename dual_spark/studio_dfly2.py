#!/usr/bin/python3
"""Apply the version-matched DFly2 Studio integration without importing Studio."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

try:
    from .fastload import read_upstream_identity
except ImportError:
    from fastload import read_upstream_identity


SOURCE_COMMIT = '27ded53d092fdcefcae41209805c6c3ff285b058'
FILE_HASHES = {
    'core/inference/llama_cpp.py': ('cc890113f537703b1b0eb23c954d21c6e08ef21a87b1152faf50535b09275960', 'c323890fc427c9dcbae7a752589f53b64a84553a3982959f2868143d0047159f'),
    'routes/inference.py': ('90dbde12f06a11586816e9bd45af40121d22373c6c11767c4ef4ca6b3e575f4a', '9a01e86ac4eb6629b57b25ddd39b3846b7ce3a615457ada886f5a347d9bd554f'),
    'utils/openai_auto_switch_settings.py': ('63d34cc805c5cc05a3270e68e2bef6010e5107fe356965ca56559e820ecf1362', '3f8fe35f53c5075833b9daae9e6f1eb1da237cfc964f105ba16a32002851b1d2'),
}
ASSET = 'patches/studio-dfly2-2026.11.12.patch'


def eligible(upstream, base):
    upstream = Path(upstream)
    if not (Path(base) / 'patches/dfly2-b12827.patch').is_file():
        return False
    info = upstream / 'BUILD_INFO.txt'
    if not info.is_file():
        return False
    commits = re.findall(r'(?im)^source commit:\s*([0-9a-f]{7,64})\s*$', info.read_text())
    if SOURCE_COMMIT not in (commit.lower() for commit in commits):
        return False
    return read_upstream_identity(upstream).source_commit == SOURCE_COMMIT


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _apply_patch(stage, asset, *options):
    command = ['git', '-C', str(stage), 'apply', *options, str(asset)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('DFly2 Studio patch failed: ' + result.stderr.strip())


def _backend_for_venv(venv):
    candidates = {path.resolve() for path in Path(venv).glob('lib*/python*/site-packages/studio/backend') if path.is_dir()}
    if len(candidates) != 1:
        raise RuntimeError('Cannot locate exactly one Studio backend in the managed environment')
    return candidates.pop()


def reconcile(upstream, base, *, backend=None, venv=None):
    """Return True when files changed; leave unrelated runtime versions untouched."""
    upstream, base = Path(upstream), Path(base)
    if not eligible(upstream, base):
        print('DFly2 Studio integration inactive: engine asset or supported source is absent', flush=True)
        return False
    asset = (base / ASSET).resolve()
    if not asset.is_file():
        raise RuntimeError('DFly2 Studio patch asset is missing for the supported engine')
    backend = Path(backend) if backend is not None else _backend_for_venv(venv)
    files = {name: (backend / name).read_bytes() for name in FILE_HASHES}
    states = {}
    for name, data in files.items():
        digest = _digest(data)
        if digest not in FILE_HASHES[name]:
            raise RuntimeError('DFly2 Studio source drift: unsupported file ' + name)
        states[name] = digest == FILE_HASHES[name][1]
    if all(states.values()):
        return False
    with tempfile.TemporaryDirectory(prefix='spark-link-studio-dfly2-') as temporary:
        stage = Path(temporary)
        for name, data in files.items():
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        for name, applied in states.items():
            if applied:
                options = ('--reverse', '--include=' + name)
                _apply_patch(stage, asset, '--check', *options)
                _apply_patch(stage, asset, *options)
        for name in FILE_HASHES:
            if _digest((stage / name).read_bytes()) != FILE_HASHES[name][0]:
                raise RuntimeError('DFly2 Studio reverse patch did not restore ' + name)
        _apply_patch(stage, asset, '--check')
        _apply_patch(stage, asset)
        for name in FILE_HASHES:
            if _digest((stage / name).read_bytes()) != FILE_HASHES[name][1]:
                raise RuntimeError('DFly2 Studio patched file hash mismatch: ' + name)
        pending = {}
        rollback = {}
        replaced = []
        try:
            for name in FILE_HASHES:
                target = backend / name
                for store, data in ((pending, (stage / name).read_bytes()), (rollback, files[name])):
                    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                        path = Path(stream.name)
                        store[name] = path
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    path.chmod(target.stat().st_mode & 0o777)
            if any((backend / name).read_bytes() != data for name, data in files.items()):
                raise RuntimeError('DFly2 Studio source changed during patch staging')
            for name in FILE_HASHES:
                os.replace(pending[name], backend / name)
                replaced.append(name)
        except OSError:
            for name in reversed(replaced):
                os.replace(rollback[name], backend / name)
            raise
        finally:
            for path in (*pending.values(), *rollback.values()):
                path.unlink(missing_ok=True)
    print('DFly2 Studio integration installed; restart Studio to load it', flush=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', required=True)
    parser.add_argument('--base', required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--venv')
    group.add_argument('--backend')
    args = parser.parse_args()
    try:
        reconcile(args.upstream, args.base, backend=args.backend, venv=args.venv)
    except (OSError, ValueError, RuntimeError) as exc:
        print('DFly2 Studio integration failed: ' + str(exc), file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
