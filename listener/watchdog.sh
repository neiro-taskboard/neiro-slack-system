#!/usr/bin/env bash
# Watchdog for the Slack Socket Mode listener.
# - Reinstalls the systemd unit from the workspace copy if /etc lost it
#   (e.g. after a VM replacement), or if the installed copy is stale
#   (hash differs from the workspace copy — Yanayana's suggestion,
#   2026-11-12: a unit file can survive a rebuild while being outdated).
# - Starts the service if it is not running; restarts it when the unit
#   was updated so the new unit actually takes effect (daemon-reload
#   alone does not change a running service).
# - Backfills messages missed while the listener was down, from Slack
#   channel history (best effort; never fails the watchdog).
# Safe to run repeatedly; exits 0 in all expected cases.
set -u

# 固まり対策（2026-11-27、Yama さんの指摘を取り込み）。
# watchdog.sh は5分間隔の定期ジョブ駆動で、oneshot のサービスでは
# ないので TimeoutStartSec は使えない。代わりにこの2つで守る：
# ・timeout 240：全体が4分で終わらなければ強制終了し、次の5分周期に
#   委ねる（5分周期のうち4分で打ち切る）。
# ・flock -n：前回が固まって残っていたら今回は即終了（exit 0）し、
#   重なりを防ぐ。固まった前回は timeout が殺すので、次周期では
#   また動ける。
# 順序の罠：flock を取ってから timeout で再実行すると、ロックが親の
# timeout プロセスに残って内側の flock -n を弾いてしまう。なので
# 先に timeout で再実行し（ガード変数で1回だけ）、内側で flock を
# 取る順序にする。WATCHDOG_TIMEOUT_SECS はテスト用の上書き可。
WATCHDOG_TIMEOUT_SECS="${WATCHDOG_TIMEOUT_SECS:-240}"
if [ -z "${WATCHDOG_TIMEOUT_GUARD:-}" ]; then
  export WATCHDOG_TIMEOUT_GUARD=1
  exec timeout "$WATCHDOG_TIMEOUT_SECS" "$0" "$@"
fi
WATCHDOG_LOCK_FILE="${WATCHDOG_LOCK_FILE:-/home/hatch/hooks/state/watchdog.lock}"
mkdir -p "$(dirname "$WATCHDOG_LOCK_FILE")"
exec 9>"$WATCHDOG_LOCK_FILE"
if ! flock -n 9; then
  echo "watchdog.sh: previous run still holding the lock; skipping this cycle" >&2
  exit 0
fi

# 警告先チャンネルは ids.json から読む（2026-11-21、実ID外部化の残り4件）。
# fail-closed：読めなければ警告送信だけ skip し、空のチャンネルでは送らない。
# 読めないときに状態ファイルだけ先に更新すると、復旧後も警告が出なくなる
# （2026-11-19、sync-check-run.sh への agyレビュー指摘と同じ罠）ので、
# 状態ファイルの更新は送信が成功したときだけ行う。
IDS_LOADER="/home/hatch/hooks/scripts/slack-ids.sh"
ALERT_CHANNEL=""
if [ -f "$IDS_LOADER" ]; then
  # shellcheck source=/dev/null
  source "$IDS_LOADER"
  ALERT_CHANNEL="$(slack_id channel_welcome_muse_torishimariyakai)" || ALERT_CHANNEL=""
fi
if [ -z "$ALERT_CHANNEL" ]; then
  echo "watchdog.sh: 警告先チャンネルが読めないため警告送信を skip します（ids.json を確認してください）" >&2
fi

UNIT_SRC="/home/hatch/workspace/slack-listener/slack-listener.service"
UNIT_DST="/etc/systemd/system/slack-listener.service"
SERVICE="slack-listener.service"

