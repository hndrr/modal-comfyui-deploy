"""Owner-only Studio catalog and timelines on the single-writer Split volume."""
import json
import time
from uuid import UUID

from aiohttp import web

from comfy_split.dedicated import job_workflow_payload
from comfy_split.media_server import output_rows
from comfy_split.remote_mcp import authorize
from comfy_split.state import write_json


def archived(root, key):
    path = root / "studio" / "library" / (str(UUID(key)) + ".json")
    return json.loads(path.read_text()) if path.exists() else None


def library(data, root, offset, limit, kind):
    # The authenticated Worker has validated the paging and filter arguments.
    candidates = []
    for group in ("jobs", "retired_jobs"):
        for job in data[group].values():
            if job.get("status") != "completed" or not job.get("backend"):
                continue
            media = job.get("studio_kind")
            if group == "jobs":
                rows = output_rows(job)
                if not rows:
                    continue
                media = rows[0]["kind"]
            if media and (not kind or kind == media or kind == "visual" and media in ("image", "video")
                          or kind == "upscale" and job["backend"] in ("flashvsr", "relayvsr", "seedvr2")):
                candidates.append(job)
    candidates.sort(key=lambda j: j["created_at"], reverse=True)
    items = []
    for row in candidates[offset:offset + limit]:
        job = row if "body" in row else archived(root, row["id"])
        replay = job and job_workflow_payload(job)
        if replay:
            items.append({"prompt_id": job["id"], "created": round(job["created_at"] * 1000),
                          "tool": replay["tool"], "arguments": replay["arguments"],
                          "waveform": job["history"].get("waveform"),
                          "gpu": job.get("gpu"), "seconds": job.get("seconds"), "outputs": output_rows(job)})
    return {"items": items, "next_offset": offset + limit if offset + limit < len(candidates) else None}


async def handle(control, request):
    journal = control.journal
    authorize(request, journal.data["mode"])
    args = await request.json()
    root = journal.path.parent
    action = args.get("action")
    if action in ("scenes_status", "scenes"):
        from comfy_split.scenes import handle as scenes
        return await scenes(control, args)
    if action == "library":
        return web.json_response(library(journal.data, root, args["offset"], args["limit"], args["kind"]))
    if action == "output":
        key = str(UUID(args["id"]))
        job = journal.data["jobs"].get(key) or archived(root, key)
        if job and job.get("backend") and job["status"] == "completed":
            rows = output_rows(job)
            if 0 <= args["index"] < len(rows):
                return web.json_response(rows[args["index"]])
        raise web.HTTPNotFound()
    folder = root / "studio" / "projects"
    if action == "projects":
        items = []
        for path in folder.glob("*.json"):
            row = json.loads(path.read_text())
            items.append({k: row[k] for k in ("id", "name", "updated")})
        return web.json_response({"items": sorted(items, key=lambda p: p["updated"], reverse=True)})
    if action not in ("load", "save"):
        raise web.HTTPBadRequest()
    key = str(UUID(args["id"]))
    path = folder / (key + ".json")
    if action == "load":
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.json_response(json.loads(path.read_text()))
    project = args["project"]
    async with control.lock:
        updated = time.time_ns() // 1_000_000
        write_json(path, {"id": key, "updated": updated, "name": project["name"], "timeline": project["timeline"]})
        await control.volumes["data"].commit.aio()
    return web.json_response({"id": key, "updated": updated})
