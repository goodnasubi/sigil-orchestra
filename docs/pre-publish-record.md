# Baton 第5段のセキュリティ実装記録（G2）

対象は単一ノードの sigil-orchestra。G2 の判定項目は [ADR 0020 決定 3](https://github.com/goodnasubi/sigil/blob/c8e178def6b33fe4cfc60f2977ded4b027e5412d/docs/decisions/0020-p1-security-addendum.md) に従う。Run の契約と保持期間は [ADR 0072](https://github.com/goodnasubi/sigil/blob/c8e178def6b33fe4cfc60f2977ded4b027e5412d/docs/decisions/0072-orchestra.md) を参照。

| G2 項目 | 適用範囲と確認 |
|---|---|
| 決定 1 の静的・ネイティブ定数時間検査と計測 | 適用外（Baton は暗号、署名比較、鍵導出を実装しない）。Bearer は Sigil の `web.verify_bearer` と `Secret`、ダッシュボードのセッション照合は Rune Auth を使用する。第4段の HTTP 試験で期限切れ、対象違い、不正な認証形式、権限不足を確認する。 |
| 決定 2 の短いファジング | 固定シード 7291・128 回の変異で、ワークフロー定義（依存関係を持つ種を含み、循環・未定義の依存先に到達する）、`session_id_from_cookie`、`bearer_scheme`、`path_sub`、`json_extract_string` を走らせる。結果のダイジェストを SIR 評価器とネイティブ実行で照合し、[docs/fuzz-golden-digest.txt](fuzz-golden-digest.txt) の固定値と一致しなければ `scripts/check.sh` が失敗する（パーサーや種を変えたら、結果を確認してから固定値を更新する）。HTTP フレーミング、Bearer 署名付きデータの解釈、処理系の構文・LSP、PostgreSQL・SCRAM の対象は適用外（HTTP と Bearer は固定版の入口ライブラリが担当し、処理系・LSP・PostgreSQL クライアントは Baton に含まれない）。 |
| 決定 4 の資源上限 | 定義 512 KiB、64 ステップ、ステップ出力 256 KiB、Run の一時状態 1 MiB、同時収容 16 Run を境界試験する。上限直上の定義・Run は拒否され、出力が上限を超える Run は失敗する。HTTP の転送フレーミング・接続上限、処理系・LSP・PostgreSQL の上限は適用外（各部品の守備範囲）。 |

実行の並行度は 1 である。ワークフローを進めるワーカーは 1 本だけで、複数の Run が同時に未完了でも、ステップは 1 件ずつ順に実行される。同時収容 16 Run は受付枠であり、実行の並行度ではない。

同時収容数には Pending・Running・Paused を含む。共有ポータルのロック内で受付と登録を行い、満杯なら `503` と `run_capacity_exceeded` を返す。既存 Run は終端に達すると枠を解放する。上限を適用するのは `POST /api/v1/runs` の新規受付だけである。起動時の復旧は上限を適用せず、永続化されている未完了の Run（Pending・Running・Paused）を件数にかかわらず全て再開する。その間は新規受付だけが `503` になり、未完了が 16 件を下回れば再開する（`stage5_capacity_test` が 20 件の復元で確認する）。ここでの一時状態上限は最大 16 MiB で、プロセス全体のメモリには定義・DB・HTTP・ランタイムの使用分も含まれる。

耐久試験では仮想時刻を使い、3599 秒のステップが進行中のプロセスを SIGKILL する。再起動後に成功済みステップが再実行されず、同じステップ実行 ID で再開して成功することを確認する。履歴パージは起動後と以後 1 時間ごとに走り、完了から 30 日以上の Succeeded・Failed・Cancelled の Run とそのステップ・出力を削除する。登録済みワークフローの定義は引き続き新規 Run の入力に使う。sigil-db が解放するページは後続の書き込みで再利用される。本体ファイルの既存のサイズはパージで縮まらない。

履歴パージの 1 件の失敗は掃引全体を止めない。失敗した Run は `history_purge_run_failed` としてログに残して飛ばし、次の掃引で再試行する。掃引ごとに `history_purge_swept`（`purged` と `failed`）を記録する。パージは壁時計（`now_ms`）の 30 日前を基準に削除するため、壁時計が大きく未来へ飛ぶと、保持期間を過ぎたと判断された履歴が不可逆に削除される。時計の調整は Run の履歴の保持に影響する前提で運用する。パージ対象の Run に紐づく表は `orch_runs`・`orch_run_steps`・`orch_step_outputs` の 3 つで、残る `orch_workflows`・`orch_wf_chunks` はワークフロー定義でありパージしない（Run 単位の表の取りこぼしはない）。`Paused` は、`Run::pause` と `resume_from_pause` の呼び出し元が本番コードになく、本番では到達しない（復旧の試験が永続化の固定データで再現するだけである）。

## Orchestra が自分で決めた上限

| 上限 | 値 | 場所 |
|---|---|---|
| 定義と HTTP リクエスト本文 | 512 KiB（524288 バイト） | `definition_byte_limit`。超過は 413 |
| ステップ数・ID の長さ | 64 件・64 文字 | `parse_workflow` |
| ステップ出力・Run の一時状態 | 256 KiB・1 MiB | `Run` |
| 同時収容 | 16 Run（新規受付のみ） | `run_capacity` |
| 接続スロット | 32（接続ごとに 1 タスク。ほかに 4 つの常駐タスクで `task.roots(36)`） | `serve` |
| テレメトリのバッファ | 128 行・256 KiB（満杯時は欠落数を報告） | `new_telemetry(128, 262144)` |
| 待受のバックログ | 128 | `net.listen` |
| 履歴の保持・パージのページ | 30 日・8 件 | `purge_expired_runs` |

sigix のリクエスト本文の上限は、`std.http` の既定値の 1 MiB である（固定版 sigix の `max_response_body` は応答側の設定）。Orchestra の 512 KiB はそれより小さいため、524289 バイトの定義は sigix を通って Orchestra が拒否する。Orchestra への直接の要求は 413、sigix 経由では、Orchestra が残りの本文を読まずに接続を閉じるため 413 または 502 になる。`tests/stage4_http.py` が、524288 バイトの定義が 201 になり、524289 バイトが拒否されて登録されないことを両方の入口で確認する。

## 秘密情報の入力経路

ADR 0072 の脅威表は秘密情報を「ファイル参照または summon-functions の秘密機構に委任」とする。現在の実装は、`ORCHESTRA_BEARER_KEY_HEX`（Bearer の鍵）と `ORCHESTRA_SUMMON_BEARER`（Summon へのサービス用トークン）を環境変数から起動時に 1 回だけ読む。この 2 つはファイル参照でも summon-functions の秘密機構でもなく、脅威表との差分である。値は状態・ログ・永続データには書かず、鍵は `Secret` に包む。ファイル参照または summon-functions の秘密機構への置き換えは本 PR の範囲外で、別の Issue で扱う。

CI は [scripts/check.sh](../scripts/check.sh) を実行する。同スクリプトは Sigil コンパイラ、sigil-db、Container、Herald、Summon、Argus、Rune Auth、sigix を完全なコミット SHA に固定し、使用するソースのコミットと作業ツリーを検証する。

この記録は第5段の G2 を対象とする。外部公開の判断は ADR 0020 の G3 に従う。
