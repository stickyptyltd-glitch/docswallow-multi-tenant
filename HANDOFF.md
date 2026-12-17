# DocSwallow — Handoff

**Date:** 2026-12-17
**Repo:** `https://github.com/stickyptyltd-glitch/docswallow-multi-tenant.git`
**Last commit:** `019dd4c` — "Deploy: OCR, hybrid retrieval, export blobs, inbox import, marketing site, search AI summary"
**Status:** Committed & pushed to `master`. Not yet triggered on Railway (no Railway credentials in this environment).

---

## Summary of work completed

### 1. OCR backend (Stage 3)
- **`docswallow/parsers_ocr.py`** — Rewrote from stub to real implementation using `pdftoppm` + `pytesseract` + `Pillow`. Converts PDF pages to PNG, runs tesseract OCR per page, returns extracted text + coverage stats (extracted/skipped/unreadable pages). Added `ocr_page()` helper for single-page OCR on document bytes.
- **`docswallow/admin_blueprint.py`** & **`docswallow/api_blueprint.py`** — `POST /documents/<id>/pages/<n>/ocr` now reads stored bytes, runs OCR, returns text or 422 if unreadable.
- **`requirements.txt`** — Added `pytesseract==0.3.13`, `Pillow==11.2.1` (CPU-only torch installed separately via pytorch CPU wheel).
- **`tests/test_ocr_parser.py`** (new) — 5 tests covering OCR on images, invalid data, and `ocr_page()` helper.

### 2. Hybrid semantic retrieval (Stage 4)
- **`docswallow/retrieval.py`** — Added `SentenceTransformerEmbeddingProvider` (lazy-loads `all-MiniLM-L6-v2`, falls back gracefully if model unavailable), `_cosine_similarity()` helper, better keyword scoring (term frequency + title match), best-excerpt extraction, document deduplication, score threshold filtering, and hybrid scoring (`0.5 * keyword + 0.5 * semantic`).
- **`docswallow/service.py`** — `DocSwallowService.search()` now passes `SentenceTransformerEmbeddingProvider()` to `RetrievalService`.
- **`requirements.txt`** — Added `sentence-transformers==3.0.1`.
- **`tests/test_retrieval.py`** — 8 tests (cosine similarity, null provider, keyword search, hybrid ranking, dedup, multi-document, lazy load, empty query, missing actor).

### 3. Export as real file downloads
- **`docswallow/service.py`** — `export_collection()` now returns `(content_bytes, mime_type, filename)` instead of a metadata dict. Generates CSL-JSON, BibTeX, RIS, and ZIP (manifest.json + originals).
- **`docswallow/api_blueprint.py`** & **`docswallow/admin_blueprint.py`** — Export endpoints return Flask `Response` with correct `Content-Type` and `Content-Disposition: attachment` headers.
- **Tests** — Updated `test_service.py` and `test_api_blueprint.py` to assert blob/mime/filename.

### 4. Inbox batch import
- **`docswallow/config.py`** — Added `inbox_path` field (defaults to `<storage_root>/inbox`, overridable via `DOCSWALLOW_INBOX_PATH`).
- **`docswallow/service.py`** — Added `list_inbox()` (scans directory, filters by allowed extensions, returns `{path, items, batch_limit, truncated}`) and `import_inbox()` (imports selected files via `ingest_upload`, returns `{results, imported, duplicates, failed}`).
- **`docswallow/api_blueprint.py`** — `GET /api/inbox` and `POST /api/inbox/import` wired up (replacing stubs).
- **`multi_tenant_app.py`, `conftest.py`, test files** — Updated all `DocSwallowConfig` constructions with `inbox_path`.
- **`.env.example`** — Documented `DOCSWALLOW_INBOX_PATH`.
- **Tests** — 6 new service tests + 4 new API blueprint tests.

### 5. Search debugging & AI summarization
- **`docswallow/api_blueprint.py`** — `GET /api/passages` now accepts `collection` name (resolves to ID), derives `workspace_id` from collection, returns `score` per result, and adds `summary` field (one-sentence AI summary of top matches).
- **`docswallow/static/docswallow/app.js`** — Displays "XX% match" on each passage card and the AI summary in the status bar.
- **`docswallow/retrieval.py`** — Improved result quality (see above).

