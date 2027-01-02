"""Speech and voice conversion with the dedicated audio workers."""

import asyncio
from bisect import bisect_left
from contextlib import nullcontext
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
import unicodedata
from uuid import uuid4
import wave

from comfy_split import music, stems, storage
from comfy_split.dedicated import require_existing_file, run_cli_worker
from comfy_split.media_server import parts, regular
from comfy_split.voice_file import VOICE_SUFFIX, validate_voice

NODE = "SplitVoice"
# Irodori adds one BOS to at most one token per UTF-8 byte (1024 tokens total).
MAX_TEXT_BYTES = 1000
ROUTES = {"/_remote_mcp/speech": "synthesize_speech", "/_remote_mcp/voice_conversion": "convert_voice",
          "/_remote_mcp/transcription": "transcribe_speech", "/_remote_mcp/speaker": "create_speaker"}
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


SPEECH_VERSION = "v0.21.0"
SPEECH_SHA256 = "a73615c7219e5926743d4eea4336ddf067781f3aa94a6595168451b4c0f8c691"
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
    if task in ("transcribe_speech", "create_speaker"):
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
        inputs = ("voice_ref",) if "voice_ref" in raw else ()
    elif task == "create_speaker":
        inputs = ("voice_ref",)
    elif task == "transcribe_speech":
        inputs = ("filename",)
    elif task == "convert_voice":
        inputs = ("filename", "voice_ref")
    else:
        raise ValueError("Unknown voice task")
    formats = stems.DEMUXERS if task == "convert_voice" else (".wav",)
    for key in inputs:
        name = raw.get(key)
        try:
            speaker = task == "synthesize_speech" and device == "CPU"
            valid = len(parts(name)) == 1 and (
                Path(name).suffix.lower() in formats or (speaker and name.lower().endswith(VOICE_SUFFIX))
            )
        except ValueError:
            valid = False
        if not valid:
            if isinstance(name, str) and name.lower().endswith(VOICE_SUFFIX):
                raise ValueError(f"Select a .voice.gguf only for Irodori-TTS CPU voice_ref ({key})")
            raise ValueError(f"Select an uploaded audio file for {key} ({', '.join(formats)})")
        args[key] = name
    if "task" in raw or raw.keys() - args.keys():
        raise ValueError("Unsupported voice option")
    return args, device, f"{task} · {device}"


def package(args, root):
    if args["task"] == "create_speaker":
        model = "irodori_cpu"
    elif args["task"] == "synthesize_speech":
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
                if args[key].lower().endswith(VOICE_SUFFIX):
                    validate_voice(src)
                    continue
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
            kind = "Irodori .voice.gguf" if args[key].lower().endswith(VOICE_SUFFIX) else "PCM WAV"
            raise ValueError(f"Expected an available {kind} for {key}") from exc


async def prepare_inputs(args, output_volume, output_lock=None):
    """Keep original filenames in the public prompt and stage decoded audio privately."""
    if args["task"] != "convert_voice":
        await asyncio.to_thread(check_inputs, args)
        return args
    prepared = args.copy()
    staged = {}
    with tempfile.TemporaryDirectory() as folder:
        for key in ("filename", "voice_ref"):
            if args[key].lower().endswith(".wav"):
                continue
            local = Path(folder) / (uuid4().hex + ".wav")
            try:
                # Decode one extra frame to distinguish exactly 60 seconds from an overlong clip.
                frames = await asyncio.to_thread(stems.convert, Path(storage.MOUNTS["input"]), prepared.pop(key),
                                                 local, max_frames=60 * 44100 + 1)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from exc
            if not 0.5 <= frames / 44100 <= 60:
                raise ValueError(f"{key} must be 0.5 to 60 seconds")
            staged[key] = local.name
        await asyncio.to_thread(check_inputs, prepared)
        if staged:
            async with output_lock or nullcontext():
                root = storage.TEMP_ARCHIVE / "voice"
                root.mkdir(parents=True, exist_ok=True)
                for name in staged.values():
                    await asyncio.to_thread(shutil.copyfile, Path(folder) / name, root / name)
                await output_volume.commit.aio()
            prepared["staged"] = staged
    return prepared


