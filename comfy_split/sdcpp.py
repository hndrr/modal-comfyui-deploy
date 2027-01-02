"""Image generation using five pinned stable-diffusion.cpp DGL recipes."""
import json
from pathlib import Path

from comfy_split import storage
from comfy_split.dedicated import is_animated_image, require_existing_file, run_cli_worker, validate_relpath

REVISION = "c48ce0100162b7ee95638844b5d21602b5f7f4fc"
ROOT = Path("/opt/sd.cpp")
NODE = "SplitStableDiffusionCpp"
WORKERS = {"L40S": "sdcpp_worker_l40s", "RTX-PRO-6000": "sdcpp_worker_rtx"}
MODELS = {
    "krea2_turbo": ("krea2/krea2-turbo", "krea2_turbo_int8_convrot.safetensors", "wan_2.1_vae.safetensors", 8),
    "flux3_klein": ("flux3/flux3-image-klein", "flux3-image-klein-int8-convrot.safetensors", "flux2-vae.safetensors", 16),
}
ENCODER = "qwen3vl_4b_int8_convrot.safetensors"
ADAPTERS = {"style_reference": "krea2_style_reference.safetensors",
            "identity_edit": "krea2_identity_edit_v1_1.safetensors"}

# The upstream edit script uses the first input dimensions verbatim. Expose the
# two variables just like the other scripts so we can bound the canvas separately.
FLUX_SIZE = (
    "python -c 'from pathlib import Path; "
    'p = Path("dgl-templates/flux3/flux3-image-klein-edit.dgl"); '
    r'text = p.read_text().replace("var {", "var {\n    width = 1024\n    height = 1024"); '
    r'p.write_text(text.replace("    width = tensor::shape(references[0])[0]\n", "")'
    r'.replace("    height = tensor::shape(references[0])[1]\n", ""))' "'"
)


def image():
    import modal

    return (modal.Image.from_registry("nvidia/cuda:12.8.1-devel-ubuntu24.04", add_python="3.12")
            .apt_install("git", "build-essential", "ca-certificates")
            .pip_install("modal==1.7.1", "cmake==3.31.6", "ninja", "pillow==13.0.0")
            .run_commands(
                f"git init {ROOT} && cd {ROOT} && "
                f"git fetch --depth 1 https://github.com/leejet/stable-diffusion.cpp.git {REVISION} && "
                "git checkout --detach FETCH_HEAD && git submodule update --init --recursive --depth 1",
                f"cd {ROOT} && {FLUX_SIZE} && cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release "
                "-DSD_CUDA=ON -DSD_USE_UPSTREAM_GGML=OFF -DGGML_NATIVE=OFF -DCMAKE_CUDA_ARCHITECTURES='89;120' "
                "-DSD_WEBP=ON -DSD_WEBM=OFF -DSD_OPENSSL=OFF && cmake --build build --target sd-cli -j4")
            .add_local_python_source("comfy_split", copy=True))


def normalize_request(raw):
    if not isinstance(raw, dict) or raw.keys() - {
        "model", "mode", "prompt", "refs", "loras", "width", "height", "seed", "steps", "gpu"
    }:
        raise ValueError("Expected a stable-diffusion.cpp image request with supported options")
    model, mode, gpu = raw.get("model"), raw.get("mode", "txt2img"), raw.get("gpu", "L40S")
    if not isinstance(model, str) or model not in MODELS or not isinstance(gpu, str) or gpu not in WORKERS:
        raise ValueError("Choose krea2_turbo or flux3_klein and L40S or RTX-PRO-6000")
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4096 or "\0" in prompt:
        raise ValueError("Enter a prompt of 1 to 4096 characters")
    refs = raw.get("refs", [])
    if not isinstance(refs, list):
        raise ValueError("refs must be an array of image filenames")
    if mode == "txt2img":
        if refs:
            raise ValueError("Text-to-image does not use references")
    elif model == "flux3_klein" and mode == "edit":
        if not 1 <= len(refs) <= 10:
            raise ValueError("FLUX.3 edit needs 1 to 10 images")
    elif model == "krea2_turbo" and isinstance(mode, str) and mode in ADAPTERS:
        if not 1 <= len(refs) <= 2:
            raise ValueError("Krea reference modes need 1 or 2 images")
        if mode == "identity_edit" and "<image:" in prompt:
            raise ValueError("Image markers are added automatically for Identity Edit")
    else:
        raise ValueError("Unsupported mode for this image model")
    args = dict(model=model, mode=mode, prompt=prompt.strip(), seed=raw.get("seed", -1),
                steps=raw.get("steps", MODELS[model][3]),
                refs=[validate_relpath(r, "image", exts={".png", ".jpg", ".jpeg", ".webp"}) for r in refs])
    for name, low, high in (("seed", -1, 4294967295), ("steps", 1, 100)):
        if type(args[name]) is not int or not low <= args[name] <= high:
            raise ValueError(f"{name} must be an integer in {low}..{high}")
    if ("width" in raw) != ("height" in raw):
        raise ValueError("Specify width and height together")
    if mode != "edit" or "width" in raw:
        for name in ("width", "height"):
            n = raw.get(name, 1024)
            if type(n) is not int or not 256 <= n <= 2048 or n % 16:
                raise ValueError("Dimensions must be multiples of 16 in 256..2048")
            args[name] = n
    loras = raw.get("loras", [])
    if not isinstance(loras, list) or len(loras) > 4:
        raise ValueError("Choose up to four additional LoRAs")
    args["loras"] = []
    for item in loras:
        if not isinstance(item, dict) or item.keys() - {"name", "strength"}:
            raise ValueError("Each LoRA needs a name and optional strength")
        name = validate_relpath(item.get("name"), "LoRA", exts={".safetensors"})
        if name in ADAPTERS.values() or any(other["name"] == name for other in args["loras"]):
            raise ValueError("Do not repeat LoRAs or add automatic Krea adapters")
        strength = item.get("strength", 1.0)
        if type(strength) not in (int, float) or not -4 <= strength <= 4:
            raise ValueError("LoRA strength must be between -4 and 4")
        args["loras"].append(dict(name=name, strength=float(strength)))
    return args, gpu, f"stable-diffusion.cpp · {model} · {gpu}"


