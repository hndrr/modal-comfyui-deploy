"""Speech and voice conversion with the dedicated audio workers."""

import hashlib
import json
import math
from pathlib import Path
import unicodedata
from uuid import uuid4
import wave

from comfy_split import music, storage
from comfy_split.dedicated import require_existing_file, run_cli_worker
from comfy_split.media_server import parts, regular

NODE = "SplitVoice"
# Irodori adds one BOS to at most one token per UTF-8 byte (1024 tokens total).
MAX_TEXT_BYTES = 1000
ROUTES = {"/_remote_mcp/speech": "synthesize_speech", "/_remote_mcp/voice_conversion": "convert_voice",
          "/_remote_mcp/transcription": "transcribe_speech"}
_AUDIO_REPO = "audio-cpp/audio.cpp-gguf"
_AUDIO_REVISION = "0dc9c9307387635eb7731ae879671026c6994824"
WEIGHTS = {
    "irodori_cpu": ("sakasegawa/Irodori-TTS-v5-Small-MF-GGUF", "Irodori-TTS-1.3B-MF-v5-Q8_0.gguf",
                    "6b7f6db8ff613a2c176af66abca74abef3164246", "4f490910588f6ca63165a397c822f7435d438830bbcbb68b36682c96b163d507"),
    "haas": ("sakasegawa/Haas-ja-v1.5-GGUF", "Haas-629M-ja-v1.5-Q8_0.gguf",
             "ddee7137f2df76c246607664c136d2a29aba30a2", "33e969d6609e7f511b2bdadbbe32630ce86ec68f179c9d8ee51639d07aea294b"),
    "irodori_gpu": (_AUDIO_REPO, "Irodori-TTS-v5-Small-GGUF/irodori-tts-v5-small-mf-q8_0.gguf",
                    _AUDIO_REVISION, "cd071c3effd11d65e2742a1de7843d78813ee62701d7e359b7924d6ed0022764"),
    "miocodec": (_AUDIO_REPO, "MioCodec-25Hz-44.1kHz-v2-GGUF/miocodec-25hz-44khz-v2-q8_0.gguf",
                 _AUDIO_REVISION, "f785604da457327caf26e4f0fc14bd4b8aac20116d6612e9076a386071f3a05b"),
}


SPEECH_VERSION = "v0.20.3"
SPEECH_SHA256 = "db12102b1eda51fb257ff3e69117c6247299a7d5a5aaf323a35a2ec7097ae775"
IRODORI_VERSION = "v0.2.1"
IRODORI_SHA256 = "536ce2c9130ad984146b5cc87dc073e5e08a3a456c22694e6a162f185af539fd"


def release_command(repo, tag, asset, digest, install):
    base = f"https://github.com/nyosegawa/{repo}/releases/download/{tag}"
    return (f"cd /tmp && curl -fsSL --retry 3 {base}/SHA256SUMS -o SHA256SUMS && "
            f"grep -Fx '{digest}  {asset}' SHA256SUMS > expected && "
            f"curl -fsSL --retry 3 {base}/{asset} -o {asset} && sha256sum -c expected && "
            f"{install} && rm {asset} expected SHA256SUMS")


def cpu_image():
    import modal

    speech = f"speech-{SPEECH_VERSION[1:]}-linux-x64-cpu.zip"
    irodori = f"irodori-cpu-{IRODORI_VERSION[1:]}-linux-x64.tar.gz"
    return (modal.Image.debian_slim(python_version="3.12")
            .apt_install("ca-certificates", "curl", "unzip", "libgomp1")
            .run_commands(release_command("speech.cpp", SPEECH_VERSION, speech, SPEECH_SHA256,
                                          f"unzip -q {speech} -d /opt/speech && chmod +x /opt/speech/speech"))
            .run_commands(release_command("irodori-cpu", IRODORI_VERSION, irodori, IRODORI_SHA256,
                                          f"tar -xzf {irodori} --strip-components=1 -C /usr/local/bin "
                                          f"{irodori.removesuffix('.tar.gz')}/irodori-cpu"))
            .env({"LD_LIBRARY_PATH": "/opt/speech"})
            .add_local_python_source("comfy_split", copy=True))


