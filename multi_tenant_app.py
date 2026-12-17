"""
Multi-Tenant DocSwallow Architecture
=====================================

Single Flask app, multiple isolated tenants.
Each tenant gets:
- Own SQLite database (tenant_<id>.db)
- Own storage directory (tenants/<id>/originals/)
- Own subdomain (tenant.docswallow.com) or path (/t/<id>/)
- Own API keys for programmatic access
"""

import hashlib
import html
import os
import tempfile
import time
import uuid
import json
import sqlite3
import shutil
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from functools import wraps
from typing import Optional

from flask import Flask, request, jsonify, g, session, redirect, url_for, send_file
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

# Optional imports (graceful degradation)
try:
    from apscheduler.schedulers.background import BackgroundScheduler
    APSCHEDULER_AVAILABLE = True
except ImportError:
    APSCHEDULER_AVAILABLE = False

try:
    import stripe
    STRIPE_AVAILABLE = True
except ImportError:
    STRIPE_AVAILABLE = False

# ============================================================
# CONFIG
# ============================================================
# Base directory - use env var or default to /data for Railway, /home/docswallow for local dev
BASE_DIR = Path(os.environ.get("DOCSWALLOW_BASE_DIR", "/data" if os.path.exists("/data") else "/home/docswallow"))
TENANTS_DIR = Path(os.environ.get("DOCSWALLOW_TENANTS_ROOT", str(BASE_DIR / "tenants")))
TENANTS_DIR.mkdir(parents=True, exist_ok=True)

TRIAL_DAYS = 14
INACTIVE_DAYS = 7  # Delete if no login for this many days after trial

# Stripe config (set via env vars)
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
STRIPE_PUBLISHABLE_KEY = os.environ.get("STRIPE_PUBLISHABLE_KEY")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET")
STRIPE_PRICE_FREE = os.environ.get("STRIPE_PRICE_FREE")  # $0/mo trial
STRIPE_PRICE_PRO = os.environ.get("STRIPE_PRICE_PRO")     # $9/mo
STRIPE_PRICE_TEAM = os.environ.get("STRIPE_PRICE_TEAM")   # $39/mo

if STRIPE_SECRET_KEY and STRIPE_AVAILABLE:
    stripe.api_key = STRIPE_SECRET_KEY

# Email config (set via env vars)
SMTP_HOST = os.environ.get("SMTP_HOST")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASS = os.environ.get("SMTP_PASS")
EMAIL_FROM = os.environ.get("EMAIL_FROM", "noreply@docswallow.com")
EMAIL_VERIFY_REQUIRED = os.environ.get("EMAIL_VERIFY_REQUIRED", "false").lower() == "true"
# Resend HTTP API key. Preferred over SMTP: many PaaS (incl. Railway) block
# or time out outbound SMTP ports, while HTTPS always works.
RESEND_API_KEY = os.environ.get("RESEND_API_KEY")

# ============================================================
# TENANT MODEL (stored in master DB)
# ============================================================
MASTER_DB = Path(os.environ.get("DOCSWALLOW_MASTER_DB", str(BASE_DIR / "master.db")))
MASTER_DB.parent.mkdir(parents=True, exist_ok=True)

PLAN_SEATS = {"free": 1, "pro": 1, "team": 5}
PLAN_STORAGE_MB = {"free": 500, "pro": 5000, "team": 25000}


def init_master_db():
    """Initialize master tenant registry"""
    conn = sqlite3.connect(MASTER_DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tenants (
            id TEXT PRIMARY KEY,
            email TEXT UNIQUE NOT NULL,
            subdomain TEXT UNIQUE,
            status TEXT DEFAULT 'trial',  -- trial, active, expired, suspended
            plan TEXT DEFAULT 'free',     -- free, pro, team
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            trial_ends_at TIMESTAMP,
            last_login_at TIMESTAMP,
            api_key TEXT UNIQUE,
            storage_limit_mb INTEGER DEFAULT 500,
            notes TEXT,
            email_verified INTEGER DEFAULT 0,
            verify_token TEXT,
            stripe_customer_id TEXT,
            password_hash TEXT,
            reset_token TEXT,
            reset_token_expires_at TIMESTAMP,
            pending_email TEXT,
            email_change_token TEXT
        )
    """)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tenants)")}
    for col_name, col_type in (
        ("password_hash", "TEXT"),
        ("reset_token", "TEXT"),
        ("reset_token_expires_at", "TIMESTAMP"),
        ("pending_email", "TEXT"),
        ("email_change_token", "TEXT"),
    ):
        if col_name not in cols:
            conn.execute(f"ALTER TABLE tenants ADD COLUMN {col_name} {col_type}")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_tenants_email ON tenants(email)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_tenants_subdomain ON tenants(subdomain)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_tenants_status ON tenants(status)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tenant_seats (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT,
            role TEXT DEFAULT 'member',
            status TEXT DEFAULT 'invited',
            invite_token TEXT,
            invite_expires_at TIMESTAMP,
            reset_token TEXT,
            reset_token_expires_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_seats_tenant ON tenant_seats(tenant_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_seats_email ON tenant_seats(email)
    """)
    conn.commit()
    conn.close()

# ============================================================
# EMAIL & STRIPE HELPERS
# ============================================================
def send_email(to: str, subject: str, body: str) -> bool:
    """Send email. Returns True on success.

    Uses the Resend HTTP API when RESEND_API_KEY is set (SMTP egress is
    blocked/times out on some PaaS, and Resend's edge returns Cloudflare
    1010 for urllib's default UA from datacenter IPs, so `requests` with a
    browser UA is used), otherwise falls back to SMTP.
    """
    if RESEND_API_KEY:
        payload = {
            "from": f"DocSwallow <{EMAIL_FROM}>",
            "to": [to],
            "subject": subject,
            "html": body,
        }
        headers = {
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
            ),
        }
        try:
            import requests

            resp = requests.post(
                "https://api.resend.com/emails", json=payload, headers=headers, timeout=15
            )
            if resp.status_code in (200, 201):
                return True
            print(f"[EMAIL] Resend API failed to {to}: HTTP {resp.status_code} {resp.text[:200]}")
            return False
        except Exception as e:
            print(f"[EMAIL] Resend API failed to {to}: {e}")
            return False
    if not all([SMTP_HOST, SMTP_USER, SMTP_PASS, EMAIL_FROM]):
        print(f"[EMAIL] SMTP not configured, would send to {to}: {subject}")
        return False
    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        
        msg = MIMEMultipart()
        msg['From'] = EMAIL_FROM
        msg['To'] = to
        msg['Subject'] = subject
        msg.attach(MIMEText(body, 'html'))
        
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return True
    except Exception as e:
        print(f"[EMAIL] Failed to send to {to}: {e}")
        return False

def send_verification_email(email: str, token: str, base_url: str) -> bool:
    """Send email verification link"""
    verify_url = f"{base_url}/verify-email?token={token}"
    subject = "Verify your DocSwallow account"
    body = f"""
    <html>
    <body style="font-family: system-ui, sans-serif; line-height: 1.6; color: #152934;">
        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <h1 style="color: #075f59;">DocSwallow</h1>
            <p>Welcome! Please verify your email address to activate your 14-day free trial.</p>
            <p><a href="{verify_url}" style="display: inline-block; background: #075f59; color: white; padding: 12px 24px; text-decoration: none; border-radius: 6px;">Verify Email</a></p>
            <p>Or copy this link: <br><small>{verify_url}</small></p>
            <p>This link expires in 24 hours.</p>
            <hr style="margin: 24px 0; border-color: #dce5e9;">
            <p style="font-size: 12px; color: #3e5766;">If you didn't sign up for DocSwallow, you can ignore this email.</p>
        </div>
    </body>
    </html>
    """
    return send_email(email, subject, body)

def send_password_reset_email(email: str, token: str, base_url: str) -> bool:
    """Send password reset link (valid 1 hour)"""
    reset_url = f"{base_url}/reset-password?token={token}"
    subject = "Reset your DocSwallow password"
    body = f"""
    <html>
    <body style="font-family: system-ui, sans-serif; line-height: 1.6; color: #152934;">
        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <h1 style="color: #075f59;">DocSwallow</h1>
            <p>We received a request to reset your password.</p>
            <p><a href="{reset_url}" style="display: inline-block; background: #075f59; color: white; padding: 12px 24px; text-decoration: none; border-radius: 6px;">Reset Password</a></p>
            <p>Or copy this link: <br><small>{reset_url}</small></p>
            <p>This link expires in 1 hour. If you didn't request a password reset, you can ignore this email.</p>
            <hr style="margin: 24px 0; border-color: #dce5e9;">
            <p style="font-size: 12px; color: #3e5766;">DocSwallow</p>
        </div>
    </body>
    </html>
    """
    return send_email(email, subject, body)

def send_team_invite_email(email: str, token: str, base_url: str, workspace: str) -> bool:
    """Send team invitation link (valid 7 days)"""
    accept_url = f"{base_url}/team/accept?token={token}"
    subject = "You've been invited to a DocSwallow workspace"
    body = f"""
    <html>
    <head><title>Team Invitation</title></head>
    <body>
        <h2>You're invited</h2>
        <p>You've been invited to join the DocSwallow workspace
        <strong>{html.escape(workspace)}</strong> as a team member.</p>
        <p><a href="{accept_url}">Accept invitation and set your password</a></p>
        <p>This link expires in 7 days. If you didn't expect this invitation,
        you can ignore this email.</p>
    </body>
    </html>
    """
    return send_email(email, subject, body)

def send_email_change_email(email: str, token: str, base_url: str) -> bool:
    """Send email-change confirmation link to the new address"""
    confirm_url = f"{base_url}/settings/change-email/confirm?token={token}"
    subject = "Confirm your new DocSwallow email"
    body = f"""
    <html>
    <head><title>Confirm Email Change</title></head>
    <body>
        <h2>Confirm your new email</h2>
        <p>A change of the contact email on your DocSwallow workspace was requested.
        Click below to confirm <strong>{html.escape(email)}</strong> as the new email.
        Your current email stays active until you confirm.</p>
        <p><a href="{confirm_url}">Confirm new email</a></p>
        <p>If you didn't request this, ignore this email — nothing will change.</p>
    </body>
    </html>
    """
    return send_email(email, subject, body)

