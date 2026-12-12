# Split Studio で映像と音楽を制作する

Split Studio は H3 による動画・画像生成、audio.cpp による作曲、FlashVSR+ Turbo・RelayVSR X2 による動画拡大に対応します。生成は Modal Split の専用 GPU ワーカー、編集と書き出しはブラウザで行います。MCP と REST でも同じ生成引数とジョブ管理を使います。

使い方は3通りあります。

- ブラウザで `https://<SPLIT_PUBLIC_HOST>/studio` を開く
- MCP の制作画面の「生成」タブを使う
- 機械クライアント（curl、ComfyUI のカスタムノードなど）から REST API `/studio/api/v1` を呼ぶ

## 前提

Worker の secret に `SPLIT_REMOTE_MCP` を登録しておく必要があります（[MCP 設定・運用ガイド](../mcp/setup.md)）。Studio はその `split_hostname` のホストで動き、`owner_email` と一致するブラウザの利用者だけが開けます。音楽を使う場合は下記のモデル配置も必要です。サーバーを更新する際は [Split の手順](comfyui-split.md) に沿って Modal 側の専用ワーカーとゲートウェイを先に反映し、その後に Worker を更新します。

## ブラウザで使う

`https://<SPLIT_PUBLIC_HOST>/studio` を開き、Cloudflare Access でログインします。

左のメニューで画面を切り替えます。スマートフォンは左上のメニューを開きます。

