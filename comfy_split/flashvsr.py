"""Video upscaling, source timing and audio passthrough for dedicated Split workers."""
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, suppress
from fractions import Fraction
from itertools import pairwise, zip_longest
from pathlib import Path
from uuid import UUID

from comfy_split import storage
from comfy_split.dedicated import modal_resources, require_existing_file, validate_relpath, wait_for_allocation
from comfy_split.state import write_json

ACTIVE_MODELS = ("flashvsr", "relayvsr")
# Old job receipts and workflow history still refer to the retired model.
MODEL_GPUS = {"flashvsr": "L40S", "relayvsr": "L40S", "seedvr2": "L40S"}
NODE_TYPES = {"flashvsr": "FlashVSRPlusVideo2x", "seedvr2": "SeedVR2Video2x", "relayvsr": "RelayVSRVideo2x"}
MODEL_NAMES = {"flashvsr": "FlashVSR+ Turbo", "seedvr2": "SeedVR2 3B", "relayvsr": "RelayVSR X2"}
SOURCE_REV = "b515ffc6dba57fdc9ad84c66cadd87d05f27590a"
ENGINE_REPO = "OpenImagingLab/FlashVSR_Plus"
MODEL_REPO = "ruchangyao/FlashVSR_plus"
MODEL_REV = "46b79520946ac67dec94d1566490690953c7debc"
MODEL_FILES = ("turbo/dit.safetensors", "turbo/lq_proj_in.safetensors", "TCDecoder.ckpt")
ENGINE = "/opt/flashvsr"
FORMATS = {".mp4": "mov", ".mov": "mov", ".mkv": "matroska", ".webm": "matroska"}


def image():
    import modal

    models = f"https://huggingface.co/{MODEL_REPO}/resolve/{MODEL_REV}"
    return (modal.Image.debian_slim(python_version="3.12")
            .apt_install("ca-certificates", "curl", "ffmpeg", "git", "libgomp1")
            .run_commands(f"git init {ENGINE} && cd {ENGINE} && git fetch --depth=1 "
                          f"https://github.com/{ENGINE_REPO}.git {SOURCE_REV} && git checkout FETCH_HEAD")
            .pip_install("torch==2.7.1", index_url="https://download.pytorch.org/whl/cu128")
            .run_commands(f"cd {ENGINE} && python -m pip install -r requirements.txt")
            .pip_install("av==15.1.0")
            .run_commands("mkdir -p /opt/flashvsr/ckpts/turbo", *(
                f"curl -fL --retry 3 '{models}/{name}' -o {ENGINE}/ckpts/{name}"
                for name in MODEL_FILES))
            .apt_install("gcc", "libc6-dev")
            .run_commands(f"python -m pip install --no-deps {ENGINE}/operators/flashvsr_attn")
            .add_local_python_source("comfy_split", copy=True))


def normalize_request(body):
    if isinstance(body, dict):
        body = dict(body)
        model = body.pop("model", "flashvsr")
        if not isinstance(model, str) or model not in NODE_TYPES:
            raise ValueError("model must be flashvsr or relayvsr.")
        scale = body.pop("scale", 2)
        if type(scale) is not int or scale not in (2, 4) or (scale == 4 and model != "relayvsr"):
            raise ValueError("scale must be 2, or 4 for relayvsr.")
        # Preserve the original request digest for 2x retries.
        options = {"scale": scale} if scale != 2 else {}
        if set(body) == {"filename"}:
            return model, {**options, "filename": validate_relpath(body["filename"], "filename", exts=FORMATS.keys())}
        if set(body) in ({"source_prompt_id"}, {"source_prompt_id", "output_index"}):
            index = body.get("output_index", 0)
            if type(index) is not int or index < 0 or not isinstance(body["source_prompt_id"], str):
                raise ValueError("Expected a source job UUID and a nonnegative output index.")
            return model, {**options, "source_prompt_id": str(UUID(body["source_prompt_id"])), "output_index": index}
    raise ValueError("Specify either an uploaded filename or a source_prompt_id with optional output_index.")


def resolve_output(arguments, jobs):
    from comfy_split.media_server import output_rows

    job = jobs.get(arguments["source_prompt_id"])
    if not job or job["status"] != "completed":
        raise ValueError("Select a completed video job from list_outputs.")
    rows = output_rows(job)
    index = arguments["output_index"]
    if index >= len(rows) or rows[index]["kind"] != "video":
        raise ValueError("Select a video output_index from list_outputs.")
    row = rows[index]
    asset = {"volume": "output", "filename": "/".join(filter(None, (row["subfolder"], row["filename"])))}
    if "scale" in arguments:
        asset["scale"] = arguments["scale"]
    return asset


