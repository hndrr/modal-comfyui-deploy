"""Shared admission and execution helpers for standalone inference workers."""
import json
import os
import queue
import time
from collections.abc import Collection
from pathlib import Path, PurePosixPath

from comfy_split.storage import VOLUME_NAMES


def validate_relpath(raw, label: str, *, exts: Collection[str] | None = None) -> str:
    if not isinstance(raw, str) or not 0 < len(raw) <= 512:
        raise ValueError(f"{label} must be a non-empty relative path")
    if "\\" in raw or ":" in raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError(f"{label} contains forbidden characters")
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in ("", ".", "..") or part.startswith(".") for part in path.parts):
        raise ValueError(f"{label} must stay within its root directory")
    if exts is not None and path.suffix.lower() not in exts:
        raise ValueError(f"{label} has unsupported file extension: {path.suffix or '(none)'}")
    return path.as_posix()


def require_existing_file(root: Path, rel: str, label: str) -> Path:
    root_resolved = root.resolve()
    target = (root_resolved / rel).resolve()
    if not target.is_relative_to(root_resolved):
        raise ValueError(f"{label} escapes {root_resolved}")
    if not target.is_file():
        raise ValueError(f"{label} not found: {rel}")
    return target


def modal_resources(keys=("models", "input", "output", "data")):
    import modal

    app_name = os.environ["SPLIT_APP"]
    names = json.loads(os.environ.get("SPLIT_VOLUMES", "")) if os.environ.get("SPLIT_VOLUMES") else VOLUME_NAMES
    vols = {key: modal.Volume.from_name(names[key]) for key in keys}
    events = modal.Queue.from_name(app_name + "-events")
    commands = modal.Queue.from_name(app_name + "-commands")
    return events, commands, vols


async def wait_for_allocation(spec, events, commands):
    session_id = spec["id"]
    started = time.monotonic()
    if allocation := spec.get("allocation"):
        while time.monotonic() - started < 180:
            await events.put.aio({"type": "allocation_ready", "allocation": allocation}, partition=session_id)
            try:
                decision = await commands.get.aio(partition=allocation, timeout=10)
            except queue.Empty:
                continue
            if decision == "run":
                break
            return {"status": "cancelled"}
        else:
            return {"status": "failed", "error": "GPUの割り当てをゲートウェイで確認できませんでした。"}


def job_workflow_payload(job):
    """Saved job records retain the public prompt, not private worker arguments."""
    from comfy_split import flashvsr, music, tela

    graph = job.get("body", {}).get("prompt")
    if not isinstance(graph, dict) or len(graph) != 1:
        return None
    node = next(iter(graph.values()))
    if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
        return None
    arguments = dict(node["inputs"])
    for model, node_type in (*flashvsr.NODE_TYPES.items(), ("relayvsr", "RelayVSRVideo4x")):
        if node.get("class_type") == node_type:
            note = ("SeedVR2 3B は受付を終了しました。再実行するには model を relayvsr に変更してください。"
                    if model == "seedvr2" else "同じ動画は upscale_video から再実行できます。")
            return {"backend": model, "tool": "upscale_video", "arguments": {**arguments, "model": model},
                    "workflow": None, "note": note}
    if node.get("class_type") == music.NODE:
        return {"backend": "music", "tool": "generate_music", "arguments": {**arguments, "gpu": job.get("gpu", "L4")},
                "workflow": None, "note": "Edit the arguments and resubmit with generate_music."}
    if node.get("class_type") == tela.TELA_NODE_TYPE:
        if job.get("gpu") in tela.TELA_GPUS:
            arguments["gpu"] = job["gpu"]
        return {"backend": "tela", "tool": "generate_h3", "arguments": arguments, "workflow": None,
                "note": "Generated via generate_h3 (tela); edit arguments and resubmit with generate_h3, not enqueue_workflow."}
    return None
