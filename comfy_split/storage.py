"""Split storage layout and conservative retention policy (no Modal calls on import)."""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import hashlib
import json
from itertools import batched
import os
import re
import stat
import time
from pathlib import Path

from comfy_split.state import ACTIVE

VOLUME_NAMES = {
    "models": "comfy-model", "input": "comfy-inputs", "output": "comfy-outputs",
    "data": "comfy-split-data", "seed_user": "comfy-user-data", "nodes": "comfy-custom-nodes",
    "environment": "comfy-split-environments",
}
MOUNTS = {"models": "/models", "input": "/data/input", "output": "/data/output",
          "data": "/split-data", "nodes": "/data/custom_nodes",
          "environment": "/environments", "seed_user": "/seed/user"}
DATA = Path(MOUNTS["data"])
USER = DATA / "user"
STATE = DATA / "state"
JOBS = DATA / "jobs"
VOICES = DATA / "voices"
ENVIRONMENTS = Path(MOUNTS["environment"])
OUTPUT = Path(MOUNTS["output"])
TEMP_ARCHIVE = OUTPUT / ".split-temp"
MAX_INPUT_BYTES = 256 * 1024**2
JST = timezone(timedelta(hours=9))
HISTORY_SECONDS = 7 * 86400
TEMP_SECONDS = 86400
TERMINAL = {"completed", "failed", "cancelled"}


def output_tag(job_id, at=None):
    """Build a per-job (date_dir, filename_prefix) pair for collision-free flat outputs."""
    moment = datetime.fromtimestamp(time.time() if at is None else at, tz=JST)
    short_id = "".join(c for c in str(job_id) if c.isalnum())[:8] or "job"
    return moment.strftime("%Y-%m-%d"), f"{moment.strftime('%H%M%S')}_{short_id}_"


def published_path(tag, relative, taken=()):
    """Map a worker-local output path to <YYYY-MM-DD>/<subfolder>/<HHMMSS>_<short_id>_<filename>."""
    date_dir, prefix = tag
    relative = Path(relative)
    # Reuse a workflow date folder (%date%, or UTC %year%-%month%-%day%) instead of nesting another date.
    dated = len(relative.parts) > 1 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", relative.parts[0])
    folder = (Path() if dated else Path(date_dir)) / relative.parent
    # ComfyUI counts per folder, so x_00001_.png and <date>/x_00001_.png can meet here: the later
    # source in this job gets a digest of its own path.
    digest = hashlib.sha256(relative.as_posix().encode()).hexdigest()[:6]
    for name_prefix in (prefix, f"{prefix}{digest}_"):
        name = name_prefix + relative.name
        if len(name.encode()) > 255:
            suffix = relative.suffix
            budget = 255 - len(name_prefix.encode()) - len(suffix.encode())
            if budget < len("output"):  # leave room for the fallback stem below
                suffix = ""
                budget = 255 - len(name_prefix.encode())
            # Keep the tail: ComfyUI's per-batch counter (name_00001_) ends the stem.
            stem = relative.stem.encode()[-budget:].decode("utf-8", "ignore") or "output"
            name = name_prefix + stem + suffix
        if folder / name not in taken:
            break
    return folder / name


