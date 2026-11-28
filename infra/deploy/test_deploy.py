from io import BytesIO
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

from deploy import unpack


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
