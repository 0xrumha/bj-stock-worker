#!/usr/bin/env python3
"""Exit 0 only when the CDP :9333 WhatsApp page can actually answer a catalog query.

`wa_session_keepalive.sh` reopens the WA catalog tab when the shared Chromium
has drifted off web.whatsapp.com. But a target whose URL merely matches
`web.whatsapp.com` is NOT yet usable, and neither is one whose bridge modules
have only just loaded: WhatsApp Web boots asynchronously, so right after the tab
opens `window.require('WAWebBizProductCatalogBridge')` is briefly undefined AND
the catalog store is not yet synced (queryCatalog throws `CatalogUnknownError`).
A fetch started in either window fails exactly like the original drift
(observed 2026-10-07: keeper restored the tab, the immediately following
`fetch_optimus_catalog.py` still raised).

This probe therefore performs the SAME read-only operation the fetcher does — a
one-item catalog page query through the official bridge — so readiness means
"the fetch will succeed", not merely "a tab exists". It never inspects chats,
contacts, or messages, and never prints catalog contents.

Usage:  wa_whatsapp_bridge_ready.py [CDP_LIST_URL] [TARGET]
Exit 0 = catalog query answered, 1 = not ready (or CDP unreachable).
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request

CDP_LIST = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9333/json/list"
TARGET = sys.argv[2] if len(sys.argv) > 2 else "6289618165758@c.us"

# Minimal read-only catalog probe: same bridge + wid factory the fetcher uses,
# a single 1-item page. Returns true only when queryCatalog resolves.
EXPRESSION = r"""(async () => {
  const target = '__TARGET__';
  if (typeof window.require !== 'function') return false;
  let bridge, wid;
  try {
    bridge = window.require('WAWebBizProductCatalogBridge');
    wid = window.require('WAWebWidFactory').createWid(target);
  } catch (e) { return false; }
  if (!bridge || typeof bridge.queryCatalog !== 'function') return false;
  try {
    await bridge.queryCatalog(wid, undefined, 1, 600, 600, undefined, true,
                              undefined, undefined, undefined);
    return true;
  } catch (e) { return false; }
})()""".replace("__TARGET__", TARGET)


def _wa_targets() -> list[dict]:
    with urllib.request.urlopen(CDP_LIST, timeout=5) as response:
        raw = response.read()
    try:
        targets = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return []
    return [
        t for t in targets
        if t.get("type") == "page" and "web.whatsapp.com" in (t.get("url") or "")
    ]


def main() -> int:
    try:
        targets = _wa_targets()
    except Exception:
        return 1
    if not targets:
        return 1
    ws_url = targets[0].get("webSocketDebuggerUrl")
    if not ws_url:
        return 1
    try:
        from websockets.sync.client import connect
    except Exception:
        return 1
    try:
        with connect(ws_url, open_timeout=5, close_timeout=3, max_size=None) as ws:
            ws.send(json.dumps({
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": EXPRESSION,
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            }))
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                message = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
                if message.get("id") != 1:
                    continue
                result = message.get("result") or {}
                if "exceptionDetails" in result:
                    return 1
                return 0 if result.get("result", {}).get("value") is True else 1
    except Exception:
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
