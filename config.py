import base64
import datetime as dt
import hashlib
import ipaddress
import os
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography import x509
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

IS_VERCEL = bool(os.environ.get("VERCEL"))
DATABASE_URL = (
    os.environ.get("DATABASE_URL", "").strip()
    or os.environ.get("POSTGRES_URL", "").strip()
)
DB_PATH = (
    Path(os.environ["TRENDORA_DB_PATH"])
    if os.environ.get("TRENDORA_DB_PATH")
    else (Path("/tmp/trendora.db") if IS_VERCEL else (BASE_DIR / "trendora.db"))
)
LOCAL_KEY_PATH = Path("/tmp/.trendora.local.key") if IS_VERCEL else (BASE_DIR / ".trendora.local.key")

IST_TZ = ZoneInfo("Asia/Kolkata")
DEFAULT_IST_SLOTS = ["09:00", "12:00", "15:00", "18:00", "21:00"]
DEFAULT_DISCLOSURE = os.environ.get(
    "AMAZON_DISCLOSURE_TEXT",
    "As an Amazon Associate, we earn from qualifying purchases.",
)

META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v27.0")
META_GRAPH_BASE = f"https://graph.facebook.com/{META_GRAPH_VERSION}"
META_OAUTH_DIALOG = f"https://www.facebook.com/{META_GRAPH_VERSION}/dialog/oauth"

IG_OAUTH_AUTHORIZE = "https://api.instagram.com/oauth/authorize"
IG_OAUTH_TOKEN = "https://api.instagram.com/oauth/access_token"
IG_GRAPH_BASE = f"https://graph.instagram.com/{META_GRAPH_VERSION}"


def _load_or_create_local_secret() -> str:
    env_secret = os.environ.get("TRENDORA_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    if LOCAL_KEY_PATH.exists():
        stored = LOCAL_KEY_PATH.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    generated = secrets.token_hex(32)
    LOCAL_KEY_PATH.write_text(generated, encoding="utf-8")
    return generated


SECRET_KEY = _load_or_create_local_secret()


def _get_fernet() -> Fernet:
    raw_key = os.environ.get("TRENDORA_ENCRYPTION_KEY", "").strip()
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except Exception:
            pass
    derived = base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode("utf-8")).digest())
    return Fernet(derived)


def encrypt_token(plain: str) -> str:
    if not plain:
        return ""
    return _get_fernet().encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_token(cipher: str) -> str:
    if not cipher:
        return ""
    try:
        return _get_fernet().decrypt(cipher.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return ""


def get_base_url() -> str:
    explicit = os.environ.get("TRENDORA_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    vercel_host = (
        os.environ.get("VERCEL_PROJECT_PRODUCTION_URL", "").strip()
        or os.environ.get("VERCEL_URL", "").strip()
    )
    if vercel_host:
        return f"https://{vercel_host}".rstrip("/")
    return "https://127.0.0.1:5000" if is_https_enabled() else "http://127.0.0.1:5000"


def get_customer_app_url() -> str:
    explicit = os.environ.get("CUSTOMER_APP_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    return "https://trendoracustomerapp.vercel.app" if IS_VERCEL else "http://127.0.0.1:5001"


def is_https_enabled() -> bool:
    return os.environ.get("TRENDORA_HTTPS", "false").strip().lower() in ("1", "true", "yes")


def ensure_local_ssl_cert() -> tuple[Path, Path]:
    cert_dir = BASE_DIR / ".certs"
    cert_dir.mkdir(exist_ok=True)
    cert_path = cert_dir / "localhost.crt"
    key_path = cert_dir / "localhost.key"
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Trendora Local Dev"),
        ]
    )
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def integration_readiness() -> dict:
    """Return non-sensitive readiness flags and missing configuration keys."""
    gemini_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    meta_app = bool(os.environ.get("META_APP_ID", "").strip() and os.environ.get("META_APP_SECRET", "").strip())
    ig_app = bool(
        (os.environ.get("IG_APP_ID", "").strip() and os.environ.get("IG_APP_SECRET", "").strip())
        or meta_app
    )
    amazon_paapi = bool(
        os.environ.get("AMAZON_ACCESS_KEY", "").strip()
        and os.environ.get("AMAZON_SECRET_KEY", "").strip()
        and os.environ.get("AMAZON_PARTNER_TAG", "").strip()
    )
    return {
        "gemini": {
            "configured": gemini_key,
            "model": os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
            "required_env": ["GEMINI_API_KEY"],
        },
        "facebook": {
            "configured": meta_app,
            "api_version": META_GRAPH_VERSION,
            "redirect_uri": os.environ.get(
                "META_REDIRECT_URI", f"{get_base_url()}/api/social/facebook/callback"
            ),
            "required_env": ["META_APP_ID", "META_APP_SECRET"],
        },
        "instagram": {
            "configured": ig_app,
            "api_version": META_GRAPH_VERSION,
            "redirect_uri": os.environ.get(
                "IG_REDIRECT_URI", f"{get_base_url()}/api/social/instagram/callback"
            ),
            "required_env": ["IG_APP_ID", "IG_APP_SECRET"],
        },
        "amazon": {
            "configured": amazon_paapi,
            "marketplace": os.environ.get("AMAZON_MARKETPLACE", "www.amazon.in"),
            "required_env": ["AMAZON_ACCESS_KEY", "AMAZON_SECRET_KEY", "AMAZON_PARTNER_TAG"],
        },
    }
