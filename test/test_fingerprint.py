import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from twofa import cli, fingerprint, protocol
from twofa.accounts import Account
from twofa.seal import Seal, SealError
from twofa.vault import Vault

PASSPHRASE = "a passphrase that must never leak"
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

STARTED = "Using device /net/reactivated/Fprint/Device/0\nVerify started!\nVerifying: any\n"
MATCH = STARTED + "Verify result: verify-match (done)\n"
MISS = STARTED + "Verify result: verify-no-match (done)\n"
WAITING = STARTED + "HOLD\n"
BUSY = (
    "Using device /net/reactivated/Fprint/Device/0\n"
    "failed to claim device: GDBus.Error:net.reactivated.Fprint.Error.AlreadyInUse: Device was already claimed\n"
)
ENROLLED = "found 1 devices\nFingerprints for user me on Some Reader (press):\n - #0: right-index-finger\n"
NOT_ENROLLED = "found 1 devices\nUser me has no fingers enrolled for Some Reader.\n"

# Plays the next file in plan/. HOLD waits for a finger that never comes.
FAKE_VERIFY = """#!/bin/bash
echo "$*" >>"{root}/verify.log"
count=$(cat "{root}/count" 2>/dev/null || echo 0)
echo $((count + 1)) >"{root}/count"
while IFS= read -r line; do
  [[ $line == HOLD ]] && exec sleep 30
  echo "$line"
done <"{root}/plan/$count" 2>/dev/null
"""
FAKE_CREDS = """#!/bin/bash
echo "$*" >>"{root}/creds.log"
[[ -e "{root}/creds-broken" ]] && exit 1
case "$*" in
  *" encrypt "*) printf 'sealed:'; base64 -w0 ;;
  *" decrypt "*) tail -c +8 | base64 -d ;;
esac
"""


class FingerprintCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "plan").mkdir()
        self._tool("fprintd-verify", FAKE_VERIFY)
        self._tool("fprintd-list", '#!/bin/bash\ncat "{root}/list"\n')
        self._tool("omarchy-hw-laptop-closed", '#!/bin/bash\n[[ -e "{root}/lid-closed" ]]\n')
        self._tool("systemd-creds", FAKE_CREDS)
        self.reader(ENROLLED)

        path = f"{self.root / 'bin'}:{os.environ['PATH']}"
        for patch in (
            mock.patch.dict(os.environ, {"PATH": path}),
            mock.patch.object(fingerprint, "_MISS_PAUSE", 0.01),
            mock.patch.object(fingerprint, "_BUSY_PAUSE", 0.01),
        ):
            patch.start()
            self.addCleanup(patch.stop)

        self.vault = Vault(self.root / "data" / "vault.gpg")
        self.seal = Seal(self.vault.path)

    def _tool(self, name, text):
        tool = self.root / "bin" / name
        tool.parent.mkdir(exist_ok=True)
        tool.write_text(text.replace("{root}", str(self.root)))
        tool.chmod(0o755)

    def reader(self, text):
        (self.root / "list").write_text(text)

    def plan(self, *steps):
        (self.root / "count").write_text("0")
        for number, text in enumerate(steps):
            (self.root / "plan" / str(number)).write_text(text)

    def until(self, condition, message="it never happened"):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(message)


class ProbeTest(FingerprintCase):
    def test_an_enrolled_finger_makes_the_reader_ready(self):
        self.assertEqual(fingerprint.probe(), fingerprint.READY)

    def test_a_reader_without_fingers_is_told_apart_from_no_reader(self):
        self.reader(NOT_ENROLLED)
        self.assertEqual(fingerprint.probe(), fingerprint.UNENROLLED)
        self.reader("No devices available\n")
        self.assertEqual(fingerprint.probe(), fingerprint.ABSENT)

    def test_an_answer_nobody_knows_is_not_taken_for_no_reader(self):
        self.reader("list_devices failed: timed out\n")
        self.assertEqual(fingerprint.probe(), fingerprint.UNKNOWN)

    def test_a_closed_lid_hides_the_reader(self):
        (self.root / "lid-closed").touch()
        self.assertEqual(fingerprint.probe(), fingerprint.ABSENT)

    def test_a_machine_without_fprintd_has_no_reader(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "empty")}):
            self.assertEqual(fingerprint.probe(), fingerprint.ABSENT)


