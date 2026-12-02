# CloudFormation リソース一覧

サンプル設定の生成済みテンプレートから作成。

| 論理名 | AWS リソース型 | 役割 | 所有・増設・削除 |
| --- | --- | --- | --- |
| `Authorizer` | `AWS::Lambda::Function` | 強整合のシステムキー認証 | 作成。増設でも共有。削除対象 |
| `AuthorizerLog` | `AWS::Logs::LogGroup` | 180日の運用ログ | 作成。増設でも共有。削除対象 |
| `AuthorizerRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。増設でも共有。削除対象 |
| `Conversations` | `AWS::DynamoDB::Table` | Runtimeが保存・復元する会話ターン | 作成。増設でも共有。削除対象 |
| `DepartmentSalesInvokeGuard` | `AWS::BedrockAgentCore::ResourcePolicy` | 直接起動を呼び出しLambdaに限定 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSalesProofV1` | `AWS::KMS::Key` | sales の署名鍵 v1 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSalesRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSalesRuntime` | `AWS::BedrockAgentCore::Runtime` | sales 部署のV2 Runtime | 作成。部署ごとに追加。削除対象 |
| `DepartmentSalesRuntimeLog` | `Custom::RuntimeLogRetention` | 既定Runtimeログを180日に設定 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSalesSessionPolicy` | `AWS::IAM::Policy` | V2セッションの署名・Gateway・会話権限 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSupportInvokeGuard` | `AWS::BedrockAgentCore::ResourcePolicy` | 直接起動を呼び出しLambdaに限定 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSupportProofV1` | `AWS::KMS::Key` | support の署名鍵 v1 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSupportRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSupportRuntime` | `AWS::BedrockAgentCore::Runtime` | support 部署のV2 Runtime | 作成。部署ごとに追加。削除対象 |
| `DepartmentSupportRuntimeLog` | `Custom::RuntimeLogRetention` | 既定Runtimeログを180日に設定 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSupportSessionPolicy` | `AWS::IAM::Policy` | V2セッションの署名・Gateway・会話権限 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSystemsInvokeGuard` | `AWS::BedrockAgentCore::ResourcePolicy` | 直接起動を呼び出しLambdaに限定 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSystemsProofV1` | `AWS::KMS::Key` | systems の署名鍵 v1 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSystemsRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSystemsRuntime` | `AWS::BedrockAgentCore::Runtime` | systems 部署のV2 Runtime | 作成。部署ごとに追加。削除対象 |
| `DepartmentSystemsRuntimeLog` | `Custom::RuntimeLogRetention` | 既定Runtimeログを180日に設定 | 作成。部署ごとに追加。削除対象 |
| `DepartmentSystemsSessionPolicy` | `AWS::IAM::Policy` | V2セッションの署名・Gateway・会話権限 | 作成。部署ごとに追加。削除対象 |
| `Gateway` | `AWS::BedrockAgentCore::Gateway` | 共有IAM認証MCP Gateway | 作成。増設でも共有。削除対象 |
| `GatewayRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。増設でも共有。削除対象 |
| `GatewayTargetsPolicy` | `AWS::IAM::Policy` | Gateway送信先の呼び出し許可 | 作成。増設で設定・参照を更新。削除対象 |
| `HttpApi` | `AWS::ApiGatewayV2::Api` | 業務システム用HTTP API | 作成。増設でも共有。削除対象 |
| `HttpApiIntegration` | `AWS::ApiGatewayV2::Integration` | Lambdaプロキシ統合 | 作成。増設でも共有。削除対象 |
| `HttpApiLog` | `AWS::Logs::LogGroup` | 180日の運用ログ | 作成。増設でも共有。削除対象 |
| `HttpApiStage` | `AWS::ApiGatewayV2::Stage` | HTTP APIのステージ | 作成。増設で設定・参照を更新。削除対象 |
| `HttpAuthorizer` | `AWS::ApiGatewayV2::Authorizer` | キャッシュなしのREQUEST authorizer | 作成。増設でも共有。削除対象 |
| `InitialTarget` | `AWS::BedrockAgentCore::GatewayTarget` | 初期Lambdaツール登録 | 作成。増設でも共有。削除対象 |
| `Invoke` | `AWS::Lambda::Function` | 認可済み部署のRuntimeを即時起動 | 作成。増設で設定・参照を更新。削除対象 |
| `InvokeAuthorizer` | `AWS::Lambda::Permission` | 指定APIからのLambda起動 | 作成。増設でも共有。削除対象 |
| `InvokeHttpPermission` | `AWS::Lambda::Permission` | 指定APIからのLambda起動 | 作成。増設でも共有。削除対象 |
| `InvokeLog` | `AWS::Logs::LogGroup` | 180日の運用ログ | 作成。増設でも共有。削除対象 |
| `InvokeRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。増設で設定・参照を更新。削除対象 |
| `InvokeRoute` | `AWS::ApiGatewayV2::Route` | 認証付きHTTPルート | 作成。増設でも共有。削除対象 |
| `KeyLedger` | `AWS::DynamoDB::Table` | システムキー・認可と短寿命nonce | 作成。増設でも共有。削除時はキー台帳を保持 |
| `RuntimeLogCleanup` | `Custom::RuntimeLogRetention` | Runtime削除後に当該スタックの既定ログを削除 | 作成。増設でも共有。削除対象 |
| `SetRuntimeRetention` | `AWS::Lambda::Function` | Runtime既定ログの保持期間を設定 | 作成。増設でも共有。削除対象 |
| `SetRuntimeRetentionLog` | `AWS::Logs::LogGroup` | 180日の運用ログ | 作成。増設でも共有。削除対象 |
| `SetRuntimeRetentionRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。増設でも共有。削除対象 |
| `Tool` | `AWS::Lambda::Function` | 初期Gatewayツールの部署認可 | 作成。増設で設定・参照を更新。削除対象 |
| `ToolLog` | `AWS::Logs::LogGroup` | 180日の運用ログ | 作成。増設でも共有。削除対象 |
| `ToolRole` | `AWS::IAM::Role` | 専用の実行権限 | 作成。増設で設定・参照を更新。削除対象 |
| — | S3バケット／プレフィックス | 部署資料 | 既存参照 |
| — | Bedrock Knowledge Base | 部署検索 | 既存参照 |
| — | 配布用S3／Runtime ZIPのキー・VersionId | 部署共通CodeZip | 既存参照 |
| — | 配布用S3／Lambda ZIPのキー・VersionId | Lambdaアセット | 既存参照 |
| — | S3暗号化用KMSキー（任意） | 資料の復号 | 既存参照 |

