"""M1.2.3: ``core/fingerprint.py``."""

import hashlib
import os
import random
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from chromecastplaylist.core.errors import (
    MediaNotFoundError,
    MediaReadError,
)
from chromecastplaylist.core.fingerprint import (
    WINDOW,
    Fingerprinter,
    content_digest,
    format_fingerprint,
)

MIB = 1024 * 1024


def blob(size: int, seed: int = 1) -> bytes:
    return random.Random(seed).randbytes(size)  # noqa: S311 - test data


def write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def expected_digest(data: bytes) -> str:
    """The documented digest, computed independently of the implementation."""
    h = hashlib.blake2b(digest_size=16)
    windows = [data] if len(data) <= 2 * MIB else [data[:MIB], data[-MIB:]]
    for window in windows:
        h.update(len(window).to_bytes(8, "big"))
        h.update(window)
    return h.hexdigest()


@pytest.mark.parametrize(
    "size",
    [0, 1, 100, MIB - 1, MIB, MIB + 1, 2 * MIB - 1, 2 * MIB, 2 * MIB + 1, 3 * MIB, 5 * MIB + 17],
)
def test_digest_matches_the_documented_definition(tmp_path: Path, size: int) -> None:
    data = blob(size)
    path = write(tmp_path / "f.bin", data)
    got_size, digest = content_digest(path)
    assert got_size == size
    assert digest == expected_digest(data)
    assert Fingerprinter().compute(path, 12.3456) == f"1:{size}:{expected_digest(data)}:12346"


@pytest.mark.parametrize("size", [1, 1000, MIB, 2 * MIB - 1, 2 * MIB])
def test_small_files_are_hashed_whole_so_any_byte_matters(tmp_path: Path, size: int) -> None:
    data = bytearray(blob(size))
    base = content_digest(write(tmp_path / "a", bytes(data)))[1]
    for position in {0, size // 2, size - 1, min(size - 1, MIB), max(0, size - MIB)}:
        changed = bytearray(data)
        changed[position] ^= 0xFF
        assert content_digest(write(tmp_path / "b", bytes(changed)))[1] != base, position


def test_large_file_only_the_two_windows_matter(tmp_path: Path) -> None:
    size = 3 * MIB
    data = bytearray(blob(size))
    base = content_digest(write(tmp_path / "a", bytes(data)))[1]

    def digest_with(position: int) -> str:
        changed = bytearray(data)
        changed[position] ^= 0xFF
        return content_digest(write(tmp_path / "b", bytes(changed)))[1]

    for outside in (MIB, MIB + 1, 2 * MIB - 1):  # between the windows
        assert digest_with(outside) == base, outside
    for inside in (0, MIB - 1, 2 * MIB, size - 1):  # first and last byte of each window
        assert digest_with(inside) != base, inside


def test_window_boundary_just_above_two_mib(tmp_path: Path) -> None:
    size = 2 * MIB + 1
    data = bytearray(blob(size))
    base = content_digest(write(tmp_path / "a", bytes(data)))[1]
    changed = bytearray(data)
    changed[MIB] ^= 0xFF  # the one byte in neither window
    assert content_digest(write(tmp_path / "b", bytes(changed)))[1] == base
    for position in (MIB - 1, MIB + 1):
        changed = bytearray(data)
        changed[position] ^= 0xFF
        assert content_digest(write(tmp_path / "b", bytes(changed)))[1] != base


def test_size_is_part_of_the_fingerprint(tmp_path: Path) -> None:
    head = blob(MIB, 5)
    tail = blob(MIB, 6)
    a = write(tmp_path / "a", head + b"x" * 10 + tail)
    b = write(tmp_path / "b", head + b"x" * 11 + tail)
    fp = Fingerprinter()
    assert content_digest(a)[1] == content_digest(b)[1]  # the windows are identical
    assert fp.compute(a) != fp.compute(b)


def test_head_and_tail_are_not_interchangeable(tmp_path: Path) -> None:
    head, tail, middle = blob(MIB, 1), blob(MIB, 2), b"m" * MIB
    a = write(tmp_path / "a", head + middle + tail)
    b = write(tmp_path / "b", tail + middle + head)
    assert content_digest(a)[1] != content_digest(b)[1]


def test_rename_and_copy_keep_the_fingerprint(tmp_path: Path) -> None:
    data = blob(3 * MIB, 9)
    a = write(tmp_path / "movie.mkv", data)
    fp = Fingerprinter()
    first = fp.compute(a, 61.0)
    moved = tmp_path / "sub dir"
    moved.mkdir()
    b = moved / "Another Name (2020).mp4"
    a.rename(b)
    assert Fingerprinter().compute(b, 61.0) == first
    assert fp.compute(b, 61.0) == first


def test_duration_formats(tmp_path: Path) -> None:
    path = write(tmp_path / "f", b"abc")
    fp = Fingerprinter()
    digest = expected_digest(b"abc")
    assert fp.compute(path, None) == f"1:3:{digest}:-"
    assert fp.compute(path, 0.0) == f"1:3:{digest}:0"
    assert fp.compute(path, 7200.0004) == f"1:3:{digest}:7200000"
    assert fp.compute(path, 1.0006) == f"1:3:{digest}:1001"
    assert fp.compute(path, 7200.0) != fp.compute(path, 7201.0)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -1.0, -0.0001])
