"""Safe document creation tools for authenticated Troika product users."""

from __future__ import annotations

from hashlib import sha256
from importlib import import_module
import json
import logging
from pathlib import Path
from typing import Any, Callable

from gateway.session_context import get_session_env
from tools.registry import registry
from troika_product.access import AccessPrincipal, AccessRegistry
from troika_product.artifacts import ArtifactStore, safe_artifact_filename
from troika_product.document_generation import generate_docx, generate_pdf, generate_pptx
from troika_product.presentation_design import (
    CUSTOM_BACKGROUND_SCHEMA,
    CUSTOM_ELEMENTS_SCHEMA,
    validate_presentation_visuals,
)
from troika_product.device_delivery import device_deliveries
from troika_product.development import build_project


logger = logging.getLogger(__name__)


def _document_dependency_available(module: str) -> bool:
    try:
        import_module(module)
    except Exception:
        return False
    return True


def _product_identity() -> tuple[str, str, str] | None:
    if get_session_env("TROIKA_PRODUCT_MODE", "") != "1":
        return None
    user_id = get_session_env("TROIKA_PRODUCT_USER_ID", "")
    device_id = get_session_env("TROIKA_PRODUCT_DEVICE_ID", "")
    token_id = get_session_env("TROIKA_PRODUCT_TOKEN_ID", "")
    if not user_id or not device_id or not token_id:
        return None
    return user_id, device_id, token_id


def _artifact_store() -> ArtifactStore:
    raw_database = get_session_env("TROIKA_PRODUCT_ARTIFACT_DB", "")
    raw_root = get_session_env("TROIKA_PRODUCT_ARTIFACT_ROOT", "")
    return ArtifactStore(
        database_path=Path(raw_database) if raw_database else None,
        storage_root=Path(raw_root) if raw_root else None,
    )


def _record_created(
    principal: AccessPrincipal,
    artifact_id: str,
    kind: str,
    size: int,
    task_id: str | None,
) -> None:
    raw_database = get_session_env("TROIKA_PRODUCT_ARTIFACT_DB", "")
    registry_instance = AccessRegistry(Path(raw_database) if raw_database else None)
    registry_instance.record_audit_event(
        "artifact.created",
        principal=principal,
        run_id=task_id,
        details={
            "artifact_digest": sha256(artifact_id.encode("utf-8")).hexdigest()[:32],
            "kind": kind,
            "size": size,
        },
    )


def _device_file(identity, filename, kind, mime, data, review=None):
    project_id = get_session_env("TROIKA_PROJECT_ID", "")
    artifact = device_deliveries.create(identity[0], identity[1], filename, kind, mime, data, project_id=project_id)
    if project_id:
        from troika_product.proactive import ProactiveStore
        store = ProactiveStore(Path(get_session_env("TROIKA_PRODUCT_ACCESS_DB", "")))
        try:
            store.record_delivery(AccessPrincipal(*identity), artifact, review=(review or {}).get("status", ""),
                                  execution="not_run" if kind == "zip" else "")
        except Exception:
            device_deliveries.acknowledge(artifact["id"], identity[0], identity[1])
            raise
    return artifact


