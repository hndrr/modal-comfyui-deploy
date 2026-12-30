"""Speech and voice conversion with the dedicated audio workers."""

from pathlib import Path
import unicodedata
import wave

from comfy_split import music, storage
from comfy_split.dedicated import require_existing_file
from comfy_split.media_server import parts, regular

NODE = "SplitVoice"
# Irodori adds one BOS to at most one token per UTF-8 byte (1024 tokens total).
MAX_TEXT_BYTES = 1000
ROUTES = {"/_remote_mcp/speech": "synthesize_speech", "/_remote_mcp/voice_conversion": "convert_voice"}
_AUDIO_REPO = "audio-cpp/audio.cpp-gguf"
_AUDIO_REVISION = "0dc9c9307387635eb7731ae879671026c6994824"
WEIGHTS = {
    "irodori_gpu": (_AUDIO_REPO, "Irodori-TTS-v5-Small-GGUF/irodori-tts-v5-small-mf-q8_0.gguf",
                    _AUDIO_REVISION, "cd071c3effd11d65e2742a1de7843d78813ee62701d7e359b7924d6ed0022764"),
    "miocodec": (_AUDIO_REPO, "MioCodec-25Hz-44.1kHz-v2-GGUF/miocodec-25hz-44khz-v2-q8_0.gguf",
                 _AUDIO_REVISION, "f785604da457327caf26e4f0fc14bd4b8aac20116d6612e9076a386071f3a05b"),
}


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
    device = raw.get("device", "L4")
    if device not in music.GPUS:
        raise ValueError("Choose L4 or L40S")
    args = {"task": task, "device": device}
    if task == "synthesize_speech":
        text, seconds = raw.get("text"), raw.get("duration")
        if not isinstance(text, str) or not speech_text_fits(text) or not text.strip() or "\0" in text:
            raise ValueError(f"Expected nonempty text within {MAX_TEXT_BYTES} UTF-8 bytes "
                             "(larger of original and NFKC per character, plus 3 per U+0300–U+036F mark)")
        if type(seconds) not in (float, int) or not 0.5 <= seconds <= 60:
            raise ValueError("duration must be 0.5 to 60 seconds")
        args.update(text=text, duration=seconds)
        inputs = ("voice_ref",)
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
    model = "miocodec" if args["task"] == "convert_voice" else "irodori_gpu"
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
                    # MioCodec attends to the entire clip (~50 frames/s), with quadratic memory cost.
                    if not wav.getframerate() or not 0.5 <= wav.getnframes() / wav.getframerate() <= 60:
                        raise ValueError(f"{key} must be a WAV of 0.5 to 60 seconds")
                    wav.setpos(wav.getnframes() - 1)
                    if len(wav.readframes(1)) != wav.getsampwidth() * wav.getnchannels():
                        raise ValueError("Truncated WAV")
        except (OSError, EOFError, wave.Error, RuntimeError) as exc:
            raise ValueError(f"Expected an available PCM WAV for {key}") from exc


def command(args, root, output):
    model = package(args, root)
    inputs = Path(storage.MOUNTS["input"])
    ref = require_existing_file(inputs, args["voice_ref"], "reference WAV")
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
