"""Dedicated music generation with a pinned CUDA audio.cpp CLI."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
import time
import wave

from comfy_split import storage
from comfy_split.dedicated import modal_resources, require_existing_file, wait_for_allocation
from comfy_split.state import write_json

REVISION = "5c3becb5bbab461a4e5bc7ec9eb4d67fa81a3222"
CLI = "/opt/audio.cpp/build/bin/audiocpp_cli"
NODE = "SplitAudioCpp"
GPUS = ("L4", "L40S")
PACKAGES = {"ace_music": "ace-music-v1-flash-q8_0.gguf", "ace_step": "ace-step-1.5-xl-turbo-q8dit.gguf",
            "stable_audio": "stable-audio-3-medium-q8_0.gguf", "yue2": "yue2"}
YUE_FILES = ("yue2-3b-q8_0.gguf", "yue2-vae-f16.gguf", "sidecars/yue2-model-config.json",
             "sidecars/yue2-generation-config.json", "sidecars/yue2-qwen.tiktoken", "sidecars/yue2-vae-config.json")

# audio.cpp also accepts external sidecars and native SafeTensors packages.
DIRECTORY_FILES = {
    "ace_music": (PACKAGES["ace_music"], "config.json", "decoder/config.json", "dit/config.json",
                  "dit/tokenizer/tokenizer.json", "dit/tokenizer/tokenizer_config.json", "lm/config.json",
                  "lm/loop/config.json", "lm/tokenizer.json", "lm/tokenizer_config.json", "lyric_language.json"),
    "ace_step": (PACKAGES["ace_step"], "acestep-v15-xl-turbo/config.json", "acestep-v15-turbo/config.json",
                 "acestep-v15-base/config.json", "vae/config.json",
                 *(f"{part}/{file}" for part in ("acestep-5Hz-lm-1.7B", "Qwen3-Embedding-0.6B")
                   for file in ("config.json", "tokenizer.json", "tokenizer_config.json", "merges.txt",
                                "vocab.json", "chat_template.jinja"))),
    "stable_audio": ("model_spec.json", "model_config.json", "model.safetensors",
                     "t5gemma-b-b-ul2/model.safetensors", "t5gemma-b-b-ul2/config.json",
                     "t5gemma-b-b-ul2/tokenizer.json", "t5gemma-b-b-ul2/tokenizer.model",
                     "t5gemma-b-b-ul2/tokenizer_config.json"),
}


def image():
    import modal
    return (modal.Image.from_registry("nvidia/cuda:12.8.1-devel-ubuntu24.04", add_python="3.12")
            .apt_install("git", "build-essential", "libssl-dev", "pkg-config", "libsoxr-dev", "ca-certificates")
            .pip_install("modal==1.7.0", "cmake==3.31.6", "ninja")
            .run_commands(
                "git init /opt/audio.cpp && cd /opt/audio.cpp && "
                f"git fetch --depth 1 https://github.com/0xShug0/audio.cpp.git {REVISION} && "
                "git checkout --detach FETCH_HEAD && git submodule update --init --recursive --depth 1",
                "cd /opt/audio.cpp && cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release "
                "-DENGINE_ENABLE_CUDA=ON -DENGINE_ENABLE_NATIVE_CPU=OFF -DCMAKE_CUDA_ARCHITECTURES=89 "
                "-DAUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF && cmake --build build --target audiocpp_cli -j4")
            .add_local_python_source("comfy_split", copy=True))


def normalize_request(raw):
    if not isinstance(raw, dict):
        raise ValueError("Expected a music request")
    model = raw.get("model", "ace_music")
    gpu = raw.get("gpu", "L4")
    if not isinstance(model, str) or model not in PACKAGES or gpu not in GPUS:
        raise ValueError("Unknown music model or GPU")
    options = {"ace_music": {"lyrics", "language"}, "ace_step": {"lyrics", "language", "keyscale", "timesignature", "bpm"},
               "stable_audio": set(), "yue2": {"lyrics"}}[model]
    if raw.keys() - options - {"model", "gpu", "seed", "prompt", "duration"}:
        raise ValueError("Unsupported option for this music model")
    args = {"model": model, "seed": raw.get("seed", -1), "duration": raw.get("duration", 30)}
    for field, low, high in (("duration", 1, 360), ("seed", -1, 4294967295), ("bpm", 30, 300)):
        if field in raw:
            if type(raw[field]) is not int or not low <= raw[field] <= high:
                raise ValueError(f"{field} must be an integer in {low}..{high}")
            args[field] = raw[field]
    for field in ("prompt", "lyrics", "language", "keyscale", "timesignature"):
        value = raw.get(field, "")
        if not isinstance(value, str) or "\0" in value or len(value) > (16384 if field == "lyrics" else 4096):
            raise ValueError(f"Invalid {field}")
        if value.strip():
            args[field] = value.strip()
    if not args.get("prompt") or model == "yue2" and not args.get("lyrics"):
        raise ValueError("Enter a music prompt. YuE2 also requires lyrics.")
    if "language" in args and not re.fullmatch("[a-z]{2,3}|auto", args["language"]):
        raise ValueError("Use a language code")
    if "keyscale" in args and not re.fullmatch(r"[A-G][b#]? (major|minor)", args["keyscale"]):
        raise ValueError("Use a key such as C major")
    if "timesignature" in args and args["timesignature"] not in ("2", "3", "4", "6"):
        raise ValueError("Unsupported time signature")
    return args, gpu, f"audio.cpp · {model} · {gpu}"


def package(model, root):
    folder = root / "audio.cpp" / PACKAGES[model]
    files = YUE_FILES if model == "yue2" else ("",)
    if model in DIRECTORY_FILES and not folder.exists() and (folder.parent / model).is_dir():
        folder = folder.parent / model
        files = DIRECTORY_FILES[model]
    for filename in files:
        path = require_existing_file(root, str((folder / filename).relative_to(root)), "music model")
        if not path.stat().st_size:
            raise ValueError(f"Empty music model file: {path.name}")
    return folder / PACKAGES[model] if model in ("ace_music", "ace_step") and folder.is_dir() else folder


def command(args, root, output):
    model = args["model"]
    cmd = [CLI, "--task", "gen", "--family", model, "--model", str(package(model, root)),
           "--backend", "cuda", "--seed", str(args["seed"]), "--out-format", "pcm16", "--out", str(output)]
    opts = {k: args[k] for k in ("language", "keyscale", "timesignature", "bpm") if k in args}
    if model == "yue2":
        tokens = args["duration"] * 25
        opts.update(style=args["prompt"], semantic_min_tokens=min(200, tokens), semantic_max_tokens=tokens)
    else:
        cmd.extend(["--text", args["prompt"]])
    if model == "ace_music":
        opts["duration_sec"] = args["duration"]
        if "lyrics" in args:
            opts["lyrics"] = args["lyrics"]
    elif "lyrics" in args:
        cmd.extend(["--lyrics", args["lyrics"]])
    if model in ("ace_step", "stable_audio"):
        cmd.extend(["--duration-seconds", str(args["duration"])])
    if model == "ace_step":
        cmd.extend(["--task-route", "text2music", "--load-option", "ace_step.dit_model_path=acestep-v15-xl-turbo"])
    for key, value in opts.items():
        cmd.extend(["--request-option", f"{key}={value}"])
    return cmd


def waveform(path):
    """One peak per bar in Studio's waveform, across all channels of the PCM16 output."""
    with wave.open(str(path), "rb") as wav:
        frames = wav.getnframes()
        if not frames or wav.getsampwidth() != 2 or not wav.getframerate():
            raise ValueError("Expected a non-empty PCM16 WAV from audio.cpp")
        bars = min(160, frames)
        peaks = []
        for i in range(bars):
            count = (i + 1) * frames // bars - wav.tell()
            samples = memoryview(wav.readframes(count)).cast("h")
            if len(samples) != count * wav.getnchannels():
                raise ValueError("Incomplete audio.cpp WAV")
            peaks.append(round(max(map(abs, samples)) / 32768, 3))
        return {"duration": frames / wav.getframerate(), "peaks": peaks}


