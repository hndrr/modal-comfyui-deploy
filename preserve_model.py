"""Hugging Face モデルの保存処理と、その Gradio Web UI の Modal App。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Any, Final, Optional

import modal

from comfy_split import model_provenance
from comfy_split.artifact_scan import require_clean, scanner_image

try:
    from dotenv import dotenv_values, load_dotenv
except ModuleNotFoundError:  # pragma: no cover - Modal コンテナ内のみ通る経路
    # `.env` を読むのはデプロイを実行するローカル側だけ。
    # 解決済みの設定値は
    # Web UI イメージの環境変数として渡すため、コンテナでは何もしない。
    def load_dotenv(*_args, **_kwargs) -> bool:
        return False

    def dotenv_values(*_args, **_kwargs) -> dict[str, str | None]:
        return {}

# create a Volume, or retrieve it if     it exists
volume = modal.Volume.from_name("comfy-model", create_if_missing=True)

# 進捗の受け渡し用。コンテナの print は Modal のログにしか出ないので、
# 呼び出し側（GUI / CLI）が読める場所に FunctionCall ID をキーとして書く。
PROGRESS_DICT_NAME: Final = "preserve-model-progress"
PROGRESS_POLL_SECONDS: Final = 3.0
PROGRESS_STALE_SECONDS: Final = 60 * 60 * 6
_progress_dict: Optional[modal.Dict] = None


def progress_dict() -> modal.Dict:
    """進捗用 Dict を遅延で引く。

    モジュール直下で `Dict.from_name()` を持つと、未 hydrate のハンドルが
    関数と一緒にシリアライズされ、`app.run()` 経路が
    "Can't serialize object ... which hasn't been hydrated" で落ちる。
    """
    global _progress_dict
    if _progress_dict is None:
        _progress_dict = modal.Dict.from_name(
            PROGRESS_DICT_NAME, create_if_missing=True
        )
    return _progress_dict

MODEL_DIR = Path("/models")
COMFY_MODEL_SUBDIRS = {
    "checkpoints",
    "diffusion_models",
    "loras",
    "text_encoders",
    "audio_encoders",
    "clip",
    "clip_vision",
    "controlnet",
    "model_patches",
    "dials",
    "vae",
    "embeddings",
    "latent_upscale_models",
    "upscale_models",
    "detection"
}

# define dependencies for downloading model
download_image = (
    scanner_image(modal.Image.debian_slim(python_version="3.12"))
    .pip_install("huggingface_hub[hf_transfer]==0.35.1")  # install fast Rust download client
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1"})
    .add_local_python_source("comfy_split")
)
app = modal.App("preserve-model")
# Share the download job with the split GUIs without deploying the standalone web route.
download_app = modal.App()


def _publish_progress(call_id: str, payload: dict[str, Any]) -> None:
    """進捗を Dict に書き、Modal のログにも同じ内容を残す。

    表示のためだけの経路なので、書き込みに失敗しても保存処理は続行する。
    """
    line = " ".join(f"{key}={value}" for key, value in payload.items())
    print(f"[progress] {line}", flush=True)
    if not call_id:
        return
    try:
        progress_dict()[call_id] = payload
    except Exception as exc:  # pragma: no cover - 進捗表示の失敗で本処理は止めない
        print(f"[progress] 書き込みに失敗しました: {exc}", flush=True)


def _incomplete_download_bytes() -> Optional[int]:
    """HF キャッシュに出る `*.incomplete` のサイズ（= ダウンロード済み量）。"""
    cache_root = Path(
        os.environ.get("HF_HUB_CACHE")
        or os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")
    )
    try:
        sizes = [path.stat().st_size for path in cache_root.rglob("*.incomplete")]
    except OSError:  # pragma: no cover - キャッシュ未作成など
        return None
    return max(sizes) if sizes else None


def _prune_progress(now: float) -> None:
    """Dict に残り続ける古い進捗を落とす。"""
    try:
        stale = [
            key
            for key, value in progress_dict().items()
            if now - float((value or {}).get("updated_at", 0.0)) > PROGRESS_STALE_SECONDS
        ]
    except Exception:  # pragma: no cover - 掃除できなくても実害はない
        return
    for key in stale:
        try:
            # Modal の Dict.pop は既定値を取らない。他の実行と競合して
            # 既に消えていることがあるので KeyError は無視する。
            progress_dict().pop(key)
        except KeyError:
            pass
        except Exception:  # pragma: no cover - 掃除できなくても実害はない
            return


@download_app.function(
    volumes={MODEL_DIR.as_posix(): volume},  # Volume をマウントして関数と共有する
    image=download_image,
    timeout=60 * 60 * 24,  # 24時間に延長して大容量ダウンロードを許容
    max_containers=1,  # 同時実行を制限してI/O競合を避ける
    secrets=[modal.Secret.from_name("huggingface-secret")],
)
def preserve_model(
    repo_id: Optional[str] = None,
    filename: Optional[str] = None,
    revision: Optional[str] = None,
    destination_subdir: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    missing_only: bool = False,
):
    from huggingface_hub import hf_hub_download

    def _resolve_destination(filename: str, destination_subdir: Optional[str]) -> Path:
        """保存先のフルパスを決定する。ルート直下にファイルを配置する"""

        filename_path = Path(filename)

        if destination_subdir is not None:
            if destination_subdir not in COMFY_MODEL_SUBDIRS:
                raise ValueError(
                    f"指定できる保存先は {sorted(COMFY_MODEL_SUBDIRS)} のいずれかです"
                )
            target_root = MODEL_DIR / destination_subdir
            target_root.mkdir(parents=True, exist_ok=True)
            return target_root / filename_path.name

        matched = next(
            (part for part in filename_path.parts if part in COMFY_MODEL_SUBDIRS),
            None,
        )
        if matched is None:
            raise ValueError(
                "ファイル名からComfyUIの保存先ディレクトリを特定できませんでした。"
            )
        target_root = MODEL_DIR / matched
        target_root.mkdir(parents=True, exist_ok=True)
        return target_root / filename_path.name

    if not repo_id:
        raise ValueError("repo_id を必ず指定してください")
    if not filename:
        raise ValueError("filename を必ず指定してください")
    if expected_sha256 is not None and (
        len(expected_sha256) != 64 or any(c not in "0123456789abcdef" for c in expected_sha256)
    ):
        raise ValueError("expected_sha256 must be a lowercase SHA-256 digest")

    call_id = modal.current_function_call_id() or ""
    started_at = time.time()
    _prune_progress(started_at)

    def report(phase: str, **fields: Any) -> None:
        _publish_progress(
            call_id,
            {
                "phase": phase,
                "updated_at": time.time(),
                "started_at": started_at,
                "repo_id": repo_id,
                "filename": filename,
                **fields,
            },
        )

    filename_path = Path(filename)
    try:
        destination_path = _resolve_destination(filename, destination_subdir)
        report("preparing", destination=destination_path.as_posix())

        if missing_only:
            candidates = [destination_path]
            if destination_subdir == "model_patches":
                candidates.append(MODEL_DIR / "controlnet" / destination_path.name)
            for candidate in candidates:
                if not os.path.lexists(candidate):
                    continue
                if not candidate.is_file() or candidate.is_symlink():
                    raise ValueError("Expected a regular model file")
                if expected_sha256:
                    model_provenance.verify_file(candidate, {"size_bytes": None, "etag": expected_sha256})
                report("done", destination=str(candidate), size_bytes=candidate.stat().st_size)
                return {"destination": str(candidate), "reused": True}

        source = model_provenance.source_metadata(repo_id, filename_path.as_posix(), revision)
        total_bytes = source["size_bytes"]
        report("downloading", downloaded_bytes=0, total_bytes=total_bytes)

        # hf_hub_download は進捗コールバックを持たないので、キャッシュに現れる
        # `*.incomplete` のサイズを別スレッドで監視して代用する。
        stop_watching = threading.Event()

        def _watch_download() -> None:
            while not stop_watching.wait(PROGRESS_POLL_SECONDS):
                downloaded = _incomplete_download_bytes()
                if downloaded is not None:
                    report(
                        "downloading",
                        downloaded_bytes=downloaded,
                        total_bytes=total_bytes,
                    )

        watcher = threading.Thread(target=_watch_download, daemon=True)
        watcher.start()
        try:
            downloaded_path = Path(
                hf_hub_download(
                    repo_id=repo_id,
                    filename=filename_path.as_posix(),
                    revision=source["revision"],
                    local_dir_use_symlinks=False,
                    resume_download=True,
                )
            )
        finally:
            stop_watching.set()
            watcher.join(timeout=PROGRESS_POLL_SECONDS)

        # HF may return a cache blob or symlink with no file extension. Scan the
        # exact named copy on the model mount before replacing a previous model.
        stage = MODEL_DIR / ".split-mcp-downloads"
        if stage.is_symlink():
            raise ValueError("Invalid model staging directory")
        stage.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=stage) as temp:
            staged = Path(temp) / destination_path.name
            report("copying", destination=destination_path.as_posix())
            shutil.copy2(downloaded_path, staged)
            report("verifying", destination=destination_path.as_posix())
            record = model_provenance.verify_file(staged, source, expected_sha256)
            report("scanning", destination=destination_path.as_posix())
            scan = require_clean(staged)
            model_provenance.write_receipt(MODEL_DIR, destination_path, record)
            os.replace(staged, destination_path)
        downloaded_path = destination_path
        # modal run can stop the app as soon as this function returns. Wait for
        # the shared Volume to persist the complete file before reporting success.
        report("committing", destination=destination_path.as_posix())
        volume.commit()
        file_stat = downloaded_path.stat()
        completed_at = datetime.now(timezone.utc).isoformat()
        print(f"モデルファイルを {downloaded_path} に保存しました")
        report(
            "done",
            destination=destination_path.as_posix(),
            size_bytes=file_stat.st_size,
            completed_at=completed_at,
        )
        return {
            "destination": destination_path.as_posix(),
            "scan": scan,
            "provenance": record,
            "size_bytes": file_stat.st_size,
            "completed_at": completed_at,
        }
    except Exception as exc:
        report("error", message=f"{type(exc).__name__}: {exc}")
        raise


# Fixed upstream releases and paths for the native MAGI-2 model workflow.
# This is a local operator command, not a new remote MCP import capability.
MAGI2_RELEASES = (
    ("sand-ai/MAGI-2-preview", "2dea51b64db47ee5b4402d36fd90829a0c58913b", [
        *[(f"text_encoder/model.safetensors-{i:05d}-of-00011.safetensors",
           f"magi2/text_encoder/model.safetensors-{i:05d}-of-00011.safetensors")
          for i in range(1, 12)],
        *[(f"text_encoder/{name}", f"magi2/text_encoder/{name}") for name in (
            "config.json", "generation_config.json", "merges.txt",
            "model.safetensors.index.json", "preprocessor_config.json",
            "tokenizer.json", "tokenizer_config.json", "video_preprocessor_config.json",
            "vocab.json",
        )],
        ("stable-audio-open-1.0/model.safetensors", "magi2/stable-audio-open-1.0/model.safetensors"),
        ("stable-audio-open-1.0/model_config.json", "magi2/stable-audio-open-1.0/model_config.json"),
    ]),
    ("Comfy-Org/Wan_2.2_ComfyUI_Repackaged", "5df3a4a3ed0628002308022198249dbbbd045d09", [
        ("split_files/vae/wan2.2_vae.safetensors", "vae/wan2.2_vae.safetensors"),
    ]),
)


def _magi2_verify(path, source):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Invalid MAGI-2 artifact: {path.name}")
    record = model_provenance.verify_file(path, source)
    if path.suffix == ".safetensors" or path.name == "tokenizer_config.json":
        require_clean(path)
    elif path.suffix == ".json":
        json.loads(path.read_text())
    return record


@app.function(
    image=download_image,
    volumes={MODEL_DIR.as_posix(): volume},
    timeout=86400,
    max_containers=1,
    secrets=[modal.Secret.from_name("huggingface-secret")],
)
def preserve_magi2_assets(tela: str = ""):
    """Install preview assets by default, or a complete Tela 482B release with --tela exl3 or nvfp4."""
    from huggingface_hub import HfApi, hf_hub_download
    from comfy_split.model_files import reserve

    releases = MAGI2_RELEASES
    if tela:
        from comfy_split import magi2
        if tela not in magi2.CHECKPOINTS:
            raise ValueError("Select exl3 or nvfp4 for Tela MAGI-2")
        releases = (*magi2.releases(tela), MAGI2_RELEASES[1])  # shared Wan 2.2 VAE
    volume.reload()
    stage = MODEL_DIR / ".split-mcp-downloads"
    if stage.is_symlink():
        raise ValueError("Invalid model staging directory")
    stage.mkdir(exist_ok=True)
    saved = []
    for repo, revision, files in releases:
        metadata = {item.path: item for item in HfApi().get_paths_info(
            repo, [source for source, _ in files], revision=revision, expand=True)}
        if set(metadata) != {source for source, _ in files}:
            raise ValueError(f"Missing pinned files from {repo}")
        for source, relative in files:
            dest = MODEL_DIR
            for part in Path(relative).parts:
                dest = dest / part
                if dest.is_symlink():
                    raise ValueError(f"Symlink in MAGI-2 destination: {relative}")
            info = metadata[source]
            reference = {"repo_id": repo, "filename": source, "revision": revision,
                         "etag": info.lfs.sha256 if info.lfs else info.blob_id, "size_bytes": info.size}
            if dest.exists():
                _magi2_verify(dest, reference)
                print(f"Already present: {relative}", flush=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            print(f"Downloading: {source}", flush=True)
            with tempfile.TemporaryDirectory(dir=stage) as temp:
                path = Path(hf_hub_download(repo, source, revision=revision, local_dir=temp))
                record = _magi2_verify(path, reference)
                model_provenance.write_receipt(MODEL_DIR, dest, record)
                reserve(dest, path)
            volume.commit()
            saved.append(relative)
    return {"saved": saved}


@download_app.function(image=download_image, volumes={"/models": volume}, timeout=86400, max_containers=1)
def publish_model_uploads(upload_id: str, paths: list[str], overwrite: bool):
    from uuid import UUID
    from comfy_split.model_files import reserve

    if str(UUID(upload_id)) != upload_id:
        raise ValueError("Invalid model upload ID")
    volume.reload()
    root = MODEL_DIR.resolve()
    stage = root / ".split-model-uploads" / upload_id
    if stage.resolve(strict=True) != stage:
        raise ValueError("Invalid upload staging directory")
    pairs = []
    for relative in paths:
        target = root / relative
        parts = Path(relative).parts
        if (len(parts) < 2 or parts[0] not in COMFY_MODEL_SUBDIRS or ".." in parts
                or target.resolve() != target):
            raise ValueError("Invalid model destination")
        if not overwrite and os.path.lexists(target):
            raise FileExistsError(relative)
        source = stage / target.name
        require_clean(source)
        pairs.append((source, target))
    for source, target in pairs:
        target.parent.mkdir(parents=True, exist_ok=True)
        if overwrite:
            os.replace(source, target)
        else:
            reserve(target, source)
    volume.commit()


app.include(download_app)


# Gradio Web UI -------------------------------------------------------------

# preserve_model_gui.py を Web UI イメージ内で配置するディレクトリ。
# GUI は隣にある preserve_model.py の関数と定数を読み込む。
REMOTE_SOURCE_DIR: Final = "/root"

GRADIO_VERSION: Final = "6.34.0"
MODAL_VERSION: Final = "1.7.1"

PRESERVE_WEB_REQUIRES_PROXY_AUTH_ENV = "PRESERVE_WEB_REQUIRES_PROXY_AUTH"
PRESERVE_WEB_SCALEDOWN_WINDOW_ENV = "PRESERVE_WEB_SCALEDOWN_WINDOW"
PRESERVE_WEB_FUNCTION_TIMEOUT_ENV = "PRESERVE_WEB_FUNCTION_TIMEOUT"

DEFAULT_SCALEDOWN_WINDOW: Final = 30
MIN_SCALEDOWN_WINDOW: Final = 2
MAX_SCALEDOWN_WINDOW: Final = 1200

DEFAULT_FUNCTION_TIMEOUT: Final = 1800
MIN_FUNCTION_TIMEOUT: Final = 1
MAX_FUNCTION_TIMEOUT: Final = 86400

# preserve_model 側が max_containers=1 で I/O 競合を避けているので
# Web 側も揃える。
MAX_CONTAINERS: Final = 1
MIN_CONTAINERS: Final = 0

DOTENV_PATH = Path(__file__).with_name(".env")


def _reject_dotenv_modal_profile(dotenv_path: Path, shell_value: str | None) -> None:
    """`.env` に書かれた MODAL_PROFILE を拒否する。

    modal は `import modal` の時点で使用プロファイルを確定するため、その後に走る
    `load_dotenv()` の値は無視される。放置すると意図しない Modal アカウントへ
    黙ってデプロイされるので、ここで止める。詳細は docs/operations/modal-profiles.md。
    """
    if not dotenv_path.exists():
        return
    # 値の解釈は load_dotenv と同じパーサーに任せる。自前で分解すると
    # インラインコメントや引用符の扱いがズレて誤検知になる。
    # ただし interpolate=False にする。`${VAR}` を展開すると
    # load_dotenv(override=False) と結果がズレるため、書かれた文字列のまま見る。
    raw = dotenv_values(dotenv_path, interpolate=False).get("MODAL_PROFILE")
    wanted = (raw or "").strip()
    if wanted and wanted != (shell_value or ""):
        raise RuntimeError(
            f"{dotenv_path.name} の MODAL_PROFILE={wanted} は modal に渡りません"
            "（プロファイルは modal の import 時に確定するため）。"
            f"その行を消して、MODAL_PROFILE={wanted} uv run modal ... または"
            f" ./scripts/modal.sh --profile {wanted} ... を使ってください。"
        )


# `.env` は MODAL_PROFILE を上書きできないので、読み込む前の値を控えておく。
_SHELL_MODAL_PROFILE = os.environ.get("MODAL_PROFILE")
load_dotenv(DOTENV_PATH, override=False)
_reject_dotenv_modal_profile(DOTENV_PATH, _SHELL_MODAL_PROFILE)


def _resolve_on_off_env(env_name: str, default: str = "on") -> bool:
    raw = os.environ.get(env_name, default).strip().lower()
    if raw == "on":
        return True
    if raw == "off":
        return False
    raise ValueError(f"Invalid {env_name}: {raw!r}. Allowed values: on, off")


def _resolve_int_env(
    env_name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = os.environ.get(env_name)
    if raw is None:
        return default

    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid {env_name}: {raw!r}. "
            f"Expected an integer between {minimum} and {maximum}."
        ) from exc

    if not minimum <= value <= maximum:
        raise ValueError(
            f"Invalid {env_name}: {raw!r}. "
            f"Expected an integer between {minimum} and {maximum}."
        )

    return value


# 設定が不正ならイメージのビルド前にここで落とす。
REQUIRES_PROXY_AUTH = _resolve_on_off_env(PRESERVE_WEB_REQUIRES_PROXY_AUTH_ENV)
SCALEDOWN_WINDOW = _resolve_int_env(
    PRESERVE_WEB_SCALEDOWN_WINDOW_ENV,
    DEFAULT_SCALEDOWN_WINDOW,
    MIN_SCALEDOWN_WINDOW,
    MAX_SCALEDOWN_WINDOW,
)
FUNCTION_TIMEOUT = _resolve_int_env(
    PRESERVE_WEB_FUNCTION_TIMEOUT_ENV,
    DEFAULT_FUNCTION_TIMEOUT,
    MIN_FUNCTION_TIMEOUT,
    MAX_FUNCTION_TIMEOUT,
)

# GUI 自体には GPU も Volume も不要。モデル保存は同じ App の
# preserve_model 関数へ委譲する。
def gui_image(extra_env: dict[str, str] | None = None):
    return (
        modal.Image.debian_slim(python_version="3.12")
        .pip_install(
            f"gradio=={GRADIO_VERSION}", f"modal=={MODAL_VERSION}",
            "starlette==1.10.0",
            "brotli>=1.2.1", "certifi>=2026.10.19",
        )
        # コンテナ内で再 import されてもデプロイ時と同じ設定にする。
        .env(
            {
                **(extra_env or {}),
                PRESERVE_WEB_REQUIRES_PROXY_AUTH_ENV: (
                    "on" if REQUIRES_PROXY_AUTH else "off"
                ),
                PRESERVE_WEB_SCALEDOWN_WINDOW_ENV: str(SCALEDOWN_WINDOW),
                PRESERVE_WEB_FUNCTION_TIMEOUT_ENV: str(FUNCTION_TIMEOUT),
            }
        )
        .add_local_python_source("comfy_split")
        .add_local_file(
            Path(__file__).as_posix(),
            f"{REMOTE_SOURCE_DIR}/preserve_model.py",
        )
        .add_local_file(
            Path(__file__).with_name("preserve_model_gui.py").as_posix(),
            f"{REMOTE_SOURCE_DIR}/preserve_model_gui.py",
        )
    )


web_image = gui_image()


@app.function(
    image=web_image,
    min_containers=MIN_CONTAINERS,
    max_containers=MAX_CONTAINERS,
    scaledown_window=SCALEDOWN_WINDOW,
    timeout=FUNCTION_TIMEOUT,
)
@modal.concurrent(max_inputs=10)
@modal.asgi_app(requires_proxy_auth=REQUIRES_PROXY_AUTH)
def web():
    import sys

    print(
        f"{PRESERVE_WEB_REQUIRES_PROXY_AUTH_ENV}="
        f"{'on' if REQUIRES_PROXY_AUTH else 'off'}, "
        f"{PRESERVE_WEB_SCALEDOWN_WINDOW_ENV}={SCALEDOWN_WINDOW}, "
        f"{PRESERVE_WEB_FUNCTION_TIMEOUT_ENV}={FUNCTION_TIMEOUT}, "
        f"min_containers={MIN_CONTAINERS}, max_containers={MAX_CONTAINERS}"
    )

    if REMOTE_SOURCE_DIR not in sys.path:
        sys.path.insert(0, REMOTE_SOURCE_DIR)

    from fastapi import FastAPI
    from gradio.routes import mount_gradio_app

    import preserve_model_gui as gui

    blocks = gui.build_interface(show_standalone_options=False)
    # download_model はジェネレータなのでキューを有効にする。
    blocks.queue()

    return mount_gradio_app(app=FastAPI(), blocks=blocks, path="/")
