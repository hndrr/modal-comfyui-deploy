"""Dedicated MiniMax-H3, MAGI-2 and Ideogram inference backend powered by sfumato-ai/tela."""

import asyncio
import base64
import json
import math
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from contextlib import suppress
from pathlib import Path, PurePosixPath

from comfy_split import ideogram, magi2
from comfy_split.dedicated import modal_resources, require_existing_file, validate_relpath, wait_for_allocation
from comfy_split.media_server import version as file_version
from comfy_split.state import write_json
from comfy_split.storage import (
    JOBS,
    MOUNTS,
    OUTPUT,
    STATE,
    catalog_revision,
    output_tag,
    published_path,
)

# v0.5.14 introduced upload-only HTTP defaults and restricted per-request options.
_release = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", os.environ.get("SPLIT_TELA_VERSION", ""))
TELA_VERSION = tuple(map(int, _release.groups())) if _release else ()
RESTRICTED_HTTP = TELA_VERSION >= (0, 5, 14)

TELA_GPUS = ("RTX-PRO-6000", "L40S")
TELA_WORKERS = {
    "RTX-PRO-6000": "tela_worker_rtx",
    "L40S": "tela_worker_l40s",
}

MODES = ("fl2va", "ref2va", "image")
DEFAULT_CHECKPOINTS = {
    "fl2va": "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
    "ref2va": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
    "image": "minimax_h3_image_pruned_int8_convrot.safetensors",
}
REQUIRED_TEXT_ENCODER = "qwen3vl_32b_minimax_h3_int8_convrot.safetensors"
W4A8_TEXT_ENCODER = "qwen3vl_32b_minimax_h3_int4.safetensors"
NVFP4_TEXT_ENCODERS = ("qwen3vl_32b_minimax_h3_nvfp4.safetensors", "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors")
VIDEO_VAE_FP16 = "minimax_h3_video_vae_fp16.safetensors"
VIDEO_VAE_INT8 = "minimax_h3_video_vae_int8_convrot.safetensors"
AUDIO_VAE_FP32 = "minimax_h3_audio_vae_fp32.safetensors"
IMAGE_VAES = (
    "ostris_h3_image_vae_fp16.safetensors",
    "minimax_h3_image_vae_fp16.safetensors",
)

FL2VA_8STEP_KNOTS = "1,0.976744,0.947368,0.909091,0.857143,0.782609,0.666667,0.461538,0"
PRESETS = {
    "fl2va_turbo8": {
        "mode": "fl2va",
        "checkpoint": DEFAULT_CHECKPOINTS["fl2va"],
        "loras": [{"name": "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors", "strength": 1.0}],
        "sampler": "euler",
        "cfg": 1.0,
        "shift": "6/3",
        "knots": FL2VA_8STEP_KNOTS,
    },
    "ref2va_pika6": {
        "mode": "ref2va",
        "checkpoint": DEFAULT_CHECKPOINTS["ref2va"],
        "loras": [{"name": "pika_h3_flex_ref2va_v1_bf16.safetensors", "strength": 1.0}],
        "sampler": "lcm",
        "cfg": 1.0,
        "shift": "12/3",
    },
    "anyflow2_t2va": {
        "mode": "fl2va",
        "checkpoint": DEFAULT_CHECKPOINTS["fl2va"],
        "loras": [{"name": "anyflow2_h3_t2va_33b_4step_bf16.safetensors", "strength": 1.0, "mode": "fold"}],
        "sampler": "euler",
        "steps": 4,
        "cfg": 1.0,
        "shift": "12/3",
    },
    "anyflow2_ref2va": {
        "mode": "ref2va",
        "checkpoint": "Minimax-h3_Singularity_ref2va_Pruned_v1.3_int8.safetensors",
        "loras": [{"name": "anyflow2_h3_ref2va_33b_4step_bf16.safetensors", "strength": 1.0, "mode": "fold"}],
        "sampler": "euler",
        "steps": 4,
        "cfg": 1.0,
        "shift": "12/3",
    },
    "image_pdd6": {
        "mode": "image",
        "checkpoint": DEFAULT_CHECKPOINTS["image"],
        "loras": [],
    },
    "viggle_remake_swap": {
        "mode": "ref2va",
        "checkpoint": "viggle_remake_swap_pruned_int8_convrot.safetensors",
        "tela_preset": "viggle-remake",
    },
    "viggle_remake_edit": {
        "mode": "ref2va",
        "checkpoint": "viggle_remake_edit_pruned_int8_convrot.safetensors",
        "tela_preset": "viggle-remake",
        "knots": "1.0,0.983607,0.96,0.923077,0.857143,0.705882,0.0",
    },
}

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi"})
AUDIO_EXTS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a"})
# Uploaded videos that inspect_media can probe before dispatch.
CLIP_EXTS = VIDEO_EXTS - {".avi"}
REF_EXTS = IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS

IMAGE_OUTPUT_FORMATS = ("png", "jpg", "webp")
AUDIO_MODES = ("generate", "forced", "none")
SAMPLERS = ("lcm", "euler", "piflow", "res_multistep", "res_2s")
LORA_MODES = ("fold", "branch", "ref")
DIT_QUANTS = ("bf16", "int8", "w4a4", "w4a8", "nvfp4", "nvfp4a8")
BLACKWELL_ONLY_QUANTS = frozenset({"nvfp4", "nvfp4a8"})
ADA_ONLY_DIT_QUANTS = frozenset({"w4a4"})
VAE_DEC_QUANTS = ("int8", "int4", "int8:bf16", "fp16")
TEXT_QUANTS = ("int8", "int4", "w4a8", "w4a16", "nvfp4", "nvfp4a8")
STEP_CACHES = ("off", "reuse", "tea", "taylor")
CUDA_GRAPHS = ("off", "on", "auto")
_CARRY_FRAMES = r"(?:auto|[5-9]|[1-9][0-9]{1,8})"
_WINDOW_BLEND_RE = re.compile(
    rf"auto|average|pin(?::(?:full|{_CARRY_FRAMES}))?"
    rf"|warmup(?::(?:auto|[1-9][0-9]{{0,8}})(?::{_CARRY_FRAMES})?)?"
)
WINDOW_ROPES = ("local", "global")
MAX_VIDEO_FRAMES = 719  # 17 * 42 + 5 (largest 17k + 5 <= 720)
TELA_NODE_TYPE = "TelaMiniMaxH3"
CLI_MODELS = {"magi2": magi2, "ideogram": ideogram}

_SIZE_MP_RE = re.compile(r"^(\d+(?:\.\d+)?)mp$", re.IGNORECASE)
_SIZE_WH_RE = re.compile(r"^(\d+)[xX](\d+)$")
_SHIFT_RE = re.compile(r"^\d+(?:\.\d+)?/\d+(?:\.\d+)?$")
_REF_CACHE_RE = re.compile(r"^(?:off|auto|dna(?::\d+(?:,\d+)*)?)$")

WORKER_ID = uuid.uuid4().hex


def deployed_workers(app_name):
    import modal

    return {device: modal.Function.from_name(app_name, name) for device, name in TELA_WORKERS.items()}


def _requires_blackwell(spec: dict) -> bool:
    quant = spec.get("quant") or {}
    if quant.get("dit") in BLACKWELL_ONLY_QUANTS or quant.get("text") in BLACKWELL_ONLY_QUANTS:
        return True
    checkpoint = str(spec.get("checkpoint", "")).lower()
    return "nvfp4" in checkpoint


def _requires_ada(spec: dict) -> bool:
    quant = spec.get("quant") or {}
    if quant.get("dit") in ADA_ONLY_DIT_QUANTS:
        return True
    return spec.get("mode") != "image" and not spec.get("dwd_adapter") and quant.get("vae_video_dec") == "int4"


def allowed_gpus(record_or_spec) -> tuple[str, ...]:
    """Return Modal GPU names compatible with the quantization settings of this Tela job."""
    spec = (
        record_or_spec.get("body", {}).get("tela")
        if isinstance(record_or_spec, dict) and "body" in record_or_spec
        else record_or_spec
    )
    if not isinstance(spec, dict):
        return TELA_GPUS
    needs_blackwell = _requires_blackwell(spec)
    needs_ada = _requires_ada(spec)
    if needs_blackwell and needs_ada:
        return ()
    if needs_blackwell:
        return ("RTX-PRO-6000",)
    if needs_ada:
        return ("L40S",)
    return TELA_GPUS


def _require_any_existing_file(root: Path, rels: tuple[str, ...], label: str) -> Path:
    root_resolved = root.resolve()
    for rel in rels:
        target = (root_resolved / rel).resolve()
        if target.is_relative_to(root_resolved) and target.is_file():
            return target
    raise ValueError(f"{label} not found (expected one of: {', '.join(rels)})")


def _validate_size(raw: str, label: str, *, allow_wh: bool = True) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a non-empty string")
    value = raw.strip()
    if m := _SIZE_MP_RE.fullmatch(value):
        mp = float(m.group(1))
        if not math.isfinite(mp) or not 0.05 <= mp <= 20.0:
            raise ValueError(f"{label} megapixels must be between 0.05 and 20.0")
        return value.lower()
    if allow_wh and (m := _SIZE_WH_RE.fullmatch(value)):
        w, h = int(m.group(1)), int(m.group(2))
        if not (256 <= w <= 4096 and 256 <= h <= 4096 and w % 32 == 0 and h % 32 == 0):
            raise ValueError(f"{label} width/height must be multiples of 32 in 256..4096")
        return f"{w}x{h}"
    if not allow_wh:
        raise ValueError(f"{label} must be <float>mp (e.g. 0.92mp)")
    raise ValueError(f"{label} must be <WxH> or <float>mp (e.g. 832x480 or 0.92mp)")


def _validate_knots(raw) -> str:
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        try:
            values = [float(item) for item in items]
        except ValueError as exc:
            raise ValueError("knots must be comma-separated numbers") from exc
    elif isinstance(raw, list) and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in raw):
        values = [float(v) for v in raw]
    else:
        raise ValueError("knots must be a comma-separated string or array of numbers")
    if not 2 <= len(values) <= 101 or any(not math.isfinite(v) or not 0.0 <= v <= 1.0 for v in values):
        raise ValueError("knots must contain 2..101 values in [0.0, 1.0]")
    formatted = []
    f32_values = []
    for v in values:
        f32 = struct.unpack("f", struct.pack("f", v))[0]
        text = f"{f32:.7g}"
        parsed = struct.unpack("f", struct.pack("f", float(text)))[0]
        formatted.append(text)
        f32_values.append(parsed)
    if f32_values[-1] != 0.0:
        raise ValueError("knots must end with 0.0")
    for prev, curr in zip(f32_values, f32_values[1:]):
        if not prev > curr:
            raise ValueError("knots must be strictly decreasing at float32 precision")
    return ",".join(formatted)


