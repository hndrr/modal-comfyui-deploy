# Split app をチャットから使う（MCP 利用ガイド）

このページは、**CPU/GPU 分離構成の Split app（`splitapp.py`）を、ChatGPT Web・Claude Code・Codex・Antigravity・Gemini から使う人向け**です。保存済みのワークフローを選び、画像・音源・動画を渡して生成し、結果を受け取るまでを説明します。

## 利用前に確認すること

管理者から、MCP の接続先とログイン方法を確認してください。このリポジトリの MCP は Split app 専用です。通常構成の `comfyapp.py` は対象に含みません。

以下の `<SPLIT_PUBLIC_HOST>` は、案内された Split app の公開ホスト名に置き換えます。ホスト名には `https://` や `/mcp` を含めません。接続先は `https://<SPLIT_PUBLIC_HOST>/mcp` です。

接続先をこれから用意する管理者は、[MCP の設定・運用](setup.md)を参照してください。

## チャット内で制作画面を開く

MCP Apps対応のクライアントで「制作画面を開いて」と頼むと、ジョブ、生成、ワークフロー、素材・出力、管理を行き来できます。「生成」タブから H3 の生成、画像生成・編集、作曲、動画のアップスケールを依頼できます。外部クライアントからは [Studio REST API](../guides/split-studio.md#rest-api) を使えます。生成を依頼した直後はそのジョブ、動画を頼んだときはその動画から開きます。

ジョブ画面のステップ数は、実行中のノードが報告した進捗です。画面の表示中は、未完了ジョブがあれば約5秒ごとに進捗を更新します。すべて完了した場合や一覧が空の場合は、約30秒ごとに新しいジョブを確認します。ジョブ画面が見えない間や、タブがバックグラウンドにある間は問い合わせを停止します。完了したジョブの出力は一覧から開けます。

## 接続する

**ChatGPT Web**：設定からカスタム MCP 接続を追加し、URL に `https://<SPLIT_PUBLIC_HOST>/mcp`、認証方式に OAuth を指定します。ブラウザで Access にログインし、チャットでこの接続を選んでください。生成や添付には書き込み操作を使えるワークスペース権限が必要です。[ChatGPT の接続条件](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)

**Claude Code**：使いたいプロジェクトのディレクトリで登録します。

```bash
claude mcp add --transport http --scope local comfyui-remote "https://<SPLIT_PUBLIC_HOST>/mcp"
claude mcp login comfyui-remote
```

**Codex**：次のコマンドで登録してログインし、新しいセッションを開きます。

```bash
codex mcp add comfyui-remote --url "https://<SPLIT_PUBLIC_HOST>/mcp"
codex mcp login comfyui-remote
```

**Antigravity App**：サイドバーの Customizations → Installed → MCP Servers でセクションヘッダーの Copy Config File Path から `mcp_config.json` を開き、次のエントリを `mcpServers` に追加します。

```json
"comfyui-remote": {"serverUrl": "https://<SPLIT_PUBLIC_HOST>/mcp"}
```

MCP Servers の一覧で `comfyui-remote` の Authenticate を押し、ブラウザで Access にログインして表示された認証コードを貼り付けます。制作画面や画像・音声・動画の表示は Antigravity App（v2.34.0 以降）で使えます。Antigravity CLI・IDE では画面を出さず、同じツールを文字の結果で使います。[Antigravity の MCP 設定](https://antigravity.google/docs/mcp)

**Gemini アプリ**：gemini.google.com の Settings → Connected Apps → Custom apps で Add a custom app を押し、URL に `https://<SPLIT_PUBLIC_HOST>/mcp` を入力します。Access にログインしたあと、元のタブの「Save your custom app」で Connect を押すと保存されます。利用条件（地域・言語・アカウントの種類）は [Gemini のヘルプ](https://support.google.com/gemini/answer/17209137)を確認してください。

**Gemini CLI**：使いたいプロジェクトのディレクトリで次のコマンドを実行して登録し、同じディレクトリで `gemini` を起動してから `/mcp auth comfyui-remote` でログインします。どのプロジェクトでも使う場合は `--scope user` を付けて登録します。画面は表示されず、文字の結果で使います。

```bash
gemini mcp add --transport http comfyui-remote "https://<SPLIT_PUBLIC_HOST>/mcp"
```

接続したら、まず「保存済みのワークフローを一覧にして。まだ生成しないで」と頼んでみてください。手元で別の MCP サーバーを起動する必要はありません。

## 添付を使って1件生成する

画像を入力にするワークフローがある場合の例です。`動画/短いクリップ.json` は、一覧に出た名前に置き換えてください。

1. **ワークフローを選ぶ**：「保存済みの `動画/短いクリップ.json` を開いて、どの入力ノードに画像を渡すか教えて」
2. **素材を渡す**：ChatGPT なら画像をチャットに添付して「この画像を入力素材として保存して、ワークフローに設定して」と頼みます。音源や動画も同じように渡せます。Claude Code・Codex で手元のファイルを送る方法は[後述](#手元のファイルを送る)します。
3. **生成する**：「そのワークフローを1回だけ実行して、ジョブ ID を返して」。受け付けられると `prompt_id` というジョブ ID が返ります。チャットを閉じてもジョブは続くので、この ID を控えてください。
4. **結果を受け取る**：「そのジョブの進捗を教えて。終わったら動画を返して」。画像や音声も、同じように依頼できます。

生成の受付で通信が切れたときは、「同じ `request_id` と同じワークフローで再試行して」と伝えてください。`request_id` は二重投入を防ぐためのキーです。結果の確認には、受け付けたジョブの `prompt_id` を使います。

## Krea 2 Turbo と FLUX.3 Image Klein で画像を作る

「生成」タブの「画像生成・編集」か `generate_sdcpp` を使います。たとえば次のように依頼します。

- 「Krea 2 Turbo で、添付した2枚の画風を参考に、朝の港を描いて」
- 「FLUX.3 Image Klein で、1枚目のテーブルに2枚目の花瓶を置いて。サイズは1枚目に合わせて」

添付は `upload_media`、生成済みの出力は `reuse_output` で入力名を取得します。[モデルごとの指定方法](../guides/split-studio.md#画像生成と編集)に沿って生成し、返った `prompt_id` で `get_job_progress`、完了後に `get_image` を使います。`get_job_workflow` の `arguments` を再利用して別の画像を作るときは新しい `request_id` を付けます。

## Ideogram 4.6 dev で画像を生成・編集する

[モデルを準備した環境](../guides/comfyui-split.md#ideogram-46-dev-を準備する) では、MCP の `generate_ideogram` または Studio API の `POST /studio/api/v1/jobs/ideogram` に次のように指定します。

```json
{"request_id":"poster-1","prompt":"A blue and white poster reading RIVER MARKET","width":1024,"height":1280}
```

入力素材を使うときは、先に `upload_media` で画像を送り、返されたファイル名を使います。

```json
{"request_id":"edit-1","prompt":"Place the lamp from image 2 on the desk in image 1.","refs":["desk.png","lamp.png"],"snapback":true}
```

```json
{"request_id":"edit-2","prompt":"A small green desk lamp","canvas":"desk.png","mask":"area.png","denoise":0.8}
```

- `prompt` は受付時に4,096文字まで、Tela では2,048トークンまでです。日本語は約2,500文字が目安で、内容によっては短くても上限を超えます。トークン数は実行時に判定します。
- `refs` は静止画（アップロードは PNG・JPEG・WebP、保存済みの BMP も可）10枚まで、縮小後の合計で20,480トークンまでです。4032×3024 の写真は1枚で11,844トークンになるため、2枚使う場合は事前に縮小してください。
- 参照画像だけで編集するときは、寸法を省略すると `snapback` は既定で `true` になり、1枚目と同じ寸法で変化の少ない背景を元に戻します。寸法を指定すると既定は `false` です。1枚目と異なる寸法で `true` を指定すると受付時にエラーになります。
- 元画像は `canvas` に指定します。任意の `mask` は白い部分を編集し、黒い部分を残します。`denoise` は変更の強さで、0より大きく1以下、既定は0.8です。`canvas` と `refs` は併用できます。`canvas` を使う場合は `snapback` を省きます。
- 寸法の省略時は元画像（各辺を16の倍数に丸めます）、参照画像の1枚目、1024×1024の順で決まります。元画像の自動サイズと縮小後の参照画像は各辺256〜8192 px、4096×4096相当の画素数までです。明示する場合は幅・高さとも256〜4096の16の倍数です。いずれも長辺は短辺の6倍以内です。
- `steps` は1〜100（既定12）、`gpu` は `auto`（L40S）・`L40S`・`RTX-PRO-6000` です。`seed` の省略・−1・0はランダムになり、実際に使う1〜4294967295の値を履歴に残します。`prompt_id` で `get_job_progress` を確認し、完了後に `get_image` で PNG を取得します。設定は `get_job_workflow` から再利用できます。

## MAGI-2 482B で音声付き動画を生成する

[Tela とモデルを準備した環境](../guides/magi2.md) では、`generate_magi2` を使って音声付き MP4 を作れます。

> MAGI-2 で、風を受けてゆっくり回る赤い風車の動画を5秒作って。草の揺れる音を入れて、縦長の 9:16、540p にして。

## MiniMax-H3 で短い動画を生成する

H3 のモデルと Turbo LoRA を用意した Split 環境では、チャットから次のように依頼できます。

> MiniMax-H3 で赤い風車が回る短い動画を1本作って。fl2va_turbo8、512×320、56フレーム、音声なし。完成したら動画を開いて。

クライアントは `generate_h3` に `mode: fl2va` と生成条件を渡し、返された `prompt_id` で `get_job_progress` を照会します。受付の再試行には同じ `request_id` と同じ生成条件を使います。完了後は `get_video` に同じ `prompt_id` を渡して再生します。

24時間の共有リンクを設定した環境では、発行に成功すると `get_video` がリンクと有効期限を返します。`list_outputs` は用意済みのリンクを照会するだけなので、最初の共有リンクが必要なときは `get_video` を使ってください。[外部メディア配信の設定](setup.md#任意の外部メディア配信)

アップスケール後の MP4 などで共有リンクを作成できなくても、Media に本人用のコピーがあればそのまま再生できます。`share_error` は共有できなかった理由です。動画を手元に残すには、読み込み後に「ファイルを保存」を押します。再生成は不要です。

### H3 で動画を延長する

Tela v0.5.21 以降の `generate_h3` では、入力動画の冒頭を使い、続きを生成できます。`upload_media` または `reuse_output` が返した入力名を指定します。次の例では冒頭の39フレームを音声ごと固定し、合計124フレームにします。

```json
{"request_id":"extend-1","mode":"fl2va","prompt":"The camera slowly moves toward the windmill.","frames":124,"extend":[{"filename":"intro.mp4","frames":39}]}
```

- `extend` には最大16本を指定できます。`at` は完成動画内の開始フレームで、既定は先頭の `0` です。負の値は末尾から数えます。`size` を省略すると Tela が素材からサイズを決めます。
- 音声も固定する場合、開始位置は51の倍数、長さは39、90、141…と51刻みです。映像だけを固定する場合は `"audio":false` を素材に付けます。開始位置は17の倍数、長さは5、22、39…と17刻みです。固定区間は重ねず、生成する部分を残してください。
- `"soft":true` は位置を固定せずに素材を参照します。任意の位置で、長さは1フレームまたは5から17刻みで指定します。動画の延長と次の音声生成は Viggle Remake では使えません。

Tela v0.6.0 以降で、続きを生成するときに固定した映像へ加えるノイズの強さを調整できます。上の例では `extend` と同じ階層に `"prefix_noise_aug":0.05` を追加します。範囲は 0〜0.5 で、省略時と 0 は無効です。音声には適用しません。

複数区間の生成でも、`window_blend` が `pin`、`warmup`、または映像ガイドなしの `auto` なら使えます。固定する映像がない場合や、`dub`、`canvas`、マスク編集、SelfLift の再開との併用はできません。

### H3 で元の映像に音声を付ける

`dub` に入力動画を指定すると、映像を全編残し、冒頭から音声を差し替えます。先に `inspect_media` で `video_frames_24` を調べ、その値以下で5から17刻み、最大719の `frames` を指定します。たとえば24 fps の4秒の動画なら、96フレームのうち90フレーム（3.75秒）まで音声を生成できます。残りの0.25秒は無音です。

```json
{"request_id":"dub-1","mode":"fl2va","prompt":"Wind blowing through grass, birds singing.","dub":"field.mp4","frames":90,"audio":"generate"}
```

`audio_window` で参照音声の一部を残すこともできます。`extend`、編集元の `canvas`、ControlNet、拡大、圧縮品質の `crf` は併用できません。

### H3 の Guidance と SLG を調整する

Tela v0.5.21 以降の画像と動画で使えます。どちらも動画を複数区間に分ける場合は指定できません。

```json
{"request_id":"guidance-1","mode":"image","prompt":"A red windmill in a green field.","cfg":4.5,"guidance":{"mode":"zero-star","zero_init":true,"norm":1},"slg":{"blocks":[7,8,9],"scale":2.5,"start":0.1,"end":0.5}}
```

- `guidance` は `cfg` が1より大きい場合に有効です。`mode` は `linear`（標準）、`zero-star`（任意で `zero_init`）、`apg`（任意で `eta`、`norm_threshold`、`momentum`）から選びます。`tcfg` と `norm` を組み合わせられます。`norm_pre: true` で CFG の前に正規化します。
- `slg.blocks` はスキップする層を0〜49の整数で重複なく指定します。既定の強さは `scale: 3`、適用範囲は `start: 0.01` から `end: 0.15`、再調整は `rescale: 0` です。SLG は単独でも使えます。ControlNet とは併用できません。

### 複数の動画を参照して生成する

`generate_h3` で `mode: "ref2va"` を選ぶと、参照動画を並べた順に `<Video 1>`、`<Video 2>` とプロンプトで指定できます。次の例は1本目からカメラの動き、2本目から照明を参照します。

```json
{"request_id":"two-video-1","mode":"ref2va","prompt":"Use the camera movement from <Video 1> and the lighting from <Video 2>.","refs":["camera.mp4",{"filename":"lighting.mp4","size":"0.28mp"}]}
```

Split では画像・動画・音声を合わせて16件まで指定できます。動画を複数使う場合は `window_frames` を省きます。音声を固定する場合は `audio: "forced"` を指定し、使いたい音声ファイルを1つ `refs` に加えます。Viggle Remake のガイド動画は従来どおり1本です。

Tela v0.5.20 以降では、画像や動画ごとに `prompt_only: true` を指定すると、プロンプトの解釈にだけ使えます。たとえば次の例では、1枚目の画像を人物の見本として使い、動画からは照明の雰囲気を読み取ります。

```json
{"request_id":"garden-1","mode":"ref2va","prompt":"The person in the photo walks through a garden in the light of <Video 1>.","refs":[{"filename":"person.png","size":"max"},{"filename":"lighting.mp4","prompt_only":true}]}
```

- 参照画像の `size` は省略すると `"match"` と同じです。`"max"` は拡大せずに短辺を最大 2048 px に抑えます。出力の解像度は変わりません。
- `prompt_only` は音声ファイルと Viggle Remake では使えません。`pins` を指定する場合、この設定の画像には `null` を割り当てます。この設定の動画と一緒に音声を固定する場合は、別の音声ファイルを `refs` に加えてください。

Tela v0.5.19 以降では、参照音声の一部を残して前後の音を生成できます。次の例は0.4秒から2.8秒までの音声を固定します。

```json
{"request_id":"keep-dialogue-1","mode":"ref2va","prompt":"A breeze in the garden.","frames":73,"refs":["voice.wav"],"audio":"forced","audio_window":{"start_ms":400,"end_ms":2800}}
```

`start_ms` と `end_ms` は動画の先頭からのミリ秒を整数で指定します。開始は0以上、終了は開始より後で、出力動画（24 fps）と参照音声の長さ以内にします。参照動画が1本なら、その音声も使えます。音声ファイルを一緒に指定するとそちらを優先します。全区間を固定するには `audio_window` を省きます。

Tela v0.5.12 以降では、両方の動画モードで参照素材と開始・終了画像を併用できます。たとえば、73フレームの動画で人物を全編に参照し、もう1枚のポーズをフレーム番号36（0始まり）に固定する場合は、次のように指定します。

```json
{"request_id":"keyframes-1","mode":"ref2va","prompt":"The dancer turns toward the camera.","frames":73,"first_frame":"opening.png","last_frame":"closing.png","refs":["character.png","pose.png"],"pins":[null,36]}
```

同じフレームに2枚は固定できません。この例では開始画像が0、終了画像が72を使います。すべての参照画像を自由に使う場合は `pins` を省きます。FaceFix はキーフレームや Viggle Remake と併用できません。

### AnyFlow 2.0 で4ステップの動画を生成する

Tela v0.5.8 で確認した構成です。MCP の制作画面では動画のモードを選び、プリセット欄で AnyFlow 2.0 を選択します。`generate_h3` では次の組み合わせを使います。

| 用途 | モード / プリセット | `diffusion_models/` のベースモデル | `loras/` の専用 LoRA |
| --- | --- | --- | --- |
| テキストから動画 | `fl2va` / `anyflow2_t2va` | `minimax_h3_fl2va_pruned_int8_convrot.safetensors` | `anyflow2_h3_t2va_33b_4step_bf16.safetensors` |
| 参照素材から動画 | `ref2va` / `anyflow2_ref2va` | `Minimax-h3_Singularity_ref2va_Pruned_v1.3_int8.safetensors` | `anyflow2_h3_ref2va_33b_4step_bf16.safetensors` |

既定は Euler、4ステップ、CFG 1、shift `12/3` です。`loras` を明示する場合も対応する専用 LoRA を含めます。[AnyFlow 2.0 の配布元](https://huggingface.co/sfumato-ai/AnyFlow2-H3-safetensors)

H3 の詳細設定では `res_multistep` も選べます。長い動画を複数区間に分ける場合は `window_blend: "pin"` を指定すると、ガイド動画がある場合も使用できます。動画を `prompt_only: true` で参照する場合は、既定の `"auto"` でも区間を順につなぎます。

Tela v0.5.19 以降の `sampler: "res_2s"` は、複数区間の重なりを平均する `window_blend: "average"` や `"warmup"` にも対応します。各ステップで原則2回計算するため、同じステップ数でも生成に時間がかかります。Tela は `step_cache` の `tea` と `taylor` を自動で無効にします。

### Viggle Remake で人物を差し替える・動画を編集する

`generate_h3` に `mode: "ref2va"` を指定し、人物の差し替えには `viggle_remake_swap`、動画の編集には `viggle_remake_edit` を選びます。H3 の共通モデルに加えて、使うプリセットに対応する `viggle_remake_swap_pruned_int8_convrot.safetensors` または `viggle_remake_edit_pruned_int8_convrot.safetensors` をモデル Volume の `diffusion_models/` に配置します。[Tela 公式のモデル配置手順](https://github.com/sfumato-ai/tela/blob/v0.4.23/docs/cli.md)

次は、元動画の人物を参照画像の人物に差し替えるリクエスト例です。この例では `refs` にアップロード済みのガイド動画1本と参照画像1枚以上を渡します。ガイドには出力する `frames` 分の長さが必要です（24 fps 換算）。

```json
{
  "request_id": "swap-example-1",
  "mode": "ref2va",
  "preset": "viggle_remake_swap",
  "prompt": "Replace the dancer with the character in the reference sheet. Keep the choreography.",
  "refs": ["dance.mp4", "character.png"],
  "frames": 73
}
```

編集で特定のフレームを指定する場合は、たとえば `preset: "viggle_remake_edit"`、`refs: ["dance.mp4", "pose-a.png", "pose-b.png"]`、`pins: [12, 60]` とします。番号は0始まりで、参照画像と同じ順です。`pins` を省くと画像はフレームに固定されません。固定を解除するノイズレベルは `keyframe_until` で指定でき、既定は `0.9`、`0` は最終ステップまで固定します。

動画 VAE の復号は `quant.vae_video_dec` で選べます。`int8` が既定で、`int8:bf16` は INT8 の重みと BF16 Attention を使います。`int4` を選ぶと L40S で実行します。Tela v0.5.22 以降は `fp16` で動画用 FP16 VAE を使えます。画像生成時と `dwd_adapter` の使用時はこの設定を省略します。

### H3 でマスクした部分を描き直す

「ポートレートの顔だけを描き直して」と依頼できます。元画像と、編集する部分を白、残す部分を黒に塗ったマスクを `upload_media` で保存します。それぞれの入力名を `generate_h3` の `canvas` と `mask` に指定します。`facefix` を有効にすると、マスクを囲む領域を拡大して描画し、元の画面に合成します。

```json
{
  "request_id": "portrait-edit-01",
  "mode": "image",
  "preset": "image_pdd6",
  "prompt": "Restore the details of the face in the same soft light.",
  "canvas": "portrait.png",
  "mask": {"filename": "face-mask.png", "feather": 6},
  "denoise": 0.65,
  "facefix": true
}
```

`denoise` は 0 より大きく 1 以下で、小さいほど元の絵を残します。マスクにはファイル名だけでも指定でき、境界をぼかす `feather` と白い領域を広げる `grow` はピクセル単位です。`invert: true` で白黒を反転します。濃淡のあるマスクでは `diff_diffusion`（`auto` / `on` / `off`）を選べます。

動画を編集する場合は、たとえば `mode: "fl2va"`、`canvas: "scene.mp4"`、`frames: 22` を指定します。動画は指定フレーム数以上の長さが必要です。固定のマスク画像も、動きに合わせたマスク動画も使えます。

### H3 の生成で同じ参照素材を使い回す

画像・動画・音声をあらかじめエンコードした H3 RefMod（v1〜v5 の `.safetensors`）を、モデル Volume の `refmods/` に置きます。Hugging Face から取り込む場合は `add_model` の `category: "refmods"` を使えます。`generate_h3` に次の引数を渡すと、同じ参照素材を複数のジョブで使えます。マスク編集との併用もできます。

```json
{
  "request_id": "refmod-scene-01",
  "mode": "ref2va",
  "prompt": "The reference character walks through a sunlit market.",
  "frames": 73,
  "refmods": [{"name": "character.safetensors", "strength": 0.75}]
}
```

`refmods` の名前は `refmods/` からの相対パスです。ファイル名だけを渡すと `strength` と `copies` はともに 1 になります。参照の強さは 0〜1、同じ参照を繰り返す回数は 1〜10 で指定できます。

2人のキャラクターを同じ動画に登場させる場合は、それぞれの RefMod を並べます。たとえば次の引数では、2人目の参照の強さを 0.85 にして約1メガピクセルの横長動画を生成します。

```json
{
  "request_id": "two-characters-01",
  "mode": "ref2va",
  "preset": "ref2va_pika6",
  "prompt": "The two reference characters greet each other in a sunlit courtyard.",
  "size": "1344x768",
  "frames": 73,
  "refmods": ["character-a.safetensors", {"name": "character-b.safetensors", "strength": 0.85}]
}
```

同じ RefMod は、`canvas` と `mask` を指定した動画編集でも使えます。Viggle Remake では、画像または動画を収めた RefMod を参照画像の代わりに使えます。たとえば次の依頼では、ガイド動画の人物を保存済みの人物に差し替えます。`pins` でフレームを固定する場合は、対応する参照画像を `refs` に渡してください。

```json
{"mode":"ref2va","preset":"viggle_remake_swap","prompt":"Replace the dancer with the reference character","refs":["dance.mp4"],"refmods":["character.safetensors"],"request_id":"remake-character-1"}
```

長い動画で区間の継ぎ目が目立つときは、たとえば `frames: 124`、`window_frames: 56`、`window_blend: "warmup:2:5"` を指定すると、各区間を順番に2ステップ生成し、5フレームを引き継いでから全体を仕上げます。映像と音声の引き継ぎには同じ長さが使われます。区間ごとに場面を変えるには、プロンプトを `The train arrives. || The doors open.` のように前後に空白のある `||` で区切ります。区間が多い場合は最後の指示が残りの区間にも使われます。

`gpu_limit: 80` は生成中の GPU の稼働時間の割合を調整します。10〜100 の整数で指定でき、既定は 100 です。値を下げると生成時間が延びることがあります。

### H3 のテキストの量子化を選ぶ

プロンプトを読み取るモデルの設定です。`quant.text` を省略すると、従来どおり `int8` を使います。Tela v0.5.22 以降では、保存済みの設定を再利用するときも `int4` の動作が変わります。

- `int4` と `w4a8` は同じ指定です。[専用の重みを事前に用意](../guides/comfyui-split.md#h3-の追加モデルを用意する)し、4ビットの重みと8ビットの中間値で計算します。
- 以前の `int4` と同じ処理を使うには `w4a16` を指定します。従来の INT8 の重みを読み込み、4ビットに変換して16ビットの中間値で計算します。

RTX-PRO-6000 では `nvfp4`・`nvfp4a8` も使えます。対応する重みは `qwen3vl_32b_minimax_h3_nvfp4.safetensors` または `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` です。

### Spectral Tracing で生成中の解像度を変える

Tela v0.5.23 以降で、H3 の画像・動画生成に使えます。序盤は低い解像度で構図を決め、最後は指定した出力サイズで細部を仕上げます。設定によって生成時間が短くなることがあります。同じシードでも構図や細部が変わるため、既定はオフです。

| `generate_h3` の `spectral` | 動作 |
|---|---|
| 省略または `"off"` | 通常の生成 |
| `"on"` | 解像度を上げるタイミングを自動で決定 |
| `"on:0.01:0.65"` | しきい値を 0.01、開始倍率を 65% に指定。しきい値は 0 より大きく 1 未満、開始倍率は 0〜1（0 または省略で自動） |
| `"on:0.65@0,1@2"` | ステップ 0 から 65%、ステップ 2 から等倍 |
| `"on:16x20@0,24x32@2"` | 幅 320 × 高さ 256 px から始め、ステップ 2 で 512 × 384 px に変更 |
| `"speed"` | Tela v0.5.24 以降で、序盤に参照画像やガイド動画も縮小。解像度の切り替えは自動 |
| `"speed:0.65@0,1@2"` | 参照素材も縮小し、ステップ 2 から等倍 |

`speed` は `on` と同じしきい値・開始倍率や手動の指定に対応します。参照素材の占める割合が小さい場合や、テキストだけで生成する場合、先頭フレームだけを使う場合は `on` と同じ動作です。

保存済みの `fixed:…` もそのまま使えます。Split は通常の手動設定を Tela v0.5.23 には `fixed:…`、v0.5.24 以降には `on:…` で渡します。

手動指定は `倍率@ステップ` または `潜在高さx潜在幅@ステップ` に統一します。潜在サイズはピクセル数を 16 で割った値で、通常の `size` と縦横が逆です。画面からは幅と高さをそのままピクセルで入力できます。各辺は出力サイズ以下の 32 の倍数にします。潜在サイズで指定するときは、出力サイズを `size` の `幅x高さ` または `width` と `height` で指定してください。出力が MP 指定または未指定なら倍率を使います。

ステップ番号は 0 から始めて生成ステップ数未満の整数を昇順で指定し、途中で解像度を下げないでください。最終ステップは出力サイズになります。`ref2va_pika6` と `image_pdd6` の既定は 6 ステップ（0〜5）です。`sampler: "piflow"` でリクエストにもプリセットにも `steps` や `knots` がない場合は 4 ステップ（0〜3）です。カスタムモデルでステップ数が決まらない場合、手動指定には `steps` または `knots` が必要です。

動画の延長・音声の付け替え、Viggle Remake、編集元の指定、分割生成、Guidance、SLG、ControlNet、潜在空間での拡大、SelfLift、`res_2s`、正の `keyframe_until` とは併用できません。`knots` の先頭は 0.999 以上にします。

### H3 の構図と動きを制御する

Tela v0.5.20 以降で使えます。まず[追加モデルの準備](../guides/comfyui-split.md#h3-の追加モデルを用意する)を確認し、例のファイル名を保存済みの名前に置き換えてください。制御画像や動画は `upload_media` で用意します。

```json
{
  "request_id": "pose-01", "mode": "fl2va", "prompt": "A dancer turns slowly.",
  "controlnet": {"name": "pose.safetensors", "control": "pose.mp4", "strength": 1.5, "start": 0, "end": 0.75},
  "dials": [{"name": "camera.safetensors", "strength": -0.5, "hold": true}],
  "spark_reblock_reuse": false
}
```

- 動画の `controlnet` にはポーズ、深度、輪郭などを示す画像か動画を指定します。強さは 0 以上で既定は 1 です。開始と終了は 0〜1 の範囲で、例では生成工程の最初の75%に適用します。DiT は INT8 または BF16 を使います。編集元、区間分割、参照・ステップキャッシュ、`ref` LoRA とは併用できません。
- 画像と動画で `dials` に Steering Vector を複数指定できます。強さには負の値も使えます。`hold` は他のベクトルがこの方向に影響するのを防ぎます。
- Spark を有効にした動画で `spark_reblock_reuse` を省略すると、直前のブロック順を再利用します。`false` にすると毎ステップ計算します。

### 3D-Conv と自動 SelfLift

次は1件の `generate_h3` で2ステップ生成し、潜在空間で縦横2倍に拡大して残り1ステップを実行する例です。

```json
{
  "request_id": "lift-01", "mode": "fl2va", "prompt": "Light moves across a wall.",
  "size": "832x480",
  "latent_upscaler": {"name": "lift.safetensors", "scale": 2, "stage1_steps": 2, "stage2_steps": 1}
}
```

倍率の代わりに `latent_upscaler.size` で `"1664x960"` のように出力サイズを指定できます。前半・後半は各1ステップ以上で、合計は100以下です。明示した `steps` や `knots` のステップ数と一致させます。分割時の σ は任意の `split` で調整します。両ステップ数を省略すると拡大のみ、代わりに `denoise`（0 より大きく 1 以下）を指定すると拡大後に再生成します。Viggle Remake、音声区間指定、手動での途中保存・再開とは併用できません。

### SelfLift を手動で再開する

1. 動画の `generate_h3` で、例えば `steps=4`、`stop_after_step=3` を指定します。このジョブは映像と音声の中間データを非公開で保存して完了します。MP4 は再開後に取得できます。
2. 必要に応じて[外部で拡大して戻します](../guides/comfyui-split.md#手動-selflift-で外部の拡大処理を使う)。この操作を省くと保存時の解像度で再開します。
3. `get_job_workflow` で元の引数を取得し、`stop_after_step` とサイズ指定を外します。新しい `request_id`、元の `prompt_id` を示す `resume_from`、停止位置と同じ `resume_step=3` を付けます。外部の拡大結果を使う場合は `resume_lifted=true` を加えます。シードが `-1` のときは保存時のシードを使います。

手動の途中保存・再開では別の編集元や ControlNet は使えません。モデル、フレーム数、音声モード、サンプラーとステップ配分は保存時に合わせます。

## 動画をアップスケールする

「さっき H3 で作った動画を、音声を保って2倍にして」と依頼できます。H3 の出力は `upscale_video` に元ジョブの `source_prompt_id` を渡します。出力が複数あれば `list_outputs` の対象行の `index` を `output_index` に指定します（既定は 0）。手元の動画は `upload_media` で保存し、返った入力名を `filename` に渡します。

4倍にするには「RelayVSR X4 で4倍にして」と指定します。`upscale_video` に `model="relayvsr"` と `scale=4` を渡します。倍率を省略すると2倍です。既定の `flashvsr` は2倍専用です。ダッシュボードでは「素材・出力」で入力動画またはジョブの出力動画を選び、「アップスケールモデル」を選んで「2倍に拡大」または「4倍に拡大」を押します。

FlashVSR+ Turbo と RelayVSR X2/X4 はどちらも L40S で実行し、元の画角と各フレームの表示時刻を保って指定倍率の MP4 を作成します。音声トラックは原本からコピーし、MP4 に格納できないコーデックは可逆の ALAC に変換します。無音の入力は無音のままです。受付の再試行は同じ `request_id`・入力・モデル・倍率を使います。別のモデルや倍率で比較するときは新しい `request_id` を指定します。返された `prompt_id` で `get_job_progress`、`cancel_job`、`get_video` を利用できます。

RTX PRO 6000 の時点で受け付けた RelayVSR X2 のジョブも、同じリクエストを再送すると元の受付票が返ります。移行時にキューで待機中だったジョブは L40S で実行されます。

SeedVR2 で作成済みの動画は、履歴の保存期間内であれば元の `prompt_id` で取得できます。廃止時に未実行だったジョブを処理するには、`model` に `relayvsr` または `flashvsr` を指定し、新しい `request_id` で送信してください。

## 外部サービスを使うときの承認

生成には Modal の通常の実行料金がかかります。さらに Comfy Cloud や外部 API にプロンプト・歌詞・素材を送るワークフローでは、本人が送信内容と課金先を確認して承認します。同じ「MiniMax Music 3」で曲を作る場合でも、Split app 内でモデルを動かす方法と、Comfy Cloud に送信する方法があります。

1. チャットに確認用リンクが返ります。この時点ではジョブは実行されません。リンクの有効期限は15分です。
2. 自分のブラウザでリンクを開いてログインします。ノードごとに、送信先、課金先、プロンプト・歌詞・モデルなどの入力を確認してください。画像・音声・動画を渡す場合は、送信に使う元の素材もその場で確認できます。最終料金は事前には確定しません。
3. **「この1件を承認して実行」**を押すと、その内容で1件だけキューに入り、ページにジョブ ID が出ます。「送信しない」を押すか期限が切れれば実行しません。

Comfy の Partner Node 経由で Gemini・OpenAI・OpenRouter を呼ぶ場合、引き落とし先は **Comfy のクレジット**です。対応する直接接続ノードで Gemini や OpenRouter を使う場合は、それぞれの API アカウントに課金されます。MCP の OAuth ログインでは外部送信を承認したことになりません。

送信先や送信内容を判断できない場合は、実行前に理由が返ります。たとえば、先に生成する画像を外部に送る場合は、まず Split app 内の生成を終え、「この出力を次のワークフローの入力素材にして」と依頼してから外部サービスに渡してください。承認は確認したワークフローと素材にだけ有効です。内容を変えた場合は改めて承認します。

## 手元のファイルを送る

Claude Code や Codex では、このリポジトリのルートで次のヘルパーを使います。プロジェクト指定の Node.js で依存パッケージを準備し、送りたいファイルだけを引数に渡してください。

```bash
npm ci --prefix mcp --ignore-scripts
node mcp/upload.mjs "https://<SPLIT_PUBLIC_HOST>/mcp" photo.png sound.wav clip.mp4
```

端末に表示された URL でログインすると、ファイルごとに ComfyUI で使える名前が返ります。その名前をチャットで伝え、「この素材をワークフローの入力にして」と依頼してください。チャットに Base64 を貼る必要はありません。中断した場合は同じファイルでコマンドを再実行してください。途中まで送った素材は入力候補に現れません。

1ファイルの上限は **256 MiB** です。画像は PNG・JPEG・WebP、音源は WAV・FLAC・MP3・M4A・Ogg/Opus、動画は MP4・MOV・WebM・MKV を入力に使えます。

## 生成中・生成後にできること

別のチャットやクライアントからでも、同じジョブ ID を伝えて結果を確認できます。

| 依頼の例 | 確認できること・操作の結果 |
| --- | --- |
| 「このジョブはいまどのノード？ 何ステップ目？」 | 実行中のノードと、そのノードが通知した進捗。全体の完了率ではありません。 |
| 「このジョブに何秒かかった？」 | 生成の実行時間、待機を含む経過時間、準備・保存を含む CPU/GPU 実行ワーカーの処理時間。記録がない値は分かりません。 |
| 「このジョブが失敗した理由を調べて」 | 失敗したノードやエラーの詳細。 |
| 「このジョブだけ止めて、停止したかも確認して」 | 指定した1件の取消。実行中は停止要求の受付後に、停止したかを再確認します。完了済みの出力は残ります。 |
| 「待機中のジョブを一覧にして」 | 生成待ちのジョブ。 |
| 「保存されているモデルを一覧にして」 | 保存ファイルの名前・サイズ・更新日時。 |
| 「ComfyUI のモデル選択欄に出る LoRA を確認して」 | ComfyUI が認識している選択肢。保存一覧とは異なり、実際に生成できるかを試す操作でもありません。 |

8 MiB 以下の画像は、サイトにログインし直さずにチャット内で表示できます。画像や 3D モデルを読み込んだ後は、共有リンクがなくても「ファイルを保存」で手元に残せます。

8 MiB を超える画像やビューアーで表示できない 3D モデルは、閲覧・保存リンクがあればそこから開けます。共有リンクの発行に失敗すると、8 MiB を超える画像はファイル情報だけが返ります。リンクがなく、原本が必要な場合は「原本を開く（Modal）」を選んでください。画面を表示できないときは、チャットで「この作品の原本を開いて」と頼めます。原本の閲覧にはサイトへのログインが必要です。

### 曲を再生・保存する

「このジョブの曲を再生して」と頼みます。MP3・WAV・FLAC・Ogg・Opusを接続済みMCPの認証で取得するため、サイト側のログインが切れていても再生できます。ChatGPTでは、曲名が表示されたら「再生」を押します。一時停止と再生位置の変更もできます。4 MiB を超え 64 MiB 以下の曲は、先に「音声を読み込む」を押してください。

チャット内再生の上限は元ファイル 64 MiB・10 分・展開後の音声 128 MiB です。圧縮ファイルでも展開量を再生前に確認します。読み込みが完了した曲は「ファイルを保存」で手元に残せます。再生できない場合は、再生リンクがあればそこから開けます。

64 MiB を超える音声などで共有リンクを作成できなくても、曲を生成し直す必要はありません。CLI では本人用コピーを[分割取得](tools.md#任意の外部配信が有効な場合)できます。原本が必要な場合は「原本を開く（Modal）」を選んでください。画面が表示されないときは、チャットで「この曲の原本を開いて」と頼めます。

複数の出力があれば、「2曲目を再生して」「別の動画を見せて」のように指定できます。

### 動画を再生・保存する

「このジョブの動画を再生して」と頼み、読み込み後にチャット内プレイヤーの再生ボタンを押します。最大128 MiBのMP4は接続済みMCPの認証で取得するため、サイト側のログインが切れていても再生できます。

Media の準備中や一時的な障害の場合は、案内された時間を待って「再取得」を押します。古いチャットで配信元を確認できない場合は、同じジョブの動画をもう一度チャットから開きます。

転送上限を超えた動画や原本が必要な場合は「原本を開く（Modal）」を選びます。原本の取得では Modal の CPU が起動する場合があります。128 MiB 超や分割取得に対応しない原本を直接再生するには、ブラウザでのログインが必要です。「動画に赤入れ」も編集のため原本を読み込みます。

## 保存したワークフローや出力をもう一度使う

ワークフローは「このワークフローで動画の長さを決めているノードを探して」「構成を図にして」のように調べられます。変更を残す場合は、「変更したワークフローを新しい名前で保存して」と依頼してください。ComfyUI の画面で開くための JSON が必要なら、その用途も伝えてください。

通常は「生成して」と頼めば、CPU対応済みのAPIと軽い読み込み・保存・プレビューだけの場合はCPUへ送ります。ローカル生成やCPU対応未登録のノードが含まれる場合はGPUを使います。現時点のAPIノードは実呼び出し未確認のためCPU対応未登録です。「料金優先で」は `gpu: "auto"`、「速度優先で」「Kleinを最速で」は `gpu: "auto-speed"` を指定します。速度優先のローカル推論はRTX PRO 6000を使います。API・軽い入出力だけで承認待ちがない場合は、CPU対応済みでも起動中GPUを再利用します。起動中GPUがなければCPU対応済みはCPU、CPU未登録の既知API・軽い入出力はL4です。外部APIの承認待ちがある場合はGPUの稼働状態を使わず、CPU対応済みならCPU、それ以外の既知API・軽い入出力だけならL4へ固定します。

「今回はL40Sで生成して」のようなGPU指定もできますが、CPU自動実行の対象ならCPUを優先します。「CPUで試して」と明示した場合は `gpu: "CPU"` を指定でき、CPU対応未登録でもCPUで試します。失敗時にGPUで再実行したり、対応済みとして自動登録したりはしません。MCP未対応ノードの拒否と外部APIの承認は維持されます。

受付結果・進捗・承認画面にはCPU/GPUの実行先と理由を表示します。承認待ちや受付結果の再取得では、最初に決めた実行先を維持します。

過去の生成をやり直すには、「このジョブに使ったワークフローを取得して、設定を変えて新しく1回生成して」と頼みます。新しい生成には新しい `request_id` を使います。

元の出力を次の生成に渡す場合は、「このジョブの出力を入力素材にして」と依頼してください。ダウンロードして送り直す必要はありません。入力素材の検索や、画像の寸法・音声や動画の再生時間の確認もできます。

## 利用料金と起動待ち

接続やツール一覧の取得だけでは Modal は起動しません。素材の保存やワークフローの編集・解析には CPU を使います。生成もCPU自動実行の対象または明示CPU試行ならCPU実行ワーカー、それ以外はGPUを使います。保存済みの結果を取得し直す場合は CPU で読み出し、GPU を新たに起動しません。CPU の利用中も料金が発生します。

通常の分離モードでは、ほかに利用がなければ処理後に CPU・GPU が自動停止します。次の操作で起動待ちが発生する場合があります。GPU を常時起動する設定の場合は、生成していない間も稼働します。停止中も保存データのストレージ料金は発生します。

## 困ったとき

- **ComfyUI が起動中**：ノード照会やワークフロー投入で `status` が `starting`、`service` が `comfyui` の場合、操作はまだ実行されていません。チャットでは少し待って同じ操作を頼んでください。制作画面からの操作は自動で1回再試行します。ツールを直接呼ぶ場合は `retry_after_seconds` 秒後に、`request_id` を含めて同じ引数で再試行してください。
- **CPU が起動中**：少し待って同じ操作を再試行してください。「初期化失敗」や実行モードの競合なら、再投入せず管理者に設定を確認してください。
- **ツールが見当たらない**：ChatGPT の接続設定で「ツールを更新」、Antigravity App では MCP Servers の ⋮ から Restart、CLI では新しいセッションで接続し直してください。
- **Web 添付が保存できない**：応答に保存済みのファイル名があるか確認してください。配信元が拒否された場合は管理者に確認してください。署名付き URL をチャットやログに貼る必要はありません。
- **必要なノードやモデルがない**：管理者に追加を依頼してください。追加・更新の手順は[MCP の設定・運用](setup.md#カスタムノードとモデルの管理)にあります。

ツールを直接呼ぶ場合の引数や戻り値は、開発者向けの[ツールリファレンス](tools.md)を参照してください。
