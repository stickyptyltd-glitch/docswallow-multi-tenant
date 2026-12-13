"""Standalone Flask application for DocSwallow (dev/local use).

Run with:
    /home/docswallow/.venv/bin/python -m docswallow.app

or:
    /home/docswallow/.venv/bin/python docswallow/app.py
"""

from __future__ import annotations

import os

from flask import Flask, g, redirect, render_template_string, request, session, url_for

from docswallow.admin_blueprint import bp as admin_bp, register_blueprint as register_admin
from docswallow.api_blueprint import bp as api_bp, register_blueprint as register_api


def create_app() -> Flask:
    """Build the Flask app with the DocSwallow admin and API blueprints registered.

    Registers a request/teardown lifecycle so every DocSwallowService session
    opened during a request is closed when the request ends, even if a route
    forgets to close it in its own finally block.
    """
    static_folder = os.path.join(os.path.dirname(__file__), "static")
    app = Flask(__name__, static_folder=static_folder)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-key")
    app.config["WTF_CSRF_ENABLED"] = True
    register_admin(app)
    register_api(app)

    @app.teardown_appcontext
    def close_docswallow_session(exc=None):
        sess = g.pop("docswallow_session", None)
        if sess is not None:
            sess.close()

    # Public landing page (no auth required)
    @app.route("/")
    def landing():
        return render_template_string(LANDING_PAGE)

    # Simple login - sets session with permissions
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            session["user"] = request.form.get("username", "admin")
            session["permissions"] = ["docswallow:read", "docswallow:write"]
            session["csrf_token"] = os.urandom(32).hex()
            return redirect(url_for("docswallow_admin.index"))
        return render_template_string(LOGIN_PAGE)

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("landing"))

    return app


