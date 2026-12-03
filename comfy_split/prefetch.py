"""Start a bounded, read-only model prefetch alongside cold GPU startup."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import sys

from comfy_split.model_files import WEIGHTS, components
from comfy_split.release import REVISION_ENV
from comfy_split.storage import MOUNTS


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


@asynccontextmanager
async def during_startup(spec, device):
    reader = None
    groups = spec.get("prefetch_candidates")
    revision = os.environ.get("SPLIT_PREFETCH_COMFY_REVISION")
    if (
        device and groups and revision
        and revision == os.environ.get(REVISION_ENV)
        and spec["environment"] == os.environ.get("SPLIT_PREFETCH_ENVIRONMENT")
        and device in (gpu.strip() for gpu in os.getenv("SPLIT_PREFETCH_GPUS", "").split(","))
    ):
        try:
            reader = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "comfy_split.prefetch_reader", MOUNTS["models"],
                *(json.dumps(group) for group in groups))
        except OSError as error:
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
