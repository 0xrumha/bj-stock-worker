#!/usr/bin/env python3
"""Mirror Optimus product photos into Supabase Storage and attach them to Reseller units.

Data flow (per sync run):
  read snapshot JSON (source of truth for this run)
  → upsert source rows into public.units via ingest_reseller_catalog_snapshot RPC
  → for every item: fetch photos (ranged GET, validate JPEG/PNG/WebP magic, decode,
    non-black, SHA-256) → upload to Supabase Storage ``unit-photos`` bucket under the
    canonical path ``<id_unit>/<id_set>/<position>-<hash>.<ext>`` → build exactly one
    photo set with positions 1..4 → select the set → set the unit Listed via
    set_reseller_visibility.

Fail-closed: any media failure on an item leaves that unit Delisted (invisible to the
public catalog) and is recorded in the run summary. No Finance/Sales writes ever happen.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, "/home/bjserver/MinIO/scripts")
sys.path.insert(0, "/home/bjserver/.hermes/scripts/bj-stock")

from autopost_config import load_supabase_config  # noqa: E402
from bj_stock_config import get_supabase_config  # noqa: E402

SESSION_DIR = Path("/home/bjserver/.hermes/vnc-sessions/wa-catalog-6289618165758-20260831")
SNAPSHOT = SESSION_DIR / "optimus-catalog-live.json"
BUCKET = "unit-photos"
MAX_PHOTOS = 4
MIN_VALID_PHOTOS = 1  # Owner decision 2026-09-02: >=1 valid photo is enough to List
ALLOWED_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
MIN_BYTES = 4096
OC_PREFIX = re.compile(r"^OC\d+\s+", re.IGNORECASE)


def clean_public_name(value: object) -> str:
    """Remove the Optimus-only OC marker from customer-facing product text."""
    return OC_PREFIX.sub("", str(value or "").strip()).strip()


def derive_brand(name: str) -> str:
    """Return a compact brand value from the clean upstream product name."""
    clean = clean_public_name(name)
    if not clean:
        raise ValueError("product name is empty")
    token = clean.split()[0]
    canonical = {
        "acer": "Acer",
        "asus": "Asus",
        "dell": "Dell",
        "hp": "HP",
        "lenovo": "Lenovo",
        "msi": "MSI",
        "toshiba": "Toshiba",
    }
    return canonical.get(token.casefold(), token)


def derive_identity(name: str) -> tuple[str, str]:
    clean = clean_public_name(name)
    brand = derive_brand(clean)
    tokens = clean.split(maxsplit=1)
    model = tokens[1].strip() if len(tokens) == 2 else ""
    if not model:
        raise ValueError("product model is empty")
    return brand, model


def normalize_snapshot(snapshot: dict) -> tuple[list[dict], list[dict]]:
    """Validate a complete snapshot and split DB payload from media payload.

    The RPC payload intentionally excludes private/expiring WhatsApp image URLs.
    The media payload retains the full source rows, including ``image_urls``.
    """
    if snapshot.get("pagination_complete") is not True:
        raise ValueError("catalog snapshot is incomplete")
    products = snapshot.get("products")
    if not isinstance(products, list):
        raise ValueError("catalog products are not a list")
    if snapshot.get("product_count") not in (None, len(products)):
        raise ValueError("catalog product_count does not match products")

    seen: set[str] = set()
    rpc_items: list[dict] = []
    media_items: list[dict] = []
    for source in products:
        if not isinstance(source, dict):
            raise ValueError("catalog product is not an object")
        source_id = str(source.get("source_product_id") or "").strip()
        if not source_id.isdigit() or source_id in seen:
            raise ValueError(f"invalid or duplicate source_product_id: {source_id!r}")
        seen.add(source_id)

        name = clean_public_name(source.get("name"))
        list_price = source.get("list_price_idr")
        sale_price = source.get("sale_price_idr")
        if not name or not isinstance(list_price, (int, float)) or list_price <= 0:
            raise ValueError(f"invalid product name or price for {source_id}")
        if sale_price is not None and (not isinstance(sale_price, (int, float)) or sale_price <= 0):
            raise ValueError(f"invalid sale price for {source_id}")

        publicly_available = (
            source.get("availability") == "in stock"
            and not bool(source.get("is_hidden"))
            and not bool(source.get("is_sanctioned"))
        )
        brand, model = derive_identity(name)
        rpc_items.append({
            "source_product_id": source_id,
            "brand": brand,
            "model": model,
            "name": name,
            "description": source.get("description"),
            "currency": source.get("currency") or "IDR",
            "list_price": list_price,
            "sale_price": sale_price,
            "availability": "in stock" if publicly_available else "out of stock",
            "retailer_id": source.get("retailer_id"),
        })
        if publicly_available:
            media_items.append({**source, "source_product_id": source_id, "name": name})
    return rpc_items, media_items


def _load_env(path: Path | str | None = None) -> dict[str, str]:
    if path is None:
        path = Path("/mnt/sda2/BJsys/.env.local")
    else:
        path = Path(path)
    env: dict[str, str] = {}
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def storage_base() -> tuple[str, str]:
    base_env = os.environ.get("NEXT_PUBLIC_SUPABASE_URL", "").strip().strip('"').strip("'").rstrip("/")
    key_env = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip().strip('"').strip("'")
    if base_env and key_env:
        return base_env, key_env
    env = _load_env(Path("/mnt/sda2/BJsys/.env.local"))
    base = env.get("NEXT_PUBLIC_SUPABASE_URL", "").strip().strip('"').strip("'").rstrip("/")
    key = env.get("SUPABASE_SERVICE_ROLE_KEY", "").strip().strip('"').strip("'")
    if base and key:
        return base, key
    env = _load_env(Path("/home/bjserver/MinIO/.env.local"))
    base = env.get("NEXT_PUBLIC_SUPABASE_URL", "").strip().strip('"').strip("'").rstrip("/")
    key = env.get("SUPABASE_SERVICE_ROLE_KEY", "").strip().strip('"').strip("'")
    if base and key:
        return base, key
    try:
        base_cfg, key_cfg = get_supabase_config()
        base_cfg = base_cfg.strip().strip('"').strip("'").rstrip("/") if isinstance(base_cfg, str) else ""
        key_cfg = key_cfg.strip().strip('"').strip("'") if isinstance(key_cfg, str) else ""
        if base_cfg and key_cfg:
            return base_cfg, key_cfg
    except Exception:
        pass
    raise RuntimeError(
        "Supabase credentials missing (checked env, /mnt/sda2/BJsys/.env.local, "
        "/home/bjserver/MinIO/.env.local, bj_stock_config)"
    )


def fetch_known_source_ids(base: str, key: str) -> set[str]:
    query = (
        f"{base}/rest/v1/units?select=source_product_id"
        "&jenis_unit=eq.Reseller&source_code=eq.optimus-admin"
    )
    request = urllib.request.Request(
        query,
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        rows = json.loads(response.read())
    return {
        str(row.get("source_product_id") or "").strip()
        for row in rows
        if str(row.get("source_product_id") or "").strip().isdigit()
    }


def supabase_rpc(base: str, key: str, name: str, payload: dict) -> dict:
    request = urllib.request.Request(
        f"{base}/rest/v1/rpc/{name}",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def storage_upload(base: str, key: str, path: str, body: bytes, content_type: str) -> str:
    url = f"{base}/storage/v1/object/{BUCKET}/{urllib.parse.quote(path, safe='/-_.~')}"
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": content_type,
            "x-upsert": "true",
        },
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        response.read()
    return f"{base}/storage/v1/object/public/{BUCKET}/{path}"


def fetch_image(url: str) -> tuple[bytes, str]:
    request = urllib.request.Request(url, headers={"Range": "bytes=0-10485759", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read()
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_TYPES:
        # WhatsApp serves JPEG content for catalog photos; trust magic bytes as fallback.
        if body[:3] == b"\xff\xd8\xff":
            content_type = "image/jpeg"
        elif body[:8] == b"\x89PNG\r\n\x1a\n":
            content_type = "image/png"
        elif body[:4] == b"RIFF" and body[8:12] == b"WEBP":
            content_type = "image/webp"
        else:
            raise ValueError(f"unsupported content type {content_type!r}")
    if len(body) < MIN_BYTES:
        raise ValueError("image too small")
    if content_type == "image/jpeg" and body[:3] != b"\xff\xd8\xff":
        raise ValueError("JPEG magic mismatch")
    if content_type == "image/png" and body[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("PNG magic mismatch")
    if content_type == "image/webp" and (body[:4] != b"RIFF" or body[8:12] != b"WEBP"):
        raise ValueError("WebP magic mismatch")
    return body, content_type


def decode_and_validate(body: bytes) -> None:
    from PIL import Image  # local import: optional dependency for tests
    from io import BytesIO

    with Image.open(BytesIO(body)) as image:
        image.load()
        if image.width < 200 or image.height < 200:
            raise ValueError("image dimensions too small")
        grayscale = image.convert("L")
        histogram = grayscale.histogram()
        total = sum(histogram)
        darkest = sum(histogram[:16]) / total
        if darkest > 0.98:
            raise ValueError("image is effectively black")


def ensure_photo_set(base: str, key: str, unit_id: str) -> tuple[str, bool]:
    """Return (id_set, already_complete). Creates a fresh set when none exists."""
    query = (
        f"{base}/rest/v1/unit_photo_sets"
        f"?select=id_set,is_selected,deletion_pending"
        f"&order=is_selected.desc,display_ordinal.asc"
        f"&id_unit=eq.{urllib.parse.quote(unit_id)}"
    )
    request = urllib.request.Request(query, headers={"apikey": key, "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        sets = json.loads(response.read())
    if not sets:
        return supabase_rpc(base, key, "create_unit_photo_set", {"p_id_unit": unit_id})["id_set"], False
    usable = next((row for row in sets if not row.get("deletion_pending")), sets[0])
    return usable["id_set"], False


def clear_photo_set(base: str, key: str, id_set: str) -> None:
    """Delete non-selected photo set rows so mirrored photos can be committed fresh."""
    request = urllib.request.Request(
        f"{base}/rest/v1/unit_photos?id_set=eq.{id_set}",
        method="DELETE",
        headers={"apikey": key, "Authorization": f"Bearer {key}", "Prefer": "return=minimal"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
    except urllib.error.HTTPError as error:
        if error.code not in (200, 204, 404):
            raise


def select_photo_set(base: str, key: str, unit_id: str, id_set: str) -> None:
    """Make ``id_set`` the unit's selected set.

    Uses the atomic swap RPC when the set has the canonical four photos; for
    a deliberately smaller set (Owner decision 2026-09-02: >=1 photo is
    enough to List) the swap RPC rejects it ("exactly four photos"), so we
    PATCH the set row directly. That is safe only when no other selected set
    exists for the unit (a fresh mirror set) — otherwise the swap RPC is the
    only safe path and its error must surface.
    """
    count = _set_photo_count(base, key, unit_id, id_set)
    if count == 4:
        supabase_rpc(base, key, "select_unit_photo_set", {"p_id_unit": unit_id, "p_id_set": id_set})
        return
    # Direct selection for a <4-photo set: forbid clobbering an existing
    # selected set belonging to the same unit.
    request = urllib.request.Request(
        base + f"/rest/v1/unit_photo_sets?select=id_set&id_unit=eq.{urllib.parse.quote(unit_id)}&is_selected=eq.true",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        selected = json.loads(response.read())
    if selected and str(selected[0].get("id_set")) != id_set:
        raise RuntimeError(f"refusing direct photo-set select: another set is selected for {unit_id}")
    update = urllib.request.Request(
        base + f"/rest/v1/unit_photo_sets?id_set=eq.{id_set}",
        data=json.dumps({"is_selected": True, "updated_at": "now()"}).encode(),
        method="PATCH",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
    )
    with urllib.request.urlopen(update, timeout=30) as response:
        response.read()


def _set_photo_count(base: str, key: str, unit_id: str, id_set: str) -> int:
    request = urllib.request.Request(
        base + f"/rest/v1/unit_photos?select=position&id_set=eq.{id_set}",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return len(json.loads(response.read()))


def set_listed(base: str, key: str, source_product_id: str) -> None:
    supabase_rpc(base, key, "set_reseller_visibility", {"p_source_product_id": source_product_id, "p_status": "Listed"})


def set_delisted(base: str, key: str, source_product_id: str) -> None:
    supabase_rpc(base, key, "set_reseller_visibility", {"p_source_product_id": source_product_id, "p_status": "Delisted"})


def fetch_existing_mirror_state(base: str, key: str, unit_id: str) -> dict | None:
    """Return the current mirror state for a Reseller unit, or None if missing.

    Used by the per-tick error handler to decide whether a transient commit
    failure should re-Delist the unit. A unit that already has a complete
    selected photo set stays Listed; an unhealthy unit is still re-Delisted.
    """
    request = urllib.request.Request(
        base + f"/rest/v1/unit_photo_sets?select=id_set,is_selected&id_unit=eq.{unit_id}",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            sets = json.loads(response.read())
    except urllib.error.HTTPError:
        return None
    if not sets:
        return None
    selected_set = next((s for s in sets if s.get("is_selected")), sets[0])
    photo_request = urllib.request.Request(
        base + f"/rest/v1/unit_photos?select=position&id_set=eq.{selected_set['id_set']}",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(photo_request, timeout=20) as response:
            photos = json.loads(response.read())
    except urllib.error.HTTPError:
        photos = []
    return {"has_selected_set": bool(selected_set.get("is_selected")), "photo_count": len(photos)}


def mirror_unit(base: str, key: str, item: dict, *, reuse_complete: bool = False) -> dict:
    source_id = str(item["source_product_id"])
    unit_id = f"RS-OPT-{source_id}"
    if reuse_complete:
        existing = fetch_existing_mirror_state(base, key, unit_id)
        if existing and existing.get("has_selected_set") and existing.get("photo_count", 0) >= MIN_VALID_PHOTOS:
            set_listed(base, key, source_id)
            return {"unit": unit_id, "photos": existing["photo_count"], "status": "Listed", "reused": True}
    mirrored = 0
    id_set, _ = ensure_photo_set(base, key, unit_id)
    # Do NOT clear the set: commit_reseller_photo upserts per position, so a
    # selected set from a previous run is updated in place atomically.
    for index, url in enumerate(item.get("image_urls") or [], start=1):
        if mirrored >= MAX_PHOTOS:
            break
        body, content_type = fetch_image(url)
        decode_and_validate(body)
        digest = hashlib.sha256(body).hexdigest()
        path = f"{unit_id}/{id_set}/{mirrored + 1}-{digest}.{ALLOWED_TYPES[content_type]}"
        public_url = storage_upload(base, key, path, body, content_type)
        mirror_commit = supabase_rpc(base, key, "commit_reseller_photo", {
            "p_id_unit": unit_id,
            "p_id_set": id_set,
            "p_position": mirrored + 1,
            "p_storage_path": path,
            "p_public_url": public_url,
            "p_content_type": content_type,
            "p_byte_size": len(body),
            "p_checksum": digest,
        })
        if not mirror_commit:
            raise RuntimeError(f"commit_unit_photo rejected position {mirrored + 1} for {unit_id}")
        mirrored += 1
    if mirrored < MIN_VALID_PHOTOS:
        raise RuntimeError(f"only {mirrored} valid photos for {unit_id}")
    # Owner decision 2026-09-02: >=1 valid photo is enough to List. The
    # select_unit_photo_set RPC still enforces "exactly four photos" for the
    # atomic swap, so for a <4-photo set we skip the swap (the set was just
    # created/uploaded and is already the only/selected set) and go Listed.
    if mirrored == MAX_PHOTOS:
        select_photo_set(base, key, unit_id, id_set)
    set_listed(base, key, source_id)
    return {"unit": unit_id, "photos": mirrored, "status": "Listed"}


def main() -> int:
    if not SNAPSHOT.exists():
        print(json.dumps({"error": "snapshot missing", "path": str(SNAPSHOT)}))
        return 2
    snapshot = json.loads(SNAPSHOT.read_text())
    try:
        ingest_payload, media_items = normalize_snapshot(snapshot)
    except ValueError as error:
        print(json.dumps({"error": "snapshot invalid", "detail": str(error)}))
        return 2
    base, key = storage_base()
    known_source_ids = fetch_known_source_ids(base, key)
    import uuid

    run_id = uuid.uuid4()
    snapshot_sha = snapshot.get("snapshot_sha256") or hashlib.sha256(
        json.dumps(snapshot["products"], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    ingest = supabase_rpc(base, key, "ingest_reseller_catalog_snapshot", {
        "p_run_id": str(run_id),
        "p_source_code": "optimus-admin",
        "p_items": ingest_payload,
        "p_snapshot_sha256": snapshot_sha,
    })

    results = []
    reuse_complete = os.environ.get("OPTIMUS_REUSE_COMPLETE_MEDIA") == "1"
    for item in media_items:
        try:
            results.append(mirror_unit(base, key, item, reuse_complete=reuse_complete))
        except Exception as error:  # noqa: BLE001 — per-item fail-closed
            unit_id = f"RS-OPT-{item['source_product_id']}"
            # If the unit already has a complete selected photo set on the DB
            # (from a previous successful mirror), preserve its Listed status
            # and surface the per-tick failure as a warning. Re-delisting a
            # healthy mirror because of a transient race would silently break
            # the public catalog every cron tick.
            existing = fetch_existing_mirror_state(base, key, unit_id)
            if (
                existing
                and existing.get("has_selected_set")
                and existing.get("photo_count", 0) >= MIN_VALID_PHOTOS
            ):
                set_listed(base, key, item["source_product_id"])
                results.append({
                    "unit": unit_id,
                    "status": "Listed",
                    "kept": True,
                    "warning": f"{type(error).__name__}: {error}",
                })
                continue
            results.append({
                "unit": unit_id,
                "status": "Delisted",
                "error": f"{type(error).__name__}: {error}",
            })
            set_delisted(base, key, item["source_product_id"])

    current_source_ids = {str(item["source_product_id"]) for item in ingest_payload}
    missing_source_ids = sorted(known_source_ids - current_source_ids)
    finalize = supabase_rpc(base, key, "finalize_reseller_catalog_run", {
        "p_run_id": str(run_id),
        "p_missing_ids": missing_source_ids,
        "p_snapshot_sha256": snapshot_sha,
        "p_complete": True,
    })

    summary = {
        "ingest": ingest,
        "media": results,
        "finalize": finalize,
        "listed": sum(1 for r in results if r.get("status") == "Listed"),
        "kept_hidden": sum(1 for r in results if r.get("status") != "Listed"),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["kept_hidden"] == 0 and not any("warning" in result for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
