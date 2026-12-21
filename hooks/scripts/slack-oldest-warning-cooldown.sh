#!/usr/bin/env bash
# slack-oldest-warning-cooldown.sh — 警告のクールダウン判定。
#
# 背景（監査 中-7、2026-11-21 Yama さん指摘「警告再発にテストなし」）：
# watchdog.sh の最古未処理警告は、同じ詰まりが続く間は最古が入れ替わる
# たびに警告が出て煩かった（2026-11-24、半日で6件）ため、エピソード
# 単位のクールダウンがある。状態ファイルには「署名 送信時刻（epoch秒）」
# を持ち、既定（引数3つ）で送信するのは次の場合だけ：
#   ・前回署名と違う、かつ
#   ・前回署名が空（初回）、または前回警告から 3600 秒以上経過。
# 同じ署名が居座り続ける限り、3600 秒経っても再警告しない（2026-11-30
# に watchdog.sh を再読して訂正：初版の「同一署名＋3600 秒以上→警告
# あり」は実装と合わない）。最古未処理警告はこの既定のまま使う。
#
# heartbeat 警告（2026-12-21 追加、Yanayana さんの確認が契機）は
# リマインドと格上げが要るため、任意引数で足す：
#   ・REMIND_SECS > 0: 同じ署名でも前回送信から REMIND_SECS 以上
#     経てば再警告する（継続中のリマインド）。既定 0 は再警告なし。
#     これが無いと「1時間リマインド」のつもりが同一署名では永遠に
#     無音になる（実際にそうなっていた）。
#   ・ESCALATE=1: 署名が前回と違うときだけ、3600 秒クールダウンを
#     待たずに送る。片方だけ disconnected から全ワークスペース
#     disconnected への格上げを、次のリマインドまで隠さないため。
#     署名が同じ（最初から全切断で警告済み）なら即時再送はしない。
# 古い形式（署名だけ）の状態ファイルは時刻 0 として読む。
#
# 使い方：slack-oldest-warning-cooldown.sh <署名> <状態ファイル> \
#           [現在時刻(epoch)] [REMIND_SECS] [ESCALATE]
# 出力：送るなら 1、送らないなら 0 を stdout に1行出す。exit 0。
# 副作用なし（状態ファイルは読むだけ。書き込みは呼び出し側が送信成功
# 時に行う）。watchdog.sh から呼ぶほか、テストから直接呼べる。
set -u

SIG="${1:-}"
STATE_FILE="${2:-}"
NOW_EPOCH="${3:-$(date +%s)}"
REMIND_SECS="${4:-0}"
ESCALATE="${5:-0}"
case "$REMIND_SECS" in ''|*[!0-9]*) REMIND_SECS=0 ;; esac

PREV_SIG=""
PREV_EPOCH=0
if [ -n "$STATE_FILE" ] && [ -f "$STATE_FILE" ]; then
  read -r PREV_SIG PREV_EPOCH < "$STATE_FILE" || true
  case "$PREV_EPOCH" in ''|*[!0-9]*) PREV_EPOCH=0 ;; esac
fi

ELAPSED=$((10#$NOW_EPOCH - 10#$PREV_EPOCH))
if [ -z "$PREV_SIG" ]; then
  echo 1
  exit 0
fi
if [ "$PREV_SIG" != "$SIG" ]; then
  if [ "$ESCALATE" = "1" ] || [ "$ELAPSED" -ge 3600 ]; then
    echo 1
    exit 0
  fi
elif [ "$REMIND_SECS" -gt 0 ] && [ "$ELAPSED" -ge "$REMIND_SECS" ]; then
  echo 1
  exit 0
fi
echo 0
