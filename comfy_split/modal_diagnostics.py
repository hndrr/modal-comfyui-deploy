"""Read Modal billing and the current worker call from the owner-only Split MCP."""

import asyncio
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import modal
from aiohttp import web

from comfy_split.job_progress import phase


async def billing():
    try:
        async with asyncio.timeout(20):
            summary = await modal.Workspace.from_context().billing.summary.aio()
    except (modal.exception.Error, OSError):
        raise web.HTTPBadGateway(text="Modal workspace billing is unavailable.") from None

    # The SDK uses display labels ("Credits", "Free Storage", etc.). Only the
    # explicit credit adjustment represents applied credit, and it is signed.
    credits = next((v for k, v in summary.adjustments.items() if k.casefold() == "credits"), None)
    applied = abs(credits) if credits is not None and credits <= 0 else None
    setting = os.getenv("SPLIT_MODAL_MONTHLY_CREDIT_USD", "").strip()
    allowance = Decimal(setting) if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", setting) else None
    remaining = reason = None
    if allowance is None:
        reason = "invalid_monthly_allowance" if setting else "monthly_allowance_unset"
    elif applied is None:
        reason = "credit_adjustment_unknown"
    else:
        remaining = format(max(Decimal(0), allowance - applied), "f")
    return {
        "scope": "workspace", "currency": "USD",
        "period_start": summary.start.isoformat(), "period_end": summary.end.isoformat(),
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "metered_cost_usd": format(summary.metered_cost, "f"),
        "billed_cost_usd": format(summary.billed_cost, "f"),
        "adjustments_usd": {k: format(v, "f") for k, v in summary.adjustments.items()},
        "applied_credits_usd": format(applied, "f") if applied is not None else None,
        "monthly_allowance_usd": format(allowance, "f") if allowance is not None else None,
        "estimated_remaining_usd": remaining, "estimate_unavailable_reason": reason,
    }


# Suppress the entire log entry when it carries credentials. Redact before
# truncating so the marker can occur after the portion we would otherwise show.
_SENSITIVE_LOG_FIELDS = (
    r"authorization|(?:bearer|basic)\s+\S+|cookie|api[-_ ]?key|access[-_ ]?key|password|secret|credential"
    r"|modal[-_ ](?:proxy[-_ ])?key|cf-access-client|x-auth[-_]|x-amz-signature|x-goog-signature"
    r"|private[-_ ]key|https?://[^\s<>]*[?@]|[?&](?:sig|signature)="
)
_LOG_KEY = r"\b(?:sk-|hf_|as-|gh[pousr]_|github_pat_|AIza|AKIA|eyJ)[A-Za-z0-9._-]"
_SENSITIVE_LOG = re.compile(_SENSITIVE_LOG_FIELDS + r"|token(?![a-z])|" + _LOG_KEY + r"{8,}", re.IGNORECASE)

# Tela reports model token counts and missing state dict keys. Keep those
# diagnostics, but suppress credential fields, arguments and short key values.
_TELA_SENSITIVE_LOG = re.compile(
    rf"{_SENSITIVE_LOG_FIELDS}|{_LOG_KEY}+"
    r"""|(?:token(?:[-_][\w-]+)?|passwd|auth|sig(?:nature)?)[\\"']*\s*[:=,]\s*\S"""
    r"|(?:[-_]token|token[-_][\w-]+|\b(?:access|refresh|auth) ?token|privatekey)\s+\S"
    r"""|token\s+["']\S|(?:^|:)\s*token\s+(?!(?:count|limit|expansion)\s*$)\S+\s*$"""
    r"""|key[\\"']*\s*=|(?:^\s*|[-_\\"']|private)key[\\"']*\s*:"""
    r"""|(?<![\w-])--?[\w-]*(?:token|key|passwd|auth|sig(?:nature)?)["']?(?:\s+|,\s*)\S""",
    re.IGNORECASE,
)


async def job_diagnostics(data, args):
    if not isinstance(args.get("prompt_id"), str):
        raise web.HTTPBadRequest(text="Expected a split prompt_id.")
    prompt_id = str(UUID(args["prompt_id"]))
    source = args.get("source")
    limit = args.get("limit", 30)
    if source not in (None, "system", "stderr", "stdout") or type(limit) is not int or not 1 <= limit <= 100:
        raise web.HTTPBadRequest(text="Invalid source or log limit.")
    job = data["jobs"].get(prompt_id) or data["retired_jobs"].get(prompt_id)
    if job is None:
        raise web.HTTPNotFound(text="Unknown split prompt_id.")
    call_id = job.get("call_id")
    status, logs_status, logs = None, "no_call", []
    if call_id:
        call = modal.FunctionCall.from_id(call_id)

        async def tail():
            rows = []
            async for entry in call.logs.tail.aio(entries=limit, source=source):
                message = entry.message
                if _SENSITIVE_LOG.search(message):
                    message = "[REDACTED]"
                elif len(message) > 2048:
                    message = message[:2047] + "…"
                rows.append({"timestamp": entry.timestamp.isoformat(), "source": entry.source, "message": message})
            return rows

        graph, entries = await asyncio.gather(
            asyncio.wait_for(call.get_call_graph.aio(), 20), asyncio.wait_for(tail(), 20),
            return_exceptions=True,
        )
        if job.get("call_id") != call_id:
            raise web.HTTPConflict(text="Worker call changed. Retry with the same prompt_id.")
        if isinstance(graph, list):
            # The SDK can return ancestors and siblings alongside our input.
            pending = list(graph)
            while pending:
                node = pending.pop()
                if node.function_call_id == call_id:
                    status = node.status.name.lower()
                    break
                pending.extend(node.children)
        if isinstance(entries, list):
            logs = entries
            logs_status = "available" if logs else "no_logs_yet"
        else:
            logs_status = "unavailable"
    split_phase = phase(job)
    return {
        "prompt_id": prompt_id, "split_status": job["status"], "phase": split_phase,
        "allocation_wait_reason": "unknown" if split_phase == "waiting_for_gpu" else None,
        "call_id": call_id, "modal_input_status": status,
        "logs_status": logs_status, "logs": logs,
    }
