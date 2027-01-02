# リモート MCP のツール一覧

このページは、**Split app（`splitapp.py`）の MCP を開発する人・ツールを直接呼ぶ人向け**のリファレンスです。チャットでの使い方を知りたい場合は[利用ガイド](usage.md)を参照してください。

ChatGPT Web・Claude Code・Codex が同じ HTTPS `/mcp` で使うツールと、制作画面専用の内部ツールをまとめています。接続方法と依頼例は[利用ガイド](usage.md)、通信先と起動の分岐は[経路図](../design/split-mcp-routing.md)、artokun 版の全機能との比較は[上流との対応表](upstream.md)を参照してください。

`open_split_dashboard` は制作画面を開きます。任意の `section` は `jobs`（既定）、`generate`（H3、画像生成・編集、音楽、動画拡大のフォーム）、`workflows`、`assets`、`admin` のいずれかです。個別ジョブは `prompt_id` で指定します。起動ツールと画面リソースの読み取りにはWorkerだけを使い、画面上でのデータ取得は各ツールの経路を使います。

履歴照会、検索、生成、管理操作の結果はチャットに返ります。画面で確認したいときは「制作画面を開いて」と依頼してください。画像・音声・動画・3Dのビューアと動画の赤入れは個別に開けます。

画面専用の `read_split_dashboard_jobs` は稼働中および追跡中のジョブの進捗を返します。CPUの準備中は `{"status":"starting"}` を返し、画面は「CPU起動中…」を表示して再取得します。完了しても出力の配信コピーは作成しません。`convert_split_workflow` は画面用JSONまたはAPIグラフと変換先の `format` を受け取り、変換した `workflow` と `warnings` を返します。保存や生成は各操作を選んだときに行います。`read_split_node_choices` は `node_types`（最大64件）を受け取り、ノード種別ごとの選択肢（モデル名・サンプラー名など）と、`widgets_values` の並びに対応する widget 名を、ComfyUI CPU の現在のノード定義から返します。`read_split_thumbnails` は保存済み出力画像の `files`（最大24件）を受け取り、配信用 CPU が作る256px以内のWebPを返します。配信用 CPU を設定していない構成では失敗し、画面は種類のバッジを表示します。

この一覧はリポジトリの実装を説明します。接続先で実際に使える名前・入力項目は MCP の `tools/list` が返すスキーマで確認してください。外部送信の承認は、Worker と split の対応版・設定を両方適用して使う機能です。OAuth 接続が成功しただけでは有効化を確認できません。[管理手順](setup.md)に適用条件があります。

## 実行先の読み方

以下は配信用 CPU を設定した構成です。**「配信用 CPU」と「参照用 CPU」は同じコンテナ**で、出力の配信に加えて保存ファイルの情報も返します。

| 表の表記 | 実際に動くもの | GPU |
| --- | --- | --- |
| Worker のみ | 認証・MCP 初期化・ツール一覧・`ping`・プレイヤー HTML | 起動しない。Modal CPU も起動しない |
| 配信用 CPU | `comfy_split/mediaapp.py`。Volume の保存データを読む。ComfyUI・artokun MCP は起動しない | 起動しない |
| ComfyUI CPU | `splitapp.py` の CPU。現在のノード情報・ジョブ管理・素材保存・上流ツールを扱う | その操作だけでは起動しない |
| モデル取得 CPU | ComfyUI CPU が依頼するダウンロード用の別関数 | 起動しない |
| CPU実行ワーカー | CPU対応済みAPI・軽い素材入出力、または明示的なCPU試行 | 起動しない |
| GPU | ローカル生成・CPU対応未登録の処理、または `apply_environment` の環境検証 | 必要な処理の実行時に起動する |

「起動しない」はその操作が新しく起こさないという意味です。別の生成が進行中なら GPU は動いています。取得が終われば配信用 CPU はアイドル停止し、通常の split モードでは ComfyUI CPU と GPU もほかに仕事がなければ0台に戻ります。状態照会を続けると ComfyUI CPU は停止しません。

配信用 CPU の設定を外している場合は、保存データの取得も従来の ComfyUI CPU 経路になります。設定済みの配信先が失敗した場合は、読み取りエラーを返し、ComfyUI を自動で起こし直しません。

## ワークフローを選ぶ・調べる・編集する（6ツール）