class ScannerTest(FingerprintCase):
    def scan(self, *steps, **options):
        self.plan(*steps)
        scanner = fingerprint.Scanner(**options)
        self.addCleanup(scanner.stop)
        scanner.start()
        return scanner

    def finish(self, *steps, **options):
        scanner = self.scan(*steps, **options)
        self.until(lambda: scanner.finished, "the scan never finished")
        return scanner

    def test_a_match_finishes_the_scan(self):
        scanner = self.finish(MATCH)
        self.assertTrue(scanner.matched)
        self.assertEqual(scanner.misses, 0)

    # Left to itself fprintd-verify checks only the first enrolled finger.
    def test_every_enrolled_finger_counts(self):
        self.finish(MATCH)
        self.assertEqual((self.root / "verify.log").read_text().strip(), "-f any")

    def test_a_miss_gets_another_try(self):
        scanner = self.finish(MISS, MISS, MATCH)
        self.assertTrue(scanner.matched)
        self.assertEqual(scanner.misses, 2)

    def test_misses_run_out(self):
        scanner = self.finish(MISS, MISS, MATCH, attempts=2)
        self.assertFalse(scanner.matched)
        self.assertEqual(scanner.misses, 2)

    def test_a_poor_read_is_a_hint_and_not_a_miss(self):
        scanner = self.scan(STARTED + "Verify result: verify-retry-scan (not done)\nHOLD\n")
        self.until(lambda: scanner.hint)
        self.assertIn("try again", scanner.hint)
        self.assertEqual(scanner.misses, 0)
        self.assertFalse(scanner.finished)

    def test_a_reader_in_use_is_waited_for(self):
        self.assertTrue(self.finish(BUSY, BUSY, BUSY, BUSY, MATCH).matched)

    def test_only_the_exact_result_line_is_a_match(self):
        for line in (
            "Verify result: verify-match (not done)",
            "Verify result: verify-match-ish (done)",
            "Device says Verify result: verify-match (done)",
            "verify-match",
        ):
            with self.subTest(line=line), mock.patch.object(fingerprint, "_FAILURE_LIMIT", 1):
                self.assertFalse(self.finish(STARTED + line + "\n").matched)

    def test_a_reader_that_keeps_failing_is_given_up_on(self):
        broken = STARTED + "Verify result: verify-unknown-error (done)\n"
        scanner = self.finish(broken, broken, broken)
        self.assertFalse(scanner.matched)
        self.assertIn("stopped responding", scanner.message)

    def test_a_reader_that_is_gone_says_so(self):
        gone = (
            "Impossible to verify: GDBus.Error:net.reactivated.Fprint.Error.NoSuchDevice: No devices available\n"
        )
        scanner = self.finish(gone)
        self.assertEqual(scanner.reader, fingerprint.ABSENT)
        self.assertTrue(scanner.message)

    def test_time_runs_out_quietly(self):
        scanner = self.finish(WAITING, timeout=0.5)
        self.assertFalse(scanner.matched)
        self.assertIsNone(scanner.message)

    def test_stopping_lets_go_of_the_reader(self):
        scanner = self.scan(WAITING)
        self.until(lambda: scanner.reader == fingerprint.READY)
        scanner.stop()
        self.until(lambda: scanner.finished)
        self.assertIsNotNone(scanner._process.poll())

    def test_a_match_after_stopping_does_not_count(self):
        scanner = self.finish(MATCH)
        scanner.stop()
        self.assertFalse(scanner.matched)


class SealTest(FingerprintCase):
    def setUp(self):
        super().setUp()
        self.vault.path.parent.mkdir()

    def test_it_round_trips_and_is_private(self):
        self.seal.store("pässphrase")
        self.assertEqual(self.seal.open(), "pässphrase")
        self.assertEqual(self.seal.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.seal.path.parent.iterdir()], ["vault.gpg.sealed"])

    def test_the_passphrase_stays_off_the_command_line(self):
        self.seal.store(PASSPHRASE)
        self.seal.open()
        log = (self.root / "creds.log").read_text()
        self.assertIn("--user", log)
        self.assertNotIn(PASSPHRASE, log)

    def test_a_refusal_writes_nothing(self):
        (self.root / "creds-broken").touch()
        with self.assertRaises(SealError):
            self.seal.store(PASSPHRASE)
        self.assertFalse(self.seal.exists())


