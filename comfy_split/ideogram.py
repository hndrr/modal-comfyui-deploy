"""Ideogram 4.6 dev image generation and editing with the dedicated Tela worker."""
from pathlib import Path

from comfy_split.dedicated import require_existing_file, validate_relpath
from comfy_split.storage import MOUNTS

NODE = "TelaIdeogram46"
OUTPUT_FORMAT = "png"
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
        if not isinstance(spec.setdefault("snapback", True), bool):
            raise ValueError("snapback must be boolean")
    elif "snapback" in spec:
        raise ValueError("snapback requires refs without canvas")
    gpu = spec.pop("gpu", "auto")
    if gpu == "auto":
        gpu = "L40S"
    if gpu not in tela.TELA_GPUS:
        raise ValueError("gpu must be auto, L40S or RTX-PRO-6000")
    return spec, gpu, f"Ideogram 4.6 dev（INT8、{gpu}）"


def verify_request_files(spec, models_root, input_root):
    for label, path in MODELS.items():
        require_existing_file(models_root, path, label)
    for ref in spec["refs"]:
        require_existing_file(input_root, ref, "ref")
    for key in ("canvas", "mask"):
        if key in spec:
            require_existing_file(input_root, spec[key], key)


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
