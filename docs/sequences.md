# 部署Runtimeのシーケンス仕様

部署Runtimeの呼び出し、起動後の処理、共有Gatewayのツール認可を示します。クライアントの接続条件は[部署Runtimeの呼び出しAPI](invoke-api.md)を参照してください。

## API Gatewayの呼び出し順序

```mermaid
sequenceDiagram
    participant C as 業務システム
    participant A as API Gateway REST API
    participant O as Authorizer Lambda
    participant K as DynamoDB キー台帳
    participant B as REST 応答ブリッジ
    participant I as 呼び出し Lambda
    participant J as DynamoDB ジョブ台帳
    participant W as ジョブワーカー
    participant R as 部署 AgentCore Runtime

    C->>A: POST 部署パス、X-Department-Key、JSON
    A->>O: システムキーを検証
    O->>K: KEY#kid を強整合で取得
    K-->>O: ハッシュ、期限、失効、部署スコープ
    O-->>A: 認証判定
    alt 認証拒否
        A-->>C: Gatewayの認証エラー
    else 認証済み
        A->>B: InvokeWithResponseStream
        B->>I: 検証済みの認証コンテキストと入力
        I->>I: 部署認可・受付状態・入力を確認
        alt 拒否または不正
            I-->>B: JSONエラー
            B-->>C: JSONエラー（API Gateway経由）
        else sync
            I->>R: 対象部署のDEFAULTを起動
            R-->>I: 最終結果
            I-->>B: 最終JSON
            B-->>C: JSON（API Gateway経由）
        else stream
            I-->>B: 部署ARN・会話ID・スコープ済み実行情報
            B->>R: 同じ対象部署のDEFAULTを起動、Accept text/event-stream
            R-->>B: RUN_STARTED（ag-ui-protocolのEventEncoder）
            B->>B: @ag-ui/clientで解析し、型・順序・公開範囲を検証
            B-->>C: RUN_STARTED（@ag-ui/encoder、API Gateway経由のSSE）
            loop テキストを生成したモデルラウンド
                R-->>B: TEXT_MESSAGE_START、回答差分のTEXT_MESSAGE_CONTENT、TEXT_MESSAGE_END
                B-->>C: 検証した同じイベントを届いた順に転送
            end
            alt 履歴の保存まで成功
                R-->>B: RUN_FINISHED
                B-->>C: RUN_FINISHED
            else 呼び出し上限で停止し、途中経過の報告を保存
                R-->>B: 報告全体を1メッセージ、RUN_FINISHED（result.incomplete付き）
                B-->>C: 報告のTEXT_MESSAGE_START／CONTENT／END
                B-->>C: RUN_FINISHED（result.incomplete付き）
            else Runtimeエラー・タイムアウト・不正な応答
                B->>B: 失敗の種類と上流のHTTP状態だけをログに出す
                B-->>C: 未送信ならRUN_STARTED、開いているテキストを閉じてRUN_ERROR
            end
        else async
            I->>J: システム・部署別キーで条件付き登録
            J-->>I: 保存済み
            I-->>B: 202とジョブID
            B-->>C: 202とジョブID（API Gateway経由）
            par 非同期処理
                J-->>W: DynamoDB Streamsでキーを配送
                W->>J: 期限内に実行権を条件付きで取得
                opt 取得成功
                    W->>R: 同じ対象部署のDEFAULTを起動
                    R-->>W: 最終結果
                    W->>J: 結果と状態を条件付きで保存
                end
            and クライアントの照会
                loop 終端状態まで
                    C->>A: GET ジョブIDとシステムキー
                    A->>O: 同じキー認証を実行
                    O->>K: キーを強整合で確認
                    K-->>O: 現在のキー状態
                    O-->>A: 認証判定
                    A->>I: 認証済みの照会
                    I->>J: システム・部署別キーで強整合読み取り
                    J-->>I: 状態と保存済み結果
                    I-->>C: 状態・結果、指定時は再読可能な進捗イベント
                end
            end
        end
    end
```

## Runtimeの起動と内部処理

