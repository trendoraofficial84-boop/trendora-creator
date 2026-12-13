import json
import os
import re

from config import DEFAULT_DISCLOSURE, get_base_url
from database import get_db, log_activity, now_iso, transaction
from services.compliance import ensure_disclosure, validate_content_compliance
from services.product_service import get_product_by_id

MARKETING_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "short_description": {"type": "string"},
        "instagram_caption": {"type": "string"},
        "facebook_caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "cta": {"type": "string"},
        "creative_concept": {"type": "string"},
    },
    "required": [
        "title",
        "short_description",
        "instagram_caption",
        "facebook_caption",
        "hashtags",
        "cta",
        "creative_concept",
    ],
}


def _clean_hashtag_slug(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]", "", text or "")
    return slug[:24] if slug else "TrendoraFinds"


def _local_template_generate(product: dict, disclosure: str, tracked_url: str, tone: str = "informative") -> dict:
    name = product["name"].strip()
    category = (product.get("category") or "General").strip()
    desc = (product.get("description") or product.get("notes") or "").strip()
    price_str = ""
    if product.get("price"):
        currency = product.get("currency") or "INR"
        symbol = "₹" if currency == "INR" else f"{currency} "
        price_str = f"Listed reference price: {symbol}{float(product['price']):,.0f} (check listing for current pricing)."

    cta = f"Explore full specifications and current details via our link: {tracked_url}".strip()
    hashtags = [
        f"#{_clean_hashtag_slug(category)}",
        f"#{_clean_hashtag_slug(name.split()[0])}",
        "#TrendoraFinds",
        "#ProductResearch",
        "#SmartShopping",
        "#DailyEssentials",
    ]
    short_desc = desc[:180] if desc else f"Curated {category.lower()} discovery: {name}."

    ig_caption = (
        f"Spotlight: {name}\n\n"
        f"{short_desc}\n"
        f"{price_str}\n\n"
        f"{cta}\n\n"
        f"{' '.join(hashtags)}\n\n"
        f"{disclosure}"
    ).strip()

    fb_caption = (
        f"{name} — {category} Spotlight ({tone} guide)\n\n"
        f"{desc or short_desc}\n"
        f"{price_str}\n\n"
        f"{cta}\n\n"
        f"{disclosure}"
    ).strip()

    creative_concept = (
        f"Clean 4:5 editorial product card using the authorized image for '{name}'. "
        f"Top eyebrow: '{category.upper()}'. Center: clear product cutout/photo on soft light background. "
        f"Footer badge: verified key use-case + Amazon Associate disclosure."
    )

    return {
        "title": f"{name} — {category} Feature",
        "short_description": short_desc,
        "instagram_caption": ig_caption,
        "facebook_caption": fb_caption,
        "hashtags": hashtags,
        "cta": cta,
        "creative_concept": creative_concept,
        "ai_provider": "local-template",
        "ai_model": "compliance-template-v1",
    }


def _gemini_generate(product: dict, disclosure: str, tracked_url: str, tone: str = "informative") -> dict:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    model = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    if not api_key:
        return _local_template_generate(product, disclosure, tracked_url, tone=tone)

    from google import genai

    price_info = (
        f"{product.get('currency', 'INR')} {product['price']}"
        if product.get("price")
        else "Not verified / omit exact price"
    )
    prompt = f"""You are a compliant Amazon affiliate marketing copywriter for Trendora.
Generate marketing assets for this verified product using ONLY the factual information provided below.

RULES (MANDATORY):
- Never invent prices, discounts, percentages off, ratings, or stock/urgency claims.
- Do not claim personal hands-on testing unless stated in the product notes.
- Include the exact affiliate disclosure verbatim in both instagram_caption and facebook_caption:
  "{disclosure}"
- Include this tracked link in facebook_caption and CTA: {tracked_url}
- Keep instagram_caption under 1800 characters and include 5-8 relevant hashtags.
- Tone: {tone}

PRODUCT DATA:
- Name: {product.get('name')}
- Category: {product.get('category')}
- Verified Price: {price_info}
- Availability: {product.get('availability_status', 'unknown')}
- Description / Notes: {product.get('description') or product.get('notes')}
"""
    client = genai.Client(api_key=api_key)
    interaction = client.interactions.create(
        model=model,
        input=prompt,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": MARKETING_JSON_SCHEMA,
        },
    )
    payload = json.loads(interaction.output_text)
    payload["instagram_caption"] = ensure_disclosure(payload.get("instagram_caption", ""), disclosure)
    payload["facebook_caption"] = ensure_disclosure(payload.get("facebook_caption", ""), disclosure)
    payload["ai_provider"] = "gemini"
    payload["ai_model"] = model
    return payload


