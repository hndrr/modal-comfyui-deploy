"""Ideogram 4.6 dev image generation and editing with the dedicated Tela worker."""
from math import sqrt
from pathlib import Path

from comfy_split.dedicated import require_existing_file, validate_relpath
from comfy_split.storage import MOUNTS

NODE = "TelaIdeogram46"
OUTPUT_FORMAT = "png"
MAX_PIXELS = 4096 * 4096
MAX_REF_TOKENS = 20480
MODELS = {
    "checkpoint": "diffusion_models/ideogram_4.6_int8_convrot.safetensors",
    "text_encoder": "text_encoders/qwen3vl_8b_int8_convrot.safetensors",
    "vae": "vae/flux2-vae.safetensors",
}


def normalize_request(raw):
    from comfy_split import tela

    if tela.TELA_VERSION < (0, 6, 2):
        raise ValueError("Ideogram 4.6 requires Tela v0.6.2 or newer in Split")
    fields = {"prompt", "width", "height", "refs", "snapback", "canvas", "mask", "denoise", "gpu", "seed", "steps"}
    if not isinstance(raw, dict) or set(raw) - fields:
        raise ValueError("Invalid Ideogram request fields")
    spec = {"mode": "ideogram", "steps": 12, "seed": -1, **raw}
    prompt = spec.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4096:
        raise ValueError("prompt must contain 1..4096 characters")
    for key, low, high in (("steps", 1, 100), ("seed", -1, 0xFFFFFFFF)):
        if type(spec[key]) is not int or not low <= spec[key] <= high:
            raise ValueError(f"{key} must be an integer in [{low}, {high}]")
    if spec["seed"] == 0:
        spec["seed"] = -1  # Tela treats zero as random. Let the gateway record a concrete seed.
    if "width" in spec or "height" in spec:
        w, h = spec.get("width"), spec.get("height")
        if any(type(d) is not int or d % 16 or not 256 <= d <= 4096 for d in (w, h)):
            raise ValueError("Set both width and height to multiples of 16 in 256..4096")
        if max(w, h) > 6 * min(w, h):
            raise ValueError("Ideogram aspect ratio cannot exceed 6:1")

    refs = spec.get("refs", [])
    if not isinstance(refs, list) or len(refs) > 10:
        raise ValueError("refs must be an array of at most 10 images")
    spec["refs"] = [validate_relpath(ref, "refs", exts=tela.IMAGE_EXTS) for ref in refs]
    for key in ("canvas", "mask"):
        if key in spec:
            spec[key] = validate_relpath(spec[key], key, exts=tela.IMAGE_EXTS)
    if "canvas" in spec:
        strength = spec.setdefault("denoise", 0.8)
        if type(strength) not in (int, float) or not 0 < strength <= 1:
            raise ValueError("denoise must be in (0, 1]")
    elif "mask" in spec or "denoise" in spec:
        raise ValueError("mask and denoise require a canvas image")
    if refs and "canvas" not in spec:
        if not isinstance(spec.setdefault("snapback", "width" not in spec), bool):
            raise ValueError("snapback must be boolean")
    elif "snapback" in spec:
        raise ValueError("snapback requires refs without canvas")
    gpu = spec.pop("gpu", "auto")
    if gpu == "auto":
        gpu = "L40S"
    if gpu not in tela.TELA_GPUS:
        raise ValueError("gpu must be auto, L40S or RTX-PRO-6000")
    return spec, gpu, f"Ideogram 4.6 dev（INT8、{gpu}）"


def _image_size(root, name, label):
    from PIL import Image

    path = require_existing_file(root, name, label)
    try:
        with Image.open(path, formats=["JPEG", "PNG", "WEBP", "BMP"]) as image:
            if getattr(image, "is_animated", False):
                raise ValueError(f"{label} {name} には静止画を指定してください。")
            image.load()
            return image.size
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError(f"{label} {name} を画像として読み込めません。") from exc


def _check_size(name, w, h):
    if min(w, h) < 256 or max(w, h) > 8192 or w * h > MAX_PIXELS or max(w, h) > 6 * min(w, h):
        raise ValueError(f"{name} の処理サイズは {w}×{h} です。各辺256〜8192 px、"
                         f"{MAX_PIXELS}画素以下、縦横比6:1以内にしてください。")


def verify_request_files(spec, models_root, input_root):
    for label, path in MODELS.items():
        require_existing_file(models_root, path, label)
    tokens = 0
    for i, ref in enumerate(spec["refs"]):
        w, h = _image_size(input_root, ref, "参照画像")
        if i == 0 and spec.get("snapback") and "width" in spec and (w, h) != (spec["width"], spec["height"]):
            raise ValueError(f"snapback で背景を保つには {ref} と同じ {w}×{h} にするか、寸法を省略してください。")
        # Tela v0.6.4 snap_reference_size: scale to the pixel budget, then floor to 32 px.
        scale = min(1, sqrt(MAX_PIXELS / (w * h)))
        cols, rows = (max(1, int(side * scale) // 32) for side in (w, h))
        _check_size(ref, cols * 32, rows * 32)
        tokens += cols * rows
        if tokens > MAX_REF_TOKENS:
            raise ValueError(f"{ref} までの参照画像は合計 {tokens} トークンです。"
                             f"上限は {MAX_REF_TOKENS} です。画像を縮小するか枚数を減らしてください。")
    if "canvas" in spec:
        size = _image_size(input_root, spec["canvas"], "元画像")
        if "width" not in spec:
            _check_size(spec["canvas"], *(max(1, round(side / 16)) * 16 for side in size))
    if "mask" in spec:
        _image_size(input_root, spec["mask"], "マスク")


def render_payload(spec):
    inputs = Path(MOUNTS["input"])
    payload = {key: Path(MOUNTS["models"]) / name for key, name in MODELS.items()}
    payload.update({key: spec[key] for key in ("prompt", "steps", "seed", "denoise") if key in spec})
    payload["refs"] = [str(inputs / name) for name in spec["refs"]]
    if "width" in spec:
        payload["size"] = f"{spec['width']}x{spec['height']}"
    if "snapback" in spec:
        payload["snapback"] = "on" if spec["snapback"] else "off"
    for key in ("canvas", "mask"):
        if key in spec:
            payload[key] = inputs / spec[key]
    return payload
