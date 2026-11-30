"""Run a read-only CPU audit and write its JSON report to the invoking computer."""
import json
import os
from collections import Counter
from pathlib import Path

import modal

from comfy_split.artifact_scan import MODEL_PACKAGES, TEMPLATES, WEIGHTS, scan_model

app = modal.App("comfy-model-audit")
volume = modal.Volume.from_name("comfy-model")
image = (modal.Image.debian_slim(python_version="3.12").pip_install(*MODEL_PACKAGES)
         .add_local_python_source("comfy_split"))


@app.function(image=image, volumes={"/models": volume.read_only()}, block_network=True,
              cpu=2, memory=6144, max_containers=4, timeout=3900)
def inspect_one(relative: str):
    root = Path("/models").resolve(strict=True)
    path = root / relative
    if path.resolve(strict=True) != path or root not in path.parents:
        raise ValueError("Invalid audit path")
    return {"path": relative, "size_bytes": path.stat().st_size, **scan_model(path)}


@app.local_entrypoint()
def audit(output: str, largest_only: bool = False):
    from modal.volume import FileEntryType

    files = [entry for entry in volume.iterdir("/", recursive=True)
             if entry.type == FileEntryType.FILE and not any(
                 p.startswith(".") for p in Path(entry.path).parts)
             and (Path(entry.path).suffix.lower() in WEIGHTS or Path(entry.path).name in TEMPLATES)]
    files.sort(key=lambda entry: (-entry.size, entry.path))
    if largest_only:
        files = files[:1]
    rows = []
    for entry, result in zip(files, inspect_one.map([e.path.lstrip("/") for e in files],
                                                    return_exceptions=True), strict=True):
        if isinstance(result, Exception):
            result = dict(path=entry.path, size_bytes=entry.size, verdict="ERROR",
                          findings=[str(result)[:500]])
        rows.append(result)
        print(f"{len(rows)}/{len(files)} {result['verdict']} {entry.path}", flush=True)
        temp = Path(output).with_suffix(".tmp")
        temp.write_text(json.dumps(dict(expected=len(files), counts=dict(Counter(
            row["verdict"] for row in rows)), results=rows), ensure_ascii=False, indent=2) + "\n")
        os.replace(temp, output)
    if not rows:
        raise ValueError("No model artifacts found")
