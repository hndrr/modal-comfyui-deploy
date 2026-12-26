"""Run artifact checks around the pinned Manager's own install operations."""
from contextlib import ExitStack, contextmanager
from functools import wraps
import os
from pathlib import Path
import shutil
import tempfile
from urllib.parse import unquote, urlsplit

from comfy_split import model_provenance

from comfy_split.artifact_scan import require_clean
from comfy_split.node_scan import require_clean_node
from comfy_split.storage import MOUNTS

REVIEWED_MANAGERS = ("4.2.2", "4.3", "4.4", "4.4.1", "4.4.2", "4.4.3", "4.5", "4.6", "4.7")


def checked_extract(extract, *, native_cleanup=False):
    """Manager uses the same extractor for new packages, switches and deferred updates."""
    def checked(archive, destination):
        dest = Path(destination).resolve()
        try:
            with tempfile.TemporaryDirectory(dir=dest.parent.parent) as temp:
                names = extract(archive, temp)
                if names is None:
                    return None  # let Manager handle its native archive error
                for name in names:
                    path = Path(name)
                    if (path.is_absolute() or {"..", ".git", ".tracking"}.intersection(path.parts)
                            or "\\" in name or (dest / name).resolve() != dest / name):
                        raise ValueError("Unsafe registry archive member")
                require_clean_node(temp)
                shutil.copytree(temp, dest, dirs_exist_ok=True)
                return names
        except Exception:
            if native_cleanup:
                raise
            # A rejected extraction skips Manager's normal post-extraction cleanup.
            archive = Path(archive)
            if archive.match("CNR_temp_*.zip"):
                archive.unlink(missing_ok=True)
            if dest.is_dir() and not any(dest.iterdir()):
                dest.rmdir()
            raise
    return checked


@contextmanager
def checked_checkout(path, *, scanned_by_extractor=False):
    """Give Manager a checkout it can modify without activating unchecked code."""
    dest = Path(path).resolve()
    with tempfile.TemporaryDirectory(dir=dest.parent.parent) as directory:
        source = Path(directory) / "checkout"
        previous = Path(directory) / "previous"
        if dest.exists():
            shutil.copytree(dest, source, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        yield str(source)
        if not scanned_by_extractor:
            require_clean_node(source)
        if dest.exists():
            dest.rename(previous)
        try:
            source.rename(dest)
        except OSError:
            if previous.exists():
                previous.rename(dest)
            raise


def checked_switch(switch):
    """Newer Managers remove obsolete files before calling the checked extractor."""
    @wraps(switch)
    def checked(archive, destination):
        with checked_checkout(destination, scanned_by_extractor=True) as staged:
            names = switch(archive, staged)
            if names is None:
                raise ValueError("Manager could not extract registry update")
        return names
    return checked


def scan_installed_node(path):
    for cache in Path(path).rglob("__pycache__"):
        if cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(cache)
    require_clean_node(path)
    return path


def report_task_failure(task):
    """Return a queue item error so Manager can process the next item."""
    @wraps(task)
    async def checked(params):
        try:
            return await task(params)
        except Exception as error:
            return f"Manager task failed: {error}"
    return checked


def checked_model_install(install):
    """Redirect the native downloader for this queue item and publish only on success."""
    @wraps(install)
    async def checked(params):
        from comfyui_manager.data_models import OperationResult

        with ExitStack() as stack:
            dest = staged = None

            def stage(path):
                nonlocal dest, staged
                if path is None:
                    return None
                root = Path(MOUNTS["models"]).resolve()
                dest = Path(path).resolve()
                holding = root / ".split-mcp-downloads"
                if root not in dest.parents or holding in dest.parents or holding.is_symlink():
                    raise ValueError("Invalid model destination")
                holding.mkdir(exist_ok=True)
                staged = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=holding))) / dest.name
                return str(staged)

            result = await install(params, stage)
            if result != OperationResult.success.value:
                return result
            if staged is None:
                raise ValueError("Manager did not resolve a model destination")
            if dest.suffix == ".zip" and not staged.exists():
                staged, dest = staged.with_suffix(""), dest.with_suffix("")
            if staged.is_dir() and not staged.is_symlink():
                if dest.exists():
                    raise ValueError("Model directory already exists")
                files = [p for p in staged.rglob("*") if not p.is_dir() or p.is_symlink()]
                if not files:
                    raise ValueError("Empty model bundle")
                for file in files:
                    require_clean(file)
            else:
                require_clean(staged)
                # Manager has already authorized this catalog entry. Verify the
                # single Hub object its native downloader actually staged.
                url = urlsplit(str(params.url))
                parts = url.path.lstrip("/").split("/", 4)
                if (url.scheme, url.netloc) == ("https", "huggingface.co") and (
                    len(parts) == 5 and parts[2] == "resolve"
                ):
                    repo = "/".join(parts[:2])
                    source = model_provenance.source_metadata(repo, unquote(parts[4]), unquote(parts[3]))
                    record = model_provenance.verify_file(staged, source)
                    root = Path(MOUNTS["models"]).resolve()
                    model_provenance.write_receipt(root, dest, record)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged, dest)
            return result
    return report_task_failure(checked)