# ユニット設置の原子置換（2026-12-23、候補38で持ち帰った穴の1つ）。
# cp で設置先を直接上書きすると、書き込み途中の部分的なユニットを
# 外部起動が掴み得る。設置先と同じディレクトリに一時ファイルを作って
# 書き切ってから mv（rename）で置き換えれば、設置先は常に旧版か
# 新版のどちらか完全な形でしか見えない。失敗時は一時ファイルを
# 片付け、設置先には触れない。cp -p で設置元のモードを引き継ぐ。
# BEGIN install_unit_atomic (extracted by test_watchdog_unit_install.py)
install_unit_atomic() {
  local src="$1" dst="$2" tmp
  tmp="$(mktemp "$(dirname "$dst")/.$(basename "$dst").tmp.XXXXXX")" || return 1
  if ! cp -p "$src" "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  if ! mv -f "$tmp" "$dst"; then
    rm -f "$tmp"
    return 1
  fi
}
# END install_unit_atomic

# Yanayana's finding (2026-11-13): after a VM restart timers.target itself
# can stay inactive, so enabled timers never fire. Our watchdog runs on a
# 5-minute scheduled job rather than a systemd timer, so it is not directly
# hit — but wake the target here anyway, so the VM's other timers
# (apt-daily etc.) do not stay asleep after a restart. Best effort: a
# failure here must not break the watchdog.
if ! systemctl is-active --quiet timers.target; then
  if systemctl start timers.target 2>/dev/null; then
    echo "timers.target started"
  else
    echo "timers.target start failed" >&2
  fi
fi

UNIT_CHANGED=0
if [ ! -f "$UNIT_DST" ] || ! cmp -s "$UNIT_SRC" "$UNIT_DST"; then
  # Reinstall with up to 3 attempts and exponential backoff (1s, 2s, 4s).
  # Yama's suggestion (2026-11-12): cap retries so a transient failure
  # cannot loop forever. A failed run is retried by the next cron run.
  ATTEMPT=1
  BACKOFF=1
  while [ "$ATTEMPT" -le 3 ]; do
    if install_unit_atomic "$UNIT_SRC" "$UNIT_DST" && systemctl daemon-reload; then
      UNIT_CHANGED=1
      echo "unit reinstalled (attempt $ATTEMPT)"
      break
    fi
    echo "unit reinstall attempt $ATTEMPT failed, retrying in ${BACKOFF}s" >&2
    sleep "$BACKOFF"
    BACKOFF=$((BACKOFF * 2))
    ATTEMPT=$((ATTEMPT + 1))
  done
  if [ "$UNIT_CHANGED" = "0" ]; then
    echo "unit reinstall failed after 3 attempts" >&2
  fi
fi

# 再起動前の構文チェック（2026-11-19、Yama さんの実装を取り込み）。
# listener.py を編集中にサービスを起動・再起動すると、書きかけの
# ファイルでリスナーが立ち上がってしまう。起動・再起動の直前に
# py_compile をかけ、通らなければその回は見送り、次の5分周期で
# 再試行する（書きかけなら直っているはず）。見送りは警告ではなく
# 静かにスキップし、ウォッチドッグ自体は exit 0 で終える。
# LISTENER_PY はテスト用の上書き可（既定は稼働中の listener.py）。
LISTENER_PY="${LISTENER_PY:-/home/hatch/workspace/slack-listener/listener.py}"
LISTENER_OK=1
if ! python3 -m py_compile "$LISTENER_PY" 2>/dev/null; then
  echo "listener.py py_compile failed; skipping service start/restart this cycle" >&2
  LISTENER_OK=0
fi

SERVICE_ACTIVE_STATE="$(systemctl show -p ActiveState --value "$SERVICE" 2>/dev/null || echo unknown)"
if [ "$LISTENER_OK" = "0" ]; then
  echo "service start/restart skipped (listener.py syntax check failed)"
