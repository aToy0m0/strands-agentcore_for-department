# 部署用 AgentCore Runtime のデプロイと運用

Python で CloudFormation テンプレートを生成し、部署共通の Runtime CodeZip と Lambda ZIP の不変バージョンを指定して、1 スタックに配置します。以下の例はリポジトリルートで実行します。[設計書](../DESIGN.md)に認可とデータ分離、[リソース一覧](resources.md)にサンプル構成の管理対象をまとめています。実環境の作成・更新・削除と疎通は[実環境の検証項目](#実環境の検証項目)と照合してください。

## 事前に用意するもの

| 対象 | 確認すること |
| --- | --- |
| ローカル | Python 3.14、AWS CLI v2、PowerShell 7 |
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
| `departments` | 安定した部署 ID ごとに `label`、`knowledgeBases` と `s3Mounts` を指定する |
| `departments.<部署ID>.runtimeSettingsFile` | 任意。デプロイ設定からの相対パスで部署別のRuntime設定を指定する。未指定ならその部署のOTelは無効 |
| `environment`, `allowSharedVerificationData` | 既定は `production` と `false`。同一の資料参照を許可するのは、承認済みの独立した検証スタックで `verification` と `true` を指定したときのみ。検証用の資料・KBを使い、通常スタックとは別の `project` を指定する |
| `existingKeyLedgerName` | 任意。同一アカウント・リージョンで保持したキー台帳の物理名。省略すると新規作成する。設定例では省略している |
| `mcpTargets` | 管理対象の追加ターゲット。初期構成は空のオブジェクト。追加方法は後述 |
| `acceptingRequests` | 既定は `true`。計画停止時に `false` を適用すると認証・認可を通過した新規リクエストに `503` を返す |

部署ごとの `runtimeSettingsFile` で、既存のCloudWatch Logsを使うOTel送信を指定できます。[部署別のOpenTelemetry](telemetry.md)を参照してください。

### 部署のプロンプトと出力を設定する

`agents/<部署ID>.py` を編集すると、その部署の応答方針を変えられます。初期ファイルは [営業部](../agents/sales.py)、[サポート部](../agents/support.py)、[システム部](../agents/systems.py)です。

- `SYSTEM_PROMPT` は、その部署に求める役割や応答方針を記述します。`create_agent()` で共通の `build_agent()` に渡すと、共通の回答・ツール利用ルールが加わります。
- `build_agent()` の `max_output_tokens` は各モデル呼び出しの出力上限です。省略時は768で、1〜768を指定できます。専用Pythonファイルがない部署は共通のStrands Agentを使います。
- APIキーや実環境固有の値はプロンプトに書き込まないでください。KBやS3の接続先とIAMの設定は、引き続きデプロイ設定で指定します。

変更後はRuntime ZIPを作り直し、配布用S3の新しい `VersionId` を指定します。ZIPは全部署で共有するため、スタック更新で新バージョンが3部署に配備されます。回答へ適用されるプロンプトは部署ごとに独立しています。

### 部署の資料参照を設定する

- `knowledgeBases` に既存KBのIDを1〜5件指定します。モデルが選んだKBだけを検索し、最大3件ずつ取得します。任意の `knowledgeBaseDescriptions` にKBのIDと60文字以内の用途説明を指定すると、モデルが複数の候補を区別できます。用途説明はモデルに渡すため、機密情報を含めないでください。
- `s3Mounts` に1〜5件指定します。各項目には `bucket`、末尾が `/` の `prefix`、部署内で一意の `mountPath`（例 `/mnt/archive`）が必要です。暗号化には必要に応じて `documentKeyId` を指定します。任意の `contextFile` にはマウント直下のUTF-8テキスト名を指定します。マウントはセッション起動時に行い、設定済みファイルのうちモデルが選んだものだけを読み込みます。
- 従来の `kb` と、`bucket`・`prefix`・任意の `documentKeyId`／`contextFile` も読み込めます。新旧の指定はKBとS3それぞれで片方に統一します。旧S3形式のマウント先は `/mnt/department` のままです。
- 参照先は同じアカウント・リージョンに置きます。本番では部署をまたいで同じKBまたは重複するS3範囲を割り当てられません。構成変更時は新しいRuntime ZIPを発行し、該当部署で全マウントのコールド起動と各KBの検索、別部署への拒否を確認します。

まずサンプル値のまま生成し、ローカルテストと ZIP の検査を行います。実環境向けの生成は 両 ZIP の VersionIdを取得してから再実行します。

```powershell
py -3.14 -m venv .venv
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

Runtime ZIP は、固定版の Linux ARM64 用ホイール、`runtime_main.py`、共通の実行コード、`agents/` の部署別Pythonコード、Strands SDKを含む固定版依存を格納します。AgentCore の管理 Python 3.14 で、既存の `GET /ping` と `POST /invocations` を提供します。Windowsやx64でのローカル確認では、上記の仮想環境からソースを使ってテストします。配備用ZIPに含まれるARM64ネイティブ依存を実行する場合は、Python 3.14を備えた互換性のあるLinux ARM64環境で展開します。V2セッション権限、S3マウント、KB、Gateway、OTelの到着は実環境の疎通で確認します。[Python の直接コード配布](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-get-started-code-deploy-python.html)

## 推論費用の月次上限

`config.json` の `costControl` に対象リージョンのモデル単価を指定して配備すると、Bedrock推論費用の計測が有効になります。金額は100万トークンあたりのUSDで、正の十進文字列を小数3桁まで指定します。単価を変えるときは再デプロイします。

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

ReadOnlyでテーブル名と対象の設定行を確認してから、[営業部に3 USDを設定する項目例](examples/sales-budget-item.json)を使用します。以下は[読み取り事前確認](#aws-の読み取り事前確認)の変数と関数を使用します。

```powershell
$ledger = Invoke-DeploymentAws $readProfile @('cloudformation','describe-stacks','--stack-name',$stack,
    '--query',"Stacks[0].Outputs[?OutputKey=='BudgetLedgerName'].OutputValue | [0]",'--output','text')
if (-not $ledger -or $ledger -eq 'None') { throw 'BudgetLedgerName is missing' }

$keyPath = 'file://docs/examples/sales-budget-key.json'
Invoke-DeploymentAws $readProfile @('dynamodb','get-item','--table-name',$ledger,
    '--key',$keyPath,'--consistent-read')
Invoke-DeploymentAws $writeProfile @('dynamodb','put-item','--table-name',$ledger,
    '--item','file://docs/examples/sales-budget-item.json')
Invoke-DeploymentAws $readProfile @('dynamodb','get-item','--table-name',$ledger,
    '--key',$keyPath,'--consistent-read')
```

解除する場合は `delete-item --table-name $ledger --key $keyPath` を変更用プロファイルで実行し、ReadOnlyの `get-item` で設定行がないことを確認します。両方の上限を設定した場合は、いずれかに既計上額が達すると、次のモデル呼び出しが `429 MODEL_BUDGET_EXCEEDED` になります。処理中のモデル呼び出しは取り消されません。

累計の `spentNanoUsd` はUTC月ごとに集計します。実測トークンを事後計上するソフト上限のため、上限直前の呼び出しや同時実行で超過することがあります。Runtime実行時間、KB、Gatewayなどの費用は集計対象外です。台帳の利用イベントには180日のTTLを設定します。設定行と月次累計は台帳が存続する間保持され、スタック削除とともに削除されます。

### 既存環境から切り替える

この方式への切り替えには、新しいRuntimeコードとIAMポリシーの配備が一度必要です。既存の上限を維持する場合は、古い `monthlyLimitUsd` の値で既存台帳に設定行を先に登録して確認し、デプロイ設定および部署別Runtime設定から `monthlyLimitUsd` を削除して配備します。CloudFormationは設定行を書き換えず、予算台帳の論理IDと月次キーは同じです。台帳がまだない初回環境は、受付停止で配備し、設定行を登録してから受付を開始します。

AWSの受入テストでは受付開始後、営業部と別部署を呼び出し、営業部の上限を0に変えると営業部だけが次の呼び出しで429になること、上限を上げると再開すること、全体を0にすると両部署が429になることを確認します。このAWS疎通は未検証です。

## AWS の読み取り事前確認

通常のAWS CLI変更は `--profile admin` を使い、状態確認は読み取り専用プロファイルで行います。スタック名と配布キーは環境に合わせます。以下の関数はこの文書の AWS CLI 例で共通です。PowerShell の AWS CLI 出力を UTF-8 に設定し、実行後に元の設定を復元します。対話なしで使える認証済みプロファイルを用意します。認証が失効・未設定の場合はその時点で停止し、利用者本人が手元で対象プロファイルを認証します。

```powershell
$cfg = Get-Content -Raw -Encoding UTF8 config.json | ConvertFrom-Json -AsHashtable
$region = $cfg.region
$readProfile = 'readonly'
$writeProfile = 'admin'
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

生成済み YAML と `out/deployment.json` を [CDK アプリ](../cdk_app.cjs) が読み込み、Logical ID を維持します。Node.js と npm がある環境で、固定版の依存を `npm ci` で取得し、CDKロールを使えるプロファイルを指定して合成します。Lambda と Runtime の ZIP は先に発行し、その版を設定に記録してください。

既存ブートストラップの標準ロールでテンプレートを配布する場合は、承認済みバケットとリリース専用プレフィックスを合成時に指定します。CDK 実行者のアカウント、設定のリージョン、配布先を事前に照合します。プロジェクト名、対象アカウント、リージョンとロール ARN をクラウドアセンブリで再確認してください。以下の変数には同じリリースの値を引き継ぎます。

```powershell
$cdkProfile = 'cdk-deployment' # 環境のCDK用プロファイル名に置き換える。
node node_modules/aws-cdk/bin/cdk synth --no-lookups --profile $cdkProfile -c "bootstrapFileBucket=$($cfg.runtime.bucket)" -c "bootstrapFilePrefix=$releasePrefix" --output $assembly
node node_modules/aws-cdk/bin/cdk diff $stack --no-change-set --app $assembly --profile $cdkProfile
# 差分の承認後
node node_modules/aws-cdk/bin/cdk deploy $stack --app $assembly --profile $cdkProfile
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

キーの発行と更新は[システム別キーの運用](key-operations.md)、リクエスト・応答・再試行判断とPleasanter／Pythonの例は[部署Runtimeの呼び出しAPI](invoke-api.md)を参照してください。

デプロイ後にPowerShellで疎通する場合は、専用キーと合成データを用意してから実行します。初回応答の会話IDを同じシステムと部署の継続リクエストに渡します。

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

<a id="department-and-tool-changes"></a>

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

1. ReadOnly でデプロイ後の確認を完了し、今回作成したスタックの完全な ARN、アカウント、リージョン、CloudFormation のリソース一覧、`KeyLedgerName` 出力を記録します。費用上限を有効にした場合は `BudgetLedgerName` も記録します。利用元を停止し、会話・ログの消失と終了保護の状態を所有者と確認します。削除前にテンプレートを取得します。スタックで作成した台帳は `KeyLedger` の `DeletionPolicy: Retain` を、既存台帳を参照する場合は `KeyLedger` が管理対象に含まれないことを確認します。
2. 削除の承認後、対象スタック ARN を照合し、ReadOnly で完了を待ちます。CDK が配置したスタックは、配置時のクラウドアセンブリと同じスタック名を `cdk destroy <stack-name> --app <assembly-directory> --profile <cdk-profile>` に渡します。CDK は名前で対象を選ぶため、実行直前にその名前の現在の ARN が記録と一致することを確認します。CloudFormation CLI で削除する場合は、次のように ARN を指定できます。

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

3. ReadOnly でスタックが `DELETE_COMPLETE`、キー台帳が `ACTIVE` であること、他の管理対象が削除済みであることを確認します。スタックで作成した `KeyLedger` は `DELETE_SKIPPED`、既存参照の台帳はスタックリソース一覧に現れません。削除前に控えた ID で Runtime と Gateway を照会し、会話テーブルと有効化時の予算台帳は `describe-table` が `ResourceNotFoundException` を返すことを確認します。Runtime の既定ログはカスタムリソースがスタックの所有タグを照合して削除します。CloudWatch Logs の `describe-log-groups --log-group-name-prefix` で記録したグループが消えたことを確認します。KMS 鍵はサービスの待機期間中は `PendingDeletion` です。失敗時はスタックイベントを取得し、残存理由を確認します。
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
- 挨拶で資料やGatewayを呼ばないこと、資料が必要な質問で想定した許可済みソースだけを使うこと、許可 KB の `Retrieve`、他部署 KB と `RetrieveAndGenerate` の拒否、同一リージョンの非ストリーム推論、HTTP API の統合タイムアウト内の応答。
- 呼び出し Lambda の正常起動と、許可されていない主体からの直接起動拒否。Runtime ARN、会話パーティション、セッション ID の IAM 制約。
- Gateway のツール完全修飾名、Lambda client context の証明ヘッダー、正しい MAC、不正な MAC、nonce 再使用の結果。追加 MCP ターゲットでは IAM 認可、ツール一覧同期と、業務呼び出し時の証明伝播。
- セッション終了後の会話復元、別部署・別システムの会話 ID 拒否、TTL 境界、並行要求、タイムアウトと履歴保存結果の相関。
- 既存部署を維持した部署・MCP ターゲットの追加、失敗更新後の復帰、ログの保持日数と記録内容。
