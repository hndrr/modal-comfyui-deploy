"""SeedVR2 3B INT8 inference with the CUDA build of stable-diffusion.cpp."""
import subprocess
import tempfile
from itertools import islice
from pathlib import Path

ENGINE_REV = "682da3a5331d58b9b2a42e5374cfef77227441b7"
ENGINE_REPO = "leejet/stable-diffusion.cpp"
MODEL_REPO = "Comfy-Org/SeedVR2"
MODEL_REV = "a31b4bb015e3c4c5e0f518cfbe071c808e3929ce"
MODEL_FILES = ("diffusion_models/seedvr2_3b_int8_convrot.safetensors", "vae/seedvr2_ema_vae_fp16.safetensors")
SCRIPT = Path("/opt/sd/docs/dgl/seedvr2/seedvr2-3b-video-upscale.dgl")


def build_engine(cuda_arch):
    subprocess.run(["cmake", "-S", "/opt/sd", "-B", "/opt/sd/build", "-G", "Ninja", "-DSD_CUDA=ON",
                    f"-DCMAKE_CUDA_ARCHITECTURES={cuda_arch}", "-DGGML_NATIVE=OFF", "-DSD_OPENSSL=OFF",
                    "-DSD_WEBM=OFF", "-DSD_WEBP=OFF", "-DCMAKE_BUILD_TYPE=Release"], check=True)
    subprocess.run(["cmake", "--build", "/opt/sd/build", "--target", "sd-cli", "-j", "12"], check=True)


def image(model_repo=MODEL_REPO, model_rev=MODEL_REV, model_files=MODEL_FILES, *, cuda_arch="89"):
    import modal

    weights = f"https://huggingface.co/{model_repo}/resolve/{model_rev}"
    return (modal.Image.from_registry("nvidia/cuda:12.8.1-devel-ubuntu24.04", add_python="3.12")
            .apt_install("ca-certificates", "curl", "git", "cmake", "ninja-build", "build-essential", "ffmpeg")
            .run_commands("git init /opt/sd && cd /opt/sd && git fetch --depth=1 "
                          f"https://github.com/{ENGINE_REPO}.git {ENGINE_REV} && git checkout FETCH_HEAD",
                          "cd /opt/sd && git submodule update --init --depth=1 ggml thirdparty/cutlass")
            .run_function(build_engine, args=(cuda_arch,), cpu=16, memory=65536, timeout=1800)
            .run_commands("mkdir -p /opt/models/diffusion_models /opt/models/vae", *(
                f"curl -fsSL --retry 3 {weights}/{name} -o /opt/models/{name}" for name in model_files))
            .pip_install("av==15.1.0", "numpy", "Pillow")
            .add_local_python_source("comfy_split", copy=True))


def frames(padded, width, height):
    """Yield restored frames in order, keeping each DGL tensor below its 256 MiB limit."""
    import av

    rgb_bytes = width * height * 3
    limit = 256 * 1024**2
    if rgb_bytes * 4 > limit:
        raise ValueError("SeedVR2 cannot fit one output frame at this resolution. Select FlashVSR+.")
    # The causal VAE accepts 4n+1 frames. Float RGB limits a window, uint8 RGB limits the joined batch.
    window = next(n for n in (9, 5, 1) if n * rgb_bytes * 4 <= limit)
    batch_size = max(1, ((limit - 1024**2) // rgb_bytes) // window) * window
    script = SCRIPT.read_text().replace("../models/", "/opt/models/").replace("window_size = 1", f"window_size = {window}")
    # Bound VAE working memory for HD output on L40S. Small clips use the benchmark configuration.
    if width * height > 1024 * 512:
        script = script.replace("vae_encode(vae, pixels,", "vae_encode(vae, pixels, tiling = tiling(),").replace(
            'latent), dtype = "f32"', 'latent), tiling = tiling(), dtype = "f32"')
    with av.open(str(padded)) as source:
        decoded = source.decode(video=0)
        while True:
            with tempfile.TemporaryDirectory(dir=padded.parent) as tmp:
                directory = Path(tmp)
                inputs = directory / "frames"
                inputs.mkdir()
                count = 0
                for count, frame in enumerate(islice(decoded, batch_size), start=1):
                    frame.to_image().save(inputs / f"{count:08d}.png", compress_level=1)
                if not count:
                    return
                (directory / "seed.dgl").write_text(script)
                subprocess.run(["/opt/sd/build/bin/sd-cli", "-M", "dgl", "--script", "seed.dgl", "-t", "8"],
                               cwd=directory, check=True)
                with av.open(str(directory / "restored.avi")) as restored:
                    yield from restored.decode(video=0)


async def seedvr2_worker(spec):
    from comfy_split.flashvsr import run_worker

    return await run_worker(spec, "seedvr2")
