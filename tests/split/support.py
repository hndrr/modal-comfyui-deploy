"""Small Modal doubles; assertions stay in the tests that use them."""
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock


def remote_mock(result=None, **kwargs):
    return SimpleNamespace(aio=AsyncMock(return_value=result, **kwargs))


def volume_mocks(*names):
    return {
        name: SimpleNamespace(commit=remote_mock(), reload=remote_mock())
        for name in names or ("input", "output", "data", "models", "environment")
    }


def speaker(architecture=b"irodori-tts-voice", source=b"references", tensor=b"latent"):
    """A small GGUF fixture with the metadata and tensor layout of irodori-cpu."""
    def string(value):
        return struct.pack("<Q", len(value)) + value

    header = struct.pack("<4sIQQ", b"GGUF", 3, 1, 8 if source == b"references" else 4)
    for k, v in [(b"general.architecture", architecture), (b"irodori-tts-voice.source", source),
                 (b"irodori-tts-voice.codec_sha256", b"0"*64)]:
        header += string(k) + struct.pack("<I", 8) + string(v)
    header += string(b"speech.layout") + struct.pack("<II", 4, 2)
    if source == b"references":
        header += string(b"irodori-tts-voice.references.seconds") + struct.pack("<IIQf", 9, 6, 1, 1.0)
        header += string(b"irodori-tts-voice.references.sample_rates") + struct.pack("<IIQi", 9, 5, 1, 48000)
        header += string(b"irodori-tts-voice.normalized") + struct.pack("<I?", 7, True)
        header += string(b"irodori-tts-voice.lufs") + struct.pack("<If", 6, -16)
    header += string(tensor) + struct.pack("<IQQIQ", 2, 32, 24, 0, 0)
    return header + bytes(-len(header) % 32 + 32 * 24 * 4)
