#!/usr/bin/env python3
"""Tests for listener.py heartbeat state derivation.

Regression: the listener used to write "connected" to the heartbeat
immediately after starting each connect thread, before the socket
had actually connected (an optimistic lie corrected only at the
next 30s tick), and had no immediate heartbeat on connect/reconnect.
State must come from client.is_connected() only, and a state change
must make a heartbeat write due at once.

slack_sdk is stubbed so the test runs without the listener venv.
Run with: python3 test_slack_listener_heartbeat_state.py
"""
import importlib.util
import os
import sys
import types
import unittest

LISTENER_PATH = os.path.expanduser(
    "~/workspace/neiro-slack-system/listener/listener.py")


def load_listener():
    for name in ("slack_sdk", "slack_sdk.socket_mode",
                 "slack_sdk.socket_mode.request",
                 "slack_sdk.socket_mode.response",
                 "slack_sdk.web"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["slack_sdk.socket_mode"].SocketModeClient = object
    sys.modules["slack_sdk.socket_mode.request"].SocketModeRequest = object
    sys.modules["slack_sdk.socket_mode.response"].SocketModeResponse = object
    sys.modules["slack_sdk.web"].WebClient = object
    spec = importlib.util.spec_from_file_location("listener", LISTENER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


listener = load_listener()


class FakeClient:
    def __init__(self, connected):
        self.connected = connected

    def is_connected(self):
        return self.connected


def clients(*states):
    return [({"workspace_id": f"T{i}"}, FakeClient(s))
            for i, s in enumerate(states)]


class WorkspaceStatesTest(unittest.TestCase):
    def test_not_connected_is_not_reported_connected(self):
        self.assertEqual(
            listener.workspace_states(clients(False, True)),
            {"T0": "disconnected", "T1": "connected"})

    def test_all_disconnected(self):
        self.assertEqual(
            listener.workspace_states(clients(False, False)),
            {"T0": "disconnected", "T1": "disconnected"})


class HeartbeatDueTest(unittest.TestCase):
    def test_state_change_is_due_immediately(self):
        self.assertTrue(listener.heartbeat_due(
            {"T0": "connecting"}, {"T0": "connected"}, 0.1))
        self.assertTrue(listener.heartbeat_due(
            {"T0": "connected"}, {"T0": "disconnected"}, 0.1))

    def test_unchanged_state_waits_for_interval(self):
        states = {"T0": "connected"}
        self.assertFalse(listener.heartbeat_due(states, dict(states), 29))
        self.assertTrue(listener.heartbeat_due(states, dict(states), 30))


if __name__ == "__main__":
    unittest.main()
