# AWS 費用の概算

SSEを含むREST API経路では、REST APIのリクエストとストリーミングのデータ量、応答ブリッジのLambda実行を見積もりに加えます。非同期はDynamoDBジョブ台帳の書き込み・状態照会・保持・PITR、ジョブワーカーのLambda実行を加えます。Runtime、モデル、業務ツールの費用は方式に応じて重ねて計上せず、実行した依頼数と使用量で見積もります。 [API Gateway料金](https://aws.amazon.com/api-gateway/pricing/) [DynamoDB料金](https://aws.amazon.com/dynamodb/pricing/)

設定した推論モデルの入出力トークン費用を部署Runtime別または全部署共通で抑えるには、任意の[推論費用の月次上限](operations.md#推論費用の月次上限)を設定します。台帳を有効にするとDynamoDBの読み書き・保存費が加わります。Runtime、KB、Gatewayなどの費用はこの上限の集計範囲外です。

基準は米国東部（バージニア北部）`us-east-1`、AWS 公開料金の確認日は 2026 年 12 月 1 日です。金額は USD、税・為替・割引・クレジット・無料枠の適用前です。日本の請求先には日本の消費税が適用されます。無料枠の残量はアカウントの利用状況で変わります。例として Lambda は月 100 万リクエストと 400,000 GB 秒、KMS は対象リクエスト月 20,000 件の無料枠があります。顧客管理 KMS 鍵の月額はリクエスト無料枠の対象外です。[AWS Free Tier](https://aws.amazon.com/free/) · [Lambda 料金](https://aws.amazon.com/lambda/pricing/) · [KMS 料金](https://aws.amazon.com/kms/pricing/) · [AWS の日本の税務情報](https://aws.amazon.com/tax-help/japan/)

## 呼び出しがない月

サンプルの 3 部署は、それぞれ 1 個の顧客管理 HMAC KMS 鍵を持ちます。**KMS 固定費は 3 個 × 1 USD = 3 USD／月**です。鍵の固定費は時間按分されます。新旧世代が併存する期間は追加の鍵 1 個ごとに月額 1 USD 相当が加わります。3 部署で 2 世代が丸 1 か月併存すると 6 USD です。削除予約中は鍵の月額が発生せず、予約を取り消すと待機期間分も請求されます。[KMS 料金](https://aws.amazon.com/kms/pricing/)

- 配備済みの Runtime V2 は従量課金の microVM を使用します。課金対象セッションが存在しない月は Runtime の CPU・メモリ利用料は 0 USD です。呼び出しが終わってもセッションが終了するまではアイドル時のメモリなどが課金されることがあります。テンプレートはアイドル 60 秒、最大存続 120 秒です。DynamoDB の会話履歴は別のライフサイクルを持ちます。[AgentCore 料金](https://aws.amazon.com/bedrock/agentcore/pricing/) · [Runtime のセッション](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html)
- 過去の会話・キー台帳とその PITR、CloudWatch Logs の残存ログ、配布 S3 の Runtime・Lambda ZIP の現行・旧オブジェクトバージョンは容量に応じて費用が残ります。部署資料 S3 と KB の保存費も利用状況に応じて継続します。新規配備月にはアセット発行、初期化 Lambda、ログなどの処理も発生します。[DynamoDB 料金](https://aws.amazon.com/dynamodb/pricing/) · [CloudWatch 料金](https://aws.amazon.com/cloudwatch/pricing/) · [S3 料金](https://aws.amazon.com/s3/pricing/)

呼び出しゼロ、セッションなし、追加のインデックス課金なし、両 ZIP の版を含む配布用 S3 Standard の月平均 0.10 GB の例では、**3 + 0.10 × 0.023 = 約 3.00 USD／月**です。残存ログ・DynamoDB・既存の資料 S3 と KB は利用量に応じて加算します。[S3 Standard の料金例](https://docs.aws.amazon.com/solutions/latest/prebid-server-deployment-on-aws/cost1.html)

## 月 10,000 回の利用例

既定の 3 部署と初期 Lambda ターゲット 1 個を使う例です。同期JSONの全 10,000 回が成功し、うち 8,000 回が既存会話の継続とします。比較用に、各リクエストで KB 検索と Gateway ツールを1回ずつ使い、会話ターンを1回保存するケースを仮定します。Nova Lite のトークン数はツール選択・回答生成を含む全Converseの合計です。

| 項目 | 月間の見積式 | USD |
| --- | --- | ---: |
| HMAC 鍵 | 3 個 × 1 USD／月。[KMS 料金](https://aws.amazon.com/kms/pricing/) | 3.000 |
| AgentCore Runtime V2 | 10,000 × (3 vCPU 秒 × 0.1276 USD／vCPU 時間 + 70 GB 秒 × 0.0169 USD／GB 時間) ÷ 3,600。例のメモリ時間は 1 GB で処理・待機を合わせて 70 秒と仮定。[AgentCore 料金](https://aws.amazon.com/bedrock/agentcore/pricing/) | 4.349 |
| Bedrock Nova Lite | 10,000 × (入力 2,000 × 0.06 USD + 出力 300 × 0.24 USD) ÷ 100 万トークン。入力に履歴と資料抜粋等を含む。[Bedrock 料金](https://aws.amazon.com/bedrock/pricing/) · [Nova Lite の AWS 公開単価例](https://aws.amazon.com/blogs/migration-and-modernization/migrate-your-ai-workloads-to-amazon-bedrock-with-aws-transform/) | 1.920 |
| AgentCore Gateway | 30,000 課金対象操作と仮定 × 0.005 USD ÷ 1,000。Gatewayツールを選んだ回には MCP 初期化、初期化完了通知、ツール実行を送る。各操作の請求上の計上数は利用明細で確認。[AgentCore 料金](https://aws.amazon.com/bedrock/agentcore/pricing/) | 0.150 |
| KMS MAC | (10,000 GenerateMac + 10,000 VerifyMac) × 0.03 USD ÷ 10,000。資料と配布 ZIP の SSE-KMS 利用は別途。[KMS 料金](https://aws.amazon.com/kms/pricing/) | 0.060 |
| API Gateway REST API | 10,000 × 3.50 USD ÷ 100 万。応答が10 MB以下の場合。データ転送量は別途。[API Gateway 料金](https://aws.amazon.com/api-gateway/pricing/) | 0.035 |
| Lambda | 40,000 件 × 0.20 USD ÷ 100 万 + 10,000 × (0.05 + 10 + 10 + 0.15) 秒 × 0.125 GB × 0.0000166667 USD／GB 秒。順に認証、応答ブリッジ、Runtime 呼び出し、初期ツールの Lambda を仮定。[Lambda 料金](https://aws.amazon.com/lambda/pricing/) | 0.429 |
| DynamoDB の読み書き | 強整合 26,000 読み取り単位 × 0.125 USD ÷ 100 万 + 50,000 書き込み単位 × 0.625 USD ÷ 100 万。認証 1 読み取り／回、継続時の履歴メタデータと Query 各 1 単位、ツール nonce 1 書き込みと履歴の 2 項目のトランザクション（各 2 単位）を仮定。[DynamoDB 料金](https://aws.amazon.com/dynamodb/pricing/) | 0.035 |
| DynamoDB の保存と PITR | 全テーブル平均 0.05 GB × 0.25 USD／GB 月 + PITR を有効化したキー台帳の平均 0.001 GB × 0.20 USD／GB 月。[DynamoDB 料金](https://aws.amazon.com/dynamodb/pricing/) · [PITR の単価](https://aws.amazon.com/blogs/database/run-duckdb-analytics-on-your-amazon-dynamodb-data-with-zero-etl/) | 0.013 |
| CloudWatch Logs | 0.50 GB 取り込み × 0.50 USD／GB + 0.50 GB 月の圧縮保管 × 0.03 USD／GB 月。クエリ費は別途。[CloudWatch 料金](https://aws.amazon.com/cloudwatch/pricing/) | 0.265 |
| 配布用 S3 | Runtime・Lambda ZIP の版を合わせて 0.10 GB 月 × 0.023 USD。S3 の操作・配信費は別途。[S3 Standard の料金例](https://docs.aws.amazon.com/solutions/latest/prebid-server-deployment-on-aws/cost1.html) | 0.002 |
| **小計** | **KB、資料 S3、転送など下記の条件別費用を加える前** | **約 10.26** |

読み書きの単位は実際のサイズに合わせます。たとえば 1 KB を超える会話ターンは DynamoDB の書き込み単位が増え、Query が読む範囲が広いと読み取り単位も増えます。セッションを再利用する場合、実測した session 全体の vCPU 秒・GB 秒を使い、毎回 60 秒のアイドルを重複計上しないようにします。無効なリクエストでも API Gateway や認証 Lambda など入口の処理費が生じ得ます。[DynamoDB 料金](https://aws.amazon.com/dynamodb/pricing/) · [AgentCore 料金](https://aws.amazon.com/bedrock/agentcore/pricing/)

1回のリクエストのモデル呼び出しは、通常ループの最大3回に、呼び出し上限で停止した場合の報告1回を加えた最大4回です。報告呼び出しも同じ単価で計上し、上限の判定対象にします。推論費用の計測を有効にすると、モデル呼び出し1回につき、全体と当該Runtimeの設定行を強整合で読み、上限がある範囲の月次累計を読みます。1回につき最大4回の強整合読み取りです。各回で使用量を記録できた場合は、利用イベント・全体の月次行・部署別の月次行の計3項目をトランザクションで書き込みます。項目が各1 KB以下なら、合計6書き込みリクエスト単位です。保存費と合わせて上の小計に加えます。 [DynamoDB 料金](https://aws.amazon.com/dynamodb/pricing/)

Claude Haiku 5.5・Sonnet 5.5・Opus 5.5や外部プロバイダを使う場合は、選択したモデル・配置先・契約に適用される入出力単価と使用量で上のNova Liteの金額を置き換えます。計測を使う場合の入力項目は[モデル設定](deployment-config.md#推論モデルとプロバイダを設定する)を参照してください。外部プロバイダでは、既存シークレットの保管・取得費用と外部APIへのデータ転送料も見積もります。[Bedrockの料金](https://aws.amazon.com/bedrock/pricing/) [Secrets Manager 料金](https://aws.amazon.com/secrets-manager/pricing/)

## 既存の Knowledge Base と資料にかかる費用

- **Bedrock Managed Knowledge Base** を参照する場合、標準 `Retrieve` は 1,000 回あたり 1 USD なので、月 10,000 リクエストで各1件のKBを検索するなら **10 USD** を小計に加えます。複数KBを設定する場合は、各部署のリクエスト数に1回あたり実際に検索する平均KB数を掛けて見積もります。インデックス保存は原データ 1 GB あたり月 5 USD です。既存 KB の固定保管費は、その所有者の費用として見積もります。[Bedrock Knowledge Bases 料金](https://aws.amazon.com/bedrock/pricing/)
- **自分でストレージを管理する KB** の場合は、検索用埋め込みモデル、ベクトルストアの検索・計算・保管、必要な取り込み・再同期などを構成ごとに積み上げます。上の Managed Knowledge Base 用の `Retrieve` 単価を流用しないでください。[Bedrock Knowledge Bases 料金](https://aws.amazon.com/bedrock/pricing/)
- 部署資料 S3 と配布 S3 は、保存容量、GET・LIST・PUT などの操作数、ストレージクラスの取得料金、データ転送を分けて積み上げます。SSE-KMS の復号、追加 MCP ターゲットを使う場合の HTTP API・Lambda・Gateway・MAC・nonce 書き込み、ログ検索は利用量に応じて加算します。ツールの検索機能やインデックスが課金対象となる構成では Gateway の Search API と索引料金も加えます。[S3 料金](https://aws.amazon.com/s3/pricing/) · [KMS 料金](https://aws.amazon.com/kms/pricing/) · [AgentCore 料金](https://aws.amazon.com/bedrock/agentcore/pricing/)

見積もりを更新するときは、実際の請求明細から Runtime の使用量、Lambda の課金時間、モデルの入出力トークン、ログ量、追加ターゲットや KB の利用を確認し、上表の仮定を実測値に置き換えます。
