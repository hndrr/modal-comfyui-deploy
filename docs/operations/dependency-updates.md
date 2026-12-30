# 依存の更新通知

GitHub Actions の「Upstream releases」は毎日2回、日本時間の9時30分と21時30分にすべての対象をまとめて確認する設定です。必要なときは手動でも実行できます。

ComfyUI・tela・comfyui-mcp・Modal SDK・Gradio の新しい安定版は、公式の変更内容と、このリポジトリで影響を確認する箇所を Issue にまとめます。ComfyUI の Issue には、直前の安定版と新しい版が指定する frontend・Manager・comfy-kitchen の比較表が付きます。

Gradio は PyPI で公開された安定版のうち、`pyproject.toml` の固定版より新しいものを通知します。各バージョンの変更履歴に加え、PyPI の直接依存に `meteorjson` が含まれるかを記載します。更新時は `pyproject.toml` と `preserve_model.py` の固定版を揃え、`uv.lock` を更新します。ローカル版と Split のモデル保存画面も確認します。

音声処理の `audio.cpp`、`speech.cpp`、`irodori-cpu` は、固定版より新しい `vX.Y.Z` 形式のタグだけを数値で比較して通知します。ドラフト、プレリリース、`v0.9.10-preview` などの接尾辞付きタグを除きます。通知の公式リリースと固定版からの差分を確認し、手動で更新します。`audio.cpp` は `comfy_split/music.py` の `VERSION` とビルド用の完全なコミット SHA（`REVISION`）を更新し、[利用ガイドの「作曲に使うモデル」](../guides/split-studio.md#作曲に使うモデル) にある `audio.cpp` の版の表記とリンク先の SHA も揃えてください。

`speech.cpp` の更新では `comfy_split/voice.py` の `SPEECH_VERSION` と Linux x64 CPU 版の SHA-256 を更新し、Haas で [時刻付きの文字起こし](../guides/voice.md) を確認してください。ビルド時に公式の `SHA256SUMS` とも照合します。

`irodori-cpu` の更新では同じファイルの `IRODORI_VERSION` と Linux x64 版の SHA-256 を更新し、公式の `SHA256SUMS`、モデルと話者ファイルの互換性、[CPU 合成と再利用](../guides/voice.md)、WAV の形式と尺を確認してください。

同じ依存に未対応の通知 Issue があれば、新しい版の情報をそこにコメントします。一度の確認で見つかった複数の版はまとめて掲載します。対応済みの Issue を閉じた後は、次の更新で新しい Issue を作成します。

リリースノートとコミット件名からは変更内容を抜粋し、転載時に外部 Issue・PR の参照と投稿者のメンションを取り除きます。原文は公式リリースとコミット差分のリンクから確認できます。

Tela の Issue には直前の安定版との差分が載ります。新しい生成モードや引数を `generate_h3` と Studio で提供するかを Issue ごとに判断します。H3 と RelayVSR X2/X4 は Split のデプロイ時に同じ安定版を選び、配布物の SHA-256 を照合します。H3 の重みはモデル Volume で管理し、RelayVSR の重みは `comfy_split/relayvsr.py` でリビジョンを固定しています。更新する場合は、C API の互換性と拡大後の画角・フレーム時刻・音声を確認します。

FlashVSR+ は、ビルドに使う固定 SHA と上流の既定ブランチを比較します。Hugging Face は、RelayVSR X2/X4 と FlashVSR+ Turbo のイメージが取得するファイルの内容変更・追加・削除を通知します。同じ重みのままモデルカードだけが変わった場合は通知を省きます。
