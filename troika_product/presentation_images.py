"""Generate requested presentation illustrations through one bounded free Space.

Only the explicit illustration prompt leaves the process. Credentials, profile
configuration, local files and other slide content are never read or sent.
"""

from __future__ import annotations

import io
import json
import re
import secrets
import time
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from agent.provider_metering import current_provider_guard
from tools.interrupt import is_interrupted


_HOST = "https://black-forest-labs-flux-1-schnell.hf.space"
_API = "/gradio_api"
_VERSION = "5.43.1"
_clock = time.monotonic
_INPUTS = [4, 8, 9, 11, 12, 15]
_OUTPUTS = [6, 8]
_MAX_FILE = 5 * 1024 * 1024
_MAX_JSON = 256 * 1024
_MAX_SSE = 1024 * 1024
_FAILED = "Не удалось создать иллюстрацию. Попробуйте позже или запросите презентацию без изображений."
_STOPPED = "Генерация иллюстраций остановлена."
_INVALID = "Изображения требуют не более четырёх отдельных текстовых запросов длиной до 1200 символов."
_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar("presentation_images_cancelled", default=None)


class _Stopped(InterruptedError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(_FAILED)


def _check_stop() -> None:
    callback = _cancelled.get()
    if callback is not None and callback():
        raise _Stopped(_STOPPED)
    guard = current_provider_guard()
    if guard is not None and getattr(guard, "stopped", False):
        raise _Stopped(_STOPPED)


def _remaining(deadline: float, *, stop: bool = True) -> float:
    if stop:
        _check_stop()
    value = deadline - _clock()
    if value <= 0:
        raise TimeoutError()
    return value


def _opener():
    # Explicitly ignore environment proxies. No cookie jar or auth handler.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _request(opener, path: str, deadline: float, payload=None, *, cancel=False):
    _remaining(deadline, stop=not cancel)
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"User-Agent": "Troika-Presentation-Illustrations/1.0", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(_HOST + path, data=data, headers=headers)
    response = opener.open(request, timeout=min(2 if cancel else 10, _remaining(deadline, stop=not cancel)))
    if response.getcode() != 200 or response.geturl() != _HOST + path:
        response.close()
        raise ValueError(_FAILED)
    return response


def _read(response, limit: int, deadline: float) -> bytes:
    chunks = []
    size = 0
    while True:
        _read_timeout(response, deadline)
        chunk = response.read(min(65536, limit + 1 - size))
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > limit:
            raise ValueError(_FAILED)
        chunks.append(chunk)


def _read_timeout(response, deadline: float) -> None:
    remaining = _remaining(deadline)
    # urllib applies the opening timeout to all later reads. Shorten it as the
    # operation approaches its deadline; never let the final read extend it.
    stream = getattr(response, "fp", None)
    raw = getattr(stream, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        sock.settimeout(min(10, remaining))


def _json(response, deadline: float):
    return json.loads(_read(response, _MAX_JSON, deadline))


def _validate_config(config: Any) -> int:
    """Fail closed when the verified Gradio build or function signature changes."""
    if not isinstance(config, dict) or config.get("version") != _VERSION or config.get("api_prefix") != _API:
        raise ValueError(_FAILED)
    dependencies = config.get("dependencies", [])
    if not isinstance(dependencies, list):
        raise ValueError(_FAILED)
    matches = [item for item in dependencies if isinstance(item, dict) and item.get("api_name") == "infer"]
    if len(matches) != 1:
        raise ValueError(_FAILED)
    endpoint = matches[0]
    if (endpoint.get("inputs") != _INPUTS or endpoint.get("outputs") != _OUTPUTS or
            endpoint.get("backend_fn") is not True or endpoint.get("queue") is not True or
            endpoint.get("show_api") is not True or endpoint.get("id") != 2):
        raise ValueError(_FAILED)
    components = config.get("components", [])
    if not isinstance(components, list):
        raise ValueError(_FAILED)
    typed = {item.get("id"): item.get("type") for item in components if isinstance(item, dict)}
    expected = {4: "textbox", 8: "slider", 9: "checkbox", 11: "slider", 12: "slider", 15: "slider", 6: "image"}
    if any(typed.get(key) != value for key, value in expected.items()):
        raise ValueError(_FAILED)
    return endpoint["id"]


def _file_path(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 1000:
        raise ValueError(_FAILED)
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme != "https" or parsed.netloc != urllib.parse.urlsplit(_HOST).netloc or
            parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise ValueError(_FAILED)
    if not re.fullmatch(r"/gradio_api/file=/tmp/gradio/[0-9a-f]{32,128}/[A-Za-z0-9_-]{1,80}\.(?:png|jpg|jpeg|webp)", parsed.path):
        raise ValueError(_FAILED)
    return parsed.path


def _sse(response, deadline: float):
    event = ""
    consumed = 0
    for _ in range(4096):
        _read_timeout(response, deadline)
        raw = response.readline(32769)
        if not raw:
            break
        consumed += len(raw)
        if len(raw) > 32768 or consumed > _MAX_SSE:
            raise ValueError(_FAILED)
        line = raw.decode("utf-8").strip()
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            if event == "error":
                # Provider errors can echo the request. Never retain or expose them.
                raise ValueError(_FAILED)
            if event == "complete":
                value = json.loads(line[5:].strip())
                if not isinstance(value, list) or len(value) != 2 or not isinstance(value[0], dict):
                    raise ValueError(_FAILED)
                return value[0].get("url")
    raise ValueError(_FAILED)


def _clean_png(raw: bytes) -> bytes:
    from PIL import Image, ImageOps

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(raw)) as source:
            if source.format not in {"PNG", "JPEG", "WEBP"} or getattr(source, "n_frames", 1) != 1:
                raise ValueError(_FAILED)
            width, height = source.size
            if not 128 <= width <= 4096 or not 128 <= height <= 4096 or width * height > 16_000_000:
                raise ValueError(_FAILED)
            source.load()
            oriented = ImageOps.exif_transpose(source)
            rgba = oriented.convert("RGBA")
            clean = Image.new("RGB", rgba.size, "white")
            try:
                clean.paste(rgba, mask=rgba.getchannel("A"))
                output = io.BytesIO()
                clean.save(output, format="PNG")
            finally:
                clean.close()
                rgba.close()
                if oriented is not source:
                    oriented.close()
    result = output.getvalue()
    if not 1 <= len(result) <= _MAX_FILE:
        raise ValueError(_FAILED)
    return result


def _generate(prompt: str, deck_deadline: float) -> bytes:
    hard_deadline = min(deck_deadline, _clock() + 90)
    # Reserve a small part of the same deadline for cancelling our queued job.
    deadline = hard_deadline - 2
    opener = _opener()
    event_id = None
    session_hash = None
    fn_index = None
    completed = False
    try:
        with _request(opener, "/config", deadline) as response:
            fn_index = _validate_config(_json(response, deadline))
        # Gradio's simple /call API uses its returned event ID as the session
        # key for the SSE endpoint. Supplying a separate session hash breaks it.
        payload = {"data": [prompt, secrets.randbits(31), False, 768, 512, 4]}
        with _request(opener, _API + "/call/infer", deadline, payload) as response:
            queued = _json(response, deadline)
        event_id = queued.get("event_id") if isinstance(queued, dict) else None
        if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", event_id):
            event_id = None
            raise ValueError(_FAILED)
        session_hash = event_id
        with _request(opener, _API + "/call/infer/" + event_id, deadline) as response:
            path = _file_path(_sse(response, deadline))
        completed = True
        with _request(opener, path, deadline) as response:
            raw = _read(response, _MAX_FILE, deadline)
        _remaining(deadline)
        image = _clean_png(raw)
        _remaining(deadline)
        return image
    finally:
        if event_id is not None and fn_index is not None and not completed:
            try:
                with _request(opener, _API + "/cancel", hard_deadline,
                              {"event_id": event_id, "session_hash": session_hash, "fn_index": fn_index},
                              cancel=True):
                    pass
            except Exception:
                pass


def generate_presentation_images(args: dict[str, Any], *, cancelled: Callable[[], bool] | None = None) -> dict[int, bytes]:
    """Return generated PNG bytes keyed by the original zero-based slide index."""
    from troika_product.presentation_design import validate_presentation_args

    slides = validate_presentation_args(args)
    requested = [(index, item["image"]["prompt"]) for index, item in enumerate(slides)
                 if "image" in item]
    if len(requested) > 4:
        raise ValueError(_INVALID)
    if not requested:
        return {}
    if cancelled is not None and not callable(cancelled):
        raise ValueError("cancelled must be callable")
    deadline = _clock() + 180
    token = _cancelled.set(cancelled if cancelled is not None else is_interrupted)
    try:
        result = {}
        for index, prompt in requested:
            _remaining(deadline)
            result[index] = _generate(prompt, deadline)
        _remaining(deadline)
        return result
    except _Stopped:
        raise InterruptedError(_STOPPED) from None
    except Exception:
        raise ValueError(_FAILED) from None
    finally:
        _cancelled.reset(token)
