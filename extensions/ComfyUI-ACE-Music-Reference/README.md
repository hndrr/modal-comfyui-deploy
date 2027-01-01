# ACE Music Flash · Voice & Style Reference

ComfyUI の ACE Music v1 Flash 用ノードです。入力した歌声や曲調を参照して、新しい歌詞で曲を生成します。参照音源の旋律や歌詞をそのまま維持する機能ではありません。

## セットアップ

Split では `splitapp.py` のイメージにノードを同梱します。単体の ComfyUI ではこのフォルダーを `custom_nodes` に配置してください。追加の Python 環境や別の生成サービスは使いません。

このノードは [ComfyUI v0.50.0](https://github.com/Comfy-Org/ComfyUI/commit/908b255d84823bcd8449ce149bdd1ef3706a6490) で確認した内部 API（`_plan`、`_run_stage`、`BypassInjectionManager` など）に依存します。Split は既定でデプロイ時の最新安定版を使います。更新後にノードが表示されても実行時にこれらの API でエラーになる場合は、[Split の版指定手順](../../docs/guides/comfyui-split.md)に従い、`SPLIT_COMFYUI_REVISION` に確認済みのコミット SHA `908b255d84823bcd8449ce149bdd1ef3706a6490` を指定してください。

[Comfy-Org 版のチェックポイント](https://huggingface.co/Comfy-Org/ACE-Music-V1-Flash)を `models/checkpoints/` に、次の参照用の重みを `models/ace_music_v1_flash/audio-encoder/` 配下に置きます。ノードは外部への送信やダウンロードを行いません。

| 配布元 | 配置先 |
| --- | --- |
| [MS2 Latent Encoder](https://huggingface.co/mcnameface/ACE-Music-v1-Flash-MS2-Latent-Encoder) | `ms2/ms2_latent_encoder.safetensors` |
| [LM Audio Tokenizer](https://huggingface.co/HoppouAI/ACE-Music-v1-Flash-LM-Audio-Tokenizer) | `tokenizer/flash-audiotok-lm-lora.safetensors` と `tokenizer/flash-audiotok-lm-projector.safetensors` |

Split ではモデル用 Volume（既定は `comfy-model`）の直下が `models/` に相当します。チェックポイントは `/checkpoints/` に置きます。参照用の `ace_music_v1_flash` は `scripts/prepare_models.py` や MCP の取り込み先に指定できません。手元に用意した上記 3 ファイルのパスを指定し、リポジトリのルートから次のように配置します。

```bash
MODEL_VOLUME=comfy-model
scripts/modal.sh volume put "$MODEL_VOLUME" ./ms2_latent_encoder.safetensors /ace_music_v1_flash/audio-encoder/ms2/
scripts/modal.sh volume put "$MODEL_VOLUME" ./flash-audiotok-lm-lora.safetensors /ace_music_v1_flash/audio-encoder/tokenizer/
scripts/modal.sh volume put "$MODEL_VOLUME" ./flash-audiotok-lm-projector.safetensors /ace_music_v1_flash/audio-encoder/tokenizer/
```

参照用の重みは研究・学習・個人プロジェクト向けに配布されています。配布元の利用条件と NOTICE を確認し、使用許可のある音源を選んでください。

## 使い方

1. [サンプル](voice-style.json)を開き、Load Checkpoint で ACE Music v1 Flash を選択します。MODEL、CLIP、VAE は同じチェックポイントから接続します。
2. 話者の歌声を使う場合は、分離済みのボーカルを `voice_audio` に接続し、参照区間で歌っている言葉を `voice_lyrics` に入力します。伴奏の分離と歌詞の自動認識は行いません。
3. 曲調を使う場合は、伴奏またはミックス音源を `style_audio` に接続します。片方だけ使う場合は、使わない Load Audio を外します。
4. 各音源の開始・終了を秒で指定します（3～20 秒）。歌声は、歌詞に合わせて `voice_start` と `voice_end` の両方を指定するのが確実です。両方を `-1` にすると自動選択し、開始秒だけ指定すると終了位置を自動で決めます。
   - 自動選択した歌声の区間を先に調べるには、`caption` と新曲の `lyrics` を入力し、`voice_lyrics` を空にして実行します。生成前にエラー画面に出る `voice` の開始・終了秒を確認し、その区間の言葉だけを `voice_lyrics` に入力して再実行してください。
   - 実行後はサンプルの「参照区間（秒）」で、接続した音源の開始・終了秒を確認できます。自分のワークフローでは `reference_ranges` 出力を標準の Preview as Text（`PreviewAny`）に接続します。ログにも同じ秒数が出ます。表示は 2 フレーム（0.08 秒）単位に長さを調整した元音源の区間で、末尾に追加する無音を含みません。
5. 新曲の説明を `caption`、新しい歌詞を `lyrics` に入力します。歌声参照の場合は新しい歌詞が必須です。`duration` は生成秒数の上限です。出力を VAE Decode Audio に接続します。

`style_mode` では、音楽トークンを参照欄に置く `slot`、前の会話として渡す `turn`、両方を使う `both` を選べます。同時参照では言語モデルに両方のトークンを渡し、音響モデルの先頭には歌声を固定します。曲調だけの場合は曲調の音源を固定します。参照部分はデコード前に取り除きます。

## 実装とライセンス

[ACE-Music/ACE-Music-V1-Flash v0.4.4](https://github.com/ACE-Music/ACE-Music-V1-Flash/tree/v0.4.4/acemusic) の以下のコードを変更して使用しています。原典のライセンスは [Apache-2.0](LICENSE) です。パスは原典の `acemusic/` からの相対パスです。

| ファイル | 原典と変更点 |
| --- | --- |
| `ms2.py` | `backend/pytorch/latent_encoder.py` を ComfyUI のデコーダーと `torch.istft` に合わせました。 |
| `passage.py` | `reference.py` の区間選択を ComfyUI の音声入力に合わせ、終了秒の指定を追加しました。 |
| `tokenizer.py` | `backend/pytorch/audio_tokenizer.py`、`lm/audio_prompt.py`、`backend/song_encoder.py` の projector、プロンプト、音量調整（−13 dBFS）を移植し、共有 CLIP に LoRA を一時的に適用します。 |
| `__init__.py` | `lm/contract.py` の `add_style` と `reference.py` の `voice_lyrics` を、ComfyUI のプロンプトと手入力の歌詞に合わせました。 |

`tokenizer.py` の中間層を 2 回通す処理は、[Comfy-Org/ComfyUI v0.50.0 の `FlashLM.step`](https://github.com/Comfy-Org/ComfyUI/blob/v0.50.0/comfy/text_encoders/ace_music_flash.py)（[GPL-3.0](https://github.com/Comfy-Org/ComfyUI/blob/v0.50.0/LICENSE)）を音声の全フレーム分の出力が得られるように変更しています。モデルの利用条件は別途適用されます。
