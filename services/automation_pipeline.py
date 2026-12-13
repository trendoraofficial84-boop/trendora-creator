import datetime as dt

from config import IST_TZ
from database import get_db, log_activity
from services.ai_service import generate_marketing_content
from services.compliance import validate_product_compliance
from services.product_service import list_products_enriched
from services.scheduler_service import assign_next_available_slot, get_automation_settings, process_due_posts


def run_full_automation_cycle(user_id: int | None = None, process_due: bool = False) -> dict:
    """
    Execute the 7-step Trendora Automation Workflow on approved products:
    1. Discover approved products
    2. Validate product compliance & affiliate URLs
    3. Generate AI content (IG + FB)
    4. Validate generated content (pause invalid)
    5. Schedule up to daily_target IST slots without duplicates
    6. Process due posts if requested
    7. Return summary metrics
    """
    settings = get_automation_settings()
    products = list_products_enriched()
    approved_products = [p for p in products if p.get("approval_status") == "approved"]

    validated_products = []
    skipped_products = []
    for p in approved_products:
        ok, errs = validate_product_compliance(p)
        if ok:
            validated_products.append(p)
        else:
            skipped_products.append({"product_id": p["id"], "name": p["name"], "errors": errs})

    generated_count = 0
    scheduled_count = 0
    paused_invalid = 0
    notes: list[str] = []

    today_ist = dt.datetime.now(IST_TZ).strftime("%Y-%m-%d")
    with get_db() as con:
        today_slots_count = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE slot_date=? AND overall_status!='cancelled'",
            (today_ist,),
        ).fetchone()[0]

    remaining_today = max(0, int(settings["daily_target"]) - int(today_slots_count))

    for p in validated_products:
        with get_db() as con:
            existing_valid = con.execute(
                """
                SELECT id, approval_status, validation_status FROM generated_content
                WHERE product_id = ? AND validation_status = 'valid'
                ORDER BY id DESC LIMIT 1
                """,
                (p["id"],),
            ).fetchone()

        if not existing_valid and settings["auto_generate_content"]:
            created = generate_marketing_content(
                p["id"],
                platform="both",
                user_id=user_id,
                auto_approve_if_valid=True,
            )
            generated_count += len(created)
            for item in created:
                if item["validation_status"] != "valid":
                    paused_invalid += 1

        if settings["auto_schedule_approved"] and remaining_today > 0:
            with get_db() as con:
                ready_content = con.execute(
                    """
                    SELECT gc.id FROM generated_content gc
                    WHERE gc.product_id = ?
                      AND gc.validation_status = 'valid'
                      AND gc.approval_status = 'approved'
                      AND NOT EXISTS (
                          SELECT 1 FROM scheduled_posts sp
                          WHERE sp.generated_content_id = gc.id AND sp.overall_status != 'cancelled'
                      )
                    ORDER BY gc.id DESC LIMIT 1
                    """,
                    (p["id"],),
                ).fetchone()
            if ready_content:
                try:
                    assign_next_available_slot(ready_content["id"])
                    scheduled_count += 1
                    remaining_today -= 1
                except ValueError as exc:
                    notes.append(f"Product #{p['id']}: {exc}")

    publish_summary = {"processed": 0, "results": []}
    if process_due and settings["is_enabled"]:
        publish_summary = process_due_posts()

    log_activity(
        "automation_cycle_run",
        f"validated={len(validated_products)}, generated={generated_count}, scheduled={scheduled_count}",
    )
    return {
        "eligible_products": len(validated_products),
        "skipped_products": skipped_products,
        "generated_count": generated_count,
        "paused_invalid": paused_invalid,
        "scheduled_count": scheduled_count,
        "publish_summary": publish_summary,
        "notes": notes,
    }