def patch_manager(root, *, startup=False, allow_unreviewed=False):
    """Fail the build if the pinned wheel changes any of these integration points."""
    from importlib.metadata import distributions

    dist, = (d for d in distributions(path=[str(root)]) if d.metadata["Name"].replace("-", "_") == "comfyui_manager")
    # Manager's install queue is private. Review new releases for alternate
    # install routes even when all existing hook locations still match.
    if dist.version not in REVIEWED_MANAGERS and not allow_unreviewed:
        raise RuntimeError(f"Unreviewed ComfyUI-Manager {dist.version}. See docs/design/split-malware-checks.md")
    package = root / "comfyui_manager"

    def edit(relative, changes):
        file = package / relative
        code = file.read_text()
        for old, new in changes:
            if code.count(old) != 1:
                raise RuntimeError(f"Manager {dist.version}: scan hook changed in {relative}: {old[:65]}")
            code = code.replace(old, new)
        compile(code, str(file), "exec")
        file.write_text(code)

    if startup:
        # ComfyUI already resolved the running role's --base-directory and
        # extra model paths. The wheel's own install directory is unrelated.
        edit("common/security_check.py", [
            ("    custom_nodes_path = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))\n"
             "    comfyui_path = os.path.abspath(os.path.join(custom_nodes_path, '..'))",
             "    import folder_paths\n    comfyui_path = folder_paths.base_path"),
            ("if os.path.exists(os.path.join(custom_nodes_path, k)):",
             'if any(os.path.exists(os.path.join(path, k)) for path in folder_paths.get_folder_paths("custom_nodes")):'),
        ])
        return

    has_switch = "\ndef switch_package_files(" in (package / "common/manager_util.py").read_text()
    changes = [("def extract_package_as_zip(", "from functools import partial\n"
                "from comfy_split import manager_scan as scan\n\n"
                f"@partial(scan.checked_extract, native_cleanup={has_switch})\ndef extract_package_as_zip(")]
    if has_switch:
        changes.append(("def switch_package_files(", "@scan.checked_switch\ndef switch_package_files("))
    edit("common/manager_util.py", changes)
    # Keep the original Git calls (including their options), version resolution,
    # activation and dependency handling. Only the mutable checkout is staged.
    # Manager 4.7 keeps the progress object to report clone failures.
    progress = "clone_progress" if "progress=clone_progress)" in (package / "glob/manager_core.py").read_text() else "GitProgress()"
    edit("glob/manager_core.py", [
        ("class UnifiedManager", "from comfy_split import manager_scan as scan\n\nclass UnifiedManager"),
        (f"                repo = clone_repo(clone_url, repo_path, progress={progress})\n                repo.clear_cache()\n                repo.close()",
         f"                with scan.checked_checkout(repo_path) as staged:\n                    repo = clone_repo(clone_url, staged, progress={progress})\n                    repo.clear_cache()\n                    repo.close()"),
        ("            if commit_hash != remote_commit_hash:\n                git_pull(repo_path)",
         "            if commit_hash != remote_commit_hash:\n                with scan.checked_checkout(repo_path) as staged:\n                    git_pull(staged)"),
        ('                if not switch_to_default_branch(repo):\n                    return result.fail(f"Failed to switch to default branch: {repo_path}")',
         '                with scan.checked_checkout(repo_path) as staged, open_repo(staged) as checkout:\n                    if not switch_to_default_branch(checkout):\n                        raise ValueError("Failed to switch to default branch")'),
        ("shutil.move(from_path, to_path)", "shutil.move(scan.scan_installed_node(from_path), to_path)"),
        ("self.execute_install_script(node_id, info[1],",
         "self.execute_install_script(node_id, scan.scan_installed_node(info[1]),"),
    ])

    edit("glob/manager_server.py", [
        ("    async def do_enable(", "    from comfy_split.manager_scan import report_task_failure\n"
         "    @report_task_failure\n    async def do_enable("),
        ("    async def do_install_model(params: ModelMetadata) -> str:",
         "    from comfy_split.manager_scan import checked_model_install\n"
         "    @checked_model_install\n    async def do_install_model(params: ModelMetadata, stage) -> str:"),
        ("model_path = model_utils.get_model_path(json_data)", "model_path = stage(model_utils.get_model_path(json_data))"),
        ("model_dir = model_utils.get_model_dir(json_data, True)", "model_dir = os.path.dirname(model_path)"),
        # The node-install queue normally hides scan errors behind a generic failure.
        ('        except Exception:\n            traceback.print_exc()\n            return "Installation failed"',
         '        except ValueError as error:\n            return str(error)\n        except Exception:\n            traceback.print_exc()\n            return "Installation failed"'),
    ])


if __name__ == "__main__":
    import sys
    patch_manager(Path(sys.argv[1]), startup="--startup" in sys.argv[2:])
