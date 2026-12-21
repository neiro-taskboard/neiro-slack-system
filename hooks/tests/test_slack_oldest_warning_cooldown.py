#!/usr/bin/env python3
"""Tests for hooks/scripts/slack-oldest-warning-cooldown.sh — the
watchdog's oldest-unprocessed warning cooldown, extracted so it can
be tested without running watchdog.sh itself (which reinstalls systemd
units, talks to Slack and backfills).

Style follows the neighbours (plain Python, no pytest):
  python3 test_slack_oldest_warning_cooldown.py

Covered (2026-11-30, watchdog.sh re-read to correct the first draft):
  1. state file missing -> send (first warning always goes out)
  2. same signature, even 7200s later -> no send (the same stuck
     oldest event never re-warns, however long it sits)
  3. same signature, 10s later -> no send
  4. different signature, 3599s since the last warning -> no send
  5. different signature, exactly 3600s since the last warning -> send
  6. different signature, 7200s since the last warning -> send
  7. old-format state file (signature only, no epoch) + different
     signature -> send (epoch reads as 0)
  8. old-format state file + same signature -> no send
  9. corrupt (non-numeric) epoch + different signature -> send
 10. empty state file -> send (no previous signature recorded)
 11. leading-zero epoch ("08") + different signature -> send
     (bash arithmetic treats 08 as octal without the 10# prefix)
"""
import os
import subprocess
import tempfile
import unittest

CHECK_PATH = os.path.expanduser(
    "~/workspace/neiro-slack-system/hooks/scripts/"
    "slack-oldest-warning-cooldown.sh")

SIG_A = "a" * 32
SIG_B = "b" * 32
NOW = 1795000000


class OldestWarningCooldownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "warning.state")

    def tearDown(self):
        self.tmp.cleanup()

    def write_state(self, content):
        with open(self.state, "w", encoding="utf-8") as f:
            f.write(content)

    def run_check(self, sig, now=NOW, remind=None, escalate=None):
        args = ["bash", CHECK_PATH, sig, self.state, str(now)]
        if remind is not None:
            args.append(str(remind))
        if escalate is not None:
            args.append(str(escalate))
        proc = subprocess.run(
            args, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0)
        return proc.stdout.strip()

    # 1. state file missing -> send
    def test_missing_state_file_sends(self):
        self.assertEqual(self.run_check(SIG_A), "1")

    # 2. same signature, even 7200s later -> no send.
    # Corrected 2026-11-30: the first draft said "same sig + >=3600s
    # -> send", but watchdog.sh only sends when the signature
    # differs, so a stuck oldest event never re-warns.
    def test_same_signature_never_rewarns(self):
        self.write_state(f"{SIG_A} {NOW - 7200}\n")
        self.assertEqual(self.run_check(SIG_A), "0")

    # 3. same signature, 10s later -> no send
    def test_same_signature_soon_no_send(self):
        self.write_state(f"{SIG_A} {NOW - 10}\n")
        self.assertEqual(self.run_check(SIG_A), "0")

    # 4. different signature, 3599s since last warning -> no send
    def test_different_signature_within_cooldown_no_send(self):
        self.write_state(f"{SIG_A} {NOW - 3599}\n")
        self.assertEqual(self.run_check(SIG_B), "0")

    # 5. different signature, exactly 3600s -> send (boundary)
    def test_different_signature_at_boundary_sends(self):
        self.write_state(f"{SIG_A} {NOW - 3600}\n")
        self.assertEqual(self.run_check(SIG_B), "1")

    # 6. different signature, 7200s since last warning -> send
    def test_different_signature_after_cooldown_sends(self):
        self.write_state(f"{SIG_A} {NOW - 7200}\n")
        self.assertEqual(self.run_check(SIG_B), "1")

    # 7. old-format state (signature only) + different sig -> send
    def test_old_format_state_different_signature_sends(self):
        self.write_state(f"{SIG_A}\n")
        self.assertEqual(self.run_check(SIG_B), "1")

    # 8. old-format state + same signature -> no send
    def test_old_format_state_same_signature_no_send(self):
        self.write_state(f"{SIG_A}\n")
        self.assertEqual(self.run_check(SIG_A), "0")

    # 9. corrupt (non-numeric) epoch + different sig -> send
    def test_corrupt_epoch_different_signature_sends(self):
        self.write_state(f"{SIG_A} not-a-number\n")
        self.assertEqual(self.run_check(SIG_B), "1")

    # 10. empty state file -> send
    def test_empty_state_file_sends(self):
        self.write_state("")
        self.assertEqual(self.run_check(SIG_A), "1")

    # 11. leading-zero epoch + different signature -> send.
    # "08" must not trip bash octal arithmetic (helper uses 10#).
    def test_leading_zero_epoch_different_signature_sends(self):
        self.write_state(f"{SIG_A} 08\n")
        self.assertEqual(self.run_check(SIG_B), "1")

    # 12. REMIND_SECS: same signature re-warns once the reminder
    # interval has passed (heartbeat warnings; without this the
    # "1h reminder" never fires for an unchanged episode).
    def test_remind_same_signature_after_interval_sends(self):
        self.write_state(f"{SIG_A} {NOW - 3600}\n")
        self.assertEqual(self.run_check(SIG_A, remind=3600), "1")

    # 13. REMIND_SECS: same signature inside the interval -> no send.
    def test_remind_same_signature_within_interval_no_send(self):
        self.write_state(f"{SIG_A} {NOW - 3599}\n")
        self.assertEqual(self.run_check(SIG_A, remind=3600), "0")

    # 14. ESCALATE=1: a changed signature (partial -> all workspaces
    # disconnected) sends immediately, inside the 3600s cooldown.
    def test_escalate_changed_signature_sends_immediately(self):
        self.write_state(f"{SIG_A} {NOW - 60}\n")
        self.assertEqual(
            self.run_check(SIG_B, remind=3600, escalate=1), "1")

    # 15. ESCALATE=1 with the same signature (already warned as
    # all-disconnected) does not re-send inside the interval.
    def test_escalate_same_signature_no_immediate_resend(self):
        self.write_state(f"{SIG_A} {NOW - 60}\n")
        self.assertEqual(
            self.run_check(SIG_A, remind=3600, escalate=1), "0")

    # 16. Flapping within one episode (all -> partial -> all):
    # the partial downgrade inside the cooldown does not send, so
    # the caller (watchdog.sh writes state only on a successful
    # send) leaves the all-disconnected signature recorded. The
    # return to all-disconnected is therefore the same signature
    # again: no immediate escalation, only the 3600s reminder.
    def test_flap_all_partial_all_no_immediate_resend(self):
        self.write_state(f"{SIG_B} {NOW}\n")  # all-disconnected sent
        self.assertEqual(
            self.run_check(SIG_A, now=NOW + 300, remind=3600,
                           escalate=0), "0")  # partial: no send
        self.assertEqual(
            self.run_check(SIG_B, now=NOW + 600, remind=3600,
                           escalate=1), "0")  # all again: same sig
        self.assertEqual(
            self.run_check(SIG_B, now=NOW + 3600, remind=3600,
                           escalate=1), "1")  # reminder fires

    # 17. If the partial state itself lasts past the reminder
    # interval, its warning sends and overwrites the recorded
    # signature; a later return to all-disconnected is then a
    # fresh escalation and sends immediately again.
    def test_flap_after_partial_warning_escalates_again(self):
        self.write_state(f"{SIG_B} {NOW}\n")  # all-disconnected sent
        self.assertEqual(
            self.run_check(SIG_A, now=NOW + 3600, remind=3600,
                           escalate=0), "1")  # partial warning
        self.write_state(f"{SIG_A} {NOW + 3600}\n")  # caller records
        self.assertEqual(
            self.run_check(SIG_B, now=NOW + 3900, remind=3600,
                           escalate=1), "1")  # all again: escalate


if __name__ == "__main__":
    unittest.main(verbosity=2)
