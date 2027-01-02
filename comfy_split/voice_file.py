"""Validation shared by the upload gateway and the dependency-free voice worker."""

import os
import struct

VOICE_SUFFIX = ".voice.gguf"
MAX_VOICE = 8 * 1024**2


def validate_voice(src):
    """Only the single F32 tensor of an Irodori speaker, never a model GGUF."""
    error = "Invalid Irodori-TTS .voice.gguf speaker file"
    size = os.fstat(src.fileno()).st_size
    if not 0 < size <= MAX_VOICE:
        raise ValueError("Irodori .voice.gguf must be at most 8 MiB")

    def read(n):
        if n > size or len(data := src.read(n)) != n:
            raise ValueError(error)
        return data

    def number(n):
        return int.from_bytes(read(n), "little")

    def string():
        return read(number(8))

    magic, version, tensors, count = struct.unpack("<4sIQQ", read(24))
    if (magic, version, tensors) != (b"GGUF", 3, 1) or count > 64:
        raise ValueError(error)
    # The v0.2.1 writer emits strings, uint32, float32, bool and numeric arrays.
    metadata = {}
    for _ in range(count):
        key, kind = string(), number(4)
        if key in metadata:
            raise ValueError(error)
        if kind == 8:
            value = string()
        elif kind == 4:
            value = number(4)
        elif kind in (6, 7):
            read(1 if kind == 7 else 4)
            value = None
        elif kind == 9 and number(4) in (5, 6):
            # A numeric array must never be interpreted as a string field.
            read(4 * number(8))
            value = None
        else:
            raise ValueError(error)
        metadata[key] = value
    source = metadata.get(b"irodori-tts-voice.source")
    codec = metadata.get(b"irodori-tts-voice.codec_sha256")
    if (metadata.get(b"general.architecture") != b"irodori-tts-voice"
            or metadata.get(b"general.alignment", 32) != 32
            or not isinstance(codec, bytes) or not codec
            or source not in (b"references", b"embedding")
            or string() != (b"speaker" if source == b"embedding" else b"latent")):
        raise ValueError(error)
    dims, width, frames, dtype, offset = struct.unpack("<IQQIQ", read(32))
    end = (src.tell() + 31) // 32 * 32 + width * frames * 4
    if dims != 2 or not width or not frames or dtype or offset or size not in (end, (end + 31) // 32 * 32):
        raise ValueError(error)
