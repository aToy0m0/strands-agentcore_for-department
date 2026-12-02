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
| `429` | `MODEL_BUDGET_EXCEEDED` | 部署Runtime別または全体の月次推論費用上限。自動再送を止め、運用担当に確認 |
| `502` | `RUNTIME_INVOCATION_FAILED`、`OUTCOME_UNKNOWN`、`UPSTREAM_FAILURE`、Runtime側の `INVALID_REQUEST` | `requestId` で起動、推論、履歴保存の結果を確認 |
| `503` | `INVOCATION_PAUSED` | 受付再開後に必要なリクエストだけを手動で送信 |
| `504` | `INVOCATION_DEADLINE`、`RUNTIME_DEADLINE`、`RUNTIME_TIMEOUT` | `requestId` と時刻で、処理や保存の結果を確認 |

費用上限を有効にした環境で、モデルが使用量を返さなかった場合は `502 MODEL_USAGE_UNAVAILABLE` を返します。モデル呼び出しは発生しているため、再試行前に運用担当が `requestId` で状況を確認します。

タイムアウトや通信切断でも、サーバー側では処理や保存が完了している場合があります。自動再送は無効にし、API Gatewayのアクセスログ、呼び出しLambda、Runtimeの順に処理を照合してから、再送の要否を判断します。同じ本文や `conversationId` の再送で重複を防げる保証はありません。Gatewayからエラーが返る前に切断された場合は、送信時刻と部署も記録してください。

会話は `systemId` と部署で分離されます。成功したターンは7日保持され、継続時には有効な直近最大6ターンを参照します。新規会話の `conversationId` は `200` を受け取った時点で保存します。HTTP APIの応答待ちの上限は30秒です。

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
