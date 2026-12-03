"""Reset transient state captured in a Modal memory snapshot (CPU UI and session GPU worker)."""

async def restore(request):
    import os
    import random
    import secrets
    import sys
    import folder_paths
    import numpy
    import torch
    from aiohttp import web
    from server import PromptServer
    from .cpu_guard import cpu_guard_enabled

    server = PromptServer.instance
    running, pending = server.prompt_queue.get_current_queue()
    if running or pending or (os.environ.get("SPLIT_CPU") == "1" and not cpu_guard_enabled()):
        raise web.HTTPConflict(text="Snapshot is not idle or guarded")
    folder_paths.filename_list_cache.clear()
    random.seed(None)
    numpy.random.seed(None)
    torch.manual_seed(secrets.randbits(63))
    # The bundled rgthree Seed node keeps a private generator for server-generated seeds (-1);
    # every restored container would otherwise draw the same sequence.
    for module in list(sys.modules.values()):
        if "rgthree_seed_random_state" in getattr(module, "__dict__", {}):
            module.rgthree_seed_random_state = random.Random(secrets.randbits(64)).getstate()
    return web.json_response({"cpu_guard": cpu_guard_enabled()})
