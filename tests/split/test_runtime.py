import asyncio
import json
import os
import signal
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from comfy_split import node_packs, runtime
from comfy_split.gateway_access import ENV as GATEWAY_TOKEN_ENV
from comfy_split.config import NODE_PACKS, Settings
from comfy_split.extension_sources import INTEGRATIONS

ADAPTER_TOKEN = next(iter(INTEGRATIONS.values()))["secrets"][0][1]


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_parallel_and_cached_outputs_keep_their_own_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runtime, "OUTPUT", Path(tmp) / "shared"):
            shared = runtime.OUTPUT
            shared.mkdir()
            (shared / "previous.png").write_bytes(b"previous")
            tags = {}
            for job, content, ts in (("first", b"A", 1796374800), ("second", b"B", 1796374800)):
                tag = runtime.output_tag(job, at=ts)
                tags[job] = tag
                process = runtime.ComfyProcess("gpu", 8188)
                process.output_directory = Path(tmp) / job
                process.output_directory.mkdir()
                process.stage_output_inputs({"1": {"inputs": {"image": "previous.png [output]"}}})
                before = process.output_snapshot()
                folder = process.output_directory / "nested"
                folder.mkdir()
                (folder / "same.png").write_bytes(content)
                (folder / "sidecar.txt").write_text(job)
                native = {"type": "output", "filename": "same.png", "subfolder": "nested"}
                refs = {}
                output = process.durable_outputs(native, tag, refs)
                process.publish_outputs(tag, before, refs)
                self.assertEqual(output["subfolder"], f"{tag[0]}/nested")
                self.assertEqual(output["filename"], f"{tag[1]}same.png")
                self.assertEqual((shared / output["subfolder"] / output["filename"]).read_bytes(), content)
                self.assertFalse((shared / tag[0] / f"{tag[1]}previous.png").exists())
            cached_tag, cached_refs = runtime.output_tag("cached", at=1796374801), {}
            process.durable_outputs(native, cached_tag, cached_refs)
            process.publish_outputs(cached_tag, process.output_snapshot(), cached_refs)
            self.assertEqual((shared / cached_tag[0] / "nested" / f"{cached_tag[1]}same.png").read_bytes(), b"B")
            self.assertFalse((shared / cached_tag[0] / "nested" / f"{cached_tag[1]}sidecar.txt").exists())
            self.assertEqual((shared / tags["first"][0] / "nested" / f"{tags['first'][1]}same.png").read_bytes(), b"A")
            self.assertEqual((shared / tags["second"][0] / "nested" / f"{tags['second'][1]}sidecar.txt").read_text(), "second")
            # A cached VideoHelperSuite node reuses its earlier video and metadata PNG; both are published.
            (folder / "clip.mp4").write_bytes(b"video")
            (folder / "clip.png").write_bytes(b"meta")
            vhs_tag, vhs_refs = runtime.output_tag("vhs", at=1796374802), {}
            vhs = process.durable_outputs({"type": "output", "subfolder": "nested", "filename": "clip.mp4",
                                           "workflow": "clip.png"}, vhs_tag, vhs_refs)
            # VHS names a metadata PNG even when it saved none; that must not fail publication.
            process.durable_outputs({"type": "output", "subfolder": "nested", "filename": "clip.mp4",
                                     "workflow": "unsaved.png"}, vhs_tag, vhs_refs)
            process.publish_outputs(vhs_tag, process.output_snapshot(), vhs_refs)
            self.assertEqual((shared / vhs["subfolder"] / vhs["workflow"]).read_bytes(), b"meta")
            # ComfyUI counts per folder, so a root save and a %date% save share a name: both survive,
            # in one date folder, and the later one carries a digest.
            same_tag, same_refs = runtime.output_tag("same", at=1796374803), {}
            date_dir, prefix = same_tag
            (process.output_directory / date_dir).mkdir()
            before = process.output_snapshot()
            (process.output_directory / "ComfyUI_00001_.png").write_bytes(b"root")
            (process.output_directory / date_dir / "ComfyUI_00001_.png").write_bytes(b"dated")
            saved = [process.durable_outputs({"type": "output", "subfolder": sub, "filename": "ComfyUI_00001_.png"},
                                             same_tag, same_refs) for sub in ("", date_dir)]
            process.publish_outputs(same_tag, before, same_refs)
            self.assertEqual([s["subfolder"] for s in saved], [date_dir, date_dir])
            self.assertEqual(saved[0]["filename"], f"{prefix}ComfyUI_00001_.png")
            self.assertRegex(saved[1]["filename"], rf"^{prefix}[0-9a-f]{{6}}_ComfyUI_00001_\.png$")
            self.assertEqual([(shared / date_dir / s["filename"]).read_bytes() for s in saved], [b"root", b"dated"])
            # A workflow date folder from another day (e.g. UTC %year%-%month%-%day%) is reused, not nested.
            self.assertEqual(runtime.published_path(same_tag, Path("2000-01-01/clip.mp4")),
                             Path("2000-01-01") / f"{prefix}clip.mp4")
            prefix = tags["first"][1]
            long_target = runtime.published_path(tags["first"], Path("a" * 260 + ".png"))
            self.assertLessEqual(len(long_target.name.encode()), 255)
            # An extension that leaves no room for the stem is dropped rather than overflowing the limit.
            # Use a real-length (8-character) job ID so the 16-byte prefix forces truncation.
            job_tag = runtime.output_tag("12345678", at=1796374800)
            self.assertLessEqual(len(runtime.published_path(job_tag, Path("あ." + "x" * 237)).name.encode()), 255)
            self.assertTrue(long_target.name.startswith(prefix) and long_target.name.endswith(".png"))
            # Truncation keeps ComfyUI's trailing batch counter, so batch outputs stay distinct.
            batch = {runtime.published_path(tags["first"], Path("あ" * 80 + f"_{i:05}_.png")) for i in (1, 2)}
            self.assertEqual(len(batch), 2)

    async def test_candidate_archive_failure_still_terminates_and_reaps_process(self):
        """Candidate archive errors must still allow forced termination and process reaping."""
        process = runtime.ComfyProcess("candidate", 8190)
        child = SimpleNamespace(pid=123, returncode=None,
                                wait=AsyncMock(side_effect=[asyncio.TimeoutError(), 0]))
        process.process, process.version = child, "env-failed"
        with patch.object(process, "archive_temp", side_effect=OSError("archive failed")), \
                patch.object(runtime.os, "killpg") as kill, \
                self.assertLogs("comfy_split.runtime", level="ERROR"):
            await process.stop()
        self.assertEqual(kill.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
        self.assertEqual(child.wait.await_count, 2)
        self.assertIsNone(process.process)
        self.assertIsNone(process.version)

    async def test_execution_process_archive_failure_remains_visible_before_stop(self):
        """Execution roles must propagate archive failures before terminating their process."""
        for role in ("cpu", "gpu", "cpu_worker"):
            with self.subTest(role=role):
                process = runtime.ComfyProcess(role, 8187)
                child = SimpleNamespace(pid=123, returncode=None, wait=AsyncMock())
                process.process = child
                with patch.object(process, "archive_temp", side_effect=OSError("archive failed")), \
                        patch.object(runtime.os, "killpg") as kill:
                    with self.assertRaisesRegex(OSError, "archive failed"):
                        await process.stop()
                kill.assert_not_called()
                child.wait.assert_not_awaited()
                self.assertIs(process.process, child)

    async def test_cpu_and_gpu_use_same_snapshot_only_when_enabled_without_git_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environments = root / "environments"
            source = environments / "env-snapshot"
            (source / "comfy/custom_nodes").mkdir(parents=True)
            (source / node_packs.DIRECTORY).mkdir()
            for name in node_packs.NODE_NAMES:
                (source / node_packs.DIRECTORY / name).mkdir()
            template = root / "template"
            (template / "custom_nodes").mkdir(parents=True)
            (template / "main.py").write_text("# main\n")
            user = root / "user"
            user.mkdir()
            provider_keys = {"GEMINI_API_KEY": "gemini-from-modal",
                             "TYPESAFE_API_KEY": "typesafe-from-modal",
                             "OPENROUTER_API_KEY": "openrouter-from-modal",
                             ADAPTER_TOKEN: "adapter-from-modal"}
            def local_path(value):
                return root / value.lstrip("/") if value in {"/models", "/data/input", "/data/output"} else Path(value)
            allocator = "PYTORCH_CUDA_ALLOC_CONF"
            modern_allocator = "PYTORCH_ALLOC_CONF"
            for mode, preset in (("on", {}), ("off", {}), ("gemini", {}),
                                 ("on", {allocator: "max_split_size_mb:128"}),
                                 ("on", {modern_allocator: "expandable_segments:False"})):
                packs = tuple(NODE_PACKS) if mode == "on" else (("gemini",) if mode == "gemini" else ())
                selection = Settings(node_packs=packs).environment()
                for role in (("gpu",) if preset else ("cpu", "candidate", "gpu", "cpu_worker")):
                    process = runtime.ComfyProcess(role, 8187)
                    process.root = root / f"{mode}-{role}"
                    process.temp_root = process.root / "temporary"
                    process.log = root / f"{mode}-{role}.log"
                    launch = AsyncMock(side_effect=RuntimeError("captured launch"))
                    with patch.object(runtime, "ENVIRONMENTS", environments), patch.object(runtime, "OUTPUT", root / "data/output"), \
                         patch.object(runtime, "TEMPLATE", template), patch.object(runtime, "USER", user), \
                         patch.object(runtime, "Path", side_effect=local_path), \
                         patch.dict(os.environ, {**selection,
                                                node_packs.TOKEN_ENV: "not-for-comfy",
                                                GATEWAY_TOKEN_ENV: "not-for-comfy",
                                                "MEDIA_DELIVERY": "not-for-comfy",
                                                "MEDIA_DELIVERY_API_ORIGIN": "https://api.example.invalid",
                                                **provider_keys}), \
                         patch.object(runtime.asyncio, "create_subprocess_exec", launch), \
                         self.assertRaisesRegex(RuntimeError, "captured launch"):
                        os.environ.pop(allocator, None)
                        os.environ.pop(modern_allocator, None)
                        os.environ.update(preset)
                        await process.start("env-snapshot", cpu=role != "gpu")
                    command = launch.call_args.args
                    expected = preset
                    if not preset and role == "gpu" and "magi2" in packs:
                        expected = {allocator: "expandable_segments:True"}
                    env = launch.call_args.kwargs["env"]
                    self.assertEqual({key: env[key] for key in (allocator, modern_allocator) if key in env}, expected)
                    self.assertEqual("--cpu" in command, role != "gpu")
                    self.assertEqual(launch.call_args.kwargs["env"]["SPLIT_CPU"],
                                     "1" if role in {"cpu", "candidate"} else "0")
                    self.assertNotIn(node_packs.TOKEN_ENV, launch.call_args.kwargs["env"])
                    self.assertNotIn(GATEWAY_TOKEN_ENV, launch.call_args.kwargs["env"])
                    self.assertNotIn("MEDIA_DELIVERY", launch.call_args.kwargs["env"])
                    self.assertNotIn("MEDIA_DELIVERY_API_ORIGIN", launch.call_args.kwargs["env"])
                    self.assertEqual({key: launch.call_args.kwargs["env"][key] for key in provider_keys},
                                     provider_keys)
                    config = Path(command[command.index("--extra-model-paths-config") + 1])
                    if mode != "off":
                        self.assertEqual(json.loads(config.read_text())["managed"]["custom_nodes"],
                                         str(process.root / "managed-nodes"))
                        selected = node_packs.NODE_NAMES if mode == "on" else {"ComfyUI-GeminiTools"}
                        self.assertEqual({p.name for p in (process.root / "managed-nodes").iterdir()}, selected)
                        for name in selected:
                            self.assertEqual((process.root / "managed-nodes" / name).resolve(),
                                             (source / node_packs.DIRECTORY / name).resolve())
                    else:
                        self.assertEqual(config.name, "extension_paths.yaml")

                    if mode == "off" and role in {"candidate", "cpu_worker", "gpu"}:
                        for guard in (False, True, None):
                            with self.subTest(role=role, guard=guard):
                                process.version = None
                                process.process = None
                                response = AsyncMock()
                                response.__aenter__.return_value = SimpleNamespace(
                                    status=200, json=AsyncMock(return_value={"cpu_guard": guard}))
                                client = AsyncMock()
                                client.__aenter__.return_value = client
                                client.get = Mock(return_value=response)
                                with (patch.object(runtime, "ENVIRONMENTS", environments),
                                      patch.object(runtime, "OUTPUT", root / "data/output"),
                                      patch.object(runtime, "TEMPLATE", template),
                                      patch.object(runtime, "USER", user),
                                      patch.object(runtime, "Path", side_effect=local_path),
                                      patch.dict(os.environ, selection),
                                      patch.object(runtime.asyncio, "create_subprocess_exec",
                                                   AsyncMock(return_value=SimpleNamespace(returncode=None))),
                                      patch.object(runtime, "ClientSession", return_value=client),
                                      patch.object(process, "stop", AsyncMock())):
                                    if guard is (role == "candidate"):
                                        await process.start("env-snapshot", cpu=role != "gpu", isolated_output=role == "gpu")
                                        self.assertEqual(process.version, "env-snapshot")
                                        paths = [c.args[0].removeprefix(process.url) for c in client.get.call_args_list]
                                        self.assertEqual(paths, ["/_split/ready"] if role == "gpu" else
                                                         ["/object_info", "/_split/catalog"])
                                    else:
                                        expected = ("CPU execution guard did not load" if role == "candidate"
                                                    else "Execution worker unexpectedly has the CPU guard")
                                        with self.assertRaisesRegex(RuntimeError, expected):
                                            await process.start("env-snapshot", cpu=role != "gpu", isolated_output=role == "gpu")
