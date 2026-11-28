#!/usr/bin/env bash
# WhatsApp catalog Chromium recycle guard.
#
# The WA catalog session (:9333) has NO memory/age guard today: it can live
# for days and grow toward 1.5 GB+ peak, which — together with fb1/fb2 trees —
# pushes the 11 GB host into swap and eventually triggers the kernel OOM-killer
# (observed: WA tree 1.4–1.5 GB peak, systemd cgroup accounting, autoheal had to
# relaunch fb2 at 10:50 after its old tree was reaped).
#
# This script mirrors `fb-relist/browser_recycle.sh` semantics but for the WA
# catalog session: recycle when the tree RSS >= threshold OR age >= limit, only
# when the session's own lock is free (never interrupt an active WA writer), and
# then let `wa_session_keepalive.sh` relaunch it on the next cron tick.
#
# Safe no-op when the browser is absent or healthy. Idempotent, cron-friendly.
set -uo pipefail

CDP_PORT="${WA_CDP_PORT:-9333}"
SESSION_DIR="${WA_SESSION_DIR:-/home/bjserver/.hermes/vnc-sessions/wa-catalog-6289618165758-20260831}"
LOCKFILE="${SESSION_DIR}/wa_session.lock"
# Shared operation lock: held by optimus_sync_run.py across ensure/fetch/mirror.
# When this lock is held, the recycler must defer — killing the browser would
# abort a live catalog sync.  Matches the lock optimus acquires via
# WA_OPERATION_LOCK / optimus_sync_run.py's OPERATION_LOCK constant.
OPERATION_LOCK="${WA_OPERATION_LOCK:-${BASE:-/home/bjserver/.hermes/scripts/bj-stock}/wa-browser-operation.lock}"
MAX_TREE_RSS_MB="${WA_MAX_TREE_RSS_MB:-2000}"
MAX_AGE_SECONDS="${WA_MAX_AGE_SECONDS:-28800}"   # 8h
# profile dir for orphan sweep; matches wa_session_keepalive.sh
USER_DATA_DIR="${WA_USER_DATA_DIR:-/home/bjserver/snap/chromium/common/chromium}"

log() { printf '[%s] %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S')" "$*"; }

cdp_up() { curl -fsS --max-time 3 "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1; }

browser_root_pid() {
  ss -tlnpH 2>/dev/null | awk -v p=":${CDP_PORT}" '
    $4 ~ p { match($0, /pid=[0-9]+/); if (RSTART) { print substr($0, RSTART+4, RLENGTH-4); exit } }'
}

browser_tree_rss_mb() {
  local root="$1"
  [ -n "$root" ] || { echo 0; return; }
  ps -eo pid=,ppid=,rss= 2>/dev/null | awk -v root="$root" '
    { ppid[$1]=$2; rss[$1]=$3 }
    END {
      total = 0
      for (p in rss) {
        x = p
        for (i = 0; i < 12; i++) {
          if (x == root) { total += rss[p]; break }
          if (!(x in ppid)) break
          x = ppid[x]
        }
      }
      printf "%d", total / 1024
    }'
}

browser_age_seconds() {
  local root="$1" started epoch now
  [ -n "$root" ] || { echo 0; return; }
  started=$(ps -o lstart= -p "$root" 2>/dev/null)
  [ -n "$started" ] || { echo 0; return; }
  epoch=$(date -d "$started" +%s 2>/dev/null) || { echo 0; return; }
  now=$(date +%s)
  echo $((now - epoch))
}

main() {
  local root rss age why="" children
  local operation_lock_fd session_lock_fd
  root=$(browser_root_pid)
  [ -n "$root" ] || { log "WA CDP ${CDP_PORT} down — nothing to recycle (keepalive will relaunch)"; exit 0; }
  rss=$(browser_tree_rss_mb "$root")
  age=$(browser_age_seconds "$root")
  # Guard: a just-relaunched tree shows a high transient RSS (page cache / old
  # tree coalescing). Never recycle a browser younger than 60s; the keepalive
  # will report it healthy on its own next tick.
  if [ "$age" -lt 60 ]; then
    log "WA tree young (age=${age}s) — skip recycle"
    exit 0
  fi
  if [ "$rss" -lt "$MAX_TREE_RSS_MB" ] && [ "$age" -lt "$MAX_AGE_SECONDS" ]; then
    log "WA tree healthy: rss=${rss}MB age=${age}s (pid ${root})"
    exit 0
  fi
  [ "$rss" -ge "$MAX_TREE_RSS_MB" ] && why="rss=${rss}MB>=${MAX_TREE_RSS_MB}"
  [ "$age" -ge "$MAX_AGE_SECONDS" ] && why="${why:+$why,}age=${age}s>=${MAX_AGE_SECONDS}"
  log "WA recycle candidate on :${CDP_PORT}: ${why} (pid ${root})"

  # Acquire both locks non-blockingly and retain their descriptors until every
  # termination/escalation action is complete. Missing/unopenable lock files are
  # unsafe: defer rather than treating them as proof that no writer is active.
  if ! { exec {operation_lock_fd}>>"$OPERATION_LOCK"; } 2>/dev/null; then
    log "recycle deferred: cannot open operation lock (${OPERATION_LOCK})"
    exit 0
  fi
  if ! flock -n "$operation_lock_fd" 2>/dev/null; then
    log "recycle deferred: operation lock busy (optimus sync active)"
    exit 0
  fi

  if ! { exec {session_lock_fd}>>"$LOCKFILE"; } 2>/dev/null; then
    log "recycle deferred: cannot open WA session lock (${LOCKFILE})"
    exit 0
  fi
  if ! flock -n "$session_lock_fd" 2>/dev/null; then
    log "recycle deferred: WA session lock busy (writer active)"
    exit 0
  fi

  log "recycling WA browser pid ${root} on :${CDP_PORT} (${why})"
  children=$(ps -eo pid=,ppid= 2>/dev/null | awk -v r="$root" '$2==r{print $1}' | tr '\n' ' ')
  kill -TERM "$root" $children 2>/dev/null || true
  for _ in $(seq 1 10); do cdp_up || break; sleep 1; done
  if cdp_up; then
    kill -KILL "$root" $children 2>/dev/null || true
    sleep 2
  fi
  pkill -f "chromium.*--remote-debugging-port=${CDP_PORT}" 2>/dev/null || true
  sleep 1
  log "WA browser recycled; wa_session_keepalive will relaunch on next tick"
  exit 0

}

main "$@"