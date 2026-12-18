#!/usr/bin/env python3
"""Renew existing HOME PRIME Prom discounts without changing product prices or stock.

Reads every product and its detail from Prom, then sends ONLY {id, discount}
to POST /products/edit. Discount type/value are copied unchanged.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

API = "https://my.prom.ua/api/v1"
PAGE_SIZE = 100
MAX_PAGES = 200
BATCH_SIZE = 20
SLEEP = 0.15
TZ = ZoneInfo("Europe/Kyiv")


def request(session, method, url, **kwargs):
    for attempt in range(4):
        response = session.request(method, url, timeout=90, **kwargs)
        if response.status_code in (429, 500, 502, 503, 504) and attempt < 3:
            time.sleep(2 ** attempt)
            continue
        response.raise_for_status()
        return response
    raise RuntimeError("Prom API retry limit exceeded")


def get_all_product_ids(session):
    ids = []
    last_id = None
    for page in range(1, MAX_PAGES + 1):
        params = {"limit": PAGE_SIZE}
        if last_id is not None:
            params["last_id"] = last_id
        payload = request(session, "GET", f"{API}/products/list", params=params).json()
        batch = payload.get("products", []) if isinstance(payload, dict) else []
        if not isinstance(batch, list):
            raise RuntimeError("Unexpected /products/list response.")
        if not batch:
            return ids
        page_ids = []
        for product in batch:
            pid = product.get("id") if isinstance(product, dict) else None
            if pid is not None and str(pid).isdigit():
                page_ids.append(int(pid))
        ids.extend(page_ids)
        print(f"CATALOG page={page} products={len(batch)} total_ids={len(ids)}")
        if len(batch) < PAGE_SIZE:
            return ids
        if not page_ids:
            raise RuntimeError("Pagination returned a full page without numeric IDs.")
        next_cursor = min(page_ids)
        if next_cursor == last_id:
            raise RuntimeError("Prom pagination cursor stalled.")
        last_id = next_cursor
    raise RuntimeError("Catalog scan exceeded MAX_PAGES; refusing to edit.")


def get_product(session, pid):
    payload = request(session, "GET", f"{API}/products/{pid}").json()
    product = payload.get("product", payload) if isinstance(payload, dict) else {}
    if not isinstance(product, dict):
        raise RuntimeError(f"Unexpected detail response for product {pid}.")
    return product


def main():
    token = os.environ.get("PROM_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing PROM_API_TOKEN secret.")

    today = datetime.now(TZ).date()
    end_date = today + timedelta(days=44)  # 45 calendar days inclusive
    date_start = today.strftime("%d.%m.%Y")
    date_end = end_date.strftime("%d.%m.%Y")

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "HOME-PRIME-discount-renewal/1.0",
    })

    ids = get_all_product_ids(session)
    if not ids:
        raise RuntimeError("Prom returned no products; refusing to edit.")

    updates = []
    errors = []
    for index, pid in enumerate(dict.fromkeys(ids), 1):
        try:
            product = get_product(session, pid)
            discount = product.get("discount")
            if not isinstance(discount, dict) or not discount:
                continue
            dtype = discount.get("type")
            value = discount.get("value")
            if dtype not in ("amount", "percent") or value is None:
                errors.append(f"{pid}: unsupported discount object {discount!r}")
                continue
            # Deliberately send no price, oldprice, stock, status, title or SKU fields.
            updates.append({
                "id": int(product.get("id", pid)),
                "discount": {
                    "type": dtype,
                    "value": value,
                    "date_start": date_start,
                    "date_end": date_end,
                },
            })
        except Exception as exc:
            errors.append(f"{pid}: {type(exc).__name__}: {exc}")
        if index % 50 == 0 or index == len(ids):
            print(f"DETAIL progress={index}/{len(ids)} discounts={len(updates)} errors={len(errors)}")
        time.sleep(SLEEP)

    if errors:
        raise RuntimeError(
            "Preflight failed; NO discount writes were sent.\n" + "\n".join(errors[:30])
        )
    if not updates:
        raise RuntimeError("No existing discounts found; refusing to send an empty update.")
    if len(updates) > 200:
        raise RuntimeError(f"Unexpectedly large discount set ({len(updates)}); refusing to edit.")

    print(f"PRECHECK OK: {len(updates)} discounts; dates {date_start}–{date_end}.")
    print("Fields sent: id + discount.type/value/date_start/date_end ONLY.")

    written = []
    for offset in range(0, len(updates), BATCH_SIZE):
        chunk = updates[offset:offset + BATCH_SIZE]
        response = request(session, "POST", f"{API}/products/edit", json=chunk)
        print(f"WRITE batch={offset // BATCH_SIZE + 1} count={len(chunk)} HTTP={response.status_code}")
        try:
            body = response.json()
        except ValueError:
            body = {"raw": response.text[:1000]}
        print("WRITE_RESPONSE " + json.dumps(body, ensure_ascii=False)[:3000])
        written.extend(item["id"] for item in chunk)
        time.sleep(0.3)

    # Read-after-write verification for every edited product.
    verified = 0
    verification_errors = []
    for pid in written:
        try:
            product = get_product(session, pid)
            actual = product.get("discount") or {}
            if (actual.get("date_start") == date_start and
                    actual.get("date_end") == date_end):
                verified += 1
            else:
                verification_errors.append(
                    f"{pid}: expected {date_start}–{date_end}, got "
                    f"{actual.get('date_start')}–{actual.get('date_end')}"
                )
        except Exception as exc:
            verification_errors.append(f"{pid}: verification {type(exc).__name__}: {exc}")
        time.sleep(SLEEP)

    with open("prom-discount-renewal-report.json", "w", encoding="utf-8") as f:
        json.dump({
            "generated_at": datetime.now(TZ).isoformat(),
            "date_start": date_start,
            "date_end": date_end,
            "found_discounts": len(updates),
            "write_requests_sent": len(written),
            "verified": verified,
            "verification_errors": verification_errors,
            "updated_product_ids": written,
            "changes": "Only discount type/value preserved and discount dates renewed; prices, stock, SKU and IDs untouched.",
        }, f, ensure_ascii=False, indent=2)

    print(f"VERIFY result={verified}/{len(written)} errors={len(verification_errors)}")
    if verification_errors:
        print("\n".join(verification_errors[:30]))
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"DISCOUNT RENEWAL FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
