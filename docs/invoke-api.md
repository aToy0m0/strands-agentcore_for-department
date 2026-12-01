# 部署Runtimeの呼び出しAPI

PleasanterのサーバスクリプトやPythonから、CloudFormation出力 `ApiUrl` に対してHTTPSで同期呼び出しを行います。キーの発行・失効は[キー運用手順](key-operations.md)を参照してください。

## リクエスト

| 項目 | 指定 |
| --- | --- |
| メソッドとパス | `POST /v1/departments/{departmentId}/invoke` |
| `departmentId` | 設定済みでキーに許可された部署ID。初期例は `sales`、`support`、`systems` |
| `Content-Type` | `application/json`。UTF-8で送信 |
| `X-Department-Key` | キー管理者から受け取った `kid.secret`。ヘッダーに1回だけ指定 |
| `prompt` | 必須。空白だけの値を除く文字列 |
| `conversationId` | 任意。継続時に前回の成功応答から取得した小文字16進32文字を指定。新規時は省略 |

JSONオブジェクトの本文全体はUTF-8で32 KiB以下です。上記以外のフィールドと、重複するJSONキーは拒否されます。

```json
{"prompt":"手続きの概要を教えてください。"}
```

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
                R->>R: 資料取得、ツール呼び出し、推論
                R->>H: 成功ターンを保存
                R-->>I: 処理結果
                I-->>A: 最終結果またはエラー
                A-->>C: 同じHTTPリクエストで応答
            end
        end
    end
```

## 応答

成功時は `200`。`conversationId` は次の呼び出しに使い、`requestId` は調査用に記録します。

```json
{
  "result": {"answer": "手続きの概要です。"},
  "conversationId": "0123456789abcdef0123456789abcdef",
  "requestId": "example-request"
}
```

呼び出しLambdaが返すエラーには `error` と `requestId` が入り、`x-request-id` ヘッダーも返ります。Gatewayが直接返すエラーは応答形式が異なることがあるので、クライアントはHTTPステータスも確認してください。

```json
{"error":"INVALID_REQUEST","requestId":"example-request"}
```

| HTTP | エラー | 対処 |
| --- | --- | --- |
| `400` | `INVALID_REQUEST` | 本文のJSON、文字コード、サイズ、項目を修正 |
| `401` | Gatewayの認証前の拒否 | キーヘッダーが欠落していないか確認 |
| `403` | Gatewayの認証拒否、または `FORBIDDEN` | キーと期限・失効、許可部署とデプロイ済み部署IDを確認 |
| `404` | `CONVERSATION_NOT_FOUND` | 同じシステムと部署の会話IDか確認。有効な履歴がなければ新規開始 |
| `409` | `CONVERSATION_BUSY`、`CONVERSATION_CONFLICT` | 同じ会話への並行送信を止め、先行処理の結果を確認 |
| `502` | `RUNTIME_INVOCATION_FAILED`、`OUTCOME_UNKNOWN`、`UPSTREAM_FAILURE`、Runtime側の `INVALID_REQUEST` | `requestId` で起動、推論、履歴保存の結果を確認 |
| `503` | `INVOCATION_PAUSED` | 受付再開後に必要なリクエストだけを手動で送信 |
| `504` | `INVOCATION_DEADLINE`、`RUNTIME_DEADLINE`、`RUNTIME_TIMEOUT` | `requestId` と時刻で、処理や保存の結果を確認 |

タイムアウトや通信切断でも、サーバー側では処理や保存が完了している場合があります。自動再送は無効にし、API Gatewayのアクセスログ、呼び出しLambda、Runtimeの順に処理を照合してから、再送の要否を判断します。同じ本文や `conversationId` の再送で重複を防げる保証はありません。Gatewayからエラーが返る前に切断された場合は、送信時刻と部署も記録してください。

会話は `systemId` と部署で分離されます。成功したターンは7日保持され、継続時には有効な直近最大6ターンを参照します。新規会話の `conversationId` は `200` を受け取った時点で保存します。Runtimeのアプリ処理予算は最大23秒、呼び出しLambdaは28秒、HTTP API統合は30秒です。

## Pleasanterのサーバスクリプト例

`apiUrl` と `departmentKey` は運用環境の保護された設定から渡します。キーやプロンプト、応答本文をログへ出力しないでください。

```javascript
function invokeDepartment(apiUrl, departmentId, departmentKey, prompt, conversationId) {
    var body = { prompt: prompt };
    if (conversationId !== undefined) {
        body.conversationId = conversationId;
    }
    httpClient.RequestUri = apiUrl.replace(/\/+$/, '') +
        '/v1/departments/' + encodeURIComponent(departmentId) + '/invoke';
    httpClient.RequestHeaders.Clear();
    httpClient.RequestHeaders.Add('X-Department-Key', departmentKey);
    httpClient.MediaType = 'application/json';
    httpClient.Encoding = 'utf-8';
    httpClient.TimeOut = 35000;
    httpClient.Content = JSON.stringify(body);

    var raw = httpClient.Post();
    var data = null;
    try {
        data = JSON.parse(raw);
    } catch (e) {
        // Gatewayや通信エラーでは本文がJSONでない場合がある。
    }
    return { status: httpClient.StatusCode, data: data };
}
```

`status === 200` かつ期待した応答項目があるときだけ成功として扱います。Pleasanter側のHTTP待機時間とサーバスクリプトの実行上限の両方を確認してください。 [Pleasanter httpClient](https://pleasanter.org/ja/manual/developers-guide/server-script/httpClient/server-script-http-client/) [Pleasanter httpClient.Post](https://pleasanter.org/ja/manual/server-script-http-client-post)

## Python例

`department_key` は保護された設定から渡します。`requests` を使用し、通信例外を捕捉する側で再送は行わずに処理状況を確認します。

```python
from urllib.parse import quote