def generate_marketing_content(
    product_id: int,
    platform: str = "both",
    tone: str = "informative",
    user_id: int | None = None,
    auto_approve_if_valid: bool = False,
) -> list[dict]:
    product = get_product_by_id(product_id)
    if not product:
        raise ValueError("Product not found.")

    with get_db() as con:
        settings = dict(con.execute("SELECT * FROM automation_settings WHERE id=1").fetchone())

    disclosure = (product.get("disclosure_text") or settings.get("required_disclosure") or DEFAULT_DISCLOSURE).strip()
    short_code = product.get("short_code")
    tracked_url = f"{get_base_url()}/go/{short_code}" if short_code else (product.get("affiliate_url") or "")

    try:
        generated = _gemini_generate(product, disclosure, tracked_url, tone=tone)
    except Exception as exc:
        generated = _local_template_generate(product, disclosure, tracked_url, tone=tone)
        generated["ai_provider"] = "local-template-fallback"
        generated["ai_model"] = f"fallback ({str(exc)[:80]})"

    hashtags_list = generated.get("hashtags") or []
    hashtags_str = " ".join(
        h if str(h).startswith("#") else f"#{h}" for h in hashtags_list
    )

    platforms_to_create = ["instagram", "facebook"] if platform == "both" else [platform.lower()]
    created_rows: list[dict] = []
    ts = now_iso()

    for target_platform in platforms_to_create:
        caption = (
            generated["instagram_caption"]
            if target_platform == "instagram"
            else generated["facebook_caption"]
        )
        caption = ensure_disclosure(caption, disclosure)
        candidate = {
            "caption": caption,
            "short_description": generated.get("short_description", ""),
            "cta": generated.get("cta", ""),
            "disclosure_text": disclosure,
            "platform": target_platform,
            "image_url": product.get("image_url", ""),
        }
        valid, errors = validate_content_compliance(candidate, product=product, required_disclosure=disclosure)
        validation_status = "valid" if valid else "paused_invalid"
        approval_status = "approved" if (valid and auto_approve_if_valid) else "draft"

        with transaction() as con:
            cur = con.execute(
                """
                INSERT INTO generated_content (
                    product_id, affiliate_link_id, platform, content_type, title, caption,
                    short_description, hashtags, cta, creative_concept, image_url,
                    disclosure_text, ai_provider, ai_model, validation_status,
                    validation_errors, approval_status, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    product_id,
                    product.get("affiliate_link_id"),
                    target_platform,
                    "image_post" if target_platform == "instagram" else "link_photo_post",
                    f"{generated.get('title', product['name'])} [{target_platform.upper()}]",
                    caption,
                    generated.get("short_description", ""),
                    hashtags_str,
                    generated.get("cta", ""),
                    generated.get("creative_concept", ""),
                    product.get("image_url", ""),
                    disclosure,
                    generated.get("ai_provider", "local-template"),
                    generated.get("ai_model", "template-v1"),
                    validation_status,
                    json.dumps(errors),
                    approval_status,
                    user_id,
                    ts,
                    ts,
                ),
            )
            cid = cur.lastrowid
            row = con.execute("SELECT * FROM generated_content WHERE id=?", (cid,)).fetchone()
            item = dict(row)
            item["validation_errors_list"] = errors
            created_rows.append(item)

    log_activity(
        "ai_content_generated",
        f"Product #{product_id} ({product['name']}) via {generated.get('ai_provider')}",
    )
    return created_rows


def list_generated_content() -> list[dict]:
    with get_db() as con:
        rows = con.execute(
            """
            SELECT gc.*, p.name AS product_name, p.category AS product_category,
                   p.approval_status AS product_approval_status,
                   p.image_permission_status,
                   al.short_code, al.affiliate_url
            FROM generated_content gc
            JOIN products p ON p.id = gc.product_id
            LEFT JOIN affiliate_links al ON al.id = gc.affiliate_link_id
            ORDER BY gc.id DESC
            """
        ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["validation_errors_list"] = json.loads(item.get("validation_errors") or "[]")
        except Exception:
            item["validation_errors_list"] = []
        out.append(item)
    return out


def update_generated_content(content_id: int, data: dict) -> dict:
    with get_db() as con:
        existing = con.execute("SELECT * FROM generated_content WHERE id=?", (content_id,)).fetchone()
        if not existing:
            raise ValueError("Generated content not found.")
        existing_dict = dict(existing)

    product = get_product_by_id(existing_dict["product_id"])
    caption = (data.get("caption") if "caption" in data else existing_dict["caption"]).strip()
    cta = (data.get("cta") if "cta" in data else existing_dict["cta"]).strip()
    hashtags = (data.get("hashtags") if "hashtags" in data else existing_dict["hashtags"]).strip()
    short_description = (
        data.get("short_description")
        if "short_description" in data
        else existing_dict["short_description"]
    ).strip()
    creative_concept = (
        data.get("creative_concept")
        if "creative_concept" in data
        else existing_dict["creative_concept"]
    ).strip()
    disclosure = existing_dict["disclosure_text"]

    candidate = {
        "caption": caption,
        "short_description": short_description,
        "cta": cta,
        "disclosure_text": disclosure,
        "platform": existing_dict["platform"],
        "image_url": existing_dict["image_url"] or (product.get("image_url") if product else ""),
    }
    valid, errors = validate_content_compliance(candidate, product=product, required_disclosure=disclosure)
    validation_status = "valid" if valid else "paused_invalid"

    approval_status = data.get("approval_status", existing_dict["approval_status"])
    if approval_status not in ("draft", "approved", "paused", "rejected"):
        raise ValueError("Invalid approval status.")
    if approval_status == "approved" and not valid:
        raise ValueError("Cannot approve invalid content: " + "; ".join(errors))

    ts = now_iso()
    with transaction() as con:
        con.execute(
            """
            UPDATE generated_content
            SET caption=?, cta=?, hashtags=?, short_description=?, creative_concept=?,
                validation_status=?, validation_errors=?, approval_status=?, updated_at=?
            WHERE id=?
            """,
            (
                caption,
                cta,
                hashtags,
                short_description,
                creative_concept,
                validation_status,
                json.dumps(errors),
                approval_status,
                ts,
                content_id,
            ),
        )
        row = con.execute("SELECT * FROM generated_content WHERE id=?", (content_id,)).fetchone()
    item = dict(row)
    item["validation_errors_list"] = errors
    log_activity("generated_content_updated", f"Content #{content_id} -> {approval_status}")
    return item
