#!/usr/bin/env python3
"""Auto-join public Slack channels the bot was left out of.

Background (2026-11-18): a new public channel was created in a
workspace the bot already serves, the bot's user account was a
member from the start, but the bot itself was not — so the listener
saw nothing in that channel until someone invited the bot by hand.
The owner said the bot does not need permission to join, so this
script joins automatically instead of waiting for an invitation.

Rules (all must hold for a channel to be joined):
- public channel (private channels still need a real invitation;
  a bot cannot self-join those),
- not archived,
- the bot is not a member yet,
- the bot's own user account is already a member (a strong signal
  the channel is meant for this side, not an unrelated channel),
- at least MIN_MEMBERS members (excludes default empty channels
  where only the user account sits alone).

Seed on join (2026-11-18, Yama's point): the watchdog only runs
every 5 minutes, so up to ~5 minutes of posts can land in a channel
before the bot joins — and the listener cannot see a channel it has
not joined yet. The backfill cannot recover those posts either: it
only covers channels that already have an inbox baseline, and only
messages newer than that baseline. So right after joining, this
script seeds the channel's recent top-level history (last
SEED_WINDOW_SECS, default 15 minutes) into the inbox as backfilled
events, so they flow through the normal pipeline. The same seeding
also runs for channels the bot is already a member of but which have
no inbox baseline yet (e.g. joined by hand, or a join whose seed
failed last time) — it self-heals instead of leaving the gap.

Seeding is bounded: only messages inside the window, never the bot's/
user account's own posts, never channel_join/leave or edited/deleted
subtypes, and never anything already in the inbox (dedup by event
id). Thread replies in the gap are covered too (2026-11-18,
Yanayana's thread-following backfill, same approach as backfill.py):
parents with reply_count are re-read thread by thread, and a thread
is only re-read when the inbox holds fewer of its replies than
reply_count says it has. slackcli strips the subtype field from
history reads, so join/leave messages are also caught by matching
their rendered text.

Opt-out (2026-11-18, Yama's idea, adopted after his share): without
it, a channel the bot was removed from looks exactly like a channel
it has never joined, so the next 5-minute check would rejoin it
within minutes of being kicked. This script records the channels
the bot is a member of (events/auto_join_state.json); a channel
that was recorded as joined but is no longer a member is treated as
removed and is never auto-joined again. If someone invites the bot
back by hand, the removal record is cleared, so a deliberate
re-invite still works. Channels the listener has a baseline for but
the bot is no longer a member of count as removed from the first run,
so the record does not need a run during membership to notice.

Run from watchdog.sh (best effort, never fails the watchdog).
Set AUTO_JOIN_DRY_RUN=1 to print what would be joined/seeded.
Set AUTO_JOIN_SEED_TEST_CHANNEL=<id> (with DRY_RUN=1) to simulate
seeding one channel the bot is already in, without joining anything.
Set AUTO_JOIN_SEED_WINDOW_SECS=<secs> to override the seed window.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from inbox_append import append_events  # noqa: E402  (shared flock append-if-absent)

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
STATE_PATH = os.path.join(BASE, "events", "auto_join_state.json")
SLACKCLI_STORE = "/home/hatch/.config/slackcli/workspaces.json"
SLACKCLI = "/home/hatch/workspace/bin/slackcli"
MIN_MEMBERS = 2
DRY_RUN = os.environ.get("AUTO_JOIN_DRY_RUN") == "1"
SEED_WINDOW_SECS = int(os.environ.get("AUTO_JOIN_SEED_WINDOW_SECS", "900"))
SEED_LIMIT = 20
SEED_TEST_CHANNEL = os.environ.get("AUTO_JOIN_SEED_TEST_CHANNEL", "")
IDS_PATH_ENV = "NEIRO_SLACK_IDS_PATH"
DEFAULT_IDS_PATH = "~/.config/neiro-slack/ids.json"
ID_SHAPE = re.compile(r"[UWBCTGDA]0[A-Z0-9]{8,}")
SKIP_SUBTYPES = {"message_changed", "message_deleted", "channel_join", "channel_leave"}
# slackcli's `conversations read --json` strips the subtype field, so a
# channel_join / channel_leave message arrives looking like an ordinary
# message. Match its rendered text as a fallback, or the seed would
# inject "Xさんがチャンネルに参加しました" noise into the inbox.
SYSTEM_TEXT_RE = re.compile(
    r"^<@U[A-Z0-9]+>さんがチャンネルに参加しました$"
    r"|^<@U[A-Z0-9]+>さんがチャンネルから退出しました$"
    r"|^<@U[A-Z0-9]+> has (joined|left) the channel$"
)


def load_json(path):
    with open(path) as f:
        return json.load(f)


def load_ids():
    """ids.json を読む。読めなければ None（fail-closed）。

    slack-ids.sh と同じ前提：ファイルが無い・JSON が壊れている・
    オブジェクトでない・他ユーザーに読める権限（0600 でない）の
    いずれも None を返す。パスは環境変数 NEIRO_SLACK_IDS_PATH で
    差し替えられる（テスト用）。2026-11-21、実ID外部化の残り4件
    （DRY_RUN seed 判定のワークスペースID）で追加。
    """
    path = os.path.expanduser(
        os.environ.get(IDS_PATH_ENV) or DEFAULT_IDS_PATH)
    try:
        if os.stat(path).st_mode & 0o077:
            return None
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def ids_value(ids, key, shape=ID_SHAPE):
    """ids から ID 形状の値だけを取り出す。無ければ None。"""
    value = ids.get(key) if ids else None
    if isinstance(value, str) and shape.fullmatch(value):
        return value
    return None


def log(msg):
    print(f"[auto-join] {msg}", flush=True)


def run_slackcli(args):
    """Run slackcli, return parsed JSON dict or None on failure."""
    try:
        proc = subprocess.run(
            [SLACKCLI] + args, capture_output=True, text=True, timeout=120
        )
    except (subprocess.SubprocessError, OSError) as e:
        log(f"slackcli failed {args[:2]}: {e}")
        return None
    out = proc.stdout
    start = out.find("{")
    if start < 0:
        log(f"slackcli no JSON {args[:2]}: rc={proc.returncode}")
        return None
    try:
        return json.loads(out[start:])
    except json.JSONDecodeError as e:
        log(f"slackcli bad JSON {args[:2]}: {e}")
        return None


def is_candidate(channel, members, user_id, removed=None,
                 workspace_id=""):
    """Pure decision: should the bot join this channel?"""
    if channel.get("is_private"):
        return False
    if channel.get("is_archived"):
        return False
    if channel.get("is_member"):
        return False
    if (channel.get("num_members") or 0) < MIN_MEMBERS:
        return False
    if not user_id or user_id not in (members or []):
        return False
    if removed and state_key(workspace_id, channel.get("id", "")) in removed:
        return False
    return True


def state_key(workspace_id, channel_id):
    return f"{workspace_id}:{channel_id}"


def is_valid_state(data):
    """Shape check for a join-state dict.

    A state file must be a dict with "joined" and "removed" keys,
    both lists of channel-key strings. This is stricter than "parses
    as JSON": a file that decayed into {} or {"joined": []} still
    parses, but it has lost the removal record, so it must never be
    trusted as the current state or copied over a good backup
    (2026-11-18, Yama's sanity-check guard).
    """
    if not isinstance(data, dict):
        return False
    for key in ("joined", "removed"):
        value = data.get(key)
        if not isinstance(value, list):
            return False
        if not all(isinstance(item, str) for item in value):
            return False
    return True


def _load_valid_state(path):
    """Read one state file, returning its dict or None if unusable."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if is_valid_state(data) else None


def load_join_state(path):
    """Return (joined, removed, status) channel-key sets.

    status is one of:
    - "ok": the main file read and passed the shape check.
    - "recovered": the main file was unusable and the backup was
      used instead; callers should write the recovered state back
      at once, so the next save cannot rotate a corrupt main file
      over the good backup.
    - "fresh": neither file exists yet (first run); an empty state
      is correct.
    - "unusable": at least one file exists but neither could be
      trusted. Callers must NOT proceed on this: starting empty
      would forget every removal record and auto-join channels the
      bot was removed from. Stop and let a human look
      (2026-11-18, Yama's proposal).

    The backup matters because `removed` cannot be re-derived from
    current memberships: without it, a channel the bot was removed
    from would look like one it never joined and would be auto-joined
    again. (2026-11-18, Yanayana's point in the auto-join thread.)
    """
    joined, removed = set(), set()
    data = _load_valid_state(path)
    if data is not None:
        status = "ok"
    else:
        data = _load_valid_state(f"{path}.bak")
        if data is not None:
            log(f"join state {path} unreadable, recovered from backup")
            status = "recovered"
        elif not os.path.exists(path) \
                and not os.path.exists(f"{path}.bak"):
            return joined, removed, "fresh"
        else:
            log(f"join state {path} unusable (main and backup both "
                "failed), refusing to start empty")
            return joined, removed, "unusable"
    for key in data["joined"]:
        joined.add(key)
    for key in data["removed"]:
        removed.add(key)
    return joined, removed, status


def save_join_state(path, joined, removed):
    """Write the state file. Never raises: a stale state file must not
    break the watchdog run.

    The previous state is kept as <path>.bak first, so a deleted or
    corrupt state file can be recovered on the next load (see
    load_join_state). Only a state file that passes the shape check
    is copied to the backup: if the main file itself got corrupted
    on disk, copying it over the backup would destroy the last good
    copy (2026-11-18, Yanayana's guard, strengthened 2026-11-18 with
    Yama's shape check). A valid-but-empty main file is also kept
    out of the backup while the backup still holds entries: that
    shape means the record was wiped, not reset (Yama's count
    sanity check). The backup is best effort: if it fails, the
    new state is still written."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {"joined": sorted(joined), "removed": sorted(removed)},
                f, ensure_ascii=False, indent=2)
        try:
            if os.path.exists(path):
                old = _load_valid_state(path)
                keep_bak = old is None
                if old is not None and not old["joined"] \
                        and not old["removed"]:
                    bak = _load_valid_state(f"{path}.bak")
                    if bak and (bak["joined"] or bak["removed"]):
                        keep_bak = True
                if keep_bak:
                    log(f"join state {path} is not a trustworthy "
                        "previous state, keeping previous backup")
                else:
                    shutil.copyfile(path, f"{path}.bak")
        except OSError as e:
            log(f"could not back up join state {path}: {e}")
        os.replace(tmp, path)
    except OSError as e:
        log(f"could not save join state {path}: {e}")


def update_join_state(channels, workspace_id, joined, removed,
                      baselines=()):
    """Reconcile membership state against one channel list (pure apart
    from logging). Public channels only; private ones are never
    auto-join candidates, so they are not tracked.

    - member now -> recorded as joined, removal cleared (a manual
      re-invite counts as a deliberate return).
    - was joined / has a baseline but not a member now -> removed.
    Returns (joined, removed).
    """
    joined = set(joined)
    removed = set(removed)
    for ch in channels or []:
        if ch.get("is_private"):
            continue
        key = state_key(workspace_id, ch.get("id", ""))
        if not ch.get("id"):
            continue
        if ch.get("is_member"):
            joined.add(key)
            removed.discard(key)
        elif key in joined or (workspace_id, ch["id"]) in baselines:
            if key not in removed:
                log(f"channel {ch['id']} was removed; "
                    f"will not auto-join")
            joined.discard(key)
            removed.add(key)
    return joined, removed


def load_inbox_state(inbox_path):
    """Return (seen event ids, channels with a baseline, domains,
    replies per thread already in the inbox)."""
    seen = set()
    baselines = set()
    domains = {}
    thread_counts = {}
    if not os.path.exists(inbox_path):
        return seen, baselines, domains, thread_counts
    with open(inbox_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            wid = e.get("workspace_id", "")
            ch = e.get("channel", "")
            ts = e.get("ts", "")
            if wid and ch:
                baselines.add((wid, ch))
            if wid and ch and ts:
                seen.add((wid, ch, ts))
            tts = e.get("thread_ts", "")
            if wid and ch and tts and ts != tts:
                key = (wid, ch, tts)
                thread_counts[key] = thread_counts.get(key, 0) + 1
            if e.get("permalink"):
                try:
                    domains[wid] = urlparse(e["permalink"]).netloc
                except Exception:
                    pass
    return seen, baselines, domains, thread_counts


def build_permalink(domain, channel, ts, thread_ts):
    if not domain:
        return ""
    p = f"https://{domain}/archives/{channel}/p{ts.replace('.', '')}"
    if thread_ts:
        p += f"?thread_ts={thread_ts}&cid={channel}"
    return p


def seed_event_for(m, ws, channel_id, cutoff, seen, own_ids, domains,
                   allow_thread_reply=False):
    """Build the backfilled seed event for one message, or None when it
    must not be seeded (outside the window, already seen, filtered)."""
    wid = ws.get("workspace_id", "")
    ts = m.get("ts", "")
    if not ts:
        return None
    try:
        if float(ts) <= cutoff:
            return None
    except ValueError:
        return None
    if (wid, channel_id, ts) in seen:
        return None
    if m.get("subtype") in SKIP_SUBTYPES:
        return None
    if SYSTEM_TEXT_RE.match(m.get("text", "")):
        return None
    if m.get("user") in own_ids:
        return None
    thread_ts = m.get("thread_ts", "")
    if thread_ts and thread_ts != ts and not allow_thread_reply:
        return None  # thread reply; only admitted via its own thread
    return {
        "workspace_id": wid,
        "workspace_name": ws.get("workspace_name", ""),
        "identity": "bot",
        "channel": channel_id,
        "channel_type": "channel",
        "user": m.get("user", ""),
        "bot_id": m.get("bot_id", ""),
        "text": m.get("text", ""),
        "ts": ts,
        "thread_ts": thread_ts,
        "permalink": build_permalink(
            domains.get(wid, ""), channel_id, ts, thread_ts),
        "received_at": datetime.now(timezone.utc).isoformat(),
        "backfilled": True,
    }


def seed_channel(ws, channel_id, bot_key, own_ids, seen, domains,
                  thread_counts, inbox_path, dry=False):
    """Seed a just-joined channel's recent history.

    Returns the number of events added (or that would be added).
    Never raises: a seed failure must not break the watchdog run.
    """
    wid = ws.get("workspace_id", "")
    try:
        data = run_slackcli(
            [
                "conversations", "read", channel_id,
                "--workspace", bot_key, "--limit", str(SEED_LIMIT), "--json",
            ]
        )
        if not data:
            return 0
        cutoff = time.time() - SEED_WINDOW_SECS
        messages = data.get("messages", [])
        # Thread replies (2026-11-18, Yanayana's approach, same as
        # backfill.py): re-read each parent with replies and seed its
        # replies through the same checks. Only fetch a thread when
        # the inbox holds fewer of its replies than reply_count says.
        parents = []
        for m in messages:
            try:
                rc = int(m.get("reply_count") or 0)
            except (TypeError, ValueError):
                rc = 0
            if rc <= 0:
                continue
            pts = m.get("ts", "")
            if not pts:
                continue
            if thread_counts.get((wid, channel_id, pts), 0) >= rc:
                continue
            parents.append(pts)
        thread_messages = []
        for pts in parents:
            tdata = run_slackcli(
                [
                    "conversations", "read", channel_id,
                    "--thread-ts", pts,
                    "--oldest", f"{cutoff:.6f}",
                    "--workspace", bot_key, "--limit", "100", "--json",
                ]
            )
            if not tdata:
                continue
            if tdata.get("has_more"):
                log(f"thread {channel_id} {pts} has more than 100 "
                    f"replies in the window; only the first page is "
                    f"seeded")
            for m in tdata.get("messages", []):
                if m.get("ts", "") == pts:
                    continue  # the parent itself; handled above
                thread_messages.append(m)
        new_events = []
        for m in messages:
            ev = seed_event_for(m, ws, channel_id, cutoff, seen,
                                own_ids, domains)
            if ev:
                new_events.append(ev)
        for m in thread_messages:
            ev = seed_event_for(m, ws, channel_id, cutoff, seen,
                                own_ids, domains, allow_thread_reply=True)
            if ev:
                new_events.append(ev)
        new_events.sort(key=lambda e: e["ts"])
        if not new_events:
            return 0
        if dry:
            for ev in new_events:
                log(f"DRY-RUN would seed [{ws.get('workspace_name', '')}] "
                    f"{channel_id} {ev['ts']} {ev['user']}: "
                    f"{ev['text'][:60]}")
        else:
            added_events, _skipped = append_events(inbox_path, new_events)
            for ev in new_events:
                seen.add((wid, channel_id, ev["ts"]))
            for ev in added_events:
                log(f"seeded [{ws.get('workspace_name', '')}] "
                    f"{channel_id} {ev['ts']} {ev['user']}: "
                    f"{ev['text'][:60]}")
        return len(added_events) if not dry else len(new_events)
    except Exception as e:  # noqa: BLE001 - best effort, never fail watchdog
        log(f"seed failed for {channel_id}: {e}")
        return 0


def main():
    config = load_json(CONFIG_PATH)
    store = load_json(SLACKCLI_STORE)
    inbox_path = config.get("inbox_path", "")
    seen, baselines, domains, thread_counts = load_inbox_state(inbox_path)
    # Own ids (bot user id and user-account id per workspace) — neiro's
    # own posts must never be seeded as "missed" messages.
    own_ids = set()
    for ws in config.get("workspaces", []):
        for key in (ws.get("slackcli_key", ""), ws.get("slackcli_user_key", "")):
            entry = store.get("workspaces", {}).get(key, {})
            if entry.get("user_id"):
                own_ids.add(entry["user_id"])
    joined = 0
    seeded = 0
    checked = 0
    failed_workspaces = 0
    joined_keys, removed_keys, state_status = load_join_state(STATE_PATH)
    if state_status == "unusable":
        # Fail closed: an empty state would forget every removal
        # record and rejoin channels the bot was removed from.
        # The timer unit fails visibly so a human looks at it.
        return 1
    if state_status == "recovered":
        # Write the recovered state back at once, so the main file
        # is healthy again before the join loop runs (2026-11-18,
        # Yama's proposal).
        save_join_state(STATE_PATH, joined_keys, removed_keys)
    for ws in config.get("workspaces", []):
        bot_key = ws.get("slackcli_key", "")
        user_key = ws.get("slackcli_user_key", "")
        user_entry = store.get("workspaces", {}).get(user_key, {})
        user_id = user_entry.get("user_id", "")
        data = run_slackcli(
            [
                "conversations", "list",
                "--types", "public_channel",
                "--limit", "100",
                "--workspace", bot_key,
                "--json",
                "--fields", "id,name,is_member,is_private,is_archived,num_members",
            ]
        )
        if not data:
            # Counted in the done summary (candidate 39 discussion,
            # 2026-12-23): without it a workspace whose list call
            # failed is indistinguishable from one with no channels.
            failed_workspaces += 1
            continue
        wid = ws.get("workspace_id", "")
        joined_keys, removed_keys = update_join_state(
            data.get("conversations", []), wid, joined_keys, removed_keys,
            baselines)
        for ch in data.get("conversations", []):
            checked += 1
            if ch.get("is_member"):
                # Already a member but no inbox baseline yet (joined by
                # hand, or a previous seed failed): seed the recent
                # history so the join gap is closed retroactively.
                if (ws.get("workspace_id", ""), ch["id"]) not in baselines:
                    seeded += seed_channel(
                        ws, ch["id"], bot_key, own_ids, seen, domains,
                        thread_counts, inbox_path, dry=DRY_RUN)
                continue
            if ch.get("is_private") or ch.get("is_archived"):
                continue
            if (ch.get("num_members") or 0) < MIN_MEMBERS:
                continue
            key = state_key(wid, ch["id"])
            if key in removed_keys:
                continue
            mdata = run_slackcli(
                [
                    "conversations", "members", "list", ch["id"],
                    "--workspace", bot_key, "--json",
                ]
            )
            members = (mdata or {}).get("members", [])
            if not is_candidate(ch, members, user_id, removed_keys, wid):
                continue
            if DRY_RUN:
                log(f"DRY-RUN would join [{ws.get('workspace_name', '')}] "
                    f"#{ch.get('name', '')} ({ch['id']})")
                joined += 1
                continue
            result = run_slackcli(
                [
                    "conversations", "join", ch["id"],
                    "--workspace", bot_key, "--json",
                ]
            )
            if result and result.get("channel"):
                log(f"joined [{ws.get('workspace_name', '')}] "
                    f"#{ch.get('name', '')} ({ch['id']})")
                joined += 1
                joined_keys.add(key)
                removed_keys.discard(key)
                seeded += seed_channel(
                    ws, ch["id"], bot_key, own_ids, seen, domains,
                    thread_counts, inbox_path, dry=False)
            else:
                log(f"join failed for {ch['id']}")
    if not DRY_RUN:
        save_join_state(STATE_PATH, joined_keys, removed_keys)
    if DRY_RUN and SEED_TEST_CHANNEL:
        # seed 対象のワークスペースは ids.json から読む（2026-11-21、
        # 実ID外部化の残り4件）。読めなければ seed を見送り（fail-closed）、
        # 直書きのワークスペースIDには戻さない。
        ids = load_ids()
        board_ws = ids_value(ids, "workspace_muse_torishimariyakai")
        if board_ws is None:
            log("DRY-RUN seed skipped: board workspace id unreadable "
                "(ids.json を確認してください)")
        else:
            for ws in config.get("workspaces", []):
                if ws.get("workspace_id") == board_ws:
                    seeded += seed_channel(
                        ws, SEED_TEST_CHANNEL, ws.get("slackcli_key", ""),
                        own_ids, seen, domains, thread_counts, inbox_path,
                        dry=True)
    log(f"done: checked {checked} channels, joined {joined}, "
        f"seeded {seeded} messages, "
        f"failed_workspaces {failed_workspaces}"
        + (" (dry run)" if DRY_RUN else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(0)  # never fail the watchdog that calls us
