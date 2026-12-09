# CDKデプロイ手順

リポジトリのルートでPowerShell 7を開きます。[デプロイ設定の準備](deployment-config.md)に沿って作成済みの `config.json` を使います。以下のブロックは、同じPowerShellで上から順に実行します。

## デプロイの流れ

1. [コードをテストしてZIPを作る](#ビルドとローカルテスト)。
2. [CLI認証](#コンソール認証で変更用プロファイルを準備する)と[AWSの事前確認](#aws-の読み取り事前確認)を行う。
3. [ZIPをS3へ発行](#zip-の発行と版の記録)し、その版で[配置テンプレートを作る](#配置用テンプレートの生成と検証)。
4. [CDKで合成・差分確認・デプロイ](#cdk-で合成差分確認デプロイ)する。
5. [ReadOnlyで配置結果を確認](#デプロイ後の-readonly-確認)する。

## ビルドとローカルテスト

初回は以下の4行でPython環境と、応答ブリッジ・CDKのNode.js依存を準備します。新しいPowerShellを開いたときは、後続のコマンドのために `$py` を指定してください。

```powershell
py -3.14 -m venv .venv
$py = './.venv/Scripts/python.exe'
& $py -m pip install -r requirements-dev.txt
npm ci
```

サンプル設定を合成してテストを実行し、両ZIPを作成・検査します。実環境用のテンプレートは両ZIPの `VersionId` を取得してから生成します。

```powershell
& $py generate.py --config config.example.json --inventory
& $py -m unittest discover -s tests
node --test tests/response_stream.test.cjs
& $py package_lambda.py
& $py -m zipfile -t out/lambda.zip
& $py package_runtime.py
& $py -m zipfile -t out/runtime.zip
```

`out/resources.md` は生成した構成のリソース一覧です。環境を切り替えて生成すると `out/template.yaml` とともに上書きされます。Lambda ZIP はPython 3.12用の `app/` とNode.js 26用の `response_stream.js` を含みます。`response_stream.js` は、`package_lambda.py` が `scripts/build-bridge.cjs` で毎回作り直すesbuildのバンドルです。AG-UIのSDK（`@ag-ui/client`、`@ag-ui/core`、`@ag-ui/encoder` とその依存）を1ファイルに含め、AWS SDK for JavaScriptとPythonのboto3は各Lambdaランタイムに同梱されたものを使います。`package_lambda.py` はZIPとSHA-256を出力します。Node.js 24以降のLambdaはコールバック形式のハンドラーに対応せず、ハンドラーや応答ストリームの終了後に未完了のPromiseを待ちません。`response_stream.js` は非同期ハンドラーで応答ストリームの完了までawaitします。 [Node.jsハンドラー](https://docs.aws.amazon.com/lambda/latest/dg/nodejs-handler.html) [応答ストリーミング関数](https://docs.aws.amazon.com/lambda/latest/dg/config-rs-write-functions.html) [Lambda PythonのZIP配布](https://docs.aws.amazon.com/lambda/latest/dg/python-package.html) [Lambda Node.jsのZIP配布](https://docs.aws.amazon.com/lambda/latest/dg/nodejs-package.html)

Runtime ZIP は、固定版の Linux ARM64 用ホイール、`runtime_main.py`、共通の実行コード、`agents/` の部署別Pythonコード、Strands SDKとAG-UIの `ag-ui-protocol` を含む固定版依存を格納します。AgentCore の管理 Python 3.14 で、既存の `GET /ping` と `POST /invocations` を提供します。Windowsやx64でのローカル確認では、上記の仮想環境からソースを使ってテストします。配備用ZIPに含まれるARM64ネイティブ依存を実行する場合は、Python 3.14を備えた互換性のあるLinux ARM64環境で展開します。V2セッション権限、S3マウント、KB、Gateway、OTelの到着は実環境の疎通で確認します。[Python の直接コード配布](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-get-started-code-deploy-python.html)

## コンソール認証で変更用プロファイルを準備する

IAM Identity Centerを使わず、AWSコンソールの認証を使う場合は、AWS CLI v2.32.0以降で `aws login --profile admin` を手元で実行して、CLI用のセッションを作成します。ログインとデプロイは、同じユーザー環境のAWS CLIを使ってください。WindowsとWSLなどで実行環境を分ける場合は、デプロイを実行する側でログインを開始します。

通常のブラウザ認証を完了できない場合は、デプロイ側のCLIで `aws login --remote --profile admin` を実行します。表示されたURLをブラウザで開き、本人認証後に表示された認可コードを、そのCLIの入力プロンプトに入力します。認可コードはコマンド引数や履歴に残さず、入力プロンプトに直接渡します。 [AWS CLIのコンソール認証](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html)

次の事前確認で定義する `Invoke-DeploymentAws $writeProfile @('sts','get-caller-identity')` を実行し、変更用プロファイルから対象アカウントと期待するIAMプリンシパルを確認してから、ZIPの発行へ進みます。再認証が求められた場合は、同じ実行環境でCLI用のログインを更新します。

## AWS の読み取り事前確認

通常のAWS CLI変更は `--profile admin` を使い、状態確認は読み取り専用プロファイルで行います。最初に以下の3つのプレースホルダーを置き換えます。スタック名とリージョンは作成済みの `config.json` から読み取ります。以下の関数はこの文書の AWS CLI 例で共通です。PowerShell の AWS CLI 出力を UTF-8 に設定し、実行後に元の設定を復元します。対話なしで使える認証済みプロファイルを用意します。認証が失効・未設定の場合はその時点で停止し、利用者本人が手元で対象プロファイルを認証します。

```powershell
$cfg = Get-Content -Raw -Encoding UTF8 config.json | ConvertFrom-Json -AsHashtable
$region = $cfg.region
$readProfile = '<ReadOnly用プロファイル名>'
$writeProfile = 'admin'
$cdkProfile = '<CDK用プロファイル名>'
$releasePrefix = '<承認済みのリリース専用プレフィックス>/'
$stack = $cfg.project
$assembly = 'out/deployment-cdk'

if ($readProfile.StartsWith('<') -or $cdkProfile.StartsWith('<') -or $releasePrefix.StartsWith('<')) {
    throw 'ReadOnly用とCDK用のプロファイル名、リリース専用プレフィックスを記入してください。'
}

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
if ($cfg.model -match '^(us|eu|au)\.anthropic\.') {
    $modelId = ($cfg.model -split '\.', 2)[1]
    Invoke-DeploymentAws $readProfile @('bedrock','get-foundation-model-availability','--model-id',$modelId)
    Invoke-DeploymentAws $readProfile @('bedrock','get-inference-profile','--inference-profile-identifier',$cfg.model)
} else {
    Invoke-DeploymentAws $readProfile @('bedrock','get-foundation-model-availability','--model-id',$cfg.model)
}
Invoke-DeploymentAws $readProfile @('s3api','get-bucket-location','--bucket',$cfg.lambda.bucket,
    '--expected-bucket-owner',$identity.Account)
Invoke-DeploymentAws $readProfile @('s3api','get-bucket-versioning','--bucket',$cfg.lambda.bucket,
    '--expected-bucket-owner',$identity.Account)
foreach ($dept in $cfg.departments.Values) {
    $mounts = if ($dept.ContainsKey('s3Mounts')) { $dept.s3Mounts } else { $dept }
    foreach ($mount in $mounts) {
        Invoke-DeploymentAws $readProfile @('s3api','get-bucket-location','--bucket',$mount.bucket,
            '--expected-bucket-owner',$identity.Account)
        Invoke-DeploymentAws $readProfile @('s3api','list-objects-v2','--bucket',$mount.bucket,'--prefix',$mount.prefix,
            '--max-items','1','--query','KeyCount')
        if ($mount.documentKeyId) {
            Invoke-DeploymentAws $readProfile @('kms','describe-key','--key-id',$mount.documentKeyId,
                '--query','KeyMetadata.[Arn,KeyState]')
        }
    }
    $knowledgeBases = if ($dept.ContainsKey('knowledgeBases')) { $dept.knowledgeBases } else { $dept.kb }
    foreach ($kb in $knowledgeBases) {
        Invoke-DeploymentAws $readProfile @('bedrock-agent','get-knowledge-base','--knowledge-base-id',$kb,
            '--query','knowledgeBase.[knowledgeBaseArn,status]')
    }
}
```

認証主体、アカウント、リージョン、配布バケットの `Enabled`、KB の `ACTIVE` を確認します。S3 の `LocationConstraint` が `null` なら `us-east-1` です。Nova Liteはリージョンと利用資格が `AVAILABLE`、認可が `AUTHORIZED` であることを確認します。Claude 5.5の推論プロファイルでは `status` が `ACTIVE` であることを確認し、`models[].modelArn` のモデルIDとリージョンを[モデル設定表](deployment-config.md#推論モデルとプロバイダを設定する)に照合します。Claude 5.5の契約状態も `AVAILABLE` であることを確認します。`NOT_AVAILABLE` の場合は[Claudeの利用有効化手順](bedrock-claude-access.md)を参照してください。ここでの確認は現在の主体による管理面の照会です。Runtime ロールでの実アクセスは疎通で確かめます。サンプルの S3・KB・ZIP 参照は架空です。既存の配布物を使う場合は両 ZIP の実際の VersionIdを読み取り確認し、新規配布の場合は承認後に確定します。更新時は `describe-stacks` と `get-template` も取得し、現在のスタックとテンプレートを照合します。[モデル利用可否の CLI](https://docs.aws.amazon.com/cli/latest/reference/bedrock/get-foundation-model-availability.html)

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

## ZIP の発行と版の記録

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

## 配置用テンプレートの生成と検証

```powershell
& $py generate.py --config config.json --inventory
if ($LASTEXITCODE -ne 0) { throw 'テンプレート生成に失敗しました。' }
& ./.venv/Scripts/cfn-lint.exe -t out/template.yaml -r $region -s out/registry
if ($LASTEXITCODE -ne 0) { throw 'テンプレートの lint に失敗しました。' }
```

## CDK で合成・差分確認・デプロイ

生成済み YAML と `out/deployment.json` を [CDK アプリ](../cdk_app.cjs) が読み込み、Logical ID を維持します。Node.js と npm がある環境で、固定版の依存を `npm ci` で取得し、CDKロールを使えるプロファイルを指定して合成します。Lambda と Runtime の ZIP は先に発行し、その版を設定に記録してください。

既存ブートストラップの標準ロールでテンプレートを配布する場合は、承認済みバケットとリリース専用プレフィックスを合成時に指定します。CDK 実行者のアカウント、設定のリージョン、配布先を事前に照合します。プロジェクト名、対象アカウント、リージョンとロール ARN をクラウドアセンブリで再確認してください。以下の変数には同じリリースの値を引き継ぎます。

```powershell
npm ci
if ($LASTEXITCODE -ne 0) { throw 'CDK CLIの準備に失敗しました。' }

$cdkIdentity = Invoke-DeploymentAws $cdkProfile @('sts','get-caller-identity','--output','json') | ConvertFrom-Json
if ($cdkIdentity.Account -ne $identity.Account) { throw 'CDK用とReadOnlyのアカウントが一致しません。' }
$cdkIdentity | Select-Object Account, Arn

node node_modules/aws-cdk/bin/cdk synth --no-lookups --profile $cdkProfile -c "bootstrapFileBucket=$($cfg.runtime.bucket)" -c "bootstrapFilePrefix=$releasePrefix" --output $assembly
if ($LASTEXITCODE -ne 0) { throw "CDK合成に失敗しました。" }
node node_modules/aws-cdk/bin/cdk diff $stack --no-change-set --app $assembly --profile $cdkProfile
if ($LASTEXITCODE -ne 0) { throw "CDK差分確認に失敗しました。" }
```

表示された差分を確認してから、同じPowerShellで実行します。

```powershell
node node_modules/aws-cdk/bin/cdk deploy $stack --app $assembly --profile $cdkProfile
if ($LASTEXITCODE -ne 0) { throw 'CDKデプロイに失敗しました。' }
```

この例の `cdk diff --no-change-set` はテンプレート差分を確認します。CloudFormationの変更セットによる置換判定が必要な場合は、権限のあるCDK用プロファイルで `--no-change-set` を外します。

`$releasePrefix` の末尾は `/` とし、`$assembly` は Git 管理外の出力先にします。合成結果にも対象リージョンの Registry スキーマを指定して lint します。デプロイではテンプレートのオブジェクト版も記録します。[CDK CfnInclude](https://docs.aws.amazon.com/cdk/v2/guide/use-cfn-template.html) [CDK の合成と既存ブートストラップ](https://docs.aws.amazon.com/cdk/v2/guide/synthesizer-reference.html)

旧部署HTTP APIが残るスタックでは、このバージョンをデプロイすると、旧APIと専用のステージ・ルート・統合・オーソライザー・Lambda起動権限・アクセスロググループが削除され、出力 `ApiUrl` とそのURLが使えなくなります。必要な旧アクセスログは更新前に退避します。既に `ResponseApiUrl` がある環境では、更新前に利用元をそのURLへ切り替えます。旧APIだけがある環境では、更新後に新しく出力された `ResponseApiUrl` を設定してから利用を再開します。変更セットでは既存の `ResponseApi`、`ResponseApiStage`、`Authorizer`、`Jobs`、キー台帳、会話テーブル、部署Runtimeの置換がないことを確認します。モデルを切り替える場合はRuntimeのモデル環境変数とIAMの更新も確認します。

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

スタックが `CREATE_COMPLETE` または `UPDATE_COMPLETE`、全 Runtime と `DEFAULT` エンドポイント、Gateway と各ターゲットが `READY` であることを確認します。TTL は `KeyLedger` の `deleteAfter`、`Conversations` と `Jobs` の `expiresAt` がそれぞれ `ENABLED` になるまで待ちます。ログ保持は Runtime の既定ログと CloudFormation の `AWS::Logs::LogGroup` が 180 日であることを確認します。読み取り確認の後、運用責任者の承認を得て次の API 疎通を行います。疎通では推論や DynamoDB の書き込みが発生します。[Runtime エンドポイントの確認](https://docs.aws.amazon.com/cli/latest/reference/bedrock-agentcore-control/get-agent-runtime-endpoint.html) · [DynamoDB TTL の属性と状態](https://docs.aws.amazon.com/cli/latest/reference/dynamodb/describe-time-to-live.html)

`ResponseApiUrl` と `JobTableName` の出力、REST APIのPOST統合が `STREAM` とストリーミング用Lambda URIを使うこと、`JobEventSource` が有効であることを確認します。既存REST APIの更新では `ResponseApiUrl` の一致を、旧部署HTTP APIがある環境ではスタックリソース一覧からの削除を確認します。対象リージョンのLambdaレスポンスストリーミング対応も確認してください。[Lambdaレスポンスストリーミング](https://docs.aws.amazon.com/lambda/latest/dg/configuration-response-streaming.html)

## AWS公式コマンドとリポジトリ独自の処理

| コマンド | 作るもの・役割 |
| --- | --- |
| `package_lambda.py` | Lambda用の `out/lambda.zip`。必要なプロジェクト内のファイルをPython標準の `zipfile` でまとめる。Node.jsのSSEブリッジはesbuildでAG-UIのSDKごと1ファイルにバンドルしてから含める。Lambdaは `node_modules` のないZIPでも、バンドル済みの依存を読み込める。AWS SDKは各Lambdaランタイムに同梱されたものを使う。AWSは依存の版を管理するため、SDKもパッケージに含めることを推奨している。 [Lambda公式のZIP手順](https://docs.aws.amazon.com/lambda/latest/dg/python-package.html) [Node.jsのZIPと依存](https://docs.aws.amazon.com/lambda/latest/dg/nodejs-package.html) |
| `package_runtime.py` | AgentCore用の `out/runtime.zip`。公式のPython CodeZip手順に沿い、対象環境向けのLinux ARM64ホイールとコードをZIPにまとめる。このリポジトリでは固定した依存関係を `pip` で取得し、Python標準の `zipfile` で作成する。 [AgentCore公式のCodeZip手順](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-get-started-code-deploy-python.html) |
| `generate.py --config config.json` | リポジトリ独自の生成処理。入力の `config.json` と発行済みZIPのS3キー・`VersionId` から `out/template.yaml` を作る。CDK用にプロジェクト名とリージョンを記録した `out/deployment.json` も出力する。ZIPの版は、同じファイルを再配置・切り戻しできるようにテンプレートに固定している。 [AgentCoreのS3指定](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-bedrockagentcore-runtime-s3location.html) |
| `cdk synth` / `cdk diff` / `cdk deploy` | CDKは `CfnInclude` で生成済みYAMLを読み込み、リソースの論理IDを維持する。AWSでのスタック管理にはCloudFormationを使う。 [CDKのテンプレート取り込み](https://docs.aws.amazon.com/cdk/v2/guide/use-cfn-template.html) [CDK deploy](https://docs.aws.amazon.com/cdk/v2/guide/ref-cli-cmd-deploy.html) |

`aws cloudformation package` は既存テンプレートが参照するローカル素材をS3へ送り、参照先を書き換えます。Lambdaの `Code` は対応していますが、公式の対応一覧にAgentCore RuntimeのCodeZipはありません。部署設定からスタック構成を組み立てる処理もこのコマンドの範囲外です。この手順ではRuntimeとLambdaのZIPを両方発行して、S3上の版を確定させてからテンプレートを生成します。 [CloudFormation packageの対応一覧](https://docs.aws.amazon.com/cli/latest/reference/cloudformation/package.html)

AgentCore公式の `agentcore deploy` でも、AgentCore CLIのプロジェクトをCodeZipとしてパッケージ・配備できます。このリポジトリは部署RuntimeとAPI Gateway、Lambda、DynamoDBなどを同じCloudFormationスタックで管理する構成です。 [AgentCore CLIの公式手順](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-get-started-cli.html)

## デプロイ後に参照する資料

- [実環境の検証項目](operations.md#実環境の検証項目) は、ReadOnly の構成確認と承認後の疎通に使います。
- [AWS 費用の概算](cost-estimate.md) は、呼び出しゼロ時と月間利用時の見積もりに使います。
- [部署別のOpenTelemetry](telemetry.md)は、既存のCloudWatch Logsを使う部署の設定と確認に使います。
- [推論費用の月次上限](operations.md#推論費用の月次上限)は、部署Runtime別または全部署共通の費用上限を設定するときに参照してください。
