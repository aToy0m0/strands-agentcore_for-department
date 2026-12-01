# 部署用 AgentCore Runtime のデプロイと運用

Python で CloudFormation テンプレートを生成し、部署共通の Runtime イメージと Lambda ZIP の不変バージョンを指定して、1 スタックに配置します。以下の例はリポジトリルートで実行します。[設計書](../DESIGN.md)に認可とデータ分離、[リソース一覧](resources.md)にサンプル構成の管理対象をまとめています。実環境の作成・更新・削除と疎通は[実環境の検証項目](#実環境の検証項目)と照合してください。

## 事前に用意するもの

| 対象 | 確認すること |
| --- | --- |
| ローカル | Python 3.12、AWS CLI v2、PowerShell 7。Windows では Docker を WSL 内で実行する |
| リージョンとモデル | サンプルは `us-east-1` と同一リージョンで呼ぶ `amazon.nova-lite-v1:0`。生成器が許可する組み合わせに限る。AgentCore Runtime V2、S3 マウント、Gateway のヘッダー伝播、対象モデルの利用可否を確認する |
| 部署資料 | 部署ごとに既存 S3 のバケットと重複しないプレフィックス、別々の Bedrock Knowledge Base（KB）を用意する。対象アカウント・リージョン、資料の分離、KB の状態とデータ同期を所有者と確認する |
| S3 の SSE-KMS | 該当する部署のみ設定に既存キー ID を指定し、バケットとキーポリシーが Runtime 実行ロールからの読み取りと復号を許すことを所有者と確認する |
| 配布アセット | 同一アカウント・リージョンの非公開 ECR、同一リージョンのバージョニング有効な非公開 S3 バケット。S3 に Lambda ZIP と CloudFormation テンプレートを格納する場合は配布用プレフィックスを確保する |
| 操作権限 | 事前・事後調査用の ReadOnly プロファイル、配布・CloudFormation 変更用のプロファイル、システム別キー管理用の権限を用意する |

既存の資料 S3、資料暗号化キー、KB とそのインデックス、配布用 S3 と ECR はスタック外で管理します。ロールが使うプレフィックスにはその部署に開示できる資料を配置してください。モデルのアカウント利用条件も事前準備の範囲です。料金と保管費は[費用見積もり](cost-estimate.md)を参照してください。[Runtime のプラットフォーム](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html) · [Bedrock のモデル利用](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html)

## ローカル設定とビルド

初回は [config.example.json](../config.example.json) を `config.json` にコピーします。既存の `config.json` がある場合はその内容を編集してください。`config.json` と `out/` は Git 管理外です。

| 設定 | 入力する値 |
| --- | --- |
| `project` | 小文字英数字とハイフンで構成する識別子。Runtime などの名前に使うため、運用開始後は維持する |
| `region`, `model` | 配置リージョンと生成器が許可するモデル。AWS CLI のリージョンにも `region` を使う |
| `lambda.bucket`, `lambda.key`, `lambda.version` | 配布用バケット、ZIP のキー、アップロード応答に含まれる `VersionId` |
| `runtime.repository`, `runtime.digest` | ECR リポジトリ名と単一プラットフォームのイメージの `sha256:…` |
| `departments` | 安定した部署 ID ごとに `label`, `bucket`, 末尾が `/` の `prefix`, `kb` を指定。必要に応じて `documentKeyId` と、マウントした部署プレフィックス直下の UTF-8 テキスト名 `contextFile` を指定する |
| `mcpTargets` | 管理対象の追加ターゲット。初期構成は空のオブジェクト。追加方法は後述 |
| `acceptingRequests` | 既定は `true`。計画停止時に `false` を適用すると認証・認可を通過した新規リクエストに `503` を返す |

まずサンプル値のまま生成し、ローカルテストと ZIP の検査を行います。実環境向けの生成は ZIP の VersionId とイメージダイジェストを取得してから再実行します。

```powershell
python -m venv .venv
$py = './.venv/Scripts/python.exe'
& $py -m pip install -r requirements-dev.txt
& $py generate.py --config config.example.json --inventory
& $py -m unittest discover -s tests
& $py package_lambda.py
& $py -m zipfile -t out/lambda.zip
```

`out/resources.md` は生成した構成のリソース一覧です。環境を切り替えて生成すると `out/template.yaml` とともに上書きされます。Lambda ZIP は `app/` を同梱し、Python 3.12 Lambda 環境の SDK を使います。`package_lambda.py` は ZIP とその SHA-256 を出力します。[Lambda Python の ZIP 配布](https://docs.aws.amazon.com/lambda/latest/dg/python-package.html)

同じリポジトリをカレントディレクトリにして、WSL 内の Docker で `linux/arm64` のイメージをビルドします。依存の組み立てはホスト側のビルドステージで行い、ARM64 の最終ステージには実行ファイルを配置します。ローカルのタグはリリースごとに変えます。

```powershell
$buildId = (Get-Date -AsUTC -Format 'yyyyMMddHHmmss') + '-' + (git rev-parse --short HEAD)
$localImage = "department-runtime:${buildId}"
wsl docker build --platform linux/arm64 --tag $localImage .
if ($LASTEXITCODE -ne 0) { throw 'Runtime イメージのビルドに失敗しました。' }
wsl docker image inspect $localImage --format '{{.Os}}/{{.Architecture}}'
```

イメージの検査結果が `linux/arm64` であることを確認します。ローカルで起動する場合はホストのループバックにポートを割り当て、`GET /ping` が `200` を返すことを確認します。AWS の権限、V2 セッション、S3 マウント、KB、Gateway 連携はデプロイ後に確認します。[AgentCore Runtime のコンテナ要件](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-service-contract.html)

## AWS の読み取り事前確認

例のプロファイル名、スタック名、配布キーを環境に合わせます。以下の関数はこの文書の AWS CLI 例で共通です。PowerShell の AWS CLI 出力を UTF-8 に設定し、実行後に元の設定を復元します。対話なしで使える認証済みプロファイルを用意します。認証が失効・未設定の場合はその時点で停止し、利用者本人が手元で対象プロファイルを認証します。

```powershell
$cfg = Get-Content -Raw -Encoding UTF8 config.json | ConvertFrom-Json -AsHashtable
$region = $cfg.region
$readProfile = 'readonly'
$writeProfile = 'deployment'
$stack = $cfg.project # 既存環境では使用済みのスタック名を指定する。

function Invoke-DeploymentAws {
    param([string]$Profile, [string[]]$Arguments)
    $oldEncoding = $env:PYTHONIOENCODING
    $oldUtf8 = $env:PYTHONUTF8
    $oldFileEncoding = $env:AWS_CLI_FILE_ENCODING
    try {
        $env:PYTHONIOENCODING = 'utf-8'
        $env:PYTHONUTF8 = '1'
        $env:AWS_CLI_FILE_ENCODING = 'UTF-8'
        aws @Arguments --profile $Profile --region $region --no-cli-pager
        if ($LASTEXITCODE -ne 0) { throw "AWS CLI failed: $($Arguments[0]) $($Arguments[1])" }
    } finally {
        $env:PYTHONIOENCODING = $oldEncoding
        $env:PYTHONUTF8 = $oldUtf8
        $env:AWS_CLI_FILE_ENCODING = $oldFileEncoding
    }
}

$identity = Invoke-DeploymentAws $readProfile @('sts','get-caller-identity','--output','json') | ConvertFrom-Json
$identity | Select-Object Account, Arn
Invoke-DeploymentAws $readProfile @('cloudformation','list-stacks','--output','table',
    '--query',"StackSummaries[?StackName=='$stack' && StackStatus!='DELETE_COMPLETE'].[StackId,StackStatus]")
Invoke-DeploymentAws $readProfile @('bedrock','get-foundation-model-availability','--model-id',$cfg.model)
Invoke-DeploymentAws $readProfile @('s3api','get-bucket-location','--bucket',$cfg.lambda.bucket,
    '--expected-bucket-owner',$identity.Account)
Invoke-DeploymentAws $readProfile @('s3api','get-bucket-versioning','--bucket',$cfg.lambda.bucket,
    '--expected-bucket-owner',$identity.Account)
Invoke-DeploymentAws $readProfile @('ecr','describe-repositories','--registry-id',$identity.Account,
    '--repository-names',$cfg.runtime.repository)
foreach ($dept in $cfg.departments.Values) {
    Invoke-DeploymentAws $readProfile @('s3api','get-bucket-location','--bucket',$dept.bucket,
        '--expected-bucket-owner',$identity.Account)
    Invoke-DeploymentAws $readProfile @('s3api','list-objects-v2','--bucket',$dept.bucket,'--prefix',$dept.prefix,
        '--max-items','1','--query','KeyCount')
    Invoke-DeploymentAws $readProfile @('bedrock-agent','get-knowledge-base','--knowledge-base-id',$dept.kb,
        '--query','knowledgeBase.[knowledgeBaseArn,status]')
    if ($dept.documentKeyId) {
        Invoke-DeploymentAws $readProfile @('kms','describe-key','--key-id',$dept.documentKeyId,
            '--query','KeyMetadata.[Arn,KeyState]')
    }
}
```

認証主体、アカウント、リージョン、配布バケットの `Enabled`、KB の `ACTIVE` を確認します。S3 の `LocationConstraint` が `null` なら `us-east-1` です。モデルはリージョンと利用資格が `AVAILABLE`、認可が `AUTHORIZED` であることを確認します。契約欄が返る場合も確認してください。ここでの確認は現在の主体による管理面の照会です。Runtime ロールでの実アクセスは疎通で確かめます。サンプルの S3・KB・ECR・ZIP 参照は架空です。既存の配布物を使う場合は実際の ZIP VersionId・イメージダイジェストも読み取り確認し、新規配布の場合は承認後に確定します。更新時は `describe-stacks` と `get-template` も取得し、現在のスタックとテンプレートを照合します。[モデル利用可否の CLI](https://docs.aws.amazon.com/cli/latest/reference/bedrock/get-foundation-model-availability.html)

対象リージョンの CloudFormation Registry から Runtime 定義を取得して lint します。`cfn-lint` 1.57.2 の同梱 Runtime スキーマには `S3BucketMount` がありません。

```powershell
$schema = Invoke-DeploymentAws $readProfile @('cloudformation','describe-type','--type','RESOURCE',
    '--type-name','AWS::BedrockAgentCore::Runtime','--query','Schema','--output','text')
$runtimeSchema = ($schema -join "`n") | ConvertFrom-Json
if (-not $runtimeSchema.definitions.FilesystemConfiguration.properties.S3BucketMount) {
    throw '対象リージョンの CloudFormation Registry に S3BucketMount がありません。'
}
[void][IO.Directory]::CreateDirectory((Join-Path (Get-Location) 'out/registry'))
$schema | Set-Content -Encoding utf8NoBOM out/registry/aws-bedrockagentcore-runtime.json
& ./.venv/Scripts/cfn-lint.exe -t out/template.yaml -r $region -s out/registry
```

リポジトリの [validate-aws.ps1](../validate-aws.ps1) でも Registry の取得と `ValidateTemplate` を実行できます。このスクリプトは認証済みの非対話型 `cdkdep` で読み取り、対象は 51,200 バイト以内の生成テンプレートです。`-Config config.json` を指定すると、既存バケット・Lambda ZIP 版・ECR ダイジェスト・モデル・KB・資料用 KMS キーの照合も行います。

## アセット発行とスタック作成・更新

書き込みは `put-object` と ECR のイメージ push から始まります。開始前に、対象アカウント、リージョン、配布先、ビルド元、スタックと変更範囲の承認を取ります。CloudFormation の変更セット作成も書き込みです。適用は変更セットの内容をレビューしてから実行します。

```powershell
$deploymentIdentity = Invoke-DeploymentAws $writeProfile @('sts','get-caller-identity','--output','json') | ConvertFrom-Json
if ($deploymentIdentity.Account -ne $identity.Account) { throw 'ReadOnly と配置用のアカウントが一致しません。' }
$deploymentIdentity | Select-Object Account, Arn

$zipKey = "lambda/$buildId.zip"
$zipVersion = Invoke-DeploymentAws $writeProfile @('s3api','put-object','--bucket',$cfg.lambda.bucket,
    '--key',$zipKey,'--body','out/lambda.zip','--query','VersionId','--output','text')
if (-not $zipVersion -or $zipVersion -in @('None','null')) { throw 'ZIP の VersionId を取得できません。' }
Invoke-DeploymentAws $readProfile @('s3api','head-object','--bucket',$cfg.lambda.bucket,
    '--key',$zipKey,'--version-id',$zipVersion)

$registry = "$($identity.Account).dkr.ecr.${region}.amazonaws.com"
$remoteImage = "$registry/$($cfg.runtime.repository):$buildId"
$registryToken = Invoke-DeploymentAws $writeProfile @('ecr','get-login-password')
try {
    $registryToken | wsl docker login --username AWS --password-stdin $registry
    if ($LASTEXITCODE -ne 0) { throw 'ECR の Docker 認証に失敗しました。' }
    wsl docker tag $localImage $remoteImage
    if ($LASTEXITCODE -ne 0) { throw 'Docker タグの設定に失敗しました。' }
    wsl docker push $remoteImage
    if ($LASTEXITCODE -ne 0) { throw 'Runtime イメージの配布に失敗しました。' }
} finally {
    Remove-Variable -Name registryToken -ErrorAction SilentlyContinue
}
$imageDigest = Invoke-DeploymentAws $readProfile @('ecr','describe-images','--repository-name',$cfg.runtime.repository,
    '--image-ids',"imageTag=$buildId",'--query','imageDetails[0].imageDigest','--output','text')
if ($imageDigest -notmatch '^sha256:[a-f0-9]{64}$') { throw 'ECR イメージのダイジェストを取得できません。' }
```

`config.json` の `lambda.key` と `lambda.version` に `$zipKey` と `$zipVersion`、`runtime.digest` に `$imageDigest` を設定し、ローカルで再生成します。初回は `acceptingRequests: false` で配置し、基盤の状態を確認して疎通に移る段階で `true` に更新できます。既存アセットを再利用する場合は、`head-object --version-id` と `describe-images --image-ids imageDigest=…` で参照先を ReadOnly で確認して発行操作を省きます。

```powershell
& $py generate.py --config config.json --inventory
if ($LASTEXITCODE -ne 0) { throw 'テンプレート生成に失敗しました。' }
& ./.venv/Scripts/cfn-lint.exe -t out/template.yaml -r $region -s out/registry
if ($LASTEXITCODE -ne 0) { throw 'テンプレートの lint に失敗しました。' }

$releaseId = (Get-Date -AsUTC -Format 'yyyyMMddHHmmssfff') + '-' + (git rev-parse --short HEAD)
$templateKey = "templates/$releaseId.yaml"
Invoke-DeploymentAws $writeProfile @('s3api','put-object','--bucket',$cfg.lambda.bucket,
    '--key',$templateKey,'--body','out/template.yaml')
$templateUrl = "https://$($cfg.lambda.bucket).s3.${region}.amazonaws.com/$templateKey"
Invoke-DeploymentAws $readProfile @('cloudformation','validate-template','--template-url',$templateUrl)
```

上の URL は同一アカウントの配布例です。テンプレートオブジェクトを非公開のまま CloudFormation の実行主体から参照できるようにし、リリースごとのキーを上書きしないでください。`validate-template` は AWS の基本検査です。テンプレート本文を直接渡せる上限は 51,200 バイトです。この例では追加部署やターゲットでサイズが増える場合も同じ URL 方式を使います。[CloudFormation のテンプレート URL と制限](https://docs.aws.amazon.com/cli/latest/reference/cloudformation/create-change-set.html)

```powershell
$changeType = 'CREATE' # 既存スタックの変更は UPDATE
$changeSet = "release-$releaseId"
Invoke-DeploymentAws $writeProfile @('cloudformation','create-change-set','--stack-name',$stack,
    '--change-set-name',$changeSet,'--change-set-type',$changeType,
    '--template-url',$templateUrl,'--capabilities','CAPABILITY_IAM')
Invoke-DeploymentAws $readProfile @('cloudformation','describe-change-set','--stack-name',$stack,
    '--change-set-name',$changeSet,'--query','{Status:Status,Reason:StatusReason,Changes:Changes[].ResourceChange}')
```

`CREATE_COMPLETE` まで待ち、追加・削除・置換、IAM 変更、既存データへの影響を確認します。更新差分がない場合は適用不要です。生成したテンプレートの IAM 関連差分もレビューします。承認を得てから適用してください。

```powershell
Invoke-DeploymentAws $writeProfile @('cloudformation','execute-change-set','--stack-name',$stack,
    '--change-set-name',$changeSet)
$waiter = if ($changeType -eq 'CREATE') { 'stack-create-complete' } else { 'stack-update-complete' }
Invoke-DeploymentAws $readProfile @('cloudformation','wait',$waiter,'--stack-name',$stack)
```

更新コマンドがエラーになった場合も、先に `describe-change-set`、`describe-stacks`、`describe-stack-events` で変更の受理状況を確認してから再実行を判断します。意図しない変更を戻すときは、前の設定、ZIP VersionId、ECR ダイジェストからテンプレートを再生成し、更新用変更セットをレビューします。

### CDK で同じテンプレートを扱う場合

生成済み YAML と `out/deployment.json` を [CDK アプリ](../cdk_app.cjs) が読み込み、Logical ID を維持します。Node.js と npm がある環境で、固定版の依存を `npm ci` で取得し、`node node_modules/aws-cdk/bin/cdk synth --profile cdkdep` で合成します。既存のバージョン指定アセットを参照するため CDK のアセット配布や bootstrap は不要です。合成結果にも Registry スキーマを指定して lint します。CDK から適用する場合は、同じ承認・差分確認を経て `node node_modules/aws-cdk/bin/cdk deploy <project> --profile cdkdep` を使い、既存環境では前回のスタック名と配置先を確認します。[CDK CfnInclude](https://docs.aws.amazon.com/cdk/v2/guide/use-cfn-template.html)

## デプロイ後の ReadOnly 確認

```powershell
$deployed = (Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stack,
    '--output','json') | ConvertFrom-Json).Stacks[0]
$deployed | Select-Object StackId, StackStatus, Outputs
$stackId = $deployed.StackId
$resources = (Invoke-DeploymentAws $readProfile @('cloudformation','list-stack-resources',
    '--stack-name',$stackId,'--output','json') | ConvertFrom-Json).StackResourceSummaries
$resources | Select-Object LogicalResourceId, PhysicalResourceId, ResourceType, ResourceStatus

foreach ($table in $resources | Where-Object ResourceType -eq 'AWS::DynamoDB::Table') {
    Invoke-DeploymentAws $readProfile @('dynamodb','describe-time-to-live','--table-name',$table.PhysicalResourceId)
}
foreach ($log in $resources | Where-Object ResourceType -eq 'AWS::Logs::LogGroup') {
    Invoke-DeploymentAws $readProfile @('logs','describe-log-groups','--log-group-name-prefix',
        $log.PhysicalResourceId,'--query','logGroups[].[logGroupName,retentionInDays]')
}
foreach ($runtime in $resources | Where-Object ResourceType -eq 'AWS::BedrockAgentCore::Runtime') {
    # Runtime の ARN と ID のどちらが返った場合も CLI の ID に揃える。
    $runtimeId = ($runtime.PhysicalResourceId -split '/')[-1]
    Invoke-DeploymentAws $readProfile @('bedrock-agentcore-control','get-agent-runtime',
        '--agent-runtime-id',$runtimeId,'--query','{Status:status,Platform:platformVersion,Lifecycle:lifecycleConfiguration}')
    Invoke-DeploymentAws $readProfile @('bedrock-agentcore-control','get-agent-runtime-endpoint',
        '--agent-runtime-id',$runtimeId,'--endpoint-name','DEFAULT','--query','{Status:status,Version:liveVersion}')
    Invoke-DeploymentAws $readProfile @('logs','describe-log-groups',
        '--log-group-name-prefix',"/aws/bedrock-agentcore/runtimes/${runtimeId}-DEFAULT",
        '--query','logGroups[].[logGroupName,retentionInDays]')
}
$gateway = $resources | Where-Object LogicalResourceId -eq 'Gateway'
$gatewayId = ($gateway.PhysicalResourceId -split '/')[-1]
Invoke-DeploymentAws $readProfile @('bedrock-agentcore-control','get-gateway','--gateway-identifier',$gatewayId,
    '--query','{Status:status,Authorization:authorizerType}')
Invoke-DeploymentAws $readProfile @('bedrock-agentcore-control','list-gateway-targets',
    '--gateway-identifier',$gatewayId,'--query','items[].[name,status]')
```

スタックが `CREATE_COMPLETE` または `UPDATE_COMPLETE`、全 Runtime と `DEFAULT` エンドポイント、Gateway と各ターゲットが `READY` であることを確認します。TTL は `KeyLedger` の `deleteAfter`、`Conversations` の `expiresAt` がそれぞれ `ENABLED` になるまで待ちます。ログ保持は Runtime の既定ログと CloudFormation の `AWS::Logs::LogGroup` が 180 日であることを確認します。読み取り確認の後、運用責任者の承認を得て次の API 疎通を行います。疎通では推論や DynamoDB の書き込みが発生します。[Runtime エンドポイントの確認](https://docs.aws.amazon.com/cli/latest/reference/bedrock-agentcore-control/get-agent-runtime-endpoint.html) · [DynamoDB TTL の属性と状態](https://docs.aws.amazon.com/cli/latest/reference/dynamodb/describe-time-to-live.html)

## 業務システムの接続

### システム別キーの管理

スタックはキー台帳 `KeyLedger` を作ります。システム別キーの発行、許可部署、期限、失効、配布はキー管理者が担当します。キー管理経路から業務システムのシークレット保管先へ渡し、キーをソース、設定例、CLI 引数、ログに入れないでください。ツール署名用の部署別 KMS 鍵はスタックが管理します。

キーは `kid.secret` です。`kid` は暗号学的乱数 16 バイト、`secret` は暗号学的乱数 32 バイトをパディングなしの Base64url にしたものです。管理側が登録するキー行の契約は次のとおりです。台帳にはシークレット本文を保存せず、キー管理権限は `KEY#` の行に限定します。[認証実装](../app/handlers.py)

| 属性 | DynamoDB 型と値 |
| --- | --- |
| `pk` | S。 `KEY#<kid>` |
| `systemId` | S。英数字と `_`、`-` で 1～64 文字の安定した ID |
| `departments` | SS。許可する部署 ID の集合 |
| `digest` | S。Base64url を復号した 32 バイトの SHA-256、小文字の 16 進文字列 |
| `expiresAt` | N。認証の有効期限、UTC の Unix 秒 |
| `revoked` | BOOL。有効なキーは `false`。失効時に条件付き更新で `true` にする |

台帳の TTL 属性 `deleteAfter` はツール証明の短寿命 nonce 行に使います。システム別キーの認証期限は `expiresAt` で判定します。

ローテーションでは同じ `systemId` で新しいキーを発行し、保護された経路で配布して切り替えた後、旧キーを失効させます。オーソライザーはキャッシュなしでキー行を強整合読み取りします。失効は次の認証判定から反映されます。

### 同期呼び出しと会話継続

`ApiUrl` の `POST /v1/departments/{departmentId}/invoke` に `Content-Type: application/json` と `X-Department-Key` を付けます。本文全体は UTF-8 で 32 KiB 以下です。初回は `prompt` のみ、継続時はその応答の `conversationId` を同じ `systemId` と部署で送ります。会話 ID は 32 桁の小文字 16 進数です。

```powershell
# $departmentKey は呼び出し元の保護された設定から取得済みとする。
$apiUrl = ($deployed.Outputs | Where-Object OutputKey -eq 'ApiUrl').OutputValue
$uri = "$apiUrl/v1/departments/sales/invoke"
$headers = @{ 'X-Department-Key' = $departmentKey }
$first = Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType 'application/json; charset=utf-8' `
    -Body (@{ prompt = '検証用の識別語はサンプルです。' } | ConvertTo-Json -Compress) -TimeoutSec 35
$next = Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType 'application/json; charset=utf-8' `
    -Body (@{ prompt = '直前に伝えた識別語は何ですか？'; conversationId = $first.conversationId } |
        ConvertTo-Json -Compress) -TimeoutSec 35
$next | Select-Object requestId, conversationId
```

`200` の応答は `result.answer`、`conversationId`、`requestId` を含みます。認可後に呼び出し Lambda が部署 Runtime の `DEFAULT` を直接起動し、同じ HTTP リクエストで最終結果を返します。Runtime のアプリ処理予算は最大 23 秒、呼び出し Lambda は 28 秒、HTTP API の統合は 30 秒です。

DynamoDB には成功したターンを 7 日間保存し、継続時は有効な直近最大 6 ターンを参照します。各ターンの `expiresAt` 到達時点でアプリが参照対象から外し、DynamoDB の物理削除はその後に行われます。最新ターンの期限を過ぎた会話を続ける場合は `404` になり、新しい会話を開始できます。別の部署または `systemId` に同じ会話 ID を渡しても元の履歴は開けません。[DynamoDB TTL](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html)

疎通では専用キーと合成データを使い、許可された部署での新規・継続、許可されていない部署での `403`、キーなし・無効・失効キーの拒否を確認します。入口の拒否の HTTP ステータスは、ヘッダー欠落時の `401` または認可拒否時の `403` です。無効キーや部署拒否で Runtime 起動ログが出ないことも確認します。直接起動の拒否など、詳細は[実環境の検証項目](#実環境の検証項目)を参照してください。

### 失敗時の切り分け

| 応答 | 確認と対処 |
| --- | --- |
| `400 INVALID_REQUEST` | JSON、サイズ、`prompt`、会話 ID の形式を修正する |
| `401` / `403` | ヘッダー、キー期限・失効、部署の許可とデプロイ済み部署 ID を確認する |
| `404 CONVERSATION_NOT_FOUND` | 会話 ID、部署、`systemId`、有効期限を確認し、継続できない場合は新規会話を開始する |
| `409` | 同じ会話への並行送信を止め、先行処理の完了を確認してから、必要なターンだけ手動で送る |
| `503 INVOCATION_PAUSED` | 計画停止の解除後に手動で再実行する |
| `502` / `504`、クライアント側タイムアウト | リクエスト ID と時刻から起動・保存状況を確認して、結果が不明なら重複ターンの可能性を判断してから手動で再実行する |

API Gateway のアクセスログ、呼び出し Lambda、対象 Runtime の順に `requestId` を確認します。Runtime の `stage` から履歴読み取り、KB 検索、S3、ツール、推論、履歴保存を切り分けます。必要に応じて Gateway ターゲット側のログも確認します。本文やキー、署名ヘッダーを調査ログへ追加しないでください。タイムアウト時に保存済みか判断できないことがあり、同じ本文の再送で同一処理になる保証はありません。クライアントは自動再送を無効にし、`200` の応答を受け取った時点で会話 ID を保存します。

## 部署・ターゲット・鍵の変更

- 新しい部署は `departments` に未使用の ID を追加し、資料プレフィックスと KB を指定します。Runtime、専用 IAM ロール、HMAC 鍵、呼び出しマップ、ツールの許可が変わります。配備後にキー管理者がクライアントの許可部署を更新します。既存部署 ID の変更は新規作成と旧リソースの削除につながり、会話の分離にも影響します。
- 追加の管理対象 MCP ターゲットは `mcpTargets` に名前と `departments` を指定します。例は `"mcpTargets": {"support-info": {"departments": ["support"]}}` です。管理用 HTTP API、Lambda、Gateway Target と関連 IAM が作成されます。初期ターゲットは `department-info` です。生成器の上限は部署 10、追加ターゲット 2 です。
- 追加ターゲットのツール定義を更新した場合は、承認後に動的ターゲットを同期し、`READY` とツール一覧を確認します。[Gateway ターゲット同期の CLI](https://docs.aws.amazon.com/cli/latest/reference/bedrock-agentcore-control/synchronize-gateway-targets.html)
- 資料・KB・ツールの許可境界を変更する場合は、`acceptingRequests: false` を適用し、進行中の処理と旧 Runtime セッションの終了を確認してから変更します。下流の状態と想定した許可を確認した後に受付を再開します。
- HMAC 鍵を切り替える場合は、新世代を `keyGenerations` に加えて検証側に行き渡らせてから、別の更新で `signingGeneration` を新世代に変更します。旧 Runtime セッションが終了し、旧署名が期限を過ぎてから旧世代を外します。旧鍵の削除待機期間は 7 日です。
- 更新前に `out/resources.md` と変更セットで、Runtime とエンドポイント、ポリシー、鍵、会話テーブル、キー台帳、ログの置換や削除を確認します。配布物の旧バージョンは、切り戻しで参照する期間中は保持します。
- 会話テーブルの置換は旧履歴の消失を伴います。保持したキー台帳を再利用する場合は、スタックへのインポートや行の移行を計画します。

## 検証環境の削除

1. ReadOnly でデプロイ後の確認を完了し、今回作成したスタックの完全な ARN、アカウント、リージョン、CloudFormation のリソース一覧、`KeyLedgerName` 出力を記録します。利用元を停止し、会話・ログの消失と終了保護の状態を所有者と確認します。削除前にテンプレートを取得し、`KeyLedger` に `DeletionPolicy: Retain` があり、他の管理対象には保持指定がないことを確認します。
2. 削除の承認後、対象スタック ARN を指定して削除し、ReadOnly で完了を待ちます。

   ```powershell
   $target = (Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stackId,
       '--output','json') | ConvertFrom-Json).Stacks[0]
   if ($target.StackId -cne $stackId -or $target.StackStatus -notin @('CREATE_COMPLETE','UPDATE_COMPLETE')) {
       throw '削除するスタックの ARN と状態を確認してください。'
   }
   $ledgerName = ($deployed.Outputs | Where-Object OutputKey -eq 'KeyLedgerName').OutputValue
   if (-not $ledgerName -or $ledgerName -ne ($resources | Where-Object LogicalResourceId -eq 'KeyLedger').PhysicalResourceId) {
       throw 'キー台帳の物理名が確認できません。'
   }
   Invoke-DeploymentAws $writeProfile @('cloudformation','delete-stack','--stack-name',$stackId)
   Invoke-DeploymentAws $readProfile @('cloudformation','wait','stack-delete-complete','--stack-name',$stackId)
   Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stackId,
       '--query','Stacks[0].StackStatus','--output','text')
   Invoke-DeploymentAws $readProfile @('cloudformation','list-stack-resources','--stack-name',$stackId,
       '--query','StackResourceSummaries[].[LogicalResourceId,PhysicalResourceId,ResourceStatus]')
   Invoke-DeploymentAws $readProfile @('dynamodb','describe-table','--table-name',$ledgerName,
       '--query','Table.[TableName,TableStatus]')
   ```

3. ReadOnly でスタックが `DELETE_COMPLETE`、`KeyLedger` が `DELETE_SKIPPED` かつテーブルが `ACTIVE` であること、他の管理対象が削除済みであることを確認します。削除前に控えた ID で Runtime、Gateway、会話テーブルを照会し、存在しないことを確認します。Runtime の既定ログはカスタムリソースがスタックの所有タグを照合して削除します。CloudWatch Logs の `describe-log-groups --log-group-name-prefix` で記録したグループが消えたことを確認します。KMS 鍵はサービスの待機期間中は `PendingDeletion` です。失敗時はスタックイベントを取得し、残存理由を確認します。
4. 保持した台帳はスタックから独立します。キー台帳の所有者が再利用・監査・保管義務とデータ廃棄可否を判断し、別途手動で DynamoDB の対象テーブルを削除します。削除後に ReadOnly で `describe-table` が `ResourceNotFoundException` になることを確認します。
5. 既存の資料 S3、KB とインデックス、資料暗号化キーは各所有者が管理を続けます。配布 S3 の ZIP オブジェクトバージョン、テンプレート、ECR イメージもスタック外に残ります。配布物の所有者が他環境からの参照と保管要件を確認し、必要に応じて個別に整理します。

項目が残った場合はスタックイベントと対象サービスの状態で、削除処理中、保持、削除失敗を判別します。[CloudFormation の削除ポリシー](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-deletionpolicy.html) · [KMS 鍵の削除待機期間](https://docs.aws.amazon.com/kms/latest/developerguide/deleting-keys.html)

## 実環境の検証項目

ローカルではサンプル設定からの YAML 生成、単体テスト、Lambda ZIP の作成を確認済みです。実設定によるスタックの作成・更新・削除と API 疎通は未検証です。対象環境で ReadOnly の確認を完了し、承認後に合成データを使って次を確認します。

- Runtime V2 の初回起動と S3 マウント、許可範囲の一覧・読み取り、別部署と書き込み先への拒否。マウントが失敗した場合は AWS が要求した権限を特定し、部署プレフィックスの分離に与える影響を確認します。
- 許可 KB の `Retrieve`、他部署 KB と `RetrieveAndGenerate` の拒否、同一リージョンの非ストリーム推論、HTTP API の統合タイムアウト内の応答。
- 呼び出し Lambda の正常起動と、許可されていない主体からの直接起動拒否。Runtime ARN、会話パーティション、セッション ID の IAM 制約。
- Gateway のツール完全修飾名、Lambda client context の証明ヘッダー、正しい MAC、不正な MAC、nonce 再使用の結果。追加 MCP ターゲットでは IAM 認可、ツール一覧同期と、業務呼び出し時の証明伝播。
- セッション終了後の会話復元、別部署・別システムの会話 ID 拒否、TTL 境界、並行要求、タイムアウトと履歴保存結果の相関。
- 既存部署を維持した部署・MCP ターゲットの追加、失敗更新後の復帰、ログの保持日数と記録内容。
