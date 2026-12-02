"""Bounded, editable presentation layouts. No files or remote assets are read."""

from __future__ import annotations

from hashlib import sha256
import io
import math
import re
from collections.abc import Mapping
from typing import Any


LAYOUTS = {"cover", "content", "split", "statement", "process", "timeline", "comparison", "metrics", "chart", "image", "image_cover", "custom"}
CANVAS_WIDTH, CANVAS_HEIGHT = 1280, 720
MAX_ELEMENTS = 36
CUSTOM_SHAPES = ("rectangle", "ellipse", "right_arrow", "down_arrow")
HEX_COLOR = r"^#[0-9A-Fa-f]{6}$"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_DECK_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000


def _object(properties):
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(properties)}


_COLOR_SCHEMA = {"type": "string", "pattern": HEX_COLOR}
_IMAGE_FIELDS = {
    "prompt": {"type": "string", "minLength": 1, "maxLength": 1200},
    "alt": {"type": "string", "minLength": 1, "maxLength": 180},
}
_IMAGE_SCHEMA = _object(_IMAGE_FIELDS)
_POSITION = {
    key: {"type": "integer", "minimum": minimum, "maximum": maximum}
    for key, minimum, maximum in (
        ("x", 0, CANVAS_WIDTH - 1), ("y", 0, CANVAS_HEIGHT - 1),
        ("width", 1, CANVAS_WIDTH), ("height", 1, CANVAS_HEIGHT),
    )
}
def _enum(*values):
    return {"type": "string", "enum": list(values)}


_TEXT_STYLE = {
    "color": _COLOR_SCHEMA,
    "size": {"type": "integer", "minimum": 14, "maximum": 72, "description": "PowerPoint points."},
    "bold": {"type": "boolean"},
    "align": _enum("left", "center", "right"),
}
CUSTOM_BACKGROUND_SCHEMA = {**_COLOR_SCHEMA, "description": "Full-slide background, as #RRGGBB."}
CUSTOM_ELEMENTS_SCHEMA = {
    "type": "array", "minItems": 1, "maxItems": MAX_ELEMENTS,
    "description": (
        "Editable slide elements in back-to-front order on a 1280×720 canvas. Coordinates "
        "start at the top left. Use a title element to place the slide title explicitly. "
        "Use at most one image element. Set its frame, image prompt and alt together."
    ),
    "items": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "type": _enum("title", "text", *CUSTOM_SHAPES, "image"),
            **_POSITION, **_TEXT_STYLE, **_IMAGE_FIELDS,
            "text": {"type": "string", "minLength": 1, "maxLength": 500},
        },
        "required": ["type", *_POSITION],
    },
}
_STRICT_ELEMENTS_SCHEMA = {
    **CUSTOM_ELEMENTS_SCHEMA,
    "items": {"anyOf": [
        _object({"type": _enum("title"), **_POSITION, **_TEXT_STYLE}),
        _object({"type": _enum("text"), **_POSITION, **_TEXT_STYLE,
                 "text": {"type": "string", "minLength": 1, "maxLength": 500}}),
        _object({"type": _enum(*CUSTOM_SHAPES), **_POSITION, "color": _COLOR_SCHEMA}),
        _object({"type": _enum("image"), **_POSITION, **_IMAGE_FIELDS}),
        _object({"type": _enum("image"), **_POSITION}),
    ]},
}
_CUSTOM_SLIDE = {
    "layout": _enum("custom"),
    "title": {"type": "string", "minLength": 1, "maxLength": 120},
    "background": CUSTOM_BACKGROUND_SCHEMA,
    "elements": CUSTOM_ELEMENTS_SCHEMA,
}
_STRUCTURED_SLIDE = {**_CUSTOM_SLIDE, "elements": _STRICT_ELEMENTS_SCHEMA}
CUSTOM_SLIDE_SCHEMAS = [_object(_STRUCTURED_SLIDE), _object({**_STRUCTURED_SLIDE, "image": _IMAGE_SCHEMA})]


