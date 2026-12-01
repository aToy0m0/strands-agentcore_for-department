# 部署用 AgentCore Runtime

PleasanterサーバスクリプトやPythonバッチがシステム別キーでジョブを起動する部署モードの設計。HTTP APIを入口とし、営業部・サポート部・システム部をそれぞれ固有のRuntime実行ロールで動かす。初期範囲は部署の読み取りジョブと結果取得。アプリの本人委任、承認待ち、対話ストリーミングは対象外。設計段階につき、下記のリソースとコードは実装予定。

```mermaid
flowchart LR
    Client["Pleasanter / Python"] --> Http["API Gateway HTTP API"]
    Http --> Auth["REQUEST authorizer"]
    Auth --> Keys[("キー台帳")]
    Http --> Api["受付・結果Lambda"]
    Api --> Jobs[("ジョブ・冪等性・ツールnonce")]
    Timer["EventBridge Scheduler"] --> Relay["配送・期限処理Lambda"]
    Relay <--> Jobs
    Relay --> Queue["SQS + DLQ"]
    Queue --> Worker["実行Lambda"]
    Worker <--> Jobs
    Worker --> Sales["営業部Runtime"]
    Worker --> Support["サポート部Runtime"]
    Worker --> Systems["システム部Runtime"]
    Sales & Support & Systems --> Gateway["AgentCore Gateway / AWS_IAM"]
    Gateway --> Tool["読み取りツールLambda"]
    Tool --> Jobs
    Sales & Support & Systems --> Data["部署別の既存S3・KB"]
```

## 受付は永続化までで応答する

| HTTP API | 契約 |
| --- | --- |
| `POST /v1/departments/{departmentId}/jobs` | `Idempotency-Key` にUUID、JSON本文に `prompt`。認可・入力検証後に受理し `202`、`Location` と `jobId` を返す。ボディは初期上限32 KiB、未知フィールドを拒否する。Runtime ARN、モデル、KB、セッションを利用者は指定できない。 |
| `GET /v1/departments/{departmentId}/jobs/{jobId}` | 現在のキーがGETと当該部署を許可し、ジョブに記録した `systemId` と `departmentId` が一致する場合だけ状態を返す。結果は `SUCCEEDED` のときに返す。取得権限外・不存在・取得期限切れのジョブは同じ `404`。応答に `Cache-Control: no-store`。 |

HTTP APIの両Routeに `AuthorizationType: CUSTOM`。`AWS::ApiGatewayV2::Authorizer` は `REQUEST`、payload `2.0`、simple responses、`IdentitySource: ['$request.header.X-Department-Key']`、`AuthorizerResultTtlInSeconds: 0` とする。Lambdaへの呼び出し許可はこのAPIのauthorizer ARNまたは統合対象のメソッド・パスに絞る。入口の認証基盤エラーは5xxで閉じ、キー形式エラー・期限切れ・失効・ルート不許可は認証／認可失敗にする。APIはauthorizerが付与した `requestContext.authorizer.lambda` のみから `systemId` と部署スコープを受け取る。検証済み部署ID配列はサイズを制限したJSON文字列で伝え、API側で型・値・現在の部署設定とパスを照合する。未知の部署や許可外のPOSTは拒否する。[HTTP API Lambda authorizer](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-lambda-authorizer.html)

### キー台帳は認証Lambdaだけが読む

システム固有のキーを発行し、API GatewayのネイティブAPIキーとUsage Planは使用しない。キーは `kid.secret`。`kid` は無作為の公開検索子、`secret` は暗号学的乱数32バイトをbase64urlで表した資格情報とする。長さ・文字種と単一値を検査し、台帳へキーの生値やヘッダーを保存しない。DynamoDBの単一リージョンのキー台帳に `kid`、`SHA-256`ダイジェスト、変更しない `systemId`、許可部署・ルート、`expiresAt`、失効状態を保持する。ハッシュ比較は定数時間で行う。ダイジェストの安全性は十分な乱数強度と台帳の読み取り制御に依存する。TTLに頼らず現在時刻を評価する。ローテーションは同じ `systemId` の新しい `kid` を発行し、保護された設定でクライアントを切り替え、旧行を条件付き更新で失効させる。管理者は新規登録時にキーを認可済みの秘密管理経路へ直接渡す。CLI候補は標準出力、引数、シェル履歴、管理ログへの生値出力を禁止し、台帳操作とクライアントの秘密保存をIAMで分ける。CloudFormationは台帳スキーマのみを管理する。

