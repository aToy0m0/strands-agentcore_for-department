# 部署用 AgentCore Runtime

## はじめに

業務システムから依頼を受け付け、許可された部署の Amazon Bedrock AgentCore Runtime で非同期に処理するための構成です。初期構成は営業部・サポート部・システム部を対象にします。

API Gateway の HTTP API で依頼の受付と結果照会を提供し、Lambda オーソライザーでシステム別のキーを認証します。部署ごとに Runtime と実行ロールを分け、既存の Amazon S3 と Amazon Bedrock Knowledge Bases を参照します。ツールは共有の AgentCore Gateway を経由します。

## 構成図

![処理の受付から部署別 AgentCore Runtime の起動まで](docs/architecture/01-overview.png)

図は現時点の設計案です。 [部署権限とデータ・ツールの詳細](docs/architecture/02-data-and-tools.png) · [編集用 draw.io](docs/architecture/department-agentcore.drawio)

## 開発状況

[設計書](DESIGN.md)を公開しています。CloudFormation テンプレート、実行コード、設定サンプル、検証・デプロイ手順は実装中です。
