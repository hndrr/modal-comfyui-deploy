"""Image contents, immutable pins, and build/runtime credential separation."""
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from comfy_split.config import NODE_PACKS, Settings
from comfy_split.release import REVISION_ENV
from comfy_split.storage import MOUNTS
from comfy_split.extension_sources import (
    EXTENSIONS,
    INTEGRATIONS,
    NODE_SOURCES,
    node_revision,
)

ROOT = Path(__file__).resolve().parents[2]
PLAIN = Settings().environment()
ADAPTER = next(iter(INTEGRATIONS.values()))
ADAPTER_SECRET, ADAPTER_TOKEN = ADAPTER["secrets"][0]


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.github_json = self.enterContext(patch("comfy_split.release.github_json", return_value={"sha": "d" * 40}))
        self.tela_release = self.enterContext(patch(
            "comfy_split.release.tela_release", return_value=("https://example.org/tela.tar.gz", "c" * 64, "v0.5.18")))

    def test_cpu_execution_worker_has_no_gpu_and_shares_worker_resources(self):
        import modal
        import comfyapp

        definitions = {}
        original = modal.App.function
        original_env = modal.Image.env
        image_env = {}

        def capture_env(image, values):
            result = original_env(image, values)
            image_env[result] = values
            return result


        def capture(app, *args, **kwargs):
            decorate = original(app, *args, **kwargs)
            def register(fn):
                if hasattr(fn, "__name__"):
                    definitions[fn.__name__] = kwargs
                return decorate(fn)
            return register

        original_cls = modal.App.cls

        def capture_cls(app, *args, **kwargs):
            decorate = original_cls(app, *args, **kwargs)
            def register(cls):
                definitions[cls.__name__] = kwargs
                return decorate(cls)
            return register

        prefetch_env = {"SPLIT_PREFETCH_GPUS": "L4", "SPLIT_PREFETCH_ENVIRONMENT": "env-test"}
        with (patch.dict(os.environ, {**PLAIN, **prefetch_env, "SPLIT_CPU_MEMORY_SNAPSHOT": "0"}), patch.object(modal.App, "function", capture),
              patch.object(modal.App, "cls", capture_cls), patch.object(modal.Image, "env", capture_env),
              patch("comfy_split.release.comfy_revision", return_value="a" * 40)):
            app = runpy.run_path(str(Path(comfyapp.__file__).with_name("splitapp.py")))
        self.assertFalse(app["cpu_snapshot_enabled"])
        cpu, gpu = definitions["cpu_worker"], definitions["GpuWorker"]
        # Only the session GPU pool restores a running ComfyUI from a GPU memory snapshot.
        self.assertTrue(gpu.pop("enable_memory_snapshot"))
        self.assertEqual(gpu.pop("experimental_options"), {"enable_gpu_snapshot": True})
        for name in ("gpu_worker_l4", "gpu_worker_l40s"):
            self.assertNotIn("enable_memory_snapshot", definitions[name])
        self.assertEqual(image_env[cpu["image"]]["SPLIT_WORKER_CPU"], "1")
        self.assertNotIn("SPLIT_WORKER_CPU", image_env.get(gpu["image"], {}))
        self.assertEqual(image_env[gpu["image"]], prefetch_env)
        self.assertNotIn("gpu", cpu)
        self.assertEqual((cpu["cpu"], cpu["memory"]), (2, 8192))
        for field in ("secrets", "volumes", "retries", "timeout", "min_containers", "scaledown_window"):
            self.assertEqual(cpu[field], gpu[field])
        self.assertEqual((cpu["min_containers"], cpu["max_containers"], cpu["scaledown_window"]), (0, 1, 30))
        self.assertEqual(gpu["max_containers"], 3)
        self.assertNotIn("enable_memory_snapshot", cpu)

    def test_gpu_verification_uses_dotenv_revision_without_overriding_shell(self):
        """Verify fresh imports use the dotenv SHA while preserving a shell override."""
        script = '''
import os, runpy, sys
from io import StringIO
from unittest.mock import patch
from dotenv import load_dotenv
from comfy_split.release import REVISION_ENV
with (
    patch('dotenv.load_dotenv', side_effect=lambda path, **kwargs:
          load_dotenv(stream=StringIO(f'{REVISION_ENV}={"a" * 40}'), **kwargs)),
    patch('comfy_split.release.github_json', side_effect=AssertionError('Unexpected GitHub lookup')),
    patch('comfy_split.release.ace_reference_revision', return_value='d' * 40),
    patch('comfy_split.release.tela_release', return_value=('https://example.org/tela.tar.gz', 'c' * 64, 'v0.5.18')),
):
    runpy.run_path('scripts/verify_split_gpus.py')
    import splitapp
    assert splitapp.COMFY_REVISION == sys.argv[1]
'''
        for shell_sha in (None, "b" * 40):
            with self.subTest(shell_sha=shell_sha):
                env = {**os.environ, **PLAIN}
                env.pop(REVISION_ENV, None)
                if shell_sha is not None:
                    env[REVISION_ENV] = shell_sha
                result = subprocess.run([sys.executable, "-c", script, shell_sha or "a" * 40],
                    cwd=ROOT, env=env, text=True, capture_output=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_plain_deployment_never_imports_or_bundles_extensions_or_requests_secrets(self):
        """Keep the plain image independent of optional integrations and their credentials."""
        script = '''
import importlib.abc, json, runpy, sys
from unittest.mock import patch
from tests.isolation import ForbidOptionalExtensions
sys.meta_path.insert(0, ForbidOptionalExtensions())
import comfyapp, modal
from comfy_split import gateway, runtime, cpu_snapshot, worker
sources = []
original = modal.Image.add_local_dir
def record(image, source, *args, **kwargs):
    sources.append(str(source))
    return original(image, source, *args, **kwargs)
with (
    patch('comfy_split.release.comfy_revision', return_value='a' * 40),
    patch('comfy_split.release.ace_reference_revision', return_value='d' * 40),
    patch('comfy_split.release.tela_release', return_value=('https://example.org/tela.tar.gz', 'c' * 64, 'v0.5.18')),
    patch.object(modal.Secret, 'from_name', side_effect=AssertionError('Unexpected Secret')),
    patch.object(modal.Image, 'add_local_dir', record),
    patch.object(modal.Image, 'pip_install_private_repos', side_effect=AssertionError('Unexpected private repository')),
):
    app = runpy.run_path('splitapp.py')
assert app['settings'].extensions == ()
assert app['provider_secrets'] == app['github_secrets'] == []
assert set(sources) == {'comfy_split', 'extensions/ComfyUI-Modal-Control', 'extensions/ComfyUI-Modal-Bridge'}
# Runtime tests run once, under the same import guard in test_standalone.py.
print(json.dumps({'standalone': True}))
'''
        result = subprocess.run([sys.executable, "-c", script], cwd=ROOT,
            env={**os.environ, **PLAIN, "SPLIT_MEDIA_DELIVERY_SECRET": ""}, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"standalone": true', result.stdout)

    def test_ace_reference_follows_main_once_per_deployment_and_ignores_manager_updates(self):
        import modal

        url = "https://github.com/hndrr/ComfyUI-ACE-Music-Reference.git"
        path = "/opt/comfy-extensions/ComfyUI-ACE-Music-Reference"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / "source"
        subprocess.run(["git", "init", "-q", "-b", "main", source], check=True)
        run_commands = modal.Image.run_commands
        layers = {}
        checks = []

        def capture(image, *commands, **kwargs):
            result = run_commands(image, *commands, **kwargs)
            for command in commands:
                if url in command:
                    layers[result] = command
                if command.startswith("python -m comfy_split.check_environment --requirements"):
                    checks.append(result)
            return result

        def includes_layer(image, layer):
            return image is layer or any(includes_layer(parent, layer) for parent in image._deps_()
                                         if isinstance(parent, modal.Image))

        builds = {}
        for version in ("first", "next"):
            (source / "__init__.py").write_text(version)
            if version == "next":
                (source / "requirements.txt").write_text("example-dependency==1.0\n")
            subprocess.run(["git", "add", "."], cwd=source, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", version], cwd=source, check=True)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
            self.github_json.reset_mock()
            self.github_json.return_value = {"sha": sha}
            layers.clear()
            checks.clear()
            with (patch.dict(os.environ, PLAIN),
                  patch("comfy_split.release.comfy_revision", return_value="a" * 40),
                  patch.object(modal.Image, "run_commands", capture)):
                app = runpy.run_path(str(ROOT / "splitapp.py"))
            self.github_json.assert_called_once_with(
                "commits/refs%2Fheads%2Fmain", repo="hndrr/ComfyUI-ACE-Music-Reference")
            (layer, command), = layers.items()
            for image in (app["cpu_image"], app["worker_options"]["image"]):
                self.assertTrue(includes_layer(image, layer))
            self.assertTrue(any(includes_layer(check, layer) for check in checks))
            self.assertIn(f"git -C {path} checkout --detach {sha}", command)
            builds[version] = command

        # Both builds run after main advances. The SHA changes the cached command
        # and keeps the first build on the revision resolved for that deployment.
        # Record pip arguments without installing anything or reaching a package index.
        python = root / "python"
        python.write_text('#!/bin/sh\necho "$@"\nexit "$PIP_STATUS"\n')
        python.chmod(0o755)

        def install(command, remote, target, pip_status=0):
            local = command.replace(url, remote).replace(path, target)
            return subprocess.run(["sh", "-c", local], cwd=root, capture_output=True, text=True,
                                  env={**os.environ, "GIT_ALLOW_PROTOCOL": "file",
                                       "PATH": f"{root}{os.pathsep}{os.environ['PATH']}", "PIP_STATUS": str(pip_status)})

        self.assertNotEqual(builds["first"], builds["next"])
        for version, command in builds.items():
            result = install(command, "source", version)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / version / "__init__.py").read_text(), version)
            self.assertFalse((root / version / ".git").exists())
            expected = "-m pip install -r next/requirements.txt" if version == "next" else ""
            self.assertEqual(result.stdout.strip(), expected)
        self.assertNotEqual(install(builds["next"], "source", "bad-pip", pip_status=1).returncode, 0)
        self.assertNotEqual(install(builds["next"], "missing", "bad-clone").returncode, 0)
        missing = builds["next"].replace(sha, "0" * 40)
        self.assertNotEqual(install(missing, "source", "bad-checkout").returncode, 0)

    def test_named_provider_secrets_do_not_capture_local_keys(self):
        """Include only enabled providers' named secrets, never local credential values."""
        import modal

        import comfyapp  # Load shared configuration before spying on this app's secrets.

        settings = {
            "GITHUB_SECRET_NAME": "github-for-test",
            "GEMINI_SECRET_NAME": " my-gemini ",
            "TYPESAFE_SECRET_NAME": "",  # An unused provider needs no Secret.
            "OPENROUTER_SECRET_NAME": "my-openrouter",
            ADAPTER_SECRET: "my-adapter",
            "GEMINI_API_KEY": "local-value-must-not-be-uploaded",
            "TYPESAFE_API_KEY": "local-value-must-not-enable-provider",
            "OPENROUTER_API_KEY": "local-value-must-not-be-uploaded",
            ADAPTER_TOKEN: "local-adapter-value-must-not-be-uploaded",
        }
        for enabled in (True, False):
            selection = (Settings(node_packs=tuple(NODE_PACKS), integrations=tuple(INTEGRATIONS))
                         if enabled else Settings())
            with self.subTest(enabled=enabled), \
                 patch("comfy_split.release.comfy_revision", return_value="a" * 40), \
                 patch.dict(os.environ, {**settings, **selection.environment()}), \
                 patch.object(modal.Secret, "from_name", wraps=modal.Secret.from_name) as named, \
                 patch.object(modal.Secret, "from_dict") as inline:
                app = runpy.run_path(str(Path(comfyapp.__file__).with_name("splitapp.py")))
            inline.assert_not_called()
            if enabled:
                self.assertEqual([secret.name for secret in app["provider_secrets"]],
                                 ["my-gemini", "my-openrouter", "my-adapter"])
                self.assertEqual([(call.args[0], call.kwargs["required_keys"])
                                  for call in named.call_args_list], [
                    ("my-gemini", ["GEMINI_API_KEY"]),
                    ("my-openrouter", ["OPENROUTER_API_KEY"]),
                    ("my-adapter", [ADAPTER_TOKEN]),
                    ("github-for-test", ["GITHUB_TOKEN"]),
                ])
            else:
                named.assert_not_called()
                self.assertEqual(app["provider_secrets"], [])

    def test_container_import_preserves_named_secret_dependencies(self):
        """Preserve release and secret identities at cold start while allowing a new deployment."""
        import modal

        import comfyapp

        image_env = {}
        image_updates = []
        original = modal.Image.env

        def capture(image, values):
            image_env.update(values)
            image_updates.append(values)
            return original(image, values)

        settings = {**Settings(node_packs=tuple(NODE_PACKS), integrations=tuple(INTEGRATIONS)).environment(),
                    REVISION_ENV: "",
                    "SPLIT_CPU_MEMORY_SNAPSHOT": "1",
                    "SPLIT_MODAL_MONTHLY_CREDIT_USD": "25.50",
                    "GITHUB_SECRET_NAME": "private-repos",
                    "GEMINI_SECRET_NAME": "provider-a", "TYPESAFE_SECRET_NAME": "",
                    "OPENROUTER_SECRET_NAME": "provider-b", ADAPTER_SECRET: "adapter",
                    "GEMINI_API_KEY": "must-not-be-baked", ADAPTER_TOKEN: "also-private"}
        path = str(Path(comfyapp.__file__).with_name("splitapp.py"))
        commits = ("a" * 40, "b" * 40)
        def deploy_release(sha):
            return patch("comfy_split.release.github_json", side_effect=[
                {"tag_name": "v1", "draft": False, "prerelease": False}, {"sha": sha}, {"sha": "d" * 40}])

        with patch.dict(os.environ, settings), patch.object(modal.Image, "env", capture), deploy_release(commits[0]):
            local = runpy.run_path(path)
        self.assertEqual(image_env[REVISION_ENV], commits[0])
        self.assertEqual([v["SPLIT_MODAL_MONTHLY_CREDIT_USD"] for v in image_updates
                          if v.get("SPLIT_CPU_MEMORY_SNAPSHOT") == "1"], ["25.50"])
        self.assertNotIn("must-not-be-baked", json.dumps(image_env))
        self.assertNotIn("also-private", json.dumps(image_env))
        for field, expected in (("SPLIT_GEMINI_BILLING_LABEL", "provider-a"),
                                ("SPLIT_OPENROUTER_BILLING_LABEL", "provider-b")):
            # Both CPU and GPU image layers must carry the same billing label.
            labels = [values[field] for values in image_updates if field in values]
            self.assertEqual(labels, [expected, expected])
        # A container has image env + injected credentials, but no local .env.
        # Import as a GPU container; the CPU snapshot additionally preloads its gateway.
        image_env.pop("SPLIT_CPU_MEMORY_SNAPSHOT", None)
        self.tela_release.assert_called_once_with()
        self.tela_release.reset_mock()
        with patch.dict(os.environ, image_env, clear=True), patch.object(modal, "is_local", return_value=False), \
             patch("comfy_split.release.github_json", side_effect=AssertionError("Cold start contacted GitHub")):
            remote = runpy.run_path(path)
        self.tela_release.assert_not_called()
        self.assertEqual(remote["COMFY_REVISION"], local["COMFY_REVISION"])
        self.assertEqual(remote["ACE_REFERENCE_REVISION"], local["ACE_REFERENCE_REVISION"])
        self.assertEqual(remote["DEPLOYMENT_ID"], local["DEPLOYMENT_ID"])
        with patch.dict(os.environ, settings), deploy_release(commits[1]):
            redeployed = runpy.run_path(path)
        self.assertEqual(redeployed["COMFY_REVISION"], commits[1])
        self.assertNotEqual(redeployed["DEPLOYMENT_ID"], local["DEPLOYMENT_ID"])
        for key in ("provider_secrets", "github_secrets"):
            self.assertEqual([secret.name for secret in remote[key]], [secret.name for secret in local[key]])

    def test_registered_sources_have_immutable_pins(self):
        for name, source in (*EXTENSIONS.items(), *INTEGRATIONS.items()):
            with self.subTest(extension=name):
                self.assertRegex(source["revision"], r"^[0-9a-f]{40}$")
                self.assertNotEqual(source["revision"], "0" * 40)
                self.assertTrue(source["distribution"])
                self.assertTrue(source["module"])
                self.assertTrue(source["factory"])

    def test_selected_packages_share_build_path_and_limit_runtime_credentials(self):
        """Install selected private packages at immutable revisions with only their required secrets."""
        import modal

        import comfyapp  # noqa: F401 - initialize the base image before spying on split's install
        for name, source in (*EXTENSIONS.items(), *INTEGRATIONS.items()):
            environment = {**Settings().environment(), "GITHUB_SECRET_NAME": "extension-reader"}
            if "setting" in source:
                environment[source["setting"]] = "on"
            else:
                environment["SPLIT_EXTENSIONS"] = name
            secrets = {key: "runtime-secret-" + str(i) for i, (key, _) in enumerate(source.get("secrets", []))}
            with self.subTest(extension=name), patch.dict(os.environ, {**environment, **secrets}), \
                 patch("comfy_split.release.comfy_revision", return_value="a" * 40), \
                 patch.object(modal.Image, "pip_install_private_repos", autospec=True,
                              side_effect=lambda image, *a, **kw: image) as install:
                app = runpy.run_path(str(ROOT / "splitapp.py"))
            self.assertEqual(app["github_secrets"], [])
            self.assertEqual([s.name for s in app["provider_secrets"]], list(secrets.values()))
            self.assertEqual(install.call_count, 1)
            self.assertEqual(install.call_args.args[1:],
                             (f"github.com/{source['repository']}@{source['revision']}",))
            self.assertEqual([secret.name for secret in install.call_args.kwargs["secrets"]], ["extension-reader"])
            self.assertEqual(install.call_args.kwargs["extra_options"], "--no-deps")

    def test_referenced_nodes_share_their_adapter_pin(self):
        for source in INTEGRATIONS.values():
            if source in NODE_SOURCES.values():
                self.assertEqual(node_revision(source["repository"]), source["revision"])

    def test_media_delivery_secret_is_attached_only_to_ui(self):
        import modal
        import comfyapp

        definitions = {}
        raw_functions = {}
        image_env = {}
        original = modal.App.function
        original_cls = modal.App.cls
        original_env = modal.Image.env

        def capture_env(image, values):
            result = original_env(image, values)
            image_env[result] = values
            return result

        def capture(app, *args, **kwargs):
            decorate = original(app, *args, **kwargs)
            def register(fn):
                raw = fn._get_raw_f() if hasattr(fn, "_get_raw_f") else fn
                if hasattr(raw, "__name__"):
                    definitions[raw.__name__] = kwargs
                    raw_functions[raw.__name__] = raw
                return decorate(fn)
            return register

        def capture_cls(app, *args, **kwargs):
            decorate = original_cls(app, *args, **kwargs)
            def register(cls):
                definitions[cls.__name__] = kwargs
                return decorate(cls)
            return register

        with (patch.dict(os.environ, {**PLAIN, "SPLIT_MEDIA_DELIVERY_SECRET": "media-delivery-secret"}),
              patch.object(modal.App, "function", capture),
              patch.object(modal.App, "cls", capture_cls),
              patch.object(modal.Image, "env", capture_env),
              patch.object(modal.Secret, "from_name", wraps=modal.Secret.from_name) as named,
              patch("comfy_split.release.comfy_revision", return_value="a" * 40)):
            runpy.run_path(str(Path(comfyapp.__file__).with_name("splitapp.py")))
        self.assertEqual([(c.args[0], c.kwargs["required_keys"]) for c in named.call_args_list],
                         [("media-delivery-secret", ["MEDIA_DELIVERY"])])
        self.assertEqual([s.name for s in definitions["ui"]["secrets"]], ["media-delivery-secret"])
        self.assertEqual(image_env[definitions["ui"]["image"]]["SPLIT_TELA_VERSION"], "v0.5.18")
        for worker_name in ("GpuWorker", "gpu_worker_l4", "gpu_worker_l40s", "cpu_worker",
                            "tela_worker_rtx", "tela_worker_l40s", "sdcpp_worker_rtx", "sdcpp_worker_l40s", "flashvsr_worker", "relayvsr_worker"):
            self.assertEqual(definitions[worker_name]["secrets"], [])
        self.assertNotIn("seedvr2_worker", definitions)
        for name, device in (("flashvsr_worker", "L40S"), ("relayvsr_worker", "L40S")):
            upscale = definitions[name]
            self.assertEqual(upscale["gpu"], device)
            self.assertTrue(upscale["block_network"])
            self.assertEqual(upscale["min_containers"], 0)
            self.assertEqual(set(upscale["volumes"]), {MOUNTS[k] for k in ("input", "output", "data")})
        for worker_name, expected_gpu in (("tela_worker_rtx", "RTX-PRO-6000"), ("tela_worker_l40s", "L40S"),
                                           ("sdcpp_worker_rtx", "RTX-PRO-6000"), ("sdcpp_worker_l40s", "L40S")):
            self.assertEqual(definitions[worker_name]["gpu"], expected_gpu)
            self.assertTrue(definitions[worker_name]["block_network"])
            self.assertNotIn("enable_memory_snapshot", definitions[worker_name])
            self.assertNotIn(MOUNTS["environment"], definitions[worker_name]["volumes"])
            self.assertEqual(raw_functions[worker_name].__module__, "comfy_split." + worker_name.split("_")[0])
            worker_env = image_env[definitions[worker_name]["image"]]
            self.assertEqual(worker_env["SPLIT_APP"], "comfyui-split")
            self.assertIn("SPLIT_VOLUMES", worker_env)

    def test_tela_worker_module_imports_without_gateway_or_comfy_dependencies(self):
        """Lightweight tela containers must boot without aiohttp, dotenv, PIL, comfyapp or splitapp."""
        script = '''
import sys

class ForbidHeavyDeps:
    BLOCKED = frozenset({"aiohttp", "dotenv", "PIL", "comfyapp", "splitapp"})
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".", 1)[0] in self.BLOCKED:
            raise ModuleNotFoundError(f"Blocked in tela container: {fullname}")
        return None

sys.meta_path.insert(0, ForbidHeavyDeps())
from comfy_split import tela
assert callable(tela.tela_worker_rtx)
assert callable(tela.tela_worker_l40s)
'''
        result = subprocess.run([sys.executable, "-c", script], cwd=ROOT,
            text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
