# 部署Runtimeの呼び出しAPI

CloudFormation出力 `ResponseApiUrl` をベースURLに使います。部署REST APIは同じPOSTで同期JSON、SSE、非同期の3方式を受け付け、GETでジョブの状態と結果を返します。両メソッドに同じシステムキーと部署スコープが適用されます。[キー運用手順](key-operations.md)

## リクエスト

| 項目 | 指定 |
| --- | --- |
| メソッドとパス | `POST /v1/departments/{departmentId}/invoke` |
| `departmentId` | 設定済みでキーに許可された部署ID。初期例は `sales`、`support`、`systems` |
| `Content-Type` | `application/json`。UTF-8で送信 |
| `X-Department-Key` | キー管理者から受け取った `kid.secret`。ヘッダーに1回だけ指定 |
| `prompt` | 必須。空白だけの値を除く文字列 |
| `conversationId` | 任意。継続時に前回の成功応答から取得した小文字16進32文字を指定。新規時は省略 |
| `provider` | 任意。`bedrock`（省略時）、`anthropic`、`gemini`、`openai`。部署で有効にしたプロバイダを指定 |
| `responseMode` | 任意。`sync`（省略時）、`stream`（SSE）、`async`（ジョブ受付） |
| `Idempotency-Key` | `async` の任意ヘッダー。英数字、`_`、`-` の1〜128文字。再送で同じジョブIDを受け取る場合に、最初から指定 |

JSONオブジェクトの本文全体はUTF-8で32 KiB以下です。上記以外のフィールドと、重複するJSONキーは拒否されます。

```json
{"prompt":"手続きの概要を教えてください。"}
```

Anthropicを使い、非同期で受け付ける例です。モデルIDと推論用キーは運用側で設定します。

```json
{"prompt":"依頼に対する返信案を作成してください。","provider":"anthropic","responseMode":"async"}
```

## 同期JSON

成功時は `200`。`conversationId` は次の呼び出しに使い、`requestId` は調査用に記録します。

```json
{
  "result": {"answer": "手続きの概要です。"},
  "conversationId": "0123456789abcdef0123456789abcdef",
  "requestId": "example-request"
}
```

3方式は同じ部署Runtimeとエージェントを使います。

### 呼び出し上限で停止した場合

1回のリクエストで使えるのは、モデル呼び出し3回、ツール2ラウンド・合計5操作までです。上限を超える要求があると、エージェントは本処理を止め、利用者向けの途中経過を `200` で返します。`result.incomplete` があれば、元の依頼は完了していません。`answer` は回答ではなく報告で、停止理由、完了したツール操作と取得状況、未完了の作業を含みます。

```json
{
  "result": {
    "answer": "元の依頼は完了していません。ツール呼び出しの上限に達したため処理を停止しました。\n完了したツール操作は2件です。\n- search_kb_1（検索で本文のある抜粋を3件取得）\n- read_file_1（資料の本文を2000文字読み取り）\n\n…",
    "incomplete": {"reason": "TOOL_CALL_LIMIT"}
  },
  "conversationId": "0123456789abcdef0123456789abcdef",
  "requestId": "example-request"
}
```

`incomplete.reason` は `MODEL_CALL_LIMIT` か `TOOL_CALL_LIMIT` です。報告を要約する推論が失敗した場合も、停止理由、完了したツール操作と取得状況、最終回答が未完了であることを返します。報告は会話のターンとして保存されるため、同じ `conversationId` で対象を絞った続きの依頼を送れます。

## AG-UI SSE