def test_unusable_durations_mean_unknown(bad: float) -> None:
    assert format_fingerprint(1, "d", bad) == "1:1:d:-"


@pytest.mark.parametrize("huge", [1e300, 1e308, 1.7976931348623157e308, 1e12, 10**30])
def test_huge_durations_never_raise(huge: float) -> None:
    text = format_fingerprint(1, "d", huge)
    assert text.startswith("1:1:d:")
    assert text.split(":")[3].isdigit()


def test_memo_skips_the_read_for_an_unchanged_file(tmp_path: Path) -> None:
    path = write(tmp_path / "f", blob(3 * MIB))
    fp = Fingerprinter()
    first = fp.compute(path)
    assert fp.reads == 1
    for _ in range(5):
        assert fp.compute(path) == first
    assert fp.reads == 1
    # a different duration needs no new read either, but gives a different fingerprint
    assert fp.compute(path, 5.0) != first
    assert fp.reads == 1


def test_memo_is_invalidated_by_mtime_and_by_size(tmp_path: Path) -> None:
    path = write(tmp_path / "f", blob(3 * MIB))
    fp = Fingerprinter()
    first = fp.compute(path)
    stat = path.stat()
    changed = bytearray(path.read_bytes())
    changed[0] ^= 0xFF
    path.write_bytes(bytes(changed))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    second = fp.compute(path)
    assert second != first
    assert fp.reads == 2
    path.write_bytes(bytes(changed) + b"!")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))  # same mtime, new size
    assert fp.compute(path) != second
    assert fp.reads == 3


def test_memo_is_keyed_by_path(tmp_path: Path) -> None:
    data = blob(1000)
    a, b = write(tmp_path / "a", data), write(tmp_path / "b", data)
    fp = Fingerprinter()
    assert fp.compute(a) == fp.compute(b)
    assert fp.reads == 2


def test_memo_is_bounded_and_forget_works(tmp_path: Path) -> None:
    fp = Fingerprinter(memo_limit=2)
    files = [write(tmp_path / f"f{i}", blob(100, i)) for i in range(4)]
    for path in files:
        fp.compute(path)
    assert fp.reads == 4
    fp.compute(files[3])  # still memoised
    assert fp.reads == 4
    fp.compute(files[0])  # evicted
    assert fp.reads == 5
    fp.forget(files[0])
    fp.compute(files[0])
    assert fp.reads == 6
    fp.forget()
    fp.compute(files[0])
    assert fp.reads == 7


