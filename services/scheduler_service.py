import datetime as dt
import json
import os
import secrets
from apscheduler.schedulers.background import BackgroundScheduler

from config import DEFAULT_IST_SLOTS, IST_TZ, get_base_url
from database import get_db, log_activity, now_iso, transaction
from services.meta_service import get_connected_account, publish_to_facebook, publish_to_instagram

_scheduler: BackgroundScheduler | None = None
_worker_id = f"worker-{os.getpid()}-{secrets.token_hex(3)}"


def get_automation_settings() -> dict:
    with get_db() as con:
        row = con.execute("SELECT * FROM automation_settings WHERE id=1").fetchone()
    d = dict(row)
    try:
        d["slot_times"] = json.loads(d.get("slot_times_json") or json.dumps(DEFAULT_IST_SLOTS))
    except Exception:
        d["slot_times"] = list(DEFAULT_IST_SLOTS)
    return d


def update_automation_settings(data: dict, user_id: int | None = None) -> dict:
    current = get_automation_settings()
    is_enabled = int(bool(data.get("is_enabled", current["is_enabled"])))
    test_mode = int(bool(data.get("test_mode", current["test_mode"])))
    daily_target = max(1, min(10, int(data.get("daily_target", current["daily_target"]))))
    auto_generate = int(bool(data.get("auto_generate_content", current["auto_generate_content"])))
    auto_schedule = int(bool(data.get("auto_schedule_approved", current["auto_schedule_approved"])))
    max_retries = max(0, min(10, int(data.get("max_retries", current["max_retries"]))))
    min_backoff = max(10, min(3600, int(data.get("min_retry_backoff_sec", current["min_retry_backoff_sec"]))))

    slot_times = data.get("slot_times", current["slot_times"])
    if isinstance(slot_times, str):
        slot_times = [s.strip() for s in slot_times.split(",") if s.strip()]
    cleaned_slots = []
    for s in slot_times:
        try:
            dt.datetime.strptime(s.strip(), "%H:%M")
            cleaned_slots.append(s.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid IST slot time '{s}'. Use HH:MM (24-hour).") from exc
    if not cleaned_slots:
        cleaned_slots = list(DEFAULT_IST_SLOTS)

    disclosure = (data.get("required_disclosure") or current["required_disclosure"]).strip()
    if "amazon associate" not in disclosure.lower():
        raise ValueError("Disclosure must retain Amazon Associate wording for compliance.")

    ts = now_iso()
    with transaction() as con:
        con.execute(
            """
            UPDATE automation_settings
            SET is_enabled=?, test_mode=?, daily_target=?, slot_times_json=?,
                auto_generate_content=?, auto_schedule_approved=?,
                required_disclosure=?, min_retry_backoff_sec=?, max_retries=?,
                updated_by=?, updated_at=?
            WHERE id=1
            """,
            (
                is_enabled,
                test_mode,
                daily_target,
                json.dumps(cleaned_slots),
                auto_generate,
                auto_schedule,
                disclosure,
                min_backoff,
                max_retries,
                user_id,
                ts,
            ),
        )
    log_activity(
        "automation_settings_updated",
        f"enabled={bool(is_enabled)}, test_mode={bool(test_mode)}, daily_target={daily_target}",
    )
    return get_automation_settings()


def _parse_ist_slot_datetimes(slot_date_str: str, slot_time_str: str) -> tuple[str, str]:
    naive = dt.datetime.strptime(f"{slot_date_str} {slot_time_str}", "%Y-%m-%d %H:%M")
    ist_dt = naive.replace(tzinfo=IST_TZ)
    utc_dt = ist_dt.astimezone(dt.timezone.utc)
    return ist_dt.isoformat(timespec="seconds"), utc_dt.isoformat(timespec="seconds")


def assign_next_available_slot(
    generated_content_id: int,
    slot_date: str | None = None,
    slot_time_ist: str | None = None,
    allow_past_for_immediate: bool = False,
) -> dict:
    """Schedule validated & approved content into one of the 5 IST daily slots without duplicates."""
    settings = get_automation_settings()
    slots = settings["slot_times"][: settings["daily_target"]]

    with get_db() as con:
        gc = con.execute(
            """
            SELECT gc.*, p.approval_status AS product_approval_status, p.image_permission_status
            FROM generated_content gc
            JOIN products p ON p.id = gc.product_id
            WHERE gc.id = ?
            """,
            (generated_content_id,),
        ).fetchone()
    if not gc:
        raise ValueError("Generated content not found.")
    if gc["validation_status"] != "valid":
        raise ValueError("Content failed validation checks and is paused.")
    if gc["approval_status"] != "approved":
        raise ValueError("Only approved content can be scheduled.")
    if gc["product_approval_status"] != "approved":
        raise ValueError("Associated product must be approved before scheduling.")

    now_ist = dt.datetime.now(IST_TZ)
    target_date_str = slot_date or now_ist.strftime("%Y-%m-%d")

    with transaction() as con:
        dup = con.execute(
            """
            SELECT id FROM scheduled_posts
            WHERE generated_content_id = ? AND overall_status != 'cancelled'
            """,
            (generated_content_id,),
        ).fetchone()
        if dup:
            raise ValueError("This content item is already scheduled (duplicate prevented).")

        chosen_date = None
        chosen_time = None
        if slot_date and slot_time_ist:
            occupied = con.execute(
                """
                SELECT id FROM scheduled_posts
                WHERE slot_date = ? AND slot_time_ist = ? AND overall_status != 'cancelled'
                """,
                (slot_date, slot_time_ist),
            ).fetchone()
            if occupied:
                raise ValueError(f"Slot {slot_date} {slot_time_ist} IST is already occupied.")
            chosen_date, chosen_time = slot_date, slot_time_ist
        else:
            start_day = dt.datetime.strptime(target_date_str, "%Y-%m-%d").date()
            for day_offset in range(0, 14):
                candidate_date = (start_day + dt.timedelta(days=day_offset)).strftime("%Y-%m-%d")
                same_product_today = con.execute(
                    """
                    SELECT id FROM scheduled_posts
                    WHERE product_id = ? AND slot_date = ? AND overall_status != 'cancelled'
                    """,
                    (gc["product_id"], candidate_date),
                ).fetchone()
                if same_product_today:
                    continue

                taken = {
                    r["slot_time_ist"]
                    for r in con.execute(
                        "SELECT slot_time_ist FROM scheduled_posts WHERE slot_date=? AND overall_status!='cancelled'",
                        (candidate_date,),
                    ).fetchall()
                }
                for st in slots:
                    if st in taken:
                        continue
                    ist_iso, _ = _parse_ist_slot_datetimes(candidate_date, st)
                    slot_dt = dt.datetime.fromisoformat(ist_iso)
                    if not allow_past_for_immediate and slot_dt <= now_ist:
                        continue
                    chosen_date, chosen_time = candidate_date, st
                    break
                if chosen_date:
                    break

        if not chosen_date or not chosen_time:
            raise ValueError("No free IST publishing slots available in the next 14 days.")

        ist_iso, utc_iso = _parse_ist_slot_datetimes(chosen_date, chosen_time)
        ts = now_iso()
        cur = con.execute(
            """
            INSERT INTO scheduled_posts (
                generated_content_id, product_id, slot_date, slot_time_ist,
                scheduled_at_utc, scheduled_at_ist, ig_status, fb_status,
                retry_count, max_retries, overall_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 'pending', 0, ?, 'scheduled', ?, ?)
            """,
            (
                generated_content_id,
                gc["product_id"],
                chosen_date,
                chosen_time,
                utc_iso,
                ist_iso,
                settings["max_retries"],
                ts,
                ts,
            ),
        )
        sid = cur.lastrowid
        row = con.execute("SELECT * FROM scheduled_posts WHERE id=?", (sid,)).fetchone()
    log_activity("post_scheduled", f"Scheduled #{sid} for {chosen_date} {chosen_time} IST")
    return dict(row)


def list_scheduled_posts(status_filter: str | None = None, date_filter: str | None = None) -> list[dict]:
    query = """
        SELECT sp.*,
               gc.title AS content_title,
               gc.caption,
               gc.hashtags,
               gc.cta,
               gc.image_url,
               gc.platform AS target_platform,
               p.name AS product_name,
               p.category AS product_category
        FROM scheduled_posts sp
        JOIN generated_content gc ON gc.id = sp.generated_content_id
        JOIN products p ON p.id = sp.product_id
        WHERE 1=1
    """
    params: list = []
    if status_filter and status_filter != "all":
        query += " AND sp.overall_status = ?"
        params.append(status_filter)
    if date_filter:
        query += " AND sp.slot_date = ?"
        params.append(date_filter)
    query += " ORDER BY sp.slot_date ASC, sp.slot_time_ist ASC"
    with get_db() as con:
        rows = con.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def cancel_scheduled_post(post_id: int) -> dict:
    ts = now_iso()
    with transaction() as con:
        row = con.execute("SELECT * FROM scheduled_posts WHERE id=?", (post_id,)).fetchone()
        if not row:
            raise ValueError("Scheduled post not found.")
        if row["overall_status"] == "published":
            raise ValueError("Already published posts cannot be cancelled.")
        con.execute(
            "UPDATE scheduled_posts SET overall_status='cancelled', updated_at=? WHERE id=?",
            (ts, post_id),
        )
        updated = con.execute("SELECT * FROM scheduled_posts WHERE id=?", (post_id,)).fetchone()
    log_activity("post_cancelled", f"Scheduled post #{post_id} cancelled")
    return dict(updated)


def _record_daily_analytics(con, slot_date: str, product_id: int, platform: str, published_inc: int, failed_inc: int) -> None:
    ts = now_iso()
    con.execute(
        """
        INSERT INTO analytics (metric_date, product_id, platform, posts_scheduled, posts_published, posts_failed, affiliate_clicks, last_synced_at)
        VALUES (?, ?, ?, 0, ?, ?, 0, ?)
        ON CONFLICT(metric_date, product_id, platform) DO UPDATE SET
            posts_published = posts_published + excluded.posts_published,
            posts_failed = posts_failed + excluded.posts_failed,
            last_synced_at = excluded.last_synced_at
        """,
        (slot_date, product_id, platform, published_inc, failed_inc, ts),
    )


def _recover_stale_locks() -> None:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).isoformat(timespec="seconds")
    with transaction() as con:
        con.execute(
            "UPDATE scheduled_posts SET locked_by='', locked_at='' WHERE locked_at != '' AND locked_at < ?",
            (cutoff,),
        )


