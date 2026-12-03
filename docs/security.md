# セキュリティと保護境界

外部推論を許可する部署では、RuntimeのV2セッションロールがSecrets Managerの指定済みシークレットだけを読み込みます。プロンプト、対象プロバイダの会話履歴、選択されたツールの内容は外部APIに送られます。送信可否は部署ごとに判断し、設定で有効にします。BedrockのClaude 5.5を選ぶ場合は、選択した地理別推論プロファイルの候補リージョンをデータ境界に含めます。[プロバイダ設定](deployment-config.md#推論モデルとプロバイダを設定する)

業務システムが許可された部署のRuntimeを呼び出し、その部署に割り当てられた資料と会話だけを使えるようにします。この文書では、制御を適用する場所と、環境の運用者が確認する条件を示します。通信経路は[全体構成図](architecture/01-overview.png)と[部署権限・データ・ツールの構成図](architecture/02-data-and-tools.png)で確認できます。

## 保護境界と合格条件

| 守るもの | 主体と強制箇所 | 境界と残る経路 | 合格条件 |
| --- | --- | --- | --- |
| システムキーと部署API | API GatewayのLambda Authorizerがキー台帳の `KEY#` 行を強整合で読み、秘密のハッシュ、失効、期限、部署スコープを確認する。呼び出しLambdaが検証済みの `systemId` とルートの部署を照合する。 | 許可単位は接続元システムと部署。1つのキーを共有する利用者は、接続元で本人確認とアクセス制御を行う。失効は次の認証判定から有効になり、認証済みの処理が続くことがある。 | 正常なキーで許可部署だけに到達し、キーなし・期限切れ・失効済み・許可外部署の要求はRuntimeを起動しない。 [キー運用](key-operations.md) |
| Runtimeの直接起動 | 呼び出しLambdaとジョブワーカーのIAMロールにRuntimeとDEFAULTエンドポイントの起動権限を与える。Runtimeのリソースポリシーで他の主体の直接起動を拒否する。 | IAMポリシーや配備設定を変更できる運用主体は管理上の信頼境界に入る。 | API経由の起動が通り、許可した2つの実行ロール以外からの直接呼び出しが拒否される。 [Runtimeリソースポリシー](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/resource-based-policies.html) |
| 非同期ジョブ | 呼び出しLambdaが認証済みのシステムと許可部署からジョブのパーティションキーを導出し、強整合で照会する。ワーカーが条件付き更新で実行権を取得する。 | 接続元システム・部署単位で分離する。ジョブID自体に認可機能はない。Streamsにはキーだけを載せ、Runtimeロールにジョブ台帳権限を付与しない。入力は実行権取得時に行から除き、状態・結果は24時間で照会対象から外す。 | 別のシステム・部署で同じジョブIDを指定しても結果が見えず、同じイベントを再配送しても推論が重複しない。 |
| 会話履歴 | 呼び出しLambdaが部署・認証済みシステム・会話IDからRuntimeセッションIDを決める。DynamoDBの `LeadingKeys` とV2セッションのRuntime ARN・セッションIDで読み書きを制限する。 | 保護単位は部署・接続元システム・会話。同じ接続元内のエンドユーザーへの会話ID配布は接続元が管理する。会話ターンは7日で参照対象から外れ、TTLによる物理削除は後になる。 | 同じ主体の会話は継続でき、別部署・別システムで同じ会話IDを指定しても履歴を読めない。期限切れターンはDBに残っていても応答に使われない。 [V2セッションのIAM条件](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html#session-context-keys) [DynamoDBのIAM条件](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/specifying-conditions.html) [DynamoDB TTL](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html) |
| 部署のS3・Knowledge Base | 部署Runtimeロールは固定プレフィックスだけを読み取りマウントし、指定したKB ARNだけに `Retrieve` を許可する。Runtimeは設定で登録したファイル・KBをツール候補にする。 | S3・KBの所有者が資料の内容、既存ポリシー、暗号化鍵、KBへの取り込み範囲を管理する。部署横断の資料共有は明示的に有効にした検証構成でのみ許可する。 | 指定した資料だけを読める。別部署のS3・KBとS3書き込みは拒否され、参照を必要としない質問では資料ツールが実行されない。 [部署のデータ設計](../DESIGN.md#部署のs3とkb) |
| 共有Gatewayとツール | GatewayはSigV4でRuntimeを認証する。ターゲットが部署・操作・引数・期限を束縛したKMS HMACを検証し、`NONCE#` 行を条件付きで登録する。 | 初期ツールは読み取り専用。部署証明には短い有効期限を設け、同じ証明を二度受理しない。初回消費前の証明は秘密として扱う。HMACが表す部署とSigV4呼び出し主体の同一性までは証明しない。 | 許可部署の正規要求だけが通る。許可外・期限切れ・改変・消費済みの証明ではターゲットが業務処理を実行しない。 [ツール認可のシーケンス](sequences.md#runtime内部のツール認可) [AWS KMSのHMAC](https://docs.aws.amazon.com/kms/latest/developerguide/hmac.html) |
| 予算の設定と使用量 | 推論費用の計測を有効にすると、Runtimeは `BudgetLedger` の全体と自部署の上限を読み、全体と自部署の累計を加算する。上限行は運用担当が更新する。 | 上限は設定済みプロバイダの推論費用のソフト上限。実行済みの推論や同時実行は超過し得る。Runtime、KB、Gatewayなどの料金は別途発生する。 | Runtimeは上限行を書き換えられず、他部署の上限を読めない。自部署の上限変更はその部署だけ、全体の上限変更は全部署の次の判定に反映される。 [予算台帳の運用](operations.md#推論費用の月次上限) |
| ログ・テレメトリ | API、起動Lambda、Runtimeは要求IDなどで相関できるログを出す。任意のOTelでは部署ごとに既存のCloudWatch Logsの送信先を指定する。 | キー、プロンプト、履歴、回答、ツールの引数・結果はアプリのテレメトリに含めない。既存の送信先やその閲覧権限は環境の所有者が管理する。 | キーや合成データの識別語がアプリのログ・トレース本文に現れず、設定した部署からだけOTelが届く。 [テレメトリの設定と確認](telemetry.md) |
| ZIP・デプロイ・保持データ | 配置担当が非公開S3にLambdaとRuntimeのZIPを発行し、CloudFormationテンプレートにオブジェクト版を固定する。Runtimeの配布物への権限は指定キーと版に限定する。 | 配布S3と部署資料はスタック外。作成したキー台帳はスタック削除時に保持し、残した台帳の再利用や廃棄は所有者が管理する。 | ZIPのキー、版、暗号化と対象アカウントを確認してから変更セットを適用する。検証スタック削除後は、スタック管理外の資料と保持したキー台帳をReadOnlyで確認する。 [デプロイ手順](deployment.md) [リソースの管理範囲](resources.md) |

## 変更時の確認

- **認証・認可を変えたとき**は、正規の許可経路に加え、別部署・別システムの拒否、Runtime直接起動の拒否、キー失効後の拒否を確認する。
- **資料・ツールを増やしたとき**は、部署ロールの権限とツール側の許可表を確認する。回答に含まれた資料が対象部署で開示可能であることを、合成データの識別語で確かめる。
- **配布先・ログ・予算の設定を変えたとき**は、変更セットでIAMと既存リソースへの影響を確認する。配置後はReadOnlyで実際の参照先を照合し、承認された疎通で正規の操作と拒否条件を確認する。

AWS Well-Architectedの最小権限の考え方に沿って、権限は対象リソース・操作・条件に絞ります。現在のRuntimeはPUBLICネットワークモードです。部署データの境界にはIAMとアプリケーションの認可を使い、外向きの通信制限を要件にする場合はネットワーク構成と接続先を別途設計します。 [AWS Well-Architected SEC03-BP01](https://docs.aws.amazon.com/wellarchitected/latest/framework/sec03-bp01.html) [AgentCore Runtimeのセキュリティ](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-security-best-practices.html)

## 確認済みの範囲

ローカルテストではキー失効、会話IDの分離・TTL、ツール証明とnonce、上限の判定、生成したIAMポリシーとOTelの内容を確認できます。上の合格条件はAWSで実施する受入条件です。以前のAWS検証は受付停止状態での3部署の作成・削除、キー台帳の再利用と、別の検証用RuntimeでのS3マウントが中心です。現行RuntimeのAPI経由の拒否条件、ツール疎通、OTelの到着は、[実環境の検証項目](operations.md#実環境の検証項目)に沿って確認します。
