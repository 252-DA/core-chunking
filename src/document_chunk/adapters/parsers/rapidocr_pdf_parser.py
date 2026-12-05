"""
RapidOcrPdfParser — bộ đọc PDF fallback nhẹ bằng PyMuPDF + RapidOCR.

Dùng thay thế hoặc dự phòng nhẹ cho Docling trên môi trường CPU/RAM giới hạn
(~350 MB RAM thay vì ~3+ GB của Docling layout + TableFormer). Render từng trang
bằng PyMuPDF ở DPI vừa phải rồi trích chữ bằng RapidOCR (ưu tiên ONNXRuntime,
tự lùi sang PyTorch khi container chỉ cài torch backend).
"""
from __future__ import annotations

import contextlib
import gc
import uuid
from functools import cached_property
from pathlib import Path
from typing import Any

from document_chunk.adapters.parsers.pdf_page_assessment import PageStatus
from document_chunk.domain.entities.document import (
    Document,
    DocumentType,
    ElementType,
    ParsedDocument,
    Section,
)
from document_chunk.domain.exceptions import ParseError
from document_chunk.domain.ports.parser import IParser
from document_chunk.infrastructure.config import ParserConfig
from document_chunk.shared.logger import get_logger
from document_chunk.shared.result import Err, Ok, Result
from document_chunk.shared.tracing import get_tracer

logger = get_logger(__name__)
tracer = get_tracer(__name__)

PARSER_NAME = "rapidocr"
_MIN_SCORE = 0.40


def _box_top_y(box: Any) -> float:
    """Lấy tọa độ Y trên cùng của bounding box RapidOCR để sắp xếp từ trên xuống."""
    if not isinstance(box, (list, tuple)) or not box:
        return 0.0
    first = box[0]
    if isinstance(first, (list, tuple)) and len(first) >= 2:
        try:
            return min(float(pt[1]) for pt in box if isinstance(pt, (list, tuple)) and len(pt) >= 2)
        except (TypeError, ValueError):
            return 0.0
    if len(box) >= 2:
        try:
            return float(box[1])
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def _extract_ordered_lines(ocr_result: Any) -> list[str]:
    """Lọc dòng có độ tin cậy >= _MIN_SCORE và sắp xếp từ trên xuống dưới."""
    if ocr_result is None:
        return []
    txts = getattr(ocr_result, "txts", None)
    if not txts:
        return []
    boxes = getattr(ocr_result, "boxes", None)
    scores = getattr(ocr_result, "scores", None)

    items: list[tuple[float, int, str]] = []
    for idx, raw_text in enumerate(txts):
        text = str(raw_text or "").strip()
        if not text:
            continue
        if scores is not None and idx < len(scores):
            try:
                if float(scores[idx]) < _MIN_SCORE:
                    continue
            except (TypeError, ValueError):
                pass
        top_y = _box_top_y(boxes[idx]) if (boxes is not None and idx < len(boxes)) else float(idx)
        items.append((top_y, idx, text))

    items.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in items]


