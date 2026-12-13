"""Private AV intermediates for manual Tela SelfLift. Only job IDs cross the API."""
import asyncio
import json
import os
import shutil
import signal
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from comfy_split.dedicated import require_existing_file
from comfy_split.state import write_json
from comfy_split.storage import MOUNTS


def latent_path(job_id, lifted=False):
    suffix = ".lifted.safetensors" if lifted else ".safetensors"
    return Path(MOUNTS["data"]) / "selflift" / (str(UUID(job_id)) + suffix)


async def export_latent(cmd, payload, output, step):
    cmd.extend(["--stop-after-step", str(step), "--output", str(output)])
    for key, value in payload.items():
        if key == "refs":
            for ref in value:
                cmd.extend(["--ref", ref])
        elif key == "options":
            for option in value:
                cmd.append("--" + option)
        elif key != "crf":
            # Tela interprets both @file and plain filenames as local prompt files.
            if key in ("prompt", "prompt_neg"):
                path = output.with_name(key + ".txt")
                path.write_text(value, encoding="utf-8")
                value = "@" + str(path)
            cmd.extend(["--" + key.replace("_", "-"), str(value)])
    with output.with_suffix(".log").open("w+b") as log:
        process = await asyncio.create_subprocess_exec(*cmd, stdout=log, stderr=log, start_new_session=True)
        try:
            if await process.wait():
                log.seek(max(0, log.tell() - 1500))
                raise RuntimeError(log.read().decode(errors="replace") or "Tela latent export failed")
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
    return {"ok": True}


def _schedule(spec):
    return {k: spec.get(k) for k in ("mode", "checkpoint", "frames", "steps", "knots", "shift", "sampler", "audio")}


def save_latent(job_id, output, spec):
    path = latent_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(output, path)
    write_json(path.with_suffix(".json"), {
        "step": spec["stop_after_step"], "seed": spec["seed"], "schedule": _schedule(spec),
    })


def verify_resume(spec):
    original = latent_path(spec["resume_from"])
    metadata = require_existing_file(original.parent, original.with_suffix(".json").name, "SelfLift job")
    saved = json.loads(metadata.read_text())
    if saved["step"] != spec["resume_step"] or saved["schedule"] != _schedule(spec):
        raise ValueError("SelfLift requires the original stop step, model, frames, audio and sampling schedule")
    if spec["seed"] == -1:
        spec["seed"] = saved["seed"]

    path = latent_path(spec["resume_from"], spec["resume_lifted"])
    path = require_existing_file(path.parent, path.name, "SelfLift latent")
    with path.open("rb") as file:
        size = int.from_bytes(file.read(8), "little")
        if not 0 < size <= 1024 * 1024:
            raise ValueError("Invalid SelfLift safetensors header")
        header = json.loads(file.read(size))
    video = header.get("video") if isinstance(header, dict) else None
    shape = video.get("shape") if isinstance(video, dict) else None
    if (not isinstance(shape, list) or len(shape) != 4 or any(type(n) is not int for n in shape)
            or shape[:2] != [24, (spec["frames"] - 5) // 17 * 5 + 2]
            or any(n % 2 or not 16 <= n <= 256 for n in shape[2:])
            or video.get("dtype") not in ("F32", "F16", "BF16")):
        raise ValueError("SelfLift requires an H3 video latent with matching frames and valid dimensions")
    if spec["resume_lifted"] and spec["audio"] == "generate":
        audio = header.get("audio")
        audio_shape = audio.get("shape") if isinstance(audio, dict) else None
        if (audio_shape != [32, 2, round(spec["frames"] * 40 / 24)]
                or audio.get("dtype") not in ("F32", "F16", "BF16")):
            raise ValueError("Keep the original H3 audio tensor when lifting a generated soundtrack")
    dims = f"{shape[3] * 16}x{shape[2] * 16}"
    if spec.get("width"):
        requested = f"{spec['width']}x{spec['height']}"
    else:
        requested = spec.setdefault("size", dims)
    if requested != dims:
        raise ValueError(f"SelfLift resume size must match the latent ({dims})")
