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
| `SPLIT_NODE_PACKS`の追加ノード | `revision`があれば固定コミット、なければ既定ブランチのHEAD | デプロイ後、生成・候補環境・GPUセッションのない分離モードで ComfyUI の CPU プロセスを起動するときに更新を確認 |

追加ノードに変更があれば、候補環境を作り、固定依存との整合性とCPUでのノード読み込みを検査してから採用します。この自動更新ではGPU検証を行いません。Managerで追加・更新した候補の反映はCPUとGPUで検証します。[Managerの操作](comfyui-split.md#comfyui-managerによるノード追加更新)を参照してください。

`agent-bridge`ノードとAgentBridge中継は同じ配布元・固定コミットを共有します。ノードの組み合わせはカタログの`node_conflicts`でimportや採用の前に検査します。CPU/GPUは同じ環境版を使い、候補の検証に失敗した場合は更新前の有効環境を維持します。

追加ノードの自動更新に失敗しても、更新前のノード一式が再利用可能なら、同じデプロイ・保存版では取得を繰り返しません。初回導入や保存済みノードの欠落・破損で再利用できない場合は、失敗時刻をJournalに保存し、同じデプロイ・環境では5分間、取得を再試行しません。5分経過後の次のアイドル状態で ComfyUI の CPU プロセスを起動するときに再試行します。待機のためにCPUを稼働させ続けることはありません。再デプロイ・環境変更、または管理者によるJournalの`node_packs_refresh`の明示リセットでは、この待機を解除します。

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

Split は任意パッケージの設定にかかわらず、CPU 実行制御の `ComfyUI-Modal-Bridge`、GPU 表示の `ComfyUI-Modal-Control`、以下の ACE Music 参照ノードを読み込みます。

### ACE Music で歌声と曲調を参照する

Split はデプロイのたびに [ComfyUI-ACE-Music-Reference](https://github.com/hndrr/ComfyUI-ACE-Music-Reference/blob/main/README.ja.md) の `main` の最新コミットを一度だけ取得し、CPU と GPU で同じ版を使います。採用したコミットの SHA はデプロイ時のログに表示されます。GitHub から版を取得できない場合はデプロイが停止します。

[Split を再デプロイ](comfyui-split.md#1-デプロイ)すると、既存の環境でも参照ノードが最新版になります。Manager での追加は不要です。CPU 側だけが更新されるのを防ぐため、Manager の「すべて更新」でもこのノードの版は変わりません。

モデル用 Volume の直下が ComfyUI の `models/` に相当します。\
[モデルの配置](https://github.com/hndrr/ComfyUI-ACE-Music-Reference/blob/main/README.ja.md#モデルの配置)に従い、チェックポイントを `/checkpoints/` に置いてください。

参照用の重みの配置先 `ace_music_v1_flash/` は、`scripts/prepare_models.py` や MCP からは指定できません。\
リポジトリのルートから手元の3ファイルを転送します。モデル用 Volume の名前が既定の `comfy-model` と異なる場合だけ、`MODEL_VOLUME` を変更してください。

```sh
MODEL_VOLUME=comfy-model
scripts/modal.sh volume put "$MODEL_VOLUME" ./ms2_latent_encoder.safetensors /ace_music_v1_flash/audio-encoder/ms2/
scripts/modal.sh volume put "$MODEL_VOLUME" ./flash-audiotok-lm-lora.safetensors /ace_music_v1_flash/audio-encoder/tokenizer/
scripts/modal.sh volume put "$MODEL_VOLUME" ./flash-audiotok-lm-projector.safetensors /ace_music_v1_flash/audio-encoder/tokenizer/
```

ComfyUI で **テンプレート → ComfyUI-ACE-Music-Reference → voice-style-3node** を開き、Flash のチェックポイントを選び直します。ノードは接続済みです。

1. **Load Audio · Vocals** で分離した歌声、**Load Audio · Style** で伴奏や歌入りの曲を選びます。**ACE Music Flash Reference CLIP** の入力は歌声が `voice_audio`、曲調が `style_audio` です。使わない入力は外します。
2. Reference CLIP で、歌声の `voice_start`・`voice_end`（初期値は1〜9秒）と曲調の `style_start`・`style_end`（初期値は6〜24秒）を、各音源に収まる **3〜20秒間** に調整します。開始と終了を両方 `-1` にすると自動で区間を選びます。
3. 歌声を使う場合は、参照区間で実際に歌っている言葉だけを `voice_lyrics` に入力します。自動選択の場合は、まずこの欄を空にして一度実行し、エラーに表示される区間を確認します。
4. ComfyUI 公式の **ACE Music Flash Generate Music** で曲の説明と新しい歌詞を設定し、実行します。

Reference CLIP が歌声や曲調の情報を Generate Music に渡し、**ACE Music Flash Reference Latent** が参照区間を保護した **KSampler** 用の入力を作ります。**ACE Music Flash Trim Reference** が KSampler の出力から先頭の参照区間と無音を取り除きます。配線の詳細は[3ノード構成のワークフロー](https://github.com/hndrr/ComfyUI-ACE-Music-Reference/blob/main/README.ja.md#3ノード構成のワークフローで曲を作る)を参照してください。

テンプレートでは Reference CLIP の `reference_ranges` が **Preview as Text**（表示名 **Reference ranges (seconds)**）に接続済みで、実際に使った参照区間を秒単位で確認できます。

従来の統合ノード **ACE Music Flash · Voice & Style Reference** で保存したワークフローもそのまま使えます。参照区間を表示するには、このノードの `reference_ranges` を **Preview as Text** につなぎます。

参照ノードは ComfyUI の内部 API を使います。ComfyUI 本体の版を固定しても、参照ノードは再デプロイ時の `main` の最新版になります。固定する前に、独立リポジトリの [対応環境とライセンス](https://github.com/hndrr/ComfyUI-ACE-Music-Reference/blob/main/README.ja.md#対応環境とライセンス)で、動作確認済みの ComfyUI の版を確認してください。

- 本体の更新で互換性の問題が生じ、参照ノードが ComfyUI v0.50.0 に対応している場合は、[Split のデプロイ手順](comfyui-split.md#1-デプロイ)に従って `SPLIT_COMFYUI_REVISION` に `908b255d84823bcd8449ce149bdd1ef3706a6490` を指定し、本体を v0.50.0 に固定できます。
- 参照ノードの変更が原因の場合は、独立リポジトリの `main` に修正が入ってから Split を再デプロイしてください。

参照ノードのテストは Split の CI には含まれません。手元で確認するには、[独立リポジトリの `main`](https://github.com/hndrr/ComfyUI-ACE-Music-Reference/tree/main) を取得し、Python 3.11 以上と NumPy が入った環境でリポジトリのルートから `python -m unittest discover -s tests` を実行します。`COMFYUI_DIR` が未設定の場合、[CPU 結合テスト](https://github.com/hndrr/ComfyUI-ACE-Music-Reference/blob/main/README.ja.md#テストの実行)はスキップされます。

## ローカル検証

```sh
uv sync --locked --extra split-test
uv run --locked --extra split-test python scripts/test_standalone.py
```

標準スイートは全登録拡張のimportを禁止し、通常生成・CPU復元・拡張フック・候補環境・Secretの分離を検証します。[テストの配置](../../tests/README.md)を参照してください。

実パッケージとのAPI・通信・保存形式の契約は各拡張repoで管理します。検証対象のsplitチェックアウトを明示し、実際のController・Journal・workerに接続して検証します。splitのPython依存とCIは非公開repoの取得権限を必要としません。