| ツール | 主な引数・アクション | できること・返るもの | 実行先・保存への影響 |
| --- | --- | --- | --- |
| `get_workflow` | `action`。取得・解析には `filename` | ライブラリの一覧、JSON 取得、構成解析、ノード検索、部分抽出。下のアクション表を参照 | 一覧・元JSON・保存済みAPI形式は配信用 CPU。変換・解析は ComfyUI CPU。保存しない |
| `create_workflow` | `action: node_info / create / modify / validate`。`node_type`、`workflow`、`operations` など | ノードの入力仕様、実行用グラフの作成・編集・検証結果 | ComfyUI CPU → artokun。グラフを返すだけで保存・生成しない |
| `save_workflow` | `filename`、`workflow` | 新しい名前でライブラリに保存。可能なら画面で編集できる形式に変換 | ComfyUI CPU → artokun。既存名は上書きしない |
| `visualize_workflow` | `action: render / render_hierarchical / mermaid / to_dsl / from_dsl`。`workflow`、`mermaid`、`dsl` | グラフの Mermaid 図・DSL、またはその解析結果 | ComfyUI CPU → artokun。保存・生成しない |
| `calculate` | `spec`、任意で `variables`、`seed` | 解像度などの数式・複数式の計算結果 | 現在は ComfyUI CPU → artokun。Worker 内の計算ではない |
| `get_job_workflow` | `prompt_id` | ComfyUI ジョブは投入した API 形式の `workflow`、専用ジョブは `backend`、`tool` と再実行用 `arguments` を返す | 配信用 CPU。認証用の `extra_data` は返さない |

### get_workflow の使い分け

保存名はライブラリ内の相対名です。`動画/短いクリップ.json` のような日本語・サブフォルダに対応し、サーバーの絶対パスは指定しません。

| `action` | 追加引数 | 結果と実行先 |
| --- | --- | --- |
| `list` | なし | 保存名の一覧。配信用 CPU |
| `get` | `filename`、任意で `format: api / ui` | 既定は生成依頼に渡す API 形式。保存済みAPI形式なら配信用 CPU、画面用JSONからの変換が必要なら ComfyUI CPU。`ui` は保存された元JSONを配信用 CPUから返す |
| `analyze` | `filename`、任意で `view`・`section` | 構成・セクションを調べる。`view: detail` には `section` が必要。ComfyUI CPU |
| `query` | `filename`、任意で `types`・`title`・`where`・`ids`・`upstream_of`・`downstream_of` など | クラス・タイトル・接続関係でノードを絞る。ComfyUI CPU |
| `strip` | `filename`、任意で `format: api / raw` | 編集用情報を整理してグラフを返す。ComfyUI CPU |
| `slice` | `filename`、`groups` | 指定したグループを取り出す。ComfyUI CPU |

**画面用JSONとAPI形式の違い**：画面用JSONはノードの位置や線、ウィジェットの値を記録します。API形式は「どのノードに何という名前で値を渡すか」を記録します。変換には現在のノードの入力仕様が必要なので、ComfyUIに問い合わせます。変換時の警告も返します。`format: ui` は「API形式を画面用に変換する」という指定ではなく、保存されたJSONをそのまま読む指定です。

```json
{"action":"list"}
```

一覧の後、元の保存内容だけを見るなら次の引数を `get_workflow` に渡します。

```json
{"action":"get","filename":"動画/短いクリップ.json","format":"ui"}
```

生成依頼に渡す形式が必要なら `format` を `api` にするか省略します。取得だけでは生成されません。

## 入力素材を用意する（4ツール）

| ツール | 主な引数 | できること・返るもの | 実行先・保存への影響 |
| --- | --- | --- | --- |
| `upload_media` | ChatGPT は `file`。CLI は `upload_id` と分割データ | 画像・音源・動画を入力に保存し、ローダーに渡す `filename` を返す。最大256 MiB | ComfyUI CPU。全体の検証成功時だけ公開し、既存ファイルは上書きしない |
| `list_inputs` | 任意で `kind`・`query`・`offset`・`limit` | 入力フォルダ直下の素材名・種類・サイズを返す。未完了の転送は含まない | ComfyUI CPU。読み取りのみ |
| `inspect_media` | 入力は `filename`、出力は `prompt_id` と `index` | 画像の寸法、音声・動画の再生時間やストリーム情報。動画は取得できれば映像の秒数 `video_duration_seconds` と24 fps 換算のフレーム数 `video_frames_24` も返す。GLB/SPZはファイル名・種類・形式・サイズのみ（ffprobe不使用） | ComfyUI CPU。出力の検査は完了済みジョブが対象 |
| `reuse_output` | `prompt_id`、`index` | 対応する画像・音声・動画の完了済み出力1件を入力へコピーし、ローダー用 `filename` を返す。最大256 MiB。3Dは非対応 | ComfyUI CPU。再生成・クライアントへのダウンロードは不要 |

制作画面では、同じ条件の入力素材一覧を最大30秒間再利用します。アップロードが完了したときや「入力素材に追加」を実行したときに一覧のキャッシュを破棄します。別の画面で追加した素材をすぐに表示するには「素材・出力」→「入力素材」→「一覧を更新」を選びます。

