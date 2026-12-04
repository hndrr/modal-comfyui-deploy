"""Merge a LoRA into a BF16 MiniMax H3 DiT checkpoint and quantize once on Modal GPU.

Usage:
  ./scripts/modal.sh run scripts/merge_h3_lora.py \\
    --base base_bf16.safetensors \\
    --lora turbo_lora.safetensors \\
    --output merged_int8_convrot.safetensors

Optional:
  --mode int8_convrot|hybrid_nvfp4_no_fc2   (default: int8_convrot)
  --strength 1.0                            (default: 1.0; ignored if --lora is omitted)
  --overwrite                               (allow replacing an existing output file)

Paths are relative to /models/diffusion_models (--base, --output) and /models/loras (--lora).
"""

import json
import math
import os
import re
import sys
import time
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import modal

from comfy_split.storage import VOLUME_NAMES

APP_NAME = "comfyui-h3-lora-merge"
COMFY_KITCHEN_VERSION = "0.2.42"
CONVROT_GROUPSIZE = 256
MODES = ("int8_convrot", "hybrid_nvfp4_no_fc2")

_PREFIX_RE = re.compile(r"^(?:(?:model\.)?diffusion_model\.)?")
_BLOCK_LINEAR_RE = re.compile(
    r"^blocks\.(\d+)\.(attn\.(?:qkv_proj|out_proj)|mlp\.(?:fc1|fc2))\.weight$"
)
_LORA_KEY_RE = re.compile(
    r"^(?:(?:model\.)?diffusion_model\.)?(.+)\.(lora_A\.weight|lora_B\.weight|lora_down\.weight|lora_up\.weight|alpha)$"
)

if modal.is_local():
    from comfyapp import torch_image

    image = torch_image.run_commands(
        f"python3 -m pip install --no-cache-dir --no-deps safetensors comfy-kitchen=={COMFY_KITCHEN_VERSION}"
    )
else:
    image = None

app = modal.App(APP_NAME)
model_volume = modal.Volume.from_name(VOLUME_NAMES["models"])


