from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release_assets import assets, baseline, digest, manifest, official_apk, verify_manifest
from publish_release import verify_assets


def release_for(apk, version):
    return {"tag_name": "v" + version, "draft": False, "prerelease": False,
            "assets": [{"name": f"VR-LinkDesk-PICO-arm64-{version}.apk", "state": "uploaded",
                        "size": apk.stat().st_size, "digest": "sha256:" + digest(apk)}]}


class ReleaseTests(unittest.TestCase):
    def test_official_apk_after_archiving_and_six_files(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            old = folder / "VR-LinkDesk-PICO-arm64-0.102.0.apk"
            old.write_bytes(b"base")
            release = release_for(old, "0.102.0")
            local_test = folder / "VR-LinkDesk-PICO-arm64-0.102.1.apk"
            local_test.write_bytes(b"test")
            (folder / "SHA256SUMS.txt").write_text(f"{digest(local_test)}  {local_test.name}\n")
            (folder / "history").mkdir()
            saved = old.rename(folder / "history" / (old.stem + "-20261227-001100.apk"))
            old.write_bytes(b"fake")
            with patch("release_assets.latest_release", return_value=release):
                self.assertEqual(baseline(folder, "0.103.0"), ("0.102.0", saved))
                saved.write_bytes(b"wrong")
                with self.assertRaises(ValueError):
                    baseline(folder, "0.103.0")
            names = assets("0.102.0", "0.103.0")
            for name in names:
                (folder / name).write_bytes(name.encode())
            content = manifest(folder, "0.102.0", "0.103.0")
            self.assertEqual(len(content.splitlines()), 6)
            (folder / "SHA256SUMS.txt").write_text(content)
            self.assertEqual(verify_manifest(folder, "0.103.0"), ("0.102.0", content))
            for name in assets("0.102.1", "0.103.0")[3:]:
                (folder / name).write_bytes(name.encode())
            more = manifest(folder, "0.102.1", "0.103.0").splitlines()[3:]
            (folder / "SHA256SUMS.txt").write_text(content + "\n".join(more) + "\n")
            with self.assertRaises(ValueError):
                verify_manifest(folder, "0.103.0")
            (folder / names[-1]).unlink()
            with self.assertRaises(ValueError):
                manifest(folder, "0.102.0", "0.103.0")

    def test_remote_tag_and_apk_metadata_must_be_formal_and_complete(self):
        with TemporaryDirectory() as tmp:
            apk = Path(tmp) / "official.apk"
            apk.write_bytes(b"base")
            release = release_for(apk, "0.102.0")
            asset = release["assets"][0]
            for bad in (dict(release, draft=True), dict(release, prerelease=True),
                        dict(release, tag_name="0.102.0"), dict(release, assets=[]),
                        dict(release, assets=[asset, asset]),
                        dict(release, assets=[dict(asset, digest=None)]),
                        dict(release, assets=[dict(asset, size=0)]),
                        dict(release, assets=[dict(asset, state="new")])):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    official_apk(bad, "0.103.0")
            with self.assertRaises(ValueError):
                official_apk(release, "0.102.0")
            with patch("release_assets.latest_release", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    baseline(Path(tmp), "0.103.0")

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