def create_stripe_customer(email: str, tenant_id: str) -> Optional[str]:
    """Create Stripe customer and return customer ID"""
    if not (STRIPE_AVAILABLE and STRIPE_SECRET_KEY):
        return None
    try:
        customer = stripe.Customer.create(
            email=email,
            metadata={"tenant_id": tenant_id}
        )
        return customer.id
    except Exception as e:
        print(f"[STRIPE] Failed to create customer: {e}")
        return None

def create_stripe_checkout_session(customer_id: str, price_id: str, success_url: str, cancel_url: str, tenant_id: str, plan: str = None) -> Optional[str]:
    """Create Stripe Checkout session and return session URL"""
    if not (STRIPE_AVAILABLE and STRIPE_SECRET_KEY):
        return None
    metadata = {'tenant_id': tenant_id}
    if plan:
        metadata['plan'] = plan
    try:
        session = stripe.checkout.Session.create(
            customer=customer_id,
            line_items=[{'price': price_id, 'quantity': 1}],
            mode='subscription',
            success_url=success_url,
            cancel_url=cancel_url,
            metadata=metadata
        )
        return session.url
    except Exception as e:
        print(f"[STRIPE] Failed to create checkout session: {e}")
        return None

# ============================================================
# PASSWORD HELPERS
# ============================================================
def _hash_password(password: str) -> str:
    """Hash with PBKDF2-HMAC-SHA256, format pbkdf2_sha256$iters$salt_hex$hash_hex."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)
    return f"pbkdf2_sha256$600000${salt.hex()}${dk.hex()}"

def _verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iters)
        )
        return secrets.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False

# ============================================================
# TENANT PROVISIONING
# ============================================================
def create_tenant(email: str, subdomain: str = None, plan: str = "free", base_url: str = "", password: str = None) -> dict:
    """Provision a new tenant with isolated DB and storage"""
    tenant_id = str(uuid.uuid4())[:8]  # Short ID: abc12345
    
    if subdomain is None:
        subdomain = f"tenant-{tenant_id}"
    
    # Create tenant directory structure
    tenant_dir = TENANTS_DIR / tenant_id
    storage_dir = tenant_dir / "originals"
    storage_dir.mkdir(parents=True, exist_ok=True)
    
    # Create tenant SQLite database
    db_path = tenant_dir / f"{tenant_id}.db"
    engine = create_engine(f"sqlite:///{db_path}")
    
    # Initialize DocSwallow schema
    from docswallow.models import init_db
    init_db(engine)
    
    # Create workspace and default collection
    with Session(engine) as sess:
        workspace_id = f"ws-{tenant_id}"
        sess.execute(text("""
            INSERT INTO docswallow_workspaces (id, name, owner, sensitivity, created_at)
            VALUES (:id, :name, :owner, 'internal', :created_at)
        """), {"id": workspace_id, "name": "My Workspace", "owner": email, "created_at": datetime.utcnow().isoformat()})
        sess.execute(text("""
            INSERT INTO docswallow_collections (id, workspace_id, name, purpose, sensitivity, created_at)
            VALUES (:id, :workspace_id, :name, '', 'internal', :created_at)
        """), {"id": f"default-{tenant_id}", "workspace_id": workspace_id, "name": "My Library", "created_at": datetime.utcnow().isoformat()})
        sess.commit()
    
    # Generate API key
    api_key = f"ds_{tenant_id}_{uuid.uuid4().hex[:24]}"
    
    # Calculate trial end
    trial_ends = datetime.utcnow() + timedelta(days=TRIAL_DAYS)
    
    # Email verification token
    verify_token = secrets.token_urlsafe(32) if EMAIL_VERIFY_REQUIRED else None
    email_verified = 0 if EMAIL_VERIFY_REQUIRED else 1
    
    # Create Stripe customer
    stripe_customer_id = create_stripe_customer(email, tenant_id)
    
    # Register in master DB
    password_hash = _hash_password(password) if password else None
    conn = sqlite3.connect(MASTER_DB)
    conn.execute("""
        INSERT INTO tenants (id, email, subdomain, status, plan, trial_ends_at, api_key, storage_limit_mb, email_verified, verify_token, stripe_customer_id, password_hash)
        VALUES (?, ?, ?, 'trial', ?, ?, ?, ?, ?, ?, ?, ?)
    """, (tenant_id, email, subdomain, plan, trial_ends.isoformat(), api_key,
          PLAN_STORAGE_MB.get(plan, 5000), email_verified, verify_token, stripe_customer_id, password_hash))
    conn.commit()
    conn.close()
    
    # Send verification email if required
    if EMAIL_VERIFY_REQUIRED and verify_token and base_url:
        send_verification_email(email, verify_token, base_url)
    
    return {
        "tenant_id": tenant_id,
        "email": email,
        "subdomain": subdomain,
        "status": "trial",
        "plan": plan,
        "trial_ends_at": trial_ends.isoformat(),
        "api_key": api_key,
        "login_url": f"https://{subdomain}.docswallow.com/login",
        "api_base": f"https://{subdomain}.docswallow.com/api",
        "storage_limit_mb": PLAN_STORAGE_MB.get(plan, 5000),
        "email_verified": email_verified,
        "stripe_customer_id": stripe_customer_id
    }

def get_tenant(tenant_id: str) -> Optional[dict]:
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def get_tenant_by_email(email: str) -> Optional[dict]:
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tenants WHERE email = ?", (email.lower(),)).fetchone()
    conn.close()
    return dict(row) if row else None

def get_tenant_by_subdomain(subdomain: str) -> Optional[dict]:
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tenants WHERE subdomain = ?", (subdomain,)).fetchone()
    conn.close()
    return dict(row) if row else None

def get_tenant_by_api_key(api_key: str) -> Optional[dict]:
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tenants WHERE api_key = ?", (api_key,)).fetchone()
    conn.close()
    return dict(row) if row else None

def plan_seat_limit(plan) -> int:
    return PLAN_SEATS.get(plan or "free", 1)

def get_seat_by_email(email: str) -> Optional[dict]:
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tenant_seats WHERE email = ?", (email.lower(),)).fetchone()
    conn.close()
    return dict(row) if row else None

def get_seat_by_id(seat_id: str) -> Optional[dict]:
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tenant_seats WHERE id = ?", (seat_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def list_seats(tenant_id: str) -> list:
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM tenant_seats WHERE tenant_id = ? ORDER BY created_at", (tenant_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def seat_count(tenant_id: str) -> int:
    conn = sqlite3.connect(MASTER_DB)
    count = conn.execute(
        "SELECT COUNT(*) FROM tenant_seats WHERE tenant_id = ?", (tenant_id,)
    ).fetchone()[0]
    conn.close()
    return count

def get_seat_by_invite_token(token: str) -> Optional[dict]:
    if not token:
        return None
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tenant_seats WHERE invite_token = ?", (token,)).fetchone()
    conn.close()
    if not row:
        return None
    seat = dict(row)
    if seat['status'] != 'invited':
        return None
    expires = seat.get('invite_expires_at')
    if not expires or datetime.utcnow() > datetime.fromisoformat(expires):
        return None
    return seat

def update_tenant_login(tenant_id: str):
    conn = sqlite3.connect(MASTER_DB)
    conn.execute("UPDATE tenants SET last_login_at = ? WHERE id = ?", 
                 (datetime.utcnow().isoformat(), tenant_id))
    conn.commit()
    conn.close()

def set_tenant_status(tenant_id: str, status: str):
    conn = sqlite3.connect(MASTER_DB)
    conn.execute("UPDATE tenants SET status = ? WHERE id = ?", (status, tenant_id))
    conn.commit()
    conn.close()

def delete_tenant(tenant_id: str, force: bool = False):
    """Delete tenant data (use with caution)"""
    tenant = get_tenant(tenant_id)
    if not tenant:
        return False
    
    if tenant['status'] == 'active' and not force:
        raise ValueError("Cannot delete active tenant without force=True")
    
    # Remove tenant directory
    tenant_dir = TENANTS_DIR / tenant_id
    if tenant_dir.exists():
        shutil.rmtree(tenant_dir)
    
    # Remove from master DB
    conn = sqlite3.connect(MASTER_DB)
    conn.execute("DELETE FROM tenant_seats WHERE tenant_id = ?", (tenant_id,))
    conn.execute("DELETE FROM tenants WHERE id = ?", (tenant_id,))
    conn.commit()
    conn.close()
    return True

# ============================================================
# TENANT MIDDLEWARE
# ============================================================
def get_tenant_db(tenant_id: str):
    """Get SQLAlchemy engine for tenant"""
    db_path = TENANTS_DIR / tenant_id / f"{tenant_id}.db"
    return create_engine(f"sqlite:///{db_path}")

def get_tenant_storage(tenant_id: str) -> Path:
    """Get tenant's storage directory"""
    return TENANTS_DIR / tenant_id / "originals"

def _tenant_build_service():
    """Build a DocSwallowService bound to the current tenant's DB and storage.

    Patched into docswallow.api_blueprint.build_service so the full document
    API operates tenant-scoped. Relies on g.tenant_id / g.tenant_db set by
    resolve_tenant(). Tenancy isolation comes from the per-tenant SQLite DB
    and storage root, not from actor checks (service RBAC is a placeholder).
    """
    from docswallow.config import DocSwallowConfig
    from docswallow.exceptions import ValidationError
    from docswallow.service import DocSwallowService
    from sqlalchemy.orm import Session as SASession

    tenant_id = g.tenant_id
    tenant_dir = TENANTS_DIR / tenant_id
    config = DocSwallowConfig(
        storage_root=str(tenant_dir),
        max_upload_bytes=int(os.environ.get("DOCSWALLOW_MAX_UPLOAD_BYTES", "10485760")),
        allowed_mime_types=frozenset({"text/plain", "text/markdown", "application/pdf"}),
        allowed_extensions=frozenset({"txt", "md", "pdf"}),
        database_url=f"sqlite:///{tenant_dir / f'{tenant_id}.db'}",
        scan_uploads=os.environ.get("DOCSWALLOW_SCAN_UPLOADS", "0") in ("1", "true"),
        default_retention_days=int(os.environ.get("DOCSWALLOW_DEFAULT_RETENTION_DAYS", "90")),
        inbox_path=str(tenant_dir / "inbox"),
    )
    sess = SASession(g.tenant_db)
    g.docswallow_session = sess
    service = DocSwallowService(config, sess)

    # Enforce the plan storage quota (storage_limit_mb) on ingest. The
    # tenant dir includes the tenant DB file; negligible at plan scale.
    _orig_ingest = service.ingest_upload

    def _ingest_with_quota(collection_id, source_path, filename, actor):
        try:
            limit_mb = int(g.tenant['storage_limit_mb'])
        except Exception:
            limit_mb = 500
        used = sum(p.stat().st_size for p in tenant_dir.rglob("*") if p.is_file())
        incoming = os.path.getsize(source_path)
        if used + incoming > limit_mb * 1024 * 1024:
            raise ValidationError(
                f"Storage quota exceeded ({limit_mb} MB plan limit). "
                "Upgrade your plan or delete documents."
            )
        return _orig_ingest(collection_id, source_path, filename, actor=actor)

    service.ingest_upload = _ingest_with_quota
    return service

