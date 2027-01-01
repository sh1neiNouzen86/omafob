import ctypes
import signal

_PR_SET_PDEATHSIG = 1
_PR_SET_DUMPABLE = 4

# dlopen after fork() is not async-signal-safe.
try:
    _libc = ctypes.CDLL("libc.so.6", use_errno=True)
except OSError:
    _libc = None


# PR_SET_PDEATHSIG fires even when the parent is killed with SIGKILL.
def die_with_parent():
    if _libc is not None:
        _libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)


# Keeps other programs of the same user out of /proc/<pid>/mem, and secrets out
# of core dumps.
def forbid_inspection():
    if _libc is not None:
        _libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
