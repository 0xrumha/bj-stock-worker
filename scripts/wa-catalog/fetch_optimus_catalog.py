#!/usr/bin/env python3
"""Fetch the complete Optimus catalog from the already-authenticated WA Web page.

The script invokes only WA's catalog bridge. It does not inspect chats, contacts, or
messages. Product media URLs are stored in a mode-0600 local snapshot and never
printed to stdout.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from websockets.sync.client import connect

SESSION = Path(__file__).resolve().parent
CDP_LIST = "http://127.0.0.1:9333/json/list"
OUTPUT = SESSION / "optimus-catalog-live.json"
TARGET = "6289618165758@c.us"


def page_target() -> dict:
    with urllib.request.urlopen(CDP_LIST, timeout=5) as response:
        pages = [row for row in json.load(response) if row.get("type") == "page"]
    if len(pages) != 1:
        raise RuntimeError(f"expected exactly one WhatsApp page, got {len(pages)}")
    if pages[0].get("url") != "https://web.whatsapp.com/":
        raise RuntimeError("authenticated WhatsApp Web page is not active")
    return pages[0]


def cdp_call(ws, message_id: int, method: str, params: dict, timeout: float = 120) -> dict:
    ws.send(json.dumps({"id": message_id, "method": method, "params": params}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
        if message.get("id") != message_id:
            continue
        if "error" in message:
            raise RuntimeError(message["error"])
        result = message.get("result", {})
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"])
        return result
    raise TimeoutError(method)


EXPRESSION = r"""(async () => {
  const target = '6289618165758@c.us';
  if (typeof window.require !== 'function') throw new Error('WA module loader unavailable');
  const bridge = window.require('WAWebBizProductCatalogBridge');
  const wid = window.require('WAWebWidFactory').createWid(target);
  if (!bridge || typeof bridge.queryCatalog !== 'function') throw new Error('queryCatalog unavailable');

  const chooseUrl = variants => {
    if (!Array.isArray(variants)) return null;
    const urls = variants.map(v => typeof v === 'string' ? v : v && v.value).filter(Boolean);
    return urls.length ? urls[urls.length - 1] : null;
  };
  const amount = value => {
    if (value == null || value === '') return null;
    const n = Number(value);
    if (!Number.isSafeInteger(n) || n < 0 || n % 1000 !== 0) {
      throw new Error('invalid amount1000: ' + String(value));
    }
    return n / 1000;
  };

  const products = [];
  const ids = new Set();
  const cursors = new Set();
  const pages = [];
  let cursor;
  let complete = false;
  let stopReason = '';

  for (let page = 1; page <= 50; page++) {
    const raw = await bridge.queryCatalog(
      wid, cursor, 100, 600, 600, undefined, true, undefined, undefined, undefined
    );
    const rows = Array.isArray(raw && raw.data) ? raw.data : [];
    const next = raw && raw.paging && raw.paging.cursors && raw.paging.cursors.after || '';
    pages.push({page, count: rows.length, has_next: Boolean(next)});

    for (const item of rows) {
      if (!item || !item.id) throw new Error('catalog item missing authoritative id');
      if (ids.has(item.id)) throw new Error('duplicate product id across pages: ' + item.id);
      ids.add(item.id);
      const listPrice = amount(item.price);
      const salePrice = amount(item.sale_price);
      const mainPhoto = chooseUrl(item.image_cdn_urls);
      const extraPhotos = Array.isArray(item.additional_image_cdn_urls)
        ? item.additional_image_cdn_urls.map(chooseUrl).filter(Boolean)
        : [];
      products.push({
        source_product_id: String(item.id),
        retailer_id: String(item.retailer_id || ''),
        name: String(item.name || ''),
        description: String(item.description || ''),
        currency: String(item.currency || ''),
        list_price_idr: listPrice,
        sale_price_idr: salePrice && salePrice > 0 ? salePrice : null,
        effective_price_idr: salePrice && salePrice > 0 ? salePrice : listPrice,
        availability: String(item.availability || ''),
        max_available: item.max_available == null ? null : Number(item.max_available),
        is_hidden: Boolean(item.is_hidden),
        is_sanctioned: Boolean(item.is_sanctioned),
        image_hashes: Array.isArray(item.image_hashes_for_whatsapp)
          ? item.image_hashes_for_whatsapp.map(String) : [],
        image_urls: [mainPhoto, ...extraPhotos].filter(Boolean),
      });
    }

    if (!next) {
      complete = true;
      stopReason = 'end_of_catalog';
      break;
    }
    if (cursors.has(next)) throw new Error('pagination cursor loop detected');
    cursors.add(next);
    cursor = next;
    if (rows.length === 0) throw new Error('empty page advertised a next cursor');
  }
  if (!complete) stopReason = 'page_limit';
  return {
    source: 'whatsapp_web_internal_catalog_bridge',
    target: 'optimus-admin',
    pagination_complete: complete,
    stop_reason: stopReason,
    pages,
    products,
  };
})()"""


def main() -> int:
    # Tolerate extra tabs: prefer the Optimus catalog tab, then any logged-in
    # WhatsApp page. The strict page_target() (exactly one page) aborted the
    # cron sync whenever a diagnostic tab was open (2026-09-03 13:46 incident).
    targets = json.loads(urllib.request.urlopen("http://127.0.0.1:9333/json/list", timeout=5).read())
    pages = [t for t in targets if t.get("type") == "page" and "web.whatsapp.com" in (t.get("url") or "")]
    if not pages:
        raise RuntimeError("no WhatsApp page target on CDP 9333")
    target = next((p for p in pages if "/catalog/" in (p.get("url") or "")), pages[0])
    with connect(target["webSocketDebuggerUrl"], max_size=None, open_timeout=10, close_timeout=5) as ws:
        result = cdp_call(
            ws,
            1,
            "Runtime.evaluate",
            {"expression": EXPRESSION, "awaitPromise": True, "returnByValue": True},
        )
    value = result.get("result", {}).get("value")
    if not isinstance(value, dict):
        raise RuntimeError("catalog bridge returned no structured value")
    products = value.get("products")
    if not isinstance(products, list):
        raise RuntimeError("catalog products are not a list")
    generated_at = datetime.now(UTC).isoformat()
    # Signed WhatsApp media URLs can rotate while the product and image content
    # are unchanged. Exclude those ephemeral URLs from the business snapshot
    # hash; image_hashes still make actual upstream photo changes observable.
    stable_products = [
        {key: val for key, val in product.items() if key != "image_urls"}
        for product in products
    ]
    canonical = json.dumps(stable_products, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    snapshot = {**value, "generated_at": generated_at, "product_count": len(products),
                "snapshot_sha256": hashlib.sha256(canonical.encode()).hexdigest()}
    OUTPUT.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(OUTPUT, 0o600)

    available = [p for p in products if p["availability"] == "in stock" and not p["is_hidden"]]
    promo = [p for p in products if p.get("sale_price_idr")]
    prices = [p["effective_price_idr"] for p in available if p.get("effective_price_idr")]
    summary = {
        "pagination_complete": snapshot["pagination_complete"],
        "pages": snapshot["pages"],
        "product_count": len(products),
        "publicly_available_count": len(available),
        "promo_price_count": len(promo),
        "min_effective_price_idr": min(prices) if prices else None,
        "max_effective_price_idr": max(prices) if prices else None,
        "retailer_ids": [p["retailer_id"] for p in products],
        "snapshot_sha256": snapshot["snapshot_sha256"],
        "snapshot_file": str(OUTPUT),
        "snapshot_mode": oct(OUTPUT.stat().st_mode & 0o777),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if snapshot["pagination_complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
