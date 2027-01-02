# 日本語の音声処理

文字起こし、音声合成、声質変換は、それぞれ単独で実行できます。利用許可のある音声を使ってください。すべての処理で PCM WAV を使えます。声質変換では圧縮音声も使えます。

## モデルを準備する

利用するモデルごとに、リポジトリのルートで一度だけ実行します。固定した配布元とハッシュを確認し、検査に通った GGUF をモデル用 Volume に配置します。既存ファイルは上書きしません。ジョブの実行中はダウンロードしません。

```sh
scripts/modal.sh run -m scripts.prepare_music --model haas
scripts/modal.sh run -m scripts.prepare_music --model irodori_cpu
scripts/modal.sh run -m scripts.prepare_music --model irodori_gpu
scripts/modal.sh run -m scripts.prepare_music --model miocodec
```

GPU では audio.cpp v0.9.9 を使います。[Irodori-TTS v5 の対応表](https://github.com/0xShug0/audio.cpp/blob/v0.9.9/docs/models/irodori_tts_v5.md)では Small と Small MF の両方が参照音声付きの合成に対応しています。この構成は Small MF（Q8_0）に固定しています。合成は `--family irodori_tts_v5` と `duration_sec` に加え、参照音声があれば `--task clon`、なければ `--task tts` を指定し、声質変換は `--family miocodec --task vc` で実行します。

## REST API と MCP

REST API は所有者または登録済みのサービストークンで利用できます。ベースパスは `/studio/api/v1` です。REST の `/uploads` または MCP の `upload_media` で入力を保存し、返された `filename` を使います。下の JSON は REST のリクエスト本文と MCP の引数で共通です。

REST でアップロードする場合は、ファイルごとに64桁の小文字の16進数を `<id>` に使います。

1. `POST /uploads/<id>?name=ref.wav` で転送を開始し、`next_offset` を受け取ります。
2. `PUT /uploads/<id>?offset=<next_offset>` で音声ファイルを8 MiB以下ずつ送ります。
3. `POST /uploads/<id>?total=<総バイト数>` の応答から `filename` を取得します。

### 日本語を文字に起こす

`POST /jobs/transcription` または `transcribe_speech` を使います。CPU で speech.cpp v0.21.0 と Haas-ja-v1.5（Q8_0）を実行します。言い直しも残す `verbatim` モードです。

1回に渡せるのは20秒以内の1発話です。全体を一度に認識するため、[複数の文をまとめると文が抜けることがあります](https://github.com/nyosegawa/speech.cpp/blob/v0.21.0/docs/models/haas.md)。長い録音は発話ごとに分けてください。20秒を超える WAV は受付時に拒否します。

```json
{"request_id":"transcript-001","filename":"line.wav"}
```

[結果の確認](#結果を受け取る)で `completed` になったら、応答の `transcript` を読みます。次はその値の例です。`segments` は区間、`tokens` はトークンごとの時刻です。`start` と `end` は入力の先頭を0秒とする秒数で、切り出した WAV では切り出し位置が起点です。

```json
{"text":"はい","segments":[{"start":0.16,"end":0.56,"text":"はい"}],"tokens":[{"start":0.16,"end":0.56,"text":"はい"}]}
```

本文と時刻はジョブ履歴にだけ残ります。完了から7日以内に `transcript` を保存してください。保持期間が過ぎて履歴が整理された後や手動で履歴を削除した後は、REST と MCP ともに `completed` と `transcript_expired: true` を返します。同じジョブから結果を再取得することはできません。

**字幕に使うとき**　開始時刻は推定値です。入力の先頭や無音の後では、直前の区間と重ならない範囲で最大0.5秒さかのぼり、音が立ち上がる位置に合わせます。終了時刻は認識結果の値を使います。声が続く箇所や雑音がある録音では語頭がずれることがあります。切り出す前に原音を聞いてください。

**長い録音**　20秒ごとに機械的に切ると、単語の途中で切れることがあります。波形や原音で発話の切れ目を確認し、1発話ずつ20秒以内で保存します。切れ目がない場合は短い文節で分け、前後の重複や欠落を確認してください。元の録音での時刻は、各 WAV の切り出し開始秒を `segments` と `tokens` の `start`、`end` に足します。

無音で正常に完了した場合は `{"text":"","segments":[],"tokens":[]}` です。認識の中断や時刻の欠落で `failed` になった場合は `error` を確認します。

### WAV から話者ファイルを作る

Studio の Character で許可を得た PCM WAV（0.5〜60秒）を選び、「WAV から .voice.gguf を作成」を押します。Modal の CPU で `irodori-cpu voice` を実行します。読み上げ原稿は不要で、CPU の利用料がかかります。

REST API では `POST /jobs/speaker` に次のように入力名を渡します。受付の確認に失敗したときは同じ `request_id` と本文で再試行してください。

```json
{"request_id":"speaker-001","voice_ref":"ref.wav"}
```

`GET /jobs/<prompt_id>` が `completed` を返したら、応答の `speaker_file` を CPU 読み上げの `voice_ref` に指定できます。所有者は `GET /sources?filename=<speaker_file>` からダウンロードできます。作成したファイルは独立した入力素材です。元の WAV を削除しても利用できます。

反映時には Split 本体と配信用 CPU（利用時）を更新した後で、Worker を更新します。`GET /voice-capabilities` の `speech_create_gguf` が作成機能の有無を示します。

### テキストから合成する

`POST /jobs/speech` または `synthesize_speech` に、日本語のテキストと目標の秒数（0.5〜60）を渡します。声を任せる場合は `voice_ref` を省略します。CPU では `--voice none` を使い、話者ファイルは作りません。長い原稿を GPU で分割すると、文ごとに声が変わることがあります。同じ声で読み上げるには `voice_ref` に参照音声（0.5〜60秒の PCM WAV）を指定してください。

```json
{"request_id":"speech-auto-001","text":"今日は晴れです。","duration":2.5,"device":"CPU"}
```

**手元の話者ファイルを使う**　CPU では Irodori-TTS の `.voice.gguf`（8 MiB まで）も入力としてアップロードできます。アップロードで受け取った `filename` を `voice_ref` に指定し、`device` を `CPU` にします。`irodori-cpu say --voice` にそのまま渡すため、元の WAV や話者ファイルの再作成は不要です。モデル本体の GGUF は登録できません。使用するモデルとは異なるコーデックの話者ファイルは合成時に拒否されます。GPU は引き続き参照 WAV を使います。

更新時は Split 本体、Worker の順に反映します。認証済みの `GET /studio/api/v1/voice-capabilities` が `speech_without_reference: true` を返すと Studio から参照音声を省略できます。

本文の上限は1,000バイト（かな・漢字で約333文字）です。1文字（Unicode コードポイント）ごとに、元の形と NFKC 正規化後の UTF-8 バイト数の大きい方を足します。結合記号（U+0300〜U+036F）は、直前の文字との組み合わせで長くなる場合に備えて、1個につきさらに3バイトを加えます。合成ツールには「すご～い！」などの原文をそのまま渡します。

```json
{"request_id":"speech-001","voice_ref":"ref.wav","text":"今夜、駅で会おう。","duration":2.5,"device":"L4"}
```

**長文を合成するとき**　GPU で20秒を超える場合は、句点や感嘆符、疑問符を目印に文末で分け、区間ごとの文字数に応じて指定時間を配分し、1本の WAV に結合します。例えば91文字と10文字の2文を60秒で依頼すると、最初の文に約54秒、次の文に約6秒を割り当てます。分けられる文末がない場合や、注釈を含む本文（`[` または `<` を含むもの）は一度に合成します。

長い文はそのまま長い区間になるので、短い文に区切るか、文ごとに別の `request_id` で秒数を指定して依頼してください。読みや声質には試行ごとの差が残ります。文ごとに依頼すると、語尾が欠けた文だけ時間を増やして作り直せます。

### CPU で同じ話者のセリフを作る

音声合成の `device` に `CPU` を指定すると、GPU を起動せずに irodori-cpu v0.2.1 と Irodori-TTS v5-Small-MF（Q8_0）を使います。文字起こしは不要です。

```json
{"request_id":"cpu-001","voice_ref":"ref.wav","text":"今夜、駅で会おう。","duration":2.5,"device":"CPU"}
```

初回に `irodori-cpu voice` で作った話者ファイルはデータ用 Volume の `voices/` に保存します。次は `voice_ref` をそのままにして `text` と `request_id` を変えます。ワーカーの再起動後も同じ話者ファイルで `say` を実行します。`duration` は `--seconds` に渡す目標値です。結果の `duration_seconds` は WAV から測るため、指定と異なることがあります。

参照 WAV の内容、モデル、実行ツールの版が変わった場合は新たに話者ファイルを作ります。参照 WAV を削除した後は、そのファイルを指定した新しい依頼を受け付けません。ゲートウェイはアイドル時に、参照 WAV の削除や差し替え、モデルやツールの更新で不要になった話者ファイルを整理します。作成途中で残ったファイルは最終更新から10分後に整理の対象になります。

### 録音したセリフの声質を変える

`POST /jobs/voice-conversion` または `convert_voice` では、元のセリフを `filename`、変換先の声の見本を `voice_ref` に指定します。どちらも0.5〜60秒の PCM WAV、FLAC、MP3、M4A、Ogg、Opus を使えます。2つの形式やセリフは異なっていても構いません。圧縮音声は GPU の起動前に CPU で PCM WAV に変換します。短いセリフは子音や語尾が崩れやすいため、発話前後の余白も残してください。文字起こしは不要です。GPU は合成・変換とも `L4`（既定）と `L40S` が使えます。

```json
{"request_id":"convert-001","filename":"line.flac","voice_ref":"ref.mp3"}
```

### 結果を受け取る

受付時の `prompt_id` を使い、REST では `GET /jobs/<prompt_id>`、MCP では `get_job_progress` で状態を確認します。合成と声質変換が `completed` になったら、`model` で使用モデル、`duration_seconds` で実際の秒数を確認し、REST の `outputs[0].url` または MCP の `get_audio` で WAV を取得します。中止時は `cancelled`、失敗時は `failed` となり、失敗理由は `error` に入ります。

中止には `POST /jobs/<prompt_id>/cancel` または `cancel_job` を使います。応答が届かなかったら同じ `request_id` と同じ引数で再送します。内容を変えたら新しい ID を使います。

## リポジトリの音声処理用スクリプト

スクリプトも GPU の起動前に CPU でモデルと入力を検査します。合成・声質変換では保存先とともに `model` と `duration_seconds` を表示します。

`--out` には、保存先のフォルダにまだないファイル名を指定してください。WAV と文字起こしの JSON は受信後に指定先へ書き込みます。既存のファイルは上書きしません。書き込みエラーや Ctrl+C で中断した場合は、作成したファイルを削除します。強制終了などで途中のファイルが残った場合は、内容を確認してから別の名前で再実行してください。

入力用 Volume の直下に音声ファイルを用意します。文字起こしと音声合成には PCM WAV を使います。声質変換では元音声と参照音声のどちらにも、PCM WAV に加えて FLAC、MP3、M4A、Ogg、Opus をそのまま使えます。アップロード済みの名前を指定するか、`scripts/modal.sh volume put "$INPUT_VOLUME" ./ref.wav /ref.wav` のように転送します。次の例は Modal で実行し、結果を手元の新規ファイルに保存します。`--request` は上記の JSON から `request_id` を除いたものです。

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
