"""Read model bytes only on Modal CPU. Keep the resulting inventory private."""
from collections import Counter, defaultdict
import hashlib
import json
import os
import re
import stat
from pathlib import Path

import modal

from comfy_split.artifact_scan import WEIGHTS
from comfy_split.model_provenance import receipt_path

app = modal.App("comfy-model-provenance")
volume = modal.Volume.from_name("comfy-model")
image = modal.Image.debian_slim(python_version="3.12").add_local_python_source("comfy_split")
MODEL_ROOT = Path("/models")


@app.function(image=image, volumes={MODEL_ROOT: volume.read_only()}, block_network=True,
              cpu=2, max_containers=4, timeout=7200)
def hash_one(relative: str, use_receipt: bool = True):
    root = MODEL_ROOT.resolve(strict=True)
    path = root / relative
    if (Path(relative).is_absolute() or root not in path.parents or path.resolve(strict=True) != path or not path.is_file()
            or any(part.startswith(".") for part in path.relative_to(root).parts)):
        raise ValueError("Invalid model path")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    row = {"path": relative, "sha256": digest, "size_bytes": path.stat().st_size}
    if use_receipt:
        try:
            receipt = receipt_path(root, relative, digest)
            if not stat.S_ISREG(receipt.lstat().st_mode):
                raise ValueError("Expected a regular receipt file")
            record = json.loads(receipt.read_text())
            row["receipt"] = {key: record[key] for key in ("repo_id", "revision", "filename")}
        except FileNotFoundError:
            pass  # Models installed without a receipt can still be inventoried.
        except (OSError, ValueError, KeyError, TypeError) as error:
            row["error"] = f"Invalid model provenance receipt: {type(error).__name__}"
    return row


# The online function has no model volume. Only the repo and commit are sent
# to the Hub. Compare against its published file list within the container.
hf_secret = os.environ.get("SPLIT_MODEL_HF_SECRET", "").strip()


@app.function(image=modal.Image.debian_slim(python_version="3.12").pip_install("huggingface_hub==0.35.1")
              .add_local_python_source("comfy_split"),
              secrets=[modal.Secret.from_name(hf_secret)] if hf_secret else [], timeout=1800)
def compare(rows, sources):
    from huggingface_hub import HfApi

    groups = defaultdict(list)
    for row in rows:
        recorded = row.pop("receipt", None)
        in_manifest = row["path"] in sources
        row["status"] = "error" if "error" in row else "unknown"
        if "error" in row or (not in_manifest and recorded is None):
            continue
        source = sources[row["path"]] if in_manifest else recorded
        row["source"] = source
        row["basis"] = "manifest" if in_manifest else "receipt"
        if not (isinstance(source, dict) and all(isinstance(source.get(k), str)
                and source[k] for k in ("repo_id", "revision", "filename"))
                and re.fullmatch("[0-9a-f]{40}", source["revision"])):
            row.update(status="error", error="Expected a Hub repo, immutable commit and file path")
            continue
        groups[source["repo_id"], source["revision"]].append(row)

    api = HfApi()
    for (repo, commit), group in groups.items():
        try:
            release = api.model_info(repo, revision=commit, files_metadata=True)
            if release.sha != commit or release.siblings is None:
                raise ValueError("Incomplete Hub revision metadata")
            entries = {entry.rfilename: entry for entry in release.siblings}
        except Exception as error:
            for row in group:
                row.update(status="error", error=f"Hub metadata lookup failed: {type(error).__name__}")
            continue
        for row in group:
            entry = entries.get(row["source"]["filename"])
            if entry is None:
                row.update(status="error", error="File missing at the specified commit")
            elif entry.lfs:
                row["upstream_sha256"] = entry.lfs.sha256
                row["status"] = "matched" if row["sha256"] == entry.lfs.sha256 else "mismatch"
            else:
                row["reason"] = "Hub publishes only a Git blob ID for this file"
    return {"counts": dict(Counter(row["status"] for row in rows)), "results": rows}


@app.local_entrypoint()
def audit(output: str, inventory: str = "", sources: str = ""):
    from modal.volume import FileEntryType

    if inventory:
        paths = [row["path"] for row in json.loads(Path(inventory).read_text())["results"]]
    else:
        paths = [e.path.lstrip("/") for e in volume.iterdir("/", recursive=True)
                 if e.type == FileEntryType.FILE and Path(e.path).suffix.lower() in WEIGHTS
                 and not any(p.startswith(".") for p in Path(e.path).parts)]
    if not paths or len(set(paths)) != len(paths):
        raise ValueError("Expected a nonempty inventory with unique model paths")
    references = json.loads(Path(sources).read_text()) if sources else {}
    if not isinstance(references, dict) or set(references) - set(paths):
        raise ValueError("Source manifest contains paths outside the selected inventory")
    rows = []
    use_receipts = [path not in references for path in paths]
    for path, row in zip(paths, hash_one.map(paths, use_receipts, return_exceptions=True), strict=True):
        if isinstance(row, Exception):
            row = {"path": path, "error": str(row)[:400]}
        rows.append(row)
        print(f"Hashed {len(rows)}/{len(paths)}", flush=True)
    report = compare.remote(rows, references)
    Path(output).write_text(json.dumps(report, indent=2) + "\n")
    print(report["counts"])
    if report["counts"].get("error") or report["counts"].get("mismatch"):
        raise SystemExit(1)