def _validate_spectral(value, steps, width, height):
    """Check Tela's schedule before allocation. Fixed dimensions are latent HxW."""
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("spectral must be a string of at most 2048 characters")
    mode, _, schedule = value.partition(":")
    if mode == "speed" and TELA_VERSION < (0, 5, 24):
        raise ValueError("spectral speed requires Tela v0.5.24 or later")
    decimal = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
    if auto := re.fullmatch(rf"(?:on|speed)(?::({decimal})(?::({decimal}))?)?", value):
        delta, scale = auto.groups()
        if (delta and not 0 < float(delta) < 1) or (scale and not 0 <= float(scale) <= 1):
            raise ValueError("spectral needs 0 < delta < 1 and 0 <= min_scale <= 1")
        return
    if mode not in ("fixed", "on", "speed") or "@" not in schedule:
        raise ValueError("spectral must be off, on or speed with optional :delta[:min_scale] or :schedule, or fixed:schedule")
    if steps is None:
        raise ValueError("fixed spectral schedules need steps or knots for a custom checkpoint")
    previous_step = -1
    previous = ()
    for item in schedule.split(","):
        stage = re.fullmatch(rf"(?:({decimal})|([0-9]+)x([0-9]+))@([0-9]+)", item)
        if not stage:
            raise ValueError("spectral fixed stages must use scale@step or latent_HxW@step")
        scale, h, w, index = stage.groups()
        step = int(index)
        if (previous_step < 0 and step != 0) or not previous_step < step < steps:
            raise ValueError("spectral steps must start at 0, increase and stay below the sampling step count")
        if scale:
            current = (float(scale),)
            if not 0 < current[0] <= 1:
                raise ValueError("spectral scale must be in (0, 1]")
        else:
            current = (int(h), int(w))
            if any(n < 2 or n > 512 or n % 2 for n in current):
                raise ValueError("spectral latent dimensions must be even numbers in 2..512")
            if width is None:
                raise ValueError("spectral latent dimensions require size=WxH or width and height; use scale@step for MP")
            if current[0] * 16 > height or current[1] * 16 > width:
                raise ValueError("spectral stage exceeds the output dimensions")
        if previous and (len(previous) != len(current) or any(a > b for a, b in zip(previous, current))):
            raise ValueError("spectral stages must use the same units and must not shrink")
        previous, previous_step = current, step


def _validate_video_frames(frames) -> int:
    if type(frames) is not int or not 5 <= frames <= MAX_VIDEO_FRAMES:
        raise ValueError(f"frames for video must be an integer satisfying 17*k + 5 in 5..{MAX_VIDEO_FRAMES} (e.g. 22, 39, 73, 124)")
    if (frames - 5) % 17 != 0:
        k = (frames - 5) // 17
        lower = 17 * k + 5
        upper = lower + 17
        hint = f"{lower} or {upper}" if upper <= MAX_VIDEO_FRAMES else str(lower)
        raise ValueError(f"frames for video must satisfy 17*k + 5 (nearest valid values for {frames}: {hint})")
    return frames