def test_missing_directory_and_unreadable_paths_raise_typed_errors(tmp_path: Path) -> None:
    fp = Fingerprinter()
    with pytest.raises(MediaNotFoundError) as missing:
        fp.compute(tmp_path / "nope.mkv")
    assert missing.value.code == "media_not_found"
    assert "nope" not in str(missing.value) and str(tmp_path) not in str(missing.value)
    with pytest.raises(MediaReadError) as directory:
        fp.compute(tmp_path)
    assert directory.value.code == "media_unreadable"
    with pytest.raises(MediaNotFoundError):
        content_digest(tmp_path / "nope.mkv")


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs POSIX and non-root")
def test_permission_denied_is_a_read_error(tmp_path: Path) -> None:
    path = write(tmp_path / "secret", b"x")
    path.chmod(0)
    try:
        with pytest.raises(MediaReadError):
            Fingerprinter().compute(path)
    finally:
        path.chmod(0o600)


def test_broken_symlink_is_not_found(tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "missing")
    with pytest.raises(MediaNotFoundError):
        Fingerprinter().compute(link)


def test_threads_agree(tmp_path: Path) -> None:
    path = write(tmp_path / "f", blob(3 * MIB))
    fp = Fingerprinter()
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: fp.compute(path, 1.0), range(32)))
    assert len(set(results)) == 1


async def test_async_variant(tmp_path: Path) -> None:
    path = write(tmp_path / "f", blob(1000))
    fp = Fingerprinter()
    assert await fp.compute_async(path, 2.0) == fp.compute(path, 2.0)