import requests


def invoke_department(api_url, department_id, department_key, prompt, conversation_id=None):
    payload = {"prompt": prompt}
    if conversation_id is not None:
        payload["conversationId"] = conversation_id
    url = f"{api_url.rstrip('/')}/v1/departments/{quote(department_id, safe='')}/invoke"
    response = requests.post(
        url,
        headers={"X-Department-Key": department_key},
        json=payload,
        timeout=(5, 35),
        allow_redirects=False,
    )
    try:
        data = response.json()
    except ValueError:
        data = None
    return response.status_code, data, response.headers.get("x-request-id")
```

## Runtimeの起動と内部処理

呼び出しLambdaは対象部署の `DEFAULT` エンドポイントを同期で呼びます。新規会話では会話IDを採番し、部署ID、認証済み `systemId`、会話IDからRuntimeのセッションIDを導出します。同じ会話のセッションが稼働中なら、その実行環境を再利用します。 [AWSのセッション仕様](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html)

```mermaid
sequenceDiagram
    participant C as クライアント（Pleasanter／Python）
    participant H as API Gateway
    participant L as 呼び出しLambda
    participant A as AgentCore Runtime V2
    participant P as Runtime内のPythonコード
    participant D as DynamoDB 会話履歴
    participant K as 部署のKnowledge Base
    participant G as 共有AgentCore Gateway
    participant T as ツールLambda
    participant M as Bedrockモデル

    C->>H: POST /v1/departments/{departmentId}/invoke
    H->>L: 認証成功後、本文と認証コンテキストを渡す
    L->>L: 部署・systemId・会話IDからセッションIDを導出
    L->>A: InvokeAgentRuntime（DEFAULT）
    alt セッションが稼働中
        A->>P: 既存の実行環境に POST /invocations
    else 新規セッションまたは実行環境が終了済み
        A->>A: microVMを起動し、部署用S3をマウント
        A->>P: CodeZipのPythonを起動し、POST /invocations
    end
    opt 会話の続き
        P->>D: 有効な直近最大6ターンを取得
        D-->>P: 質問と回答の履歴
    end
    P->>K: 質問に関連する資料を最大3件検索
    K-->>P: 資料の抜粋
    opt 参照ファイルを設定済み
        P->>P: マウントしたS3から指定ファイルを読む
    end
    P->>G: 部署のHMAC証明を付けてツールを呼ぶ
    G->>T: ツールを起動し、部署の証明を渡す
    T->>T: HMACと部署の許可を確認
    T-->>G: 認可後にツールの結果を返す
    G-->>P: ツールの結果を返す
    P->>M: 質問・履歴・資料・ツール結果で推論（Converse）
    M-->>P: 回答
    P->>D: 質問と回答を1ターンとして保存（7日間）
    D-->>P: 保存成功
    P-->>A: 回答を返す
    A-->>L: 同期応答
    L-->>H: 回答、conversationId、requestId
    H-->>C: 元のHTTPリクエストに応答
```

図の `alt` は条件分岐です。この図では、稼働中のセッションを再利用するか、新しく起動するかのどちらかに進みます。

Runtime内のPythonコードが履歴・資料・ツール結果を先に集め、Bedrockモデルを1回呼びます。履歴の保存に成功した後で回答を返します。microVMが立ち上がり直しても、同じ `systemId` と部署から同じ `conversationId` を送れば、DynamoDBに有効な履歴がある限り会話を続けられます。呼び出しLambdaは回答、`conversationId`、`requestId` を元のHTTPリクエストの応答として返します。 [Runtime実装](../app/runtime.py) [呼び出しLambda実装](../app/handlers.py)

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
