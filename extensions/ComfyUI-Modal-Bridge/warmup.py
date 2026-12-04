"""Zero-weight CUDA/kernel warmup captured once in the session GPU memory snapshot."""

import asyncio
import os
import time


def _run_step(steps, name, fn, torch):
    started = time.perf_counter()
    try:
        fn()
        torch.cuda.synchronize()
        steps[name] = {"ok": True, "seconds": round(time.perf_counter() - started, 4)}
    except Exception as error:
        steps[name] = {
            "ok": False,
            "seconds": round(time.perf_counter() - started, 4),
            "error": f"{type(error).__name__}: {str(error)[:200]}",
        }


def _warmup_cuda():
    import torch

    if not torch.cuda.is_available():
        return {"skipped": "no_cuda"}

    import torch.nn.functional as F

    started = time.perf_counter()
    steps = {}
    with torch.inference_mode():
        try:
            def cublas_mm():
                for dtype in (torch.bfloat16, torch.float16, torch.float32):
                    a = torch.randn(256, 256, device="cuda", dtype=dtype)
                    torch.mm(a, a)

            def embed_sdpa_conv3d():
                weight = torch.randn(1024, 256, device="cuda", dtype=torch.bfloat16)
                idx = torch.tensor([0, 1, 2, 3], device="cuda", dtype=torch.int64)
                F.embedding(idx, weight)
                for head_dim in (64, 128):
                    q = torch.randn(1, 4, 64, head_dim, device="cuda", dtype=torch.bfloat16)
                    F.scaled_dot_product_attention(q, q, q)
                x3 = torch.randn(1, 16, 4, 8, 8, device="cuda", dtype=torch.bfloat16)
                k3 = torch.randn(16, 16, 3, 3, 3, device="cuda", dtype=torch.bfloat16)
                F.conv3d(x3, k3, padding=1)

            def comfy_kitchen_int8():
                import comfy_kitchen as ck

                q = torch.zeros(1024, 256, device="cuda", dtype=torch.int8)
                s = torch.ones(1024, 1, device="cuda", dtype=torch.float32)
                idx = torch.tensor([0, 1, 2, 3], device="cuda", dtype=torch.int64)
                torch.ops.comfy_kitchen.dequantize_int8_embedding(q, s, idx, 0, 2, False)
                torch.ops.comfy_kitchen.dequantize_int8_embedding(q, s, idx, 256, 2, False)

                x = torch.randn(16, 256, device="cuda", dtype=torch.bfloat16)
                w = torch.zeros(256, 256, device="cuda", dtype=torch.int8)
                ws = torch.ones(256, device="cuda", dtype=torch.float32)
                ck.int8_linear(x, w, ws, None, torch.bfloat16, convrot=False, convrot_groupsize=256)
                ck.int8_linear(x, w, ws, None, torch.bfloat16, convrot=True, convrot_groupsize=256)

            def comfy_kitchen_nvfp4():
                import comfy_kitchen as ck

                one = torch.tensor(1.0, device="cuda")
                x = torch.randn(16, 256, device="cuda", dtype=torch.bfloat16)
                w = torch.randn(256, 256, device="cuda", dtype=torch.bfloat16)
                qx, sx = ck.quantize_nvfp4(x, one)
                qw, sw = ck.quantize_nvfp4(w, one)
                ck.dequantize_nvfp4(qx, one, sx, torch.bfloat16)
                ck.scaled_mm_nvfp4(qx, qw, one, one, sx, sw, out_dtype=torch.bfloat16)

            def sageattention():
                from sageattention import sageattn

                for head_dim in (64, 128):
                    q = torch.randn(1, 4, 128, head_dim, device="cuda", dtype=torch.bfloat16)
                    sageattn(q, q, q, tensor_layout="HND", is_causal=False)

            def cuda_host_register():
                buf = torch.empty(1024 * 1024, dtype=torch.uint8)
                torch.cuda.cudart().cudaHostRegister(buf.data_ptr(), buf.numel(), 0)
                torch.cuda.cudart().cudaHostUnregister(buf.data_ptr())

            _run_step(steps, "cublas_mm", cublas_mm, torch)
            _run_step(steps, "embed_sdpa_conv3d", embed_sdpa_conv3d, torch)
            _run_step(steps, "comfy_kitchen_int8", comfy_kitchen_int8, torch)
            _run_step(steps, "comfy_kitchen_nvfp4", comfy_kitchen_nvfp4, torch)
            _run_step(steps, "sageattention", sageattention, torch)
            _run_step(steps, "cuda_host_register", cuda_host_register, torch)
        finally:
            torch.cuda.empty_cache()

    return {
        "seconds": round(time.perf_counter() - started, 3),
        "mem_allocated_mb": round(torch.cuda.memory_allocated() / 1e6, 2),
        "mem_reserved_mb": round(torch.cuda.memory_reserved() / 1e6, 2),
        "steps": steps,
    }


async def warmup(request):
    from aiohttp import web
    from server import PromptServer

    if os.environ.get("SPLIT_CPU") == "1":
        raise web.HTTPForbidden(text="Warmup is GPU-only")
    running, pending = PromptServer.instance.prompt_queue.get_current_queue()
    if running or pending:
        raise web.HTTPConflict(text="Snapshot is not idle")
    return web.json_response(await asyncio.to_thread(_warmup_cuda))
