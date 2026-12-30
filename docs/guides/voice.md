# 日本語の音声処理

文字起こし、音声合成、声質変換は、それぞれ単独で実行できます。入力には利用許可のある PCM WAV を使います。動画やプロジェクトの準備は不要です。

## モデルを準備する

利用するモデルごとに、リポジトリのルートで一度だけ実行します。固定した配布元とハッシュを確認し、検査に通った GGUF をモデル用 Volume に配置します。既存ファイルは上書きしません。ジョブの実行中はダウンロードしません。

```sh
scripts/modal.sh run -m scripts.prepare_music --model haas
scripts/modal.sh run -m scripts.prepare_music --model irodori_cpu
scripts/modal.sh run -m scripts.prepare_music --model irodori_gpu
scripts/modal.sh run -m scripts.prepare_music --model miocodec
```

GPU では audio.cpp v0.9.9 を使います。Irodori-TTS v5 Small MF は実験的な対応です。合成は `--family irodori_tts_v5 --task clon` と `duration_sec`、声質変換は `--family miocodec --task vc` で実行します。

## REST API と MCP

REST API は所有者または登録済みのサービストークンで利用できます。ベースパスは `/studio/api/v1` です。REST の `/uploads` または MCP の `upload_media` で入力を保存し、返された `filename` を使います。下の JSON は REST のリクエスト本文と MCP の引数で共通です。

REST でアップロードする場合は、ファイルごとに64桁の小文字の16進数を `<id>` に使います。

1. `POST /uploads/<id>?name=ref.wav` で転送を開始し、`next_offset` を受け取ります。
2. `PUT /uploads/<id>?offset=<next_offset>` で WAV のバイナリを8 MiB以下ずつ送ります。
3. `POST /uploads/<id>?total=<総バイト数>` の応答から `filename` を取得します。

### 日本語を文字に起こす

`POST /jobs/transcription` または `transcribe_speech` を使います。CPU で speech.cpp v0.20.3 と Haas-ja-v1.5（Q8_0）を実行します。言い直しも残す `verbatim` モードです。