def _is_multi_window(frames: int, window_frames: int | None) -> bool:
    """Match Tela's plan_windows/snap_window_tokens single- vs multi-window split."""
    if not window_frames or frames <= 5:
        return False
    total_video_t = (frames - 5) // 17 * 5 + 2
    if total_video_t < 12 or (total_video_t - 2) % 5 != 0:
        return False
    win_t = 5 * max(2, (window_frames - 5 + 8) // 17) + 2
    return total_video_t > win_t


def normalize_request(raw) -> tuple[dict, str, str]:
    """Validate and normalize a generate_h3 request without touching the filesystem.

    Returns (normalized_spec, selected_gpu, gpu_reason).
    """
    if not isinstance(raw, dict):
        raise ValueError("Request body must be a JSON object")
    feature_keys = {"controlnet", "dials", "spark_reblock_reuse", "latent_upscaler",
                    "stop_after_step", "resume_from", "resume_step", "resume_lifted"}
    allowed_fields = {
        "mode", "preset", "prompt", "prompt_neg", "checkpoint", "loras",
        "first_frame", "last_frame", "refs", "pins", "keyframe_until",
        "canvas", "mask", "denoise", "diff_diffusion", "facefix", "refmods",
        "size", "width", "height", "frames", "seed", "audio", "audio_window",
        "output_format", "crf",
        "quant", "sampler", "steps", "knots", "cfg", "shift",
        "spark", "ref_cache", "step_cache", "step_cache_thresh",
        "dwd_adapter", "window_frames", "window_overlap", "window_blend", "window_rope",
        "extend", "prefix_noise_aug", "dub", "guidance", "slg", "spectral",
        "cuda_graph", "gpu", "gpu_limit",
        *feature_keys,
    }
    unknown = sorted(set(raw) - allowed_fields)
    if unknown:
        raise ValueError("Unknown parameters: " + ", ".join(unknown[:5]))
    if TELA_VERSION < (0, 5, 21) and {"extend", "dub", "guidance", "slg"}.intersection(raw):
        raise ValueError("extend, dub, guidance and slg require Tela v0.5.21 or later")

    mode = raw.get("mode")
    preset_name = raw.get("preset")
    preset = {}
    if preset_name is not None:
        if preset_name not in PRESETS:
            raise ValueError(f"preset must be one of: {', '.join(PRESETS)}")
        preset = PRESETS[preset_name]
        if mode is None:
            mode = preset["mode"]
        elif mode != preset["mode"]:
            raise ValueError(f"preset '{preset_name}' requires mode='{preset['mode']}'")
    if mode not in MODES:
        raise ValueError(f"mode must be one of: {', '.join(MODES)}")
    is_remake = preset.get("tela_preset") == "viggle-remake"

    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16384:
        raise ValueError("prompt must be a non-empty string up to 16384 characters")
    prompt = prompt.strip()

    prompt_neg = raw.get("prompt_neg", "")
    if prompt_neg is None:
        prompt_neg = ""
    if not isinstance(prompt_neg, str) or len(prompt_neg) > 8192:
        raise ValueError("prompt_neg must be a string up to 8192 characters")

    checkpoint = validate_relpath(
        raw.get("checkpoint") or preset.get("checkpoint") or DEFAULT_CHECKPOINTS[mode],
        "checkpoint",
        exts=frozenset({".safetensors"}),
    )

    raw_loras = preset.get("loras", []) if "loras" not in raw or raw["loras"] is None else raw["loras"]
    if not isinstance(raw_loras, list) or len(raw_loras) > 4:
        raise ValueError("loras must be an array of at most 4 items")
    loras = []
    for idx, entry in enumerate(raw_loras):
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict):
            raise ValueError(f"loras[{idx}] must be an object")
        lora_name = validate_relpath(entry.get("name"), f"loras[{idx}].name", exts=frozenset({".safetensors"}))
        strength = entry.get("strength", 1.0)
        if not isinstance(strength, (int, float)) or isinstance(strength, bool) or not math.isfinite(strength) or not -4.0 <= float(strength) <= 4.0:
            raise ValueError(f"loras[{idx}].strength must be in [-4.0, 4.0]")
        lora_mode = entry.get("mode")
        if lora_mode is not None and lora_mode not in LORA_MODES:
            raise ValueError(f"loras[{idx}].mode must be one of: {', '.join(LORA_MODES)}")
        item = {"name": lora_name, "strength": float(strength)}
        if lora_mode:
            item["mode"] = lora_mode
        loras.append(item)

    if preset_name in ("anyflow2_t2va", "anyflow2_ref2va"):
        basis = preset["loras"][0]["name"]
        if not any(lora["name"] == basis and lora["strength"] and lora.get("mode") != "ref" for lora in loras):
            raise ValueError(f"{preset_name} requires the AnyFlow basis LoRA {basis}")

    dwd_adapter = raw.get("dwd_adapter")
    if dwd_adapter is not None:
        if mode == "image":
            raise ValueError("dwd_adapter is only supported for video modes")
        dwd_adapter = validate_relpath(dwd_adapter, "dwd_adapter", exts=frozenset({".safetensors"}))

    first_frame = raw.get("first_frame")
    last_frame = raw.get("last_frame")
    if first_frame is not None:
        if mode == "image":
            raise ValueError("first_frame requires video generation")
        first_frame = validate_relpath(first_frame, "first_frame", exts=IMAGE_EXTS)
    if last_frame is not None:
        if mode == "image":
            raise ValueError("last_frame requires video generation")
        last_frame = validate_relpath(last_frame, "last_frame", exts=IMAGE_EXTS)

    raw_refs = raw.get("refs") or []
    multi_video = mode == "ref2va" and not is_remake
    max_refs = 16 if multi_video else 9
    if not isinstance(raw_refs, list) or len(raw_refs) > max_refs:
        raise ValueError(f"refs must be an array of at most {max_refs} items")
    refs = []
    image_refs = []
    video_ref_count = 0
    has_vae_guide = False
    audio_ref_count = 0
    for idx, entry in enumerate(raw_refs):
        if isinstance(entry, str):
            entry = {"filename": entry}
        if not isinstance(entry, dict):
            raise ValueError(f"refs[{idx}] must be an object or filename string")
        fname = validate_relpath(entry.get("filename"), f"refs[{idx}].filename", exts=REF_EXTS)
        ext = PurePosixPath(fname).suffix.lower()
        ref_item = {"filename": fname}
        prompt_only = entry.get("prompt_only", False)
        if type(prompt_only) is not bool:
            raise ValueError(f"refs[{idx}].prompt_only must be a boolean")
        ref_size = entry.get("size")
        image_size_mode = ref_size in ("match", "max")
        if (prompt_only or image_size_mode) and TELA_VERSION < (0, 5, 20):
            raise ValueError("prompt_only and reference sizes match/max require Tela v0.5.20 or later")
        if prompt_only:
            if is_remake or ext in AUDIO_EXTS or (mode == "image" and ext in VIDEO_EXTS):
                raise ValueError(f"refs[{idx}].prompt_only requires an image or a video guide outside Viggle Remake")
            ref_item["prompt_only"] = True
        if ext in VIDEO_EXTS:
            video_ref_count += 1
            has_vae_guide = has_vae_guide or not prompt_only
            if video_ref_count > 1 and not multi_video:
                raise ValueError("multiple guide videos require mode='ref2va' without Viggle Remake")
            if ref_size is not None:
                ref_item["size"] = _validate_size(ref_size, f"refs[{idx}].size", allow_wh=False)
        elif ext in AUDIO_EXTS:
            audio_ref_count += 1
            if audio_ref_count > 1:
                raise ValueError("refs accepts at most 1 reference audio file")
            if ref_size is not None:
                raise ValueError(f"refs[{idx}].size is not supported for audio references")
        else:
            if ref_size is not None:
                ref_item["size"] = ref_size if image_size_mode else _validate_size(ref_size, f"refs[{idx}].size")
            image_refs.append(ref_item)
        refs.append(ref_item)

    canvas = raw.get("canvas")
    if canvas is not None:
        canvas_exts = IMAGE_EXTS | VIDEO_EXTS if mode == "image" else VIDEO_EXTS
        canvas = validate_relpath(canvas, "canvas", exts=canvas_exts)
    mask = raw.get("mask")
    if mask is not None:
        if not canvas:
            raise ValueError("mask requires a canvas")
        if isinstance(mask, str):
            mask = {"filename": mask}
        if not isinstance(mask, dict) or set(mask) - {"filename", "invert", "grow", "feather"}:
            raise ValueError("mask must be a filename or an object with filename and optional invert, grow, feather")
        mask = {**mask, "filename": validate_relpath(mask.get("filename"), "mask.filename", exts=IMAGE_EXTS | VIDEO_EXTS)}
        if "invert" in mask and type(mask["invert"]) is not bool:
            raise ValueError("mask.invert must be a boolean")
        for key in ("grow", "feather"):
            if key in mask and (type(mask[key]) is not int or not 0 <= mask[key] <= 256):
                raise ValueError(f"mask.{key} must be an integer in 0..256 pixels")
    denoise = raw.get("denoise")
    if denoise is not None and (not canvas or type(denoise) not in (int, float) or not 0 < denoise <= 1):
        raise ValueError("denoise requires a canvas and a number in (0, 1]")
    diff_diffusion = raw.get("diff_diffusion")
    if diff_diffusion is not None and (not mask or diff_diffusion not in ("auto", "on", "off")):
        raise ValueError("diff_diffusion requires a mask and must be auto, on, or off")
    facefix = raw.get("facefix")
    if facefix is not None and (type(facefix) is not bool or (facefix and not mask)):
        raise ValueError("facefix must be a boolean and requires a mask when enabled")

    raw_refmods = raw.get("refmods", [])
    if not isinstance(raw_refmods, list) or len(raw_refmods) > 9:
        raise ValueError("refmods must be an array of at most 9 items")
    refmods = []
    for idx, item in enumerate(raw_refmods):
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict) or set(item) - {"name", "strength", "copies"}:
            raise ValueError(f"refmods[{idx}] must be a filename or an object with name, strength, copies")
        name = validate_relpath(item.get("name"), f"refmods[{idx}].name", exts={".safetensors"})
        strength = item.get("strength", 1.0)
        copies = item.get("copies", 1)
        if type(strength) not in (int, float) or not 0 <= strength <= 1:
            raise ValueError(f"refmods[{idx}].strength must be in [0, 1]")
        if type(copies) is not int or not 1 <= copies <= 10:
            raise ValueError(f"refmods[{idx}].copies must be an integer in 1..10")
        refmods.append({"name": name, "strength": strength, "copies": copies})
    if is_remake and (not video_ref_count or not (image_refs or refmods)):
        raise ValueError("Viggle Remake requires a guide video and at least one reference image or visual RefMod")

    size = raw.get("size")
    width = raw.get("width")
    height = raw.get("height")
    if size is not None and (width is not None or height is not None):
        raise ValueError("Specify either size or width+height, not both")
    if size is not None:
        size = _validate_size(size, "size")
    elif width is not None or height is not None:
        if type(width) is not int or type(height) is not int:
            raise ValueError("width and height must both be integers")
        if not (256 <= width <= 4096 and 256 <= height <= 4096 and width % 32 == 0 and height % 32 == 0):
            raise ValueError("width and height must be multiples of 32 in 256..4096")

    if mode == "image":
        if raw.get("frames") not in (None, 1):
            raise ValueError("mode='image' requires frames=1 (or omitted)")
        frames = 1
        if raw.get("audio") is not None:
            raise ValueError("audio is not supported for mode='image'")
        audio = None
        output_format = raw.get("output_format") or "png"
        if output_format not in IMAGE_OUTPUT_FORMATS:
            raise ValueError(f"output_format for image must be one of: {', '.join(IMAGE_OUTPUT_FORMATS)}")
        crf = None
    else:
        frames = _validate_video_frames(raw.get("frames", 73))
        audio = raw.get("audio", "forced" if is_remake else "generate")
        if audio not in AUDIO_MODES:
            raise ValueError(f"audio must be one of: {', '.join(AUDIO_MODES)}")
        if audio == "forced" and not audio_ref_count:
            if video_ref_count > 1:
                raise ValueError("audio='forced' with multiple guide videos requires a separate audio file in refs")
            if not has_vae_guide:
                raise ValueError("audio='forced' requires a guide video without prompt_only or a reference audio file in refs")
        output_format = raw.get("output_format") or "mp4"
        if output_format != "mp4":
            raise ValueError("output_format for video must be 'mp4'")
        crf = raw.get("crf")
        if crf is not None and (type(crf) is not int or not 0 <= crf <= 51):
            raise ValueError("crf must be an integer in 0..51")

    audio_window = raw.get("audio_window")
    if audio_window is not None:
        if audio != "forced":
            raise ValueError("audio_window requires a video with audio='forced'")
        if not isinstance(audio_window, dict) or set(audio_window) != {"start_ms", "end_ms"}:
            raise ValueError("audio_window requires start_ms and end_ms")
        start, end = audio_window["start_ms"], audio_window["end_ms"]
        if type(start) is not int or type(end) is not int or not 0 <= start < end or end * 24 > frames * 1000:
            raise ValueError("audio_window requires integer milliseconds with 0 <= start_ms < end_ms within the video")

    pins = raw.get("pins", [])
    if not isinstance(pins, list) or any(pin is not None and (type(pin) is not int or not 0 <= pin < frames) for pin in pins):
        raise ValueError("pins must contain frame indices in [0, frames) or null for unpinned images")
    if pins and (mode == "image" or len(pins) != len(image_refs)):
        raise ValueError("pins requires video generation and one frame index per reference image in refs")
    if any(pin is not None and ref.get("prompt_only") for pin, ref in zip(pins, image_refs)):
        raise ValueError("pins must use null for prompt_only images")
    pinned = [pin for pin in pins if pin is not None]
    if pins and not pinned:
        raise ValueError("omit pins to leave all reference images unpinned")
    if len(set(pinned)) != len(pinned) or (first_frame and 0 in pinned) or (last_frame and frames - 1 in pinned):
        raise ValueError("pins, first_frame and last_frame must use distinct frame indices")
    if facefix and (is_remake or first_frame or last_frame or pins):
        raise ValueError("facefix cannot be combined with Viggle Remake or keyframes")
    keyframe_until = raw.get("keyframe_until")
    if is_remake and keyframe_until is None:
        keyframe_until = 0.9
    if keyframe_until is not None and (
        mode == "image" or type(keyframe_until) not in (int, float) or not 0 <= keyframe_until <= 1
    ):
        raise ValueError("keyframe_until requires video generation and a number in [0, 1]")

    seed = raw.get("seed", -1)
    if type(seed) is not int or not -1 <= seed <= 0xFFFFFFFF:
        raise ValueError("seed must be -1 (random) or an integer in 0..4294967295")

    quant_raw = raw.get("quant") or {}
    if not isinstance(quant_raw, dict) or set(quant_raw) - {"dit", "vae_video_dec", "text"}:
        raise ValueError("quant may only specify dit, vae_video_dec, text")
    quant = {}
    if TELA_VERSION < (0, 5, 22) and (quant_raw.get("text") == "w4a16" or quant_raw.get("vae_video_dec") == "fp16"):
        raise ValueError("text=w4a16 and vae_video_dec=fp16 require Tela v0.5.22 or later")
    if "dit" in quant_raw and quant_raw["dit"] is not None:
        if quant_raw["dit"] not in DIT_QUANTS:
            raise ValueError(f"quant.dit must be one of: {', '.join(DIT_QUANTS)}")
        quant["dit"] = quant_raw["dit"]
    if "vae_video_dec" in quant_raw and quant_raw["vae_video_dec"] is not None:
        if mode == "image" or dwd_adapter:
            raise ValueError("quant.vae_video_dec cannot be used with mode='image' or dwd_adapter")
        if quant_raw["vae_video_dec"] not in VAE_DEC_QUANTS:
            raise ValueError(f"quant.vae_video_dec must be one of: {', '.join(VAE_DEC_QUANTS)}")
        quant["vae_video_dec"] = quant_raw["vae_video_dec"]
    elif mode != "image" and not dwd_adapter:
        quant["vae_video_dec"] = "int8"
    if "text" in quant_raw and quant_raw["text"] is not None:
        if quant_raw["text"] not in TEXT_QUANTS:
            raise ValueError(f"quant.text must be one of: {', '.join(TEXT_QUANTS)}")
        quant["text"] = quant_raw["text"]

    sampler = raw.get("sampler", preset.get("sampler"))
    if sampler is not None and sampler not in SAMPLERS:
        raise ValueError(f"sampler must be one of: {', '.join(SAMPLERS)}")
    if (sampler == "res_2s" or audio_window is not None) and TELA_VERSION < (0, 5, 19):
        raise ValueError("res_2s and audio_window require Tela v0.5.19 or later")

    spark = raw.get("spark", mode != "image")
    if type(spark) is not bool:
        raise ValueError("spark must be a boolean")

    advanced = {}
    if feature_keys.intersection(raw) and TELA_VERSION < (0, 5, 20):
        raise ValueError("H3 controls and latent upscaling require Tela v0.5.20 or later")
    if mode == "image" and (feature_keys - {"dials"}).intersection(raw):
        raise ValueError("ControlNet, Spark reblock and latent upscaling require video generation")
    if "spark_reblock_reuse" in raw:
        if not spark or type(raw["spark_reblock_reuse"]) is not bool:
            raise ValueError("spark_reblock_reuse requires spark and a boolean")
        advanced["spark_reblock_reuse"] = raw["spark_reblock_reuse"]

    if "controlnet" in raw:
        c = raw["controlnet"]
        if not isinstance(c, dict) or set(c) - {"name", "control", "strength", "start", "end"}:
            raise ValueError("controlnet requires name, control and optional strength, start, end")
        name = validate_relpath(c.get("name"), "controlnet.name", exts={".safetensors"})
        control = validate_relpath(c.get("control"), "controlnet.control", exts=IMAGE_EXTS | VIDEO_EXTS)
        strength, start, end = c.get("strength", 1), c.get("start", 0), c.get("end", 1)
        if (any(type(n) not in (int, float) or not math.isfinite(n) for n in (strength, start, end))
                or strength < 0 or not 0 <= start <= end <= 1):
            raise ValueError("controlnet requires strength >= 0 and 0 <= start <= end <= 1")
        if quant.get("dit") not in (None, "int8", "bf16") or (
                not quant.get("dit") and re.search("nvfp4|w4a[48]|int4", checkpoint, re.I)):
            raise ValueError("controlnet requires int8 or bf16 DiT")
        if (canvas or raw.get("window_frames") is not None or raw.get("ref_cache") not in (None, "off")
                or raw.get("step_cache") not in (None, "off") or any(item.get("mode") == "ref" for item in loras)):
            raise ValueError("controlnet cannot use canvas, windows, caches or ref LoRAs")
        advanced["controlnet"] = dict(name=name, control=control, strength=strength, start=start, end=end)

    dials = raw.get("dials", [])
    if not isinstance(dials, list) or len(dials) > 16:
        raise ValueError("dials must be an array of at most 16 steering vectors")
    for dial in dials:
        if not isinstance(dial, dict) or set(dial) - {"name", "strength", "hold"}:
            raise ValueError("dials require name and optional strength and hold")
        name = validate_relpath(dial.get("name"), "dial.name", exts={".safetensors"})
        strength, hold = dial.get("strength", 1), dial.get("hold", False)
        if type(strength) not in (int, float) or not math.isfinite(strength) or type(hold) is not bool:
            raise ValueError("dial strength must be finite and hold must be boolean")
        advanced.setdefault("dials", []).append(dict(name=name, strength=strength, hold=hold))

    steps = raw.get("steps", preset.get("steps"))
    if steps is not None and (type(steps) is not int or not 1 <= steps <= 100):
        raise ValueError("steps must be an integer in 1..100")
    if "latent_upscaler" in raw:
        lift = raw["latent_upscaler"]
        if not isinstance(lift, dict) or set(lift) - {"name", "scale", "size", "stage1_steps", "stage2_steps", "split", "denoise"}:
            raise ValueError("Invalid latent_upscaler settings")
        if is_remake or audio_window:
            raise ValueError("latent_upscaler cannot use Viggle Remake or audio_window")
        lift = {**lift, "name": validate_relpath(lift.get("name"), "latent_upscaler.name", exts={".safetensors"})}
        if "size" in lift:
            if "scale" in lift or not isinstance(lift["size"], str) or not _SIZE_WH_RE.fullmatch(lift["size"]):
                raise ValueError("latent_upscaler requires either size WxH or scale")
            lift["size"] = _validate_size(lift["size"], "latent_upscaler.size")
        else:
            scale = lift.setdefault("scale", 2)
            if type(scale) not in (float, int) or not 0 < scale <= 4:
                raise ValueError("latent_upscaler.scale must be in (0, 4]")
        if "stage1_steps" in lift or "stage2_steps" in lift or "split" in lift:
            s1, s2 = lift.get("stage1_steps"), lift.get("stage2_steps")
            if any(type(n) is not int or n < 1 for n in (s1, s2)) or s1 + s2 > 100:
                raise ValueError("latent_upscaler needs two positive stage step counts totaling at most 100")
            if "denoise" in lift or (denoise is not None and denoise < 1):
                raise ValueError("latent_upscaler split stages cannot use denoise")
            if "split" in lift and (type(lift["split"]) not in (float, int) or not 0 < lift["split"] < 1):
                raise ValueError("latent_upscaler.split must be in (0, 1)")
            if "steps" in raw and steps != s1 + s2:
                raise ValueError("steps must match latent_upscaler stage1_steps + stage2_steps")
            steps = s1 + s2
        elif "denoise" in lift:
            if type(lift["denoise"]) not in (int, float) or not 0 < lift["denoise"] <= 1:
                raise ValueError("latent_upscaler.denoise must be in (0, 1]")
        elif dwd_adapter:
            raise ValueError("latent_upscaler with dwd_adapter needs split stages or denoise")
        advanced["latent_upscaler"] = lift

    # Explicit steps without explicit knots overrides the preset's knots so tela honors steps.
    if raw.get("knots") is not None:
        knots_raw = raw["knots"]
    elif steps is not None:
        knots_raw = None
    else:
        knots_raw = preset.get("knots")
    knots = _validate_knots(knots_raw) if knots_raw is not None else None

    lift = advanced.get("latent_upscaler", {})
    if knots and "stage1_steps" in lift:
        values = knots.split(",")
        if len(values) != steps + 1 or lift.get("split", 0) >= float(values[lift["stage1_steps"] - 1]):
            raise ValueError("latent_upscaler stages or split sigma do not match knots")

    manual = {"stop_after_step", "resume_step", "resume_from", "resume_lifted"}.intersection(raw)
    if manual:
        stopping = "stop_after_step" in raw
        if lift or (stopping and len(manual) > 1):
            raise ValueError("Use only one of latent_upscaler, stop_after_step and manual resume")
        if canvas or "controlnet" in advanced:
            raise ValueError("Manual SelfLift cannot use a separate canvas or ControlNet")
        step_key = "stop_after_step" if stopping else "resume_step"
        step = raw.get(step_key)
        total = len(knots.split(",")) - 1 if knots else steps
        if not total or type(step) is not int or not 1 <= step < total:
            raise ValueError(f"{step_key} must be positive and below the total specified by steps or knots")
        advanced[step_key] = step
        if not stopping:
            if size and size.endswith("mp"):
                raise ValueError("resume_step needs the latent dimensions, not megapixels")
            if not isinstance(raw.get("resume_from"), str) or type(raw.get("resume_lifted", False)) is not bool:
                raise ValueError("resume_step requires resume_from (job UUID) and optional boolean resume_lifted")
            advanced["resume_from"] = str(uuid.UUID(raw["resume_from"]))
            advanced["resume_lifted"] = raw.get("resume_lifted", False)

    cfg = raw.get("cfg", preset.get("cfg"))
    if cfg is not None:
        if not isinstance(cfg, (int, float)) or isinstance(cfg, bool) or not math.isfinite(cfg) or not 1.0 <= float(cfg) <= 20.0:
            raise ValueError("cfg must be in [1.0, 20.0]")
        cfg = float(cfg)
        if dwd_adapter and cfg > 1:
            raise ValueError("dwd_adapter requires cfg=1")

    shift = raw.get("shift", preset.get("shift"))
    if shift is not None:
        if not isinstance(shift, str) or not _SHIFT_RE.fullmatch(shift.strip()):
            raise ValueError("shift must be in '<video>/<audio>' format (e.g. '6/3' or '12/3')")
        shift = shift.strip()

    ref_cache = raw.get("ref_cache")
    if ref_cache is not None and (not isinstance(ref_cache, str) or not _REF_CACHE_RE.fullmatch(ref_cache)):
        raise ValueError("ref_cache must be 'off', 'auto', 'dna', or 'dna:<steps>'")

    step_cache = raw.get("step_cache")
    if step_cache is not None and step_cache not in STEP_CACHES:
        raise ValueError(f"step_cache must be one of: {', '.join(STEP_CACHES)}")
    step_cache_thresh = raw.get("step_cache_thresh")
    if step_cache_thresh is not None:
        if not isinstance(step_cache_thresh, (int, float)) or isinstance(step_cache_thresh, bool) or not math.isfinite(step_cache_thresh) or not 0.0 < float(step_cache_thresh) <= 2.0:
            raise ValueError("step_cache_thresh must be in (0.0, 2.0]")
        step_cache_thresh = float(step_cache_thresh)

    cuda_graph = raw.get("cuda_graph")
    if cuda_graph is not None and cuda_graph not in CUDA_GRAPHS:
        raise ValueError(f"cuda_graph must be one of: {', '.join(CUDA_GRAPHS)}")

    window_frames = raw.get("window_frames")
    window_overlap = raw.get("window_overlap")
    if window_frames is not None and (type(window_frames) is not int or not 22 <= window_frames <= 362):
        raise ValueError("window_frames must be an integer in 22..362")
    if window_frames is not None and video_ref_count > 1:
        raise ValueError("window_frames cannot be combined with multiple guide videos")
    if window_overlap is not None and (type(window_overlap) is not int or not 5 <= window_overlap <= 120):
        raise ValueError("window_overlap must be an integer in 5..120")
    window_blend = raw.get("window_blend")
    if window_blend is not None and (not isinstance(window_blend, str) or not _WINDOW_BLEND_RE.fullmatch(window_blend)):
        raise ValueError("window_blend must be auto, average, pin[:carry] or warmup[:steps[:carry]] (steps >= 1, carry >= 5)")
    gpu_limit = raw.get("gpu_limit")
    if gpu_limit is not None and (type(gpu_limit) is not int or not 10 <= gpu_limit <= 100):
        raise ValueError("gpu_limit must be an integer in 10..100")
    window_rope = raw.get("window_rope")
    if window_rope is not None and window_rope not in WINDOW_ROPES:
        raise ValueError(f"window_rope must be one of: {', '.join(WINDOW_ROPES)}")
    multi_window = mode != "image" and _is_multi_window(frames, window_frames)
    if "dub" in raw:
        if mode == "image" or "frames" not in raw or audio == "none" or (audio == "forced" and not audio_window):
            raise ValueError("dub requires explicit video frames and generated audio or an audio_window")
        if (is_remake or canvas or dwd_adapter or lift or manual or "controlnet" in advanced
                or "extend" in raw or crf is not None):
            raise ValueError("dub copies the source video and cannot use Remake, canvas, DWD, upscaling, ControlNet, extend or crf")
        advanced["dub"] = validate_relpath(raw["dub"], "dub", exts=CLIP_EXTS)
    locked = set()
    if "extend" in raw:
        clips = raw["extend"]
        if mode == "image" or is_remake or not isinstance(clips, list) or not 1 <= len(clips) <= 16:
            raise ValueError("extend requires 1..16 video clips outside Viggle Remake")
        advanced["extend"] = []
        for clip in clips:
            if not isinstance(clip, dict) or set(clip) - {"filename", "frames", "at", "audio", "soft"}:
                raise ValueError("extend needs filename, frames and optional at, audio, soft")
            name = validate_relpath(clip.get("filename"), "extend.filename", exts=CLIP_EXTS)
            length, at = clip.get("frames"), clip.get("at", 0)
            sound, soft = clip.get("audio", audio != "none"), clip.get("soft", False)
            if type(sound) is not bool or type(soft) is not bool or type(at) is not int or type(length) is not int:
                raise ValueError("extend needs integer frames and at, boolean audio and soft")
            start = at if at >= 0 else frames + at
            if not (soft and length == 1):
                _validate_video_frames(length)
            if start < 0 or start + length > frames:
                raise ValueError("extend clip falls outside the output frames")
            if sound and audio == "none":
                raise ValueError("extend audio requires audio output")
            if not soft:
                if canvas or lift or "resume_from" in advanced:
                    raise ValueError("Locked extend cannot use a canvas, latent upscaling or resume. Use soft instead")
                if start % 17 or (sound and (start % 51 or length % 51 != 39 or audio == "forced")):
                    raise ValueError("Locked extend needs at=17k. With audio use at=51k, frames=39+51k and generated audio")
                span = range(start, start + length)
                if not locked.isdisjoint(span):
                    raise ValueError("Locked extend clips cannot overlap")
                locked.update(span)
            elif multi_window and keyframe_until:
                raise ValueError("Soft extend across multiple windows requires keyframe_until=0")
            advanced["extend"].append({"filename": name, "frames": length, "at": at, "audio": sound, "soft": soft})
        if len(locked) == frames:
            raise ValueError("Locked extend clips must leave frames to generate")

    noise = raw.get("prefix_noise_aug", 0)
    if type(noise) not in (int, float) or not 0 <= noise <= 0.5:
        raise ValueError("prefix_noise_aug must be a number in [0, 0.5]")
    if noise:
        if TELA_VERSION < (0, 6, 0):
            raise ValueError("prefix_noise_aug requires Tela v0.6.0 or later")
        if canvas or "dub" in advanced or "resume_from" in advanced:
            raise ValueError("prefix_noise_aug cannot use dub, canvas, mask, facefix or resume")
        blend = (window_blend or "auto").split(":")[0]
        pinned = multi_window and (blend in ("pin", "warmup") or (blend == "auto" and not has_vae_guide))
        if not locked and not pinned:
            raise ValueError("prefix_noise_aug needs locked extend clips or pinned windows (pin or warmup)")
        advanced["prefix_noise_aug"] = noise

    if "guidance" in raw:
        g = raw["guidance"]
        if not isinstance(g, dict) or set(g) - {"mode", "zero_init", "eta", "norm_threshold", "momentum", "tcfg", "norm", "norm_pre"}:
            raise ValueError("Invalid guidance settings")
        method = g.get("mode", "linear")
        if method not in ("linear", "zero-star", "apg") or any(
                type(g[k]) is not bool for k in ("zero_init", "tcfg", "norm_pre") if k in g):
            raise ValueError("guidance requires linear, zero-star or apg and boolean switches")
        if ("zero_init" in g and method != "zero-star" or method != "apg" and {"eta", "norm_threshold", "momentum"}.intersection(g)
                or "norm_pre" in g and "norm" not in g):
            raise ValueError("guidance modifiers do not match the selected stages")
        if any(type(g[k]) not in (int, float) or not -3.4e38 <= g[k] <= 3.4e38
               for k in ("eta", "norm_threshold", "momentum", "norm") if k in g) or min(g.get("norm", 0), g.get("norm_threshold", 0)) < 0:
            raise ValueError("guidance requires finite values and nonnegative norm and norm_threshold")
        if not cfg or cfg <= 1 or (method == "linear" and not g.get("tcfg") and not g.get("norm")):
            raise ValueError("guidance needs cfg > 1 and at least one active stage")
        advanced["guidance"] = g
    if "slg" in raw:
        slg = raw["slg"]
        if not isinstance(slg, dict) or set(slg) - {"blocks", "scale", "start", "end", "rescale"}:
            raise ValueError("Invalid slg settings")
        blocks = slg.get("blocks")
        if (not isinstance(blocks, list) or not 1 <= len(blocks) <= 50
                or any(type(b) is not int or not 0 <= b <= 49 for b in blocks) or len(set(blocks)) != len(blocks)):
            raise ValueError("slg.blocks needs distinct block indices in 0..49")
        if (any(type(v) not in (int, float) or not 0 <= v <= 3.4e38 for k, v in slg.items() if k != "blocks")
                or not slg.get("scale", 3) or slg.get("rescale", 0) > 1
                or not slg.get("start", .01) <= slg.get("end", .15) <= 1):
            raise ValueError("slg needs positive scale, 0 <= start <= end <= 1 and rescale in [0,1]")
        if "controlnet" in advanced:
            raise ValueError("slg cannot be combined with ControlNet")
        advanced["slg"] = slg
    spectral = raw.get("spectral", "off")
    if spectral != "off":
        if TELA_VERSION < (0, 5, 23):
            raise ValueError("spectral requires Tela v0.5.23 or later")
        conflicts = {"extend", "dub", "guidance", "slg", "controlnet", "latent_upscaler"}.intersection(advanced)
        if conflicts or manual or canvas or window_frames or is_remake or keyframe_until or sampler == "res_2s":
            raise ValueError("spectral cannot use extend, dub, guidance, slg, ControlNet, latent upscaling, "
                             "SelfLift, canvas, window_frames, Viggle Remake, keyframe_until > 0 or res_2s")
        if knots and float(knots.split(",")[0]) < 0.999:
            raise ValueError("spectral requires a pure-noise start (first knot >= 0.999)")
        w, h = (map(int, size.split("x")) if size and "x" in size else (width, height))
        spectral_steps = knots.count(",") if knots else steps
        if spectral_steps is None and checkpoint == DEFAULT_CHECKPOINTS[mode]:
            # Mirror Tela's build_default_knots without overriding its schedule.
            spectral_steps = 4 if sampler == "piflow" else 6
        _validate_spectral(spectral, spectral_steps, w, h)
        advanced["spectral"] = spectral
    if multi_window:
        if "guidance" in advanced or "slg" in advanced:
            raise ValueError("guidance and slg cannot be combined with multiple windows")
        if sampler == "res_multistep":
            blend, *options = (window_blend or "auto").split(":")
            # Prompt-only videos supply no guide latents, so auto pins their windows.
            # Warmup that covers every sampling step also acts as a pin.
            step_count = len(knots.split(",")) - 1 if knots else steps
            warmup_steps = int(options[0]) if options and options[0].isdigit() else 1
            if (blend == "average" or (blend == "auto" and has_vae_guide)
                    or (blend == "warmup" and (step_count is None or warmup_steps < step_count))):
                raise ValueError("res_multistep cannot mix overlapping windows; use window_blend='pin'")
        if dwd_adapter:
            raise ValueError("window_frames splitting cannot be combined with dwd_adapter; disable dwd_adapter or increase window_frames")
        if cfg is not None and cfg > 1.0:
            raise ValueError("cfg > 1.0 is not supported with windowed MultiDiffusion; use cfg=1.0 or increase window_frames")
        if (pins or first_frame or last_frame) and keyframe_until:
            raise ValueError("windowed keyframes require keyframe_until=0 or a larger window_frames")

    spec = {
        **advanced,
        "mode": mode,
        "checkpoint": checkpoint,
        "loras": loras,
        "prompt": prompt,
        "prompt_neg": prompt_neg,
        "frames": frames,
        "seed": seed,
        "output_format": output_format,
        "quant": quant,
        "spark": spark,
    }
    for key, value in (
        ("preset", preset_name),
        ("first_frame", first_frame),
        ("last_frame", last_frame),
        ("canvas", canvas),
        ("mask", mask),
        ("denoise", denoise),
        ("diff_diffusion", diff_diffusion),
        ("facefix", facefix),
        ("keyframe_until", keyframe_until),
        ("size", size),
        ("width", width),
        ("height", height),
        ("audio", audio),
        ("audio_window", audio_window),
        ("crf", crf),
        ("sampler", sampler),
        ("steps", steps),
        ("knots", knots),
        ("cfg", cfg),
        ("shift", shift),
        ("ref_cache", ref_cache),
        ("step_cache", step_cache),
        ("step_cache_thresh", step_cache_thresh),
        ("dwd_adapter", dwd_adapter),
        ("cuda_graph", cuda_graph),
        ("gpu_limit", gpu_limit),
        ("window_frames", window_frames),
        ("window_overlap", window_overlap),
        ("window_blend", window_blend),
        ("window_rope", window_rope),
    ):
        if value is not None:
            spec[key] = value
    if refs:
        spec["refs"] = refs
    if pins:
        spec["pins"] = pins
    if refmods:
        spec["refmods"] = refmods

    candidates = allowed_gpus(spec)
    if not candidates:
        raise ValueError("Incompatible quantization combination: NVFP4 requires RTX-PRO-6000 while W4A4/INT4-VAE require L40S")

    requested_gpu = raw.get("gpu", "auto")
    if requested_gpu not in ("auto", *TELA_GPUS):
        raise ValueError("gpu must be auto, RTX-PRO-6000, or L40S")
    if requested_gpu == "auto":
        selected_gpu = candidates[0]
        if selected_gpu == "L40S":
            reason = "H3専用エンジン（tela）：指定された量子化（sm_89対応）のためL40Sを選択"
        else:
            reason = "H3専用エンジン（tela）：既定でRTX PRO 6000を選択"
    else:
        if requested_gpu not in candidates:
            required = ", ".join(candidates)
            raise ValueError(f"Selected quantization/checkpoint is incompatible with {requested_gpu}; requires {required}")
        selected_gpu = requested_gpu
        reason = f"H3専用エンジン（tela）：ジョブの機種指定（{selected_gpu}）"

    return spec, selected_gpu, reason


