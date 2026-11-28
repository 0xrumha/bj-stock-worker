# bj-stock-worker — WA sync: Optimus WhatsApp catalog → bj-stock

Sync worker that mirrors the Optimus WhatsApp Business catalog into bj-stock
(Supabase `units` / Reseller). It is the **BJ Stock Monitor** leg of Hermes:
every 15 minutes the Hermes monitor calls the sync runner, which fetches the
live catalog from an authenticated WhatsApp Web session and mirrors products
+ photos into Supabase.

This repo holds **only** the WA-sync worker. It is separate from:

- the bj-stock web app (`Mobimku/bj-stock`, Next.js + Supabase),
- the Hermes Marketplace automation (relist, worker, dashboard) — hundreds of
  scripts that live only on bjserver,
- the Hermes monitor core (`monitor.py`), which *calls* this worker but is not
  part of it.

## Sync chain

```
Hermes "BJ Stock Monitor" (every 15 min)
  └─ optimus_sync_run.py            # entry point; locks, preflight, fetch, mirror, state
       ├─ wa_session_keepalive.sh   # preflight: Xvfb :100 + Chromium CDP :9333 + WA tab
       │    └─ wa_whatsapp_bridge_ready.py  # probe: catalog bridge answers a 1-item query
       ├─ fetch_optimus_catalog.py  # CDP → WAWebBizProductCatalogBridge.queryCatalog
       │    └─ optimus-catalog-live.json    # snapshot (mode 0600, live state — NOT in repo)
       └─ optimus_media_sync.py     # RPC ingest + photo mirror to Supabase Storage
            └─ bj_stock_config.py   # Supabase config resolution (env / key file)
  (separately, cron) wa_browser_recycle.sh  # recycle the WA Chromium when RSS/age grows
```

Fail-closed throughout: an unreadable session, an incomplete snapshot, or a
media failure leaves the affected unit Delisted instead of publishing bad data.
The fetcher only calls the WA catalog bridge — it never reads chats, contacts,
or messages.

## Files

| File | Role |
| --- | --- |
| `scripts/bj-stock/optimus_sync_run.py` | Sync entry point (locks, keepalive → fetch → mirror → state + history) |
| `scripts/bj-stock/optimus_media_sync.py` | Ingest RPC + photo validation/mirror + Listed/Delisted |
| `scripts/bj-stock/bj_stock_config.py` | Supabase base/key resolution (env vars or `.supabase-key` file) |
| `scripts/bj-stock/wa_browser_recycle.sh` | Recycle the WA Chromium on RSS ≥ 2 GB or age ≥ 8 h |
| `scripts/bj-stock/test_wa_session_keepalive.py` | pytest for the keepalive (fake binaries, hermetic) |
| `scripts/wa_session_keepalive.sh` | One-shot WA session readiness: Xvfb, Chromium, tab restore |
| `scripts/wa_whatsapp_bridge_ready.py` | Read-only 1-item catalog probe used by the keepalive |
| `scripts/wa-catalog/fetch_optimus_catalog.py` | Catalog fetcher (CDP :9333 → bridge → snapshot JSON) |

## Deployment (bjserver)

The code expects its production paths (hardcoded):

- scripts → `/home/bjserver/.hermes/scripts/` and `.../scripts/bj-stock/`
- fetcher + snapshot → `/home/bjserver/.hermes/vnc-sessions/wa-catalog-6289618165758-20260831/`
- WA Chromium: snap Chromium, user-data-dir `/home/bjserver/snap/chromium/common/chromium`,
  Xvfb display `:100`, CDP port `9333`, VNC `:100`
- state files (live, not in repo): `optimus_sync_state.json`,
  `optimus_history.jsonl`, `optimus_sync.lock`, `wa_session.log` / `.pid` / `.lock`

Requirements: Python 3 with `websockets` and `Pillow` (`PIL`), Xvfb, Chromium.

## Credentials (values never live in this repo)

`optimus_media_sync.py` resolves Supabase credentials in this order:

1. env `NEXT_PUBLIC_SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`
2. `/mnt/sda2/BJsys/.env.local`, then `/home/bjserver/MinIO/.env.local`
3. `bj_stock_config.get_supabase_config()` — env `BJ_STOCK_SUPABASE_KEY` /
   `BJ_STOCK_SUPABASE_CONFIG` (chmod-600 file) / `bj-stock/.supabase-key`

The `.supabase-key` file and any `.env` file are git-ignored and must never be
committed. The catalog number `6289618165758` is the Optimus WA Business
catalog identifier (not a credential).

## Known quirks

- `optimus_media_sync.py` imports `autopost_config.load_supabase_config`
  (MinIO personal-post subsystem) but never calls it — a dead legacy import.
  For standalone use, either put `/home/bjserver/MinIO/scripts` on
  `PYTHONPATH` or delete that import line.
- `test_optimus_mirror.py` (Hermes-side) is intentionally **not** in this repo:
  it imports `monitor.py` from the Hermes core, which cannot be extracted
  cleanly. The keepalive test above runs standalone with pytest.
- `check_wa_new_products.sh` is intentionally **not** in this repo: it was a
  one-shot diagnostic for 3 specific products (already done), depends on the
  shared `wa_cdp.py` helper, and hardcodes a second WA number.
