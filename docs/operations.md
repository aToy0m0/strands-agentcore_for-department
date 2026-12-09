# 部署用 AgentCore Runtime の運用

[CDKデプロイ手順](deployment.md)で配置したスタックを運用するときに使います。このページのコマンドでは、CDK手順で定義した `Invoke-DeploymentAws` とプロファイル・スタックなどの変数を使います。

## 業務システムの接続

キーの発行と更新は[システム別キーの運用](key-operations.md)、リクエスト・応答・再試行判断とPleasanter／Pythonの例は[部署Runtimeの呼び出しAPI](invoke-api.md)を参照してください。

デプロイ後にPowerShellで疎通する場合は、専用キーと合成データを用意してから実行します。初回応答の会話IDを同じシステムと部署の継続リクエストに渡します。

```powershell
# $departmentKey は呼び出し元の保護された設定から取得済みとする。
$apiUrl = ($deployed.Outputs | Where-Object OutputKey -eq 'ResponseApiUrl').OutputValue
$uri = "$apiUrl/v1/departments/sales/invoke"
$headers = @{ 'X-Department-Key' = $departmentKey }
$first = Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType 'application/json; charset=utf-8' `
    -Body (@{ prompt = '検証用の識別語はサンプルです。' } | ConvertTo-Json -Compress) -TimeoutSec 35
$next = Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType 'application/json; charset=utf-8' `
    -Body (@{ prompt = '直前に伝えた識別語は何ですか？'; conversationId = $first.conversationId } |
        ConvertTo-Json -Compress) -TimeoutSec 35
$next | Select-Object requestId, conversationId
```

外部プロバイダを有効にした場合は、合成データで `provider` を省略した呼び出しと、有効にしたプロバイダを明示した呼び出しをそれぞれ確認します。プロバイダの変更時は新規会話にします。未設定の部署では `403 PROVIDER_NOT_ENABLED` を確認します。 [API仕様](invoke-api.md)

`ResponseApiUrl` に同じキーで接続し、`sync` のJSON、`stream` のAG-UI SSE、`async` の `202` とGETによる最終結果を確認します。SSEでは `RUN_STARTED` に続く回答差分を逐次読み込み、`RUN_FINISHED` または `RUN_ERROR` で終わることを確認します。非同期では `includeEvents=true` の再読、同じ冪等キーでの再送、異なる本文での `409`、別接続元・別許可部署での結果やイベントの取得拒否を確認します。

非同期の滞留は `JobWorker` のLambdaエラー・スロットリング・イテレータ経過時間と、照会の `JOB_START_DEADLINE` を確認します。`JOB_OUTCOME_UNKNOWN` は `invocationId` でワーカーとRuntimeの推論・履歴保存ログを照合します。実行権取得済みのジョブを再実行すると費用や会話ターンが重複し得るため、状態が確定するまで新しい冪等キーで再受付しないでください。

## 推論費用の月次上限