def test_reads_at_most_two_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 64 MiB sparse file is fingerprinted by reading 2 MiB, not by reading it all."""
    path = tmp_path / "sparse.bin"
    with path.open("wb") as handle:
        handle.truncate(64 * MIB)
    read_total = 0
    original = Path.open

    class Counting:
        def __init__(self, inner):  # type: ignore[no-untyped-def]
            self.inner = inner

        def read(self, n=-1):  # type: ignore[no-untyped-def]
            nonlocal read_total
            data = self.inner.read(n)
            read_total += len(data)
            return data

        def __getattr__(self, name):  # type: ignore[no-untyped-def]
            return getattr(self.inner, name)

        def __enter__(self):  # type: ignore[no-untyped-def]
            self.inner.__enter__()
            return self

        def __exit__(self, *args):  # type: ignore[no-untyped-def]
            return self.inner.__exit__(*args)

    monkeypatch.setattr(Path, "open", lambda self, *a, **k: Counting(original(self, *a, **k)))
    size, _ = content_digest(path)
    assert size == 64 * MIB
    assert read_total == 2 * WINDOW


# ----------------------------------------------------------------------
# M1.2 tester round: independent expectations and attempts to break M1.2.
#
# Expectations here are written from the raw ffprobe JSON and from first principles, not from the
# developer's tables or helpers.


# ---------------------------------------------------------------------------------------------
# M1.2.3: fingerprint, against an independent reference implementation
# ---------------------------------------------------------------------------------------------


def reference_digest(data: bytes) -> str:
    """The documented definition: BLAKE2b-128 of length-prefixed windows."""
    windows = [data] if len(data) <= 2 * MIB else [data[:MIB], data[-MIB:]]
    h = hashlib.blake2b(digest_size=16)
    for window in windows:
        h.update(len(window).to_bytes(8, "big") + window)
    return h.hexdigest()


@pytest.mark.parametrize(
    "size",
    [0, 1, MIB - 1, MIB, MIB + 1, 2 * MIB - 1, 2 * MIB, 2 * MIB + 1, 3 * MIB],
)
def test_digest_matches_reference_at_every_boundary(tmp_path: Path, size: int) -> None:
    data = os.urandom(size)
    path = tmp_path / "f.bin"
    path.write_bytes(data)
    assert Fingerprinter().compute(path, 12.3456) == f"1:{size}:{reference_digest(data)}:12346"


def test_small_files_are_sensitive_to_every_byte_large_files_only_to_the_ends(
    tmp_path: Path,
) -> None:
    fp = Fingerprinter()
    small = bytearray(os.urandom(2 * MIB))
    a = tmp_path / "a"
    a.write_bytes(bytes(small))
    base = fp.compute(a)
    small[MIB] ^= 1  # the middle of a file that is hashed whole
    a.write_bytes(bytes(small))
    fp.forget()
    assert fp.compute(a) != base
    big = bytearray(os.urandom(4 * MIB))
    b = tmp_path / "b"
    b.write_bytes(bytes(big))
    base = fp.compute(b)
    for position in (0, MIB - 1, 3 * MIB, 4 * MIB - 1):
        changed = bytearray(big)
        changed[position] ^= 1
        b.write_bytes(bytes(changed))
        fp.forget()
        assert fp.compute(b) != base, position
    middle = bytearray(big)
    middle[2 * MIB] ^= 1  # documented: not covered
    b.write_bytes(bytes(middle))
    fp.forget()
    assert fp.compute(b) == base


def test_sparse_multi_gigabyte_file_is_cheap(tmp_path: Path) -> None:
    path = tmp_path / "sparse"
    with path.open("wb") as handle:
        handle.truncate(6 * 1024**3)
    fp = Fingerprinter()
    result = fp.compute(path)
    assert result.startswith(f"1:{6 * 1024**3}:")
    assert fp.reads == 1


def test_rename_copy_preserving_and_hardlink_keep_the_fingerprint(tmp_path: Path) -> None:
    data = os.urandom(3 * MIB)
    a = tmp_path / "a.mkv"
    a.write_bytes(data)
    fp = Fingerprinter()
    expected = fp.compute(a, 5.0)
    shutil.copy2(a, tmp_path / "copy.mkv")
    os.link(a, tmp_path / "link.mkv")
    a.rename(tmp_path / "moved.mkv")
    for name in ("copy.mkv", "link.mkv", "moved.mkv"):
        assert Fingerprinter().compute(tmp_path / name, 5.0) == expected
    assert fp.compute(tmp_path / "copy.mkv", 5.0) == expected


def test_memo_is_keyed_by_path_size_mtime(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(os.urandom(3 * MIB))
    fp = Fingerprinter()
    fp.compute(path)
    fp.compute(path)
    assert fp.reads == 1
    stat_before = path.stat()
    os.utime(path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1))
    fp.compute(path)
    assert fp.reads == 2  # mtime changed: re-read
    with path.open("ab") as handle:
        handle.write(b"x")
    fp.compute(path)
    assert fp.reads == 3  # size changed: re-read


def test_duration_formatting_edge_cases() -> None:
    assert format_fingerprint(1, "d", None) == "1:1:d:-"
    assert format_fingerprint(1, "d", float("nan")) == "1:1:d:-"
    assert format_fingerprint(1, "d", float("inf")) == "1:1:d:-"
    assert format_fingerprint(1, "d", -0.5) == "1:1:d:-"
    assert format_fingerprint(1, "d", 0.0) == "1:1:d:0"
    assert format_fingerprint(1, "d", 3600.0) == "1:1:d:3600000"
    assert format_fingerprint(1, "d", 1e300).endswith(":1000000000000000")


def test_thread_hammer_with_a_tiny_memo(tmp_path: Path) -> None:
    files = []
    for i, size in enumerate((MIB, 2 * MIB, 3 * MIB, 5 * MIB)):
        path = tmp_path / f"f{i}"
        path.write_bytes(os.urandom(size))
        files.append(path)
    expected = {p: Fingerprinter().compute(p, 1.0) for p in files}
    fp = Fingerprinter(memo_limit=2)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(100):
                for path in files:
                    assert fp.compute(path, 1.0) == expected[path]
                if (i + n) % 25 == 0:
                    fp.forget(files[i % len(files)])
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(fp._memo) <= 2


def test_directory_missing_and_unreadable_files(tmp_path: Path) -> None:
    fp = Fingerprinter()
    with pytest.raises(MediaNotFoundError):
        fp.compute(tmp_path / "nope")
    with pytest.raises(MediaReadError):
        fp.compute(tmp_path)
    if os.name == "posix" and os.getuid() != 0:
        locked = tmp_path / "locked"
        locked.write_bytes(b"x")
        locked.chmod(0)
        with pytest.raises(MediaReadError) as caught:
            fp.compute(locked)
        assert str(tmp_path) not in str(caught.value)
