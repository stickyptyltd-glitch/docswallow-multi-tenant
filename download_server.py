#!/usr/bin/env python3
"""
DocSwallow Download Server
Simple HTTP server for serving verified downloads with proper headers.
Can run on any cloud VM, Cloudflare Worker (via Python Workers), or local.
"""

import os
import mimetypes
from pathlib import Path
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse

DOWNLOAD_DIR = Path(__file__).parent / "downloads"
PORT = int(os.environ.get("PORT", 8080))

class DownloadHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DOWNLOAD_DIR), **kwargs)
    
    def end_headers(self):
        # Security headers
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Cache-Control", "public, max-age=3600")
        super().end_headers()
    
    def guess_type(self, path):
        # Ensure proper MIME types
        mimetype, encoding = mimetypes.guess_type(path)
        if path.endswith('.zip'):
            return 'application/zip'
        if path.endswith('.sig'):
            return 'application/pgp-signature'
        if path.endswith('.asc'):
            return 'application/pgp-keys'
        return mimetype or 'application/octet-stream'
    
    def log_message(self, format, *args):
        # Custom logging
        print(f"[{self.log_date_time_string()}] {self.client_address[0]} - {format % args}")

def main():
    # Ensure download directory exists
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    
    # Check for files
    files = list(DOWNLOAD_DIR.glob("*"))
    if not files:
        print(f"WARNING: No files in {DOWNLOAD_DIR}")
        print("Place your download files there:")
        print("  - DocSwallow-Linux-Pilot-RC3.zip")
        print("  - DocSwallow-Linux-Pilot-RC3.zip.sig")
        print("  - docswallow-pilot-signing-key.asc")
    
    server = HTTPServer(("", PORT), DownloadHandler)
    print(f"DocSwallow Download Server running on port {PORT}")
    print(f"Serving files from: {DOWNLOAD_DIR}")
    print(f"Files: {[f.name for f in files]}")
    print(f"Access at: http://localhost:{PORT}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()

if __name__ == "__main__":
    main()