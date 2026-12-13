"""Plain-text and Markdown parser for DocSwallow.

Splits on blank-line blocks into sections, each treated as one page for
provenance. Reading order is preserved.
"""

from __future__ import annotations

import re

from .parsers import Parser, register_parser


@register_parser
class TXTMarkdownParser(Parser):
    parser = "txtmarkdown"
    parser_version = "1.0.0"

    def parse(self, data: bytes):
        text = data.decode("utf-8", errors="replace")
        sections = re.split(r"\n\s*\n", text)
        sections = [s for s in sections]

        elements = []
        offset = 0
        for page_no, section_text in enumerate(sections, start=1):
            stripped = section_text.strip()
            if not stripped:
                continue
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

        non_empty = [s for s in sections if s.strip()]
        coverage = {
            "extracted_pages": len(elements),
            "skipped_pages": max(0, len(non_empty) - len(elements)),
            "unreadable_pages": 0,
            "low_confidence_regions": 0,
            "detail": {
                **self.manifest_detail_dict(),
                "total_sections": len(sections),
                "non_empty_sections": len(non_empty),
                "extracted_elements": len(elements),
            },
        }
        return elements, coverage

    def manifest_detail_dict(self) -> dict:
        return {"parser": self.parser, "parser_version": self.parser_version}
