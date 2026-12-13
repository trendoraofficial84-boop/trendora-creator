import datetime as dt
import os
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlparse
import requests

from config import (
    IG_GRAPH_BASE,
    IG_OAUTH_AUTHORIZE,
    IG_OAUTH_TOKEN,
    META_GRAPH_BASE,
    META_GRAPH_VERSION,
    META_OAUTH_DIALOG,
    decrypt_token,
    encrypt_token,
    get_base_url,
)
from database import get_db, log_activity, now_iso, transaction
from services.compliance import is_valid_http_url


def list_social_accounts() -> list[dict]:
    with get_db() as con:
        rows = con.execute(
            """
            SELECT id, user_id, platform, account_id, account_name, username, page_id,
                   token_expires_at, scopes, connection_status, test_mode_only,
                   last_verified_at, last_error, created_at, updated_at
            FROM social_accounts
            ORDER BY platform ASC, id DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def get_connected_account(platform: str) -> dict | None:
    with get_db() as con:
        row = con.execute(
            """
            SELECT * FROM social_accounts
            WHERE platform = ? AND connection_status = 'connected'
            ORDER BY id DESC LIMIT 1
            """,
            (platform,),
        ).fetchone()
    return dict(row) if row else None


def disconnect_social_account(account_id: int) -> bool:
    ts = now_iso()
    with transaction() as con:
        row = con.execute("SELECT id, platform, account_name FROM social_accounts WHERE id=?", (account_id,)).fetchone()
        if not row:
            return False
        con.execute(
            """
            UPDATE social_accounts
            SET connection_status='disconnected', token_encrypted='', updated_at=?
            WHERE id=?
            """,
            (ts, account_id),
        )
    log_activity("social_disconnected", f"{row['platform']}: {row['account_name']}")
    return True


def connect_sandbox_account(platform: str, account_name: str, username: str = "", user_id: int | None = None) -> dict:
    """Create a sandbox/test-mode connection for safe end-to-end testing without live Meta OAuth."""
    if platform not in ("instagram", "facebook"):
        raise ValueError("Platform must be instagram or facebook.")
    name = (account_name or "").strip()
    if len(name) < 2:
        raise ValueError("Account or Page display name is required.")
    ts = now_iso()
    account_id = f"sandbox_{platform}_{secrets.token_hex(4)}"
    with transaction() as con:
        con.execute(
            "UPDATE social_accounts SET connection_status='disconnected', updated_at=? WHERE platform=? AND test_mode_only=1",
            (ts, platform),
        )
        cur = con.execute(
            """
            INSERT INTO social_accounts (
                user_id, platform, account_id, account_name, username, page_id,
                token_encrypted, token_expires_at, scopes, connection_status,
                test_mode_only, last_verified_at, last_error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, '', '', ?, 'connected', 1, ?, '', ?, ?)
            """,
            (
                user_id,
                platform,
                account_id,
                name,
                username.strip() or name.lower().replace(" ", "_"),
                account_id if platform == "facebook" else "",
                "test_mode_sandbox",
                ts,
                ts,
                ts,
            ),
        )
        row = con.execute("SELECT * FROM social_accounts WHERE id=?", (cur.lastrowid,)).fetchone()
    res = dict(row)
    res.pop("token_encrypted", None)
    log_activity("social_sandbox_connected", f"{platform}: {name}")
    return res


def parse_facebook_page_identifier(page_url_or_id: str) -> tuple[str, str]:
    raw = (page_url_or_id or "").strip()
    if not raw:
        raise ValueError("Facebook Page URL or numeric Page ID is required.")
    if re.fullmatch(r"\d{5,30}", raw):
        return raw, f"https://www.facebook.com/profile.php?id={raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or "facebook.com" not in parsed.netloc.lower():
        raise ValueError("Enter a valid facebook.com Page URL or numeric Page ID.")
    qs = parse_qs(parsed.query)
    if "id" in qs and qs["id"] and re.fullmatch(r"\d{5,30}", qs["id"][0].strip()):
        pid = qs["id"][0].strip()
        return pid, raw
    slug = parsed.path.strip("/").split("/")[0] if parsed.path.strip("/") else ""
    if not slug or slug.lower() == "profile.php":
        raise ValueError("Could not extract a Facebook Page ID or username from that URL.")
    return slug, raw


def register_facebook_page_target(
    page_url_or_id: str,
    page_name: str = "",
    user_id: int | None = None,
) -> dict:
    """Bind a Facebook Page URL/ID as pending Meta OAuth authorization (no fake live tokens)."""
    page_id, canonical_url = parse_facebook_page_identifier(page_url_or_id)
    display_name = (page_name or "").strip() or f"Facebook Page ({page_id})"
    ts = now_iso()
    note = (
        "Page linked as pending OAuth. Configure META_APP_ID & META_APP_SECRET in .env "
        "and click 'Connect Facebook OAuth' to authorize live publishing."
    )
    with transaction() as con:
        con.execute(
            """
            INSERT INTO social_accounts (
                user_id, platform, account_id, account_name, username, page_id,
                token_encrypted, token_expires_at, scopes, connection_status,
                test_mode_only, last_verified_at, last_error, created_at, updated_at
            ) VALUES (?, 'facebook', ?, ?, ?, ?, '', '', 'pending_oauth', 'pending_oauth', 0, '', ?, ?, ?)
            ON CONFLICT(platform, account_id) DO UPDATE SET
                account_name=excluded.account_name,
                username=excluded.username,
                page_id=excluded.page_id,
                connection_status=CASE
                    WHEN social_accounts.connection_status='connected' AND social_accounts.token_encrypted != ''
                    THEN 'connected' ELSE 'pending_oauth' END,
                last_error=CASE
                    WHEN social_accounts.connection_status='connected' AND social_accounts.token_encrypted != ''
                    THEN social_accounts.last_error ELSE excluded.last_error END,
                updated_at=excluded.updated_at
            """,
            (user_id, page_id, display_name, canonical_url, page_id, note, ts, ts),
        )
        row = con.execute(
            "SELECT * FROM social_accounts WHERE platform='facebook' AND account_id=?",
            (page_id,),
        ).fetchone()
    res = dict(row)
    res.pop("token_encrypted", None)
    log_activity("facebook_page_target_linked", f"{page_id} ({canonical_url})")
    return res


def build_facebook_oauth_url(state: str) -> str:
    app_id = os.environ.get("META_APP_ID", "").strip()
    if not app_id:
        raise ValueError("META_APP_ID is not configured in environment/.env.")
    redirect_uri = os.environ.get("META_REDIRECT_URI", f"{get_base_url()}/api/social/facebook/callback")
    params = {
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": "pages_show_list,pages_manage_posts,pages_read_engagement",
        "response_type": "code",
    }
    return f"{META_OAUTH_DIALOG}?{urlencode(params)}"


def build_instagram_oauth_url(state: str) -> str:
    app_id = os.environ.get("IG_APP_ID", "").strip() or os.environ.get("META_APP_ID", "").strip()
    if not app_id:
        raise ValueError("IG_APP_ID (or META_APP_ID) is not configured in environment/.env.")
    redirect_uri = os.environ.get("IG_REDIRECT_URI", f"{get_base_url()}/api/social/instagram/callback")
    params = {
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "instagram_business_basic,instagram_business_content_publish",
        "state": state,
    }
    return f"{IG_OAUTH_AUTHORIZE}?{urlencode(params)}"


def _exchange_and_save_facebook_pages(user_access_token: str, user_id: int | None = None) -> list[dict]:
    app_id = os.environ.get("META_APP_ID", "").strip()
    app_secret = os.environ.get("META_APP_SECRET", "").strip()
    if not (app_id and app_secret):
        raise ValueError("META_APP_ID and META_APP_SECRET must be set in environment/.env.")

    # Upgrade to long-lived user token (~60 days)
    r2 = requests.get(
        f"{META_GRAPH_BASE}/oauth/access_token",
        params={
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": user_access_token,
        },
        timeout=15,
    )
    d2 = r2.json()
    long_user_token = d2.get("access_token") or user_access_token
    expires_in = int(d2.get("expires_in", 5184000))
    expires_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=expires_in)).isoformat(timespec="seconds")

    # Fetch authorized Facebook Pages (& linked IG Business accounts if any)
    r3 = requests.get(
        f"{META_GRAPH_BASE}/me/accounts",
        params={
            "fields": "id,name,access_token,instagram_business_account{id,username}",
            "access_token": long_user_token,
        },
        timeout=15,
    )
    d3 = r3.json()
    if r3.status_code != 200:
        raise ValueError(d3.get("error", {}).get("message", "Unable to retrieve managed Facebook Pages."))

    pages = d3.get("data") or []
    seen_page_ids = {str(p.get("id")) for p in pages if p.get("id")}

    # Fallback check for explicitly linked pending_oauth target Pages (e.g. New Pages Experience)
    with get_db() as con:
        pending_targets = con.execute(
            "SELECT page_id FROM social_accounts WHERE platform='facebook' AND connection_status='pending_oauth'"
        ).fetchall()
    for target in pending_targets:
        t_pid = str(target["page_id"] or "").strip()
        if t_pid and t_pid not in seen_page_ids:
            tr = requests.get(
                f"{META_GRAPH_BASE}/{t_pid}",
                params={
                    "fields": "id,name,access_token,instagram_business_account{id,username}",
                    "access_token": long_user_token,
                },
                timeout=15,
            )
            td = tr.json()
            if tr.status_code == 200 and td.get("access_token"):
                pages.append(td)
                seen_page_ids.add(str(td.get("id", t_pid)))

    if not pages:
        raise ValueError("No managed Facebook Pages found for this account.")

    ts = now_iso()
    saved: list[dict] = []
    with transaction() as con:
        for page in pages:
            page_id = str(page["id"])
            page_name = page.get("name", f"Page {page_id}")
            page_token = page.get("access_token", "")
            enc = encrypt_token(page_token)
            con.execute(
                """
                INSERT INTO social_accounts (
                    user_id, platform, account_id, account_name, username, page_id,
                    token_encrypted, token_expires_at, scopes, connection_status,
                    test_mode_only, last_verified_at, last_error, created_at, updated_at
                ) VALUES (?, 'facebook', ?, ?, '', ?, ?, ?, ?, 'connected', 0, ?, '', ?, ?)
                ON CONFLICT(platform, account_id) DO UPDATE SET
                    account_name=excluded.account_name,
                    page_id=excluded.page_id,
                    token_encrypted=excluded.token_encrypted,
                    token_expires_at=excluded.token_expires_at,
                    scopes=excluded.scopes,
                    connection_status='connected',
                    test_mode_only=0,
                    last_verified_at=excluded.last_verified_at,
                    last_error='',
                    updated_at=excluded.updated_at
                """,
                (
                    user_id,
                    page_id,
                    page_name,
                    page_id,
                    enc,
                    expires_at,
                    "pages_show_list,pages_manage_posts,pages_read_engagement",
                    ts,
                    ts,
                    ts,
                ),
            )
            saved.append({"platform": "facebook", "account_id": page_id, "account_name": page_name})

            ig_acct = page.get("instagram_business_account")
            if ig_acct and ig_acct.get("id"):
                ig_id = str(ig_acct["id"])
                ig_username = ig_acct.get("username", "")
                con.execute(
                    """
                    INSERT INTO social_accounts (
                        user_id, platform, account_id, account_name, username, page_id,
                        token_encrypted, token_expires_at, scopes, connection_status,
                        test_mode_only, last_verified_at, last_error, created_at, updated_at
                    ) VALUES (?, 'instagram', ?, ?, ?, ?, ?, ?, ?, 'connected', 0, ?, '', ?, ?)
                    ON CONFLICT(platform, account_id) DO UPDATE SET
                        account_name=excluded.account_name,
                        username=excluded.username,
                        page_id=excluded.page_id,
                        token_encrypted=excluded.token_encrypted,
                        token_expires_at=excluded.token_expires_at,
                        scopes=excluded.scopes,
                        connection_status='connected',
                        test_mode_only=0,
                        last_verified_at=excluded.last_verified_at,
                        last_error='',
                        updated_at=excluded.updated_at
                    """,
                    (
                        user_id,
                        ig_id,
                        f"@{ig_username}" if ig_username else f"IG {ig_id}",
                        ig_username,
                        page_id,
                        enc,
                        expires_at,
                        "facebook_page_linked:instagram_content_publish",
                        ts,
                        ts,
                        ts,
                    ),
                )
                saved.append({"platform": "instagram", "account_id": ig_id, "account_name": ig_username or ig_id})
    log_activity("facebook_oauth_connected", f"Connected {len(saved)} Meta account(s)")
    return saved


def authorize_facebook_with_user_token(user_access_token: str, user_id: int | None = None) -> list[dict]:
    """Exchange a Meta Graph API Explorer User OAuth token for long-lived Page Access Token(s)."""
    token = (user_access_token or "").strip()
    if not token or len(token) < 20:
        raise ValueError("Paste a valid Meta User Access Token from Graph API Explorer.")
    return _exchange_and_save_facebook_pages(token, user_id=user_id)


def complete_facebook_oauth(code: str, user_id: int | None = None) -> list[dict]:
    app_id = os.environ.get("META_APP_ID", "").strip()
    app_secret = os.environ.get("META_APP_SECRET", "").strip()
    redirect_uri = os.environ.get("META_REDIRECT_URI", f"{get_base_url()}/api/social/facebook/callback")
    if not (app_id and app_secret):
        raise ValueError("META_APP_ID and META_APP_SECRET must be set in environment/.env.")

    r1 = requests.get(
        f"{META_GRAPH_BASE}/oauth/access_token",
        params={
            "client_id": app_id,
            "redirect_uri": redirect_uri,
            "client_secret": app_secret,
            "code": code,
        },
        timeout=15,
    )
    d1 = r1.json()
    if r1.status_code != 200 or "access_token" not in d1:
        raise ValueError(d1.get("error", {}).get("message", "Facebook OAuth code exchange failed."))
    return _exchange_and_save_facebook_pages(d1["access_token"], user_id=user_id)


def complete_instagram_oauth(code: str, user_id: int | None = None) -> dict:
    app_id = os.environ.get("IG_APP_ID", "").strip() or os.environ.get("META_APP_ID", "").strip()
    app_secret = os.environ.get("IG_APP_SECRET", "").strip() or os.environ.get("META_APP_SECRET", "").strip()
    redirect_uri = os.environ.get("IG_REDIRECT_URI", f"{get_base_url()}/api/social/instagram/callback")
    if not (app_id and app_secret):
        raise ValueError("IG_APP_ID and IG_APP_SECRET must be set in environment/.env.")

    clean_code = code.split("#_")[0].strip()
    r1 = requests.post(
        IG_OAUTH_TOKEN,
        data={
            "client_id": app_id,
            "client_secret": app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code": clean_code,
        },
        timeout=15,
    )
    d1 = r1.json()
    if r1.status_code != 200 or "access_token" not in d1:
        raise ValueError(d1.get("error_message") or "Instagram OAuth token exchange failed.")

    short_token = d1["access_token"]
    r2 = requests.get(
        "https://graph.instagram.com/access_token",
        params={
            "grant_type": "ig_exchange_token",
            "client_secret": app_secret,
            "access_token": short_token,
        },
        timeout=15,
    )
    d2 = r2.json()
    long_token = d2.get("access_token") or short_token
    expires_in = int(d2.get("expires_in", 5184000))
    expires_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=expires_in)).isoformat(timespec="seconds")

    r3 = requests.get(
        f"{IG_GRAPH_BASE}/me",
        params={"fields": "id,username,account_type", "access_token": long_token},
        timeout=15,
    )
    d3 = r3.json()
    ig_id = str(d3.get("id") or d1.get("user_id") or "")
    username = d3.get("username", "")
    ts = now_iso()
    enc = encrypt_token(long_token)
    with transaction() as con:
        con.execute(
            """
            INSERT INTO social_accounts (
                user_id, platform, account_id, account_name, username, page_id,
                token_encrypted, token_expires_at, scopes, connection_status,
                test_mode_only, last_verified_at, last_error, created_at, updated_at
            ) VALUES (?, 'instagram', ?, ?, ?, '', ?, ?, ?, 'connected', 0, ?, '', ?, ?)
            ON CONFLICT(platform, account_id) DO UPDATE SET
                account_name=excluded.account_name,
                username=excluded.username,
                token_encrypted=excluded.token_encrypted,
                token_expires_at=excluded.token_expires_at,
                scopes=excluded.scopes,
                connection_status='connected',
                test_mode_only=0,
                last_verified_at=excluded.last_verified_at,
                last_error='',
                updated_at=excluded.updated_at
            """,
            (
                user_id,
                ig_id,
                f"@{username}" if username else f"IG {ig_id}",
                username,
                enc,
                expires_at,
                "instagram_business_basic,instagram_business_content_publish",
                ts,
                ts,
                ts,
            ),
        )
    log_activity("instagram_oauth_connected", f"@{username or ig_id}")
    return {"platform": "instagram", "account_id": ig_id, "username": username}


def verify_social_account(account_id: int) -> dict:
    with get_db() as con:
        row = con.execute("SELECT * FROM social_accounts WHERE id=?", (account_id,)).fetchone()
    if not row:
        raise ValueError("Social account not found.")
    acct = dict(row)
    ts = now_iso()

    if acct["test_mode_only"]:
        with transaction() as con:
            con.execute(
                "UPDATE social_accounts SET last_verified_at=?, last_error='', updated_at=? WHERE id=?",
                (ts, ts, account_id),
            )
        return {"ok": True, "mode": "test", "message": "Test-mode sandbox account is ready."}

    token = decrypt_token(acct.get("token_encrypted", ""))
    if not token:
        with transaction() as con:
            con.execute(
                "UPDATE social_accounts SET connection_status='error', last_error=?, updated_at=? WHERE id=?",
                ("Missing or unreadable OAuth token.", ts, account_id),
            )
        return {"ok": False, "error": "Missing or unreadable OAuth token. Reconnect via OAuth."}

    try:
        if acct["platform"] == "instagram" and "facebook_page_linked" not in (acct.get("scopes") or ""):
            url = f"{IG_GRAPH_BASE}/me"
            params = {"fields": "id,username,account_type", "access_token": token}
        else:
            url = f"{META_GRAPH_BASE}/{acct['account_id']}"
            params = {"fields": "id,name" if acct["platform"] == "facebook" else "id,username", "access_token": token}
        resp = requests.get(url, params=params, timeout=12)
        data = resp.json()
        if resp.status_code != 200 or "error" in data:
            err = data.get("error", {}).get("message", resp.text[:200])
            with transaction() as con:
                con.execute(
                    "UPDATE social_accounts SET connection_status='error', last_error=?, updated_at=? WHERE id=?",
                    (err, ts, account_id),
                )
            return {"ok": False, "error": err}
        with transaction() as con:
            con.execute(
                "UPDATE social_accounts SET connection_status='connected', last_verified_at=?, last_error='', updated_at=? WHERE id=?",
                (ts, ts, account_id),
            )
        return {"ok": True, "mode": "live", "verified": data}
    except Exception as exc:
        with transaction() as con:
            con.execute(
                "UPDATE social_accounts SET last_error=?, updated_at=? WHERE id=?",
                (str(exc), ts, account_id),
            )
        return {"ok": False, "error": str(exc)}


def publish_to_instagram(
    account: dict | None,
    caption: str,
    image_url: str,
    test_mode: bool = True,
    simulate_error: bool = False,
) -> dict:
    """Publish image post to Instagram Professional account via official v27.0 Graph API."""
    if not is_valid_http_url(image_url):
        return {
            "status": "failed",
            "http_status": 400,
            "error_code": "INVALID_IMAGE",
            "error_message": "Instagram requires a valid public https:// image URL.",
        }

    if test_mode:
        if simulate_error:
            return {
                "status": "failed",
                "mode": "test",
                "http_status": 503,
                "error_code": "SIMULATED_IG_ERROR",
                "error_message": "Simulated Instagram API transient failure (Test Mode).",
            }
        return {
            "status": "success",
            "mode": "test",
            "external_post_id": f"test_ig_{secrets.token_hex(5)}",
            "http_status": 200,
            "response_excerpt": f"TEST MODE simulated publish ({META_GRAPH_VERSION})",
        }

    if not account or account.get("connection_status") != "connected":
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 401,
            "error_code": "NOT_CONNECTED",
            "error_message": "No connected Instagram Professional account.",
        }
    if account.get("test_mode_only"):
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 401,
            "error_code": "SANDBOX_ONLY",
            "error_message": "Connected Instagram account is sandbox-only. Connect via Instagram OAuth for Live Mode.",
        }

    token = decrypt_token(account.get("token_encrypted", ""))
    if not token:
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 401,
            "error_code": "TOKEN_INVALID",
            "error_message": "Stored Instagram access token could not be decrypted.",
        }

    base = (
        META_GRAPH_BASE
        if "facebook_page_linked" in (account.get("scopes") or "")
        else IG_GRAPH_BASE
    )
    ig_id = account["account_id"]

    try:
        # Step 1: Create media container
        c_resp = requests.post(
            f"{base}/{ig_id}/media",
            data={"image_url": image_url, "caption": caption[:2200], "access_token": token},
            timeout=20,
        )
        c_data = c_resp.json()
        if c_resp.status_code != 200 or "id" not in c_data:
            err = c_data.get("error", {})
            return {
                "status": "failed",
                "mode": "live",
                "http_status": c_resp.status_code,
                "error_code": str(err.get("code", "IG_CONTAINER_ERR")),
                "error_message": err.get("message", c_resp.text[:300]),
            }
        creation_id = c_data["id"]

        # Poll container readiness briefly if needed
        for _ in range(3):
            s_resp = requests.get(
                f"{base}/{creation_id}",
                params={"fields": "status_code", "access_token": token},
                timeout=10,
            )
            if s_resp.status_code == 200:
                status_code = s_resp.json().get("status_code")
                if status_code in ("FINISHED", None):
                    break
                if status_code == "ERROR":
                    return {
                        "status": "failed",
                        "mode": "live",
                        "http_status": 400,
                        "error_code": "IG_CONTAINER_PROCESSING_ERROR",
                        "error_message": "Instagram media container processing returned ERROR.",
                    }
            time.sleep(1.5)

        # Step 2: Publish container (read timeout here -> UNCERTAIN, do not blindly retry)
        try:
            p_resp = requests.post(
                f"{base}/{ig_id}/media_publish",
                data={"creation_id": creation_id, "access_token": token},
                timeout=20,
            )
        except requests.exceptions.ReadTimeout as exc:
            return {
                "status": "uncertain",
                "mode": "live",
                "http_status": 504,
                "error_code": "PUBLISH_TIMEOUT_UNCERTAIN",
                "error_message": f"Publish request timed out after dispatch; verify in IG before retrying: {exc}",
            }

        p_data = p_resp.json()
        if p_resp.status_code != 200 or "id" not in p_data:
            err = p_data.get("error", {})
            return {
                "status": "failed",
                "mode": "live",
                "http_status": p_resp.status_code,
                "error_code": str(err.get("code", "IG_PUBLISH_ERR")),
                "error_message": err.get("message", p_resp.text[:300]),
            }
        return {
            "status": "success",
            "mode": "live",
            "external_post_id": str(p_data["id"]),
            "http_status": p_resp.status_code,
            "response_excerpt": f"Published IG media {p_data['id']}",
        }
    except requests.exceptions.RequestException as exc:
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 0,
            "error_code": "NETWORK_ERROR",
            "error_message": str(exc),
        }


def publish_to_facebook(
    account: dict | None,
    message: str,
    link_url: str,
    image_url: str = "",
    test_mode: bool = True,
    simulate_error: bool = False,
) -> dict:
    """Publish post/photo with link to a Facebook Page via official v27.0 Graph API."""
    if test_mode:
        if simulate_error:
            return {
                "status": "failed",
                "mode": "test",
                "http_status": 503,
                "error_code": "SIMULATED_FB_ERROR",
                "error_message": "Simulated Facebook API transient failure (Test Mode).",
            }
        return {
            "status": "success",
            "mode": "test",
            "external_post_id": f"test_fb_{secrets.token_hex(5)}",
            "http_status": 200,
            "response_excerpt": f"TEST MODE simulated Page publish ({META_GRAPH_VERSION})",
        }

    if not account or account.get("connection_status") != "connected":
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 401,
            "error_code": "NOT_CONNECTED",
            "error_message": "No connected Facebook Page.",
        }
    if account.get("test_mode_only"):
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 401,
            "error_code": "SANDBOX_ONLY",
            "error_message": "Connected Facebook account is sandbox-only. Connect via Facebook OAuth for Live Mode.",
        }

    token = decrypt_token(account.get("token_encrypted", ""))
    if not token:
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 401,
            "error_code": "TOKEN_INVALID",
            "error_message": "Stored Facebook Page access token could not be decrypted.",
        }

    page_id = account["page_id"] or account["account_id"]
    full_message = message if (not link_url or link_url in message) else f"{message}\n\n{link_url}"

    try:
        try:
            if is_valid_http_url(image_url):
                resp = requests.post(
                    f"{META_GRAPH_BASE}/{page_id}/photos",
                    data={"url": image_url, "message": full_message, "access_token": token},
                    timeout=20,
                )
            else:
                payload = {"message": full_message, "access_token": token}
                if is_valid_http_url(link_url):
                    payload["link"] = link_url
                resp = requests.post(f"{META_GRAPH_BASE}/{page_id}/feed", data=payload, timeout=20)
        except requests.exceptions.ReadTimeout as exc:
            return {
                "status": "uncertain",
                "mode": "live",
                "http_status": 504,
                "error_code": "PUBLISH_TIMEOUT_UNCERTAIN",
                "error_message": f"Facebook publish timed out after dispatch; verify Page before retrying: {exc}",
            }

        data = resp.json()
        post_id = data.get("post_id") or data.get("id")
        if resp.status_code != 200 or not post_id:
            err = data.get("error", {})
            return {
                "status": "failed",
                "mode": "live",
                "http_status": resp.status_code,
                "error_code": str(err.get("code", "FB_PUBLISH_ERR")),
                "error_message": err.get("message", resp.text[:300]),
            }
        return {
            "status": "success",
            "mode": "live",
            "external_post_id": str(post_id),
            "http_status": resp.status_code,
            "response_excerpt": f"Published FB Page post {post_id}",
        }
    except requests.exceptions.RequestException as exc:
        return {
            "status": "failed",
            "mode": "live",
            "http_status": 0,
            "error_code": "NETWORK_ERROR",
            "error_message": str(exc),
        }
