"""Check the selected ComfyUI release's Manager wheel on a disposable Modal CPU."""
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.request import urlopen
from zipfile import ZipFile

import modal

from comfy_split.build_constraints import core_pins
from comfy_split.manager_scan import REVIEWED_MANAGERS, patch_manager
from comfy_split.release import comfy_revision

app = modal.App("split-manager-verification")
image = (modal.Image.debian_slim(python_version="3.12").pip_install("aiohttp", "packaging")
         .add_local_python_source("comfy_split"))


@app.function(image=image, cpu=1, timeout=180)
def verify(requirement: str):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        wheel = root / "wheel"
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--only-binary=:all:",
                        "--target", str(wheel), requirement], check=True)
        # Probe an unreviewed wheel here only. Image builds enforce the reviewed list.
        patch_manager(wheel, startup=True, allow_unreviewed=True)
        patch_manager(wheel, allow_unreviewed=True)
        util = runpy.run_path(str(wheel / "comfyui_manager/common/manager_util.py"))
        dest = root / "custom_nodes/pack"
        dest.mkdir(parents=True)
        (dest / "old.py").write_text("OLD = True")
        (dest / ".tracking").write_text("old.py")
        archive = root / "update.zip"
        with ZipFile(archive, "w") as package:
            package.writestr("new.py", "NEW = True")

        # Older wheels extract before removing obsolete files. Newer wheels
        # combine both operations in switch_package_files.
        update = util.get("switch_package_files", util["extract_package_as_zip"])
        with patch("comfy_split.manager_scan.require_clean_node", side_effect=ValueError("fixture rejected")) as scan:
            try:
                update(str(archive), str(dest))
            except ValueError as error:
                if str(error) != "fixture rejected":
                    raise
            else:
                raise AssertionError("Rejected registry package was accepted")
            scan.assert_called_once()
        assert (dest / "old.py").read_text() == "OLD = True"
        assert (dest / ".tracking").read_text() == "old.py"
        assert not (dest / "new.py").exists()
        with patch("comfy_split.manager_scan.require_clean_node") as scan:
            assert update(str(archive), str(dest)) == ["new.py"]
            scan.assert_called_once()
        assert (dest / "new.py").read_text() == "NEW = True"
        if "switch_package_files" in util:
            assert not (dest / "old.py").exists()
    reviewed = requirement.split("==")[1] in REVIEWED_MANAGERS
    return f"{requirement}: hooks applied, registry rejection and acceptance verified, reviewed for build={reviewed}"


@app.local_entrypoint()
def main(manager_version: str = ""):
    if manager_version:
        from packaging.version import Version
        requirement = f"comfyui-manager=={Version(manager_version)}"
    else:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
        revision = comfy_revision(local=True)
        url = f"https://raw.githubusercontent.com/Comfy-Org/ComfyUI/{revision}/manager_requirements.txt"
        with urlopen(url, timeout=15) as response:
            requirement, = core_pins(response.read().decode(), ("comfyui-manager",))
    print(verify.remote(requirement))