`existingKeyLedgerName` を指定した構成ではキー台帳を既存参照に切り替える。
CloudFormationの `KeyLedger` は生成されず、`KeyLedgerName` 出力は参照先の名前になる。

## 部署の資料参照先を増やす場合

S3マウントと既存KBは、各部署Runtimeのファイルシステム設定、環境変数、実行ロールに追加します。既存バケット・プレフィックス・KBを参照するため、スタックのリソース数は増えません。

## OpenTelemetryを有効にした場合

該当部署のRuntimeに送信設定、既存のRuntimeセッションポリシーに送信権限を追加します。ロググループとストリームはスタック外に存在するものを参照し、スタックのリソース数は増えません。[部署別のOpenTelemetry](telemetry.md)

## コスト制御を有効にした場合

追加で作成するAWSリソースはDynamoDBテーブル `BudgetLedger` の1つです。既存の部署RuntimeのIAMポリシーに台帳アクセスを追加し、CloudFormation出力 `BudgetLedgerName` で台帳名を確認できます。

| 初期3部署・追加MCPなし | コスト制御なし | コスト制御あり |
| --- | ---: | ---: |
| システムキー台帳をスタックで作成 | 45 | 46 |
| 既存のシステムキー台帳を参照 | 44 | 45 |

`BudgetLedger` は全体と部署Runtime別の月次推論費用および利用イベントを保存します。各Runtimeは自部署と全体の累計だけを加算できます。強整合読み取りは設定された上限の判定に必要な月次キーに限定します。イベントは180日で期限切れとなり、月次累計は台帳が存続する間保持します。スタックの削除・台帳の置換時には旧テーブルを削除します。 [費用上限の運用](operations.md#推論費用の月次上限)
