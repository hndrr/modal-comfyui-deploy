"""Versioned environments and supervised ComfyUI subprocesses."""

import asyncio
import configparser
import hashlib
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from aiohttp import ClientError, ClientSession

from comfy_split import node_packs
from comfy_split.config import Settings
from comfy_split.gateway_access import ENV as GATEWAY_TOKEN_ENV
from comfy_split.state import write_json
from comfy_split.storage import ENVIRONMENTS, MOUNTS, TEMP_ARCHIVE, USER

TEMPLATE = Path("/opt/comfy-template")
OUTPUT = Path(MOUNTS["output"])
JST = timezone(timedelta(hours=9))


def output_tag(job_id, at=None):
    """Build a per-job (date_dir, filename_prefix) pair for collision-free flat outputs."""
    moment = datetime.fromtimestamp(time.time() if at is None else at, tz=JST)
    short_id = "".join(c for c in str(job_id) if c.isalnum())[:8] or "job"
    return moment.strftime("%Y-%m-%d"), f"{moment.strftime('%H%M%S')}_{short_id}_"


def published_path(tag, relative, taken=()):
    """Map a worker-local output path to <YYYY-MM-DD>/<subfolder>/<HHMMSS>_<short_id>_<filename>."""
    date_dir, prefix = tag
    relative = Path(relative)
    # Reuse a workflow date folder (%date%, or UTC %year%-%month%-%day%) instead of nesting another date.
    dated = len(relative.parts) > 1 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", relative.parts[0])
    folder = (Path() if dated else Path(date_dir)) / relative.parent
    # ComfyUI counts per folder, so x_00001_.png and <date>/x_00001_.png can meet here: the later
    # source in this job gets a digest of its own path.
    digest = hashlib.sha256(relative.as_posix().encode()).hexdigest()[:6]
    for name_prefix in (prefix, f"{prefix}{digest}_"):
        name = name_prefix + relative.name
        if len(name.encode()) > 255:
            suffix = relative.suffix
            budget = 255 - len(name_prefix.encode()) - len(suffix.encode())
            if budget < len("output"):  # leave room for the fallback stem below
                suffix = ""
                budget = 255 - len(name_prefix.encode())
            # Keep the tail: ComfyUI's per-batch counter (name_00001_) ends the stem.
            stem = relative.stem.encode()[-budget:].decode("utf-8", "ignore") or "output"
            name = name_prefix + stem + suffix
        if folder / name not in taken:
            break
    return folder / name


def identifier(value):
    if not value or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in value):
        raise ValueError("Invalid environment identifier")
    return value


def environment_path(version):
    return ENVIRONMENTS / identifier(version)


def create_environment(source="base", *, restore_image_browsing=False):
    """Caller holds the maintenance lock. The active revision is never mutated."""
    version = "env-" + uuid.uuid4().hex
    target = environment_path(version)
    origin = environment_path(source)
    target.mkdir()
    shutil.copytree(origin / "comfy/custom_nodes", target / "comfy/custom_nodes", symlinks=True)
    shutil.copytree(origin / "venv", target / "venv", symlinks=True)
    for directory, manifest in ((node_packs.DIRECTORY, node_packs.MANIFEST),
                                (node_packs.LEGACY_DIRECTORY, node_packs.LEGACY_MANIFEST)):
        if (origin / directory).is_dir():
            shutil.copytree(origin / directory, target / directory, symlinks=True)
        if (origin / manifest).is_file():
            shutil.copyfile(origin / manifest, target / manifest)
    if restore_image_browsing:
        node = "ComfyUI-Image-Browsing"
        destination = target / "comfy/custom_nodes" / node
        if destination.is_symlink():
            destination.unlink()
        elif destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(TEMPLATE / "custom_nodes" / node, destination, symlinks=True)
    write_json(target / "ready.json", {"created_at": time.time(), "parent": source})
    # Virtualenv script shebangs are absolute. Keep the environment at this new
    # fixed path on both CPU and GPU instead of moving it again on activation.
    for entry in (target / "venv" / "bin").iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        content = entry.read_bytes()
        if b"\x00" not in content:
            entry.write_bytes(content.replace(str(origin).encode(), str(target).encode()))
    for name in ("catalog.json", "validated.json"):
        (target / name).unlink(missing_ok=True)
    return version