- **Create** で下の入力欄から H3 のモードとプリセットを選びます。「＋」で素材を追加し、プロンプトを入力して矢印ボタンまたは ⌘/Ctrl + Enter で送信します。画質や解像度などをチップで選び、「詳細」でシード・音声・出力形式・ネガティブプロンプトなどを指定します。
  - 「強化」を押すと、Workers AI の Qwen（`@cf/qwen/qwen3.8-27b`）が4,000文字までの下書きに場面・カメラ・光・画風を書き足します。結果を編集する前なら「元に戻す」で下書きに戻せます。
  - Studio は「強化」の使用量をトークン数と公開単価から見積もります。次の呼び出しの予約分を含めて1日 10,000 Neurons を超えると、モデルを呼ぶ前に 429 を返します。Cloudflare の無料枠は同じアカウントの全 Workers AI 利用で共有し、日本時間の午前9時にリセットされます。Workers Free では無料枠を使い切ると Cloudflare 側でも利用が止まります。Workers Paid では、ほかの用途も含めた合計の超過分が課金対象です。[Workers AI の料金](https://developers.cloudflare.com/workers-ai/platform/pricing/)
  - 動画の長さは 24 fps で生成できる長さを秒で選びます。たとえば約 3.04 秒が 73 フレームに相当します。画像と動画のどちらも、解像度の候補から選ぶか、幅と高さ、またはメガピクセルで指定できます。
  - AnyFlow 2.0 の4ステップ生成は「動画」の FL2VA と Ref2VA の両方で選べます。「詳細」→「詳細設定」の「サンプラー」 では `res_multistep` も選べます。[モデルの要件と設定例](../mcp/usage.md#anyflow-20-で4ステップの動画を生成する)
  - 素材はプロンプトの上の枠で選びます。どちらの動画モードでも最初・最後のフレームと参照素材を一緒に選べます。「詳細」では参照画像ごとに固定したい位置を秒で選べます。初期状態は「固定しない」です。`ref2va` では動画を複数選び、プロンプト内で上から順に `<Video 1>`、`<Video 2>` と指定できます。[複数動画と音声の使い方](../mcp/usage.md#複数の動画を参照して生成する)
  - 「編集する素材」に元の画像や動画を選ぶとマスクの枠が現れ、「詳細」で編集の強さと FaceFix（顔などの一部分を拡大して補正）を指定できます。保存済みの RefMod は「詳細」の RefMod 欄で一覧から選びます。[マスク編集と RefMod の利用例](../mcp/usage.md#h3-でマスクした部分を描き直す)
  - 「詳細」の「詳細設定」では、テキストエンコーダーの量子化とジョブごとの GPU 稼働率を指定できます。長尺動画ではウィンドウの長さと合成方法も選べます。
  - Viggle Remake（`viggle_remake_swap`・`viggle_remake_edit`）は「動画」のモデル「Ref2VA」で選びます。参照画像の固定位置と固定を解除するノイズレベルは「詳細」で選び、意味は [MCP 利用ガイド](../mcp/usage.md#viggle-remake-で人物を差し替える動画を編集する) と同じです。
  - 手元のファイルは、使いたい枠にドロップするか、枠を押して「端末から画像をアップロード」などのボタンで選びます。保存が終わると、その枠に素材が選択されます。以前の素材は、枠を押して「保存済みの入力素材から選ぶ」でファイル名を絞り込んで指定できます。
- **Tools** で動画を縦横2倍に拡大します。手元の動画は「手元の動画・入力素材」の枠でアップロードします。生成済みの動画は「ジョブの出力」で指定します。モデルを選んで「拡大」を押します。
- **Music** で曲を生成し、Takes の各行で A と B に曲を割り当てます。下のプレイヤーで A/B を切り替えると再生位置を維持します。波形を押してシークし、開始・終了秒を指定してループ、Editor への追加、H3 への転送ができます。設定の再利用では新しいシードを選びます。「シード設定」から元の値にも戻せます。
- **Library** に、Studio と MCP から生成した専用ワーカーの作品と、保存したプロジェクトが並びます。検索は読み込んだ範囲が対象です。既存のサーバー履歴も一覧に含めます。ブラウザには引き続き直近64件の受付情報とお気に入りを保存します。
- **Editor** で1本の映像レーンと複数の音声トラックを編集します。生成した作品は各画面から追加でき、手元の素材は「素材を追加」で読み込みます。音声のある動画を追加すると元音声は独立したクリップになります。映像に合わせて動かすときは両方を移動します。

### 作曲に使うモデル

[audio.cpp](https://github.com/0xShug0/audio.cpp/tree/5c3becb5) の CUDA 版 CLI を使用します。利用するモデルの配布条件とライセンスを確認し、モデル Volume の `audio.cpp/` に [music.py](../../comfy_split/music.py) の `PACKAGES` に対応するファイルを配置します。YuE2 はディレクトリの中に `YUE_FILES` の全ファイルが必要です。CPU で不足と空ファイルを検出すると、受付前に理由を返します。自動ダウンロードは行いません。

| モデル | 引数 | 用途 |
| --- | --- | --- |
| [ACE Music](https://acemusic.ai) V1 Flash | `ace_music` | 歌詞と歌詞の言語を指定可能。[ライセンス](https://huggingface.co/ACE-Music/ACE-Music-V1-Flash/blob/main/LICENSE)を確認 |
| ACE-Step 1.5 XL Turbo | `ace_step` | 歌詞・言語に加えて BPM、キー、拍子を指定可能 |
| YuE2 3B | `yue2` | 曲調と歌詞が必須。秒数を生成トークン数の上限に変換 |
| Stable Audio 3 Medium | `stable_audio` | 英語で曲調を指定するインスト向け |

初期値は ACE Music、30秒、1曲、L4 です。L40S は手動指定時のみ使います。自動で別の GPU に切り替えたり、失敗した曲を自動生成し直したりしません。モデルが指定 GPU に収まるか、実際にかかる時間や費用は構成ごとに確認が必要です。

### 編集と保存

クリップをドラッグして配置し、左右の端でトリムします。再生位置での分割、複製、削除、取り消し・やり直しに対応します。音声はクリップごとにフェードを調整できます。2つの音声の端を重ね、後から始まる方を選ぶと「クロスフェード」で重なりに合わせて両方のフェードを設定できます。トラック別の音量・パン・ミュート・ソロ、3バンド EQ、コンプレッサー、リバーブと、マスターの出力レベルを確認してください。

- 「保存」で手元の素材を入力 Volume にアップロードし、プロジェクト名、素材への参照、編集内容をデータ Volume に保存します。Library から別の端末でも開けます。未保存の変更は端末間で共有されません。
- 7日後にジョブ履歴を整理しても、作品の生成条件・出力先とプロジェクトは残します。導入前に履歴が消えていた作品、手動で削除した素材は復元できません。
- 「書き出し」で全体または選択区間を 48 kHz ステレオ WAV、映像のある全体を H.264・AAC の MP4（24 fps、最初の映像の寸法を偶数に調整）に保存します。書き出しは20分以内で、端末のメモリとブラウザのコーデック対応状況に依存します。MP4 は開始前に両エンコーダーを確認します。
- 「選択区間をH3に送る」はミックスした WAV を参照音声として Create にセットします。H3 を送信するまで生成用 GPU は起動しません。

### ジョブの確認と再送

未完了のジョブは約5秒ごとに進捗を確認します。タブが裏にある間は確認を止めます。H3 動画では実行中に「動画生成 65%」のように tela が報告した生成率を表示します。100% に達した後、Split が MP4 を保存するとジョブが完了します。GPU の割り当て待ちや保存中、H3 の静止画生成では処理段階を表示します。

送信の応答が途切れて受付結果が分からないときは、ページを開いたまま同じ内容で「生成」を押し直してください。前回と同じ `request_id` で送るので、すでに受け付けられていれば同じジョブが返り、二重には作られません。受付に成功した時点で `request_id` は破棄されるので、その後に同じ内容を送ると新しいジョブになります。

`request_id` はページの中にしか保持しません。ページを再読み込みしてから送り直すと、別のジョブとして受け付けられます。また、このブラウザが進捗を追跡するのは、ブラウザが受付結果（`prompt_id`）を受け取ったジョブだけです。応答が途切れたジョブは完了まで Library に出ないため、一覧が空でも未受付とは限りません。再読み込みしてしまった場合は、MCP の制作画面の「ジョブ」タブ（実行中のジョブと過去のジョブ）でサーバー側の記録を確かめてから送り直してください。

split の CPU が起動中のときは、画面が自動で再試行します。アップロードの応答待ちが続いてエラーが表示されたら、同じ枠で同じファイルを選び直すと、受信済みの続きから再開します。

## MCP の制作画面で使う

チャットで「制作画面を開いて」と頼み、「生成」タブを開きます。H3、音楽、拡大の各フォームから生成を依頼できます。投入したジョブは「ジョブ」タブで確認できます。

## REST API

ベースは `https://<SPLIT_PUBLIC_HOST>/studio/api/v1` です。本文と応答は JSON です。ただし、アップロードのパート（`PUT /uploads/...` の本文）と出力ファイル（`GET /jobs/<prompt_id>/outputs/<index>` の応答）はバイナリです。

| メソッドとパス | 内容 |
| --- | --- |
| `POST /jobs/h3` | H3 を生成する。本文は `generate_h3` の引数（`request_id` を含む） |
| `POST /jobs/music` | 音楽を生成する。本文は `generate_music` の引数。例は `{"request_id":"song-001","model":"ace_music","prompt":"Slow piano","duration":30}` |
| `GET /library?kind=&offset=&limit=` | 所有者専用。作品一覧。種類は空欄、`audio`、`video`、`image`、`visual`（動画と画像）、`upscale`。既定32件、最大64件。次ページは `next_offset` を指定 |
| `GET /library/<prompt_id>/<index>` | 所有者専用。保存された作品のファイルを取得 |
| `GET /projects`、`GET /projects/<uuid>` | 所有者専用。プロジェクトの一覧と詳細 |
| `PUT /projects/<uuid>` | 所有者専用。[プロジェクト形式](../../worker/src/studio-project.ts) の `name` と `timeline` を保存 |
| `GET /sources?filename=<入力名>` | 所有者専用。保存した入力素材を取得 |
| `POST /jobs/upscale` | 動画をアップスケールする。本文は `upscale_video` の引数 |
| `GET /jobs?ids=<id>,<id>` | 指定したジョブ（最大64件）と実行中のジョブの状態 |
| `GET /jobs/<prompt_id>` | 1件の進捗。完了していれば `outputs` に出力の一覧と取得用の `url` が入る。一覧を取得できなかったときは `outputs` が `null` になり、`outputs_error` に理由が入る |
| `POST /jobs/<prompt_id>/cancel` | ジョブを中止する。対象は `generate_h3`・`generate_music`・`upscale_video` のジョブだけで、ほかのジョブは 403 になる |
| `GET /jobs/<prompt_id>/outputs/<index>` | 出力ファイル本体。`Range` に対応 |
| `GET /inputs?kind=&query=&offset=&limit=` | 入力素材の一覧。`kind` は `image`・`audio`・`video`、`limit` は1〜100。続きは `next_offset` を `offset` に渡す |
| `POST /uploads/<upload_id>?name=<ファイル名>` | アップロードの開始・再開。`next_offset` を返す |
| `PUT /uploads/<upload_id>?offset=<n>` | 本文に 8 MiB 以下の1パートを送る |
| `POST /uploads/<upload_id>?total=<バイト数>` | アップロードを完了する。`filename` が `refs` などに渡す入力名 |

- `upload_id` は、クライアントが決める64桁の小文字の16進数（`0-9a-f`）です。大文字を含むと 404 になります。ファイル内容とファイル名の両方から作ります。Studio は「内容の SHA-256 の後ろにファイル名の UTF-8 を続けたバイト列」の SHA-256 を使います。内容だけから作ると、同じ内容で名前の違うファイルが同じ ID になり、2件目の開始が 409 になります。上限は1ファイル 256 MiB です。
- 引数の意味と制約は [MCP ツールリファレンス](../mcp/tools.md) の `generate_h3`・`generate_music`・`upscale_video` と同じです。検証は Modal 側で一度だけ行い、不正な値は 409 と理由で返ります。
- `request_id` は英数字・`_`・`-` の1〜96文字で、新しい依頼ごとに一意な値にします。再試行では同じ `request_id` と同じ内容を送ります。内容を変えて同じ `request_id` を送ると 409 になります。
- 応答のステータスは次のとおりです。
  - 400: Worker が受け付けない形式。`request_id` や一覧の条件が不正な場合など
  - 409: Modal の検証で拒否された内容。H3 の `frames` が不正な場合や、同じ `request_id` で内容が違う場合など。理由は `error` に入ります
  - 404: ジョブや出力、ファイルが見つからない場合
  - 503（`Retry-After: 2`）: split の CPU が起動中か、保存先が一時的に使えない場合。数秒待って同じ内容を送り直します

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

## 機械クライアント用のサービストークンを設定する

REST API を機械クライアントから呼ぶには、Cloudflare Access のサービストークンを使います。ブラウザだけで使う場合、この設定は不要です。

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

- Worker は、`SPLIT_STUDIO_API` に登録したトークンを `/studio/api/v1` にだけ通します。ComfyUI 本体、ワークフローの実行、外部サービスへの送信、モデル管理、承認ページ、`/mcp` には、同じトークンでは届きません。中止できるのも Tela・音楽・VSR のジョブだけで、ComfyUI から投入したジョブは止められません。
- 同時に実行される生成は、gateway の上限で最大3件です。
- Access の管理画面で、トークンをすぐに失効・更新できます。利用は Access のログに残ります。

運用では次を守ります。

- トークンは短めの期限で発行し、使う場所ごとに分けます。
- カスタムノードなどでは、トークンを環境変数か設定ファイルから読みます。ノードの入力欄に書くと、ワークフローの JSON や画像のメタデータに保存されて漏れます。
- 使わなくなったトークンは、`SPLIT_STUDIO_API` から外して失効させます。

ブラウザからの書き込み（POST・PUT）は、同じオリジンのページからだけ受け付けます。アップロードの開始も POST なので、同じ制限がかかります。ほかのサイトから、ログイン中のブラウザを使ってジョブを投入されることはありません。
