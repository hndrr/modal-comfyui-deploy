# Split で MAGI-2 の音声付き動画を生成する

## Tela で MAGI-2 482B を使う

Tela v0.6.4 以降の専用ワーカーで `generate_magi2` を実行できます。ComfyUI のノードパックは不要です。従来の MAGI-2-preview とは重みと保存先が異なります。

管理者は次のどちらかを選び、モデルを保存します。EXL3 は L40S と RTX PRO 6000、NVFP4 は RTX PRO 6000 に対応しています。本体に加えて Qwen3.5-27B、Wan 2.2 VAE、Turbo-VAED、EAR-VAE も取得します。配布元の利用条件と保存容量を事前に確認してください。

482B の EXL3 版・NVFP4 版と Turbo-VAED には [MAGI Model Community License](https://huggingface.co/sand-ai/MAGI-2-TurboVAED/blob/main/LICENSE) が適用されます。第 II・III 節により、このライセンスで許可されるのは非商用利用に限られます。**生成した動画を含め、商用利用には事前に Sand AI と別途書面で契約し、明示的な許可を得る必要があります。**

```bash
# EXL3（本体は約170 GB）
./scripts/modal.sh run preserve_model.py::preserve_magi2_assets --tela exl3

# NVFP4（本体は約280 GB）
./scripts/modal.sh run preserve_model.py::preserve_magi2_assets --tela nvfp4
```

Qwen3.5-27B の重みは `text_encoders/` に保存し、EXL3 と NVFP4 で共用します。固定したリビジョンからファイルを取得し、既存ファイルも配布元の情報と照合します。中断した場合は同じコマンドで再開できます。利用には MAGI-2 482B に対応した Split と Worker が必要です。

### 音声付き動画を生成する

MCP の `generate_magi2` または Studio API の `POST /studio/api/v1/jobs/magi2` に次のように指定します。

```json
{
  "request_id": "windmill-1",
  "prompt": "A red windmill turns slowly in a field. The camera moves closer as the wind rustles the grass.",
  "checkpoint": "exl3",
  "resolution": "540p",
  "aspect_ratio": "16:9",
  "fps": 25,
  "seconds": 5,
  "steps": 16,
  "sampler": "euler"
}
```

- 必須項目は `request_id` と `prompt` です。例の生成設定が既定値です。`gpu` の既定は `auto`、`seed` は省略または `-1` で自動選択します。
- `resolution` は `540p` / `720p`、`aspect_ratio` は `16:9` / `9:16` / `4:3` / `3:4` / `1:1` / `21:9`、`fps` は 25 / 12.5 です。Split では 1〜15 秒、1〜100 ステップを整数で指定できます。`sampler` は `euler` / `res_2s` / `dpmpp_2m` / `unipc` から選びます。
- 開始画像を固定する場合は `first_frame` に入力画像のファイル名を指定します。`refs` にはアップロード済みの画像・動画・音声を合計16件まで指定できます。動画と単独音声は各10本まで、1本2〜30秒、種類ごとに合計60秒までです。受付時に CPU で確認します。
- 種類ごとの追加順に `figure_1`、`video_1`、`audio_1` などと指定します。通し番号は画像→動画→単独音声の順です。たとえば `"refs": ["motion.mp4", "actor.png", "rain.wav"]` では、`ref_1` は画像、`ref_2` は動画、`ref_3` は音声です。[Tela のプロンプトガイド](https://github.com/sfumato-ai/tela/blob/v0.6.4/docs/MAGI2_PROMPT_GUIDE.md) に沿った JSON も文字列として渡せます。
- 返された `prompt_id` を使い、`get_job_progress` で進捗、`get_video` で動画、`get_job_workflow` で再実行用の引数を取得できます。通信が途切れたときは同じ `request_id` と同じ内容で再送してください。

### 参照画像と動画の上限

参照画像・参照動画とそのラベルなどの上限は合計 **16,384 トークン** です。4032×3024 の写真は1枚で11,844トークンを使い、2枚で上限を超えます。大きな写真は追加する前に縮小するか、枚数を減らしてください。たとえば、2枚とも2016×1512に縮小すると画像分は合計5,922トークンです。開始画像（`first_frame`）と単独音声はこの枠を使いません。

- [Tela v0.6.4 の画像処理](https://github.com/sfumato-ai/tela/blob/v0.6.4/native/src/models/common/fit.h#L39-L64)では、縦横をそれぞれ最も近い32の倍数に丸めます。中間なら偶数個のマスになる方を選びます。面積が65,536〜16,777,216画素を外れる場合は元の縦横比を保って補正し、拡大時は32単位で切り上げ、縮小時は切り捨てます。補正後の幅と高さをそれぞれ32で割り、掛け合わせた値が画像のトークン数です。
- [動画](https://github.com/sfumato-ai/tela/blob/v0.6.4/native/src/models/magi2/ref_media.cpp#L295-L346)は毎秒2フレームを抽出し、2フレームを1組として数えます。受付では映像の寸法と、許容される再生時間の範囲から求めた最小値を使います。デコード後のフレーム数とファイルに記録された長さが一致するとは限りません。
- [Tela の展開処理](https://github.com/sfumato-ai/tela/blob/v0.6.4/native/src/models/magi2/prompt.cpp#L350-L500)では、各画像や動画の各組を追加するたびに、それまでの説明文・ラベル・時刻・区切りも含めて検査します。受付では確実に必要な分だけを数え、下限が16,384を超えるとジョブ登録前に素材名と対処方法を返します。実際のフレーム数やラベルなどの長さによっては、受付後にも上限を超えることがあります。プロンプト本文は映像の展開後に追加され、整形後の本文単独で16,384トークンまでです。

### 生成の時間制限

Split の `COMFYUI_FUNCTION_TIMEOUT` は既定で1,800秒です。時間切れになると動画は保存されません。[Tela v0.6.4 の計測値](https://github.com/sfumato-ai/tela/blob/v0.6.4/README.md#verified-3-gpu-benchmark-table) では、RTX PRO 6000 で EXL3・540p・25 fps・5秒を生成した場合、1ステップに16.6秒、モデルの読み込みに約86〜122秒かかります。

この値からの**概算**では、100ステップの `euler` は計算だけで約1,660秒です。読み込みと復号などを含めると余裕がほとんどなく、既定の制限を超えるおそれがあります。同じ100ステップで1ステップあたり約2回計算する `res_2s` は、計算だけで約3,300秒と見込まれます。ステップ数を増やす場合や `res_2s`、L40S を使う場合は、処理時間に余裕を持たせて `COMFYUI_FUNCTION_TIMEOUT` を延ばし、Split を再デプロイしてください。

## ComfyUI で MAGI-2-preview を使う

[CPU/GPU 分離構成（Split）](comfyui-split.md)で [MAGI-2-preview](https://huggingface.co/sand-ai/MAGI-2-preview) を動かすには、外部の ComfyUI カスタムノード [Colnb83/comfyui-magi2-native](https://github.com/Colnb83/comfyui-magi2-native) が必要です。`SPLIT_NODE_PACKS` に `magi2` を追加すると、Split はこのカスタムノードを[拡張カタログ](../../comfy_split/extension_catalog.toml)に固定したコミットから取得して読み込みます。

最初の生成には RTX PRO 6000 を使います。モデルの保存容量は、メインモデルが約72 GB、テキストエンコーダー・音声モデル・VAE などの補助ファイルが合計約62 GBです。

### 1. ノードを有効にする

Modal に、ノード取得用の Secret（既定名 `github-secret`、キー `GITHUB_TOKEN`）と、モデル保存用の Secret（`huggingface-secret`、キー `HF_TOKEN`）を用意します。既に設定してあれば、そのまま使えます。

リポジトリ直下の `.env` で `SPLIT_NODE_PACKS` に `magi2` を追加します。ほかのパックを使っている場合は、既存の値の末尾に `,magi2` を追加してください。このノードパックだけを使う場合の設定は次のとおりです。

```dotenv
SPLIT_NODE_PACKS=magi2
```

リポジトリ直下で Split を再デプロイし、ComfyUI を開きます。CPU 起動時のノード取得・検証が完了したら、ノード検索で `MAGI2TextEncode` が見つかることを確認してください。

```bash
./scripts/modal.sh deploy splitapp.py
```

### 2. モデルを保存する

メインモデルには [MAGI-2-preview の NVFP4 版](https://huggingface.co/colinb83/MAGI-2-preview-NVFP4)を使い、`diffusion_models` に保存します。既に同じモデルを MCP の `add_model` などで保存してある場合は、補助ファイルの取得に進んでください。

```bash
./scripts/modal.sh run preserve_model.py::preserve_model \
  --repo-id colinb83/MAGI-2-preview-NVFP4 \
  --filename comfyui/diffusion_models/magi2_preview_nvfp4_comfy.safetensors \
  --revision 484ae6050a15ccf6f48163762c0d6466a1c342bc \
  --destination-subdir diffusion_models \
  --expected-sha256 7ab1f8107d1a1bffd7b12cf01cf42c06f9f22eb4d61c24d4a621ef7ee06dfd68
```

メインモデルの保存が終わったら、同じ Volume に補助ファイル23個を配置します。再実行時は既存ファイルを検証し、不足分を取得します。

```bash
./scripts/modal.sh run preserve_model.py::preserve_magi2_assets
```

### 3. 初回の動画を生成する

ComfyUI の画面から実行する場合は[画面用ワークフロー](https://github.com/Colnb83/comfyui-magi2-native/blob/dc3b74587ba03c28463e80ae0ef18a70d7445ba6/workflows/magi2_model.json)をダウンロードして開きます。MCP から実行する場合は [API 形式のワークフロー](https://github.com/Colnb83/comfyui-magi2-native/blob/dc3b74587ba03c28463e80ae0ef18a70d7445ba6/workflows/magi2_model_api.json)を使います。どちらも GPU に `RTX-PRO-6000` を選び、次の設定に合わせます。

| ノード | 設定 |
| --- | --- |
| `UNETLoader` | `magi2_preview_nvfp4_comfy.safetensors` |
| `VAELoader` | `wan2.2_vae.safetensors`（手順2で保存した Comfy-Org 版） |
| `MAGI2TextEncode` | 正・負の両方で `text_encoder_device` を `gpu (low RAM)` に設定 |
| `EmptyMAGI2Latent` | 幅896、高さ512、バッチサイズ1 |
| `MAGI2Sigmas` | `steps` は24、`shift` は7 |
| `MAGI2SamplerUniPC` | 上流ワークフローの UniPC を使用 |

正の `MAGI2TextEncode` に、映したい動きと聞こえてほしい音を入力して実行します。この設定では、896×512、10秒のステレオ音声付き MP4 の生成を確認しています。