def speech_text_fits(text):
    # The CLI preserves tags and applies speech-specific substitutions before NFKC.
    # Budget both forms per code point without changing the text it receives.
    size = 0
    for char in text:
        size += max(len(char.encode()), len(unicodedata.normalize("NFKC", char).encode()))
        # A combining diacritic can expand the previous character by up to three
        # bytes in Unicode 15 and 17 (e.g. U+01D5 + U+0323 goes from 4 to 7).
        if "\u0300" <= char <= "\u036f":
            size += 3
        if size > MAX_TEXT_BYTES:
            return False
    return True


def normalize_request(task, raw):
    if not isinstance(raw, dict):
        raise ValueError("Expected a voice request")
    args = {"task": task}
    if task == "transcribe_speech":
        device = "CPU"
    else:
        device = raw.get("device", "L4")
        devices = ("CPU", *music.GPUS) if task == "synthesize_speech" else music.GPUS
        if device not in devices:
            raise ValueError("Choose " + ", ".join(devices))
        args["device"] = device
    if task == "synthesize_speech":
        text, seconds = raw.get("text"), raw.get("duration")
        if not isinstance(text, str) or not speech_text_fits(text) or not text.strip() or "\0" in text:
            raise ValueError(f"Expected nonempty text within {MAX_TEXT_BYTES} UTF-8 bytes "
                             "(larger of original and NFKC per character, plus 3 per U+0300–U+036F mark)")
        if type(seconds) not in (float, int) or not 0.5 <= seconds <= 60:
            raise ValueError("duration must be 0.5 to 60 seconds")
        args.update(text=text, duration=seconds)
        inputs = ("voice_ref",)
    elif task == "transcribe_speech":
        inputs = ("filename",)
    elif task == "convert_voice":
        inputs = ("filename", "voice_ref")
    else:
        raise ValueError("Unknown voice task")
    for key in inputs:
        name = raw.get(key)
        try:
            valid = len(parts(name)) == 1 and name.lower().endswith(".wav")
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(f"Select an uploaded WAV for {key}")
        args[key] = name
    if "task" in raw or raw.keys() - args.keys():
        raise ValueError("Unsupported voice option")
    return args, device, f"{task} · {device}"


def package(args, root):
    if args["task"] == "synthesize_speech":
        model = "irodori_cpu" if args["device"] == "CPU" else "irodori_gpu"
    else:
        model = "haas" if args["task"] == "transcribe_speech" else "miocodec"
    path = require_existing_file(root, "voice/" + Path(WEIGHTS[model][1]).name, "voice model")
    with path.open("rb") as file:
        if file.read(4) != b"GGUF":
            raise ValueError("Invalid voice model")
    return path


def check_inputs(args):
    for key in ("filename", "voice_ref"):
        if key not in args:
            continue
        try:
            with regular(Path(storage.MOUNTS["input"]), args[key]) as fd, open(fd, "rb", closefd=False) as src:
                with wave.open(src) as wav:
                    if not wav.getframerate() or not wav.getnframes():
                        raise ValueError(f"Empty or invalid WAV for {key}")
                    seconds = wav.getnframes() / wav.getframerate()
                    if args["task"] == "transcribe_speech":
                        if seconds > 20:
                            raise ValueError("Split the recording into single utterances of at most 20 seconds each")
                    # MioCodec attends to the entire clip (~50 frames/s), with quadratic memory cost.
                    elif not 0.5 <= seconds <= 60:
                        raise ValueError(f"{key} must be a WAV of 0.5 to 60 seconds")
                    wav.setpos(wav.getnframes() - 1)
                    if len(wav.readframes(1)) != wav.getsampwidth() * wav.getnchannels():
                        raise ValueError("Truncated WAV")
        except (OSError, EOFError, wave.Error, RuntimeError) as exc:
            raise ValueError(f"Expected an available PCM WAV for {key}") from exc


