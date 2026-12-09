# 部署APIのAG-UI接続

部署APIの `responseMode=stream` は、回答テキストと実行状態をAG-UIイベントとしてSSEで返します。エンドポイント、認証、SSEの例は[部署Runtimeの呼び出しAPI](invoke-api.md)を参照してください。 [AG-UIイベント仕様](https://docs.ag-ui.com/concepts/events)

## クライアントの接続

1. 信頼された接続元から部署の呼び出しエンドポイントへPOSTします。`X-Department-Key` ヘッダーと、`prompt` および `"responseMode":"stream"` を含むJSONを送ります。assistant-uiから接続する場合は、アダプターで最新のユーザーメッセージを `prompt` に変換します。部署キーはサーバー側で管理します。
2. `200 text/event-stream` を受け取ったら、各SSEフレームの `data` をAG-UIイベントとして読み取ります。`RUN_STARTED` で実行を開始し、`TEXT_MESSAGE_START` から `TEXT_MESSAGE_END` まで、同じ `messageId` の `TEXT_MESSAGE_CONTENT.delta` を受信順に連結します。1回の実行で複数のメッセージが届く場合があります。
3. `RUN_FINISHED` で実行の正常終了を確定し、次の呼び出しではその `threadId` を `conversationId` として送ります。`RUN_FINISHED.result.incomplete` がある場合は、呼び出し上限で停止して途中経過の報告を返したため、元の依頼は完了していません。`reason` は `MODEL_CALL_LIMIT` か `TOOL_CALL_LIMIT` です。報告は会話に保存されるので、同じ `threadId` で対象を絞った続きの依頼を送れます。`RUN_ERROR` では `code` と `message` を使って失敗を処理します。ストリーム開始前の拒否はHTTPステータスとJSON、終端前の切断は結果不明として扱います。

非同期ジョブの進捗や終端を再読する場合は、ジョブ照会に `includeEvents=true` を付けます。処理済みの `eventId` を読み飛ばすと、同じ照会を繰り返してもイベントを二重に適用せずに済みます。 [非同期ジョブの契約](invoke-api.md#非同期ジョブ)

## ローカルテスト

リポジトリのルートで実行します。SSEのテストには、応答ブリッジのLambdaランタイムと同じ系列のNode.js 26を使います。Pythonの依存関係は[ビルドとローカルテスト](deployment.md#ビルドとローカルテスト)の手順で用意し、以下の `python` にはその仮想環境の実行ファイルを使います。

```sh
node --test tests/response_stream.test.cjs
python -m unittest discover -s tests
```

Node.jsの標準テストは、固定の応答を使ってUTF-8やSSEフレームの分割、メッセージの連結順、正常・異常終端を検証します。外部アダプターを使う追加テストは標準設定ではスキップされます。Pythonのテストは、ローカルHTTPでの逐次応答と履歴保存、同期JSON、非同期イベントの再読、部署・システム境界を検証します。これらのテストはAWS環境に接続せずに実行できます。
