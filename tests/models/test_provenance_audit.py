import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts.audit_model_provenance import compare


class ProvenanceAuditTests(unittest.TestCase):
    def test_pinned_manifest_overrides_receipts_and_failures_are_distinct(self):
        revision, digest = "a" * 40, "1" * 64
        source = {"repo_id": "example/repo", "revision": revision, "filename": "weight"}
        rows = [{"path": name, "sha256": digest} for name in
                ("match", "mismatch", "unknown", "missing", "private")]
        rows[0]["receipt"] = source
        rows[1].update(receipt=source, sha256="2" * 64)
        api = Mock()
        api.model_info.side_effect = [
            SimpleNamespace(sha=revision, siblings=[
                SimpleNamespace(rfilename="weight", lfs=SimpleNamespace(sha256=digest))]),
            OSError("offline")]
        refs = {"mismatch": source, "missing": {**source, "filename": "absent"},
                "private": {**source, "repo_id": "example/private"}}
        with patch.dict(sys.modules, huggingface_hub=SimpleNamespace(HfApi=lambda: api)):
            result = compare.local(rows, refs)
        self.assertEqual(result["counts"], dict(matched=1, mismatch=1, unknown=1, error=2))
        self.assertEqual([row.get("basis") for row in rows[:2]], ["receipt", "manifest"])
        self.assertEqual(api.model_info.call_count, 2)
