"""RelayVSR X2 inference with the CUDA sd-cli build for RTX PRO 6000."""
import subprocess
import tempfile
from itertools import islice
from pathlib import Path

from comfy_split import seedvr2

MODEL_REPO = "Comfy-Org/RelayVSR"
MODEL_REV = "202c35eb0a5bb64b7017d5a09ea9acea87b7a081"
MODEL_FILES = ("diffusion_models/relayvsr_x2_lightx2v_int8_convrot.safetensors",
               "vae/relayvsr_flash_vae_x2_fp32.safetensors")
SCRIPT = Path("/opt/sd/docs/dgl/relay_vsr/relayvsr-x2-video-upscale.dgl")


def image():
    return seedvr2.image(MODEL_REPO, MODEL_REV, MODEL_FILES, cuda_arch="120")


def frames(padded, width, height):
    import av
    import numpy as np

    if max(width, height) > 16384:
        raise ValueError("RelayVSR output dimensions must each be at most 16384 pixels.")
    # One decoded window is a U8 RGB tensor, limited to 1 GiB in sd-cli.
    window = min(16, 1024**3 // (width * height * 3))
    if window < 2:
        raise ValueError("RelayVSR cannot fit two output frames at this resolution.")
    # Keep the upstream keyframe sampler and decoder. Load both weights once in main,
    # and pass each window through a separate file so the clip need not fit one tensor.
    helpers, _ = SCRIPT.read_text().split("fn main() {", 1)
    script = [helpers.replace("../models/", "/opt/models/"), """
fn save_window(input, output, dit, flash, rng, size, method) {
    pixels = upscale_window(tensor::load(input), dit, flash, rng, size, method)
    tensor::save(output, pixels)
}
fn main() {
    dit = load_dit(dit_path)
    flash = load_vae(vae_path)
    rng = make_rng("cuda", seed)
"""]
    with tempfile.TemporaryDirectory(dir=padded.parent) as tmp:
        directory = Path(tmp)
        outputs = []
        with av.open(str(padded)) as source:
            decoded = (frame.to_ndarray(format="rgb24") for frame in source.decode(video=0))
            overlap = []
            while batch := list(islice(decoded, window - len(overlap))):
                batch = overlap + batch
                input_name = f"input-{len(outputs)}.npy"
                output_name = f"output-{len(outputs)}.npy"
                np.save(directory / input_name, np.stack(batch))
                script.append(f'    save_window("{input_name}", "{output_name}", dit, flash, rng, {window}, sampler)')
                outputs.append(directory / output_name)
                overlap = batch[-1:]
        script.append("}")
        (directory / "relay.dgl").write_text("\n".join(script))
        subprocess.run(["/opt/sd/build/bin/sd-cli", "-M", "dgl", "--script", "relay.dgl", "-t", "8"],
                       cwd=directory, check=True)
        for index, output in enumerate(outputs):
            pixels = np.load(output, mmap_mode="r")
            for frame in pixels[1 if index else 0:]:
                yield av.VideoFrame.from_ndarray(frame, format="rgb24")
            output.unlink()


async def relayvsr_worker(spec):
    from comfy_split.flashvsr import run_worker

    return await run_worker(spec, "relayvsr")