`config.json` の `costControl` に対象リージョンのモデル単価を指定して配備すると、設定したモデルの推論費用の計測が有効になります。金額は100万トークンあたりのUSDで、正の十進文字列を小数3桁まで指定します。外部プロバイダの単価は部署設定で指定します。単価を変えるときは再デプロイします。 [モデル設定](deployment-config.md#推論モデルとプロバイダを設定する)

```json
{
  "costControl": {
    "inputUsdPerMillion": "0.06",
    "outputUsdPerMillion": "0.24"
  }
}
```

### DynamoDBで上限を変更する

CloudFormation出力 `BudgetLedgerName` のテーブルに、運用担当が設定行を書き込みます。設定行は各モデル呼び出しの前に強整合で読み取るため、上限の作成・変更・解除は再デプロイせずに反映されます。

| 対象 | 設定行の `pk`（String） | 月次累計行の `pk` |
| --- | --- | --- |
| 全部署共通 | `LIMIT#GLOBAL` | `MONTH#YYYY-MM` |
| 営業部だけ | `LIMIT#RUNTIME#sales` | `RUNTIME#sales#MONTH#YYYY-MM` |

設定行の `limitNanoUsd` は、USDに10億を掛けた値を **DynamoDB Numberの非負整数（最大18桁）** で保存します。3 USDは `3000000000` です。0はその範囲のモデル呼び出しを停止します。設定行がない範囲には上限を適用しません。上限を解除する場合は該当する設定行だけを削除します。設定行は毎月引き継ぎ、`expiresAt` は指定しません。値が不正であれば、推論を止めてRuntimeログに `INVALID_BUDGET_LIMIT` を記録します。

[CDK手順の読み取り事前確認](deployment.md#aws-の読み取り事前確認)と同じPowerShellで、冒頭の2行だけ置き換えます。営業部に月3 USDを設定する例は `'sales'` と `'3'`、全部署共通なら部署IDを空文字列 `''` にします。

```powershell
$budgetDepartment = '<部署IDまたは空文字列>'
$budgetUsd = '<月額USD>'

if ($budgetDepartment -and -not $cfg.departments.ContainsKey($budgetDepartment)) {
    throw 'config.jsonにある部署IDを指定してください。'
}
if ($budgetUsd -cnotmatch '^[0-9]{1,9}(\.[0-9]{1,9})?$') {
    throw '月額をUSDで指定してください。例: 3、3.50、0'
}
$invariant = [Globalization.CultureInfo]::InvariantCulture
$budgetNanoUsd = ([long]([decimal]::Parse($budgetUsd, $invariant) * 1000000000)).ToString($invariant)
$budgetKey = if ($budgetDepartment) { "LIMIT#RUNTIME#$budgetDepartment" } else { 'LIMIT#GLOBAL' }

$ledger = Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stack,
    '--query',"Stacks[0].Outputs[?OutputKey=='BudgetLedgerName'].OutputValue | [0]",'--output','text')
if (-not $ledger -or $ledger -eq 'None') { throw 'BudgetLedgerName is missing' }

[void][IO.Directory]::CreateDirectory((Join-Path (Get-Location) 'out'))
@{pk = @{S = $budgetKey}} |
    ConvertTo-Json -Depth 4 | Set-Content -Encoding utf8NoBOM 'out/budget-limit-key.json'
@{pk = @{S = $budgetKey}; limitNanoUsd = @{N = $budgetNanoUsd}} |
    ConvertTo-Json -Depth 4 | Set-Content -Encoding utf8NoBOM 'out/budget-limit-item.json'

$keyPath = 'file://out/budget-limit-key.json'
Invoke-DeploymentAws $readProfile @('dynamodb','get-item','--table-name',$ledger,
    '--key',$keyPath,'--consistent-read')
```

対象のテーブルと現在の設定を確認してから書き込みます。

```powershell
Invoke-DeploymentAws $writeProfile @('dynamodb','put-item','--table-name',$ledger,
    '--item','file://out/budget-limit-item.json')
Invoke-DeploymentAws $readProfile @('dynamodb','get-item','--table-name',$ledger,
    '--key',$keyPath,'--consistent-read')
```

解除する場合は `delete-item --table-name $ledger --key $keyPath` を変更用プロファイルで実行し、ReadOnlyの `get-item` で設定行がないことを確認します。両方の上限を設定した場合は、いずれかに既計上額が達すると、次のモデル呼び出しが `429 MODEL_BUDGET_EXCEEDED` になります。処理中のモデル呼び出しは取り消されません。

累計の `spentNanoUsd` はUTC月ごとに集計します。実測トークンを事後計上するソフト上限のため、上限直前の呼び出しや同時実行で超過することがあります。Runtime実行時間、KB、Gatewayなどの費用は集計対象外です。台帳の利用イベントには180日のTTLを設定します。設定行と月次累計は台帳が存続する間保持され、スタック削除とともに削除されます。

### 既存環境から切り替える

この方式への切り替えには、新しいRuntimeコードとIAMポリシーの配備が一度必要です。既存の上限を維持する場合は、古い `monthlyLimitUsd` の値で既存台帳に設定行を先に登録して確認し、デプロイ設定および部署別Runtime設定から `monthlyLimitUsd` を削除して配備します。CloudFormationは設定行を書き換えず、予算台帳の論理IDと月次キーは同じです。台帳がまだない初回環境は、受付停止で配備し、設定行を登録してから受付を開始します。

AWSの受入テストでは受付開始後、営業部と別部署を呼び出し、営業部の上限を0に変えると営業部だけが次の呼び出しで429になること、上限を上げると再開すること、全体を0にすると両部署が429になることを確認します。このAWS疎通は未検証です。

<a id="department-and-tool-changes"></a>

## 部署・ターゲット・鍵の変更

- 新しい部署は `departments` に未使用の ID を追加し、資料プレフィックスと KB を指定します。Runtime、専用 IAM ロール、HMAC 鍵、呼び出しマップ、ツールの許可が変わります。配備後にキー管理者がクライアントの許可部署を更新します。既存部署 ID の変更は新規作成と旧リソースの削除につながり、会話の分離にも影響します。
- 追加の管理対象 MCP ターゲットは `mcpTargets` に名前と `departments` を指定します。例は `"mcpTargets": {"support-info": {"departments": ["support"]}}` です。管理用 HTTP API、Lambda、Gateway Target と関連 IAM が作成されます。初期ターゲットは `department-info` です。生成器の上限は部署 10、追加ターゲット 2 です。
- 追加ターゲットのツール定義を更新した場合は、承認後に動的ターゲットを同期し、`READY` とツール一覧を確認します。[Gateway ターゲット同期の CLI](https://docs.aws.amazon.com/cli/latest/reference/bedrock-agentcore-control/synchronize-gateway-targets.html)
- 資料・KB・ツールの許可境界を変更する場合は、`acceptingRequests: false` を適用し、進行中の同期・SSE・非同期処理と旧 Runtime セッションの終了を確認してから変更します。下流の状態と想定した許可を確認した後に受付を再開します。
- HMAC 鍵を切り替える場合は、新世代を `keyGenerations` に加えて検証側に行き渡らせてから、別の更新で `signingGeneration` を新世代に変更します。旧 Runtime セッションが終了し、旧署名が期限を過ぎてから旧世代を外します。旧鍵の削除待機期間は 7 日です。
- 更新前に `out/resources.md` と変更セットで、Runtime とエンドポイント、ポリシー、鍵、会話テーブル、キー台帳、ログの置換や削除を確認します。配布物の旧バージョンは、切り戻しで参照する期間中は保持します。
- 会話テーブルの置換は旧履歴の消失を伴います。保持したキー台帳は再デプロイ時に指定できます。

## 保持したキー台帳の再利用

1. 初回は `existingKeyLedgerName` を省略して作成する。ReadOnly で `KeyLedgerName` の物理名、テーブル ARN、`TableId`、スタック ARN を記録する。
2. 初回スタックを削除した後、台帳が `ACTIVE` で残っていることを確認する。
3. 再デプロイの設定に `"existingKeyLedgerName": "example-retained-keys"` の形式で記録した名前を設定する。`example-retained-keys` は架空の名前。`validate-aws.ps1 -Config config.json -ReadProfile readonly -Region <region>` で、同一アカウント・リージョンのARN、`ACTIVE`、文字列の `pk` だけを使うHASHキー、KMS暗号化の `ENABLED`、`deleteAfter` TTLの `ENABLED` を照合する。所有者と既存のキー行の契約、KMSキーポリシーやテーブルのリソースポリシーも確認する。[DynamoDBの暗号化](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/encryption.tutorial.html) [TTLの読み取り](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TimeToLiveDescription.html)
4. `KeyLedger` の作成が変更セットに含まれず、認証・nonce 用 IAM が指定テーブルを参照していることをレビューする。再デプロイ後はスタック ARN が新しくなり、`KeyLedgerName`、テーブル ARN、`TableId` が一致することを確認する。認証 Lambda とツール Lambda の `KEY_TABLE` と、対応する IAM の `KEY#` 読取り、`NONCE#` 書込みも照合する。再デプロイしたスタックの削除後に元の台帳が同じ `TableId` のまま `ACTIVE` で残ることを確認する。

## 検証環境の削除

1. ReadOnly でデプロイ後の確認を完了し、今回作成したスタックの完全な ARN、アカウント、リージョン、CloudFormation のリソース一覧、`ResponseApiUrl`・`JobTableName`・`KeyLedgerName` 出力を記録します。費用上限を有効にした場合は `BudgetLedgerName` も記録します。利用元を停止し、部署 REST APIの失効、会話・未照会ジョブ結果・ログの消失と終了保護の状態を所有者と確認します。削除前にテンプレートを取得します。スタックで作成した台帳は `KeyLedger` の `DeletionPolicy: Retain` を、既存台帳を参照する場合は `KeyLedger` が管理対象に含まれないことを確認します。
2. 削除の承認後、対象スタック ARN を照合し、ReadOnly で完了を待ちます。CDK が配置したスタックは、配置時のクラウドアセンブリと同じスタック名を `cdk destroy <stack-name> --app <assembly-directory> --profile <cdk-profile>` に渡します。CDK は名前で対象を選ぶため、実行直前にその名前の現在の ARN が記録と一致することを確認します。以下の例は配置時の `$cdkProfile` と `$assembly` を使います。

   ```powershell
   $target = (Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stack,
       '--output','json') | ConvertFrom-Json).Stacks[0]
   if ($target.StackId -cne $stackId -or $target.StackStatus -notin @('CREATE_COMPLETE','UPDATE_COMPLETE')) {
       throw '削除するスタックの ARN と状態を確認してください。'
   }
   $ledgerName = ($target.Outputs | Where-Object OutputKey -eq 'KeyLedgerName').OutputValue
   $managedLedger = $resources | Where-Object LogicalResourceId -eq 'KeyLedger'
   $expectedLedger = if ($managedLedger) { $managedLedger.PhysicalResourceId } else { $cfg.existingKeyLedgerName }
   if (-not $ledgerName -or $ledgerName -cne $expectedLedger) {
       throw 'キー台帳の物理名が確認できません。'
   }
   node node_modules/aws-cdk/bin/cdk destroy $stack --app $assembly --profile $cdkProfile
   if ($LASTEXITCODE -ne 0) { throw 'CDKのスタック削除に失敗しました。' }
   Invoke-DeploymentAws $readProfile @('cloudformation','wait','stack-delete-complete','--stack-name',$stackId)
   Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stackId,
       '--query','Stacks[0].StackStatus','--output','text')
   Invoke-DeploymentAws $readProfile @('cloudformation','list-stack-resources','--stack-name',$stackId,
       '--query','StackResourceSummaries[].[LogicalResourceId,PhysicalResourceId,ResourceStatus]')
   Invoke-DeploymentAws $readProfile @('dynamodb','describe-table','--table-name',$ledgerName,
       '--query','Table.[TableName,TableArn,TableId,TableStatus]')
   ```

3. ReadOnly でスタックが `DELETE_COMPLETE`、キー台帳が `ACTIVE` であること、他の管理対象が削除済みであることを確認します。スタックで作成した `KeyLedger` は `DELETE_SKIPPED`、既存参照の台帳はスタックリソース一覧に現れません。削除前に控えた ID で Runtime、Gateway、部署 REST APIを照会します。会話テーブル・ジョブ台帳・有効化時の予算台帳は `describe-table` が `ResourceNotFoundException` を返すことを確認します。Runtime の既定ログはカスタムリソースがスタックの所有タグを照合して削除します。CloudWatch Logs の `describe-log-groups --log-group-name-prefix` で記録したグループが消えたことを確認します。KMS 鍵はサービスの待機期間中は `PendingDeletion` です。失敗時はスタックイベントを取得し、残存理由を確認します。
4. 保持した台帳はスタックから独立します。キー台帳の所有者が再利用・監査・保管義務とデータ廃棄可否を判断し、別途手動で DynamoDB の対象テーブルを削除します。削除後に ReadOnly で `describe-table` が `ResourceNotFoundException` になることを確認します。
5. 既存の資料 S3、KB とインデックス、資料暗号化キーは各所有者が管理を続けます。配布 S3 の各 ZIP オブジェクトバージョンとテンプレートもスタック外に残ります。配布物の所有者が他環境からの参照と保管要件を確認し、必要に応じて個別に整理します。

項目が残った場合はスタックイベントと対象サービスの状態で、削除処理中、保持、削除失敗を判別します。[CloudFormation の削除ポリシー](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-deletionpolicy.html) · [KMS 鍵の削除待機期間](https://docs.aws.amazon.com/kms/latest/developerguide/deleting-keys.html)

## 実環境の検証項目

2026年12月1日、`us-east-1` の検証環境で受付を停止し、明示的に共有を許可した資料プレフィックスと KB で、初回作成、削除、キー台帳を指定した再作成、再削除を確認しました。

| 照合箇所 | 確認結果 |
| --- | --- |
| スタック、Runtime、Gateway | 両回で `CREATE_COMPLETE`。3 Runtime と既定エンドポイントが `READY`。Runtime は V2、Python 3.12 の CodeZip、指定したオブジェクト版とマウント設定。共有 Gateway と初期ターゲットは `READY`。 |
| TTL とログ | キー台帳と会話テーブルの TTL が `ENABLED`。Runtime の既定ログを含む8グループは180日保持。 |
| キー台帳の再利用 | 同じ論理スタック名で別のスタック ARN が採番された。台帳の名前、ARN、`TableId` は同じで、再作成時の CloudFormation 管理対象には含まれなかった。認証・ツール Lambda の参照先と IAM の `KEY#`／`NONCE#` 条件を照合した。 |
| 削除 | 両回ともスタックは `DELETE_COMPLETE`。元のキー台帳は `ACTIVE`。Runtime、Gateway、会話テーブルとログは削除され、HMAC 鍵は削除待機に入った。配布 ZIP とテンプレートの版は配布 S3 に残った。 |

別の一時 Runtime では、同じリージョンで Python 3.12 の CodeZip と V2 の固定プレフィックス S3 マウントを組み合わせ、合成ファイルを実際に読み取れました。3 部署のスタック検証は、受付を停止した状態での作成・削除と設定の確認です。推論費用の月次上限、Strandsのツール選択、Python 3.14のCodeZip、OTelのペイロードと署名はローカルで検証しました。AWSでの疎通とOTelの到着は未確認です。

3 部署スタックでの API 疎通とマウント読み取り、部署間分離、稼働中のスタック更新は今後の確認項目です。対象環境で ReadOnly の確認を完了し、承認後に合成データを使って確認します。AWS CLI の出力に `platformVersion` やマウント設定がない場合は、これらのフィールドを扱える CLI または SDK で `GetAgentRuntime` を照会してください。[GetAgentRuntime](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_GetAgentRuntime.html)

- Runtime の `get-agent-runtime` で `codeConfiguration` の `PYTHON_3_14`、専用キー、VersionId を照合する。Runtime V2 の初回起動、S3 マウント、許可範囲の一覧・読み取り、別部署と書き込み先への拒否を確認する。承認済みの共用検証では両方のロールに共有データが許可されるため、別部署データの拒否は参照を分けた構成で確認する。
- 挨拶で資料やGatewayを呼ばないこと、資料が必要な質問で想定した許可済みソースだけを使うこと、許可 KB の `Retrieve`、他部署 KB と `RetrieveAndGenerate` の拒否、設定したBedrockモデルの非ストリーム推論、REST API の統合タイムアウト内の応答。
- 呼び出し Lambda の正常起動と、許可されていない主体からの直接起動拒否。Runtime ARN、会話パーティション、セッション ID の IAM 制約。
- Gateway のツール完全修飾名、Lambda client context の証明ヘッダー、正しい MAC、不正な MAC、nonce 再使用の結果。追加 MCP ターゲットでは IAM 認可、ツール一覧同期と、業務呼び出し時の証明伝播。
- セッション終了後の会話復元、別部署・別システムの会話 ID 拒否、TTL 境界、並行要求、タイムアウトと履歴保存結果の相関。
- 既存部署を維持した部署・MCP ターゲットの追加、失敗更新後の復帰、ログの保持日数と記録内容。