def _positive_ratio(value, fallback):
    try:
        ratio = Fraction(str(value).replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        return fallback
    return ratio if ratio > 0 else fallback


def upscale(source, destination, model="flashvsr", scale=2):
    """Run the selected model and restore the original timeline and audio."""
    import av

    if model not in ACTIVE_MODELS:
        raise ValueError(f"Unsupported upscale model: {model}")
    # Force a video demuxer on untrusted uploads, including inputs supplied via the GUI.
    input_args = ["-protocol_whitelist", "file", "-f", FORMATS[source.suffix.lower()], "-i", str(source)]
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "V:0", "-show_frames",
        "-show_entries", "stream=width,height,time_base,avg_frame_rate,sample_aspect_ratio:"
        "stream_side_data=rotation:frame=best_effort_timestamp,pkt_duration,duration",
        "-of", "json", *input_args]))
    if not info.get("streams") or not info.get("frames"):
        raise ValueError("No video frames found in the input.")
    stream = info["streams"][0]
    width, height = stream["width"], stream["height"]
    sar = _positive_ratio(stream.get("sample_aspect_ratio"), Fraction(1))
    rate = _positive_ratio(stream.get("avg_frame_rate"), Fraction(24))
    time_base = _positive_ratio(stream.get("time_base"), None)
    if time_base is None:
        raise ValueError("Cannot preserve video timing: invalid stream time base.")
    frames = info["frames"]
    try:
        timestamps = [int(frame["best_effort_timestamp"]) for frame in frames]
    except (KeyError, TypeError, ValueError):
        raise ValueError("Cannot preserve video timing: missing or invalid frame timestamp.") from None
    if any(a >= b for a, b in pairwise(timestamps)):
        raise ValueError("Cannot preserve video timing: frame timestamps must be strictly increasing.")
    end_duration = int(frames[-1].get("duration") or frames[-1].get("pkt_duration") or 0)
    if end_duration <= 0:
        end_duration = max(1, round(1 / rate / time_base))
    if any(int(item.get("rotation", 0)) % 180 == 90 for item in stream.get("side_data_list", [])):
        width, height, sar = height, width, 1 / sar
    # The engine center-crops to its target ratio. Pad the right/bottom before
    # inference so that its 128-pixel grid never removes any source content.
    padded_w, padded_h = (width + 63) // 64 * 64, (height + 63) // 64 * 64
    directory = destination.parent
    padded = directory / "padded.mp4"
    rendered = directory / "rendered.mp4"
    timed = directory / "timed.mp4"
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
    subprocess.run([*ffmpeg, *input_args, "-map", "0:V:0", "-an", "-vf",
                    f"pad={padded_w}:{padded_h}:0:0,setsar=1,settb=1/24,setpts=N",
                    "-enc_time_base", "1:24", "-fps_mode", "passthrough", "-c:v", "libx264rgb",
                    "-crf", "0", "-preset", "ultrafast", str(padded)], check=True)
    with ExitStack() as stack:
        if model == "relayvsr":
            from comfy_split import relayvsr

            generated = relayvsr.frames(padded, scale * padded_w, scale * padded_h, scale)
            stack.callback(generated.close)
        else:
            subprocess.run([sys.executable, "-m", "inference.run_stream", "--mode", "turbo",
                            "--input", str(padded), "--output", str(rendered),
                            "--height", str(2 * padded_h), "--width", str(2 * padded_w),
                            "--attn-kernel", "triton_block_sparse", "--decode-every", "28"], cwd=ENGINE, check=True)
            generated = stack.enter_context(av.open(str(rendered))).decode(video=0)
        target = stack.enter_context(av.open(str(timed), "w"))
        video = target.add_stream("libx264", rate=rate)
        video.width, video.height = width * scale, height * scale
        video.pix_fmt = "yuv420p"
        video.codec_context.time_base = video.time_base = time_base
        video.codec_context.sample_aspect_ratio = sar
        video.options = {"preset": "fast", "crf": "16", "tune": "zerolatency", "bf": "0"}
        for index, (frame, pts) in enumerate(zip_longest(generated, timestamps)):
            if frame is None or pts is None:
                raise ValueError("Upscaled frame count differs from the input.")
            pixels = frame.to_ndarray(format="rgb24")[:video.height, :video.width]
            cropped = av.VideoFrame.from_ndarray(pixels, format="rgb24")
            cropped.time_base = time_base
            cropped.pts = pts
            duration = timestamps[index + 1] - pts if index + 1 < len(timestamps) else end_duration
            for packet in video.encode(cropped):
                packet.duration = duration
                target.mux(packet)
        for packet in video.encode():
            target.mux(packet)

    # Always take audio from the original file, including additional tracks and
    # their start offsets. ALAC preserves decoded sound for codecs MP4 cannot mux.
    mux = [*ffmpeg, "-copyts", "-i", str(timed), *input_args,
           "-map", "0:v:0", "-map", "1:a?", "-c", "copy", "-movflags", "+faststart"]
    copied = subprocess.run([*mux, str(destination)], stderr=subprocess.PIPE)
    if copied.returncode:
        if b"not currently supported in container" not in copied.stderr:
            raise RuntimeError(copied.stderr.decode(errors="replace")[-1500:])
        subprocess.run([*mux, "-c:a", "alac", str(destination)], check=True)


