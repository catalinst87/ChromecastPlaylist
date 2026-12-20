"""Copy files out of an RPM package without rpm2cpio/cpio (BF13).

    python3 -I extract-rpm.py PACKAGE.rpm MEMBER=DEST [MEMBER=DEST ...]

MEMBER is the path inside the package (for example ./usr/lib64/libxcb-cursor.so.0.0.0), DEST the
file to write. Only regular files; the build fails if a member is missing. Handles the RPM v3/v4
layout (lead, signature header padded to 8 bytes, main header) with an xz or gzip payload in
cpio "newc" format, which is what EL8 packages use.
"""

import gzip
import lzma
import struct
import sys
from pathlib import Path

LEAD_SIZE = 96
HEADER_MAGIC = b"\x8e\xad\xe8\x01"
CPIO_MAGIC = b"070701"
CPIO_HEADER_SIZE = 110
S_IFMT = 0o170000
S_IFREG = 0o100000


def _header_end(data: bytes, offset: int) -> int:
    if data[offset : offset + 4] != HEADER_MAGIC:
        raise ValueError("not an RPM header")
    count, size = struct.unpack(">II", data[offset + 8 : offset + 16])
    return offset + 16 + 16 * count + size


def payload(data: bytes) -> bytes:
    """The decompressed cpio archive of an RPM package."""
    if data[:4] != b"\xed\xab\xee\xdb":
        raise ValueError("not an RPM package")
    signature_end = _header_end(data, LEAD_SIZE)
    start = _header_end(data, signature_end + (-signature_end % 8))
    body = data[start:]
    if body.startswith(b"\xfd7zXZ\x00"):
        return lzma.decompress(body)
    if body.startswith(b"\x1f\x8b"):
        return gzip.decompress(body)
    raise ValueError("unsupported RPM payload compression")


def regular_files(archive: bytes) -> dict[str, bytes]:
    """Regular files of a cpio newc archive, by name."""
    files: dict[str, bytes] = {}
    pos = 0
    while True:
        header = archive[pos : pos + CPIO_HEADER_SIZE]
        if header[:6] != CPIO_MAGIC:
            raise ValueError("bad cpio header")
        fields = [int(header[6 + 8 * i : 14 + 8 * i], 16) for i in range(13)]
        mode, size, name_size = fields[1], fields[6], fields[11]
        name_start = pos + CPIO_HEADER_SIZE
        name = archive[name_start : name_start + name_size - 1].decode()
        data_start = name_start + name_size + (-(CPIO_HEADER_SIZE + name_size) % 4)
        if name == "TRAILER!!!":
            return files
        if mode & S_IFMT == S_IFREG:
            files[name] = archive[data_start : data_start + size]
        pos = data_start + size + (-size % 4)


def main(argv: list[str]) -> int:
    if len(argv) < 2 or any("=" not in pair for pair in argv[1:]):
        sys.stderr.write(__doc__ or "")
        return 2
    files = regular_files(payload(Path(argv[0]).read_bytes()))
    for pair in argv[1:]:
        member, dest = pair.split("=", 1)
        if member not in files:
            sys.stderr.write(f"{argv[0]}: no regular file {member}\n")
            return 1
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(files[member])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
