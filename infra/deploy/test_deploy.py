import fcntl
from io import BytesIO
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy import acquire_deploy_lock, unpack


class ArtifactTests(unittest.TestCase):
    def test_unpack_accepts_only_release_files(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, accepted in (('scripts/proof.py', True), ('../escape.py', False),
                                   ('scripts/link.py', False), ('infra/deploy.py', False)):
                with self.subTest(name=name):
                    archive = root / 'artifact.tar.gz'
                    with tarfile.open(archive, 'w:gz') as tar:
                        entry = tarfile.TarInfo(name)
                        if 'link' in name:
                            entry.type = tarfile.SYMTYPE
                            entry.linkname = '/etc/passwd'
                            tar.addfile(entry)
                        else:
                            entry.size = 2
                            tar.addfile(entry, BytesIO(b'OK'))
                    if accepted:
                        unpack(archive, root)
                        self.assertEqual((root / name).read_bytes(), b'OK')
                    else:
                        with self.assertRaises(ValueError):
                            unpack(archive, root)



class LockTests(unittest.TestCase):
    def test_queue_skips_a_busy_lock_but_deploy_waits_for_it(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'lock'
            with path.open('a') as owner, path.open('a') as contender:
                fcntl.flock(owner, fcntl.LOCK_EX)
                self.assertFalse(acquire_deploy_lock(contender, 0))
                with patch('deploy.time.sleep', side_effect=lambda _: fcntl.flock(owner, fcntl.LOCK_UN)) as pause:
                    self.assertTrue(acquire_deploy_lock(contender, 1))
                    pause.assert_called_once()
