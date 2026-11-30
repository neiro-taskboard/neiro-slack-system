#!/usr/bin/env bash
# slack-oldest-warning-cooldown.sh — 最古未処理警告のクールダウン判定。
#
# 背景（監査 中-7、2026-11-21 Yama さん指摘「警告再発にテストなし」）：
# watchdog.sh の最古未処理警告は、同じ詰まりが続く間は最古が入れ替わる
# たびに警告が出て煩かった（2026-11-24、半日で6件）ため、エピソード
# 単位のクールダウンがある。状態ファイルには「署名 送信時刻（epoch秒）」
# を持ち、送信するのは次の場合だけ：
#   ・前回署名と違う、かつ
#   ・前回署名が空（初回）、または前回警告から 3600 秒以上経過。
# 同じ署名が居座り続ける限り、3600 秒経っても再警告しない（2026-11-30
# に watchdog.sh 281〜312 行目を再読して訂正：初版の「同一署名＋
# 3600 秒以上→警告あり」は実装と合わない）。
# 古い形式（署名だけ）の状態ファイルは時刻 0 として読む。
#
# 使い方：slack-oldest-warning-cooldown.sh <署名> <状態ファイル> [現在時刻(epoch)]
# 出力：送るなら 1、送らないなら 0 を stdout に1行出す。exit 0。
# 副作用なし（状態ファイルは読むだけ。書き込みは呼び出し側が送信成功
# 時に行う）。watchdog.sh から呼ぶほか、テストから直接呼べる。
set -u

SIG="${1:-}"
STATE_FILE="${2:-}"
NOW_EPOCH="${3:-$(date +%s)}"

PREV_SIG=""
PREV_EPOCH=0
if [ -n "$STATE_FILE" ] && [ -f "$STATE_FILE" ]; then
  read -r PREV_SIG PREV_EPOCH < "$STATE_FILE" || true
  case "$PREV_EPOCH" in ''|*[!0-9]*) PREV_EPOCH=0 ;; esac
fi

if [ "$PREV_SIG" != "$SIG" ]; then
  if [ -z "$PREV_SIG" ] || [ $((10#$NOW_EPOCH - 10#$PREV_EPOCH)) -ge 3600 ]; then
    echo 1
    exit 0
  fi
fi
echo 0
