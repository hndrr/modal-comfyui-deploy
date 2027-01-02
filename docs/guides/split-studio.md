# MCP の制作画面と Studio REST API

H3 による動画・画像生成、stable-diffusion.cpp による画像生成と編集、audio.cpp による作曲、FlashVSR+ Turbo・RelayVSR X2/X4 による動画拡大を Modal Split の専用 GPU ワーカーで実行します。

- チャットから使う場合は [MCP の制作画面](#mcp-の制作画面で使う) を開きます。
- 外部の Studio や機械クライアントは [REST API](#rest-api) を使います。Split の Worker にブラウザ版は同梱していません。

## 前提

[管理手順](../mcp/setup.md) に従い、Worker の secret に `SPLIT_REMOTE_MCP` を登録します。REST API は `split_hostname` のホストで受け付けます。ブラウザの利用者は `owner_email` と一致する所有者に限ります。サーバーを更新する際は [Split の手順](comfyui-split.md) に沿って Modal 側の専用ワーカーとゲートウェイを先に反映し、その後に Worker を更新します。

## 旧ブラウザ版からの移行

Split ホストの旧 `/studio`、`/studio/app.js`、`/studio/app.css` は所有者にも 404 を返します。`/studio/api/v1/` は引き続き使えます。生成済みの作品や保存済みプロジェクトはサーバーに残ります。旧ホストでブラウザにだけ保存した履歴やお気に入りは別ホストには引き継がれません。

ブラウザ版を別ホストで使う場合は、旧画面を停止する前に独立した Studio を配信し、所有者として作品一覧の取得とプロジェクトの保存を確認してください。

### 別ホストの Studio から API を呼ぶ

Studio ホストと Split ホストを同じブラウザ用 [Cloudflare Access アプリ](../operations/cloudflare-access.md) で保護し、Studio Worker に Split Worker への Service Binding を設定します。Studio Worker が検証するアプリの AUD と所有者のメールアドレスは、Split 側の `POLICY_AUD` と `SPLIT_REMOTE_MCP` の `owner_email` にそれぞれ合わせます。

1. ブラウザは Studio の画面と同じオリジンの `/studio/api/v1/` を呼びます。
2. Studio Worker は Access の JWT を検証し、利用者が所有者であることを確認します。アップロードを含む POST・PUT は、`Origin` が Studio のオリジンと一致する場合だけ受け付けます。
3. Studio Worker は検証済みの JWT を `Cf-Access-Jwt-Assertion` ヘッダーに入れ、Service Binding 経由で Split ホストの同じパスに中継します。POST・PUT の `Origin` は中継時に Split のオリジンに付け替えます。
4. Split Worker は JWT と所有者を再検証し、POST・PUT では `Origin` が Split のオリジンと一致することも確認します。

## MCP の制作画面で使う

チャットで「制作画面を開いて」と頼み、「生成」タブを開きます。H3、画像生成・編集、音楽、拡大の各フォームから生成を依頼できます。投入したジョブは「ジョブ」タブで確認できます。

- H3 のモデルとプリセットを選び、プロンプトを入力します。FL2VA では最初と最後のフレーム、Ref2VA では参照素材が先に表示されます。「設定」で解像度や長さ、音声を指定できます。
- 作曲には下記のモデルが必要です。曲の設定でモデルと曲調を選び、必要に応じて歌詞を入力します。
- 動画を拡大するには、入力素材かジョブの出力を指定して、拡大モデルと倍率を選びます。

### 画像生成と編集

[重みを準備](comfyui-split.md#krea-2-turbo-と-flux3-image-klein-を準備する)し、「画像生成・編集」でモデルと用途を選びます。MCP の `generate_sdcpp` と REST の `POST /jobs/sdcpp` は共通の引数を使います。どちらも1件につき PNG を1枚保存します。

| モデル | 用途と `mode` | 入力画像 `refs` |
| --- | --- | --- |
| 両方 | テキストから生成 `txt2img`（既定） | なし |
| `krea2_turbo` | 画風を参照 `style_reference` | 1〜2枚。Style Reference を自動適用 |
| `krea2_turbo` | 人物を編集 `identity_edit` | 人物1枚、または背景・人物の順で2枚。Identity Edit v1.1 と画像マーカーを自動適用 |
| `flux3_klein` | 画像を編集・合成 `edit` | 1〜10枚。1枚目が編集の基準 |

- `prompt` は1〜4096文字。人物編集でも文章だけを書きます。`refs` にはアップロード済みの PNG、JPEG、WebP の静止画の入力名を渡します。
- `width` と `height` は両方を指定し、各辺を256〜2048の16の倍数にします。省略時は1024角です。FLUX の編集では1枚目の大きさを基に、長辺を最大2048、短辺を最低256に収め、16単位に丸めます。
- `steps` は1〜100で、Krea は8、FLUX は16が既定です。`seed` は0〜4294967295、省略または `-1` ならランダムです。
- `loras` は保存済みの追加 LoRA を4件まで指定できます。`name` は `loras/` からの相対名、`strength` は −4〜4（既定1）です。自動適用分を重ねて指定せず、利用するモデルと互換性のあるものを選んでください。
- `gpu` の既定は `L40S` です。大きな画像や複数参照には `RTX-PRO-6000` も選べます。自動切り替えはありません。

次は背景と人物を合成するリクエストの例です。ファイル名は実際の入力名と保存名に置き換えます。

```json
{
  "request_id": "portrait-001",
  "model": "krea2_turbo",
  "mode": "identity_edit",
  "prompt": "Show this person reading a book in the park.",
  "refs": ["park.png", "portrait.jpg"],
  "loras": [{"name": "ink.safetensors", "strength": 0.7}]
}
```

### 作曲に使うモデル

[audio.cpp v0.9.9](https://github.com/0xShug0/audio.cpp/tree/488cdc6f4b2e16ce01f000c5d93e717e70c0ff76) の CUDA 版 CLI を使用します。利用するモデルの配布条件とライセンスを確認し、モデル Volume の `audio.cpp/` に [music.py](../../comfy_split/music.py) の `PACKAGES` に対応するファイルを配置します。YuE2 はディレクトリの中に `YUE_FILES` の全ファイルが必要です。CPU で不足と空ファイルを検出すると、受付前に理由を返します。自動ダウンロードは行いません。

| モデル | 引数 | 用途 |
| --- | --- | --- |
| [ACE Music](https://acemusic.ai) V1 Flash | `ace_music` | 「歌あり」は歌詞が必須。「インスト」は歌詞なしで生成。MCP でも歌詞を省略するとインストになります。[ライセンス](https://huggingface.co/ACE-Music/ACE-Music-V1-Flash/blob/main/LICENSE)を確認 |
| ACE-Step 1.5 XL Turbo | `ace_step` | 歌詞・言語に加えて BPM、キー、拍子を指定可能 |
| YuE2 3B | `yue2` | 曲調と歌詞が必須。秒数を生成トークン数の上限に変換 |
| Stable Audio 3 Medium | `stable_audio` | 英語で曲調を指定するインスト向け |

初期値は ACE Music、30秒、1曲、L4 です。L40S は手動指定時のみ使います。自動で別の GPU に切り替えたり、失敗した曲を自動生成し直したりしません。モデルが指定 GPU に収まるか、実際にかかる時間や費用は構成ごとに確認が必要です。

#### 外部設定と既存の重みを使う場合

ACE Music と ACE-Step XL は設定を分離した GGUF、Stable Audio 3 Medium は既存の SafeTensors を利用できます。単一 GGUF があればそちらを優先します。手動で配置する場合の必要ファイルは `comfy_split/music.py` の `DIRECTORY_FILES` を参照してください。

配置用のコマンドは選んだモデルだけを処理します。事前に対象の Modal プロファイル、配布元の利用条件、保存容量を確認してください。GPU は使いません。準備用の CPU とモデル Volume の料金が発生する場合があります。

```sh
scripts/modal.sh run -m scripts.prepare_music --model ace_music
scripts/modal.sh run -m scripts.prepare_music --model ace_step \
  --checkpoint '<XL Turbo DiT の相対パス>' \
  --encoder '<Qwen3 Embedding 0.6B の相対パス>' \
  --planner '<5Hz LM 1.7B の相対パス>' \
  --vae '<ACE-Step 1.5 VAE の相対パス>'
scripts/modal.sh run -m scripts.prepare_music --model stable_audio \
  --checkpoint '<モデルVolume内のMediumチェックポイント相対パス>' \
  --encoder '<同じVolume内のT5Gemmaエンコーダー相対パス>'
```

ACE-Step XL は ComfyUI 向けの BF16 SafeTensors 4点を読み取り、audio.cpp の Q8 DiT 形式に変換します。変換には [XL Turbo の配布パッケージ](https://huggingface.co/CaptainArni/audio.cpp-gguf/tree/ac4d11eda6855ddedb16e42632e1a9376bfcfa81/ACE-Step1.5-GGUF/xl-turbo-q8dit) の設定・テンソル配置・無音データだけを取得します。DiT の対象行列は Q8_0、言語モデル・テキストエンコーダー・VAE は BF16 です。元の重みは変更せず、検査に合格したファイル一式を `audio.cpp/ace_step/` に保存します。別途約 10 GiB の空き容量が必要です。既存のパッケージは上書きしません。

- ACE Music は配布元のリビジョンと SHA-256 を確認し、GGUF に埋め込まれた設定・トークナイザーを外に出します。テンソル本体は再量子化しません。分離後の GGUF とテンプレートの検査に合格した場合のみ配置します。
- Stable Audio は指定した2つの重みを検査し、同じ Volume 内の相対リンクで参照します。配布元からハッシュを固定した先頭部分だけを取得し、設定とトークナイザーを展開します。元の重みは移動・削除しないでください。
- 既存のパッケージには上書きしません。CPU で必要ファイルが見つからない場合や、リンク先がモデル Volume の外にある場合は生成を受け付けません。

### 音源をパートに分ける

Studioの所有者または登録済みサービストークンから `POST /jobs/stems` を呼びます。作曲と同じ専用GPUを使い、`gpu` は `L4`（既定）または `L40S` です。分離結果はパートごとのステレオWAVです。

| `model` | `outputs` の `part`（左から `index` が0、1、…） |
| --- | --- |
| `bs_roformer`（既定） | vocals、instrumental |
| `htdemucs` | vocals、drums、bass、other |
| `htdemucs_6stems` | vocals、drums、bass、other、guitar、piano |

[配布元](https://huggingface.co/audio-cpp/audio.cpp-gguf)の利用条件を確認し、使うモデルだけを事前に準備します。CPUで固定版のQ8重みのSHA-256とスキャン結果を確認し、モデルVolumeに保存します。実行時の自動ダウンロードはありません。

```sh
scripts/modal.sh run -m scripts.prepare_music --model bs_roformer
scripts/modal.sh run -m scripts.prepare_music --model htdemucs
scripts/modal.sh run -m scripts.prepare_music --model htdemucs_6stems
```

Split、保存済みメディアの配信用CPU（利用時）、Workerの順に反映します。アップロードした音源を分ける場合は次のように指定します。

```json
{"request_id":"stems-001","filename":"<アップロードで返された音声名>","model":"bs_roformer"}
```

生成済みの曲を使う場合は完了したジョブのIDと音声の出力番号を指定します。出力番号の既定は0です。

```json
{"request_id":"stems-002","source_prompt_id":"<生成ジョブのUUID>","output_index":0,"model":"htdemucs"}
```

WAV、MP3、FLAC、M4A、Ogg、OpusをCPUで44.1 kHz・16ビットのステレオWAVに変換します。入力と変換後の上限はそれぞれ256 MiBです。重みがない場合や音源を変換できない場合は、GPUを起動する前に409を返します。変換用のWAVは既存の一時ファイル清掃の対象です。

`GET /jobs/<prompt_id>` で進捗を確認し、完了後は各 `outputs` の `url` から試聴できます。全パートの開始位置と尺を原曲に合わせて聴き比べてください。中止は `POST /jobs/<prompt_id>/cancel`、所有者の履歴は `GET /library?kind=audio` で確認できます。通信が切れた場合は同じ本文を再送し、中止・失敗後に新しく実行する場合は別の `request_id` を使います。

## H3 の参照素材

Tela v0.5.20 以降では、動画の参照素材を選んで「設定」を開くと、画像・動画ごとに使い方を選べます。「プロンプトの解釈のみ」を選んだ画像はフレームに固定できません。この設定の動画を参照しながら音声を固定するには、別の音声ファイルを追加してください。Viggle Remake では「プロンプトの解釈のみ」は選べません。

参照画像のサイズは既定で「出力に合わせる」です。「短辺を最大 2048 px にする」を選ぶと、元の画像を拡大せず、短辺が 2048 px を超える場合だけ縮小します。

## H3 の動画延長と音声生成

Tela v0.5.21 以降では「動画の使い方」を選べます。画像と Viggle Remake では表示されません。

- 「動画を延長」では素材ごとに冒頭から使う長さ、完成動画内の開始フレーム、音声の引き継ぎを指定します。「固定」はその区間を残し、「緩く参照」は素材を手がかりに生成します。「設定」の長さは完成動画の全長です。
- 「映像を残して音声を生成」では、元の映像を全編残します。素材の長さを調べて生成可能な最長の音声を選びます。生成区間の後ろは無音になります。
- 画像や動画の生成を調整するには「設定」の「Guidance と SLG」を開きます。Guidance を使うときは「詳細設定」の CFG を1より大きくします。SLG は層番号をカンマで区切って入力すると強さや適用範囲を選べます。

[フレーム数の条件とリクエスト例](../mcp/usage.md#h3-で動画を延長する)

## H3 の生成制御と高解像度生成

Tela v0.5.20 以降で、MCP の制作画面の「設定」から使えます。[追加モデルを準備](comfyui-split.md#h3-の追加モデルを用意する)してから、モデル一覧かファイル名で指定します。

- 「生成制御」では動画に ControlNet と制御画像・動画を設定し、強さと適用範囲を調整します。Spark のブロック順も切り替えられます。Steering Vector は画像と動画に使えます。
- 「高解像度生成」で 3D-Conv の拡大のみ、SelfLift の自動2段階生成、拡大後の再生成を選びます。自動生成は「拡大前」と「拡大後」にステップ数を入力します。
- 手動の場合は「途中で保存」を選び、最終ステップより前の停止位置を指定します。再開時は「途中から再開」を選び、元ジョブの `prompt_id` と停止位置を指定します。[外部で拡大して戻した場合](comfyui-split.md#手動-selflift-で外部の拡大処理を使う)は「外部で拡大して戻したデータを使う」を選んで生成します。

## H3 の Spectral Tracing と量子化

Tela v0.5.23 以降では「設定」の「Spectral Tracing」で、生成中に解像度を上げるタイミングを選べます。既定は「オフ」です。「自動・詳細設定」で開始倍率としきい値を調整できます。「手動」ではステップ 0 から始め、「段階を追加」で切り替えるステップと倍率または幅・高さ（px）を指定します。出力を画素数（MP）で指定するときは倍率を使います。[指定例と併用できない設定](../mcp/usage.md#spectral-tracing-で生成中の解像度を変える)

Tela v0.5.24 以降では、自動・手動のどちらでも「参照素材も縮小して高速化（speed）」を選べます。参照画像やガイド動画が処理全体に占める割合が大きいときに、序盤の生成時間を短縮できます。

「詳細設定」でテキストの量子化と動画の復号方式を選べます。テキストの `w4a16` と動画の復号の `fp16` はどちらも Tela v0.5.22 以降で使えます。この版から `int4` は `w4a8` と同じです。従来の方式を使うには、v0.5.21 以前では `int4`、v0.5.22 以降では `w4a16` を選びます。

## H3 の音声区間とサンプラー

Tela v0.5.20 以降では、MCP の制作画面で次の設定を使えます。

- 参照音声の一部を残すには、参照素材に音声ファイルまたは音声付き動画を選び、「音声」で「指定区間だけ音声を固定」を選択します。たとえば開始を `0.4` 秒、終了を `2.8` 秒にすると、その前後の音を生成します。全区間を残すには「参照素材の音声を使う」に戻します。
- 「詳細設定」の「サンプラー」で `res_2s` を選ぶと、分割した動画の重なりを平均できます。各ステップで原則2回計算し、tea・taylor キャッシュは自動で無効になります。

## REST API

機械クライアントのベース URL は `https://<SPLIT_PUBLIC_HOST>/studio/api/v1` です。[別ホストの Studio](#別ホストの-studio-から-api-を呼ぶ) では、Studio ホストの `/studio/api/v1` を起点にします。

本文と応答は JSON です。ただし、アップロードのパート（`PUT /uploads/...` の本文）と出力ファイル（`GET /jobs/<prompt_id>/outputs/<index>` の応答）はバイナリです。

| メソッドとパス | 内容 |
| --- | --- |
| `POST /prompt/enhance` | Workers AI で H3 用のプロンプトを強化する。本文の `prompt` は4,000文字まで。画像の場合は `mode` に `image` を指定 |
| `POST /jobs/ideogram` | Ideogram 4.6 dev で画像を生成・編集する。本文は `generate_ideogram` の引数（`request_id` を含む） |
| `POST /jobs/magi2` | MAGI-2 482B で音声付き動画を生成する。本文は `generate_magi2` の引数（`request_id` を含む） |
| `POST /jobs/h3` | H3 を生成する。本文は `generate_h3` の引数（`request_id` を含む） |
| `POST /jobs/sdcpp` | [画像生成と編集](#画像生成と編集)。本文は `generate_sdcpp` の引数（`request_id` を含む） |
| `GET /models/loras?offset=0` | 保存済み LoRA の候補。続きは `next_offset` を `offset` に渡す |
| `POST /jobs/music` | 音楽を生成する。本文は `generate_music` の引数。例は `{"request_id":"song-001","model":"ace_music","prompt":"Slow piano","duration":30}` |
| `POST /jobs/transcription` | [日本語を文字に起こす](voice.md)。本文は `transcribe_speech` の引数 |
| `GET /voice-capabilities` | 参照音声を省略できる場合は `speech_without_reference` が `true`。CPU の話者ファイルを受け付ける場合は `speech_voice_gguf` が `true`。WAV から話者ファイルを作成できる場合は `speech_create_gguf` が `true`。旧版で情報を取得できない場合は参照 WAV が必要 |
| `POST /jobs/speaker` | [PCM WAV から話者ファイルを作る](voice.md#wav-から話者ファイルを作る)。`request_id` と `voice_ref` を指定し、完了後の `speaker_file` を CPU 合成で使う |
| `POST /jobs/speech` | [日本語を合成する](voice.md)。本文は `synthesize_speech` の引数 |
| `POST /jobs/voice-conversion` | [録音の声質を変える](voice.md)。本文は `convert_voice` の引数 |
| `POST /jobs/stems` | [音源をパートに分ける](#音源をパートに分ける)。入力素材または完了したジョブの音声を指定 |
| `GET /library?kind=&offset=&limit=` | 所有者専用。作品一覧。種類は空欄、`audio`、`video`、`image`、`visual`（動画と画像）、`upscale`。既定32件、最大64件。次ページは `next_offset` を指定 |
| `GET /library/<prompt_id>/<index>` | 所有者専用。保存された作品のファイルを取得 |
| `GET /projects`、`GET /projects/<uuid>` | 所有者専用。一覧の応答には `items` と `capabilities.timeline_mv` を含む。詳細では保存したタイムラインを返す |
| `PUT /projects/<uuid>` | 所有者専用。[プロジェクト形式](../../worker/src/studio-project.ts) の `name` と `timeline` を保存。本文は256 KiBまで |
| `GET /sources?filename=<入力名>` | 所有者専用。保存した入力素材を取得。`SPLIT_MEDIA_ORIGIN` 設定時は[配信用 CPU](../mcp/setup.md#保存済みメディア配信用-cpumediaappの設定)で読み、ComfyUI を起動しない |
| `POST /jobs/upscale` | 動画をアップスケールする。本文は `upscale_video` の引数 |
| `GET /jobs?ids=<id>,<id>` | 指定したジョブ（最大64件）と実行中のジョブの状態 |
| `GET /jobs/<prompt_id>` | 1件の進捗。文字起こしは完了時に `transcript` が入る。ほかの生成が完了していれば `outputs` に出力の一覧と取得用の `url` が入る。一覧を取得できなかったときは `outputs` が `null` になり、`outputs_error` に理由が入る |
| `POST /jobs/<prompt_id>/cancel` | ジョブを中止する。対象は `generate_h3`・`generate_magi2`・`generate_ideogram`・`generate_sdcpp`・`generate_music`・`transcribe_speech`・`synthesize_speech`・`convert_voice`・`separate_stems`・`upscale_video` のジョブだけで、ほかのジョブは 403 になる |
| `GET /jobs/<prompt_id>/outputs/<index>` | 出力ファイル本体。`Range` に対応 |
| `GET /inputs/inspect?filename=` | 入力動画を検査する。取得できれば映像の秒数 `video_duration_seconds` と24 fps 換算のフレーム数 `video_frames_24` を返す |
| `GET /inputs/scenes` | 所有者専用。カット点を解析できる環境では `{"enabled":true}` を返す |
| `POST /inputs/scenes` | 所有者専用。アップロード済み動画の映像をCPUで解析する |
| `GET /inputs?kind=&query=&offset=&limit=` | 入力素材の一覧。`kind` は `image`・`audio`・`video`・`speech`（WAV と `.voice.gguf`）、`limit` は1〜100。続きは `next_offset` を `offset` に渡す |
| `POST /uploads/<upload_id>?name=<ファイル名>` | アップロードの開始・再開。`next_offset` を返す |
| `PUT /uploads/<upload_id>?offset=<n>` | 本文に 8 MiB 以下の1パートを送る |
| `POST /uploads/<upload_id>?total=<バイト数>` | アップロードを完了する。`filename` が `refs` などに渡す入力名 |

- プロンプト強化では、次の呼び出しの予約分を含む推定使用量が1日 10,000 Neurons を超える場合、モデルを呼ぶ前に 429 を返します。同一アカウントの他の用途による消費分はこの推定に含みません。[Workers AI の料金](https://developers.cloudflare.com/workers-ai/platform/pricing/) も確認してください。
- `upload_id` は、クライアントが決める64桁の小文字の16進数（`0-9a-f`）です。大文字を含むと 404 になります。上限は1ファイル 256 MiB です。
  - 内容が同じで名前が異なるファイルに同じ ID を使うと、2件目の開始時に 409 が返ります。ファイルの内容と名前の両方から ID を作ることを推奨します。
  - 例えば、ファイル内容の SHA-256（32バイト）に UTF-8 で符号化したファイル名を連結し、そのバイト列の SHA-256 を小文字の16進数で表します。
- 引数の意味と制約は [MCP ツールリファレンス](../mcp/tools.md) の `generate_h3`・`generate_magi2`・`generate_ideogram`・`generate_sdcpp`・`generate_music`・`transcribe_speech`・`synthesize_speech`・`convert_voice`・`upscale_video` と同じです。検証は Modal 側で一度だけ行い、不正な値は 409 と理由で返ります。
- `POST /jobs/magi2` の参照画像・動画とラベルなどは[合計16,384トークンまで](magi2.md#参照画像と動画の上限)です。4032×3024の写真2枚は超過するため、縮小するか枚数を減らしてください。開始画像は別枠です。受付で超過が確定すると、ジョブ登録前に 409 と素材名・対処方法を返します。動画のフレーム数やラベルの長さによっては実行時に超過する場合もあります。
- `request_id` は英数字・`_`・`-` の1〜96文字で、新しい依頼ごとに一意な値にします。再試行では同じ `request_id` と同じ内容を送ります。内容を変えて同じ `request_id` を送ると 409 になります。
- 応答のステータスは次のとおりです。
  - 400: Worker が受け付けない形式。`request_id` や一覧の条件が不正な場合など
  - 409: Modal の検証で拒否された内容。H3 の `frames` が不正な場合や、同じ `request_id` で内容が違う場合など。理由は `error` に入ります
  - 404: ジョブや出力、ファイルが見つからない場合
  - 503（`Retry-After: 2`）: split の CPU が起動中か、保存先が一時的に使えない場合。数秒待って同じ内容を送り直します

### `timeline.clips[].swap` の形式

`swap` は `clip.track` が `"video"` のときに指定できる任意のオブジェクトです。`original`（動画ID）、`delta`（秒数）、`target`（文字列 `"character"`・`"background"`・`"lip"` のいずれか）が必須です。

`swap.target` が `"lip"` の場合に限り、任意のオブジェクト `base` を保存できます。`base` には `source`（動画ID）、`delta`（秒数）、`target`（文字列 `"character"` または `"background"`）が必要です。

`swap` がある場合、`clip.source`、`swap.original`、指定した `base.source` はそれぞれ1〜160文字の文字列で、`timeline.sources` 内の異なる動画を参照します。`swap.delta` と `base.delta` はいずれも −86400 以上 86400 以下の数値です。

`swap.original` の参照先での開始位置は `clip.offset + swap.delta` 秒、`base.source` の参照先では `clip.offset + swap.delta - base.delta` 秒です。

### MVプロジェクトを保存する

最初に `GET /projects` で `capabilities.timeline_mv === true` を確認します。未対応の保存先ではMV情報が失われるため、MVを送信せず端末に残してください。従来のプロジェクトはそのまま読み書きできます。

任意の `timeline.mv` には対象音源のID `song`、使用区間 `from`・`to`、曲構成 `sections`、歌詞 `lyrics`、ショット `shots`、画風 `style`、共通画像 `common`、画像の役割 `roles`、ノード座標 `positions` を指定します。時刻は原曲先頭からの秒数です。各レーンでは区間を昇順に並べ、使用区間の外側も保持できます。

素材は `timeline.sources` のIDで参照します。ショットの `refs` は画像、`takes` は画像または動画で、採用した `take` はその候補に含めます。座標のキーは `timeline` または画像・動画のIDです。メディア本体や署名付きURLは含めません。参照や区間が不正な場合は400、サイズ超過は413を返し、前回の保存内容を維持します。

### 例

次の例は、サービストークンで H3 の動画を1本生成し、完了後に出力を保存します。

```bash
API="https://<SPLIT_PUBLIC_HOST>/studio/api/v1"
AUTH=(-H "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID" -H "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET")
curl -sS "${AUTH[@]}" -H "Content-Type: application/json" "$API/jobs/h3" \
  -d '{"request_id":"cat-001","mode":"fl2va","preset":"fl2va_turbo8","prompt":"A cat walking on the beach","frames":73}'
# 返った prompt_id で進捗を確認する
curl -sS "${AUTH[@]}" "$API/jobs/<prompt_id>"
# status が completed になったら出力を保存する
curl -sS "${AUTH[@]}" -o out.mp4 "$API/jobs/<prompt_id>/outputs/0"
```

### 参考動画のカット検出

動画を送る前に `GET /inputs/scenes` を呼び、`enabled` が true のときだけ通常のアップロードを行います。利用者が解析を依頼したときに、完了応答のファイル名と新しいUUIDを `POST /inputs/scenes` に送ります。

```json
{"filename":"<アップロードで返された動画名>","request_id":"<UUID>"}
```

MP4、MOV、WebM、MKVの映像をPySceneDetectのAdaptiveDetectorで調べます。音声は解析しません。切替時刻は映像先頭からの秒数で、応答例は `{"cuts":[1.0,2.0]}` です。先頭と末尾は含まず、切り替わりがなければ `{"cuts":[]}` です。元の動画は入力素材として残ります。

解析は同時1件、子プロセスの上限は60秒・2 GiBです。混雑時は429、解析失敗は502、時間切れは504です。通信中断時は同じUUIDとファイル名で再送します。同じ依頼の結果は失敗も含めて再利用するため、再解析には新しいUUIDを使います。別の入力に同じUUIDを使うと409になります。

Splitを先に反映し、続いてWorkerを更新します。ローカルで解析を試すにはFFmpegと独立したPython環境に `scenedetect-headless==0.7.4` と `av==15.1.0` を用意し、`SPLIT_TEST_SCENE_PYTHON` にそのPythonの絶対パスを指定して `test_scenes.py` を実行します。

## 機械クライアント用のサービストークンを設定する

機械クライアントは Cloudflare Access のサービストークンで Split ホストの REST API を直接呼びます。生成、アップロード、ジョブの出力取得などに使えます。所有者専用の `/models`、`/projects`、`/library`、`/sources`、`/media`、`/inputs/scenes` とその配下へのリクエストは 403 になります。

1. Zero Trust の Access → Service credentials でサービストークンを作成します。期限は運用できる範囲で短くします。Client ID と Client Secret は作成時にしか表示されないので、すぐに保管します。
2. split ホストの Access アプリケーションに、このトークンを含む Service Auth ポリシーを追加します。
3. Worker の secret `SPLIT_STUDIO_API` に Client ID を登録します。

   ```bash
   cd worker
   npx wrangler secret put SPLIT_STUDIO_API
   # 入力: {"client_ids":["<CF_ACCESS_CLIENT_ID>"]}
   ```

   `wrangler secret put` は値全体を置き換えます。トークンを追加するときは、既存の Client ID も含めた一覧を登録します（例: `{"client_ids":["<既存の CLIENT_ID>","<新しい CLIENT_ID>"]}`）。既存の ID を書き忘れると、そのトークンは 403 になります。

4. 次の2点を確認します。
   - `curl "${AUTH[@]}" "$API/jobs"` が 200 を返す
   - 同じトークンで `https://<SPLIT_PUBLIC_HOST>/object_info` を開くと 403 になる

トークンを止めるときは、`SPLIT_STUDIO_API` から Client ID を外すか、Access でトークンを失効させます。どちらも即時に反映されます。

## サービストークンの安全性

サービストークンは、期限付きの固定された ID とシークレットの組です。漏れると、失効させるまで誰でも API を呼べます。主な被害は GPU の利用料金と、入力素材・出力の閲覧です。

被害の範囲は次のように抑えています。

- Worker は、`SPLIT_STUDIO_API` に登録したトークンを `/studio/api/v1` にだけ通します。ComfyUI 本体、ワークフローの実行、外部サービスへの送信、モデル管理、承認ページ、`/mcp` には、同じトークンでは届きません。中止できるのも Tela・stable-diffusion.cpp・作曲・音源分離・VSR のジョブだけで、ComfyUI から投入したジョブは止められません。
- 同時に実行される生成は、gateway の上限で最大3件です。
- Access の管理画面で、トークンをすぐに失効・更新できます。利用は Access のログに残ります。

運用では次を守ります。

- トークンは短めの期限で発行し、使う場所ごとに分けます。
- カスタムノードなどでは、トークンを環境変数か設定ファイルから読みます。ノードの入力欄に書くと、ワークフローの JSON や画像のメタデータに保存されて漏れます。
- 使わなくなったトークンは、`SPLIT_STUDIO_API` から外して失効させます。
