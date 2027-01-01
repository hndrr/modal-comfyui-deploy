"""Deploy the split architecture separately: scripts/modal.sh deploy splitapp.py."""

import json
import os
import signal
import shlex
import sys
import threading
import time
import uuid

import modal

from comfy_split import flashvsr, gpu, music, node_packs, relayvsr, sdcpp, tela, voice
from comfy_split.artifact_scan import scanner_image
from comfy_split.config import Settings, DEPLOYMENT_ENV
from comfy_split.model_import import import_model as import_model_file
from comfy_split.extension_sources import enabled_sources
from comfy_split.release import (
    ACE_REFERENCE_REPO, ACE_REFERENCE_REVISION_ENV, REVISION_ENV, TELA_TARBALL,
    ace_reference_revision, comfy_revision, tela_release,
)
from comfy_split.storage import MOUNTS, VOLUME_NAMES
from comfy_split.state import GENERATION_LIMIT
from comfyapp import (
    FUNCTION_TIMEOUT,
    GPU_PROFILE,
    PREBUILT_WHEEL_DIR,
    SAGE_ATTENTION_ENABLED,
    build_sage_wheel,
    torch_image,
)

APP_NAME = "comfyui-split"
settings = Settings.read()
# One identity per deployment, shared by CPU snapshots and node refreshes.
DEPLOYMENT_ID = os.environ.get(DEPLOYMENT_ENV) or uuid.uuid4().hex
provider_settings = settings.secrets(os.environ)
secret_names = {name: value for name, _, value in provider_settings}
provider_secrets = [modal.Secret.from_name(value, required_keys=[key])
                    for _, key, value in provider_settings]
github_secrets = []
github_build_secret = None
if settings.node_packs or enabled_sources(settings):
    secret_names["GITHUB_SECRET_NAME"] = os.environ.get("GITHUB_SECRET_NAME", "").strip() or "github-secret"
    github_build_secret = modal.Secret.from_name(secret_names["GITHUB_SECRET_NAME"],
                                                required_keys=[node_packs.TOKEN_ENV])
    if settings.node_packs:
        github_secrets = [github_build_secret]
COMFY_REVISION = comfy_revision(local=modal.is_local())
ACE_REFERENCE_NAME = ACE_REFERENCE_REPO.split("/")[-1]
ACE_REFERENCE_REVISION = ace_reference_revision(local=modal.is_local())
ace_reference_path = f"/opt/comfy-extensions/{ACE_REFERENCE_NAME}"
NODE_REVISIONS = {
    "crystian/ComfyUI-Crystools": "2f18256c5b5063937106f29a8e0a7db3ae3869b7",
    "Firetheft/ComfyUI_Local_Media_Manager": "5e74ce0cc708798ed25a77097d6059b6c796da87",
    "hayden-cn/ComfyUI-Image-Browsing": "3d0b5f8233d9d6b322ed3ff9a6cb15efbcf7bed7",  # v2.3.0
    "rgthree/rgthree-comfy": "2c5342a8cb0eaecaabf61435a5f37dd594c510ba",
    "Mozer/ComfyUI-MiniMax-H3-MotionCache-FastVAE": "b719329e0ecf35f0ae08d241c363ed1e56adbb95",
}
volumes = {
    key: modal.Volume.from_name(name, create_if_missing=True)
    for key, name in VOLUME_NAMES.items()
}
events = modal.Queue.from_name(APP_NAME + "-events", create_if_missing=True)
commands = modal.Queue.from_name(APP_NAME + "-commands", create_if_missing=True)

# Preserve the configured GPU for legacy sessions and environment validation.
session_gpu = os.environ.get("SPLIT_SESSION_GPU", str(GPU_PROFILE["modal_gpu"]))
architectures = ["8.9", "12.0"]
if session_gpu in {"H100", "A100-80GB"}:
    architectures.append({"H100": "9.0", "A100-80GB": "8.0"}[session_gpu])
