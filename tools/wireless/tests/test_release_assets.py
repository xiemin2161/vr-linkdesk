from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release_assets import assets, baseline, digest, manifest
from publish_release import verify_assets


class ReleaseTests(unittest.TestCase):
    def test_previous_apk_after_archiving_and_six_files(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            old = folder / "VR-LinkDesk-PICO-arm64-0.101.3.apk"
            old.write_bytes(b"base")
            (folder / "SHA256SUMS.txt").write_text(f"{digest(old)}  {old.name}\n")
            (folder / "history").mkdir()
            saved = old.rename(folder / "history" / (old.stem + "-20261227-001100.apk"))
            self.assertEqual(baseline(folder, "0.102.0"), ("0.101.3", saved))
            names = assets("0.101.3", "0.102.0")
            for name in names:
                (folder / name).write_bytes(name.encode())
            self.assertEqual(len(manifest(folder, "0.101.3", "0.102.0").splitlines()), 6)
            (folder / names[-1]).unlink()
            with self.assertRaises(ValueError):
                manifest(folder, "0.101.3", "0.102.0")
            saved.write_bytes(b"wrong")
            with self.assertRaises(ValueError):
                baseline(folder, "0.102.0")

    def test_draft_can_resume_but_missing_or_corrupt_assets_block_publication(self):
        expected = {"one": (1, "sha256:abc")}
        release = {"assets": []}
        self.assertEqual(verify_assets(release, expected, True), {"one"})
        with self.assertRaises(ValueError):
            verify_assets(release, expected)
        item = dict(name="one", state="uploaded", size=1, digest="sha256:abc")
        release["assets"].append(item)
        self.assertFalse(verify_assets(release, expected))
        item["size"] = 2
        with self.assertRaises(ValueError):
            verify_assets(release, expected, True)