ChatGPT 添付はクライアントが `file` を渡します。CLI では[ファイル転送ヘルパー](usage.md#手元のファイルを送る)を使います。会話に大きな Base64 やローカルパスを貼る必要はありません。

CLI の転送は、`upload_id + filename` で開始・再開位置を確認し、`upload_id + offset + data` で1 MiB以内の部分を送り、`upload_id + total_bytes` で確定します。同じ転送の再試行では `upload_id` を維持します。対応する入力形式は[利用ガイド](usage.md#手元のファイルを送る)を参照してください。

GLB/SPZのアップロード・入力への再利用は追加していません。`list_inputs` は通常、画像・音声・動画を対象にします。`kind=speech` を指定すると WAV と Irodori の話者ファイル（`.voice.gguf`）を検索できます。

## 生成する・状況を見る・止める

| ツール | 主な引数・アクション | できること・返るもの | 実行先・保存への影響 |
| --- | --- | --- | --- |
| `enqueue_workflow` | `request_id`、API形式の `workflow`、任意の `gpu`（`auto`＝料金優先、`auto-speed`＝速度優先、または `L4`・`L40S`・`RTX-PRO-6000`、明示試行用の `CPU`） | 選択結果の `gpu` と優先設定を含む理由の `gpu_reason` を返す。`prompt_id`、または外部送信の `approval_required` と本人用確認リンク | ComfyUI CPUで受付。対応済みAPI・軽い入出力だけならCPU、それ以外はGPUを起動。明示的な `CPU` 指定ならCPU対応未登録でもCPUで試行する。CPU指定でもMCPの拒否・承認条件は維持。外部送信は対応版の承認機能を適用して利用する |
| `upscale_video` | `request_id`、入力動画の `filename` または完成ジョブの `source_prompt_id` と任意の `output_index`、`model`（`flashvsr` が既定、または `relayvsr`）、`scale`（既定は2、RelayVSR は4も可） | FlashVSR+ Turbo または RelayVSR で幅と高さを指定倍率にし、元の音声を含む MP4 を生成。H3 出力は直接指定でき、手元の動画は `upload_media` で準備する | どちらも L40S で実行。進捗・取消・出力取得は共通 |
| `generate_sdcpp` | `request_id`、`model`（`krea2_turbo` / `flux3_klein`）、`prompt`。任意で `mode`、`refs`、`loras`、`width` と `height`、`seed`、`steps`、`gpu` | [文章からの画像生成・画風参照・人物編集・画像合成](../guides/split-studio.md#画像生成と編集)。`prompt_id` を返し、完了後は `get_image` で PNG を取得 | CPU で必要ファイルを確認し、stable-diffusion.cpp 専用の L40S（既定）または RTX PRO 6000 で実行 |
| `transcribe_speech` | `request_id`、入力 WAV の `filename` | [日本語の文字起こし](../guides/voice.md)。`get_job_progress` の `transcript` から本文・区間・トークン別の時刻を取得 | 専用 CPU |
| `synthesize_speech` | `request_id`、`text`、目標秒数 `duration`。任意の `voice_ref`（参照 WAV）を省略すると、声はモデルが選ぶ | [日本語の音声合成](../guides/voice.md)。`get_job_progress` で使用モデルと実測秒数、`get_audio` で WAV を取得 | `device` は L4（既定）/ L40S / CPU。CPU は参照 WAV の保存中に話者ファイルを再利用 |
| `convert_voice` | `request_id`、元の音声の `filename`、変換先の声の `voice_ref`（それぞれ0.5〜60秒） | [MioCodec v2 の声質変換](../guides/voice.md)。圧縮音声は CPU で WAV に変換。合成と同じ手順で取得 | `device` は L4（既定）/ L40S |
| `generate_music` | `request_id`、曲調の `prompt`。任意で `model`（`ace_music` / `ace_step` / `yue2` / `stable_audio`）、`duration`（1〜360秒）、`seed`、`gpu`（L4 / L40S）。ACE 系は `lyrics` と `language`、ACE-Step はさらに `bpm`・`keyscale`・`timesignature`。YuE2 は `lyrics` 必須 | [ACE Music](https://acemusic.ai) が既定。1曲の生成を受け付け、`prompt_id` を返す。進捗・中止・WAV 取得は共通ツールを使用 | CPU で [必要ファイル](../guides/split-studio.md#作曲に使うモデル) を確認し、audio.cpp 専用 GPU で実行 |
| `generate_ideogram` | `request_id`、`prompt`。任意で `refs`、`snapback`、`canvas`、`mask`、`denoise`、`width`、`height`、`steps`、`seed`、`gpu` | [Ideogram 4.6 dev で画像を生成・編集](usage.md#ideogram-46-dev-で画像を生成編集する)。PNG を1枚保存。 | CPU でモデルと入力を確認後、Tela 専用 GPU で実行。L40S（既定）/ RTX PRO 6000。 |
| `generate_magi2` | `request_id`、`prompt`。任意で `first_frame`、`refs`、`checkpoint`、`gpu`、`resolution`、`aspect_ratio`、`fps`、`seconds`、`steps`、`sampler`、`seed` | [MAGI-2 482B で音声付き MP4 を生成](../guides/magi2.md)。`refs` は合計16件まで。動画と単独音声は各10本まで、1本2〜30秒、各合計60秒までです。受付後は `prompt_id` で進捗と出力を取得します。 | CPU でモデルと入力を確認後、Tela 専用 GPU で実行。EXL3 は RTX PRO 6000 / L40S、NVFP4 は RTX PRO 6000 専用。 |
| `generate_h3` | `request_id`、`mode`（`fl2va` / `ref2va` / `image`）、`prompt`。任意で `preset`（`fl2va_turbo8` / `ref2va_pika6` / `image_pdd6` / `viggle_remake_swap` / `viggle_remake_edit`）、`checkpoint`、`loras`、`first_frame` / `last_frame` / `refs`、`pins`、`keyframe_until`、マスク編集用の `canvas`・`mask`・`denoise`・`diff_diffusion`・`facefix`、参照素材 `refmods`、`controlnet`・`dials`・`spark_reblock_reuse`・`latent_upscaler`、サイズ・`frames`・`spark`・`quant`・`gpu`（`auto` / `RTX-PRO-6000` / `L40S`）など | ComfyUI を経由せず H3 専用エンジン（`tela`）で生成を受付し、`prompt_id`・`gpu`・`gpu_reason`・`backend: "tela"` を返す。進捗・キャンセル・出力取得は共通ツールを使用 | ComfyUI CPUで受付 → 外向き通信遮断の H3 専用 GPU ワーカーで実行 → 出力と完了記録を通常と同じ Volume に保存 |
| `queue` | `action: list / status`。個別確認は `prompt_id` | ジョブ一覧、または指定したジョブの現在の状態 | ComfyUI CPU。新規ジョブを作らない |
| `get_job_progress` | `prompt_id` | 状態と実行段階、現在のノード、ステップ、CPU/GPUと選択理由、エラー、各種時間 | ComfyUI CPU。GPUを新規起動しない |
| `get_modal_job_diagnostics` | `prompt_id`、任意で `source`・`limit` | 現在のワーカー呼び出しのModal側の状態と直近ログ。`source` は `system`・`stderr`・`stdout`、件数は既定30、最大100 | ComfyUI CPUから対象の呼び出しを照会 |
| `get_modal_billing` | なし | Modalワークスペース全体の当月利用額、適用済みクレジット、調整内訳、調整後の請求額、設定した月額枠の推定残額（USD） | ComfyUI CPUから課金APIを照会 |
| `get_history` | `action: list / diagnose`、任意で `prompt_id`・`limit` | 保存済みの状態・出力・エラー・実行時間。`live: false`。IDなしの `diagnose` は直近の対象件数内の失敗を優先 | 配信用 CPU。`SPLIT_MEDIA_ORIGIN` 未設定時は ComfyUI の履歴を上流ツールで照会 |
| `cancel_job` | `prompt_id` | その1件だけを取消。待機中は `cancelled`、実行中は `cancel_requested`。不明なIDはエラー | ComfyUI CPU。実行中の対象に停止を要求。完了済みの出力は維持 |

Tela v0.5.21 以降では、`generate_h3` で [動画の延長（`extend`）](usage.md#h3-で動画を延長する)、[元の映像への音声生成（`dub`）](usage.md#h3-で元の映像に音声を付ける)、[画像と動画の生成調整（`guidance` と `slg`）](usage.md#h3-の-guidance-と-slg-を調整する)ができます。
Tela v0.6.0 以降では、動画の延長や複数区間の生成で固定した映像に加えるノイズの強さを `prefix_noise_aug`（0〜0.5、既定は 0）で指定できます。

`generate_h3` の [テキストの量子化](usage.md#h3-のテキストの量子化を選ぶ)では、Tela v0.5.22 以降の `int4` は `w4a8` と同じです。従来の動作には v0.5.21 以前では `int4`、v0.5.22 以降では `w4a16` を指定します。`w4a16` と動画の復号の `fp16` はどちらも v0.5.22 以降が必要です。v0.5.23 以降では [Spectral Tracing](usage.md#spectral-tracing-で生成中の解像度を変える) を `spectral` で指定できます。

Tela v0.5.20 以降では、`generate_h3` に [ControlNet・Steering Vectors・Spark のブロック順](usage.md#h3-の構図と動きを制御する)を指定できます。動画の高解像度生成には [`latent_upscaler`](usage.md#3d-conv-と自動-selflift) を使います。[手動 SelfLift](usage.md#selflift-を手動で再開する) は `stop_after_step` で途中保存し、次のジョブに `resume_from` と `resume_step` を指定します。途中保存ジョブには公開出力がありません。

`generate_h3` の `refs` はファイル名、または `filename` と任意の設定を含むオブジェクトの配列です。Tela v0.5.20 以降では、参照画像の `size` に `"match"`・`"max"` を指定できます。参照画像やガイド動画をプロンプトの解釈だけに使うには `prompt_only: true` を指定します。[参照素材の指定例と制約](usage.md#複数の動画を参照して生成する)

`generate_h3` で Tela v0.5.19 以降を使う場合、`sampler` には `res_2s` も指定できます。`audio: "forced"` のときに `audio_window` で参照音声を固定する区間をミリ秒で指定できます。[指定例](usage.md#minimax-h3-で短い動画を生成する)

`get_job_progress.phase` は、キュー待ち `queued`、呼び出し送信中 `dispatching`、GPU割り当て確認待ち `waiting_for_gpu`、ワーカー初期化中 `initializing`、実行中 `executing`、結果保存中 `saving`、終了 `finished` を表します。段階を特定できない場合は `unknown` です。終了時の成否は `status` で確認します。

H3 動画の実行中は `progress` に `{"node":"1","value":65,"max":100,"unit":"percent"}` のように tela の生成率が入ります。MP4 を取得できるのは保存が終わって `status` が `completed` になった時点です。途中で止めるには、生成受付時と同じ `prompt_id` を `cancel_job` に渡します。

Modal側の状態は反映が遅れる場合があります。割り当ての原因が不明なときは `allocation_wait_reason: "unknown"` を返します。`logs_status` は指定条件のログが未到着なら `no_logs_yet`、取得失敗なら `unavailable`、呼び出しIDが未発行または保存期間終了で欠けていれば `no_call` です。認証情報を検出したログ本文は `[REDACTED]` と表示し、各本文は最大2,048文字に制限します。

`get_modal_billing` はUTCの対象月と取得時刻を返します。金額は小数の精度を保つ文字列です。`estimated_remaining_usd` は設定した月額枠から当月適用済みクレジットを引いた推定値で、取得不能時は `null` と `estimate_unavailable_reason` を返します。ストレージなどの控除も `adjustments_usd` で個別に確認できます。

`cancel_requested` は「停止要求を受け付けた」という意味で、停止完了ではありません。同じ `prompt_id` を `queue` または `get_job_progress` で確認します。キュー全消去や全GPUへの割り込みツールはありません。

`enqueue_workflow` の受付で通信が切れた場合や、本人が外部送信を承認した後の結果を取得する場合は、同じ `request_id`、同じ `workflow`、同じGPU指定で再送します。省略と `auto` は同じ料金優先の指定です。料金優先と速度優先を変更する場合も、新しい `request_id` を使います。承認待ちの段階ではジョブも GPU 呼び出しもありません。承認は1つのグラフと素材にだけ有効で、内容を変更した場合は新しい `request_id` を使います。[利用者が行う承認操作](usage.md#外部サービスを使うときの承認)も参照してください。

| 時間の項目 | 意味 |
| --- | --- |
| `execution_seconds` | ComfyUI の実行記録による時間 |
| `elapsed_seconds` | 待機を含めた、ジョブ受付からの経過時間 |
| `worker_seconds` | 準備・出力保存を含めた CPU/GPU 実行ワーカーの処理時間 |

## 出力を受け取る（5ツール）

| ツール | 主な引数 | できること・返るもの | 実行先 |
| --- | --- | --- | --- |
| `list_outputs` | `prompt_id`、任意で `offset`・`limit` | 通常保存された出力の `filename`・`subfolder`・種類・検査／対応素材の再利用用 `index`。GLB/SPZは `kind: "3d"`。一時出力と `.split-temp` は除外 | 配信用 CPU |
| `get_image` | `filename`、任意で `subfolder` | 8 MiB 以下の PNG・JPEG・WebP を MCP 認証でチャット内表示。上限超過時は閲覧リンクがあれば返し、なければファイル情報だけを返す | 配信用 CPU。ビューアHTML自体はWorker |
| `get_audio` | `prompt_id`、任意で `index`・`byte_offset`・`chunk_bytes` | 最大 64 MiB の MP3・WAV・FLAC・Ogg・Opus を MCP 認証でチャット内再生。再生・保存用のリンクは応答に `url` がある場合にだけ案内。上限を超えても本人用コピーはリンクなしで分割取得可能 | 配信用 CPU。プレイヤーHTML自体はWorker |
| `get_video` | `prompt_id`、任意で `index`・`byte_offset`・`chunk_bytes` | 最大128 MiBのMP4をMCP認証の非公開分割取得で再生。サイトへの追加ログインは不要。上限超過・Range非対応の原本は明示的に開いてブラウザ認証で取得する。バイナリ取得は `byte_offset: 0` から | 配信用 CPU。プレイヤーHTML自体はWorker |
| `get_3d` | `filename`、任意で `subfolder` | 通常保存された GLB メッシュ／SPZ Gaussian splat の形式・MIME・サイズと 3D ビューアー。閲覧 URL は取得できた場合のみ。チャット内表示は最大 128 MiB | 配信用 CPU。ビューアーHTML自体はWorker。生成しない |

3D対応前に控えた `list_outputs` のindexは再利用せず、一覧を取得し直してください。3D出力が追加されたジョブでは、画像・音声・動画のindexが変わる場合があります。

`get_3d` には `list_outputs` のファイル名とサブフォルダを渡します。一時出力・`.split-temp` は対象外です。ビューアーは MCP 認証で分割取得し、読み込み後は URL がなくても「ファイルを保存」を使えます。ホストの CSP・WebGL 制約などで表示できない場合は、応答に `url` があるときだけリンクを案内します。ブラウザでの自動表示も 128 MiB までです。ツールの成功だけで表示成功とは判断しません。

`get_audio` の `index` は再生に対応した音声だけ、`get_video` の `index` はMP4だけを数えた0始まりの番号です。`list_outputs` が音声・動画の行に返す `media_index` をプレイヤーに渡します。`null` は、その出力をプレイヤー番号で特定できなかったことを示します。行の `index` は全種類を通した番号で、`reuse_output` と `inspect_media` に渡します。

CLIで音声・動画の全バイトを取る場合は `byte_offset: 0` から開始し、返った `next_offset` を次の `byte_offset` に指定して、`null` まで続けます。`chunk_bytes` は最大4 MiBです。ダウンロード・再生失敗時は同じ出力の取得を再試行し、生成をやり直しません。ブラウザ用リンクにはログインが必要で、公開URLではありません。

`prompt_id` による取得はジョブ記録の保持期間に従います。記録が期限切れでも通常保存された原本が残っていれば、ファイル名を指定した `get_image`・`get_3d` やブラウザの `/view` では取得できます。

本人が原本の取得を希望し、プレイヤーを表示できず再生リンクも見えない場合は、同じ `prompt_id` の `list_outputs` からファイル名を取得し、`https://<SPLIT_PUBLIC_HOST>/view?type=output&filename=…&subfolder=…` を案内します。`filename` と `subfolder` はそれぞれ URL エンコードします。ブラウザでログインすると再生・保存できます。動画から音声だけを抽出する機能はありません。

GLB/SPZも、ブラウザからの `/view` への通常のページ遷移では認証付きビューアーを返し、`/api/view` は原本バイトを返します。重みの取得や推論環境の追加設定は不要です。

## モデルを探す・追加する・退避する（5ツール）

| ツール | 主な引数 | できること・返るもの | 実行先・保存への影響 |
| --- | --- | --- | --- |
| `list_models` | 任意で `source: storage / runtime`・`category`・`query`・`offset`・`limit` | カテゴリ、またはその中の一覧。既定の `storage` はファイル名・サイズ・更新日時。`runtime` はComfyUIの選択肢 | `storage` は配信用 CPU、`runtime` は ComfyUI CPU。重みをロードして動作試験はしない |
| `inspect_model` | `path`、任意で `request_id` | サイズと全体のSHA-256による `version`。大きいファイルは追跡用 `request_id` | ComfyUI CPU。内容を読み出してハッシュ計算するが変更しない |
| `add_model` | `repo`・`file`・`category`・`request_id`、任意で `revision`・`sha256` | Hugging Faceの1ファイルを追加。結果は `get_admin_operation` で確認 | ComfyUI CPU → モデル取得 CPU。既存ファイルは上書きしない |
| `remove_model` | `path`・`version`・`request_id` | 確認した1ファイルをローダーの対象から退避。再帰削除ではない | ComfyUI CPU。ファイル変更を検知したら拒否。実行中ジョブがある間は退避しない |
| `restore_model` | `removal_id`・`request_id` | 退避済みの1ファイルを復元。`removal_id` は削除時の `request_id`、`request_id` は新しい復元用ID | ComfyUI CPU。新しく同名ファイルがある場合は上書きしない |

**保存一覧と選択肢の違い**：`storage` は「Volumeに何があるか」、`runtime` は「ComfyUIのモデルを選ぶ欄に何が表示されるか」です。保存されている全ファイルをComfyUIが使えるとは限りません。どちらも生成はせず、GPUを起動しません。

`list_models` でLoRAの保存ファイルを見る例：

```json
{"source":"storage","category":"loras","query":"portrait","limit":20}
```

ComfyUIのLoRA選択肢を確認する例：

```json
{"source":"runtime","category":"loras","query":"portrait","limit":20}
```

モデルを追加するカテゴリは `list_models` の結果から選び、追加形式や認証の条件は[管理手順](setup.md#モデルの取得元と上流版の更新)を参照してください。

## ノード・実行環境を管理する（8ツール）

| ツール | 主な引数 | できること・返るもの | 実行先・保存への影響 |
| --- | --- | --- | --- |
| `list_nodes` | 任意で `query`・`offset`・`limit` | 現在の環境で登録されているノードクラス名・表示名・カテゴリ | ComfyUI CPU。詳しい入力仕様は `create_workflow(node_info)` |
| `search_custom_nodes` | `action: search / details`。検索は `query`、詳細は `id` | 公開Comfy Registryのパック候補・リリース情報 | ComfyUI CPU → artokun → Registry。インストールしない |
| `get_split_status` | なし | 稼働版 `active`、候補 `candidate`、GPU台数、処理・Managerキューの状態 | ComfyUI CPU。GPUは起こさないが、この照会自身がCPUを起こす |
| `prepare_environment` | `active`・`request_id` | 指定した稼働版の検証用コピーを非同期で準備。`get_admin_operation` の完了結果から `candidate` を取得 | ComfyUI CPU。準備中・候補がある間は通常の生成受付を止める |
| `change_node` | `candidate`・`action: install / update`・`node`・`request_id`。`install` は任意で `version` | 指定したRegistryパックを候補環境にインストール・更新 | ComfyUI CPU。候補のコード・依存を変更。稼働版はまだ切り替えない |
| `apply_environment` | `candidate`・`request_id` | 候補をCPU/GPUで検証し、成功時だけ稼働版に切り替える | **ComfyUI CPUとGPU**。画像生成を依頼しなくても検証でGPUを起こす |
| `discard_environment` | `candidate`・`request_id` | 指定した非稼働の候補を破棄 | ComfyUI CPU。稼働版は維持 |
| `get_admin_operation` | `request_id` | 指定した管理操作の進行状態・結果・エラー | ComfyUI CPU。対象の操作を新たに作らない |

管理操作は `running` を完了と見なさず、同じ `request_id` で `completed / failed / unknown` を確認します。`unknown` は結果未確認なので、対象の状態を調べてから次の操作を決めます。`get_split_status` の定期呼び出しではCPUが止まらないため、0台になったか調べる場合はModalの管理画面・管理APIを使います。

## IDとページ送り

| 項目 | 何に使うか | 再試行時の扱い |
| --- | --- | --- |
| `request_id` | 生成受付、または管理操作1件の識別キー | 同じ内容の再試行は同じキー。別の生成・別の内容は新しいキー。同じキーで内容を変えると競合 |
| `prompt_id` | 受付済みの生成ジョブを追跡 | 状態・取消・履歴・出力の取得に同じIDを使う |
| `upload_id` | 素材1ファイルの分割転送 | 中断・部分再送・確定まで同じIDを使う |
| `candidate` | ノード変更の検証用環境 | 返された正確な版を指定。古い版なら状態を再取得 |
| `version` | 退避前に確認したモデルのSHA-256 | `inspect_model` の値をそのまま `remove_model` に渡す |

一覧で `next_offset` が返った場合、その値を次の `offset` に指定します。`null` なら末尾です。`get_workflow(list)` は保存名の一覧、`get_history` は直近の履歴を返し、どちらも `offset` は受け付けません。

`get_history` で `prompt_id` を省略すると、配信用 CPU は直近の対象件数を `limit`（1〜100、既定25）で絞ります。`SPLIT_MEDIA_ORIGIN` が未設定の場合は `limit` を省略してください。上流の `list` は最新の1件だけを返し、`diagnose` の検索範囲も `limit` では変わりません。

## プレイヤー・ビューアー専用の内部ツール（3件）

| ツール | 引数 | 用途・実行先 |
| --- | --- | --- |
| `read_audio_part` | `prompt_id`・`byte_offset`、任意で `index`・`chunk_bytes` | 音声プレイヤー用。サイズ指定を省略すると128 KiBずつ取得 |
| `read_video_part` | `prompt_id`・`byte_offset`、任意で `index`・`chunk_bytes` | 動画プレイヤー用。サイズ指定を省略すると512 KiBずつ取得 |
| `read_3d_part` | `filename`・`byte_offset`、任意で `subfolder`・`etag`（継続時は必須）・`chunk_bytes` | 3Dビューアー用。サイズ指定を省略すると512 KiBずつ取得。最初のETagを全取得のIf-Rangeに使い、版が変われば中止 |

制作画面は先頭のデータでサイズと配信元を確認してから、残りを1回最大1 MiB、同時に最大4件取得します。取得位置と長さを検証し、元の順に結合します。バイト列はアプリ専用の `_meta` にだけ格納します。動画の赤入れ用の `read_split_review_part` も同じ上限で原本を読みます。

プレイヤー・ビューアーのHTML取得はMCPリソースで、ツール数には含めません。HTMLだけならWorkerで応答します。プレイヤーが使えない場合も、`get_audio`・`get_video` はリンクの有無にかかわらず部分取得を利用できます。

## 任意の外部配信が有効な場合

`MEDIA_DELIVERY` 設定時、`get_image`・`get_audio`・`get_video`・`get_3d` は本人用コピーを照会し、欠落時だけ作成します。`get_job_progress` はcompleted時に最大4出力の `outputs` と `outputs_next_offset` を返し、続きは `outputs_offset` を渡します。pendingの項目は同じページを再試行し、生成を再投入しません。`list_outputs` は準備済みコピーの情報を加えるだけで転送しません。

共有リンクの作成に失敗しても、本人用コピーを取得できれば `delivery_status: "ready"` と `share_error` を返します。このとき `url` と `share_expires_at` はありません。コピーを取得できない場合は理由と、再試行できる場合は待ち時間を返します。通常の閲覧から原本へ自動で切り替えません。

8 MiB を超える画像で共有リンクを発行できなかった場合、`get_image` は `delivery: "metadata"` を返します。応答に画像本体は含まれず、画像の分割取得もできません。この場合や、音声プレイヤー・3D ビューアーが使えず URL もない場合は、本人に原本の取得を希望するか確認します。

本人が原本を指定したときだけ、上記4ツールに `delivery_route: "original"` を渡します。CLI で音声・動画を分割取得する場合は、初回の `delivery_ref` または `delivery_route` を変更せず引き継ぎます。両方を同時には指定できません。コピーの版が変わった場合や参照を失った場合は `byte_offset: 0` からやり直します。

内部プレイヤーの `read_audio_part`、`read_video_part`、`read_3d_part` は先頭から参照または経路が必要です。指定のない旧プレイヤーには `delivery_reference_required` を返します。最新のプレイヤーで作品を開き直してください。3D 原本の継続取得には `etag` も必要です。詳細は[アダプタ契約](../design/media-delivery-adapter-plan.md)を参照してください。

外部配信が有効な `list_outputs` は1ページ最大32件に制限し、`next_offset` で続ける。原本HEAD、24件ずつのlookup、認証・起動確認を合わせて [Workers Freeのサブリクエスト上限](https://developers.cloudflare.com/workers/platform/limits/#subrequests) に収めるための上限であり、登録・転送は行わない。


### 動画の赤入れ

ChatGPT で動画の赤入れを頼むと、`open_split_video_review` が Split の原本を開きます。`prompt_id` と `get_video` の動画番号 `index`（既定0）、または `list_outputs` の全種類共通番号 `output_index` を指定できます。WebM は `output_index` で選べます。赤入れ画面は Split Worker に同梱されています。時間範囲・図形・コメントを付けて、選んだ指示と参照フレームを現在の会話に送れます。

Media 未設定のダッシュボードでは、WebM や動画番号を特定できない MP4 を選ぶと、従来どおり赤入れ画面でプレビューします。Media を設定した場合は、設定不備があるときも「動画に赤入れ」を押すまで赤入れ画面を開きません。

動画は既存の Split 認証を使って読み込みます。128 MiB 超や Range 非対応の原本では、ブラウザーの Split ログインとストリーム再生を使用します。赤入れを開いた時点の ETag を各読み込みで照合します。同名の動画が差し替わった場合は赤入れを開き直してください。ブラウザーがフレームの取得を制限する場合は、時間・図形・コメントを会話に送れます。

管理画面と下書きを共有したい場合に限り、`MEDIA_DELIVERY` と配信先の動画レビュー API を設定します。画面から共有を選ぶと、その動画の原本バージョンに対応する下書きに接続します。共有先が停止していても、Split での編集とチャットへの送信は利用できます。