cuda_arches = ";".join(architectures)
image = (
    build_sage_wheel(torch_image.env({
        "TORCH_CUDA_ARCH_LIST": cuda_arches, "SAGEATTENTION_CUDA_ARCH_LIST": cuda_arches,
    }))
    .add_local_file("comfy_split/build_constraints.py", "/opt/build_constraints.py", copy=True)
    .run_commands(
        "git clone https://github.com/Comfy-Org/ComfyUI.git /opt/comfy-template",
        f"git -C /opt/comfy-template checkout {COMFY_REVISION}",
        # Capture the wheels SageAttention was built against before any resolver runs.
        f"python -m pip install --no-deps {PREBUILT_WHEEL_DIR}/*.whl",
        "python /opt/build_constraints.py /opt/comfy-template/requirements.txt "
        "/opt/comfy-template/manager_requirements.txt > /opt/split-constraints.txt",
    )
    .env({"PIP_CONSTRAINT": "/opt/split-constraints.txt", REVISION_ENV: COMFY_REVISION})
    .run_commands(
        "python -m pip install -r /opt/comfy-template/requirements.txt",
        "python -m pip install -r /opt/comfy-template/manager_requirements.txt",
    )
    .pip_install(
        "modal==1.7.1",
        "aiohttp==3.14.4",
    )
    .run_commands(
        *[
            f"git clone https://github.com/{repo}.git /opt/comfy-template/custom_nodes/{repo.split('/')[1]} && "
            f"git -C /opt/comfy-template/custom_nodes/{repo.split('/')[1]} checkout {revision} && "
            f"if test -f /opt/comfy-template/custom_nodes/{repo.split('/')[1]}/requirements.txt; then "
            f"python -m pip install -r /opt/comfy-template/custom_nodes/{repo.split('/')[1]}/requirements.txt; fi"
            for repo, revision in NODE_REVISIONS.items()
        ]
    )
    # Bundle the matching published frontend on Modal, before containers start.
    # main's 2.3.1 revision requests an unpublished release and fails with 404.
    .run_commands(
        "curl --fail --location --retry 3 "
        "https://github.com/hayden-cn/ComfyUI-Image-Browsing/releases/download/v2.3.0/dist.tar.gz "
        "--output /tmp/image-browsing-dist.tar.gz",
        "echo 'c8b634911b8dbe69bc65b224eadf367b79e52841bd6825a94ef0dd1e40134a92  "
        "/tmp/image-browsing-dist.tar.gz' | sha256sum --check",
        "tar -xzf /tmp/image-browsing-dist.tar.gz "
        "-C /opt/comfy-template/custom_nodes/ComfyUI-Image-Browsing web/",
        "rm /tmp/image-browsing-dist.tar.gz",
    )
    # Use the shared extension path even for existing volumes. The SHA invalidates
    # this layer when main advances. Remove .git to prevent CPU-only Manager updates.
    # Install under the same constraints and environment checks as the other nodes.
    .run_commands(
        f"git clone --no-checkout https://github.com/{ACE_REFERENCE_REPO}.git {ace_reference_path} && "
        f"git -C {ace_reference_path} checkout --detach {ACE_REFERENCE_REVISION} && "
        f"rm -rf {ace_reference_path}/.git && "
        f"if test -f {ace_reference_path}/requirements.txt; then "
        f"python -m pip install -r {ace_reference_path}/requirements.txt; fi",
    )
    .run_commands(
        "python -m pip freeze > /opt/split-base-requirements.txt",
    )
    .env(
        {
            **secret_names,
            ACE_REFERENCE_REVISION_ENV: ACE_REFERENCE_REVISION,
            "SPLIT_APP": APP_NAME,
            "SPLIT_VOLUMES": json.dumps(VOLUME_NAMES),
            **settings.environment(),
            "COMFYUI_SAGE_ATTENTION": "on" if SAGE_ATTENTION_ENABLED else "off",
            "SPLIT_GENERATION_TIMEOUT": str(FUNCTION_TIMEOUT),
            "PYTHONPATH": "/opt/split",
        }
    )
    .add_local_file("comfyapp.py", "/root/comfyapp.py", copy=True)
    .add_local_dir(
        "extensions/ComfyUI-Modal-Control",
        "/opt/comfy-extensions/ComfyUI-Modal-Control",
        copy=True,
        ignore=["**/__pycache__/**", "**/*.pyc"],
    )
    .add_local_dir(
        "extensions/ComfyUI-Modal-Bridge",
        "/opt/comfy-extensions/ComfyUI-Modal-Bridge",
        copy=True,
        ignore=["**/__pycache__/**", "**/*.pyc"],
    )
    .add_local_dir(
        "comfy_split",
        "/opt/split/comfy_split",
        copy=True,
        ignore=["**/__pycache__/**", "**/*.pyc"],
    )
    .run_commands(
        "python -m comfy_split.check_environment --requirements /opt/comfy-template/requirements.txt"
    )
)
# Source metadata selects the package and optional UI; no product-specific build path.
for name, source in enabled_sources(settings):
    image = image.pip_install_private_repos(
        f"github.com/{source['repository']}@{source['revision']}",
        git_user="x-access-token", secrets=[github_build_secret], extra_options="--no-deps",
    ).run_commands("python -c " + shlex.quote(
        "from importlib.metadata import version; "
        f"assert version({source['distribution']!r}) == {source['version']!r}"
    ))
    if source.get("web_package"):
        image = image.run_commands(
            "python -m comfy_split.extension_frontend " + shlex.quote(name)
        )
