from copy import deepcopy
from io import BytesIO
import json

from jsonschema import validate
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE, MSO_SHAPE_TYPE
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.util import Inches
import pytest

from gateway.session_context import clear_session_override, set_session_override
from tools import troika_documents_tool as documents
from troika_product import presentation_images
from troika_product.development_agent import response_format
from troika_product.development_team import DevelopmentTeam
from troika_product.device_delivery import DeviceDeliveryStore
from troika_product.document_generation import generate_pptx


def _deck():
    return {"title": "Керамика", "slides": [{
        "title": "Керамика", "layout": "custom", "background": "#0F2221",
        "image": {"prompt": "Glazed pottery on a workbench", "alt": "Глазурованная керамика"},
        "elements": [
            {"type": "image", "x": 640, "y": 0, "width": 640, "height": 720},
            {"type": "rectangle", "x": 58, "y": 72, "width": 140, "height": 8, "color": "#E7AE59"},
            {"type": "title", "x": 58, "y": 220, "width": 520, "height": 110,
             "color": "#FFFFFF", "size": 46, "bold": True, "align": "left"},
        ],
    }]}


@pytest.mark.parametrize("legacy_image_field", [False, True])
def test_custom_design_is_discoverable_and_renders_native_objects_with_embedded_image(monkeypatch, legacy_image_field):
    args = _deck()
    slide = args["slides"][0]
    expected_prompt = slide["image"]["prompt"]
    if not legacy_image_field:
        slide["elements"][0].update(slide.pop("image"))
    validate(args, documents.PPTX_SCHEMA["parameters"])
    schema = response_format([{}, {"content": '{"document_task":"pptx"}'}])["json_schema"]["schema"]
    validate(args, schema)
    assert DevelopmentTeam.document_args("pptx", args)["slides"] == args["slides"]

    def generate(prompt, deadline):
        assert prompt == expected_prompt
        output = BytesIO()
        with Image.new("RGB", (768, 512), "#BB8866") as image:
            image.save(output, format="PNG")
        return output.getvalue()

    monkeypatch.setattr(presentation_images, "_generate", generate)
    deck = Presentation(BytesIO(generate_pptx(args)))
    assert len(deck.slides) == 1
    slide = deck.slides[0]
    assert str(slide.background.fill.fore_color.rgb) == "0F2221"
    picture, accent, title = slide.shapes
    assert picture.shape_type == MSO_SHAPE_TYPE.PICTURE
    assert picture.left == Inches(640 / 96) and picture.height == Inches(7.5)
    assert "Глазурованная керамика" in picture._element.xml
    assert accent.auto_shape_type == MSO_SHAPE.RECTANGLE
    assert title.name == "Title" and title.text == "Керамика"
    assert title.top == Inches(220 / 96)


@pytest.mark.parametrize("change, message", [
    ({"width": 641}, "extends beyond"),
    ({"type": "ellipse", "color": "#A0B1C2"}, "requires exactly one image"),
    ({"path": "/tmp/picture.png"}, "invalid custom elements"),
])
def test_invalid_geometry_or_asset_is_rejected_before_provider_call(monkeypatch, change, message):
    args = deepcopy(_deck())
    args["slides"][0]["elements"][0].update(change)
    monkeypatch.setattr(presentation_images, "_generate", lambda *_: pytest.fail("unexpected provider call"))
    with pytest.raises(ValueError, match=message):
        generate_pptx(args)


def test_document_tool_requests_visual_revision_before_creating_dry_deck(monkeypatch):
    store = DeviceDeliveryStore()
    monkeypatch.setattr(documents, "device_deliveries", store)
    headers = {
        "TROIKA_PRODUCT_MODE": "1", "TROIKA_PRODUCT_DELIVERY_MODE": "device",
        "TROIKA_PRODUCT_USER_ID": "one", "TROIKA_PRODUCT_DEVICE_ID": "phone",
        "TROIKA_PRODUCT_TOKEN_ID": "token",
    }
    args = {"title": "Конспект", "slides": [
        {"title": title, "content": "Краткое описание"}
        for title in ("Материал", "Работа", "Результат")
    ]}
    try:
        for name, value in headers.items():
            set_session_override(name, value)
        refused = json.loads(documents._handle_pptx(args))
        accepted = json.loads(documents._handle_pptx({**args, "text_only": True}))
    finally:
        for name in headers:
            clear_session_override(name)
    assert not refused["ok"] and "layout=custom" in refused["message"]
    assert accepted["ok"]
    download = store.get(accepted["artifact"]["id"], "one", "phone")
    assert len(Presentation(BytesIO(download.data)).slides) == 4


def test_custom_text_reduces_to_fit_without_rejecting_the_deck():
    slide = _deck()["slides"][0]
    del slide["image"]
    slide["elements"].pop(0)
    slide["elements"][1].update(height=44, size=48)
    output = Presentation(BytesIO(generate_pptx({"title": "Керамика", "slides": [slide]})))
    title = output.slides[0].shapes[1]
    assert title.text == "Керамика"
    assert 14 <= title.text_frame.paragraphs[0].font.size.pt < 48


def test_custom_title_can_supply_its_text_and_omit_optional_styles():
    slide = {"layout": "custom", "background": "#111111", "elements": [
        {"type": "title", "x": 40, "y": 40, "width": 640, "height": 110, "text": "Керамика"},
        {"type": "right_arrow", "x": 40, "y": 240, "width": 128, "height": 64},
    ]}
    args = {"title": "Керамика", "slides": [slide]}
    validate(args, documents.PPTX_SCHEMA["parameters"])
    result = Presentation(BytesIO(generate_pptx(args)))
    title = result.slides[0].shapes[0]
    assert title.name == "Title" and title.text == "Керамика"
    assert str(title.text_frame.paragraphs[0].font.color.rgb) == "FFFFFF"


def test_short_label_can_fit_in_powerpoint_and_title_can_use_a_text_element():
    slide = {"title": "Керамика", "layout": "custom", "background": "#FFFFFF", "elements": [
        {"type": "text", "x": 40, "y": 40, "width": 640, "height": 110, "text": "Керамика"},
        {"type": "text", "x": 40, "y": 240, "width": 55, "height": 24, "text": "Лепка вручную"},
    ]}
    result = Presentation(BytesIO(generate_pptx({"title": "Керамика", "slides": [slide]})))
    title, label = result.slides[0].shapes
    assert title.name == "Title"
    assert label.text == "Лепка вручную"
    assert label.text_frame.auto_size == MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
