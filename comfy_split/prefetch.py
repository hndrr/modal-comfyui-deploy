"""Start a bounded, read-only model prefetch alongside cold GPU startup."""
import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import sys

from comfy_split.model_files import WEIGHTS, components
from comfy_split.release import REVISION_ENV
from comfy_split.storage import MOUNTS

MANIFEST = Path("/opt/split-prefetch.json")


def graph_candidates(graph, sources):
    """Return ordered volume paths for literal selections in recognized model fields."""
    groups = {}
    for node in graph.values():
        for field, folders in sources.get(node["class_type"], {}).items():
            value = node["inputs"].get(field)
            if not isinstance(value, str) or Path(value).suffix.lower() not in WEIGHTS:
                continue
            try:
                parts = components(value)
            except ValueError:
                continue
            group = tuple(str(Path(folder).joinpath(*parts)) for folder in folders)
            # Spend the bounded read budget on the text encoder first, as in
            # the measured cold-start runs, even when the UNet appears first.
            groups[group] = not any(folder in {"clip", "text_encoders"} for folder in folders)
    return [list(group) for group in sorted(groups, key=groups.get)]


def graph_digest(prompt, prompt_inputs=None):
    """Match registered literal prompt fields while preserving links and other inputs."""
    if prompt_inputs is None:
        prompt_inputs = {}
    if not isinstance(prompt_inputs, dict) or not all(
        isinstance(fields, list) and all(isinstance(field, str) for field in fields)
        for fields in prompt_inputs.values()
    ):
        raise ValueError("Expected prompt_inputs to map node types to lists of input names")
    nodes = {}
    for key, node in prompt.items():
        kind = node["class_type"]
        inputs = dict(node["inputs"])
        if kind in {"RandomNoise", "KSampler"}:
            inputs.pop("noise_seed" if kind == "RandomNoise" else "seed", None)
        if kind in {"SaveImage", "SaveVideo"}:
            inputs.pop("filename_prefix", None)
        for field in prompt_inputs.get(kind, ()):
            if isinstance(inputs.get(field), str):
                inputs[field] = ""
        nodes[key] = [kind, inputs]
    return hashlib.sha256(json.dumps(nodes, sort_keys=True).encode()).hexdigest()


def _reader_args(spec, device):
    manifest = json.loads(MANIFEST.read_text())
    if (manifest["gpu"] != device or manifest["environment"] != spec["environment"] or
            manifest["comfy_revision"] != os.environ[REVISION_ENV]):
        return []
    if manifest.get("auto_models") is True:
        groups = spec.get("prefetch_candidates")
        return ["--candidates", *(json.dumps(group) for group in groups)] if groups else []
    names = manifest["graphs"].get(graph_digest(spec["body"]["prompt"], manifest.get("prompt_inputs")))
    return names if isinstance(names, list) and all(isinstance(n, str) for n in names) else []


@asynccontextmanager
async def during_startup(spec, device):
    reader = None
    if device is not None:
        try:
            args = _reader_args(spec, device)
            if args:
                reader = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "comfy_split.prefetch_reader", MOUNTS["models"], *args)
        except FileNotFoundError:
            pass  # A deployment without a manifest uses ordinary ComfyUI startup.
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as error:
            print(f"Skipping model prefetch: {type(error).__name__}", flush=True)
    try:
        yield
    finally:
        if reader is not None:
            if reader.returncode is None:
                with suppress(ProcessLookupError):
                    reader.terminate()
            status = await reader.wait()
            print(json.dumps({"event": "prefetch_finished", "returncode": status}), flush=True)
