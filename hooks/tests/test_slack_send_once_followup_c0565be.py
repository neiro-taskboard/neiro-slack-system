#!/usr/bin/env python3
"""Tests for the c0565be follow-up fixes in slack-send-once.sh (2026-12-01).

The agy follow-up review of c0565be (中-1) found three fail-open holes in
slack-send-once.sh, all with the same direction: "unreadable / broken" was
read as "no duplicate" (exit 1) and the send went ahead. The fixes:
  1. record_ambiguous() caught only OSError when reading the message file,
     so a non-UTF-8 file (UnicodeDecodeError, not an OSError) made the
     whole record silently vanish.
  2. check_ledger() let an uncaught exception (UnicodeDecodeError while
     iterating, AttributeError on a non-dict row or a non-string text)
     exit 1, and an unreadable ledger file also exited 1 -- both read as
     "no ledger entry" by the thread pre-check.
  3. the five slackcli duplicate-check blocks never verified that the
     read succeeded: an error envelope without a messages list was read
     as "no duplicate".

One correction to the review itself (verified 2026-12-01 against
`slackcli conversations read --help` and listener/backfill.py): slackcli's
--json output is a reshaped object {channel_id, message_count,
next_oldest, has_more, messages, users} -- it carries no "ok" key, so the
review's proposed `if not d.get('ok')` check would have made every
duplicate check return cannot-verify and stopped all sends. The fix
instead requires `messages` to be a list, which accepts the real success
shape (including an empty list) and rejects error envelopes. The
reconcile-ambiguous.py read_page uses the same condition. Case 2 below
locks in the success shape without "ok", so the mistaken ok-check can
never come back.

Style follows the neighbours (plain Python, no pytest):
  python3 ~/hooks/tests/test_slack_send_once_followup_c0565be.py

Cases (stub slackcli prints the history fixture verbatim, so the fixture
controls the read outcome; channel posts unless noted):
  1. slackcli error envelope {"ok": false, "error": ...} with no messages
     list -> check-only 2 (cannot-verify), no send attempted.
  2. slackcli success shape WITHOUT an "ok" key, messages present but no
     match -> check-only 1 (absence), i.e. the normal flow still works.
  3. same error envelope in a thread reply -> check-only 2, no send.
  4. ledger with a non-dict row plus a good matching row -> duplicate (0);
     ledger with only a non-dict row -> not a duplicate (1).
  5. ledger with non-string text plus a good matching row -> duplicate (0).
  6. ledger file with non-UTF-8 bytes (thread reply) -> exit 3
     (fail-closed), nothing sent.
  7. non-UTF-8 message file with an unreadable history -> the ambiguous
     record is still written (text ''), exit 3.
"""
import json
import os
import subprocess
import sys
import tempfile
import time

SCRIPT = "/home/hatch/hooks/scripts/slack-send-once.sh"


def make_id(prefix, rest):
    """Build an ID-shaped string from parts (like a real Slack ID)."""
    return prefix + "0" + rest


CHANNEL = make_id("C", "TESTCHAN01")
SELF_ID = make_id("U", "TESTBOTMUSE")
OTHER_ID = make_id("U", "TESTOTHER1")
THREAD_TS = "1794600000.000001"
CANDIDATE = "後追いレビュー c0565be のテスト文面です。"

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


STUB = r"""#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
with open(os.environ["SLACKCLI_LOG"], "a", encoding="utf-8") as f:
    f.write(" ".join(args) + "\n")

if args and args[0] == "auth":
    print("neiro (__SELF_ID__)")
    sys.exit(0)

if args and args[0] == "messages":
    print(json.dumps({"ts": "1794999999.000001"}))
    sys.exit(0)

if args and args[0] == "conversations":
    with open(os.environ["SLACKCLI_HISTORY"], encoding="utf-8") as f:
        data = json.load(f)
    print(json.dumps(data, ensure_ascii=False))
    sys.exit(0)

sys.exit(0)
"""


