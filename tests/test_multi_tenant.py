"""Tests for the multi-tenant app: admin auth, cleanup safety, webhook
tenant resolution, and tenant-scoped document API mounting."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import io
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta

import pytest

ADMIN_TOKEN = "test-admin-token"
WEBHOOK_SECRET = "whsec_testsecret"


@pytest.fixture()
def mt_env(tmp_path, monkeypatch):
    """Reload multi_tenant_app against a temp workspace; restore blueprint patch."""
    from docswallow import api_blueprint as api_bp_mod

    orig_build_service = api_bp_mod.build_service

    monkeypatch.setenv("DOCSWALLOW_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("DOCSWALLOW_TENANTS_ROOT", str(tmp_path / "tenants"))
    monkeypatch.setenv("DOCSWALLOW_MASTER_DB", str(tmp_path / "master.db"))
    monkeypatch.setenv("DOCSWALLOW_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("EMAIL_VERIFY_REQUIRED", "false")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SMTP_PASS", raising=False)

    import multi_tenant_app as mt

    importlib.reload(mt)
    app = mt.create_multi_tenant_app()
    app.config["TESTING"] = True
    yield mt, app
    api_bp_mod.build_service = orig_build_service


def _signup(client, email="owner@example.com", subdomain="acme", password="test-password-123"):
    resp = client.post(
        "/signup",
        data={"email": email, "subdomain": subdomain, "plan": "free", "password": password},
    )
    assert resp.status_code == 302
    return resp


def _api_key(client):
    html = client.get("/dashboard").get_data(as_text=True)
    match = re.search(r"ds_[a-z0-9_]+", html)
    assert match, "API key not found on dashboard"
    return match.group(0)


def _insert_tenant(mt, tenant_id, *, status="trial", trial_ends_days=13,
                   last_login_days=None, stripe_customer_id=None, plan="free"):
    now = datetime.utcnow()
    conn = sqlite3.connect(mt.MASTER_DB)
    conn.execute(
        """
        INSERT INTO tenants (id, email, subdomain, status, plan, trial_ends_at,
                             last_login_at, stripe_customer_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tenant_id,
            f"{tenant_id}@example.com",
            tenant_id,
            status,
            plan,
            (now + timedelta(days=trial_ends_days)).isoformat(),
            (now - timedelta(days=last_login_days)).isoformat() if last_login_days is not None else None,
            stripe_customer_id,
        ),
    )
    conn.commit()
    conn.close()


# --- production guards / rate limiting / landing --------------------------


def test_secret_key_required_in_production(mt_env, monkeypatch):
    mt, app = mt_env
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("FLASK_DEBUG", "false")
    with pytest.raises(RuntimeError):
        mt.create_multi_tenant_app()


def test_login_rate_limit(mt_env, monkeypatch):
    mt, app = mt_env
    _signup(app.test_client())
    monkeypatch.setitem(mt._RATE_LIMITS, "login", (3, 60))
    anon = app.test_client()
    for _ in range(3):
        resp = anon.post("/login", data={"email": "owner@example.com", "password": "wrong-password"})
        assert resp.status_code == 401
    resp = anon.post("/login", data={"email": "owner@example.com", "password": "wrong-password"})
    assert resp.status_code == 429


def test_login_clears_pre_auth_session(mt_env):
    mt, app = mt_env
    _signup(app.test_client())
    anon = app.test_client()
    with anon.session_transaction() as sess:
        sess["preauth_marker"] = "x"
    resp = anon.post(
        "/login", data={"email": "owner@example.com", "password": "test-password-123"}
    )
    assert resp.status_code == 302
    with anon.session_transaction() as sess:
        assert "preauth_marker" not in sess
        assert sess.get("tenant_id")


def test_landing_page(mt_env):
    mt, app = mt_env
    resp = app.test_client().get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Start Free Trial" in body
    assert "Isolated Tenancy" in body


def test_robots_txt_and_sitemap(mt_env):
    mt, app = mt_env
    client = app.test_client()

    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert resp.content_type.startswith("text/plain")
    body = resp.get_data(as_text=True)
    assert "Disallow: /api/" in body
    assert "Disallow: /settings" in body
    assert "Sitemap: https://docswallow.com/sitemap.xml" in body

    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "/pricing</loc>" in body
    assert "/signup</loc>" in body

    # Behind Railway's TLS edge, X-Forwarded-Proto must yield https locs.
    resp = client.get("/sitemap.xml", headers={"X-Forwarded-Proto": "https"})
    assert "<loc>https://" in resp.get_data(as_text=True)


def test_security_headers(mt_env):
    mt, app = mt_env
    client = app.test_client()

    resp = client.get("/")
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp
    # Plain http (local tests): no HSTS.
    assert "Strict-Transport-Security" not in resp.headers

    # Behind the TLS edge (X-Forwarded-Proto https): HSTS is emitted.
    resp = client.get("/", headers={"X-Forwarded-Proto": "https"})
    assert "max-age=63072000" in resp.headers.get("Strict-Transport-Security", "")


# --- team seats / host-is-not-authentication -------------------------------


def _signup_plan(client, plan, email="boss@example.com", subdomain="teamco", password="boss-password-123"):
    resp = client.post(
        "/signup",
        data={"email": email, "subdomain": subdomain, "plan": plan, "password": password},
    )
    assert resp.status_code == 302
    return resp


def _seat(mt, email):
    seat = mt.get_seat_by_email(email)
    assert seat is not None, f"seat not found for {email}"
    return seat