def verify_request_files(spec: dict, *, models_root: Path, input_root: Path) -> None:
    """Confirm all referenced model, required codec VAE, and input files exist under their Volume roots."""
    if model := CLI_MODELS.get(spec["mode"]):
        return model.verify_request_files(spec, models_root, input_root)
    require_existing_file(models_root / "diffusion_models", spec["checkpoint"], "checkpoint")
    precision = (spec.get("quant") or {}).get("text")
    encoders = (REQUIRED_TEXT_ENCODER,)
    if precision in BLACKWELL_ONLY_QUANTS:
        encoders = NVFP4_TEXT_ENCODERS
    elif precision == "w4a8" or (precision == "int4" and TELA_VERSION >= (0, 5, 22)):
        encoders = (W4A8_TEXT_ENCODER,)
    _require_any_existing_file(models_root / "text_encoders", encoders, "text_encoder")
    if control := spec.get("controlnet"):
        _require_any_existing_file(models_root, (f"model_patches/{control['name']}", f"controlnet/{control['name']}"), "controlnet")
        require_existing_file(input_root, control["control"], "controlnet.control")
    for dial in spec.get("dials", ()):
        _require_any_existing_file(models_root, (f"dials/{dial['name']}", f"loras/dials/{dial['name']}"), "dial")
    if lift := spec.get("latent_upscaler"):
        require_existing_file(models_root / "latent_upscale_models", lift["name"], "latent_upscaler")
    if "resume_from" in spec:
        from comfy_split.selflift import verify_resume
        verify_resume(spec)
    for idx, lora in enumerate(spec.get("loras") or ()):
        require_existing_file(models_root / "loras", lora["name"], f"loras[{idx}].name")
    refmods = [require_existing_file(models_root / "refmods", item["name"], f"refmods[{idx}].name")
               for idx, item in enumerate(spec.get("refmods", ()))]
    if spec.get("dwd_adapter"):
        require_existing_file(models_root / "loras", spec["dwd_adapter"], "dwd_adapter")
    vae_root = models_root / "vae"
    refs = spec.get("refs") or ()
    vae_refs = [PurePosixPath(ref["filename"]).suffix.lower() for ref in refs if not ref.get("prompt_only")]
    has_image_ref = any(ext in IMAGE_EXTS for ext in vae_refs)
    if PRESETS.get(spec.get("preset"), {}).get("tela_preset") == "viggle-remake" and not has_image_ref:
        if not any(_has_visual_refmod(path) for path in refmods):
            raise ValueError("Viggle Remake requires a reference image or a visual RefMod; audio alone cannot supply it")
    has_video_ref = any(ext in VIDEO_EXTS for ext in vae_refs)
    if (spec.get("dub") or spec.get("extend") or spec.get("controlnet") or spec.get("canvas")
            or spec.get("first_frame") or spec.get("last_frame") or has_image_ref or (has_video_ref and spec["mode"] != "image")):
        _require_any_existing_file(vae_root, (VIDEO_VAE_FP16, VIDEO_VAE_INT8), "video_vae")
    if spec["mode"] == "image":
        _require_any_existing_file(vae_root, (*IMAGE_VAES, VIDEO_VAE_INT8), "image_vae")
    else:
        if not spec.get("dwd_adapter"):
            decoder = VIDEO_VAE_FP16 if spec["quant"]["vae_video_dec"] == "fp16" else VIDEO_VAE_INT8
            require_existing_file(vae_root, decoder, "video_vae_decode")
        if spec.get("audio", "generate") in {"generate", "forced"}:
            require_existing_file(vae_root, AUDIO_VAE_FP32, "audio_vae")
    if spec.get("first_frame"):
        require_existing_file(input_root, spec["first_frame"], "first_frame")
    if spec.get("last_frame"):
        require_existing_file(input_root, spec["last_frame"], "last_frame")
    if spec.get("canvas"):
        require_existing_file(input_root, spec["canvas"], "canvas")
    if "dub" in spec:
        require_existing_file(input_root, spec["dub"], "dub")
    for clip in spec.get("extend", ()):
        require_existing_file(input_root, clip["filename"], "extend")
    if mask := spec.get("mask"):
        require_existing_file(input_root, mask["filename"], "mask.filename")
    for idx, ref in enumerate(refs):
        require_existing_file(input_root, ref["filename"], f"refs[{idx}].filename")


