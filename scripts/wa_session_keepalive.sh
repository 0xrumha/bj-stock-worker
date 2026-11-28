#!/usr/bin/env bash
# One-shot, idempotent WhatsApp catalog session readiness check.
# Intended for recurring cron and direct preflight from optimus_sync_run.py.
# Starts missing local dependencies detached, verifies CDP, then exits.

set -euo pipefail

DISPLAY_NUM=100
CDP_PORT=9333
USER_DATA_DIR="/home/bjserver/snap/chromium/common/chromium"
CATALOG_URL="https://web.whatsapp.com/catalog/6289618165758"
SESSION_DIR="/home/bjserver/.hermes/vnc-sessions/wa-catalog-6289618165758-20260831"
LOG="${SESSION_DIR}/wa_session.log"
PIDFILE="${SESSION_DIR}/wa_session.pid"
LOCKFILE="${SESSION_DIR}/wa_session.lock"
# Read-only probe that exits 0 only when the WA page's catalog bridge JS is
# loaded AND answers a query (see ensure_whatsapp_target). Optional: if absent,
# readiness falls back to the URL check alone.
BRIDGE_PROBE="${WA_BRIDGE_PROBE:-/home/bjserver/.hermes/scripts/wa_whatsapp_bridge_ready.py}"

mkdir -p "${SESSION_DIR}"
touch "${LOG}" "${LOCKFILE}"
chmod 600 "${LOG}" "${LOCKFILE}"

log() {
  printf '[%s] %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S')" "$*" >>"${LOG}"
}

cdp_ready() {
  curl -fsS --max-time 3 "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1
}

ensure_xvfb() {
  if pgrep -f "Xvfb :${DISPLAY_NUM}" >/dev/null 2>&1; then
    return 0
  fi

  log "Starting Xvfb on :${DISPLAY_NUM}"
  nohup setsid Xvfb ":${DISPLAY_NUM}" -screen 0 1280x900x24 -ac -nolisten tcp \
    >>"${LOG}" 2>&1 </dev/null 9>&- &

  for _ in $(seq 1 20); do
    if pgrep -f "Xvfb :${DISPLAY_NUM}" >/dev/null 2>&1; then
      log "Xvfb started"
      return 0
    fi
    sleep 0.25
  done

  printf 'Xvfb :%s failed to start\n' "${DISPLAY_NUM}" >&2
  return 1
}

ensure_chromium() {
  if cdp_ready; then
    return 0
  fi

  log "CDP port ${CDP_PORT} not responding; restarting Chromium"
  pkill -f "chromium.*--remote-debugging-port=${CDP_PORT}" 2>/dev/null || true
  sleep 1

  nohup setsid env DISPLAY=":${DISPLAY_NUM}" /snap/bin/chromium \
    --user-data-dir="${USER_DATA_DIR}" \
    --remote-debugging-port="${CDP_PORT}" \
    --remote-allow-origins='*' \
    --no-first-run \
    --no-default-browser-check \
    --disable-features=Translate \
    --disable-session-crashed-bubble \
    --disable-infobars \
    --window-size=1280,900 \
    --start-maximized \
    "${CATALOG_URL}" >>"${LOG}" 2>&1 </dev/null 9>&- &
  browser_pid=$!
  printf '%s\n' "${browser_pid}" >"${PIDFILE}"
  chmod 600 "${PIDFILE}"

  for _ in $(seq 1 40); do
    if cdp_ready; then
      log "Chromium started on CDP ${CDP_PORT}"
      return 0
    fi
    sleep 0.5
  done

  printf 'Chromium CDP %s failed to become ready\n' "${CDP_PORT}" >&2
  return 1
}

# True only when CDP advertises a WhatsApp Web page target. CDP liveness
# (/json/version) does NOT prove a usable page: the shared WA Chromium can be
# alive while its tab has drifted off web.whatsapp.com. Observed 2026-10-07:
# the tab sat on http://127.0.0.1:8080/#akses and every 15-min monitor tick
# failed with "Optimus sync exited 1: ... no WhatsApp page target on CDP 9333"
# (fetch_optimus_catalog.py L147). Readiness must assert the TARGET, not the port.
whatsapp_target_ready() {
  curl -fsS --max-time 3 "http://127.0.0.1:${CDP_PORT}/json/list" 2>/dev/null |
    python3 -c 'import json, sys
raw = sys.stdin.read()
try:
    targets = json.loads(raw)
except (json.JSONDecodeError, OSError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if any(
    t.get("type") == "page" and "web.whatsapp.com" in (t.get("url") or "")
    for t in targets) else 1)'
}

# True only when the WA page's catalog bridge modules are actually loaded. A
# matching URL is not enough: WhatsApp Web boots its JS app asynchronously, so
# `window.require('WAWebBizProductCatalogBridge')` is briefly undefined right
# after the tab opens — a fetch in that window fails exactly like the original
# drift (observed 2026-10-07: keeper restored the URL, the next fetch still
# raised). This reuses the same modules fetch_optimus_catalog.py needs.
whatsapp_bridge_ready() {
  [ -f "$BRIDGE_PROBE" ] || return 0   # probe absent → fall back to URL check
  python3 "$BRIDGE_PROBE" "http://127.0.0.1:${CDP_PORT}/json/list" >/dev/null 2>&1
}