def initialize_environment():
    user = USER
    user.mkdir(parents=True, exist_ok=True)
    if not (user / ".split-seeded.json").exists():
        seed = Path("/seed/user")
        if seed.exists():
            shutil.copytree(seed, user, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("*.db", "*.db-shm", "*.db-wal"))
        write_json(user / ".split-seeded.json", {"at": time.time()})
    target = environment_path("base")
    if (target / "ready.json").exists():
        return
    target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TEMPLATE / "custom_nodes", target / "comfy/custom_nodes",
                    symlinks=True, dirs_exist_ok=True)
    # Existing user nodes are copied, not moved or updated in-place.
    existing = Path("/data/custom_nodes")
    if existing.exists():
        shutil.copytree(existing, target / "comfy" / "custom_nodes", dirs_exist_ok=True)
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages",
                    str(target / "venv")], check=True)
    python = str(target / "venv/bin/python")
    # Rehydrate dependencies of nodes copied from the old node Volume once.
    for node in sorted((target / "comfy/custom_nodes").iterdir()):
        requirements = node / "requirements.txt"
        if requirements.is_file():
            subprocess.run([python, "-m", "pip", "install", "-c", "/opt/split-constraints.txt",
                            "-r", str(requirements)], check=True)
    write_json(target / "ready.json", {"created_at": time.time()})


def configure_manager(user, enabled):
    path = user / "__manager" / "config.ini"
    path.parent.mkdir(parents=True, exist_ok=True)
    config = configparser.ConfigParser()
    if path.exists():
        config.read(path)
    if not config.has_section("default"):
        config.add_section("default")
    config["default"]["network_mode"] = "personal_cloud" if enabled else "public"
    config["default"]["security_level"] = "normal"
    # uv's package enumeration omits inherited system-site packages, causing
    # Manager to think the pinned Torch/frontend are missing in this venv.
    config["default"]["use_uv"] = "false"
    config["default"]["allow_git_url_install"] = str(enabled).lower()
    config["default"]["allow_pip_install"] = str(enabled).lower()
    with path.open("w") as handle:
        config.write(handle)


