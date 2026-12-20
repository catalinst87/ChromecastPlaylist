"""Windows job objects: the Windows stand-in for ffmpeg's own process group (M9.1.2).

POSIX starts each ffmpeg/ffprobe in its own session and kills the group. Windows has no process
groups that can be killed as a whole, so :func:`adopt` puts each started tool into its own job
object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``, and :func:`kill` terminates the job (the tool
and anything it started) and closes the handle. Because the job kills on close, the tools also die
when the app exits or crashes: Windows closes the app's handles. Off Windows both functions do
nothing (``kill`` returns False), so callers keep their POSIX path unchanged.

The Win32 calls sit behind the small :class:`JobApi` protocol; tests swap ``_api`` for a fake.

shortcut: the tool is adopted just after it starts, so a child it spawns in the first
microseconds escapes the job (ffmpeg and ffprobe start none); upgrade to ``CREATE_SUSPENDED`` plus
``ResumeThread`` if a tool that forks at start is ever run.
"""

import ctypes
import logging
import sys
from typing import Any, Protocol

log = logging.getLogger(__name__)

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
CREATE_NO_WINDOW = 0x08000000  # subprocess.CREATE_NO_WINDOW, which exists on Windows only


class JobApi(Protocol):
    """The Win32 calls used here; handles are plain ints. Failures raise ``OSError``."""

    def create_job(self) -> int:
        """A new job object that kills its processes when its last handle closes."""
        ...

    def assign(self, job: int, pid: int) -> None: ...

    def terminate(self, job: int) -> None: ...

    def close(self, handle: int) -> None: ...


class _BasicLimit(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = tuple(
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    )


class ExtendedLimit(ctypes.Structure):
    """``JOBOBJECT_EXTENDED_LIMIT_INFORMATION`` (144 bytes on 64-bit Windows)."""

    _fields_ = (
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class Win32JobApi:
    """:class:`JobApi` over ``kernel32`` (Windows only)."""

    _k: Any  # ctypes.WinDLL, which the Linux type stubs do not define

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("job objects exist on Windows only")
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
        k.CreateJobObjectW.restype = handle
        k.SetInformationJobObject.argtypes = (handle, ctypes.c_int, ctypes.c_void_p, dword)
        k.SetInformationJobObject.restype = boolean
        k.OpenProcess.argtypes = (dword, boolean, dword)
        k.OpenProcess.restype = handle
        k.AssignProcessToJobObject.argtypes = (handle, handle)
        k.AssignProcessToJobObject.restype = boolean
        k.TerminateJobObject.argtypes = (handle, ctypes.c_uint)
        k.TerminateJobObject.restype = boolean
        k.CloseHandle.argtypes = (handle,)
        k.CloseHandle.restype = boolean
        self._k = k

    @staticmethod
    def _check(ok: object) -> None:
        if not ok:
            if sys.platform == "win32":  # keeps mypy on Linux from checking a Windows-only name
                raise ctypes.WinError(ctypes.get_last_error())
            raise OSError("a Win32 call failed")

    def create_job(self) -> int:
        job = self._k.CreateJobObjectW(None, None)
        self._check(job)
        info = ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            self._check(
                self._k.SetInformationJobObject(
                    job,
                    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                )
            )
        except OSError:
            self._k.CloseHandle(job)
            raise
        return int(job)

    def assign(self, job: int, pid: int) -> None:
        process = self._k.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        self._check(process)
        try:
            self._check(self._k.AssignProcessToJobObject(job, process))
        finally:
            self._k.CloseHandle(process)

    def terminate(self, job: int) -> None:
        self._check(self._k.TerminateJobObject(job, 1))

    def close(self, handle: int) -> None:
        self._check(self._k.CloseHandle(handle))


def creationflags() -> int:
    """``creationflags`` for every child process the app starts (BF9.1).

    The Windows app has no console, so each console tool (ffmpeg, ffprobe, shutdown.exe) would
    open a console window of its own; ``CREATE_NO_WINDOW`` stops that. 0 (the default) elsewhere.
    """
    return CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _load() -> JobApi | None:
    if sys.platform != "win32":
        return None
    try:
        return Win32JobApi()
    except OSError:
        log.warning("Windows job objects are not available; ffmpeg children are killed one by one")
        return None


_api: JobApi | None = _load()
_jobs: dict[int, int] = {}
"""Job handle per adopted pid. Touched from the actor loop and executor threads: only single
``dict`` operations (atomic in CPython), and each pid is adopted and killed by one caller."""


def adopt(pid: int) -> None:
    """Put the just-started process ``pid`` into a new kill-on-close job (Windows; else nothing).

    Never raises: a failure is logged and :func:`kill` then reports False, so the caller falls
    back to killing the process alone.
    """
    api = _api
    if api is None:
        return
    try:
        job = api.create_job()
    except OSError:
        log.warning("could not create a job object for a child process")
        return
    try:
        api.assign(job, pid)
    except OSError:  # the process is gone already, or a job that forbids nesting (before Win 8)
        log.warning("could not put a child process into its job object")
        _close(api, job)
        return
    old = _jobs.pop(pid, None)
    if old is not None:  # a reused pid whose job was never killed: release it
        _close(api, old)
    _jobs[pid] = job


def kill(pid: int) -> bool:
    """Terminate the job of ``pid`` and release it; True if ``pid`` had one. Safe to call twice.

    Also right after the process exited (it releases the handle and kills leftovers).
    """
    api = _api
    job = _jobs.pop(pid, None)
    if api is None or job is None:
        return False
    try:
        api.terminate(job)
    except OSError:
        log.debug("terminating a job object failed (closing it kills the rest)")
    _close(api, job)
    return True


def _close(api: JobApi, handle: int) -> None:
    try:
        api.close(handle)
    except OSError:
        log.debug("closing a job object handle failed")


__all__ = ["CREATE_NO_WINDOW", "JobApi", "Win32JobApi", "adopt", "creationflags", "kill"]