Authorizerが毎回 `GetItem(ConsistentRead=True)` で読み、キャッシュを使わないため、失効書き込み完了後に始まる認証判定には即時反映する。認証済みの処理中のHTTP要求と、すでに受理されたジョブはその判定時点の権限で進む。失効したキーによる結果取得は拒否し、ローテーション後は同じシステムで有効な部署・GET権限を持つキーから取得できる。受理済みジョブの取り消しは初期APIに含めない。[DynamoDBの強整合読み取り](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.ReadConsistency.html)

Pleasanterは接続・応答タイムアウトを短く設定し、POSTの `202` を受け取った時点で処理を返す。GETは別のバッチや画面操作で間隔を空けて実行する。HTTPタイムアウトで受付結果が不明な場合は同じキー・同じ本文で再送し、重複起動を避ける。ここでの再送用キーは `Idempotency-Key` を指す。システム別資格情報は有効なものを使う。APIアクセスログはリクエストID・ルート・ステータス・所要時間に限定し、認証ヘッダー、イベント全体、キー検索子、本文、結果、ツール署名を記録しない。API GatewayとAgentCore Gatewayのデバッグ出力、SDKのHTTPデバッグ、本文採取のトレースは無効とする。

## 永続化をキュー配送の起点にする

ジョブ専用DynamoDBテーブルに `JOB#<uuid>` と `IDEMP#<systemId>#<departmentId>#<idempotencyId>` を置く。APIは条件付き `TransactWriteItems` でジョブと対応行を一度に登録する。キューへの配送予定はジョブ行の `phase=QUEUED` と `nextActionAt` として同じトランザクションで保存する。コミット確認後に `202` を返す。応答が失われた場合や競合時は強整合読み取りで対応行を確認し、正規化した本文のダイジェストが一致すれば同じジョブIDの `202`、異なれば `409`。書き込み確定を確認できなければ5xxとし、同じ冪等キーによる再送を許す。識別子の形式と上限を検証し、DynamoDBパーティションキーとして安全に組み立てる。[DynamoDBトランザクション](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html)

| 状態 | 条件付き更新と回復 |
| --- | --- |
| `QUEUED` | Schedulerが1分周期で配送Lambdaを起動する。疎なGSIの `phase` と `nextActionAt` で期限到来分をQueryし、台帳本体の状態・予定時刻・実行期限を確認してからジョブIDだけをStandard SQSへ送る。成功後に旧状態・旧時刻を条件として配送再確認時刻を進める。SQS送信失敗・応答不明・記録失敗時は後続の周期で再送できる。送信後も実行Lambdaが取得するまで `QUEUED` とし、再確認時刻に到達した未取得ジョブは再配送する。開始可能期限を過ぎた行は `FAILED/QUEUE_DEADLINE` に進める。 |
| `RUNNING` | Workerが `QUEUED` かつ期限内の行だけを条件付きで取得し、ランダムな実行トークンと実行期限を記録する。勝者だけが部署設定の固定Runtime ARNと `DEFAULT` をSigV4で呼ぶ。SQSバッチサイズ1とし、消費処理の可視性タイムアウトはLambdaタイムアウトの6倍以上を確保する。取得済み・終端済みの配信は実行しない。 |
| `SUCCEEDED` / `FAILED` | `RUNNING` で同じ実行トークンかつ期限内の場合だけ結果や安全なエラーコードを状態と一緒にアトミックに保存する。取込後にWorkerが消えた場合は、配送Lambdaが実行期限を過ぎた行を `FAILED/OUTCOME_UNKNOWN` に進める。成功保存と期限処理の競合は状態・トークン・期限の条件で決着させ、終端状態は上書きしない。 |

