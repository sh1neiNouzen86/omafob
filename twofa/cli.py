import argparse
import getpass
import sys
import time
from urllib.parse import urlsplit

from . import VERSION, camera, capture, fingerprint, migration, protocol
from .accounts import merge, summarize
from .process import forbid_inspection
from .seal import Seal, SealError
from .vault import PassphraseError, Vault, VaultError


class CliError(Exception):
    pass


def _ask(prompt="Vault passphrase: "):
    return getpass.getpass(prompt)


def _ask_new():
    passphrase = _ask("New passphrase: ")
    if passphrase != _ask("Repeat passphrase: "):
        raise CliError("the passphrases do not match")
    return passphrase


def _say(text):
    print(text, file=sys.stderr)


# The panel seals the passphrase when fingerprint unlock is set to Always.
# Returns None when only typing it will do.
def _open_by_finger(vault):
    seal = Seal(vault.path)
    if not seal.exists() or fingerprint.probe() != fingerprint.READY:
        return None

    scanner = fingerprint.Scanner()
    scanner.start()
    _say("Touch the fingerprint reader, or press Ctrl+C to type the passphrase.")
    shown = ""
    try:
        while not scanner.finished:
            if scanner.hint and scanner.hint != shown:
                _say(f"  {scanner.hint}")
            shown = scanner.hint
            time.sleep(0.1)
        matched = scanner.matched
    except KeyboardInterrupt:
        _say("")
        return None
    finally:
        scanner.stop()

    if scanner.misses >= fingerprint.MISS_LIMIT:
        seal.forget()
    if not matched:
        _say(f"omafob: {scanner.message or 'no finger was recognized'}")
        return None
    try:
        passphrase = seal.open()
        return vault.load(passphrase), passphrase
    except SealError as error:
        _say(f"omafob: {error}")
        return None
    except PassphraseError:
        seal.forget()
        _say("omafob: the saved passphrase no longer works")
        return None


def _open(vault, by_finger=True):
    if not vault.exists():
        raise CliError("no vault yet. run `omafob scan` or `omafob add <link>` to create one")
    opened = _open_by_finger(vault) if by_finger else None
    if opened:
        return opened
    passphrase = _ask()
    return vault.load(passphrase), passphrase


def _open_or_create(vault):
    if vault.exists():
        return _open(vault)
    print(f"Creating a new vault at {vault.path}")
    passphrase = _ask_new()
    vault.save([], passphrase)
    return [], passphrase


def _matching(accounts, query):
    needle = query.lower()
    return [account for account in accounts if needle in account.name.lower()]


def _sole(accounts, query):
    found = _matching(accounts, query)
    if not found:
        raise CliError(f"no account matches {query!r}")
    if len(found) > 1:
        names = ", ".join(account.name for account in found)
        raise CliError(f"{query!r} matches several accounts: {names}")
    return found[0]


def _report(result):
    print(f"Imported {result['added']}, already present {result['skipped']}")
    for name in result["names"]:
        print(f"  {name}")
    if result["unsupported"]:
        print(f"{result['unsupported']} counter-based account(s) stored but not yet generated")


def _import(vault, payloads):
    accounts, passphrase = _open_or_create(vault)
    incoming = migration.parse_many(payloads)
    merged, added = merge(accounts, incoming)
    if added:
        vault.save(merged, passphrase)
    _report(summarize(incoming, added))
    return 0


def command_status(vault, _args):
    print(f"{vault.path}: {'present' if vault.exists() else 'missing'}")
    return 0


def command_list(vault, _args):
    accounts, _ = _open(vault)
    if not accounts:
        print("The vault is empty.")
        return 0
    width = max(len(account.name) for account in accounts)
    for account in accounts:
        kind = account.type if account.supported else f"{account.type} (not generated)"
        print(f"{account.name.ljust(width)}  {kind}  {account.digits} digits  {account.period}s")
    return 0


def command_code(vault, args):
    accounts, _ = _open(vault)
    account = _sole(accounts, args.query)
    if not account.supported:
        raise CliError(f"{account.name} is counter-based and is not generated yet")
    now = time.time()
    print(f"{account.code(now)}  {account.name}  {int(account.expires_at(now) - now)}s left")
    return 0


def command_add(vault, args):
    text = args.source.strip()
    if urlsplit(text).scheme.lower() in (migration.OTPAUTH_SCHEME, migration.MIGRATION_SCHEME):
        return _import(vault, [text])
    payloads = capture.scan_file(text)
    if not payloads:
        raise CliError("no QR code was found in that image")
    return _import(vault, payloads)


def command_scan(vault, _args):
    payloads = capture.scan_region(capture.select_region())
    if not payloads:
        raise CliError("no QR code was found in that region")
    return _import(vault, payloads)


def command_camera(vault, args):
    scanner = camera.Scanner(args.device, args.timeout)
    scanner.start()
    print("Hold the QR up to your camera…")
    try:
        while not scanner.finished:
            time.sleep(0.2)
    finally:
        scanner.stop()

    payloads, message, _ = scanner.outcome()
    if not payloads:
        raise CliError(message or "nothing was scanned")
    return _import(vault, payloads)


def command_remove(vault, args):
    accounts, passphrase = _open(vault)
    account = _sole(accounts, args.query)
    vault.save([entry for entry in accounts if entry.id != account.id], passphrase)
    print(f"Removed {account.name}")
    return 0


def command_passwd(vault, _args):
    # A finger alone may not replace the passphrase.
    accounts, _ = _open(vault, by_finger=False)
    passphrase = _ask_new()
    vault.save(accounts, passphrase)
    seal = Seal(vault.path)
    if seal.exists():
        seal.forget()
        try:
            seal.store(passphrase)
        except SealError as error:
            _say(f"omafob: fingerprint unlock is off until you type the passphrase in the panel: {error}")
    print("Passphrase changed.")
    return 0


def command_agent(vault, _args):
    forbid_inspection()
    return protocol.serve(vault=vault)


def build_parser():
    parser = argparse.ArgumentParser(prog="omafob", description="Two-factor codes for the Omarchy bar")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--vault", help="path to the encrypted vault")

    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show where the vault lives and whether it exists")
    commands.add_parser("list", help="list stored accounts")
    commands.add_parser("scan", help="import from a QR code on screen")

    webcam = commands.add_parser("camera", help="import by holding a QR up to the webcam")
    webcam.add_argument("--device", help="video device, e.g. /dev/video0")
    webcam.add_argument("--timeout", type=int, default=camera.DEFAULT_TIMEOUT, help="seconds to watch for")
    commands.add_parser("passwd", help="change the vault passphrase")
    commands.add_parser("agent", help="serve the JSON protocol the bar widget speaks")

    add = commands.add_parser("add", help="import from an otpauth link or an image file")
    add.add_argument("source")

    code = commands.add_parser("code", help="print the current code for one account")
    code.add_argument("query")

    remove = commands.add_parser("remove", help="delete one account")
    remove.add_argument("query")

    return parser


HANDLERS = {
    "status": command_status,
    "list": command_list,
    "code": command_code,
    "add": command_add,
    "scan": command_scan,
    "camera": command_camera,
    "remove": command_remove,
    "passwd": command_passwd,
    "agent": command_agent,
}


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return HANDLERS[args.command](Vault(args.vault), args)
    except (CliError, VaultError, camera.CameraError, capture.CaptureError, migration.ParseError) as error:
        print(f"omafob: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
