#!/usr/bin/env python3
"""Fetch the live Optimus catalog via the paired WA Web bridge and mirror it to BJ-Stock.

Fail-closed pipeline:
  1. Read the catalog snapshot from the authenticated WhatsApp Web session
     (isolated Chromium CDP; catalog bridge only — never chats/messages/contacts).
  2. Ingest normalized items into Reseller units (service-role RPC).
  3. Mirror photos into Supabase Storage, attach 4-photo set, then set Listed.
  4. Finalize the run (delist only from a complete snapshot).

Healthy unchanged output is a short JSON line on stdout. Failures print a JSON
error object and exit nonzero. Never logs signed URLs, cookies, or auth material.
"""
from __future__ import annotations

import hashlib
import fcntl
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parent
ENSURE_SESSION = Path("/home/bjserver/.hermes/scripts/wa_session_keepalive.sh")
FETCHER = Path("/home/bjserver/.hermes/vnc-sessions/wa-catalog-6289618165758-20260831/fetch_optimus_catalog.py")
MEDIA = BASE / "optimus_media_sync.py"
STATE = BASE / "optimus_sync_state.json"
LOCK = BASE / "optimus_sync.lock"
# Shared operation lock: held by optimus across ensure/fetch/mirror to prevent
# WA Chromium recycler from killing the browser mid-operation.  Separate from
# optimus_sync.lock (sync dedup) and wa_session.lock (session readiness).
OPERATION_LOCK = Path(os.environ.get(
    "WA_OPERATION_LOCK", str(BASE / "wa-browser-operation.lock")
))
SNAPSHOT = Path("/home/bjserver/.hermes/vnc-sessions/wa-catalog-6289618165758-20260831/optimus-catalog-live.json")

# Per-run append-only history: one JSON object per line.  state.json only ever
# holds the LAST sha, so "what changed in the last 24h" has no evidence trail
# without this file.
HISTORY = BASE / "optimus_history.jsonl"
HISTORY_RETENTION_RUNS = 2880  # 30 days at 15m
# Rewrite the history file at most once per PRUNE_BATCH runs: the file
# sits at the retention cap, so an exact-cap prune rewrote the whole
# ~19MB file on EVERY 15-min run (~1.8GB/day of writes for one pruned
# row). Rows may overshoot the cap by this margin (~1 day past 30).
PRUNE_BATCH = 100


def fail(stage: str, detail: str) -> int:
    print(json.dumps({"error": stage, "detail": detail[:400]}, ensure_ascii=False))
    return 1


def _acquire_operation_lock() -> int | None:
    """Acquire the shared operation lock (non-blocking).

    Returns an open file descriptor on success, or None if already held.
    The caller must keep the fd open for the lock's lifetime.
    """
    OPERATION_LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(OPERATION_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


_PRODUCT_ID_KEYS = ("source_product_id", "id", "product_id")
# Canonical slot -> payload keys that may carry it.  Aliases collapse into one
# slot so `nama` and `name` are the same field; every alias present in the
# payload is kept in the slot (a single one is unwrapped), so a `sale_price_idr`
# change stays visible even while the effective price holds.  Keys the payload
# lacks are skipped, so the same mapping works for the Optimus payload
# (`effective_price_idr`) and for any payload using the API names.
_PRODUCT_FIELD_ALIASES = {
    "price": ("harga_efektif", "price", "effective_price_idr", "list_price_idr", "sale_price_idr"),
    "availability": ("availability", "is_available"),
    "is_hidden": ("is_hidden",),
    "image_hashes": ("image_hashes",),
    "name": ("nama", "name"),
}


def _product_field_digest(products) -> dict:
    """Per-product FIELD VALUES for the slots a 24h change question needs.

    Owner decision (bj-intake, 2026-09-26): values are stored verbatim, not
    hashed.  A digest proves only THAT something changed; this file has to
    answer WHICH field moved and from what value to what value, so a 24h diff
    can report before/after per field per product.

    Cost: a row now carries the whole field mapping for every product, not one
    12-char token, so rows grow to roughly the product block of the snapshot
    per run.  That is the accepted trade for provable before/after.
    """
    digest: dict = {}
    for item in products or []:
        if not isinstance(item, dict):
            continue
        source_id = ""
        for key in _PRODUCT_ID_KEYS:
            value = item.get(key)
            if value is not None and value != "":
                source_id = str(value)
                break
        if not source_id:
            continue
        fields = {}
        for slot, aliases in _PRODUCT_FIELD_ALIASES.items():
            present = {key: item[key] for key in aliases if key in item}
            if present:
                fields[slot] = present if len(present) > 1 else next(iter(present.values()))
        digest[source_id] = fields
    return digest


def _read_last_history_row() -> dict | None:
    """The previous history row (last non-empty line), or None.

    This is the diff base for ``change_class``/``removed_ids``/``added_ids``.
    Never raises: history is observability, so an unreadable or malformed file
    degrades to "no diff base" rather than failing the sync.
    """
    try:
        if not HISTORY.is_file():
            return None
        # Tail-read: the old code scanned the whole ~19MB file on every run
        # just to keep the last line. A 64KB tail always holds several
        # complete rows (rows are ~7KB); only the first line in the chunk
        # may be partial, and the last line is always complete.
        with HISTORY.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 65536))
            chunk = handle.read()
        lines = [ln for ln in chunk.decode("utf-8", errors="replace").splitlines()
                 if ln.strip()]
        if not lines:
            return None
        row = json.loads(lines[-1])
        return row if isinstance(row, dict) else None
    except Exception:
        return None


