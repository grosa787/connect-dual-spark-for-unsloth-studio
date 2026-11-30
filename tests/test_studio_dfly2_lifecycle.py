import difflib
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dual_spark import studio_dfly2


class StudioDfly2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.backend = root / 'backend'
        self.backend.mkdir()
        self.upstream = root / 'llama.cpp'
        self.base = root / 'runtime'
        (self.base / 'patches').mkdir(parents=True)
        (self.base / 'patches/dfly2-b12827.patch').write_text('engine')
        self.patch = self.base / 'patches/studio-dfly2-2026.11.12.patch'
        self.before = {'core/a.py': b'a-before\n', 'routes/b.py': b'b-before\n', 'utils/c.py': b'c-before\n'}
        self.after = {name: data.replace(b'before', b'after') for name, data in self.before.items()}
        self.hashes = {name: (hashlib.sha256(data).hexdigest(), hashlib.sha256(self.after[name]).hexdigest()) for name, data in self.before.items()}
        changes = []
        for name, data in self.before.items():
            changes += difflib.unified_diff(data.decode().splitlines(True), self.after[name].decode().splitlines(True), fromfile='a/'+name, tofile='b/'+name)
            path=self.backend/name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data)
        self.patch.write_text(''.join(changes))
        self.hash_patch=patch.object(studio_dfly2,'FILE_HASHES',self.hashes)
        self.hash_patch.start(); self.addCleanup(self.hash_patch.stop)
        self.eligible_patch=patch.object(studio_dfly2,'eligible',return_value=True)
        self.eligible_patch.start(); self.addCleanup(self.eligible_patch.stop)

    def apply(self):
        return studio_dfly2.reconcile(self.upstream,self.base,backend=self.backend)

    def test_forward_idempotent_and_partial_recovery(self):
        self.assertTrue(self.apply())
        for name, data in self.after.items(): self.assertEqual((self.backend/name).read_bytes(),data)
        self.assertFalse(self.apply())
        (self.backend/'routes/b.py').write_bytes(self.before['routes/b.py'])
        self.assertTrue(self.apply())
        for name, data in self.after.items(): self.assertEqual((self.backend/name).read_bytes(),data)

    def test_unknown_hash_refuses_without_changes(self):
        (self.backend/'core/a.py').write_text('other\n')
        with self.assertRaisesRegex(RuntimeError,'source drift'): self.apply()
        self.assertEqual((self.backend/'routes/b.py').read_bytes(),self.before['routes/b.py'])

    def test_failed_patch_check_leaves_every_file_unchanged(self):
        self.patch.write_text('not a patch\n')
        with self.assertRaisesRegex(RuntimeError,'patch failed'): self.apply()
        for name, data in self.before.items(): self.assertEqual((self.backend/name).read_bytes(),data)

    def test_required_missing_patch_is_reported(self):
        self.patch.unlink()
        with self.assertRaisesRegex(RuntimeError,'patch asset is missing'): self.apply()

    def test_failed_second_replace_restores_first_file(self):
        real=studio_dfly2.os.replace
        seen=[]
        def replace(source,destination):
            if Path(destination)==self.backend/'routes/b.py' and not seen:
                seen.append(True); raise OSError('injected failure')
            return real(source,destination)
        with patch.object(studio_dfly2.os,'replace',side_effect=replace):
            with self.assertRaisesRegex(OSError,'injected failure'): self.apply()
        for name, data in self.before.items(): self.assertEqual((self.backend/name).read_bytes(),data)

    def test_ineligible_runtime_leaves_unknown_sources_untouched(self):
        self.eligible_patch.stop()
        with patch.object(studio_dfly2,'eligible',return_value=False):
            (self.backend/'core/a.py').write_text('unknown\n')
            self.assertFalse(self.apply())

    def test_venv_lib64_alias_does_not_count_as_a_second_backend(self):
        venv = self.backend.parent/'venv'
        backend = venv/'lib/python3.13/site-packages/studio/backend'
        backend.mkdir(parents=True)
        (venv/'lib64').symlink_to('lib', target_is_directory=True)
        self.assertEqual(studio_dfly2._backend_for_venv(venv), backend.resolve())

    def test_missing_or_unsupported_upstream_is_inactive(self):
        self.eligible_patch.stop()
        self.upstream.mkdir()
        self.assertFalse(studio_dfly2.eligible(self.upstream,self.base))
        (self.upstream/'BUILD_INFO.txt').write_text('source commit: 0123456789abcdef\n')
        self.assertFalse(studio_dfly2.eligible(self.upstream,self.base))