def soundtrack_path(spec: dict, input_root: Path) -> Path:
    # Forced audio has either one explicit soundtrack or a single guide video.
    names = [ref["filename"] for ref in spec["refs"]]
    name = next((n for n in names if PurePosixPath(n).suffix.lower() in AUDIO_EXTS), None)
    if not name:
        name = next(n for n in names if PurePosixPath(n).suffix.lower() in VIDEO_EXTS)
    return require_existing_file(input_root, name, "audio_window reference")


def verify_clip(path: Path, frames: int) -> None:
    from aiohttp import web
    from comfy_split.production import inspect

    try:
        with path.open("rb") as file:
            info = inspect(file, path.name)
    except web.HTTPBadRequest:
        raise ValueError("Cannot inspect the input video") from None
    if "video_frames_24" not in info:
        raise ValueError(f"Cannot determine video length for {path.name}")
    if info["video_frames_24"] < frames:
        raise ValueError(f"{path.name} needs at least {frames} frames at 24 fps")


def _media_checks(spec):
    if spec["mode"] == "ideogram":
        for name, label, check in ideogram.image_checks(spec):
            yield name, label, check, name
        return
    if spec["mode"] == "magi2":
        durations = {"video": [], "audio": []}
        visuals = []
        for name in spec.get("refs", ()):
            yield name, "ref", magi2.check_reference, (name, durations, visuals)
        return
    # Several anchors may use different lengths of the same source.
    clips = {spec["dub"]: spec["frames"]} if "dub" in spec else {}
    for clip in spec.get("extend", ()):
        name = clip["filename"]
        clips[name] = max(clip["frames"], clips.get(name, 0))
    for name, length in clips.items():
        yield name, "video", verify_clip, length
    if window := spec.get("audio_window"):
        yield None, "audio", verify_audio_window, window


