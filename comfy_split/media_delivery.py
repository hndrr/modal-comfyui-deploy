"""Optional automatic push of completed split outputs to an external media delivery service."""

import asyncio
import contextlib
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
from urllib.parse import urlparse
from uuid import UUID

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar

from comfy_split.media_server import BLOCK, etag, output_rows, regular, version

log = logging.getLogger(__name__)

SECRET_SETTING = "SPLIT_MEDIA_DELIVERY_SECRET"
CONFIG_ENV = "MEDIA_DELIVERY"
API_ORIGIN_ENV = "MEDIA_DELIVERY_API_ORIGIN"
# A single PUT to the Media Worker. The receiver enforces storage-specific limits.
MAX_BYTES = 100_000_000
SOURCE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{32,256}$")
DELIVERY_FORMATS = {
    "png": ("image", "image/png"),
    "jpg": ("image", "image/jpeg"),
    "jpeg": ("image", "image/jpeg"),
    "webp": ("image", "image/webp"),
    "gif": ("image", "image/gif"),
    "wav": ("audio", "audio/wav"),
    "mp3": ("audio", "audio/mpeg"),
    "m4a": ("audio", "audio/mp4"),
    "ogg": ("audio", "audio/ogg"),
    "opus": ("audio", "audio/ogg"),
    "flac": ("audio", "audio/flac"),
    "mp4": ("video", "video/mp4"),
    "webm": ("video", "video/webm"),
    "glb": ("3d", "model/gltf-binary"),
    "spz": ("3d", "application/octet-stream"),
}
STOP_ERROR_CODES = frozenset({
    "capacity_exceeded",
    "storage_quota_exceeded",
    "daily_limit_exceeded",
    "r2_daily_limit",
    "kv_daily_limit",
    "rate_limited",
    "unauthorized",
    "forbidden",
    "source_mismatch",
})


@dataclass(frozen=True)
class DeliveryConfig:
    origin: str
    source_id: str
    token: str


def _parse_origin(value):
    if not isinstance(value, str) or not value or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise ValueError("Invalid media delivery origin")
    parsed = urlparse(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.port is not None
            or parsed.username is not None or parsed.password is not None
            or parsed.netloc.lower() != parsed.hostname
            or parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment):
        raise ValueError("Invalid media delivery origin")
    return f"https://{parsed.hostname}"


