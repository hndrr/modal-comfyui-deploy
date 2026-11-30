"""Pre-install checks for the pinned ComfyUI-Manager distribution in the Split image."""
import os
from pathlib import Path
import shutil
import tempfile
from zipfile import ZipFile
from urllib.parse import urlsplit

from comfy_split.artifact_scan import require_clean
from comfy_split.node_scan import require_clean_node


def check_archive(archive):
    with ZipFile(archive) as z:
        for member in z.infolist():
            name = Path(member.filename)
            if name.is_absolute() or {".git", ".."}.intersection(name.parts) or "\\" in member.filename:
                raise ValueError("Unsafe archive member path")


def extract_node(extract, archive, destination):
    dest = Path(destination).resolve()
    with tempfile.TemporaryDirectory(dir=dest.parent.parent) as temp:
        try:
            check_archive(archive)
            names = extract(archive, temp)
        finally:
            # Manager normally removes its downloaded archive after extraction.
            # A rejection skips that cleanup in both install and update.
            Path(archive).unlink(missing_ok=True)
        if not names:
            raise ValueError("Empty node archive")
        if any(Path(name).parts[:1] == (".tracking",) for name in names):
            raise ValueError("Registry archive includes Manager tracking data")
        require_clean_node(temp)
        if any((dest / name).resolve() != dest / name for name in names):
            raise ValueError("Symlinked node destination")
        shutil.copytree(temp, dest, dirs_exist_ok=True)
    return names


def clone_node(clone, url, path, **options):
    dest = Path(path).resolve()
    with tempfile.TemporaryDirectory(dir=dest.parent.parent) as directory:
        source = Path(directory) / "checkout"
        repo = clone(url, str(source), **options)
        repo.clear_cache()
        repo.close()
        require_clean_node(source)
        source.rename(dest)


def update_node(pull, path):
    dest = Path(path).resolve()
    with tempfile.TemporaryDirectory(dir=dest.parent.parent) as directory:
        source = Path(directory) / "checkout"
        backup = Path(directory) / "previous"
        shutil.copytree(dest, source, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        pull(str(source))
        require_clean_node(source)
        dest.rename(backup)
        try:
            source.rename(dest)
        except OSError:
            backup.rename(dest)
            raise


def scan_installed_node(path):
    # ComfyUI may have imported this candidate before it was disabled or repaired.
    for cache in Path(path).rglob("__pycache__"):
        if cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(cache)
    require_clean_node(path)


def switch_node_branch(path, open_repo, switch):
    def checkout(staged):
        with open_repo(staged) as repo:
            if not switch(repo):
                raise ValueError("Cannot switch node to its default branch")
    update_node(checkout, path)
    return True


def install_model(data, model_path, download, unzip):
    """Manager performs the security-level check and resolves the category first."""
    dest = Path(model_path).resolve()
    root = Path("/models").resolve()
    if root not in dest.parents:
        raise ValueError("Manager models must be installed under the model volume")
    stage = root / ".split-mcp-downloads"
    if stage.is_symlink():
        raise ValueError("Invalid model staging directory")
    stage.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=stage) as temp:
        src = Path(temp) / dest.name
        if data["filename"] == "<huggingface>":
            from huggingface_hub import snapshot_download
            snapshot_download(repo_id=data["url"], local_dir=src)
            # Hub's download bookkeeping is not part of the repository.
            shutil.rmtree(src / ".cache" / "huggingface", ignore_errors=True)
        else:
            if urlsplit(data["url"]).scheme not in {"https", "http"}:
                raise ValueError("Expected an HTTP(S) model URL")
            download(data["url"], temp, src.name)
            if src.suffix.lower() == ".zip":
                check_archive(src)
                if not unzip(str(src)):
                    raise ValueError("Model archive extraction failed")
                src, dest = src.with_suffix(""), dest.with_suffix("")
        if src.is_dir():
            if dest.exists():
                raise ValueError("Model directory already exists")
            members = sorted(path for path in src.rglob("*") if not path.is_dir() or path.is_symlink())
            if not members:
                raise ValueError("Empty model bundle")
            for member in members:
                try:
                    require_clean(member)
                except ValueError as exc:
                    raise ValueError(f"{member.relative_to(src)}: {exc}") from exc
        else:
            require_clean(src)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)


def patch_manager(root):
    """Apply guarded hooks at build time. A changed upstream contract fails the build."""
    from importlib.metadata import distributions

    dist, = (d for d in distributions(path=[str(root)]) if d.metadata["Name"].replace("-", "_") == "comfyui_manager")
    if dist.version != "4.2.2":
        raise RuntimeError(f"Review Split scan integration for Manager {dist.version}")
    package = root / "comfyui_manager/glob"
    file = package / "manager_core.py"
    code = file.read_text()

    def replace(old, new, count=1):
        nonlocal code
        if code.count(old) != count:
            raise RuntimeError("Manager scan hook changed: " + old[:65])
        code = code.replace(old, new)

    # Patch only UnifiedManager. Standalone cli/legacy paths are not used by
    # the v2 queue. Keep future imports and module-level declarations intact.
    start = code.index("class UnifiedManager")
    end = code.index("\ndef ", start)
    before, code, after = code[:start], code[start:end], code[end:]
    replace("os.makedirs(install_path, exist_ok=True)\n        extracted = ", "extracted = ")
    replace("manager_util.extract_package_as_zip(download_path, install_path)\n        os.remove(download_path)",
            "scan.extract_node(manager_util.extract_package_as_zip, download_path, install_path)", 2)
    replace("return self.cnr_switch_version_lazy(node_id, version_spec, no_deps, return_postinstall)",
            "return self.cnr_switch_version_instant(node_id, version_spec, False, no_deps, return_postinstall)")
    replace("repo = clone_repo(clone_url, repo_path, progress=GitProgress())\n                repo.clear_cache()\n                repo.close()",
            "scan.clone_node(clone_repo, clone_url, repo_path, progress=GitProgress())")
    replace("git_pull(repo_path)", "scan.update_node(git_pull, repo_path)")
    replace("if not switch_to_default_branch(repo):",
            "if not scan.switch_node_branch(repo_path, open_repo, switch_to_default_branch):")
    replace("shutil.move(from_path, to_path)", "scan.scan_installed_node(from_path)\n        shutil.move(from_path, to_path)")
    replace("        self.execute_install_script(node_id, info[1],",
            "        scan.scan_installed_node(info[1])\n        self.execute_install_script(node_id, info[1],")
    code = before + "from comfy_split import manager_scan as scan\n\n" + code + after
    compile(code, str(file), "exec")
    file.write_text(code)

    file = package / "manager_server.py"
    code = file.read_text()
    begin = code.index('        res = False', code.index("    async def do_install_model("))
    end = code.index("    while True:", begin)
    code = code[:begin] + '''        from comfy_split.manager_scan import install_model
        try:
            if model_path is None:
                raise ValueError("Invalid model destination")
            downloader = manager_downloader.basic_download_url if core.get_config()["model_download_by_agent"] else download_url
            install_model(json_data, model_path, downloader, core.unzip)
            return OperationResult.success.value
        except (ValueError, OSError) as error:
            return str(error)

''' + code[end:]
    replace('        except Exception:\n            traceback.print_exc()\n            return "Installation failed"',
            '        except ValueError as error:\n            return str(error)\n        except Exception:\n            traceback.print_exc()\n            return "Installation failed"')
    compile(code, str(file), "exec")
    file.write_text(code)


if __name__ == "__main__":
    import sys
    patch_manager(Path(sys.argv[1]))