async def check_uploaded_media(spec, volume):
    from comfy_split import input_media

    # Modal cannot reload a Volume with open files. Keep only the copy under
    # the input lock so that probing and decoding cannot block other requests.
    versions = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(MOUNTS["input"])
        for filename, label, check, value in _media_checks(spec):
            async with input_media._lock:
                await volume.reload.aio()
                source = require_existing_file(root, filename, label) if filename else soundtrack_path(spec, root)
                if spec["mode"] in CLI_MODELS:
                    # A repeated reference must still match the first copy we checked.
                    versions.setdefault(filename, file_version(source.stat()))
                local = Path(tmp) / source.name
                await asyncio.to_thread(shutil.copyfile, source, local)
            await asyncio.to_thread(check, local, value)
            local.unlink()
    return versions


def verify_media_versions(root, versions):
    for name, expected in versions.items():
        if file_version((root / name).stat()) != expected:
            raise ValueError(f"検査中に {name} が変更されました。もう一度送信してください。")


def verify_audio_window(path: Path, window: dict) -> None:
    if path.suffix.lower() not in AUDIO_EXTS | VIDEO_EXTS:
        raise ValueError("Unsupported audio_window reference format")
    ext = path.suffix[1:].lower()
    demux = {"mp4": "mov", "m4a": "mov", "webm": "matroska", "mkv": "matroska"}.get(ext, ext)
    source = ["-v", "error", "-protocol_whitelist", "file", "-f", demux, "-i", str(path)]
    end = window["end_ms"]
    try:
        probe = subprocess.run(["ffprobe", *source, "-select_streams", "a:0", "-show_entries",
                                "stream=codec_name,duration", "-of", "json"],
                               capture_output=True, timeout=15, check=True)
        streams = json.loads(probe.stdout)["streams"]
        if not streams or not streams[0].get("codec_name"):
            raise ValueError("audio_window requires a reference with an audio track")
        duration = streams[0].get("duration")
        if duration and duration != "N/A":
            too_short = float(duration) < end / 1000
        else:
            # Matroska often omits track duration. Count only the first audio track,
            # up to the requested end (at most 30 seconds of 16 kHz mono PCM).
            audio = subprocess.run([
                "ffmpeg", "-nostdin", *source, "-map", "0:a:0", "-af", "asetpts=N/SR/TB",
                "-ac", "1", "-ar", "16000", "-t", str(end / 1000), "-f", "s16le", "pipe:1",
            ], capture_output=True, timeout=15, check=True)
            too_short = len(audio.stdout) < end * 16 * 2
    except subprocess.SubprocessError:
        raise ValueError("Cannot inspect the audio_window reference") from None
    if too_short:
        raise ValueError("audio_window extends beyond the reference audio")


def _has_visual_refmod(path: Path) -> bool:
    # Visual latents are rank 5, audio rank 4. v5 bundles store each latent in ref_N.
    with path.open("rb") as stream:
        size = int.from_bytes(stream.read(8), "little")
        if not 0 < size <= min(path.stat().st_size - 8, 100_000_000):
            raise ValueError(f"Invalid RefMod header: {path.name}")
        header = json.loads(stream.read(size))
    if not isinstance(header, dict):
        raise ValueError(f"Invalid RefMod header: {path.name}")
    return any(
        (name == "latent" or re.fullmatch(r"ref_[0-9]+", name)) and isinstance(tensor, dict)
        and isinstance(tensor.get("shape"), list) and len(tensor["shape"]) == 5
        for name, tensor in header.items()
    )


def validate_request(raw, *, models_root: Path, input_root: Path) -> tuple[dict, str, str]:
    """Normalize a generate_h3 request and verify referenced files exist."""
    spec, selected_gpu, reason = normalize_request(raw)
    verify_request_files(spec, models_root=models_root, input_root=input_root)
    for filename, _, check, value in _media_checks(spec):
        check(input_root / filename if filename else soundtrack_path(spec, input_root), value)
    return spec, selected_gpu, reason


def _refmods_need_paths(spec):
    # Tela's HTTP API accepts bare RefMod IDs only. Preserve nested paths and list order at startup.
    return any("/" in item["name"] or ".." in item["name"] for item in spec.get("refmods", ()))


def build_serve_command(spec: dict, *, listen: str | None = "127.0.0.1:8765") -> list[str]:
    """The full startup command is the warm-server cache key. CLI exports use the same model flags."""
    models = Path(MOUNTS["models"])
    cmd = ["tela", "serve", "--listen", listen] if listen else ["tela", "render"]
    if listen and TELA_VERSION >= (0, 6, 2):
        # SIGTERM should cancel the active render before our 10-second kill deadline.
        cmd.extend(["--drain-timeout-s", "0"])
    cmd.extend(["--models", str(models), "--checkpoint", str(models / "diffusion_models" / spec["checkpoint"])])
    if native_preset := PRESETS.get(spec.get("preset"), {}).get("tela_preset"):
        cmd.extend(["--preset", native_preset])
    quant = spec.get("quant") or {}
    if quant.get("dit"):
        cmd.extend(["--quant", f"dit={quant['dit']}"])
    if quant.get("vae_video_dec"):
        cmd.extend(["--quant", f"vae-video-dec={quant['vae_video_dec']}"])
    # Retain the existing encoder for saved jobs when other weights share the Volume.
    cmd.extend(["--quant", f"text={quant.get('text', 'int8')}"])
    cmd.extend(["--lora", "none"])
    for lora in spec.get("loras") or ():
        lora_spec = f"{models / 'loras' / lora['name']}:{lora.get('strength', 1.0):g}"
        if lora.get("mode"):
            lora_spec += f":{lora['mode']}"
        cmd.extend(["--lora", lora_spec])
    if spec["mode"] == "image":
        cmd.extend(["--image-vae", "auto"])
    if spec.get("dwd_adapter"):
        cmd.extend(["--dwd-adapter", str(models / "loras" / spec["dwd_adapter"])])
    if spec.get("sampler"):
        cmd.extend(["--sampler", spec["sampler"]])
    if spec.get("steps") is not None:
        cmd.extend(["--steps", str(spec["steps"])])
    if spec.get("knots"):
        cmd.extend(["--knots", spec["knots"]])
    if spec.get("cfg") is not None:
        cmd.extend(["--cfg", f"{spec['cfg']:g}"])
    if spec.get("shift"):
        cmd.extend(["--shift", spec["shift"]])
    if spec["mode"] != "image":
        cmd.extend(["--spark", "on" if spec.get("spark", True) else "off"])
    if control := spec.get("controlnet"):
        path = models / "model_patches" / control["name"]
        if not path.is_file():
            path = models / "controlnet" / control["name"]
        cmd.extend(["--controlnet", f"{path}:{control['strength']}:{control['start']}:{control['end']}",
                    "--control", str(Path(MOUNTS["input"]) / control["control"]), "--ref-cache", "off"])
    for item in spec.get("dials", ()):
        path = models / "dials" / item["name"]
        if not path.is_file():
            path = models / "loras/dials" / item["name"]
        cmd.extend(["--dial", f"{path}:{item['strength']}" + (":hold" if item["hold"] else "")])
    if lift := spec.get("latent_upscaler"):
        target = f"size={lift['size']}" if "size" in lift else f"x{lift['scale']}"
        value = f"{models / 'latent_upscale_models' / lift['name']}:{target}"
        if "stage1_steps" in lift:
            value += f":{lift['stage1_steps']}+{lift['stage2_steps']}"
            if "split" in lift:
                value += f":split={lift['split']}"
        elif "denoise" in lift:
            value += f":denoise={lift['denoise']}"
        cmd.extend(["--latent-upscaler", value])
    if spec.get("step_cache"):
        cmd.extend(["--step-cache", spec["step_cache"]])
    if spec.get("step_cache_thresh") is not None:
        cmd.extend(["--step-cache-thresh", f"{spec['step_cache_thresh']:g}"])
    if spec.get("cuda_graph"):
        cmd.extend(["--cuda-graph", spec["cuda_graph"]])
    if RESTRICTED_HTTP:
        # Only this worker calls the loopback server, after validating its mounted inputs.
        if listen:
            cmd.append("--allow-local-paths")
        if spec.get("gpu_limit") is not None:
            cmd.extend(["--gpu-limit", str(spec["gpu_limit"])])
        if _refmods_need_paths(spec):
            for item in spec["refmods"]:
                path = models / "refmods" / item["name"]
                cmd.extend(["--refmod", f"{path}:{item['strength']}:{item['copies']}"])
    return cmd