class ComfyProcess:
    def __init__(self, role, port, *, user_directory=None):
        self.role, self.port = role, port
        self.process = None
        self.version = None
        self.models_revision = None
        self.has_generated = False
        self.dependencies = {}
        self.prefetch_sources = {}
        self.root = Path("/tmp") / ("split-comfy-" + role)
        self.log = Path("/tmp") / ("split-comfy-" + role + ".log")
        self.temp_root = self.root / "temporary"
        self.temp_namespace = uuid.uuid4().hex
        self.user_directory = user_directory
        self.output_directory = OUTPUT

    def archive_temp(self, *, legacy_paths=False):
        source = self.temp_root / "temp"
        if not source.exists():
            return
        destination = TEMP_ARCHIVE / ("temp" if legacy_paths else self.temp_namespace)
        shutil.copytree(source, destination, dirs_exist_ok=True)

    def stage_output_inputs(self, prompt):
        # Native loaders resolve the " [output]" annotation under --output-directory.
        for node in prompt.values():
            for value in node.get("inputs", {}).values():
                if not isinstance(value, str) or not value.endswith(" [output]"):
                    continue
                name = Path(value.removesuffix(" [output]"))
                if any(len(part.encode()) > 255 for part in name.parts):
                    continue
                if name.is_absolute() or ".." in name.parts:
                    raise ValueError("Invalid output input path")
                source = OUTPUT / name
                if not source.resolve().is_relative_to(OUTPUT.resolve()):
                    raise ValueError("Invalid output input path")
                if not source.is_file():
                    continue
                destination = self.output_directory / name
                if not destination.resolve().is_relative_to(self.output_directory.resolve()):
                    raise ValueError("Invalid worker output path")
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)

    def output_snapshot(self):
        files = {}
        for path in self.output_directory.rglob("*"):
            if not path.is_symlink() and path.is_file():
                stat = path.stat()
                files[path.relative_to(self.output_directory)] = (stat.st_ctime_ns, stat.st_size)
        return files

    def publish_outputs(self, job_id, before, referenced):
        after = self.output_snapshot()
        targets = dict(referenced)
        for name in sorted(name for name, stamp in after.items() if before.get(name) != stamp and name not in targets):
            targets[name] = published_path(job_id, name, targets.values())
        for name, target in targets.items():
            if name not in after:
                raise ValueError(f"Missing generated output: {name}")
            destination = OUTPUT / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.output_directory / name, destination)

    def durable_outputs(self, value, job_id=None, referenced=None):
        if isinstance(value, list):
            return [self.durable_outputs(item, job_id, referenced) for item in value]
        if not isinstance(value, dict):
            return value
        result = {key: self.durable_outputs(item, job_id, referenced) for key, item in value.items()}
        kind = result.get("type")
        if (kind == "temp" or (kind == "output" and job_id)) and isinstance(result.get("filename"), str):
            subfolder = Path(result.get("subfolder", ""))
            filename = result["filename"]
            if subfolder.is_absolute() or ".." in subfolder.parts or Path(filename).name != filename or filename in {"", ".", ".."}:
                raise ValueError("Invalid output path")
            if kind == "temp":
                folder = Path(".split-temp") / self.temp_namespace
                result.update(type="output", subfolder=(folder / subfolder).as_posix())
            else:
                # One published name per worker-local file, shared by events, history and publication.
                source = subfolder / filename
                target = referenced.get(source) or published_path(job_id, source, referenced.values())
                referenced[source] = target
                result.update(type="output", subfolder=target.parent.as_posix(), filename=target.name)
                sibling = result.get("workflow")
                if isinstance(sibling, str) and Path(sibling).name == sibling and sibling not in {"", ".", ".."}:
                    # VideoHelperSuite's metadata PNG sits beside the video and is read via the same subfolder.
                    source = subfolder / sibling
                    target = referenced.get(source) or published_path(job_id, source, referenced.values())
                    result["workflow"] = target.name
                    local = self.output_directory / source
                    # A cached node reuses the earlier PNG; VHS also names one it did not save.
                    if local.is_file() and not local.is_symlink():
                        referenced[source] = target
        return result

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    async def stop(self):
        """Stop candidates despite archive errors; propagate archive failures for execution roles."""
        if self.process and self.process.returncode is None:
            try:
                await asyncio.to_thread(self.archive_temp, legacy_paths=self.role in {"cpu", "candidate"})
            except OSError:
                if self.role != "candidate":
                    raise
                # Candidates cannot execute jobs; an archive failure must not
                # leave their process running after a failed startup or discard.
                logging.getLogger(__name__).exception("Could not archive candidate temporary outputs; stopping process")
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(self.process.wait(), 15)
            except asyncio.TimeoutError:
                os.killpg(self.process.pid, signal.SIGKILL)
                await self.process.wait()
        self.process = None
        self.version = None
        self.has_generated = False
        self.dependencies = {}
        self.prefetch_sources = {}

    async def start(self, version, *, cpu=False, manager=False, isolated_output=False):
        output = self.root / "generated" if isolated_output else OUTPUT
        if self.version == version and self.output_directory == output and self.process and self.process.returncode is None:
            return
        await self.stop()
        self.output_directory = output
        source = environment_path(version)
        self.root.mkdir(parents=True, exist_ok=True)
        special = {"models", "input", "output", "user", "temp"}
        # Core code stays in the image: importing thousands of small files through
        # a Volume adds minutes to a cold start. Only mutable node packs live there.
        for template_path in TEMPLATE.iterdir():
            path = source / "comfy/custom_nodes" if template_path.name == "custom_nodes" else template_path
            if path.name in special:
                continue
            destination = self.root / path.name
            if destination.is_symlink():
                destination.unlink()
            elif destination.exists():
                continue
            destination.symlink_to(path, target_is_directory=path.is_dir())
        if self.user_directory is not None:
            user = self.user_directory
        elif self.role == "cpu":
            user = USER
        elif self.role == "candidate":
            user = source / "manager-user"
            if not user.exists():
                shutil.copytree(USER, user, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("*.db", "*.db-shm", "*.db-wal"))
        else:
            user = self.root / "user"
            shutil.rmtree(user, ignore_errors=True)
            shutil.copytree(USER, user, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("*.db", "*.db-shm", "*.db-wal"))
        user.mkdir(parents=True, exist_ok=True)
        configure_manager(user, manager)
        for name, destination in {
            "models": Path("/models"), "input": Path("/data/input"),
            "output": output,
        }.items():
            destination.mkdir(parents=True, exist_ok=True)
            link = self.root / name
            if link.is_symlink():
                link.unlink()
            if not link.exists():
                link.symlink_to(destination, target_is_directory=True)
        self.temp_namespace = uuid.uuid4().hex
        temporary = self.temp_root
        temporary.mkdir(parents=True, exist_ok=True)
        extension_paths = Path(__file__).with_name("extension_paths.yaml")
        selected_nodes = []
        if node_packs.enabled():
            # Only selected packs enter the search path. Old Volume snapshots may
            # contain additional, now disabled packs and remain untouched.
            active_nodes = self.root / "managed-nodes"
            if active_nodes.exists():
                shutil.rmtree(active_nodes)
            active_nodes.mkdir()
            for name in node_packs.node_names():
                saved = node_packs.node_path(source, name)
                if saved.is_dir():
                    selected_nodes.append(saved)
                    (active_nodes / name).symlink_to(saved, target_is_directory=True)
            extension_paths = self.root / "split-extension-paths.json"
            write_json(extension_paths, {
                "modal_control": {"custom_nodes": "/opt/comfy-extensions"},
                "managed": {"custom_nodes": str(active_nodes)},
            })
        node_packs.check_compatibility([*selected_nodes, self.root / "custom_nodes"])
        command = [str(source / "venv/bin/python"), str(self.root / "main.py"),
                   "--listen", "127.0.0.1", "--port", str(self.port),
                   "--base-directory", str(self.root),
                   "--user-directory", str(user),
                   "--input-directory", "/data/input", "--output-directory", str(output),
                   "--temp-directory", str(temporary),
                   "--database-url", f"sqlite:////tmp/split-{self.role}.db",
                   "--enable-manager", "--preview-method", "auto",
                   "--extra-model-paths-config", str(extension_paths)]
        if cpu:
            command.append("--cpu")
        elif os.environ.get("COMFYUI_SAGE_ATTENTION", "on") == "on":
            command.append("--use-sage-attention")
        environment = dict(os.environ)
        environment.pop(node_packs.TOKEN_ENV, None)
        environment.pop("COMFY_API_KEY", None)
        environment.pop("MEDIA_DELIVERY", None)
        environment.pop("MEDIA_DELIVERY_API_ORIGIN", None)
        # Custom nodes, including unreviewed candidate packs, must not bypass the gateway boundary.
        environment.pop(GATEWAY_TOKEN_ENV, None)
        # CPU device selection and UI/candidate execution prohibition are separate.
        guarded = self.role in {"cpu", "candidate"}
        environment.update(SPLIT_CPU="1" if guarded else "0", SPLIT_INTEGRATION="1",
                           PYTHONPATH="/opt/split:" + environment.get("PYTHONPATH", ""),
                           VIRTUAL_ENV=str(source / "venv"),
                           PATH=str(source / "venv/bin") + ":" + environment["PATH"])
        if not cpu and "magi2" in Settings.read().node_packs and "PYTORCH_ALLOC_CONF" not in environment:
            environment.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
        environment["PIP_CONSTRAINT"] = "/opt/split-constraints.txt"
        environment["COMFYUI_PATH"] = str(self.root)
        environment["COMFYUI_FOLDERS_BASE_PATH"] = str(self.root)
        with self.log.open("ab") as log:
            self.process = await asyncio.create_subprocess_exec(
                *command, cwd=self.root, env=environment, stdout=log,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        started = time.monotonic()
        startup_error = None
        generation_probe = self.role == "gpu" and isolated_output
        ready_path = "/_split/ready" if generation_probe else "/object_info"
        async with ClientSession() as client:
            while time.monotonic() - started < 300:
                if self.process.returncode is not None:
                    break
                try:
                    async with client.get(self.url + ready_path) as response:
                        if generation_probe and response.status == 404:
                            raise RuntimeError("Modal bridge extension did not load")
                        if response.status == 200:
                            if generation_probe:
                                metadata = await response.json()
                            else:
                                async with client.get(self.url + "/_split/catalog") as catalog_response:
                                    if catalog_response.status != 200:
                                        raise RuntimeError("Modal bridge extension did not load")
                                    metadata = await catalog_response.json()
                            if metadata.get("cpu_guard") is not guarded:
                                reason = ("CPU execution guard did not load" if guarded else
                                          "Execution worker unexpectedly has the CPU guard or cannot verify it")
                                raise RuntimeError(reason)
                            self.version = version
                            self.dependencies = metadata.get("dependencies", {})
                            self.prefetch_sources = metadata.get("prefetch_sources", {})
                            print(json.dumps({"event": "comfy_ready", "role": self.role,
                                              "seconds": time.monotonic() - started}), flush=True)
                            return
                except (OSError, ClientError, asyncio.TimeoutError):
                    pass
                except RuntimeError as error:
                    startup_error = error
                    break
                await asyncio.sleep(1)
        tail = self.log.read_text(errors="replace")[-6000:]
        await self.stop()
        reason = f"{startup_error}\n" if startup_error else ""
        raise RuntimeError("ComfyUI startup failed: " + reason + tail) from startup_error

    async def catalog(self, client):
        async with client.get(self.url + "/object_info") as response:
            response.raise_for_status()
            objects = await response.json()
        async with client.get(self.url + "/_split/catalog") as response:
            response.raise_for_status()
            metadata = await response.json()
        return {"objects": objects, **metadata}