# Public landing page template
LANDING_PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DocSwallow — Document Ingestion Service</title>
  <style>
    :root { --teal: #00d4aa; --teal-dark: #00b894; --bg: #fafafa; --text: #1a1a2e; --card: #fff; --border: #e5e7eb; }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: Inter, system-ui, sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; display: flex; flex-direction: column; }
    .hero { text-align: center; padding: 80px 20px 60px; background: linear-gradient(135deg, #f0fdf4 0%, #fff 100%); }
    .hero h1 { font-size: clamp(36px, 6vw, 56px); font-weight: 800; letter-spacing: -0.03em; margin-bottom: 16px; }
    .hero .logo { font-size: 64px; margin-bottom: 16px; display: block; }
    .hero p { font-size: clamp(18px, 2.5vw, 22px); color: #6b7280; max-width: 600px; margin: 0 auto 32px; line-height: 1.6; }
    .btn { display: inline-block; padding: 14px 32px; border-radius: 10px; font-weight: 600; font-size: 16px; text-decoration: none; transition: all 0.2s; }
    .btn-primary { background: var(--teal); color: #1a1a2e; border: none; }
    .btn-primary:hover { background: var(--teal-dark); transform: translateY(-2px); box-shadow: 0 8px 24px rgba(0, 212, 170, 0.3); }
    .btn-secondary { background: var(--card); color: var(--text); border: 1px solid var(--border); margin-left: 12px; }
    .btn-secondary:hover { border-color: var(--teal); color: var(--teal); }
    .features { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 24px; padding: 60px 20px; max-width: 1100px; margin: 0 auto; width: 100%; }
    .feature { background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 32px; transition: box-shadow 0.2s; }
    .feature:hover { box-shadow: 0 12px 32px rgba(0,0,0,0.08); }
    .feature-icon { font-size: 32px; margin-bottom: 16px; }
    .feature h3 { font-size: 20px; font-weight: 700; margin-bottom: 8px; }
    .feature p { color: #6b7280; line-height: 1.6; }
    .footer { text-align: center; padding: 40px 20px; color: #9ca3af; font-size: 14px; border-top: 1px solid var(--border); }
    @media (max-width: 600px) { .btn-secondary { margin-left: 0; margin-top: 12px; display: inline-block; } }
  </style>
</head>
<body>
  <section class="hero">
    <span class="logo">🐋</span>
    <h1>DocSwallow</h1>
    <p>Local-first document ingestion, search, and review. PDF import with page-level citations, OCR support, collections, and export.</p>
    <a href="/login" class="btn btn-primary">Launch Admin</a>
    <a href="/api/health" class="btn btn-secondary">API Status</a>
  </section>
  <section class="features">
    <div class="feature">
      <div class="feature-icon">📄</div>
      <h3>PDF Import & Search</h3>
      <p>Upload PDFs with automatic text extraction, page-level citations, and full-text search across your library.</p>
    </div>
    <div class="feature">
      <div class="feature-icon">🔍</div>
      <h3>Passage Search</h3>
      <p>Find exact passages with context. Search within documents or across collections with citation links.</p>
    </div>
    <div class="feature">
      <div class="feature-icon">📁</div>
      <h3>Collections & Review</h3>
      <p>Organize documents into collections. Track review status: Ready, Needs Review, Partial Coverage.</p>
    </div>
    <div class="feature">
      <div class="feature-icon">💾</div>
      <h3>Backup & Export</h3>
      <p>Full library backup/restore. Export collections as BibTeX, RIS, CSL-JSON, or ZIP archives.</p>
    </div>
    <div class="feature">
      <div class="feature-icon">🛡</div>
      <h3>100% Local</h3>
      <p>Runs entirely on your machine. No cloud dependencies. Data stored in content-addressed local storage.</p>
    </div>
    <div class="feature">
      <div class="feature-icon">⚙️</div>
      <h3>REST API</h3>
      <p>Full JSON API for integration. OpenAPI-compatible endpoints for documents, collections, search, and more.</p>
    </div>
  </section>
  <footer class="footer">
    <p>DocSwallow Pilot RC3 • <a href="https://docswallow.com" style="color: var(--teal);">docswallow.com</a></p>
  </footer>
</body>
</html>
"""

# Login page template
LOGIN_PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DocSwallow — Sign In</title>
  <style>
    :root { --teal: #00d4aa; --teal-dark: #00b894; --bg: #fafafa; --text: #1a1a2e; --card: #fff; --border: #e5e7eb; --input: #fff; }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: Inter, system-ui, sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 20px; }
    .login-card { background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 40px; width: 100%; max-width: 400px; box-shadow: 0 4px 24px rgba(0,0,0,0.05); }
    .logo { text-align: center; font-size: 48px; margin-bottom: 8px; }
    h1 { text-align: center; font-size: 24px; font-weight: 700; margin-bottom: 8px; }
    .subtitle { text-align: center; color: #6b7280; margin-bottom: 32px; font-size: 14px; }
    .form-group { margin-bottom: 20px; }
    label { display: block; font-size: 14px; font-weight: 500; margin-bottom: 8px; color: var(--text); }
    input { width: 100%; padding: 12px 14px; border: 1px solid var(--border); border-radius: 8px; font-size: 16px; background: var(--input); color: var(--text); transition: border-color 0.2s, box-shadow 0.2s; }
    input:focus { outline: none; border-color: var(--teal); box-shadow: 0 0 0 3px rgba(0, 212, 170, 0.15); }
    .btn { width: 100%; padding: 14px; background: var(--teal); color: #1a1a2e; border: none; border-radius: 8px; font-size: 16px; font-weight: 600; cursor: pointer; transition: background 0.2s, transform 0.1s; }
    .btn:hover { background: var(--teal-dark); }
    .btn:active { transform: scale(0.98); }
    .demo-notice { text-align: center; margin-top: 24px; padding: 16px; background: #fef3c7; border: 1px solid #f59e0b; border-radius: 8px; font-size: 13px; color: #92400e; }
    .back-link { text-align: center; margin-top: 16px; }
    .back-link a { color: var(--teal); text-decoration: none; font-size: 14px; }
    .back-link a:hover { text-decoration: underline; }
  </style>
</head>
<body>
  <div class="login-card">
    <div class="logo">🐋</div>
    <h1>DocSwallow Admin</h1>
    <p class="subtitle">Sign in to access your document library</p>
    <form method="POST">
      <div class="form-group">
        <label for="username">Username</label>
        <input type="text" id="username" name="username" value="admin" autocomplete="username" required>
      </div>
      <button type="submit" class="btn">Sign In</button>
    </form>
    <div class="demo-notice">
      <strong>Demo mode:</strong> Any username works. No password required.
    </div>
    <div class="back-link"><a href="/">← Back to landing</a></div>
  </div>
</body>
</html>
"""

app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