呼び出しLambdaが新規会話IDを採番し、部署ID、認証済み `systemId`、会話IDからRuntimeのセッションIDを導出します。外部プロバイダ指定時はプロバイダ名も導出に含めます。この導出を3方式で共有し、稼働中の同じ会話は実行環境を再利用します。以下は同期呼び出しでの例です。非同期ワーカーも同じJSON契約でRuntimeを起動します。SSEでは同じエージェントループの回答差分を、RuntimeがAG-UIイベントにしてREST応答ブリッジへ逐次返します。 [AWSのセッション仕様](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html)

```mermaid
sequenceDiagram
    participant C as クライアント（Pleasanter／Python）
    participant H as API Gateway REST API
    participant F as REST 応答ブリッジ
    participant L as 呼び出しLambda
    participant A as 部署 AgentCore Runtime V2（Python実行）
    participant M as 選択したモデルAPI
    participant D as DynamoDB 会話履歴
    participant B as DynamoDB 予算台帳
    participant W as CloudWatch / X-Ray
    participant Q as Secrets Manager
    box AliceBlue 資料参照・ツール連携
        participant S as 部署資料用S3（複数可）
        participant K as 部署Knowledge Base（複数可）
        participant G as 共有AgentCore Gateway
        participant T as ツールLambda
    end

    C->>H: POST /v1/departments/{departmentId}/invoke
    H->>F: 認証成功後、本文と認証コンテキストを渡す
    F->>L: 部署Runtimeの呼び出しを依頼
    L->>L: 部署・systemId・会話ID・外部providerでセッションIDを導出
    L->>A: InvokeAgentRuntime（DEFAULT、provider）
    alt セッションが稼働中
        A->>A: 既存の実行環境に POST /invocations
    else 新規セッションまたは実行環境が終了済み
        A->>A: microVMを起動
        A->>S: 設定済みのS3プレフィックスを読み取り専用でマウント
        A->>A: CodeZipのPythonを起動し、POST /invocations
    end
    opt 外部provider指定
        A->>A: 部署の許可済みプロバイダとモデルを照合
        break 部署で未設定
            A-->>L: PROVIDER_NOT_ENABLED
            L-->>F: 403
            F-->>H: 403
            H-->>C: 403 PROVIDER_NOT_ENABLED
        end
    end
    opt 会話の続き
        A->>D: 有効な直近最大6ターンを取得
        D-->>A: 質問と回答の履歴
    end
    opt 許可された外部provider
        A->>Q: 当該プロバイダのキーを取得
        Q-->>A: APIキー
    end
    A->>A: 部署別PythonでStrands Agentを組み立てる
    loop 回答が確定するまで（モデル呼び出し最大3回）
        opt 推論費用の計測が有効
            A->>B: 全体・当該Runtimeの上限設定と必要なUTC月次累計を強整合で読む
            B-->>A: 設定値と累積推論費用
            break 部署Runtime別または全体の月次上限に到達
                A-->>L: MODEL_BUDGET_EXCEEDED
                L-->>F: 429
                F-->>H: 429
                H-->>C: 429 MODEL_BUDGET_EXCEEDED
            end
        end
        A->>M: StrandsからBedrock Converseまたは外部API（部署別プロンプト・履歴・ツール定義と結果）
        M-->>A: 回答またはツール要求、実測トークン数
        opt 推論費用の計測が有効
            break 使用量が不明
                A-->>L: MODEL_USAGE_UNAVAILABLE
                L-->>F: 502
                F-->>H: 502
                H-->>C: 502 MODEL_USAGE_UNAVAILABLE
            end
            A->>B: 利用イベントを保存し、全体と当該Runtimeの月次累計を加算
            B-->>A: 記録完了
        end
        opt モデルがツールを要求（許可リスト・回数を検証）
            opt S3ファイルを選択
                A->>S: マウント内の許可済みファイルを読む
                S-->>A: ファイル内容
            end
            opt Knowledge Baseを選択
                A->>K: 選んだKBを検索（各最大3件）
                K-->>A: 資料の抜粋
            end
            opt Gatewayツールを選択
                A->>G: 部署のHMAC証明付きで選んだツールを呼ぶ
                G->>T: 証明を渡してツールを起動
                T-->>G: 認可済みの結果
                G-->>A: ツール結果
            end
        end
    end
    opt 呼び出し上限を超える要求で停止
        A->>M: 報告呼び出し1回（ツール定義なし。元の依頼・停止理由・成功したツール結果だけ）
        M-->>A: 途中経過の報告、実測トークン数（費用計上は通常の呼び出しと同じ）
        A->>A: 失敗・ツール要求・空の出力は定型文に切り替え、result.incompleteを付ける
    end
    A->>D: 質問と回答または報告を1ターンとして保存（7日間）
    D-->>A: 保存成功
    opt 部署のOTelが有効
        A-)W: イベント・トレース・メトリクスをバックグラウンド送信
    end
    A-->>L: 回答または未完了の報告を同期で返す
    L-->>F: 最終回答、conversationId、requestId
    F-->>H: 応答方式に応じた結果
    H-->>C: 元のHTTPリクエストに応答
```

