#!/usr/bin/env python3
"""slack-listener-heartbeat-check.py — リスナー heartbeat の滞留検出。

背景（2026-12-21、Yama さんの候補37を取り込み）:
watchdog が heartbeat stale で restart を打っても、リスナーが起動直後に
終了して heartbeat が戻らない場合、非回復を判定する仕組みが無く同じ
再起動を繰り返す。滞留警告は PENDING を見るため、リスナー停止中は
新規イベントが入らず PENDING 0 件のままで発火しない。

うち側はもっと手前で、watchdog.sh が heartbeat を一切読んでおらず、
「active/running なのに heartbeat が止まっているハング」も
「クラッシュループで heartbeat が戻らない」も見えなかった。
このスクリプトは判定だけを行い、restart の実行と Slack 警告は
呼び出し側（watchdog.sh、5分間隔）が行う。

判定（heartbeat は listener.py が30秒ごとに更新）:
  - age <= STALE_SECS（既定240秒 = 30秒×8）: ok
  - age > STALE_SECS かつサービス起動直後（GRACE_SECS 以内）: grace
    （起動直後は heartbeat がまだ書かれていないことがある）
  - age > STALE_SECS かつ active/running: ハング。同じ stale な
    heartbeat に対しては1回だけ restart を指示し、2回目以降は
    warn のみ（再起動しても戻らなかった、を可視化する）。
    restart 抑止の状態は boot_id と heartbeat 時刻の組で持ち、
    boot を跨いだら引き継がない。
  - age > STALE_SECS かつ activating/auto-restart・failed・inactive:
    warn のみ。クラッシュループの再起動間隔は systemd
    （Restart=always / RestartSec=10）に任せ、重ね打ちしない。
  - heartbeat が無い・読めない: age 不明として warn（起動直後を除く）。
  - systemctl が読めない: cannot_verify（呼び出し側は警告も
    状態消去もしない）。

出力は常に JSON 1行。終了コード: 0=ok/grace、1=warn/restart、
3=cannot_verify。

環境変数（テスト用）: HEARTBEAT_PATH、SYSTEMCTL、SERVICE、
HEARTBEAT_STALE_SECS、HEARTBEAT_GRACE_SECS、RESTART_STATE_PATH、
BOOT_ID_PATH、UPTIME_PATH、NOW_EPOCH。
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

HEARTBEAT_PATH = os.environ.get(
    "HEARTBEAT_PATH",
    os.path.expanduser("~/workspace/slack-listener/heartbeat.json"))
SYSTEMCTL = os.environ.get("SYSTEMCTL", "systemctl")
SERVICE = os.environ.get("SERVICE", "slack-listener.service")
STALE_SECS = int(os.environ.get("HEARTBEAT_STALE_SECS", "240"))
GRACE_SECS = int(os.environ.get("HEARTBEAT_GRACE_SECS", "180"))
RESTART_STATE_PATH = os.environ.get(
    "RESTART_STATE_PATH",
    os.path.expanduser("~/hooks/state/listener-heartbeat-restart.state"))
BOOT_ID_PATH = os.environ.get("BOOT_ID_PATH", "/proc/sys/kernel/random/boot_id")
UPTIME_PATH = os.environ.get("UPTIME_PATH", "/proc/uptime")


def emit(action, exit_code, **fields):
    print(json.dumps({"action": action, **fields}, ensure_ascii=False))
    return exit_code


def read_heartbeat():
    """Return (updated_at_iso, age_secs) or (None, None) if unreadable."""
    try:
        with open(HEARTBEAT_PATH, encoding="utf-8") as f:
            hb = json.load(f)
        updated = hb["updated_at"]
        ts = datetime.fromisoformat(updated)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        now = float(os.environ.get("NOW_EPOCH") or datetime.now(timezone.utc).timestamp())
        return updated, int(now - ts.timestamp())
    except Exception:
        return None, None


def service_state():
    """Return dict of systemctl show properties, or None if unreadable."""
    props = ["ActiveState", "SubState", "ExecMainStatus", "NRestarts",
             "ExecMainStartTimestampMonotonic"]
    try:
        out = subprocess.run(
            [SYSTEMCTL, "show", SERVICE] + [f"-p{p}" for p in props],
            capture_output=True, text=True, timeout=15)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    state = {}
    for line in out.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            state[key.strip()] = value.strip()
    if "ActiveState" not in state:
        return None
    return state


def service_age_secs(state):
    """Seconds since the main process started, or None if unknown.

    ExecMainStartTimestampMonotonic is microseconds since boot;
    /proc/uptime is seconds since boot. Both monotonic, so wall-clock
    jumps do not affect the grace decision.
    """
    try:
        start_us = int(state.get("ExecMainStartTimestampMonotonic") or 0)
        if start_us <= 0:
            return None
        with open(UPTIME_PATH, encoding="utf-8") as f:
            uptime = float(f.read().split()[0])
        return int(uptime - start_us / 1_000_000)
    except Exception:
        return None


def boot_id():
    try:
        with open(BOOT_ID_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return "unknown"


def main():
    state = service_state()
    if state is None:
        return emit("cannot_verify", 3, service=SERVICE)
    updated_at, age = read_heartbeat()
    fields = {
        "service": SERVICE,
        "active_state": state.get("ActiveState", ""),
        "sub_state": state.get("SubState", ""),
        "exec_main_status": state.get("ExecMainStatus", ""),
        "n_restarts": state.get("NRestarts", ""),
        "heartbeat_updated_at": updated_at or "",
        "heartbeat_age_secs": age if age is not None else -1,
        "stale_secs": STALE_SECS,
    }
    if age is not None and age <= STALE_SECS:
        return emit("ok", 0, **fields)

    # 起動直後の猶予は、heartbeat を書く前の正常な起動を誤報しない
    # ため。ただし activating/auto-restart のクラッシュループでは
    # 開始時刻が再起動のたびに更新され続けるため、猶予をそのまま
    # 効かせると警告が永遠に出ない（候補37の実例そのもの）。
    # 猶予は active/running、または自動再起動がまだ0回の
    # activating（boot直後の初回起動）に限る。
    svc_age = service_age_secs(state)
    grace_eligible = (
        (fields["active_state"] == "active" and fields["sub_state"] == "running")
        or (fields["active_state"] == "activating"
            and (fields["n_restarts"] or "0") == "0"))
    if grace_eligible and svc_age is not None and svc_age < GRACE_SECS:
        return emit("grace", 0, service_age_secs=svc_age, **fields)

    if fields["active_state"] == "active" and fields["sub_state"] == "running":
        # Hang: process alive but heartbeat stopped. Restart once per
        # stale heartbeat; if it does not come back, warn only.
        episode = f"{boot_id()}:{updated_at or 'missing'}"
        try:
            with open(RESTART_STATE_PATH, encoding="utf-8") as f:
                already = f.read().strip()
        except Exception:
            already = ""
        if already == episode:
            return emit("warn", 1, reason="hang-restart-did-not-recover", **fields)
        try:
            os.makedirs(os.path.dirname(RESTART_STATE_PATH), exist_ok=True)
            with open(RESTART_STATE_PATH, "w", encoding="utf-8") as f:
                f.write(episode + "\n")
        except Exception:
            # If we cannot record the suppression, do not restart:
            # an unrecorded restart could repeat every cycle.
            return emit("warn", 1, reason="hang-restart-state-unwritable", **fields)
        return emit("restart", 1, reason="hang", **fields)

    return emit("warn", 1, reason="heartbeat-stale-not-running", **fields)


if __name__ == "__main__":
    sys.exit(main())