class SessionTest(FingerprintCase):
    def setUp(self):
        super().setUp()
        self.vault.save([Account(issuer="GitHub", secret=SECRET)], PASSPHRASE)
        self.start()

    def start(self):
        self.session = protocol.Session(self.vault)
        self.addCleanup(self.session.fingerprint_stop)

    def run_command(self, **request):
        return protocol._run(self.session, request)

    def finger(self):
        return self.run_command(cmd="status")["fingerprint"]

    def unlock(self, mode):
        self.run_command(cmd="setFingerprint", mode=mode)
        response = self.run_command(cmd="unlock", passphrase=PASSPHRASE)
        self.assertEqual(response["vault"], "unlocked")
        if mode != "off":
            self.until(lambda: self.finger()["reader"] != "unknown" and not self.session._probing)

    # Polls the way the panel does and returns the reply that ended the scan.
    def touch(self, *steps):
        self.plan(*steps)
        self.run_command(cmd="fingerprintStart")
        reply = {}

        def done():
            reply.update(self.run_command(cmd="fingerprintStatus"))
            return not self.finger()["scanning"] and self.session._finger is None

        self.until(done)
        return reply

    def test_a_finger_reopens_a_vault_locked_in_this_session(self):
        self.unlock("session")
        self.assertTrue(self.run_command(cmd="lock")["fingerprint"]["armed"])
        self.assertEqual(self.touch(MATCH)["vault"], "unlocked")
        self.assertEqual(self.run_command(cmd="codes")["accounts"][0]["issuer"], "GitHub")
        self.assertFalse(self.seal.exists())

    def test_the_first_unlock_needs_the_passphrase(self):
        self.run_command(cmd="setFingerprint", mode="session")
        self.plan(MATCH)
        reply = self.run_command(cmd="fingerprintStart")
        self.assertFalse(reply["fingerprint"]["armed"])
        self.assertFalse(reply["fingerprint"]["scanning"])
        self.assertEqual(reply["vault"], "locked")

    def test_off_keeps_nothing_and_never_scans(self):
        self.unlock("off")
        self.run_command(cmd="lock")
        self.assertIsNone(self.session._held)
        self.assertIsNone(self.session._passphrase)
        self.run_command(cmd="fingerprintStart")
        self.assertIsNone(self.session._finger)

    def test_nothing_is_kept_without_an_enrolled_finger(self):
        for listing in (NOT_ENROLLED, "No devices available\n"):
            with self.subTest(listing=listing):
                self.reader(listing)
                self.start()
                self.unlock("always")
                self.assertFalse(self.seal.exists())
                self.run_command(cmd="lock")
                self.assertIsNone(self.session._held)

    def test_turning_it_off_while_locked_drops_the_passphrase(self):
        self.unlock("session")
        self.run_command(cmd="lock")
        self.run_command(cmd="setFingerprint", mode="off")
        self.assertIsNone(self.session._held)

    def test_always_survives_a_restart_of_the_helper(self):
        self.unlock("always")
        self.until(self.seal.exists)
        self.start()
        self.run_command(cmd="setFingerprint", mode="always")
        self.assertTrue(self.finger()["armed"])
        self.assertEqual(self.touch(MATCH)["vault"], "unlocked")

    # The panel sends the default before the saved setting reaches it.
    def test_the_default_sent_at_startup_does_not_delete_the_seal(self):
        self.unlock("always")
        self.until(self.seal.exists)
        self.start()
        self.run_command(cmd="setFingerprint", mode="session")
        self.run_command(cmd="setFingerprint", mode="always")
        self.assertTrue(self.finger()["armed"])

    def test_leaving_always_deletes_the_seal(self):
        for mode in ("session", "off"):
            with self.subTest(mode=mode):
                self.start()
                self.unlock("always")
                self.until(self.seal.exists)
                self.run_command(cmd="setFingerprint", mode=mode)
                self.assertFalse(self.seal.exists())

    # Changed in shell.json while the shell was not running.
    def test_a_leftover_seal_goes_at_the_next_unlock(self):
        self.seal.store(PASSPHRASE)
        self.unlock("off")
        self.assertFalse(self.seal.exists())

    def test_choosing_always_while_unlocked_takes_effect_at_once(self):
        self.unlock("session")
        self.run_command(cmd="setFingerprint", mode="always")
        self.until(self.seal.exists)

    def test_a_failed_seal_is_reported_and_falls_back_to_memory(self):
        (self.root / "creds-broken").touch()
        self.unlock("always")
        self.until(lambda: self.finger()["problem"])
        self.run_command(cmd="lock")
        self.assertEqual(self.touch(MATCH)["vault"], "unlocked")

    def test_too_many_misses_leave_only_the_passphrase(self):
        for mode in ("session", "always"):
            with self.subTest(mode=mode):
                self.start()
                self.unlock(mode)
                self.run_command(cmd="lock")
                reply = self.touch(*[MISS] * fingerprint.MISS_LIMIT)
                self.assertIn("too many misses", reply["message"])
                self.assertEqual(reply["vault"], "locked")
                self.assertFalse(self.finger()["armed"])
                self.assertFalse(self.seal.exists())

    def test_reopening_the_panel_does_not_reset_the_misses(self):
        self.unlock("session")
        self.run_command(cmd="lock")
        for _ in range(fingerprint.MISS_LIMIT):
            self.plan(MISS, WAITING)
            self.run_command(cmd="fingerprintStart")
            self.until(lambda: self.session._finger.misses == 1 or self.session._finger.finished)
            self.run_command(cmd="fingerprintStop")
        self.assertFalse(self.finger()["armed"])

    def test_the_passphrase_resets_the_misses(self):
        self.unlock("session")
        self.run_command(cmd="lock")
        self.session._finger_misses = fingerprint.MISS_LIMIT - 1
        self.run_command(cmd="unlock", passphrase=PASSPHRASE)
        self.assertEqual(self.session._finger_misses, 0)

    def test_typing_the_passphrase_ends_the_scan(self):
        self.unlock("session")
        self.run_command(cmd="lock")
        self.plan(WAITING)
        self.run_command(cmd="fingerprintStart")
        scanner = self.session._finger
        self.run_command(cmd="unlock", passphrase=PASSPHRASE)
        self.until(lambda: scanner.finished)
        self.assertIsNone(self.session._finger)

    def test_a_match_nobody_waited_for_does_not_unlock(self):
        self.unlock("session")
        self.run_command(cmd="lock")
        self.plan(MATCH)
        self.run_command(cmd="fingerprintStart")
        scanner = self.session._finger
        self.until(lambda: scanner.finished)
        self.assertEqual(self.run_command(cmd="fingerprintStop")["vault"], "locked")
        self.assertEqual(self.run_command(cmd="fingerprintStatus")["vault"], "locked")

    def test_a_passphrase_changed_elsewhere_is_asked_for(self):
        self.unlock("always")
        self.until(self.seal.exists)
        self.run_command(cmd="lock")
        self.vault.save([], "another passphrase")
        self.plan(MATCH)
        self.run_command(cmd="fingerprintStart")
        self.until(lambda: self.session._finger.finished)
        reply = self.run_command(cmd="fingerprintStatus")
        self.assertEqual(reply["error"], "fingerprint-stale")
        self.assertEqual(reply["vault"], "locked")
        self.assertFalse(self.seal.exists())

    def test_a_seal_that_did_not_open_once_is_kept(self):
        self.unlock("always")
        self.until(self.seal.exists)
        self.run_command(cmd="lock")
        (self.root / "creds-broken").touch()
        self.plan(MATCH)
        self.run_command(cmd="fingerprintStart")
        self.until(lambda: self.session._finger.finished)
        reply = self.run_command(cmd="fingerprintStatus")
        self.assertEqual(reply["error"], "fingerprint-failed")
        self.assertTrue(reply["fingerprint"]["armed"])
        (self.root / "creds-broken").unlink()
        self.assertEqual(self.touch(MATCH)["vault"], "unlocked")

    def test_typing_the_passphrase_replaces_a_broken_seal(self):
        self.seal.path.write_bytes(b"sealed:broken")
        self.unlock("always")
        self.until(self.session._seal.exists)
        self.until(lambda: self.seal.path.read_bytes() != b"sealed:broken")
        self.assertEqual(self.seal.open(), PASSPHRASE)

    def test_the_finger_keeps_working_across_many_restarts(self):
        self.unlock("always")
        self.until(self.seal.exists)
        for _ in range(3):
            self.start()
            self.run_command(cmd="setFingerprint", mode="always")
            self.assertEqual(self.touch(MATCH)["vault"], "unlocked")

    def test_changing_the_passphrase_seals_the_new_one(self):
        self.unlock("always")
        self.until(self.seal.exists)
        self.run_command(cmd="setPassphrase", current=PASSPHRASE, next="the next one")
        self.assertEqual(self.seal.open(), "the next one")

    def test_an_unknown_mode_is_refused(self):
        self.assertEqual(self.run_command(cmd="setFingerprint", mode="sometimes")["error"], "bad-mode")

    def test_no_reply_carries_the_passphrase(self):
        self.unlock("always")
        self.until(self.seal.exists)
        replies = [self.run_command(cmd="lock"), self.touch(MATCH), self.run_command(cmd="status")]
        self.assertNotIn(PASSPHRASE, json.dumps(replies))

    def test_closing_the_agent_lets_go_of_the_reader(self):
        self.seal.store(PASSPHRASE)
        self.plan(WAITING)
        scanners = []
        real = fingerprint.Scanner

        def spy(*args, **kwargs):
            scanners.append(real(*args, **kwargs))
            return scanners[-1]

        source = io.StringIO('{"cmd": "setFingerprint", "mode": "always"}\n{"cmd": "fingerprintStart"}\n')
        with mock.patch.object(fingerprint, "Scanner", spy):
            protocol.serve(source=source, sink=io.StringIO(), vault=self.vault)
        self.assertEqual(len(scanners), 1)
        self.until(lambda: scanners[0].finished)