def _create_artifact(
    args: dict[str, Any],
    *,
    kind: str,
    generator: Callable[[dict[str, Any]], bytes],
    task_id: str | None,
) -> str:
    if (
        get_session_env("TROIKA_PRODUCT_MODE", "") == "1"
        and get_session_env("TROIKA_PRODUCT_DELIVERY_MODE", "server") != "device"
        and get_session_env("TROIKA_PRODUCT_ARTIFACTS_AVAILABLE", "") != "1"
    ):
        return json.dumps(
            {"ok": False, "error": "artifact_storage_unavailable"},
            ensure_ascii=False,
        )
    identity = _product_identity()
    if identity is None:
        return json.dumps(
            {"ok": False, "error": "product_identity_required"}, ensure_ascii=False
        )
    user_id, device_id, token_id = identity
    title = str(args.get("title") or "Документ")
    try:
        filename = safe_artifact_filename(str(args.get("filename") or title), kind)
        data = generator(args)
    except ValueError as exc:
        return json.dumps(
            {"ok": False, "error": "document_generation_failed", "message": str(exc)},
            ensure_ascii=False,
        )
    except Exception:
        logger.exception("Troika document generation failed")
        return json.dumps(
            {"ok": False, "error": "document_generation_failed"},
            ensure_ascii=False,
        )

    try:
        if get_session_env("TROIKA_PRODUCT_DELIVERY_MODE", "server") == "device":
            mime = {"docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    "pdf": "application/pdf"}[kind]
            artifact = _device_file(identity, filename, kind, mime, data)
            return json.dumps({"ok": True, "artifact": artifact,
                               "message": "File prepared for device download; not yet saved on device."},
                              ensure_ascii=False)
        artifact = _artifact_store().create(
            user_id=user_id,
            device_id=device_id,
            filename=filename,
            kind=kind,
            data=data,
        )
    except Exception:
        logger.exception("Troika artifact storage failed")
        return json.dumps(
            {"ok": False, "error": "artifact_storage_failed"},
            ensure_ascii=False,
        )
    principal = AccessPrincipal(user_id=user_id, device_id=device_id, token_id=token_id)
    try:
        _record_created(principal, artifact.id, kind, artifact.size, task_id)
    except Exception:
        # Audit failure must not make the agent retry and create a duplicate.
        logger.exception("Troika artifact audit write failed")
    return json.dumps({"ok": True, "artifact": artifact.to_dict()}, ensure_ascii=False)


def _handle_docx(args: dict[str, Any], **kwargs: Any) -> str:
    return _create_artifact(
        args, kind="docx", generator=generate_docx, task_id=kwargs.get("task_id")
    )


def _handle_pdf(args: dict[str, Any], **kwargs: Any) -> str:
    return _create_artifact(
        args, kind="pdf", generator=generate_pdf, task_id=kwargs.get("task_id")
    )


def _handle_pptx(args: dict[str, Any], **kwargs: Any) -> str:
    def render(spec):
        validate_presentation_visuals(spec)
        return generate_pptx(spec)

    return _create_artifact(
        args, kind="pptx", generator=render, task_id=kwargs.get("task_id")
    )


def _handle_project(args: dict[str, Any], **kwargs: Any) -> str:
    identity = _product_identity()
    if identity is None:
        return json.dumps({"ok": False, "error": "product_identity_required"})
    if get_session_env("TROIKA_PRODUCT_PLAN", "") != "pro":
        return json.dumps({"ok": False, "error": "development_pro_required",
                           "message": "Разработка доступна только в Pro."}, ensure_ascii=False)
    if get_session_env("TROIKA_PRODUCT_DELIVERY_MODE", "server") != "device":
        return json.dumps({"ok": False, "error": "device_delivery_client_required"})
    try:
        review = None
        if args.get("task"):
            from troika_product.development_agent import DevelopmentAgent
            generated = DevelopmentAgent().run(args["task"], args.get("files"))
            args = {**args, **generated}
            review = generated["review"]
        # Only the API workflow may attach a review; caller-supplied verdicts are untrusted.
        args = {**args, "review": review}
        data, checks = build_project(args, require_complete=kwargs.get("source_project", True))
        from tools.interrupt import is_interrupted
        if is_interrupted():
            raise InterruptedError("Development stopped")
        name = str(args.get("title") or "project")
        artifact = _device_file(identity, name, "zip", "application/zip", data, review)
        return json.dumps({"ok": True, "artifact": artifact, "checks": checks,
                           "review": review, "execution": "not_run",
                           "message": "Source project prepared. API model review is not test execution; see MODEL_REVIEW.md."
                           if review else "Source project prepared. Only syntax checks ran; tests have not been executed."}, ensure_ascii=False)
    except InterruptedError:
        return json.dumps({"ok": False, "error": "development_stopped"})
    except ValueError as error:
        return json.dumps({"ok": False, "error": "project_generation_failed", "message": str(error)})
    except Exception as error:
        # Provider errors may contain request bodies or credentials. Do not log them.
        if getattr(error, "status_code", None) == 404:
            return json.dumps({"ok": False, "error": "development_model_unavailable",
                               "message": "Модель разработки недоступна. Требуется обновить настройку модели на сервере."}, ensure_ascii=False)
        return json.dumps({"ok": False, "error": "development_api_unavailable",
                           "message": "Development API failed. No project was declared reviewed."})


_SECTIONS = {
    "type": "array",
    "description": "Structured sections with heading and body fields.",
    "items": {
        "type": "object",
        "properties": {
            "heading": {"type": "string"},
            "body": {"type": "string"},
        },
    },
}

DOCX_SCHEMA = {
    "name": "troika_create_docx",
    "description": "Prepare a professional Word document. Updated clients save it locally; a tool receipt alone does not prove device delivery.",
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "content": {"type": "string"},
            "sections": _SECTIONS,
            "filename": {"type": "string", "description": "Filename only, without a path."},
        },
        "required": ["title"],
    },
}

PDF_SCHEMA = {
    "name": "troika_create_pdf",
    "description": "Prepare a professional PDF. Updated clients save it locally; a tool receipt alone does not prove device delivery.",
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "content": {"type": "string"},
            "sections": _SECTIONS,
            "filename": {"type": "string", "description": "Filename only, without a path."},
        },
        "required": ["title"],
    },
}

