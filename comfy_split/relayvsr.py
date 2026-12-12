"""RelayVSR X2 inference via Tela's native RGB API on L40S."""
import ctypes as ct
from itertools import islice
from pathlib import Path

from comfy_split.release import TELA_REPO, TELA_TARBALL

# Pin the tested upscaler independently of H3's deployment-time version selection.
TELA_TAG = "v0.5.19"
TELA_SHA256 = "7fd1f117f3f619058e6d86b8c389a71c56271dc58f3aa4a9870f97fe5a597e65"
MODEL_REPO = "Comfy-Org/RelayVSR"
MODEL_REV = "202c35eb0a5bb64b7017d5a09ea9acea87b7a081"
MODEL_FILES = ("diffusion_models/relayvsr_x2_lightx2v_int8_convrot.safetensors",
               "vae/relayvsr_flash_vae_x2_fp32.safetensors")
INTERVAL = 15


def image():
    import modal

    url = f"https://github.com/{TELA_REPO}/releases/download/{TELA_TAG}/{TELA_TARBALL}"
    weights = f"https://huggingface.co/{MODEL_REPO}/resolve/{MODEL_REV}"
    return (modal.Image.debian_slim(python_version="3.12")
            .apt_install("curl", "ca-certificates", "ffmpeg", "gcc", "libc6-dev")
            .run_commands(f"curl -fsSL --retry 3 {url} -o /tmp/tela.tgz",
                          f"echo '{TELA_SHA256}  /tmp/tela.tgz' | sha256sum --check -",
                          "mkdir -p /opt/tela && tar -xzf /tmp/tela.tgz -C /opt/tela && rm /tmp/tela.tgz",
                          "mkdir -p /opt/models/diffusion_models /opt/models/vae", *(
                              f"curl -fsSL --retry 3 {weights}/{name} -o /opt/models/{name}" for name in MODEL_FILES))
            .pip_install("av==15.1.0", "numpy")
            .add_local_file(Path(__file__).with_suffix(".c"), "/tmp/relayvsr.c", copy=True)
            .run_commands("gcc -shared -fPIC -O2 /tmp/relayvsr.c -I/opt/tela/include "
                          "-L/opt/tela/lib -Wl,-rpath,/opt/tela/lib -lh3 -o /opt/relayvsr.so")
            .add_local_python_source("comfy_split", copy=True))


def frames(padded, width, height):
    import av
    import numpy as np

    if max(width, height) > 16384:
        raise ValueError("RelayVSR output dimensions must each be at most 16384 pixels.")
    # Limit each RGB output to 1 GiB. End on a shared keyframe whenever one interval fits.
    window = 1024**3 // (width * height * 3)
    if window < 2:
        raise ValueError("RelayVSR cannot fit two output frames at this resolution.")
    if window > INTERVAL:
        window -= (window - 1) % INTERVAL

    lib = ct.CDLL("/opt/relayvsr.so")
    lib.h3_open.argtypes = [ct.POINTER(ct.c_char_p), ct.c_int]
    lib.h3_open.restype = ct.c_void_p
    lib.h3_close.argtypes = [ct.c_void_p]
    lib.h3_close.restype = None
    lib.h3_error.argtypes = [ct.c_void_p]
    lib.h3_error.restype = ct.c_char_p
    lib.relayvsr_render.argtypes = [ct.c_void_p, np.ctypeslib.ndpointer(np.uint8, ndim=4, flags="C_CONTIGUOUS"),
                                  ct.c_int, ct.c_int, ct.c_int]
    lib.relayvsr_render.restype = ct.POINTER(ct.c_uint8)
    spec = f"upscaler=/opt/models/{MODEL_FILES[0]}:x2:vae=/opt/models/{MODEL_FILES[1]}:interval={INTERVAL}:seed=42"
    engine = lib.h3_open((ct.c_char_p * 2)(b"models=/opt/models", spec.encode()), 2)
    if not engine:
        raise RuntimeError(lib.h3_error(None).decode())
    try:
        with av.open(str(padded)) as source:
            decoded = (frame.to_ndarray(format="rgb24") for frame in source.decode(video=0))
            overlap = []
            while batch := list(islice(decoded, window - len(overlap))):
                rgb = np.stack(overlap + batch)
                count, h, w, _ = rgb.shape
                pixels = lib.relayvsr_render(engine, rgb, count, h, w)
                if not pixels:
                    raise RuntimeError(lib.h3_error(engine).decode() or "Unexpected RelayVSR output dimensions or frame count")
                output = np.ctypeslib.as_array(pixels, shape=(count, h * 2, w * 2, 3))
                for frame in output[len(overlap):]:
                    yield av.VideoFrame.from_ndarray(frame, format="rgb24")
                overlap = batch[-1:]
    finally:
        lib.h3_close(engine)


async def relayvsr_worker(spec):
    from comfy_split.flashvsr import run_worker

    return await run_worker(spec, "relayvsr")
