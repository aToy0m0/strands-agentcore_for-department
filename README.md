# 部署用 AgentCore Runtime

## はじめに

業務システムから依頼を受け付け、許可された部署の Amazon Bedrock AgentCore Runtime で処理するための構成です。初期構成は営業部・サポート部・システム部を対象にします。

API Gateway の HTTP API は Lambda オーソライザーでシステム別キーを認証します。呼び出し Lambda が許可された部署の Amazon Bedrock AgentCore Runtime をその場で起動し、同じリクエストで実行結果を返します。部署ごとに Runtime と実行ロールを分け、既存の Amazon S3 と Amazon Bedrock Knowledge Bases を参照します。ツールは共有の AgentCore Gateway を経由します。

Runtime は会話履歴を DynamoDB に保存し、同じ会話 ID で呼び出されたときに読み込みます。各ターンは保存から 7 日で参照対象外になり、DynamoDB TTL が期限切れの項目を自動削除します。

## 構成図

![業務システムから部署別 AgentCore Runtime を同期起動する構成](docs/architecture/01-overview.png)

[部署権限とデータ・ツールの詳細](docs/architecture/02-data-and-tools.png) · [編集用 draw.io](docs/architecture/department-agentcore.drawio)

## 開発状況

[デプロイと運用](docs/operations.md)に、設定ファイルからのCloudFormation YAML生成、Lambda ZIPのビルド、ローカル検証、承認後の展開手順をまとめています。[設計書](DESIGN.md)と[リソース一覧](docs/resources.md)で認可やリソースの対応を確認できます。[AWS 費用の概算](docs/cost-estimate.md)で固定費、利用料、保管費を確認できます。
