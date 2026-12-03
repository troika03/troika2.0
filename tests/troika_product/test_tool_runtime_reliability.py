"""Regression tests for the hosted capability catalogue and tool receipts."""

import asyncio
import json
import sys

import pytest
from mcp.types import CallToolResult, ListToolsResult, Tool

from agent.display import _detect_tool_failure
from model_tools import get_tool_definitions
from tests.tools.conftest import register_all_web_providers
from tools.registry import invalidate_check_fn_cache
from troika_product import capabilities, mcp_connector


def test_gateway_keeps_discovered_arguments_open_in_the_model_schema(monkeypatch):
    monkeypatch.setenv("TROIKA_PRODUCT_MODE", "1")
    definitions = get_tool_definitions(enabled_toolsets=[capabilities.ROUTER_TOOLSET], quiet_mode=True)
    gateway = next(item["function"] for item in definitions if item["function"]["name"] == capabilities.CALL_TOOL)
    arguments = gateway["parameters"]["properties"]["arguments"]
    assert arguments["type"] == "object"
    assert arguments["additionalProperties"] is True


@pytest.mark.parametrize(("search_configured", "extract_configured"), [
    (True, False),
    (False, True),
])
def test_web_extract_availability_uses_its_own_provider(
    monkeypatch, search_configured, extract_configured,
):
    from agent import web_search_registry
    from tools import web_tools

    register_all_web_providers()
    monkeypatch.setenv("TROIKA_PRODUCT_MODE", "1")
    config = {"backend": "searxng", "extract_backend": "tavily"}
    monkeypatch.setattr(web_tools, "_load_web_config", lambda: config)
    monkeypatch.setattr(web_search_registry, "_read_config_key", lambda _, key: config.get(key))
    if search_configured:
        monkeypatch.setenv("SEARXNG_URL", "https://search.example")
    else:
        monkeypatch.delenv("SEARXNG_URL", raising=False)
    if extract_configured:
        monkeypatch.setenv("TAVILY_API_KEY", "fixture-key")
    else:
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    try:
        invalidate_check_fn_cache()
        schemas = capabilities.available_schemas()
        assert ("web_search" in schemas) is search_configured
        assert ("web_extract" in schemas) is extract_configured
        if extract_configured:
            provider = web_search_registry.get_provider("tavily")
            monkeypatch.setattr(provider, "extract", lambda urls, format: [
                {"url": url, "content": "Fixture page"} for url in urls
            ])
            monkeypatch.setattr(web_tools, "is_safe_url", lambda url: True)
            result = asyncio.run(web_tools.web_extract_tool(
                ["https://example.com/"], use_llm_processing=False,
            ))
            assert json.loads(result)["results"][0]["content"] == "Fixture page"
            monkeypatch.setattr(provider, "extract", lambda urls, format: [
                {"url": url, "content": "", "error": "Provider error"} for url in urls
            ])
            result = asyncio.run(web_tools.web_extract_tool(
                ["https://example.com/"], use_llm_processing=False,
            ))
            assert json.loads(result)["success"] is False
    finally:
        invalidate_check_fn_cache()
        web_search_registry._reset_for_tests()


def test_search_override_is_available_without_shared_backend_credentials(monkeypatch):
    from tools import web_tools

    monkeypatch.setattr(web_tools, "_load_web_config", lambda: {
        "backend": "tavily", "search_backend": "searxng",
    })
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("SEARXNG_URL", "https://search.example")
    assert web_tools.check_web_api_key()


def test_missing_pdf_dependency_does_not_hide_word_powerpoint_or_projects(monkeypatch):
    monkeypatch.setitem(sys.modules, "reportlab", None)
    invalidate_check_fn_cache()
    try:
        definitions = get_tool_definitions(enabled_toolsets=["troika-product"])
        names = {item["function"]["name"] for item in definitions}
        assert {"troika_create_docx", "troika_create_pptx", "troika_create_project"} <= names
        assert "troika_create_pdf" not in names
    finally:
        invalidate_check_fn_cache()


def test_mcp_follows_cursor_and_filters_all_pages(monkeypatch):
    entry = {"id": "paged-test", "tools": ["reviewed"]}
    monkeypatch.setattr(mcp_connector, "_cache", {})
    calls = []

    class Session:
        async def list_tools(self, *, params=None):
            cursor = params.cursor if params else None
            calls.append(cursor)
            tool = Tool(name="reviewed" if cursor else "outside_allowlist", inputSchema={"type": "object"})
            return ListToolsResult(tools=[tool], nextCursor=None if cursor else "second")

    monkeypatch.setattr(mcp_connector, "_call", lambda entry, owner, action: asyncio.run(action(Session())))
    assert [tool["name"] for tool in mcp_connector.list_tools(entry)] == ["mcp:paged-test/reviewed"]
    assert calls == [None, "second"]
    mcp_connector.list_tools(entry)
    assert calls == [None, "second"]


def test_mcp_repeated_cursor_does_not_cache_partial_tools(monkeypatch):
    monkeypatch.setattr(mcp_connector, "_cache", {})

    class Session:
        async def list_tools(self, *, params=None):
            return ListToolsResult(tools=[], nextCursor="again")

    monkeypatch.setattr(mcp_connector, "_call", lambda entry, owner, action: asyncio.run(action(Session())))
    with pytest.raises(mcp_connector.MCPUnavailable):
        mcp_connector.list_tools({"id": "cursor-loop"})
    assert not mcp_connector._cache


def test_mcp_returns_structured_only_content_as_text(monkeypatch):
    result = CallToolResult(content=[], structuredContent={"count": 2})
    monkeypatch.setattr(mcp_connector, "_call", lambda entry, owner, action: result)
    receipt = mcp_connector.call_tool({"id": "structured-test"}, "count", {})
    assert json.loads(receipt["content"]) == {"count": 2}


@pytest.mark.parametrize(("source", "payload", "failed"), [
    (None, {"ok": False, "routed_tool": "troika_reminder", "result": {"ok": False}}, True),
    ("web_search", {"ok": True, "routed_tool": "web_extract", "result": {"error": None}}, False),
    ("mcp", {"ok": False, "routed_tool": "mcp:example/read", "result": {"is_error": True}}, True),
    ("mcp", {"ok": True, "routed_tool": "mcp:example/read", "result": {"content": "failed"}}, False),
])
def test_routed_tool_activity_uses_receipt_status(source, payload, failed):
    from troika_product.extensions import wrap_external

    raw = json.dumps(payload)
    if source == "mcp":
        raw = wrap_external(raw)
    elif source == "web_search":
        raw = '<untrusted_tool_result source="web_search">\nExternal data\n\n' + raw + '\n</untrusted_tool_result>'
    assert _detect_tool_failure(capabilities.CALL_TOOL, raw)[0] is failed
