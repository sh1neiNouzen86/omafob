import contextlib
import json
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from . import camera, capture, clipboard, fingerprint, migration
from .accounts import merge, summarize
from .otp import SecretError
from .seal import Seal, SealError
from .vault import PassphraseError, Vault, VaultError

VAULT_MISSING = "missing"
VAULT_LOCKED = "locked"
VAULT_UNLOCKED = "unlocked"

# How a finger may open the vault. Off: never. Session: after the passphrase was
# typed once, from memory. Always: from a copy sealed on disk.
FINGER_OFF = "off"
FINGER_SESSION = "session"
FINGER_ALWAYS = "always"
_FINGER_MODES = (FINGER_OFF, FINGER_SESSION, FINGER_ALWAYS)

_LINK_SCHEMES = (migration.OTPAUTH_SCHEME, migration.MIGRATION_SCHEME)


class SessionError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# Holds the decrypted accounts while the vault is unlocked.
class Session:
    def __init__(self, vault=None):
        self._vault = vault or Vault()
        self._guard = threading.RLock()
        self._accounts = None
        self._passphrase = None
        self._auto_lock_seconds = 0
        self._auto_lock_timer = None
        self._camera = None
        # None until the panel has sent the setting.
        self._finger_mode = None
        self._finger = None
        self._finger_misses = 0
        self._reader = fingerprint.UNKNOWN
        self._probing = False
        # The passphrase while the vault is locked, when a finger may reopen it.
        self._held = None
        self._seal = Seal(self._vault.path)
        self._sealed = False
        self._seal_problem = ""

    def status(self, _request=None):
        with self._guard:
            state = {"fingerprint": self._describe_finger()}
            if self._accounts is None:
                state["vault"] = VAULT_LOCKED if self._vault.exists() else VAULT_MISSING
            else:
                state.update({"vault": VAULT_UNLOCKED, "count": len(self._accounts)})
            return state

    def create(self, request):
        with self._guard:
            if self._vault.exists():
                raise SessionError("vault-exists", "a vault already exists")
            passphrase = str(request.get("passphrase") or "")
            self._vault.save([], passphrase)
            self._adopt([], passphrase)
            return self.status()

    def unlock(self, request):
        with self._guard:
            passphrase = str(request.get("passphrase") or "")
            self._adopt(self._vault.load(passphrase), passphrase)
            return self.status()

    def lock(self, _request=None):
        with self._guard:
            self._stop_camera()
            self._stop_finger()
            if self._accounts is not None and self._may_hold():
                self._held = self._passphrase
            self._accounts = None
            self._passphrase = None
            self._cancel_auto_lock()
            return self.status()

    def codes(self, _request=None):
        with self._guard:
            self._require_unlocked()
            now = time.time()
            return {"now": now, "accounts": [self._describe(a, now) for a in self._accounts]}

    def copy(self, request):
        with self._guard:
            self._require_unlocked()
            account = self._find(request.get("id"))
            if not account.supported:
                raise SessionError("unsupported", "counter-based accounts cannot be copied yet")
            try:
                code = account.code(time.time())
            except SecretError as error:
                raise SessionError("invalid-secret", str(error)) from error
            try:
                clipboard.copy(code, self._seconds(request.get("seconds")))
            except subprocess.CalledProcessError as error:
                raise SessionError("clipboard", "wl-copy could not take the clipboard") from error
            return {"name": account.name}

    def scan(self, _request=None):
        with self._guard:
            self._require_unlocked()
            return self._absorb(capture.scan_region(capture.select_region()))

    def add(self, request):
        with self._guard:
            self._require_unlocked()
            text = str(request.get("text") or "").strip()
            if not text:
                raise SessionError("empty", "there is nothing to import")
            if urlsplit(text).scheme.lower() in _LINK_SCHEMES:
                return self._absorb([text])
            return self._absorb(capture.scan_file(text))

    def camera_start(self, request):
        with self._guard:
            self._require_unlocked()
            if self._camera is not None and not self._camera.finished:
                raise SessionError("busy", "a camera scan is already running")
            scanner = camera.FrameScanner(request.get("device"), request.get("timeout"))
            scanner.start()
            self._camera = scanner
            return {"scanning": True, "frameDirectory": scanner.frame_directory}

    def camera_frame(self, request):
        with self._guard:
            self._require_unlocked()
            if self._camera is not None:
                self._camera.submit(str(request.get("name") or ""))
            return {}

    # Reports ok with a done flag even when nothing was found.
    def camera_status(self, _request=None):
        with self._guard:
            scanner = self._camera
            if scanner is None:
                return {"scanning": False, "done": False}
            if not scanner.finished:
                return {"scanning": True, "done": False, "detected": scanner.detected, "points": scanner.points}

            self._camera = None
            payloads, message, cancelled = scanner.outcome()
            if cancelled:
                return {"scanning": False, "done": True, "cancelled": True}
            if not payloads:
                return {"scanning": False, "done": True, "message": message}
            try:
                result = self._absorb(payloads)
            except migration.ParseError as error:
                return {"scanning": False, "done": True, "message": str(error)}
            result.update({"scanning": False, "done": True})
            return result

    def camera_stop(self, _request=None):
        with self._guard:
            self._stop_camera()
            return {"scanning": False}

    def set_fingerprint(self, request):
        with self._guard:
            mode = request.get("mode")
            if mode not in _FINGER_MODES:
                raise SessionError("bad-mode", f"unknown fingerprint mode {mode!r}")
            previous, self._finger_mode = self._finger_mode, mode
            if mode == previous:
                return self.status()
            if mode == FINGER_OFF:
                self._stop_finger()
                self._held = None
            # The first mode after a start can be a default, sent before the
            # saved setting arrives, so it deletes nothing. Leaving Always does.
            if previous == FINGER_ALWAYS:
                self._drop_seal()
            if mode != FINGER_OFF:
                self._refresh_reader()
            return self.status()

    def fingerprint_probe(self, _request=None):
        with self._guard:
            self._refresh_reader()
            return self.status()

    def fingerprint_start(self, _request=None):
        with self._guard:
            if self._accounts is not None or self._finger_mode in (None, FINGER_OFF):
                return self.status()
            if self._finger is not None and not self._finger.finished:
                return self.status()
            self._stop_finger()
            if not self._armed():
                self._refresh_reader()
                return self.status()
            self._finger = fingerprint.Scanner(fingerprint.MISS_LIMIT - self._finger_misses)
            self._finger.start()
            return self.status()

    # Opens the vault once the reader has reported a match.
    def fingerprint_status(self, _request=None):
        with self._guard:
            scanner = self._finger
            if scanner is None or not scanner.finished:
                return self.status()
            matched, message = scanner.matched, scanner.message
            exhausted = self._stop_finger()
            if matched and self._accounts is None:
                self._unlock_by_finger()
            elif exhausted:
                message = "too many misses, enter the passphrase"
            result = self.status()
            if message:
                result["message"] = message
            return result

    def fingerprint_stop(self, _request=None):
        with self._guard:
            self._stop_finger()
            return self.status()

    def remove(self, request):
        with self._guard:
            self._require_unlocked()
            account = self._find(request.get("id"))
            remaining = [entry for entry in self._accounts if entry.id != account.id]
            self._vault.save(remaining, self._passphrase, keep_previous=False)
            self._accounts = remaining
            self._touch()
            return {"removed": account.name, "count": len(remaining)}

    def set_auto_lock(self, request):
        with self._guard:
            self._auto_lock_seconds = self._seconds(request.get("seconds"))
            self._touch()
            return {"seconds": self._auto_lock_seconds}

    def set_passphrase(self, request):
        with self._guard:
            self._require_unlocked()
            if str(request.get("current") or "") != self._passphrase:
                raise SessionError("wrong-current", "the current passphrase is wrong")
            following = str(request.get("next") or "")
            self._vault.save(self._accounts, following)
            self._passphrase = following
            self._drop_seal()
            self._arm()
            self._touch()
            return {}

    # -- internals ---------------------------------------------------------

    def _adopt(self, accounts, passphrase, sealed=False):
        self._stop_finger()
        self._accounts = accounts
        self._passphrase = passphrase
        self._held = None
        self._sealed = sealed
        self._finger_misses = 0
        if self._finger_mode not in (None, FINGER_OFF):
            self._refresh_reader()
        self._arm()
        self._touch()

    def _describe_finger(self):
        scanner = self._finger
        scanning = scanner is not None and not scanner.finished
        return {
            "reader": self._reader,
            "armed": self._armed(),
            "scanning": scanning,
            "hint": scanner.hint if scanning else "",
            "problem": self._seal_problem,
        }

    def _armed(self):
        if self._finger_mode in (None, FINGER_OFF):
            return False
        return self._held is not None or (self._finger_mode == FINGER_ALWAYS and self._seal.exists())

    # Without a usable reader there is no reason to keep the passphrase.
    def _may_hold(self):
        return (
            self._finger_mode in (FINGER_SESSION, FINGER_ALWAYS)
            and self._reader == fingerprint.READY
            and not self._sealed
        )

    def _refresh_reader(self):
        if self._probing:
            return
        self._probing = True
        threading.Thread(target=self._probe_reader, daemon=True).start()

    def _probe_reader(self):
        reader = fingerprint.UNKNOWN
        try:
            reader = fingerprint.probe()
        finally:
            with self._guard:
                self._probing = False
                self._note_reader(reader)
                self._arm()

    # A probe that failed says nothing about the reader.
    def _note_reader(self, reader):
        if reader != fingerprint.UNKNOWN:
            self._reader = reader

    # Brings the sealed copy in line with the setting. Needs the passphrase.
    def _arm(self):
        if self._accounts is None or self._finger_mode is None:
            return
        if self._finger_mode != FINGER_ALWAYS:
            self._drop_seal()
            return
        if self._sealed or self._reader != fingerprint.READY:
            return
        try:
            self._seal.store(self._passphrase)
            self._sealed = True
            self._seal_problem = ""
        except SealError as error:
            self._drop_seal()
            self._seal_problem = str(error)

    def _drop_seal(self):
        self._seal.forget()
        self._sealed = False
        self._seal_problem = ""

    # True once the misses add up to the limit.
    def _stop_finger(self):
        scanner, self._finger = self._finger, None
        if scanner is None:
            return False
        scanner.stop()
        self._note_reader(scanner.reader)
        self._finger_misses += scanner.misses
        if self._finger_misses < fingerprint.MISS_LIMIT:
            return False
        self._held = None
        self._drop_seal()
        return True

    def _unlock_by_finger(self):
        sealed = self._held is None
        try:
            passphrase = self._seal.open() if sealed else self._held
            accounts = self._vault.load(passphrase)
        # systemd may only be slow to answer, so the sealed copy stays. Typing
        # the passphrase replaces it in case it is broken for good.
        except SealError as error:
            raise SessionError("fingerprint-failed", str(error)) from error
        except PassphraseError as error:
            self._held = None
            self._drop_seal()
            raise SessionError("fingerprint-stale", "the saved passphrase no longer works") from error
        self._adopt(accounts, passphrase, sealed)

    def _require_unlocked(self):
        if self._accounts is None:
            raise SessionError("locked", "the vault is locked")

    def _find(self, identifier):
        for account in self._accounts:
            if account.id == identifier:
                return account
        raise SessionError("not-found", "that account is no longer in the vault")

    def _describe(self, account, now):
        entry = {
            "id": account.id,
            "issuer": account.issuer,
            "label": account.label,
            "name": account.name,
            "type": account.type,
            "digits": account.digits,
            "period": account.period,
            "supported": account.supported,
            "expiresAt": account.expires_at(now),
            "code": None,
            "error": None,
        }
        if not account.supported:
            entry["error"] = "counter-based"
            return entry
        try:
            entry["code"] = account.code(now)
        except SecretError as error:
            entry["error"] = str(error)
        return entry

    def _absorb(self, payloads):
        if not payloads:
            raise SessionError("no-qr", "no QR code was found there")
        incoming = migration.parse_many(payloads)
        merged, added = merge(self._accounts, incoming)
        if added:
            self._vault.save(merged, self._passphrase)
            self._accounts = merged
        self._touch()
        return summarize(incoming, added)

    @staticmethod
    def _seconds(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    def _touch(self):
        self._cancel_auto_lock()
        if self._accounts is None or self._auto_lock_seconds <= 0:
            return
        self._auto_lock_timer = threading.Timer(self._auto_lock_seconds, self.lock)
        self._auto_lock_timer.daemon = True
        self._auto_lock_timer.start()

    def _stop_camera(self):
        if self._camera is not None:
            self._camera.stop()
            self._camera = None

    def _cancel_auto_lock(self):
        if self._auto_lock_timer is not None:
            self._auto_lock_timer.cancel()
            self._auto_lock_timer = None


COMMANDS = {
    "status": Session.status,
    "create": Session.create,
    "unlock": Session.unlock,
    "lock": Session.lock,
    "codes": Session.codes,
    "copy": Session.copy,
    "scan": Session.scan,
    "add": Session.add,
    "remove": Session.remove,
    "cameraStart": Session.camera_start,
    "cameraStatus": Session.camera_status,
    "cameraFrame": Session.camera_frame,
    "cameraStop": Session.camera_stop,
    "setAutoLock": Session.set_auto_lock,
    "setPassphrase": Session.set_passphrase,
    "setFingerprint": Session.set_fingerprint,
    "fingerprintProbe": Session.fingerprint_probe,
    "fingerprintStart": Session.fingerprint_start,
    "fingerprintStatus": Session.fingerprint_status,
    "fingerprintStop": Session.fingerprint_stop,
}

_ERROR_CODES = (
    (SessionError, None),
    (PassphraseError, "bad-passphrase"),
    (camera.CameraError, "camera"),
    (capture.CaptureCancelled, "cancelled"),
    (capture.CaptureError, "capture-failed"),
    (migration.ParseError, "unreadable"),
    (clipboard.ClipboardError, "clipboard"),
    (VaultError, "vault-error"),
)


def _respond(sequence, payload=None, message=None, code=None):
    response = {"ok": message is None}
    if sequence is not None:
        response["seq"] = sequence
    if message is None:
        response.update(payload or {})
    else:
        response["error"] = code or "error"
        response["message"] = message
    return response


# The reply carries vault state.
def _failure(session, sequence, error, code):
    response = _respond(sequence, message=str(error) or error.__class__.__name__, code=code)
    response.update(session.status())
    return response


def _run(session, request):
    sequence = request.get("seq")
    try:
        command = COMMANDS.get(str(request.get("cmd") or ""))
        if command is None:
            raise SessionError("unknown-command", f"unknown command {request.get('cmd')!r}")
        return _respond(sequence, command(session, request) or {})
    except Exception as error:
        for kind, code in _ERROR_CODES:
            if isinstance(error, kind):
                return _failure(session, sequence, error, code or getattr(error, "code", "error"))
        return _failure(session, sequence, error, "error")


def serve(source=None, sink=None, vault=None):
    source = source or sys.stdin
    sink = sink or sys.stdout
    session = Session(vault)

    # SIGTERM would skip the finally below and leave the camera on.
    def shutdown(_signum, _frame):
        raise SystemExit(0)

    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGTERM, shutdown)

    try:
        _serve_loop(session, source, sink)
    finally:
        session.camera_stop()
        session.fingerprint_stop()
    return 0


def _serve_loop(session, source, sink):
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("a request must be a JSON object")
        except ValueError as error:
            response = _respond(None, message=str(error), code="bad-request")
        else:
            response = _run(session, request)
        sink.write(json.dumps(response) + "\n")
        sink.flush()
