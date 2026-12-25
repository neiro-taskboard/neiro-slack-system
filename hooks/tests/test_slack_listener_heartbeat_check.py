#!/usr/bin/env python3
"""Tests for hooks/scripts/slack-listener-heartbeat-check.py.

No real systemd: systemctl is stubbed with a temporary script that
prints `show` properties from env vars. Heartbeat, uptime, boot_id and
the restart-suppression state all live in a temp dir.
Run with: python3 test_slack_listener_heartbeat_check.py
"""
import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone

CHECK_PATH = os.path.expanduser(
    "~/workspace/neiro-slack-system/hooks/scripts/"
    "slack-listener-heartbeat-check.py")

NOW = 1_800_000_000  # fixed epoch for age computation

STUB_SYSTEMCTL = """#!/bin/bash
if [ "${STUB_FAIL:-0}" = "1" ]; then exit 1; fi
echo "ActiveState=${STUB_ACTIVE:-active}"
echo "SubState=${STUB_SUB:-running}"
echo "ExecMainStatus=${STUB_STATUS:-0}"
echo "NRestarts=${STUB_NRESTARTS:-0}"
echo "ExecMainStartTimestampMonotonic=${STUB_START_US:-0}"
"""


class HeartbeatCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.stub = os.path.join(self.tmp, "systemctl")
        with open(self.stub, "w", encoding="utf-8") as f:
            f.write(STUB_SYSTEMCTL)
        os.chmod(self.stub, os.stat(self.stub).st_mode | stat.S_IEXEC)
        self.heartbeat = os.path.join(self.tmp, "heartbeat.json")
        self.state = os.path.join(self.tmp, "restart.state")
        self.disc_state = os.path.join(self.tmp, "disconnected.state")
        self.disc_restart_state = os.path.join(
            self.tmp, "disconnected-restart.state")
        self.uptime = os.path.join(self.tmp, "uptime")
        with open(self.uptime, "w", encoding="utf-8") as f:
            f.write("100000.00 90000.00\n")  # boot 100000s ago
        self.boot_id = os.path.join(self.tmp, "boot_id")
        with open(self.boot_id, "w", encoding="utf-8") as f:
            f.write("boot-aaa\n")

    def write_heartbeat(self, age_secs, workspaces=None, now=NOW):
        ts = datetime.fromtimestamp(now - age_secs, tz=timezone.utc)
        hb = {"updated_at": ts.isoformat()}
        if workspaces is not None:
            hb["workspaces"] = workspaces
        with open(self.heartbeat, "w", encoding="utf-8") as f:
            json.dump(hb, f)

    def run_check(self, active="active", sub="running", start_age_secs=3600,
                  stub_fail="0", n_restarts="0", now=NOW):
        # start_age_secs: how long ago the main process started.
        start_us = int((100000 - start_age_secs) * 1_000_000)
        env = dict(
            os.environ,
            SYSTEMCTL=self.stub,
            HEARTBEAT_PATH=self.heartbeat,
            RESTART_STATE_PATH=self.state,
            DISCONNECTED_STATE_PATH=self.disc_state,
            DISCONNECTED_RESTART_STATE_PATH=self.disc_restart_state,
            UPTIME_PATH=self.uptime,
            BOOT_ID_PATH=self.boot_id,
            NOW_EPOCH=str(now),
            STUB_ACTIVE=active, STUB_SUB=sub,
            STUB_START_US=str(start_us), STUB_FAIL=stub_fail,
            STUB_NRESTARTS=n_restarts)
        r = subprocess.run(["python3", CHECK_PATH], env=env,
                           capture_output=True, text=True)
        return r.returncode, json.loads(r.stdout)

    def test_fresh_heartbeat_ok(self):
        self.write_heartbeat(20)
        code, out = self.run_check()
        self.assertEqual((code, out["action"]), (0, "ok"))

    def test_stale_running_restarts_once_then_warns(self):
        self.write_heartbeat(600)
        code, out = self.run_check()
        self.assertEqual((code, out["action"]), (1, "restart"))
        # Same stale heartbeat again: restart did not recover -> warn only.
        code, out = self.run_check()
        self.assertEqual((code, out["action"]), (1, "warn"))
        self.assertEqual(out["reason"], "hang-restart-did-not-recover")

    def test_new_stale_heartbeat_can_restart_again(self):
        self.write_heartbeat(600)
        self.run_check()
        self.write_heartbeat(500)  # heartbeat advanced, then stalled again
        code, out = self.run_check()
        self.assertEqual(out["action"], "restart")

    def test_restart_suppression_not_carried_across_boot(self):
        self.write_heartbeat(600)
        self.run_check()
        with open(self.boot_id, "w", encoding="utf-8") as f:
            f.write("boot-bbb\n")
        code, out = self.run_check()
        self.assertEqual(out["action"], "restart")

    def test_stale_activating_warns_without_restart(self):
        self.write_heartbeat(600)
        code, out = self.run_check(active="activating", sub="auto-restart")
        self.assertEqual((code, out["action"]), (1, "warn"))

    def test_stale_failed_warns_without_restart(self):
        self.write_heartbeat(600)
        code, out = self.run_check(active="failed", sub="failed")
        self.assertEqual((code, out["action"]), (1, "warn"))

    def test_stale_but_just_started_is_grace(self):
        self.write_heartbeat(600)
        code, out = self.run_check(start_age_secs=30)
        self.assertEqual((code, out["action"]), (0, "grace"))

    def test_crash_loop_not_hidden_by_start_grace(self):
        # auto-restart loop: start timestamp keeps refreshing, so a
        # naive "just started" grace would suppress the warning forever.
        self.write_heartbeat(600)
        code, out = self.run_check(active="activating", sub="auto-restart",
                                   start_age_secs=5, n_restarts="42")
        self.assertEqual((code, out["action"]), (1, "warn"))

    def test_first_activation_after_boot_is_grace(self):
        self.write_heartbeat(600)
        code, out = self.run_check(active="activating", sub="start",
                                   start_age_secs=5, n_restarts="0")
        self.assertEqual((code, out["action"]), (0, "grace"))

    def test_missing_heartbeat_warns(self):
        code, out = self.run_check(active="failed", sub="failed")
        self.assertEqual((code, out["action"]), (1, "warn"))
        self.assertEqual(out["heartbeat_age_secs"], -1)

    def test_fresh_but_disconnected_restarts_once_then_warns(self):
        ws = {"T1": "connected", "T2": "disconnected"}
        self.write_heartbeat(20, workspaces=ws)
        code, out = self.run_check()
        self.assertEqual((code, out["action"]), (0, "grace"))
        # Still disconnected 300s later (heartbeat kept advancing):
        # age alone would say ok; fresh+connected restarts once per
        # episode (a dead connect thread never reconnects itself).
        self.write_heartbeat(20, workspaces=ws, now=NOW + 300)
        code, out = self.run_check(now=NOW + 300)
        self.assertEqual((code, out["action"]), (1, "restart"))
        self.assertEqual(out["reason"], "fresh-but-disconnected")
        self.assertEqual(out["disconnected_restart"], "once")
        self.assertEqual(out["disconnected_workspaces"], "T2")
        self.assertEqual(out["disconnected_since_epoch"], NOW)
        self.assertEqual(out["disconnected_all"], 0)
        # Same episode again: restart did not recover -> warn only,
        # same reason so the warning signature stays fixed.
        self.write_heartbeat(20, workspaces=ws, now=NOW + 600)
        code, out = self.run_check(now=NOW + 600)
        self.assertEqual((code, out["action"]), (1, "warn"))
        self.assertEqual(out["reason"], "fresh-but-disconnected")
        self.assertEqual(out["disconnected_restart"], "already")

    def test_fresh_disconnected_not_running_warns_without_restart(self):
        ws = {"T1": "disconnected"}
        self.write_heartbeat(20, workspaces=ws)
        self.run_check()
        self.write_heartbeat(20, workspaces=ws, now=NOW + 300)
        code, out = self.run_check(active="activating",
                                   sub="auto-restart", now=NOW + 300)
        self.assertEqual((code, out["action"]), (1, "warn"))
        self.assertEqual(out["disconnected_restart"], "not-running")

    def test_fresh_all_disconnected_flag(self):
        ws = {"T1": "disconnected", "T2": "disconnected"}
        self.write_heartbeat(20, workspaces=ws)
        self.run_check()
        self.write_heartbeat(20, workspaces=ws, now=NOW + 300)
        code, out = self.run_check(now=NOW + 300)
        self.assertEqual((code, out["action"]), (1, "restart"))
        self.assertEqual(out["disconnected_all"], 1)

    def test_reconnect_clears_disconnected_episode(self):
        ws = {"T1": "disconnected"}
        self.write_heartbeat(20, workspaces=ws)
        self.run_check()
        self.write_heartbeat(20, workspaces={"T1": "connected"},
                             now=NOW + 300)
        code, out = self.run_check(now=NOW + 300)
        self.assertEqual((code, out["action"]), (0, "ok"))
        # A later disconnect starts a new episode, not the old one.
        self.write_heartbeat(20, workspaces=ws, now=NOW + 600)
        code, out = self.run_check(now=NOW + 600)
        self.assertEqual(out["action"], "grace")
        self.assertEqual(out["disconnected_since_epoch"], NOW + 600)
        # The new episode gets its own one restart.
        self.write_heartbeat(20, workspaces=ws, now=NOW + 900)
        code, out = self.run_check(now=NOW + 900)
        self.assertEqual(out["action"], "restart")

    def test_fresh_all_connected_ok(self):
        self.write_heartbeat(20, workspaces={"T1": "connected"})
        code, out = self.run_check()
        self.assertEqual((code, out["action"]), (0, "ok"))

    def test_systemctl_unreadable_cannot_verify(self):
        self.write_heartbeat(600)
        code, out = self.run_check(stub_fail="1")
        self.assertEqual((code, out["action"]), (3, "cannot_verify"))


if __name__ == "__main__":
    unittest.main()
