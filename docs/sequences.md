# 部署Runtimeのシーケンス仕様

部署Runtimeの呼び出し、起動後の処理、共有Gatewayのツール認可を示します。クライアントの接続条件は[部署Runtimeの呼び出しAPI](invoke-api.md)を参照してください。

## API Gatewayの呼び出し順序

```mermaid
sequenceDiagram
    participant C as Pleasanter / Python
    participant A as API Gateway HTTP API
    participant O as Authorizer Lambda
    participant K as DynamoDB キー台帳
    participant I as 呼び出し Lambda
    participant R as 部署 AgentCore Runtime
    participant H as DynamoDB 会話履歴

    C->>A: POST 部署パス、X-Department-Key、JSON本文
    alt キーヘッダー欠落
        A-->>C: 401
    else キーヘッダーあり
        A->>O: システムキーの認証
        opt キー形式が有効
            O->>K: KEY#kid を強整合で取得
            K-->>O: ハッシュ、許可部署、期限、失効状態
        end
        O-->>A: 認証判定（許可時は systemId と許可部署）
        alt 認証拒否
            A-->>C: 403
        else 認証成功
            A->>I: 部署パス、本文、認証コンテキスト
            I->>I: 部署の許可、受付状態、入力を確認
            alt 部署拒否、受付停止、または入力不正
                I-->>A: 403、503、または400
                A-->>C: エラー応答
            else 呼び出し可能
                I->>R: 対象部署のDEFAULTを同期起動
                R->>H: 継続時は有効な履歴を読む
                R->>R: 推論し、モデルが選んだ資料・ツールだけを呼ぶ
                opt 成功時
                    R->>H: 成功ターンを保存
                end
                R-->>I: 処理結果（上限到達時は 429 に変換）
                I-->>A: 最終結果またはエラー
                A-->>C: 同じHTTPリクエストで応答
            end
        end
    end
```

## Runtimeの起動と内部処理

呼び出しLambdaは対象部署の `DEFAULT` エンドポイントを同期で呼びます。新規会話では会話IDを採番し、部署ID、認証済み `systemId`、会話IDからRuntimeのセッションIDを導出します。同じ会話のセッションが稼働中なら、その実行環境を再利用します。 [AWSのセッション仕様](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html)

```mermaid
sequenceDiagram
    participant C as クライアント（Pleasanter／Python）
    participant H as API Gateway
    participant L as 呼び出しLambda
    participant A as 部署 AgentCore Runtime V2（Python実行）
    participant M as Bedrock基盤モデル
    participant D as DynamoDB 会話履歴
    participant B as DynamoDB 予算台帳
    participant W as CloudWatch / X-Ray
    box AliceBlue 資料参照・ツール連携
        participant S as 部署資料用S3（複数可）
        participant K as 部署Knowledge Base（複数可）
        participant G as 共有AgentCore Gateway
        participant T as ツールLambda
    end

    C->>H: POST /v1/departments/{departmentId}/invoke
    H->>L: 認証成功後、本文と認証コンテキストを渡す
    L->>L: 部署・systemId・会話IDからセッションIDを導出
    L->>A: InvokeAgentRuntime（DEFAULT）
    alt セッションが稼働中
        A->>A: 既存の実行環境に POST /invocations
    else 新規セッションまたは実行環境が終了済み
        A->>A: microVMを起動
        A->>S: 設定済みのS3プレフィックスを読み取り専用でマウント
        A->>A: CodeZipのPythonを起動し、POST /invocations
    end
    opt 会話の続き
        A->>D: 有効な直近最大6ターンを取得
        D-->>A: 質問と回答の履歴
    end
    A->>A: 部署別PythonでStrands Agentを組み立てる
    loop 回答が確定するまで（Converse最大3回）
        opt 推論費用の計測が有効
            A->>B: 全体・当該Runtimeの上限設定と必要なUTC月次累計を強整合で読む
            B-->>A: 設定値と累積推論費用
            break 部署Runtime別または全体の月次上限に到達
                A-->>L: MODEL_BUDGET_EXCEEDED
                L-->>H: 429
                H-->>C: 429 MODEL_BUDGET_EXCEEDED
            end
        end
        A->>M: StrandsからConverse（部署別プロンプト・履歴・ツール定義と結果）
        M-->>A: 回答またはツール要求、実測トークン数
        opt 推論費用の計測が有効
            break 使用量が不明
                A-->>L: MODEL_USAGE_UNAVAILABLE
                L-->>H: 502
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
    A->>D: 質問と回答を1ターンとして保存（7日間）
    D-->>A: 保存成功
    opt 部署のOTelが有効
        A-)W: イベント・トレース・メトリクスをバックグラウンド送信
    end
    A-->>L: 回答を同期で返す
    L-->>H: 回答、conversationId、requestId
    H-->>C: 元のHTTPリクエストに応答
```

図の `alt` は条件分岐です。この図では、稼働中のセッションを再利用するか、新しく起動するかのどちらかに進みます。

Strandsが最初のConverseで最終回答を受け取った場合は、S3ファイル読み取り・KB検索・Gateway呼び出しを省略します。S3のマウント自体はセッションの初期化で行います。ツールが選ばれた場合はモデルが指定した順で実行し、結果を次のConverseに渡します。図ではS3を先に示していますが、KB検索との順序に依存はありません。ツールは最大2ラウンド・合計5操作、Runtimeの処理予算は最大23秒です。上限超過・不正なツール要求・上流障害では会話に成功ターンを保存しません。 [Runtime実装](../app/runtime.py) [呼び出しLambda実装](../app/handlers.py)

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