# ============================================================
# TRIAL / CLEANUP JOBS
# ============================================================
def check_trials():
    """Expire trials that have ended"""
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row
    
    now = datetime.utcnow().isoformat()
    expired = conn.execute("""
        SELECT id, email FROM tenants 
        WHERE status = 'trial' AND trial_ends_at < ?
    """, (now,)).fetchall()
    
    for row in expired:
        set_tenant_status(row['id'], 'expired')
        print(f"Expired trial: {row['id']} ({row['email']})")
    
    conn.close()
    return len(expired)

def check_inactive():
    """Delete expired tenants past the grace period.

    Only tenants whose trial ended more than INACTIVE_DAYS ago are eligible,
    and only when also inactive (never logged in, or last login before the
    cutoff). Fresh trials must never match via NULL last_login_at.
    """
    conn = sqlite3.connect(MASTER_DB)
    conn.row_factory = sqlite3.Row

    cutoff = (datetime.utcnow() - timedelta(days=INACTIVE_DAYS)).isoformat()
    inactive = conn.execute("""
        SELECT id, email, last_login_at FROM tenants
        WHERE status = 'expired'
        AND trial_ends_at < ?
        AND (last_login_at IS NULL OR last_login_at < ?)
    """, (cutoff, cutoff)).fetchall()
    
    deleted = 0
    for row in inactive:
        try:
            delete_tenant(row['id'], force=True)
            print(f"Deleted inactive tenant: {row['id']} ({row['email']})")
            deleted += 1
        except Exception as e:
            print(f"Failed to delete {row['id']}: {e}")
    
    conn.close()
    return deleted

def cleanup_job():
    """Run all cleanup tasks"""
    print(f"[{datetime.utcnow()}] Running cleanup...")
    expired = check_trials()
    deleted = check_inactive()
    print(f"  Expired: {expired}, Deleted: {deleted}")

# ============================================================
# ADMIN AUTH
# ============================================================
def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"

# action -> (max attempts, window seconds). In-memory per process; with
# multiple gunicorn workers the effective limit scales by worker count,
# which is acceptable damping alongside PBKDF2 cost. Read dynamically so
# tests can shrink limits.
_RATE_LIMITS = {"login": (30, 60), "forgot-password": (10, 60), "signup": (10, 60)}
_RATE_BUCKETS = {}

def _rate_limited(action: str) -> bool:
    limit, window = _RATE_LIMITS[action]
    key = (action, _client_ip())
    now = time.time()
    hits = [t for t in _RATE_BUCKETS.get(key, []) if now - t < window]
    hits.append(now)
    _RATE_BUCKETS[key] = hits
    return len(hits) > limit

def _csrf_ok() -> bool:
    token = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    return bool(token and expected and secrets.compare_digest(token, expected))

def _is_owner_session() -> bool:
    """True when the signed-in session belongs to the workspace owner
    (as opposed to an invited team member seat)."""
    return not session.get('seat_id')

def _require_admin():
    """Gate platform admin routes behind DOCSWALLOW_ADMIN_TOKEN.

    Accepts `Authorization: Bearer <token>` or `X-Admin-Token: <token>`.
    Fails closed: 503 when no token is configured, 401 on mismatch.
    Returns None when authorized, else a Flask response.
    """
    expected = os.environ.get("DOCSWALLOW_ADMIN_TOKEN", "")
    if not expected:
        return jsonify({"error": "Admin token not configured"}), 503
    provided = ""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        provided = auth[7:].strip()
    if not provided:
        provided = request.headers.get("X-Admin-Token", "")
    if not provided or not secrets.compare_digest(provided, expected):
        return jsonify({"error": "Unauthorized"}), 401
    return None

def _stripe_obj_get(obj, key, default=None):
    """Mapping-style access that works for dicts and stripe.StripeObject."""
    try:
        value = obj[key]
    except Exception:
        return default
    return default if value is None else value

def _tenant_id_from_stripe_object(obj) -> Optional[str]:
    """Resolve tenant from a Stripe subscription/invoice object.

    Prefers metadata.tenant_id, falls back to lookup by Stripe customer ID
    (real subscription/invoice events reliably carry `customer`).
    """
    metadata = _stripe_obj_get(obj, 'metadata') or {}
    tenant_id = _stripe_obj_get(metadata, 'tenant_id')
    if tenant_id:
        return tenant_id
    customer_id = _stripe_obj_get(obj, 'customer')
    if customer_id:
        conn = sqlite3.connect(MASTER_DB)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id FROM tenants WHERE stripe_customer_id = ?", (customer_id,)
        ).fetchone()
        conn.close()
        if row:
            return row['id']
    return None

