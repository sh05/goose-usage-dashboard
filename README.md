# goose AI Usage Dashboard

ChatGPT (Codex) / Claude / Google AI Pro (Antigravity) の **5 時間枠と週間枠の使用率・リセット時刻**を 1 つのダッシュボードにまとめる、[goose](https://github.com/block/goose) 用の MCP App 拡張と CLI です。

*An MCP App extension and CLI for goose that shows 5-hour and weekly usage windows for ChatGPT (Codex), Claude and Google AI Pro (Antigravity) in one dashboard. Python standard library only; every path, URL and host can be injected at runtime via CLI flags or `AI_USAGE_*` environment variables.*

| サービス | 取得元（既定） | 必要なもの |
|---|---|---|
| ChatGPT | `chatgpt.com/backend-api/wham/usage`（Codex の 5 時間枠・週間枠） | goose の ChatGPT ログイン、または `codex login` |
| Claude | `api.anthropic.com/api/oauth/usage`（5 時間枠・週間枠） | Claude Code へのログイン（macOS キーチェーンまたは認証情報ファイル） |
| Google AI Pro | 主系: Antigravity CLI（`agy usage --json` / `agy -p "/usage" --output-format json`、グループ別の 5 時間枠・週間枠）。フォールバック: 起動中の Antigravity アプリのローカル API（`RetrieveUserQuotaSummary` → モデル別クォータ） | `agy` のログイン（アプリ未起動でも取得可）。`agy` が使えない場合は Antigravity アプリの起動 |

- 依存なし（Python 3.9 以上の標準ライブラリのみ。macOS の `/usr/bin/python3` で動く）
- **トークンのリフレッシュはしません。** 各 CLI のログイン状態を壊さないためです。期限切れなら各ツールで再ログインしてください。
- 取得に失敗したときは、前回成功したデータを「古いデータ」として表示します（キャッシュは `--cache-dir`）。
- **メールアドレスは既定で出力しません。** 必要なら `--include-email`。

> ⚠ 使用量 API はいずれも非公開のエンドポイントで、予告なく変わる可能性があります。各サービスの利用規約は利用者自身で確認してください。このツールは各社とは無関係です。

## 使い方

```sh
git clone https://github.com/sh05/goose-usage-dashboard.git
cd goose-usage-dashboard
python3 -I server.py --check-auth   # 各サービスの認証状態
python3 -I server.py --print        # 最新スナップショットを JSON で出力
python3 -I server.py                # 引数なし（設定の引数だけでも可）で MCP サーバー (stdio)
```

### goose に登録する

[`examples/goose-config.yaml`](examples/goose-config.yaml) を `~/.config/goose/config.yaml` の `extensions` に追加します。チャットで「AI の使用量を見せて」と頼むと、`get_ai_usage` の結果としてダッシュボードがインライン表示されます。

### goose の Apps 画面に置く

`build_app.py` が、最新スナップショット入りの HTML を `--out`（既定 `~/.local/share/goose/apps/ai-usage-dashboard.html`）に書き出します。定期的に更新するには [`examples/launchd.plist.template`](examples/launchd.plist.template) を使います。

Apps のアプリは `apps` 拡張に紐づくため、`get_ai_usage` を直接呼べません（provider が claude-code の場合、外部拡張は goose 本体ではなく claude CLI 側で動くため）。代わりに自分自身の HTML を `resources/read` で読み直してデータを得ます。

## 設定

すべての値は**コマンドライン引数 > 環境変数 > 既定値**の順で決まります。MCP サーバーとして使う場合は、goose の設定の `args` か `envs` で渡します。

| 引数 | 環境変数 | 既定値 | 内容 |
|---|---|---|---|
| `--providers` | `AI_USAGE_PROVIDERS` | `chatgpt,claude,google` | 取得するサービス（カンマ区切り。chatgpt,claude,google） |
| `--cache-dir` | `AI_USAGE_CACHE_DIR` | `~/.cache/goose-usage-dashboard` | 前回成功値のキャッシュを置くディレクトリ |
| `--http-timeout` | `AI_USAGE_HTTP_TIMEOUT` | `15.0` | HTTP・CLI 実行のタイムアウト（秒） |
| `--min-fetch-interval` | `AI_USAGE_MIN_FETCH_INTERVAL` | `30.0` | この秒数以内の再取得はキャッシュを返す |
| `--chatgpt-usage-url` | `AI_USAGE_CHATGPT_USAGE_URL` | `https://chatgpt.com/backend-api/wham/usage` | ChatGPT (Codex) の使用量 API の URL |
| `--goose-chatgpt-tokens` | `AI_USAGE_GOOSE_CHATGPT_TOKENS` | `~/.config/goose/chatgpt_codex/tokens.json` | goose の ChatGPT トークンファイル |
| `--codex-home` | `AI_USAGE_CODEX_HOME` | `~/.codex` | Codex CLI のホーム（auth.json を探す） |
| `--claude-usage-url` | `AI_USAGE_CLAUDE_USAGE_URL` | `https://api.anthropic.com/api/oauth/usage` | Claude の使用量 API の URL |
| `--claude-keychain-service` | `AI_USAGE_CLAUDE_KEYCHAIN_SERVICE` | `Claude Code-credentials` | Claude Code の認証情報を探す macOS キーチェーンのサービス名 |
| `--claude-credentials-file` | `AI_USAGE_CLAUDE_CREDENTIALS_FILE` | `~/.claude/.credentials.json` | キーチェーンにない場合に読む Claude の認証情報ファイル |
| `--agy-bin` | `AI_USAGE_AGY_BIN` | `agy` | Antigravity CLI (`agy`) のコマンド名またはフルパス |
| `--google-source` | `AI_USAGE_GOOGLE_SOURCE` | `auto` | Google 使用量の取得元（`auto`: CLI → App フォールバック / `cli` / `app`） |
| `--antigravity-daemon-dir` | `AI_USAGE_ANTIGRAVITY_DAEMON_DIR` | `~/.gemini/antigravity/daemon` | App ローカル API フォールバック用：Antigravity の `hub_*.json` があるディレクトリ |
| `--antigravity-host` | `AI_USAGE_ANTIGRAVITY_HOST` | `127.0.0.1` | App ローカル API フォールバック用：Antigravity のローカル API のホスト |
| `--locale` | `AI_USAGE_LOCALE` | `ja` | App ローカル API フォールバック用：Antigravity API に渡す locale |
| `--include-email` / `--hide-email` | `AI_USAGE_INCLUDE_EMAIL` | 出さない | API が返すメールアドレスを出力に含めるか |
| `--out`（build_app.py のみ） | `AI_USAGE_APP_OUT` | `~/.local/share/goose/apps/ai-usage-dashboard.html` | Apps 用 HTML の出力先 |

例：

```sh
# Claude と ChatGPT だけ、キャッシュを別の場所に
python3 -I server.py --print --providers claude,chatgpt --cache-dir /tmp/usage-cache

# 環境変数で渡す
AI_USAGE_PROVIDERS=google AI_USAGE_ANTIGRAVITY_HOST=127.0.0.1 python3 -I server.py --print
```

## 開発

```sh
python3 -I -m unittest discover -s tests   # ネットワークに出ない単体テスト
```

## ライセンス

[Apache License 2.0](LICENSE)

## 常駐 exporter（HTTP / ファイル）

`exporter.py` はバックグラウンドで定期取得し、リクエストごとに上流 API を呼びません。Python 標準ライブラリだけで動作します。

```sh
python3 -I exporter.py --host 127.0.0.1 --port 9477 --interval 120 \
  --app-file "$HOME/.local/share/goose/apps/ai-usage-dashboard.html" \
  --prom-file "$HOME/.cache/goose-usage-dashboard/usage.prom" \
  --json-file "$HOME/.cache/goose-usage-dashboard/usage.json"
```

- `/` ダッシュボード、`/metrics` Prometheus テキスト、`/usage.json` JSON、`/healthz` は取得ワーカーの生存・更新状態を確認（異常時 HTTP 503）。
- `--host 0.0.0.0` で LAN の IPv4 インターフェースからアクセスできます。**認証・TLS はありません。LAN 内の接続可能な人は使用量を閲覧できます。信頼できるネットワークとファイアウォールで制限し、インターネットに公開しないでください。** 機微なネットワークでは localhost や認証付きプロキシを使用してください。
- メールアドレスは既定で非公開。`--email claude=you@example.com` のように表示用の値を指定すると、HTML と JSON に含まれ、LAN からも見えます。この引数は認証やアカウント選択には使いません。`--include-email` は API から得たアドレスも公開します。引数はプロセス一覧から見えることにも注意してください。
- `--prom-file` / `--json-file` / `--app-file` は省略可。ファイルは置換方式で更新されます。既存の `build_app.py` の定期実行と同時に有効にしないでください（重複取得防止）。goose MCP からの直接取得や CLI `--print` / `--check-auth` は別プロセスであり、追加の API リクエストを発生させます。
- `ai_usage_provider_up`、`ai_usage_provider_status` と `ai_usage_provider_last_success_timestamp_seconds` で取得失敗・古さを確認できます。古い使用率は `stale="true"` で出力されます。`/healthz` の成功は上流の取得成功を意味しません。各サービスの取得成否は `ai_usage_provider_up` を確認してください。
- OTLP Push は **未実装** です。`--otlp-endpoint` を指定すると起動エラーになります。OTLP が必要なら既存の Prometheus 対応 Collector で `/metrics` を収集・転送できます。
- ログインが必要な場合はダッシュボードに案内を表示します。端末から `python3 -I server.py --check-auth` でも確認できます。ChatGPT は `codex login`、Claude は `claude`、Google は `agy` でログインしてください（`agy` が使えない場合は Antigravity アプリを起動してログインするとローカル API にフォールバックします）。ログイン操作やトークン更新は本プログラムが代行しません。

取得処理の例外はログに記録し、次の周期に再試行します。ワーカーが停止または長時間ハングした場合、プロセスを終了します。LaunchAgent の `KeepAlive` などのプロセス監視と併用してください。

macOS の LaunchAgent の例は `examples/exporter.launchd.plist.template` を参照してください。Nix や Homebrew 等で `agy` が LaunchAgent の既定 `PATH` 外にある場合は、`--agy-bin` または環境変数 `AI_USAGE_AGY_BIN` にフルパスを指定してください。ログイン中のユーザーセッションで実行されるため、ログアウト中や Mac のスリープ中は更新されません。LAN アクセスには macOS のファイアウォール設定も確認してください。
