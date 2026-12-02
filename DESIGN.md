# 部署用 AgentCore Runtime の設計

業務システムからの1リクエストで、許可された部署の Runtime を1回起動し、同じリクエストで結果を返す。初期部署は営業部、サポート部、システム部。部署ごとに Runtime、実行ロール、署名鍵、既存S3マウントと既存KBを複数対応付けられる。キー認証と会話履歴のDynamoDBテーブルは用途別に共有する。

## HTTP API と起動制御

| 処理 | 契約 |
| --- | --- |
| 入口 | POST /v1/departments/{departmentId}/invoke。JSONは prompt と任意の conversationId。入力上限32 KiB、応答上限128 KiB。 |
| 認証 | HTTP APIのREQUEST authorizer、payload 2.0、キャッシュ0秒。X-Department-Keyの識別子で KEY# 行を強整合読み取りし、無作為な32バイト秘密のSHA-256、失効、期限、システム・部署を検査する。 |
| 認可 | 呼び出しLambdaがAPI Gatewayの検証済みコンテキストから systemId と部署スコープを取り出し、パスの部署を許可表・固定Runtime ARN表と照合する。本文の主体、Runtime ARN、モデル、KB、RuntimeセッションIDは受け付けない。 |
| 起動 | SDKの総試行回数は1。Runtime本体とDEFAULTエンドポイントを明示したIAM権限を起動Lambdaだけに付与する。Runtimeのリソースポリシーに起動Lambda以外の直接起動を拒否する文を置く。 |
| 応答 | 正常時200で会話ID、結果、相関IDを返す。拒否403、入力不正400、会話不存在・期限切れ404、同時実行競合409、上流エラー502、期限超過504を統合Lambdaが返す。API Gateway自身の認証・統合エラー応答はサービス仕様に従う。 |

