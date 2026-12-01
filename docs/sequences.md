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
        O->>K: KEY#kid を強整合で取得
        K-->>O: ハッシュ、許可部署、期限、失効状態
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
                R->>R: 上限確認・資料取得・ツール呼び出し・推論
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
    opt 費用上限が有効
        A->>B: UTC月の累積推論費用を強整合で読む
        B-->>A: 累積推論費用
        break 月次上限に到達
            A-->>L: MODEL_BUDGET_EXCEEDED
            L-->>H: 429
            H-->>C: 429 MODEL_BUDGET_EXCEEDED
        end
    end
    loop 設定したKnowledge Baseごと
        A->>K: 質問に関連する資料を最大3件検索
        K-->>A: 資料の抜粋
    end
    opt 参照ファイルを設定済み
        loop 設定したファイルごと
            A->>S: マウント内の指定ファイルを読む
            S-->>A: ファイルの内容
        end
    end
    A->>G: 部署のHMAC証明を付けてツールを呼ぶ
    G->>T: ツールを起動し、部署の証明を渡す
    T->>T: HMACと部署の許可を確認
    T-->>G: 認可後にツールの結果を返す
    G-->>A: ツールの結果を返す
    A->>M: 質問・履歴・資料・ツール結果で推論（Converse）
    M-->>A: 回答と実測トークン数
    opt 費用上限が有効
        break 使用量が不明
            A-->>L: MODEL_USAGE_UNAVAILABLE
            L-->>H: 502
            H-->>C: 502 MODEL_USAGE_UNAVAILABLE
        end
        A->>B: 利用イベントの登録と月次総額の加算を同一トランザクションで実行
        B-->>A: 使用量の記録完了
    end
    A->>D: 質問と回答を1ターンとして保存（7日間）
    D-->>A: 保存成功
    A-->>L: 回答を同期で返す
    L-->>H: 回答、conversationId、requestId
    H-->>C: 元のHTTPリクエストに応答
```

図の `alt` は条件分岐です。この図では、稼働中のセッションを再利用するか、新しく起動するかのどちらかに進みます。

部署Runtime内のPythonコードが履歴・資料・ツール結果を先に集め、Bedrockモデルを1回呼びます。履歴の保存に成功した後で回答を返します。microVMが立ち上がり直しても、同じ `systemId` と部署から同じ `conversationId` を送れば、DynamoDBに有効な履歴がある限り会話を続けられます。Runtimeのアプリ処理予算は最大23秒、呼び出しLambdaは28秒、HTTP API統合は30秒です。呼び出しLambdaは回答、`conversationId`、`requestId` を元のHTTPリクエストの応答として返します。 [Runtime実装](../app/runtime.py) [呼び出しLambda実装](../app/handlers.py)

費用上限を有効にした場合は、履歴確認の後、ナレッジ検索に進む前に月次台帳を読みます。上限に達していれば `429 MODEL_BUDGET_EXCEEDED` を返します。推論後はBedrockが返した使用量を台帳へ記録してから、会話ターンを保存します。 [費用上限の運用](operations.md#推論費用の月次上限)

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

## 必要な資料・ツールだけを呼び出す変更案

現行実装はナレッジ検索とツール呼び出しを毎回行います。この案では、Runtimeが質問と会話履歴を見て、必要な参照先だけを使います。S3ファイルの読み取りとナレッジ検索に順序の依存はありません。図ではS3を先に、ナレッジを後にしています。

```mermaid
sequenceDiagram
    participant C as クライアント（Pleasanter／Python）
    participant H as API Gateway
    participant L as 呼び出しLambda
    participant R as 部署Runtime（Python実行）
    participant M as Bedrock基盤モデル
    participant D as DynamoDB 会話履歴
    box AliceBlue 資料参照・ツール連携
        participant S as 部署資料用S3
        participant K as 部署Knowledge Base
        participant G as 共有AgentCore Gateway
        participant T as ツールLambda
    end

    C->>H: 部署APIへリクエスト
    H->>L: 認証後にリクエストを渡す
    L->>R: 対象部署を同期呼び出し

    opt 新規セッションまたは既存環境が終了済み
        R->>S: 部署用S3を読み取り専用でマウント
        R->>R: CodeZipのPythonを起動
    end
    opt 会話の続き
        R->>D: 有効な会話履歴を取得
        D-->>R: 会話履歴
    end

    R->>R: 質問と履歴から必要な参照先を判定
    opt 設定済みのS3ファイルが必要
        R->>S: マウント先のファイルを読む
        S-->>R: ファイルの内容
    end
    opt ナレッジ検索が必要
        R->>K: 関連資料を検索
        K-->>R: 資料の抜粋
    end
    opt ツールが必要
        R->>G: 部署のHMAC証明を付けて呼び出す
        G->>T: 証明を渡してツールを起動
        T->>T: HMACと部署の権限を確認
        T-->>G: ツール結果
        G-->>R: ツール結果
    end

    R->>M: 質問・履歴・取得した情報で推論
    M-->>R: 回答
    R->>D: 質問と回答を保存（7日間）
    R-->>L: 回答
    L-->>H: 回答・conversationId・requestId
    H-->>C: 元のHTTPリクエストに応答
```

新規会話で「こんにちは」だけなら、S3ファイルの読み取り、ナレッジ検索、GatewayとツールLambdaの呼び出しを省略します。S3のマウントは新規セッションの起動設定として行います。