def _team_with_member(mt, app):
    owner = app.test_client()
    _signup_plan(owner, "team")
    csrf = _settings_csrf(owner)
    resp = owner.post("/team/invite", data={"csrf_token": csrf, "email": "member@example.com"})
    assert resp.status_code == 302 and "invited=1" in resp.headers["Location"]
    token = _seat(mt, "member@example.com")["invite_token"]
    member = app.test_client()
    resp = member.post(
        "/team/accept",
        data={"token": token, "password": "member-pass-123", "confirm": "member-pass-123"},
    )
    assert resp.status_code == 302
    return owner, member


def test_host_subdomain_alone_does_not_authenticate(mt_env):
    mt, app = mt_env
    owner = app.test_client()
    _signup(owner)  # subdomain "acme"
    key = _api_key(owner)

    anon = app.test_client()
    for path in ("/dashboard", "/settings", "/team", "/search"):
        resp = anon.get(path, headers={"Host": "acme.docswallow.com"})
        assert resp.status_code == 302, path
        assert "/login" in resp.headers["Location"]
        assert key not in resp.get_data(as_text=True)

    resp = anon.get("/", headers={"Host": "acme.docswallow.com"})
    assert resp.status_code == 200  # landing, not a dashboard redirect

    resp = anon.get("/api/documents", headers={"Host": "acme.docswallow.com"})
    assert resp.status_code == 403

    # API-key credential still works for the API on the tenant host.
    resp = anon.get(
        "/api/documents",
        headers={"Host": "acme.docswallow.com", "X-API-Key": key},
    )
    assert resp.status_code == 200


def test_team_invite_accept_and_member_login(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)

    seat = _seat(mt, "member@example.com")
    assert seat["status"] == "active" and seat["invite_token"] is None
    assert member.get("/dashboard").status_code == 200
    assert mt.get_tenant_by_email("boss@example.com")["storage_limit_mb"] == 25000

    fresh = app.test_client()
    assert fresh.post(
        "/login", data={"email": "member@example.com", "password": "wrong-password"}
    ).status_code == 401
    assert fresh.post(
        "/login", data={"email": "member@example.com", "password": "member-pass-123"}
    ).status_code == 302

    body = member.get("/team").get_data(as_text=True)
    assert "member@example.com" in body
    assert "Send Invitation" not in body  # read-only for members


def test_member_cannot_owner_actions(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)
    csrf = _settings_csrf(member)
    key_before = mt.get_tenant_by_email("boss@example.com")["api_key"]

    resp = member.post("/settings/rotate-api-key", data={"csrf_token": csrf})
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert mt.get_tenant_by_email("boss@example.com")["api_key"] == key_before

    resp = member.post("/settings/billing-portal", data={"csrf_token": csrf})
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert "billing.stripe.com" not in resp.headers["Location"]

    resp = member.post(
        "/settings/delete-account",
        data={"csrf_token": csrf, "password": "member-pass-123"},
    )
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert mt.get_tenant_by_email("boss@example.com") is not None

    resp = member.post(
        "/team/invite", data={"csrf_token": csrf, "email": "outsider@example.com"}
    )
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert mt.get_seat_by_email("outsider@example.com") is None

    seat_id = _seat(mt, "member@example.com")["id"]
    resp = member.post("/team/remove", data={"csrf_token": csrf, "seat_id": seat_id})
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert mt.get_seat_by_email("member@example.com") is not None

    resp = member.get("/upgrade")
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]


def test_team_seat_limits(mt_env):
    mt, app = mt_env
    owner = app.test_client()
    _signup_plan(owner, "team")
    csrf = _settings_csrf(owner)
    for i in range(1, 5):
        resp = owner.post(
            "/team/invite", data={"csrf_token": csrf, "email": f"m{i}@example.com"}
        )
        assert resp.status_code == 302 and "invited=1" in resp.headers["Location"]

    tenant_id = mt.get_tenant_by_email("boss@example.com")["id"]
    assert mt.seat_count(tenant_id) == 4  # owner + 4 = 5 seats (Team limit)

    resp = owner.post(
        "/team/invite",
        data={"csrf_token": csrf, "email": "m5@example.com"},
        follow_redirects=True,
    )
    assert "Seat limit reached" in resp.get_data(as_text=True)
    assert mt.seat_count(tenant_id) == 4

    # Free plan: owner only, invites blocked.
    free = app.test_client()
    _signup(free)
    csrf = _settings_csrf(free)
    resp = free.post(
        "/team/invite",
        data={"csrf_token": csrf, "email": "somemember@example.com"},
        follow_redirects=True,
    )
    assert "Seat limit reached" in resp.get_data(as_text=True)
    free_tid = mt.get_tenant_by_email("owner@example.com")["id"]
    assert mt.seat_count(free_tid) == 0


