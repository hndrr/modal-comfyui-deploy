# ComfyUI Split で MAGI-2-preview を使って音声付き動画を生成する

[CPU/GPU 分離構成（Split）](comfyui-split.md)で [MAGI-2-preview](https://huggingface.co/sand-ai/MAGI-2-preview) を動かすには、外部の ComfyUI カスタムノード [Colnb83/comfyui-magi2-native](https://github.com/Colnb83/comfyui-magi2-native) が必要です。`SPLIT_NODE_PACKS` に `magi2` を追加すると、Split はこのカスタムノードを[拡張カタログ](../../comfy_split/extension_catalog.toml)に固定したコミットから取得して読み込みます。

最初の生成には RTX PRO 6000 を使います。モデルの保存容量は、メインモデルが約72 GB、テキストエンコーダー・音声モデル・VAE などの補助ファイルが合計約62 GBです。

## 1. ノードを有効にする

Modal に、ノード取得用の Secret（既定名 `github-secret`、キー `GITHUB_TOKEN`）と、モデル保存用の Secret（`huggingface-secret`、キー `HF_TOKEN`）を用意します。既に設定してあれば、そのまま使えます。

リポジトリ直下の `.env` で `SPLIT_NODE_PACKS` に `magi2` を追加します。ほかのパックを使っている場合は、既存の値の末尾に `,magi2` を追加してください。このノードパックだけを使う場合の設定は次のとおりです。

```dotenv
SPLIT_NODE_PACKS=magi2
```

リポジトリ直下で Split を再デプロイし、ComfyUI を開きます。CPU 起動時のノード取得・検証が完了したら、ノード検索で `MAGI2TextEncode` が見つかることを確認してください。

```bash
./scripts/modal.sh deploy splitapp.py
```

## 2. モデルを保存する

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

## 3. 初回の動画を生成する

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
