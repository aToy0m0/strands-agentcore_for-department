# 生成、展開、障害確認

## ローカルで検証する

Python 3.12で実行する。サンプルは架空のバケット名、KB ID、オブジェクト版、イメージダイジェストを含む。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe generate.py --config config.example.json --inventory
.\.venv\Scripts\python.exe -m unittest discover -s tests
.\.venv\Scripts\python.exe package_lambda.py
.\.venv\Scripts\python.exe -m zipfile -t out/lambda.zip
~~~

out/template.yaml が展開用の標準CloudFormation YAML。out/resources.md はそのYAMLから生成される。環境用の入力はルートの config.json、生成物は out/ に置く。両方ともGitの追跡範囲外。サンプルで検証した後、実テンプレートを生成する前に out/template.yaml が上書きされることを確認する。

対象リージョンの認証済み cdkdep が使える場合、以下は読み取りと検証のみを行う。既存プロファイルに外部・対話型の資格情報設定がある場合や期限切れの場合は、運用者が適切な設定と認証状態を確認する。

~~~powershell
.\validate-aws.ps1 -Region us-east-1
.\.venv\Scripts\cfn-lint.exe -t out/template.yaml -r us-east-1 -s out/registry
~~~

cfn-lint 1.57.2 の同梱Runtimeスキーマには S3BucketMount がないため、検証スクリプトがCloudFormationの対象リージョンの公開Registryスキーマを out/registry に取得する。cfn-lintでは取得した定義を使用する。ValidateTemplateのTemplateBodyは51,200バイトまでで、増設によって超過する場合もローカルlintは可能。AWS側で大きいテンプレートを検証するには運用者が承認済みの非公開S3 TemplateURLを用意する。[CloudFormation ValidateTemplate](https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_ValidateTemplate.html)

実設定が準備できたら、生成後に -Config config.json を付けて実行すると、S3の所有者とリージョン、Lambda ZIPのObjectVersion、ECRイメージのダイジェスト、基盤モデル、部署KBのACTIVE状態、指定した資料用KMSキーを読み取り確認する。AWSへの書き込みは発生しない。

## 承認後の展開

1. 対象アカウント・リージョンでRuntime V2 ARM64、Gateway、直接S3マウント、CloudFormationリソース型、In-Region Nova Liteを確認する。部署用の既存S3、KBを所有者と照合する。固定プレフィックスのみを載せ、対象のKBへ同じ部署の資料が収録されていることを確認する。SSE-KMS資料は既存キーポリシーも確認する。
2. 運用者が既存の非公開ECRと、バージョニング済みの配布用S3バケットを用意する。Runtimeは Dockerfile を使って docker build --platform linux/arm64 でビルドする。依存組み立てはホスト用ビルドステージで行い、ARM64の最終ステージはファイルを配置する。WindowsではDockerをWSL経由で実行する。ビルドしたイメージをECRに登録し、リポジトリ名とダイジェストを記録する。package_lambda.py で作ったZIPをS3の不変オブジェクトとして登録し、ObjectVersionを記録する。スタックは参照だけを使用する。
3. config.example.json を config.json にコピーし、既存リソースの参照とアセット版を設定する。初回は acceptingRequests を false にして generate.py を実行し、生成済みYAMLをlintする。正式な鍵や秘密は入力に含めない。
4. 承認済みのデプロイ主体でCloudFormationスタックの変更セットを作成し、作成・更新・置換・削除とIAM許可をレビューする。テンプレートは CAPABILITY_IAM を要する。初回はスタック作成後、共有Gateway・ターゲット・3 RuntimeがREADYになり、ログ保持が180日であることを確認する。
5. システムキーを管理操作で登録し、クライアントの秘密保管経路へ配布する。最低限の疎通試験には専用キーと合成データを使う。検証対象のAPIを使う時点で acceptingRequests を true にして更新する。拒否系とタイムアウトの検証が完了した後に利用システムへ展開する。