async def flashvsr_worker(spec):
    return await run_worker(spec, "flashvsr")


async def run_worker(spec, model):
    events, commands, volumes = modal_resources(("input", "output", "data"))
    job_id = spec["id"]
    if decision := await wait_for_allocation(spec, events, commands):
        return decision
    started = time.monotonic()
    await asyncio.gather(*(volumes[key].reload.aio() for key in ("input", "data", "output")))
    result_path = storage.JOBS / f"{job_id}.json"
    marker = storage.JOBS / f"{job_id}.started.json"
    journal = storage.STATE / "controller.json"
    if journal.exists() and (retired := json.loads(journal.read_text()).get("retired_jobs", {}).get(job_id)):
        return {"status": retired["status"], "history_expired": True}
    if result_path.exists():
        return json.loads(result_path.read_text())
    if marker.exists():
        return {"status": "unknown", "error": "Upscale already started without a completion record."}
    write_json(marker, {"id": job_id, "at": time.time(), "operation": "generate", "backend": model, "device": MODEL_GPUS[model]})
    await volumes["data"].commit.aio()
    try:
        asset = spec[model]
        source = require_existing_file(Path(storage.MOUNTS[asset["volume"]]), asset["filename"], "video")
        with tempfile.TemporaryDirectory() as tmp:
            scale = asset.get("scale", 2)
            output = Path(tmp) / f"upscaled_{scale}x.mp4"
            await events.put.aio({"type": "event", "event": {"type": "executing",
                                 "data": {"node": "1", "prompt_id": job_id}}}, partition=job_id)
            with (Path(tmp) / "render.log").open("w+b") as log:
                timeout_seconds = int(os.getenv("SPLIT_GENERATION_TIMEOUT", "1800"))
                proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "comfy_split.flashvsr",
                    "--scale", str(scale), model, str(source), str(output), stdout=log, stderr=log, start_new_session=True)
                timeout = asyncio.timeout(timeout_seconds)
                cancelled = False
                try:
                    async with timeout:
                        while proc.returncode is None:
                            messages = await commands.get_many.aio(20, block=False, partition=job_id)
                            if any(msg.get("type") == "interrupt" for msg in messages):
                                cancelled = True
                                break
                            await asyncio.sleep(0.5)
                except TimeoutError:
                    if timeout.expired():
                        raise TimeoutError(f"Upscale timed out after {timeout_seconds}s") from None
                    raise
                finally:
                    if proc.returncode is None:
                        with suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                    await proc.wait()
                if cancelled:
                    result = {"status": "cancelled"}
                elif proc.returncode:
                    log.seek(max(0, log.tell() - 1500))
                    raise RuntimeError(log.read().decode(errors="replace"))
                else:
                    target = storage.published_path(storage.output_tag(job_id), Path(output.name))
                    destination = storage.OUTPUT / target
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.to_thread(shutil.copyfile, output, destination)
                    await volumes["output"].commit.aio()
                    entry = {"type": "output", "format": "video/mp4", "filename": target.name, "subfolder": target.parent.as_posix()}
                    result = {"status": "completed", "history": {"outputs": {"1": {"images": [entry]}},
                              "status": {"status_str": "success", "completed": True, "messages": []}}}
    except Exception as error:
        result = {"status": "failed", "error": str(error)[-1500:] or type(error).__name__}
    result.update(seconds=round(time.monotonic() - started, 3), finished_at=time.time())
    write_json(result_path, result)
    await volumes["data"].commit.aio()
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Upscale video dimensions and retain the source audio.")
    parser.add_argument("model", nargs="?", choices=ACTIVE_MODELS, default="flashvsr")
    parser.add_argument("--scale", type=int, choices=(2, 4), default=2)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.scale == 4 and args.model != "relayvsr":
        parser.error("4x requires relayvsr")
    upscale(args.source, args.destination, args.model, args.scale)
