import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from aiohttp import web
from modal.types import InputStatus

from comfy_split import split_admin
from tests.split.support import remote_mock


class ModalDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.job = {"id": str(uuid4()), "status": "running", "call_id": "fc-current"}
        self.data = {"jobs": {self.job["id"]: self.job}, "retired_jobs": {}}
        self.control = SimpleNamespace(journal=SimpleNamespace(data=self.data))

    async def test_workspace_credit_estimate_uses_only_applied_credit(self):
        summary = SimpleNamespace(
            start=datetime(2025, 3, 1, tzinfo=timezone.utc), end=datetime(2025, 4, 1, tzinfo=timezone.utc),
            metered_cost=Decimal("26.125"), billed_cost=Decimal(0),
            adjustments={"Credits": Decimal("-12.75"), "Free Storage": Decimal("-13.25"),
                         "Network Egress Allowance": Decimal("-0.125")})
        workspace = SimpleNamespace(billing=SimpleNamespace(summary=remote_mock(summary)))
        self.enterContext(patch("modal.Workspace.from_context", return_value=workspace))
        for setting, remaining, reason in [
            ("20", "7.25", None), ("10", "0", None), ("", None, "monthly_allowance_unset"),
            ("NaN", None, "invalid_monthly_allowance"),
        ]:
            with self.subTest(setting=setting), patch.dict(os.environ, SPLIT_MODAL_MONTHLY_CREDIT_USD=setting):
                result = await split_admin.handle(self.control, "get_modal_billing", {})
                self.assertEqual(result["estimated_remaining_usd"], remaining)
                self.assertEqual(result["estimate_unavailable_reason"], reason)
                self.assertEqual(result["applied_credits_usd"], "12.75")
                self.assertEqual(result["adjustments_usd"]["Free Storage"], "-13.25")
        del summary.adjustments["Credits"]
        with patch.dict(os.environ, SPLIT_MODAL_MONTHLY_CREDIT_USD="30"):
            result = await split_admin.handle(self.control, "get_modal_billing", {})
            self.assertIsNone(result["applied_credits_usd"])
            self.assertIsNone(result["estimated_remaining_usd"])
            self.assertEqual(result["estimate_unavailable_reason"], "credit_adjustment_unknown")

    async def diagnose(self, **args):
        return await split_admin.handle(self.control, "get_modal_job_diagnostics", {"prompt_id": self.job["id"], **args})

    async def test_current_call_only_bounded_redacted_logs_and_empty_logs(self):
        current = SimpleNamespace(function_call_id="fc-current", status=InputStatus.PENDING, children=[])
        graph = [SimpleNamespace(function_call_id="fc-other", status=InputStatus.SUCCESS, children=[current])]
        messages = ["worker ready", "A" * 3000, "Authorization: Bearer sensitive",
                    '{"api_key_comfy_org":"sensitive"}', "https://blob.example/file?sig=sensitive"]
        async def tail(*, entries, source):
            for message in messages[-entries:]:
                yield SimpleNamespace(message=message, source=source, timestamp=datetime.now(timezone.utc))
        tail_method = Mock(side_effect=tail)
        call = SimpleNamespace(get_call_graph=remote_mock(graph), logs=SimpleNamespace(tail=SimpleNamespace(aio=tail_method)))
        lookup = self.enterContext(patch("modal.FunctionCall.from_id", return_value=call))
        self.job.update(allocation="attempt", allocation_granted=False)
        result = await self.diagnose(source="system")
        lookup.assert_called_once_with("fc-current")
        tail_method.assert_called_once_with(entries=30, source="system")
        self.assertEqual(result["modal_input_status"], "pending")
        self.assertEqual((result["phase"], result["allocation_wait_reason"]), ("waiting_for_gpu", "unknown"))
        self.assertEqual(result["logs_status"], "available")
        self.assertEqual([r["message"] for r in result["logs"]], ["worker ready", "A"*2047+"…", *(["[REDACTED]"]*3)])
        messages.clear()
        self.job["call_id"] = "fc-new"
        result = await self.diagnose(limit=1)
        lookup.assert_called_with("fc-new")
        self.assertIsNone(result["modal_input_status"])
        self.assertEqual(result["logs_status"], "no_logs_yet")
        self.assertEqual(result["logs"], [])
        for invalid in (0, 101, True):
            with self.assertRaises(web.HTTPBadRequest):
                await self.diagnose(limit=invalid)
        with self.assertRaises(web.HTTPBadRequest):
            await self.diagnose(source="everything")

    async def test_missing_call_on_retired_job_and_changed_call_during_read(self):
        job_id = self.job["id"]
        async def replaced(**kwargs):
            self.job["call_id"] = "fc-replacement"
            yield SimpleNamespace(timestamp=datetime.now(timezone.utc), source="system", message="old call")
        call = SimpleNamespace(get_call_graph=remote_mock([]), logs=SimpleNamespace(tail=SimpleNamespace(aio=replaced)))
        lookup = self.enterContext(patch("modal.FunctionCall.from_id", return_value=call))
        with self.assertRaises(web.HTTPConflict):
            await self.diagnose()
        del self.data["jobs"][job_id]
        self.data["retired_jobs"][job_id] = {"id": job_id, "status": "completed"}
        result = await self.diagnose()
        self.assertEqual((result["phase"], result["logs_status"]), ("finished", "no_call"))
        self.assertIsNone(result["call_id"])
        lookup.assert_called_once()