# ============================================================
# FLASK INTEGRATION
# ============================================================
def create_multi_tenant_app() -> Flask:
    if os.environ.get("FLASK_DEBUG", "false").lower() != "true" and not os.environ.get("SECRET_KEY"):
        raise RuntimeError(
            "SECRET_KEY env var is required (or set FLASK_DEBUG=true for local dev)"
        )
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("DOCSWALLOW_MAX_UPLOAD_BYTES", "52428800"))
    _debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get(
        "DOCSWALLOW_COOKIE_SECURE", "false" if _debug else "true"
    ).lower() == "true"

    # Railway terminates TLS at its edge; trust X-Forwarded-Proto so generated
    # URLs (sitemap, email links, Stripe return URLs) use https, not http.
    # Host/port are left alone: tenant resolution reads the Host header.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)

    @app.after_request
    def set_security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "; ".join([
                "default-src 'self'",
                "script-src 'self' 'unsafe-inline'",
                "style-src 'self' 'unsafe-inline'",
                "img-src 'self' data:",
                "connect-src 'self'",
                "object-src 'none'",
                "base-uri 'self'",
                "form-action 'self'",
                "frame-ancestors 'none'",
            ]),
        )
        if request.is_secure and not _debug:
            resp.headers.setdefault(
                "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
            )
        return resp

    init_master_db()
    
    # Tenant resolution middleware
    @app.before_request
    def resolve_tenant():
        # Skip for static files and health checks
        if request.path.startswith("/static") or request.path == "/health":
            return
        
        # Try to resolve tenant from subdomain
        host = request.headers.get("Host", "").split(":")[0]
        subdomain = host.split(".")[0] if "." in host else None
        
        # Or from path prefix /t/<tenant_id>/
        if not subdomain and request.path.startswith("/t/"):
            parts = request.path.split("/")
            if len(parts) > 2:
                subdomain = parts[2]
        
        # Or from session (for localhost testing)
        tenant = None
        session_tenant_id = session.get('tenant_id')
        if session_tenant_id:
            tenant = get_tenant(session_tenant_id)
        
        # Or from API key header
        api_key = request.headers.get("X-API-Key")
        
        if not tenant and api_key:
            tenant = get_tenant_by_api_key(api_key)
        elif not tenant and subdomain and subdomain not in ["www", "api", "admin", "docs"]:
            tenant = get_tenant_by_subdomain(subdomain)
        
        g.seat_id = None
        g.is_owner = False
        g.authenticated = False
        g.session_authenticated = False
        if tenant:
            g.tenant = tenant
            g.tenant_id = tenant['id']
            g.tenant_db = get_tenant_db(tenant['id'])
            g.tenant_storage = get_tenant_storage(tenant['id'])

            # Authentication: host/subdomain resolution only *identifies* the
            # workspace; it never authenticates the caller. Browser routes
            # require a session bound to this tenant (owner, or an active
            # team seat); /api/ routes may instead present the tenant API key.
            if api_key and tenant.get('api_key') and secrets.compare_digest(api_key, tenant['api_key']):
                g.authenticated = True
            if session.get('tenant_id') == tenant['id']:
                if session.get('seat_id'):
                    seat = get_seat_by_id(session['seat_id'])
                    if seat and seat['tenant_id'] == tenant['id'] and seat['status'] == 'active':
                        g.seat_id = seat['id']
                        g.authenticated = True
                        g.session_authenticated = True
                    else:
                        # Removed/expired seat: drop the stale tenancy session.
                        session.pop('seat_id', None)
                        session.pop('tenant_id', None)
                else:
                    g.authenticated = True
                    g.session_authenticated = True
            g.is_owner = bool(g.session_authenticated and not g.seat_id)

            # Populate session for the docswallow_api blueprint's permission
            # and CSRF checks. Only for /api/ paths; tenancy is enforced by
            # the per-tenant DB/storage in _tenant_build_service().
            if request.path.startswith("/api/") and g.authenticated:
                if g.seat_id:
                    seat = get_seat_by_id(g.seat_id)
                    session["user"] = seat['email'] if seat else tenant["email"]
                else:
                    session["user"] = tenant["email"]
                session["permissions"] = ["docswallow:read", "docswallow:write"]
                if "csrf_token" not in session:
                    session["csrf_token"] = secrets.token_urlsafe(32)
                if api_key:
                    api_tenant = get_tenant_by_api_key(api_key)
                    if api_tenant and api_tenant['id'] == tenant['id']:
                        # API key is a CSRF-immune credential (not ambient
                        # browser auth); satisfy the blueprint CSRF check.
                        request.environ["HTTP_X_CSRF_TOKEN"] = session["csrf_token"]
            
            # Check trial status
            if tenant['status'] == 'trial':
                trial_end = datetime.fromisoformat(tenant['trial_ends_at'])
                if datetime.utcnow() > trial_end:
                    set_tenant_status(tenant['id'], 'expired')
                    g.tenant['status'] = 'expired'

            # Expired/suspended tenants keep dashboard/upgrade access but
            # lose API access until they upgrade (webhook reactivates).
            if tenant['status'] in ('expired', 'suspended') and request.path.startswith("/api/"):
                return jsonify({"error": f"Account {tenant['status']}"}), 403
        else:
            # No tenant - show signup/landing
            g.tenant = None
    
    # Public routes (no tenant required)
    @app.errorhandler(404)
    def handle_404(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not Found"}), 404
        return "<h2>Not Found</h2><p>The page you requested doesn't exist. <a href=\"/\">← Home</a></p>", 404

    @app.errorhandler(500)
    def handle_500(e):
        print(f"[ERROR] {request.path}: {e}")
        if request.path.startswith("/api/"):
            return jsonify({"error": "Internal Server Error"}), 500
        return "<h2>Something went wrong</h2><p>An unexpected error occurred. Please try again shortly.</p>", 500

    @app.route("/.well-known/security.txt")
    def security_txt():
        body = """Contact: mailto:security@docswallow.com
Preferred-Languages: en
Canonical: https://docswallow.com/.well-known/security.txt
"""
        return body, 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.route("/robots.txt")
    def robots_txt():
        body = """User-agent: *
Allow: /
Disallow: /api/
Disallow: /admin/
Disallow: /dashboard
Disallow: /settings
Disallow: /search
Disallow: /verify-email
Disallow: /reset-password
Disallow: /forgot-password
Sitemap: https://docswallow.com/sitemap.xml
"""
        return body, 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.route("/sitemap.xml")
    def sitemap_xml():
        base = request.host_url.rstrip("/")
        urls = "".join(f"<url><loc>{base}{p}</loc></url>" for p in ("/", "/pricing", "/signup", "/login"))
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"{urls}</urlset>"
        )
        return body, 200, {"Content-Type": "application/xml; charset=utf-8"}

    @app.route("/")
    def landing():
        if g.tenant and g.session_authenticated:
            return redirect(url_for("dashboard"))
        return """
        <!doctype html>
        <html lang="en">
        <head>
          <meta charset="utf-8">
          <meta name="viewport" content="width=device-width, initial-scale=1">
          <title>DocSwallow — Document Ingestion Service</title>
          <style>
            :root { --teal: #00d4aa; --teal-dark: #00b894; --bg: #fafafa; --text: #1a1a2e; --card: #fff; --border: #e5e7eb; }
            * { box-sizing: border-box; margin: 0; padding: 0; }
            body { font-family: system-ui, sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; display: flex; flex-direction: column; }
            .hero { text-align: center; padding: 72px 20px 56px; background: linear-gradient(135deg, #f0fdf4 0%, #fff 100%); border-bottom: 1px solid var(--border); }
            .hero .logo { font-size: 64px; margin-bottom: 16px; display: block; }
            .hero h1 { font-size: 44px; margin-bottom: 14px; }
            .hero p { font-size: 18px; color: #6b7280; max-width: 640px; margin: 0 auto 26px; line-height: 1.6; }
            .btn { display: inline-block; padding: 12px 26px; border-radius: 8px; font-weight: 600; font-size: 16px; color: #fff; background: var(--teal-dark); text-decoration: none; margin: 0 6px; }
            .btn-secondary { background: #fff; color: var(--teal-dark); border: 1px solid var(--teal-dark); }
            .features { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 24px; padding: 48px 20px; max-width: 1100px; margin: 0 auto; width: 100%; }
            .feature { background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 32px; }
            .feature .icon { font-size: 32px; display: block; margin-bottom: 12px; }
            .feature h3 { margin-bottom: 10px; }
            .feature p { color: #6b7280; line-height: 1.6; }
            .footer { margin-top: auto; text-align: center; padding: 28px 20px; color: #9ca3af; font-size: 14px; border-top: 1px solid var(--border); }
          </style>
        </head>
        <body>
          <section class="hero">
            <span class="logo">🐋</span>
            <h1>DocSwallow</h1>
            <p>Document ingestion, search, and review — hosted for you. Upload PDFs and documents, search with page-level citations, organize into collections, and integrate with a simple REST API.</p>
            <a class="btn" href="/signup">Start Free Trial</a>
            <a class="btn btn-secondary" href="/pricing">View Pricing</a>
          </section>
          <section class="features">
            <div class="feature">
              <span class="icon">📄</span>
              <h3>PDF Import &amp; Search</h3>
              <p>Upload PDFs with automatic text extraction and full-text passage search with page-level citations.</p>
            </div>
            <div class="feature">
              <span class="icon">📁</span>
              <h3>Collections &amp; Review</h3>
              <p>Organize documents into collections and track review decisions across your library.</p>
            </div>
            <div class="feature">
              <span class="icon">🔒</span>
              <h3>Isolated Tenancy</h3>
              <p>Every workspace gets its own database, storage, subdomain, and API key. Your documents stay yours.</p>
            </div>
            <div class="feature">
              <span class="icon">⚙️</span>
              <h3>REST API</h3>
              <p>Programmatic access with your personal API key: upload, list, search, review, and export.</p>
            </div>
          </section>
          <footer class="footer">DocSwallow — Start free, upgrade when you need more storage.</footer>
        </body>
        </html>
        """

    @app.route("/pricing")
    def pricing():
        if g.tenant:
            return redirect(url_for("dashboard"))
        return """
        <h1>DocSwallow Pricing</h1>
        <div>
            <h2>Free</h2>
            <p>$0/mo — 14-day trial, then free tier</p>
            <ul>
                <li>500 MB storage</li>
                <li>1 seat</li>
                <li>PDF, TXT and Markdown upload</li>
                <li>Search with page-level citations</li>
            </ul>
            <p><a href="/signup">Start Free Trial</a></p>
        </div>
        <div>
            <h2>Pro</h2>
            <p>$9/mo</p>
            <ul>
                <li>5 GB storage</li>
                <li>1 seat</li>
                <li>API access with personal API key</li>
                <li>Everything in Free</li>
            </ul>
            <p><a href="/signup">Start Free Trial</a></p>
        </div>
        <div>
            <h2>Team</h2>
            <p>$39/mo</p>
            <ul>
                <li>5 seats, 25 GB shared storage</li>
                <li>Shared collections</li>
                <li>Admin controls</li>
                <li>Everything in Pro</li>
            </ul>
            <p><a href="/signup">Start Free Trial</a></p>
        </div>
        <p><a href="/">← Back to home</a></p>
        """
    
    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if request.method == "POST":
            if _rate_limited("signup"):
                return "Too many attempts. Please try again in a minute.", 429
            email = request.form.get("email", "").strip().lower()
            subdomain = request.form.get("subdomain", "").strip().lower()
            plan = request.form.get("plan", "free")
            password = request.form.get("password", "")

            if not email or "@" not in email:
                return "Invalid email", 400
            if len(password) < 8:
                return "Password must be at least 8 characters", 400
            
            # Check if email exists
            conn = sqlite3.connect(MASTER_DB)
            existing = conn.execute("SELECT id FROM tenants WHERE email = ?", (email,)).fetchone()
            conn.close()
            if existing:
                return "Email already registered", 400
            if get_seat_by_email(email):
                return "Email already registered", 400
            
            # Validate subdomain
            if subdomain:
                import re
                if not re.match(r'^[a-z0-9-]+$', subdomain) or len(subdomain) > 30:
                    return "Subdomain must be lowercase letters, numbers, hyphens (max 30)", 400
                
                conn = sqlite3.connect(MASTER_DB)
                existing = conn.execute("SELECT id FROM tenants WHERE subdomain = ?", (subdomain,)).fetchone()
                conn.close()
                if existing:
                    return "Subdomain taken", 400
            
            # Create tenant
            try:
                base_url = request.url_root.rstrip('/')
                tenant = create_tenant(email, subdomain, plan, base_url, password=password)
            except Exception as e:
                return f"Provisioning failed: {e}", 500
            
            if EMAIL_VERIFY_REQUIRED:
                return """
                <h2>Check Your Email</h2>
                <p>We've sent a verification link to <strong>{}</strong>.</p>
                <p>Click the link in the email to activate your 14-day free trial.</p>
                <p><a href="/">← Back to home</a></p>
                """.format(email)
            
            # Log them in
            session['tenant_id'] = tenant['tenant_id']
            session.setdefault('csrf_token', secrets.token_urlsafe(32))
            return redirect(url_for("dashboard"))
        
        return """
        <h2>Start Free Trial</h2>
        <form method="POST">
            <p><input name="email" type="email" placeholder="Email" required></p>
            <p><input name="password" type="password" placeholder="Password (min 8 characters)" required minlength="8" autocomplete="new-password"></p>
            <p><input name="subdomain" placeholder="subdomain (optional)" pattern="[a-z0-9-]+"></p>
            <p><select name="plan">
                <option value="free">Free (14-day trial, 500MB)</option>
                <option value="pro">Pro ($9/mo, 5GB)</option>
                <option value="team">Team ($39/mo, 5 seats)</option>
            </select></p>
            <button type="submit">Create Account</button>
        </form>
        """
    
    @app.route("/verify-email")
    def verify_email():
        token = request.args.get("token", "")
        if not token:
            return "Invalid verification link", 400
        
        conn = sqlite3.connect(MASTER_DB)
        conn.row_factory = sqlite3.Row
        tenant = conn.execute("SELECT * FROM tenants WHERE verify_token = ?", (token,)).fetchone()
        
        if not tenant:
            conn.close()
            return "Invalid or expired verification link", 400
        
        # Check token age (24 hours)
        from datetime import datetime, timedelta
        created = datetime.fromisoformat(tenant['created_at'].replace('Z', '+00:00'))
        if datetime.utcnow() - created > timedelta(hours=24):
            conn.close()
            return "Verification link expired. Please sign up again.", 400
        
        # Verify email
        conn.execute("UPDATE tenants SET email_verified = 1, verify_token = NULL WHERE id = ?", (tenant['id'],))
        conn.commit()
        conn.close()
        
        return """
        <h2>Email Verified!</h2>
        <p>Your account is now active. You can <a href="/login">sign in</a> to start your 14-day free trial.</p>
        """
    
    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        if request.method == "POST":
            if _rate_limited("forgot-password"):
                return "Too many attempts. Please try again in a minute.", 429
            email = request.form.get("email", "").strip().lower()
            tenant = get_tenant_by_email(email) if email else None
            seat = get_seat_by_email(email) if (email and not tenant) else None
            if tenant:
                token = secrets.token_urlsafe(32)
                expires = (datetime.utcnow() + timedelta(hours=1)).isoformat()
                conn = sqlite3.connect(MASTER_DB)
                conn.execute(
                    "UPDATE tenants SET reset_token = ?, reset_token_expires_at = ? WHERE id = ?",
                    (token, expires, tenant['id']),
                )
                conn.commit()
                conn.close()
                base_url = request.url_root.rstrip('/')
                send_password_reset_email(email, token, base_url)
            elif seat and seat['status'] == 'active':
                token = secrets.token_urlsafe(32)
                expires = (datetime.utcnow() + timedelta(hours=1)).isoformat()
                conn = sqlite3.connect(MASTER_DB)
                conn.execute(
                    "UPDATE tenant_seats SET reset_token = ?, reset_token_expires_at = ? WHERE id = ?",
                    (token, expires, seat['id']),
                )
                conn.commit()
                conn.close()
                base_url = request.url_root.rstrip('/')
                send_password_reset_email(email, token, base_url)
            # Generic response either way (no account enumeration)
            return """
            <h2>Check Your Email</h2>
            <p>If an account exists for that email, a password reset link is on its way.</p>
            <p><a href="/login">← Back to sign in</a></p>
            """
        return """
        <h2>Forgot Password</h2>
        <form method="POST">
            <p><input name="email" type="email" placeholder="Email" required></p>
            <button type="submit">Send Reset Link</button>
        </form>
        <p><a href="/login">← Back to sign in</a></p>
        """

    @app.route("/reset-password", methods=["GET", "POST"])
    def reset_password():
        token = request.args.get("token", "") or request.form.get("token", "")
        if not token:
            return "Invalid reset link", 400
        tenant = None
        seat = None
        conn = sqlite3.connect(MASTER_DB)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tenants WHERE reset_token = ?", (token,)).fetchone()
        if row:
            cand = dict(row)
            exp = cand.get('reset_token_expires_at')
            if exp and datetime.utcnow() <= datetime.fromisoformat(exp):
                tenant = cand
        if tenant is None:
            srow = conn.execute("SELECT * FROM tenant_seats WHERE reset_token = ?", (token,)).fetchone()
            if srow:
                cand = dict(srow)
                exp = cand.get('reset_token_expires_at')
                if exp and datetime.utcnow() <= datetime.fromisoformat(exp):
                    seat = cand
        conn.close()
        if tenant is None and seat is None:
            return "Invalid or expired reset link. Please request a new one.", 400

        if request.method == "POST":
            password = request.form.get("password", "")
            confirm = request.form.get("confirm", "")
            error = None
            if len(password) < 8:
                error = "Password must be at least 8 characters."
            elif password != confirm:
                error = "Passwords do not match."
            if error:
                return f"""
                <h2>Reset Password</h2>
                <p>{error}</p>
                <form method="POST">
                    <input type="hidden" name="token" value="{token}">
                    <p><input name="password" type="password" placeholder="New password" required minlength="8" autocomplete="new-password"></p>
                    <p><input name="confirm" type="password" placeholder="Confirm new password" required autocomplete="new-password"></p>
                    <button type="submit">Reset Password</button>
                </form>
                """, 400
            conn = sqlite3.connect(MASTER_DB)
            if seat:
                conn.execute(
                    "UPDATE tenant_seats SET password_hash = ?, reset_token = NULL, reset_token_expires_at = NULL WHERE id = ?",
                    (_hash_password(password), seat['id']),
                )
            else:
                conn.execute(
                    "UPDATE tenants SET password_hash = ?, reset_token = NULL, reset_token_expires_at = NULL, email_verified = 1 WHERE id = ?",
                    (_hash_password(password), tenant['id']),
                )
            conn.commit()
            conn.close()
            return """
            <h2>Password Reset</h2>
            <p>Your password has been reset. You can <a href="/login">sign in</a> now.</p>
            """

        return f"""
        <h2>Reset Password</h2>
        <form method="POST">
            <input type="hidden" name="token" value="{token}">
            <p><input name="password" type="password" placeholder="New password" required minlength="8" autocomplete="new-password"></p>
            <p><input name="confirm" type="password" placeholder="Confirm new password" required autocomplete="new-password"></p>
            <button type="submit">Reset Password</button>
        </form>
        """

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if _rate_limited("login"):
                return "Too many attempts. Please try again in a minute.", 429
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            # Resolve tenant by email (works on any host, incl. railway.app);
            # fall back to host-resolved tenant when email omitted but matches.
            tenant = get_tenant_by_email(email) if email else None
            if tenant is None and g.tenant and email and g.tenant['email'] == email:
                tenant = g.tenant
            seat = None
            if tenant is None and email:
                candidate = get_seat_by_email(email)
                if candidate and candidate['status'] == 'active':
                    owner_tenant = get_tenant(candidate['tenant_id'])
                    if owner_tenant:
                        seat = candidate
                        tenant = owner_tenant
            if tenant is None and not email and g.tenant:
                tenant = g.tenant

            if seat:
                stored_hash = seat.get('password_hash') or ""
                credentials_ok = bool(stored_hash and _verify_password(password, stored_hash))
            else:
                stored_hash = tenant.get('password_hash') if tenant else None
                credentials_ok = bool(tenant and stored_hash and _verify_password(password, stored_hash))
            if not credentials_ok:
                return """
                <h2>Sign In</h2>
                <p>Invalid email or password.</p>
                <form method="POST">
                    <p><input name="email" type="email" placeholder="Email" required></p>
                    <p><input name="password" type="password" placeholder="Password" required></p>
                    <button type="submit">Sign In</button>
                </form>
                """, 401

            # Check email verification (after credentials, to avoid leaking
            # account state to unauthenticated callers)
            if EMAIL_VERIFY_REQUIRED and not seat and not tenant.get('email_verified'):
                return """
                <h2>Email Not Verified</h2>
                <p>Please check your email and click the verification link before signing in.</p>
                <p><a href="/">← Back</a></p>
                """, 403

            session.clear()
            session['tenant_id'] = tenant['id']
            session['user'] = tenant['email']
            if seat:
                session['seat_id'] = seat['id']
            session['csrf_token'] = secrets.token_urlsafe(32)
            session.permanent = True
            update_tenant_login(tenant['id'])
            return redirect(url_for("dashboard"))
        
        prefilled = g.tenant['email'] if g.tenant else ""
        heading = (
            f"Login to {g.tenant['subdomain']}.docswallow.com" if g.tenant else "Sign In"
        )
        return f"""
        <h2>{heading}</h2>
        <form method="POST">
            <p><input name="email" type="email" placeholder="Email" value="{prefilled}" required></p>
            <p><input name="password" type="password" placeholder="Password" required autocomplete="current-password"></p>
            <button type="submit">Sign In</button>
        </form>
        <p><a href="/">← Back</a> | <a href="/signup">Create account</a> | <a href="/forgot-password">Forgot password?</a></p>
        """
    
    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("landing"))
    
    # Protected routes (require tenant)
    def require_tenant(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not g.tenant:
                return redirect(url_for("signup"))
            if not g.session_authenticated:
                return redirect(url_for("login"))
            # Upgrade/billing/account-deletion stay reachable for
            # expired/suspended tenants so they can pay to reactivate,
            # manage their subscription, or delete their account.
            if request.path.startswith("/upgrade") or request.path in (
                "/settings/billing-portal",
                "/settings/delete-account",
            ):
                return f(*args, **kwargs)
            if g.tenant['status'] in ['expired', 'suspended']:
                return f"""
                <h2>Account {g.tenant['status'].title()}</h2>
                <p>Your trial has ended. <a href="/upgrade">Upgrade to continue</a>.</p>
                <p>Data retained for {INACTIVE_DAYS} days.</p>
                """, 403
            return f(*args, **kwargs)
        return wrapped
    
    @app.route("/dashboard")
    @require_tenant
    def dashboard():
        tenant = g.tenant
        
        # Get stats from tenant DB
        with Session(g.tenant_db) as sess:
            doc_count = sess.execute(text("SELECT COUNT(*) FROM docswallow_documents")).scalar() or 0
            coll_count = sess.execute(text("SELECT COUNT(*) FROM docswallow_collections")).scalar() or 0
            recent_docs = sess.execute(text(
                "SELECT title, lifecycle_status FROM docswallow_documents ORDER BY created_at DESC LIMIT 10"
            )).fetchall()

            # Storage usage
            storage_bytes = sum(f.stat().st_size for f in g.tenant_storage.rglob("*") if f.is_file())
            storage_mb = storage_bytes / (1024 * 1024)

        days_left = 0
        if tenant['status'] == 'trial':
            trial_end = datetime.fromisoformat(tenant['trial_ends_at'])
            days_left = max(0, (trial_end - datetime.utcnow()).days)

        session.setdefault('csrf_token', secrets.token_urlsafe(32))
        if recent_docs:
            docs_html = "".join(
                f"<li>{html.escape(str(d[0]))} <em>({html.escape(str(d[1]))})</em></li>"
                for d in recent_docs
            )
        else:
            docs_html = "<li>No documents yet. Upload your first document above.</li>"
        notice = ""
        if request.args.get("uploaded"):
            notice = f"<p>Uploaded: {html.escape(request.args['uploaded'])}</p>"
        elif request.args.get("error"):
            notice = f"<p>Upload failed: {html.escape(request.args['error'])}</p>"

        if _is_owner_session():
            api_key_block = f"""
        <h3>API Key</h3>
        <code>{tenant['api_key']}</code>
        <p>Use header: <code>X-API-Key: {tenant['api_key']}</code></p>
        """
        else:
            api_key_block = "<p>The workspace API key is visible to the workspace owner only.</p>"

        return f"""
        <h1>{tenant['subdomain']}.docswallow.com</h1>
        <p>Plan: {tenant['plan']} | Status: {tenant['status']}
           {'| Trial: ' + str(days_left) + ' days left' if days_left else ''}</p>
        <p>Documents: {doc_count} | Collections: {coll_count} | Storage: {storage_mb:.1f} MB / {tenant['storage_limit_mb']} MB</p>
        <p><a href="/api/documents">API Docs</a> | <a href="/search">Search</a> | <a href="/team">Team</a> | <a href="/settings">Settings</a> | <a href="/logout">Logout</a></p>
        <hr>
        {notice}
        <h3>Upload Document</h3>
        <form method="POST" action="/upload" enctype="multipart/form-data">
            <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
            <p><input type="file" name="file" required accept=".pdf,.txt,.md"></p>
            <p><button type="submit">Upload</button></p>
        </form>
        <h3>Recent Documents</h3>
        <ul>{docs_html}</ul>
        <hr>
        {api_key_block}
        """

    @app.route("/upload", methods=["POST"])
    @require_tenant
    def dashboard_upload():
        from docswallow.exceptions import AuthorizationError, NotFoundError, StorageError, ValidationError

        token = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not token or not expected or not secrets.compare_digest(token, expected):
            return "Invalid CSRF token", 400
        upload = request.files.get("file")
        if not upload or not upload.filename:
            return redirect(url_for("dashboard", error="No file selected."))

        service = _tenant_build_service()
        tmp_path = None
        try:
            collections = service.list_collections(None, g.tenant['email'])
            if not collections:
                return redirect(url_for("dashboard", error="No collection available."))
            collection_id = collections[0]["id"]
            filename = upload.filename
            with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(filename)[1]) as tmp:
                upload.save(tmp.name)
                tmp_path = tmp.name
            service.ingest_upload(collection_id, tmp_path, filename, actor=g.tenant['email'])
            title = filename.rsplit(".", 1)[0] if "." in filename else filename
            return redirect(url_for("dashboard", uploaded=title))
        except (NotFoundError, ValidationError, StorageError, AuthorizationError) as exc:
            return redirect(url_for("dashboard", error=str(exc)))
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            service.session.close()
    
    @app.route("/search")
    @require_tenant
    def search_page():
        q = request.args.get("q", "").strip()
        results_html = ""
        if q:
            service = _tenant_build_service()
            try:
                with Session(g.tenant_db) as sess:
                    coll_ids = [
                        r[0] for r in sess.execute(
                            text("SELECT id FROM docswallow_collections WHERE workspace_id = :ws"),
                            {"ws": f"ws-{g.tenant_id}"},
                        ).fetchall()
                    ]
                items = []
                for cid in coll_ids:
                    try:
                        items.extend(
                            service.search(q, f"ws-{g.tenant_id}", cid, g.tenant['email'], limit=5)
                        )
                    except Exception:
                        continue
                if items:
                    results_html = "<ul>" + "".join(
                        f"<li><strong>{html.escape(str(r['title']))}</strong> "
                        f"({html.escape(str(r['citation']))})<br>{html.escape(str(r['excerpt']))}</li>"
                        for r in items
                    ) + "</ul>"
                else:
                    results_html = "<p>No results found.</p>"
            finally:
                service.session.close()
        return f"""
        <h2>Search Documents</h2>
        <form method="GET" action="/search">
            <p><input name="q" type="text" placeholder="Search text..." value="{html.escape(q)}" required></p>
            <button type="submit">Search</button>
        </form>
        {results_html}
        <p><a href="/dashboard">← Dashboard</a></p>
        """

    @app.route("/settings")
    @require_tenant
    def settings():
        tenant = g.tenant
        session.setdefault('csrf_token', secrets.token_urlsafe(32))
        notice = ""
        if request.args.get("rotated"):
            notice = "<p>API key rotated. Your old key no longer works; copy the new key from the dashboard.</p>"
        elif request.args.get("changed"):
            notice = "<p>Password changed.</p>"
        elif request.args.get("email_change"):
            notice = "<p>Confirmation email sent to the new address. Your current email stays active until you confirm.</p>"
        elif request.args.get("error"):
            notice = f"<p>{html.escape(request.args['error'])}</p>"
        owner = _is_owner_session()
        billing_form = ""
        if owner and tenant.get('stripe_customer_id'):
            billing_form = f"""
            <h3>Billing</h3>
            <p>Manage your subscription, payment method, and invoices in the Stripe billing portal.</p>
            <form method="POST" action="/settings/billing-portal">
                <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
                <button type="submit">Manage Billing</button>
            </form>
            """
        rotate_block = f"""
        <h3>API Key</h3>
        <p>Rotating invalidates your current key immediately.</p>
        <form method="POST" action="/settings/rotate-api-key">
            <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
            <button type="submit">Rotate API Key</button>
        </form>
        """ if owner else "<p>API-key rotation is restricted to the workspace owner.</p>"
        delete_block = f"""
        <h3>Delete Account</h3>
        <p>This permanently deletes your workspace, all documents, and your API key. This cannot be undone.</p>
        <form method="POST" action="/settings/delete-account" onsubmit="return confirm('Delete your DocSwallow account and all documents permanently?');">
            <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
            <p><input name="password" type="password" placeholder="Confirm your password" required autocomplete="current-password"></p>
            <button type="submit">Delete Account</button>
        </form>
        """ if owner else ""
        export_block = f"""
        <h3>Download Your Data</h3>
        <p>Exports all your original document files, the workspace database, and a manifest as a ZIP archive.</p>
        <form method="POST" action="/settings/export-data">
            <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
            <button type="submit">Download ZIP</button>
        </form>
        """ if owner else ""
        email_change_block = f"""
        <h3>Change Email</h3>
        <p>We will send a confirmation link to the new address. Your current email stays active until you confirm.</p>
        <form method="POST" action="/settings/change-email">
            <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
            <p><input name="new_email" type="email" placeholder="New email" required></p>
            <p><input name="current_password" type="password" placeholder="Current password" required autocomplete="current-password"></p>
            <button type="submit">Change Email</button>
        </form>
        """ if owner else ""
        member_note = "" if owner else "<p>You are signed in as a team member. Billing, plan changes, API-key rotation, and account deletion are restricted to the workspace owner.</p>"
        upgrade_link = '<a href="/upgrade">Upgrade Plan</a> | ' if owner else ""
        return f"""
        <h2>Settings for {tenant['subdomain']}</h2>
        <p>Plan: {tenant['plan']} | Status: {tenant['status']}</p>
        <p>{upgrade_link}<a href="/dashboard">← Dashboard</a> | <a href="/team">Team</a></p>
        {notice}
        {member_note}
        {rotate_block}
        <h3>Change Password</h3>
        <form method="POST" action="/settings/change-password">
            <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
            <p><input name="current_password" type="password" placeholder="Current password" required autocomplete="current-password"></p>
            <p><input name="new_password" type="password" placeholder="New password (min 8 characters)" required minlength="8" autocomplete="new-password"></p>
            <button type="submit">Change Password</button>
        </form>
        {billing_form}
        {export_block}
        {email_change_block}
        {delete_block}
        """

    @app.route("/settings/rotate-api-key", methods=["POST"])
    @require_tenant
    def rotate_api_key():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("settings", error="Only the workspace owner can rotate the API key."))
        new_key = f"ds_{g.tenant_id}_{secrets.token_hex(12)}"
        conn = sqlite3.connect(MASTER_DB)
        conn.execute("UPDATE tenants SET api_key = ? WHERE id = ?", (new_key, g.tenant_id))
        conn.commit()
        conn.close()
        return redirect(url_for("settings", rotated="1"))

    @app.route("/settings/change-password", methods=["POST"])
    @require_tenant
    def change_password():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        current = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        seat_id = session.get('seat_id')
        if seat_id:
            seat = get_seat_by_id(seat_id)
            stored = (seat.get('password_hash') or "") if seat else ""
            if not seat or not _verify_password(current, stored):
                return redirect(url_for("settings", error="Current password is incorrect."))
            if len(new_password) < 8:
                return redirect(url_for("settings", error="New password must be at least 8 characters."))
            conn = sqlite3.connect(MASTER_DB)
            conn.execute(
                "UPDATE tenant_seats SET password_hash = ? WHERE id = ?",
                (_hash_password(new_password), seat_id),
            )
            conn.commit()
            conn.close()
            return redirect(url_for("settings", changed="1"))
        stored = g.tenant.get('password_hash') or ""
        if not _verify_password(current, stored):
            return redirect(url_for("settings", error="Current password is incorrect."))
        if len(new_password) < 8:
            return redirect(url_for("settings", error="New password must be at least 8 characters."))
        conn = sqlite3.connect(MASTER_DB)
        conn.execute(
            "UPDATE tenants SET password_hash = ? WHERE id = ?",
            (_hash_password(new_password), g.tenant_id),
        )
        conn.commit()
        conn.close()
        return redirect(url_for("settings", changed="1"))
    
    @app.route("/settings/billing-portal", methods=["POST"])
    @require_tenant
    def billing_portal():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("settings", error="Only the workspace owner can manage billing."))
        customer_id = g.tenant.get('stripe_customer_id')
        if not (STRIPE_AVAILABLE and STRIPE_SECRET_KEY and customer_id):
            return redirect(url_for("settings", error="No billing account found. Upgrade a plan first."))
        try:
            portal_session = stripe.billing_portal.Session.create(
                customer=customer_id,
                return_url=url_for("settings", _external=True),
            )
            return redirect(portal_session.url)
        except Exception as e:
            print(f"[STRIPE] Billing portal failed for tenant {g.tenant_id}: {e}")
            return redirect(url_for("settings", error="Billing portal is not available right now."))

    @app.route("/settings/delete-account", methods=["POST"])
    @require_tenant
    def delete_account():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("settings", error="Only the workspace owner can delete the account."))
        password = request.form.get("password", "")
        stored = g.tenant.get('password_hash') or ""
        if not _verify_password(password, stored):
            return redirect(url_for("settings", error="Password is incorrect. Account not deleted."))
        customer_id = g.tenant.get('stripe_customer_id')
        if customer_id and STRIPE_AVAILABLE and STRIPE_SECRET_KEY:
            try:
                stripe.Customer.delete(customer_id)
            except Exception as e:
                print(f"[STRIPE] Failed to delete customer {customer_id} on account deletion: {e}")
        tenant_id = g.tenant_id
        session.clear()
        delete_tenant(tenant_id, force=True)
        return redirect(url_for("landing"))

    @app.route("/settings/change-email", methods=["POST"])
    @require_tenant
    def change_email():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("settings", error="Only the workspace owner can change the account email."))
        new_email = request.form.get("new_email", "").strip().lower()
        current = request.form.get("current_password", "")
        if not new_email or "@" not in new_email:
            return redirect(url_for("settings", error="Enter a valid new email address."))
        if new_email == g.tenant['email']:
            return redirect(url_for("settings", error="That is already your current email."))
        if not _verify_password(current, g.tenant.get('password_hash') or ""):
            return redirect(url_for("settings", error="Current password is incorrect."))
        if get_tenant_by_email(new_email) or get_seat_by_email(new_email):
            return redirect(url_for("settings", error="That email is already registered."))
        token = secrets.token_urlsafe(32)
        conn = sqlite3.connect(MASTER_DB)
        conn.execute(
            "UPDATE tenants SET pending_email = ?, email_change_token = ? WHERE id = ?",
            (new_email, token, g.tenant_id),
        )
        conn.commit()
        conn.close()
        send_email_change_email(new_email, token, request.url_root.rstrip('/'))
        return redirect(url_for("settings", email_change="1"))

    @app.route("/settings/change-email/confirm")
    def change_email_confirm():
        token = request.args.get("token", "")
        if not token:
            return "Invalid confirmation link", 400
        conn = sqlite3.connect(MASTER_DB)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tenants WHERE email_change_token = ?", (token,)).fetchone()
        if not row:
            conn.close()
            return "Invalid or already-used confirmation link", 400
        tenant = dict(row)
        new_email = tenant.get('pending_email') or ""
        if not new_email or get_tenant_by_email(new_email) or get_seat_by_email(new_email):
            conn.close()
            return "That email is no longer available.", 400
        conn.execute(
            "UPDATE tenants SET email = ?, pending_email = NULL, email_change_token = NULL WHERE id = ?",
            (new_email, tenant['id']),
        )
        conn.commit()
        conn.close()
        if session.get('tenant_id') == tenant['id']:
            session['user'] = new_email
        return """
        <h2>Email Updated</h2>
        <p>Your account email is now <strong>{}</strong>. You can <a href="/login">sign in</a> with it.</p>
        """.format(html.escape(new_email))

    @app.route("/settings/export-data", methods=["POST"])
    @require_tenant
    def export_data():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("settings", error="Only the workspace owner can export workspace data."))
        import io as _io
        import zipfile

        tenant_dir = TENANTS_DIR / g.tenant_id
        docs = []
        try:
            with Session(g.tenant_db) as sess:
                rows = sess.execute(
                    text("SELECT id, title FROM docswallow_documents")
                ).fetchall()
                docs = [{"id": r[0], "title": r[1]} for r in rows]
        except Exception:
            docs = []
        manifest = {
            "tenant_id": g.tenant_id,
            "subdomain": g.tenant['subdomain'],
            "plan": g.tenant['plan'],
            "exported_at": datetime.utcnow().isoformat(),
            "documents": docs,
        }
        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
            originals = tenant_dir / "originals"
            if originals.exists():
                for p in originals.rglob("*"):
                    if p.is_file():
                        zf.write(p, f"originals/{p.relative_to(originals)}")
            db_path = tenant_dir / f"{g.tenant_id}.db"
            if db_path.exists():
                fd, tmp_name = tempfile.mkstemp(suffix=".db")
                os.close(fd)
                try:
                    src = sqlite3.connect(str(db_path))
                    dst = sqlite3.connect(tmp_name)
                    src.backup(dst)
                    dst.close()
                    src.close()
                    zf.write(tmp_name, f"{g.tenant_id}.db")
                finally:
                    os.unlink(tmp_name)
        buf.seek(0)
        return send_file(
            buf,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"docswallow-export-{g.tenant['subdomain']}.zip",
        )

    @app.route("/team")
    @require_tenant
    def team():
        tenant = g.tenant
        session.setdefault('csrf_token', secrets.token_urlsafe(32))
        notice = ""
        if request.args.get("invited"):
            notice = "<p>Invitation sent.</p>"
        elif request.args.get("removed"):
            notice = "<p>Team member removed.</p>"
        elif request.args.get("error"):
            notice = f"<p>{html.escape(request.args['error'])}</p>"
        seats = list_seats(g.tenant_id)
        used = 1 + len(seats)
        limit = plan_seat_limit(tenant['plan'])
        owner = _is_owner_session()
        rows = ""
        for s in seats:
            actions = ""
            if owner:
                if s['status'] == 'invited':
                    actions += (
                        '<form method="POST" action="/team/resend" style="display:inline">'
                        f'<input type="hidden" name="csrf_token" value="{session["csrf_token"]}">'
                        f'<input type="hidden" name="seat_id" value="{s["id"]}">'
                        '<button type="submit">Resend</button></form> '
                    )
                actions += (
                    '<form method="POST" action="/team/remove" style="display:inline">'
                    f'<input type="hidden" name="csrf_token" value="{session["csrf_token"]}">'
                    f'<input type="hidden" name="seat_id" value="{s["id"]}">'
                    '<button type="submit">Remove</button></form>'
                )
            rows += f"<li>{html.escape(s['email'])} — {html.escape(s['status'])} {actions}</li>"
        invite_form = ""
        if owner:
            invite_form = f"""
            <h3>Invite Team Member</h3>
            <form method="POST" action="/team/invite">
                <input type="hidden" name="csrf_token" value="{session['csrf_token']}">
                <p><input name="email" type="email" placeholder="Email" required></p>
                <button type="submit">Send Invitation</button>
            </form>
            """
        return f"""
        <h2>Team</h2>
        <p>Workspace owner: {html.escape(tenant['email'])}</p>
        <p>Seats used: {used} / {limit} (the owner counts as one seat)</p>
        {notice}
        <ul>{rows or "<li>No team members yet.</li>"}</ul>
        {invite_form}
        <p><a href="/dashboard">← Dashboard</a></p>
        """

    @app.route("/team/invite", methods=["POST"])
    @require_tenant
    def team_invite():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("team", error="Only the workspace owner can invite team members."))
        email = request.form.get("email", "").strip().lower()
        if not email or "@" not in email:
            return redirect(url_for("team", error="Enter a valid email address."))
        if email == g.tenant['email']:
            return redirect(url_for("team", error="That email is the workspace owner."))
        if get_seat_by_email(email) or get_tenant_by_email(email):
            return redirect(url_for("team", error="That email already has an account."))
        if 1 + seat_count(g.tenant_id) >= plan_seat_limit(g.tenant['plan']):
            return redirect(url_for("team", error="Seat limit reached for your plan. Upgrade to Team for 5 seats."))
        token = secrets.token_urlsafe(32)
        expires = (datetime.utcnow() + timedelta(days=7)).isoformat()
        conn = sqlite3.connect(MASTER_DB)
        conn.execute(
            "INSERT INTO tenant_seats (id, tenant_id, email, role, status, invite_token, invite_expires_at) "
            "VALUES (?, ?, ?, 'member', 'invited', ?, ?)",
            (uuid.uuid4().hex, g.tenant_id, email, token, expires),
        )
        conn.commit()
        conn.close()
        base_url = request.url_root.rstrip('/')
        send_team_invite_email(email, token, base_url, g.tenant['subdomain'])
        return redirect(url_for("team", invited="1"))

    @app.route("/team/remove", methods=["POST"])
    @require_tenant
    def team_remove():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("team", error="Only the workspace owner can remove team members."))
        seat_id = request.form.get("seat_id", "")
        conn = sqlite3.connect(MASTER_DB)
        conn.execute(
            "DELETE FROM tenant_seats WHERE id = ? AND tenant_id = ?",
            (seat_id, g.tenant_id),
        )
        conn.commit()
        conn.close()
        return redirect(url_for("team", removed="1"))

    @app.route("/team/resend", methods=["POST"])
    @require_tenant
    def team_resend():
        if not _csrf_ok():
            return "Invalid CSRF token", 400
        if not _is_owner_session():
            return redirect(url_for("team", error="Only the workspace owner can resend invitations."))
        seat_id = request.form.get("seat_id", "")
        seat = get_seat_by_id(seat_id)
        if not seat or seat['tenant_id'] != g.tenant_id or seat['status'] != 'invited':
            return redirect(url_for("team", error="That invitation is no longer pending."))
        token = secrets.token_urlsafe(32)
        expires = (datetime.utcnow() + timedelta(days=7)).isoformat()
        conn = sqlite3.connect(MASTER_DB)
        conn.execute(
            "UPDATE tenant_seats SET invite_token = ?, invite_expires_at = ? WHERE id = ?",
            (token, expires, seat_id),
        )
        conn.commit()
        conn.close()
        base_url = request.url_root.rstrip('/')
        send_team_invite_email(seat['email'], token, base_url, g.tenant['subdomain'])
        return redirect(url_for("team", invited="1"))

    @app.route("/team/accept", methods=["GET", "POST"])
    def team_accept():
        token = request.args.get("token", "") or request.form.get("token", "")
        if not token:
            return "Invalid invitation link", 400
        seat = get_seat_by_invite_token(token)
        if seat is None:
            return "Invalid or expired invitation. Ask the workspace owner to resend it.", 400

        def accept_form(error=""):
            err = f"<p>{html.escape(error)}</p>" if error else ""
            return f"""
            <h2>Join Workspace</h2>
            {err}
            <p>Set a password for <strong>{html.escape(seat['email'])}</strong> to join the team.</p>
            <form method="POST">
                <input type="hidden" name="token" value="{token}">
                <p><input name="password" type="password" placeholder="Password (min 8 characters)" required minlength="8" autocomplete="new-password"></p>
                <p><input name="confirm" type="password" placeholder="Confirm password" required autocomplete="new-password"></p>
                <button type="submit">Accept Invitation</button>
            </form>
            """

        if request.method == "POST":
            password = request.form.get("password", "")
            confirm = request.form.get("confirm", "")
            if len(password) < 8:
                return accept_form("Password must be at least 8 characters."), 400
            if password != confirm:
                return accept_form("Passwords do not match."), 400
            tenant = get_tenant(seat['tenant_id'])
            if not tenant:
                return "This workspace no longer exists.", 400
            conn = sqlite3.connect(MASTER_DB)
            conn.execute(
                "UPDATE tenant_seats SET password_hash = ?, status = 'active', "
                "invite_token = NULL, invite_expires_at = NULL WHERE id = ?",
                (_hash_password(password), seat['id']),
            )
            conn.commit()
            conn.close()
            session.clear()
            session['tenant_id'] = tenant['id']
            session['user'] = tenant['email']
            session['seat_id'] = seat['id']
            session['csrf_token'] = secrets.token_urlsafe(32)
            session.permanent = True
            update_tenant_login(tenant['id'])
            return redirect(url_for("dashboard"))
        return accept_form()

    @app.route("/upgrade", methods=["GET", "POST"])
    @require_tenant
    def upgrade():
        tenant = g.tenant
        if not _is_owner_session():
            return redirect(url_for("settings", error="Only the workspace owner can change the plan."))
        
        if request.method == "POST":
            new_plan = request.form.get("plan")
            
            # Map plan to Stripe price ID
            price_map = {
                "pro": STRIPE_PRICE_PRO,
                "team": STRIPE_PRICE_TEAM,
                "free": STRIPE_PRICE_FREE
            }
            price_id = price_map.get(new_plan)
            
            if not price_id or not STRIPE_AVAILABLE or not STRIPE_SECRET_KEY:
                # Fallback: direct upgrade without payment (dev mode)
                conn = sqlite3.connect(MASTER_DB)
                conn.execute("UPDATE tenants SET plan = ?, status = 'active', storage_limit_mb = ? WHERE id = ?", 
                            (new_plan, PLAN_STORAGE_MB.get(new_plan, 5000), tenant['id']))
                conn.commit()
                conn.close()
                return redirect(url_for("dashboard"))
            
            # Create or get Stripe customer
            stripe_customer_id = tenant.get('stripe_customer_id')
            if not stripe_customer_id:
                stripe_customer_id = create_stripe_customer(tenant['email'], tenant['id'])
                if stripe_customer_id:
                    conn = sqlite3.connect(MASTER_DB)
                    conn.execute("UPDATE tenants SET stripe_customer_id = ? WHERE id = ?", 
                                (stripe_customer_id, tenant['id']))
                    conn.commit()
                    conn.close()
            
            if stripe_customer_id:
                base_url = request.url_root.rstrip('/')
                success_url = f"{base_url}/upgrade/success?session_id={{CHECKOUT_SESSION_ID}}"
                cancel_url = f"{base_url}/upgrade"
                checkout_url = create_stripe_checkout_session(
                    stripe_customer_id, price_id, success_url, cancel_url, tenant['id'], plan=new_plan
                )
                if checkout_url:
                    return redirect(checkout_url)
            
            return "Payment setup failed. Please try again or contact support.", 500
        
        return f"""
        <h2>Upgrade Plan</h2>
        <p>Current: {tenant['plan']} ({'trial' if tenant['status'] == 'trial' else tenant['status']})</p>
        <form method="POST">
            <select name="plan">
                <option value="pro">Pro - $9/mo (5GB storage)</option>
                <option value="team">Team - $39/mo (5 seats, shared collections)</option>
            </select>
            <button type="submit">Upgrade with Stripe</button>
        </form>
        <p><a href="/dashboard">← Dashboard</a></p>
        """
    
    @app.route("/upgrade/success")
    @require_tenant
    def upgrade_success():
        session_id = request.args.get("session_id")
        if session_id and STRIPE_AVAILABLE and STRIPE_SECRET_KEY:
            try:
                checkout_session = stripe.checkout.Session.retrieve(session_id)
                if checkout_session.payment_status == "paid":
                    session_tenant = _stripe_obj_get(checkout_session.metadata, 'tenant_id')
                    if session_tenant and session_tenant != g.tenant['id']:
                        return """
                        <h2>Upgrade Successful!</h2>
                        <p>Your subscription is now active.</p>
                        <p><a href="/dashboard">→ Go to Dashboard</a></p>
                        """
                    new_plan = _stripe_obj_get(checkout_session.metadata, 'plan', 'pro')
                    if new_plan not in ('free', 'pro', 'team'):
                        new_plan = 'pro'
                    conn = sqlite3.connect(MASTER_DB)
                    conn.execute("UPDATE tenants SET plan = ?, status = 'active', storage_limit_mb = ? WHERE id = ?", 
                                (new_plan, PLAN_STORAGE_MB.get(new_plan, 5000), g.tenant['id']))
                    conn.commit()
                    conn.close()
            except Exception as e:
                print(f"[STRIPE] Failed to verify session: {e}")
        
        return """
        <h2>Upgrade Successful!</h2>
        <p>Your subscription is now active.</p>
        <p><a href="/dashboard">→ Go to Dashboard</a></p>
        """
    
    @app.route("/stripe/webhook", methods=["POST"])
    def stripe_webhook():
        if not (STRIPE_AVAILABLE and STRIPE_WEBHOOK_SECRET):
            return "Webhook not configured", 400
        
        payload = request.get_data()
        sig_header = request.headers.get('Stripe-Signature')
        
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
        except Exception as e:
            print(f"[STRIPE] Webhook signature verification failed: {e}")
            return "Invalid signature", 400
        
        # Handle subscription events
        if event['type'] == 'customer.subscription.deleted':
            tenant_id = _tenant_id_from_stripe_object(event['data']['object'])
            if tenant_id:
                conn = sqlite3.connect(MASTER_DB)
                conn.execute("UPDATE tenants SET plan = 'free', status = 'trial', storage_limit_mb = 500 WHERE id = ?", (tenant_id,))
                conn.commit()
                conn.close()

        elif event['type'] in ('customer.subscription.created', 'customer.subscription.updated'):
            # Sync plan changes made outside checkout (e.g. in the billing
            # portal) back to the tenant record.
            tenant_id = _tenant_id_from_stripe_object(event['data']['object'])
            if tenant_id:
                sub = event['data']['object']
                price_id = None
                items = _stripe_obj_get(sub, 'items') or {}
                items_data = _stripe_obj_get(items, 'data') or []
                if items_data:
                    price_id = _stripe_obj_get(_stripe_obj_get(items_data[0], 'price') or {}, 'id')
                plan_map = {STRIPE_PRICE_FREE: 'free', STRIPE_PRICE_PRO: 'pro', STRIPE_PRICE_TEAM: 'team'}
                new_plan = plan_map.get(price_id) if price_id else None
                if new_plan:
                    sub_status = _stripe_obj_get(sub, 'status')
                    conn = sqlite3.connect(MASTER_DB)
                    if sub_status in ('active', 'trialing'):
                        conn.execute(
                            "UPDATE tenants SET plan = ?, status = 'active', storage_limit_mb = ? WHERE id = ?",
                            (new_plan, PLAN_STORAGE_MB.get(new_plan, 5000), tenant_id),
                        )
                    elif sub_status in ('past_due', 'unpaid', 'incomplete'):
                        conn.execute(
                            "UPDATE tenants SET plan = ?, status = 'suspended', storage_limit_mb = ? WHERE id = ?",
                            (new_plan, PLAN_STORAGE_MB.get(new_plan, 5000), tenant_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE tenants SET plan = ?, storage_limit_mb = ? WHERE id = ?",
                            (new_plan, PLAN_STORAGE_MB.get(new_plan, 5000), tenant_id),
                        )
                    conn.commit()
                    conn.close()

        elif event['type'] == 'invoice.payment_failed':
            tenant_id = _tenant_id_from_stripe_object(event['data']['object'])
            if tenant_id:
                conn = sqlite3.connect(MASTER_DB)
                conn.execute("UPDATE tenants SET status = 'suspended' WHERE id = ?", (tenant_id,))
                conn.commit()
                conn.close()
        
        return "", 200
    
    # API routes (tenant-scoped)
    @app.route("/api/health")
    def health():
        return jsonify({"status": "ok", "tenant": g.tenant['id'] if g.tenant else None})
    
    # /api/documents (list/upload/detail/review/delete), /api/collections,
    # /api/passages, export, etc. come from the docswallow_api blueprint
    # registered below, tenant-scoped via _tenant_build_service().
    
    # Admin routes (token-gated via DOCSWALLOW_ADMIN_TOKEN)
    @app.route("/admin/tenants")
    def admin_tenants():
        denied = _require_admin()
        if denied:
            return denied
        conn = sqlite3.connect(MASTER_DB)
        conn.row_factory = sqlite3.Row
        tenants = conn.execute("SELECT * FROM tenants ORDER BY created_at DESC").fetchall()
        conn.close()
        
        html = "<h1>All Tenants</h1><table border=1><tr><th>ID</th><th>Email</th><th>Subdomain</th><th>Plan</th><th>Status</th><th>Trial Ends</th><th>Last Login</th></tr>"
        for t in tenants:
            html += f"<tr><td>{t['id']}</td><td>{t['email']}</td><td>{t['subdomain']}</td><td>{t['plan']}</td><td>{t['status']}</td><td>{t['trial_ends_at'] or 'N/A'}</td><td>{t['last_login_at'] or 'Never'}</td></tr>"
        html += "</table>"
        return html
    
    @app.route("/admin/cleanup")
    def admin_cleanup():
        denied = _require_admin()
        if denied:
            return denied
        cleanup_job()
        return "Cleanup done"
    
    # Mount the full DocSwallow document API (/api/documents, /api/collections,
    # /api/passages, export, ...), tenant-scoped via the patched build_service.
    from docswallow import api_blueprint as _api_bp_mod
    _api_bp_mod.build_service = _tenant_build_service
    _api_bp_mod.register_blueprint(app)

    @app.teardown_appcontext
    def _close_docswallow_session(exc=None):
        sess = g.pop("docswallow_session", None)
        if sess is not None:
            sess.close()

    # Start APScheduler for daily cleanup
    if APSCHEDULER_AVAILABLE:
        scheduler = BackgroundScheduler(daemon=True)
        scheduler.add_job(cleanup_job, 'cron', hour=3, minute=0)  # Daily at 3 AM
        scheduler.start()
        print("[APScheduler] Started daily cleanup job (3 AM)")
        import atexit
        atexit.register(lambda: scheduler.shutdown())
    else:
        print("[APScheduler] Not available (pip install apscheduler)")
    
    return app


# ============================================================
# ENTRY POINT
# ============================================================
if __name__ == "__main__":
    app = create_multi_tenant_app()
    port = int(os.environ.get("PORT", "8765"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")