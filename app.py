import csv
from datetime import datetime
import io
import os
import secrets
from flask import Flask, Response, g, jsonify, redirect, render_template, request, session

from auth import (
    authenticate_user,
    create_user,
    csrf_required,
    ensure_csrf_token,
    ensure_env_creator_account,
    load_current_user,
    login_required,
    rate_limit,
)
from config import IST_TZ, SECRET_KEY, ensure_local_ssl_cert, integration_readiness, is_https_enabled
from database import get_db, init_db, log_activity, now_iso, transaction
from services.ai_service import (
    generate_marketing_content,
    list_generated_content,
    update_generated_content,
)
from services.automation_pipeline import compute_analytics_summary, run_full_automation_cycle
from services.compliance import is_valid_http_url
from services.meta_service import (
    authorize_facebook_with_user_token,
    build_facebook_oauth_url,
    build_instagram_oauth_url,
    complete_facebook_oauth,
    complete_instagram_oauth,
    connect_sandbox_account,
    disconnect_social_account,
    list_social_accounts,
    register_facebook_page_target,
    verify_social_account,
)
from services.product_service import (
    import_authorized_products,
    list_products_enriched,
    search_amazon_authorized_api,
    set_product_approval,
    upsert_product,
)
from services.scheduler_service import (
    assign_next_available_slot,
    cancel_scheduled_post,
    get_automation_settings,
    list_scheduled_posts,
    process_due_posts,
    start_background_worker,
    update_automation_settings,
    worker_status,
)

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

init_db()
ensure_env_creator_account()


@app.before_request
def _load_user_and_csrf():
    ensure_csrf_token()
    load_current_user()


@app.get("/login")
def login_page():
    if g.current_user:
        return redirect("/")
    ensure_env_creator_account()
    with get_db() as con:
        user_count = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    err = request.args.get("error") or request.args.get("oauth_error") or ""
    return render_template(
        "login.html",
        csrf_token=ensure_csrf_token(),
        needs_setup=(user_count == 0),
        error_message=err,
        allow_signup=False,
    )


@app.get("/")
def home():
    if not g.current_user:
        err = request.args.get("oauth_error", "")
        if err:
            return redirect(f"/login?error={err}")
        return redirect("/login")
    with get_db() as con:
        stats = {
            "products": con.execute("SELECT COUNT(*) FROM products").fetchone()[0],
            "drafts": con.execute("SELECT COUNT(*) FROM content WHERE status='draft'").fetchone()[0],
            "approved": con.execute("SELECT COUNT(*) FROM content WHERE status='approved'").fetchone()[0],
            "scheduled": con.execute("SELECT COUNT(*) FROM schedules WHERE status='planned'").fetchone()[0],
        }
    return render_template("index.html", stats=stats, csrf_token=ensure_csrf_token())


@app.get("/api/health")
def health():
    return jsonify(status="ok", app="Trendora Creator", worker=worker_status())


@app.get("/api/cron/process-due")
def cron_process_due():
    cron_secret = os.environ.get("CRON_SECRET", "").strip()
    auth_header = request.headers.get("Authorization", "")
    if not cron_secret or not secrets.compare_digest(auth_header, f"Bearer {cron_secret}"):
        return jsonify(error="Unauthorized"), 401
    res = process_due_posts()
    return jsonify(status="ok", result=res)


# ---------------------------------------------------------------------------
# Authentication & Session
# ---------------------------------------------------------------------------


@app.get("/api/auth/session")
def auth_session():
    with get_db() as con:
        user_count = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return jsonify(
        authenticated=bool(g.current_user),
        user=g.current_user,
        needs_setup=(user_count == 0),
        csrf_token=ensure_csrf_token(),
        readiness=integration_readiness(),
    )


