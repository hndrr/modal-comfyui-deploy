"""Build and run an opt-in Split GPU worker for the model-read experiment."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys


def graph_digest(prompt):
    # Only the sampler seed and artifact name may change between repetitions.
    nodes = {}
    for key, node in prompt.items():
        inputs = dict(node["inputs"])
        kind = node["class_type"]
        if kind in {"RandomNoise", "KSampler"}:
            inputs.pop("seed" if kind == "KSampler" else "noise_seed", None)
        if kind in {"SaveImage", "SaveVideo"}:
            inputs.pop("filename_prefix", None)
        nodes[key] = [kind, inputs]
    return hashlib.sha256(json.dumps(nodes, sort_keys=True).encode()).hexdigest()


def probe_image(base, config_path, reader):
    """Call on the deploying machine. The manifest is private to the verification image."""
    if reader not in {"rust", "python"}:
        raise ValueError("Expected rust or python")
    config = json.loads(Path(config_path).read_text())
    if not all(config.get(k) for k in ("comfy_revision", "environment", "gpu", "graphs")):
        raise ValueError("Incomplete verification manifest")
    directory = Path(__file__).parent
    image = (base.add_local_file(config_path, "/opt/split-prefetch/manifest.json", copy=True)
             .add_local_file(directory / "probe.py", "/opt/split/split_prefetch_probe.py", copy=True)
             .env({"SPLIT_PREFETCH_READER": reader}))
    if reader == "rust":
        return (image.apt_install("rustc")
                .add_local_file(directory / "prefetch.rs", "/opt/split-prefetch/prefetch.rs", copy=True)
                .run_commands("rustc --edition=2021 -C opt-level=3 -C lto /opt/split-prefetch/prefetch.rs "
                              "-o /opt/split-prefetch/reader"))
    return image.add_local_file(directory / "prefetch.py", "/opt/split-prefetch/prefetch.py", copy=True)


async def run(spec, events, commands, volumes, *, gpu):
    from comfy_split.worker import process, run_worker

    manifest = json.loads(Path("/opt/split-prefetch/manifest.json").read_text())
    if (spec["operation"] != "generate" or manifest["gpu"] != gpu or
            manifest["environment"] != spec["environment"] or
            manifest["comfy_revision"] != os.environ.get("SPLIT_COMFYUI_REVISION")):
        return await run_worker(spec, events, commands, volumes)
    names = manifest["graphs"].get(graph_digest(spec["body"]["prompt"]))
    if not names:
        return await run_worker(spec, events, commands, volumes)

    async def start(version, *, cpu, isolated_output):
        # run_worker has reloaded the mounts and checked both replay receipts.
        command = None
        if not cpu and process.version is None:
            try:
                root = Path("/models").resolve(strict=True)
                files = [(root / name).resolve(strict=True) for name in names]
                if all(path.is_relative_to(root) and path.is_file() for path in files):
                    reader = (["/opt/split-prefetch/reader"] if os.environ["SPLIT_PREFETCH_READER"] == "rust"
                              else [sys.executable, "/opt/split-prefetch/prefetch.py"])
                    command = await asyncio.create_subprocess_exec(*reader, *map(str, files))
            except (OSError, RuntimeError) as error:
                print(f"Prefetch unavailable: {type(error).__name__}", flush=True)
        try:
            await process.start(version, cpu=cpu, isolated_output=isolated_output)
        finally:
            if command is not None:
                if command.returncode is None:
                    try:
                        command.terminate()
                    except ProcessLookupError:
                        pass
                status = await command.wait()
                print(json.dumps({"event": "prefetch_finished", "returncode": status}), flush=True)

    return await run_worker(spec, events, commands, volumes, start_process=start)