def load_config(environ=None):
    """Parse MEDIA_DELIVERY once at the boundary; return None if unset or invalid."""
    environ = os.environ if environ is None else environ
    raw = environ.get(CONFIG_ENV, "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or set(parsed) != {"origin", "source_id", "token"}:
            raise ValueError("Invalid media delivery config shape")
        api_override = environ.get(API_ORIGIN_ENV, "").strip()
        origin = _parse_origin(api_override or parsed["origin"])
        source_id = parsed["source_id"]
        token = parsed["token"]
        if not isinstance(source_id, str) or not SOURCE_ID_RE.fullmatch(source_id) or source_id == "local":
            raise ValueError("Invalid media delivery source_id")
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            raise ValueError("Invalid media delivery token")
        return DeliveryConfig(origin=origin, source_id=source_id, token=token)
    except (ValueError, TypeError):
        log.warning("Invalid %s configuration; skipping automatic media delivery", CONFIG_ENV)
        return None


def _is_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


async def _disk(lock, function, *args):
    # The controller reloads the output Volume under the same lock; Modal rejects reloads with open files.
    async with lock:
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A cancelled PUT (e.g. timeout) must not release the lock while the thread holds the file.
            with contextlib.suppress(Exception):
                await task
            raise


def _stat_output(root, path):
    with regular(root, path) as fd:
        info = os.fstat(fd)
    return version(info), etag(info), info.st_size


def _read_chunk(root, path, expected_version, offset, length):
    with regular(root, path) as fd:
        if version(os.fstat(fd)) != expected_version:
            raise OSError("Output changed during delivery")
        return os.pread(fd, length, offset)


async def _stream_output(root, path, expected_version, size, lock, failures):
    offset = 0
    try:
        while offset < size:
            chunk = await _disk(lock, _read_chunk, root, path, expected_version, offset, min(BLOCK, size - offset))
            if not chunk:
                raise OSError("Incomplete saved output")
            offset += len(chunk)
            yield chunk
    except OSError as exc:
        # aiohttp reports body errors as ClientOSError; record that the original was at fault.
        failures.append(exc)
        raise


async def _read_json(response):
    # StreamReader.read(n) returns what has arrived so far; read until EOF within the limit.
    raw = bytearray()
    while chunk := await response.content.read(64 * 1024 + 1 - len(raw)):
        raw += chunk
        if len(raw) > 64 * 1024:
            return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _error_code(data):
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


async def _register(client, config, entry, remix_origin):
    headers = {"Authorization": f"Bearer {config.token}"}
    body = {**entry, "remix_origin": remix_origin} if remix_origin else entry
    for attempt in range(2):
        async with client.post(
            config.origin + "/v1/media",
            json=body,
            headers=headers,
            allow_redirects=False,
            timeout=ClientTimeout(total=30),
        ) as response:
            data = await _read_json(response)
            code = _error_code(data)
            if response.status == 400 and code == "unknown_field" and remix_origin and attempt == 0:
                body = entry
                continue
            return response.status, data, code
    return 400, None, "unknown_field"


async def deliver_job(config, output_root, job, lock, *, client=None):
    """Best-effort registration and upload of a completed split job's outputs."""
    if not config or job.get("status") != "completed":
        return 0
    if client is None:
        async with ClientSession(cookie_jar=DummyCookieJar()) as session:
            return await deliver_job(config, output_root, job, lock, client=session)
    prompt_id = job.get("id")
    valid_prompt = _is_uuid(prompt_id)
    delivered = 0
    for row in output_rows(job):
        filename, subfolder = row["filename"], row["subfolder"]
        if len(subfolder) > 768:
            continue
        fmt = DELIVERY_FORMATS.get(Path(filename).suffix.lower()[1:])
        if not fmt:
            continue
        kind, mime_type = fmt
        output_path = f"{subfolder}/{filename}" if subfolder else filename
        try:
            file_version, source_etag, size = await _disk(lock, _stat_output, output_root, output_path)
        except OSError as exc:
            log.warning("Auto media delivery skipped unreadable output %s: %s", output_path, exc)
            continue
        if not 0 < size <= MAX_BYTES:
            log.warning("Auto media delivery skipped for %s (%s): %d bytes outside 1..%d",
                        prompt_id, output_path, size, MAX_BYTES)
            continue
        entry = {
            "source_id": config.source_id,
            "output_path": output_path,
            "source_etag": source_etag,
            "filename": filename,
            "kind": kind,
            "mime_type": mime_type,
            "size_bytes": size,
        }
        remix_origin = {"prompt_id": prompt_id, "index": row["index"]} if valid_prompt else None
        source_errors = []
        try:
            status, data, code = await _register(client, config, entry, remix_origin)
            if not 200 <= status < 300 or not isinstance(data, dict):
                log.warning("Auto media delivery register rejected for %s (%s): HTTP %s %s",
                            prompt_id, output_path, status, code or "error")
                if status in (401, 403, 429, 507) or status >= 500 or 300 <= status < 400 or code in STOP_ERROR_CODES:
                    break
                continue
            state = data.get("status")
            if state in ("ready", "pending"):
                delivered += int(state == "ready")
                continue
            if state != "upload_required":
                log.warning("Auto media delivery unexpected state for %s (%s): %s", prompt_id, output_path, state)
                continue
            media_id, upload_id = data.get("media_id"), data.get("upload_id")
            if not (_is_uuid(media_id) and _is_uuid(upload_id)):
                log.warning("Auto media delivery invalid reservation for %s (%s)", prompt_id, output_path)
                continue
            async with client.put(
                f"{config.origin}/v1/media/{media_id}/content",
                headers={
                    "Authorization": f"Bearer {config.token}",
                    "Content-Type": mime_type,
                    "Content-Length": str(size),
                    "X-Upload-Id": upload_id,
                },
                data=_stream_output(output_root, output_path, file_version, size, lock, source_errors),
                allow_redirects=False,
                # Keep the 60 s floor and scale up to Media's 120 s upload deadline.
                timeout=ClientTimeout(total=max(60, 120 * size / MAX_BYTES)),
            ) as put_response:
                put_data = await _read_json(put_response)
                put_code = _error_code(put_data)
                if not 200 <= put_response.status < 300:
                    log.warning("Auto media delivery upload failed for %s (%s): HTTP %s %s",
                                prompt_id, output_path, put_response.status, put_code or "error")
                    if (put_response.status in (401, 403, 429, 507) or put_response.status >= 500
                            or 300 <= put_response.status < 400 or put_code in STOP_ERROR_CODES):
                        break
                    continue
                after_version, _, _ = await _disk(lock, _stat_output, output_root, output_path)
                if after_version != file_version:
                    log.warning("Auto media delivery source changed after upload for %s (%s)", prompt_id, output_path)
                    continue
                if isinstance(put_data, dict) and put_data.get("status") == "ready":
                    delivered += 1
        except (ClientError, TimeoutError, OSError) as exc:
            log.warning("Auto media delivery failed for %s (%s): %s", prompt_id, output_path, type(exc).__name__)
            # A changed or unreadable original (streamed or re-checked) skips only this file;
            # a service or network failure stops the job.
            if not source_errors and isinstance(exc, (ClientError, TimeoutError)):
                break
    return delivered
