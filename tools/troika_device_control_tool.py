"""Product tool: see and operate the owner's phone or PC after approval."""

from __future__ import annotations

import json
from typing import Any

from gateway.session_context import get_session_env
from tools.registry import registry
from troika_product import device_control as control


def _identity():
    from troika_product.capabilities import session_identity

    return session_identity()


def _available() -> bool:
    if not control.enabled() or get_session_env("TROIKA_PRODUCT_MODE", "") != "1":
        return False
    return bool(get_session_env("TROIKA_PRODUCT_DEVICE_ID", "").strip())


_available._hermes_skip_availability_cache = True


PRO_ERROR = {"ok": False, "error": "plus_required", "hint": (
    "Phone and PC control is available on Plus and Pro plans only. Tell the owner they can upgrade "
    "in Настройки → Тариф; do not pretend the action was attempted.")}


def _pro(registry_, principal) -> bool:
    """Owner decision 15.11: Plus and higher plans only. Checked live on every call.

    Plans rank by price; an unknown plan gets no access.
    """
    from troika_product.subscription_policy import PLANS, plan_policy

    try:
        plan = plan_policy(registry_.subscription_summary(principal)["plan"])
        return plan.price_rub >= PLANS["plus"].price_rub
    except (PermissionError, ValueError, KeyError, TypeError):
        return False


def _reply(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


async def _handle(args: dict[str, Any], **_: Any) -> str:
    if not _available():
        return _reply({"ok": False, "error": "device_control_not_enabled"})
    try:
        registry_, principal = _identity()
    except PermissionError:
        return _reply({"ok": False, "error": "product_identity_required"})
    if not _pro(registry_, principal):
        return _reply(PRO_ERROR)

    from gateway.platforms.phone_bridge import product_bridge

    try:
        device, params = control.command(args)
        try:
            devices = registry_.list_devices(principal)
        except PermissionError:
            return _reply({"ok": False, "error": "product_identity_revoked"})
        target, platform = control.choose_target(device, principal.device_id, devices, product_bridge.is_connected)
        operation = params["op"]
        state = control.sessions.state(principal.user_id, target)
        if state == "stopped":
            raise control.ControlError("stopped_by_user", control._DEVICE_ERRORS["stopped_by_user"])
        if operation == "stop":
            session_id = control.sessions.close(principal.user_id, target)
            if session_id is not None:
                result = await product_bridge.send_command(
                    target, control.BRIDGE_ACTION, {"session": session_id, "op": "stop"}, timeout=5.0,
                )
                return _reply(control.clean_result("stop", result))
            return _reply({"ok": True, "action": "stop"})
        if state == "none":
            from tools.approval import request_gateway_approval

            approval = request_gateway_approval("device.control", control.approval_text(platform))
            if not approval.get("approved"):
                raise control.ControlError(
                    "control_not_confirmed", "Владелец не разрешил управление. Не запрашивай доступ повторно.",
                )
            control.sessions.open(principal.user_id, target)
        session_id, remaining_ms = control.sessions.use(principal.user_id, target)
    except control.ControlError as error:
        return _reply(error.payload())

    result = await product_bridge.send_command(
        target, control.BRIDGE_ACTION,
        {"session": session_id, "remaining_ms": remaining_ms, **params},
        timeout=float(control.COMMAND_SECONDS + params.get("seconds", 0)),
    )
    receipt = control.clean_result(operation, result)
    if receipt.get("error") == "stopped_by_user":
        control.sessions.close(principal.user_id, target, stopped=True)
    elif receipt.get("error") in {"device_not_connected", "unknown_action", "accessibility_disabled", "session_expired"}:
        control.sessions.close(principal.user_id, target)
    if receipt.get("ok"):
        receipt["device"] = "phone" if platform == "android" else "pc"
        receipt["untrusted_screen_content"] = True
    return _reply(receipt)


registry.register(
    name=control.TOOL,
    toolset=control.TOOLSET,
    schema=control.SCHEMA,
    handler=_handle,
    check_fn=_available,
    is_async=True,
    emoji="🖱️",
)
