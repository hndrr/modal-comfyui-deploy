# Split Studio：Tela と VSR を ComfyUI なしで使う

Split Studio は、MiniMax-H3（Tela）の生成と動画の縦横2倍アップスケール（FlashVSR+ Turbo・RelayVSR X2）を、ComfyUI やチャットを使わずに投入する画面と REST API です。どちらのジョブも、ComfyUI を通らない専用 GPU ワーカーで実行されます。中身は MCP の `generate_h3` と `upscale_video` と同じで、入力の検証、GPU の選択、出力の保存先も変わりません。

使い方は3通りあります。

- ブラウザで `https://<SPLIT_PUBLIC_HOST>/studio` を開く
- MCP の制作画面の「生成」タブを使う
- 機械クライアント（curl、ComfyUI のカスタムノードなど）から REST API `/studio/api/v1` を呼ぶ

## 前提

Worker の secret に `SPLIT_REMOTE_MCP` を登録しておく必要があります（[MCP 設定・運用ガイド](../mcp/setup.md)）。Studio はその `split_hostname` のホストで動き、`owner_email` と一致するブラウザの利用者だけが開けます。Modal 側の追加設定はありません。

## ブラウザで使う

`https://<SPLIT_PUBLIC_HOST>/studio` を開き、Cloudflare Access でログインします。

画面の下に入力欄、上に投入したジョブが並びます。入力欄の上のタブで「生成（H3）」と「2倍に拡大（VSR）」を切り替えます。