def speaker_name(digest):
    # Both creation and idle cleanup key the file by WAV bytes, tool version and model.
    digest.update((IRODORI_VERSION + WEIGHTS["irodori_cpu"][3]).encode())
    return digest.hexdigest() + ".voice.gguf"


def speaker_ref_key(ref):
    # Keep the flat filename within the filesystem limit even for long WAV names.
    return hashlib.sha256(ref.encode()).hexdigest()


def encode_speaker(ref, model, output):
    yield ["irodori-cpu", "voice", str(ref), str(output), "--model", str(model)], 120


def publish_speaker(output):
    # A user-created speaker is an independent input. It must survive cleanup
    # of the temporary speakers tied to the presence of the original WAV.
    with output.open("rb") as src:
        validate_voice(src)
        src.seek(0)
        digest = hashlib.file_digest(src, "sha256").hexdigest()
    root = Path(storage.MOUNTS["input"])
    name = f"mcp-{digest}{VOICE_SUFFIX}"
    target = root / name
    if target.is_symlink():
        raise ValueError("Conflicting speaker filename")
    if target.exists():
        with regular(root, name) as fd, open(fd, "rb", closefd=False) as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                raise ValueError("Conflicting speaker filename")
    else:
        pending = root / f".pending-{uuid4().hex}{VOICE_SUFFIX}"
        try:
            with output.open("rb") as src, pending.open("xb") as dest:
                shutil.copyfileobj(src, dest)
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)
    return {"speaker_file": name}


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
            yield from encode_speaker(ref, model, pending)
            pending.replace(speaker)
        finally:
            pending.unlink(missing_ok=True)
    yield cpu_say(args, model, speaker, output), None


def cpu_say(args, model, speaker, output):
    return ["irodori-cpu", "say", str(model), "--voice", str(speaker), "--text", args["text"],
            "--seconds", str(args["duration"]), "-o", str(output)]


_STRAIGHT_QUOTES = "\"'＂＇"


def _speech_particle(text, i):
    return (text.startswith(("と", "って"), i)
            and not text.startswith(("とても", "ところ", "とにかく", "とりあえず", "とうとう"), i))


def _opens_quote(text, start, i):
    # Only decide at a potential cut. An apostrophe or unit in the body
    # must not toggle the interpretation of every subsequent quote.
    quote = text[i]
    if i + 1 == len(text) or text[i + 1] == quote:
        return False
    if text[i - 1] == quote:
        return True

    if text[start] == quote and text.count(quote, start, i) == 1:
        return False

    # Prefer an explicit end of a quotation to whitespace, which can
    # also occur just inside the quotes.
    def closing_hint(j):
        if j + 1 == len(text) or text[j + 1] == quote or _speech_particle(text, j + 1):
            return 2
        return 1 if text[j + 1].isspace() else 0

    following = text.find(quote, i + 1)
    if following >= 0 and text[:following].rstrip().endswith(tuple("。！？!?")):
        here, there = closing_hint(i), closing_hint(following)
        if here != there:
            return here < there

    # In a tie keep ambiguous apostrophes with the preceding sentence
    # and retain the original double-quote convention.
    if text[i + 1].isspace():
        return False
    if text[i - 1].isspace() and text.count(quote, start, i) % 2 == 0:
        return following >= 0 or quote == '"'
    if quote != '"':
        # A Latin apostrophe (including accented and fullwidth text) is
        # not evidence that a quotation has already started.
        return following >= 0 and all(
            quote in "'＇" and j > 0 and "LATIN" in unicodedata.name(text[j - 1], "")
            for j, char in enumerate(text[:i]) if char == quote
        )
    # A possible inch mark (27") makes the count on the left unreliable.
    if re.search(r'\d"', text[:i]):
        return text.count(quote, i) % 2 == 0
    return text.count(quote, 0, i) % 2 == 0


