"""Persistent project and reminder tool for authenticated Troika users."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gateway.session_context import get_session_env
from tools.registry import registry
from troika_product.access import AccessPrincipal
from troika_product.memory import MemoryStore
from troika_product.proactive import ProactiveStore


def _identity_and_stores(
) -> tuple[AccessPrincipal, ProactiveStore, MemoryStore] | None:
    if get_session_env("TROIKA_PRODUCT_MODE", "") != "1":
        return None
    values = [
        get_session_env("TROIKA_PRODUCT_USER_ID", ""),
        get_session_env("TROIKA_PRODUCT_DEVICE_ID", ""),
        get_session_env("TROIKA_PRODUCT_TOKEN_ID", ""),
        get_session_env("TROIKA_PRODUCT_ACCESS_DB", ""),
    ]
    if not all(values):
        return None
    database_path = Path(values[3])
    return (
        AccessPrincipal(*values[:3]),
        ProactiveStore(database_path),
        MemoryStore(database_path),
    )


def _handle(args: dict[str, Any], **_: Any) -> str:
    resolved = _identity_and_stores()
    if resolved is None:
        return json.dumps({"ok": False, "error": "product_identity_required"})
    principal, store, memory_store = resolved
    action = str(args.get("action") or "").strip()
    channel = get_session_env("TROIKA_PROJECT_CHANNEL", "")
    pinned = get_session_env("TROIKA_PROJECT_ID", "")
    project_id = args.get("project_id") or pinned or None
    try:
        if channel and action in {"note_add", "note_list", "task_add", "task_list", "task_update", "project_alias", "decision_update", "decision_delete", "memory_move"}:
            if not project_id:
                raise ValueError("Уточните проект перед действием.")
            if pinned and pinned != project_id:
                raise ValueError("Проект действия отличается от проекта запроса.")
        if action == "project_create":
            result: object = store.create_project(
                principal, name=args.get("name"), summary=args.get("summary", ""),
            ).to_dict()
            if channel:
                store.bind_project(principal, channel, result["id"])
        elif action == "project_alias":
            result = store.add_alias(principal, project_id, args.get("name"))
        elif action == "project_list":
            result = [item.to_dict() for item in store.list_projects(principal)]
        elif action == "project_activate":
            if channel and not project_id:
                raise ValueError("Уточните проект.")
            result = (store.bind_project(principal, channel, project_id) if channel and project_id
                      else store.set_active_project(principal, args.get("project_id"))).to_dict()
        elif action in {"decision_update", "decision_delete"}:
            if channel and get_session_env("TROIKA_PROJECT_EXPLICIT_CHANGE", "") != "1":
                raise ValueError("Изменяйте решения только по явной просьбе пользователя.")
            result = store.change_decision(principal, project_id, args.get("note_id"), source=channel,
                                           content=args.get("content"), delete=action == "decision_delete")
        elif action == "memory_move":
            if not args.get("memory_id") or get_session_env("TROIKA_PROJECT_MOVE", "") != "1":
                raise ValueError("Подтвердите перенос записи из общей памяти в конкретный проект.")
            result = store.save_decision(principal, project_id, None, source=channel, move_memory_id=args.get("memory_id"))
        elif project_id and (action == "memory_add" or (action == "note_add" and args.get("note_kind") == "decision")):
            if channel and get_session_env("TROIKA_PROJECT_EXPLICIT_SAVE", "") != "1":
                raise ValueError("Предложите пользователю подтвердить формулировку решения.")
            result = store.save_decision(principal, project_id, args.get("content"), source=channel)
        elif action == "note_add":
            result = store.add_note(
                principal,
                project_id=project_id,
                kind=args.get("note_kind", "context"),
                content=args.get("content"),
                idempotency_key=args.get("idempotency_key"),
            )
        elif action == "note_list":
            result = store.list_notes(principal, project_id=project_id)
        elif action == "task_add":
            result = store.create_task(
                principal,
                project_id=project_id,
                title=args.get("title"),
                details=args.get("details", ""),
                due_at=args.get("due_at"),
                action_mode=args.get("action_mode", "remind"),
                action_summary=args.get("action_summary", ""),
                idempotency_key=args.get("idempotency_key"),
            ).to_dict()
        elif action == "task_list":
            result = [
                item.to_dict()
                for item in store.list_tasks(
                    principal,
                    project_id=project_id,
                    include_closed=args.get("include_closed", False),
                )
            ]
        elif action == "task_update":
            result = store.update_task(
                principal, args.get("task_id"), status=args.get("status"), project_id=project_id
            ).to_dict()
        elif action == "memory_add":
            result = memory_store.create_memory(
                principal,
                kind=args.get("memory_kind", "fact"),
                title=args.get("title"),
                content=args.get("content"),
                idempotency_key=args.get("idempotency_key"),
            ).to_dict()
        elif action == "memory_list":
            result = [
                item.to_dict() for item in memory_store.list_memories(principal)
            ]
        elif action == "memory_update":
            changes = {
                key: args[key]
                for key in ("title", "content")
                if key in args
            }
            if "memory_kind" in args:
                changes["kind"] = args["memory_kind"]
            result = memory_store.update_memory(
                principal, args.get("memory_id"), **changes
            ).to_dict()
        elif action == "memory_delete":
            item = memory_store.delete_memory(principal, args.get("memory_id"))
            result = {"deleted": True, "memory_id": item.id}
        elif action == "reminder_schedule":
            if args.get("delay_seconds") is not None:
                delay = args["delay_seconds"]
                if isinstance(delay, bool) or not isinstance(delay, int) or not 1 <= delay <= 31_536_000:
                    raise ValueError("delay_seconds must be an integer between 1 and 31536000")
                if args.get("due_at"):
                    raise ValueError("provide delay_seconds or due_at, not both")
                args = {**args, "due_at": (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()}
            if not args.get("due_at"):
                raise ValueError("reminder_schedule requires due_at")
            title = args.get("title")
            message_id = store.enqueue_message(
                principal,
                kind="reminder",
                category="reminder",
                title=title,
                body=args.get("body") or f"Напоминание: {title}.",
                reason=args.get("reason") or "Пользователь явно попросил это напоминание.",
                project_id=project_id,
                task_id=args.get("task_id"),
                available_at=args.get("due_at"),
                requires_approval=False,
                idempotency_key=args.get("idempotency_key"),
            )
            result = {
                "message_id": message_id,
                "kind": "reminder",
                "title": title,
                "due_at": args["due_at"],
                "delivery_enabled": store.notification_preferences(
                    principal
                ).reminders_enabled,
            }
        elif action == "follow_up_schedule":
            message_id = store.enqueue_message(
                principal,
                kind="proactive",
                category=args.get("category"),
                title=args.get("title"),
                body=args.get("body"),
                reason=args.get("reason"),
                project_id=project_id,
                task_id=args.get("task_id"),
                available_at=args.get("due_at"),
                requires_approval=args.get("requires_approval", False),
                idempotency_key=args.get("idempotency_key"),
            )
            result = {"message_id": message_id}
        else:
            return json.dumps({"ok": False, "error": "unsupported_action"})
    except PermissionError as exc:
        return json.dumps({"ok": False, "error": "permission_denied", "message": str(exc)})
    except LookupError as exc:
        return json.dumps({"ok": False, "error": "not_found", "message": str(exc)})
    except ValueError as exc:
        return json.dumps({"ok": False, "error": "invalid_request", "message": str(exc)})
    payload = {"ok": True, "result": result}
    if action in {
        "project_create", "project_activate", "note_add", "task_add",
        "task_update", "memory_add", "memory_update", "memory_delete",
        "reminder_schedule", "follow_up_schedule",
    }:
        payload["action"] = action
    return json.dumps(payload, ensure_ascii=False)


SCHEMA = {
    "name": "troika_assistant",
    "description": (
        "Persist the user's private memory, projects, notes, tasks, reminders, and concrete follow-ups. "
        "Use when the user says to remember something for a project, add work, or remind later. "
        "A bound request saves decisions to its project. State the saved scope. Ask to confirm uncertain inferences. "
        "Use project_alias for a user-supplied nickname. To explicitly change or delete a project decision, "
        "use note_list then decision_update or decision_delete with note_id. memory_move requires an explicit "
        "user request naming the general memory and its target project. "
        "Use memory_add for a durable personal fact, preference, or communication rule only when "
        "the user explicitly asks to remember it or clearly confirms it. Use memory_update or "
        "memory_delete only for an explicit change to an existing memory. Never store passwords, "
        "access tokens, payment credentials, or authentication secrets. "
        "For an explicitly requested reminder, use the dedicated troika_reminder tool. "
        "follow_up_schedule only for a concrete project follow-up allowed by proactive opt-in. "
        "Never schedule greetings or generic check-ins. Future external actions are proposals only; "
        "execute them later through the relevant tool and its separate approval."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "project_create", "project_list", "project_activate", "project_alias",
                    "note_add", "note_list", "task_add", "task_list",
                    "decision_update", "decision_delete", "memory_move",
                    "task_update", "memory_add", "memory_list", "memory_update",
                    "memory_delete", "follow_up_schedule",
                ],
            },
            "project_id": {"type": "string", "description": "Omit to use the project resolved for this request."},
            "name": {"type": "string"},
            "summary": {"type": "string"},
            "note_kind": {"type": "string", "enum": ["idea", "decision", "context"]},
            "note_id": {"type": "string"},
            "memory_id": {"type": "string"},
            "memory_kind": {
                "type": "string",
                "enum": ["fact", "preference", "instruction"],
            },
            "content": {"type": "string"},
            "task_id": {"type": "string"},
            "title": {"type": "string"},
            "details": {"type": "string"},
            "status": {
                "type": "string",
                "enum": ["open", "in_progress", "blocked", "completed", "cancelled"],
            },
            "due_at": {
                "type": "string",
                "description": (
                    "Exact RFC 3339 timestamp with UTC offset, resolved from the current "
                    "local clock in the system context."
                ),
            },
            "action_mode": {"type": "string", "enum": ["remind", "propose_action"]},
            "action_summary": {
                "type": "string",
                "description": "Concrete future action. Required for propose_action.",
            },
            "category": {
                "type": "string",
                "enum": [
                    "deadline", "project_follow_up", "blocked_task",
                    "progress_review", "decision_needed",
                ],
            },
            "body": {"type": "string"},
            "reason": {
                "type": "string",
                "description": "Concrete user-visible reason for this message.",
            },
            "requires_approval": {"type": "boolean"},
            "include_closed": {"type": "boolean"},
            "idempotency_key": {
                "type": "string",
                "description": "Stable unique key. Reuse it when retrying the same write.",
            },
        },
        "required": ["action"],
    },
}


registry.register(
    name="troika_assistant",
    toolset="troika_assistant",
    schema=SCHEMA,
    handler=_handle,
    check_fn=lambda: True,
    emoji="📌",
)


def _handle_reminder(args: dict[str, Any], **kwargs: Any) -> str:
    return _handle({**args, "action": "reminder_schedule"}, **kwargs)


registry.register(
    name="troika_reminder",
    toolset="troika_assistant",
    schema={
        "name": "troika_reminder",
        "description": (
            "Save a reminder explicitly requested by the user. For 'in two minutes', "
            "pass delay_seconds=120; the server calculates the due time. For an absolute "
            "date pass due_at with an RFC3339 UTC offset instead. Provide exactly one "
            "of delay_seconds and due_at. Always include a short title naming what to "
            "remind about. If delivery_enabled=false, tell the user to enable reminders "
            "in the Assistant settings. Do not use a phone timer for a personal reminder."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "What the user wants to remember."},
                "delay_seconds": {"type": "integer", "minimum": 1, "maximum": 31_536_000},
                "due_at": {"type": "string", "description": "Absolute RFC3339 timestamp with UTC offset."},
                "idempotency_key": {"type": "string"},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    },
    handler=_handle_reminder,
    check_fn=lambda: True,
)
