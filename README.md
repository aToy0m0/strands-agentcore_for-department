# 部署用 AgentCore Runtime

## はじめに

業務システムから依頼を受け付け、許可された部署の Amazon Bedrock AgentCore Runtime で処理するための構成です。初期構成は営業部・サポート部・システム部を対象にします。

API Gateway の HTTP API は Lambda オーソライザーでシステム別キーを認証します。呼び出し Lambda が許可された部署の Amazon Bedrock AgentCore Runtime をその場で起動し、同じリクエストで実行結果を返します。部署ごとに Runtime と実行ロールを分け、既存の Amazon S3 と Amazon Bedrock Knowledge Bases を参照します。ツールは共有の AgentCore Gateway を経由します。Runtime は Python 3.14 の CodeZip として配布します。

Runtime は会話履歴を DynamoDB に保存し、同じ会話 ID で呼び出されたときに読み込みます。各ターンは保存から 7 日で参照対象外になり、DynamoDB TTL が期限切れの項目を自動削除します。

部署ごとに複数の既存Knowledge BaseとS3プレフィックスを設定できます。モデルが必要と判断したKB・ファイル・GatewayツールだけをRuntimeが呼び出します。設定例では営業部にKBとS3マウントを各2件指定し、マウントしたテキストをツール候補に加えています。[設定と運用](docs/operations.md#部署の資料参照を設定する)

Strandsのエージェントは部署ごとのPythonファイルで定義します。[営業部](agents/sales.py)、[サポート部](agents/support.py)、[システム部](agents/systems.py)の `create_agent()` で、システムプロンプトや動作を編集できます。共通のリクエスト処理は [app/runtime.py](app/runtime.py) にあります。

[部署別のOpenTelemetry](docs/telemetry.md)は、既存のCloudWatch Logsを指定した部署で有効にできます。

## 構成図

![業務システムから部署別 AgentCore Runtime を同期起動する構成](docs/architecture/01-overview.png)

[部署権限とデータ・ツールの詳細](docs/architecture/02-data-and-tools.png) · [編集用 draw.io](docs/architecture/department-agentcore.drawio)

## 資料

Bedrock推論費用に部署Runtime別または全部署共通のソフト上限を設ける場合は、[推論費用の月次上限](docs/operations.md#推論費用の月次上限)を設定します。上限は予算台帳で変更でき、再デプロイなしで反映されます。追加リソースは[予算用DynamoDBテーブル1つ](docs/resources.md#コスト制御を有効にした場合)です。

[資料一覧](docs/README.md)から、設計、運用、設定サンプル、費用と構成図を参照できます。業務システムを接続する場合は[呼び出しAPI](docs/invoke-api.md)と[キー運用手順](docs/key-operations.md)を参照してください。[デプロイと運用](docs/operations.md)に、CloudFormation YAMLの生成、Runtime・Lambda ZIPのビルド、ローカル検証、展開手順、保持したキー台帳の再利用をまとめています。