class Env:
    """Temp HOME with a stub slackcli that prints the fixture verbatim."""

    def __init__(self):
        self.d = tempfile.TemporaryDirectory()
        self.home = self.d.name
        bindir = os.path.join(self.home, "workspace", "bin")
        os.makedirs(bindir, exist_ok=True)
        os.makedirs(os.path.join(self.home, "hooks", "state"),
                    exist_ok=True)
        self.log = os.path.join(self.home, "slackcli.log")
        self.history_path = os.path.join(self.home, "history.json")
        self.ledger_path = os.path.join(
            self.home, "hooks", "state", "slack-send-log.jsonl")
        self.ambiguous_path = os.path.join(
            self.home, "hooks", "state", "slack-ambiguous-posts.jsonl")
        stub = os.path.join(bindir, "slackcli")
        with open(stub, "w", encoding="utf-8") as f:
            f.write(STUB.replace("__SELF_ID__", SELF_ID))
        os.chmod(stub, 0o755)
        self.env = dict(os.environ, HOME=self.home,
                        SLACKCLI_LOG=self.log,
                        SLACKCLI_HISTORY=self.history_path)

    def run(self, history, ledger_bytes=None, msg_bytes=None,
            msg_text=None, thread=False, check_only=True):
        with open(self.history_path, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False)
        if ledger_bytes is None:
            if os.path.exists(self.ledger_path):
                os.remove(self.ledger_path)
        else:
            with open(self.ledger_path, "wb") as f:
                f.write(ledger_bytes)
        if os.path.exists(self.log):
            os.remove(self.log)
        argv = ["bash", SCRIPT, "--channel", CHANNEL]
        if msg_bytes is not None:
            msg_file = os.path.join(self.home, "msg.bin")
            with open(msg_file, "wb") as f:
                f.write(msg_bytes)
            argv += ["--message-file", msg_file]
        else:
            argv += ["--message", msg_text if msg_text is not None
                     else CANDIDATE]
        if thread:
            argv += ["--thread-ts", THREAD_TS]
        if check_only:
            argv.append("--check-only")
        proc = subprocess.run(argv, env=self.env, capture_output=True,
                              timeout=180)
        calls = []
        if os.path.exists(self.log):
            with open(self.log, encoding="utf-8") as f:
                calls = [ln.strip() for ln in f if ln.strip()]
        sends = [c for c in calls if c.startswith("messages")]
        return proc.returncode, sends, proc.stderr.decode("utf-8", "replace")

    def ambiguous_rows(self):
        if not os.path.exists(self.ambiguous_path):
            return []
        with open(self.ambiguous_path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def close(self):
        self.d.cleanup()


def now_ts(offset_secs=0):
    return f"{time.time() + offset_secs:.6f}"


def ledger_bytes(rows):
    out = b""
    for row in rows:
        if isinstance(row, bytes):
            out += row + b"\n"
        else:
            out += (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    return out


def ledger_entry(text, thread_ts=THREAD_TS):
    return {"ts": "1794600123.000001", "channel": CHANNEL,
            "thread_ts": thread_ts, "text": text}


def main():
    env = Env()
    try:
        error_envelope = {"ok": False, "error": "channel_not_found"}
        filler = {"messages": [
            {"ts": now_ts(-60), "user": OTHER_ID, "text": "filler"},
        ]}

        # 1. error envelope without a messages list -> cannot-verify (2).
        rc, sends, _ = env.run(error_envelope)
        check("error envelope: check-only 2", rc == 2, f"rc={rc}")
        check("error envelope: no send attempted", sends == [],
              f"sends={sends}")

        # 2. real slackcli success shape has no "ok" key: absence stays 1.
        success = {"channel_id": CHANNEL, "message_count": 1,
                   "next_oldest": None, "has_more": False,
                   "messages": filler["messages"], "users": []}
        rc, sends, _ = env.run(success)
        check("success shape without ok: absence is 1", rc == 1, f"rc={rc}")
        check("success shape without ok: no send in check-only",
              sends == [], f"sends={sends}")

        # 3. error envelope in a thread reply -> cannot-verify (2).
        rc, sends, _ = env.run(error_envelope, thread=True)
        check("error envelope in thread: check-only 2", rc == 2, f"rc={rc}")
        check("error envelope in thread: no send attempted", sends == [],
              f"sends={sends}")

        # 4. non-dict ledger row is skipped; the good row still catches it.
        rows = ledger_bytes([["not", "a", "dict"],
                             ledger_entry(CANDIDATE)])
        rc, _, _ = env.run(filler, ledger_bytes=rows, thread=True)
        check("non-dict ledger row + good row: duplicate", rc == 0,
              f"rc={rc}")
        rows = ledger_bytes([["not", "a", "dict"]])
        rc, _, _ = env.run(filler, ledger_bytes=rows, thread=True)
        check("non-dict ledger row only: not a duplicate", rc == 1,
              f"rc={rc}")

        # 5. non-string text in a ledger row is skipped; good row catches it.
        bad_text = {"ts": "1794600123.000001", "channel": CHANNEL,
                    "thread_ts": THREAD_TS, "text": 123}
        rows = ledger_bytes([bad_text, ledger_entry(CANDIDATE)])
        rc, _, _ = env.run(filler, ledger_bytes=rows, thread=True)
        check("non-string ledger text + good row: duplicate", rc == 0,
              f"rc={rc}")

        # 6. non-UTF-8 bytes in the ledger -> fail-closed (exit 3).
        rc, sends, _ = env.run(filler, ledger_bytes=b"\xff\xfe bad\n",
                               thread=True, check_only=False)
        check("non-UTF-8 ledger: exit 3 (fail-closed)", rc == 3, f"rc={rc}")
        check("non-UTF-8 ledger: no send attempted", sends == [],
              f"sends={sends}")

        # 7. non-UTF-8 message file + unreadable history: the ambiguous
        # record is still written (with text ''), exit 3.
        rc, sends, _ = env.run(error_envelope, msg_bytes=b"\xff\xfe bad",
                               check_only=False)
        check("non-UTF-8 message + unreadable history: exit 3",
              rc == 3, f"rc={rc}")
        check("non-UTF-8 message + unreadable history: no send",
              sends == [], f"sends={sends}")
        rows = [r for r in env.ambiguous_rows()
                if r.get("reason", "").startswith("history unreadable")]
        check("non-UTF-8 message: ambiguous record written",
              len(rows) == 1, f"rows={rows}")
        if rows:
            check("non-UTF-8 message: record keeps empty text",
                  rows[0].get("text") == ""
                  and rows[0].get("outcome") == "ambiguous_post_outcome",
                  f"row={rows[0]}")
    finally:
        env.close()

    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
