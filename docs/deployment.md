# デプロイ手順

[デプロイと運用](operations.md)に、準備、ローカル検証、AWS の事前確認、配置、業務システムからの呼び出し、削除の手順をまとめています。

- [実環境の検証項目](operations.md#実環境の検証項目) は、ReadOnly の構成確認と承認後の疎通に使います。
- [AWS 費用の概算](cost-estimate.md) は、呼び出しゼロ時と月間利用時の見積もりに使います。
- [部署別のOpenTelemetry](telemetry.md)は、既存のCloudWatch Logsを使う部署の設定と確認に使います。
- [推論費用の月次上限](operations.md#推論費用の月次上限)は、部署Runtime別または全部署共通の費用上限を設定するときに参照してください。