def compute_analytics_summary() -> dict:
    """Compute verified metrics directly from persisted DB tables. Never invents data."""
    with get_db() as con:
        total_products = con.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        approved_products = con.execute(
            "SELECT COUNT(*) FROM products WHERE approval_status='approved'"
        ).fetchone()[0]
        total_generated = con.execute("SELECT COUNT(*) FROM generated_content").fetchone()[0]
        valid_generated = con.execute(
            "SELECT COUNT(*) FROM generated_content WHERE validation_status='valid'"
        ).fetchone()[0]

        today_ist = dt.datetime.now(IST_TZ).strftime("%Y-%m-%d")
        today_rows = con.execute(
            "SELECT * FROM scheduled_posts WHERE slot_date=? AND overall_status!='cancelled'",
            (today_ist,),
        ).fetchall()
        today_scheduled = len(today_rows)

        ig_published = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE ig_status='published'"
        ).fetchone()[0]
        ig_failed = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE ig_status='failed'"
        ).fetchone()[0]
        ig_pending = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE ig_status='pending' AND overall_status!='cancelled'"
        ).fetchone()[0]
        ig_uncertain = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE ig_status='uncertain'"
        ).fetchone()[0]

        fb_published = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE fb_status='published'"
        ).fetchone()[0]
        fb_failed = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE fb_status='failed'"
        ).fetchone()[0]
        fb_pending = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE fb_status='pending' AND overall_status!='cancelled'"
        ).fetchone()[0]
        fb_uncertain = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE fb_status='uncertain'"
        ).fetchone()[0]

        overall_published = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE overall_status='published'"
        ).fetchone()[0]
        overall_failed = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE overall_status IN ('failed','partial','retry_scheduled')"
        ).fetchone()[0]
        overall_pending = con.execute(
            "SELECT COUNT(*) FROM scheduled_posts WHERE overall_status='scheduled'"
        ).fetchone()[0]

        total_attempts = ig_published + ig_failed + fb_published + fb_failed
        success_rate = round(((ig_published + fb_published) / total_attempts) * 100, 1) if total_attempts else 0.0
        failure_rate = round(((ig_failed + fb_failed) / total_attempts) * 100, 1) if total_attempts else 0.0

        seven_days_ago = (dt.datetime.now(IST_TZ).date() - dt.timedelta(days=6)).strftime("%Y-%m-%d")
        daily_rows = con.execute(
            """
            SELECT metric_date,
                   SUM(posts_published) AS published,
                   SUM(posts_failed) AS failed,
                   SUM(affiliate_clicks) AS clicks
            FROM analytics
            WHERE metric_date >= ?
            GROUP BY metric_date
            ORDER BY metric_date ASC
            """,
            (seven_days_ago,),
        ).fetchall()

        product_clicks = con.execute(
            """
            SELECT p.id, p.name, p.category, al.short_code, al.affiliate_url,
                   COALESCE(al.click_count, 0) AS click_count,
                   (SELECT COUNT(*) FROM scheduled_posts sp WHERE sp.product_id=p.id AND sp.overall_status='published') AS published_posts
            FROM products p
            LEFT JOIN affiliate_links al ON al.product_id = p.id
            ORDER BY click_count DESC, p.id DESC
            LIMIT 20
            """
        ).fetchall()

        recent_logs = con.execute(
            """
            SELECT pl.*, sp.slot_date, sp.slot_time_ist, p.name AS product_name
            FROM publishing_logs pl
            JOIN scheduled_posts sp ON sp.id = pl.scheduled_post_id
            JOIN products p ON p.id = sp.product_id
            ORDER BY pl.id DESC
            LIMIT 40
            """
        ).fetchall()

    return {
        "total_products": total_products,
        "approved_products": approved_products,
        "total_generated": total_generated,
        "valid_generated": valid_generated,
        "today_date_ist": today_ist,
        "today_scheduled": today_scheduled,
        "overall": {
            "published": overall_published,
            "failed": overall_failed,
            "pending": overall_pending,
            "success_rate": success_rate,
            "failure_rate": failure_rate,
        },
        "instagram": {
            "published": ig_published,
            "failed": ig_failed,
            "pending": ig_pending,
            "uncertain": ig_uncertain,
        },
        "facebook": {
            "published": fb_published,
            "failed": fb_failed,
            "pending": fb_pending,
            "uncertain": fb_uncertain,
        },
        "daily_activity": [dict(r) for r in daily_rows],
        "product_clicks": [dict(r) for r in product_clicks],
        "recent_logs": [dict(r) for r in recent_logs],
    }