def process_due_posts(
    force_post_id: int | None = None,
    ignore_enabled_flag: bool = False,
    simulate_ig_fail: bool = False,
    simulate_fb_fail: bool = False,
    confirm_uncertain: bool = False,
) -> dict:
    settings = get_automation_settings()
    if not ignore_enabled_flag and not settings["is_enabled"] and force_post_id is None:
        return {"processed": 0, "skipped": "automation_paused"}

    _recover_stale_locks()
    now_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    lock_ts = now_utc

    claimed_ids: list[int] = []
    with transaction() as con:
        if force_post_id is not None:
            rows = con.execute(
                """
                SELECT id, overall_status FROM scheduled_posts
                WHERE id = ? AND overall_status != 'cancelled' AND overall_status != 'published'
                  AND (locked_by = '' OR locked_by IS NULL)
                """,
                (force_post_id,),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT id, overall_status FROM scheduled_posts
                WHERE overall_status IN ('scheduled', 'partial', 'retry_scheduled')
                  AND scheduled_at_utc <= ?
                  AND (next_retry_at = '' OR next_retry_at IS NULL OR next_retry_at <= ?)
                  AND (locked_by = '' OR locked_by IS NULL)
                ORDER BY scheduled_at_utc ASC
                LIMIT 10
                """,
                (now_utc, now_utc),
            ).fetchall()

        for r in rows:
            if r["overall_status"] == "uncertain" and not confirm_uncertain:
                continue
            con.execute(
                "UPDATE scheduled_posts SET locked_by=?, locked_at=? WHERE id=?",
                (_worker_id, lock_ts, r["id"]),
            )
            claimed_ids.append(r["id"])

    if not claimed_ids:
        return {"processed": 0, "results": []}

    test_mode = bool(settings["test_mode"])
    ig_acct = get_connected_account("instagram")
    fb_acct = get_connected_account("facebook")
    results: list[dict] = []

    for post_id in claimed_ids:
        with get_db() as con:
            post = dict(
                con.execute(
                    """
                    SELECT sp.*, gc.caption, gc.image_url, gc.platform AS content_platform,
                           p.name AS product_name, al.short_code, al.affiliate_url
                    FROM scheduled_posts sp
                    JOIN generated_content gc ON gc.id = sp.generated_content_id
                    JOIN products p ON p.id = sp.product_id
                    LEFT JOIN affiliate_links al ON al.id = gc.affiliate_link_id
                    WHERE sp.id = ?
                    """,
                    (post_id,),
                ).fetchone()
            )

        tracked_url = (
            f"{get_base_url()}/go/{post['short_code']}"
            if post.get("short_code")
            else (post.get("affiliate_url") or "")
        )
        attempt = int(post.get("retry_count", 0)) + 1

        ig_status = post["ig_status"]
        fb_status = post["fb_status"]
        ig_media_id = post["ig_media_id"]
        fb_post_id = post["fb_post_id"]
        ig_error = post["ig_error"]
        fb_error = post["fb_error"]

        ig_pub_inc, ig_fail_inc = 0, 0
        fb_pub_inc, fb_fail_inc = 0, 0
        logs_to_insert = []

        # Independent Instagram execution (never re-runs if already published or uncertain)
        if ig_status in ("pending", "failed") or (ig_status == "uncertain" and confirm_uncertain):
            ig_res = publish_to_instagram(
                ig_acct,
                caption=post["caption"],
                image_url=post.get("image_url", ""),
                test_mode=test_mode,
                simulate_error=simulate_ig_fail,
            )
            if ig_res["status"] == "success":
                ig_status = "published"
                ig_media_id = ig_res.get("external_post_id", "")
                ig_error = ""
                ig_pub_inc = 1
            elif ig_res["status"] == "uncertain":
                ig_status = "uncertain"
                ig_error = ig_res.get("error_message", "")
            else:
                ig_status = "failed"
                ig_error = ig_res.get("error_message", "")
                ig_fail_inc = 1

            logs_to_insert.append(
                (
                    post_id,
                    "instagram",
                    attempt,
                    ig_res.get("mode", "test" if test_mode else "live"),
                    "publish",
                    ig_res["status"],
                    ig_res.get("external_post_id", ""),
                    ig_res.get("http_status", 0),
                    ig_res.get("error_code", ""),
                    ig_res.get("error_message", ""),
                    ig_res.get("response_excerpt", ""),
                    now_iso(),
                )
            )

        # Independent Facebook execution (never re-runs if already published or uncertain)
        if fb_status in ("pending", "failed") or (fb_status == "uncertain" and confirm_uncertain):
            fb_res = publish_to_facebook(
                fb_acct,
                message=post["caption"],
                link_url=tracked_url,
                image_url=post.get("image_url", ""),
                test_mode=test_mode,
                simulate_error=simulate_fb_fail,
            )
            if fb_res["status"] == "success":
                fb_status = "published"
                fb_post_id = fb_res.get("external_post_id", "")
                fb_error = ""
                fb_pub_inc = 1
            elif fb_res["status"] == "uncertain":
                fb_status = "uncertain"
                fb_error = fb_res.get("error_message", "")
            else:
                fb_status = "failed"
                fb_error = fb_res.get("error_message", "")
                fb_fail_inc = 1

            logs_to_insert.append(
                (
                    post_id,
                    "facebook",
                    attempt,
                    fb_res.get("mode", "test" if test_mode else "live"),
                    "publish",
                    fb_res["status"],
                    fb_res.get("external_post_id", ""),
                    fb_res.get("http_status", 0),
                    fb_res.get("error_code", ""),
                    fb_res.get("error_message", ""),
                    fb_res.get("response_excerpt", ""),
                    now_iso(),
                )
            )

        # Determine aggregate state and safe retry scheduling
        new_retry_count = int(post.get("retry_count", 0))
        next_retry_at = ""
        if ig_status == "published" and fb_status == "published":
            overall_status = "published"
        elif "uncertain" in (ig_status, fb_status):
            overall_status = "uncertain"
        elif "failed" in (ig_status, fb_status):
            new_retry_count += 1
            if new_retry_count <= int(post.get("max_retries", settings["max_retries"])):
                backoff = int(settings["min_retry_backoff_sec"]) * (2 ** (new_retry_count - 1))
                next_retry_at = (
                    dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=backoff)
                ).isoformat(timespec="seconds")
                overall_status = "partial" if "published" in (ig_status, fb_status) else "retry_scheduled"
            else:
                overall_status = "partial" if "published" in (ig_status, fb_status) else "failed"
        else:
            overall_status = "scheduled"

        ts = now_iso()
        with transaction() as con:
            con.execute(
                """
                UPDATE scheduled_posts
                SET ig_status=?, fb_status=?, ig_media_id=?, fb_post_id=?,
                    ig_error=?, fb_error=?, retry_count=?, last_attempt_at=?,
                    next_retry_at=?, locked_by='', locked_at='', overall_status=?, updated_at=?
                WHERE id=?
                """,
                (
                    ig_status,
                    fb_status,
                    ig_media_id,
                    fb_post_id,
                    ig_error,
                    fb_error,
                    new_retry_count,
                    now_utc,
                    next_retry_at,
                    overall_status,
                    ts,
                    post_id,
                ),
            )
            for log_row in logs_to_insert:
                con.execute(
                    """
                    INSERT INTO publishing_logs (
                        scheduled_post_id, platform, attempt_number, mode, action, status,
                        external_post_id, http_status, error_code, error_message, response_excerpt, executed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    log_row,
                )
            if ig_pub_inc or ig_fail_inc:
                _record_daily_analytics(con, post["slot_date"], post["product_id"], "instagram", ig_pub_inc, ig_fail_inc)
            if fb_pub_inc or fb_fail_inc:
                _record_daily_analytics(con, post["slot_date"], post["product_id"], "facebook", fb_pub_inc, fb_fail_inc)

        results.append(
            {
                "scheduled_post_id": post_id,
                "ig_status": ig_status,
                "fb_status": fb_status,
                "overall_status": overall_status,
                "ig_media_id": ig_media_id,
                "fb_post_id": fb_post_id,
            }
        )

    log_activity("scheduler_processed", f"Processed {len(results)} scheduled post(s)")
    return {"processed": len(results), "results": results}


def start_background_worker() -> None:
    global _scheduler
    if os.environ.get("TRENDORA_ENABLE_WORKER", "true").lower() != "true":
        return
    if _scheduler and _scheduler.running:
        return
    _recover_stale_locks()
    _scheduler = BackgroundScheduler(timezone=IST_TZ, daemon=True)
    _scheduler.add_job(
        process_due_posts,
        trigger="interval",
        seconds=30,
        id="trendora_due_publisher",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()


def worker_status() -> dict:
    running = bool(_scheduler and _scheduler.running)
    next_run = None
    if running and _scheduler:
        job = _scheduler.get_job("trendora_due_publisher")
        if job and job.next_run_time:
            next_run = job.next_run_time.isoformat(timespec="seconds")
    return {"running": running, "worker_id": _worker_id, "next_tick_ist": next_run}