### 6. Marketing website & frontend graphics upgrade
- **`docswallow/static/docswallow/index.html`** — Redesigned as marketing landing page: hero section with stat counters, features grid, testimonials, CTA section, footer. Added CSS animated gradient blobs, glassmorphism, dark mode, mobile-first responsive breakpoints.
- **`docswallow/static/docswallow/pricing.html`** (new) — Three tiers: Free ($0), Researcher ($9/mo), Lab/Team ($12/user/mo) + feature comparison table.
- **`docswallow/static/docswallow/features.html`** (new) — Six feature cards + 5-step workflow diagram.
- **`docswallow/static/docswallow/about.html`** (new) — Company story + values.
- **`docswallow/static/docswallow/contact.html`** (new) — Contact form + contact details.
- **`docswallow/static/docswallow/login.html`** (new) — Login/create-account demo (demo mode: accepts any input, redirects to app.html).
- **`docswallow/static/docswallow/app.html`** (new) — Functional document library interface preserved from original `index.html`, with "← Home" link.
- All 5 new pages share consistent navbar/footer with mobile hamburger menu.

### 7. Tests
- **163 passed, 0 failed** (~78s)
- 5 new test files/modules added across the session

---

## Files changed (23 files)

**Modified (16):**
- `.env.example`
- `conftest.py`
- `docswallow/admin_blueprint.py`
- `docswallow/api_blueprint.py`
- `docswallow/app.js`
- `docswallow/config.py`
- `docswallow/parsers_ocr.py`
- `docswallow/retrieval.py`
- `docswallow/service.py`
- `docswallow/static/docswallow/index.html`
- `multi_tenant_app.py`
- `requirements.txt`
- `tests/test_admin_blueprint.py`
- `tests/test_api_blueprint.py`
- `tests/test_integration.py`
- `tests/test_retrieval.py`
- `tests/test_service.py`

**Created (7):**
- `docswallow/static/docswallow/about.html`
- `docswallow/static/docswallow/app.html`
- `docswallow/static/docswallow/contact.html`
- `docswallow/static/docswallow/features.html`
- `docswallow/static/docswallow/login.html`
- `docswallow/static/docswallow/pricing.html`
- `tests/test_ocr_parser.py`

---

## Deployment to live site

The code is pushed to `master` on GitHub. Railway should auto-deploy, but **no Railway credentials were available in this environment**, so the deploy was not triggered manually.

**To trigger the deploy:**
- Railway dashboard → your project → Deployments → "Deploy latest"
- Or Railway CLI: `railway up`

**Verify after deploy:**
- `GET https://docswallow.com/` — marketing homepage with login button
- `GET https://docswallow.com/pricing` — pricing tiers
- `GET https://docswallow.com/app.html` — document library interface
- `GET https://docswallow.com/login.html` — login page (demo mode)

---

## Remaining work for TrueKindred integration

Per `STAGE_1_ADMIN_MOUNT.md §11`, the remaining steps are entirely on the TrueKindred host side:

1. **Mount blueprint** — Register `docswallow.admin_blueprint` at `/admin/docswallow` in TrueKindred's Flask app factory
2. **RBAC** — Add `docswallow:read` and `docswallow:write` to TrueKindred's permission registry; assign to admin roles
3. **Session key** — Confirm TrueKindred stores permissions under `session["permissions"]`
4. **CSRF** — Provide a CSRF token generator via `register_blueprint(app, csrf_token_generator=...)`
5. **Navigation** — Add "DocSwallow" / "Source Library" nav link to admin shell, gated by `docswallow:read`
6. **No-store headers** — Confirm no middleware strips `Cache-Control: private, no-store` on `/admin/docswallow/*`
7. **Configuration** — Set `DOCSWALLOW_STORAGE_ROOT`, `DOCSWALLOW_DATABASE_URL`, `DOCSWALLOW_MAX_UPLOAD_BYTES`, `DOCSWALLOW_INBOX_PATH`, `DOCSWALLOW_DEFAULT_RETENTION_DAYS`
8. **Database init** — Call `DocSwallow.models.init_db(engine)` during migration setup (additive, `docswallow_*` tables)
9. **Data boundary** — Confirm DocSwallow documents never enter patient records, `ResearchPaper.full_text`, or relevance-scored research-search path

**Auto-update:** Point deployment at `/home/docswallow/docswallow` as a dependency (`pip install -e /home/docswallow` or git submodule symlink) so package updates flow into TrueKindred on redeploy.

---

## Local verification

```bash
# Run tests
/home/docswallow/.venv/bin/python -m pytest /home/docswallow/tests

# Run service locally
/home/docswallow/.venv/bin/python -m docswallow.app
# Serves on http://127.0.0.1:5000
```

Test credentials (demo mode): any email/password on `login.html` redirects to `app.html`.