def describe_schema_error(error):
    """Provide repair coordinates without returning the rejected argument values."""
    location = ".".join(map(str, error.absolute_path)) or "arguments"
    if error.validator == "required":
        missing = [key for key in error.validator_value if key not in error.instance]
        return f"{location} is missing: {', '.join(missing)}"
    if error.validator == "anyOf":
        return f"{location} must match the fields for one element type"
    if error.validator == "maxItems":
        return f"{location} allows at most {error.validator_value} entries"
    return f"{location} must match the schema constraint {error.validator}"


def _text(value: Any, field: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    if len(value) > limit or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
        raise ValueError(f"{field} is too long or contains invalid characters")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{field} must not be empty")
    return value


def _items(value: Any, layout: str) -> list[dict[str, str]]:
    minimum, maximum = {"process": (2, 6), "timeline": (2, 6), "comparison": (2, 3), "metrics": (1, 4)}[layout]
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"{layout} items must contain {minimum} to {maximum} entries")
    result = []
    for item in value:
        if not isinstance(item, dict) or set(item) - {"label", "description", "value"}:
            raise ValueError("each visual item must contain only label, description and value")
        label = _text(item.get("label"), "item label", 56, required=True)
        description = _text(item.get("description"), "item description", 180)
        value = _text(item.get("value"), "item value", 32, required=layout in {"timeline", "metrics"})
        if layout == "metrics" and not any(character.isdigit() for character in value):
            raise ValueError("metric values must contain supplied numeric information")
        result.append({"label": label, "description": description, "value": value})
    return result