class RapidOcrPdfParser(IParser):
    """Parse PDF bằng PyMuPDF render trang sang ảnh + RapidOCR."""

    def __init__(self, config: ParserConfig) -> None:
        self._config = config

    @property
    def supported_types(self) -> tuple[DocumentType, ...]:
        return (DocumentType.PDF,)

    def parse(self, path: Path) -> Result[ParsedDocument, Exception]:
        return self._run(path, page_range=None)

    def parse_pages(
        self, path: Path, first_page: int, last_page: int
    ) -> Result[ParsedDocument, Exception]:
        """Chạy RapidOCR trên khoảng trang [first_page, last_page] (1-based, inclusive)."""
        return self._run(path, page_range=(first_page, last_page))

    def _torch_inference_context(self):
        try:
            import torch

            return torch.inference_mode()
        except Exception:
            return contextlib.nullcontext()

    @cached_property
    def _ocr(self):  # type: ignore[return]
        from rapidocr import EngineType, RapidOCR

        try:
            return RapidOCR(
                params={
                    "Det.engine_type": EngineType.ONNXRUNTIME,
                    "Cls.engine_type": EngineType.ONNXRUNTIME,
                    "Rec.engine_type": EngineType.ONNXRUNTIME,
                }
            )
        except Exception as onnx_exc:
            logger.info(
                "rapidocr_pdf_parser.fallback_to_torch",
                reason=str(onnx_exc),
            )
            try:
                import torch

                torch.set_num_threads(2)
            except Exception:
                pass
            return RapidOCR(
                params={
                    "Det.engine_type": EngineType.TORCH,
                    "Cls.engine_type": EngineType.TORCH,
                    "Rec.engine_type": EngineType.TORCH,
                }
            )

    def _run(
        self, path: Path, *, page_range: tuple[int, int] | None
    ) -> Result[ParsedDocument, Exception]:
        logger.info("rapidocr_pdf_parser.started", file=path.name, page_range=page_range)
        with tracer.start_as_current_span("rapidocr_pdf_parser.parse") as span:
            span.set_attribute("file.name", path.name)
            span.set_attribute("file.size_bytes", path.stat().st_size)
            try:
                import pymupdf as fitz
            except ImportError:
                import fitz  # type: ignore[no-redef]

            try:
                sections: list[Section] = []
                report: list[dict] = []
                dpi = max(72, min(120, int(self._config.pdf_dpi or 120)))

                with fitz.open(str(path)) as pdf_doc:
                    total_pages = len(pdf_doc)
                    limit = self._config.pdf_max_pages
                    effective_last = min(total_pages, limit) if limit else total_pages
                    if page_range is not None:
                        first = max(1, int(page_range[0]))
                        last = min(effective_last, int(page_range[1]))
                    else:
                        first, last = 1, effective_last

                    if total_pages > 0 and last >= first:
                        for page_no in range(first, last + 1):
                            page = pdf_doc[page_no - 1]
                            pix = page.get_pixmap(dpi=dpi)
                            try:
                                png_bytes = pix.tobytes("png")
                            finally:
                                del pix

                            with self._torch_inference_context():
                                ocr_res = self._ocr(png_bytes)
                            lines = _extract_ordered_lines(ocr_res)
                            del png_bytes, ocr_res
                            gc.collect()
                            content = "\n".join(lines).strip()
                            char_count = len(content)

                            if content:
                                first_line = lines[0]
                                heading = first_line if len(first_line) <= 120 else None
                                sections.append(
                                    Section(
                                        content=content,
                                        element_type=ElementType.PARAGRAPH,
                                        heading=heading,
                                        heading_level=1 if heading else 0,
                                        page_number=page_no,
                                        metadata={"source": {"parser": PARSER_NAME, "page": page_no}},
                                    )
                                )

                            report.append(
                                {
                                    "page": page_no,
                                    "status": (
                                        PageStatus.TEXT.value if char_count else PageStatus.NEEDS_OCR.value
                                    ),
                                    "chars": char_count,
                                    "lines": len(lines),
                                    "image_area_ratio": 0.0,
                                    "multi_column": False,
                                    "tables": 0,
                                    "reasons": [] if char_count else ["no_content_from_rapidocr"],
                                    "attempts": [PARSER_NAME],
                                    "parsed_by": PARSER_NAME if char_count else None,
                                    "layout_aware": False,
                                }
                            )

                span.set_attribute("pages", total_pages)
                span.set_attribute("sections", len(sections))
                logger.info(
                    "rapidocr_pdf_parser.completed",
                    file=path.name,
                    page_range=page_range,
                    pages=total_pages,
                    sections=len(sections),
                )

                document = Document(
                    id=str(uuid.uuid4()),
                    name=path.name,
                    path=path,
                    doc_type=DocumentType.PDF,
                    size_bytes=path.stat().st_size,
                    mime_type="application/pdf",
                )
                return Ok(
                    ParsedDocument(
                        document=document,
                        sections=sections,
                        page_count=total_pages,
                        images={},
                        language=None,
                        metadata={
                            "parser": PARSER_NAME,
                            "do_ocr": True,
                            "do_table_structure": False,
                            "extract_images": False,
                            "page_range": list(page_range) if page_range else None,
                            "page_report": report,
                        },
                    )
                )
            except Exception as exc:
                logger.error(
                    "rapidocr_pdf_parser.failed",
                    file=path.name,
                    page_range=page_range,
                    error=str(exc),
                )
                return Err(ParseError(f"Failed to OCR PDF '{path.name}'", cause=exc))