def _classify_change(prev_digest, digest) -> tuple[str, list, list]:
    """Classify this run's product delta against the previous history row.

    Returns ``(change_class, removed_ids, added_ids)``.  ``change_class`` is the
    union of the dimensions the 24h provenance question needs:

      ``removed``    - source ids in the previous row that are absent now
      ``added``      - source ids absent before that are present now
      ``price``      - a common id's price slot moved (effective/list/sale)
      ``visibility`` - a common id's ``is_hidden`` or ``availability`` moved
      ``media``      - a common id's ``image_hashes`` moved

    One dimension yields its own name, two or more yield ``"mixed"``, and none
    yields ``"none"``.  With no diff base (the first row, or a row written
    without a ``field_digest``) the delta is undefined, so it reads as
    ``"none"`` with empty id lists rather than inventing an all-added delta.
    """
    if not isinstance(prev_digest, dict) or not isinstance(digest, dict):
        return "none", [], []
    prev_ids = set(prev_digest)
    curr_ids = set(digest)
    removed_ids = sorted(prev_ids - curr_ids)
    added_ids = sorted(curr_ids - prev_ids)
    categories = set()
    if removed_ids:
        categories.add("removed")
    if added_ids:
        categories.add("added")
    for product_id in prev_ids & curr_ids:
        before = prev_digest.get(product_id) or {}
        after = digest.get(product_id) or {}
        if before.get("price") != after.get("price"):
            categories.add("price")
        if (before.get("is_hidden") != after.get("is_hidden")
                or before.get("availability") != after.get("availability")):
            categories.add("visibility")
        if before.get("image_hashes") != after.get("image_hashes"):
            categories.add("media")
    if not categories:
        change_class = "none"
    elif len(categories) == 1:
        change_class = next(iter(categories))
    else:
        change_class = "mixed"
    return change_class, removed_ids, added_ids


def _prune_history() -> None:
    """Keep the newest HISTORY_RETENTION_RUNS rows plus the row just recorded.

    The line count is a cheap binary scan; the full text rewrite only
    happens past the cap + PRUNE_BATCH margin, so the steady-state run
    (one row appended at the cap) no longer rewrites the whole file.
    """
    try:
        with HISTORY.open("rb") as handle:
            count = 0
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                count += chunk.count(b"\n")
    except OSError:
        return
    if count <= HISTORY_RETENTION_RUNS + PRUNE_BATCH:
        return
    lines = HISTORY.read_text(encoding="utf-8").splitlines()
    kept = lines[-(HISTORY_RETENTION_RUNS + 1):]
    tmp = HISTORY.with_name(f".{HISTORY.name}.{os.getpid()}.tmp")
    tmp.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
    os.replace(tmp, HISTORY)


def record_history(record: dict) -> None:
    """Append one compact JSON line to the run history; never raises.

    History is observability, not a gate: a failed append or prune must not
    fail (or delay) the sync itself.
    """
    try:
        HISTORY.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        return
    try:
        _prune_history()
    except Exception:
        return