CDKで操作する場合は npm ci でローカルの固定版を取得し、generate.pyでYAMLを生成後、node node_modules/aws-cdk/bin/cdk synth --profile cdkdep で確認する。CfnIncludeでLogical IDを保存して合成し、既存アセットの参照を使うためCDKへのアセット登録や bootstrap は不要。承認済みの実設定を使い、対象プロジェクト名を明示した node node_modules/aws-cdk/bin/cdk deploy <stack-id> --profile cdkdep を運用者が実行する。CDKとして前回使ったスタック名を維持する。CDKプロジェクトIDは設定の project。YAMLの実値、Cloud Assemblyとログを公開しない。CDK同梱の検証はS3BucketMountを警告する場合があるため、合成結果にも対象リージョンの公開スキーマを指定してcfn-lintを実行する。[CDK CfnInclude](https://docs.aws.amazon.com/cdk/v2/guide/use-cfn-template.html)

システムキー台帳の行はパーティションキー KEY# にランダム16バイトのbase64url識別子を連結する。属性は digest（32バイトのランダム秘密をSHA-256した16進文字列）、systemId（変更しない識別子）、departments（DynamoDBの文字列セット）、expiresAt（epoch秒、Number）、revoked（Boolean）。クライアントへ配布するキーは識別子と秘密のbase64urlをドットで連結した値。運用者は登録用の管理経路でダイジェストと属性を保存し、生キーは秘密保管へ直接渡す。コマンド引数、標準出力、作業ログに生値を入れない。管理CLIは別途整備する運用候補。

キーを更新する場合は同じsystemIdの新しいキーを先に登録し、呼び出し元を切り替え、旧キーを条件付きで失効させる。緊急失効も台帳の revoked の更新で行う。台帳のTTL属性 deleteAfter は短寿命のnonceだけが利用する。

## 実行する

入口は POST /v1/departments/{departmentId}/invoke。キーは保護された値をHTTPヘッダー X-Department-Key に設定する。

~~~json
{"prompt":"部署の資料を要約してください"}
~~~

正常応答の conversationId は同じシステムと部署で保存し、続ける場合は JSON本文に含める。

~~~json
{"prompt":"いまの回答を3点にまとめてください","conversationId":"<前回応答の会話ID>"}
~~~

PleasanterのサーバスクリプトやPythonバッチは、その場で返る応答を処理する。新規成功で conversationId、result.answer、requestId が返る。失敗時は x-request-id またはAPI Gateway応答のリクエストIDを控え、最初にHTTP APIのアクセスログを検索する。次に同じ requestId で関数 Invoke と対象Runtimeの既定ロググループを検索する。段階は authorization、input、invoke、history_read、retrieve、s3_mount、tools、model、history_commit、complete。起動前の認証失敗ではRuntimeログが発生しない。タイムアウトや応答消失時に最終ログが無い場合、Runtime停止や履歴未保存は確定していない。続行の再送は手動で判断し、既に保存されたターンの重複を避けたい場合は処理状態を確認する。

## 段階更新

- 部署を増やすときは安定した部署IDで設定を追加し、既存Logical ID、API URL、テーブル、Gatewayが維持される変更セットを確認する。Runtime／署名権限／ログ／必要なターゲットが揃ってからキー台帳で新しい部署を公開する。部署IDは会話の分離キーでもある。
- S3・KBの許可先またはツールの境界を変更する場合は acceptingRequests=false の更新を先に行い、開始済み処理と旧Runtimeセッションの収束をログで確認する。設定を変更して試験した後に再開する。旧新バージョンが混在し得る更新を許容しない場合はこの手順で停止時間を確保する。
- MCPを増やすときは mcpTargets に新しい安定名と許可部署を指定する。例は {"legal-info":{"departments":["legal"]}}。後から生成される専用IAM HTTP APIにはGatewayサービスロールのPOSTのみを許可する。追加後はGatewayの同期状態、カタログと署名の拒否を確認する。現在の方式は静的な業務ツール契約を同梱し、カタログはDEFAULT同期を使う。ツール定義を変更した場合は承認のうえで各ターゲットを明示同期し、READYと一覧を確認する。
- 証明用KMS鍵を交代するときは keyGenerations に新世代を加え、両方を検証可能にする。次に signingGeneration を更新する。旧Runtimeと証明の失効を確認してから旧世代を除く。HMAC鍵は自動ローテーションしない。
- Lambda ZIPやRuntimeイメージは新しい不変参照として更新する。API・Runtime・KMS・テーブルの置換が提示された場合は、稼働先と署名世代を確認する。会話テーブルを置換すると旧履歴が消えるため、必要な場合はデータ移行を別途判断する。キー台帳は削除・置換後も残る。新しいスタックへ自動で引き継がれないため、再利用時はインポートを計画する。

## 配備後と削除後を読み取りで確認する

配備したスタックの完全なARNを控える。読み取り用プロファイルで CloudFormation describe-stacks／list-stack-resources を実行し、KeyLedger と Conversations の物理テーブル名、各Runtime・Gateway・ロググループを確認記録に残す。AgentCore Controlの get-agent-runtime／get-gateway でREADY、DynamoDBの describe-time-to-live で Conversations の expiresAt、CloudWatch Logsの describe-log-groups で180日を確認する。認証情報や会話本文を記録に含めない。合成データの疎通確認を終え、今回のスタック削除を承認された場合だけ下記を実施する。

~~~powershell
$region = '<展開先リージョン>'
$stackArn = '<今回作成した完全なCloudFormationスタックARN>'
$readProfile = 'default'
$previousIO = $env:PYTHONIOENCODING
$previousUtf8 = $env:PYTHONUTF8
try {
    $env:PYTHONIOENCODING = 'utf-8'
    $env:PYTHONUTF8 = '1'
    $view = aws cloudformation describe-stacks --stack-name $stackArn --region $region --profile $readProfile --query 'Stacks[0].{Id:StackId,Status:StackStatus}' --output json --no-cli-pager | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $view.Id -cne $stackArn -or $view.Status -notin @('CREATE_COMPLETE','UPDATE_COMPLETE')) { throw 'Review the selected stack ARN and status.' }
    $ledgerName = aws cloudformation describe-stack-resource --stack-name $stackArn --logical-resource-id KeyLedger --region $region --profile $readProfile --query 'StackResourceDetail.PhysicalResourceId' --output text --no-cli-pager
    if ($LASTEXITCODE -ne 0 -or -not $ledgerName -or $ledgerName -eq 'None') { throw 'Key ledger physical name was not confirmed.' }
    aws cloudformation list-stack-resources --stack-name $stackArn --region $region --profile $readProfile --query 'StackResourceSummaries[].{Logical:LogicalResourceId,Physical:PhysicalResourceId,Status:ResourceStatus}' --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'Review of stack resources failed.' }
    aws cloudformation delete-stack --stack-name $stackArn --region $region --profile cdkdep --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'Stack delete request failed.' }
    aws cloudformation wait stack-delete-complete --stack-name $stackArn --region $region --profile $readProfile
    if ($LASTEXITCODE -ne 0) { throw 'Stack deletion did not complete.' }
    $final = aws cloudformation describe-stacks --stack-name $stackArn --region $region --profile $readProfile --query 'Stacks[0].StackStatus' --output text --no-cli-pager
    if ($LASTEXITCODE -ne 0 -or $final -ne 'DELETE_COMPLETE') { throw 'DELETE_COMPLETE has not been confirmed.' }
    $ledger = aws dynamodb describe-table --table-name $ledgerName --region $region --profile $readProfile --query 'Table.TableStatus' --output text --no-cli-pager
    if ($LASTEXITCODE -ne 0 -or $ledger -ne 'ACTIVE') { throw 'Retained key ledger is not confirmed.' }
} finally {
    $env:PYTHONIOENCODING = $previousIO
    $env:PYTHONUTF8 = $previousUtf8
}
~~~

