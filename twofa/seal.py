import os
import subprocess
import tempfile
from pathlib import Path

_TIMEOUT = 5
# Bound into the ciphertext. A credential sealed under another name will not open.
_CREDENTIAL = "omafob-vault"
_TOOL = ["systemd-creds", "--user", "--no-ask-password", f"--name={_CREDENTIAL}"]


class SealError(Exception):
    pass


def _run(arguments, payload):
    try:
        result = subprocess.run(
            _TOOL + arguments,
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_TIMEOUT,
            check=False,
        )
    except FileNotFoundError as error:
        raise SealError("systemd-creds is not installed") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SealError("systemd-creds did not answer") from error
    if result.returncode != 0 or not result.stdout:
        raise SealError("systemd-creds refused")
    return result.stdout


# The vault passphrase, encrypted to this user on this machine. The key belongs
# to root, or to the TPM where there is one, and systemd applies it on request.
class Seal:
    def __init__(self, vault_path):
        self.path = Path(vault_path).with_name(Path(vault_path).name + ".sealed")

    def exists(self):
        return self.path.is_file()

    def forget(self):
        self.path.unlink(missing_ok=True)

    def open(self):
        try:
            blob = self.path.read_bytes()
        except OSError as error:
            raise SealError("the sealed passphrase is unreadable") from error
        try:
            return _run(["decrypt", "-", "-"], blob).decode("utf-8")
        except UnicodeDecodeError as error:
            raise SealError("the sealed passphrase is unreadable") from error

    def store(self, passphrase):
        blob = _run(["encrypt", "-", "-"], passphrase.encode("utf-8"))
        try:
            handle, staged = tempfile.mkstemp(dir=self.path.parent, prefix=".sealed-")
        except OSError as error:
            raise SealError("the sealed passphrase could not be written") from error
        try:
            with os.fdopen(handle, "wb") as sink:
                sink.write(blob)
                sink.flush()
                os.fsync(sink.fileno())
            os.replace(staged, self.path)
        except OSError as error:
            Path(staged).unlink(missing_ok=True)
            raise SealError("the sealed passphrase could not be written") from error