# Navigate an existing WhatsApp tab to the catalog URL (no new tab).
# Prints the navigated target id; exits 1 when no WhatsApp page exists.
_navigate_whatsapp_tab() {
  python3 - "${CDP_PORT}" "$CATALOG_URL" <<'PYEOF'
import json, sys, urllib.request
from websockets.sync.client import connect
port = sys.argv[1]
url = sys.argv[2]
with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
    targets = json.load(r)
# Prefer a tab already on WhatsApp; otherwise take ANY page tab in this
# dedicated Chromium: a drifted tab (about:blank, another site) carries no
# WhatsApp URL anymore, so filtering by URL finds nothing and the caller
# would open a fresh tab instead of reusing the drifted one.
all_pages = [t for t in targets if t.get("type") == "page"]
wa_pages = [t for t in all_pages if "web.whatsapp.com" in (t.get("url") or "")]
pages = wa_pages or all_pages
if not pages or not pages[0].get("webSocketDebuggerUrl"):
    raise SystemExit(1)
with connect(pages[0]["webSocketDebuggerUrl"], open_timeout=5, close_timeout=3) as ws:
    ws.send(json.dumps({"id": 1, "method": "Page.navigate", "params": {"url": url}}))
    while True:
        msg = json.loads(ws.recv(timeout=10))
        if msg.get("id") == 1:
            if "error" in msg:
                raise SystemExit(1)
            break
print(pages[0]["id"])
PYEOF
}

# Close every other WhatsApp page tab except the kept one (full ids only).
# Best-effort: a failed close never fails the caller.
_close_other_whatsapp_tabs() {
  python3 - "${CDP_PORT}" "$1" <<'PYEOF'
import json, sys, urllib.request
port = sys.argv[1]
keep = sys.argv[2]
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
        targets = json.load(r)
except Exception:
    raise SystemExit(0)
for t in targets:
    if (t.get("type") == "page" and "web.whatsapp.com" in (t.get("url") or "")
            and t.get("id") != keep):
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/close/" + t["id"], timeout=5).read()
        except Exception:
            pass
PYEOF
}

# Restore the WhatsApp catalog tab when the shared WA Chromium is alive but its
# page target has drifted away (someone browsing in the shared profile, a
# crashed tab, etc.). Best-effort and idempotent: it never kills a healthy
# browser and never fails the caller — the fetcher still fails closed if the
# target cannot be restored.
#
# The old code opened a FRESH tab via /json/new on every failed preflight and
# never closed the old ones: one leaked tab per 15-min tick while logged out
# (14 tabs by 25 Nov 2026). Now the existing tab is navigated to the catalog
# URL instead; a new tab is opened only when no WhatsApp tab exists at all,
# and stale duplicates are closed afterwards.
ensure_whatsapp_target() {
  cdp_ready || return 0
  if whatsapp_target_ready && whatsapp_bridge_ready; then
    return 0
  fi
  log "CDP ${CDP_PORT} has no usable WhatsApp target; restoring ${CATALOG_URL}"
  if kept="$(_navigate_whatsapp_tab)"; then
    log "Reused WhatsApp tab ${kept} for ${CATALOG_URL}"
    _close_other_whatsapp_tabs "$kept"
  else
    # No WhatsApp tab at all: open exactly one (PUT is required; GET is 405).
    curl -fsS --max-time 8 -X PUT -G --data-urlencode "${CATALOG_URL}" \
      "http://127.0.0.1:${CDP_PORT}/json/new" >/dev/null 2>&1 || true
  fi
  # Wait for the tab URL AND the JS bridge: URL alone races the app boot.
  for _ in $(seq 1 60); do
    if whatsapp_target_ready && whatsapp_bridge_ready; then
      log "WhatsApp page target restored on CDP ${CDP_PORT}"
      return 0
    fi
    sleep 0.5
  done
  log "WhatsApp page target did not become usable on CDP ${CDP_PORT} after reopening"
  return 0
}

# Serialize the RESTART section only: two callers must not restart the same
# browser. The lock is released BEFORE the bridge wait below -- holding it
# across the wait (up to ~18 min: 60 iterations x a bridge probe that can
# take 10s+ while the page boots) made every later invocation fail after
# 30s with "Timed out waiting for WA session readiness lock", hiding the
# real cause. The wait itself is idempotent and needs no lock: it only
# navigates the existing tab, never kills a healthy browser.
(
  exec 9>"${LOCKFILE}"
  if ! flock -w 30 9; then
    printf 'Timed out waiting for WA session readiness lock\n' >&2
    exit 1
  fi
  ensure_xvfb
  ensure_chromium
)
# A live CDP port is not a usable session: the shared WA Chromium can be up
# while its tab has drifted off WhatsApp (see ensure_whatsapp_target). Reopen
# the catalog target so the 15-min Optimus sync never sees a WhatsApp-less CDP.
ensure_whatsapp_target
