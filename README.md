# sigil-orchestra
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