開始遅延はSchedulerの周期、60秒精度、GSIの反映、キュー滞留に依存する。配送Lambdaはページをたどり、実行時間・最大処理件数で打ち切る。次回も期限到来済み項目を探し、処理を継続する。GSIの古い読み取りは本体の条件で排除する。Job Lambdaは `InvokeAgentRuntime` のSDK自動リトライを無効化する。応答を失ったRuntime呼び出しの再起動は自動化しない。`OUTCOME_UNKNOWN` ではRuntimeがすでに動いた可能性を呼び出し元へ返す。初期ツールは読み取りに限るが、モデル料金が発生している場合がある。

初期検証値はキュー開始可能期限10分、Runtimeアプリ側の実処理上限240秒、Workerタイムアウト300秒、SQS可視性1800秒。アプリで残時間とモデル・ツール呼び出し回数を制限し、Worker側でも応答読取の時間と容量を制限する。上流応答は有効な最終JSONかつ128 KiB以下に限定し、部分応答を成功として保存しない。結果の取得期限は受付から7日とし、APIで日時を評価する。ジョブと冪等性行に共通の論理期限を与え、TTLは期限以降の物理削除のみに使う。同じ冪等キーでの再試行は期限内を契約とし、期限後の新規ジョブには新しい冪等キーを用いる。DLQは配送・処理の障害調査用で、自動redriveは無効。期限超過／処理不明は台帳で収束させ、再実行は呼び出し側が明示する。[Schedulerの精度](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html) [Lambda/SQSの設定](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html) [Runtimeの呼び出しAPI](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html)

## 部署RuntimeはS3・KB・ツールの三箇所で権限を絞る

初期IDと表示名は `sales`（営業部）、`support`（サポート部）、`systems`（システム部）。各部署に `AWS::BedrockAgentCore::Runtime` と専用の `AWS::IAM::Role` を1つずつ作る。初期は標準microVMのV2、HTTPプロトコル、IAM認証、PUBLICネットワークモードとし、公開S3や無認証Runtimeを作らない。Workerのロールにのみ、部署設定から生成した明示的なRuntime ARNと必要な `.../endpoint/DEFAULT` ARNの `bedrock-agentcore:InvokeAgentRuntime` を付与する。Runtimeの実行ロールはAgentCoreサービスプリンシパルとSourceAccount、同一アカウント・リージョンのSourceArn条件を持ち、一般IAMユーザーやアプリへ `sts:AssumeRole` と `iam:PassRole` を与えない。Runtime名から導出するSourceArnの部門固有パターンが実機で確認できるまでは、公式のアカウント・リージョン範囲を上限とし、デプロイ主体の `iam:PassRole` を対象ロールとAgentCoreサービスに限定する。[Runtime実行ロール](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-permissions.html) [Runtime・Endpointの認可](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/resource-based-policies.html)

### S3直接マウント

| 項目 | CloudFormation | AgentCore Control API |
| --- | --- | --- |
| プラットフォーム | `PlatformVersion: V2` | `platformVersion: V2` |
| マウント | `FilesystemConfigurations: [{S3BucketMount: {Bucket, Prefix, MountPath}}]` | `filesystemConfigurations: [{s3BucketMount: {bucket, prefix, mountPath}}]` |
| 所有者・リージョン | `S3BucketOwner`、`S3BucketRegion` | `s3BucketOwner`、`s3BucketRegion` |

初期は同一アカウント・リージョンの既存一般用途バケットを参照する。各部署のプレフィックスは末尾 `/` を持つ固定値とし、空値、先頭`/`、`..`、IAMワイルドカード・ポリシー変数用の文字、セッション置換文字列、同一バケット内での部署間の同値・親子重複を生成時に拒否する。マウントパスは `/mnt/department` を固定。capacity providerは設定しない。スタックが既存バケットのバケットポリシー、Bucket、オブジェクトを変更することはない。[CFn Runtime](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-bedrockagentcore-runtime.html) [CFn FilesystemConfiguration](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-bedrockagentcore-runtime-filesystemconfiguration.html) [CFn S3BucketMountConfiguration](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-bedrockagentcore-runtime-s3bucketmountconfiguration.html) [CreateAgentRuntime](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateAgentRuntime.html) [API S3BucketMountConfiguration](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_S3BucketMountConfiguration.html) [Runtimeファイルシステム](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html)

