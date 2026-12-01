# システム別キーの運用

キー管理者が、業務システムごとに `X-Department-Key` を発行し、許可する部署を管理します。スタックの作成・削除は[デプロイと運用](operations.md)、クライアントの設定は[API仕様](invoke-api.md)を参照してください。

## 発行とDynamoDB登録

1. CloudFormation出力の `KeyLedgerName` とアカウント・リージョンを照合します。既存台帳を参照する構成でもこの出力で対象を確認できます。
2. 接続元ごとに安定した `systemId`、デプロイ済みの部署IDから最小限の許可集合、有効期限を決めます。同じシステムのローテーションでは `systemId` を維持します。
3. 暗号学的乱数で16バイトの `kid` と32バイトの `secret` を別々に生成します。各値をパディングなしのBase64urlにし、`kid.secret` をクライアントキーとします。
4. `secret` の元の32バイトをSHA-256でハッシュし、下表の型で `KEY#<kid>` を登録します。DynamoDBの `PutItem` に `attribute_not_exists(pk)` を指定し、既存行の上書きを防ぎます。
5. 登録後にキーを呼び出し元の保護されたシークレット保管先へ直接渡します。DynamoDB、ソース、CLI引数、チケット、ログにはキーの生値を保存しません。キー管理用のDynamoDB権限は `KEY#` 行に絞ります。

| 属性 | DynamoDB型 | 値 |
| --- | --- | --- |
| `pk` | `S` | `KEY#<kid>` |
| `systemId` | `S` | 英数字と `_`、`-` で1～64文字。呼び出し元に割り当てた安定したID |
| `departments` | `SS` | 許可部署の文字列セット。1～10件。各IDは `[a-z][a-z0-9]{0,15}` |
| `digest` | `S` | 元の32バイトのSHA-256を小文字の16進64文字で記録 |
| `expiresAt` | `N` | 認証が失効するUTCのUnix秒 |
| `revoked` | `BOOL` | 新規発行時は `false` |

次の例は登録用スクリプトに組み込む関数です。`ddb` はキー管理権限だけを持つ設定済みのBoto3 DynamoDBクライアントです。戻り値はシークレット保管処理に直接渡します。

```python
from base64 import urlsafe_b64encode
from hashlib import sha256
from secrets import token_bytes


def issue_department_key(ddb, table_name, system_id, departments, expires_at):
    kid = urlsafe_b64encode(token_bytes(16)).rstrip(b"=").decode("ascii")
    secret_bytes = token_bytes(32)
    secret = urlsafe_b64encode(secret_bytes).rstrip(b"=").decode("ascii")
    ddb.put_item(
        TableName=table_name,
        Item={
            "pk": {"S": f"KEY#{kid}"},
            "systemId": {"S": system_id},
            "departments": {"SS": sorted(set(departments))},
            "digest": {"S": sha256(secret_bytes).hexdigest()},
            "expiresAt": {"N": str(expires_at)},
            "revoked": {"BOOL": False},
        },
        ConditionExpression="attribute_not_exists(pk)",
    )
    return kid, f"{kid}.{secret}"
```

オーソライザーは `expiresAt` を毎回判定します。台帳のTTL属性 `deleteAfter` はツール呼び出しの `NONCE#` 行に使います。`KEY#` 行の保管・棚卸しはキー管理者が担当します。

## ローテーション

1. 同じ `systemId`、必要な許可部署、新しい有効期限で別のキーを発行します。
2. 新しいキーを配布し、呼び出し元のシークレット参照を切り替えます。疎通できる環境では許可済み部署と会話継続を確認します。同じ `systemId` と部署なら既存の `conversationId` を引き継げます。
3. 切替後、旧行の `revoked` を `true` に更新します。旧キーが拒否され、新キーが使えることを確認します。

## 部署の追加・変更

新しい部署を環境設定の `departments` に追加し、[部署追加のデプロイ手順](operations.md#department-and-tool-changes)でRuntimeと資料範囲を確認します。その後、キー管理者が許可する接続元の `departments` をDynamoDBの文字列セットとして更新します。既存の許可が消えないよう、更新前の許可集合を条件にして新しい集合を保存し、競合したら最新の行を読み直します。アクセスを縮小する場合も、許可集合から対象部署を外した後に拒否を確認します。

## 失効

漏えいの疑いがある場合は、対象の `kid` と `systemId` を照合し、切替を待たずに `revoked = true` にします。DynamoDBの `UpdateItem` には行の存在と想定した `systemId` の一致を条件に含め、誤った行の更新や存在しない行の作成を防ぎます。

API Gatewayの認証結果キャッシュは無効で、オーソライザーは台帳を強整合で読みます。失効は次の認証判定から反映されます。認証済みで進行中の呼び出しはそのまま進むことがあります。監査記録には `kid`、`systemId`、操作、時刻だけを残します。

ツールの部署認可に使うKMS HMAC鍵の世代管理は、[デプロイと運用](operations.md#department-and-tool-changes)を参照してください。 [認証の実装](../app/handlers.py)
