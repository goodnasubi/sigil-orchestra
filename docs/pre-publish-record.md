# Baton 第5段のセキュリティ実装記録（G2）

対象は単一ノードの sigil-orchestra。G2 の判定項目は [ADR 0020 決定 3](https://github.com/goodnasubi/sigil/blob/c8e178def6b33fe4cfc60f2977ded4b027e5412d/docs/decisions/0020-p1-security-addendum.md) に従う。Run の契約と保持期間は [ADR 0072](https://github.com/goodnasubi/sigil/blob/c8e178def6b33fe4cfc60f2977ded4b027e5412d/docs/decisions/0072-orchestra.md) を参照。

| G2 項目 | 適用範囲と確認 |
|---|---|
| 決定 1 の静的・ネイティブ定数時間検査と計測 | 適用外（Baton は暗号、署名比較、鍵導出を実装しない）。Bearer は Sigil の `web.verify_bearer` と `Secret`、ダッシュボードのセッション照合は Rune Auth を使用する。第4段の HTTP 試験で期限切れ、対象違い、不正な認証形式、権限不足を確認する。 |
| 決定 2 の短いファジング | ワークフロー定義に対して固定シード 7291 で 128 件のバイト変異を生成する。パーサーの結果を SIR 評価器とネイティブ実行で照合する。HTTP フレーミング、Bearer 署名付きデータの解釈、処理系の構文・LSP、PostgreSQL・SCRAM の対象は適用外（HTTP と Bearer は固定版の入口ライブラリが担当し、処理系・LSP・PostgreSQL クライアントは Baton に含まれない）。 |
| 決定 4 の資源上限 | 定義 512 KiB、64 ステップ、ステップ出力 256 KiB、Run の一時状態 1 MiB、同時収容 16 Run を境界試験する。上限直上の定義・Run は拒否され、出力が上限を超える Run は失敗する。HTTP の転送フレーミング・接続上限、処理系・LSP・PostgreSQL の上限は適用外（各部品の守備範囲）。 |

同時収容数には Pending・Running・Paused を含む。共有ポータルのロック内で受付と登録を行い、満杯なら `503` と `run_capacity_exceeded` を返す。既存 Run は終端に達すると枠を解放する。ここでの一時状態上限は最大 16 MiB で、プロセス全体のメモリには定義・DB・HTTP・ランタイムの使用分も含まれる。

耐久試験では仮想時刻を使い、3599 秒のステップが進行中のプロセスを SIGKILL する。再起動後に成功済みステップが再実行されず、同じステップ実行 ID で再開して成功することを確認する。履歴パージは起動後と以後 1 時間ごとに走り、完了から 30 日以上の Succeeded・Failed・Cancelled の Run とそのステップ・出力を削除する。登録済みワークフローの定義は引き続き新規 Run の入力に使う。sigil-db が解放するページは後続の書き込みで再利用される。本体ファイルの既存のサイズはパージで縮まらない。

CI は [scripts/check.sh](../scripts/check.sh) を実行する。同スクリプトは Sigil コンパイラ、sigil-db、Container、Herald、Summon、Argus、Rune Auth、sigix を完全なコミット SHA に固定し、使用するソースのコミットと作業ツリーを検証する。

この記録は第5段の G2 を対象とする。外部公開の判断は ADR 0020 の G3 に従う。
