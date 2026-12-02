# 部署別のOpenTelemetry

部署ごとのRuntime設定ファイルで、既存のCloudWatch Logsグループとストリームを指定すると、その部署のアプリケーションのOTLP送信が有効になります。グループを省略するか `enabled: false` にすると無効です。設定ファイルを指定しない部署も無効になります。既存の標準Runtimeログは通常どおりCloudWatch Logsで確認できます。

## 設定

デプロイ設定の `departments.<部署ID>.runtimeSettingsFile` に、設定ファイルから見た相対パスを指定します。[システム部の設定例](../runtime-settings/systems.json)は架空の送信先を記載しており、初期状態では無効です。

システム部だけを有効にする場合は、次の手順で設定します。

1. リポジトリのルートに `config.json` を置く場合は、システム部の設定例を `_private/runtime-settings/systems.json` にコピーします。
2. `config.json` の `departments.systems.runtimeSettingsFile` を `_private/runtime-settings/systems.json` に変更します。
3. コピーしたファイルの `logGroup` と `logStream` を既存の送信先に置き換え、`enabled` を `true` にします。

```json
{
  "telemetry": {
    "enabled": true,
    "logGroup": "/example/agentcore-otel",
    "logStream": "systems"
  }
}
```

グループとストリームは部署のRuntimeと同じアカウント・リージョンに用意済みであることをReadOnlyで確認します。スタックはそのストリームへの書き込み権限だけを付けます。既存のロググループとストリームは所有者が管理します。メトリクスとトレースは同じリージョンのサービスへSigV4で送ります。OTLPのメトリクスとトレースの書き込み権限には、AWSのサービス仕様に合わせて `Resource: "*"` を使用します。アクセスは該当Runtimeのセッションとリージョンに限定します。[CloudWatchのOTLPエンドポイント](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-OTLPEndpoint.html) [OTLPメトリクスのIAM要件](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-otel-send.html#metrics-otel-send-iam)

## 確認先

| シグナル | 確認先 | 記録 |
| --- | --- | --- |
| イベント | 指定したCloudWatch Logsのストリーム | `department.runtime.completed`、部署、リクエストID、結果、トレースID |
| トレース | X-Rayまたは有効化済みのCloudWatch Transaction Search | `department.invoke`、履歴の読み書き、モデル推論、実行されたツールの子スパン |
| メトリクス | CloudWatchのQuery Studio | `department_runtime_requests_total`、`department_runtime_duration_ms`。部署・成否で確認 |

Transaction Searchへの表示はアカウントのTransaction Search設定に従います。イベントのトレースIDでトレースを探し、リクエストIDで標準Runtimeログと照合します。プロンプト、回答、ツール引数・結果、資格情報はこの送信の対象外です。

送信はバックグラウンドの有界キューで処理します。送信失敗やキュー上限は標準ログの `otel_export` で確認します。Runtime停止や送信失敗時はテレメトリが欠落する場合があります。ローカルでは生成テンプレート、送信先の指定、Protobufの内容とSigV4署名を確認できます。AWSで実際に3種類のシグナルが到着するかは、受入テストで確認します。
