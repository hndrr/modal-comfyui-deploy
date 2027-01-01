# Adapted from ACE-Music/ACE-Music-V1-Flash v0.4.4, acemusic/reference.py.
# Apache-2.0 (see LICENSE). Manual lyrics, ComfyUI AUDIO and explicit end times.
import numpy as np

SAMPLE_RATE = 48000
FRAME_RATE = 25
SAMPLES_PER_FRAME = SAMPLE_RATE // FRAME_RATE
SECONDS = 20
SHORTEST = 3
SILENCE_FRAMES = 26  # one second, in the pairs of frames the DiT works on
FADE = SAMPLE_RATE // 50
# Levels are measured every 10 ms. A pause is 0.3 s at least 25 dB below the loud passages.
HOP = SAMPLE_RATE // 100
PAUSE = 30
ROOM = 8  # for the last sound to die away
QUIET_DB = 25


def levels(audio) -> np.ndarray:
    count = len(audio) // HOP
    power = np.square(audio[: count * HOP], dtype=np.float32).reshape(count, -1).mean(axis=1)
    return 10 * np.log10(power + 1e-12)


def window(audio, kind: str, start: float | None = None) -> tuple[int, int]:
    """Return sample offsets for automatic or start-only reference selection."""
    if len(audio) < SHORTEST * SAMPLE_RATE:
        raise ValueError(f"A reference needs at least {SHORTEST} seconds of audio")
    level = levels(audio)
    active = level > max(np.percentile(level, 90) - QUIET_DB, -60)
    if not active.any():
        raise ValueError("No voice was found in this song" if kind == "voice" else "This song is silent")
    longest, shortest = SECONDS * 100, SHORTEST * 100
    total = np.concatenate([[0], np.cumsum(active)])
    first = None if start is None else round(start * 100)
    if first is not None and not 0 <= first <= len(level) - shortest:
        raise ValueError(f"The reference must start at least {SHORTEST} seconds before the end of the song")
    if kind == "style":
        begin = first or 0
        if first is None and len(level) > longest:
            # The loudest passage has the most of the arrangement in it.
            power = np.concatenate([[0], np.cumsum(10 ** (level / 10))])
            begin = int(np.argmax(power[longest:] - power[:-longest]))
        end = min(begin + longest, len(level))
    else:
        singing = np.flatnonzero(active)
        # The end of every sung passage: silence follows it, or the recording is over.
        ends = [i + 1 for i in singing if not active[i + 1 : i + 1 + PAUSE].any()]
        if first is not None:
            ends = [end for end in ends if first + shortest <= end <= first + longest]
            if not ends:
                raise ValueError("The singing does not pause within 20 seconds of this start. Choose another start")
        else:
            # Pad early phrases with trailing silence instead of losing them in a long recording.
            ends = [max(end, shortest) for end in ends]
        begins = [max(0, end + ROOM - longest) if first is None else first for end in ends]
        end, begin = max(zip(ends, begins), key=lambda span: total[span[0]] - total[span[1]])
        if total[end] - total[begin] < shortest // 2:
            raise ValueError("Too little singing was found for a voice reference")
        if first is None:
            # Start between two passages rather than inside a word, when that leaves enough.
            quiet = np.flatnonzero(~active[begin : end - 8 * 100]) if end - begin > 8 * 100 else []
            begin += int(quiet[0]) if len(quiet) else 0
        end = min(end + ROOM, len(level))
    begin_frame = begin * HOP // SAMPLES_PER_FRAME
    end_frame = min(
        -(-end * HOP // SAMPLES_PER_FRAME), begin_frame + SECONDS * FRAME_RATE, len(audio) // SAMPLES_PER_FRAME
    )
    # The DiT works on pairs of frames.
    end_frame -= (end_frame - begin_frame) % 2
    return begin_frame * SAMPLES_PER_FRAME, end_frame * SAMPLES_PER_FRAME


def clip(audio, begin: int, end: int) -> np.ndarray:
    """The passage with short fades and the silence that keeps it apart from the new song."""
    passage = np.array(audio[begin:end], dtype=np.float32)
    ramp = np.linspace(0, 1, FADE, dtype=np.float32)[:, None]
    passage[:FADE] *= ramp
    passage[-FADE:] *= ramp[::-1]
    return np.concatenate([passage, np.zeros((SILENCE_FRAMES * SAMPLES_PER_FRAME, 2), np.float32)])


def select(audio, kind, start, end):
    import torch
    import torchaudio

    if start != -1 and start < 0:
        raise ValueError(f"{kind}_start must be -1 (automatic) or non-negative")
    wave, rate = audio["waveform"], audio["sample_rate"]
    if wave.ndim != 3 or wave.shape[0] != 1 or wave.shape[1] not in (1, 2):
        raise ValueError(f"{kind}_audio must be one mono or stereo recording")
    wave = wave[0].detach().float().cpu()
    if end != -1:
        if not (0 <= start and SHORTEST <= round(end - start, 2) <= SECONDS and end <= wave.shape[-1] / rate):
            raise ValueError(f"Specify a {SHORTEST}–{SECONDS} second {kind} range within the recording")
        wave = wave[:, round(start * rate):round(end * rate)]
    if rate != SAMPLE_RATE:
        wave = torchaudio.functional.resample(wave, rate, SAMPLE_RATE)
    data = wave.expand(2, -1).T.numpy()
    if end == -1:
        begin, stop = window(data, kind, None if start == -1 else start)
    else:
        begin = 0
        stop = len(data) - len(data) % (2 * SAMPLES_PER_FRAME)
    selected = clip(data, begin, stop)
    if not np.isfinite(selected).all() or np.abs(selected).max() < 1e-3:
        raise ValueError(f"Invalid or silent {kind} recording")
    # Report source times after frame alignment, excluding the appended silence.
    offset = 0 if end == -1 else start
    return torch.from_numpy(selected.T.copy()), offset + begin / SAMPLE_RATE, offset + stop / SAMPLE_RATE
