"""Hugging FaceのモデルをModalボリュームへ保存するためのGradio GUI"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple, Any
from urllib.parse import urlparse

REPO_PROFILE_FILE = Path(__file__).with_name(".modal-profile")


def _apply_repo_modal_profile(profile_file: Path = REPO_PROFILE_FILE) -> None:
    """`.modal-profile` の固定先を MODAL_PROFILE に反映する。

    modal は `import modal` の時点で使用プロファイルを確定するため、必ず
    その前に呼ぶこと。シェルで指定済みの MODAL_PROFILE が優先される点は
    `scripts/modal.sh` や資産管理画面と同じ。詳細は docs/operations/modal-profiles.md。
    """
    if os.environ.get("MODAL_PROFILE", "").strip():
        return
    try:
        lines = profile_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        pinned = line.strip()
        if pinned and not pinned.startswith("#"):
            os.environ["MODAL_PROFILE"] = pinned
            return


# import modal より前に実行する必要がある。
_apply_repo_modal_profile()

import gradio as gr  # noqa: E402
import modal  # noqa: E402
from modal import Function, FunctionCall  # noqa: E402
from modal.exception import ConnectionError as ModalConnectionError  # noqa: E402
from modal.exception import InvalidError as ModalInvalidError  # noqa: E402
from modal.exception import NotFoundError as ModalNotFoundError  # noqa: E402
from modal.exception import RemoteError as ModalRemoteError  # noqa: E402
from modal.exception import TimeoutError as ModalTimeoutError  # noqa: E402

# preserve_model.py を動的に読み込んで、元の関数や定数を再利用する
_MODULE_PATH = Path(__file__).with_name("preserve_model.py")
_SPEC = importlib.util.spec_from_file_location("preserve_model_module", _MODULE_PATH)
_MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(_MODULE)

_PRESERVE_FUNCTION = _MODULE.preserve_model
_APP = _MODULE.app
_COMFY_MODEL_SUBDIRS = sorted(_MODULE.COMFY_MODEL_SUBDIRS)
# Modal 側が進捗を書き込む Dict。FunctionCall ID をキーにして読む。
_PROGRESS_DICT_GETTER = _MODULE.progress_dict
PROGRESS_POLL_SECONDS: float = _MODULE.PROGRESS_POLL_SECONDS


@dataclass
class AppConfig:
    """デプロイ済み関数を引くときの参照先。

    Modal のコンテナ内で動く場合 (`preserve_model.py::web`) は一時 App を
    起動できないため、ここで指定した名前の関数を `Function.from_name()` で引く。
    ローカル実行では `modal.App.run()` の一時コンテナを使うので参照されない。
    """

    deployed_app_name: str
    deployed_function_name: str


CONFIG = AppConfig(
    deployed_app_name=os.getenv("PRESERVE_MODEL_DEPLOYED_APP", "preserve-model"),
    deployed_function_name=os.getenv(
        "PRESERVE_MODEL_DEPLOYED_FUNCTION", "preserve_model"
    ),
)


async def _run_aio_or_sync(callable_obj, *args, **kwargs):
    """callable_obj.aio(...) があれば await し、なければ同期版をスレッド経由で実行する"""

    aio_impl = getattr(callable_obj, "aio", None)
    if aio_impl is not None:
        return await aio_impl(*args, **kwargs)

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: callable_obj(*args, **kwargs))


async def _spawn_modal_function(modal_function, **kwargs) -> FunctionCall:
    """Modal関数の spawn を非同期的に扱う"""

    spawn_callable = getattr(modal_function, "spawn", None)
    if spawn_callable is None:
        raise AttributeError("指定された Modal 関数に spawn が見つかりません")
    return await _run_aio_or_sync(spawn_callable, **kwargs)


async def _await_function_call(
    call: FunctionCall, timeout: Optional[float] = None
) -> Optional[dict]:
    """FunctionCall.get を非同期的に待ち受ける"""

    get_callable = getattr(call, "get", None)
    if get_callable is None:
        raise AttributeError("FunctionCall に get が定義されていません")
    return await _run_aio_or_sync(get_callable, timeout=timeout)


async def _get_remote_function(app_name: str, function_name: str) -> Function:
    """Function.from_name の同期/非同期差を吸収する"""

    return await _run_aio_or_sync(Function.from_name, app_name, function_name)


def _run_async(coro):
    """Gradioコールバックから安全に非同期処理を実行する"""
    try:
        return asyncio.run(coro)
    except RuntimeError as err:  # 既存イベントループが動作中の場合に備える
        if "asyncio.run() cannot be called" not in str(err):
            raise
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            asyncio.set_event_loop(None)
            loop.close()


async def _invoke_preserve(
    repo_id: str,
    filename: str,
    revision: Optional[str],
    destination_subdir: Optional[str],
) -> Tuple[FunctionCall, bool, Optional[dict], Optional[Any]]:
    async def _spawn_and_poll(
        modal_function, app_handle: Optional[Any], **spawn_kwargs
    ) -> Tuple[FunctionCall, bool, Optional[dict], Optional[Any]]:
        call = await _spawn_modal_function(modal_function, **spawn_kwargs)
        result = None
        try:
            result = await _await_function_call(call, timeout=0.5)
            completed = True
        except (asyncio.TimeoutError, ModalTimeoutError):
            completed = False
        return call, completed, result, app_handle

    # Modal のコンテナ内では一時 App を起動できないため、デプロイ済み関数を引く。
    # ローカルでは app.run() の一時コンテナを使うので事前デプロイは要らない。
    if not modal.is_local():
        try:
            remote_function: Function = await _get_remote_function(
                CONFIG.deployed_app_name, CONFIG.deployed_function_name
            )
        except ModalNotFoundError as exc:  # デプロイ済み関数が存在しない場合
            raise ModalInvalidError(
                f"デプロイ済みのアプリ '{CONFIG.deployed_app_name}' または関数 '{CONFIG.deployed_function_name}' が見つかりません"
            ) from exc
        return await _spawn_and_poll(
            remote_function,
            None,
            repo_id=repo_id,
            filename=filename,
            revision=revision or None,
            destination_subdir=destination_subdir or None,
        )

    async with _APP.run(detach=True) as running_app:
        return await _spawn_and_poll(
            _PRESERVE_FUNCTION,
            running_app,
            repo_id=repo_id,
            filename=filename,
            revision=revision or None,
            destination_subdir=destination_subdir or None,
        )


def _format_bytes(value: Optional[int]) -> str:
    if value is None:
        return "不明"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TiB"


def _format_progress(entry: Optional[dict], elapsed: float) -> str:
    """Modal 側が書いた進捗を 1 行にまとめる"""

    minutes, seconds = divmod(int(elapsed), 60)
    clock = f"{minutes}分{seconds:02d}秒"
    if not entry:
        return f"Modal 側で実行中です（経過 {clock}）"

    phase = entry.get("phase")
    if phase == "preparing":
        return f"保存先を準備しています（経過 {clock}）"
    if phase == "downloading":
        downloaded = entry.get("downloaded_bytes")
        total = entry.get("total_bytes")
        ratio = ""
        if isinstance(downloaded, int) and isinstance(total, int) and total > 0:
            ratio = f" ({downloaded / total * 100:.1f}%)"
        return (
            f"ダウンロード中: {_format_bytes(downloaded)} / {_format_bytes(total)}"
            f"{ratio}（経過 {clock}）"
        )
    if phase == "scanning":
        return "モデルファイルを検査しています"
    if phase == "copying":
        return f"Volume へコピーしています（経過 {clock}）"
    if phase == "done":
        return f"Modal 側の保存処理が完了しました（所要 {clock}）"
    if phase == "error":
        return f"Modal 側でエラーが発生しました: {entry.get('message')}"
    return f"Modal 側で実行中です（経過 {clock}）"


def _read_progress(call_id: Optional[str]) -> Optional[dict]:
    if not call_id:
        return None
    try:
        return _PROGRESS_DICT_GETTER().get(call_id)
    except Exception:  # pragma: no cover - 進捗が読めなくても本処理は続く
        return None


def _poll_until_done(
    call: FunctionCall, call_id: Optional[str]
) -> Tuple[bool, Optional[dict], Optional[str]]:
    """完了までポーリングしつつ、その都度の進捗テキストを yield する。

    戻り値は最後の yield ではなく、ジェネレータの StopIteration.value で受け取る。
    """
    started = time.monotonic()
    while True:
        try:
            result = _run_async(_await_function_call(call, timeout=PROGRESS_POLL_SECONDS))
            return True, result, None
        except (asyncio.TimeoutError, ModalTimeoutError):
            pass
        except Exception as exc:  # 実行時エラーは呼び出し側で整形する
            return False, None, str(exc)
        entry = _read_progress(call_id)
        elapsed = time.monotonic() - started
        yield _format_progress(entry, elapsed)


def _schedule_app_stop(call: FunctionCall, app_handle: Optional[Any]) -> None:
    """FunctionCall完了後にAppを停止する補助処理をバックグラウンドで走らせる"""

    if app_handle is None or not hasattr(app_handle, "stop"):
        return

    async def _wait_and_stop() -> None:
        try:
            await _await_function_call(call, timeout=None)
        except Exception:
            pass
        try:
            await _run_aio_or_sync(app_handle.stop)
        except Exception:
            pass

    threading.Thread(target=lambda: asyncio.run(_wait_and_stop()), daemon=True).start()


def _cancel_inflight_call(call: FunctionCall, app_handle: Optional[Any]) -> None:
    """GUI側が中断された場合にFunctionCallをキャンセルしAppも終了させる"""

    async def _cancel_and_stop() -> None:
        try:
            await _run_aio_or_sync(call.cancel, terminate_containers=True)
        except Exception:
            pass

        if app_handle is None or not hasattr(app_handle, "stop"):
            return
        try:
            await _run_aio_or_sync(app_handle.stop)
        except Exception:
            pass

    threading.Thread(
        target=lambda: asyncio.run(_cancel_and_stop()), daemon=True
    ).start()


def _parse_repo_and_filename(raw: str) -> Tuple[str, str, Optional[str]]:
    """入力文字列からリポジトリID・ファイル名・URLで指定された場合のリビジョンを抽出する"""
    value = raw.strip()
    if not value:
        raise ValueError("リポジトリとファイルの指定が空です。")

    # Hugging Faceのresolve URLに対応
    if "huggingface.co" in value:
        parsed = urlparse(value)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 3:
            raise ValueError("URLからリポジトリIDとファイル名を特定できませんでした。")

        special_prefixes = {"datasets", "spaces", "models"}
        prefix = parts[0] if parts[0] in special_prefixes else None
        repo_parts_start = 1 if prefix else 0
        if len(parts) - repo_parts_start < 2:
            raise ValueError("URLからリポジトリIDを特定できませんでした。")

        repo_core_parts = parts[repo_parts_start : repo_parts_start + 2]
        repo_id = "/".join(repo_core_parts)

        filename_parts = parts[repo_parts_start + 2 :]
        if not filename_parts:
            raise ValueError("URLにファイルパスが含まれていません。")

        revision = None
        special_segment = filename_parts[0]
        if len(filename_parts) >= 2 and special_segment in {"resolve", "blob"}:
            revision = filename_parts[1]
            filename_parts = filename_parts[2:]

        if not filename_parts:
            raise ValueError("URLにファイルパスが含まれていません。")

        filename = "/".join(filename_parts)
        if prefix and prefix != "models":
            raise ValueError(
                "現在のGUIはモデルリポジトリのみ対応しています。datasetsやspacesは直接指定してください。"
            )
        return repo_id, filename, revision

    if "::" in value:
        repo_id, filename = (part.strip() for part in value.split("::", 1))
    else:
        parts = value.split()
        if len(parts) < 2:
            raise ValueError(
                "スペースまたは'::'でリポジトリIDとファイルパスを区切ってください。"
            )
        repo_id, filename = parts[0], " ".join(parts[1:])

    if not repo_id or not filename:
        raise ValueError("リポジトリIDとファイルパスの両方を指定してください。")

    return repo_id, filename, None


def download_model(
    repo_and_file: str,
    revision: str,
    destination_subdir: str,
):
    call: Optional[FunctionCall] = None
    app_handle: Optional[Any] = None
    finished_normally = False
    try:
        try:
            repo_id, filename, revision_from_input = _parse_repo_and_filename(
                repo_and_file
            )
        except ValueError as exc:
            yield str(exc), gr.update(interactive=True)
            return

        def _auto_detect_subdir(filename: str) -> Optional[str]:
            """ファイルパス中から保存先候補を推測する"""

            for part in Path(filename).parts:
                if part in _COMFY_MODEL_SUBDIRS:
                    return part
            return None

        if destination_subdir == "(自動判定)":
            destination_subdir = ""

        chosen_revision = revision_from_input or revision.strip() or "main"
        chosen_subdir = destination_subdir or None
        auto_selected = False
        detected_subdir = _auto_detect_subdir(filename)

        if chosen_subdir is None:
            if detected_subdir is None:
                yield (
                    "ComfyUIの保存先を自動判定できませんでした。\n"
                    "プルダウンから保存先サブディレクトリを選択してください。",
                    gr.update(interactive=True),
                )
                return
            chosen_subdir = detected_subdir
            auto_selected = True

        yield (
            "Modalへリクエストを送信しています...\n"
            f"- リポジトリ: {repo_id.strip()}\n"
            f"- 対象ファイル: {filename.strip()}\n"
            f"- リビジョン: {chosen_revision}\n"
            "この処理には数十秒かかる場合があります。",
            gr.update(interactive=False),
        )

        try:
            call, completed, result_info, app_handle = _run_async(
                _invoke_preserve(
                    repo_id=repo_id.strip(),
                    filename=filename.strip(),
                    revision=chosen_revision,
                    destination_subdir=chosen_subdir,
                )
            )
            _schedule_app_stop(call, app_handle)
        except ModalConnectionError:
            yield "Modalサーバーに接続できません。CLIでログイン済みか、ネットワーク設定をご確認ください。", gr.update(
                interactive=True
            )
            return
        except ModalInvalidError as exc:
            yield f"Modal側で入力内容が無効と判定されました: {exc}", gr.update(
                interactive=True
            )
            return
        except ModalRemoteError as exc:
            message = str(exc)
            if "404" in message or "Not Found" in message:
                yield (
                    "Hugging Faceで指定されたファイルが見つかりませんでした。\n"
                    "リポジトリID・リビジョン・ファイルパスを再確認してください。",
                    gr.update(interactive=True),
                )
                return
            yield f"リモート実行中にエラーが発生しました: {message}", gr.update(
                interactive=True
            )
            return
        except Exception as exc:  # pylint: disable=broad-except
            yield f"予期しないエラーが発生しました: {exc}", gr.update(interactive=True)
            return

        call_id = getattr(call, "object_id", None)
        app_id = getattr(app_handle, "app_id", None) if app_handle else None
        remote_error: Optional[str] = None

        if not completed:
            # 完了まで待ちながら、Modal 側が書いた進捗をそのまま画面に流す。
            poller = _poll_until_done(call, call_id)
            while True:
                try:
                    progress_text = next(poller)
                except StopIteration as stop:
                    completed, result_info, remote_error = stop.value
                    break
                yield progress_text, gr.update(interactive=False)

        if remote_error:
            yield (
                f"リモート実行中にエラーが発生しました: {remote_error}",
                gr.update(interactive=True),
            )
            return

        status_message = (
            "Modal側でモデル保存処理が完了しました。"
            if completed
            else "Modal側で処理が継続中です。`modal app logs` で確認してください。"
        )

        msg_lines = [
            status_message,
            f"- 実行モード: {'ローカル(app.run)' if modal.is_local() else 'デプロイ済み関数'}",
            f"- リポジトリ: {repo_id.strip()}",
            f"- 対象ファイル: {filename.strip()}",
            f"- リビジョン: {chosen_revision}",
            f"- 保存先サブディレクトリ: {chosen_subdir if not auto_selected else f'自動判定({chosen_subdir})'}",
        ]
        if result_info and completed:
            if source := result_info.get("provenance"):
                msg_lines.extend([f"- 配布コミット: {source['revision']}", f"- SHA-256: {source['sha256']}"])
            destination_path = result_info.get("destination")
            size_bytes = result_info.get("size_bytes")
            completed_at = result_info.get("completed_at")
            if destination_path:
                msg_lines.append(f"- 保存先パス: {destination_path}")
            if size_bytes is not None:
                msg_lines.append(f"- 保存サイズ: {size_bytes} バイト")
            if completed_at:
                msg_lines.append(f"- 完了時刻(UTC): {completed_at}")
        if app_id:
            msg_lines.append(f"- App ID: {app_id}")
        if call_id:
            msg_lines.append(f"- コールID: {call_id}")

        finished_normally = True
        yield "\n".join(msg_lines), gr.update(interactive=True)
    finally:
        if call is not None and not finished_normally:
            _cancel_inflight_call(call, app_handle)


def reset_form():
    return (
        "",
        "main",
        "(自動判定)",
        "",
        gr.update(interactive=True),
    )


def _parse_cli_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """CLI引数を解析してGUI起動時の挙動を上書きできるようにする"""

    parser = argparse.ArgumentParser(
        description="Hugging FaceモデルをModalへ保存するGUIを起動します",
    )
    parser.add_argument(
        "--share",
        action="store_true",
        help="Gradioの共有URLを有効化します",
    )
    parser.add_argument(
        "--server-port",
        type=int,
        help="GUIを起動するポートを指定します",
    )
    parser.add_argument(
        "--server-name",
        help="GUIをバインドするホスト名またはIPを指定します",
    )
    return parser.parse_args(argv)


def build_model_import_panel(*, show_standalone_options: bool = True) -> None:
    """Render the reusable Hugging Face import controls in the current Blocks."""

    options_help = (
        "実行のたびに `modal.App.run()` で一時コンテナを起動します。事前のデプロイは不要です。"
        if show_standalone_options
        else f"デプロイ済みの `{CONFIG.deployed_app_name}` App の `{CONFIG.deployed_function_name}` 関数を呼び出します。"
    )
    # Modal CLI へのログインが要るのはローカル実行のときだけ。
    # コンテナ内ではコンテナ ID で認証されるため、その案内を出すと誤りになる。
    intro = (
        "`preserve_model.py` の処理をGUIから呼び出します。Modal CLIでログイン済みであることを確認してください。"
        if show_standalone_options
        else "`preserve_model.py` の処理をGUIから呼び出します。"
    )
    gr.Markdown(
        "### Hugging FaceのモデルをModalボリュームに保存\n"
        f"{intro}\n\n"
        f"{options_help}"
    )

    repo_and_file_input = gr.Textbox(
        label="リポジトリとファイルの指定",
        value="",
        placeholder="Comfy-Org/Qwen-Image-Edit_ComfyUI::split_files/diffusion_models/model.safetensors",
        info="'リポジトリID::ファイルパス'またはスペース区切り、もしくはresolve URLを指定できます",
    )
    revision_input = gr.Textbox(
        label="リビジョン(ブランチ名/タグ/コミット)",
        value="main",
        info="空欄の場合はmainを使用します (URLにresolveが含まれていた場合はその指定を優先)",
    )
    subdir_choices = ["(自動判定)"] + _COMFY_MODEL_SUBDIRS
    destination_dropdown = gr.Dropdown(
        label="保存先サブディレクトリ",
        choices=subdir_choices,
        value="(自動判定)",
        info="空欄の場合はファイルパスから自動で判定します",
    )

    output = gr.Markdown()
    submit_btn = gr.Button("Modalへ保存の実行")
    reset_btn = gr.Button("入力をリセット")

    submit_btn.click(
        fn=download_model,
        inputs=[repo_and_file_input, revision_input, destination_dropdown],
        outputs=[output, submit_btn],
    )
    reset_btn.click(
        fn=reset_form,
        outputs=[
            repo_and_file_input,
            revision_input,
            destination_dropdown,
            output,
            submit_btn,
        ],
    )


def build_interface(*, show_standalone_options: bool = True) -> gr.Blocks:
    """UI 全体を組み立てて返す。

    ローカル実行と Modal 上の Web 版で同じものを使う。違いは
    `show_standalone_options` による説明文だけ。
    """

    with gr.Blocks(title="Modal: Hugging Face モデル取り込み") as demo:
        build_model_import_panel(show_standalone_options=show_standalone_options)

    return demo


def main(argv: Optional[list[str]] = None) -> None:
    args = _parse_cli_args(argv)

    launch_kwargs = {}
    if args.share:
        launch_kwargs["share"] = True
    if args.server_port is not None:
        launch_kwargs["server_port"] = args.server_port
    if args.server_name:
        launch_kwargs["server_name"] = args.server_name

    build_interface().launch(**launch_kwargs)


if __name__ == "__main__":
    main()
