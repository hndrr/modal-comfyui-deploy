"""Shared admission and execution helpers for standalone inference workers."""
import asyncio
from contextlib import closing, nullcontext, suppress
import json
import os
import queue
import shutil
import signal
import tempfile
import time
from collections.abc import Collection
from pathlib import Path, PurePosixPath

from comfy_split import storage
from comfy_split.state import write_json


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


def is_animated_image(image):
    # Pillow counts auxiliary JPEG images as frames. Both decoders use only the primary image.
    return image.format != "MPO" and getattr(image, "is_animated", False)


def _image_size(path, name, label):
    from PIL import Image

    try:
        with Image.open(path, formats=["JPEG", "PNG", "WEBP", "BMP"]) as image:
            if is_animated_image(image):
                raise ValueError(f"{label} {name} には静止画を指定してください。")
            image.load()
            return image.size
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError(f"{label} {name} を画像として読み込めません。") from exc


def modal_resources(keys=("models", "input", "output", "data")):
    import modal

    app_name = os.environ["SPLIT_APP"]
    names = json.loads(os.environ.get("SPLIT_VOLUMES", "")) if os.environ.get("SPLIT_VOLUMES") else storage.VOLUME_NAMES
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
    from comfy_split import flashvsr, music, sdcpp, stems, tela, voice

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
    if job.get("backend") == "sdcpp" and node.get("class_type") == sdcpp.NODE:
        return {"backend": "sdcpp", "tool": "generate_sdcpp", "arguments": {**arguments, "gpu": job["gpu"]},
                "workflow": None, "note": "Edit the arguments and resubmit with generate_sdcpp."}
    if job.get("backend") == "voice" and node.get("class_type") == voice.NODE:
        tool = arguments.pop("task")
        if "device" in arguments:
            arguments["device"] = job["gpu"]
        return {"backend": "voice", "tool": tool, "arguments": arguments, "workflow": None,
                "note": "Resubmit through Studio POST /jobs/speaker." if tool == "create_speaker" else
                        f"Edit the arguments and resubmit with {tool}."}
    if job.get("backend") == "stems" and node.get("class_type") == stems.NODE:
        return {"backend": "stems", "tool": "separate_stems", "arguments": {**arguments, "gpu": job["gpu"]},
                "workflow": None, "note": "Resubmit through Studio POST /jobs/stems."}
    if node.get("class_type") == music.NODE:
        return {"backend": "music", "tool": "generate_music", "arguments": {**arguments, "gpu": job.get("gpu", "L4")},
                "workflow": None, "note": "Edit the arguments and resubmit with generate_music."}
    if job.get("backend") == "tela":
        for name, model in tela.CLI_MODELS.items():
            if node.get("class_type") == model.NODE:
                arguments.pop("mode")
                tool = f"generate_{name}"
                return {"backend": "tela", "tool": tool, "arguments": {**arguments, "gpu": job["gpu"]},
                        "workflow": None, "note": f"Edit the arguments and resubmit with {tool}."}
    if node.get("class_type") == tela.TELA_NODE_TYPE:
        if job.get("gpu") in tela.TELA_GPUS:
            arguments["gpu"] = job["gpu"]
        return {"backend": "tela", "tool": "generate_h3", "arguments": arguments, "workflow": None,
                "note": "Generated via generate_h3 (tela); edit arguments and resubmit with generate_h3, not enqueue_workflow."}
    return None


def cli_steps(cmd):
    """A single argv or a generator that advances only after each successful command."""
    return nullcontext(((cmd, None),)) if isinstance(cmd, list) else closing(cmd)