1回に渡せるのは20秒以内の1発話です。全体を一度に認識するため、[複数の文をまとめると文が抜けることがあります](https://github.com/nyosegawa/speech.cpp/blob/v0.20.3/docs/models/haas.md)。長い録音は発話ごとに分けてください。20秒を超える WAV は受付時に拒否します。

```json
{"request_id":"transcript-001","filename":"line.wav"}
```

[結果の確認](#結果を受け取る)で `completed` になったら、応答の `transcript` を読みます。次はその値の例です。`segments` は区間、`tokens` はトークンごとの時刻です。`start` と `end` は入力の先頭を0秒とする秒数で、切り出した WAV では切り出し位置が起点です。

```json
{"text":"はい","segments":[{"start":0.16,"end":0.56,"text":"はい"}],"tokens":[{"start":0.16,"end":0.56,"text":"はい"}]}
```

本文と時刻はジョブ履歴にだけ残ります。完了から7日以内に `transcript` を保存してください。保持期間が過ぎて履歴が整理された後や手動で履歴を削除した後は、REST と MCP ともに `completed` と `transcript_expired: true` を返します。同じジョブから結果を再取得することはできません。

無音で正常に完了した場合は `{"text":"","segments":[],"tokens":[]}` です。認識の中断や時刻の欠落で `failed` になった場合は `error` を確認します。

### テキストから合成する

`POST /jobs/speech` または `synthesize_speech` に、話者の見本 `voice_ref`（0.5〜60秒の PCM WAV）、日本語のテキスト、目標の秒数（0.5〜60）を渡します。

本文の上限は1,000バイト（かな・漢字で約333文字）です。1文字（Unicode コードポイント）ごとに、元の形と NFKC 正規化後の UTF-8 バイト数の大きい方を足します。結合記号（U+0300〜U+036F）は、直前の文字との組み合わせで長くなる場合に備えて、1個につきさらに3バイトを加えます。合成ツールには「すご～い！」などの原文をそのまま渡します。

```json
{"request_id":"speech-001","voice_ref":"ref.wav","text":"今夜、駅で会おう。","duration":2.5,"device":"L4"}
```

### CPU で同じ話者のセリフを作る

音声合成の `device` に `CPU` を指定すると、GPU を起動せずに irodori-cpu v0.2.1 と Irodori-TTS v5-Small-MF（Q8_0）を使います。文字起こしは不要です。

```json
{"request_id":"cpu-001","voice_ref":"ref.wav","text":"今夜、駅で会おう。","duration":2.5,"device":"CPU"}
```

初回に `irodori-cpu voice` で作った話者ファイルはデータ用 Volume の `voices/` に保存します。次は `voice_ref` をそのままにして `text` と `request_id` を変えます。ワーカーの再起動後も同じ話者ファイルで `say` を実行します。`duration` は `--seconds` に渡す目標値です。結果の `duration_seconds` は WAV から測るため、指定と異なることがあります。

参照 WAV の内容、モデル、実行ツールの版が変わった場合は新たに話者ファイルを作ります。参照 WAV を削除した後は、そのファイルを指定した新しい依頼を受け付けません。ゲートウェイはアイドル時に、参照 WAV の削除や差し替え、モデルやツールの更新で不要になった話者ファイルを整理します。作成途中で残ったファイルは最終更新から10分後に整理の対象になります。

### 録音したセリフの声質を変える

`POST /jobs/voice-conversion` または `convert_voice` では、元のセリフを `filename`、変換先の声の見本を `voice_ref` に指定します。どちらも0.5〜60秒の PCM WAV を使います。文字起こしは不要です。GPU は合成・変換とも `L4`（既定）と `L40S` が使えます。

```json
{"request_id":"convert-001","filename":"line.wav","voice_ref":"ref.wav"}
```

### 結果を受け取る

受付時の `prompt_id` を使い、REST では `GET /jobs/<prompt_id>`、MCP では `get_job_progress` で状態を確認します。合成と声質変換が `completed` になったら、`duration_seconds` で実際の秒数を確認し、REST の `outputs[0].url` または MCP の `get_audio` で WAV を取得します。

中止には `POST /jobs/<prompt_id>/cancel` または `cancel_job` を使います。応答が届かなかったら同じ `request_id` と同じ引数で再送します。内容を変えたら新しい ID を使います。

## リポジトリの音声処理用スクリプト

スクリプトは入力 WAV をワーカー内で検査します。GPU で合成や声質変換を行う場合、起動前に不正な WAV を検出できないため、長さと形式を手元で確認してください。

入力用 Volume の直下に WAV を用意します。アップロード済みの名前を指定するか、`scripts/modal.sh volume put "$INPUT_VOLUME" ./ref.wav /ref.wav` のように転送します。次の例は Modal で実行し、結果を手元の新規ファイルに保存します。`--request` は上記の JSON から `request_id` を除いたものです。

```sh
scripts/modal.sh run -m scripts.voice --task transcribe_speech \
  --request '{"filename":"line.wav"}' --out transcript.json
scripts/modal.sh run -m scripts.voice --task synthesize_speech \
  --request '{"voice_ref":"ref.wav","text":"今夜、駅で会おう。","duration":2.5}' --out speech.wav
scripts/modal.sh run -m scripts.voice --task synthesize_speech \
  --request '{"voice_ref":"ref.wav","text":"今夜、駅で会おう。","duration":2.5,"device":"CPU"}' --out first.wav
scripts/modal.sh run -m scripts.voice --task synthesize_speech \
  --request '{"voice_ref":"ref.wav","text":"明日の朝、また会おう。","duration":2.5,"device":"CPU"}' --out second.wav
scripts/modal.sh run -m scripts.voice --task convert_voice \
  --request '{"filename":"line.wav","voice_ref":"ref.wav"}' --out converted.wav
```