class CommandLineTest(FingerprintCase):
    def setUp(self):
        super().setUp()
        self.vault.save([Account(issuer="GitHub", secret=SECRET)], PASSPHRASE)

    def run_cli(self, *arguments, typed=()):
        answers = iter(typed)
        with (
            mock.patch("sys.stdout", io.StringIO()) as out,
            mock.patch("sys.stderr", io.StringIO()),
            mock.patch.object(cli.getpass, "getpass", lambda _prompt: next(answers)),
        ):
            code = cli.main(["--vault", str(self.vault.path), *arguments])
        return code, out.getvalue()

    def test_a_finger_opens_a_sealed_vault(self):
        self.seal.store(PASSPHRASE)
        self.plan(MATCH)
        code, output = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("GitHub", output)

    def test_without_a_seal_the_reader_is_left_alone(self):
        code, _ = self.run_cli("list", typed=[PASSPHRASE])
        self.assertEqual(code, 0)
        self.assertFalse((self.root / "verify.log").exists())

    def test_misses_fall_back_to_the_passphrase(self):
        self.seal.store(PASSPHRASE)
        self.plan(*[MISS] * fingerprint.MISS_LIMIT)
        code, output = self.run_cli("list", typed=[PASSPHRASE])
        self.assertEqual(code, 0)
        self.assertIn("GitHub", output)
        self.assertFalse(self.seal.exists())

    def test_changing_the_passphrase_takes_the_old_one_typed(self):
        self.seal.store(PASSPHRASE)
        code, _ = self.run_cli("passwd", typed=[PASSPHRASE, "the next one", "the next one"])
        self.assertEqual(code, 0)
        self.assertFalse((self.root / "verify.log").exists())
        self.assertEqual(self.seal.open(), "the next one")


if __name__ == "__main__":
    unittest.main()
