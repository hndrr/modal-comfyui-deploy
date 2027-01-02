"""Production MCP operations use the split journal and named Volume roots, never client paths or URLs."""

import asyncio
import hashlib
import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from uuid import UUID

from aiohttp import web
from PIL import Image

from comfy_split import input_media as media
from comfy_split.dedicated import job_workflow_payload
# Share list_outputs rows so output indexes agree across the media CPU and MCP.
from comfy_split.media_server import FORMATS, output_rows as outputs
from comfy_split.storage import MOUNTS
from comfy_split.voice_file import VOICE_SUFFIX

# Input browsing retains its existing image/audio/video formats.
INPUT_KINDS = {ext: kind for ext, (kind, _) in FORMATS.items() if kind in {"image", "audio", "video"}}


def require(ok, reason):
    if not ok:
        raise web.HTTPBadRequest(text=reason)


def parts(path):
    require(isinstance(path, str) and 0 < len(path) <= 1024, "Invalid relative name")
    items = path.split("/")
    require(
        all(
            x
            and len(x) <= 255
            and not x.startswith(".")
            and not any(c in "\\:" or ord(c) < 32 or ord(c) == 127 for c in x)
            for x in items
        ),
        "Invalid relative name",
    )
    return items


@contextmanager
def regular(root, name):
    items = parts(name)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in items[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        f = os.open(items[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(f, "rb") as file:
            require(stat.S_ISREG(os.fstat(f).st_mode), "Expected a regular file")
            yield file
    finally:
        os.close(fd)


def page(rows, args):
    offset, limit = args.get("offset", 0), args.get("limit", 50)
    require(
        type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 100, "Invalid page"
    )
    return {
        "items": rows[offset : offset + limit],
        "total": len(rows),
        "next_offset": offset + limit if offset + limit < len(rows) else None,
    }


def inspect(file, name):
    ext = Path(name).suffix.lower()[1:]
    require(ext in FORMATS, "Unsupported media")
    result = {"filename": name, "kind": FORMATS[ext][0], "size_bytes": os.fstat(file.fileno()).st_size}
    if result["kind"] == "3d":
        result["format"] = ext.upper()
        return result
    if result["kind"] == "image":
        with Image.open(file) as image:
            result.update(width=image.width, height=image.height, format=image.format)
        return result
    return {**result, **probe_streams(file, ext, result["kind"])}


def probe_streams(file, ext, kind):
    demux = {
        "mov": "mov",
        "mp4": "mov",
        "m4a": "mov",
        "webm": "matroska",
        "mkv": "matroska",
        "opus": "ogg",
    }.get(ext, ext)
    fd = file.fileno()
    try:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-f",
                demux,
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels,"
                "start_time,duration,nb_frames:stream_tags=DURATION:stream_disposition=attached_pic",
                "-of",
                "json",
                f"/dev/fd/{fd}",
            ],
            pass_fds=(fd,),
            capture_output=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        raise web.HTTPBadRequest(text="Media inspection timed out") from None
    except OSError:
        raise web.HTTPServiceUnavailable(text="Media inspection service is unavailable") from None
    require(probe.returncode == 0, "Unreadable media")
    metadata = json.loads(probe.stdout)
    duration = metadata.get("format", {}).get("duration")
    result = dict(
        duration_seconds=float(duration) if duration and duration != "N/A" else None,
        streams=metadata.get("streams", []),
    )
    if kind == "video":
        stream = next((s for s in result["streams"] if s["codec_type"] == "video"), None)
        if stream:
            # Audio may outlast the picture. Matroska often stores only the track's end timestamp.
            track_duration = stream.get("duration")
            seconds = float(track_duration) if track_duration and track_duration != "N/A" else 0
            if not seconds and demux == "matroska":
                end = stream.get("tags", {}).get("DURATION", "")
                if re.fullmatch(r"\d{2,6}:[0-5]\d:[0-5]\d(?:\.\d+)?", end):
                    h, m, s = end.split(":")
                    seconds = int(h) * 3600 + int(m) * 60 + float(s) - float(stream.get("start_time", 0))
            if seconds > 0:
                result["video_duration_seconds"] = seconds
                result["video_frames_24"] = int(seconds * 24 + 1e-4)
            # Tela samples from frame zero through the last source frame at 24 fps.
            rate, count = stream.get("avg_frame_rate", ""), stream.get("nb_frames", "")
            if count.isdigit() and int(count) > 0 and re.fullmatch(r"[1-9]\d*/[1-9]\d*", rate):
                fps = Fraction(rate)
                result.setdefault("video_duration_seconds", float(int(count) / fps))
                result["video_frames_24"] = 1 + (int(count) - 1) * 24 // fps
    return result


def production(name, a, jobs):
    root = Path(MOUNTS["input"])
    if name == "list_inputs":
        kind, query = a.get("kind"), a.get("query", "")
        require(kind in (None, "speech") or kind in INPUT_KINDS.values(), "Unknown media kind")
        require(isinstance(query, str), "Invalid search")
        query = query.casefold()
        rows = []
        with os.scandir(root) as entries:
            for e in entries:
                if kind == "speech":
                    # Speaker files are not playable audio and must not enter other pickers.
                    if not e.name.lower().endswith((".wav", VOICE_SUFFIX)):
                        continue
                    k = "voice" if e.name.lower().endswith(VOICE_SUFFIX) else "audio"
                else:
                    k = INPUT_KINDS.get(Path(e.name).suffix.lower()[1:])
                if (
                    k
                    and (not kind or kind == "speech" or k == kind)
                    and not e.name.startswith(".")
                    and query in e.name.casefold()
                    and e.is_file(follow_symlinks=False)
                ):
                    rows.append((e, k))
        # Only request file sizes from the Volume for the visible page.
        rows.sort(key=lambda row: row[0].name)
        result = page(rows, a)
        result["items"] = [
            {"filename": e.name, "kind": k, "size_bytes": e.stat(follow_symlinks=False).st_size}
            for e, k in result["items"]
        ]
        return result
    if name == "inspect_media" and "filename" in a:
        require(not ({"index", "prompt_id"} & a.keys()), "Choose input or job output")
        with regular(root, a["filename"]) as file:
            return inspect(file, a["filename"])
    job_id = str(UUID(a.get("prompt_id", "")))
    job = jobs.get(job_id)
    if not job:
        raise web.HTTPNotFound(text="Job not found or its retention period ended")
    if name == "get_job_workflow":
        if replay := job_workflow_payload(job):
            return {"prompt_id": job_id, "status": job["status"], **replay}
        return {"prompt_id": job_id, "workflow": job["body"]["prompt"], "status": job["status"]}
    rows = outputs(job)
    if name == "list_outputs":
        return {"prompt_id": job_id, "status": job["status"], **page(rows, a)}
    require(job["status"] == "completed", "Job must be completed")
    index = a.get("index")
    require(type(index) is int and 0 <= index < len(rows), "No such output index; use list_outputs")
    item = rows[index]
    path = "/".join(filter(None, [item["subfolder"], item["filename"]]))
    with regular(MOUNTS["output"], path) as file:
        if name == "inspect_media":
            return inspect(file, path)
        require(name == "reuse_output", "Unknown operation")
        require(item["kind"] != "3d", "3D outputs cannot be reused as inputs")
        size = os.fstat(file.fileno()).st_size
        require(0 < size <= media.MAX, "Output exceeds the input size limit (256 MiB)")
        key = hashlib.sha256(f"reuse:{job_id}:{index}:{path}".encode()).hexdigest()
        t = media.Transfers(root, key)
        r = t.apply("status", item["filename"])
        if not r["complete"]:
            file.seek(r["next_offset"])
            while block := file.read(media.PART):
                r = t.apply("part", offset=r["next_offset"], data=block)
            r = t.apply("finish", total=size)
        return {"prompt_id": job_id, "index": index, "kind": item["kind"], "filename": r["filename"]}


async def handle(control, name, args):
    from copy import deepcopy

    job_id = args.get("prompt_id")
    jobs = (
        {job_id: deepcopy(control.journal.data["jobs"][job_id])}
        if isinstance(job_id, str) and job_id in control.journal.data["jobs"]
        else {}
    )
    try:
        if name == "get_job_workflow" and not jobs and isinstance(job_id, str):
            from comfy_split.studio import archived
            if job := await asyncio.to_thread(archived, control.journal.path.parent, job_id):
                jobs[job["id"]] = job
        if name == "reuse_output":
            async with media._lock:
                result = await asyncio.to_thread(production, name, args, jobs)
                await control.volumes["input"].commit.aio()
        else:
            result = await asyncio.to_thread(production, name, args, jobs)
        return result
    except OSError as exc:
        raise web.HTTPNotFound(text="File not found or not a regular media file") from exc
