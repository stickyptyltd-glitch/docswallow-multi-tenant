"""OCR parser for scanned PDF pages using tesseract.

Converts PDF pages to PNG images via pdftoppm, then runs tesseract OCR
on each page. Scanned pages with no extractable text are recovered here;
the PDF parser reports them as unreadable so they are never silently
treated as complete.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from io import BytesIO

from PIL import Image
import pytesseract

from .parsers import Parser, register_parser


@register_parser
class OCRParser(Parser):
    parser = "ocr"
    parser_version = "1.0.0"

    def parse(self, data: bytes):
        if data.startswith(b"%PDF"):
            return self._parse_pdf(data)
        return self._parse_image(data)

    def _parse_pdf(self, data: bytes) -> tuple[list[dict], dict]:
        elements: list[dict] = []
        offset = 0
        extracted_pages = 0
        unreadable_pages = 0

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "input.pdf")
            with open(pdf_path, "wb") as fh:
                fh.write(data)

            try:
                subprocess.run(
                    ["pdftoppm", "-png", "-r", "150", pdf_path,
                     os.path.join(tmpdir, "page")],
                    check=True, capture_output=True,
                )
            except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                return [], {
                    "extracted_pages": 0,
                    "skipped_pages": 0,
                    "unreadable_pages": 1,
                    "low_confidence_regions": 0,
                    "detail": {
                        "parser": self.parser,
                        "parser_version": self.parser_version,
                        "error": f"PDF to image conversion failed: {exc}",
                    },
                }

            page_files = sorted(
                f for f in os.listdir(tmpdir)
                if f.startswith("page-") and f.endswith(".png")
            )

            for page_no, page_file in enumerate(page_files, start=1):
                page_path = os.path.join(tmpdir, page_file)
                try:
                    text = pytesseract.image_to_string(
                        Image.open(page_path)
                    ).strip()
                except Exception as exc:
                    unreadable_pages += 1
                    continue

                if text:
                    extracted_pages += 1
                    elements.append({
                        "text": text,
                        "page": page_no,
                        "section": None,
                        "offset_start": offset,
                        "offset_end": offset + len(text),
                    })
                    offset += len(text) + 1
                else:
                    unreadable_pages += 1

        total_pages = len(page_files)
        coverage = {
            "extracted_pages": extracted_pages,
            "skipped_pages": 0,
            "unreadable_pages": unreadable_pages,
            "low_confidence_regions": 0,
            "detail": {
                "parser": self.parser,
                "parser_version": self.parser_version,
                "total_pages": total_pages,
                "extracted_pages": extracted_pages,
                "unreadable_pages": unreadable_pages,
            },
        }
        return elements, coverage

    def _parse_image(self, data: bytes) -> tuple[list[dict], dict]:
        try:
            text = pytesseract.image_to_string(
                Image.open(BytesIO(data))
            ).strip()
        except Exception as exc:
            return [], {
                "extracted_pages": 0,
                "skipped_pages": 0,
                "unreadable_pages": 1,
                "low_confidence_regions": 0,
                "detail": {
                    "parser": self.parser,
                    "parser_version": self.parser_version,
                    "error": f"Image OCR failed: {exc}",
                },
            }

        if text:
            elements = [{
                "text": text,
                "page": 1,
                "section": None,
                "offset_start": 0,
                "offset_end": len(text),
            }]
            extracted_pages = 1
            unreadable_pages = 0
        else:
            elements = []
            extracted_pages = 0
            unreadable_pages = 1

        coverage = {
            "extracted_pages": extracted_pages,
            "skipped_pages": 0,
            "unreadable_pages": unreadable_pages,
            "low_confidence_regions": 0,
            "detail": {
                "parser": self.parser,
                "parser_version": self.parser_version,
                "total_pages": 1,
                "extracted_pages": extracted_pages,
                "unreadable_pages": unreadable_pages,
            },
        }
        return elements, coverage


def ocr_page(data: bytes, page_number: int) -> str | None:
    """Run OCR on a specific page of a PDF document.

    Returns the extracted text, or None if the page could not be processed.
    Non-PDF input is treated as a single image and OCR'd directly
    (page_number is ignored in that case).
    """
    if not data.startswith(b"%PDF"):
        try:
            text = pytesseract.image_to_string(
                Image.open(BytesIO(data))
            ).strip()
        except Exception:
            return None
        return text or None

    with tempfile.TemporaryDirectory() as tmpdir:
        pdf_path = os.path.join(tmpdir, "input.pdf")
        with open(pdf_path, "wb") as fh:
            fh.write(data)

        try:
            subprocess.run(
                ["pdftoppm", "-png", "-r", "150", "-f", str(page_number),
                 "-l", str(page_number), pdf_path,
                 os.path.join(tmpdir, "page")],
                check=True, capture_output=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None

        page_files = sorted(
            f for f in os.listdir(tmpdir)
            if f.startswith("page-") and f.endswith(".png")
        )
        if not page_files:
            return None

        page_path = os.path.join(tmpdir, page_files[0])
        try:
            text = pytesseract.image_to_string(Image.open(page_path)).strip()
        except Exception:
            return None

        return text or None
