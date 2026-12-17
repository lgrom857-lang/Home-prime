#!/usr/bin/env python3
"""Read-only audit of Prom product pricing/discount fields. GET requests only."""
import csv
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import requests

API_BASE = "https://my.prom.ua/api/v1"
PAGE_SIZE = 100
MAX_PAGES = int(os.environ.get("PROM_CATALOG_MAX_PAGES", "200"))
SLEEP_SECONDS = float(os.environ.get("PROM_AUDIT_SLEEP", "0.12"))
OUT_CSV = "prom-discount-audit.csv"
OUT_JSONL = "prom-discount-audit.jsonl"
SUMMARY = "prom-discount-audit-summary.txt"

# Keep useful pricing/discount fields even when absent on a particular product.
KNOWN_KEYS = [
    "price", "price_old", "old_price", "price_new", "price_promo",
    "discount", "discount_percent", "discount_percentage", "discount_value",
    "discount_price", "sale_price", "special_price", "promotional_price",
    "is_discount", "is_promotional", "promo_price", "prosale",
    "prosale", "pro_sale", "date_start", "date_end", "discount_start",
    "discount_end", "promo_start", "promo_end", "start_date", "end_date",
    "price_with_discount", "price_without_discount", "price_old",
]

MATCH_RE = re.compile(r"(price|discount|sale|promo|prosale|акц|зниж|ціна|скид)", re.I)


def compact(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def walk_matching(obj, prefix=""):
    found = {}
    if isinstance(obj, dict):
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if MATCH_RE.search(str(key)):
                found[path] = compact(value)
            if isinstance(value, (dict, list)):
                found.update(walk_matching(value, path))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            path = f"{prefix}[{index}]"
            if isinstance(value, (dict, list)):
                found.update(walk_matching(value, path))
    return found


def product_from(payload):
    if isinstance(payload, dict):
        candidate = payload.get("product", payload)
        return candidate if isinstance(candidate, dict) else {}
    return {}


def main():
    token = os.environ.get("PROM_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing PROM_API_TOKEN GitHub Actions secret.")

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "HOME-PRIME-prom-discount-audit/1.0",
    })

    products_by_id = {}
    last_id = None
    stop_reason = "MAX_PAGES_REACHED"
    pages = 0

    # Full catalog scan. This phase uses GET only.
    for page_no in range(1, MAX_PAGES + 1):
        params = {"limit": PAGE_SIZE}
        if last_id is not None:
            params["last_id"] = last_id
        response = session.get(f"{API_BASE}/products/list", params=params, timeout=90)
        print(f"CATALOG page={page_no} HTTP={response.status_code}")
        response.raise_for_status()
        payload = response.json()
        batch = payload.get("products", []) if isinstance(payload, dict) else []
        if not isinstance(batch, list):
            raise RuntimeError("Unexpected products/list response: products is not a list.")
        pages += 1
        if not batch:
            stop_reason = "EMPTY_PAGE"
            break

        ids = []
        for item in batch:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id", "")).strip()
            if pid.isdigit():
                ids.append(int(pid))
                products_by_id.setdefault(pid, item)

        print(f"CATALOG page={page_no} received={len(batch)} unique={len(products_by_id)}")
        if len(batch) < PAGE_SIZE:
            stop_reason = "LAST_PAGE"
            break
        if not ids:
            stop_reason = "NO_NUMERIC_IDS"
            break
        next_cursor = str(min(ids))
        if next_cursor == last_id:
            stop_reason = "CURSOR_STALLED"
            break
        last_id = next_cursor

    if stop_reason not in ("LAST_PAGE", "EMPTY_PAGE"):
        raise RuntimeError(
            f"Catalog scan incomplete ({stop_reason}); refusing to label audit complete. "
            f"Unique products scanned={len(products_by_id)}"
        )
    if not products_by_id:
        raise RuntimeError("Prom returned zero products; refusing to publish an empty audit.")

    print(f"CATALOG COMPLETE pages={pages} unique_products={len(products_by_id)}")

    rows = []
    errors = []
    field_presence = Counter()
    with open(OUT_JSONL, "w", encoding="utf-8") as raw_file:
        total = len(products_by_id)
        for index, (pid, list_product) in enumerate(products_by_id.items(), 1):
            detail_status = "OK"
            detail_payload = {}
            try:
                detail_response = session.get(f"{API_BASE}/products/{pid}", timeout=60)
                detail_response.raise_for_status()
                detail_payload = detail_response.json()
            except (requests.RequestException, ValueError) as exc:
                detail_status = f"ERROR: {type(exc).__name__}: {exc}"
                errors.append((pid, detail_status))
                detail_payload = {}

            detail_product = product_from(detail_payload)
            combined = {"list": list_product, "detail": detail_product}
            matches = walk_matching(combined)
            for key in matches:
                field_presence[key] += 1

            row = {
                "prom_id": pid,
                "sku": compact(detail_product.get("sku", list_product.get("sku", ""))),
                "external_id": compact(detail_product.get("external_id", list_product.get("external_id", ""))),
                "name": compact(detail_product.get("name", list_product.get("name", ""))),
                "detail_status": detail_status,
                "list_price": compact(list_product.get("price")),
                "detail_price": compact(detail_product.get("price")),
                "matched_pricing_fields": matches,
                "list_product_all_fields": list_product,
                "detail_response_full": detail_payload,
            }
            rows.append(row)
            raw_file.write(json.dumps(row, ensure_ascii=False) + "\n")

            if index % 25 == 0 or index == total:
                print(f"DETAIL progress={index}/{total} errors={len(errors)}")
            if SLEEP_SECONDS:
                time.sleep(SLEEP_SECONDS)

    dynamic_keys = sorted({key for row in rows for key in row["matched_pricing_fields"]})
    fixed_columns = [
        "prom_id", "sku", "external_id", "name", "detail_status",
        "list_price", "detail_price",
    ]
    with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fixed_columns + dynamic_keys, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            flat = {key: row.get(key, "") for key in fixed_columns}
            flat.update(row["matched_pricing_fields"])
            writer.writerow(flat)

    with open(SUMMARY, "w", encoding="utf-8") as summary:
        summary.write("HOME PRIME — Prom pricing/discount audit (READ ONLY)\n")
        summary.write(f"Generated UTC: {datetime.now(timezone.utc).isoformat()}\n")
        summary.write(f"Catalog pages: {pages}\n")
        summary.write(f"Unique Prom products: {len(products_by_id)}\n")
        summary.write(f"Product detail GET errors: {len(errors)}\n")
        summary.write(f"Pagination stop reason: {stop_reason}\n")
        summary.write(f"Pricing-like fields discovered: {len(dynamic_keys)}\n")
        summary.write("All API calls in this audit are GET requests; no product edits or imports are performed.\n")
        if errors:
            summary.write("\nDETAIL ERRORS:\n")
            for pid, error in errors:
                summary.write(f"{pid}\t{error}\n")
        summary.write("\nFIELD COVERAGE (number of products containing each matching field):\n")
        for key, count in sorted(field_presence.items()):
            summary.write(f"{key}\t{count}\n")

    print(
        f"AUDIT COMPLETE products={len(products_by_id)} detail_errors={len(errors)} "
        f"pricing_fields={len(dynamic_keys)} mode=GET_ONLY"
    )
    if errors:
        print("WARNING: Some individual product details could not be retrieved; see summary.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"AUDIT FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
