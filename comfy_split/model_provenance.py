"""Verify the exact Hub revision and retain its source alongside the model volume."""
import hashlib
import json
from pathlib import Path
import re
import tempfile


def source_metadata(repo, filename, revision):
    from huggingface_hub import get_hf_file_metadata, hf_hub_url

    meta = get_hf_file_metadata(hf_hub_url(repo, filename, revision=revision))
    commit = meta.commit_hash or ""
    if not re.fullmatch("[0-9a-f]{40}", commit) or (
        re.fullmatch("[0-9a-f]{40}", revision or "") and revision != commit
    ):
        raise ValueError("Could not confirm immutable Hub revision")
    tag = meta.etag or ""
    if not re.fullmatch("(?:[0-9a-f]{40}|[0-9a-f]{64})", tag):
        raise ValueError("Missing Hub object digest")
    return {"repo_id": repo, "filename": filename, "revision": commit,
            "etag": tag, "size_bytes": meta.size}


def verify_file(path, source, expected_sha256=None):
    # Hub ETags are the LFS SHA-256 or, for regular Git files, the Git blob ID.
    size = path.stat().st_size
    if source["size_bytes"] is not None and size != source["size_bytes"]:
        raise ValueError("Model size mismatch")
    tag = source["etag"]
    with path.open("rb") as stream:
        if len(tag) == 40:
            blob = hashlib.sha1(f"blob {size}\0".encode(), usedforsecurity=False)
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                blob.update(chunk)
                digest.update(chunk)
            if blob.hexdigest() != tag:
                raise ValueError("Hub Git blob checksum mismatch")
            actual = digest.hexdigest()
        else:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != tag:
                raise ValueError("Hub SHA-256 checksum mismatch")
    if expected_sha256 is not None and actual != expected_sha256:
        raise ValueError("Model SHA-256 checksum mismatch")
    return {**source, "sha256": actual}


def receipt_path(root, relative, digest):
    directory = root / ".model-provenance"
    if directory.is_symlink():
        raise ValueError("Invalid provenance directory")
    key = hashlib.sha256(f"{relative}\0{digest}".encode()).hexdigest()
    return directory / (key + ".json")


def write_receipt(root, destination, record):
    # Write before publishing. A failed publish cannot associate this receipt
    # with different bytes or a different path on the volume.
    path = receipt_path(root, destination.relative_to(root).as_posix(), record["sha256"])
    path.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "receipt.json"
        staged.write_text(json.dumps(record) + "\n")
        staged.replace(path)