S3権限はバケットの `s3:ListBucket`（`s3:prefix` が許可プレフィックスまたはその配下に一致するとき）と、プレフィックス配下のオブジェクトの `s3:GetObject`。明示Denyも生成し、許可のバケットARN・配下オブジェクトARN以外への `s3:*` を `NotResource` で拒否し、許可バケットで `s3:prefix` が範囲外または欠損の `ListBucket` を拒否する。許可したバケット／オブジェクト上でも `NotAction` によるDenyで `ListBucket` と `GetObject` 以外の操作を拒否する。直接S3 APIにも適用し、他部署の一覧・読み取り、全バケット一覧、Put／Delete／Multipartを遮断する。例外として使用する別のS3リソースは初期構成に含めない。SSE-KMS資料のときは指定された既存キーへの `kms:Decrypt` のみを追加し、同一リージョンのS3経由に限定する。既存キーポリシーとバケットポリシーがこのロールでの読み取りに適合することをバケット所有者と確認する。マウント時のアクセス要求も初回実機の検証対象とする。[S3のプレフィックス条件](https://docs.aws.amazon.com/AmazonS3/latest/userguide/amazon-s3-policy-keys.html) [IAMのNotAction](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_elements_notaction.html) [SSE-KMS](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html)

### 部署別Knowledge Base

部署設定の既存KB IDから `arn:${AWS::Partition}:bedrock:${AWS::Region}:${AWS::AccountId}:knowledge-base/<id>` を生成する。初期は同一アカウント・リージョンの既存Customer-managed KBを参照し、部署間でIDを重複させない。Runtimeは固定されたIDに `bedrock:Retrieve` する。検索結果を使った生成は別の許可済みモデルへの `bedrock:InvokeModel` とし、モデルの目的に合ったARNだけを許可する。`RetrieveAndGenerate` と同ストリーミングAPIの認可にはKB単位のリソース指定がなく、上記の部署境界では使わない。RuntimeやツールからKBのデータソース、ベクトルストアへの直接権限は付与しない。既存KB側で取り込んだ資料の範囲は所有部署が確認する。[BedrockのIAMサービス認可表](https://docs.aws.amazon.com/service-authorization/latest/reference/list_bedrock.html#bedrock-actions-as-permissions)

### Gatewayのツールは署名済みのRuntime主体で認可する

AgentCore Gatewayは1つで、`ProtocolType: MCP`、`AuthorizerType: AWS_IAM`。部署ロールには当該ARNの `bedrock-agentcore:InvokeGateway` を付与する。初期ターゲットは `GATEWAY_IAM_ROLE` で呼ぶ読み取り専用Lambdaを1つ登録する。Gateway専用ロールにはターゲットの関数ARNへの `lambda:InvokeFunction` のみを付与し、Runtime・HTTP API・クライアントに関数直接呼び出し権限を与えない。ターゲットは外部データを扱わず、初期の確認用 `get_department_info` は検証済み部署の表示名と、許可済みのツール情報だけを返す。[Gateway IAM認証](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-inbound-auth.html) [Lambdaターゲット](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-add-target-lambda.html)

SigV4の主体はGateway入口で検証され、Policy EngineのCedarではIAM principalとして扱える。Lambdaターゲットの公式入力はツール引数と、Gateway・ターゲット・ツール・リクエストの識別子、明示転送されたヘッダー類を持つLambda client context。元のRuntimeロールARNをターゲットへ渡す契約は確認できない。MCP用REQUESTインターセプターの公開イベントスキーマにも検証済みIAM principalフィールドは記載されておらず、転送されたヘッダーからIAM主体を復元する設計は採らない。CFn Gatewayの `InterceptorConfigurations` とCreateGatewayの `interceptorConfigurations` はGatewayの機能。CFn RuntimeとCreateAgentRuntimeの `HooksConfiguration`／`hooksConfiguration` はビルドフックで、GatewayのREQUESTインターセプターに相当する設定はない。初期は以下の署名検証をターゲットで行うため、Gatewayインターセプターを作成しない。[Gatewayの認可](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-fine-grained-access-control.html) [インターセプターのイベント仕様](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html) [CFn Gateway](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-bedrockagentcore-gateway.html) [CreateGateway](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateGateway.html) [RuntimeHooksConfiguration](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-bedrockagentcore-runtime-runtimehooksconfiguration.html)

1. 部署ごとにKMS `HMAC_256` キーを1個作り、所属Runtimeの実行ロールだけにそのキーの `kms:GenerateMac` を付与する。ターゲットのロールは許可対象のキーで `kms:VerifyMac` のみ。キー素材はKMSから取り出さない。キーの権限設定はアカウントのIAM委任と各ロールの正確なキーARNで行い、キー管理者の権限・ロールの引き渡しも管理する。同じ部署ロールを他Runtimeへ使い回さないことが署名からRuntimeを識別する前提となる。[KMS HMACキー](https://docs.aws.amazon.com/kms/latest/developerguide/hmac.html)
2. Runtimeの信頼されたMCPクライアント層は、検証済み引数で `tools/call` の都度、バージョン、固定のGateway ID、設定で識別するターゲット、実際の完全修飾ツール名、型検証後の決定的なJSON引数のSHA-256、部署候補ID、発行時刻・期限、乱数nonceを正規化したバイト列にし、自己ロールで `GenerateMac` する。引数正規化は実装間で一致する仕様とテストベクトルを持ち、初期は厳格なJSON型・サイズを採用する。署名の有効期間は60秒、許容する時計ずれは5秒を初期値とする。署名済みデータを単一の `x-department-proof` ヘッダーに入れ、同一リクエストをSigV4署名する。モデルが生成するのはツール名と業務引数で、部署、証明ヘッダー、他の署名キーの指定はモデルのスキーマに含めない。ターゲット設定の `MetadataConfiguration.AllowedRequestHeaders` にはこのヘッダーだけを指定する。[CFn GatewayTarget](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-bedrockagentcore-gatewaytarget.html) [ヘッダー伝播](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-headers.html)
3. Lambdaは `context.client_context.custom` の `bedrockAgentCorePropagatedHeaders` から単一の証明を取り出す。CFnから渡したGateway IDを `bedrockAgentCoreGatewayId` と照合し、`bedrockAgentCoreToolName` は設定で導出した `ターゲット名___ツール名` と完全一致させる。ターゲットIDは監視用とする。証明の部署候補からサーバー側固定表でキーARNを選び、実際の引数からダイジェストを再計算し、時刻・audience・署名が有効な場合だけ部署を確定する。署名が正しくても部署とツール／対象の組が許可表になければ拒否する。最後にジョブ用テーブルの `NONCE#<departmentId>#<nonce>` を条件付き `PutItem` で一度だけ消費する。書き込み権限は `dynamodb:LeadingKeys` で `NONCE#*` に限定し、ジョブの読み書きを許可しない。nonceのTTLは時計ずれを含む受理可能時刻より長くする。欠損、不正、再送、KMSやnonce保存の障害では実処理に進まない。ターゲット内の部署や対象選択はこの検証結果だけから行う。[Lambdaの入力契約](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-add-target-lambda.html) [DynamoDB LeadingKeys](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/specifying-conditions.html)

MCPクライアントが `initialize`、`tools/list` を送る場合はAWS_IAMで認証する。カタログに秘密情報は載せず、各部署に発見させてよい一般的な名前・入力型だけを登録する。実際の `tools/call` で上記の認可を必須にする。後続MCPターゲットは `MetadataConfiguration` で同じ証明を伝播させる。Gateway送信元はターゲットが対応するIAM SigV4等で別途検証し、ターゲットは実際のJSON-RPC操作に対する部署証明、nonce、ローカルの認可表を検証する。MCP側でのKMS `VerifyMac`／nonce書き込みにはターゲット専用ロールを用意する。自力で検証できないMCPサーバーは検証を担う管理下のプロキシを経由できる場合だけ登録する。接続先URLや資格情報だけを設定して認可を省略するターゲットは生成時に拒否する。[MCPターゲットの送信先認証](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html)

この証明が示すのは署名キーを使える部署Runtimeロールの主体。Gateway入口でチェックしたSigV4 principalとは別に検証する。一度目の利用前に証明が漏れると短時間の転用余地があるため、TLS以外で送らず、ヘッダーの保存やログ出力を避ける。MCP対応先を含め、署名済み操作と実際に行う操作を完全一致させる。

## 1つの設定からCloudFormation YAMLを生成する

デプロイ対象は標準CloudFormation YAMLを1ファイル。設定の検証と展開はローカル生成器で行い、CloudFormationマクロやデプロイ時の可変リソース生成は使わない。リポジトリには合成入力のダミー値、生成器、各ハンドラー、Runtimeコード、ローカルテストを置く。生成したYAMLは環境固有値を含むため、ローカル生成物として扱う。

| 利用者の設定 | 生成される参照・権限 |
| --- | --- |
| `projectName`、`region` | 共通接頭辞と対象リージョン。スタック名と識別に必要なRuntime名・Gateway名・ログ名を導出する。自動生成名でスタックを識別できるLambda・ロール・テーブルなどは自動名を使用する。 |
| `departments` の安定ID、表示名、`bucket`、`prefix`、オプションの資料KMSキーARN、`knowledgeBaseId` | 固定のLogical ID、Runtime、Role、署名KMSキー、S3マウント／IAM、KB ARN、部署→Runtimeマップ。実環境のアカウント・リージョンは疑似パラメータと参照から取得する。 |
| RuntimeのコンテナイメージURI、モデル識別子、LambdaコードZIPのバケット・オブジェクトキー・バージョン | Runtimeへのイメージ参照、ECRのプル権限、モデル呼び出し権限、Lambdaのコード参照。イメージは同一アカウント・リージョンの既存Private ECRへ `linux/arm64` のイメージを不変のバージョンで発行する。 |
| `targets` の安定ID、方式、ツール名、許可部署、接続先・認証プロバイダー参照（必要な場合） | GatewayTarget、ツールスキーマ、許可マップ、Gatewayの送信権限、ターゲットに求める認可・証明伝播設定。 |

未知キー、必須値の欠落、制約外の文字・長さ、安定IDや正規化後の名前の衝突、部署・ターゲット参照切れ、外部リソースのリージョン・アカウント不一致を検出する。バケット名やKB IDだけで実体の所在を確認できない場合は、初回導入時に所有者が実体を照合する。Logical IDはID文字列に対して一意に導出し、配列順、表示名、S3／KB設定、イメージ改版から独立させる。例は `DepartmentSalesRuntime`、`DepartmentSalesRole`、`DepartmentSalesProofKey`。ターゲットも安定IDで同様に導出する。初期作成・更新でリソース上限、ポリシーサイズ、Lambda環境変数サイズを検査し、超過時は明示的に失敗する。Outputは利用入口のURLと運用上必要なリソース参照に限る。

Runtimeは部署共通のコンテナを3個のRuntimeから参照する。共通コードはHTTP `/ping`・`/invocations`、入力制限と非ストリームの最終JSON、部署設定でのマウント・KB読み取り、MCPクライアントのMAC生成とSigV4を実装する。ビルド用ECRリポジトリとLambda ZIPの配布用S3バケットは事前準備物。既存ハンズオンの成果物、CDK bootstrapバケット、UI、Cognitoは配置の前提に含めない。AWSへの発行はコードを利用可能にする別手順として設計し、ローカル検証では模擬成果物・模擬APIを使う。Lambda ZIPには業務用5つのハンドラーを同梱し、同じ配布物から役割別のLambdaを作る。Runtimeログ保持設定のカスタムリソース用Lambdaは同じZIPに同梱するか、短い専用コードをYAMLにインライン化する。デプロイ先がRuntime V2・Gatewayヘッダー伝播・対象モデルをサポートすることは配備の前提とする。[Runtimeのプラットフォーム](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html)

Gatewayを先に作れるよう、Gatewayのサービスロール本体とターゲット呼び出しのIAMポリシーを別リソースとして宣言する。ツールLambdaはGateway ID取得後に作成し、GatewayTargetはターゲット呼び出しポリシーに `DependsOn` を付ける。RuntimeはGatewayと署名キーを参照し、Workerは各Runtime ARNを参照する。ジョブごとに独自のランダムなRuntime session IDを生成し、他のジョブとセッションを共有しない。権限の `!Ref`／`!GetAtt` を使った依存グラフが循環しないことを検証する。

## 管理対象、コスト、更新時の影響

| 管理対象 | 初期構成と費用の要因 |
| --- | --- |
| HTTP受付 | HTTP API 1、ステージ1、Route・Integration 各2、REQUEST authorizer 1。HTTPリクエスト数、Authorizerと受付Lambdaの実行、台帳の強整合読み取りが課金要因。結果取得も毎回同じ認証費用がかかる。 |
| ジョブ | ジョブ用DynamoDB 1、配送GSI 1、Standard SQS 1、DLQ 1、Scheduler 1、Workerのイベントソースマッピング1。DynamoDB 2テーブルはオンデマンド・保存時暗号化、PITRを有効化し、SQSはSSE-SQS。有効ジョブ数、結果容量、GSI更新、SQS API、PITR容量、定期配送が課金要因。1分周期は30日で約43,200回のScheduler起動と配送Lambda呼び出しが発生し、空の周期でもGSIを確認する。 |
| 計算とツール | Runtime 3、専用実行ロール3、AgentCore Gateway 1、初期Lambda GatewayTarget 1、部署HMACキー3。標準microVM RuntimeのCPU・メモリ実行量、Bedrock推論・KB検索、S3リクエスト、Gateway操作、KMSキー保管とツール1回につきGenerateMac／VerifyMac各1回が課金要因。KMS公開単価では3キー計3 USD/月にAPI利用料が加わる。 |
| 補助処理と監視 | Lambda 6関数（認証・受付・配送・実行・ツール・Runtimeログ保持設定）、それぞれ専用ロール。GatewayとSchedulerに専用ロールを各1。HTTPアクセスログ、各Lambdaログ、部署Runtimeのサービスログが課金要因。DLQ滞留、ジョブ滞留・期限超過、5xxと配送Lambdaエラーをメトリクスとアラームで検出する。 |

料金例はネットワーク・リージョン・無料枠・モデルに依存する。基盤の費用とモデル利用額を分け、月間ジョブ数、GET回数、平均推論トークン、実行秒数、ツール回数、ジョブ結果サイズを用いて見積もる。HTTP APIのルートスロットリング、Workerの最大同時実行数、リクエスト・結果サイズ、ジョブ期限を明示する。APIのスロットリングはシステム別の件数制限や厳密な予算上限を保証しない。[AgentCore料金](https://aws.amazon.com/bedrock/agentcore/pricing/) [HTTP API料金](https://aws.amazon.com/api-gateway/pricing/) [DynamoDB料金](https://aws.amazon.com/dynamodb/pricing/) [KMS料金](https://aws.amazon.com/kms/pricing/)

IAMを処理別に分ける。Authorizerだけがキー台帳を強整合で読み、キー管理用のIAM主体は台帳の必要なデータ操作に限る。受付Lambdaは `JOB#*` と `IDEMP#*` の読取・条件付き作成、配送LambdaはGSIのQuery・ジョブ行の条件付き更新・対象SQSへの送信、Workerは対象SQSの受信・削除・属性取得とジョブ行の読取／更新およびRuntime起動に限定する。ツールLambdaは署名検証用KMS権限とnonceの限定登録を持つ。ログ設定Lambdaは既知のRuntime名から生じるロググループパターンのCreate／PutRetentionPolicyに限定する。Lambdaの実行ログは各関数のロググループに限定する。SQSメッセージ消費に必要な権限はWorkerロールに限る。ECR認証トークンやCloudWatch Logsの一部準備操作のようにリソース制約を付けられない場合は、必要なアクションに絞って理由をテンプレートに記録する。

CloudWatch LogsはHTTP APIと全Lambdaについて `AWS::Logs::LogGroup` の `RetentionInDays: 180` を明示し、Lambdaの `LoggingConfig.LogGroup` を参照させる。AgentCore Runtimeの既定エンドポイントは `/aws/bedrock-agentcore/runtimes/<AgentRuntimeId>-DEFAULT` を使うため、Runtimeの `AgentRuntimeId` を受けるCloudFormationカスタムリソースが、該当グループの作成済み競合を許容して180日に設定する。失敗はスタックへ返し、CloudFormationのDeleteでグループを残す。Workerのイベントソース有効化は保持設定完了に依存させる。Gatewayは任意のCloudWatch Logs配信を初期構成で有効化しない。共有スパン保存先などアカウント側で既存の観測機能は所有境界の外に置き、追加ログが発生する設定がある場合は導入時に確認する。[AgentCoreのログ設定](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-configure.html) [既定エンドポイントのロググループ](https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_bedrockagentcore/IBedrockAgentRuntime.html)

- 部署追加では設定へ1部署分を加えて再生成する。新しいRuntime・Role・KMSキーに加え、Workerとツールの参照・許可設定を更新する。部門数増加による鍵とポリシーの上限を変更セット作成前に確認する。既存Logical IDを保ち、キー台帳の許可部署追加は別の管理操作で行う。S3／KBの変更は認可範囲の変更としてレビューし、旧スコープのジョブを排出してから反映する。
- ターゲット追加では設定へ安定IDと許可表・伝播設定を加える。既存Gatewayと既存TargetのLogical IDを維持する。未対応の方式を無権限で追加できる経路は設けない。GatewayやRuntimeの物理名を変える場合、URL／ARN変更と処理中セッションへの影響を評価し、変更セットで置換を判断する。
- キー台帳とジョブテーブルに `DeletionPolicy: Retain` と `UpdateReplacePolicy: Retain` を指定する。置換や再作成の前に、データ移行またはリソースインポートを完了させる。特に失効状態と冪等性対応行を含めて移行する。旧テーブルの保持は移行を代行しない。既存バケットとKBはスタック外のため削除・置換の対象から外す。
- 削除では先に入口を止め、受理済みジョブを終了させ、結果を必要に応じて退避する。API、Scheduler、SQS／DLQ、Lambda、Gateway、Runtimeはスタックとともに削除する。標準ログとRuntimeログ、DynamoDBテーブルは保持し、ログの期限は180日。KMS署名キーは参照を外した後にAWSの削除待機期間へ入り、認可に使えなくなる。ロールの付け替えや署名キー移行は、旧証明の有効時間と実行中ジョブを考慮して変更セットを確認する。[CloudFormation保持ポリシー](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-updatereplacepolicy.html)

## 検証計画

| 確認方法 | 受け入れ条件 |
| --- | --- |
| 公式スキーマ、固定した `cfn-lint` と対象リージョンのリソーススキーマ、オフラインのYAML検査 | Runtime V2／S3Mount、GatewayとTarget、ログ180日、暗号化と保持、依存グラフ、非秘密Output、IAM Resourceを確認。CFnのプロパティにAPI専用項目を入れない。`cfn-lint` の同梱スキーマが古い場合はバージョンを切り分け、公式スキーマとの差を記録する。 |
| 生成器の差分テスト | 配列並べ替え、表示名変更、部署1件追加、MCPターゲット1件追加で既存Logical IDが維持される。部署のS3 prefix親子重複、KB IDの重複、未知の部署、認可設定が欠けたターゲットを拒否する。 |
| サンプルイベントとDynamoDB・SQSのローカルテスト | 同じ資格情報の失効直後、期限切れ、ルート不一致、別システム／別部署のGETを拒否。API受信イベントや結果にキーが残らない。受付トランザクション競合、コミット後の応答消失、送信前後の障害、重複配送、Workerタイムアウト、期限切れと成功更新の競合、DLQ送りを試し、状態が後退せずRuntimeが二重起動されないことを確認。 |
| IAM生成結果とツール契約テスト | 同じバケットの他部署prefixと他バケット、`ListBucket` のprefix欠損、Put／Delete／Multipart、他部署KB、`RetrieveAndGenerate` を拒否するポリシーを確認。未署名、別部署MAC、異なるaudience・操作・引数、期限切れ、nonce再使用、欠損した伝播context、KMS／nonceの障害で、ターゲットの処理に進まない。MCP側も同じ拒否項目を適用する。 |
| 承認された配備でのAWS疎通項目 | Lambda向けヘッダー伝播で公開仕様どおりのclient contextが届くこと、実S3マウントと直接APIの拒否、部署別KBの許可と拒否、Runtimeロールの実SourceArn、即時失効、全ログの保持日数を確かめる。ローカルテストではサービス統合の実動作を保証できない。 |

設計段階ではAWS公式仕様との照合を実施した。CloudFormation一式、cfn-lintの結果、API／IAM／障害テストは実装段階の検証対象となる。