削除前に確認した会話テーブルと当該スタック所有のログが存在しないことも、それぞれの読み取りAPIで確認する。キー台帳はオーナーの別操作まで残す。既存の資料S3・KB・S3暗号化鍵、既存のLambda ZIP配布バケットと指定版、ECRリポジトリと指定イメージはスタック外のため、上記の削除対象に含まれない。Runtimeの既定ログは当該スタックの所有タグで識別して後処理する。

## AWSで確認が必要な項目

ValidateTemplateとローカルテストはスタックの起動、実際の権限評価、サービス間のイベント形式、処理時間を保証しない。配備を承認した後、合成データを使う検証環境で次を確認する。

- CloudFormationのRuntimeリソース型と実際のV2コールド起動、マウント、許可S3の一覧・読取、他部署・書込み・削除拒否。HeadBucketが必要な場合は実際のAWSリクエストを確認し、固定プレフィックスの制約を維持できる範囲で対応する。
- 許可KBのRetrieve、他部署KBとRetrieveAndGenerateの拒否、同一リージョンの非ストリーム推論と30秒未満での統合応答。
- IAMのRuntime ARN・セッションID条件、起動Lambda以外の直接Invoke拒否、別Runtime・範囲外パーティション・セッション条件欠損の拒否。
- Gatewayの完全修飾ツール名、client contextのヘッダー転送、正しいMAC・不正MAC・再使用nonceの挙動。管理下MCP追加時は実際のIAMイベント、一覧同期、業務呼び出しの証明伝播。
- 別マイクロVMでの復元、他部署・他システムの会話ID拒否、TTL境界、並行要求、タイムアウトと履歴保存結果の相関。
- 既存部門を維持した部署追加・MCP追加、失敗更新からの復帰、ログの実保持日数と機密非出力。