def _initial_sentence_ends(text):
    start = 0
    for match in re.finditer(r"[。！？!?]+", text):
        if not any(c.isalnum() for c in text[start:match.start()]):
            continue
        # Keep trailing punctuation, symbols and whitespace, but leave opening
        # brackets and quotation marks with the next sentence.
        end = match.end()
        while end < len(text) and not text[end].isalnum() and unicodedata.category(text[end]) not in ("Ps", "Pi"):
            if text[end] in _STRAIGHT_QUOTES and _opens_quote(text, start, end):
                break
            end += 1
        if not any(c.isalnum() for c in text[end:]):
            break
        # Keep a leading decimal point and any adjacent signs or currency
        # symbols with the number. Only normalize for classification.
        if text[end].isdecimal():
            if text[end - 1] in ".．":
                end -= 1
            while end > match.end():
                char = text[end - 1]
                sign = unicodedata.normalize("NFKC", char) in {"+", "-", "−", "±", "∓"}
                if not sign and unicodedata.category(char) != "Sc":
                    break
                end -= 1
        # An attached word can continue a quotation or contain ASCII punctuation.
        last = text[end - 1]
        if text[end].isalnum() and (last in "!?" or unicodedata.category(last) in ("Pe", "Pf")):
            continue
        if (last in '！？' or last in _STRAIGHT_QUOTES) and _speech_particle(text, end):
            continue
        yield end
        start = end


def _sentence_ends(text):
    """Repair a misplaced opening mark only if it removes an unmatched quote."""
    cuts = [0, *_initial_sentence_ends(text), len(text)]
    candidates = {text[end - 1] for end in cuts[1:-1]
                  if text[end - 1] in _STRAIGHT_QUOTES and text[end - 2] in "。！？!?"}
    if not candidates:
        return cuts[1:-1]

    def latin(i):
        return 0 <= i < len(text) and "LATIN" in unicodedata.name(text[i], "")

    def cased_letter(i):
        # Japanese letters can surround a quotation, as in 彼は'はい'と言った.
        return 0 <= i < len(text) and unicodedata.category(text[i]) in ("Lu", "Ll", "Lt")

    decades = {m.start() for m in re.finditer(r"['＇]\d{2}[sSＳｓ年]", text)}
    standalone_n = {m.start() for m in re.finditer(r"(?<=\s)['＇][nNｎＮ](?=\s)", text)}

    # Index the marks once. A unit or abbreviation (?) can also be a quote.
    # A word-final apostrophe (a) can close a quote but cannot open one.
    marks = {q: [] for q in candidates}
    for match in re.finditer(rf"(?<=\s)['＇]\w['＇](?=\s)|([{_STRAIGHT_QUOTES}])\s*", text):
        i, q = match.start(), match[1]
        # Skip both marks in rock 'n' roll, and contractions like don't.
        if q not in marks or (q in "'＇" and latin(i - 1) and latin(i + 1)):
            continue
        role = q
        if i and text[i - 1].isdecimal():
            # A4 is an identifier. A number in レベル5 or 27" can end a
            # quote or denote a measurement, regardless of the preceding script.
            j = i - 1
            while j and text[j - 1].isdecimal():
                j -= 1
            if not latin(j - 1):
                role = "?"
        elif q in "'＇" and latin(i - 1) and (latin(match.end()) or text.startswith("の", i + 1)):
            role = "a"
        elif i in decades or i in standalone_n or (q in "'＇" and cased_letter(i - 1) and cased_letter(i + 1)):
            # Keep both readings for possible apostrophes in п'ять or rock 'n roll.
            role = "?"
        marks[q].append((i, role))

    for q, entries in marks.items():
        positions, roles = zip(*entries)
        roles = "".join(roles)

        def unmatched(start, stop):
            # Leading possessives have no opener to close. Elsewhere even
            # one optional mark permits both parities, so keep both readings.
            span = roles[bisect_left(positions, start):bisect_left(positions, stop)].lstrip("a")
            # A mark separated from its digits cannot abbreviate a decade.
            if stop - 1 in decades and text[stop - 1] == q:
                span = span[:-1] + q
            if "?" in span or "a" in span:
                return None
            return len(span) % 2 == 1

        proposed = cuts.copy()
        for j, end in enumerate(cuts[1:-1], 1):
            i = end - 1
            if text[i] != q or text[i - 1] not in "。！？!?":
                continue
            if text[end] == q and end not in decades:
                continue
            # Check the whole prefix and suffix to allow multi-sentence quotes.
            # A cut followed by an unclosed quote is not evidence of a closer.
            left, right = unmatched(0, i), unmatched(end, len(text))
            if left:
                continue
            if left is False and (i in decades or end in decades or right or unmatched(end, cuts[j + 1])):
                proposed[j] = i
            elif right:
                following = text.find(q, end)
                at_cut = text[:following].rstrip().endswith(tuple("。！？!?"))
                if not at_cut or following + 1 == len(text) or _speech_particle(text, following + 1):
                    proposed[j] = i

        # Moving consecutive openers together can fix two outer sentences
        # while leaving a middle one paired. Keep the original cuts on ties.
        def errors(points):
            return sum(unmatched(a, b) is True for a, b in zip(points, points[1:]))

        if proposed != cuts and errors(proposed) < errors(cuts):
            cuts = proposed
    return cuts[1:-1]