# Persisted venvs can shadow the image pins. Both runtime roles load these
# core packages from the image, without changing any shared node environment.
image = image.run_commands(
    "python -m pip install --no-deps --target /opt/split-core -c /opt/split-constraints.txt "
    f"comfyui-frontend-package comfyui-manager comfy-kitchen {PREBUILT_WHEEL_DIR}/sageattention-*.whl",
).env({"PYTHONPATH": "/opt/split:/opt/split-core"}).run_commands(
    "python -m comfy_split.manager_scan /opt/split-core --startup",
    "python -m comfy_split.check_environment --requirements /opt/comfy-template/requirements.txt --bridge"
)

app = modal.App(APP_NAME)

# Preloading ComfyUI blocks every route during snapshot creation. Keep it opt-in
# for deployments dedicated to the ComfyUI editor.
cpu_snapshot_enabled = os.environ.get("SPLIT_CPU_MEMORY_SNAPSHOT") == "1"


def remote_mcp_image(base):
    archive = "node-v24.24.0-linux-x64.tar.xz"
    cpu = base.run_commands(
        "env -u PYTHONPATH -u PIP_CONSTRAINT python -m venv /opt/split-scenes",
        "env -u PYTHONPATH -u PIP_CONSTRAINT /opt/split-scenes/bin/pip install scenedetect-headless==0.7.4 av==15.1.0",
        "/opt/split-scenes/bin/python -I -c 'import av, cv2, scenedetect'",
        "python -m comfy_split.manager_scan /opt/split-core",
        f"curl -fsSL --retry 3 https://nodejs.org/dist/v24.24.0/{archive} -o /tmp/{archive}",
        f"echo 'e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17  /tmp/{archive}' | sha256sum -c -",
        f"tar -xJf /tmp/{archive} --strip-components=1 -C /usr/local && rm /tmp/{archive}",
    )
    for filename in ("package.json", "package-lock.json", ".npmrc"):
        cpu = cpu.add_local_file("mcp/" + filename, "/opt/split-mcp/" + filename, copy=True)
    cpu = cpu.run_commands("cd /opt/split-mcp && npm ci --ignore-scripts --no-audit")
    for filename in ("remote-call.mjs", "remote-env.mjs", "library.mjs", "surface.json"):
        cpu = cpu.add_local_file("mcp/" + filename, "/opt/split-mcp/" + filename, copy=True)
    return cpu


# Apply the same deployment identity after all reusable CPU and GPU layers.
billing_secret = os.environ.get("SPLIT_COMFY_BILLING_SECRET", "").strip()
billing_label = os.environ.get("SPLIT_COMFY_BILLING_LABEL","").strip() or billing_secret
billing_config = {"SPLIT_COMFY_BILLING_SECRET": billing_secret, "SPLIT_COMFY_BILLING_LABEL": billing_label,
    "SPLIT_GEMINI_BILLING_LABEL": os.environ.get("SPLIT_GEMINI_BILLING_LABEL", "").strip() or secret_names.get("GEMINI_SECRET_NAME", ""),
    "SPLIT_OPENROUTER_BILLING_LABEL": os.environ.get("SPLIT_OPENROUTER_BILLING_LABEL", "").strip() or secret_names.get("OPENROUTER_SECRET_NAME", "")}
media_delivery_secret = os.environ.get("SPLIT_MEDIA_DELIVERY_SECRET", "").strip()
media_delivery_secrets = ([modal.Secret.from_name(media_delivery_secret, required_keys=["MEDIA_DELIVERY"])]
                          if media_delivery_secret else [])

cpu_image = remote_mcp_image(scanner_image(image, nodes=True)).env({
    "SPLIT_CPU_MEMORY_SNAPSHOT": "1" if cpu_snapshot_enabled else "0",
    "SPLIT_SESSION_GPU": session_gpu, DEPLOYMENT_ENV: DEPLOYMENT_ID,
    **billing_config,
    "SPLIT_MEDIA_DELIVERY_SECRET": media_delivery_secret,
    "SPLIT_COMFY_BILLING_ENABLED": "1" if billing_secret else "0",
    "SPLIT_MODAL_MONTHLY_CREDIT_USD": os.environ.get("SPLIT_MODAL_MONTHLY_CREDIT_USD", "").strip(),
    "SPLIT_IMAGE_NODE_NAMES": ",".join([ACE_REFERENCE_NAME, *(repo.split("/")[-1] for repo in NODE_REVISIONS)])})
