"""Native-text PDF parser for DocSwallow using pdfminer.six.

Extracts text page-by-page, preserving reading order and page references.
Scanned pages with no extractable text are reported as unreadable in the
coverage manifest (omission detection). A separate OCR route handles those.
"""

from __future__ import annotations

from io import BytesIO

from pdfminer.high_level import extract_text
from pdfminer.layout import LAParams

from .parsers import Parser, register_parser


@register_parser
class PDFParser(Parser):
    parser = "pdfminer"
    parser_version = "2024.1"

    def __init__(self, laparams: dict | None = None):
        self.laparams = LAParams(**(laparams or {}))

    def parse(self, data: bytes):
        source = BytesIO(data)
        # pdfminer raises on encrypted/password-protected PDFs; passwords are
        # kept in memory only and never persisted.
        try:
            text = extract_text(source, laparams=self.laparams) or ""
        except Exception as exc:  # pragma: no cover - backend dependent
            return [], {
                "extracted_pages": 0,
                "skipped_pages": 0,
                "unreadable_pages": 1,
                "low_confidence_regions": 0,
                "detail": {
                    **self._detail(),
                    "error": f"PDF extraction failed: {exc}",
                    "scanned_or_encrypted": True,
                },
            }

        pages = text.split("\f") if text else []
        elements = []
        offset = 0
        extracted_pages = 0
        unreadable_pages = 0
        for page_no, page_text in enumerate(pages, start=1):
            stripped = page_text.strip()
            if not stripped:
                unreadable_pages += 1
                continue
            extracted_pages += 1
            elements.append(
                {
                    "text": stripped,
                    "page": page_no,
                    "section": None,
                    "offset_start": offset,
                    "offset_end": offset + len(stripped),
                }
            )
            offset += len(stripped) + 1

        coverage = {
            "extracted_pages": extracted_pages,
            "skipped_pages": 0,
            "unreadable_pages": unreadable_pages,
            "low_confidence_regions": 0,
            "detail": {
                **self._detail(),
                "total_pages": len(pages),
                "extracted_pages": extracted_pages,
                "unreadable_pages": unreadable_pages,
            },
        }
        return elements, coverage

    def _detail(self) -> dict:
        return {"parser": self.parser, "parser_version": self.parser_version}
