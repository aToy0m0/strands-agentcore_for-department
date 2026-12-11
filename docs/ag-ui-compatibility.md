# 部署APIのAG-UI接続

部署APIの `responseMode=stream` は、回答テキストと実行状態をAG-UIイベントとしてSSEで返します。エンドポイント、認証、SSEの例は[部署Runtimeの呼び出しAPI](invoke-api.md)を参照してください。 [AG-UIイベント仕様](https://docs.ag-ui.com/concepts/events)

## クライアントの接続

1. 信頼された接続元から部署の呼び出しエンドポイントへPOSTします。`X-Department-Key` ヘッダーと、`prompt` および `"responseMode":"stream"` を含むJSONを送ります。assistant-uiから接続する場合は、アダプターで最新のユーザーメッセージを `prompt` に変換します。部署キーはサーバー側で管理します。
2. `200 text/event-stream` を受け取ったら、各SSEフレームの `data` をAG-UIイベントとして読み取ります。`@ag-ui/client` の `HttpAgent` を使う場合は、そのイベントの解析・型検証・順序検証に任せられます。`RUN_STARTED` で実行を開始し、`TEXT_MESSAGE_START` から `TEXT_MESSAGE_END` まで、同じ `messageId` の `TEXT_MESSAGE_CONTENT.delta` を受信順に連結します。1回の実行で複数のメッセージが届く場合があります。
3. `RUN_FINISHED` で実行の正常終了を確定し、次の呼び出しではその `threadId` を `conversationId` として送ります。`RUN_FINISHED.result.incomplete` がある場合は、呼び出し上限で停止して途中経過の報告を返したため、元の依頼は完了していません。`reason` は `MODEL_CALL_LIMIT` か `TOOL_CALL_LIMIT` です。報告は会話に保存されるので、同じ `threadId` で対象を絞った続きの依頼を送れます。`RUN_ERROR` では `code` と `message` を使って失敗を処理します。ストリーム開始前の拒否はHTTPステータスとJSON、終端前の切断は結果不明として扱います。

非同期ジョブの進捗や終端を再読する場合は、ジョブ照会に `includeEvents=true` を付けます。処理済みの `eventId` を読み飛ばすと、同じ照会を繰り返してもイベントを二重に適用せずに済みます。 [非同期ジョブの契約](invoke-api.md#非同期ジョブ)

## SDKとの対応

部署APIは、RuntimeでAG-UIイベントを生成し、REST応答ブリッジで検証してクライアントへ送ります。

| 区間 | 使うSDK | 役割 |
| --- | --- | --- |
| Runtime | `ag-ui-protocol` 1.0.0（`ag_ui.core` の型、`ag_ui.encoder.EventEncoder`） | `RUN_STARTED`、テキストメッセージ、`RUN_FINISHED`、`RUN_ERROR` を型で作り、SSEに書き出す |
| REST応答ブリッジ | `@ag-ui/client`、`@ag-ui/core`、`@ag-ui/encoder` 1.0.5 | `transformHttpEventStream` でSSEを解析し、`@ag-ui/core/schemas` の `EventSchemas` で型を、`verifyEvents` で実行順序を検証して、`EventEncoder` で書き出す |
| クライアント | `@ag-ui/client` の `HttpAgent`、`@assistant-ui/react-ag-ui` | 回答テキストと実行の終端を受信する。このAPIが送るイベントは `@ag-ui/client` 0.0.57 と `@assistant-ui/react-ag-ui` 0.0.49 の組み合わせでも確認済み |

[AG-UI 1.0 の変更履歴](https://github.com/ag-ui-protocol/ag-ui/releases/tag/release%2F2026-09-17) · [TypeScript SDK 1.0.5 の変更履歴](https://github.com/ag-ui-protocol/ag-ui/releases/tag/release%2F2026-11-17)

ブリッジはSDKの検証に加え、部署APIの公開範囲を確認します。通す種類は `RUN_STARTED`、`TEXT_MESSAGE_START`／`CONTENT`／`END`、`RUN_FINISHED`、`RUN_ERROR` だけで、各イベントのフィールドもこの部署APIで使うものに限ります。`threadId`・`runId` が認可済みの実行と一致すること、`messageId` が `<runId>:<連番>` であること、`RUN_FINISHED.result` が省略か `incomplete.reason` だけであること、`RUN_ERROR.code` が既知のコードであることも確認します。ツール、推論、状態、`CUSTOM`、`RAW` のイベントは公開しません。

## ローカルテスト

リポジトリのルートで実行します。SSEのテストには、応答ブリッジのLambdaランタイムと同じ系列のNode.js 26を使います。`npm ci` でAG-UIのSDKとesbuildを入れます。Pythonの依存関係は[ビルドとローカルテスト](deployment.md#ビルドとローカルテスト)の手順で用意し、以下の `python` にはその仮想環境の実行ファイルを使います。

```sh
npm ci
node --test tests/response_stream.test.cjs
python -m unittest discover -s tests
```

Node.jsのテストは、Lambda ZIPに入れるesbuildのバンドルを固定の応答で動かします。UTF-8やSSEフレームの分割、メッセージの連結順、正常・異常終端、公開範囲の確認、失敗の種類ごとのログを検証します。`@ag-ui/client` の `HttpAgent` がブリッジの出力から回答と終端を読み取れることも確認します。

上記のクライアント構成でも確認する場合は、依存関係をインストール済みのクライアントのルートを `AG_UI_REFERENCE_PATH` に指定します。参照テストは、クライアントの `node_modules` にある `@ag-ui/client` の `HttpAgent` と、`@assistant-ui/react-ag-ui` の `AgUiThreadController` を使います。指定しない場合、この2件はスキップされます。`HttpAgent` では `onRunErrorEvent` で終端とエラーコードを確かめます。`AgUiThreadController` では、回答の表示と完了・未完了の状態を検証します。`messageId` ごとに別のアシスタントメッセージにする既定の扱いと、1回の実行の回答を1つにまとめる `joinStrategy: "concat-content"` の両方を確かめます。

```sh
AG_UI_REFERENCE_PATH="path/to/reference-client" node --test tests/response_stream.test.cjs
```

Pythonのテストは、ローカルHTTPでの逐次応答と履歴保存、Runtimeが出すイベントと非同期ジョブの再読イベントが `ag-ui-protocol` の型に合うこと、同期JSON、部署・システム境界を検証します。これらのテストはAWS環境に接続せずに実行できます。
