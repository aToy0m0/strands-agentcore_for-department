# デプロイ設定の準備

## 事前に用意するもの

| 対象 | 確認すること |
| --- | --- |
| ローカル | Python 3.14、Node.js 26（Lambdaの `nodejs26.x` と同じ系列）・npm、AWS CLI v2、PowerShell 7 |
| リージョンとモデル | サンプルは `us-east-1` と同一リージョンで呼ぶ `amazon.nova-lite-v1:0`。生成器が許可する組み合わせに限る。AgentCore Runtime V2、S3 マウント、Gateway のヘッダー伝播、対象モデルの利用可否を確認する |
| 部署資料 | 部署ごとに既存 S3 のバケットと重複しないプレフィックス、別々の Bedrock Knowledge Base（KB）を用意する。対象アカウント・リージョン、資料の分離、KB の状態とデータ同期を所有者と確認する |
| S3 の SSE-KMS | 該当する部署のみ設定に既存キー ID を指定し、バケットとキーポリシーが Runtime 実行ロールからの読み取りと復号を許すことを所有者と確認する |
| 配布アセット | 同一アカウント・リージョンでバージョニングを有効にした既存の非公開 S3 バケット。Runtime ZIP と Lambda ZIP は別々のキーに格納する |
| 操作権限 | 事前・事後調査用の ReadOnly プロファイル、ZIP発行用の変更プロファイル、CDKデプロイ用のプロファイル、システム別キー管理用の権限を用意する |

既存の資料 S3、資料暗号化キー、KB とそのインデックス、配布用 S3 はスタック外で管理します。ロールが使うプレフィックスにはその部署に開示できる資料を配置してください。モデルのアカウント利用条件も事前準備の範囲です。料金と保管費は[費用見積もり](cost-estimate.md)を参照してください。[Runtime のプラットフォーム](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html) · [Bedrock のモデル利用](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html)

## config.jsonを用意する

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
| `mcpTargets` | 管理対象の追加ターゲット。初期構成は空のオブジェクト。[追加手順](operations.md#部署ターゲット鍵の変更)を参照 |
| `acceptingRequests` | 既定は `true`。`false` を適用すると新規POSTを `503` で拒否し、ワーカーも未開始ジョブの推論を止める。認可済みの状態・結果照会は継続できる |

部署ごとの `runtimeSettingsFile` で、既存のCloudWatch Logsを使うOTel送信を指定できます。[部署別のOpenTelemetry](telemetry.md)を参照してください。

### 推論モデルとプロバイダを設定する

`config.json` の `model` は、APIで `provider` を省略するか `bedrock` を指定したときに使います。[設定サンプル](../config.example.json)の `amazon.nova-lite-v1:0` は、対応する配置先と同じリージョンで推論します。Claudeを使う場合は、配置先に対応する地理別推論プロファイルIDを `model` に指定します。

| 配置先の `region` | Haiku 5.5 | Sonnet 5.5 | Opus 5.5 | 推論先候補（3モデル共通） |
| --- | --- | --- | --- | --- |
| `us-east-1`、`us-east-2`、`us-west-2` | `us.anthropic.claude-haiku-5-5` | `us.anthropic.claude-sonnet-5-5` | `us.anthropic.claude-opus-5-5` | `us-east-1`、`us-east-2`、`us-west-2` |
| `eu-north-1` | `eu.anthropic.claude-haiku-5-5` | `eu.anthropic.claude-sonnet-5-5` | `eu.anthropic.claude-opus-5-5` | `eu-central-1`、`eu-north-1`、`eu-south-1`、`eu-south-2`、`eu-west-1`、`eu-west-3` |
| `ap-southeast-2` | `au.anthropic.claude-haiku-5-5` | `au.anthropic.claude-sonnet-5-5` | `au.anthropic.claude-opus-5-5` | `ap-southeast-2`、`ap-southeast-4` |

たとえば、サンプルと同じ `"region": "us-east-1"` でSonnet 5.5を使う場合は、`"model": "us.anthropic.claude-sonnet-5-5"` に変更します。Opus 5.5なら `"model": "us.anthropic.claude-opus-5-5"` です。生成時に表にない配置先とプロファイルの組み合わせを拒否します。[Haiku 5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-haiku-5-5.html) [Sonnet 5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-5-5.html) [Opus 5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-opus-5-5.html)

Claude 5.5を使う場合は、[Claudeの利用有効化手順](bedrock-claude-access.md)で契約状態と推論プロファイルを配備前に確認します。

RuntimeのIAM権限は、選んだプロファイルと、そのプロファイルを経由する各推論先の基盤モデルだけに絞ります。配備前に配置先リージョンの `GetInferenceProfile` で実際の推論先を照合し、全候補でSCPが推論を許可することとデータの地域要件を確認します。[地理別クロスリージョン推論](https://docs.aws.amazon.com/bedrock/latest/userguide/geographic-cross-region-inference.html)

費用計測を使う場合は、配置先と選択モデルに適用される入出力100万トークンあたりのUSD単価を確認し、`costControl.inputUsdPerMillion` と `costControl.outputUsdPerMillion` に設定します。モデルを切り替えるときは同時に単価を更新します。[Bedrockの料金](https://aws.amazon.com/bedrock/pricing/) [推論費用の月次上限](operations.md#推論費用の月次上限)

Anthropic、Gemini、OpenAIの直接APIを部署で有効にする場合は、`runtimeSettingsFile` が指すファイルの `providers` に指定します。[部署設定例](../runtime-settings/providers.example.json)のうち利用する項目をコピーしてください。実環境の部署設定はGit管理外の `config/sales.json` などに保存し、`runtimeSettingsFile` をそのファイルへ向けます。

- `modelId` は供給元のAPIが提示するツール呼び出し対応モデルを指定します。
- `secretResourceName` にはSecrets Managerの完全なARNの `secret:` より後ろを指定します。AWSが付けた末尾の6文字を含めます。同じアカウント・リージョンに、AWS管理キー `aws/secretsmanager` で暗号化したシークレットを用意し、`AWSCURRENT` の文字列値にAPIキーを入れます。設定ファイルには参照名だけを書きます。シークレットの作成とローテーションはスタック外で行います。
- スタックの `costControl` を有効にする場合は、各外部プロバイダにも `costControl` として入出力100万トークンあたりの契約単価を指定します。利用イベントは全体と部署の月次累計に加算します。
- プロバイダを有効にすると、その部署を呼び出せるシステムが明示指定できます。部署のプロンプト、対象会話の履歴、選んだKB・S3・Gatewayツールの結果を当該事業者へ送れる環境・部署だけで有効にしてください。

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

## 配置前に決める値

- CDK用とReadOnly用のプロファイル名、ZIP発行用の変更プロファイル名。
- CDKがテンプレートを発行できるバケットと、書き込みを許可されたリリース専用プレフィックス。
- 予算を使う場合は、`config.json` に[対象モデルの単価](operations.md#推論費用の月次上限)を指定します。月次上限は配備後にDynamoDBで設定します。

準備できたら[CDKデプロイ手順](deployment.md)へ進みます。