def validate_relative_safetensors(raw: str, label: str) -> str:
    """Accept only clean relative .safetensors paths without traversal."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{label} must not be empty")
    if "\\" in cleaned:
        raise ValueError(f"{label} must use POSIX forward slashes")
    path = PurePosixPath(cleaned)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise ValueError(f"{label} must be a relative path without parent traversal")
    if path.suffix != ".safetensors":
        raise ValueError(f"{label} must end with .safetensors")
    return path.as_posix()


def validate_args(base: str, output: str, lora: str = "", mode: str = "int8_convrot", strength: float = 1.0):
    """Validate CLI inputs before allocating a Modal GPU container."""
    base_rel = validate_relative_safetensors(base, "--base")
    output_rel = validate_relative_safetensors(output, "--output")
    if output_rel == base_rel:
        raise ValueError("--output must differ from --base")
    lora_rel = validate_relative_safetensors(lora, "--lora") if lora.strip() else ""
    if mode not in MODES:
        raise ValueError(f"--mode must be one of: {', '.join(MODES)}")
    if not math.isfinite(strength) or (lora_rel and strength == 0.0):
        raise ValueError("--strength must be a finite non-zero number when --lora is provided")
    return base_rel, output_rel, lora_rel


def strip_model_prefix(key: str) -> str:
    return _PREFIX_RE.sub("", key, count=1)


def parse_lora_layers(keys) -> dict[str, tuple[str, str, str | None]]:
    """Group LoRA keys by bare layer prefix and reject unsupported LoRA formats."""
    grouped: dict[str, dict[str, str]] = {}
    for key in keys:
        match = _LORA_KEY_RE.match(key)
        if not match:
            raise ValueError(f"Unsupported LoRA tensor key: {key}")
        layer_prefix, suffix = match.group(1), match.group(2)
        slot = {
            "lora_A.weight": "down",
            "lora_down.weight": "down",
            "lora_B.weight": "up",
            "lora_up.weight": "up",
            "alpha": "alpha",
        }[suffix]
        entry = grouped.setdefault(layer_prefix, {})
        if slot in entry:
            raise ValueError(f"Duplicate LoRA '{slot}' tensor for layer {layer_prefix}")
        entry[slot] = key

    if not grouped:
        raise ValueError("LoRA checkpoint contains no tensors")

    parsed: dict[str, tuple[str, str, str | None]] = {}
    for layer_prefix, entry in grouped.items():
        if "down" not in entry or "up" not in entry:
            raise ValueError(f"Incomplete LoRA pair for layer {layer_prefix}")
        parsed[layer_prefix] = (entry["down"], entry["up"], entry.get("alpha"))
    return parsed


def plan_layer_quantization(
    base_keys,
    mode: str,
    lora_layers: dict[str, tuple[str, str, str | None]] | None = None,
) -> dict[str, str]:
    """Validate base/LoRA key compatibility and assign per-layer quantization format."""
    if mode not in MODES:
        raise ValueError(f"Unsupported quantization mode: {mode}")

    if any(k.endswith(".comfy_quant") for k in base_keys):
        raise ValueError("Base checkpoint is already quantized; provide a floating-point (e.g. BF16) checkpoint")

    bare_weight_prefixes = set()
    block_linears: list[tuple[str, int, str]] = []
    for key in base_keys:
        bare = strip_model_prefix(key)
        if bare.endswith(".weight"):
            bare_weight_prefixes.add(bare[:-len(".weight")])
        match = _BLOCK_LINEAR_RE.match(bare)
        if match:
            block_linears.append((key, int(match.group(1)), match.group(2)))

    if not block_linears:
        raise ValueError("Base checkpoint does not look like a MiniMax H3 DiT (no blocks.<N> linears found)")

    if lora_layers:
        unmatched = sorted(set(lora_layers) - bare_weight_prefixes)
        if unmatched:
            sample = ", ".join(unmatched[:5])
            raise ValueError(f"{len(unmatched)} LoRA layer(s) do not match base checkpoint (e.g. {sample})")

    num_blocks = max(blk_idx for _, blk_idx, _ in block_linears) + 1
    plan: dict[str, str] = {}
    for key, blk_idx, proj in block_linears:
        if mode == "hybrid_nvfp4_no_fc2" and (2 <= blk_idx < num_blocks - 2) and proj != "mlp.fc2":
            plan[key] = "nvfp4"
        else:
            plan[key] = "int8_convrot"
    return plan


def _resolve_under(root: Path, rel: str, label: str) -> Path:
    root_resolved = root.resolve()
    target = (root_resolved / rel).resolve()
    if not target.is_relative_to(root_resolved):
        raise ValueError(f"{label} escapes {root_resolved}")
    return target


@app.function(
    image=image,
    gpu="RTX-PRO-6000",
    cpu=8,
    memory=65536,
    timeout=600,
    max_containers=1,
    retries=0,
    volumes={"/models": model_volume},
    block_network=True,
)
def merge_and_quantize_remote(
    base: str,
    output: str,
    lora: str = "",
    mode: str = "int8_convrot",
    strength: float = 1.0,
    overwrite: bool = False,
) -> dict:
    """Stream BF16 base + optional LoRA on GPU, quantize once, and atomically commit to Volume."""
    import torch
    from comfy_kitchen.tensor import TensorCoreNVFP4Layout, TensorWiseINT8Layout
    from safetensors import safe_open
    from safetensors.torch import load_file, save_file

    started = time.perf_counter()
    base_rel, output_rel, lora_rel = validate_args(base, output, lora, mode, strength)

    diffusion_dir = Path("/models/diffusion_models")
    loras_dir = Path("/models/loras")
    base_path = _resolve_under(diffusion_dir, base_rel, "--base")
    output_path = _resolve_under(diffusion_dir, output_rel, "--output")
    if output_path == base_path:
        raise ValueError("--output must resolve to a different file than --base")
    lora_path = _resolve_under(loras_dir, lora_rel, "--lora") if lora_rel else None

    if not base_path.is_file():
        raise FileNotFoundError(f"Base checkpoint not found: diffusion_models/{base_rel}")
    if lora_path is not None and not lora_path.is_file():
        raise FileNotFoundError(f"LoRA checkpoint not found: loras/{lora_rel}")
    if output_path.is_dir():
        raise ValueError(f"Output path is an existing directory: diffusion_models/{output_rel}")
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists (pass --overwrite to replace): diffusion_models/{output_rel}")

    lora_sd = load_file(str(lora_path), device="cpu") if lora_path is not None else {}
    lora_layers = parse_lora_layers(lora_sd.keys()) if lora_path is not None else {}

    cq_i8 = torch.tensor(
        list(json.dumps({"format": "int8_tensorwise", "convrot": True, "convrot_groupsize": CONVROT_GROUPSIZE}).encode("utf-8")),
        dtype=torch.uint8,
    )
    cq_fp4 = torch.tensor(list(json.dumps({"format": "nvfp4"}).encode("utf-8")), dtype=torch.uint8)

    out_sd: dict[str, torch.Tensor] = {}
    merged_count = 0
    nvfp4_count = 0
    int8_count = 0

    with safe_open(str(base_path), framework="pt", device="cpu") as reader, torch.inference_mode():
        base_metadata = dict(reader.metadata() or {})
        base_keys = list(reader.keys())
        quant_plan = plan_layer_quantization(base_keys, mode, lora_layers)

        for key in base_keys:
            tensor = reader.get_tensor(key)
            bare = strip_model_prefix(key)
            bare_prefix = bare[:-len(".weight")] if bare.endswith(".weight") else None
            lora_entry = lora_layers.get(bare_prefix) if bare_prefix is not None else None
            target_quant = quant_plan.get(key)

            if target_quant is None and lora_entry is None:
                out_sd[key] = tensor.contiguous()
                continue

            if not tensor.is_floating_point():
                raise ValueError(f"Expected floating-point weight for {key}, got {tensor.dtype}")
            if tensor.ndim != 2:
                raise ValueError(f"Expected 2D weight for {key}, got shape {tuple(tensor.shape)}")

            w_gpu = tensor.to(device="cuda", dtype=torch.float32)
            if lora_entry is not None:
                down_key, up_key, alpha_key = lora_entry
                la = lora_sd[down_key].to(device="cuda", dtype=torch.float32)
                lb = lora_sd[up_key].to(device="cuda", dtype=torch.float32)
                if la.ndim != 2 or lb.ndim != 2 or lb.shape[0] != w_gpu.shape[0] or la.shape[1] != w_gpu.shape[1] or lb.shape[1] != la.shape[0]:
                    raise ValueError(
                        f"LoRA shape mismatch for {key}: weight={tuple(w_gpu.shape)}, "
                        f"down={tuple(la.shape)}, up={tuple(lb.shape)}"
                    )
                rank = la.shape[0]
                alpha = float(lora_sd[alpha_key].item()) if alpha_key is not None else float(rank)
                w_gpu.addmm_(lb, la, alpha=strength * (alpha / rank))
                merged_count += 1
                del la, lb

            if target_quant is None:
                out_sd[key] = w_gpu.to(tensor.dtype).cpu().contiguous()
                del w_gpu
                continue

            w_bf16 = w_gpu.to(torch.bfloat16)
            del w_gpu

            key_prefix = key[:-len(".weight")]
            if target_quant == "nvfp4":
                qdata, params = TensorCoreNVFP4Layout.quantize(w_bf16)
                out_sd[f"{key_prefix}.weight"] = qdata.cpu().contiguous()
                out_sd[f"{key_prefix}.weight_scale"] = params.block_scale.cpu().contiguous()
                out_sd[f"{key_prefix}.weight_scale_2"] = params.scale.cpu().contiguous()
                out_sd[f"{key_prefix}.comfy_quant"] = cq_fp4.clone()
                nvfp4_count += 1
                del qdata, params
            else:
                qdata, params = TensorWiseINT8Layout.quantize(
                    w_bf16,
                    is_weight=True,
                    per_channel=True,
                    convrot=True,
                    convrot_groupsize=CONVROT_GROUPSIZE,
                )
                out_sd[f"{key_prefix}.weight"] = qdata.cpu().contiguous()
                out_sd[f"{key_prefix}.weight_scale"] = params.scale.cpu().contiguous()
                out_sd[f"{key_prefix}.comfy_quant"] = cq_i8.clone()
                int8_count += 1
                del qdata, params
            del w_bf16

    del lora_sd
    torch.cuda.empty_cache()

    metadata = {
        **base_metadata,
        "comfy_merge_mode": mode,
        "comfy_merge_lora_layers": str(merged_count),
        "comfy_merge_nvfp4_layers": str(nvfp4_count),
        "comfy_merge_int8_layers": str(int8_count),
    }
    if lora_rel:
        metadata["comfy_merge_lora_strength"] = str(strength)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.tmp.{os.getpid()}")
    try:
        save_file(out_sd, str(tmp_path), metadata=metadata)
        os.replace(tmp_path, output_path)
        model_volume.commit()
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return {
        "output": f"diffusion_models/{output_rel}",
        "mode": mode,
        "file_size_gb": round(output_path.stat().st_size / 1e9, 3),
        "merged_lora_layers": merged_count,
        "nvfp4_layers": nvfp4_count,
        "int8_layers": int8_count,
        "seconds": round(time.perf_counter() - started, 2),
    }


@app.local_entrypoint()
def main(
    base: str,
    output: str,
    lora: str = "",
    mode: str = "int8_convrot",
    strength: float = 1.0,
    overwrite: bool = False,
):
    base_rel, output_rel, lora_rel = validate_args(base, output, lora, mode, strength)
    result = merge_and_quantize_remote.remote(
        base=base_rel,
        output=output_rel,
        lora=lora_rel,
        mode=mode,
        strength=strength,
        overwrite=overwrite,
    )
    print(json.dumps(result, indent=2))
