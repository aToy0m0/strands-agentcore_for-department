# 部署用 AgentCore Runtime の設計

業務システムからの1リクエストで、許可された部署のRuntimeを最大1回起動する。結果は同期JSON、SSE、または非同期ジョブとして渡す。初期部署は営業部、サポート部、システム部。部署ごとにRuntime、実行ロール、署名鍵、既存S3マウントと既存KBを複数対応付けられる。キー認証、会話履歴、ジョブに用途別のDynamoDBテーブルを使う。

部署・システム・運用者の権限と検証の合格条件は[セキュリティと保護境界](docs/security.md)を参照。

## API と起動制御

| 処理 | 契約 |
| --- | --- |
| 入口 | POST /v1/departments/{departmentId}/invoke。JSONは prompt と任意の conversationId、provider、responseMode。入力上限32 KiB、Runtime応答上限128 KiB。GET /v1/departments/{departmentId}/jobs/{jobId} で状態と結果を取得する。 |
| 認証 | REST APIのPOSTとGETは同じREQUEST authorizerを使う。キャッシュは0秒。X-Department-Keyの識別子で KEY# 行を強整合読み取りし、無作為な32バイト秘密のSHA-256、失効、期限、システム・部署を検査する。 |
| 認可 | 呼び出しLambdaがAPI Gatewayの検証済みコンテキストから systemId と部署スコープを取り出し、パスの部署を許可表・固定Runtime ARN表と照合する。本文は `provider` でプロバイダを選択できる。認証主体、Runtime ARN、モデルID、KB、RuntimeセッションIDは設定と認可情報で決める。 |
| 起動 | SDKのRuntime起動は1試行。Runtime本体とDEFAULTエンドポイントを明示したIAM権限を呼び出しLambda、REST応答ブリッジ、ジョブワーカーに付与する。Runtimeのリソースポリシーも同じ3ロールに限定する。 |
| 応答 | `sync` は200 JSON、`stream` はAG-UIのライフサイクルとテキスト差分をSSEで送信、`async` は永続化後に202とジョブIDを返す。 [応答とエラーの契約](docs/invoke-api.md) |

