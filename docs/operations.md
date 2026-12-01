# 部署用 AgentCore Runtime のデプロイと運用

Python で CloudFormation テンプレートを生成し、部署共通の Runtime CodeZip と Lambda ZIP の不変バージョンを指定して、1 スタックに配置します。以下の例はリポジトリルートで実行します。[設計書](../DESIGN.md)に認可とデータ分離、[リソース一覧](resources.md)にサンプル構成の管理対象をまとめています。実環境の作成・更新・削除と疎通は[実環境の検証項目](#実環境の検証項目)と照合してください。

## 事前に用意するもの

| 対象 | 確認すること |
| --- | --- |
| ローカル | Python 3.12、AWS CLI v2、PowerShell 7 |
| リージョンとモデル | サンプルは `us-east-1` と同一リージョンで呼ぶ `amazon.nova-lite-v1:0`。生成器が許可する組み合わせに限る。AgentCore Runtime V2、S3 マウント、Gateway のヘッダー伝播、対象モデルの利用可否を確認する |
| 部署資料 | 部署ごとに既存 S3 のバケットと重複しないプレフィックス、別々の Bedrock Knowledge Base（KB）を用意する。対象アカウント・リージョン、資料の分離、KB の状態とデータ同期を所有者と確認する |
| S3 の SSE-KMS | 該当する部署のみ設定に既存キー ID を指定し、バケットとキーポリシーが Runtime 実行ロールからの読み取りと復号を許すことを所有者と確認する |
| 配布アセット | 同一アカウント・リージョンでバージョニングを有効にした既存の非公開 S3 バケット。Runtime ZIP と Lambda ZIP は別々のキーに格納する |
| 操作権限 | 事前・事後調査用の ReadOnly プロファイル、配布・CloudFormation 変更用のプロファイル、システム別キー管理用の権限を用意する |

既存の資料 S3、資料暗号化キー、KB とそのインデックス、配布用 S3 はスタック外で管理します。ロールが使うプレフィックスにはその部署に開示できる資料を配置してください。モデルのアカウント利用条件も事前準備の範囲です。料金と保管費は[費用見積もり](cost-estimate.md)を参照してください。[Runtime のプラットフォーム](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html) · [Bedrock のモデル利用](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html)

## ローカル設定とビルド

初回は [config.example.json](../config.example.json) を `config.json` にコピーします。既存の `config.json` がある場合はその内容を編集してください。`config.json` と `out/` は Git 管理外です。

| 設定 | 入力する値 |
| --- | --- |
| `project` | 小文字英数字とハイフンで構成する識別子。Runtime などの名前に使うため、運用開始後は維持する |
| `region`, `model` | 配置リージョンと生成器が許可するモデル。AWS CLI のリージョンにも `region` を使う |
| `lambda.bucket`, `lambda.key`, `lambda.version` | 配布用バケット、ZIP のキー、アップロード応答に含まれる `VersionId` |
| `runtime.bucket`, `runtime.key`, `runtime.version` | 同じ配布用バケット、Runtime 専用 ZIP のキー、アップロード応答の `VersionId`。両ZIPのキーは部署資料のマウント範囲外に置く |
| `departments` | 安定した部署 ID ごとに `label`, `bucket`, 末尾が `/` の `prefix`, `kb` を指定。必要に応じて `documentKeyId` と、マウントした部署プレフィックス直下の UTF-8 テキスト名 `contextFile` を指定する |
| `environment`, `allowSharedVerificationData` | 既定は `production` と `false`。同一の資料参照を許可するのは、承認済みの独立した検証スタックで `verification` と `true` を指定したときのみ。検証用の資料・KBを使い、通常スタックとは別の `project` を指定する |
| `existingKeyLedgerName` | 任意。同一アカウント・リージョンで保持したキー台帳の物理名。省略すると新規作成する。設定例では省略している |
| `mcpTargets` | 管理対象の追加ターゲット。初期構成は空のオブジェクト。追加方法は後述 |
| `acceptingRequests` | 既定は `true`。計画停止時に `false` を適用すると認証・認可を通過した新規リクエストに `503` を返す |

まずサンプル値のまま生成し、ローカルテストと ZIP の検査を行います。実環境向けの生成は 両 ZIP の VersionIdを取得してから再実行します。

```powershell
python -m venv .venv
$py = './.venv/Scripts/python.exe'
& $py -m pip install -r requirements-dev.txt
& $py generate.py --config config.example.json --inventory
& $py -m unittest discover -s tests
& $py package_lambda.py
& $py -m zipfile -t out/lambda.zip
& $py package_runtime.py
& $py -m zipfile -t out/runtime.zip
```

`out/resources.md` は生成した構成のリソース一覧です。環境を切り替えて生成すると `out/template.yaml` とともに上書きされます。Lambda ZIP は `app/` を同梱し、Python 3.12 Lambda 環境の SDK を使います。`package_lambda.py` は ZIP とその SHA-256 を出力します。[Lambda Python の ZIP 配布](https://docs.aws.amazon.com/lambda/latest/dg/python-package.html)

Runtime ZIP は、固定版の Linux ARM64 用ホイールと `runtime_main.py` を ZIP のルートに格納します。AgentCore の管理 Python 3.12 で、既存の `GET /ping` と `POST /invocations` を提供します。ローカルでは ZIP を展開し、展開先で `python runtime_main.py` を起動して、`http://127.0.0.1:8080/ping` の応答を確認します。V2 セッション権限、S3 マウント、KB、Gateway は実環境の疎通で確認します。[Python の直接コード配布](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-get-started-code-deploy-python.html)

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

認証主体、アカウント、リージョン、配布バケットの `Enabled`、KB の `ACTIVE` を確認します。S3 の `LocationConstraint` が `null` なら `us-east-1` です。モデルはリージョンと利用資格が `AVAILABLE`、認可が `AUTHORIZED` であることを確認します。契約欄が返る場合も確認してください。ここでの確認は現在の主体による管理面の照会です。Runtime ロールでの実アクセスは疎通で確かめます。サンプルの S3・KB・ZIP 参照は架空です。既存の配布物を使う場合は実際の 両 ZIP の VersionIdも読み取り確認し、新規配布の場合は承認後に確定します。更新時は `describe-stacks` と `get-template` も取得し、現在のスタックとテンプレートを照合します。[モデル利用可否の CLI](https://docs.aws.amazon.com/cli/latest/reference/bedrock/get-foundation-model-availability.html)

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

リポジトリの [validate-aws.ps1](../validate-aws.ps1) でも Registry の取得と `ValidateTemplate` を実行できます。既定の `default` が認証済みの非対話型 ReadOnly プロファイルであることを確認します。環境に応じて `-ReadProfile` で指定できます。`-Config config.json` を指定すると、既存バケット、両 ZIP の版、Runtime ZIP の暗号化、モデル、KB、資料用 KMS 鍵、既存キー台帳も照合します。生成 YAML が本文上限の 51,200 バイトを超える場合は、内容を変えずに圧縮した JSON を `-TemplatePath` に指定するか、非公開のテンプレート URL を使用します。CDK 合成で `S3BucketMount` の警告が出る場合は、合成後にも設定が残り、対象リージョンの Registry と `cfn-lint` で受理されることを確認します。

## アセット発行とスタック作成・更新

アセットは専用の発行権限を持つ主体で配布します。既存の CDK ブートストラップ環境では、Lambda ZIP と Runtime ZIP をそれぞれ S3 ファイルアセットにして CDK のファイル発行ロールで発行できます。発行したキー、版、暗号化は ReadOnly の `head-object` で確認します。対象アカウント、リージョン、配布先、ビルド元、スタックと変更範囲を確認し、変更セットの内容をレビューしてから適用します。次は直接アップロード権限があり、配布先が SSE-S3 を許可する場合の例です。

```powershell
$deploymentIdentity = Invoke-DeploymentAws $writeProfile @('sts','get-caller-identity','--output','json') | ConvertFrom-Json
if ($deploymentIdentity.Account -ne $identity.Account) { throw 'ReadOnly と配置用のアカウントが一致しません。' }
$deploymentIdentity | Select-Object Account, Arn

$buildId = (Get-Date -AsUTC -Format 'yyyyMMddHHmmss') + '-' + (git rev-parse --short HEAD)
foreach ($asset in @('lambda', 'runtime')) {
    $zipPath = "out/$asset.zip"
    $key = "$asset/$buildId.zip"
    $version = Invoke-DeploymentAws $writeProfile @('s3api','put-object','--bucket',$cfg[$asset].bucket,
        '--key',$key,'--body',$zipPath,'--server-side-encryption','AES256',
        '--expected-bucket-owner',$identity.Account,'--query','VersionId','--output','text')
    if (-not $version -or $version -in @('None','null')) { throw "$asset ZIP の VersionId を取得できません。" }
    Invoke-DeploymentAws $readProfile @('s3api','head-object','--bucket',$cfg[$asset].bucket,
        '--key',$key,'--version-id',$version,'--expected-bucket-owner',$identity.Account,
        '--query','{VersionId:VersionId,Length:ContentLength,Encryption:ServerSideEncryption}')
    $cfg[$asset].key = $key
    $cfg[$asset].version = $version
}
$cfg | ConvertTo-Json -Depth 20 | Set-Content -Encoding utf8NoBOM config.json
```

Runtime ZIP が SSE-KMS で保存される場合は、`head-object` の `SSEKMSKeyId` と AWS KMS で同一アカウント・リージョンの有効な鍵を照合し、`runtime.kmsKeyId` に鍵 ID を指定します。配布主体と CloudFormation 実行主体にも、それぞれの処理に必要な S3 と KMS の許可が既存ポリシーにあることを確認します。Runtime ロールの配布物権限は、対象の Runtime ZIP と `s3:VersionId` で絞ります。既存配布物を再利用する場合は両 ZIP を `head-object --version-id` で確認して発行を省きます。初回は `acceptingRequests: false` で配置し、基盤の状態を確認して疎通に移る段階で `true` に更新できます。[直接コード配布の権限](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-code-deploy-common-issues.html) [S3のSSE-KMS](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html)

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

更新コマンドがエラーになった場合も、先に `describe-change-set`、`describe-stacks`、`describe-stack-events` で変更の受理状況を確認してから再実行を判断します。意図しない変更を戻すときは、前の設定と両 ZIP の VersionId からテンプレートを再生成し、更新用変更セットをレビューします。

### CDK で同じテンプレートを扱う場合

生成済み YAML と `out/deployment.json` を [CDK アプリ](../cdk_app.cjs) が読み込み、Logical ID を維持します。Node.js と npm がある環境で、固定版の依存を `npm ci` で取得し、`node node_modules/aws-cdk/bin/cdk synth --profile cdkdep` で合成します。Lambda と Runtime の ZIP は先に発行し、その版を設定に記録してください。

既存ブートストラップの標準ロールでテンプレートを配布する場合は、承認済みバケットとリリース専用プレフィックスを合成時に指定します。CDK 実行者のアカウント、設定のリージョン、配布先を事前に照合します。プロジェクト名、対象アカウント、リージョンとロール ARN をクラウドアセンブリで再確認してください。以下の変数には同じリリースの値を引き継ぎます。

```powershell
node node_modules/aws-cdk/bin/cdk synth --no-lookups --profile $writeProfile -c "bootstrapFileBucket=$($cfg.runtime.bucket)" -c "bootstrapFilePrefix=$releasePrefix" --output $assembly
node node_modules/aws-cdk/bin/cdk diff $stack --no-change-set --app $assembly --profile $writeProfile
# 差分の承認後
node node_modules/aws-cdk/bin/cdk deploy $stack --app $assembly --profile $writeProfile
```

`$releasePrefix` の末尾は `/` とし、`$assembly` は Git 管理外の出力先にします。合成結果にも対象リージョンの Registry スキーマを指定して lint します。デプロイではテンプレートのオブジェクト版も記録します。[CDK CfnInclude](https://docs.aws.amazon.com/cdk/v2/guide/use-cfn-template.html) [CDK の合成と既存ブートストラップ](https://docs.aws.amazon.com/cdk/v2/guide/synthesizer-reference.html)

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
if ($cfg.existingKeyLedgerName) {
    Invoke-DeploymentAws $readProfile @('dynamodb','describe-time-to-live','--table-name',$cfg.existingKeyLedgerName)
}
foreach ($log in $resources | Where-Object ResourceType -eq 'AWS::Logs::LogGroup') {
    Invoke-DeploymentAws $readProfile @('logs','describe-log-groups','--log-group-name-prefix',
        $log.PhysicalResourceId,'--query','logGroups[].[logGroupName,retentionInDays]')
}
foreach ($runtime in $resources | Where-Object ResourceType -eq 'AWS::BedrockAgentCore::Runtime') {
    # Runtime の ARN と ID のどちらが返った場合も CLI の ID に揃える。
    $runtimeId = ($runtime.PhysicalResourceId -split '/')[-1]
    Invoke-DeploymentAws $readProfile @('bedrock-agentcore-control','get-agent-runtime',
        '--agent-runtime-id',$runtimeId,'--query','{Status:status,Platform:platformVersion,Code:agentRuntimeArtifact.codeConfiguration,Lifecycle:lifecycleConfiguration}')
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

既定ではスタックがキー台帳 `KeyLedger` を作ります。`existingKeyLedgerName` を指定した場合は既存台帳を参照します。システム別キーの発行、許可部署、期限、失効、配布はキー管理者が担当します。キー管理経路から業務システムのシークレット保管先へ渡し、キーをソース、設定例、CLI 引数、ログに入れないでください。ツール署名用の部署別 KMS 鍵はスタックが管理します。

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
- 会話テーブルの置換は旧履歴の消失を伴います。保持したキー台帳は再デプロイ時に指定できます。

## 保持したキー台帳の再利用

1. 初回は `existingKeyLedgerName` を省略して作成する。ReadOnly で `KeyLedgerName` の物理名、テーブル ARN、`TableId`、スタック ARN を記録する。
2. 初回スタックを削除した後、台帳が `ACTIVE` で残っていることを確認する。
3. 再デプロイの設定に `"existingKeyLedgerName": "example-retained-keys"` の形式で記録した名前を設定する。`example-retained-keys` は架空の名前。`validate-aws.ps1 -Config config.json -ReadProfile readonly -Region <region>` で、同一アカウント・リージョンのARN、`ACTIVE`、文字列の `pk` だけを使うHASHキー、KMS暗号化の `ENABLED`、`deleteAfter` TTLの `ENABLED` を照合する。所有者と既存のキー行の契約、KMSキーポリシーやテーブルのリソースポリシーも確認する。[DynamoDBの暗号化](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/encryption.tutorial.html) [TTLの読み取り](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TimeToLiveDescription.html)
4. `KeyLedger` の作成が変更セットに含まれず、認証・nonce 用 IAM が指定テーブルを参照していることをレビューする。再デプロイ後はスタック ARN が新しくなり、`KeyLedgerName`、テーブル ARN、`TableId` が一致することを確認する。認証 Lambda とツール Lambda の `KEY_TABLE` と、対応する IAM の `KEY#` 読取り、`NONCE#` 書込みも照合する。再デプロイしたスタックの削除後に元の台帳が同じ `TableId` のまま `ACTIVE` で残ることを確認する。

## 検証環境の削除

1. ReadOnly でデプロイ後の確認を完了し、今回作成したスタックの完全な ARN、アカウント、リージョン、CloudFormation のリソース一覧、`KeyLedgerName` 出力を記録します。利用元を停止し、会話・ログの消失と終了保護の状態を所有者と確認します。削除前にテンプレートを取得します。スタックで作成した台帳は `KeyLedger` の `DeletionPolicy: Retain` を、既存台帳を参照する場合は `KeyLedger` が管理対象に含まれないことを確認します。
2. 削除の承認後、対象スタック ARN を照合し、ReadOnly で完了を待ちます。CDK が配置したスタックは、配置時のクラウドアセンブリと同じスタック名を `cdk destroy <stack-name> --app <assembly-directory> --profile <deployment-profile>` に渡します。CDK は名前で対象を選ぶため、実行直前にその名前の現在の ARN が記録と一致することを確認します。CloudFormation CLI で削除する場合は、次のように ARN を指定できます。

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
   Invoke-DeploymentAws $writeProfile @('cloudformation','delete-stack','--stack-name',$stackId)
   Invoke-DeploymentAws $readProfile @('cloudformation','wait','stack-delete-complete','--stack-name',$stackId)
   Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stackId,
       '--query','Stacks[0].StackStatus','--output','text')
   Invoke-DeploymentAws $readProfile @('cloudformation','list-stack-resources','--stack-name',$stackId,
       '--query','StackResourceSummaries[].[LogicalResourceId,PhysicalResourceId,ResourceStatus]')
   Invoke-DeploymentAws $readProfile @('dynamodb','describe-table','--table-name',$ledgerName,
       '--query','Table.[TableName,TableArn,TableId,TableStatus]')
   ```

3. ReadOnly でスタックが `DELETE_COMPLETE`、キー台帳が `ACTIVE` であること、他の管理対象が削除済みであることを確認します。スタックで作成した `KeyLedger` は `DELETE_SKIPPED`、既存参照の台帳はスタックリソース一覧に現れません。削除前に控えた ID で Runtime、Gateway、会話テーブルを照会し、存在しないことを確認します。Runtime の既定ログはカスタムリソースがスタックの所有タグを照合して削除します。CloudWatch Logs の `describe-log-groups --log-group-name-prefix` で記録したグループが消えたことを確認します。KMS 鍵はサービスの待機期間中は `PendingDeletion` です。失敗時はスタックイベントを取得し、残存理由を確認します。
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

別の一時 Runtime では、同じリージョンで Python 3.12 の CodeZip と V2 の固定プレフィックス S3 マウントを組み合わせ、合成ファイルを実際に読み取れました。3 部署のスタック検証は、受付を停止した状態での作成・削除と設定の確認です。

3 部署スタックでの API 疎通とマウント読み取り、部署間分離、稼働中のスタック更新は今後の確認項目です。対象環境で ReadOnly の確認を完了し、承認後に合成データを使って確認します。AWS CLI の出力に `platformVersion` やマウント設定がない場合は、これらのフィールドを扱える CLI または SDK で `GetAgentRuntime` を照会してください。[GetAgentRuntime](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_GetAgentRuntime.html)

- Runtime の `get-agent-runtime` で `codeConfiguration` の Python 3.12、専用キー、VersionId を照合する。Runtime V2 の初回起動、S3 マウント、許可範囲の一覧・読み取り、別部署と書き込み先への拒否を確認する。承認済みの共用検証では両方のロールに共有データが許可されるため、別部署データの拒否は参照を分けた構成で確認する。
- 許可 KB の `Retrieve`、他部署 KB と `RetrieveAndGenerate` の拒否、同一リージョンの非ストリーム推論、HTTP API の統合タイムアウト内の応答。
- 呼び出し Lambda の正常起動と、許可されていない主体からの直接起動拒否。Runtime ARN、会話パーティション、セッション ID の IAM 制約。
- Gateway のツール完全修飾名、Lambda client context の証明ヘッダー、正しい MAC、不正な MAC、nonce 再使用の結果。追加 MCP ターゲットでは IAM 認可、ツール一覧同期と、業務呼び出し時の証明伝播。
- セッション終了後の会話復元、別部署・別システムの会話 ID 拒否、TTL 境界、並行要求、タイムアウトと履歴保存結果の相関。
- 既存部署を維持した部署・MCP ターゲットの追加、失敗更新後の復帰、ログの保持日数と記録内容。