image = image.env({DEPLOYMENT_ENV: DEPLOYMENT_ID, "SPLIT_SESSION_GPU": session_gpu, **billing_config,
                   "SPLIT_MEDIA_DELIVERY_SECRET": media_delivery_secret})
if not modal.is_local() and cpu_snapshot_enabled:
    from comfy_split.cpu_snapshot import prepare

    prepare()


# Model downloads have no GPU, web endpoint or access to the node environment.
model_image = (scanner_image(modal.Image.debian_slim(python_version="3.12")).pip_install("huggingface_hub==0.35.1")
               .add_local_python_source("comfy_split"))
model_secret = os.environ.get("SPLIT_MODEL_HF_SECRET")

import_model = app.function(image=model_image, min_containers=0, max_containers=1, scaledown_window=30,
    timeout=14400, retries=0, volumes={MOUNTS["models"]: volumes["models"]},
    secrets=[modal.Secret.from_name(model_secret, required_keys=["HF_TOKEN"])] if model_secret else []
)(import_model_file)


# Execution pools share code, credentials and the versioned environment.
worker_options = dict(
    image=image.env({name: os.environ.get(name, "").strip() for name in (
        "SPLIT_PREFETCH_GPUS", "SPLIT_PREFETCH_ENVIRONMENT")}),
    secrets=provider_secrets + ([modal.Secret.from_name(billing_secret, required_keys=["COMFY_API_KEY"])]
                               if billing_secret else []),
    min_containers=0,
    max_containers=GENERATION_LIMIT,
    scaledown_window=30,
    timeout=86400,
    retries=0,
    volumes={MOUNTS[key]: value for key, value in volumes.items()},
)


async def run_job(spec, device=None):
    from comfy_split.worker import run_worker

    return await run_worker(spec, events, commands, volumes, device=device)


# Restores ComfyUI already started on the GPU; the first jobs after a deploy create the snapshot.
@app.cls(gpu=session_gpu, **worker_options, enable_memory_snapshot=True,
         experimental_options={"enable_gpu_snapshot": True})
class GpuWorker:
    @modal.enter(snap=True)
    async def preload(self):
        from comfy_split.worker import preload

        await preload(volumes)

    @modal.enter(snap=False)
    async def restore(self):
        from comfy_split.worker import restored

        await restored()

    @modal.method()
    async def run(self, spec):
        return await run_job(spec, session_gpu)


if session_gpu != gpu.DEFAULT:
    @app.function(gpu=gpu.DEFAULT, **worker_options)
    async def gpu_worker_rtx(spec):
        return await run_job(spec, gpu.DEFAULT)


@app.function(gpu="L4", **worker_options)
async def gpu_worker_l4(spec):
    return await run_job(spec, "L4")


@app.function(gpu="L40S", **worker_options)
async def gpu_worker_l40s(spec):
    return await run_job(spec, "L40S")


@app.function(**{**worker_options, "image": image.env({"SPLIT_WORKER_CPU": "1"}),
                 "cpu": 2, "memory": 8192, "max_containers": 1})
async def cpu_worker(spec):
    return await run_job(spec)


# H3 and RelayVSR share the same verified Tela archive.
tela_base = modal.Image.debian_slim(python_version="3.12").apt_install("curl", "ca-certificates", "ffmpeg")
# The deployed workers already run the built image. Resolve the release only on the client.
if modal.is_local():
    tela_url, tela_sha256, tela_tag = tela_release()
    cpu_image = cpu_image.env({"SPLIT_TELA_VERSION": tela_tag})
    tela_base = tela_base.env({"SPLIT_TELA_VERSION": tela_tag}).run_commands(
        f"curl -fsSL --retry 3 {tela_url} -o /tmp/{TELA_TARBALL}",
        f"echo '{tela_sha256}  /tmp/{TELA_TARBALL}' | sha256sum --check -",
        "mkdir -p /opt/tela",
        f"tar -xzf /tmp/{TELA_TARBALL} -C /opt/tela",
        f"rm -f /tmp/{TELA_TARBALL}",
    )
