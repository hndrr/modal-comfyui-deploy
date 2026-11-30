import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from comfy_split import manager_scan, node_scan, workflow_scan
from comfy_split.artifact_scan import scan_model


class ArtifactScanTests(unittest.TestCase):
    def test_compiled_only_node_is_rejected_before_running_source_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "node.pyd").touch()
            with self.assertRaisesRegex(ValueError, "unsupported precompiled code"):
                node_scan.require_clean_node(directory)

    def test_editor_graph_includes_nested_nodes_and_ignores_note_text(self):
        graph = {"nodes": [{"type": "MarkdownNote", "widgets_values": ["Python and shell"]},
                           {"type": "sub"}, {"type": "MissingNode"}],
                 "definitions": {"subgraphs": [{"id": "sub", "nodes": [{"type": "SaveImage"}]}]}}
        self.assertEqual(workflow_scan.inspect_graph(graph, editor=True), {"SaveImage", "MissingNode"})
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
                    manager_scan.extract_node(extract, archive, dest)
            self.assertEqual(old.read_text(), "VALUE = 1")
            self.assertFalse((dest / "install.py").exists())

    def test_rejected_git_update_leaves_checkout_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "custom_nodes" / "pack"
            dest.mkdir(parents=True)
            (dest / "__init__.py").write_text("VALUE = 1")
            def pull(staged):
                (Path(staged) / "__init__.py").write_text("VALUE = 2")
            with patch.object(manager_scan, "require_clean_node", side_effect=ValueError("review node")):
                with self.assertRaisesRegex(ValueError, "review node"):
                    manager_scan.update_node(pull, dest)
            self.assertEqual((dest / "__init__.py").read_text(), "VALUE = 1")