HTTP API統合の上限は30秒、起動Lambdaは28秒、Runtimeへ渡す処理予算は最大23秒。コールド起動や上流サービス遅延もこの時間に含む。APIのタイムアウトとRuntime停止の確定は別であり、履歴書き込みの応答が失われる場合もある。SDKの再試行とアプリの自動再実行を無効化する。利用者は相関IDを使ってCloudWatch Logsを確認してから、必要な場合に手動で再送する。長時間処理や再開が必要になった場合は、デュラブル実行を別途設計する。[HTTP APIの制限](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-quotas.html) [Runtimeリソースポリシー](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/resource-based-policies.html) [Boto3 Retry設定](https://docs.aws.amazon.com/boto3/latest/guide/retries.html)

キーの生値・ヘッダー、プロンプト、履歴、回答、KMS証明をログ出力しない。HTTP APIは要求ID、ルート、ステータス、所要時間のみを記録する。起動LambdaとRuntimeは同じ要求IDと部署、段階、結果分類を記録する。起動ログには原因調査用のサーバー導出セッションIDも記録する。LambdaとHTTP APIのロググループはCFnで180日。Runtimeの既定グループはサービスが作成する場合があるため、専用Lambdaが作成済み競合を許容しながら180日に設定する。稼働通知の設定は利用環境に委ねる。[既定Runtimeロググループ](https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_bedrockagentcore/IBedrockAgentRuntime.html)

システムキーの登録・ローテーションはスタック操作から独立させる。DynamoDBに秘密を保存せず、呼び出し元の保護された設定にのみ配布する。ローテーション後も同じ systemId を使う。有効なキーが失効した後に開始する認証は即時に拒否される。進行中の認証済み呼び出しは取り消されない。[HTTP API authorizer](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-lambda-authorizer.html) [DynamoDB読み取り整合性](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.ReadConsistency.html)

## 会話の主体と保持期間

呼び出しLambdaが新規会話IDを暗号学的乱数に基づくUUIDから生成する。続行ではそのIDを受け、固定部署・認証済みsystemId・会話IDの正規化配列からSHA-256で64桁のRuntimeセッションIDを導く。Runtimeは「部署ID#セッションID」で会話テーブルを参照する。IDを知る別システムでも同じ行へ到達できない。データベースアクセスはRuntimeロールに限り、IAMの aws:AgentCoreRuntimeSourceArn は当該Runtime ARNと一致、dynamodb:LeadingKeys は部署と aws:AgentCoreRuntimeSourceSid の組に完全一致が必要。SDKセッションは起動ハンドラー内で作る。[V2セッションのIAMコンテキスト](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html#session-context-keys) [DynamoDB項目へのIAM制限](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/specifying-conditions.html)

会話テーブルのパーティション内には META と順序付き TURN 行を保存する。METAの最新完了版を強整合読み取りし、その版までの最新有効6ターンを強整合Queryで取得して時系列順に渡す。期限の下限をソートキーに含め、返ったターンにも期限を適用する。Queryの1ページで件数が足りない場合は次ページを読む。期限切れ行の物理削除前でも期限以上の時刻で除外する。

1ターンにはプロンプトと最終回答の両方を含める。回答生成後、METAの版に条件を付け、META更新と新しいTURNの保存を1回のDynamoDBトランザクションにする。同じ版を見た並行リクエストは一方だけが保存できる。履歴読み出し・保存に失敗した場合はエラーを返す。別マイクロVMでも復元元は同じDynamoDB。手動で再送するHTTP要求は新しい操作となり、既に保存済みのプロンプトの重複入力を抑止しない。[DynamoDBトランザクション](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html)

各TURNの expiresAt は作成時刻＋7×86400秒のUnix epoch秒のNumber。既存ターンの期限は延長しない。METAは最後の有効ターンに合わせて期限を更新する。会話テーブルのDynamoDB TTLが物理削除を行い、期限後も通常数日はデータが残り得る。会話テーブルは別のバックアップやレプリケーションを作らず、初期設定の保持方針を適用する。AgentCore Memoryは使わない。[DynamoDB TTL](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html) [期限切れ項目の扱い](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ttl-expired-items.html)

GenUの実装は、認証済みの主体と会話の紐付け、DynamoDBでのメッセージ順序を参照した。[GenU createMessages](https://github.com/aws-samples/generative-ai-use-cases/blob/91332736e4436ad2bcbccc845f8066e067eab355/packages/cdk/lambda/createMessages.ts#L130) [GenU repository](https://github.com/aws-samples/generative-ai-use-cases/blob/91332736e4436ad2bcbccc845f8066e067eab355/packages/cdk/lambda/repository.ts#L378)

## 部署のS3とKB

V2 microVM ARM64で、CFnの PlatformVersion と FilesystemConfigurations[].S3BucketMount に既存一般用途バケット、固定プレフィックス、固有の `/mnt/<名前>` を各マウントに渡す。1部署あたりAWSの上限である5件まで指定できる。AWS API側の対応項目は platformVersion と filesystemConfigurations[].s3BucketMount。

IAMは対象プレフィックスの ListBucket と配下の GetObject を許可し、別バケット・別プレフィックス・書き込みを明示拒否する。SSE-KMS時は設定した既存鍵のDecryptをリージョン内のS3経由に限定する。ListBucketのprefix条件はHeadBucketにも影響し得るため、実環境の疎通時にコールドマウントを確認する。バケットごとの許可プレフィックスを一覧制御でまとめ、同じバケットの別マウントも使えるようにする。Runtimeはモデルが選んだ固定 `contextFile` だけを読み、先頭2,000文字をツール結果にする。マウント自体はセッション初期化時に行う。

同じリージョン・アカウントの既存KBを部署ごとに最大5件指定し、Retrieveを対応ARNに限定する。選択したKBから最大3件を検索する。検索の失敗や実行期限到達は呼び出しエラーとして扱う。RetrieveAndGenerateはKB単位のリソース制約を指定できない。初期の推論は同一リージョンのAmazon Nova Liteを非ストリームのConverseで呼ぶ。KBの取り込み内容は所有者が確認する。[CFn Runtime](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-bedrockagentcore-runtime.html) [Runtimeファイルシステム](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html) [Bedrock IAM認可表](https://docs.aws.amazon.com/service-authorization/latest/reference/list_bedrock.html) [Nova Lite提供リージョン](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-nova-lite.html)

通常構成は重複する固定プレフィックスとKB IDを拒否する。承認された合成データの検証に限り、`environment: verification` と `allowSharedVerificationData: true` の両方を指定すると、部署間で同一の固定プレフィックスとKBを参照できる。同じ部署内の再指定と親子プレフィックスの重なりは、検証環境でも拒否する。Runtime・ロール・署名鍵・会話の分離は維持する。

## 部署別プロンプトとツール選択

Runtimeは信頼済みの部署IDで `agents/<部署ID>.py` の `create_agent()` を選び、部署別プロンプトと許可済みツールを持つStrands Agentを作る。Strandsは質問・会話履歴からモデル呼び出しとツール実行を進める。Bedrockモデルは非ストリームのConverseを使い、既存タイムアウトと費用計上をその前後に適用する。資料・ツールの許可はデプロイ設定とIAMで決める。モデルが回答した場合はそのまま履歴を保存する。モデルがツールを選んだ場合だけ、許可済みのKB、固定のS3ファイル、またはGatewayターゲットを呼び出す。KB検索は元の質問を使い、モデルからリソースID・パス・任意の引数は受け取らない。ツール結果を次のConverseに渡し、2ラウンド・合計5操作・既存の同期期限の範囲で回答を得る。上限超過や不正なツール要求はエラーにする。[Amazon Novaのツール結果形式](https://docs.aws.amazon.com/nova/latest/userguide/tool-use-results.html)

## 共有Gatewayのツール認可

各Runtimeは共有AgentCore GatewayをIAM SigV4で呼び出す。Gatewayのサービスロールは同一アカウント・対象Gateway名のSourceArnに限定し、初期はツールLambdaだけを起動できる。ターゲットの公開イベント契約は上流IAM ARNを保証しないため、部署RuntimeのV2セッションが生成したKMS HMAC証明をツールが検証する。GenerateMacには対応Roleと正確なRuntime ARN、VerifyMacには許可部署の鍵のみが必要となる。

証明はGateway ID、完全修飾ツール名、操作、引数ダイジェスト、部署、鍵世代、発行・期限の整数秒、ランダムnonceを正規化JSONに束縛する。初期ツールの業務引数は空のみ。HMAC_256鍵、HMAC_SHA_256、有効期間60秒、時計ずれ5秒、ヘッダー上限1000文字。LambdaはGatewayのclient contextの識別子と受信ヘッダーを照合し、MACと部署の許可表を確認後、キー台帳のNONCE#行を条件付きで一度だけ登録する。キー台帳読み取りはAuthorizerのKEY#に、nonce登録はターゲットのNONCE#にIAMで限定する。nonce再送防止は同じ証明を二度受理しない仕組みであり、署名された要求がGatewayで認証したSigV4主体と同一であることは保証しない。証明が初回消費前に漏れないようTLSで送信し、保存しない。鍵交換は新旧世代の検証期間を重ねる。[Lambdaターゲット](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-add-target-lambda.html) [ヘッダー伝播](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-headers.html) [KMS HMAC](https://docs.aws.amazon.com/kms/latest/developerguide/hmac.html) [ツール認可のシーケンス図](docs/sequences.md#runtime内部のツール認可)

初期ターゲットは部署名を確認できる読み取り専用ツール。MCP増設を設定した場合はIAM認証付きHTTP APIと検証Lambdaを新ターゲット用に生成する。Gatewayの機械IAM主体だけに無署名の初期化、ツール一覧、pingを許可する。カタログは非機密。業務呼び出しは部署証明を必須とし、prompts/resourcesは受け付けない。GatewayはDEFAULT方式でカタログを同期する。GatewayのREQUESTインターセプターは追加せず、RuntimeのビルドHooksConfigurationも使わない。[MCPサーバーターゲット](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html) [Gatewayインターセプター](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html)

## 部署別のテレメトリ

各部署のRuntime設定で既存ロググループ・ストリームを指定すると、本文を含まないアプリケーションのイベント、トレース、メトリクスをOTLPで送信する。Runtimeセッションの権限で署名し、CloudWatch Logs、X-Ray、CloudWatch Metricsの地域エンドポイントへ送る。送信はバックグラウンドで行い、既存のログ保持とスタックのライフサイクルから独立させる。[設定と確認](docs/telemetry.md)

## 管理とコスト

オプションの `costControl` はBedrock推論費用の計測を有効にします。上限は全体と部署別の設定行として予算台帳に保存します。各Converseの前に設定行と必要なUTC月次累計を強整合で読み、いずれかの上限に達したら拒否します。CloudFormationは設定行を更新せず、運用担当が上限を変更します。Converseの実行後は実測した入出力トークンを整数のnano USDに換算します。1回のHTTP呼び出しで推論が複数回あっても、各推論の使用量を別々に計上します。部署とセッションに限定した利用イベントの条件付き登録と、全体および当該Runtimeの月次累計の加算を同じDynamoDBトランザクションで実行します。使用量が不明な場合はエラーを返して、会話履歴へ成功ターンを保存しません。台帳にはプロンプトや回答を入れません。 [上限と運用](docs/operations.md#推論費用の月次上限)

初期のLambdaは4個。認証、同期起動、初期ツール、既定Runtimeログ保持設定を個別ロールで動かす。DynamoDBはキー台帳と会話用を各1つ、AgentCore Gatewayと初期ターゲットは各1つ。API、Gateway、機密データテーブルを分けて権限を管理する。全管理対象と既存参照は [リソース一覧](docs/resources.md) を参照。

CFn YAMLは設定を1つ読み、部署ID・ターゲットIDから安定したLogical IDを生成する。RuntimeはPython 3.14のCodeZipを、LambdaはPython 3.12用の別のZIPを使用する。同一アカウント・リージョンの既存配布用S3で、別々のオブジェクトキーとVersionIdを固定する。Runtimeロールは部署資料のListBucket／GetObjectに加え、Runtime ZIPの正確なキーと版に限ってGetObjectVersionを許可する。Runtime ZIPにSSE-KMSを使う場合は `runtime.kmsKeyId` を指定し、S3経由の復号を、その鍵とS3の暗号化コンテキストに限定する。S3 Bucket Keyの暗号化コンテキストはバケットARNになるため、個別のキー・版の制限はS3ポリシーで維持する。[CodeConfiguration](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-bedrockagentcore-runtime-codeconfiguration.html) [S3のバージョン制約](https://docs.aws.amazon.com/AmazonS3/latest/userguide/amazon-s3-policy-keys.html) [S3の暗号化コンテキスト](https://docs.aws.amazon.com/AmazonS3/latest/userguide/specifying-kms-encryption.html)

既存S3・KBと配布用S3はスタック外。スタックで作成したキー台帳には削除・置換時の Retain を指定する。再デプロイでは `existingKeyLedgerName` に残したテーブル名を指定でき、同一アカウント・リージョンの外部参照として扱う。Authorizer の `KEY#` GetItem とターゲットの `NONCE#` PutItem はそのテーブルARNに限定し、`KeyLedgerName` 出力で参照先を確認できる。会話テーブル、有効化時の予算台帳、新規ログは削除する。RuntimeログにはスタックARNを所有タグとして付け、共通のログLambdaを使う後処理が全Runtimeの削除後に所有タグの一致したグループだけを削除する。CloudFormationが管理する他リソースとKMS鍵も削除対象で、KMS鍵は削除待機期間に入る。運用と削除後の確認は [展開手順](docs/operations.md) を参照。

費用は、HTTP要求とLambdaの実行、AgentCore RuntimeのCPUとメモリ、Gatewayツール操作、Bedrock推論とKB検索、S3リクエスト、DynamoDB読み書き・設定した保存量、KMS鍵とAPI、CloudWatch Logsの取込・保管で見積もる。会話の継続時は強整合での読み出しとアトミックな2項目の書き込み、ツール1操作につきKMS生成と検証、nonce書き込みが加わる。[AgentCore料金](https://aws.amazon.com/bedrock/agentcore/pricing/) [KMS料金](https://aws.amazon.com/kms/pricing/) [DynamoDB料金](https://aws.amazon.com/dynamodb/pricing/)
