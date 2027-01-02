"""Tela MAGI-2 482B. Its sharded weights and codecs are separate from MAGI-2-preview."""
import math
from pathlib import Path

from comfy_split.dedicated import _image_size, require_existing_file, validate_relpath
from comfy_split.storage import MOUNTS

NODE = "TelaMagi2"
OUTPUT_FORMAT = "mp4"
MAX_VISION_TOKENS = 16_384
CHECKPOINTS = {
    "exl3": ("sfumato-ai/MAGI-2-UD-EXL3-2.5", "0c79477973a1a3b74062dcd38325bce049109f1a"),
    "nvfp4": ("sfumato-ai/MAGI-2-Dynamic-NVFP4", "b9b1d2c51195c06da0d3b8f72bbf4ad350c6b2c7"),
}
ROOT = "magi2-482b"
WAN_VAE = "vae/wan2.2_vae.safetensors"
ENCODER = "text_encoders/qwen3.5_27b_w4a8_int.safetensors"
AUDIO_VAE = "magi2_audio_vae.safetensors"


def releases(checkpoint):
    repo, revision = CHECKPOINTS[checkpoint]
    files = ["config.json", "model.safetensors.index.json", "audio_latent_stats.safetensors",
             *(f"model-{i:05d}-of-00041.safetensors" for i in range(1, 42))]
    return (
        (repo, revision, [(name, f"{ROOT}/{checkpoint}/{name}") for name in files]),
        ("Alissonerdx/MAGI-2-ComfyUI", "fe39e0a6d0e597fe7bbad452e1021af36359c092",
         [(Path(ENCODER).name, ENCODER), (AUDIO_VAE, f"{ROOT}/{AUDIO_VAE}")]),
        ("Qwen/Qwen3.5-27B", "81a287ca484a5e71148f5beb7f367bb5286d70f9",
         [(name, f"{ROOT}/qwen35-meta/{name}") for name in ("tokenizer.json", "config.json")]),
        ("sand-ai/MAGI-2-TurboVAED", "e71461270f40d2d3f0105961213ba959e06d668b",
         [(name, f"{ROOT}/turbo-vaed/{name}") for name in ("model.safetensors", "config.json")]),
    )


def reference_kind(name):
    from comfy_split import tela

    ext = Path(name).suffix.lower()
    if ext in tela.VIDEO_EXTS:
        return "video"
    if ext in tela.AUDIO_EXTS:
        return "audio"
    return None


def _grid_tokens(w, h, frames=1):
    # Tela v0.6.4 smart_resize_pixels / smart_resize_video_pixels. Qwen3.5
    # merges 2x2 patches of 16 px. nearbyint uses ties-to-even, like round.
    if frames == 1:
        minimum, maximum, rounded_frames = 65_536, 16_777_216, 1
    else:
        minimum, maximum, rounded_frames = 4_096, 25_165_824, 2 * round(frames / 2)
        if min(w, h) < 32:
            scale = 32 / min(w, h)
            w, h = math.floor(w * scale), math.floor(h * scale)
    cols, rows = max(1, round(w / 32)), max(1, round(h / 32))
    pixels = rounded_frames * cols * rows * 32**2
    if pixels > maximum:
        beta = math.sqrt(frames * h * w / maximum)
        cols, rows = (max(1, math.floor(side / beta / 32)) for side in (w, h))
    elif pixels < minimum:
        beta = math.sqrt(minimum / (frames * h * w))
        cols, rows = (math.ceil(side * beta / 32) for side in (w, h))
    return cols * rows