def build_render_payload(
    spec: dict, out_path: Path, *, input_root: Path = Path(MOUNTS["input"]), models_root: Path = Path(MOUNTS["models"])
) -> dict:
    """Build the render arguments for the local tela server."""
    payload: dict = {
        "prompt": spec["prompt"],
        "frames": spec["frames"],
        "seed": spec["seed"],
    }
    if spec["mode"] == "image":
        if RESTRICTED_HTTP:
            payload["output_format"] = spec["output_format"]
        else:
            payload["out"] = str(out_path)
    if spec.get("prompt_neg"):
        payload["prompt_neg"] = spec["prompt_neg"]
    if spec.get("first_frame"):
        payload["first_frame"] = str(input_root / spec["first_frame"])
    if spec.get("last_frame"):
        payload["last_frame"] = str(input_root / spec["last_frame"])
    if spec.get("pins"):
        payload["pins"] = ",".join("none" if pin is None else str(pin) for pin in spec["pins"])
    if spec.get("keyframe_until") is not None:
        payload["keyframe_until"] = spec["keyframe_until"]
    # Both endpoints accept creator settings in the per-render options array.
    options = []
    if "spectral" in spec:
        # Keep stored jobs intact. Tela renamed fixed schedules in v0.5.24.
        spectral = spec["spectral"]
        if spectral.startswith(("fixed:", "on:")) and "@" in spectral:
            prefix = "on" if TELA_VERSION >= (0, 5, 24) else "fixed"
            spectral = prefix + ":" + spectral.split(":", 1)[1]
        options.append(f"spectral={spectral}")
    if "dub" in spec:
        options.append(f"dub={input_root / spec['dub']}")
    for clip in spec.get("extend", ()):
        value = f"extend={input_root / clip['filename']}:{clip['frames']}:at={clip['at']}"
        options.append(value + ("" if clip["audio"] else ":no-audio") + (":soft" if clip["soft"] else ""))
    if "prefix_noise_aug" in spec:
        options.append(f"prefix-noise-aug={spec['prefix_noise_aug']}")
    if g := spec.get("guidance"):
        method = g.get("mode", "linear")
        if method == "apg":
            method += f":{g.get('eta', 1)}:{g.get('norm_threshold', 5)}:{g.get('momentum', 0)}"
        if g.get("zero_init"):
            method += ":zero-init"
        if g.get("tcfg"):
            method += ",tcfg"
        if "norm" in g:
            method += f",norm={g['norm']}" + (":pre" if g.get("norm_pre") else ":post")
        options.append("guidance=" + method)
    if slg := spec.get("slg"):
        blocks = ",".join(map(str, slg["blocks"]))
        options.append(f"slg={blocks}:scale={slg.get('scale', 3)}:range={slg.get('start', .01)}..{slg.get('end', .15)}"
                       f":rescale={slg.get('rescale', 0)}")
    if "spark_reblock_reuse" in spec:
        options.append("spark-reblock-reuse=" + ("on" if spec["spark_reblock_reuse"] else "off"))
    if "resume_from" in spec:
        from comfy_split.selflift import latent_path
        options.extend([f"canvas={latent_path(spec['resume_from'], spec['resume_lifted'])}",
                        f"resume-step={spec['resume_step']}", "denoise=1"])
    if canvas := spec.get("canvas"):
        options.append(f"canvas={input_root / canvas}")
    if mask := spec.get("mask"):
        mask_spec = str(input_root / mask["filename"])
        if mask.get("invert"):
            mask_spec += ":invert"
        for key in ("grow", "feather"):
            if mask.get(key):
                mask_spec += f":{key}={mask[key]}"
        options.append(f"mask={mask_spec}")
    if spec.get("denoise") is not None:
        options.append(f"denoise={spec['denoise']}")
    if spec.get("diff_diffusion"):
        options.append(f"diff-diffusion={spec['diff_diffusion']}")
    if spec.get("facefix"):
        options.append("facefix=on")
    if not (RESTRICTED_HTTP and _refmods_need_paths(spec)):
        for item in spec.get("refmods", ()):
            name = item["name"] if RESTRICTED_HTTP else models_root / "refmods" / item["name"]
            options.append(f"refmod={name}:{item['strength']}:{item['copies']}")
    if options:
        payload["options"] = options
    if spec.get("refs"):
        refs = []
        for item in spec["refs"]:
            path = str(input_root / item["filename"])
            if item.get("size"):
                path += f":{item['size']}"
            if item.get("prompt_only"):
                path += ":prompt"
            refs.append(path)
        payload["refs"] = refs
    if spec.get("size"):
        payload["size"] = spec["size"]
    elif spec.get("width") and spec.get("height"):
        payload["width"] = spec["width"]
        payload["height"] = spec["height"]
    if spec.get("audio"):
        payload["audio"] = spec["audio"]
        if window := spec.get("audio_window"):
            payload["audio"] = f"forced:{window['start_ms']}ms-{window['end_ms']}ms"
    if spec.get("crf") is not None:
        payload["crf"] = spec["crf"]
    if spec.get("ref_cache"):
        payload["ref_cache"] = spec["ref_cache"]
    if spec.get("window_frames") is not None:
        payload["window_frames"] = spec["window_frames"]
    if spec.get("window_overlap") is not None:
        payload["window_overlap"] = spec["window_overlap"]
    if spec.get("window_blend"):
        payload["window_blend"] = spec["window_blend"]
    if spec.get("window_rope"):
        payload["window_rope"] = spec["window_rope"]
    if not RESTRICTED_HTTP and spec.get("gpu_limit") is not None:
        payload["gpu_limit"] = spec["gpu_limit"]
    return payload


def _http_json(url: str, payload: dict | None = None, timeout: float = 60.0) -> dict:
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="replace")
        try:
            detail = json.loads(body).get("error") or body
        except ValueError:
            detail = body
        raise RuntimeError(f"tela serve HTTP {exc.code}: {detail}") from exc


async def _render_video(url, payload, local_out, report_progress):
    import aiohttp

    async with aiohttp.ClientSession() as client:
        async with client.post(url + "/v1/videos", json=payload) as response:
            job = await response.json()
            if response.status != 202:
                raise RuntimeError(f"tela video submission failed (HTTP {response.status}): {job.get('error')}")
        video_url = url + "/v1/videos/" + job["id"]
        previous = None
        while True:
            status = job["status"]
            if status == "failed":
                raise RuntimeError((job.get("error") or {}).get("message") or "tela video generation failed")
            if status not in ("queued", "in_progress", "completed"):
                raise RuntimeError(f"unexpected tela video status: {status}")
            percent = job["progress"]
            if type(percent) is not int or not 0 <= percent <= 100:
                raise ValueError(f"invalid tela video progress: {percent}")
            if percent != previous:
                await report_progress(percent)
                previous = percent
            if status == "completed":
                break
            await asyncio.sleep(1)
            async with client.get(video_url) as response:
                response.raise_for_status()
                job = await response.json()

        async with client.get(video_url + "/content", timeout=aiohttp.ClientTimeout(total=None)) as response:
            response.raise_for_status()
            if response.content_type != "video/mp4":
                raise RuntimeError(f"unexpected tela video content type: {response.content_type}")
            with local_out.open("wb") as output:
                async for chunk in response.content.iter_chunked(1024 * 1024):
                    output.write(chunk)
                if not output.tell():
                    raise RuntimeError("tela returned an empty video")
        # Reclaim the server's copy after download. The server also prunes finished jobs.
        try:
            async with client.delete(video_url, timeout=aiohttp.ClientTimeout(total=5)) as response:
                response.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as error:
            print(f"tela video cleanup failed: {error}", flush=True)
        return {"ok": True, **job["tela"], "frames": job["frames"], "width": job["width"], "height": job["height"]}


class TelaServer:
    """Manage one resident `tela serve` subprocess inside a Modal GPU container."""

    def __init__(self, port: int = 8765):
        self.port = port
        self.process: subprocess.Popen | None = None
        self.command_key: tuple[str, ...] | None = None
        self.models_revision: str | None = None
        self.temp_dir: tempfile.TemporaryDirectory | None = None
        self.log_path = Path("/tmp/split-tela-serve.log")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def stop(self) -> None:
        proc = self.process
        self.process = None
        self.command_key = None
        self.models_revision = None
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                await asyncio.to_thread(proc.wait, 10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await asyncio.to_thread(proc.wait, 5)
            except ProcessLookupError:
                pass
        if self.temp_dir is not None:
            self.temp_dir.cleanup()
            self.temp_dir = None

    async def ensure_ready(
        self,
        spec: dict,
        models_revision: str | None,
        *,
        startup_timeout: float = 180.0,
        is_cancelled=None,
    ) -> bool:
        """Ensure `tela serve` is running for `spec`. Returns False if cancelled while starting."""
        if is_cancelled and await is_cancelled():
            return False
        cmd = build_serve_command(spec, listen=f"127.0.0.1:{self.port}")
        key = tuple(cmd)
        if (
            self.process is not None
            and self.process.poll() is None
            and self.command_key == key
            and (not models_revision or self.models_revision == models_revision)
        ):
            return True
        await self.stop()
        # Reclaim server-owned MP4s even when a running render needs SIGKILL.
        self.temp_dir = tempfile.TemporaryDirectory(prefix="split-tela-")
        log_fp = self.log_path.open("wb")
        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env={**os.environ, "TMPDIR": self.temp_dir.name, "TELA_PRELOAD_CODECS": "1"},
            )
        finally:
            log_fp.close()
        self.command_key = key
        self.models_revision = models_revision
        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if is_cancelled and await is_cancelled():
                await self.stop()
                return False
            if self.process.poll() is not None:
                tail = ""
                if self.log_path.exists():
                    with self.log_path.open("rb") as log:
                        tail = _log_tail(log, 1000)
                code = self.process.returncode
                await self.stop()
                raise RuntimeError(f"tela serve exited with code {code}: {tail}".strip())
            try:
                health = await asyncio.to_thread(_http_json, self.url + "/health", None, 2.0)
                if health.get("ready"):
                    return True
            except Exception:
                pass
            await asyncio.sleep(0.25)
        await self.stop()
        raise TimeoutError(f"tela serve did not become ready within {int(startup_timeout)}s")


