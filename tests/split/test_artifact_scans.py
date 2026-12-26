import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from comfy_split import manager_scan, node_scan, workflow_scan
from comfy_split.artifact_scan import scan_model


class ArtifactScanTests(unittest.TestCase):
    def test_native_model_queue_failure_keeps_partial_download_private(self):
        with tempfile.TemporaryDirectory() as directory:
            mount = Path(directory) / "mounted-models"
            models = Path(directory) / "models"
            models.mkdir()
            mount.symlink_to(models, target_is_directory=True)
            dest = mount / "loras" / "model.gguf"
            dest.parent.mkdir()
            dest.write_bytes(b"previous")
            results = SimpleNamespace(OperationResult=SimpleNamespace(success=SimpleNamespace(value="success")))

            @manager_scan.checked_model_install
            async def native_download(params, stage):
                Path(stage(str(dest))).write_bytes(b"incomplete")
                if params == "raise":
                    raise RuntimeError("transfer interrupted")
                return "native download failed"

            with (patch.dict(manager_scan.MOUNTS, models=str(mount)),
                  patch.dict("sys.modules", {"comfyui_manager.data_models": results}),
                  patch.object(manager_scan, "require_clean") as scanner):
                self.assertEqual(asyncio.run(native_download(None)), "native download failed")
                self.assertIn("transfer interrupted", asyncio.run(native_download("raise")))
            scanner.assert_not_called()
            self.assertEqual(dest.read_bytes(), b"previous")
            self.assertEqual(list((models / ".split-mcp-downloads").iterdir()), [])

    def test_manager_checks_staged_hub_bytes_before_replacing_a_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / "loras/model.gguf"
            dest.parent.mkdir()
            dest.write_bytes(b"previous")
            params = SimpleNamespace(url="https://huggingface.co/example/model/resolve/refs%2Ftest/dir/sample%20a.gguf")
            results = SimpleNamespace(OperationResult=SimpleNamespace(success=SimpleNamespace(value="ok")))
            data = b"downloaded"
            digest = hashlib.sha256(data).hexdigest()
            source = {"repo_id": "example/model", "filename": "dir/sample a.gguf", "revision": "a" * 40,
                      "etag": digest, "size_bytes": len(data)}

            @manager_scan.checked_model_install
            async def native_download(params, stage):
                Path(stage(str(dest))).write_bytes(data)
                return "ok"

            write_receipt = manager_scan.model_provenance.write_receipt

            def record_before_publish(root, destination, record):
                self.assertEqual(destination.read_bytes(), b"previous")
                write_receipt(root, destination, record)

            with (patch.dict(manager_scan.MOUNTS, models=directory),
                  patch.dict("sys.modules", {"comfyui_manager.data_models": results}),
                  patch.object(manager_scan, "require_clean"),
                  patch.object(manager_scan.model_provenance, "source_metadata") as metadata,
                  patch.object(manager_scan.model_provenance, "write_receipt", side_effect=record_before_publish)):
                metadata.return_value = {**source, "etag": "0" * 64}
                self.assertIn("checksum mismatch", asyncio.run(native_download(params)))
                self.assertEqual(dest.read_bytes(), b"previous")
                self.assertFalse((root / ".model-provenance").exists())
                metadata.reset_mock()
                metadata.return_value = source
                self.assertEqual(asyncio.run(native_download(params)), "ok")
                metadata.assert_called_once_with("example/model", "dir/sample a.gguf", "refs/test")
            self.assertEqual(dest.read_bytes(), data)
            receipt = manager_scan.model_provenance.receipt_path(root, "loras/model.gguf", digest)
            self.assertEqual(json.loads(receipt.read_text()), {**source, "sha256": digest})

    def test_manager_publishes_non_hub_model_after_static_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / "model.gguf"
            params = SimpleNamespace(url="https://example.org/model.gguf")
            results = SimpleNamespace(OperationResult=SimpleNamespace(success=SimpleNamespace(value="ok")))

            @manager_scan.checked_model_install
            async def native_download(params, stage):
                Path(stage(str(dest))).write_bytes(b"downloaded")
                return "ok"

            with (patch.dict(manager_scan.MOUNTS, models=directory),
                  patch.dict("sys.modules", {"comfyui_manager.data_models": results}),
                  patch.object(manager_scan, "require_clean") as scanner,
                  patch.object(manager_scan.model_provenance, "source_metadata") as metadata):
                self.assertEqual(asyncio.run(native_download(params)), "ok")
            scanner.assert_called_once()
            metadata.assert_not_called()
            self.assertEqual(dest.read_bytes(), b"downloaded")
            self.assertFalse((root / ".model-provenance").exists())

    def test_compiled_only_node_is_rejected_before_running_source_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "node.pyd").touch()
            with self.assertRaisesRegex(ValueError, "unsupported precompiled code"):
                node_scan.require_clean_node(directory)

    def test_editor_graph_includes_nested_nodes_and_ignores_note_text(self):
        graph = {"nodes": [{"type": "MarkdownNote", "widgets_values": ["Python and shell"]},
                           {"type": "sub"}, {"type": "MissingNode"}],
                 "definitions": {"subgraphs": [{"id": "sub", "nodes": [{"type": "SaveImage"}]}]}}
        self.assertEqual(workflow_scan.inspect_graph(graph, editor=True),
                         ({"MarkdownNote", "sub", "SaveImage", "MissingNode"}, {"sub"}))
        graph["definitions"]["subgraphs"][0]["nodes"] = [{"type": "Exec Python Code Script"}]
        with self.assertRaisesRegex(ValueError, "Exec Python Code Script"):
            workflow_scan.inspect_graph(graph, editor=True)
        with self.assertRaisesRegex(ValueError, "Custom"):
            workflow_scan.check_declared_inputs({"Custom"}, {"Custom": {"input": {"required": {"python_code": []}}}})

    def test_failed_scanner_and_unsupported_model_stop_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "model.gguf"
            p.touch()
            with patch("subprocess.run", side_effect=FileNotFoundError("missing scanner")):
                self.assertEqual(scan_model(p)["verdict"], "ERROR")
            self.assertEqual(scan_model(p, "model.unknown")["verdict"], "ERROR")

    def test_radar_reports_evidence_instead_of_sanitizing(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "model.gguf"
            p.write_bytes(b"unchanged")
            def run(command, **kwargs):
                output = Path(command[command.index("--json") + 1])
                output.write_text(json.dumps({"results": [{"verdict": "SUSPICIOUS", "files_not_scanned": [],
                    "files": [{"verdict": "SUSPICIOUS", "overlay_bytes": 12}]}]}))
                return Mock(returncode=2)
            with patch("subprocess.run", side_effect=run):
                row = scan_model(p)
            self.assertEqual(row["verdict"], "SUSPICIOUS")
            self.assertEqual(row["findings"], [{"overlay_bytes": 12}])
            self.assertEqual(p.read_bytes(), b"unchanged")

    def test_registry_rejection_keeps_previous_node_before_install_hook(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest = root / "custom_nodes" / "pack"
            dest.mkdir(parents=True)
            old = dest / "__init__.py"
            old.write_text("VALUE = 1")
            archive = root / "pack.zip"
            with ZipFile(archive, "w") as z:
                z.writestr("__init__.py", "VALUE = 2")
                z.writestr("install.py", "# inert test fixture")
            def extract(file, directory):
                with ZipFile(file) as z:
                    z.extractall(directory)
                    return z.namelist()
            with patch.object(manager_scan, "require_clean_node", side_effect=ValueError("review node")):
                with self.assertRaisesRegex(ValueError, "review node"):
                    manager_scan.checked_extract(extract)(archive, dest)
            self.assertEqual(old.read_text(), "VALUE = 1")
            self.assertFalse((dest / "install.py").exists())

    def test_rejected_git_update_leaves_checkout_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "custom_nodes" / "pack"
            dest.mkdir(parents=True)
            (dest / "__init__.py").write_text("VALUE = 1")
            failure = SimpleNamespace(
                returncode=1,
                stderr=b"Traceback (most recent call last):\nModuleNotFoundError: No module named 'guarddog'\n",
            )
            with patch("subprocess.run", return_value=failure), self.assertRaises(ValueError) as error:
                with manager_scan.checked_checkout(dest) as staged:
                    (Path(staged) / "__init__.py").write_text("VALUE = 2")
            self.assertEqual(str(error.exception).splitlines()[0],
                             "Node scan failed: ModuleNotFoundError: No module named 'guarddog'")
            self.assertEqual((dest / "__init__.py").read_text(), "VALUE = 1")