API統合の上限は30秒、呼び出しLambdaは28秒、Runtimeへ渡す処理予算は全方式で最大23秒。REST APIのPOSTはNode.jsの `ResponseBridge` に接続する。呼び出しLambdaが部署認可と入力検証を行い、同期・非同期では従来どおりJSONを返す。SSEでは認可済みのRuntime起動情報をブリッジへ返す。ブリッジは同じ部署Runtimeを起動する。RuntimeはAG-UIイベントを `ag-ui-protocol` の型で作り、`EventEncoder` でSSEに書き出す。ブリッジは `@ag-ui/client` の `transformHttpEventStream` でSSEを解析し、`@ag-ui/core/schemas` の `EventSchemas` で型を、`verifyEvents` で実行順序を検証する。検証済みのイベントを `@ag-ui/encoder` で書き出して中継する。SDKの検証に加え、ブリッジは部署APIの公開範囲を確認する。通すのは実行の開始・終了とテキストメッセージだけで、フィールド、`threadId`・`runId`、`messageId` の採番、`result.incomplete`、既知のエラーコードを照合する。受信は512 KiBまでとする。失敗は `OUTCOME_UNKNOWN` などの固定コードで返す。ログには失敗の種類（`JSON`、`EVENT_SHAPE`、`EVENT_ORDER`、`UPSTREAM_HTTP`、`CONTENT_TYPE`、`TOO_LARGE`、`MISSING_TERMINAL`、`TIMEOUT` など）と上流のHTTP状態だけを出し、本文や値は出さない。ブリッジはesbuildでAG-UIのSDKとともに1ファイルにバンドルし、AWS SDKはLambdaランタイムの同梱版を使う。 Bedrockではストリーム時に `ConverseStream` を使う。クライアント切断後にRuntime処理や履歴書き込みが完了する場合がある。 [AgentCoreのHTTP契約](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html) [Lambdaストリーミング統合](https://docs.aws.amazon.com/apigateway/latest/developerguide/response-transfer-mode-lambda.html)

RuntimeのHTTPの層（受信、256 KiBの入力上限、重複キーと非有限数を拒否する厳密なJSON、`/ping` と `/invocations` の振り分け）は、Python標準ライブラリの `http.server` で実装する。AG-UIイベントの生成と符号化はSDKに任せ、この層では扱わない。`bedrock-agentcore` 1.30.0 の `BedrockAgentCoreApp` は採用しない。理由は2つある。1つ目は、AgentCore上で起動すると、botocoreの資格情報チェーンのIMDSより前にworkload identityの提供元を差し込み、要求ヘッダーの暗号化コンテキストを `GetIAMWorkloadIdentityCredentials` で交換した資格情報を、プロセス全体のAWS SDK呼び出しに使うこと。部署・会話の境界はV2セッション資格情報のIAM条件キー（会話テーブルの `dynamodb:LeadingKeys`、`aws:AgentCoreRuntimeSourceArn`、`aws:AgentCoreRuntimeSourceSid`）で作っており、差し替え後も同じ値で評価されるかは未検証である。差し替えを止めるには非公開APIの変更が必要になる。2つ目は、入力の契約が変わること。256 KiBの入力上限と重複キーの検査がなくなり、不正なJSONへの応答が200の `INVALID_REQUEST` から400になる。 [AgentCoreのHTTP契約](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html)

`BedrockAgentCoreApp` へ移行する場合は、AWS上で次を確かめる。差し替え後の資格情報で、会話テーブルの自部署・自セッションの行だけを読み書きでき、同じ部署の別セッションの行と別部署の行が拒否されること。`aws:AgentCoreRuntimeSourceArn` で絞ったKMSの `GenerateMac`、KBの `Retrieve`、S3資料の読み取り、Secrets Managerのプロバイダキー、予算台帳の書き込みが、自部署のRuntimeからだけ成功すること。資格情報の交換が失敗・遅延した場合に処理が失敗として終わり、実行ロールの資格情報へ戻らないこと。入力上限、重複キー、`INVALID_REQUEST` の契約は、ハンドラー内で同じ検査を続けるか、呼び出し側の契約を合わせて変更する。

Strandsの公式AG-UI連携 `ag-ui-strands` は使わない。この連携は、クライアントが送る `RunAgentInput.messages` を会話履歴とし、スレッドごとのエージェントをプロセス内に保持して、ツール・推論・状態・メッセージ一覧のイベントも送る。この設計では、履歴はDynamoDBに置き、要求ごとに予算と呼び出し上限を適用するモデルでエージェントを作る。外部へ出すのも回答テキストと固定コードだけである。そのため、Strandsの出力から回答テキストを取り出してAG-UIイベントにする部分はRuntime内に残す。Runtimeとの同期・非同期のJSON契約（`ok`、`result`、`error`）はAG-UIの経路ではないため維持する。非同期ジョブの再読イベントは、サードパーティ依存のないPython Lambdaで台帳の状態から組み立てる。SSEと同じAG-UIイベントの形であることは、`ag-ui-protocol` の型との一致としてテストで確認する。

非同期は `Jobs` への条件付き登録を受付とし、DynamoDB Streamsでキーだけを配送する。ワーカーは期限内の `queued` 行を条件付き更新で1回だけ取得し、台帳から入力を除いてからRuntimeを起動する。配送を再試行しても取得済みのジョブは再起動しない。Runtimeへの送信後にワーカーが止まった場合は期限後に結果不明を返す。ジョブ行はシステム・部署の組で分離し、24時間後は物理削除前でもAPIから取得できない。ワーカーは専用ロールと予約同時実行数2を持つ。Runtimeと予算は同期・SSEとも共有する。 [DynamoDB StreamsとLambda](https://docs.aws.amazon.com/lambda/latest/dg/services-dynamodb-eventsourcemapping.html)

ジョブの進捗イベントは同じジョブ行から再現する。イベント照会は既存の認可、強整合読み取りとTTLを共有する。外部へ公開するストリームのデータは実行ID、メッセージID、モデルの表向きの回答テキスト、固定のエラーコードに限定する。

キーの生値・ヘッダー、プロンプト、履歴、回答、KMS証明をログ出力しない。起動LambdaとRuntimeは同じ要求IDと部署、段階、結果分類を記録する。起動ログには原因調査用のサーバー導出セッションIDも記録する。Lambdaと追加MCPターゲット用APIのロググループはCloudFormationで180日。Runtimeの既定グループはサービスが作成する場合があるため、専用Lambdaが作成済み競合を許容しながら180日に設定する。REST APIのアクセスログと稼働通知の設定は利用環境に委ねる。[既定Runtimeロググループ](https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_bedrockagentcore/IBedrockAgentRuntime.html)

システムキーの登録・ローテーションはスタック操作から独立させる。DynamoDBに秘密を保存せず、呼び出し元の保護された設定にのみ配布する。ローテーション後も同じ systemId を使う。有効なキーが失効した後に開始する認証は即時に拒否される。進行中の認証済み呼び出しは取り消されない。[REST APIのLambda authorizer](https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-use-lambda-authorizer.html) [DynamoDB読み取り整合性](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/HowItWorks.ReadConsistency.html)

## 会話の主体と保持期間

呼び出しLambdaが新規会話IDを暗号学的乱数に基づくUUIDから生成する。続行ではそのIDを受け、固定部署・認証済みsystemId・会話IDの正規化配列からSHA-256で64桁のRuntimeセッションIDを導く。Runtimeは「部署ID#セッションID」で会話テーブルを参照する。IDを知る別システムでも同じ行へ到達できない。データベースアクセスはRuntimeロールに限り、IAMの aws:AgentCoreRuntimeSourceArn は当該Runtime ARNと一致、dynamodb:LeadingKeys は部署と aws:AgentCoreRuntimeSourceSid の組に完全一致が必要。SDKセッションは起動ハンドラー内で作る。[V2セッションのIAMコンテキスト](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html#session-context-keys) [DynamoDB項目へのIAM制限](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/specifying-conditions.html)

会話テーブルのパーティション内には META と順序付き TURN 行を保存する。METAの最新完了版を強整合読み取りし、その版までの最新有効6ターンを強整合Queryで取得して時系列順に渡す。期限の下限をソートキーに含め、返ったターンにも期限を適用する。Queryの1ページで件数が足りない場合は次ページを読む。期限切れ行の物理削除前でも期限以上の時刻で除外する。

1ターンにはプロンプトと最終回答の両方を含める。回答生成後、METAの版に条件を付け、META更新と新しいTURNの保存を1回のDynamoDBトランザクションにする。同じ版を見た並行リクエストは一方だけが保存できる。履歴読み出し・保存に失敗した場合はエラーを返す。別マイクロVMでも復元元は同じDynamoDB。手動で再送するHTTP要求は新しい操作となり、既に保存済みのプロンプトの重複入力を抑止しない。[DynamoDBトランザクション](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html)

各TURNの expiresAt は作成時刻＋7×86400秒のUnix epoch秒のNumber。既存ターンの期限は延長しない。METAは最後の有効ターンに合わせて期限を更新する。会話テーブルのDynamoDB TTLが物理削除を行い、期限後も通常数日はデータが残り得る。会話テーブルは別のバックアップやレプリケーションを作らず、初期設定の保持方針を適用する。AgentCore Memoryは使わない。[DynamoDB TTL](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html) [期限切れ項目の扱い](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ttl-expired-items.html)

GenUの実装は、認証済みの主体と会話の紐付け、DynamoDBでのメッセージ順序を参照した。[GenU createMessages](https://github.com/aws-samples/generative-ai-use-cases/blob/91332736e4436ad2bcbccc845f8066e067eab355/packages/cdk/lambda/createMessages.ts#L130) [GenU repository](https://github.com/aws-samples/generative-ai-use-cases/blob/91332736e4436ad2bcbccc845f8066e067eab355/packages/cdk/lambda/repository.ts#L378)

## 部署のS3とKB

V2 microVM ARM64で、CFnの PlatformVersion と FilesystemConfigurations[].S3BucketMount に既存一般用途バケット、固定プレフィックス、固有の `/mnt/<名前>` を各マウントに渡す。1部署あたりAWSの上限である5件まで指定できる。AWS API側の対応項目は platformVersion と filesystemConfigurations[].s3BucketMount。

IAMは対象プレフィックスの ListBucket と配下の GetObject を許可し、別バケット・別プレフィックス・書き込みを明示拒否する。SSE-KMS時は設定した既存鍵のDecryptをリージョン内のS3経由に限定する。ListBucketのprefix条件はHeadBucketにも影響し得るため、実環境の疎通時にコールドマウントを確認する。バケットごとの許可プレフィックスを一覧制御でまとめ、同じバケットの別マウントも使えるようにする。Runtimeはモデルが選んだ固定 `contextFile` だけを読み、先頭2,000文字をツール結果にする。マウント自体はセッション初期化時に行う。

同じリージョン・アカウントの既存KBを部署ごとに最大5件指定し、Retrieveを対応ARNに限定する。選択したKBから最大3件を検索する。検索の失敗や実行期限到達は呼び出しエラーとして扱う。RetrieveAndGenerateはKB単位のリソース制約を指定できない。サンプルは同一リージョンのAmazon Nova Liteを非ストリームのConverseで呼ぶ。Claude Haiku 5.5・Sonnet 5.5・Opus 5.5は地理別推論プロファイルを指定し、選択したプロファイルと、その経由で呼べる推論先の基盤モデルにIAMを絞る。KBの取り込み内容は所有者が確認する。[CFn Runtime](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-bedrockagentcore-runtime.html) [Runtimeファイルシステム](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html) [Bedrock IAM認可表](https://docs.aws.amazon.com/service-authorization/latest/reference/list_bedrock.html) [モデル設定](docs/deployment-config.md#推論モデルとプロバイダを設定する)

通常構成は重複する固定プレフィックスとKB IDを拒否する。承認された合成データの検証に限り、`environment: verification` と `allowSharedVerificationData: true` の両方を指定すると、部署間で同一の固定プレフィックスとKBを参照できる。同じ部署内の再指定と親子プレフィックスの重なりは、検証環境でも拒否する。Runtime・ロール・署名鍵・会話の分離は維持する。

## 部署別プロンプトとツール選択

Runtimeは信頼済みの部署IDで `agents/<部署ID>.py` の `create_agent()` を選び、部署別プロンプトと許可済みツールを持つStrands Agentを作る。Strandsのエージェンティックループが質問・会話履歴から回答と必要なツールを選ぶ。`provider` を省略するとBedrock Converseを使う。外部プロバイダを選ぶ場合は部署設定のモデルを使い、V2セッション認証で該当する既存Secrets Managerシークレットだけを読む。認証情報と会話履歴をプロバイダ間で分離する。Lambdaが `responseMode` を解釈し、全方式でRuntime設定、履歴、ループを共有する。すべてのモデル呼び出しの前後にタイムアウトと、設定済みの場合は費用計上を適用する。資料・ツールの許可はデプロイ設定とIAMで決める。モデルが回答した場合はそのまま履歴を保存する。モデルがツールを選んだ場合だけ、許可済みのKB、固定のS3ファイル、またはGatewayターゲットを呼び出す。KB検索は元の質問を使い、モデルからリソースID・パス・任意の引数は受け取らない。ツール結果を次のモデル呼び出しに渡し、モデル3回・ツール2ラウンド・合計5操作・既存の同期期限の範囲で回答を得る。各モデル呼び出しの直前に、実測の使用回数・上限・残り回数をシステムプロンプトに付け、残りが減るほど得られた根拠で結論をまとめるよう促す。上限はRuntimeが強制する。上限を超える要求で本処理が止まったら、ツールを渡さない独立した報告呼び出しを1回だけ行い、元の依頼、停止理由、成功したツール結果だけから途中経過をまとめる。この報告枠は通常ループの上限とは別に明示し、費用計上と期限の対象にする。報告生成に失敗した場合は定型文で停止理由と、成功したツール操作ごとの取得状況を返す。応答は `result.incomplete` で未完了を示し、報告を会話のターンとして保存する。AG-UIのSSEでは検証済みの報告全体を1つのテキストメッセージで送り、`RUN_FINISHED` の `result.incomplete` で未完了を示す。非同期ジョブの再読イベントも同じ形で終端する。不正なツール要求はエラーにする。[Amazon Novaのツール結果形式](https://docs.aws.amazon.com/nova/latest/userguide/tool-use-results.html)

同じエージェントループで報告すると、過去の会話と今回の途中結果を引き継げる。モデル上限に達しても報告できるようにするには、通常の推論枠の一部を報告用に予約するか、停止後の報告枠を追加し、その呼び出しからツールを外す必要がある。この実装では、元の依頼と今回の成功結果だけを同じ認可済みのプロバイダに送る。報告枠は最大1回で、月次費用上限を確認してから呼び出し、使用量が返れば出力を破棄する場合も計上する。報告を作れない場合は、停止理由と、成功した操作ごとに取得した抜粋の件数、資料の文字数、所属部署の確認を定型文で返す。

## 共有Gatewayのツール認可

各Runtimeは共有AgentCore GatewayをIAM SigV4で呼び出す。Gatewayのサービスロールは同一アカウント・対象Gateway名のSourceArnに限定し、初期はツールLambdaだけを起動できる。ターゲットの公開イベント契約は上流IAM ARNを保証しないため、部署RuntimeのV2セッションが生成したKMS HMAC証明をツールが検証する。GenerateMacには対応Roleと正確なRuntime ARN、VerifyMacには許可部署の鍵のみが必要となる。

証明はGateway ID、完全修飾ツール名、操作、引数ダイジェスト、部署、鍵世代、発行・期限の整数秒、ランダムnonceを正規化JSONに束縛する。初期ツールの業務引数は空のみ。HMAC_256鍵、HMAC_SHA_256、有効期間60秒、時計ずれ5秒、ヘッダー上限1000文字。LambdaはGatewayのclient contextの識別子と受信ヘッダーを照合し、MACと部署の許可表を確認後、キー台帳のNONCE#行を条件付きで一度だけ登録する。キー台帳読み取りはAuthorizerのKEY#に、nonce登録はターゲットのNONCE#にIAMで限定する。nonce再送防止は同じ証明を二度受理しない仕組みであり、署名された要求がGatewayで認証したSigV4主体と同一であることは保証しない。証明が初回消費前に漏れないようTLSで送信し、保存しない。鍵交換は新旧世代の検証期間を重ねる。[Lambdaターゲット](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-add-target-lambda.html) [ヘッダー伝播](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-headers.html) [KMS HMAC](https://docs.aws.amazon.com/kms/latest/developerguide/hmac.html) [ツール認可のシーケンス図](docs/sequences.md#runtime内部のツール認可)

初期ターゲットは部署名を確認できる読み取り専用ツール。MCP増設を設定した場合はIAM認証付きHTTP APIと検証Lambdaを新ターゲット用に生成する。Gatewayの機械IAM主体だけに無署名の初期化、ツール一覧、pingを許可する。カタログは非機密。業務呼び出しは部署証明を必須とし、prompts/resourcesは受け付けない。GatewayはDEFAULT方式でカタログを同期する。GatewayのREQUESTインターセプターは追加せず、RuntimeのビルドHooksConfigurationも使わない。[MCPサーバーターゲット](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html) [Gatewayインターセプター](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html)

## 部署別のテレメトリ

各部署のRuntime設定で既存ロググループ・ストリームを指定すると、本文を含まないアプリケーションのイベント、トレース、メトリクスをOTLPで送信する。Runtimeセッションの権限で署名し、CloudWatch Logs、X-Ray、CloudWatch Metricsの地域エンドポイントへ送る。送信はバックグラウンドで行い、既存のログ保持とスタックのライフサイクルから独立させる。[設定と確認](docs/telemetry.md)

## 管理とコスト

オプションの `costControl` は設定済みプロバイダの推論費用の計測を有効にします。上限は全体と部署別の設定行として予算台帳に保存します。各モデル呼び出しの前に設定行と必要なUTC月次累計を強整合で読み、いずれかの上限に達したら拒否します。CloudFormationは設定行を更新せず、運用担当が上限を変更します。呼び出し後は選択したモデルの設定単価で実測した入出力トークンを整数のnano USDに換算します。1回のHTTP呼び出しで推論が複数回あっても、各推論の使用量を別々に計上します。部署とセッションに限定した利用イベントの条件付き登録と、全体および当該Runtimeの月次累計の加算を同じDynamoDBトランザクションで実行します。使用量が不明な場合はエラーを返して、会話履歴へ成功ターンを保存しません。台帳にはプロンプトや回答を入れません。 [上限と運用](docs/operations.md#推論費用の月次上限)

初期のLambdaは6個。認証、呼び出し、SSEを含むREST応答、ジョブ実行、初期ツール、既定Runtimeログ保持設定を個別ロールで動かす。DynamoDBはキー台帳、会話、ジョブを各1つ、AgentCore Gatewayと初期ターゲットを各1つ作る。API、Gateway、機密データテーブルを分けて権限を管理する。 [リソース一覧](docs/resources.md)

CFn YAMLは設定を1つ読み、部署ID・ターゲットIDから安定したLogical IDを生成する。RuntimeはPython 3.14のCodeZipを、LambdaはPython 3.12とNode.js 26のコードを含む別のZIPを使用する。同一アカウント・リージョンの既存配布用S3で、別々のオブジェクトキーとVersionIdを固定する。Runtimeロールは部署資料のListBucket／GetObjectに加え、Runtime ZIPの正確なキーと版に限ってGetObjectVersionを許可する。Runtime ZIPにSSE-KMSを使う場合は `runtime.kmsKeyId` を指定し、S3経由の復号を、その鍵とS3の暗号化コンテキストに限定する。S3 Bucket Keyの暗号化コンテキストはバケットARNになるため、個別のキー・版の制限はS3ポリシーで維持する。[CodeConfiguration](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-bedrockagentcore-runtime-codeconfiguration.html) [S3のバージョン制約](https://docs.aws.amazon.com/AmazonS3/latest/userguide/amazon-s3-policy-keys.html) [S3の暗号化コンテキスト](https://docs.aws.amazon.com/AmazonS3/latest/userguide/specifying-kms-encryption.html)

既存S3・KBと配布用S3はスタック外。スタックで作成したキー台帳には削除・置換時の Retain を指定する。再デプロイでは `existingKeyLedgerName` に残したテーブル名を指定でき、同一アカウント・リージョンの外部参照として扱う。Authorizer の `KEY#` GetItem とターゲットの `NONCE#` PutItem はそのテーブルARNに限定し、`KeyLedgerName` 出力で参照先を確認できる。会話テーブル、有効化時の予算台帳、新規ログは削除する。RuntimeログにはスタックARNを所有タグとして付け、共通のログLambdaを使う後処理が全Runtimeの削除後に所有タグの一致したグループだけを削除する。CloudFormationが管理する他リソースとKMS鍵も削除対象で、KMS鍵は削除待機期間に入る。運用と削除後の確認は [展開手順](docs/operations.md) を参照。

費用は、HTTP要求とLambdaの実行、AgentCore RuntimeのCPUとメモリ、Gatewayツール操作、Bedrock推論とKB検索、S3リクエスト、DynamoDB読み書き・設定した保存量、KMS鍵とAPI、CloudWatch Logsの取込・保管で見積もる。会話の継続時は強整合での読み出しとアトミックな2項目の書き込み、ツール1操作につきKMS生成と検証、nonce書き込みが加わる。[AgentCore料金](https://aws.amazon.com/bedrock/agentcore/pricing/) [KMS料金](https://aws.amazon.com/kms/pricing/) [DynamoDB料金](https://aws.amazon.com/dynamodb/pricing/)
