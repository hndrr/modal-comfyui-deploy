# Volume の操作補助スクリプト

どちらも Modal CLI の既定アカウントに接続します。Volume はアカウントごとに別物なので、**アカウントを跨いだコピーや移動はできません**。

複数アカウントを使い分けている場合のみ、`.modal-profile` の固定先が優先されます（[modal-profiles.md](../operations/modal-profiles.md)）。

## Volume を別名へコピーする

`scripts/rename_volume.py` は Modal Volume 間でデータをコピーするユーティリティです。実質的に Volume 名を移行したい時に使います。

```bash
uv run python scripts/rename_volume.py <コピー元ボリューム名> <コピー先ボリューム名>
```

確認を省略する場合:

```bash
uv run python scripts/rename_volume.py <コピー元> <コピー先> --yes
```

仕様:

- コピー先 Volume は存在しなければ作成
- データコピーは `modal.App(name="volume-copier")` 経由で実行
- コピー後、元 Volume の削除は自動では行わない

## Volume 内のファイルを移動する

`scripts/move_volume_file.py` は Modal Volume 内の単一ファイルまたはディレクトリを移動するユーティリティです。同じ Volume 内でのリネームにも、別 Volume への移動にも使えます。

```bash
uv run python scripts/move_volume_file.py \
  comfy-model \
  diffusion_models/old-model.safetensors \
  comfy-model \
  diffusion_models/archive/old-model.safetensors
```

別 Volume へ移動する例:

```bash
uv run python scripts/move_volume_file.py \
  comfy-inputs \
  uploads/example.png \
  comfy-outputs \
  archived/example.png
```

主なオプション:

- `--yes`: 確認プロンプトをスキップ
- `--overwrite`: 移動先が存在する場合に上書き
- `--create-destination-volume`: 移動先 Volume が存在しない場合に作成

注意点:

- パスは Volume 内の相対パスで指定する
- `..` や絶対パスは受け付けない
- 移動先に既存ファイルがある場合は `--overwrite` が必要
- 移動先パスが既存ディレクトリなら、その配下へ元ファイル名のまま移動する

## H3 DiT へ LoRA を事前マージして量子化保存する

`scripts/merge_h3_lora.py` は、`comfy-model` Volume 上の浮動小数点（BF16 等）MiniMax H3 DiT と LoRA を Modal GPU 上で 1 回だけマージ・量子化し、単一の `.safetensors` ファイルとして `diffusion_models/` へ書き出します。実行時の `LoraLoaderModelOnly`（量子化重みの復号・パッチ・再量子化）を省き、ワークフローでは `UNETLoader` だけで読み込めます。

```bash
./scripts/modal.sh run scripts/merge_h3_lora.py \
  --base <BASE_BF16.safetensors> \
  --lora <LORA.safetensors> \
  --output <MERGED_INT8.safetensors>
```

主なオプション:

- `--mode`: `int8_convrot`（既定、`blocks.<N>` 配下の `attn.qkv_proj`・`attn.out_proj`・`mlp.fc1`・`mlp.fc2` の 4 投影層を INT8 ConvRot 量子化）または `hybrid_nvfp4_no_fc2`（中間ブロックの `attn.qkv_proj`・`attn.out_proj`・`mlp.fc1` を Blackwell 向け NVFP4、先頭/末尾 2 ブロックと全 `mlp.fc2` を INT8 ConvRot に残す混在量子化）。これら以外の層（`token_refiner` や `adaln_proj` 等）は量子化せず元の dtype のまま保存する
- `--lora`: 省略可能（省略時はベース重みの量子化のみ実行）
- `--strength`: LoRA の適用強度（既定 `1.0`）
- `--overwrite`: 出力先ファイルが既に存在する場合に上書きする

注意点:

- `--base` と `--output` は `/models/diffusion_models/` からの、`--lora` は `/models/loras/` からの相対パス（`.safetensors`）で指定する（`..` や絶対パス、シンボリックリンク経由を含む同一ファイル上書きは拒否）
- `--base` には量子化済み（`.comfy_quant`・`.scale_weight`・FP8 等）ではなく、BF16 / FP16 / FP32 のベース重みを指定する
- `--lora` はドット区切りの `lora_A`/`lora_B` または `lora_down`/`lora_up` 形式（`diffusion_model.` プレフィックス有無に対応）を受け付ける。アンダースコア連結（`lora_unet_...`）や DoRA 等の非対応形式はエラーで停止する
- 1 回の変換で Modal GPU（`RTX-PRO-6000`）が短時間起動し、出力サイズ分の Volume 容量を消費する