elif [ "$SERVICE_ACTIVE_STATE" = "activating" ] || [ "$SERVICE_ACTIVE_STATE" = "deactivating" ]; then
  # activating（auto-restart 含む）は systemd が再起動間隔
  # （Restart=always / RestartSec=10）を管理している最中。ここで
  # start を重ね打ちしても回復判定にはならず、「started」と記録
  # だけが残る（2026-12-21、Yama さんの候補37）。重ね打ちせず、
  # 非回復は下の heartbeat チェックの警告で可視化する。
  echo "service $SERVICE_ACTIVE_STATE (systemd managing restart); not stacking start"
elif [ "$SERVICE_ACTIVE_STATE" != "active" ]; then
  # 検知時の身元記録（2026-11-25、Yanayana さんの実装を取り込み）。
  # リスナー停止を検知した時点で hostname・起動時刻・boot_id ハッシュを
  # events/detection_identity.log へ1行残す。再起動より前に記録するので、
  # 起動に失敗した場合も残る。うちの hostname も汎用名（htch-runtime）
  # なので、識別は起動時刻・boot_id 側が担う。記録に失敗しても
  # ウォッチドッグは止めない。
  DETECT_TS="$(date -Is 2>/dev/null || date)"
  DETECT_HOST="$(hostname 2>/dev/null || echo unknown)"
  DETECT_BOOT="$(uptime -s 2>/dev/null | tr ' ' 'T')"
  DETECT_BOOTID="unknown"
  if [ -r /proc/sys/kernel/random/boot_id ]; then
    DETECT_BOOTID="$(tr -d '\n' < /proc/sys/kernel/random/boot_id | sha256sum | cut -c1-8)"
  fi
  printf '%s hostname=%s boot=%s boot_id=%s event=listener-not-running\n' \
    "$DETECT_TS" "$DETECT_HOST" "${DETECT_BOOT:-unknown}" "$DETECT_BOOTID" \
    >> /home/hatch/workspace/slack-listener/events/detection_identity.log 2>/dev/null || true
  systemctl enable --now "$SERVICE" >/dev/null 2>&1 || systemctl start "$SERVICE"
  echo "service started"
elif [ "$UNIT_CHANGED" = "1" ]; then
  systemctl restart "$SERVICE"
  echo "service restarted with updated unit"
else
  echo "service running"
fi

# Auto-join timer units (2026-11-18): auto-join.py runs on a 1-minute
# systemd timer (slack-auto-join.timer) instead of being called
# directly from this watchdog. Reinstall the units from the workspace
# copies if /etc lost them (VM replacement) or they are stale, and
# make sure the timer is enabled and active. Best effort: a failure
# here must not break the watchdog.
AJ_CHANGED=0
for AJ_UNIT in slack-auto-join.service slack-auto-join.timer; do
  AJ_SRC="/home/hatch/workspace/slack-listener/$AJ_UNIT"
  AJ_DST="/etc/systemd/system/$AJ_UNIT"
  if [ ! -f "$AJ_DST" ] || ! cmp -s "$AJ_SRC" "$AJ_DST"; then
    if install_unit_atomic "$AJ_SRC" "$AJ_DST"; then
      AJ_CHANGED=1
      echo "auto-join unit reinstalled: $AJ_UNIT"
    else
      echo "auto-join unit reinstall failed: $AJ_UNIT" >&2
    fi
  fi
done
if [ "$AJ_CHANGED" = "1" ]; then
  systemctl daemon-reload || true
fi
if ! systemctl is-active --quiet slack-auto-join.timer; then
  systemctl enable --now slack-auto-join.timer >/dev/null 2>&1 || systemctl start slack-auto-join.timer
  echo "auto-join timer started"
fi