def test_team_invite_validation_and_accept_errors(mt_env):
    mt, app = mt_env
    owner = app.test_client()
    _signup_plan(owner, "team")
    csrf = _settings_csrf(owner)

    def invite(email):
        return owner.post(
            "/team/invite",
            data={"csrf_token": csrf, "email": email},
            follow_redirects=True,
        ).get_data(as_text=True)

    assert "valid email" in invite("notanemail")
    assert "workspace owner" in invite("boss@example.com")
    assert "Invitation sent" in invite("member@example.com")
    token1 = _seat(mt, "member@example.com")["invite_token"]
    assert "already has an account" in invite("member@example.com")

    resp = owner.post(
        "/team/invite", data={"csrf_token": csrf, "email": "second@example.com"}
    )
    assert "invited=1" in resp.headers["Location"]
    token2 = _seat(mt, "second@example.com")["invite_token"]

    anon = app.test_client()
    # Short password and mismatch are rejected without consuming the token.
    resp = anon.post(
        "/team/accept",
        data={"token": token2, "password": "short", "confirm": "short"},
    )
    assert resp.status_code == 400 and "at least 8" in resp.get_data(as_text=True)
    resp = anon.post(
        "/team/accept",
        data={"token": token2, "password": "long-enough-1", "confirm": "different-2"},
    )
    assert resp.status_code == 400 and "do not match" in resp.get_data(as_text=True)

    # Expired invitation is rejected.
    conn = sqlite3.connect(mt.MASTER_DB)
    conn.execute(
        "UPDATE tenant_seats SET invite_expires_at = '2000-01-01T00:00:00' "
        "WHERE email = 'member@example.com'"
    )
    conn.commit()
    conn.close()
    resp = anon.get(f"/team/accept?token={token1}")
    assert resp.status_code == 400 and "expired" in resp.get_data(as_text=True)

    # The still-valid second invitation can complete.
    resp = anon.post(
        "/team/accept",
        data={"token": token2, "password": "second-pass-123", "confirm": "second-pass-123"},
    )
    assert resp.status_code == 302


def test_owner_removes_seat_and_member_session_invalidated(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)
    assert member.get("/dashboard").status_code == 200

    csrf = _settings_csrf(owner)
    seat_id = _seat(mt, "member@example.com")["id"]
    resp = owner.post("/team/remove", data={"csrf_token": csrf, "seat_id": seat_id})
    assert resp.status_code == 302 and "removed=1" in resp.headers["Location"]
    assert mt.get_seat_by_email("member@example.com") is None

    # The removed member's existing session no longer authenticates.
    resp = member.get("/dashboard")
    assert resp.status_code == 302 and "/login" in resp.headers["Location"]

    fresh = app.test_client()
    assert fresh.post(
        "/login", data={"email": "member@example.com", "password": "member-pass-123"}
    ).status_code == 401


def test_member_change_password_and_reset(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)

    csrf = _settings_csrf(member)
    resp = member.post(
        "/settings/change-password",
        data={
            "csrf_token": csrf,
            "current_password": "member-pass-123",
            "new_password": "member-new-pass-456",
        },
    )
    assert resp.status_code == 302 and "changed=1" in resp.headers["Location"]

    fresh = app.test_client()
    assert fresh.post(
        "/login", data={"email": "member@example.com", "password": "member-pass-123"}
    ).status_code == 401
    assert fresh.post(
        "/login", data={"email": "member@example.com", "password": "member-new-pass-456"}
    ).status_code == 302

    # Password reset works for seats too.
    fresh.post("/forgot-password", data={"email": "member@example.com"})
    token = _seat(mt, "member@example.com")["reset_token"]
    assert token
    resp = fresh.post(
        "/reset-password",
        data={"token": token, "password": "ResetPw-789x", "confirm": "ResetPw-789x"},
    )
    assert resp.status_code == 200
    assert fresh.post(
        "/login", data={"email": "member@example.com", "password": "ResetPw-789x"}
    ).status_code == 302
    assert fresh.post(
        "/login", data={"email": "member@example.com", "password": "member-new-pass-456"}
    ).status_code == 401


def test_member_dashboard_hides_api_key(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)
    key = mt.get_tenant_by_email("boss@example.com")["api_key"]

    assert key in owner.get("/dashboard").get_data(as_text=True)

    body = member.get("/dashboard").get_data(as_text=True)
    assert key not in body
    assert "visible to the workspace owner only" in body


def test_member_api_actor_attribution(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)

    assert member.get("/api/documents").status_code == 200
    with member.session_transaction() as sess:
        assert sess["user"] == "member@example.com"

    assert owner.get("/api/documents").status_code == 200
    with owner.session_transaction() as sess:
        assert sess["user"] == "boss@example.com"


def test_error_pages_and_security_txt(mt_env):
    mt, app = mt_env
    app.add_url_rule("/boom-test", view_func=lambda: 1 / 0)
    client = app.test_client()

    resp = client.get("/no-such-page")
    assert resp.status_code == 404
    assert "Not Found" in resp.get_data(as_text=True)

    resp = client.get("/api/no-such-thing")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Not Found"}

    resp = client.get("/.well-known/security.txt")
    assert resp.status_code == 200
    assert "security@docswallow.com" in resp.get_data(as_text=True)

    app.config["PROPAGATE_EXCEPTIONS"] = False
    resp = client.get("/boom-test")
    assert resp.status_code == 500
    assert "Something went wrong" in resp.get_data(as_text=True)


