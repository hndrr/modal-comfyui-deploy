# Splitの任意拡張

splitは任意拡張なしで動作します。ComfyUI標準のワークフロー作成・編集・保存・読み込みも利用できます。キュー、GPU実行、履歴、個別キャンセル、Manager、CPU復元、自動停止はsplit本体が担当します。

[拡張カタログ](../../comfy_split/extension_catalog.toml)には非公開リポジトリも含まれます。掲載されていても、すべての利用者が取得できるとは限りません。以下の既定設定では任意拡張を取得・読み込みせず、GitHub Secretも不要です。非公開リポジトリへのアクセス権がない場合は、その拡張を有効にしないでください。

## 設定

未指定の機能は無効です。利用する拡張・追加ノード・中継をそれぞれ明示してください。

| 変数 | 既定 | 内容 |
| --- | --- | --- |
| `SPLIT_EXTENSIONS` | 空 | カタログの`extensions`からカンマ区切りで選択。登録名は`ambient` |
| `SPLIT_NODE_PACKS` | 空 | `agent-bridge`、`agent-runtime`、`skills-loader`、`gemini`、`jev`、`magi2`からカンマ区切りで選択 |
| `SPLIT_AGENT_BRIDGE` | `off` | `on`でAgentBridge中継を有効化。`agent-bridge`ノードの選択とは独立 |
| `SPLIT_URL` | なし | `scripts/verify_cpu_snapshot.py`の接続先。このスクリプトの実行時だけ必須 |

```dotenv
SPLIT_EXTENSIONS=
SPLIT_NODE_PACKS=
SPLIT_AGENT_BRIDGE=off
```

各設定は独立しています。ノード選択や拡張の有効化だけではモデルを取得しません。

Ambient拡張は`SPLIT_EXTENSIONS=ambient`で有効にできます。必要な追加ノードは`SPLIT_NODE_PACKS`で選択し、AgentBridge中継を使う場合は`SPLIT_AGENT_BRIDGE=on`を指定してください。

## 取得と更新

[拡張カタログ](../../comfy_split/extension_catalog.toml)に配布元、取得するコミット、読み込み先を定義しています。設定や固定コミットを変更したら、`./scripts/modal.sh deploy splitapp.py`で再デプロイします。取得のタイミングは次のとおりです。

| 対象 | 取得する版 | 取得・検証のタイミング |
| --- | --- | --- |
| `SPLIT_EXTENSIONS`の拡張、`SPLIT_AGENT_BRIDGE`の中継 | カタログの固定コミット | デプロイのイメージ作成時にPythonパッケージをインストールし、配布バージョンを確認 |
| `SPLIT_NODE_PACKS`の追加ノード | `revision`があれば固定コミット、なければ既定ブランチのHEAD | デプロイ後、生成・候補環境・GPUセッションのない分離モードでのCPU起動時に更新を確認 |

