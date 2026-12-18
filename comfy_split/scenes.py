"""Owner-only video analysis on the single-writer Studio CPU."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile
from uuid import UUID

from aiohttp import web

from comfy_split import input_media, production, storage
from comfy_split.state import write_json

PYTHON = Path("/opt/split-scenes/bin/python")
TIMEOUT = 60


async def analyze(control, filename):
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / ("input" + Path(filename).suffix.lower())

        def copy_input():
            with production.regular(Path(storage.MOUNTS["input"]), filename) as source:
                if not 0 < os.fstat(source.fileno()).st_size <= input_media.MAX:
                    raise web.HTTPBadRequest()
                with local.open("xb") as target:
                    shutil.copyfileobj(source, target)

        # Do not keep a Volume file open during decoding. Other uploads may reload it.
        async with input_media._lock:
            await control.volumes["input"].reload.aio()
            await asyncio.to_thread(copy_input)
        if await asyncio.to_thread(input_media.detect, local) != local.suffix[1:]:
            raise web.HTTPBadRequest()
        child = await asyncio.create_subprocess_exec(
            str(PYTHON), "-I", str(Path(__file__).with_name("scene_detector.py")), str(local),
            cwd=tmp, env={"HOME": tmp, "PATH": "/usr/bin:/bin", "OPENBLAS_NUM_THREADS": "1"},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(TIMEOUT):
                output, _ = await child.communicate()
        finally:
            if child.returncode is None:
                child.kill()
            await child.wait()
        if child.returncode == 2:
            raise web.HTTPBadRequest()
        if child.returncode:
            return 502, {"error": "Video analysis failed."}
        return 200, json.loads(output)


async def run(control, path, filename):
    # A lost response or CPU restart cannot start a second analysis for the same UUID.
    volume = control.volumes["data"]
    write_json(path, {"filename": filename, "status": 409, "body": {"error": "Analysis was interrupted. Use a new UUID."}})
    await volume.commit.aio()
    try:
        status, body = await analyze(control, filename)
    except TimeoutError:
        status, body = 504, {"error": "Video analysis timed out."}
    except FileNotFoundError:
        status, body = 404, {"error": "Video input not found."}
    except web.HTTPBadRequest:
        status, body = 400, {"error": "Expected a readable, uploaded video."}
    except OSError:
        status, body = 502, {"error": "Cannot open video or run analysis."}
    write_json(path, {"filename": filename, "status": status, "body": body})
    await volume.commit.aio()
    return status, body


async def handle(control, args):
    if args["action"] == "scenes_status":
        return web.json_response({"enabled": PYTHON.is_file()})
    filename = args.get("filename")
    key = args.get("request_id")
    if (not isinstance(key, str) or not isinstance(filename, str) or len(production.parts(filename)) != 1
            or Path(filename).suffix.lower() not in (".mp4", ".mov", ".mkv", ".webm")):
        raise web.HTTPBadRequest(text="Expected an uploaded video filename and UUID.")
    path = control.journal.path.parent / "studio" / "scenes" / (str(UUID(key)) + ".json")
    current = control.scene_analysis
    if current and not current[2].done() and current[0] == path:
        if current[1] != filename:
            raise web.HTTPConflict(text="request_id already used for another input.")
        task = current[2]
    elif path.exists():
        saved = json.loads(path.read_text())
        if saved["filename"] != filename:
            raise web.HTTPConflict(text="request_id already used for another input.")
        return web.json_response(saved["body"], status=saved["status"])
    else:
        if current and not current[2].done():
            raise web.HTTPTooManyRequests(text="Video analysis is busy.")
        task = asyncio.create_task(run(control, path, filename))
        control.scene_analysis = (path, filename, task)
    status, body = await asyncio.shield(task)
    return web.json_response(body, status=status)