def test_team_resend_invitation(mt_env):
    mt, app = mt_env
    owner = app.test_client()
    _signup_plan(owner, "team")
    csrf = _settings_csrf(owner)
    resp = owner.post("/team/invite", data={"csrf_token": csrf, "email": "member@example.com"})
    assert "invited=1" in resp.headers["Location"]
    seat = _seat(mt, "member@example.com")
    token1, seat_id = seat["invite_token"], seat["id"]
    assert "Resend" in owner.get("/team").get_data(as_text=True)

    resp = owner.post("/team/resend", data={"csrf_token": csrf, "seat_id": seat_id})
    assert resp.status_code == 302 and "invited=1" in resp.headers["Location"]
    token2 = _seat(mt, "member@example.com")["invite_token"]
    assert token2 and token2 != token1

    anon = app.test_client()
    assert anon.get(f"/team/accept?token={token1}").status_code == 400
    resp = anon.post(
        "/team/accept",
        data={"token": token2, "password": "member-pass-123", "confirm": "member-pass-123"},
    )
    assert resp.status_code == 302

    # Resending an active seat is rejected.
    resp = owner.post(
        "/team/resend", data={"csrf_token": csrf, "seat_id": seat_id},
        follow_redirects=True,
    )
    assert "no longer pending" in resp.get_data(as_text=True)

    # Members cannot resend invitations.
    member = app.test_client()
    assert member.post(
        "/login", data={"email": "member@example.com", "password": "member-pass-123"}
    ).status_code == 302
    mcsrf = _settings_csrf(member)
    resp = member.post("/team/resend", data={"csrf_token": mcsrf, "seat_id": seat_id})
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]


def test_owner_change_email_flow(mt_env):
    mt, app = mt_env
    owner = app.test_client()
    _signup(owner)  # owner@example.com / test-password-123
    csrf = _settings_csrf(owner)

    resp = owner.post(
        "/settings/change-email",
        data={"csrf_token": csrf, "new_email": "newowner@example.com",
              "current_password": "wrong-password"},
    )
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert mt.get_tenant_by_email("owner@example.com")["pending_email"] is None

    resp = owner.post(
        "/settings/change-email",
        data={"csrf_token": csrf, "new_email": "owner@example.com",
              "current_password": "test-password-123"},
    )
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert "email_change=1" not in resp.headers["Location"]

    resp = owner.post(
        "/settings/change-email",
        data={"csrf_token": csrf, "new_email": "newowner@example.com",
              "current_password": "test-password-123"},
    )
    assert resp.status_code == 302 and "email_change=1" in resp.headers["Location"]
    tenant = mt.get_tenant_by_email("owner@example.com")
    assert tenant["pending_email"] == "newowner@example.com"
    token = tenant["email_change_token"]
    assert token

    anon = app.test_client()
    resp = anon.get(f"/settings/change-email/confirm?token={token}")
    assert resp.status_code == 200 and "Email Updated" in resp.get_data(as_text=True)
    assert mt.get_tenant_by_email("owner@example.com") is None
    updated = mt.get_tenant_by_email("newowner@example.com")
    assert updated["pending_email"] is None and updated["email_change_token"] is None

    # Token is single-use.
    assert anon.get(f"/settings/change-email/confirm?token={token}").status_code == 400

    fresh = app.test_client()
    assert fresh.post(
        "/login", data={"email": "owner@example.com", "password": "test-password-123"}
    ).status_code == 401
    assert fresh.post(
        "/login", data={"email": "newowner@example.com", "password": "test-password-123"}
    ).status_code == 302


def test_member_cannot_change_email_and_seat_conflict(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)

    mcsrf = _settings_csrf(member)
    resp = member.post(
        "/settings/change-email",
        data={"csrf_token": mcsrf, "new_email": "membernew@example.com",
              "current_password": "member-pass-123"},
    )
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert mt.get_tenant_by_email("boss@example.com")["pending_email"] is None

    # Owner cannot change to an email already used by a team seat.
    ocsrf = _settings_csrf(owner)
    resp = owner.post(
        "/settings/change-email",
        data={"csrf_token": ocsrf, "new_email": "member@example.com",
              "current_password": "boss-password-123"},
    )
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]
    assert mt.get_tenant_by_email("boss@example.com")["pending_email"] is None


def test_webhook_subscription_syncs_plan(mt_env, monkeypatch):
    pytest.importorskip("stripe")
    mt, app = mt_env
    monkeypatch.setattr(mt, "STRIPE_PRICE_PRO", "price_pro_test")
    monkeypatch.setattr(mt, "STRIPE_PRICE_TEAM", "price_team_test")
    _insert_tenant(mt, "billable", status="active", plan="pro", stripe_customer_id="cus_test123")
    client = app.test_client()

    def post_sub(status, price_id):
        payload = {
            "id": "evt_test",
            "type": "customer.subscription.updated",
            "data": {"object": {
                "customer": "cus_test123",
                "metadata": {},
                "status": status,
                "items": {"data": [{"price": {"id": price_id}}]},
            }},
        }
        raw, header = _signed_payload(payload)
        return client.post(
            "/stripe/webhook", data=raw, content_type="application/json",
            headers={"Stripe-Signature": header},
        )

    assert post_sub("active", "price_team_test").status_code == 200
    tenant = mt.get_tenant("billable")
    assert tenant["plan"] == "team"
    assert tenant["storage_limit_mb"] == 25000
    assert tenant["status"] == "active"

    assert post_sub("past_due", "price_pro_test").status_code == 200
    tenant = mt.get_tenant("billable")
    assert tenant["plan"] == "pro"
    assert tenant["storage_limit_mb"] == 5000
    assert tenant["status"] == "suspended"

    # Unknown price IDs leave the tenant untouched.
    assert post_sub("active", "price_unknown_xyz").status_code == 200
    assert mt.get_tenant("billable")["plan"] == "pro"


