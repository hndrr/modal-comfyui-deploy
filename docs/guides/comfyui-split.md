# CPU/GPU分離構成のComfyUI（Experimental）

> [!NOTE]
> この構成は現在開発・検証中の実験的（Experimental）機能です。

`splitapp.py` は、ComfyUIのUI（Webサーバー）をCPUコンテナで稼働させ、画像生成などの重い処理のみをオンデマンドのGPUコンテナで実行するModalアプリケーション（`comfyui-split`）です。通常構成の `comfyapp.py`（App名: `comfyui`）とは独立して動作し、待機中のGPUコストを抑えながらワークフローの編集・ファイル管理・MCP連携を行えます。

ComfyUI標準のワークフロー作成・編集・保存・読み込みを行うにあたり、任意の外部拡張機能は不要です。

---

## 目次

1. [デプロイと接続](#デプロイと接続)
2. [動作モードとGPU選択](#動作モードとgpu選択)
3. [カスタムノードの管理と互換性](#カスタムノードの管理と互換性)
4. [コンテナとストレージの基本動作](#コンテナとストレージの基本動作)
5. [詳細ドキュメント](#詳細ドキュメント)

---

## デプロイと接続

### 1. デプロイ

既存の画像ビューアを Worker の `get_image` に移行する場合は、以下の Split 本体の更新より先に、`worker/` で `npm run deploy` を実行してください。配信用 CPU がない旧構成では、旧 Worker が更新後の Split から画像を取得できなくなります。[画像ビューアの導入・更新順序](../mcp/setup.md#画像ビューアの導入更新順序)

```bash
./scripts/modal.sh deploy splitapp.py
```

- [Modalプロファイルの設定](../operations/modal-profiles.md)に従ってデプロイを実行します。
- `worker/` の `npm run deploy` は Asset Manager の画面もビルドするため、`web/` の依存パッケージが必要です。未導入の環境では、先にリポジトリのルートで `npm --prefix web ci` を実行します。
- 任意拡張・追加ノード・外部中継は既定で無効です。有効化する場合は[Splitの任意拡張](split-integrations.md)を参照してください。
- **ComfyUI本体のバージョン解決**:
  - 通常デプロイでは、デプロイ時に[公式がLatestに指定した安定リリース](https://github.com/Comfy-Org/ComfyUI/releases/latest)のタグをコミットSHAに解決し、CPU・GPU共通のイメージを構築します（アイドル停止からの復帰時に再取得は行いません）。
  - 既知の版への復旧や本体を更新しない再デプロイでは、デプロイログの `Split ComfyUI revision` に記録されたSHAを指定します。
    ```bash
    SPLIT_COMFYUI_REVISION=<COMFYUI_COMMIT_SHA> scripts/modal.sh deploy splitapp.py
    ```
  - 依存パッケージの保護制約や保存済み環境の移行手順は、[内部仕様・API・検証手順のリリース解決と依存制約](split-internals.md#リリース解決と依存制約の移行)を参照してください。

#### Ideogram 4.6 dev を準備する

1. [配布元](https://huggingface.co/ideogram-ai/Ideogram-4.6-dev-Comfy#license) は [非商用ライセンス（Ideogram 4.6 Non-Commercial）](https://huggingface.co/ideogram-ai/Ideogram-4.6-dev-Comfy/blob/main/model_licenses/LICENSE-IDEOGRAM-4-6-NON-COMMERCIAL) を適用しています。生成画像の利用条件と商用利用の例外を確認してください。第三者への API・ホスティング提供には別途契約が必要です。モデルのアクセス権と取得用の `HF_TOKEN` の読み取り権限も確認します。
2. [専用のマニフェスト](../../scripts/ideogram-models.json) で INT8 ConvRot の本体、Qwen3-VL 8B、Flux.2 VAE を用意します。同じ VAE がある場合はハッシュを照合して再利用します。

   ```sh
   ./scripts/modal.sh run scripts/prepare_models.py --manifest scripts/ideogram-models.json --missing-only
   ```

3. Tela v0.6.2 以降が必要です。[生成と編集の例](../mcp/usage.md#ideogram-46-dev-で画像を生成編集する) で PNG を取得できることを確認します。

#### Krea 2 Turbo と FLUX.3 Image Klein を準備する

[stable-diffusion.cpp 専用ワーカー](../../comfy_split/sdcpp.py) は固定リビジョンの CUDA 版を Modal でビルドし、モデル Volume から重みを読みます。生成時の外部通信と自動ダウンロードは無効です。

1. [マニフェスト](../../scripts/sdcpp-models.json) に記載の配布元で各モデルの利用条件とアクセス権を確認します。[モデル保存用の設定](../../preserve_model.py) に合わせて Modal Secret に `HF_TOKEN` を用意し、対象プロファイルとモデル Volume を確認します。
2. 次のコマンドで INT8 ConvRot の本体と共通の Qwen3-VL 4B、各 VAE、Krea の画風参照・人物編集用 LoRA を用意します。準備には CPU と保存容量を使います。

   ```sh
   ./scripts/modal.sh run scripts/prepare_models.py --manifest scripts/sdcpp-models.json --missing-only
   ```

   同じ保存先にあるファイルは SHA-256 が一致すれば再利用し、不一致なら上書きせず停止します。片方のモデルだけ導入する場合は、マニフェストを手元にコピーし、対象の本体、共通エンコーダー、対応する VAE（Krea は Wan 2.1、FLUX は FLUX.2）と使うモードの LoRA を残します。任意の追加 LoRA は対応する SafeTensors を `loras/` に別途保存します。
3. 上記の画像ビューア移行時の例外を除き、次の順に反映します。配信用 CPU を使わない環境では2行目を省きます。

   ```sh
   ./scripts/modal.sh deploy splitapp.py
   ./scripts/modal.sh deploy -m comfy_split.mediaapp
   (cd worker && npm run deploy)
   ```

4. MCP のツール一覧を更新して `generate_sdcpp` を確認します。独立した Split Studio はその README の配信手順で最後に更新します。実機確認では、まず各モデルで小さな画像を1枚ずつ生成し、次に[参照画像を使う各モード](split-studio.md#画像生成と編集)で入力順、PNG の寸法、履歴の再利用を確認します。GPU の使用量、所要時間、料金は実環境で確認してください。

##### 専用ワーカーに対応していない版に戻す場合

旧版のゲートウェイは、保存された `sdcpp` ジョブを通常の ComfyUI に送る可能性があります。次の順序で切り戻してください。

1. 先に Worker を旧版に戻し、MCP の `generate_sdcpp` と Studio の `POST /studio/api/v1/jobs/sdcpp` の新規受付を止めます。Split 本体は対応版のままにします。
2. MCP の `queue` と `get_job_progress` で、GPU の割り当て待ちを含む対象ジョブを確認します。完了を待つか `cancel_job` で中止し、全件が `completed`、`cancelled`、`failed` のいずれかになるまで待ちます。`unknown` が残る場合は[結果不明ジョブの復旧手順](split-internals.md#結果不明unknownジョブの復旧と運用上の注意)に従います。
3. 専用 GPU の停止を確認してから Split 本体を戻します。新旧ゲートウェイを同じ状態 Volume に同時接続しないでください。

専用 GPU も入力・出力・ジョブ記録の Volume を共有します。いずれかのプールの稼働状況を取得できない間は、常時起動モードへの移行、GPU での環境検証、[共有ストレージの自動清掃](split-internals.md#自動清掃クリーンアップルール)を保留します。管理 API の応答と両 GPU 関数のデプロイ状態を確認してください。ゲートウェイは自動で再照会します。

#### MiniMax-H3 を MCP から使う構成の更新

Split のデプロイ時に Tela の公式最新安定版を選び、Linux 配布物の SHA-256 を照合して H3 と RelayVSR X2/X4 のワーカーを構築します。両方に同じ版を使います。使用したタグはデプロイログの `Split Tela release` に表示されます。RelayVSR X4 と C API のため、過去の安定版に戻す場合も v0.5.20 以降を選んでください。特定の版で再デプロイするには `SPLIT_TELA_VERSION=<リリースタグ> ./scripts/modal.sh deploy splitapp.py` を実行します。

画像や動画を参照する Ref2VA は v0.6.1 で `cannot upgrade shared ledger gate` というエラーで失敗します。この問題は v0.6.2 で修正されました。自動選択では最新安定版が v0.6.1 の場合に限り、v0.6.0 を使います。`SPLIT_TELA_VERSION` で明示したタグはそのまま使います。

Tela v0.6.3 と v0.6.4 では、H3 のプロンプトに `##` や `###`、行頭の `#create` などがあると、v0.6.2 までとはトークンの分け方が変わります。同じシードでも以前と違う動画になることがあります（[Tela #629](https://github.com/sfumato-ai/tela/issues/629)）。こうした表記を避けるか、`SPLIT_TELA_VERSION=v0.6.2` を指定して Split を再デプロイしてください。

配布元の SHA-256 に加え、検証済みの版は [`TELA_VERIFIED_SHA256`](../../comfy_split/release.py) とも照合します。未登録の安定版は配布元の値で照合します。

Tela v0.5.22 をまたぐ更新や、Spectral Tracing、`speed`、`prefix_noise_aug` のいずれかに未対応の版への切り戻しでは、新規ジョブの投入を止め、待機中・実行中の H3 ジョブがなくなってから切り替えてください。キューを引き継ぐと、受付時と異なる重みで `int4` が実行されたり、`spectral` の指定が無視されたり、生成が失敗したりする場合があります。`speed` は v0.5.24 以降、`prefix_noise_aug` は v0.6.0 以降で使えます。

H3 専用 GPU ワーカーは `splitapp.py` に含まれます。Split 本体のデプロイ後、保存済みメディアの配信用 CPU を使う環境では `./scripts/modal.sh deploy -m comfy_split.mediaapp` を実行します。画像ビューアの移行で Worker を先に更新した場合を除き、ここで `worker/` の `npm run deploy` を実行します。最後に MCP クライアントのツール一覧を更新し、`generate_h3` を確認してください。[短い動画の生成と再生](../mcp/usage.md#minimax-h3-で短い動画を生成する)

#### H3 の追加モデルを用意する

Tela v0.5.22 以降でテキストの `int4` または `w4a8` を使う場合は、デプロイ前に [INT4 専用の重み](../../scripts/h3-int4.json) を準備します。従来の `int4` と同じ処理を使う場合は `w4a16` を指定します。動画の復号に `fp16` を選ぶ場合は、動画用 FP16 VAE を `vae/` に用意します。

```sh
./scripts/modal.sh run scripts/prepare_models.py --manifest scripts/h3-int4.json --missing-only
```

ControlNet、Steering Vectors、Spark のブロック順、3D-Conv と SelfLift は Tela v0.5.20 以降で使えます。`list_models` の `source=storage` で保存済みのモデルを調べ、対応する重みがあればその名前を指定します。生成時にモデルをダウンロードする処理はありません。

ControlNet-Union v2 と 3D-Conv を追加する場合は、リビジョンと SHA-256 を固定した [準備用マニフェスト](../../scripts/h3-models.json) を使います。片方だけ必要な場合は、手元のコピーに必要な項目だけを残してパスを変更します。

```sh
./scripts/modal.sh run scripts/prepare_models.py --manifest scripts/h3-models.json --missing-only
```

`--missing-only` では同名ファイルの SHA-256 を照合し、一致すれば再利用します。異なる場合は既存ファイルを維持したまま停止します。ControlNet は `model_patches/`、次に `controlnet/` を確認します。3D-Conv は `latent_upscale_models/` に配置します。Steering Vector は作りたい効果に合った H3 用の BF16 形式を `dials/` または `loras/dials/` に用意します。

#### 手動 SelfLift で外部の拡大処理を使う

[途中保存と再開](../mcp/usage.md#selflift-を手動で再開する)では、AV 潜在データを Split のデータ Volume の `selflift/` に保存します。公開メディアや共有リンクには含めません。途中保存ジョブが完了してから、Volume の操作権限がある環境で次のように受け渡します。`DATA_VOLUME` は Split のデータ Volume 名、`JOB_ID` は途中保存時の `prompt_id` です。

```sh
./scripts/modal.sh volume get "$DATA_VOLUME" "selflift/$JOB_ID.safetensors" ./source.safetensors
# 外部の拡大処理で映像の空間サイズだけを変更し、音声を維持して lifted.safetensors に保存する
./scripts/modal.sh volume put "$DATA_VOLUME" ./lifted.safetensors "selflift/$JOB_ID.lifted.safetensors"
```

`video` は H3 の `[24,T,H/16,W/16]` 形式で、時間方向の長さを保ち、出力の縦横をそれぞれ 256〜4096 の32の倍数にします。元の `audio` テンソルをそのまま残します。再開時に `resume_lifted=true` を指定します。途中データと再開用の JSON は履歴の有効期限とは別に残るので、不要になったら対象 ID のファイルを Volume から削除してください。

動画のアップスケール用 GPU worker も同じ Split デプロイに含まれます。初回の Modal イメージビルドで各モデルの重みを固定リビジョンから取得し、生成中は外向き通信を遮断します。Split を先に、次に Cloudflare Worker を反映して MCP のツール一覧を更新すると `upscale_video` を使えます。FlashVSR+ Turbo と RelayVSR X2/X4 はどちらも L40S で実行します。RelayVSR X2/X4 は H3 と同じ Tela の C API で2倍または4倍に拡大します。`SPLIT_TELA_VERSION` を指定すると、両方のワーカーに適用されます。長い動画では、拡大後の RGB データが1区間あたり 1 GiB 以内に収まるように分割します。完成した MP4 は出力 Volume に保存します。[動画のアップスケール手順](../mcp/usage.md#動画をアップスケールする)


### 2. ブラウザからの接続（Cloudflare Access）

デプロイ出力に表示される `ui` URL が接続先です。

- **Modal Proxy Authは必須**であり、`COMFYUI_REQUIRES_PROXY_AUTH` による無効化はできません。
- ブラウザから利用する場合は、[Cloudflare Accessの設定手順](../operations/cloudflare-access.md)に従い、Cloudflare Workerの転送先設定、Custom Domain、Accessアプリケーションの宛先および許可ポリシーを設定してください。
  > [!WARNING]
  > Modal側の `MODAL_ORIGINS` にURLを追加するだけでは、公開および認証の設定は完了しません。

### 3. MCPクライアントからの接続

ChatGPT Web、Claude Code、CodexなどのMCPクライアントから利用する場合は、[MCP利用ガイド](../mcp/usage.md)を参照してください（管理者向けの設定手順は[MCPの設定・運用](../mcp/setup.md)に記載）。

通常保存されたGLBメッシュ・SPZ Gaussian splatは、`list_outputs` のファイル名とサブフォルダを `get_3d` に渡して閲覧できます。チャット・ブラウザとも自動表示は最大128 MiBです。表示できないホストでは認証付きブラウザページで閲覧し、128 MiBを超える場合はそのページから元のファイルを保存してください。ブラウザの `/view` は通常のページ遷移でビューアーを表示し、`/api/view` は原本を返します。保存済みファイルの表示には、重みの取得や推論環境の追加設定は不要です。導入・更新は[配信用CPUの設定](../mcp/setup.md#保存済みメディア配信用-cpumediaappの設定)を参照してください。

ComfyUIの一時プレビューと `.split-temp` 配下は従来どおりComfyUI CPUで扱い、保持・清掃方針を維持します。MCPの保存済み3D取得には含めません。3Dの `inspect_media` は基本メタデータだけを返し、MCPでの3Dアップロード・入力への再利用は非対応です。

---

## 動作モードとGPU選択

UI上の操作および稼働状態の表示は、同梱の拡張機能 [ComfyUI-Modal-Control](../../extensions/ComfyUI-Modal-Control/README.md) が提供します。標準サイドバーの「GPU」タブ、またはツールバーの `GPU(0)` ボタン（稼働中は赤、取得失敗時は `GPU(?)`）からパネルを開閉できます。

### 2つの動作モード

| 項目 | 分離モード（`split` / 既定） | 常時起動モード（`legacy`） |
| :--- | :--- | :--- |
| **概要** | UIはCPUで稼働し、CPU対象外の生成時のみGPUをオンデマンド起動 | GPUワーカー上でComfyUI全体を常時稼働（通常構成相当） |
| **GPUの稼働** | GPU対象の生成・保存中のみ（完了30秒後に自動停止対象） | 常時稼働（待機中もGPU料金が発生） |
| **UI操作時のGPU** | 起動しない（モデル一覧確認、保存、閲覧もCPUで完結） | 常にGPUが稼働 |
| **切り替え操作** | 「生成時だけ起動に戻す」を押下 | 「GPUを常時起動にする」を押下 |

- **常時起動モードへの切替時**: 画面上のワークフローを自動保存し、切替後に復元します（保存できない場合は切替が中止されます）。
- **常時起動モードの保護**: GPUトンネルはセッション固有のBearer認証で保護され、ブラウザには認証キーを渡しません。また、CPUからのハートビートが90秒途絶えた場合は新規投入を停止し、実行中のキュー完了後にコンテナを終了します。

### GPU稼働状態の表示

- **表示ステータス**: `停止中` / `起動待ち` / `使用中` / `停止待ち` / `常駐中` / `環境検証中` / `確認できません`（取得失敗時は停止と推測せず「確認できません」と表示）。
- **ポーリング動作**: CPUはModal管理APIで各機種のコンテナ数を取得して5秒間キャッシュし、フロントエンドも5秒ごとに `/modal-control/v1/status` を参照します。これらの状態確認でGPUが起動することはありません。
- **配信方式**: ComfyUI本体は変更せず、追加の `custom_nodes` 検索パスから標準の `WEB_DIRECTORY` 経由で配信されます（`/split.js` の独自注入は行いません）。

### GPUの選び方

分離モードの「GPU」パネルで、ジョブごとに使うGPUを選択できます（選択はブラウザに保存され、次回投入ジョブから適用）。

| 選択肢 | CPU自動実行の対象外の場合 |
| :--- | :--- |
| **自動（料金優先）** *(既定)* | 既知APIと軽い入出力だけの処理・検証済み静止画を `L4` に振り分け、未検証ノード・ローカルの動画生成・音楽生成には `RTX PRO 6000` を選択 |
| **自動（速度優先）** | API・軽い入出力は承認待ちがなければ起動中GPUを再利用。ローカル推論には `RTX PRO 6000` を選択 |
| **L4 / L40S / RTX PRO 6000** | 最初に割り当てを依頼するGPUを指定 |

- CPU対応済みのAPIと軽い読み込み・保存・プレビューだけなら、料金優先・GPU機種の手動指定ではCPUを優先します。速度優先で承認待ちがない場合は、CPU対応済みでも起動中GPUを再利用します。
- パネルの「直近の実行先」には、画面またはMCPから最後に投入されたジョブのCPU/GPU実行先と選択理由が表示されます。
- GPUの割り当て待ちが3分に達すると、初期設定ではRTX PRO 6000へ切り替えます。パネルで待ち時間・代替機種を変更したり、自動切り替えを無効にしたりできます。待機中のジョブを選んで手動で切り替えることもできます。
- 判定条件の詳細や、静止画（FLUX.3 Klein）・音楽生成（L40S）の実測データ、再計測手順は **[Split構成のGPU選択と実測データ](split-gpu.md)** を参照してください。

---

## カスタムノードの管理と互換性

### ComfyUI Managerによるノード追加・更新

分離モードでは、稼働中の環境を壊さないよう「候補環境」を経由してノードを追加・更新します。

1. **候補環境へのインストール**: Managerでのノード追加・更新は、まず「候補環境」に対して行われます。
2. **検証と反映**: Managerの再起動または「ノード更新を反映」を実行すると、依存関係の確認・CPU起動・GPUでのノード読み込み検証（モデル推論は行わない）が実行され、通過すると有効環境が切り替わります。
3. **失敗時のロールバック**: 検証に失敗しても更新前の有効環境が維持されます。「ノード更新を反映」で失敗した候補は `failed` となり同じ候補を再検証できないため、「未反映の変更を取り消す」で候補を破棄すると直ちに生成を再開できます（作り直す場合は破棄後に必要なノード更新を再実行してください）。

**制約事項**:
- ManagerからのComfyUI本体の更新は提供していません。再デプロイすると、指定したSHAまたは公式のLatest安定リリースへ更新します。更新前に、選択したリリースと組み合わせる Manager の導入前検査を [Modal CPU で確認](../design/split-malware-checks.md#comfyui-の更新時に確認すること) できます。
- 主要なCUDAパッケージ、フロントエンド、Manager本体のバージョン制約は依存インストール時にも適用されます（保存済み仮想環境との競合・不足を修復する手順は[保存済み環境の移行と手動修復手順](split-internals.md#保存済み環境の移行と手動修復手順)を参照）。
- 生成中・待機中・結果不明のジョブがある場合はモード切替やノード更新を行えません。また、未反映の候補環境が残っている間は新規の生成を受け付けません。

### ノードの互換性と動作の前提

- **CPUで動作する機能**: CPUでインポート可能なカスタムAPIはCPU側でそのまま実行されます。
- **GPU専用ノードの扱い**: 環境検証時に取得したノード定義とJSファイルを配信し、モデルリストと一致する選択肢はCPU側で更新します。
- **常時起動モードが必要なケース**: 独自の動的APIなど、分離モードで再現できない機能を持つノードを利用する場合は「常時起動モード（`legacy`）」へ切り替えて使用してください（あらゆるカスタムノードの動作を保証するものではありません）。

---

## コンテナとストレージの基本動作

### コンテナの自動起動・停止

- **MiniMax-H3**。ジョブを受け付けると、指定したモデルと量子化設定に対応する RTX PRO 6000 または L40S の Tela ワーカーを起動します。待機時の最小台数は 0、アイドル時の停止設定は 30 秒です。実際に台数が 0 になる時刻は Modal のスケーリングによります。コールドスタートには GPU の割り当てとモデルの読み込みが必要です。同じコンテナが残っていて、起動引数とモデルのリビジョンが一致すれば、起動済みの `tela serve` を再利用します。
- **並列生成**。ブラウザ・MCPで投入した生成はCPUとGPUを合わせて最大3件まで同時に進みます。4件目以降はキューで待機します。CPU実行は1件までで、CPUの空きを待つ間もGPUジョブは実行できます。キューの対象ジョブを選ぶと、そのジョブを中断できます。
- **スケール設定**。UI用CPUと実行用CPUはそれぞれ最大1台、GPUは機種ごとに最大3台です。最小はすべて0台、停止待ち時間は30秒です。機種切り替え直後は停止待ちのコンテナもGPU台数に含まれ、表示が一時的に3台を超える場合があります。
- **生成物**。分離モードの新規出力は `<YYYY-MM-DD>/<ワークフローのsubfolder>/<HHMMSS>_<prompt_id先頭8文字>_<ファイル名>`（日時は JST 基準。ワークフロー側の保存先の先頭が `YYYY-MM-DD` 形式のフォルダなら日付フォルダを追加しない）で保存します。同じジョブ内で保存先が重なる場合（ルートと日付フォルダに同名の連番ファイルを保存したときなど）は、後のファイル名の時刻・ID の後ろに 6 文字の識別子を付けて区別します。画面の履歴や MCP から各ジョブの結果を開け、旧形式の `jobs/<prompt_id>/` 配下の既存ファイルもそのまま参照できます。
- **タブを開いたままの自動休止**。分離モードでは、生成・キュー待ち・環境更新と画面操作が約5分間なければ、そのタブはWebSocket接続と状態確認を休止します。すべてのタブが休止し、ほかのクライアントからの通信も途切れると、UI用CPUは30秒のアイドル待ちを経て自動停止の対象になります。再開するタブで「作業を再開」を押すと、編集途中のワークフローを保持したまま再接続します。常時起動モードではCPUとGPUを維持します。
- **GPUが起動する境界**: 分離モードでは、UI閲覧、ワークフロー保存、ファイル確認などでGPUは一切起動しません。GPUが起動するのは「CPU自動実行の対象外の生成処理」「明示的な環境検証」「常時起動モード」の3つのみです。
- **ストレージ料金**: コンテナが0台の間も、永続化されたModal Volumeのストレージ料金は発生します。

### Volume 一覧

| Volume 名 | 用途 | 共有 / 専用 | 備考 |
| :--- | :--- | :--- | :--- |
| `comfy-model` | モデルデータ | 通常構成と共有 | チェックポイントやLoRAなどの保管 |
| `comfy-inputs` | 入力ファイル | 通常構成と共有 | アップロード画像など |
| `comfy-outputs` | 出力ファイル | 通常構成と共有 | 生成画像の永続保管先 |
| `comfy-user-data` | ユーザーデータ | 初回のみ参照 | 初回起動時に `comfy-split-data/user/` へ複製（SQLiteは複製せず、以降の設定・ワークフローは専用領域を使用） |
| `comfy-split-environments` | 実行環境 | split専用 | ノード、Python仮想環境、検証済みノード定義を保管 |
| `comfy-split-data` | split実行データ | split専用 | `state/`: CPUが書き込むジョブ受付・状態・環境選択<br>`jobs/`: CPU/GPU実行ワーカーが書き込むジョブごとの実行結果<br>`voices/` には CPU 音声合成で再利用する話者ファイルを保存 |

- 初回作成時は、Dockerイメージ同梱ノードと `comfy-custom-nodes` Volumeのノードを `comfy-split-environments` へコピーして依存関係を復元します（コピー元Volumeは変更しません）。
- CPUとGPUの間で稼働中のSQLiteファイルを共有することはありません。

---

## 詳細ドキュメント

項目が多い詳細仕様や実測データ、運用・検証手順は以下の専用ドキュメントに分割しています。

| ドキュメント | 内容 |
| :--- | :--- |
| **[GPU選択と実測データ](split-gpu.md)** | 自動（料金優先／速度優先）の判定ルール、外部API・MCP承認時の挙動、FLUX.3 KleinおよびL40S音楽生成の実測値、再計測コマンド |
| **[Splitの任意拡張](split-integrations.md)** | `SPLIT_EXTENSIONS` / `SPLIT_NODE_PACKS` / `SPLIT_AGENT_BRIDGE` の設定、Secret管理、モデル配置マニフェスト |
| **[内部仕様・API・検証手順](split-internals.md)** | リリース解決と依存制約・venv修復、CPU起動・Memory Snapshot、入出力コミット整合性と自動清掃、追加API・ヘッダー仕様、2段階コミットと `unknown` ジョブ復旧、ComfyUI-Modal-Bridge連携、実機検証スクリプトとImage Browsing修復手順 |