tela_image = (
    tela_base.pip_install("modal==1.7.1")
    .add_local_dir(
        "comfy_split",
        "/opt/split/comfy_split",
        copy=True,
        ignore=["**/__pycache__/**", "**/*.pyc"],
    )
    .env(
        {
            "PATH": "/opt/tela/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "PYTHONPATH": "/opt/split",
            "SPLIT_APP": APP_NAME,
            "SPLIT_VOLUMES": json.dumps(VOLUME_NAMES),
            "TELA_MODELS": MOUNTS["models"],
            "TELA_CACHE": "/tmp/tela-cache",
            "TELA_OVERWRITE": "1",
            "TELA_PRELOAD_CODECS": "1",
            "NO_COLOR": "1",
            "SPLIT_GENERATION_TIMEOUT": str(FUNCTION_TIMEOUT),
        }
    )
)

tela_worker_options = dict(
    image=tela_image,
    secrets=[],
    cpu=8,
    memory=65536,
    min_containers=0,
    max_containers=GENERATION_LIMIT,
    scaledown_window=30,
    timeout=86400,
    retries=0,
    block_network=True,
    volumes={MOUNTS[key]: volumes[key] for key in ("models", "input", "output", "data")},
)

# Register functions from comfy_split.tela directly (like import_model) so the
# lightweight container never imports splitapp.py or comfyapp.py at startup.
tela_worker_rtx = app.function(gpu="RTX-PRO-6000", **tela_worker_options)(tela.tela_worker_rtx)
tela_worker_l40s = app.function(gpu="L40S", **tela_worker_options)(tela.tela_worker_l40s)


upscale_env = {"SPLIT_APP": APP_NAME, "SPLIT_VOLUMES": json.dumps(VOLUME_NAMES),
               "SPLIT_GENERATION_TIMEOUT": str(FUNCTION_TIMEOUT)}
# The pinned audio.cpp CLI defaults to four CPU threads.
music_options = {**tela_worker_options, "image": music.image().env(upscale_env), "cpu": 4, "memory": 16384}
music_worker_l4 = app.function(gpu="L4", **music_options)(music.music_worker_l4)
music_worker_l40s = app.function(gpu="L40S", **music_options)(music.music_worker_l40s)

voice_worker_cpu = app.function(**{**music_options, "image": voice.cpu_image().env(upscale_env)})(voice.voice_worker_cpu)

sdcpp_options = {**tela_worker_options, "image": sdcpp.image().env(upscale_env)}
sdcpp_worker_l40s = app.function(gpu="L40S", **sdcpp_options)(sdcpp.sdcpp_worker_l40s)
sdcpp_worker_rtx = app.function(gpu="RTX-PRO-6000", **sdcpp_options)(sdcpp.sdcpp_worker_rtx)

upscale_options = {**tela_worker_options,
                   "volumes": {MOUNTS[key]: volumes[key] for key in ("input", "output", "data")}}
flashvsr_worker = app.function(
    **{**upscale_options, "gpu": flashvsr.MODEL_GPUS["flashvsr"], "image": flashvsr.image().env(upscale_env)}
)(flashvsr.flashvsr_worker)
relayvsr_worker = app.function(
    **{**upscale_options, "gpu": flashvsr.MODEL_GPUS["relayvsr"], "image": relayvsr.image(tela_base).env(upscale_env)}
)(relayvsr.relayvsr_worker)


@app.function(
    image=cpu_image,
    min_containers=0,
    max_containers=1,
    scaledown_window=30,
    cpu=2,
    memory=8192,
    enable_memory_snapshot=cpu_snapshot_enabled,
    startup_timeout=600,
    secrets=[*provider_secrets, *github_secrets, *media_delivery_secrets],
    timeout=86400,
    volumes={MOUNTS[key]: value for key, value in volumes.items()},
)
@modal.concurrent(max_inputs=100)
@modal.asgi_app(requires_proxy_auth=True)
def ui():
    import secrets
    from modal._runtime.asgi import wait_for_web_server

    from comfy_split.modal_proxy import web_server_proxy
    from comfy_split.gateway_access import ENV

    gateway_token = secrets.token_urlsafe(32)
    os.environ[ENV] = gateway_token
    if cpu_snapshot_enabled:
        from comfy_split.cpu_snapshot import resume
        gateway = resume()
    else:
        import subprocess
        gateway = subprocess.Popen([sys.executable, "-m", "comfy_split.gateway"], start_new_session=True)

    def monitor():
        time.sleep(10)
        while True:
            if gateway.poll() is not None:
                print(
                    f"Gateway process exited with code {gateway.returncode}, terminating container",
                    file=sys.stderr,
                    flush=True,
                )
                os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)

    threading.Thread(target=monitor, daemon=True).start()
    wait_for_web_server("127.0.0.1", 8000, timeout=600)
    return web_server_proxy("127.0.0.1", 8000, gateway_token=gateway_token)
