"""Build or apply a VR LinkDesk APK delta using Python 3.10+ and the standard library."""
import argparse
from hashlib import sha256
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED

LIMIT = 256 * 1024 * 1024
HEADER = struct.Struct(">4s32s32sI")
RUN = struct.Struct(">iI")


def apk_bytes(path):
    if not 0 < path.stat().st_size <= LIMIT:
        raise ValueError("安装包大小超出限制")
    return path.read_bytes()


def sections(path, data):
    # Copy compressed APK entry bodies as-is, preserving the exact signed target bytes.
    with ZipFile(path) as archive:
        for item in sorted(archive.infolist(), key=lambda entry: entry.header_offset):
            if item.compress_size < 256:
                continue
            name, extra = struct.unpack_from("<HH", data, item.header_offset + 26)
            start = item.header_offset + 30 + name + extra
            yield start, item.compress_size


def write_patch(base, target, output):
    old, new = apk_bytes(base), apk_bytes(target)
    index = {sha256(old[i:i+n]).digest(): i for i, n in sections(base, old)}
    with ZipFile(output, "x", ZIP_DEFLATED) as archive, archive.open("patch.bin", "w") as patch:
        patch.write(HEADER.pack(b"VLD1", sha256(old).digest(), sha256(new).digest(), len(new)))
        cursor = 0
        for i, n in sections(target, new):
            offset = index.get(sha256(new[i:i+n]).digest())
            if offset is None:
                continue
            if i > cursor:
                patch.write(RUN.pack(-1, i - cursor))
                patch.write(new[cursor:i])
            patch.write(RUN.pack(offset, n))
            cursor = i + n
        if cursor < len(new):
            patch.write(RUN.pack(-1, len(new) - cursor))
            patch.write(new[cursor:])


def apply(base, delta, output):
    old = apk_bytes(base)
    with ZipFile(delta) as archive, archive.open("patch.bin") as patch:
        magic, source, expected, size = HEADER.unpack(patch.read(HEADER.size))
        if magic != b"VLD1" or not 0 < size <= LIMIT or source != sha256(old).digest():
            raise ValueError("增量包与原安装包不匹配")
        new = bytearray()
        while len(new) < size:
            offset, length = RUN.unpack(patch.read(RUN.size))
            if not 0 < length <= size - len(new) or offset < -1 or (offset >= 0 and offset + length > len(old)):
                raise ValueError("增量数据越界")
            chunk = patch.read(length) if offset == -1 else old[offset:offset+length]
            if len(chunk) != length:
                raise ValueError("增量数据不完整")
            new.extend(chunk)
        if patch.read(1) or sha256(new).digest() != expected:
            raise ValueError("重建安装包校验失败")
    with output.open("xb") as result:
        result.write(new)
    print("重建 APK SHA-256", expected.hex())


def build(base, target, output):
    # Use the same volume so the final link publishes a complete archive without overwriting.
    with TemporaryDirectory(dir=output.parent, prefix=".apk-delta-") as folder:
        patch = Path(folder) / "delta.zip"
        rebuilt = Path(folder) / "rebuilt.apk"
        write_patch(base, target, patch)
        apply(base, patch, rebuilt)
        if rebuilt.read_bytes() != target.read_bytes():
            raise ValueError("重建安装包与发布目标不一致")
        output.hardlink_to(patch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成或应用 VR LinkDesk 头显增量包")
    parser.add_argument("action", choices=["build", "apply"])
    parser.add_argument("base", type=Path)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    (build if args.action == "build" else apply)(args.base, args.input, args.output)