def catalog_revision(root):
    """Fingerprint metadata on a freshly reloaded model mount."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        digest.update(os.fsencode(path.relative_to(root)) + b"\0")
        digest.update(f"{info.st_size}:{info.st_mtime_ns}\n".encode())
        if stat.S_ISLNK(info.st_mode):
            digest.update(os.fsencode(os.readlink(path)) + b"\0")
    return digest.hexdigest()


def expired_jobs(data, now):
    """Missing completion times and ambiguous executions are never aged out."""
    return [key for key, job in data["jobs"].items()
            if job["status"] in TERMINAL and job.get("finished_at") is not None
            and job["finished_at"] <= now - HISTORY_SECONDS]


def protected_environments(data):
    protected = {"base": "initial", data["environment"]: "active"}
    for record in [data.get("candidate"), data.get("session")]:
        if record:
            version = record.get("version") or record.get("environment")
            if version:
                protected[version] = "candidate/session"
    for job in data["jobs"].values():
        if job["status"] in ACTIVE and job.get("environment"):
            protected[job["environment"]] = "unfinished job"
    return protected


def temp_references(value):
    """Return archive-relative paths; unknown/custom payloads stay conservative."""
    found = set()
    if isinstance(value, list):
        for item in value:
            found.update(temp_references(item))
    elif isinstance(value, dict):
        filename = value.get("filename")
        if isinstance(filename, str):
            subfolder = value.get("subfolder", "")
            if isinstance(subfolder, str):
                relative = Path(subfolder) / filename
                if not relative.is_absolute() and ".." not in relative.parts:
                    if value.get("type") == "temp":
                        found.add((Path("temp") / relative).as_posix())
                    elif value.get("type") == "output" and relative.parts[:1] == (".split-temp",):
                        found.add(Path(*relative.parts[1:]).as_posix())
        for item in value.values():
            found.update(temp_references(item))
    return found


def cleanup_plan(data, environment_names, receipts, temporary_files, *, now=None,
                 live_temp_namespaces=(), snapshot_environments=()):
    """Determine eligible files without performing deletions.

    Receipt entries contain path/mtime/result; temp entries contain path/mtime.
    Deleting a start receipt requires a matching terminal result OR a durable
    terminal CPU record. The caller must additionally verify the GPU is stopped.
    """
    now = time.time() if now is None else now
    expired = set(expired_jobs(data, now))
    protected = protected_environments(data)
    for version in snapshot_environments:
        protected.setdefault(version, "CPU memory snapshot")
    references = temp_references([job for key, job in data["jobs"].items() if key not in expired])
    references.update(temp_references(data.get("session")))
    protected_jobs = {key for key, job in data["jobs"].items() if key not in expired}
    if data.get("session"):
        protected_jobs.add(data["session"]["id"])
    receipt_map = {entry["path"]: entry for entry in receipts}
    finished = expired | set(data.get("retired_jobs", {}))
    finished.update(entry["path"][:-5] for entry in receipts
                    if not entry["path"].endswith(".started.json")
                    and entry["result"].get("status") in TERMINAL
                    and entry["mtime"] <= now - HISTORY_SECONDS)
    removable = []
    for entry in receipts:
        name = entry["path"]
        if "/" in name or not name.endswith(".json"):
            continue
        job_id = name.removesuffix(".started.json") if name.endswith(".started.json") else name[:-5]
        if job_id not in protected_jobs and job_id in finished:
            removable.append(name)
    # Orphan unknown/start-only records are retained, along with their temp
    # references. With no durable owner, it is unsafe to infer they are finished.
    unknown_receipt = False
    for entry in receipts:
        if entry["path"] not in removable:
            result = entry.get("result", {})
            references.update(temp_references(result))
            if entry["path"].endswith(".started.json"):
                job_id = entry["path"].removesuffix(".started.json")
                result = receipt_map.get(job_id + ".json", {}).get("result", {})
                if job_id not in data["jobs"] and job_id not in finished and result.get("status") not in TERMINAL:
                    unknown_receipt = True
    temp = []
    if not unknown_receipt and not any(j["status"] in ACTIVE for j in data["jobs"].values()) and not data.get("session"):
        for entry in temporary_files:
            path = Path(entry["path"])
            if path.is_absolute() or ".." in path.parts or not path.parts:
                continue
            if (entry["mtime"] <= now - TEMP_SECONDS and entry["path"] not in references
                    and path.parts[0] not in live_temp_namespaces):
                temp.append(entry["path"])
    return {"expired_jobs": sorted(expired), "environments": sorted(
                name for name in environment_names if not unknown_receipt and name not in protected
                and name.startswith("env-") and all(c in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in name)),
            "protected_environments": protected, "unresolved_receipts": unknown_receipt,
            "receipts": sorted(removable), "temporary_files": sorted(temp)}


async def read_json(volume, path):
    content = b"".join([chunk async for chunk in volume.read_file.aio(path)])
    return json.loads(content)


async def snapshot_environments(volume):
    """Pins outlive journal history: Volume edits do not invalidate Modal snapshots.

    Fail closed on unreadable pins. Retire pins only after the corresponding
    deployment/snapshots can no longer be restored (including rollbacks).
    """
    versions = set()
    try:
        entries = [entry async for entry in volume.iterdir.aio("/.cpu-snapshots", recursive=False)]
    except FileNotFoundError:
        return versions
    for batch in batched((e.path for e in entries if e.path.endswith(".json")), 8):
        pins = await asyncio.gather(*(read_json(volume, path) for path in batch))
        versions.update(pin["environment"] for pin in pins)
    return versions


async def remote_receipts(volume):
    async def receipt(entry):
        try:
            result = await read_json(volume, entry.path)
        except (ValueError, FileNotFoundError):
            result = {}
        result = result if isinstance(result, dict) else {}
        return {"path": Path(entry.path).name, "mtime": result.get("finished_at", entry.mtime), "result": result}

    try:
        files = [entry async for entry in volume.iterdir.aio("/jobs", recursive=False)
                 if entry.path.endswith(".json")]
    except FileNotFoundError:
        return []
    entries = []
    for batch in batched(files, 8):
        entries.extend(await asyncio.gather(*(receipt(entry) for entry in batch)))
    return entries


async def prune_speakers(volumes):
    """Called with the controller idle. Only remove recognized files and empty directories."""
    from modal.exception import InvalidError
    from comfy_split.voice import speaker_name, speaker_ref_key

    data = volumes["data"]
    try:
        entries = [e async for e in data.iterdir.aio("/voices", recursive=True)]
    except FileNotFoundError:
        return
    speakers, folders, obsolete = {}, set(), []
    # Standalone scripts run outside the controller's worker pool and time out after 600s.
    cutoff = time.time() - 600
    for entry in entries:
        path = entry.path.lstrip("/")
        flat = re.fullmatch(r"voices/([0-9a-f]{64})-([0-9a-f]{64}[.]voice[.]gguf)", path)
        if entry.type == 1 and flat:
            speakers.setdefault(flat[1], []).append((flat[2], path))
            continue
        if entry.type == 1 and entry.mtime <= cutoff and re.fullmatch(
                r"voices/(?:[^/]+[.](?i:wav)/)?[.]pending-[0-9a-f]{32}[.]voice[.]gguf", path):
            obsolete.append(path)
            continue
        # Older writers used a directory per WAV. These are now read-only.
        match = re.fullmatch(r"voices/([^/]+[.](?i:wav))(?:/(.+))?", path)
        if not match:
            continue
        ref, name = match.groups()
        if entry.type == 2 and (not name or re.fullmatch(r"tmp[a-z0-9_]+", name)):
            folders.add(path)
        if entry.type != 1 or not name:
            continue
        if re.fullmatch(r"[0-9a-f]{64}[.]voice[.]gguf", name):
            speakers.setdefault(speaker_ref_key(ref), []).append((name, path))
        elif entry.mtime <= cutoff and re.fullmatch(r"tmp[a-z0-9_]+/speaker[.]voice[.]gguf", name):
            obsolete.append(path)

    if speakers:
        inputs = {speaker_ref_key(e.path.lstrip("/")): e.path.lstrip("/")
                  async for e in volumes["input"].iterdir.aio("/", recursive=False) if e.type == 1}
        for key, files in speakers.items():
            current = None
            if ref := inputs.get(key):
                digest = hashlib.sha256()
                async for chunk in volumes["input"].read_file.aio("/" + ref):
                    digest.update(chunk)
                current = speaker_name(digest)
                if (current, f"voices/{ref}/{current}") in files:
                    folders.discard("voices/" + ref)
            obsolete.extend(path for name, path in files if name != current)

    async def remove(path, recursive=False):
        # Volume v1 also reports an already removed path as InvalidError.
        try:
            await data.remove_file.aio("/" + path, recursive=recursive)
        except FileNotFoundError:
            pass
        except InvalidError as exc:
            if str(exc) != "No such file or directory.":
                raise

    for path in obsolete:
        await remove(path)
    for path in sorted(folders, key=lambda p: p.count("/"), reverse=True):
        with suppress(FileNotFoundError):
            if not [e async for e in data.iterdir.aio("/" + path, recursive=False)]:
                await remove(path, recursive=True)


async def remote_files(volume, root):
    entries = []
    try:
        async for entry in volume.iterdir.aio(root, recursive=True):
            # FileEntryType.FILE == 1; never traverse or delete symlink targets.
            if entry.type == 1:
                relative = Path(entry.path.lstrip("/")).relative_to(root.strip("/"))
                entries.append({"path": relative.as_posix(), "mtime": entry.mtime,
                                "size": entry.size})
    except FileNotFoundError:
        pass
    return entries