- **生成（H3）**: 「動画」か「画像」を選び、モデルとそのモデルで使えるプリセットを選択します。プロンプトを入力して「生成」を押します（⌘/Ctrl + Enter でも送れます）。解像度・動画の長さ（秒）・シード・音声・出力形式・ネガティブプロンプトは「設定」から指定します。
  - 「強化」を押すと、Workers AI の Qwen（`@cf/qwen/qwen3.8-27b`）が4,000文字までの下書きに場面・カメラ・光・画風を書き足します。結果を編集する前なら「元に戻す」で下書きに戻せます。
  - Studio は「強化」の使用量をトークン数と公開単価から見積もります。次の呼び出しの予約分を含めて1日 10,000 Neurons を超えると、モデルを呼ぶ前に 429 を返します。Cloudflare の無料枠は同じアカウントの全 Workers AI 利用で共有し、日本時間の午前9時にリセットされます。Workers Free では無料枠を使い切ると Cloudflare 側でも利用が止まります。Workers Paid では、ほかの用途も含めた合計の超過分が課金対象です。[Workers AI の料金](https://developers.cloudflare.com/workers-ai/platform/pricing/)
  - 動画の長さは 24 fps で生成できる長さを秒で選びます。たとえば約 3.04 秒が 73 フレームに相当します。画像と動画のどちらも、解像度の候補から選ぶか、幅と高さ、またはメガピクセルで指定できます。
  - AnyFlow 2.0 の4ステップ生成は「動画」の FL2VA と Ref2VA の両方で選べます。「設定」→「詳細設定」の「サンプラー」 では `res_multistep` も選べます。[モデルの要件と設定例](../mcp/usage.md#anyflow-20-で4ステップの動画を生成する)
  - 素材はプロンプトの上の枠で選びます。どちらの動画モードでも最初・最後のフレームと参照素材を一緒に選べます。「設定」では参照画像ごとに固定したい位置を秒で選べます。初期状態は「固定しない」です。`ref2va` では動画を複数選び、プロンプト内で上から順に `<Video 1>`、`<Video 2>` と指定できます。[複数動画と音声の使い方](../mcp/usage.md#複数の動画を参照して生成する)
  - 「編集する素材」に元の画像や動画を選ぶとマスクの枠が現れ、「設定」で編集の強さと FaceFix（顔などの一部分を拡大して補正）を指定できます。保存済みの RefMod は「設定」の RefMod 欄で一覧から選びます。[マスク編集と RefMod の利用例](../mcp/usage.md#h3-でマスクした部分を描き直す)
  - 「設定」の「詳細設定」では、テキストエンコーダーの量子化とジョブごとの GPU 稼働率を指定できます。長尺動画ではウィンドウの長さと合成方法も選べます。
  - Viggle Remake（`viggle_remake_swap`・`viggle_remake_edit`）は「動画」のモデル「Ref2VA」で選びます。参照画像の固定位置と固定を解除するノイズレベルは「設定」で選び、意味は [MCP 利用ガイド](../mcp/usage.md#viggle-remake-で人物を差し替える動画を編集する) と同じです。
  - 手元のファイルは、使いたい枠にドロップするか、枠を押して「端末から画像をアップロード」などのボタンで選びます。保存が終わると、その枠に素材が選択されます。以前の素材は、枠を押して「保存済みの入力素材から選ぶ」でファイル名を絞り込んで指定できます。
- **2倍に拡大（VSR）**: 手元の動画は「手元の動画・入力素材」の枠でアップロードします。生成済みの動画は「ジョブの出力」で指定します。モデルを選んで「拡大」を押します。
- **ジョブ一覧**: このブラウザから投入したジョブを、完了したものはサムネイル付きで並べます。一覧は `localStorage` に保存され、ほかのブラウザとは共有されません。ジョブを押すと詳細が開き、出力の再生・ダウンロード、実行中のジョブの中止、一覧から外す操作ができます。動画は「2倍に拡大」で拡大のフォームに渡せます。

進捗は、未完了のジョブがあれば約5秒ごと、なければ約30秒ごとに確認します。タブが裏にある間は確認を止めます。H3 動画では実行中に「動画生成 65%」のように tela が報告した生成率を表示します。100% に達した後、Split が MP4 を保存するとジョブが完了します。GPU の割り当て待ちや保存中、H3 の静止画生成では処理段階を表示します。

送信の応答が途切れて受付結果が分からないときは、ページを開いたまま同じ内容で「生成」を押し直してください。前回と同じ `request_id` で送るので、すでに受け付けられていれば同じジョブが返り、二重には作られません。受付に成功した時点で `request_id` は破棄されるので、その後に同じ内容を送ると新しいジョブになります。

`request_id` はページの中にしか保持しません。ページを再読み込みしてから送り直すと、別のジョブとして受け付けられます。また、Studio のジョブ一覧に載るのは、ブラウザが受付結果（`prompt_id`）を受け取ったジョブだけです。応答が途切れたジョブは一覧に出ないので、一覧が空でも未受付とは限りません。再読み込みしてしまった場合は、MCP の制作画面の「ジョブ」タブ（実行中のジョブと過去のジョブ）でサーバー側の記録を確かめてから送り直してください。

split の CPU が起動中のときは、画面が自動で再試行します。アップロードの応答待ちが続いてエラーが表示されたら、同じ枠で同じファイルを選び直すと、受信済みの続きから再開します。

## MCP の制作画面で使う

チャットで「制作画面を開いて」と頼み、「生成」タブを開きます。生成と拡大の入力欄が縦に並び、操作は Studio と同じです。投入したジョブは「ジョブ」タブで確認できます。

## REST API

ベースは `https://<SPLIT_PUBLIC_HOST>/studio/api/v1` です。本文と応答は JSON です。ただし、アップロードのパート（`PUT /uploads/...` の本文）と出力ファイル（`GET /jobs/<prompt_id>/outputs/<index>` の応答）はバイナリです。

| メソッドとパス | 内容 |
| --- | --- |
| `POST /jobs/h3` | H3 を生成する。本文は `generate_h3` の引数（`request_id` を含む） |
| `POST /jobs/upscale` | 動画をアップスケールする。本文は `upscale_video` の引数 |
| `GET /jobs?ids=<id>,<id>` | 指定したジョブ（最大64件）と実行中のジョブの状態 |
| `GET /jobs/<prompt_id>` | 1件の進捗。完了していれば `outputs` に出力の一覧と取得用の `url` が入る。一覧を取得できなかったときは `outputs` が `null` になり、`outputs_error` に理由が入る |
| `POST /jobs/<prompt_id>/cancel` | ジョブを中止する。対象は `generate_h3`・`upscale_video` のジョブだけで、ほかのジョブは 403 になる |
| `GET /jobs/<prompt_id>/outputs/<index>` | 出力ファイル本体。`Range` に対応 |
| `GET /inputs?kind=&query=&offset=&limit=` | 入力素材の一覧。`kind` は `image`・`audio`・`video`、`limit` は1〜100。続きは `next_offset` を `offset` に渡す |
| `POST /uploads/<upload_id>?name=<ファイル名>` | アップロードの開始・再開。`next_offset` を返す |
| `PUT /uploads/<upload_id>?offset=<n>` | 本文に 8 MiB 以下の1パートを送る |
| `POST /uploads/<upload_id>?total=<バイト数>` | アップロードを完了する。`filename` が `refs` などに渡す入力名 |

- `upload_id` は、クライアントが決める64桁の小文字の16進数（`0-9a-f`）です。大文字を含むと 404 になります。ファイル内容とファイル名の両方から作ります。Studio は「内容の SHA-256 の後ろにファイル名の UTF-8 を続けたバイト列」の SHA-256 を使います。内容だけから作ると、同じ内容で名前の違うファイルが同じ ID になり、2件目の開始が 409 になります。上限は1ファイル 256 MiB です。
- 引数の意味と制約は [MCP ツールリファレンス](../mcp/tools.md) の `generate_h3`・`upscale_video` と同じです。検証は Modal 側で一度だけ行い、不正な値は 409 と理由で返ります。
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

- Worker は、`SPLIT_STUDIO_API` に登録したトークンを `/studio/api/v1` にだけ通します。ComfyUI 本体、ワークフローの実行、外部サービスへの送信、モデル管理、承認ページ、`/mcp` には、同じトークンでは届きません。中止できるのも Tela・VSR のジョブだけで、ComfyUI から投入したジョブは止められません。
- 同時に実行される生成は、gateway の上限で最大3件です。
- Access の管理画面で、トークンをすぐに失効・更新できます。利用は Access のログに残ります。

運用では次を守ります。

- トークンは短めの期限で発行し、使う場所ごとに分けます。
- カスタムノードなどでは、トークンを環境変数か設定ファイルから読みます。ノードの入力欄に書くと、ワークフローの JSON や画像のメタデータに保存されて漏れます。
- 使わなくなったトークンは、`SPLIT_STUDIO_API` から外して失効させます。

ブラウザからの書き込み（POST・PUT）は、同じオリジンのページからだけ受け付けます。アップロードの開始も POST なので、同じ制限がかかります。ほかのサイトから、ログイン中のブラウザを使ってジョブを投入されることはありません。
