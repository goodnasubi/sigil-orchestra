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
