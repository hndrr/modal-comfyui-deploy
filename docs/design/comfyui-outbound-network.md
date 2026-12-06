# ComfyUI の外向き通信をどこで制御できるか

## 現行の Split 構成

MCP から workflow を投入すると、gateway はインストール済みノードの定義から既知の外部 API を識別する。対応する API を呼ぶジョブは、送信先と送る素材の本人承認を待つ。送信内容を判定できない API ノードは受付時に拒否する。通常のカスタムノードには Python コードとして直接通信する能力があり、生成用 CPU・GPU の Modal Function に外向き通信を遮断する設定はない。ブラウザからの操作、ノードの import、インストールフックの通信まで MCP の承認が仲介するわけではない。[MCP の実装](../../comfy_split/mcp_policy.py)・[Modal の実行設定](../../splitapp.py)・[本人承認の適用条件](../mcp/setup.md)

既存モデルの一括検査では、読み取り専用のモデル Volume をマウントした CPU Function に `block_network=True` を指定する。配布元照合でも、重みを読む CPU は同じ構成にする。外部メタデータを取得する CPU にはモデル Volume を渡さず、Hugging Face に送るのはリポジトリ名とコミットだけにする。[静的検査](../../scripts/audit_models.py)・[配布元照合](../../scripts/audit_model_provenance.py)

## 先行実装の比較

| 実装 | 制御する範囲 | この構成での使いどころと制約 |
| --- | --- | --- |
| ComfyUI-NetSan | Python の socket 接続を拡張名・宛先ごとに記録する。監視が既定で有効。遮断は任意で、宛先の許可リストを持てる。 | 検証環境で通信元を調べる用途に合う。フックが有効になるのは NetSan のロード後。先に読み込まれたノードの import 中の通信、ネイティブコードや別プロセスの通信は観測範囲外で、ログが空でも通信の有無は判断できない。[上流の実装と制約](https://github.com/retrodiffuse/ComfyUI-NetSan/tree/6bbc4dc1b788386923d8c0450ab3185baafb4c0b) |
| ComfyUI 標準の起動フラグ | `--offline` はブラウザの CSP を制限し、Partner Nodes を無効にする。`--disable-partner-nodes` はそのノードのロードを止める。 | UI からの外部読み込みや公式 API の利用を止めたい場合に使える。サーバーの Python プロセスには別途ネットワーク制御が必要。[公式の起動フラグ](https://github.com/Comfy-Org/docs/blob/main/development/comfyui-server/startup-flags.mdx) |
| nodesafe / ComfyGuard | nodesafe は導入前のノードを検査する。ComfyGuard はインストール済み環境を読み取り、設定と指摘事項をレポートにする。 | 導入前の選別や設定監査に使える。実行時の通信を強制的に止める機能は提供していない。[nodesafe](https://github.com/neuregex/nodesafe)・[ComfyGuard](https://github.com/joosthel/ComfyGuard) |
| Modal Function | `block_network=True` がコンテナ単位で外向き通信を遮断する。`restrict_modal_access=True` は Modal リソースへのアクセスを制限する別の設定。 | 現行の Function 構成で、ネットワークを必要としない生成を隔離する候補。外部 API や初回自動ダウンロードを伴うノードはそのままでは動かない。[Restricted Functions](https://modal.com/docs/guide/restricted-access) |
| Modal Sandbox | CIDR による許可と、TLS/443 のドメイン許可リスト（Beta）を提供する。ドメイン判定は TLS の SNI を使い、HTTP の `Host` ヘッダー・URL パス・本文は検査しない。共有 TLS エンドポイントではドメインフロンティングの余地があるため、HTTP の宛先まで制限する場合は Sidecar プロキシで検証する。部分許可時の DNS にも制約がある。 | 設計時に確認した Modal SDK 1.6.4 の `App.function` に Sandbox のドメイン許可リスト引数はない。限定的な外部接続を認める実行先を別途用意する場合の候補。[Sandbox のネットワーク仕様](https://modal.com/docs/guide/sandbox-networking)・[SDK の Function 定義](https://github.com/modal-labs/modal-client/blob/cf154c11126e5f184c5a1a11d8c3604887247674/py/modal/app.py) |
| Stripe Smokescreen | 認証済みのクライアントごとに HTTPS CONNECT の宛先を許可するプロキシ。 | 通信先が複数サービスにまたがる場合の候補。強制にはコンテナから直接インターネットに出る経路も閉じる必要がある。HTTPS プロキシだけではジョブごとの送信内容の承認を代替できない。[Smokescreen](https://github.com/stripe/smokescreen) |

## 次に検証する構成

最初の候補は、外部 API を使わない生成を、モデルを事前配置したネットワーク遮断済みの Modal Function で実行すること。モデル・ノードの取得は別の CPU で行う。外部 API を使うジョブでは、承認された送信だけを扱う信頼済みの実行経路に認証情報を渡す。同じプロセスに通常のカスタムノードとプロバイダーの秘密を同居させると、許可ドメインを設定してもジョブごとの送信内容までは制限できない。

採用判断の前に、隔離した検証環境で、事前配置したモデルによる生成、Volume への出力とジョブ完了通知、管理下の宛先への無害な直接通信の拒否、承認済み API の動作をそれぞれ確認する。ここで比較した生成経路の変更は設計候補であり、本番での通信観測や遮断試験は今回の調査には含めていない。