server = TelaServer()


ERROR_LIMIT = 1200


def _truncate_error(message: str) -> str:
    from comfy_split.modal_diagnostics import _TELA_SENSITIVE_LOG

    # Filter whole lines before cutting the tail so no partial credential survives.
    lines = []
    for line in message.splitlines():
        if _TELA_SENSITIVE_LOG.search(line):
            line = "[REDACTED]"
        else:
            line = re.sub(r"(?i)(?:[a-z]:)?[/\\](?:home|users|root)[/\\].*", "[REDACTED]", line)
        lines.append(line)
    return ("\n".join(lines).rstrip() or "tela execution failed")[-ERROR_LIMIT:]


def _log_tail(log, limit):
    # A partial first line may have lost its credential label. Look one byte
    # behind the UTF-8 window so a line starting exactly at the boundary survives.
    start = max(0, log.seek(0, os.SEEK_END) - 4 * limit)
    log.seek(max(0, start - 1))
    tail = log.read()
    if start:
        tail = re.sub(rb"^[^\r\n]*", b"", tail).lstrip(b"\r\n")
    return _truncate_error(tail.decode(errors="replace"))[-limit:] if tail else ""


def _cancelled_result(session_id: str, exec_started_at: float | None = None) -> dict:
    finished_ms = int(time.time() * 1000)
    messages = []
    if exec_started_at is not None:
        messages.append(["execution_start", {"prompt_id": session_id, "timestamp": int(exec_started_at * 1000)}])
    messages.append(["execution_interrupted", {"prompt_id": session_id, "timestamp": finished_ms}])
    return {
        "status": "cancelled",
        "history": {
            "outputs": {},
            "status": {"status_str": "error", "completed": False, "messages": messages},
        },
    }


async def _render_cli(cmd, payload, output):
    cmd.extend(["--output", str(output)])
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
                raise RuntimeError(_log_tail(log, ERROR_LIMIT) or "Tela render failed")
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
    return {"ok": True}


async def run_tela_worker(spec, events, commands, volumes, *, device=None):
    """Execute one Tela job and publish ComfyUI-compatible outputs."""
    import modal

    session_id = spec["id"]
    result_path = JOBS / (session_id + ".json")
    started_path = JOBS / (session_id + ".started.json")
    started = time.monotonic()
    tela_spec = spec["tela"]

    if decision := await wait_for_allocation(spec, events, commands):
        return decision

    async def emit(value):
        try:
            await events.put.aio(value, block=False, partition=session_id)
        except queue.Full:
            pass

    async def report_phase(phase):
        try:
            await emit({"type": "worker_phase", "phase": phase})
        except (modal.exception.Error, OSError):
            pass

    async def control():
        return await commands.get_many.aio(20, block=False, partition=session_id)

    async def check_interrupt():
        return any(cmd.get("type") == "interrupt" for cmd in await control())

    job_tmp = Path("/tmp/tela-jobs") / session_id
    result = None
    try:
        models_revision = spec.get("models_revision")
        if server.process is not None and models_revision and server.models_revision and models_revision != server.models_revision:
            await server.stop()
        mounts = ["input", "models", "data", "output"]
        previous_models_revision = server.models_revision
        models_reloaded = True
        if server.process is not None and models_revision and models_revision == server.models_revision:
            mounts.remove("models")
            models_reloaded = False
        reloaded = await asyncio.gather(*(volumes[name].reload.aio() for name in mounts), return_exceptions=True)
        for name, error in zip(mounts, reloaded):
            if not isinstance(error, BaseException):
                continue
            if not isinstance(error, RuntimeError) or "open files" not in str(error):
                raise error
            print(json.dumps({"event": "tela_volume_busy", "volume": name, "id": session_id}), flush=True)
            await server.stop()
            await volumes[name].reload.aio()
            if name == "models":
                models_reloaded = True

        # Record the exact model catalog revision observed on this worker after reload.
        if models_reloaded:
            models_root = Path(MOUNTS["models"])
            actual_models_revision = (
                await asyncio.to_thread(catalog_revision, models_root) if models_root.is_dir() else models_revision
            )
        else:
            actual_models_revision = previous_models_revision

        journal_path = STATE / "controller.json"
        if journal_path.exists():
            retired = json.loads(journal_path.read_text()).get("retired_jobs", {})
            if session_id in retired:
                return {"status": retired[session_id]["status"], "history_expired": True}
        if result_path.exists():
            return json.loads(result_path.read_text())
        if started_path.exists():
            result = {"status": "unknown", "error": "実行開始記録がありますが結果がありません。自動再実行はしません。"}
            write_json(result_path, result)
            await volumes["data"].commit.aio()
            return result

        write_json(started_path, {
            "id": session_id,
            "at": time.time(),
            "worker_id": WORKER_ID,
            "operation": "generate",
            "backend": "tela",
            "device": device,
        })
        await volumes["data"].commit.aio()

        await report_phase("initializing")
        exporting = "stop_after_step" in tela_spec
        cli_model = CLI_MODELS.get(tela_spec["mode"])
        if exporting or cli_model:
            # CLI renders need the VRAM held by the resident H3 server.
            await server.stop()
            ready = True
        else:
            ready = await server.ensure_ready(tela_spec, actual_models_revision, is_cancelled=check_interrupt)
        if not ready or await check_interrupt():
            await server.stop()
            result = _cancelled_result(session_id)
        else:
            print(json.dumps({"event": "tela_ready", "id": session_id, "device": device, "seconds": round(time.monotonic() - started, 3)}), flush=True)

            job_tmp.mkdir(parents=True, exist_ok=True)
            if cli_model:
                ext = cli_model.OUTPUT_FORMAT
                output_name = f"{tela_spec['mode']}.{ext}"
            else:
                ext = "safetensors" if exporting else tela_spec["output_format"]
                output_name = f"h3_{tela_spec['mode']}.{ext}"
            local_out = job_tmp / output_name
            payload = cli_model.render_payload(tela_spec) if cli_model else build_render_payload(tela_spec, local_out)
            gen_timeout = int(os.environ.get("SPLIT_GENERATION_TIMEOUT", "1800"))

            exec_started_at = time.time()
            await emit({"type": "event", "event": {"type": "execution_start", "data": {"prompt_id": session_id, "timestamp": int(exec_started_at * 1000)}}})
            await emit({"type": "event", "event": {"type": "executing", "data": {"prompt_id": session_id, "node": "1"}}})

            if cli_model:
                render = _render_cli(["tela", "render"], payload, local_out)
            elif exporting:
                cmd = build_serve_command(tela_spec, listen=None)
                cmd.extend(["--stop-after-step", str(tela_spec["stop_after_step"])])
                render = _render_cli(cmd, payload, local_out)
            elif ext == "mp4":
                async def report_progress(percent):
                    await emit({"type": "event", "event": {"type": "progress", "data": {
                        "prompt_id": session_id, "node": "1", "value": percent, "max": 100, "unit": "percent",
                    }}})

                render = _render_video(server.url, payload, local_out, report_progress)
            else:
                endpoint = "/v1/images/generations" if RESTRICTED_HTTP else "/render"
                render = asyncio.to_thread(_http_json, server.url + endpoint, payload, float(gen_timeout))
            render_task = asyncio.create_task(render)
            cancelled = False
            deadline = time.monotonic() + gen_timeout
            try:
                while True:
                    if await check_interrupt():
                        cancelled = True
                        await server.stop()
                        break
                    if render_task.done():
                        break
                    if time.monotonic() >= deadline:
                        await server.stop()
                        raise TimeoutError(f"tela render timed out after {gen_timeout}s")
                    await asyncio.sleep(0.3)
                if cancelled:
                    render_task.cancel()
                    await asyncio.gather(render_task, return_exceptions=True)
                    result = _cancelled_result(session_id, exec_started_at)
                else:
                    response = await render_task
                    if not cli_model and not exporting and ext != "mp4" and RESTRICTED_HTTP:
                        content = base64.b64decode(response["data"][0]["b64_json"], validate=True)
                        if not content:
                            raise RuntimeError("tela returned an empty image")
                        local_out.write_bytes(content)
                        width, height = map(int, response["size"].split("x"))
                        response = {"ok": True, "width": width, "height": height, "frames": 1}
                    if not response.get("ok") or not local_out.is_file() or not local_out.stat().st_size:
                        raise RuntimeError(response.get("error") or "tela did not produce an output file")
                    exec_finished_at = time.time()
                    await report_phase("saving")
                    if exporting:
                        from comfy_split.selflift import save_latent
                        await asyncio.to_thread(save_latent, session_id, local_out, tela_spec)
                        outputs = {}
                    else:
                        target = published_path(output_tag(session_id), Path(output_name))
                        destination = OUTPUT / target
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        await asyncio.to_thread(shutil.copy2, local_out, destination)
                        await volumes["output"].commit.aio()
                        entry = {"filename": target.name, "subfolder": target.parent.as_posix(), "type": "output"}
                        if ext == "mp4":
                            entry["format"] = "video/mp4"
                        outputs = {"1": {"images": [entry]}}
                    metrics = {
                        k: response[k]
                        for k in ("wall_ms", "encode_ms", "dit_ms", "decode_ms", "io_ms", "frames", "width", "height", "cache_hit")
                        if k in response
                    }
                    result = {
                        "status": "completed",
                        "history": {
                            "outputs": outputs,
                            "status": {
                                "status_str": "success",
                                "completed": True,
                                "messages": [
                                    ["execution_start", {"prompt_id": session_id, "timestamp": int(exec_started_at * 1000)}],
                                    ["execution_success", {"prompt_id": session_id, "timestamp": int(exec_finished_at * 1000)}],
                                ],
                            },
                            "meta": {"1": {"display_node": "1", "tela": metrics}},
                        },
                    }
            finally:
                if not render_task.done():
                    render_task.cancel()
                    await asyncio.gather(render_task, return_exceptions=True)
    except Exception as error:
        await server.stop()
        result = {"status": "failed", "error": _truncate_error(str(error) or type(error).__name__)}
    finally:
        shutil.rmtree(job_tmp, ignore_errors=True)

    result["seconds"] = round(time.monotonic() - started, 3)
    result["finished_at"] = time.time()
    write_json(result_path, result)
    await volumes["data"].commit.aio()
    await emit({"type": "result_ready"})
    print(json.dumps({"event": "tela_finished", "id": session_id, "device": device, "seconds": result["seconds"], "status": result["status"]}), flush=True)
    return result


async def tela_worker_rtx(spec):
    """Modal entrypoint registered from splitapp.py without importing splitapp in the container."""
    events, commands, vols = modal_resources()
    return await run_tela_worker(spec, events, commands, vols, device="RTX-PRO-6000")


async def tela_worker_l40s(spec):
    """Modal entrypoint registered from splitapp.py without importing splitapp in the container."""
    events, commands, vols = modal_resources()
    return await run_tela_worker(spec, events, commands, vols, device="L40S")
