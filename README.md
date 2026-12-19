# sigil-orchestra

> **English summary** — Container orchestration (Kubernetes-like) built on Sigil: workflow definitions and state machines for coordinating Sigil components.
>
> Stage 1 (workflow definition and state machine, in-memory) implemented per ADR 0072; see the Japanese README for the current scope.
>
> Most documents in this repository are in Japanese. AI agents: start with [llms.txt](llms.txt) for a machine-readable summary (what this is, how to try it, constraints, what to read next). The Japanese text below is authoritative.

Container orchestration (Kubernetes-like) built on Sigil

## ドキュメント

- [魔法陣ダッシュボードの設計](docs/magic-circle-dashboard.md)

## 第1段 — ワークフロー定義と状態機械

`sigil/orchestra.sigil` は [ADR 0072 の第1段](https://github.com/goodnasubi/sigil/blob/1b77e84b5364f6ee4273d6de901e38dbb967716e/docs/decisions/0072-orchestra.md) のインメモリ実装です。

```json
{
  "workflow_id": "publish",
  "steps": [
    {
      "step_id": "prepare",
      "target": {"type": "summon", "name": "prepare"}
    },
    {
      "step_id": "publish",
      "depends_on": ["prepare"],
      "target": {"type": "queue", "name": "publish"},
      "input": {"value": "$.steps.prepare.output.value"},
      "timeout_seconds": 30,
      "retry": {"max_retries": 3, "initial_delay_ms": 1000, "backoff_factor": 2}
    }
  ]
}
```

- `parse_workflow` は最大 512 KiB の JSON を受け付けます。`steps` は 1〜64 件、ID は英数字とハイフンで 1〜64 文字です。未知の構造フィールド、重複 ID、重複・未定義の依存先、循環参照はエラーになります。
- `target` の必須フィールドは、`summon` と `queue` が `type` と `name`、`http` が `type` と `url`、`process` が `type` と `name` と `operation` です。各フィールドは空でない文字列です。`depends_on` を省略すると依存先は空になります。`input` は省略可能な JSON オブジェクトで、`Workflow.input` から取得できます。
- タイムアウトは 1〜3600 秒で既定は 30 秒です。再試行の各数値は整数で、`max_retries` は初回を除き 0〜5 回、`initial_delay_ms` は 1〜3,600,000 ミリ秒、`backoff_factor` は 1〜10 です。既定値は上の例と同じです。
- `Run.poll(now_ms)` はトポロジカル順に一度に一つの試行を返します。呼び出し元は単調非減少のミリ秒時刻を渡し、`Run.complete` にステップの添字、試行番号、結果、時刻を返します。期限ちょうどの完了はタイムアウトが優先されます。一時的失敗とタイムアウトの待機時間は、検知時刻を起点に初期遅延へ係数を順に掛けます。恒久的失敗や再試行の枯渇で Run は失敗し、未開始ステップをスキップします。
- 成功した試行の JSON 出力は 1 ステップあたり 256 KiB、Run 全体で 1 MiB まで保持します。入出力の参照解決と実行対象への呼び出しは呼び出し元が担当します。

`scripts/check.sh` は完全なコミット SHA に固定した Sigil コンパイラと同梱標準ライブラリを使い、整形・型検査とモックステップのテストを SIR 評価器およびネイティブ実行で確認します。第1段の Sigil コードは外部ライブラリに依存しません。

## 第3段 — 外部実行と部品監視

- `orchestra_external.invoke_summon` は `summon` の Dispatch から `POST /functions/<name>` を組み立てます。呼び出し元は、接続先・認証・I/O の期限を設定した HTTP 送信関数を渡します。送信関数は JSON 本文と試行 ID を受け取ります。成功応答の本文は出力となり、接続障害・408・429・5xx は一時的失敗になります。
- `enqueue_step` は Herald のジョブキューに `{"step_run_id":"…","reply_queue":"…","input":{}}` を投入します。ワーカーは試行 ID をそのまま使い、事前に設定された返信キューに `{"step_run_id":"…","status":"ok","output":{}}` を送ります。失敗時は `status` を `retry` または `failed` にして `output` を省略します。ジョブを重複受信した場合は試行 ID で冪等に処理します。
- `receive_completion` でイベントをリースし、`completion_outcome` で試行 ID を照合します。共有の返信キューでは、消費側が試行 ID に対応する Dispatch にイベントを振り分けます。`complete_step` で Run の状態を保存した後に `acknowledge_completion` を呼びます。保存後の再配信時は、保存済みの状態から処理済みと確認できたイベントを ACK できます。
- `orchestra_process` は部品ごとのレプリカ数と再起動・ヘルスチェックの方針を `sigil-container` に宣言します。ホストは単調時計に基づき `supervise` を定期的に呼び出します。現在の固定版で公開されている調整ループの実行先は `ModelRuntime` です。実 OCI 上の起動・停止・ヘルスプローブには、同じ調整ループに接続できる実ランタイムが必要です。
- `scripts/check.sh` は、固定版の Summon HTTP 入口、実ループバック TCP 上の Herald、Container の調整モデルを使って境界を検証します。プロセスの異常終了からの待機・再起動・上限到達、正常終了時の非再起動、およびヘルスチェック異常を確認します。
- `completion_outcome` は、まず `step_run_id` だけを調べて宛先を判定します。他の試行宛てのイベントは、ほかのフィールドに未知・重複・不正があっても `None` を返し、共有の返信キューの他の Dispatch を巻き込みません。自分宛てのイベントでは、未知のフィールド、`step_run_id`・`status`・`output` の重複、`status` と `output` の不整合を `InvalidEvent` にします。JSON として読めない、オブジェクトでない、`step_run_id` がない、`step_run_id` が重複しているイベントは宛先を決められないため `InvalidEvent` です。
- 照合できず ACK されないイベント（`None` を返したもの、`InvalidEvent` になったもの）の扱いは呼び出し側の責務です。この層は ACK も破棄もしません。リースが切れると再配信されるため、呼び出し側は、期限切れによる破棄（死文化）か、キューからの取り除き（排出）を決めて実施してください。放置すると同じイベントが繰り返し配信されます。
- 成功時の出力の 256 KiB 上限（`invoke_summon` の応答本文、キューの完了イベントの `output`）は、この層では検査しません。`Run.complete` に渡す前に、呼び出し側が確実に適用してください（第1段の保持上限に任せる場合も同じです）。入力側のペイロードは `invoke_summon` と `enqueue_step` が 256 KiB で検査します。
- `start` は、再起動の上限に達した（`gave_up`）部品に対して `ProcessError.GaveUp` を返し、`run_process_step` では恒久的失敗にします。復帰には `restart` を使います。`register_component` は、`no`・`always`・`on_failure` 以外の再起動方針と負の `max_retries`・`backoff_ms` を `ProcessError.InvalidPolicy` で拒否します。
- `stop_component` は、再起動の記録を消すために `sigil-container` の内部キー `restart:<id>` を直接削除します。公開の消去 API がないための措置で、`scripts/check.sh` の `container_sha` を更新するときは、キー形式と消去 API の有無を再確認してください。
- 試験 `sigil/stage3_test.sigil` の `main` は、環境変数 `ORCHESTRA_TEST_QUEUE_DB`（Herald のデータディレクトリ）が未設定だと終了コード 72 で失敗します。固定の `/tmp` パスは使いません。`scripts/check.sh` は毎回、一時ディレクトリを設定します。

## 第4段 — HTTP API・総合監視ポータル・観測

Linux x86-64 で Git、Rustup、C リンカーを用意し、`scripts/check.sh --build-server ./orchestra-server` でサーバーをビルドします。依存の完全なコミット SHA は `scripts/check.sh` にあります。引数なしの `scripts/check.sh` は第1〜4段の試験を実行します。

`ORCHESTRA_BEARER_KEY_HEX` に Rune Auth の audience `sigil-orchestra` 用の鍵（32 バイト、小文字 hex 64 桁）を設定します。第1引数の一覧には永続データディレクトリ、`--role,主体,viewer|operator`、任意の `--component,部品名,イメージダイジェスト` を指定します。主体は Rune Auth が発行する `u` と小文字 hex 32 桁です。

```sh
./orchestra-server '[/var/lib/sigil-orchestra,--role,u0123456789abcdef0123456789abcdef,operator]'
```

- Orchestra は `127.0.0.1:${ORCHESTRA_PORT:-7480}` で待ち受けます。sigix のプロキシ設定で `/auth/` を Rune Auth、`/` を Orchestra に振り分けます。ブラウザーの公開オリジンは HTTPS にし、Rune Auth の公開オリジン設定と揃えます。
- `ORCHESTRA_RUNE_PORT`（既定 7470）は Rune Auth の `GET /auth/session`、`ORCHESTRA_ARGUS_PORT`（既定 7490）は Argus の `POST /ingest` とクエリ API のループバックポートです。ダッシュボードは `/dashboard` または `/` で開けます。
- ワーカーは `ORCHESTRA_SUMMON_PORT`（既定 7460）と `ORCHESTRA_HERALD_PORT`（既定 7450）に接続します。Summon が認証を要求する場合は `ORCHESTRA_SUMMON_BEARER` に有効なサービス用トークンを設定します。Herald の `ORCHESTRA_HERALD_REPLY_QUEUE`（既定 `orchestra-completions`）は Orchestra インスタンスごとに専用にします。
- `http` ステップは `ORCHESTRA_HTTP_STEP_PORT` で明示的に設定した `http://127.0.0.1:<port>/…` に JSON を POST します。無設定時は無効です。HTTP と Summon のステップでは `timeout_seconds` を接続後の送受信に適用し、接続自体の上限は 500 ms です。部品操作と死活監視は第3段の `sigil-container` の調整モデルに委譲します。実 OCI プロセスを制御するには、同じ調整ループに接続できる実ランタイムが必要です。

| HTTP | 必要な権限 | 処理 |
| --- | --- | --- |
| `GET /api/v1/workflows/{id}` | Viewer | 定義の取得 |
| `POST /api/v1/workflows` | Operator | 定義の登録 |
| `PUT /api/v1/workflows/{id}` | Operator | 定義の更新。対象ワークフローに未完了の Run（`Pending`、`Running`、`Paused`）が 1 件でもある場合は 409（`conflicting_definition`） |
| `POST /api/v1/runs` | Operator | `{"workflow_id":"…","run_id":"…"}` で永続キューに登録。同じ Run ID は 409、未完了の Run が 16 件のときは 503（`run_capacity_exceeded`）。終端に達した Run の履歴は 30 日間保持し、その後に削除する |
| `GET /api/v1/runs/{id}` | Viewer | Run の状態を取得 |
| `POST /api/v1/runs/{id}/cancel` | Operator | Run のキャンセル |
| `POST /api/v1/components/{name}/{start,stop,restart}` | Operator | 部品の制御 |
| `GET /api/v1/portal`・`GET /api/v1/components` | Viewer | 総合監視データ・登録済み部品の状態を取得 |

API は `Authorization: Bearer <token>` を要求します。ダッシュボードでは Bearer または Rune Auth の `__Host-sigil_session` を検証します。セッション照会の成功応答は、主体を `sub` フィールドに返します。[固定版 Rune Auth の応答実装](https://github.com/goodnasubi/sigil-rune-auth/blob/1aa36a7b571dd6ef1c211edb9514d6398c7d593d/sigil/rune_http.sigil#L801-L839)

ダッシュボードの変更操作は同一オリジンのフォームから専用ヘッダー付きの POST として送られます。無効な資格情報は 401、ロールに許可されていない操作は 403 です。

観測の送信タスクは `sigil-orchestra` の構造化ログ、メトリクス、Argus の heartbeat を NDJSON で送ります。送信中にポータルのロックを保持せず、バッファが満杯になった場合は欠落数をカウンターと復旧時の警告で報告します。CI は sigix・Orchestra・Argus をループバックで起動し、HTTP の応答、セッション照会、マークアップを含むログのエスケープ、部品状態、Run の実行とキャンセルを確認します。Rune Auth のトークン発行との互換性、送信失敗後の欠落報告、最大行サイズも試験します。
