"""OCR placeholder route for scanned PDF pages.

This is a stub: no OCR engine is wired yet. Scanned pages are reported as
unreadable by the PDF parser and listed in the coverage manifest so they are
never silently treated as complete. Wire an OCR engine here (e.g. tesseract)
and mark pages as processed once OCR text is available.
"""

from __future__ import annotations

from .parsers import Parser, register_parser


@register_parser
class OCRParser(Parser):
    parser = "ocr"
    parser_version = "0.0.0-stub"

    def parse(self, data: bytes):
        # Stub: no OCR backend available. All pages are unreadable until an
        # OCR engine is wired.
        return [], {
            "extracted_pages": 0,
            "skipped_pages": 0,
            "unreadable_pages": 1,
            "low_confidence_regions": 0,
            "detail": {
                "parser": self.parser,
                "parser_version": self.parser_version,
                "note": "OCR backend not wired; scanned pages need OCR review.",
            },
        }