# Sync-check timer units (2026-11-19): the hook and listener sync checks
# run on a 5-minute systemd timer (slack-sync-check.timer, Yanayana's
# timer approach) instead of being called directly from this watchdog.
# Same shape as auto-join above: reinstall the units from the workspace
# copies if /etc lost them or they are stale, and make sure the timer is
# enabled and active. Best effort: a failure here must not break the
# watchdog. watchdog.sh itself stays a check target of the listener
# sync check, which is the answer to Yama's "who checks watchdog.sh"
# question — the checks it triggers also check it.
SC_CHANGED=0
for SC_UNIT in slack-sync-check.service slack-sync-check.timer; do
  SC_SRC="/home/hatch/workspace/slack-listener/$SC_UNIT"
  SC_DST="/etc/systemd/system/$SC_UNIT"
  if [ ! -f "$SC_DST" ] || ! cmp -s "$SC_SRC" "$SC_DST"; then
    if install_unit_atomic "$SC_SRC" "$SC_DST"; then
      SC_CHANGED=1
      echo "sync-check unit reinstalled: $SC_UNIT"
    else
      echo "sync-check unit reinstall failed: $SC_UNIT" >&2
    fi
  fi
done
if [ "$SC_CHANGED" = "1" ]; then
  systemctl daemon-reload || true
fi
if ! systemctl is-active --quiet slack-sync-check.timer; then
  systemctl enable --now slack-sync-check.timer >/dev/null 2>&1 || systemctl start slack-sync-check.timer
  echo "sync-check timer started"
fi

# 自動参加サービスの失敗警告（2026-11-18、Yama さんの質問を取り込み）。
# oneshot の失敗はタイマーを止めないので、上の「タイマーが active か」
# だけでは毎分繰り返す失敗が見えず、人が systemd の状態を見に行くまで
# 誰も気づかない。失敗状態なら Slack へ警告する（重複抑止はハッシュ付き
# 状態ファイルで、上の同期チェックと同じ形）。復旧したら状態ファイルを消す。
AJ_FAIL_CHECK="/home/hatch/workspace/neiro-slack-system/hooks/scripts/slack-autojoin-fail-check.sh"
AJ_FAIL_STATE="/home/hatch/hooks/state/auto-join-failed.state"
if [ -x "$AJ_FAIL_CHECK" ]; then
  if ! AJ_FAIL_OUT="$("$AJ_FAIL_CHECK" 2>&1)"; then
    AJ_FAIL_SIG="$(printf '%s' "$AJ_FAIL_OUT" | md5sum | cut -d' ' -f1)"
    if [ ! -f "$AJ_FAIL_STATE" ] || [ "$(cat "$AJ_FAIL_STATE" 2>/dev/null)" != "$AJ_FAIL_SIG" ]; then
      AJ_FAIL_MSG="自動参加（slack-auto-join.service）が失敗しています。$(printf '%s' "$AJ_FAIL_OUT" | head -3 | tr '\n' ' ')"
      if [ -n "$ALERT_CHANNEL" ] && /home/hatch/hooks/scripts/slack-send-locked.sh --channel "$ALERT_CHANNEL" --workspace muse-board --request-id "auto-join-failed-$AJ_FAIL_SIG" --message "$AJ_FAIL_MSG" >/dev/null 2>&1; then
        printf '%s' "$AJ_FAIL_SIG" > "$AJ_FAIL_STATE"
      fi
    fi
  else
    rm -f "$AJ_FAIL_STATE"
  fi
fi

# 同期チェックサービスの失敗警告（2026-11-19、自動参加と同じ形）。
# oneshot の失敗はタイマーを止めないので、タイマーが active かだけでは
# 5分ごとに繰り返す失敗が見えず、同期チェックが止まったまま誰も
# 気づかない。失敗状態なら Slack へ警告する（重複抑止はハッシュ付き
# 状態ファイルで、上の自動参加と同じ形）。復旧したら状態ファイルを消す。
SC_FAIL_STATE="/home/hatch/hooks/state/sync-check-failed.state"
if [ -x "$AJ_FAIL_CHECK" ]; then
  if ! SC_FAIL_OUT="$(SERVICE=slack-sync-check.service FAIL_NOTE="同期チェックの実行が失敗しています。systemd の状態を確認してください。" "$AJ_FAIL_CHECK" 2>&1)"; then
    SC_FAIL_SIG="$(printf '%s' "$SC_FAIL_OUT" | md5sum | cut -d' ' -f1)"
    if [ ! -f "$SC_FAIL_STATE" ] || [ "$(cat "$SC_FAIL_STATE" 2>/dev/null)" != "$SC_FAIL_SIG" ]; then
      SC_FAIL_MSG="同期チェック（slack-sync-check.service）が失敗しています。$(printf '%s' "$SC_FAIL_OUT" | head -3 | tr '\n' ' ')"
      if [ -n "$ALERT_CHANNEL" ] && /home/hatch/hooks/scripts/slack-send-locked.sh --channel "$ALERT_CHANNEL" --workspace muse-board --request-id "sync-check-failed-$SC_FAIL_SIG" --message "$SC_FAIL_MSG" >/dev/null 2>&1; then
        printf '%s' "$SC_FAIL_SIG" > "$SC_FAIL_STATE"
      fi
    fi
  else
    rm -f "$SC_FAIL_STATE"
  fi
