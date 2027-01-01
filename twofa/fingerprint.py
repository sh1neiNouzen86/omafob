import os
import pwd
import re
import shutil
import subprocess
import threading
import time

from .process import die_with_parent

# What the reader can do right now.
UNKNOWN = "unknown"
ABSENT = "absent"
UNENROLLED = "unenrolled"
READY = "ready"

DEFAULT_TIMEOUT = 60
# Misses in a row before only the passphrase will do.
MISS_LIMIT = 5

_LIST = "fprintd-list"
_VERIFY = "fprintd-verify"
# Without `-f any` only the first enrolled finger is checked.
_VERIFY_ARGS = ["-f", "any"]
_LID = "omarchy-hw-laptop-closed"

_PROBE_TIMEOUT = 10
_MISS_PAUSE = 0.5
_BUSY_PAUSE = 1
_FAILURE_LIMIT = 3

_MATCH = "match"
_MISS = "miss"
_BUSY = "busy"
_DENIED = "denied"
_FAILED = "failed"

_RESULT = re.compile(r"Verify result: (\S+) \((done|not done)\)")
_ENROLLED = re.compile(r"^\s*-\s*#\d+:", re.MULTILINE)

_NOT_RECOGNIZED = "not recognized, try again"
_IN_USE = "waiting for the fingerprint reader, something else is using it"
_HINTS = {
    "verify-retry-scan": "that did not read, try again",
    "verify-swipe-too-short": "too short, swipe again",
    "verify-finger-not-centered": "center your finger and try again",
    "verify-remove-and-retry": "lift your finger and try again",
    "verify-too-fast": "too fast, try again",
}
_MESSAGES = {
    ABSENT: "the fingerprint reader is not available",
    UNENROLLED: "no finger is enrolled",
    _DENIED: "this session may not use the fingerprint reader",
    _FAILED: "the fingerprint reader stopped responding",
}


# The daemon's messages are matched below, so they must not be translated.
def _environment():
    return {**os.environ, "LC_ALL": "C"}


def _lid_closed():
    if shutil.which(_LID) is None:
        return False
    try:
        result = subprocess.run(
            [_LID],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


# Starts fprintd when it is not running, so never call this on the protocol thread.
def probe():
    if shutil.which(_LIST) is None or shutil.which(_VERIFY) is None or _lid_closed():
        return ABSENT
    try:
        result = subprocess.run(
            [_LIST, pwd.getpwuid(os.getuid()).pw_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=_environment(),
            timeout=_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, KeyError, subprocess.TimeoutExpired):
        return UNKNOWN

    text = result.stdout.decode("utf-8", "replace")
    if _ENROLLED.search(text):
        return READY
    if "has no fingers enrolled" in text:
        return UNENROLLED
    if "No devices available" in text or "NoSuchDevice" in text:
        return ABSENT
    return UNKNOWN


# fprintd-verify in a thread, polled through finished and matched.
class Scanner:
    def __init__(self, attempts=MISS_LIMIT, timeout=DEFAULT_TIMEOUT):
        self._attempts = max(1, int(attempts))
        self._timeout = timeout
        self._guard = threading.Lock()
        self._stopped = threading.Event()
        self._process = None
        self._finished = False
        self._matched = False
        self._misses = 0
        self._hint = ""
        self._message = None
        self._reader = UNKNOWN

    @property
    def finished(self):
        with self._guard:
            return self._finished

    # A match that arrives after stop() does not count.
    @property
    def matched(self):
        with self._guard:
            return self._matched and not self._stopped.is_set()

    @property
    def misses(self):
        with self._guard:
            return self._misses

    @property
    def hint(self):
        with self._guard:
            return self._hint

    @property
    def message(self):
        with self._guard:
            return self._message

    @property
    def reader(self):
        with self._guard:
            return self._reader

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    # fprintd frees the reader as soon as the child is off the bus.
    def stop(self):
        self._stopped.set()
        with self._guard:
            process = self._process
        if process is not None and process.poll() is None:
            process.terminate()

    def _run(self):
        verdict = None
        try:
            verdict = ABSENT if _lid_closed() else self._watch()
        except Exception:
            verdict = _FAILED
        finally:
            with self._guard:
                self._matched = verdict == _MATCH
                self._message = _MESSAGES.get(verdict)
                if verdict in (ABSENT, UNENROLLED):
                    self._reader = verdict
                self._finished = True

    # None means it was stopped, ran out of time or ran out of attempts.
    def _watch(self):
        deadline = time.monotonic() + self._timeout
        failures = 0
        while not self._stopped.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            verdict = self._verify(remaining)
            if verdict == _MISS:
                if self.misses >= self._attempts:
                    return None
                self._stopped.wait(_MISS_PAUSE)
            elif verdict == _BUSY:
                self._set_hint(_IN_USE)
                self._stopped.wait(_BUSY_PAUSE)
            elif verdict == _FAILED:
                failures += 1
                if time.monotonic() >= deadline:
                    return None
                if failures >= _FAILURE_LIMIT:
                    return _FAILED
                self._stopped.wait(0.5 * failures)
            else:
                return verdict
        return None

    def _verify(self, remaining):
        process = self._spawn()
        if process is None:
            return None
        expiry = threading.Timer(remaining, process.terminate)
        expiry.daemon = True
        expiry.start()
        verdict = None
        try:
            for line in process.stdout:
                verdict = self._read(line.decode("utf-8", "replace").strip())
                if verdict is not None:
                    break
        finally:
            expiry.cancel()
            _reap(process)
            process.stdout.close()
        return verdict or _FAILED

    def _spawn(self):
        with self._guard:
            if self._stopped.is_set():
                return None
            self._process = subprocess.Popen(
                [_VERIFY, *_VERIFY_ARGS],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=_environment(),
                preexec_fn=die_with_parent,
            )
            return self._process

    def _read(self, line):
        result = _RESULT.fullmatch(line)
        if result:
            return self._read_result(result.group(1), result.group(2) == "done")
        if line == "Verify started!":
            with self._guard:
                self._reader = READY
                if self._hint == _IN_USE:
                    self._hint = ""
            return None
        if "PermissionDenied" in line or "Not Authorized" in line:
            return _DENIED
        if line.startswith("failed to claim device:"):
            return _BUSY if "AlreadyInUse" in line else _FAILED
        if line.startswith("Impossible to verify:"):
            return ABSENT if "NoSuchDevice" in line or "No devices available" in line else _FAILED
        if line.startswith("No fingers enrolled") or "NoEnrolledPrints" in line:
            return UNENROLLED
        return None

    def _read_result(self, name, done):
        if name == "verify-match":
            return _MATCH if done else None
        if name == "verify-no-match":
            with self._guard:
                self._misses += 1
                self._hint = _NOT_RECOGNIZED
            return _MISS
        if name in _HINTS:
            self._set_hint(_HINTS[name])
        return _FAILED if done else None

    def _set_hint(self, text):
        with self._guard:
            self._hint = text


# After a result the child still has to hand the reader back.
def _reap(process):
    for give_up in (process.terminate, process.kill):
        try:
            process.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            give_up()
    process.wait()