def gpu_speech_steps(cmd, text, duration, output):
    # audio.cpp applies duration_sec to *each* chunk. Divide the total at sentence
    # boundaries instead, keeping annotations and short utterances in one pass.
    cuts = [0]
    if duration > 20 and "[" not in text and "<" not in text:
        ends = _sentence_ends(text)
        count = math.ceil(duration / 15)
        for i in range(1, count):
            target = len(text) * i / count
            end = min(ends, key=lambda n: abs(n - target), default=0)
            if min(end - cuts[-1], len(text) - end) * duration >= len(text) * 0.5:
                cuts.append(end)

    def render(path, line, seconds):
        return [*cmd, "--out", str(path), "--text", line, "--request-option", f"duration_sec={seconds}"]

    if len(cuts) == 1:
        return render(output, text, duration)
    cuts.append(len(text))

    def synthesize():
        with wave.open(str(output), "wb") as joined:
            joined.setparams((1, 2, 48000, 0, "NONE", ""))
            total, elapsed = Decimal(str(duration)), Decimal(0)
            for index, (left, right) in enumerate(zip(cuts, cuts[1:])):
                part = output.with_name(f"sentence-{index}.wav")
                # Round only internal boundaries so the last part keeps the exact remainder.
                end = total if right == len(text) else round(total * right / len(text), 3)
                yield render(part, text[left:right], end - elapsed), None
                elapsed = end
                with wave.open(str(part), "rb") as wav:
                    if wav.getparams()[:3] != joined.getparams()[:3]:
                        raise ValueError("Inconsistent speech WAV format")
                    data = wav.readframes(wav.getnframes())
                    if not data or len(data) != wav.getnframes() * wav.getsampwidth() * wav.getnchannels():
                        raise ValueError("Incomplete speech WAV")
                    joined.writeframesraw(data)
    return synthesize()


