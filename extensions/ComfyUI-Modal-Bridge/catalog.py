"""Read-only ComfyUI metadata exposed through a standard extension route."""
import sys
from pathlib import Path
from aiohttp import web
from .cpu_guard import cpu_guard_enabled


async def ready(_request):
    """Generation workers only need to verify that the Bridge loaded in execution mode."""
    return web.json_response({"cpu_guard": cpu_guard_enabled()})


async def catalog(_request):
    import nodes
    import folder_paths
    from comfy_split.check_environment import kitchen_report
    model_lists = {name: folder_paths.get_filename_list(name)
                   for name in folder_paths.folder_names_and_paths}
    model_root = Path(folder_paths.models_dir).resolve()
    volume_dirs = {}
    for category in model_lists:
        try:
            paths = [Path(p).resolve() for p in folder_paths.get_folder_paths(category)]
        except (OSError, RuntimeError):
            continue
        if paths and all(p.is_relative_to(model_root) for p in paths):
            volume_dirs[category] = [p.relative_to(model_root).as_posix() for p in paths]
    choice_sources = {}
    prefetch_sources = {}
    for name, cls in nodes.NODE_CLASS_MAPPINGS.items():
        try:
            inputs = cls.INPUT_TYPES()
        except Exception:
            continue
        for section in ("required", "optional"):
            for field, definition in inputs.get(section, {}).items():
                if not definition:
                    continue
                options = definition[0]
                if options == "COMBO" and len(definition) > 1 and isinstance(definition[1], dict):
                    options = definition[1].get("options")
                if not isinstance(options, list) or not options:
                    continue
                matches = [folder for folder, files in model_lists.items()
                           if options == files]
                if len(matches) == 1:
                    category = matches[0]
                    if isinstance(definition[0], list):
                        choice_sources.setdefault(name, {}).setdefault(section, {})[field] = category
                    if category in volume_dirs:
                        prefetch_sources.setdefault(name, {})[field] = volume_dirs[category]
    return web.json_response({
        "cpu_guard": cpu_guard_enabled(),
        "dependencies": kitchen_report(Path("/opt/split-constraints.txt").read_text()),
        "extensions": {name: str(path) for name, path in nodes.EXTENSION_WEB_DIRS.items()},
        "nodes": sorted(nodes.NODE_CLASS_MAPPINGS),
        "choice_sources": choice_sources,
        "prefetch_sources": prefetch_sources,
        "import_failures": [str(p) for folder in folder_paths.get_folder_paths("custom_nodes")
                            for p in Path(folder).iterdir()
                            if getattr(sys, "__comfyui_manager_is_import_failed_extension", lambda _: False)(str(p))],
    })