def main() -> int:
    # --- Shared operation lock: held across ensure/fetch/mirror so the WA
    #     Chromium recycler cannot kill the browser mid-operation. ---
    op_fd = _acquire_operation_lock()
    if op_fd is None:
        print(json.dumps({"status": "skipped", "reason": "operation_lock_busy"}))
        return 0

    lock_handle = LOCK.open("a+")
    os.chmod(LOCK, 0o600)
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fcntl.flock(op_fd, fcntl.LOCK_UN)
        os.close(op_fd)
        print(json.dumps({"status": "skipped", "reason": "sync_already_running"}))
        return 0
    try:
        if not ENSURE_SESSION.exists() or not FETCHER.exists() or not MEDIA.exists():
            return fail(
                "missing_scripts",
                f"{ENSURE_SESSION}, {FETCHER}, or {MEDIA} not found",
            )

        try:
            ready = subprocess.run(
                [str(ENSURE_SESSION)],
                capture_output=True, text=True, timeout=60,
            )
        except subprocess.TimeoutExpired:
            return fail("session_unavailable", "WA session readiness timed out after 60s")
        if ready.returncode != 0:
            return fail(
                "session_unavailable",
                ready.stderr or ready.stdout or f"exit {ready.returncode}",
            )

        fetch = subprocess.run(
            [sys.executable, str(FETCHER)],
            capture_output=True, text=True, timeout=300,
        )
        if fetch.returncode != 0:
            return fail("fetch_failed", fetch.stderr or fetch.stdout or "exit %d" % fetch.returncode)
        if not SNAPSHOT.exists():
            return fail("snapshot_missing", str(SNAPSHOT))

        snapshot = json.loads(SNAPSHOT.read_text())
        sha = snapshot.get("snapshot_sha256") or ""
        if not sha:
            return fail("snapshot_invalid", "missing snapshot_sha256")
        media_identity = sorted(
            (
                {
                    "source_product_id": str(item.get("source_product_id") or ""),
                    "image_hashes": item.get("image_hashes") or [],
                }
                for item in snapshot.get("products") or []
            ),
            key=lambda item: item["source_product_id"],
        )
        media_sha = hashlib.sha256(
            json.dumps(media_identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

        prev = {}
        if STATE.exists():
            try:
                prev = json.loads(STATE.read_text())
            except ValueError:
                prev = {}
        changed = prev.get("snapshot_sha256") != sha
        media_changed = prev.get("media_sha256") != media_sha
        mirror_env = os.environ.copy()
        if not media_changed:
            mirror_env["OPTIMUS_REUSE_COMPLETE_MEDIA"] = "1"
        mirror = subprocess.run(
            [sys.executable, str(MEDIA)],
            capture_output=True, text=True, timeout=1800, env=mirror_env,
        )
        if mirror.returncode != 0:
            return fail("mirror_failed", mirror.stderr or mirror.stdout or "exit %d" % mirror.returncode)

        try:
            summary = json.loads(mirror.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return fail("mirror_output_invalid", mirror.stdout[:200])

        summary["snapshot_sha256"] = sha
        summary["changed_vs_previous"] = changed
        summary["media_changed_vs_previous"] = media_changed
        state = {
            "snapshot_sha256": sha,
            "media_sha256": media_sha,
            "generated_at": snapshot.get("generated_at"),
            "changed": changed,
            "media_changed": media_changed,
        }
        STATE.write_text(json.dumps(state, indent=2) + "\n")
        # History row moves with the state file, so a 24h question is
        # answerable from evidence.  product_count/pagination_complete come from
        # THIS run's payload; a run that never established them writes no row
        # rather than a row full of nulls.
        product_count = snapshot.get("product_count")
        pagination_complete = snapshot.get("pagination_complete")
        if product_count is not None and pagination_complete is not None:
            # Diff base: the row this run supersedes.  Read BEFORE appending so
            # the delta is against the true predecessor, not this row itself.
            prev_row = _read_last_history_row()
            history_record = {
                "generated_at": state["generated_at"],
                "snapshot_sha256": sha,
                "media_sha256": media_sha,
                "product_count": product_count,
                "pagination_complete": pagination_complete,
                "changed": changed,
                "media_changed": media_changed,
            }
            products = snapshot.get("products")
            digest = None
            if isinstance(products, list):
                digest = _product_field_digest(products)
                history_record["field_digest"] = digest
            # First-class provenance: the artifact-vs-real-delist distinction
            # gets a stored home instead of being re-derived every sweep.
            prev_digest = prev_row.get("field_digest") if prev_row else None
            change_class, removed_ids, added_ids = _classify_change(prev_digest, digest)
            history_record["change_class"] = change_class
            history_record["removed_ids"] = removed_ids
            history_record["added_ids"] = added_ids
            history_record["prev_generated_at"] = (
                prev_row.get("generated_at") if prev_row else None
            )
            # Reserved for a resolver (canonical RS-OPT status decides
            # delist vs artifact); the feed writer stays honest and writes null.
            history_record["removed_reason"] = None
            record_history(history_record)
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    finally:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            fcntl.flock(op_fd, fcntl.LOCK_UN)
            os.close(op_fd)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