PPTX_SCHEMA = {
    "name": "troika_create_pptx",
    "description": "Prepare an editable PowerPoint. Use custom slides to design original compositions with positioned text, shapes and generated pictures. Use native charts for verified data. Updated clients save the file locally.",
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string", "maxLength": 160},
            "include_cover": {"type": "boolean", "description": "Set false when you designed the cover. Defaults to false for decks with custom slides and true for older layouts."},
            "text_only": {"type": "boolean", "description": "Use true only if the user explicitly requests a text-only deck."},
            "slides": {
                "type": "array",
                "minItems": 1,
                "maxItems": 100,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "title": {"type": "string", "maxLength": 120, "description": "A short, concrete takeaway, not a generic section label."},
                        "layout": {"type": "string", "enum": ["custom", "cover", "content", "split", "statement", "process", "timeline", "comparison", "metrics", "chart", "image", "image_cover"],
                                   "description": "Prefer custom with background and elements for a composition designed for the topic. Use items for process/timeline/comparison/metrics, or chart for a native chart."},
                        "background": CUSTOM_BACKGROUND_SCHEMA,
                        "elements": CUSTOM_ELEMENTS_SCHEMA,
                        "content": {"type": "string", "maxLength": 2000},
                        "body": {"type": "string", "maxLength": 2000},
                        "bullets": {"type": "array", "maxItems": 6, "items": {"type": "string", "maxLength": 500}},
                        "image": {
                            "type": "object", "additionalProperties": False,
                            "description": "Picture prompt and alt for image and image_cover layouts. For custom layouts put prompt and alt directly on the image element.",
                            "properties": {
                                "prompt": {"type": "string", "minLength": 1, "maxLength": 1200},
                                "alt": {"type": "string", "minLength": 1, "maxLength": 180},
                            },
                            "required": ["prompt", "alt"],
                        },
                        "items": {
                            "type": "array", "minItems": 1, "maxItems": 6,
                            "description": "Process/timeline: 2-6 items; comparison: 2-3; metrics: 1-4. Timeline needs supplied period/date in value; metrics needs supplied numeric text in value. Keep labels and descriptions short.",
                            "items": {"type": "object", "additionalProperties": False,
                                      "properties": {"label": {"type": "string", "maxLength": 56},
                                                     "description": {"type": "string", "maxLength": 180},
                                                     "value": {"type": "string", "maxLength": 32}},
                                      "required": ["label"]},
                        },
                        "chart": {
                            "type": "object", "additionalProperties": False,
                            "description": "Editable chart. Use only real numbers supplied by the user or verified sources. Never invent a series to decorate a slide. All series must match the categories.",
                            "properties": {
                                "type": {"type": "string", "enum": ["bar", "column", "line"]},
                                "categories": {"type": "array", "minItems": 2, "maxItems": 8,
                                               "items": {"type": "string", "maxLength": 36}},
                                "series": {"type": "array", "minItems": 1, "maxItems": 3,
                                           "items": {"type": "object", "additionalProperties": False,
                                                     "properties": {"name": {"type": "string", "maxLength": 40},
                                                                    "values": {"type": "array", "minItems": 2, "maxItems": 8,
                                                                               "items": {"type": "number", "minimum": -1000000000000, "maximum": 1000000000000}}},
                                                     "required": ["name", "values"]}},
                                "unit": {"type": "string", "maxLength": 20},
                                "source": {"type": "string", "maxLength": 120},
                            },
                            "required": ["categories", "series"],
                        },
                    },
                },
            },
            "filename": {"type": "string", "maxLength": 180, "description": "Filename only, without a path."},
        },
        "required": ["title", "slides"],
    },
}

registry.register(
    name="troika_create_docx",
    toolset="troika_documents",
    schema=DOCX_SCHEMA,
    handler=_handle_docx,
    check_fn=lambda: _document_dependency_available("docx"),
    emoji="📝",
)
registry.register(
    name="troika_create_pdf",
    toolset="troika_documents",
    schema=PDF_SCHEMA,
    handler=_handle_pdf,
    check_fn=lambda: _document_dependency_available("reportlab"),
    emoji="📄",
)
registry.register(
    name="troika_create_pptx",
    toolset="troika_documents",
    schema=PPTX_SCHEMA,
    handler=_handle_pptx,
    check_fn=lambda: _document_dependency_available("pptx"),
    emoji="📊",
)

registry.register(
    name="troika_create_project", toolset="troika_documents", handler=_handle_project,
    schema={"name": "troika_create_project",
            "description": "Develop a complete project through API: pass task to plan, write each file, review all sources and repair up to three times. Prefer task for development requests. Optional files supply an existing project to improve. Without task, files are packaged only. Results include README, tests and MODEL_REVIEW.md; execution is not_run. Model review does not prove tests passed. Save ZIP on the device; never claim deployment.",
            "parameters": {"type": "object", "properties": {
                "title": {"type": "string"}, "instructions": {"type": "string"},
                "task": {"type": "string", "description": "Full user task, requirements and desired stack. Starts API writing and model review; no device execution required.", "maxLength": 20000},
                "files": {"type": "array", "items": {"type": "object", "properties": {
                    "path": {"type": "string", "description": "Relative project path; no absolute paths or .."},
                    "content": {"type": "string", "description": "Complete UTF-8 file contents, not a summary, filename or placeholder."}}, "required": ["path", "content"]}}},
                "required": ["title"]}},
)