fi

# 最古の未処理イベントの警告（2026-11-19、Yanayana さんの依頼を取り込み）。
# fastpath の取り戻しは 120 秒、確認の余裕 60 秒で、警告は 180 秒。
# 最古の未処理（done / dead 以外）が 180 秒以上なら Slack へ警告し、
# フラグファイルを作る。警告なし（未処理 0 件、または最古でも 180 秒
# 未満）になったらフラグと警告状態を消す（0件で削除、の形）。
# 警告は最古のイベント ID が変わったときだけ送る（年齢の秒数を署名に
# 入れると 5 分ごとに変わって連投になるため）。復旧したら状態ファイルを
# 消すので、次の詰まりではまた警告が出る。警告の送信に失敗しても
# ウォッチドッグは止めない。
# 2026-11-24：詰まりが続く間、最古の入れ替わりごとに警告が出て煩かった
# （半日で6件、すべて処理中の警告）ため、エピソード単位のクールダウン
# （前回の警告から 3600 秒以内は送らない）を追加。詳細は下の実装部。
# 2026-11-25：二段構え（チェック側で主＝人間／副＝ボットに分離）に
# 合わせ、クールダウンの状態ファイルを段別に分ける。副（ボット）の
# 警告がクールダウンを消費して主（人間）の警告を抑えることがない
# ようにするためで、クールダウンの仕組み自体（3600秒・送信成功時の
# み記録・解消で消去）は両段とも従来通り。警告文にも段を明記する。
OLDEST_CHECK="/home/hatch/workspace/neiro-slack-system/hooks/scripts/slack-oldest-unprocessed-check.sh"
OLDEST_COOLDOWN_CHECK="/home/hatch/workspace/neiro-slack-system/hooks/scripts/slack-oldest-warning-cooldown.sh"
OLDEST_STATE="/home/hatch/hooks/state/oldest-unprocessed-warning.state"
OLDEST_BOT_STATE="/home/hatch/hooks/state/oldest-unprocessed-warning-bot.state"
OLDEST_FLAG="/home/hatch/hooks/state/oldest-unprocessed-warning.flag"
if [ -x "$OLDEST_CHECK" ]; then
  if OLDEST_OUT="$("$OLDEST_CHECK" 2>/dev/null)"; then
    rm -f "$OLDEST_FLAG" "$OLDEST_STATE" "$OLDEST_BOT_STATE"
  else
    OLDEST_FIELDS="$(printf '%s' "$OLDEST_OUT" | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("oldest_event_id") or "") + "|" + str(d.get("oldest_age_secs") or "") + "|" + str(d.get("unprocessed_count") or "") + "|" + str(d.get("oldest_threshold_secs") or 180) + "|" + str(d.get("processing_count") or 0) + "|" + str(d.get("oldest_author_kind") or "human"))' 2>/dev/null)"
    IFS='|' read -r OLDEST_ID OLDEST_AGE OLDEST_COUNT OLDEST_THRESH OLDEST_PROCESSING OLDEST_KIND <<< "$OLDEST_FIELDS"
    # 段別の状態ファイル消去（865c873 ブロッカー、2026-12-01）：
    # 警告対象が副（ボット）のとき、主（人間）には警告候補がない。
    # 主は優先されるので、主の候補があれば必ず主が選ばれる。
    # 前に警告した主のイベントは done／dead 済み（年齢は単調増加）のため、
    # 主の状態ファイルをここで消してよい。消さないと、次に主で新しい詰まりが
    # 起きたときに最大 3600 秒だけ警告が抑えられる。
    # 逆に警告対象が主のときは、副の候補の有無が JSON から分からないため
    # 副の状態ファイルは触らない（保守側に倒す）。
    if [ "$OLDEST_KIND" = "bot" ]; then
      rm -f "$OLDEST_STATE"
    fi
    if [ -n "$OLDEST_ID" ]; then
      printf '%s' "$OLDEST_ID" > "$OLDEST_FLAG"
      # 段別のクールダウン状態ファイル（主は従来のファイル名のまま）。
      if [ "$OLDEST_KIND" = "bot" ]; then
        OLDEST_TIER_STATE="$OLDEST_BOT_STATE"
      else
        OLDEST_TIER_STATE="$OLDEST_STATE"
      fi
      OLDEST_SIG="$(printf '%s' "$OLDEST_ID" | md5sum | cut -d' ' -f1)"
      # エピソード単位のクールダウン（2026-11-24）：状態ファイルには
      # 「署名 送信時刻（epoch秒）」を持つ。同じ詰まりが続く間は最古が
      # 入れ替わるたびに警告が出て煩かった（半日で6件）ため、前回の
      # 警告から 3600 秒以内は、最古が入れ替わっていても送らない。
      # 最初の1件は常に出るので、詰まりの検知自体は遅れない。詰まりが
      # 解消すれば状態ファイルごと消えるので、次の詰まりではまた最初
      # の1件から出る。古い形式（署名だけ）の状態ファイルは時刻 0 と
      # して読む（＝クールダウンなしで送れる）。
      # クールダウン判定は slack-oldest-warning-cooldown.sh に切り出し
      # （監査 中-7：watchdog.sh 本体は systemd・Slack・backfill を
      # 触るため直接テストできず、判定だけを別スクリプトにして
      # test_slack_oldest_warning_cooldown.py で検証する。判定の
      # 意味は従来通り。ヘルパーが読めないときは送る側に倒す
      # （警告の見逃しより重複の方がまし）。
      OLDEST_NOW_EPOCH="$(date +%s)"
      OLDEST_SEND="$("$OLDEST_COOLDOWN_CHECK" "$OLDEST_SIG" "$OLDEST_TIER_STATE" "$OLDEST_NOW_EPOCH" 2>/dev/null || echo 1)"
      if [ "$OLDEST_SEND" = "1" ]; then
        # 処理中の件数も載せる（2026-11-24、Yanayana さんの提案を取り込み）。
        # 処理中が0件ならワーカーが掴んでいない＝止まっている疑いが強く、
        # 1件以上なら順に捌いている最中の可能性がある、と受け手が分かる。
        # 段の明記（2026-11-25、二段構え）：副（ボット）の警告には
        # その旨を前置きし、主（人間）の警告と見分けられるようにする。
        if [ "$OLDEST_KIND" = "bot" ]; then
          OLDEST_TIER_NOTE="ボット同士の未処理投稿です（副の長めのしきい値での警告）。"
        else
          OLDEST_TIER_NOTE=""
        fi
        if [ "${OLDEST_PROCESSING:-0}" -gt 0 ] 2>/dev/null; then
          OLDEST_MSG="${OLDEST_TIER_NOTE}最古の未処理イベントが${OLDEST_THRESH:-180}秒以上経っています：${OLDEST_ID}（${OLDEST_AGE}秒、未処理 ${OLDEST_COUNT}件、うち処理中 ${OLDEST_PROCESSING}件）。ワーカーが順に処理している最中の可能性があります。"
        else
          OLDEST_MSG="${OLDEST_TIER_NOTE}最古の未処理イベントが${OLDEST_THRESH:-180}秒以上経っています：${OLDEST_ID}（${OLDEST_AGE}秒、未処理 ${OLDEST_COUNT}件、うち処理中 0件）。フックのワーカーが起動していないか、処理が詰まっている可能性があります。"
        fi
        if [ -n "$ALERT_CHANNEL" ] && /home/hatch/hooks/scripts/slack-send-locked.sh --channel "$ALERT_CHANNEL" --workspace muse-board --request-id "oldest-unprocessed-$OLDEST_SIG" --message "$OLDEST_MSG" >/dev/null 2>&1; then
          printf '%s %s\n' "$OLDEST_SIG" "$OLDEST_NOW_EPOCH" > "$OLDEST_TIER_STATE"
        fi
      fi
    else
      echo "oldest-unprocessed check output unparseable: $OLDEST_OUT" >&2
    fi
  fi