def _chart(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - {"type", "categories", "series", "unit", "source"}:
        raise ValueError("chart must contain type, categories, series and optional unit/source")
    kind = value.get("type", "column")
    if not isinstance(kind, str) or kind not in {"bar", "column", "line"}:
        raise ValueError("chart type must be bar, column or line")
    categories = value.get("categories")
    series = value.get("series")
    if not isinstance(categories, list) or not 2 <= len(categories) <= 8:
        raise ValueError("chart requires 2 to 8 categories")
    categories = [_text(item, "chart category", 36, required=True) for item in categories]
    if len(set(categories)) != len(categories):
        raise ValueError("chart category labels must be distinct")
    if not isinstance(series, list) or not 1 <= len(series) <= 3:
        raise ValueError("chart requires 1 to 3 supplied series")
    normalized = []
    for item in series:
        if not isinstance(item, dict) or set(item) - {"name", "values"}:
            raise ValueError("each chart series requires a name and values")
        name = _text(item.get("name"), "chart series name", 40, required=True)
        values = item.get("values")
        if not isinstance(values, list) or len(values) != len(categories):
            raise ValueError("chart values must match the category count")
        if any(isinstance(number, bool) or not isinstance(number, (int, float)) or
               abs(number) > 1_000_000_000_000 or not math.isfinite(number) for number in values):
            raise ValueError("chart values must be finite supplied numbers within +/- 1e12")
        normalized.append({"name": name, "values": values})
    if len({item["name"] for item in normalized}) != len(normalized):
        raise ValueError("chart series names must be distinct")
    category_width = 2.6 if kind == "bar" else 9.5 / len(categories)
    if any(_wrapped_lines(label, category_width, 12) > 1 for label in categories):
        raise ValueError("chart category labels are too long; use shorter labels")
    return {"type": kind, "categories": categories, "series": normalized,
            "unit": _text(value.get("unit"), "chart unit", 20),
            "source": _text(value.get("source"), "chart source", 120)}


def _image(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"prompt", "alt"}:
        raise ValueError("image requires only a generation prompt and alternative text")
    return {
        "prompt": _text(value["prompt"], "image prompt", 1200, required=True),
        "alt": _text(value["alt"], "image alternative text", 180, required=True),
    }


def _custom_slide(raw: dict[str, Any]) -> dict[str, Any]:
    from jsonschema import Draft7Validator

    schema = _object({**_CUSTOM_SLIDE, "image": _IMAGE_SCHEMA})
    schema["required"] = ["layout", "background", "elements"]
    validator = Draft7Validator(schema)
    if error := next(validator.iter_errors(raw), None):
        raise ValueError(f"invalid custom {describe_schema_error(error)}")
    title_elements = [element for element in raw["elements"] if element["type"] == "title"]
    if len(title_elements) > 1:
        raise ValueError("each custom slide accepts one title element")
    title_element = title_elements[0] if title_elements else {}
    title = _text(raw.get("title") or title_element.get("text"), "slide title", 120, required=True)
    rgb = [int(raw["background"][offset:offset + 2], 16) for offset in (1, 3, 5)]
    luminance = sum(channel * weight for channel, weight in zip(rgb, (0.2126, 0.7152, 0.0722)))
    foreground = "#FFFFFF" if luminance < 128 else "#1F2126"
    elements = []
    for position, element in enumerate(raw["elements"], 1):
        kind = element["type"]
        if element["x"] + element["width"] > CANVAS_WIDTH or element["y"] + element["height"] > CANVAS_HEIGHT:
            raise ValueError(f"custom element {position} extends beyond the 1280×720 slide")
        if kind in {"title", "text"}:
            is_title = kind == "title"
            value = title if is_title else _text(element.get("text"), "element text", 500, required=True)
            width, height = element["width"] / 96, element["height"] / 96
            size = element.get("size", 32 if is_title else 20)
            minimum = 11 if not is_title and len(value) <= 55 else 14
            fitted = next((pt for pt in range(int(size), minimum - 1, -1)
                           if _fits(value, width, pt, height)), None)
            autofit = fitted is None and minimum == 11 and element["width"] >= 42 and element["height"] >= 20
            if fitted is None:
                if not autofit:
                    raise ValueError(f"custom element {position} text does not fit; "
                                     "enlarge width or height, or shorten its text")
                fitted = minimum
            element = {"color": foreground, "bold": is_title, "align": "left",
                       **element, "text": value, "size": fitted, "autofit": autofit}
        elif kind in CUSTOM_SHAPES and "color" not in element:
            element = {**element, "color": foreground}
        elements.append(element)
    result = {**raw, "title": title, "elements": elements}
    frames = [element for element in elements if element["type"] == "image"]
    if len(frames) > 1 or ("image" in raw and not frames):
        raise ValueError("a custom slide image requires exactly one image element")
    if frames:
        frame = frames[0]
        result["image"] = _image({"prompt": frame["prompt"], "alt": frame.get("alt", title)}
                                 if "prompt" in frame else raw.get("image"))
    return result


def _slide(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("each slide must be an object")
    if raw.get("layout") == "custom":
        return _custom_slide(raw)
    if set(raw) - {"title", "layout", "content", "body", "bullets", "items", "chart", "image"}:
        raise ValueError("unsupported slide fields; remote assets and links are not supported")
    title = _text(raw.get("title"), "slide title", 120) or f"Слайд {index}"
    bullets = raw.get("bullets", [])
    if not isinstance(bullets, list) or len(bullets) > 6:
        raise ValueError("slide bullets must be a list of at most 6 entries")
    lines = [_text(item, "slide bullet", 500, required=True) for item in bullets]
    if not lines:
        content = _text(raw.get("content", raw.get("body")), "slide content", 2000)
        lines = [line.strip() for line in content.splitlines() if line.strip()]
    if len(lines) > 6:
        raise ValueError("slide has too much text; split it into multiple slides")
    layout = raw.get("layout")
    if layout is None:
        if raw.get("image") is not None:
            layout = "image"
        elif raw.get("chart") is not None:
            layout = "chart"
        elif raw.get("items"):
            items = raw["items"]
            layout = "metrics" if isinstance(items, list) and all(isinstance(item, dict) and item.get("value") for item in items) else "comparison"
        else:
            layout = "statement" if len(lines) == 1 and len(lines[0]) <= 150 else "content"
    if not isinstance(layout, str) or layout not in LAYOUTS:
        raise ValueError("unsupported slide layout")
    result = {"title": title, "layout": layout, "lines": lines}
    if layout in {"image", "image_cover"}:
        if raw.get("items") is not None or raw.get("chart") is not None:
            raise ValueError("image slides do not accept items or chart data")
        result["image"] = _image(raw.get("image"))
    elif layout in {"process", "timeline", "comparison", "metrics"}:
        if lines or raw.get("chart") is not None or raw.get("image") is not None:
            raise ValueError("visual item slides use items instead of bullets/content/chart")
        result["items"] = _items(raw.get("items"), layout)
    elif layout == "chart":
        if lines or raw.get("items") is not None or raw.get("image") is not None:
            raise ValueError("chart slides use chart data instead of bullets/content/items")
        result["chart"] = _chart(raw.get("chart"))
    elif raw.get("items") is not None or raw.get("chart") is not None or raw.get("image") is not None:
        raise ValueError("choose a visual layout for items or chart data")
    return result


def _image_bytes(data: bytes) -> bytes:
    """Decode bounded generated pixels and strip all source metadata in RAM."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_IMAGE_BYTES:
        raise ValueError("generated image must be nonempty bytes within 8 MiB")
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in {"PNG", "JPEG", "WEBP"} or getattr(source, "n_frames", 1) != 1:
                raise ValueError("generated image must be a single PNG, JPEG or WebP")
            width, height = source.size
            if not 128 <= width <= 4096 or not 128 <= height <= 4096 or width * height > MAX_IMAGE_PIXELS:
                raise ValueError("generated image dimensions exceed the allowed bounds")
            source.load()
            oriented = ImageOps.exif_transpose(source)
            rgba = oriented.convert("RGBA")
            clean = Image.new("RGB", rgba.size, "white")
            clean.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            clean.save(output, format="JPEG", quality=90, subsampling=0)
            clean.close()
            rgba.close()
            if oriented is not source:
                oriented.close()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError("generated image could not be decoded safely") from error
    result = output.getvalue()
    if len(result) > MAX_IMAGE_BYTES:
        raise ValueError("normalized generated image exceeds 8 MiB")
    return result


def _wrapped_lines(text: str, width: float, size: float) -> int:
    # Conservative Arial widths, including Cyrillic and wide uppercase glyphs.
    limit = (width - 0.12) * 72 / size
    def units(word: str) -> float:
        return sum(1.05 if char in "MWШЩЖЮФ@%" else 0.32 if char in "ilI1.,:!|' " else 0.7 for char in word)
    count = 0
    for paragraph in text.split("\n"):
        used = 0.0
        count += 1
        for word in paragraph.split():
            length = units(word)
            if length > limit:
                raise ValueError("slide contains an unbreakable word; shorten it")
            if used and used + 0.32 + length > limit:
                count += 1
                used = length
            else:
                used += length + (0.32 if used else 0)
    return count


def _fits(value, width, size, height):
    try:
        return _wrapped_lines(value, width, size) * size * 1.2 <= (height - 0.08) * 72
    except ValueError:
        return False


def validate_presentation_args(args: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate model content without generating or decoding any image."""
    if not isinstance(args, dict):
        raise ValueError("presentation arguments must be an object")
    if set(args) - {"title", "slides", "include_cover", "filename", "text_only"}:
        raise ValueError("unsupported presentation fields; external assets are not supported")
    _text(args.get("title"), "presentation title", 160)
    if not isinstance(args.get("include_cover", True), bool):
        raise ValueError("include_cover must be a boolean")
    if not isinstance(args.get("text_only", False), bool):
        raise ValueError("text_only must be a boolean")
    slides = args.get("slides")
    if not isinstance(slides, list) or not 1 <= len(slides) <= 100:
        raise ValueError("slides must contain 1 to 100 entries")
    normalized = []
    for index, raw in enumerate(slides, 1):
        try:
            normalized.append(_slide(raw, index))
        except ValueError as error:
            raise ValueError(f"Slide {index}: {error}") from None
    return normalized


def validate_presentation_visuals(args: dict[str, Any]) -> None:
    """Ask the conversational author to revise multi-slide text drafts."""
    slides = validate_presentation_args(args)
    if args.get("text_only"):
        return
    content = [slide for slide in slides if slide["layout"] not in {"cover", "image_cover"}]

    def has_visual(slide):
        if slide["layout"] == "custom":
            return any(element["type"] not in {"title", "text"} for element in slide["elements"])
        return slide["layout"] in {"image", "image_cover", "process", "timeline", "comparison", "metrics", "chart"}

    if len(content) >= 3 and not any(has_visual(slide) for slide in slides):
        raise ValueError(
            "Презентация состоит только из текстовых макетов. Добавь слайды layout=custom "
            "с содержательными иллюстрациями или схемами, либо используй process, comparison "
            "или chart по смыслу. text_only=true используй по явной просьбе пользователя."
        )


def build_presentation(args: dict[str, Any], *, images: Mapping[int, bytes] | None = None) -> bytes:
    """Build editable PowerPoint geometry and native charts in RAM."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION, XL_MARKER_STYLE
    from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
    from pptx.util import Inches, Pt

    slides = validate_presentation_args(args)
    title = _text(args.get("title"), "presentation title", 160) or "Презентация"
    include_cover = args.get("include_cover", all(spec["layout"] != "custom" for spec in slides))
    # Keys refer to zero-based positions in the supplied slides, independent of
    # the automatic cover. Binary assets never enter the model's JSON contract.
    image_positions = {index for index, spec in enumerate(slides) if "image" in spec}
    if images is None:
        images = {}
    if not isinstance(images, Mapping) or any(type(index) is not int for index in images):
        raise ValueError("generated images must be indexed by integer slide positions")
    if set(images) != image_positions:
        raise ValueError("every image slide requires its generated image; extra images are not accepted")
    if any(not isinstance(data, bytes) for data in images.values()) or sum(len(data) for data in images.values()) > MAX_DECK_IMAGE_BYTES:
        raise ValueError("generated deck image bytes exceed the allowed bounds")
    generated_images, normalized_size = {}, 0
    for index, data in images.items():
        image = _image_bytes(data)
        normalized_size += len(image)
        if normalized_size > MAX_DECK_IMAGE_BYTES:
            raise ValueError("normalized deck image bytes exceed the allowed bounds")
        generated_images[index] = image
    presentation = Presentation()
    presentation.slide_width, presentation.slide_height = Inches(CANVAS_WIDTH / 96), Inches(CANVAS_HEIGHT / 96)
    # One restrained palette per deck, chosen deterministically from its title:
    # (accent, dark cover, light tint, secondary accent).
    palettes = (
        ((31, 138, 91), (16, 38, 29), (234, 245, 239), (126, 203, 166)),
        ((67, 82, 201), (22, 27, 51), (237, 239, 251), (150, 162, 240)),
        ((201, 83, 58), (42, 25, 21), (251, 238, 233), (238, 160, 140)),
        ((15, 124, 140), (14, 36, 41), (229, 243, 245), (110, 196, 208)),
    )
    accent_rgb, dark_rgb, tint_rgb, accent2_rgb = palettes[int(sha256(title.encode("utf-8")).hexdigest(), 16) % len(palettes)]
    accent, dark, tint, accent2 = (RGBColor(*value) for value in (accent_rgb, dark_rgb, tint_rgb, accent2_rgb))
    ink, muted, white = RGBColor(30, 33, 38), RGBColor(96, 102, 112), RGBColor(255, 255, 255)
    on_dark = RGBColor(208, 214, 222)

    def page(background=None):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = white if background is None else background
        return slide

    def text(slide, value, x, y, width, height, size=21, bold=False, color=None, align=PP_ALIGN.LEFT, *, autofit=False):
        if not value:
            return
        sizes = size if isinstance(size, tuple) else (size,)
        chosen = sizes[-1] if autofit else next((option for option in sizes if _fits(value, width, option, height)), None)
        if chosen is None:
            _wrapped_lines(value, width, sizes[-1])  # surfaces unbreakable-word errors
            raise ValueError("slide text does not fit its layout; shorten it or split the slide")
        shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(width), Inches(height))
        frame = shape.text_frame
        frame.word_wrap = True
        frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE if autofit else MSO_AUTO_SIZE.NONE
        frame.margin_left = frame.margin_right = Inches(0.06)
        frame.margin_top = frame.margin_bottom = Inches(0.04)
        paragraph = frame.paragraphs[0]
        paragraph.text = value
        paragraph.alignment = align
        paragraph.line_spacing = 1.2
        paragraph.font.name, paragraph.font.size = "Arial", Pt(chosen)
        paragraph.font.bold, paragraph.font.color.rgb = bold, color or ink
        return shape

    def box(slide, x, y, width, height, color, *, rounded=False, oval=False, kind=None):
        if kind is None:
            kind = MSO_SHAPE.OVAL if oval else MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE
        shape = slide.shapes.add_shape(kind, Inches(x), Inches(y), Inches(width), Inches(height))
        if rounded:
            shape.adjustments[0] = 0.06
        shape.fill.solid()
        shape.fill.fore_color.rgb = color
        shape.line.fill.background()
        shape.shadow.inherit = False
        return shape

    def badge(slide, value, x, y, diameter):
        shape = box(slide, x, y, diameter, diameter, accent, oval=True)
        frame = shape.text_frame
        frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
        frame.vertical_anchor = MSO_ANCHOR.MIDDLE
        paragraph = frame.paragraphs[0]
        paragraph.text = value
        paragraph.alignment = PP_ALIGN.CENTER
        paragraph.font.name, paragraph.font.size = "Arial", Pt(15)
        paragraph.font.bold, paragraph.font.color.rgb = True, white

    def line(slide, x1, y1, x2, y2, color=None, weight=1.0):
        shape = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(x1), Inches(y1), Inches(x2), Inches(y2))
        shape.line.color.rgb, shape.line.width = color or RGBColor(200, 204, 210), Pt(weight)

    def picture(slide, data, alt, x, y, width, height):
        image = slide.shapes.add_picture(io.BytesIO(data), Inches(x), Inches(y), Inches(width), Inches(height))
        source_width, source_height = image.image.size
        source_ratio, target_ratio = source_width / source_height, width / height
        if source_ratio > target_ratio:
            image.crop_left = image.crop_right = (1 - target_ratio / source_ratio) / 2
        else:
            image.crop_top = image.crop_bottom = (1 - source_ratio / target_ratio) / 2
        image._element.nvPicPr.cNvPr.set("descr", alt)

    def cover_slide(heading, lines):
        slide = page(dark)
        box(slide, 9.15, 1.15, 3.6, 3.6, accent, oval=True)
        box(slide, 8.35, 4.25, 1.9, 1.9, accent2, oval=True)
        box(slide, 11.3, 5.2, 0.9, 0.9, tint, oval=True)
        box(slide, 0.9, 1.45, 1.1, 0.09, accent2)
        text(slide, heading, 0.9, 1.8, 7.2, 2.6, (36, 32, 28, 24), True, white)
        text(slide, "\n".join(lines), 0.9, 4.6, 7.0, 2.1, (20, 18, 16), color=on_dark)

    def header(slide, heading):
        box(slide, 0.85, 0.68, 0.11, 0.62, accent)
        text(slide, heading, 1.12, 0.55, 11.33, 1.25, (28, 26, 24), True)

    def bullet_cards(slide, lines):
        count = len(lines)
        columns = count if count <= 3 else 2 if count == 4 else 3
        rows = math.ceil(count / columns)
        gap, top, area_height = 0.3, 2.05, 4.5
        width = (11.6 - gap * (columns - 1)) / columns
        height = (area_height - gap * (rows - 1)) / rows
        sizes = (20, 18, 16)
        if not all(any(_fits(value, width - 0.5, size, height - 0.85) for size in sizes) for value in lines):
            return False
        for position, value in enumerate(lines):
            x = 0.85 + (position % columns) * (width + gap)
            y = top + (position // columns) * (height + gap)
            box(slide, x, y, width, height, tint, rounded=True)
            box(slide, x, y, 0.09, height, accent)
            text(slide, f"{position + 1:02d}", x + 0.25, y + 0.18, width - 0.5, 0.5, 17, True, accent)
            text(slide, value, x + 0.25, y + 0.72, width - 0.5, height - 0.85, sizes)
        return True

    def text_column(slide, value, x, y, width, height, sizes=(21, 19, 17)):
        box(slide, x, y + 0.05, 0.06, height - 0.1, accent)
        text(slide, value, x + 0.3, y, width - 0.3, height, sizes)

    if include_cover:
        cover_slide(title, [])

    for index, spec in enumerate(slides, 1):
        layout = spec["layout"]
        if layout == "custom":
            slide = page(RGBColor.from_string(spec["background"][1:].upper()))
            shape_types = {"rectangle": MSO_SHAPE.RECTANGLE, "ellipse": MSO_SHAPE.OVAL,
                           "right_arrow": MSO_SHAPE.RIGHT_ARROW, "down_arrow": MSO_SHAPE.DOWN_ARROW}
            alignment = {"left": PP_ALIGN.LEFT, "center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT}
            has_title = any(element["type"] == "title" for element in spec["elements"])
            for element in spec["elements"]:
                kind = element["type"]
                geometry = [element[key] / 96 for key in ("x", "y", "width", "height")]
                if kind == "image":
                    picture(slide, generated_images[index - 1], spec["image"]["alt"], *geometry)
                else:
                    color = RGBColor.from_string(element["color"][1:].upper())
                    if kind in {"title", "text"}:
                        shape = text(slide, element["text"], *geometry, element["size"], element["bold"],
                                     color, alignment[element["align"]], autofit=element["autofit"])
                        if kind == "title" or (not has_title and element["text"] == spec["title"]):
                            shape.name = "Title"
                    else:
                        box(slide, *geometry, color, kind=shape_types[kind])
            continue
        if layout == "cover":
            cover_slide(spec["title"], spec["lines"])
            continue
        slide = page()
        if layout == "image_cover":
            picture(slide, generated_images[index - 1], spec["image"]["alt"], 7.15, 0.6, 5.33, 6.1)
            box(slide, 0.85, 1.0, 1.1, 0.09, accent)
            text(slide, spec["title"], 0.85, 1.3, 5.7, 2.4, (32, 28, 24), True)
            text(slide, "\n\n".join(spec["lines"]), 0.85, 3.95, 5.7, 2.4, (20, 18, 16), color=muted)
        else:
            header(slide, spec["title"])
            if layout == "image":
                picture(slide, generated_images[index - 1], spec["image"]["alt"], 0.85, 2.0, 7.1, 4.35)
                text_column(slide, "\n\n".join(spec["lines"]), 8.25, 2.1, 4.2, 4.25, (21, 19, 17))
            elif layout == "statement":
                lines = spec["lines"]
                box(slide, 0.85, 2.0, 11.6, 4.45, tint, rounded=True)
                box(slide, 0.85, 2.0, 0.12, 4.45, accent)
                text(slide, "«", 1.25, 2.1, 0.9, 1.2, 66, True, accent)
                sizes = (32, 28, 24, 21) if len(lines) == 1 else (21, 19, 17)
                text(slide, "\n\n".join(lines), 2.15, 2.35, 9.95, 3.85, sizes)
            elif layout == "split" and len(spec["lines"]) > 1:
                lines = spec["lines"]
                middle = (len(lines) + 1) // 2
                for column, values in enumerate((lines[:middle], lines[middle:])):
                    x = 0.85 if column == 0 else 6.8
                    box(slide, x, 2.05, 5.65, 4.45, tint, rounded=True)
                    box(slide, x, 2.05, 5.65, 0.09, accent)
                    text(slide, "\n\n".join(values), x + 0.3, 2.4, 5.05, 3.95, (21, 19, 17))
            elif layout in {"content", "split"}:
                lines = spec["lines"]
                if not (2 <= len(lines) <= 6 and bullet_cards(slide, lines)):
                    text_column(slide, "\n\n".join(lines), 0.85, 2.1, 11.6, 4.3)
            elif layout in {"process", "timeline"}:
                items = spec["items"]
                width = 11.6 / len(items)
                diameter = 0.62
                line(slide, 0.85 + diameter / 2, 3.05, 0.85 + (len(items) - 1) * width + diameter / 2, 3.05, accent2, 2.25)
                for position, item in enumerate(items):
                    x = 0.85 + position * width
                    inner = width - 0.18
                    if item["value"]:
                        text(slide, item["value"], x, 2.0, inner, 0.6, (19, 16, 14), True, accent)
                    badge(slide, f"{position + 1}", x, 2.74, diameter)
                    box(slide, x, 3.6, inner, 2.85, tint, rounded=True)
                    text(slide, item["label"], x + 0.15, 3.72, inner - 0.3, 1.15, (20, 18, 16, 14), True)
                    text(slide, item["description"], x + 0.15, 4.9, inner - 0.3, 1.45, (16, 14, 12), color=muted)
            elif layout in {"comparison", "metrics"}:
                items = spec["items"]
                gap = 0.3
                width = (11.6 - gap * (len(items) - 1)) / len(items)
                for position, item in enumerate(items):
                    x = 0.85 + position * (width + gap)
                    inner = width - 0.5
                    box(slide, x, 2.05, width, 4.45, tint, rounded=True)
                    box(slide, x, 2.05, width, 0.09, accent)
                    if layout == "metrics":
                        text(slide, item["value"], x + 0.25, 2.35, inner, 1.25, (40, 34, 28, 24), True, accent)
                        text(slide, item["label"], x + 0.25, 3.7, inner, 1.0, (20, 18, 16), True)
                        text(slide, item["description"], x + 0.25, 4.85, inner, 1.5, (16, 14, 12), color=muted)
                    else:
                        text(slide, item["label"], x + 0.25, 2.35, inner, 1.0, (22, 20, 18), True)
                        text(slide, item["value"], x + 0.25, 3.4, inner, 0.85, (28, 24, 20), True, accent)
                        text(slide, item["description"], x + 0.25, 4.4 if item["value"] else 3.4, inner,
                             1.95 if item["value"] else 2.95, (18, 16, 14), color=muted)
            else:
                spec_chart = spec["chart"]
                data = CategoryChartData()
                data.categories = spec_chart["categories"]
                for series in spec_chart["series"]:
                    data.add_series(series["name"], series["values"])
                kind = {"bar": XL_CHART_TYPE.BAR_CLUSTERED, "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
                        "line": XL_CHART_TYPE.LINE_MARKERS}[spec_chart["type"]]
                chart = slide.shapes.add_chart(kind, Inches(0.9), Inches(2.0), Inches(11.5), Inches(4.35), data).chart
                chart.has_title = False
                chart.has_legend = len(spec_chart["series"]) > 1
                if chart.has_legend:
                    chart.legend.position = XL_LEGEND_POSITION.BOTTOM
                    chart.legend.include_in_layout = False
                    chart.legend.font.name, chart.legend.font.size = "Arial", Pt(12)
                for axis in (chart.category_axis, chart.value_axis):
                    axis.tick_labels.font.name, axis.tick_labels.font.size = "Arial", Pt(12)
                    axis.tick_labels.font.color.rgb = muted
                chart.value_axis.has_major_gridlines = True
                chart.value_axis.major_gridlines.format.line.color.rgb = RGBColor(225, 225, 225)
                chart.value_axis.tick_labels.number_format = 'General'
                for position, series in enumerate(chart.series):
                    color = (accent, dark, accent2)[position]
                    series.format.fill.solid()
                    series.format.fill.fore_color.rgb = color
                    series.format.line.color.rgb = color
                    if spec_chart["type"] == "line":
                        series.format.line.width = Pt(2.5)
                        series.marker.style = XL_MARKER_STYLE.CIRCLE
                        series.marker.size = 7
                        series.marker.format.fill.solid()
                        series.marker.format.fill.fore_color.rgb = color
                        series.marker.format.line.color.rgb = color
                note = ". ".join(value for value in (spec_chart["unit"], spec_chart["source"]) if value)
                text(slide, note, 0.9, 6.48, 10.8, 0.38, 11, color=muted)
        box(slide, 0.85, 6.98, 0.35, 0.05, accent)
        text(slide, str(index), 11.85, 6.85, 0.6, 0.32, 11, color=muted, align=PP_ALIGN.RIGHT)
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()