def test_owner_data_export_zip(mt_env):
    import zipfile

    mt, app = mt_env
    client = app.test_client()
    _signup(client)
    key = _api_key(client)
    tid = key.split("_")[1]
    resp = client.post(
        "/api/documents",
        data={
            "file": (io.BytesIO(b"Exportable platypus text.\n"), "animals.txt"),
            "collection_id": f"default-{tid}",
        },
        headers={"X-API-Key": key},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201

    csrf = _settings_csrf(client)
    resp = client.post("/settings/export-data", data={"csrf_token": csrf})
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    data = resp.get_data()
    assert data[:2] == b"PK"

    zf = zipfile.ZipFile(io.BytesIO(data))
    names = zf.namelist()
    assert "manifest.json" in names
    assert any(n.endswith(".db") for n in names)
    assert any(n.startswith("originals/") for n in names)
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["documents"] and manifest["documents"][0]["title"]

    # CSRF is required.
    resp = client.post("/settings/export-data", data={})
    assert resp.status_code == 400


def test_member_cannot_export_data(mt_env):
    mt, app = mt_env
    owner, member = _team_with_member(mt, app)
    csrf = _settings_csrf(member)
    resp = member.post("/settings/export-data", data={"csrf_token": csrf})
    assert resp.status_code == 302 and "error=" in resp.headers["Location"]


# --- password login --------------------------------------------------------


def test_signup_rejects_short_password(mt_env):
    mt, app = mt_env
    client = app.test_client()
    resp = client.post(
        "/signup",
        data={"email": "short@example.com", "subdomain": "shorty",
              "plan": "free", "password": "short"},
    )
    assert resp.status_code == 400


def test_password_is_stored_hashed(mt_env):
    mt, app = mt_env
    client = app.test_client()
    _signup(client)
    tenant = mt.get_tenant_by_email("owner@example.com")
    assert tenant["password_hash"].startswith("pbkdf2_sha256$600000$")
    assert "test-password-123" not in tenant["password_hash"]
    assert mt._verify_password("test-password-123", tenant["password_hash"])
    assert not mt._verify_password("wrong-password", tenant["password_hash"])


def test_login_requires_correct_password(mt_env):
    mt, app = mt_env
    _signup(app.test_client())

    anon = app.test_client()
    resp = anon.post("/login", data={"email": "owner@example.com", "password": "wrong-password"})
    assert resp.status_code == 401

    resp = anon.post("/login", data={"email": "nobody@example.com", "password": "test-password-123"})
    assert resp.status_code == 401

    resp = anon.post("/login", data={"email": "owner@example.com", "password": "test-password-123"})
    assert resp.status_code == 302
    assert "dashboard" in resp.headers["Location"]
    dash = anon.get("/dashboard")
    assert dash.status_code == 200
    assert "acme.docswallow.com" in dash.get_data(as_text=True)


def test_login_unverified_tenant_blocked(mt_env, monkeypatch):
    mt, app = mt_env
    monkeypatch.setattr(mt, "EMAIL_VERIFY_REQUIRED", True)
    resp = app.test_client().post(
        "/signup",
        data={"email": "unverified@example.com", "subdomain": "unverified",
              "plan": "free", "password": "test-password-123"},
    )
    assert resp.status_code == 200  # Check Your Email page

    anon = app.test_client()
    resp = anon.post(
        "/login",
        data={"email": "unverified@example.com", "password": "test-password-123"},
    )
    assert resp.status_code == 403


def test_login_legacy_tenant_without_password_hash_rejected(mt_env):
    mt, app = mt_env
    _insert_tenant(mt, "legacy")
    anon = app.test_client()
    resp = anon.post(
        "/login",
        data={"email": "legacy@example.com", "password": "test-password-123"},
    )
    assert resp.status_code == 401


# --- password reset --------------------------------------------------------


def test_password_reset_flow(mt_env):
    mt, app = mt_env
    _signup(app.test_client())

    client = app.test_client()
    resp = client.post("/forgot-password", data={"email": "owner@example.com"})
    assert resp.status_code == 200
    assert "If an account exists" in resp.get_data(as_text=True)

    token = mt.get_tenant_by_email("owner@example.com")["reset_token"]
    assert token

    # Short / mismatched passwords rejected, token still usable.
    resp = client.post("/reset-password", data={"token": token, "password": "short", "confirm": "short"})
    assert resp.status_code == 400
    resp = client.post("/reset-password", data={"token": token, "password": "NewPw-12345", "confirm": "nope-nope"})
    assert resp.status_code == 400

    resp = client.post(
        "/reset-password",
        data={"token": token, "password": "NewPw-12345", "confirm": "NewPw-12345"},
    )
    assert resp.status_code == 200
    assert mt.get_tenant_by_email("owner@example.com")["reset_token"] is None

    # Token is single-use.
    resp = client.post(
        "/reset-password",
        data={"token": token, "password": "AnotherPw-1", "confirm": "AnotherPw-1"},
    )
    assert resp.status_code == 400

    # Old password rejected, new password works.
    assert client.post(
        "/login", data={"email": "owner@example.com", "password": "test-password-123"}
    ).status_code == 401
    assert client.post(
        "/login", data={"email": "owner@example.com", "password": "NewPw-12345"}
    ).status_code == 302


def test_forgot_password_unknown_email_generic_response(mt_env):
    mt, app = mt_env
    client = app.test_client()
    resp = client.post("/forgot-password", data={"email": "ghost@example.com"})
    assert resp.status_code == 200
    assert "If an account exists" in resp.get_data(as_text=True)
    assert mt.get_tenant_by_email("ghost@example.com") is None


def test_reset_password_expired_token_rejected(mt_env):
    mt, app = mt_env
    _signup(app.test_client())
    client = app.test_client()
    client.post("/forgot-password", data={"email": "owner@example.com"})
    token = mt.get_tenant_by_email("owner@example.com")["reset_token"]

    conn = sqlite3.connect(mt.MASTER_DB)
    conn.execute(
        "UPDATE tenants SET reset_token_expires_at = ? WHERE email = ?",
        ((datetime.utcnow() - timedelta(hours=2)).isoformat(), "owner@example.com"),
    )
    conn.commit()
    conn.close()

    resp = client.post(
        "/reset-password",
        data={"token": token, "password": "NewPw-12345", "confirm": "NewPw-12345"},
    )
    assert resp.status_code == 400


# --- admin auth ------------------------------------------------------------


def test_admin_tenants_requires_token(mt_env):
    mt, app = mt_env
    client = app.test_client()

    assert client.get("/admin/tenants").status_code == 401
    assert client.get(
        "/admin/tenants", headers={"Authorization": "Bearer wrong"}
    ).status_code == 401

    _signup(client)
    resp = client.get("/admin/tenants", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert resp.status_code == 200
    assert "owner@example.com" in resp.get_data(as_text=True)

    resp = client.get("/admin/tenants", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert resp.status_code == 200


def test_admin_cleanup_requires_token(mt_env):
    mt, app = mt_env
    client = app.test_client()
    assert client.get("/admin/cleanup").status_code == 401
    resp = client.get("/admin/cleanup", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert resp.status_code == 200


def test_admin_routes_fail_closed_without_configured_token(mt_env, monkeypatch):
    mt, app = mt_env
    monkeypatch.delenv("DOCSWALLOW_ADMIN_TOKEN", raising=False)
    client = app.test_client()
    assert client.get("/admin/tenants").status_code == 503


# --- cleanup safety --------------------------------------------------------


def test_cleanup_does_not_delete_fresh_trial(mt_env):
    """Regression: NULL last_login_at on a fresh trial must not delete it."""
    mt, app = mt_env
    client = app.test_client()
    _signup(client)

    resp = client.get("/admin/cleanup", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert resp.status_code == 200

    conn = sqlite3.connect(mt.MASTER_DB)
    count = conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0]
    conn.close()
    assert count == 1


def test_check_inactive_grace_period(mt_env):
    mt, app = mt_env
    # Fresh trial, never logged in -> survives.
    _insert_tenant(mt, "fresh", status="trial", trial_ends_days=13)
    # Expired 30d ago, never logged in -> deleted.
    _insert_tenant(mt, "oldnull", status="expired", trial_ends_days=-30)
    # Expired 30d ago, last login 30d ago -> deleted.
    _insert_tenant(mt, "oldinactive", status="expired", trial_ends_days=-30, last_login_days=30)
    # Expired 30d ago but logged in yesterday -> survives.
    _insert_tenant(mt, "oldactive", status="expired", trial_ends_days=-30, last_login_days=1)
    # Trial (not yet flipped to expired) past end date -> survives check_inactive.
    _insert_tenant(mt, "trialpast", status="trial", trial_ends_days=-30)

    assert mt.check_inactive() == 2
    assert mt.get_tenant("fresh") is not None
    assert mt.get_tenant("oldnull") is None
    assert mt.get_tenant("oldinactive") is None
    assert mt.get_tenant("oldactive") is not None
    assert mt.get_tenant("trialpast") is not None


# --- webhook tenant resolution --------------------------------------------


def _signed_payload(payload: dict, secret: str = WEBHOOK_SECRET):
    raw = json.dumps(payload).encode()
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, f"t={ts},v1={sig}"


def test_webhook_resolves_tenant_by_customer_id(mt_env):
    pytest.importorskip("stripe")
    mt, app = mt_env
    _insert_tenant(
        mt, "billable", status="active", plan="pro",
        stripe_customer_id="cus_test123",
    )
    client = app.test_client()
    payload = {
        "id": "evt_test",
        "type": "invoice.payment_failed",
        "data": {"object": {"customer": "cus_test123", "metadata": {}}},
    }
    raw, header = _signed_payload(payload)
    resp = client.post(
        "/stripe/webhook", data=raw, content_type="application/json",
        headers={"Stripe-Signature": header},
    )
    assert resp.status_code == 200
    assert mt.get_tenant("billable")["status"] == "suspended"


def test_webhook_rejects_bad_signature(mt_env):
    mt, app = mt_env
    client = app.test_client()
    resp = client.post(
        "/stripe/webhook", data=b"{}", content_type="application/json",
        headers={"Stripe-Signature": "t=1,v1=deadbeef"},
    )
    assert resp.status_code == 400


# --- email sending ---------------------------------------------------------


def test_send_email_uses_resend_api_when_configured(mt_env, monkeypatch):
    """send_email must prefer the HTTPS API (Railway blocks SMTP egress,
    and Resend's edge 403s urllib from datacenter IPs, so requests+UA)."""
    import requests

    mt, app = mt_env
    monkeypatch.setattr(mt, "RESEND_API_KEY", "re_test_key")
    captured = {}

    class FakeResponse:
        status_code = 200
        text = '{"id": "test"}'

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return FakeResponse()

    monkeypatch.setattr(requests, "post", fake_post)
    assert mt.send_email("a@example.com", "Verify", "<p>link</p>") is True
    assert captured["url"] == "https://api.resend.com/emails"
    assert captured["headers"]["Authorization"] == "Bearer re_test_key"
    assert "Mozilla" in captured["headers"]["User-Agent"]
    assert captured["json"]["to"] == ["a@example.com"]
    assert "docswallow.com" in captured["json"]["from"]


# --- billing portal / search / account deletion ---------------------------


def _settings_csrf(client):
    html = client.get("/settings").get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "CSRF token not found on settings page"
    return match.group(1)


def test_billing_portal_redirects_to_stripe(mt_env, monkeypatch):
    pytest.importorskip("stripe")
    mt, app = mt_env
    client = app.test_client()
    _signup(client)

    # No Stripe customer yet -> back to settings with an error.
    _set_tenant_field(mt, "owner@example.com", "stripe_customer_id", None)
    csrf = _settings_csrf(client)
    resp = client.post("/settings/billing-portal", data={"csrf_token": csrf})
    assert resp.status_code == 302
    assert "error=" in resp.headers["Location"]

    _set_tenant_field(mt, "owner@example.com", "stripe_customer_id", "cus_test123")
    monkeypatch.setattr(mt, "STRIPE_AVAILABLE", True)
    monkeypatch.setattr(mt, "STRIPE_SECRET_KEY", "sk_test_fake")
    captured = {}

    class FakePortalSession:
        url = "https://billing.stripe.com/test-session"

    def fake_create(**kwargs):
        captured.update(kwargs)
        return FakePortalSession()

    monkeypatch.setattr(mt.stripe.billing_portal.Session, "create", staticmethod(fake_create))
    csrf = _settings_csrf(client)
    resp = client.post("/settings/billing-portal", data={"csrf_token": csrf})
    assert resp.status_code == 302
    assert resp.headers["Location"] == "https://billing.stripe.com/test-session"
    assert captured["customer"] == "cus_test123"


def test_search_page_finds_uploaded_document(mt_env):
    mt, app = mt_env
    client = app.test_client()
    _signup(client)
    key = _api_key(client)
    tid = key.split("_")[1]
    resp = client.post(
        "/api/documents",
        data={
            "file": (io.BytesIO(b"The platypus is an egg-laying mammal.\n"), "animals.txt"),
            "collection_id": f"default-{tid}",
        },
        headers={"X-API-Key": key},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201

    body = client.get("/search?q=platypus").get_data(as_text=True)
    assert client.get("/search?q=platypus").status_code == 200
    assert "platypus" in body
    assert "page=1" in body

    body = client.get("/search?q=zzznotfoundterm").get_data(as_text=True)
    assert "No results found" in body


def test_delete_account_requires_password_and_removes_tenant(mt_env, monkeypatch):
    pytest.importorskip("stripe")
    mt, app = mt_env
    client = app.test_client()
    _signup(client)
    _set_tenant_field(mt, "owner@example.com", "stripe_customer_id", "cus_del123")
    monkeypatch.setattr(mt, "STRIPE_AVAILABLE", True)
    monkeypatch.setattr(mt, "STRIPE_SECRET_KEY", "sk_test_fake")
    deleted_customers = []
    monkeypatch.setattr(
        mt.stripe.Customer, "delete",
        staticmethod(lambda cid: deleted_customers.append(cid)),
    )

    csrf = _settings_csrf(client)
    resp = client.post(
        "/settings/delete-account",
        data={"csrf_token": csrf, "password": "wrong-password"},
        follow_redirects=True,
    )
    assert "Password is incorrect" in resp.get_data(as_text=True)
    assert mt.get_tenant_by_email("owner@example.com") is not None
    assert deleted_customers == []

    csrf = _settings_csrf(client)
    resp = client.post(
        "/settings/delete-account",
        data={"csrf_token": csrf, "password": "test-password-123"},
    )
    assert resp.status_code == 302
    assert deleted_customers == ["cus_del123"]
    assert mt.get_tenant_by_email("owner@example.com") is None
    assert client.get("/dashboard").status_code == 302


# --- expiry enforcement / quota / settings --------------------------------


def _set_tenant_field(mt, email, field, value):
    conn = sqlite3.connect(mt.MASTER_DB)
    conn.execute(f"UPDATE tenants SET {field} = ? WHERE email = ?", (value, email))
    conn.commit()
    conn.close()


def test_expired_tenant_api_blocked_but_upgrade_reachable(mt_env):
    mt, app = mt_env
    client = app.test_client()
    _signup(client)
    key = _api_key(client)

    mt.set_tenant_status(mt.get_tenant_by_email("owner@example.com")["id"], "expired")

    anon = app.test_client()
    resp = anon.get("/api/documents", headers={"X-API-Key": key})
    assert resp.status_code == 403

    # Login still works, dashboard blocked, upgrade reachable to reactivate.
    resp = anon.post(
        "/login", data={"email": "owner@example.com", "password": "test-password-123"}
    )
    assert resp.status_code == 302
    assert anon.get("/dashboard").status_code == 403
    upgrade = anon.get("/upgrade")
    assert upgrade.status_code == 200
    assert "Upgrade Plan" in upgrade.get_data(as_text=True)


def test_storage_quota_blocks_upload(mt_env):
    mt, app = mt_env
    client = app.test_client()
    _signup(client)
    key = _api_key(client)
    tid = key.split("_")[1]
    _set_tenant_field(mt, "owner@example.com", "storage_limit_mb", 0)

    resp = client.post(
        "/api/documents",
        data={
            "file": (io.BytesIO(b"over quota\n"), "big.txt"),
            "collection_id": f"default-{tid}",
        },
        headers={"X-API-Key": key},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "quota" in resp.get_json()["error"].lower()


def test_settings_rotate_key_and_change_password(mt_env):
    mt, app = mt_env
    client = app.test_client()
    _signup(client)
    old_key = _api_key(client)

    settings_html = client.get("/settings").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', settings_html).group(1)

    # Rotate without CSRF fails.
    assert client.post("/settings/rotate-api-key").status_code == 400

    resp = client.post("/settings/rotate-api-key", data={"csrf_token": csrf})
    assert resp.status_code == 302
    new_key = mt.get_tenant_by_email("owner@example.com")["api_key"]
    assert new_key != old_key
    anon_key_check = app.test_client()
    assert anon_key_check.get("/api/documents", headers={"X-API-Key": old_key}).status_code != 200
    assert anon_key_check.get("/api/documents", headers={"X-API-Key": new_key}).status_code == 200

    # Wrong current password does not change anything.
    resp = client.post(
        "/settings/change-password",
        data={"csrf_token": csrf, "current_password": "nope-nope", "new_password": "BrandNewPw-1"},
        follow_redirects=True,
    )
    assert "Current password is incorrect" in resp.get_data(as_text=True)

    resp = client.post(
        "/settings/change-password",
        data={"csrf_token": csrf, "current_password": "test-password-123", "new_password": "BrandNewPw-1"},
    )
    assert resp.status_code == 302
    anon = app.test_client()
    assert anon.post(
        "/login", data={"email": "owner@example.com", "password": "test-password-123"}
    ).status_code == 401
    assert anon.post(
        "/login", data={"email": "owner@example.com", "password": "BrandNewPw-1"}
    ).status_code == 302


def test_session_cookie_flags(mt_env, monkeypatch):
    mt, app = mt_env
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


# --- pricing / stripe plan metadata ---------------------------------------


def test_pricing_page(mt_env):
    mt, app = mt_env
    resp = app.test_client().get("/pricing")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Pro" in body and "$9" in body
    assert "Team" in body and "$39" in body


def test_checkout_session_metadata_includes_plan(mt_env, monkeypatch):
    pytest.importorskip("stripe")
    mt, app = mt_env
    monkeypatch.setattr(mt, "STRIPE_AVAILABLE", True)
    monkeypatch.setattr(mt, "STRIPE_SECRET_KEY", "sk_test_fake")
    captured = {}

    class FakeSession:
        url = "https://checkout.stripe.com/test"

    def fake_create(**kwargs):
        captured.update(kwargs)
        return FakeSession()

    monkeypatch.setattr(mt.stripe.checkout.Session, "create", staticmethod(fake_create))
    url = mt.create_stripe_checkout_session(
        "cus_x", "price_y", "https://ok", "https://cancel", "tenant123", plan="team"
    )
    assert url == "https://checkout.stripe.com/test"
    assert captured["metadata"] == {"tenant_id": "tenant123", "plan": "team"}


# --- dashboard upload -------------------------------------------------------


def test_dashboard_browser_upload_with_csrf(mt_env):
    mt, app = mt_env
    client = app.test_client()
    _signup(client)

    dash = client.get("/dashboard").get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', dash)
    assert match, "CSRF token not found on dashboard"
    csrf = match.group(1)

    # Missing CSRF token is rejected.
    resp = client.post(
        "/upload",
        data={"file": (io.BytesIO(b"hello dashboard\n"), "board.txt")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400

    resp = client.post(
        "/upload",
        data={
            "file": (io.BytesIO(b"hello dashboard\n"), "board.txt"),
            "csrf_token": csrf,
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302

    dash = client.get("/dashboard").get_data(as_text=True)
    assert "board" in dash


# --- tenant-scoped document API -------------------------------------------


def test_tenant_document_api_upload_and_isolation(mt_env):
    mt, app = mt_env
    client_a = app.test_client()
    _signup(client_a, email="a@example.com", subdomain="alpha")
    key_a = _api_key(client_a)
    tid_a = key_a.split("_")[1]

    resp = client_a.post(
        "/api/documents",
        data={
            "file": (io.BytesIO(b"hello tenant api\n"), "note.txt"),
            "collection_id": f"default-{tid_a}",
        },
        headers={"X-API-Key": key_a},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201
    doc_id = resp.get_json()["document"]["id"]

    listed = client_a.get(
        "/api/documents", headers={"X-API-Key": key_a}
    ).get_json()
    assert listed["total"] == 1

    # Second tenant sees nothing and cannot fetch tenant A's document.
    client_b = app.test_client()
    _signup(client_b, email="b@example.com", subdomain="beta")
    key_b = _api_key(client_b)
    assert client_b.get(
        "/api/documents", headers={"X-API-Key": key_b}
    ).get_json()["total"] == 0
    assert client_b.get(
        f"/api/documents/{doc_id}", headers={"X-API-Key": key_b}
    ).status_code == 404

    # No API key and no session -> rejected.
    anon = app.test_client()
    assert anon.post(
        "/api/documents",
        data={
            "file": (io.BytesIO(b"x\n"), "note.txt"),
            "collection_id": f"default-{tid_a}",
        },
        content_type="multipart/form-data",
    ).status_code in (302, 403)
