import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mac_delta as delta


class MacDeltaTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        root = Path(self.workspace.name).resolve()
        self.old, self.new, self.output = (root / n for n in ("old", "new", "rebuilt"))
        self.patch = root / "delta.zip"
        payload = os.urandom(2 * 1024**2)
        for app, version in ((self.old, "1.0.0"), (self.new, "1.0.1")):
            contents = app / "Contents"
            contents.mkdir(parents=True)
            (contents / "Info.plist").write_bytes(plistlib.dumps(dict(
                CFBundleIdentifier="com.picoforge.wireless", CFBundleShortVersionString=version)))
            (contents / "engine").write_bytes(payload)
            (contents / "same").write_bytes(b"same")
        (self.old / "Contents/obsolete").touch()
        with (self.new / "Contents/engine").open("r+b") as engine:
            engine.seek(100000)
            engine.write(b"update")
        (self.new / "Contents/engine").chmod(0o755)
        (self.new / "Contents/alias").symlink_to("engine")
        delta.make_patch(self.old, self.new, self.patch)

    def test_block_reuse_and_deletion(self):
        self.assertLess(self.patch.stat().st_size, 100000)
        delta.reconstruct(self.old, self.patch, "1.0.1", self.output)
        self.assertEqual((self.output / "Contents/alias").read_bytes(),
                         (self.new / "Contents/engine").read_bytes())
        self.assertTrue(os.access(self.output / "Contents/engine", os.X_OK))
        self.assertFalse((self.output / "Contents/obsolete").exists())

    def test_wrong_version_rejected(self):
        with self.assertRaises(ValueError):
            delta.reconstruct(self.old, self.patch, "1.0.3", self.output)

    def test_bad_reused_file_rejected(self):
        (self.old / "Contents/same").write_bytes(b"other")
        with self.assertRaises(ValueError):
            delta.reconstruct(self.old, self.patch, "1.0.1", self.output)

    def test_bad_reused_block_rejected(self):
        (self.old / "Contents/engine").write_bytes(b"other")
        with self.assertRaises(ValueError):
            delta.reconstruct(self.old, self.patch, "1.0.1", self.output)

    def test_unsafe_paths(self):
        for name in ("/Contents/evil", "Contents/../../parent", "Contents/../foo", "Contents//foo"):
            with self.assertRaises(ValueError):
                delta.safe_path(self.output, name)
