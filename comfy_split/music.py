"""Dedicated music generation with a pinned CUDA audio.cpp CLI."""
from pathlib import Path
import re
import wave

from comfy_split.dedicated import require_existing_file, run_cli_worker

VERSION = "v0.9.9"
REVISION = "488cdc6f4b2e16ce01f000c5d93e717e70c0ff76"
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
            .pip_install("modal==1.7.1", "cmake==3.31.6", "ninja")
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
    if spec.get("backend") == "voice":
        from comfy_split import voice
        return await run_cli_worker(spec, gpu, backend="voice", filename="voice.wav", command=voice.command,
                                    inspect_output=voice.inspect_output)
    if spec.get("backend") == "stems":
        from comfy_split import stems
        return await run_cli_worker(spec, gpu, backend="stems", filename="stems", command=stems.command,
                                    inspect_output=stems.inspect_output, parts=stems.PARTS[spec["stems"]["model"]])
    return await run_cli_worker(spec, gpu, backend="music", filename="music.wav", command=command,
                                inspect_output=lambda path, _: ("audio", "audio/wav", {"waveform": waveform(path)}))