def _video_tokens(w, h):
    # Tela uses decoded frame count / fps, which can differ from container
    # duration. At 2 fps, ceil(2 * seconds) is 4..60 for any accepted clip.
    # Rounding instead of ceiling for sampling gives at least n // 2 pairs.
    # Count only the two guaranteed pairs for label/delimiter overhead.
    return min(_grid_tokens(w, h, n) * (n // 2) for n in range(4, 61)), 2


def _add_visual(visuals, name, tokens, spans):
    visuals.append((name, tokens, spans))
    # At the final checked_vision_budget: im_start, at least one text token
    # per label/timestamp and two delimiters for each *previous* span.
    minimum = sum(count + 3 * pairs for _, count, pairs in visuals) - 1
    if minimum > MAX_VISION_TOKENS:
        largest = sorted(visuals, key=lambda item: item[1], reverse=True)[:2]
        details = "、".join(f"{file}（{count:,} トークン以上）" for file, count, _ in largest)
        raise ValueError(f"{name} を含む参照素材は少なくとも {minimum:,} トークンで、上限の {MAX_VISION_TOKENS:,} を超えます。"
                         f"{details} を縮小するか、参照画像の枚数や動画の本数を減らしてください。")


def check_reference(path, reference):
    from aiohttp import web
    from comfy_split.production import probe_streams

    name, durations, visuals = reference
    kind = reference_kind(name)
    if kind is None:
        w, h = _image_size(path.parent, path.name, "参照画像")
        _add_visual(visuals, name, _grid_tokens(w, h), 1)
        return
    label = f"{name}（参照{'動画' if kind == 'video' else '音声'}）"
    try:
        with path.open("rb") as file:
            info = probe_streams(file, Path(name).suffix[1:].lower(), kind)
    except web.HTTPBadRequest:
        raise ValueError(f"{label}を読み取れません。") from None
    if kind == "video":
        # Tela v0.6.4 probes the first video stream, but FFmpeg auto-selects the stream to decode.
        video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        if video and video.get("disposition", {}).get("attached_pic"):
            raise ValueError(f"{label}の先頭の映像トラックはカバー画像です。"
                             "カバー画像を外すか、本編を最初の映像トラックにしてください。")
        seconds = info.get("video_duration_seconds")
    else:
        stream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
        if not stream:
            raise ValueError(f"{label}に音声トラックがありません。")
        duration = stream.get("duration")
        seconds = float(duration) if duration and duration != "N/A" else info["duration_seconds"]
    if seconds is None or not math.isfinite(seconds):
        raise ValueError(f"{label}の長さを確認できません。")
    # Tela v0.6.4 validate_ref_limits allows 0.1 s per clip for media rounding.
    slack = 0.1
    if not 2 - slack <= seconds <= 30 + slack:
        raise ValueError(f"{label}は{seconds:g}秒です。1本2〜30秒にしてください。")
    durations[kind].append(seconds)
    total = sum(durations[kind])
    if total > 60 + slack * len(durations[kind]):
        raise ValueError(f"{label}を含めると合計{total:g}秒です。種類ごとに合計60秒までです。")
    if kind == "video":
        if video and video.get("width") and video.get("height"):
            _add_visual(visuals, name, *_video_tokens(video["width"], video["height"]))


def normalize_request(raw):
    from comfy_split import tela

    if tela.TELA_VERSION < (0, 6, 4):
        raise ValueError("MAGI-2 requires Tela v0.6.4 or newer")
    defaults = {"checkpoint": "exl3", "resolution": "540p", "aspect_ratio": "16:9", "fps": 25,
                "seconds": 5, "steps": 16, "sampler": "euler", "seed": -1}
    if not isinstance(raw, dict) or set(raw) - defaults.keys() - {"prompt", "gpu", "first_frame", "refs"}:
        raise ValueError("Invalid MAGI-2 request fields")
    spec = {**defaults, **raw, "mode": "magi2"}
    prompt = spec.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32768:
        raise ValueError("prompt must contain 1..32768 characters")
    for key, choices in (("checkpoint", tuple(CHECKPOINTS)), ("resolution", ("540p", "720p")),
                         ("aspect_ratio", ("16:9", "9:16", "4:3", "3:4", "1:1", "21:9")),
                         ("fps", (12.5, 25)), ("sampler", ("euler", "res_2s", "dpmpp_2m", "unipc"))):
        if spec[key] not in choices:
            raise ValueError(f"Invalid MAGI-2 {key}")
    for key, low, high in (("seconds", 1, 15), ("steps", 1, 100), ("seed", -1, 0xFFFFFFFF)):
        if type(spec[key]) is not int or not low <= spec[key] <= high:
            raise ValueError(f"{key} must be an integer in [{low}, {high}]")
    if "first_frame" in spec:
        spec["first_frame"] = validate_relpath(spec["first_frame"], "first_frame", exts=tela.IMAGE_EXTS)
    if "refs" in spec:
        refs = spec["refs"]
        if not isinstance(refs, list) or len(refs) > 16:
            raise ValueError("refs must be an array of at most 16 inputs")
        spec["refs"] = [validate_relpath(ref, f"refs[{i}]", exts=tela.REF_EXTS) for i, ref in enumerate(refs)]
        counts = {"video": 0, "audio": 0}
        for ref in spec["refs"]:
            if kind := reference_kind(ref):
                counts[kind] += 1
                if counts[kind] > 10:
                    label = "動画" if kind == "video" else "単独音声"
                    raise ValueError(f"{ref} は11本目です。参照{label}は10本までです。")
    gpu = spec.pop("gpu", "auto")
    candidates = tela.allowed_gpus(spec)
    if gpu == "auto":
        gpu = candidates[0]
    if gpu not in candidates:
        raise ValueError(f"MAGI-2 {spec['checkpoint']} requires {' or '.join(candidates)}")
    return spec, gpu, f"MAGI-2（{spec['checkpoint']}、{gpu}）"


def verify_request_files(spec, models_root, input_root):
    for _, _, files in releases(spec["checkpoint"]):
        for _, path in files:
            require_existing_file(models_root, path, "MAGI-2")
    require_existing_file(models_root, WAN_VAE, "Wan VAE")
    if "first_frame" in spec:
        require_existing_file(input_root, spec["first_frame"], "first_frame")
    for ref in spec.get("refs", []):
        require_existing_file(input_root, ref, "ref")


def render_payload(spec):
    models = Path(MOUNTS["models"])
    root = models / ROOT
    inputs = Path(MOUNTS["input"])
    ckpt = root / spec["checkpoint"]
    payload = {
        "checkpoint": ckpt, "text_encoder": models / ENCODER, "tokenizer": root / "qwen35-meta/tokenizer.json",
        "video_vae": models / WAN_VAE, "turbo_vae": root / "turbo-vaed/model.safetensors",
        "audio_vae": root / AUDIO_VAE, "audio_latent_stats": ckpt / "audio_latent_stats.safetensors",
        "shift": 7, "audio_shift": 3, "spark": "on", "ram_budget": "48gb",
        **{k: spec[k] for k in ("prompt", "resolution", "aspect_ratio", "fps", "seconds", "steps", "sampler", "seed")},
        "refs": [str(inputs / name) for name in spec.get("refs", [])],
    }
    if "first_frame" in spec:
        payload["first_frame"] = inputs / spec["first_frame"]
    return payload