追加ノードに変更があれば、候補環境を作り、固定依存との整合性とCPUでのノード読み込みを検査してから採用します。この自動更新ではGPU検証を行いません。Managerで追加・更新した候補の反映はCPUとGPUで検証します。[Managerの操作](comfyui-split.md#comfyui-managerによるノード追加更新)を参照してください。

`agent-bridge`ノードとAgentBridge中継は同じ配布元・固定コミットを共有します。ノードの組み合わせはカタログの`node_conflicts`でimportや採用の前に検査します。CPU/GPUは同じ環境版を使い、候補の検証に失敗した場合は更新前の有効環境を維持します。

追加ノードの自動更新に失敗しても、更新前のノード一式が再利用可能なら、同じデプロイ・保存版では取得を繰り返しません。初回導入や保存済みノードの欠落・破損で再利用できない場合は、失敗時刻をJournalに保存し、同じデプロイ・環境では5分間、取得を再試行しません。5分経過後の次のアイドル状態でのCPU起動時に再試行します。待機のためにCPUを稼働させ続けることはありません。再デプロイ・環境変更、または管理者によるJournalの`node_packs_refresh`の明示リセットでは、この待機を解除します。

## Secret

非公開パッケージの取得には、`GITHUB_SECRET_NAME`で指定するModal Secret（既定`github-secret`）内の`GITHUB_TOKEN`を使います。トークンには選択したrepoのContents読み取り権限が必要です。トークンを作成するだけでは非公開リポジトリへのアクセス権は得られず、権限のない拡張を有効にすると取得時にエラーになります。イメージ作成だけで取得が完了する構成では、実行中のCPU/GPUへ渡しません。追加ノードを選択した場合は起動時の取得のためCPUへ渡しますが、GPUへは渡しません。

Secret名が`github-secret`なら、`.env`への追記は不要です。別の名前を使う場合だけ`GITHUB_SECRET_NAME=<Secret名>`を追加します。

外部サービスの認証は、使う機能に応じて次の設定を`.env`へ追加します。値はModal Secretの名前で、キー本体はModal Secret内に保存します。表のSecret名は例です。

| 使う機能 | `.env`に追加する例 | Modal Secret内のキー |
| --- | --- | --- |
| `gemini`ノードのGemini API | `GEMINI_SECRET_NAME=gemini-secret` | `GEMINI_API_KEY` |
| `jev`ノードのTypesafe API | `TYPESAFE_SECRET_NAME=typesafe-secret` | `TYPESAFE_API_KEY` |
| `jev`ノードのOpenRouter API | `OPENROUTER_SECRET_NAME=openrouter-secret` | `OPENROUTER_API_KEY` |
| AgentBridge中継（`SPLIT_AGENT_BRIDGE=on`） | `AGENT_RUNTIME_SECRET_NAME=agent-runtime-secret` | `AGENT_RUNTIME_BRIDGE_TOKEN` |

未使用機能にはSecret依存を付けません。AgentBridgeの中継用Secretは`SPLIT_AGENT_BRIDGE=on`の場合だけ渡し、ノードを選択しただけでは渡しません。

## 設定と保存済みデータ

有効化には`SPLIT_EXTENSIONS`、`SPLIT_NODE_PACKS`、`SPLIT_AGENT_BRIDGE`を使います。拡張・追加ノードは未指定または空文字列で、中継は未指定または`off`で無効になります。廃止した`COMFYUI_AMBIENT_MODE`が残っている場合は、移行先の設定名を示すエラーで停止します。`.env`やシェル設定から旧変数を削除し、以前この変数で有効にしていた機能を新しい設定で明示してください。

拡張の選択解除だけでは、保存済みデータやJournal内の拡張状態を削除しません。

## モデル配置

モデル定義は各拡張で管理します。`scripts/prepare_models.py`は、version 1のJSON manifestに列挙された資産を`preserve_model.py`の保存処理で`comfy-model` Volumeへ配置します。

```sh
./scripts/modal.sh run scripts/prepare_models.py --manifest /path/to/models.json
```

manifestは`{"version": 1, "assets": [...]}`形式です。各資産に`repo_id`、40桁の固定`revision`、`filename`、`destination_subdir`を指定し、任意で`expected_sha256`を付けます。全資産の形式を検証してから配置を開始します。起動やデプロイではモデルを取得しません。拡張ごとのモデル選択・生成仕様はカタログの配布元repoで管理します。

CPU実行制御の`extensions/ComfyUI-Modal-Bridge`とGPU表示の`extensions/ComfyUI-Modal-Control`はsplitに同梱する拡張です。ここで選択する任意パッケージとは別に読み込まれます。

## ローカル検証

```sh
uv sync --locked --extra split-test
uv run --locked --extra split-test python scripts/test_standalone.py
```

標準スイートは全登録拡張のimportを禁止し、通常生成・CPU復元・拡張フック・候補環境・Secretの分離を検証します。[テストの配置](../../tests/README.md)を参照してください。

実パッケージとのAPI・通信・保存形式の契約は各拡張repoで管理します。検証対象のsplitチェックアウトを明示し、実際のController・Journal・workerに接続して検証します。splitのPython依存とCIは非公開repoの取得権限を必要としません。


## MAGI-2 Native（任意）

[comfyui-magi2-native](https://github.com/Colnb83/comfyui-magi2-native) を管理対象として導入するには、既存の `SPLIT_NODE_PACKS` の値に `magi2` を追加し、Splitを再デプロイします（未指定なら追加されません）。既存の候補環境・GuardDog・依存制約による検証を利用します。別途ManagerでGit URLから同じノードを導入する場合は、管理対象としての追加と併用しないでください。

GPUはRTX PRO 6000（96 GB）を指定します。自動選択も通常のローカル生成として同機種を選びます。Torch 2.10.0+cu130、Triton 3.6.0、Transformers 5.24.0 を使った Split の CPU イメージで、固定したノードの GuardDog 検査、依存関係の整合性、11種類のノードの読み込みを確認しています。

### モデルの準備

メインモデルは既存のMCP `add_model` で取得できます。未取得の場合は既存の管理者CLIでも取得できます。

```bash
./scripts/modal.sh run preserve_model.py::preserve_model \
  --repo-id colinb83/MAGI-2-preview-NVFP4 \
  --filename comfyui/diffusion_models/magi2_preview_nvfp4_comfy.safetensors \
  --revision 484ae6050a15ccf6f48163762c0d6466a1c342bc \
  --destination-subdir diffusion_models \
  --expected-sha256 7ab1f8107d1a1bffd7b12cf01cf42c06f9f22eb4d61c24d4a621ef7ee06dfd68
```

メインモデルの取得処理が終了してから、不足する約62 GBの補助ファイルを追加します。

```bash
./scripts/modal.sh run preserve_model.py::preserve_magi2_assets
```

既存のモデル保存と同じ `huggingface-secret`、`comfy-model` Volume、スキャナーを使います。公開リポジトリの固定コミット・固定ファイル一覧に限定し、チェックサムを照合してから配置します。既存ファイルの上書きは行いません。1080p用Refinerは対象外です。

保存先:

- `/models/diffusion_models/magi2_preview_nvfp4_comfy.safetensors`
- `/models/vae/wan2.2_vae.safetensors`（Comfy-Org 配布版）
- `/models/magi2/text_encoder/`
- `/models/magi2/stable-audio-open-1.0/`

### 最初の生成

RTX PRO 6000（`RTX-PRO-6000`）で、896×512・24ステップの設定から10秒の音声付き動画を生成できました。下表の設定はどちらのワークフローでも使えます。ComfyUI の画面で開く場合は [UI 形式](https://github.com/Colnb83/comfyui-magi2-native/blob/dc3b74587ba03c28463e80ae0ef18a70d7445ba6/workflows/magi2_model.json)、MCP から実行する場合は [API 形式](https://github.com/Colnb83/comfyui-magi2-native/blob/dc3b74587ba03c28463e80ae0ef18a70d7445ba6/workflows/magi2_model_api.json)を使います。

| ノード | 設定 |
| --- | --- |
| `VAELoader` | `wan2.2_vae.safetensors` |
| `MAGI2TextEncode`（正・負の両方） | `text_encoder_device` を `gpu (low RAM)` に設定 |
| `EmptyMAGI2Latent` | 幅896、高さ512、バッチサイズ1 |
| `MAGI2Sigmas` | 24ステップ、shift 7 |
| `MAGI2SamplerUniPC` | 上流グラフの UniPC サンプラーを使用 |

試験生成では、草原を歩くキツネ、日光、鳥の声をプロンプトで指定しました。出力の序盤・中盤・終盤でキツネが移動する様子を確認し、MP4 にステレオ音声が入っていることも確認しました。480×272・Euler 8ステップの試験では、ジョブは完了しても映像はほぼ黒く、音声もほぼ無音でした。

MAGI-2 選択時の GPU 実行では、PyTorch のアロケーター設定が未指定の場合に `expandable_segments:True` を使います。