async def _run_step(cmd, timeout_seconds, stdout, log, commands, job_id, backend):
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=stdout, stderr=log, start_new_session=True)
    timeout = asyncio.timeout(timeout_seconds)
    try:
        async with timeout:
            while proc.returncode is None:
                messages = await commands.get_many.aio(20, block=False, partition=job_id)
                if any(msg.get("type") == "interrupt" for msg in messages):
                    return False
                await asyncio.sleep(0.5)
    except TimeoutError:
        if timeout.expired():
            raise TimeoutError(f"{backend} generation timed out after {timeout_seconds}s") from None
        raise
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
    if proc.returncode:
        log.seek(max(0, log.tell() - 1500))
        raise RuntimeError(log.read().decode(errors="replace"))
    return True


async def run_cli_worker(spec, gpu, *, backend, filename, command, inspect_output=None, parts=(),
                         read_stdout=None, publish_input=None):
    """Run a CLI with Split cancellation, replay and durable publication."""
    events, commands, volumes = modal_resources(("models", "output", "data")) if backend in ("music", "stems") else modal_resources()
    job_id = spec["id"]
    if decision := await wait_for_allocation(spec, events, commands):
        return decision
    started = time.monotonic()
    await asyncio.gather(*(vol.reload.aio() for vol in volumes.values()))
    result_path = storage.JOBS / f"{job_id}.json"
    marker = storage.JOBS / f"{job_id}.started.json"
    journal = storage.STATE / "controller.json"
    if journal.exists() and (retired := json.loads(journal.read_text()).get("retired_jobs", {}).get(job_id)):
        return {"status": retired["status"], "history_expired": True}
    if result_path.exists():
        return json.loads(result_path.read_text())
    if marker.exists():
        return {"status": "unknown", "error": f"{backend} generation already started without a completion record."}
    write_json(marker, {"id": job_id, "at": time.time(), "operation": "generate", "backend": backend, "device": gpu})
    await volumes["data"].commit.aio()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / filename
            await events.put.aio({"type": "event", "event": {"type": "executing",
                                 "data": {"node": "1", "prompt_id": job_id}}}, partition=job_id)
            with ((Path(tmp) / "render.log").open("w+b") as log,
                  (output.open("wb") if read_stdout else nullcontext(log)) as stdout):
                timeout_seconds = int(os.getenv("SPLIT_GENERATION_TIMEOUT", "1800"))
                cmd = await asyncio.to_thread(command, spec[backend], Path(storage.MOUNTS["models"]), output)
                cancelled = False
                with cli_steps(cmd) as steps:
                    for argv, limit in steps:
                        if not await _run_step(argv, limit or timeout_seconds, stdout, log, commands, job_id, backend):
                            cancelled = True
                            break
                if cancelled:
                    result = {"status": "cancelled"}
                else:
                    metadata, outputs = {}, {}
                    if publish_input:
                        metadata = await asyncio.to_thread(publish_input, output)
                        await volumes["input"].commit.aio()
                    elif read_stdout:
                        metadata["transcript"] = await asyncio.to_thread(read_stdout, output)
                    else:
                        kind, mime, metadata = await asyncio.to_thread(inspect_output, output, spec[backend])
                        tag = storage.output_tag(job_id)
                        entries = []
                        for part in parts or (None,):
                            source = output / (part + ".wav") if part else output
                            target = storage.published_path(tag, Path(source.name))
                            destination = storage.OUTPUT / target
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            await asyncio.to_thread(shutil.copyfile, source, destination)
                            entries.append({"type": "output", "format": mime, "filename": target.name,
                                            "subfolder": target.parent.as_posix(), **({"part": part} if part else {})})
                        await volumes["output"].commit.aio()
                        outputs["1"] = {kind: entries}
                    result = {"status": "completed", "history": {**metadata, "outputs": outputs,
                              "status": {"status_str": "success", "completed": True, "messages": []}}}
    except Exception as error:
        result = {"status": "failed", "error": str(error)[-1500:] or type(error).__name__}
    result.update(seconds=round(time.monotonic() - started, 3), finished_at=time.time())
    write_json(result_path, result)
    await volumes["data"].commit.aio()
    return result