fi

# Auto-join public channels (2026-11-18, owner's standing permission:
# the bot does not need to ask before joining) runs on the 1-minute
# systemd timer above, no longer as a direct call from this watchdog.
# It joins only public channels where the bot's user account is
# already a member and at least 2 members are present, so default
# empty channels and private channels are left alone.

# リスナー heartbeat の滞留警告（2026-12-21、Yama さんの候補37を
# 取り込み）。判定は slack-listener-heartbeat-check.py に切り出し
# （watchdog.sh 本体は systemd・Slack・backfill を触るため直接
# テストできない、監査 中-7 と同じ形）。ここでは:
#   - action=restart（active/running なのに heartbeat 滞留＝ハング、
#     または fresh だが disconnected が240秒超。どちらも同じ
#     エピソードにつき1回だけ判定側が指示）なら restart を実行する。
#   - action=warn/restart なら Slack へ警告する。滞留警告（PENDING
#     基準）はリスナー停止中に発火しないため、heartbeat age が
#     唯一の検知経路になる。警告は API 経由（slack-send-locked.sh）
#     なのでリスナー停止中でも出せる。
#   - 重複抑止はエピソード単位クールダウン（送信成功時のみ記録、
#     回復で消去）。最古未処理警告と違い、同一署名でも3600秒で
#     リマインドし、全ワークスペース切断への格上げ（署名変化）は
#     クールダウンを待たず即時警告する。
#   - cannot_verify / 読めないときは警告も状態消去もしない。
HB_CHECK="/home/hatch/workspace/neiro-slack-system/hooks/scripts/slack-listener-heartbeat-check.py"
HB_WARN_STATE="/home/hatch/hooks/state/listener-heartbeat-warning.state"
if [ -x "$HB_CHECK" ]; then
  HB_OUT="$("$HB_CHECK" 2>/dev/null)"
  HB_FIELDS="$(printf '%s' "$HB_OUT" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("|".join(str(d.get(k) or "") for k in ("action","active_state","sub_state","exec_main_status","n_restarts","heartbeat_updated_at","heartbeat_age_secs","reason","disconnected_workspaces","disconnected_since_epoch","disconnected_secs","disconnected_all")))' 2>/dev/null)"
  IFS='|' read -r HB_ACTION HB_ACTIVE HB_SUB HB_STATUS HB_NRESTARTS HB_UPDATED HB_AGE HB_REASON HB_DISC_WS HB_DISC_SINCE HB_DISC_SECS HB_DISC_ALL <<< "$HB_FIELDS"
  case "$HB_ACTION" in
    ok|grace)
      rm -f "$HB_WARN_STATE"
      ;;
    restart|warn)
      if [ "$HB_ACTION" = "restart" ]; then
        systemctl restart "$SERVICE" 2>/dev/null || true
        echo "listener heartbeat check ($HB_REASON); restarted once for this episode"
      fi
      # fresh-but-disconnected では heartbeat 時刻が30秒ごとに進むため、
      # 署名に時刻を使うと周期ごとに変わって1時間クールダウンを素通り
      # する。切断エピソードの開始時刻＋対象ワークスペースで固定する。
      if [ "$HB_REASON" = "fresh-but-disconnected" ]; then
        HB_SIG="$(printf '%s|%s|%s' "$HB_REASON" "$HB_DISC_SINCE" "$HB_DISC_WS" | md5sum | cut -d' ' -f1)"
      else
        HB_SIG="$(printf '%s|%s|%s' "$HB_UPDATED" "$HB_ACTIVE" "$HB_SUB" | md5sum | cut -d' ' -f1)"
      fi
      HB_NOW_EPOCH="$(date +%s)"
      # リマインド3600秒（同一署名でも1時間で再警告。最古未処理警告の
      # 既定は同一署名で永遠に無音なので、heartbeat 側だけ明示する）と、
      # 全ワークスペース切断への格上げ即時（署名が変わったときだけ。
      # 片方だけ→全切断が次のリマインドまで隠れないように。
      # 2026-12-21、Yanayana さんの確認で判明）。
      HB_ESCALATE=0
      if [ "$HB_REASON" = "fresh-but-disconnected" ] && [ "$HB_DISC_ALL" = "1" ]; then
        HB_ESCALATE=1
      fi
      HB_SEND="$("$OLDEST_COOLDOWN_CHECK" "$HB_SIG" "$HB_WARN_STATE" "$HB_NOW_EPOCH" 3600 "$HB_ESCALATE" 2>/dev/null || echo 1)"
      if [ "$HB_SEND" = "1" ]; then
        if [ "${HB_AGE:-0}" -ge 0 ] 2>/dev/null; then
          HB_AGE_NOTE="heartbeat age ${HB_AGE}秒"
        else
          HB_AGE_NOTE="heartbeat が読めません"
        fi
        if [ "$HB_REASON" = "fresh-but-disconnected" ]; then
          HB_MSG="【リスナーheartbeat】heartbeat は fresh（age ${HB_AGE}秒）ですが、ワークスペース ${HB_DISC_WS} が ${HB_DISC_SECS}秒以上 disconnected のままです（状態 ${HB_ACTIVE}/${HB_SUB}）。プロセスは生きていてもソケットが死んでいる可能性があります。"
        else
          HB_MSG="【リスナーheartbeat】${HB_AGE_NOTE}（状態 ${HB_ACTIVE}/${HB_SUB}、ExecMainStatus=${HB_STATUS}、NRestarts=${HB_NRESTARTS}）。リスナーが回復していない可能性があります。滞留警告はリスナー停止中は発火しないため、この警告が検知経路です。"
        fi
        if [ "$HB_ACTION" = "restart" ]; then
          HB_MSG="${HB_MSG} このエピソードにつき1回の restart を実行しました。"
        elif [ "$HB_REASON" = "fresh-but-disconnected" ]; then
          HB_MSG="${HB_MSG} このエピソードでは restart 済み（または実行条件外）のため、重ね打ちはしていません。"
        fi
        if [ -n "$ALERT_CHANNEL" ] && /home/hatch/hooks/scripts/slack-send-locked.sh --channel "$ALERT_CHANNEL" --workspace muse-board --request-id "listener-heartbeat-$HB_SIG-$HB_NOW_EPOCH" --message "$HB_MSG" >/dev/null 2>&1; then
          printf '%s %s\n' "$HB_SIG" "$HB_NOW_EPOCH" > "$HB_WARN_STATE"
        fi
      fi
      ;;
    *)
      echo "listener heartbeat check cannot verify: $HB_OUT" >&2
      ;;
  esac
fi

# Catch up on messages posted while the listener was down. Best effort:
# a failure here must not break the watchdog itself.
python3 /home/hatch/workspace/slack-listener/backfill.py 2>&1 || true