def speaker_name(digest):
    # Both creation and idle cleanup key the file by WAV bytes, tool version and model.
    digest.update((IRODORI_VERSION + WEIGHTS["irodori_cpu"][3]).encode())
    return digest.hexdigest() + ".voice.gguf"


def speaker_ref_key(ref):
    # Keep the flat filename within the filesystem limit even for long WAV names.
    return hashlib.sha256(ref.encode()).hexdigest()


def speech_steps(args, ref, model, name, output):
    # Standalone scripts can write during idle cleanup. Never publish into a
    # directory that cleanup can recursively delete after observing it empty.
    speaker = storage.VOICES / f"{speaker_ref_key(ref.name)}-{name}"
    legacy = storage.VOICES / ref.name / name
    if legacy.is_file():
        speaker = legacy
    elif not speaker.is_file():
        storage.VOICES.mkdir(parents=True, exist_ok=True)
        pending = storage.VOICES / f".pending-{uuid4().hex}.voice.gguf"
        try:
            yield ["irodori-cpu", "voice", str(ref), str(pending), "--model", str(model)], 120
            pending.replace(speaker)
        finally:
            pending.unlink(missing_ok=True)
    yield ["irodori-cpu", "say", str(model), "--voice", str(speaker), "--text", args["text"],
           "--seconds", str(args["duration"]), "-o", str(output)], None


def command(args, root, output):
    model = package(args, root)
    inputs = Path(storage.MOUNTS["input"])
    if args["task"] == "transcribe_speech":
        source = require_existing_file(inputs, args["filename"], "source WAV")
        return ["/opt/speech/speech", "asr", str(model), "--device", "cpu", "--transcript-mode", "verbatim",
                "--timestamps", "--format", "json", str(source)]
    ref = require_existing_file(inputs, args["voice_ref"], "reference WAV")
    if args["device"] == "CPU":
        with ref.open("rb") as source:
            name = speaker_name(hashlib.file_digest(source, "sha256"))
        return speech_steps(args, ref, model, name, output)
    cmd = [music.CLI, "--model", str(model), "--backend", "cuda", "--voice-ref", str(ref),
           "--out-format", "pcm16", "--out", str(output)]
    if args["task"] == "convert_voice":
        source = require_existing_file(inputs, args["filename"], "source WAV")
        return cmd + ["--family", "miocodec", "--task", "vc", "--audio", str(source)]
    return cmd + ["--family", "irodori_tts_v5", "--task", "clon", "--language", "ja",
                  "--text", args["text"], "--request-option", f"duration_sec={args['duration']}"]


def inspect_output(output, args):
    waveform = music.waveform(output)
    return "audio", "audio/wav", {"waveform": waveform, "duration_seconds": waveform["duration"]}


def transcript(path):
    result = json.loads(path.read_text(encoding="utf-8"))
    if result.get("stop") != "complete" or result.get("untimed") or not isinstance(result.get("text"), str):
        raise ValueError("Incomplete transcription")
    for key in ("segments", "tokens"):
        rows = result.get(key)
        if not isinstance(rows, list) or (result["text"] and not rows):
            raise ValueError(f"Missing {key}")
        for row in rows:
            start, end = row["start"], row["end"]
            if not (isinstance(row["text"], str) and 0 <= start <= end and math.isfinite(end)):
                raise ValueError(f"Invalid {key} timestamps")
    return {key: result[key] for key in ("text", "segments", "tokens")}


async def voice_worker_cpu(spec):
    if spec["voice"]["task"] == "synthesize_speech":
        return await run_cli_worker(spec, "CPU", backend="voice", filename="voice.wav", command=command,
                                    inspect_output=inspect_output)
    return await run_cli_worker(spec, "CPU", backend="voice", filename="transcript.json", command=command,
                                read_stdout=transcript)
