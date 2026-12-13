import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
import requests

from config import DEFAULT_DISCLOSURE
from database import get_db, log_activity, now_iso, transaction
from services.compliance import is_amazon_affiliate_url, validate_product_compliance


def _generate_short_code() -> str:
    return secrets.token_urlsafe(5).replace("-", "").replace("_", "")[:7].lower()


def list_products_enriched() -> list[dict]:
    with get_db() as con:
        rows = con.execute(
            """
            SELECT p.*,
                   al.id AS affiliate_link_id,
                   al.marketplace,
                   al.tracking_tag,
                   al.affiliate_url AS linked_affiliate_url,
                   al.short_code,
                   al.disclosure_text,
                   al.disclosure_verified,
                   al.is_approved AS link_approved,
                   COALESCE(al.click_count, 0) AS click_count
            FROM products p
            LEFT JOIN affiliate_links al ON al.id = (
                SELECT id FROM affiliate_links
                WHERE product_id = p.id
                ORDER BY is_approved DESC, id DESC
                LIMIT 1
            )
            ORDER BY p.id DESC
            """
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["affiliate_url"] = item.get("linked_affiliate_url") or item.get("affiliate_url") or ""
        try:
            item["validation_errors_list"] = json.loads(item.get("validation_errors") or "[]")
        except Exception:
            item["validation_errors_list"] = []
        result.append(item)
    return result


def get_product_by_id(product_id: int) -> dict | None:
    with get_db() as con:
        row = con.execute(
            """
            SELECT p.*,
                   al.id AS affiliate_link_id,
                   al.marketplace,
                   al.tracking_tag,
                   al.affiliate_url AS linked_affiliate_url,
                   al.short_code,
                   al.disclosure_text,
                   al.disclosure_verified,
                   al.is_approved AS link_approved,
                   COALESCE(al.click_count, 0) AS click_count
            FROM products p
            LEFT JOIN affiliate_links al ON al.id = (
                SELECT id FROM affiliate_links
                WHERE product_id = p.id
                ORDER BY is_approved DESC, id DESC
                LIMIT 1
            )
            WHERE p.id = ?
            """,
            (product_id,),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["affiliate_url"] = item.get("linked_affiliate_url") or item.get("affiliate_url") or ""
    try:
        item["validation_errors_list"] = json.loads(item.get("validation_errors") or "[]")
    except Exception:
        item["validation_errors_list"] = []
    return item


def upsert_product(data: dict, user_id: int | None = None, product_id: int | None = None) -> tuple[dict, bool, list[str]]:
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError("Product name is required.")

    category = (data.get("category") or "General").strip() or "General"
    source_url = (data.get("source_url") or "").strip()
    notes = (data.get("notes") or "").strip()
    description = (data.get("description") or notes or "").strip()
    raw_price = data.get("price")
    price = None
    if raw_price is not None and str(raw_price).strip() != "":
        try:
            price = float(raw_price)
        except (TypeError, ValueError) as exc:
            raise ValueError("Price must be numeric.") from exc

    currency = (data.get("currency") or "INR").strip() or "INR"
    image_url = (data.get("image_url") or "").strip()
    image_permission_status = (data.get("image_permission_status") or "unverified").strip()
    if image_permission_status not in ("unverified", "approved", "restricted"):
        image_permission_status = "unverified"
    availability_status = (data.get("availability_status") or "unknown").strip()
    if availability_status not in ("unknown", "available", "unavailable"):
        availability_status = "unknown"

    affiliate_url = (data.get("affiliate_url") or "").strip()
    marketplace = (data.get("marketplace") or os.environ.get("AMAZON_MARKETPLACE", "www.amazon.in")).strip()
    tracking_tag = (data.get("tracking_tag") or os.environ.get("AMAZON_PARTNER_TAG", "")).strip()
    external_asin = (data.get("external_asin") or "").strip().upper()
    source_type = (data.get("source_type") or "manual").strip()
    disclosure_text = (data.get("disclosure_text") or DEFAULT_DISCLOSURE).strip()

    candidate = {
        "name": name,
        "description": description,
        "notes": notes,
        "price": price,
        "image_url": image_url,
        "image_permission_status": image_permission_status,
        "availability_status": availability_status,
        "affiliate_url": affiliate_url,
    }
    valid, errors = validate_product_compliance(candidate)
    verification_status = "verified" if valid else "needs_review"
    requested_approval = (data.get("approval_status") or "").strip()
    if requested_approval in ("approved", "pending", "paused", "rejected"):
        approval_status = requested_approval if (requested_approval != "approved" or valid) else "pending"
    else:
        approval_status = "pending"

    ts = now_iso()
    with transaction() as con:
        if product_id is None and external_asin:
            existing = con.execute(
                "SELECT id FROM products WHERE external_asin = ? AND external_asin != ''",
                (external_asin,),
            ).fetchone()
            if existing:
                product_id = existing["id"]

        if product_id is not None:
            exists = con.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone()
            if not exists:
                raise ValueError("Product not found.")
            con.execute(
                """
                UPDATE products
                SET name=?, category=?, source_url=?, notes=?, verification_status=?,
                    description=?, price=?, currency=?, image_url=?, image_permission_status=?,
                    availability_status=?, approval_status=?, source_type=?, external_asin=?,
                    affiliate_url=?, validation_errors=?, updated_at=?
                WHERE id=?
                """,
                (
                    name,
                    category,
                    source_url,
                    notes,
                    verification_status,
                    description,
                    price,
                    currency,
                    image_url,
                    image_permission_status,
                    availability_status,
                    approval_status,
                    source_type,
                    external_asin,
                    affiliate_url,
                    json.dumps(errors),
                    ts,
                    product_id,
                ),
            )
            pid = product_id
        else:
            cur = con.execute(
                """
                INSERT INTO products (
                    name, category, source_url, notes, verification_status, created_at,
                    description, price, currency, image_url, image_permission_status,
                    availability_status, approval_status, source_type, external_asin,
                    affiliate_url, validation_errors, created_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    category,
                    source_url,
                    notes,
                    verification_status,
                    ts,
                    description,
                    price,
                    currency,
                    image_url,
                    image_permission_status,
                    availability_status,
                    approval_status,
                    source_type,
                    external_asin,
                    affiliate_url,
                    json.dumps(errors),
                    user_id,
                    ts,
                ),
            )
            pid = cur.lastrowid

        if affiliate_url:
            ok_aff, _ = is_amazon_affiliate_url(affiliate_url)
            existing_link = con.execute(
                "SELECT id, short_code FROM affiliate_links WHERE product_id=? ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            if existing_link:
                con.execute(
                    """
                    UPDATE affiliate_links
                    SET marketplace=?, tracking_tag=?, affiliate_url=?, disclosure_text=?,
                        disclosure_verified=?, is_approved=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        marketplace,
                        tracking_tag,
                        affiliate_url,
                        disclosure_text,
                        1 if disclosure_text else 0,
                        1 if (ok_aff and approval_status == "approved") else 0,
                        ts,
                        existing_link["id"],
                    ),
                )
            else:
                short_code = _generate_short_code()
                while con.execute("SELECT id FROM affiliate_links WHERE short_code=?", (short_code,)).fetchone():
                    short_code = _generate_short_code()
                con.execute(
                    """
                    INSERT INTO affiliate_links (
                        product_id, marketplace, tracking_tag, affiliate_url, short_code,
                        disclosure_text, disclosure_verified, is_approved, click_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        pid,
                        marketplace,
                        tracking_tag,
                        affiliate_url,
                        short_code,
                        disclosure_text,
                        1 if disclosure_text else 0,
                        1 if (ok_aff and approval_status == "approved") else 0,
                        ts,
                        ts,
                    ),
                )

    log_activity("product_saved", f"{name} ({approval_status})")
    product = get_product_by_id(pid)
    return product, valid, errors


def set_product_approval(product_id: int, approval_status: str) -> tuple[dict, bool, list[str]]:
    if approval_status not in ("approved", "pending", "paused", "rejected"):
        raise ValueError("Invalid approval status.")
    product = get_product_by_id(product_id)
    if not product:
        raise ValueError("Product not found.")
    valid, errors = validate_product_compliance(product)
    if approval_status == "approved" and not valid:
        raise ValueError("Product failed compliance checks: " + "; ".join(errors))

    ts = now_iso()
    with transaction() as con:
        con.execute(
            """
            UPDATE products
            SET approval_status=?, verification_status=?, validation_errors=?, updated_at=?
            WHERE id=?
            """,
            (
                approval_status,
                "verified" if valid else "needs_review",
                json.dumps(errors),
                ts,
                product_id,
            ),
        )
        con.execute(
            "UPDATE affiliate_links SET is_approved=?, updated_at=? WHERE product_id=?",
            (1 if (approval_status == "approved" and valid) else 0, ts, product_id),
        )
    log_activity("product_approval_changed", f"Product #{product_id} -> {approval_status}")
    return get_product_by_id(product_id), valid, errors


def import_authorized_products(items: list[dict], user_id: int | None = None, source_type: str = "authorized_feed") -> dict:
    if not isinstance(items, list) or not items:
        raise ValueError("Provide a non-empty list of product objects.")
    imported = 0
    invalid = 0
    errors: list[str] = []
    saved_ids: list[int] = []
    for idx, raw in enumerate(items, start=1):
        if not isinstance(raw, dict):
            invalid += 1
            errors.append(f"Item #{idx}: invalid format.")
            continue
        payload = dict(raw)
        payload.setdefault("source_type", source_type)
        try:
            product, valid, item_errors = upsert_product(payload, user_id=user_id)
            imported += 1
            saved_ids.append(product["id"])
            if not valid:
                errors.append(f"Item #{idx} ({product['name']}): " + "; ".join(item_errors))
        except ValueError as exc:
            invalid += 1
            errors.append(f"Item #{idx}: {exc}")
    log_activity("products_imported", f"imported={imported}, failed={invalid}")
    return {
        "imported": imported,
        "failed": invalid,
        "product_ids": saved_ids,
        "warnings": errors,
    }


def _sign_paapi_request(
    access_key: str,
    secret_key: str,
    host: str,
    region: str,
    target: str,
    payload_json: str,
) -> tuple[str, dict]:
    service = "ProductAdvertisingAPI"
    amz_date = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    canonical_uri = "/paapi5/searchitems"
    canonical_headers = (
        f"content-encoding:amz-1.0\n"
        f"content-type:application/json; charset=utf-8\n"
        f"host:{host}\n"
        f"x-amz-date:{amz_date}\n"
        f"x-amz-target:{target}\n"
    )
    signed_headers = "content-encoding;content-type;host;x-amz-date;x-amz-target"
    payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    canonical_request = (
        f"POST\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n"
        + hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    )

    def sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = sign(k_date, region)
    k_service = sign(k_region, service)
    k_signing = sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = {
        "Content-Encoding": "amz-1.0",
        "Content-Type": "application/json; charset=utf-8",
        "Host": host,
        "X-Amz-Date": amz_date,
        "X-Amz-Target": target,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    return f"https://{host}{canonical_uri}", headers


def search_amazon_authorized_api(keywords: str, item_count: int = 5) -> dict:
    """Query official Amazon Creators / PA-API 5.0 when configured. Never scrapes HTML."""
    access_key = os.environ.get("AMAZON_ACCESS_KEY", "").strip()
    secret_key = os.environ.get("AMAZON_SECRET_KEY", "").strip()
    partner_tag = os.environ.get("AMAZON_PARTNER_TAG", "").strip()
    host = os.environ.get("AMAZON_HOST", "webservices.amazon.in").strip()
    region = os.environ.get("AMAZON_REGION", "eu-west-1").strip()
    marketplace = os.environ.get("AMAZON_MARKETPLACE", "www.amazon.in").strip()

    if not (access_key and secret_key and partner_tag):
        return {
            "configured": False,
            "items": [],
            "message": (
                "Amazon PA-API credentials are not configured in .env "
                "(AMAZON_ACCESS_KEY, AMAZON_SECRET_KEY, AMAZON_PARTNER_TAG). "
                "Use Authorized Feed Import (JSON/CSV) or manual entry instead — scraping is disabled."
            ),
        }

    payload = {
        "Keywords": keywords.strip(),
        "ItemCount": min(max(int(item_count), 1), 10),
        "PartnerTag": partner_tag,
        "PartnerType": "Associates",
        "Marketplace": marketplace,
        "Resources": [
            "Images.Primary.Large",
            "ItemInfo.Title",
            "ItemInfo.Features",
            "Offers.Listings.Price",
            "Offers.Listings.Availability.Type",
        ],
    }
    payload_json = json.dumps(payload)
    target = "com.amazon.paapi5.v1.ProductAdvertisingAPIv1.SearchItems"
    url, headers = _sign_paapi_request(access_key, secret_key, host, region, target, payload_json)
    try:
        resp = requests.post(url, data=payload_json, headers=headers, timeout=15)
        data = resp.json()
        if resp.status_code != 200:
            return {
                "configured": True,
                "items": [],
                "error": data.get("Errors", [{}])[0].get("Message", resp.text[:300]),
            }
        parsed = []
        for item in data.get("SearchResult", {}).get("Items", []):
            title = item.get("ItemInfo", {}).get("Title", {}).get("DisplayValue", "")
            features = item.get("ItemInfo", {}).get("Features", {}).get("DisplayValues", [])
            listing = (item.get("Offers", {}).get("Listings") or [{}])[0]
            price_info = listing.get("Price", {})
            avail = listing.get("Availability", {}).get("Type", "unknown")
            parsed.append(
                {
                    "external_asin": item.get("ASIN", ""),
                    "name": title,
                    "description": " ".join(features[:3]),
                    "price": price_info.get("Amount"),
                    "currency": price_info.get("Currency", "INR"),
                    "image_url": item.get("Images", {}).get("Primary", {}).get("Large", {}).get("URL", ""),
                    "image_permission_status": "approved",
                    "availability_status": "available" if avail == "Now" else "unknown",
                    "source_url": item.get("DetailPageURL", ""),
                    "affiliate_url": item.get("DetailPageURL", ""),
                    "source_type": "amazon_paapi",
                }
            )
        return {"configured": True, "items": parsed}
    except Exception as exc:
        return {"configured": True, "items": [], "error": str(exc)}