async def music_worker_l4(spec):
    return await run_worker(spec, "L4")


async def music_worker_l40s(spec):
    return await run_worker(spec, "L40S")


async def run_worker(spec, gpu):
    events, commands, volumes = modal_resources(("models", "output", "data"))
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
        return {"status": "unknown", "error": "Music generation already started without a completion record."}
    write_json(marker, {"id": job_id, "at": time.time(), "operation": "generate", "backend": "music", "device": gpu})
    await volumes["data"].commit.aio()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "music.wav"
            await events.put.aio({"type": "event", "event": {"type": "executing",
                                 "data": {"node": "1", "prompt_id": job_id}}}, partition=job_id)
            with (Path(tmp) / "render.log").open("w+b") as log:
                timeout_seconds = int(os.getenv("SPLIT_GENERATION_TIMEOUT", "1800"))
                proc = await asyncio.create_subprocess_exec(
                    *command(spec["music"], Path(storage.MOUNTS["models"]), output),
                    stdout=log, stderr=log, start_new_session=True)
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
                        raise TimeoutError(f"Music generation timed out after {timeout_seconds}s") from None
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
                    shape = await asyncio.to_thread(waveform, output)
                    target = storage.published_path(storage.output_tag(job_id), Path(output.name))
                    destination = storage.OUTPUT / target
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.to_thread(shutil.copyfile, output, destination)
                    await volumes["output"].commit.aio()
                    entry = {"type": "output", "format": "audio/wav", "filename": target.name, "subfolder": target.parent.as_posix()}
                    result = {"status": "completed", "history": {"waveform": shape, "outputs": {"1": {"audio": [entry]}},
                              "status": {"status_str": "success", "completed": True, "messages": []}}}
    except Exception as error:
        result = {"status": "failed", "error": str(error)[-1500:] or type(error).__name__}
    result.update(seconds=round(time.monotonic() - started, 3), finished_at=time.time())
    write_json(result_path, result)
    await volumes["data"].commit.aio()
    return result
