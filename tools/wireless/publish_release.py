"""Upload a complete verified set to an existing GitHub draft and publish it."""
import json
import os
import re
from pathlib import Path
import subprocess
import sys

from release_assets import digest, manifest

REPO = "xiemin2161/vr-linkdesk"


def gh(*args):
    return subprocess.check_output([os.environ.get("GH_BIN", "gh"), *args], text=True)


def verify_assets(release, expected, allow_missing=False):
    found = set()
    for item in release["assets"]:
        name = item["name"]
        if (name not in expected or name in found or item["state"] != "uploaded"
                or (item["size"], item["digest"]) != expected[name]):
            raise ValueError(f"远端附件异常，请检查 {name}")
        found.add(name)
    missing = set(expected) - found
    if missing and not allow_missing:
        raise ValueError(f"发布附件缺失 {sorted(missing)}")
    return missing


def publish():
    dist = Path("dist")
    target = Path("VERSION").read_text().strip()
    tag = "v" + target
    sums = dist / "SHA256SUMS.txt"
    content = sums.read_text()
    match = re.search(r"-from-([0-9.]+)-to-", content)
    if not match or manifest(dist, match[1], target) != content:
        sys.exit("请先完成三端全量及增量构建并校验。")
    expected = {name: ((dist / name).stat().st_size, "sha256:" + value)
                for value, name in (line.split() for line in content.splitlines())}
    expected[sums.name] = (sums.stat().st_size, "sha256:" + digest(sums))
    api = f"repos/{REPO}/releases"
    if json.loads(gh("api", api + "/latest"))["tag_name"] != "v" + match[1]:
        sys.exit("增量基版与 GitHub 最新正式版不一致。")
    drafts = [r for r in json.loads(gh("api", api + "?per_page=100"))
              if r["tag_name"] == tag and r["draft"] and not r["prerelease"]]
    if len(drafts) != 1:
        sys.exit("请先为目标提交创建唯一的正式版草稿。")
    draft = drafts[0]
    endpoint = api + "/" + str(draft["id"])
    missing = verify_assets(draft, expected, allow_missing=True)
    if missing:
        gh("release", "upload", tag, *(str(dist / n) for n in sorted(missing)), "--repo", REPO)
    verify_assets(json.loads(gh("api", endpoint)), expected)
    gh("release", "edit", tag, "--draft=false", "--latest", "--repo", REPO)
    latest = json.loads(gh("api", api + "/latest"))
    if latest["id"] != draft["id"] or latest["draft"] or latest["prerelease"]:
        sys.exit("尚未确认最新正式版，请回读 GitHub 发布状态。")
    verify_assets(latest, expected)
    print(latest["html_url"])


if __name__ == "__main__":
    publish()
