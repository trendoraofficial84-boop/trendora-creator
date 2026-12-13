import re
from urllib.parse import urlparse

from config import DEFAULT_DISCLOSURE

ALLOWED_AMAZON_DOMAINS = (
    "amazon.in",
    "www.amazon.in",
    "amazon.com",
    "www.amazon.com",
    "amazon.co.uk",
    "www.amazon.co.uk",
    "amazon.de",
    "www.amazon.de",
    "amazon.ca",
    "www.amazon.ca",
    "amzn.to",
    "amzn.eu",
)

DISALLOWED_CLAIMS = (
    "100% guaranteed",
    "lowest price ever",
    "limited stock hurry",
    "only 1 left",
    "miracle cure",
    "clinically proven",
)


def is_valid_http_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def is_amazon_affiliate_url(url: str) -> tuple[bool, str]:
    if not is_valid_http_url(url):
        return False, "Affiliate URL must be a valid http/https link."
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    if not any(host == d or host.endswith("." + d) for d in ALLOWED_AMAZON_DOMAINS):
        return False, "Affiliate URL domain must be an official Amazon marketplace or amzn shortlink."
    if host.startswith("amazon.") or host.startswith("www.amazon."):
        if "tag=" not in parsed.query:
            return False, "Full Amazon affiliate URL must include an Associates tracking tag (?tag=...)."
    return True, ""


def validate_product_compliance(product: dict, affiliate_link: dict | None = None) -> tuple[bool, list[str]]:
    errors: list[str] = []
    name = (product.get("name") or "").strip()
    if len(name) < 3:
        errors.append("Product name is required (min 3 chars).")
    desc = (product.get("description") or product.get("notes") or "").strip()
    if len(desc) < 10:
        errors.append("Product description/notes must explain the product clearly (min 10 chars).")
    price = product.get("price")
    if price is not None and str(price).strip() != "":
        try:
            if float(price) <= 0:
                errors.append("Product price must be greater than 0 when provided.")
        except (TypeError, ValueError):
            errors.append("Product price must be a valid number.")
    image_url = (product.get("image_url") or "").strip()
    if not is_valid_http_url(image_url):
        errors.append("Authorized product image URL (https://...) is required.")
    if (product.get("image_permission_status") or "unverified") != "approved":
        errors.append("Product image permission must be verified/approved before automation.")
    aff_url = (
        (affiliate_link.get("affiliate_url") if affiliate_link else None)
        or product.get("affiliate_url")
        or ""
    ).strip()
    ok_aff, aff_err = is_amazon_affiliate_url(aff_url)
    if not ok_aff:
        errors.append(aff_err)
    if (product.get("availability_status") or "unknown") == "unavailable":
        errors.append("Product is marked unavailable; automation will not promote unavailable items.")
    return len(errors) == 0, errors


def ensure_disclosure(text: str, required_disclosure: str | None = None) -> str:
    disclosure = (required_disclosure or DEFAULT_DISCLOSURE).strip()
    body = (text or "").strip()
    if disclosure.lower() in body.lower():
        return body
    if "amazon associate" in body.lower():
        return body
    return f"{body}\n\n{disclosure}" if body else disclosure


def validate_content_compliance(content: dict, product: dict | None = None, required_disclosure: str | None = None) -> tuple[bool, list[str]]:
    errors: list[str] = []
    caption = (content.get("caption") or "").strip()
    disclosure = (required_disclosure or content.get("disclosure_text") or DEFAULT_DISCLOSURE).strip()
    if len(caption) < 20:
        errors.append("Caption is too short (minimum 20 characters).")
    if len(caption) > 2200:
        errors.append("Caption exceeds Instagram's 2,200 character limit.")
    if disclosure.lower() not in caption.lower() and "amazon associate" not in caption.lower():
        errors.append("Required Amazon Associate disclosure is missing from caption.")
    cta = (content.get("cta") or "").strip()
    if not cta:
        errors.append("Call to action (CTA) is required.")
    lowered = (caption + " " + (content.get("short_description") or "")).lower()
    for phrase in DISALLOWED_CLAIMS:
        if phrase in lowered:
            errors.append(f"Misleading/unverified claim detected: '{phrase}'.")
    if re.search(r"\b\d{1,2}%\s*off\b", lowered) and product and not product.get("price"):
        errors.append("Percentage discount claim cannot be used without verified price data.")
    platform = (content.get("platform") or "both").lower()
    image_url = (content.get("image_url") or (product.get("image_url") if product else "") or "").strip()
    if platform in ("instagram", "both") and not is_valid_http_url(image_url):
        errors.append("Instagram publishing requires an authorized https:// product image URL.")
    if product and (product.get("image_permission_status") or "unverified") != "approved":
        errors.append("Associated product image permissions are not approved.")
    return len(errors) == 0, errors
