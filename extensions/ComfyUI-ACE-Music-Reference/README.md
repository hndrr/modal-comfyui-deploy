# ACE Music Flash · Voice & Style Reference

ComfyUI の ACE Music v1 Flash 用ノードです。入力した歌声や曲調を参照して、新しい歌詞で曲を生成します。参照音源の旋律や歌詞をそのまま維持する機能ではありません。

## セットアップ

Split では `splitapp.py` のイメージにノードを同梱します。単体の ComfyUI ではこのフォルダーを `custom_nodes` に配置してください。ComfyUI v0.50.0 の内部 API を使います。追加の Python 環境や別の生成サービスは使いません。

[Comfy-Org 版のチェックポイント](https://huggingface.co/Comfy-Org/ACE-Music-V1-Flash)を `models/checkpoints/` に、次の参照用の重みを `models/ace_music_v1_flash/audio-encoder/` 配下に置きます。ノードは外部への送信やダウンロードを行いません。

| 配布元 | 配置先 |
| --- | --- |
| [MS2 Latent Encoder](https://huggingface.co/mcnameface/ACE-Music-v1-Flash-MS2-Latent-Encoder) | `ms2/ms2_latent_encoder.safetensors` |
| [LM Audio Tokenizer](https://huggingface.co/HoppouAI/ACE-Music-v1-Flash-LM-Audio-Tokenizer) | `tokenizer/flash-audiotok-lm-lora.safetensors` と `tokenizer/flash-audiotok-lm-projector.safetensors` |

参照用の重みは研究・学習・個人プロジェクト向けに配布されています。配布元の利用条件と NOTICE を確認し、使用許可のある音源を選んでください。

## 使い方

1. [サンプル](voice-style.json)を開き、Load Checkpoint で ACE Music v1 Flash を選択します。MODEL、CLIP、VAE は同じチェックポイントから接続します。
2. 話者の歌声を使う場合は、分離済みのボーカルを `voice_audio` に接続し、参照区間で歌っている言葉を `voice_lyrics` に入力します。伴奏の分離と歌詞の自動認識は行いません。
3. 曲調を使う場合は、伴奏またはミックス音源を `style_audio` に接続します。片方だけ使う場合は、使わない Load Audio を外します。
4. 各音源の `start` と `end` を秒で指定します。区間は 3～20 秒です。両方を `-1` にすると自動選択し、開始秒だけ指定すると終了位置を自動で決めます。モデルは 2 フレーム（0.08 秒）単位で処理します。
5. 新曲の説明を `caption`、新しい歌詞を `lyrics` に入力します。歌声参照の場合は新しい歌詞が必須です。`duration` は生成秒数の上限です。出力を VAE Decode Audio に接続します。

`style_mode` では、音楽トークンを参照欄に置く `slot`、前の会話として渡す `turn`、両方を使う `both` を選べます。同時参照では言語モデルに両方のトークンを渡し、音響モデルの先頭には歌声を固定します。曲調だけの場合は曲調の音源を固定します。参照部分はデコード前に取り除きます。

## 実装とライセンス

[ACE Music v0.4.4](https://github.com/ACE-Music/ACE-Music-V1-Flash/tree/v0.4.4) の参照処理に基づいています。`ms2.py` は同版の `acemusic/backend/pytorch/latent_encoder.py` を ComfyUI のデコーダー向けに変更し、`passage.py` は `acemusic/reference.py` の選択処理に終了秒の指定を追加しました。両ファイルの原典のライセンスは [Apache-2.0](LICENSE) です。モデルの利用条件は別途適用されます。