def command(args, root, output):
    model = package(args, root)

    def audio(key):
        if key in args.get("staged", {}):
            return require_existing_file(storage.TEMP_ARCHIVE / "voice", args["staged"][key], key)
        return require_existing_file(Path(storage.MOUNTS["input"]), args[key], key)

    if args["task"] == "create_speaker":
        return encode_speaker(audio("voice_ref"), model, output)
    if args["task"] == "transcribe_speech":
        source = audio("filename")
        return ["/opt/speech/speech", "asr", str(model), "--device", "cpu", "--transcript-mode", "verbatim",
                "--timestamps", "--format", "json", str(source)]
    ref = None if args["task"] == "synthesize_speech" and "voice_ref" not in args else audio("voice_ref")
    if args["device"] == "CPU":
        if ref is None:
            return cpu_say(args, model, "none", output)
        if ref.name.lower().endswith(VOICE_SUFFIX):
            return cpu_say(args, model, ref, output)
        with ref.open("rb") as source:
            name = speaker_name(hashlib.file_digest(source, "sha256"))
        return speech_steps(args, ref, model, name, output)
    cmd = [music.CLI, "--model", str(model), "--backend", "cuda", "--out-format", "pcm16"]
    if ref is not None:
        cmd += ["--voice-ref", str(ref)]
    if args["task"] == "convert_voice":
        source = audio("filename")
        return cmd + ["--family", "miocodec", "--task", "vc", "--audio", str(source), "--out", str(output)]
    cmd += ["--family", "irodori_tts_v5", "--task", "clon" if ref else "tts", "--language", "ja"]
    return gpu_speech_steps(cmd, args["text"], args["duration"], output)


def inspect_output(output, args):
    waveform = music.waveform(output)
    model = "MioCodec v2" if args["task"] == "convert_voice" else "Irodori-TTS v5 Small MF"
    return "audio", "audio/wav", {"waveform": waveform, "duration_seconds": waveform["duration"], "model": model}


def speech_onsets(filename):
    # Haas reports token emission times. Look for acoustic starts after pauses
    # in 10 ms windows, using the most significant byte of each PCM sample.
    onsets = []
    with wave.open(str(Path(storage.MOUNTS["input"]) / filename), "rb") as wav:
        rate, width = wav.getframerate(), wav.getsampwidth()
        pause = round(rate * 0.12)
        quiet = pause
        zero = 0 if width > 1 else 128
        while wav.tell() < wav.getnframes():
            start = wav.tell()
            pcm = wav.readframes(max(1, rate // 100))
            if not pcm:
                raise ValueError("Truncated speech WAV")
            samples = memoryview(pcm).cast("b" if width > 1 else "B")[width - 1::width]
            if max(samples) - zero < 2 and zero - min(samples) <= 2:
                quiet += wav.tell() - start
            else:
                if quiet >= pause:
                    onsets.append(round(start / rate, 3))
                quiet = 0
    return onsets


def transcript(path, filename):
    result = json.loads(path.read_text(encoding="utf-8"))
    if result.get("stop") != "complete" or result.get("untimed") or not isinstance(result.get("text"), str):
        raise ValueError("Incomplete transcription")
    onsets = speech_onsets(filename) if result["text"] else []
    for key in ("segments", "tokens"):
        rows = result.get(key)
        if not isinstance(rows, list) or (result["text"] and not rows):
            raise ValueError(f"Missing {key}")
        previous = 0
        for row in rows:
            start, end = row["start"], row["end"]
            if not (isinstance(row["text"], str) and 0 <= start <= end and math.isfinite(end)):
                raise ValueError(f"Invalid {key} timestamps")
            # Preserve ends and ordering. Do not shift continuous speech by a
            # fixed delay or cross the preceding token to reach a pause.
            if row["text"]:
                earliest = max(previous, start - 0.5)
                row["start"] = next((t for t in reversed(onsets) if earliest <= t <= start), start)
            previous = end
    return {key: result[key] for key in ("text", "segments", "tokens")}


async def voice_worker_cpu(spec):
    if spec["voice"]["task"] == "create_speaker":
        return await run_cli_worker(spec, "CPU", backend="voice", filename="speaker.voice.gguf",
                                    command=command, publish_input=publish_speaker)
    if spec["voice"]["task"] == "synthesize_speech":
        return await run_cli_worker(spec, "CPU", backend="voice", filename="voice.wav", command=command,
                                    inspect_output=inspect_output)
    return await run_cli_worker(spec, "CPU", backend="voice", filename="transcript.json", command=command,
                                read_stdout=lambda path: transcript(path, spec["voice"]["filename"]))