def components(args):
    _, checkpoint, vae, _ = MODELS[args["model"]]
    loras = [entry["name"] for entry in args["loras"]]
    if args["mode"] in ADAPTERS:
        loras.insert(0, ADAPTERS[args["mode"]])
    return {"model_path": "diffusion_models/" + checkpoint, "text_path": "text_encoders/" + ENCODER,
            "vae_path": "vae/" + vae}, loras


def verify_request_files(args, *, models_root, input_root):
    from PIL import Image

    weights, loras = components(args)
    for path in [*weights.values(), *("loras/" + name for name in loras)]:
        category, name = path.split("/", 1)
        if not require_existing_file(models_root / category, name, category).stat().st_size:
            raise ValueError(f"Empty model file: {path}")
    for name in args["refs"]:
        path = require_existing_file(input_root, name, "image")
        try:
            with Image.open(path, formats=["JPEG", "PNG", "WEBP"]) as im:
                if is_animated_image(im):
                    raise ValueError("Use a still image")
                if "width" not in args:
                    scale = min(1, 2048 / max(im.size))
                    args["width"], args["height"] = (max(256, round(v * scale / 16) * 16) for v in im.size)
                im.verify()
        except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
            raise ValueError(f"Invalid reference image: {name}") from exc


def command(args, root, output):
    mode = args["mode"]
    recipe = MODELS[args["model"]][0] + "-" + mode.replace("_", "-") + ".dgl"
    cmd = [str(ROOT / "build/bin/sd-cli"), "-M", "dgl", "--script", str(ROOT / "dgl-templates" / recipe),
           "--disable-image-metadata"]
    weights, loras = components(args)
    values = {key: str(root / name) for key, name in weights.items()}
    values.update(output_path=str(output), **{k: args[k] for k in ("width", "height", "seed", "steps", "prompt")})
    strengths = [entry["strength"] for entry in args["loras"]]
    if mode in ADAPTERS:
        values["vision_path"] = ""  # The pinned Qwen3-VL encoder includes vision weights.
        strengths.insert(0, 1.0)
    if mode == "identity_edit":
        scene = "<image:scene>" if len(args["refs"]) == 2 else ""
        values["prompt"] = scene + "<image:subject>" + args["prompt"]
    if args["refs"]:
        values["reference_paths"] = [str(Path(storage.MOUNTS["input"]) / name) for name in args["refs"]]
    if loras:
        values["lora_paths"] = [str(root / "loras" / name) for name in loras]
        values["lora_strengths"] = strengths
    for key, value in values.items():
        # DGL takes raw strings and typed literals for all other values.
        literal = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        cmd.extend(["--dgl-arg", f"{key}={literal}"])
    return cmd


def inspect_output(path, args):
    from PIL import Image

    with Image.open(path, formats=["PNG"]) as im:
        if im.size != (args["width"], args["height"]):
            raise ValueError("Unexpected output dimensions from sd-cli")
        im.verify()
    return "images", "image/png", {}


async def run_worker(spec, gpu):
    return await run_cli_worker(spec, gpu, backend="sdcpp", filename="sdcpp_" + spec["sdcpp"]["model"] + ".png",
                                command=command, inspect_output=inspect_output)


async def sdcpp_worker_l40s(spec):
    return await run_worker(spec, "L40S")


async def sdcpp_worker_rtx(spec):
    return await run_worker(spec, "RTX-PRO-6000")
