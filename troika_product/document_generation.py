"""In-memory document generators used by the hosted Troika tools."""

from __future__ import annotations

from html import escape
import io
import os
from pathlib import Path
from typing import Any, Callable


def _clean_text(value: Any, *, fallback: str = "", max_chars: int = 500_000) -> str:
    text = str(value if value is not None else fallback).replace("\x00", "").strip()
    if len(text) > max_chars:
        raise ValueError("document text exceeds the technical safety size")
    return text


def _normalized_sections(args: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    title = _clean_text(args.get("title"), fallback="Документ", max_chars=500)
    raw_sections = args.get("sections") or []
    sections: list[tuple[str, str]] = []
    if raw_sections:
        if not isinstance(raw_sections, list) or len(raw_sections) > 200:
            raise ValueError("sections must be a reasonably sized list")
        for raw in raw_sections:
            if not isinstance(raw, dict):
                raise ValueError("each section must be an object")
            heading = _clean_text(raw.get("heading") or raw.get("title"), max_chars=500)
            body = _clean_text(raw.get("body") or raw.get("content"), max_chars=500_000)
            if heading or body:
                sections.append((heading, body))
    else:
        body = _clean_text(args.get("content"), max_chars=1_000_000)
        if body:
            sections.append(("", body))
    return title or "Документ", sections


def generate_docx(args: dict[str, Any]) -> bytes:
    """Create a clean Word document entirely in memory."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt, RGBColor

    title, sections = _normalized_sections(args)
    document = Document()
    section = document.sections[0]
    section.top_margin = Cm(2)
    section.bottom_margin = Cm(2)
    section.left_margin = Cm(2.2)
    section.right_margin = Cm(2.2)

    styles = document.styles
    styles["Normal"].font.name = "Arial"
    styles["Normal"].font.size = Pt(11)
    styles["Title"].font.name = "Arial"
    styles["Title"].font.color.rgb = RGBColor(38, 38, 38)
    styles["Title"].font.size = Pt(22)
    styles["Heading 1"].font.name = "Arial"
    styles["Heading 1"].font.color.rgb = RGBColor(38, 38, 38)
    styles["Heading 1"].font.size = Pt(14)
    styles["Heading 1"].paragraph_format.keep_with_next = True

    heading = document.add_heading(title, level=0)
    heading.alignment = WD_ALIGN_PARAGRAPH.LEFT
    for section_title, body in sections:
        if section_title:
            document.add_heading(section_title, level=1)
        for paragraph_text in body.split("\n\n"):
            paragraph_text = paragraph_text.strip()
            if not paragraph_text:
                continue
            paragraph = document.add_paragraph(paragraph_text)
            paragraph.paragraph_format.space_after = Pt(7)
            paragraph.paragraph_format.line_spacing = 1.15

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _register_pdf_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    candidates = (
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf",
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "segoeui.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
    )
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            pdfmetrics.registerFont(TTFont("TroikaDocumentFont", str(candidate)))
            return "TroikaDocumentFont"
        except Exception:
            continue
    # Built-in Helvetica is safe for Latin text.  If no Unicode font exists,
    # reportlab will still produce a valid file instead of reaching outside.
    return "Helvetica"


def generate_pdf(args: dict[str, Any]) -> bytes:
    """Create a paginated PDF entirely in memory and without remote assets."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    title, sections = _normalized_sections(args)
    font_name = _register_pdf_font()
    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=2 * cm,
        rightMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
        title=title,
        author="Тройка",
    )
    base = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TroikaTitle",
        parent=base["Title"],
        fontName=font_name,
        fontSize=22,
        leading=27,
        textColor=colors.HexColor("#262626"),
        alignment=0,
        spaceAfter=18,
    )
    section_style = ParagraphStyle(
        "TroikaHeading",
        parent=base["Heading1"],
        fontName=font_name,
        fontSize=15,
        leading=19,
        textColor=colors.HexColor("#262626"),
        keepWithNext=True,
        spaceBefore=10,
        spaceAfter=7,
    )
    body_style = ParagraphStyle(
        "TroikaBody",
        parent=base["BodyText"],
        fontName=font_name,
        fontSize=11,
        leading=16,
        textColor=colors.HexColor("#26231F"),
        spaceAfter=7,
    )
    story = [Paragraph(escape(title), title_style)]
    for section_title, body in sections:
        if section_title:
            story.append(Paragraph(escape(section_title), section_style))
        for paragraph_text in body.split("\n\n"):
            paragraph_text = paragraph_text.strip()
            if paragraph_text:
                safe_paragraph = "<br/>".join(
                    escape(line) for line in paragraph_text.splitlines()
                )
                story.extend((Paragraph(safe_paragraph, body_style), Spacer(1, 2)))
    document.build(story)
    return buffer.getvalue()


def generate_pptx(args: dict[str, Any], *, images: dict[int, bytes] | None = None,
                  cancelled: Callable[[], bool] | None = None) -> bytes:
    """Create a bounded, editable 16:9 presentation entirely in memory."""
    from troika_product.presentation_design import build_presentation, validate_presentation_args

    slides = validate_presentation_args(args)
    if images is None and any("image" in slide for slide in slides):
        from troika_product.presentation_images import generate_presentation_images

        images = generate_presentation_images(args, cancelled=cancelled)
    return build_presentation(args, images=images)
