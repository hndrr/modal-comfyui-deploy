import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from comfy_split.model_provenance import receipt_path, write_receipt
from scripts import audit_model_provenance as audit_module
from scripts.audit_model_provenance import compare, hash_one


class ProvenanceAuditTests(unittest.TestCase):
    def test_pinned_manifest_overrides_receipts_and_failures_are_distinct(self):
        revision, digest = "a" * 40, "1" * 64
        source = {"repo_id": "example/repo", "revision": revision, "filename": "weight"}
        rows = [{"path": name, "sha256": digest} for name in
                ("match", "mismatch", "unknown", "missing", "private", "invalid")]
        rows[0]["receipt"] = source
        rows[1].update(receipt={**source, "filename": "other-weight"}, sha256="2" * 64)
        rows[-1]["receipt"] = source
        api = Mock()
        api.model_info.side_effect = [
            SimpleNamespace(sha=revision, siblings=[
                SimpleNamespace(rfilename="weight", lfs=SimpleNamespace(sha256=digest))]),
            OSError("offline")]
        refs = {"mismatch": source, "missing": {**source, "filename": "absent"},
                "private": {**source, "repo_id": "example/private"}, "invalid": None}
        with patch.dict(sys.modules, huggingface_hub=SimpleNamespace(HfApi=lambda: api)):
            result = compare.local(rows, refs)
        self.assertEqual(result["counts"], dict(matched=1, mismatch=1, unknown=1, error=3))
        self.assertEqual([row.get("basis") for row in rows[:2]], ["receipt", "manifest"])
        self.assertEqual(rows[-1]["status"], "error")
        self.assertEqual(rows[-1]["basis"], "manifest")
        self.assertEqual(api.model_info.call_count, 2)

    def test_hash_reads_receipt_and_rejects_invalid_model_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            model = root / "weight"
            model.write_bytes(b"model")
            digest = hashlib.sha256(b"model").hexdigest()
            source = {"repo_id": "example/repo", "revision": "a" * 40, "filename": "weight"}
            write_receipt(root, model, {**source, "sha256": digest})
            (root / "link").symlink_to(model)
            (root / ".hidden").touch()
            with patch.object(audit_module, "MODEL_ROOT", root):
                self.assertEqual(hash_one.local("weight"), {
                    "path": "weight", "sha256": digest, "size_bytes": 5, "receipt": source})
                receipt_path(root, "weight", digest).write_text("{")
                measured = {"path": "weight", "sha256": digest, "size_bytes": 5}
                corrupt = hash_one.local("weight")
                self.assertIn("Invalid model provenance receipt", corrupt.pop("error"))
                self.assertEqual(corrupt, measured)
                self.assertEqual(hash_one.local("weight", use_receipt=False), measured)
                for path in ("link", ".hidden", str(model)):
                    with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Invalid model path"):
                        hash_one.local(path)

    def test_audit_rejects_manifest_paths_outside_inventory_before_hashing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inventory, manifest = root / "inventory.json", root / "sources.json"
            inventory.write_text(json.dumps({"results": [{"path": "weight"}]}))
            manifest.write_text(json.dumps({"unlisted": None}))
            with (patch.object(audit_module, "hash_one") as worker,
                  self.assertRaisesRegex(ValueError, "outside the selected inventory")):
                audit_module.audit(str(root / "out.json"), str(inventory), str(manifest))
            worker.map.assert_not_called()

    def test_audit_skips_receipts_for_manifest_paths_and_writes_report_before_failure(self):
        paths = ["with-source", "without-source"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inventory, manifest = root / "inventory.json", root / "sources.json"
            inventory.write_text(json.dumps({"results": [{"path": p} for p in paths]}))
            manifest.write_text(json.dumps({"with-source": {
                "repo_id": "example/repo", "revision": "a" * 40, "filename": "weight"}}))
            for status in ("error", "mismatch"):
                with (self.subTest(status=status), patch.object(audit_module, "hash_one") as worker,
                      patch.object(audit_module, "compare") as comparison):
                    worker.map.return_value = [{"path": p, "sha256": "1" * 64} for p in paths]
                    report = {"results": [{"path": paths[0], "status": status},
                                          {"path": paths[1], "status": "unknown"}],
                              "counts": {status: 1, "unknown": 1}}
                    comparison.remote.return_value = report
                    output = root / f"{status}.json"
                    with self.assertRaises(SystemExit) as exit_status:
                        audit_module.audit(str(output), str(inventory), str(manifest))
                    self.assertEqual(exit_status.exception.code, 1)
                    worker.map.assert_called_once_with(paths, [False, True], return_exceptions=True)
                    self.assertEqual(json.loads(output.read_text()), report)