図の `alt` は条件分岐です。この図では、稼働中のセッションを再利用するか、新しく起動するかのどちらかに進みます。

Strandsが最初のモデル呼び出しで最終回答を受け取った場合は、S3ファイル読み取り・KB検索・Gateway呼び出しを省略します。S3のマウント自体はセッションの初期化で行います。ツールが選ばれた場合はモデルが指定した順で実行し、結果を次のモデル呼び出しに渡します。図ではS3を先に示していますが、KB検索との順序に依存はありません。モデルは最大3回、ツールは最大2ラウンド・合計5操作、Runtimeの処理予算は最大23秒です。各モデル呼び出しには、その時点の使用回数と残り回数を渡します。呼び出し上限を超える要求があった場合は、ツールを実行せずに本処理を止め、ツールを持たない報告呼び出しを1回行います。報告は元の依頼、停止理由、成功したツール結果だけを入力にし、失敗した場合は定型文に切り替えます。報告を `result.incomplete` 付きの結果として保存・返却します。SSEでは報告を検証後に1つのテキストメッセージとして送り、`RUN_FINISHED` の `result.incomplete` で未完了を示します。不正なツール要求・上流障害では会話に成功ターンを保存しません。 [Runtime実装](../app/runtime.py) [AG-UIイベントの生成](../app/server.py) [呼び出しLambda実装](../app/handlers.py)

## Runtime内部のツール認可

APIに渡すシステムキーは入口で使います。共有AgentCore Gatewayの先では、ツールLambdaがKMS HMACで部署ごとの証明を検証します。Gatewayがターゲットを呼ぶときはGatewayのサービスロールを使うため、元Runtimeの部署を判定する根拠としてアプリケーション側が部署の証明を検証します。 [Gatewayターゲットの認証仕様](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-building-adding-targets-authorization.html)

```mermaid
sequenceDiagram
    participant R as 部署 Runtime
    participant K as AWS KMS
    participant G as 共有 AgentCore Gateway
    participant L as ツール Lambda
    participant N as DynamoDB キー台帳

    R->>K: 部署の鍵で操作と引数を含む証明を GenerateMac
    K-->>R: HMAC
    R->>G: IAM SigV4で tools/call と部署証明を送信
    G->>L: Gatewayサービスロールで起動し証明ヘッダーを伝播
    L->>L: Gatewayとツール、部署の許可、期限、引数を照合
    L->>K: 対応する部署鍵で VerifyMac
    K-->>L: 検証結果
    alt 部署・署名の検証に成功
        L->>N: NONCE# を条件付き登録
        alt 証明が未使用
            L-->>G: 読み取り専用ツールの結果
            G-->>R: MCP応答
        else 証明の再利用
            L-->>G: 拒否
            G-->>R: ツールエラー
        end
    else 部署・署名の検証に失敗
        L-->>G: 拒否
        G-->>R: ツールエラー
    end
```

デプロイ済み構成のAWS確認範囲は[実環境の検証項目](operations.md#実環境の検証項目)を参照してください。 [HTTPハンドラー](../app/handlers.py) [ツールの認可](../app/tools.py)
