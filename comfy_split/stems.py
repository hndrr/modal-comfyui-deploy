"""Prepare audio on the Split CPU, then separate the staged WAV with audio.cpp."""
import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import UUID, uuid4
import wave

from comfy_split import music, storage
from comfy_split.dedicated import require_existing_file
from comfy_split.media_server import output_rows, parts, regular

NODE = "SplitAudioCppStems"
PARTS = {
    "bs_roformer": ("vocals", "instrumental"),
    "htdemucs": ("vocals", "drums", "bass", "other"),
    "htdemucs_6stems": ("vocals", "drums", "bass", "other", "guitar", "piano"),
}
WEIGHTS = {
    "bs_roformer": "BS-RoFormer-ep368-GGUF/bs-roformer-ep368-q8_0.gguf",
    "htdemucs": "HTDemucs-GGUF/htdemucs-q8_0.gguf",
    "htdemucs_6stems": "HTDemucs-6stems-GGUF/htdemucs-6stems-q8_0.gguf",
}
DEMUXERS = {".wav": "wav", ".mp3": "mp3", ".flac": "flac", ".m4a": "mov", ".ogg": "ogg", ".opus": "ogg"}


def normalize_request(raw):
    if not isinstance(raw, dict):
        raise ValueError("Expected a separation request")
    model, gpu = raw.get("model", "bs_roformer"), raw.get("gpu", "L4")
    if not isinstance(model, str) or model not in PARTS or gpu not in music.GPUS:
        raise ValueError("Unsupported separation model or GPU")
    keys = raw.keys() - {"model", "gpu"}
    if keys == {"filename"}:
        name = raw["filename"]
        if len(parts(name)) != 1 or Path(name).suffix.lower() not in DEMUXERS:
            raise ValueError("Select an uploaded audio filename")
        source = {"filename": name}
    elif keys in ({"source_prompt_id"}, {"source_prompt_id", "output_index"}):
        index = raw.get("output_index", 0)
        if type(index) is not int or index < 0 or not isinstance(raw["source_prompt_id"], str):
            raise ValueError("Expected a job UUID and nonnegative output index")
        source = {"source_prompt_id": str(UUID(raw["source_prompt_id"])), "output_index": index}
    else:
        raise ValueError("Specify either filename or source_prompt_id with optional output_index")
    return {"model": model, **source}, gpu, f"audio.cpp · sep · {model} · {gpu}"


def package(model, root):
    path = require_existing_file(root, "audio.cpp/" + Path(WEIGHTS[model]).name, "separation model")
    with path.open("rb") as file:
        if file.read(4) != b"GGUF":
            raise ValueError("Invalid separation model")
    return path


def frames(path):
    with wave.open(str(path), "rb") as audio:
        count = audio.getnframes()
        if audio.getparams()[:3] != (2, 2, 44100) or not count:
            raise ValueError("Expected nonempty stereo PCM16 at 44.1 kHz")
        audio.setpos(count - 1)
        if len(audio.readframes(1)) != 4:
            raise ValueError("Truncated audio")
        return count


def convert(root, name, destination, *, max_frames=None):
    from comfy_split.storage import MAX_INPUT_BYTES as MAX

    fmt = DEMUXERS.get(Path(name).suffix.lower())
    if not fmt:
        raise ValueError("Unsupported audio format")
    try:
        with regular(root, name) as fd:
            if not 0 < os.fstat(fd).st_size <= MAX:
                raise ValueError("Expected audio up to 256 MiB")
            source = ["-protocol_whitelist", "file", "-f", fmt, "-i", f"/dev/fd/{fd}"]
            duration = []
            if fmt == "mov":
                # AAC's last decoded packet may extend past the M4A track's edit list.
                probe = subprocess.run(["ffprobe", "-v", "error", *source, "-select_streams", "a:0",
                                        "-show_entries", "stream=duration", "-of", "csv=p=0"],
                                       pass_fds=(fd,), timeout=10, check=True, capture_output=True, text=True)
                seconds = probe.stdout.strip()
                if seconds and seconds != "N/A":
                    duration = ["-t", seconds]
            # Count samples at the output rate, independently of input timestamps.
            trim = ["-af", f"aresample=44100,atrim=end_sample={max_frames}"] if max_frames is not None else []
            # Bound decompression and reject the entire result if it exceeded the limit.
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *source,
                            "-map", "0:a:0", "-vn", *duration, *trim, "-ar", "44100",
                            "-ac", "2", "-c:a", "pcm_s16le", "-fs", str(MAX + 1), str(destination)],
                           pass_fds=(fd,), timeout=30, check=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Cannot read or decode the selected audio") from exc
    if destination.stat().st_size > MAX:
        raise ValueError("Converted WAV exceeds 256 MiB")
    return frames(destination)


async def prepare(control, args):
    from comfy_split import input_media
    from comfy_split.studio import archived

    if "filename" in args:
        volume, lock, name = "input", input_media._lock, args["filename"]
    else:
        key, index = args["source_prompt_id"], args["output_index"]
        job = control.journal.data["jobs"].get(key) or archived(control.journal.path.parent, key)
        rows = output_rows(job) if job and job["status"] == "completed" else []
        if index >= len(rows) or rows[index]["kind"] != "audio":
            raise ValueError("Select an audio output of a completed job")
        row = rows[index]
        volume, lock = "output", control.output_lock
        name = "/".join(filter(None, (row["subfolder"], row["filename"])))

    # Keep the normalized input private to the worker and covered by the existing temp cleanup.
    with tempfile.TemporaryDirectory() as folder:
        local = Path(folder) / (uuid4().hex + ".wav")
        async with lock:
            await control.volumes[volume].reload.aio()
            count = await asyncio.to_thread(convert, Path(storage.MOUNTS[volume]), name, local)
        async with control.output_lock:
            staged = storage.TEMP_ARCHIVE / "stems" / local.name
            staged.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(shutil.copyfile, local, staged)
            await control.volumes["output"].commit.aio()
    return {"model": args["model"], "wav": local.name, "frames": count}


def command(args, root, output):
    model = args["model"]
    audio = require_existing_file(storage.OUTPUT, ".split-temp/stems/" + args["wav"], "prepared WAV")
    output.mkdir()
    return [music.CLI, "--task", "sep", "--family", model, "--model", str(package(model, root)),
            "--backend", "cuda", "--audio", str(audio), "--out-format", "pcm16", "--out-dir", str(output)]


def inspect_output(directory, args):
    for part in PARTS[args["model"]]:
        path = directory / (part + ".wav")
        if path.is_symlink() or frames(path) != args["frames"]:
            raise ValueError(f"Invalid or misaligned {part} output")
    return "audio", "audio/wav", {}
