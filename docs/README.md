# 資料一覧

| 資料 | 役割 |
| --- | --- |
| [プロジェクト概要](../README.md) | 用途、初期3部署、構成の入口 |
| [設計書](../DESIGN.md) | 部署 REST API、認可、CodeZipとデータ境界、ログ、保持、削除 |
| [セキュリティと保護境界](security.md) | 守る資産、主体、制御箇所、残る経路、確認条件 |
| [資料一覧](README.md) | リポジトリの公開資料への入口 |
| [CDKデプロイ手順](deployment.md) | 標準のデプロイ経路と実行順 |
| [デプロイ設定の準備](deployment-config.md) | 事前に用意するAWSリソース、Bedrockのモデル・推論先、config.jsonの設定例 |
| [Amazon BedrockでClaude 5.5を有効にする](bedrock-claude-access.md) | モデル契約、推論プロファイル、配備前の利用可否の確認 |
| [デプロイ後の運用](operations.md) | 疎通、予算設定、キー台帳の再利用、検証環境の削除 |
| [システム別キーの運用](key-operations.md) | キーの発行、DynamoDB登録、ローテーション、部署追加、失効 |
| [部署Runtimeの呼び出しAPI](invoke-api.md) | Pleasanter／Python向けのリクエスト、応答、接続例 |
| [部署APIのAG-UI接続](ag-ui-compatibility.md) | クライアントの接続、ストリームの処理、ローカルテスト |
| [部署Runtimeのシーケンス仕様](sequences.md) | API Gatewayの受付、Runtimeの起動、部署Runtime別・全体の月次上限の判定と使用量の記録、モデルによる資料・ツールの選択、共有Gatewayの認可 |
| [部署別のOpenTelemetry](telemetry.md) | OTelの設定とCloudWatchでの確認 |
| [外部プロバイダの部署設定例](../runtime-settings/providers.example.json) | Anthropic・Gemini・OpenAIのモデルIDとシークレット参照名の書式 |
| [営業部のRuntime設定例](../runtime-settings/sales.json) | OTelの初期設定 |
| [サポート部のRuntime設定例](../runtime-settings/support.json) | OTelの初期設定 |
| [部署別の月次上限の設定例](examples/sales-budget-item.json) と [参照用キー](examples/sales-budget-key.json) | DynamoDBの営業部Runtime上限と確認・解除に使うキー |
| [システム部のRuntime設定例](../runtime-settings/systems.json) | 架空の送信先を含む、既定で無効なOTel設定 |
| [リソース一覧](resources.md) | サンプルから生成した管理リソースと既存参照 |
| [AWS 費用の概算](cost-estimate.md) | 固定費、利用料、配布ZIP保管費の見積もり、推論費用の上限 |
| [設計レビューの判断](review-decisions.md) | 設計上の判断と実環境での確認項目 |
| [設定サンプル](../config.example.json) | 架空の配布先と3部署のRuntime設定。営業部の複数KB・S3マウントと参照ファイルの指定例 |
| [営業部のエージェント設定](../agents/sales.py) | 営業部のStrands Agentと応答方針 |
| [サポート部のエージェント設定](../agents/support.py) | サポート部のStrands Agentと応答方針 |
| [システム部のエージェント設定](../agents/systems.py) | システム部のStrands Agentと応答方針 |
| [全体構成図](architecture/01-overview.png) | 部署 REST APIから同期JSON・SSE・非同期ジョブで部署Runtimeへ至る経路 |
| [部署権限・データ・ツール構成図](architecture/02-data-and-tools.png) | 部署データ、モデルが選んだツール、任意の予算台帳・OTel送信先・外部推論先、共有Gatewayの認可境界 |
| [編集用構成図](architecture/department-agentcore.drawio) | 構成図2ページの編集元 |
