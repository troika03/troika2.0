"""Approved control of the owner's phone or PC: boundaries, not catalogues."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from troika_product import device_control as control
from troika_product.feature_policy import FORBIDDEN_PRODUCT_TOOLS, product_toolsets


def _device(device_id, platform, status="active"):
    return SimpleNamespace(id=device_id, platform=platform, status=status)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_toolset_joins_the_product_only_behind_its_flag():
    base = product_toolsets(screen_snapshot_enabled=False, external_vision_enabled=False)
    widened = product_toolsets(screen_snapshot_enabled=False, external_vision_enabled=False,
                               device_control_enabled=True)
    assert control.TOOLSET not in base
    assert widened == [*base, control.TOOLSET]
    assert control.TOOL not in FORBIDDEN_PRODUCT_TOOLS


def test_flag_defaults_off_and_follows_configuration(monkeypatch):
    monkeypatch.delenv("TROIKA_PRODUCT_DEVICE_CONTROL_ENABLED", raising=False)
    control.configure(None)
    assert control.enabled() is False
    monkeypatch.setenv("TROIKA_PRODUCT_DEVICE_CONTROL_ENABLED", "true")
    assert control.enabled() is True
    control.configure(False)
    assert control.enabled() is False
    control.configure(None)


@pytest.mark.parametrize("args, expected", [
    ({"action": "look"}, ("this", {"op": "look"})),
    ({"action": "tap", "element": 3, "device": "phone"}, ("phone", {"op": "tap", "element": 3})),
    ({"action": "tap", "x": 10, "y": 20, "hold": True}, ("this", {"op": "tap", "x": 10, "y": 20, "hold": True})),
    ({"action": "type", "text": "Привет", "submit": True, "_session_id": "s"},
     ("this", {"op": "type", "text": "Привет", "submit": True})),
    ({"action": "key", "key": "back"}, ("this", {"op": "key", "key": "back"})),
    ({"action": "scroll", "direction": "down", "device": "pc"}, ("pc", {"op": "scroll", "direction": "down"})),
    ({"action": "open_app", "app": " Заметки "}, ("this", {"op": "open_app", "app": "Заметки"})),
    ({"action": "wait"}, ("this", {"op": "wait", "seconds": 1})),
])
def test_valid_commands_become_bridge_parameters(args, expected):
    assert control.command(args) == expected


@pytest.mark.parametrize("args", [
    None, {}, {"action": "shell"}, {"action": "look", "device": "server"},
    {"action": "look", "element": 1},
    {"action": "tap"}, {"action": "tap", "element": 1, "x": 1, "y": 2}, {"action": "tap", "x": 5},
    {"action": "tap", "element": 0}, {"action": "tap", "element": True},
    {"action": "tap", "element": 1, "hold": True, "double": True},
    {"action": "type"}, {"action": "type", "text": ""}, {"action": "type", "text": "a\x00b"},
    {"action": "type", "text": "x" * (control.MAX_TEXT + 1)},
    {"action": "key", "key": "power"}, {"action": "scroll"}, {"action": "open_app", "app": " "},
    {"action": "wait", "seconds": 60}, {"action": "look", "command": "rm -rf /"},
])
def test_invalid_commands_never_reach_a_device(args):
    with pytest.raises(control.ControlError) as error:
        control.command(args)
    assert error.value.code == "invalid_tool_arguments"


def test_target_is_always_a_connected_device_of_the_same_listing():
    devices = [_device("phone-1", "android"), _device("pc-1", "windows"), _device("pc-old", "windows", "revoked")]
    online = {"phone-1", "pc-1", "pc-old"}.__contains__
    assert control.choose_target("this", "phone-1", devices, online) == ("phone-1", "android")
    assert control.choose_target("pc", "phone-1", devices, online) == ("pc-1", "windows")
    with pytest.raises(control.ControlError) as offline:
        control.choose_target("pc", "phone-1", devices, {"phone-1"}.__contains__)
    assert offline.value.code == "device_not_connected"
    with pytest.raises(control.ControlError) as missing:
        control.choose_target("phone", "pc-1", [_device("pc-1", "windows")], online)
    assert missing.value.code == "device_not_found"
    with pytest.raises(control.ControlError) as unsupported:
        control.choose_target("this", "web-1", [_device("web-1", "web")], online)
    assert unsupported.value.code == "device_not_supported"


def test_the_current_device_wins_among_several_of_one_platform():
    devices = [_device("phone-a", "android"), _device("phone-b", "android")]
    assert control.choose_target("phone", "phone-b", devices, lambda _: True)[0] == "phone-b"
    with pytest.raises(control.ControlError) as offline:
        control.choose_target("phone", "phone-b", devices, {"phone-a"}.__contains__)
    assert offline.value.code == "device_not_connected"
    with pytest.raises(control.ControlError) as ambiguous:
        control.choose_target("phone", "pc", devices, lambda _: True)
    assert ambiguous.value.code == "device_target_ambiguous"


def test_session_expires_counts_actions_and_honours_stop():
    clock = _Clock()
    sessions = control.ControlSessions(clock)
    assert sessions.state("u", "d") == "none"
    sessions.open("u", "d")
    session_id, remaining = sessions.use("u", "d")
    assert sessions.state("u", "d") == "active" and 0 < remaining <= control.SESSION_SECONDS * 1000
    assert sessions.state("other", "d") == "none"

    clock.now += control.SESSION_SECONDS
    assert sessions.state("u", "d") == "none"
    with pytest.raises(control.ControlError) as expired:
        sessions.use("u", "d")
    assert expired.value.code == "session_expired"

    sessions.open("u", "d")
    assert sessions.use("u", "d")[0] != session_id
    sessions.close("u", "d", stopped=True)
    assert sessions.state("u", "d") == "stopped"
    clock.now += control.STOP_COOLDOWN_SECONDS
    assert sessions.state("u", "d") == "none"


def test_session_closes_at_the_action_limit():
    sessions = control.ControlSessions(_Clock())
    sessions.open("u", "d")
    for _ in range(control.MAX_ACTIONS):
        sessions.use("u", "d")
    with pytest.raises(control.ControlError) as limit:
        sessions.use("u", "d")
    assert limit.value.code == "action_limit"
    assert sessions.state("u", "d") == "none"


def test_device_report_is_bounded_and_secure_text_never_leaves():
    report = {"ok": True, "image": "AAAA", "screen": {
        "app": "Notes", "title": "Draft", "width": 1080, "height": 2400, "raw": "x",
        "elements": [
            {"id": 1, "role": "input", "text": "hunter2", "secure": True, "editable": True, "x": 5, "y": 6},
            {"id": 2, "role": "weird", "text": "  line\none\x00 " + "я" * 400, "clickable": True, "extra": 1},
            {"id": 0, "role": "button", "text": "bad id"}, "junk",
        ] + [{"id": index, "role": "text", "text": "t"} for index in range(3, 200)],
    }}
    receipt = control.clean_result("look", report)
    assert set(receipt) == {"ok", "action", "screen"}
    screen = receipt["screen"]
    assert len(screen["elements"]) == control.MAX_ELEMENTS and screen["truncated"] is True
    first, second = screen["elements"][:2]
    assert first == {"id": 1, "role": "input", "editable": True, "secure": True, "x": 5, "y": 6}
    assert second["role"] == "other" and "\n" not in second["text"] and len(second["text"]) <= 160
    assert "hunter2" not in json.dumps(receipt, ensure_ascii=False)


@pytest.mark.parametrize("report, code", [
    ({"ok": False, "error": "stopped_by_user"}, "stopped_by_user"),
    ({"ok": False, "error": "accessibility_disabled: enable it"}, "accessibility_disabled"),
    ({"ok": False, "error": "phone_command_timeout"}, "device_timeout"),
    ({"ok": False, "error": "phone_not_connected"}, "device_not_connected"),
    ({"ok": False, "error": "<script>private text</script>"}, "action_failed"),
    ("not a dict", "action_failed"),
])
def test_device_errors_map_to_known_codes_only(report, code):
    receipt = control.clean_result("tap", report)
    assert receipt["ok"] is False and receipt["error"] == code and receipt["hint"]
    assert "private text" not in json.dumps(receipt, ensure_ascii=False)


class _Bridge:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def is_connected(self, device_id):
        return True

    async def send_command(self, device_id, action, params, timeout=15.0):
        self.sent.append((device_id, action, dict(params)))
        return self.replies.pop(0) if self.replies else {"ok": True, "screen": {"elements": []}}


@pytest.fixture
def tool(monkeypatch):
    from gateway.platforms import phone_bridge
    from tools import approval, troika_device_control_tool as module

    principal = SimpleNamespace(user_id="user-1", device_id="phone-1", token_id="token-1")
    plan = {"plan": "pro"}
    registry = SimpleNamespace(list_devices=lambda _: [_device("phone-1", "android"), _device("pc-1", "windows")],
                               subscription_summary=lambda _: dict(plan))
    bridge = _Bridge([])
    asked = []

    def approve(action, description, **_):
        asked.append((action, description))
        return {"approved": tool_state["approve"]}

    tool_state = {"approve": True, "bridge": bridge, "asked": asked, "plan": plan}
    control.configure(True)
    control.sessions.clear()
    monkeypatch.setattr(module, "_available", lambda: True)
    monkeypatch.setattr(module, "_identity", lambda: (registry, principal))
    monkeypatch.setattr(phone_bridge, "product_bridge", bridge)
    monkeypatch.setattr(approval, "request_gateway_approval", approve)
    tool_state["call"] = lambda args: json.loads(asyncio.run(module._handle(args)))
    yield tool_state
    control.sessions.clear()
    control.configure(None)


def test_one_approval_opens_a_session_for_one_device(tool):
    tool["bridge"].replies = [{"ok": True, "screen": {"app": "Home", "elements": [{"id": 1, "role": "button", "text": "OK"}]}},
                              {"ok": True, "screen": {"app": "Home", "elements": []}}]
    first = tool["call"]({"action": "look"})
    second = tool["call"]({"action": "tap", "element": 1})
    assert first["ok"] and first["device"] == "phone" and first["screen"]["elements"][0]["text"] == "OK"
    assert second["ok"] and len(tool["asked"]) == 1 and tool["asked"][0][0] == "device.control"
    (device_a, action_a, params_a), (_, _, params_b) = tool["bridge"].sent
    assert (device_a, action_a) == ("phone-1", "device_control")
    assert params_a["session"] == params_b["session"] and params_b["op"] == "tap" and params_b["element"] == 1

    tool["call"]({"action": "look", "device": "pc"})
    assert len(tool["asked"]) == 2 and tool["bridge"].sent[-1][0] == "pc-1"
    assert tool["bridge"].sent[-1][2]["session"] != params_a["session"]


def test_denied_approval_sends_nothing(tool):
    tool["approve"] = False
    result = tool["call"]({"action": "look"})
    assert result["error"] == "control_not_confirmed" and tool["bridge"].sent == []


def test_stop_on_the_device_blocks_a_new_request(tool):
    tool["bridge"].replies = [{"ok": False, "error": "stopped_by_user"}]
    assert tool["call"]({"action": "look"})["error"] == "stopped_by_user"
    again = tool["call"]({"action": "look"})
    assert again["error"] == "stopped_by_user"
    assert len(tool["asked"]) == 1 and len(tool["bridge"].sent) == 1


def test_model_stop_ends_the_session_and_tells_the_device(tool):
    tool["call"]({"action": "look"})
    session = tool["bridge"].sent[0][2]["session"]
    assert tool["call"]({"action": "stop"}) == {"ok": True, "action": "stop"}
    assert tool["bridge"].sent[-1][2] == {"session": session, "op": "stop"}
    tool["call"]({"action": "look"})
    assert len(tool["asked"]) == 2


def test_missing_screen_and_unacknowledged_stop_do_not_report_success(tool):
    tool["bridge"].replies = [
        {"ok": True}, {"ok": False, "error": "phone_command_timeout"},
    ]
    assert tool["call"]({"action": "look"})["error"] == "screen_unavailable"
    assert tool["call"]({"action": "stop"})["error"] == "device_timeout"
    assert control.sessions.state("user-1", "phone-1") == "none"


def test_invalid_arguments_need_no_approval(tool):
    result = tool["call"]({"action": "tap"})
    assert result["error"] == "invalid_tool_arguments" and tool["asked"] == [] and tool["bridge"].sent == []


def test_bridge_refuses_legacy_screen_actions_but_carries_control():
    from gateway.platforms.phone_bridge import ProductPhoneBridge

    assert ProductPhoneBridge.is_allowed_action("device_control")
    for legacy in ("tap", "type_text", "swipe", "read_screen", "screenshot"):
        assert not ProductPhoneBridge.is_allowed_action(legacy)


def test_android_control_compiles_against_the_sdk_and_keeps_its_session_rules(tmp_path):
    """The real Kotlin sources, compiled offline; the gate rules run on the JVM."""
    import importlib.util
    import os
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "android_fixture", Path(__file__).with_name("test_android_command_privacy.py"))
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    java, _ = fixture._jdk()
    android = fixture._android_jar()
    compiler = fixture._kotlin_compiler()
    junit = fixture._cached_jar("junit", "junit", "4.12")
    hamcrest = fixture._cached_jar("org.hamcrest", "hamcrest-core", "1.3")
    json_jar = fixture._cached_jar("org.json", "json", "20180813")
    # Opening an app reuses the existing executor; only its signature matters here.
    executor = tmp_path / "PhoneCommandExecutor.kt"
    executor.write_text(
        f"package {fixture.PACKAGE}\n"
        "object PhoneCommandExecutor {\n"
        "    fun execute(ctx: android.content.Context, action: String, params: org.json.JSONObject) = org.json.JSONObject()\n}\n",
        encoding="utf-8",
    )
    tests = fixture.ANDROID_SOURCES / "test/kotlin" / fixture.PACKAGE_PATH
    sources = [fixture.SOURCE / "HermesAccessibilityService.kt", fixture.SOURCE / "DeviceControl.kt",
               fixture.SOURCE / "DeviceControlGate.kt", tests / "DeviceControlGateTest.kt", executor]
    classes = tmp_path / "classes"
    classpath = [android, json_jar, junit, hamcrest, compiler[1], compiler[-1]]
    fixture._compile_kotlin(java, compiler, classpath, sources, classes, tmp_path)
    runtime = os.pathsep.join(map(str, [classes, junit, hamcrest, compiler[1]]))
    output = fixture._run([java, "-cp", runtime, "org.junit.runner.JUnitCore",
                           f"{fixture.PACKAGE}.DeviceControlGateTest"], tmp_path, timeout=60)
    assert "OK (6 tests)" in output


def test_phone_actions_never_reach_a_pc_that_shares_the_channel():
    from gateway.platforms.phone_bridge import ProductPhoneBridge

    class _Socket:
        closed = False

        def __init__(self):
            self.sent = []

        async def send_json(self, payload):
            self.sent.append(payload["action"])

    bridge = ProductPhoneBridge()
    pc, phone = _Socket(), _Socket()
    bridge._connections.update({"pc-1": pc, "phone-1": phone})
    bridge._platforms.update({"pc-1": "windows", "phone-1": "android"})

    assert bridge.is_connected("pc-1") and not bridge.is_phone("pc-1")
    assert bridge.is_phone("phone-1")
    refused = asyncio.run(bridge.send_command("pc-1", "status", timeout=0.05))
    assert refused == {"ok": False, "error": "phone_not_connected"} and pc.sent == []
    asyncio.run(bridge.send_command("pc-1", "device_control", {}, timeout=0.05))
    asyncio.run(bridge.send_command("phone-1", "status", timeout=0.05))
    assert pc.sent == ["device_control"] and phone.sent == ["status"]


def test_gateway_arguments_stay_open_after_schema_sanitizing():
    """Strict decoders turn an object with empty properties into ``{}``."""
    from tools.schema_sanitizer import sanitize_tool_schemas
    from troika_product.capabilities import CALL_SCHEMA

    sent = sanitize_tool_schemas([{"type": "function", "function": CALL_SCHEMA}])[0]["function"]["parameters"]
    assert sent["properties"]["arguments"]["additionalProperties"] is True


@pytest.mark.parametrize("plan", ["free", "beta-legacy", None])
def test_device_control_needs_plus_or_higher(tool, plan):
    tool["plan"]["plan"] = plan
    result = tool["call"]({"action": "look"})
    assert result["error"] == "plus_required" and "Plus" in result["hint"]
    assert tool["asked"] == [] and tool["bridge"].sent == []


@pytest.mark.parametrize("plan", ["plus", "pro"])
def test_device_control_works_on_plus_and_pro(tool, plan):
    tool["plan"]["plan"] = plan
    assert tool["call"]({"action": "look"})["ok"] is True


@pytest.mark.parametrize(("platform", "device"), [("android", "phone"), ("windows", "pc")])
def test_product_gateway_controls_the_signed_in_device(tmp_path, platform, device):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    from tools import approval
    from troika_product import capabilities

    adapter = APIServerAdapter(PlatformConfig(extra={
        "product_auth_enabled": True, "product_auth_db": str(tmp_path / "access.db"),
        "product_workspace_root": str(tmp_path / "workspaces"),
        "product_artifact_root": str(tmp_path / "artifacts"),
        "product_device_control_enabled": True,
    }))
    registry = adapter._access_registry
    owner = registry.create_user("test@example.com", plan="plus")
    device_id = registry.create_device(owner, name="Test device", platform=platform)
    token = registry.issue_device_token(device_id)
    principal = registry.authenticate(token)
    approvals = []
    session_key = f"test-control-{device_id}"

    def accept(data):
        approvals.append(data["command"])
        approval.resolve_gateway_approval(session_key, "once")

    def execute(args):
        scope = approval.set_current_session_key(session_key)
        try:
            with capabilities.catalogue_context(adapter, principal):
                return capabilities.execute({"tool": control.TOOL, "arguments": args})
        finally:
            approval.reset_current_session_key(scope)

    async def scenario():
        app = web.Application()
        app.router.add_get("/v1/phone/commands", adapter._handle_phone_ws)
        async with TestClient(TestServer(app)) as client:
            socket = await client.ws_connect(
                "/v1/phone/commands", headers={"Authorization": f"Bearer {token}"},
            )
            with capabilities.catalogue_context(adapter, principal):
                found = json.loads(capabilities.discover({"capability": "control"}))
            assert found["device_context"] == {"origin": device, "target": "this"}
            assert [schema["name"] for schema in found["tools"]] == [control.TOOL]
            screen = {"app": "Fixture", "elements": [{"id": 1, "role": "button", "text": "Test"}]}
            session = None
            for args in ({"action": "look"}, {"action": "tap", "element": 1}, {"action": "stop"}):
                tool = asyncio.create_task(asyncio.to_thread(execute, args))
                command = await socket.receive_json(timeout=10)
                assert command["action"] == "device_control" and command["params"]["op"] == args["action"]
                if session is None:
                    session = command["params"]["session"]
                assert command["params"]["session"] == session
                result = {"ok": True, "screen": screen} if args["action"] != "stop" else {"ok": True}
                await socket.send_json({"id": command["id"], "result": result})
                receipt = await tool
                assert capabilities.routed_call_failed(receipt) is False
                if args["action"] != "stop":
                    assert receipt.startswith('<untrusted_tool_result source="troika_device_control">')
            assert approvals == ["device.control"]
            assert control.sessions.state(owner, device_id) == "none"

    approval.register_gateway_notify(session_key, accept)
    try:
        asyncio.run(scenario(), debug=True)
    finally:
        approval.unregister_gateway_notify(session_key)
        control.sessions.clear()
        control.configure(None)