@app.post("/api/auth/register")
@csrf_required
@rate_limit("auth_register", limit=10, window_seconds=60)
def auth_register():
    with get_db() as con:
        user_count = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count > 0 and not g.current_user:
        return jsonify(error="An admin account already exists. Please sign in."), 403
    data = request.get_json(force=True)
    try:
        user = create_user(
            username=data.get("username", ""),
            email=data.get("email", ""),
            password=data.get("password", ""),
            role="admin" if user_count == 0 else "creator",
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    session["user_id"] = user["id"]
    session["auth_username"] = user["username"]
    session["user_profile"] = {
        "username": user["username"],
        "email": user["email"],
        "role": user["role"],
    }
    log_activity("user_registered", user["username"])
    return jsonify(user=user, csrf_token=ensure_csrf_token(), message="Creator account created.")


@app.post("/api/auth/login")
@csrf_required
@rate_limit("auth_login", limit=15, window_seconds=60)
def auth_login():
    data = request.get_json(force=True)
    user = authenticate_user(data.get("identifier", ""), data.get("password", ""))
    if not user:
        return jsonify(error="Invalid username/email or password."), 401
    session["user_id"] = user["id"]
    session["auth_username"] = user["username"]
    session["user_profile"] = {
        "username": user["username"],
        "email": user["email"],
        "role": user["role"],
    }
    log_activity("user_login", user["username"])
    return jsonify(user=user, csrf_token=ensure_csrf_token(), message="Signed in.")


@app.post("/api/auth/logout")
@login_required
@csrf_required
def auth_logout():
    username = g.current_user["username"] if g.current_user else ""
    session.pop("user_id", None)
    session.pop("auth_username", None)
    session.pop("user_profile", None)
    log_activity("user_logout", username)
    return jsonify(message="Signed out.", csrf_token=ensure_csrf_token())


# ---------------------------------------------------------------------------
# Existing Creator Studio Endpoints (Preserved + Auth/CSRF Protected)
# ---------------------------------------------------------------------------


@app.get("/api/products")
@login_required
def get_products():
    return jsonify(list_products_enriched())


@app.post("/api/products")
@login_required
@csrf_required
def add_product():
    data = request.get_json(force=True)
    try:
        product, valid, errors = upsert_product(data, user_id=g.current_user["id"])
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(
        id=product["id"],
        product=product,
        compliance_valid=valid,
        validation_errors=errors,
        message="Product saved for research.",
    )


@app.get("/api/content")
@login_required
def get_content():
    with get_db() as con:
        rows = con.execute(
            """
            SELECT content.*, products.name AS product_name
            FROM content LEFT JOIN products ON products.id = content.product_id
            ORDER BY content.id DESC
            """
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/content/generate")
@login_required
@csrf_required
def generate_content():
    data = request.get_json(force=True)
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify(error="Add a draft title."), 400
    platform = data.get("platform", "Instagram")
    kind = data.get("content_type", "Post")
    product_id = data.get("product_id") or None
    notes = (data.get("notes") or "").strip()
    body = f"""DISCOVERY: {title}

What to explain:
{notes or "Describe the product's intended use and the problem it may help solve."}

RESEARCH CHECKLIST:
- Verify the product name and key specifications from a reliable source.
- Confirm current availability and price before publication; do not assume these remain current.
- Include limitations and who the product may not suit.
- Use original wording and only media you have permission to use.
- Add the required affiliate disclosure if an affiliate link is eventually included.

DRAFT NOTE:
This is a starter template, not a verified product review. Do not claim personal testing unless you actually tested it.
"""
    with get_db() as con:
        cur = con.execute(
            """
            INSERT INTO content(product_id,title,platform,content_type,body,status,created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (product_id, title, platform, kind, body, "draft", now_iso()),
        )
        cid = cur.lastrowid
    log_activity("draft_created", title)
    return jsonify(id=cid, body=body, message="Draft created. Review before approval.")


@app.post("/api/content/<int:cid>/decision")
@login_required
@csrf_required
def decide_content(cid):
    data = request.get_json(force=True)
    decision = data.get("decision")
    if decision not in ("approved", "rejected"):
        return jsonify(error="Decision must be approved or rejected."), 400
    note = (data.get("note") or "").strip()
    with get_db() as con:
        row = con.execute("SELECT id FROM content WHERE id=?", (cid,)).fetchone()
        if not row:
            return jsonify(error="Content not found."), 404
        con.execute("UPDATE content SET status=? WHERE id=?", (decision, cid))
        con.execute(
            "INSERT INTO approvals(content_id,decision,reviewer_note,decided_at) VALUES(?,?,?,?)",
            (cid, decision, note, now_iso()),
        )
    log_activity("content_" + decision, f"Content #{cid}")
    return jsonify(message=f"Content marked {decision}.")


@app.post("/api/schedules")
@login_required
@csrf_required
def add_schedule():
    data = request.get_json(force=True)
    cid = data.get("content_id")
    publish_at = (data.get("publish_at") or "").strip()
    channel = (data.get("channel") or "").strip()
    if not cid or not publish_at or not channel:
        return jsonify(error="Choose approved content, date/time and channel."), 400
    with get_db() as con:
        row = con.execute("SELECT status FROM content WHERE id=?", (cid,)).fetchone()
        if not row:
            return jsonify(error="Content not found."), 404
        if row["status"] != "approved":
            return jsonify(error="Only approved content can be scheduled."), 400
        con.execute(
            "INSERT INTO schedules(content_id,publish_at,channel) VALUES(?,?,?)",
            (cid, publish_at, channel),
        )
    log_activity("content_scheduled", f"Content #{cid} for {publish_at}")
    return jsonify(message="Added to the manual publishing planner.")


@app.get("/api/schedules")
@login_required
def get_schedules():
    with get_db() as con:
        rows = con.execute(
            """
            SELECT schedules.*, content.title
            FROM schedules JOIN content ON content.id=schedules.content_id
            ORDER BY publish_at ASC
            """
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/export/approved.csv")
@login_required
def export_approved():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["content_id", "title", "platform", "content_type", "body", "status"])
    with get_db() as con:
        rows = con.execute(
            "SELECT id,title,platform,content_type,body,status FROM content WHERE status='approved'"
        ).fetchall()
    for row in rows:
        writer.writerow(list(row))
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=trendora-approved-content.csv"},
    )


@app.get("/api/activity")
@login_required
def activity():
    with get_db() as con:
        rows = con.execute("SELECT * FROM activity_logs ORDER BY id DESC LIMIT 25").fetchall()
    return jsonify([dict(r) for r in rows])


# ---------------------------------------------------------------------------
# AI Automation Center — Overview & Settings
# ---------------------------------------------------------------------------


@app.get("/api/automation/overview")
@login_required
def automation_overview():
    settings = get_automation_settings()
    analytics = compute_analytics_summary()
    accounts = list_social_accounts()
    today_posts = list_scheduled_posts(date_filter=analytics["today_date_ist"])
    return jsonify(
        settings=settings,
        worker=worker_status(),
        readiness=integration_readiness(),
        social_accounts=accounts,
        analytics=analytics,
        today_posts=today_posts,
    )


@app.post("/api/automation/settings")
@login_required
@csrf_required
def automation_update_settings():
    data = request.get_json(force=True)
    # Guard live mode: require connected live IG/FB OAuth accounts before turning off test_mode
    if data.get("test_mode") is False:
        accounts = list_social_accounts()
        has_live = any(
            a["connection_status"] == "connected" and not a["test_mode_only"]
            for a in accounts
        )
        if not has_live:
            return (
                jsonify(
                    error=(
                        "Cannot disable Test Mode until at least one live Instagram or Facebook "
                        "account is authorized via Meta OAuth."
                    )
                ),
                400,
            )
    try:
        updated = update_automation_settings(data, user_id=g.current_user["id"])
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(settings=updated, message="Automation settings saved.")


@app.post("/api/automation/run-cycle")
@login_required
@csrf_required
@rate_limit("run_cycle", limit=10, window_seconds=60)
def automation_run_cycle():
    data = request.get_json(silent=True) or {}
    summary = run_full_automation_cycle(
        user_id=g.current_user["id"],
        process_due=bool(data.get("process_due", False)),
    )
    return jsonify(summary=summary, message="Automation workflow cycle completed.")


@app.post("/api/automation/process-due")
@login_required
@csrf_required
def automation_process_due():
    data = request.get_json(silent=True) or {}
    settings = get_automation_settings()
    sim_ig = bool(data.get("simulate_ig_fail", False)) and bool(settings["test_mode"])
    sim_fb = bool(data.get("simulate_fb_fail", False)) and bool(settings["test_mode"])
    res = process_due_posts(
        force_post_id=data.get("force_post_id"),
        ignore_enabled_flag=bool(data.get("force_post_id")),
        simulate_ig_fail=sim_ig,
        simulate_fb_fail=sim_fb,
        confirm_uncertain=bool(data.get("confirm_uncertain", False)),
    )
    return jsonify(result=res, message=f"Processed {res.get('processed', 0)} scheduled post(s).")


# ---------------------------------------------------------------------------
# Product Discovery (Authorized Import, Manual Edit, Approval)
# ---------------------------------------------------------------------------


@app.put("/api/products/<int:pid>")
@login_required
@csrf_required
def edit_product(pid):
    data = request.get_json(force=True)
    try:
        product, valid, errors = upsert_product(data, user_id=g.current_user["id"], product_id=pid)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(product=product, compliance_valid=valid, validation_errors=errors, message="Product updated.")


@app.post("/api/products/<int:pid>/approval")
@login_required
@csrf_required
def approve_or_pause_product(pid):
    data = request.get_json(force=True)
    status = (data.get("approval_status") or "").strip()
    try:
        product, valid, errors = set_product_approval(pid, status)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(product=product, compliance_valid=valid, validation_errors=errors, message=f"Product marked {status}.")


@app.post("/api/products/import")
@login_required
@csrf_required
def import_products_feed():
    data = request.get_json(force=True)
    items = data.get("items")
    csv_text = data.get("csv")
    if csv_text and not items:
        reader = csv.DictReader(io.StringIO(csv_text.strip()))
        items = [dict(row) for row in reader]
    try:
        summary = import_authorized_products(
            items or [],
            user_id=g.current_user["id"],
            source_type=data.get("source_type", "authorized_feed"),
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(summary=summary, message=f"Imported {summary['imported']} product(s).")


@app.post("/api/products/amazon-search")
@login_required
@csrf_required
@rate_limit("amazon_search", limit=15, window_seconds=60)
def amazon_api_search():
    data = request.get_json(force=True)
    keywords = (data.get("keywords") or "").strip()
    if not keywords:
        return jsonify(error="Search keywords are required."), 400
    res = search_amazon_authorized_api(keywords, item_count=int(data.get("item_count", 5)))
    return jsonify(res)


# ---------------------------------------------------------------------------
# AI Content Generator
# ---------------------------------------------------------------------------


@app.get("/api/ai/content")
@login_required
def api_list_generated_content():
    return jsonify(list_generated_content())


@app.post("/api/ai/content/generate")
@login_required
@csrf_required
@rate_limit("ai_gen", limit=20, window_seconds=60)
def api_generate_ai_content():
    data = request.get_json(force=True)
    product_id = data.get("product_id")
    if not product_id:
        return jsonify(error="Choose a product to generate marketing content."), 400
    try:
        items = generate_marketing_content(
            product_id=int(product_id),
            platform=data.get("platform", "both"),
            tone=data.get("tone", "informative"),
            user_id=g.current_user["id"],
            auto_approve_if_valid=bool(data.get("auto_approve", False)),
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(items=items, message=f"Generated {len(items)} promotional asset(s).")


@app.put("/api/ai/content/<int:cid>")
@login_required
@csrf_required
def api_update_generated_content(cid):
    data = request.get_json(force=True)
    try:
        updated = update_generated_content(cid, data)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(item=updated, message="Content updated.")


# ---------------------------------------------------------------------------
# Publishing Scheduler
# ---------------------------------------------------------------------------


@app.get("/api/automation/schedules")
@login_required
def api_list_automation_schedules():
    status = request.args.get("status", "all")
    date_filter = request.args.get("date", "").strip() or None
    return jsonify(list_scheduled_posts(status_filter=status, date_filter=date_filter))


@app.post("/api/automation/schedules")
@login_required
@csrf_required
def api_schedule_automation_post():
    data = request.get_json(force=True)
    gc_id = data.get("generated_content_id")
    if not gc_id:
        return jsonify(error="Choose approved AI content to schedule."), 400
    try:
        post = assign_next_available_slot(
            generated_content_id=int(gc_id),
            slot_date=(data.get("slot_date") or "").strip() or None,
            slot_time_ist=(data.get("slot_time_ist") or "").strip() or None,
            allow_past_for_immediate=bool(data.get("allow_past_for_immediate", False)),
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(post=post, message=f"Scheduled for {post['slot_date']} {post['slot_time_ist']} IST.")


@app.post("/api/automation/schedules/<int:sid>/cancel")
@login_required
@csrf_required
def api_cancel_automation_post(sid):
    try:
        post = cancel_scheduled_post(sid)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(post=post, message="Scheduled post cancelled.")


@app.post("/api/automation/schedules/<int:sid>/retry")
@login_required
@csrf_required
def api_retry_automation_post(sid):
    data = request.get_json(silent=True) or {}
    settings = get_automation_settings()
    res = process_due_posts(
        force_post_id=sid,
        ignore_enabled_flag=True,
        simulate_ig_fail=bool(data.get("simulate_ig_fail", False)) and bool(settings["test_mode"]),
        simulate_fb_fail=bool(data.get("simulate_fb_fail", False)) and bool(settings["test_mode"]),
        confirm_uncertain=bool(data.get("confirm_uncertain", False)),
    )
    return jsonify(result=res, message="Safe retry executed for pending/failed platforms.")


# ---------------------------------------------------------------------------
# Social Connections (Meta Graph API v27.0 OAuth + Test Mode Sandbox)
# ---------------------------------------------------------------------------


@app.get("/api/social/accounts")
@login_required
def api_social_accounts():
    return jsonify(accounts=list_social_accounts(), readiness=integration_readiness())


@app.post("/api/social/facebook/target")
@login_required
@csrf_required
def api_facebook_target():
    data = request.get_json(force=True)
    try:
        acct = register_facebook_page_target(
            page_url_or_id=data.get("page_url", ""),
            page_name=data.get("page_name", ""),
            user_id=g.current_user["id"],
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(
        account=acct,
        message=f"Facebook Page {acct['page_id']} linked. Complete Facebook OAuth to authorize live posting.",
    )


@app.post("/api/social/facebook/authorize-token")
@login_required
@csrf_required
def api_facebook_authorize_token():
    data = request.get_json(force=True)
    try:
        saved = authorize_facebook_with_user_token(
            data.get("user_access_token", ""),
            user_id=g.current_user["id"],
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(accounts=saved, message=f"Authorized {len(saved)} Meta account(s) for live publishing.")


@app.post("/api/social/sandbox")
@login_required
@csrf_required
def api_social_sandbox():
    settings = get_automation_settings()
    if not settings["test_mode"]:
        return jsonify(error="Sandbox connections can only be created while Test Mode is enabled."), 400
    data = request.get_json(force=True)
    try:
        acct = connect_sandbox_account(
            platform=(data.get("platform") or "").strip().lower(),
            account_name=data.get("account_name", ""),
            username=data.get("username", ""),
            user_id=g.current_user["id"],
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(account=acct, message="Test-mode sandbox account connected.")


@app.post("/api/social/accounts/<int:aid>/verify")
@login_required
@csrf_required
def api_social_verify(aid):
    try:
        res = verify_social_account(aid)
    except ValueError as exc:
        return jsonify(error=str(exc)), 404
    return jsonify(res)


@app.post("/api/social/accounts/<int:aid>/disconnect")
@login_required
@csrf_required
def api_social_disconnect(aid):
    if not disconnect_social_account(aid):
        return jsonify(error="Social account not found."), 404
    return jsonify(message="Social account disconnected.")


@app.get("/api/social/facebook/connect")
def api_facebook_connect():
    if not g.current_user:
        return redirect("/login?error=Please+sign+in+before+connecting+Facebook")
    state = secrets.token_urlsafe(24)
    session["fb_oauth_state"] = state
    try:
        url = build_facebook_oauth_url(state)
    except ValueError as exc:
        return redirect(f"/?oauth_error={str(exc)}#automation-social")
    return redirect(url)


@app.get("/api/social/facebook/callback")
def api_facebook_callback():
    if not g.current_user:
        return redirect("/login?error=Session+expired.+Sign+in+and+retry+Facebook+OAuth")
    state = request.args.get("state", "")
    expected = session.pop("fb_oauth_state", "")
    if not state or not expected or not secrets.compare_digest(state, expected):
        return redirect("/?oauth_error=Invalid+Facebook+OAuth+state#automation-social")
    code = request.args.get("code", "")
    if not code:
        err = request.args.get("error_description", "Facebook authorization cancelled")
        return redirect(f"/?oauth_error={err}#automation-social")
    try:
        complete_facebook_oauth(code, user_id=g.current_user["id"])
        return redirect("/?oauth_success=Facebook+Page+connected#automation-social")
    except ValueError as exc:
        return redirect(f"/?oauth_error={str(exc)}#automation-social")


@app.get("/api/social/instagram/connect")
def api_instagram_connect():
    if not g.current_user:
        return redirect("/login?error=Please+sign+in+before+connecting+Instagram")
    state = secrets.token_urlsafe(24)
    session["ig_oauth_state"] = state
    try:
        url = build_instagram_oauth_url(state)
    except ValueError as exc:
        return redirect(f"/?oauth_error={str(exc)}#automation-social")
    return redirect(url)


@app.get("/api/social/instagram/callback")
def api_instagram_callback():
    if not g.current_user:
        return redirect("/login?error=Session+expired.+Sign+in+and+retry+Instagram+OAuth")
    state = request.args.get("state", "")
    expected = session.pop("ig_oauth_state", "")
    if not state or not expected or not secrets.compare_digest(state, expected):
        return redirect("/?oauth_error=Invalid+Instagram+OAuth+state#automation-social")
    code = request.args.get("code", "")
    if not code:
        err = request.args.get("error_description", "Instagram authorization cancelled")
        return redirect(f"/?oauth_error={err}#automation-social")
    try:
        complete_instagram_oauth(code, user_id=g.current_user["id"])
        return redirect("/?oauth_success=Instagram+Professional+connected#automation-social")
    except ValueError as exc:
        return redirect(f"/?oauth_error={str(exc)}#automation-social")


# ---------------------------------------------------------------------------
# Analytics & Affiliate Click Redirect Tracking
# ---------------------------------------------------------------------------


@app.get("/api/automation/analytics")
@login_required
def api_automation_analytics():
    return jsonify(compute_analytics_summary())


@app.get("/go/<short_code>")
def affiliate_redirect(short_code: str):
    with transaction() as con:
        row = con.execute(
            """
            SELECT al.*, p.approval_status
            FROM affiliate_links al
            JOIN products p ON p.id = al.product_id
            WHERE al.short_code = ?
            """,
            (short_code.strip().lower(),),
        ).fetchone()
        if not row or not row["is_approved"] or row["approval_status"] != "approved":
            return jsonify(error="Affiliate link is unavailable or awaiting compliance approval."), 404
        target_url = row["affiliate_url"]
        if not is_valid_http_url(target_url):
            return jsonify(error="Invalid destination URL."), 400

        today_ist = datetime.now(IST_TZ).strftime("%Y-%m-%d")
        con.execute("UPDATE affiliate_links SET click_count = click_count + 1, updated_at = ? WHERE id = ?", (now_iso(), row["id"]))
        con.execute(
            """
            INSERT INTO analytics (metric_date, product_id, platform, posts_scheduled, posts_published, posts_failed, affiliate_clicks, last_synced_at)
            VALUES (?, ?, 'affiliate', 0, 0, 0, 1, ?)
            ON CONFLICT(metric_date, product_id, platform) DO UPDATE SET
                affiliate_clicks = affiliate_clicks + 1,
                last_synced_at = excluded.last_synced_at
            """,
            (today_ist, row["product_id"], now_iso()),
        )
    return redirect(target_url)


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "true").lower() in ("1", "true", "yes")
    app.debug = debug_mode
    if not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_background_worker()
    ssl_ctx = None
    scheme = "http"
    if is_https_enabled():
        cert_path, key_path = ensure_local_ssl_cert()
        ssl_ctx = (str(cert_path), str(key_path))
        scheme = "https"
    print(f"Trendora Creator & Automation Center running at {scheme}://127.0.0.1:5000")
    app.run(debug=debug_mode, host="127.0.0.1", port=5000, ssl_context=ssl_ctx)