`ResponseApiUrl` の同じPOSTに `"responseMode":"stream"` を指定します。認可と入力検証を通過すると、`200 text/event-stream` が始まります。各SSEフレームの `data:` にAG-UIイベントが1つ入り、空行で区切られます。 [AG-UIイベント仕様](https://docs.ag-ui.com/concepts/events) [API Gatewayのレスポンスストリーミング](https://docs.aws.amazon.com/apigateway/latest/developerguide/response-transfer-mode.html)

```text
data: {"type":"RUN_STARTED","threadId":"0123456789abcdef0123456789abcdef","runId":"example-request"}

data: {"type":"TEXT_MESSAGE_START","messageId":"example-request:1","role":"assistant"}

data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"example-request:1","delta":"手続きの"}

data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"example-request:1","delta":"概要です。"}

data: {"type":"TEXT_MESSAGE_END","messageId":"example-request:1"}

data: {"type":"RUN_FINISHED","threadId":"0123456789abcdef0123456789abcdef","runId":"example-request"}

```

- `threadId` は部署APIの `conversationId` と同じです。継続に使うIDは `RUN_FINISHED` で確定します。`runId` は `x-request-id` と同じです。`messageId` はこの実行内のテキストメッセージごとに採番します。
- RuntimeがAG-UIイベントを生成し、REST応答ブリッジが検証して転送します。Runtimeでテキスト差分を受け取るたびにイベントを送ります。テキストを含むモデル呼び出しごとにメッセージを開閉します。ツール使用を挟むと複数メッセージになり得ます。履歴保存の成功後に `RUN_FINISHED` を送ります。
- ストリームは必ず `RUN_STARTED` で始まります。開始後のエラーでは開いているテキストメッセージを閉じ、`RUN_ERROR` を1回送ります。イベントには固定の `message` と機械判定用の `code` が入ります。認可や入力のエラーは開始前にHTTPステータスとJSONで返します。
- 各イベントはAG-UI SDKのエンコーダーが書き出す1行の `data:` で、LFの空行で区切られます。`@ag-ui/client` の `HttpAgent` などのAG-UI SDKでそのまま読み取れます。
- `RUN_ERROR` の `OUTCOME_UNKNOWN` は、Runtimeの応答をブリッジが受け付けなかった場合にも返ります。運用担当は `requestId` で `ResponseBridge` のログを確認します。ログには失敗の種類（`JSON`、`EVENT_SHAPE`、`EVENT_ORDER`、`UPSTREAM_HTTP`、`CONTENT_TYPE`、`TOO_LARGE`、`MISSING_TERMINAL`、`TIMEOUT`）と上流のHTTP状態だけが出ます。`EVENT_SHAPE` はAG-UIの型に合わないイベントか公開しない種類・フィールドのイベント、`EVENT_ORDER` はAG-UIの実行順序に反するイベントです。
- クライアントは終端前に切断された場合を結果不明として扱います。切断後に状態を再読する用途には非同期ジョブを使います。
- [呼び出し上限で停止した場合](#呼び出し上限で停止した場合)は、同期JSONの `answer` と同じ報告を1つのテキストメッセージで送ります。報告は検証を終えてから送るため、生成途中の報告の断片は届きません。続く `RUN_FINISHED` の `result.incomplete` で元の依頼が未完了であることを示します。`result` のない `RUN_FINISHED` は完了です。

```text
data: {"type":"TEXT_MESSAGE_START","messageId":"example-request:2","role":"assistant"}

data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"example-request:2","delta":"元の依頼は完了していません。ツール呼び出しの上限に達したため処理を停止しました。\n…"}

data: {"type":"TEXT_MESSAGE_END","messageId":"example-request:2"}

data: {"type":"RUN_FINISHED","threadId":"0123456789abcdef0123456789abcdef","runId":"example-request","result":{"incomplete":{"reason":"TOOL_CALL_LIMIT"}}}

```

アダプターの接続手順とローカルテストは[部署APIのAG-UI接続](ag-ui-compatibility.md)を参照してください。

## 非同期ジョブ

受付時はDynamoDBへの保存後に `202` と `{"jobId":"…","requestId":"…"}` を返します。POSTと同じシステムキーで `GET /v1/departments/{departmentId}/jobs/{jobId}` を呼び出します。照会のHTTPステータスは `200` で、本文の `state` が `queued`、`running`、`succeeded`、`incomplete`、`failed` のいずれかになります。終了時の `statusCode` は実行結果のステータスです。`succeeded` と `incomplete` には `result` と `conversationId`、`failed` には `error` を返します。`incomplete` は呼び出し上限で停止したジョブで、`result` は[途中経過の報告](#呼び出し上限で停止した場合)です。実行開始後の調査には `invocationId` を使います。照会には現在有効な同じシステムのキーと部署スコープが必要です。別の名前空間にあるジョブIDと期限切れのジョブIDは `404 JOB_NOT_FOUND` になります。

受付から60秒以内に実行を開始できない場合、照会は `JOB_START_DEADLINE` を返します。開始後は従来と同じ最大23秒のRuntime処理予算です。起動・結果保存の確定に失敗すると `JOB_OUTCOME_UNKNOWN` が返る場合があります。ジョブは最初の受付から24時間照会できます。TTLによる物理削除には遅延があり得ます。 [DynamoDB TTL](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html)

`GET /v1/departments/{departmentId}/jobs/{jobId}?includeEvents=true` には、従来の照会結果に `events` が加わります。要素は `{"eventId":"<invocationId>:1","event":{"type":"RUN_STARTED","threadId":"<jobId>","runId":"<invocationId>"}}` の形です。

1. 受付時点で `RUN_STARTED` と `CUSTOM` の `department.job.status`（`value.state = "queued"`）を読み出せます。
2. 実行権取得後は同じ名前の `CUSTOM`（`value.state = "running"`）が続きます。開始前に期限切れになったジョブはこの段階を飛ばします。
3. 終了後は `RUN_FINISHED` または `RUN_ERROR` が1つ続きます。`incomplete` のジョブでは `RUN_FINISHED` に `result.incomplete` が付きます。回答や報告は従来の `result` で取得します。

毎回先頭から同じ順序で返すため、クライアントは処理済みの `eventId` を読み飛ばせます。イベントはジョブ行の状態と期限を強整合で読み出して組み立てます。各 `event` はSSEと同じAG-UIイベントの形で、テストで `ag-ui-protocol` の型との一致を確認しています。進捗用の `threadId` はジョブIDです。会話の続行には `succeeded` または `incomplete` の結果の `conversationId` を使います。

同じシステム・部署で同じ `Idempotency-Key` と同じ内容を送ると、受付済みジョブのIDを返します。キーが同じで本文の意味が異なる場合は `409 IDEMPOTENCY_CONFLICT`、残存行が期限切れの場合は `409 IDEMPOTENCY_KEY_EXPIRED` です。期限後の再利用は新規ジョブになる可能性があります。受付応答が通信断で失われた場合は、有効期間内に同じキーと本文で再送してください。キーを省略したリクエストを再送すると新しいジョブになります。

## エラーと再送

呼び出しLambdaが返すエラーには `error` と `requestId` が入り、`x-request-id` ヘッダーも返ります。Gatewayが直接返すエラーは応答形式が異なることがあるので、クライアントはHTTPステータスも確認してください。

```json
{"error":"INVALID_REQUEST","requestId":"example-request"}
```

| HTTP | エラー | 対処 |
| --- | --- | --- |
| `400` | `INVALID_REQUEST` | 本文のJSON、文字コード、サイズ、項目を修正 |
| `401` | Gatewayの認証前の拒否 | キーヘッダーが欠落していないか確認 |
| `403` | Gatewayの認証拒否、または `FORBIDDEN` | キーと期限・失効、許可部署とデプロイ済み部署IDを確認 |
| `403` | `PROVIDER_NOT_ENABLED` | 対象部署で有効なプロバイダを指定するか、`provider` を省略してBedrockを使う |
| `404` | `CONVERSATION_NOT_FOUND` | 同じシステム・部署・プロバイダの会話IDか確認。有効な履歴がなければ新規開始 |
| `409` | `CONVERSATION_BUSY`、`CONVERSATION_CONFLICT` | 同じ会話への並行送信を止め、先行処理の結果を確認 |
| `429` | `MODEL_BUDGET_EXCEEDED` | 部署Runtime別または全体の月次推論費用上限。自動再送を止め、運用担当に確認 |
| `502` | `RUNTIME_INVOCATION_FAILED`、`OUTCOME_UNKNOWN`、`UPSTREAM_FAILURE`、Runtime側の `INVALID_REQUEST` | `requestId` で起動、推論、履歴保存の結果を確認 |
| `503` | `INVOCATION_PAUSED` | 受付再開後に必要なリクエストだけを手動で送信 |
| `504` | `INVOCATION_DEADLINE`、`RUNTIME_DEADLINE`、`RUNTIME_TIMEOUT` | `requestId` と時刻で、処理や保存の結果を確認 |

費用上限を有効にした環境で、モデルが使用量を返さなかった場合は `502 MODEL_USAGE_UNAVAILABLE` を返します。モデル呼び出しは発生しているため、再試行前に運用担当が `requestId` で状況を確認します。

同期・SSEでタイムアウトや通信切断が発生しても、サーバー側では処理や保存が完了している場合があります。自動再送を無効にし、LambdaとRuntimeのログで処理を照合します。Gatewayからエラーが返る前に切断された場合は、送信時刻と部署も記録してください。

会話は `systemId`・部署・プロバイダで分離されます。プロバイダを変えるときは `conversationId` を省略して新規会話を開始します。同じプロバイダ内では `responseMode` を変えて会話を続けられます。成功したターンは7日保持され、継続時には有効な直近最大6ターンを参照します。新しい会話IDは、各方式の最終成功結果から保存します。

## Pleasanterのサーバスクリプト例

`apiUrl` には `ResponseApiUrl` の値を渡します。この例はJSONを返す `sync` と `async` 用です。`departmentKey` は運用環境の保護された設定から渡します。キーやプロンプト、応答本文をログへ出力しないでください。

```javascript
function invokeDepartment(apiUrl, departmentId, departmentKey, prompt, conversationId, provider, responseMode) {
    var body = { prompt: prompt };
    if (conversationId !== undefined) {
        body.conversationId = conversationId;
    }
    if (provider !== undefined) {
        body.provider = provider;
    }
    if (responseMode !== undefined) {
        body.responseMode = responseMode;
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

同期では `200` と回答、非同期では `202` とジョブIDを確認します。Pleasanter側のHTTP待機時間とサーバスクリプトの実行上限の両方を確認してください。[Pleasanter httpClient](https://pleasanter.org/ja/manual/developers-guide/server-script/httpClient/server-script-http-client/) [Pleasanter httpClient.Post](https://pleasanter.org/ja/manual/server-script-http-client-post)

## Python例

`api_url` には `ResponseApiUrl` の値を渡します。この例は `sync` と `async` 用です。`department_key` は保護された設定から渡します。`requests` を使用し、通信例外を捕捉する側で再送は行わずに処理状況を確認します。

```python
from urllib.parse import quote

import requests


def invoke_department(api_url, department_id, department_key, prompt, conversation_id=None, *, provider=None, response_mode=None):
    payload = {"prompt": prompt}
    if conversation_id is not None:
        payload["conversationId"] = conversation_id
    if provider is not None:
        payload["provider"] = provider
    if response_mode is not None:
        payload["responseMode"] = response_mode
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
