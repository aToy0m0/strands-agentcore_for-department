# Amazon BedrockでClaude 5.5を有効にする

Haiku 5.5、Sonnet 5.5、Opus 5.5をこのリポジトリからAmazon Bedrock経由で使うために、CDKデプロイ前に対象AWSアカウントで利用状態を確認します。商用リージョンでは、対象モデルへの初回推論でBedrockが契約手続きを自動で開始する場合があります。この手順では配備前に状態を確認し、事前に契約する必要がある場合に管理者が条件を確認して手動で有効にします。 [AWSのモデルアクセス手順](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html)

## 1. 配置先で利用状態を確認する

PowerShell 7とAWS CLI v2を使います。`config.json` の `region` と `model` は、このリポジトリの生成器が受け付ける[モデル設定表](deployment-config.md#推論モデルとプロバイダを設定する)から選びます。この `model` が使われるのは、部署APIで `provider` を省略するか `bedrock` を指定した場合です。契約・利用可否の照会には `anthropic.claude-sonnet-5-5` のような基盤モデルIDを、推論プロファイルの照会と推論には `us.anthropic.claude-sonnet-5-5` のような地理別推論プロファイルIDを使います。

```powershell
$readProfile = '<ReadOnly用プロファイル名>'
$cfg = Get-Content -Raw -Encoding UTF8 ./config.json | ConvertFrom-Json
$region = $cfg.region
$profileId = $cfg.model
if ($profileId -cnotmatch '^(us|eu|au)\.anthropic\.claude-(haiku|sonnet|opus)-5-5$') {
    throw 'config.json の model に対応するClaude 5.5推論プロファイルIDを指定してください。'
}
$modelId = ($profileId -split '\.', 2)[1]

aws sts get-caller-identity --profile $readProfile --region $region --no-cli-pager
if ($LASTEXITCODE -ne 0) { throw '読み取り用プロファイルの認証を確認できませんでした。' }
aws bedrock get-foundation-model-availability --model-id $modelId --region $region --profile $readProfile --output json --no-cli-pager
if ($LASTEXITCODE -ne 0) { throw '基盤モデルの利用可否を確認できませんでした。' }
aws bedrock get-inference-profile --inference-profile-identifier $profileId --region $region --profile $readProfile --query '{status:status,models:models[].modelArn}' --output json --no-cli-pager
if ($LASTEXITCODE -ne 0) { throw '推論プロファイルを確認できませんでした。' }
```

対象AWSアカウントと各コマンドの成功を確認してから、次の判定へ進みます。

| 確認項目 | 判定 |
| --- | --- |
| `agreementAvailability.status` | `AVAILABLE` なら契約成立。`NOT_AVAILABLE` なら管理者が契約を確認。`PENDING` なら再申請せず時間をおいて再照会し、`ERROR` なら `errorMessage` を確認 |
| `entitlementAvailability` と `regionAvailability` | 両方が `AVAILABLE`。利用資格が不足していればMarketplaceの利用条件と支払い設定を、リージョンが未対応ならモデル設定表を確認 |
| `authorizationStatus` | `AUTHORIZED` を確認。照会に使った認証主体での結果なので、Runtimeの実行権限は配備後に別途確認 |
| 推論プロファイル | `ACTIVE` を確認し、`models[].modelArn` のモデルIDと全推論先をモデル設定表に照合 |

推論プロファイルが `ACTIVE` でも契約欄は `NOT_AVAILABLE` の場合があります。 [利用可否のCLI仕様](https://docs.aws.amazon.com/cli/latest/reference/bedrock/get-foundation-model-availability.html) · [推論プロファイルのCLI仕様](https://docs.aws.amazon.com/cli/latest/reference/bedrock/get-inference-profile.html)

## 2. 必要な場合だけ契約を作成する

配備前の契約が必要で、`agreementAvailability.status` が `NOT_AVAILABLE` の場合に進みます。契約作成や初回推論は、適用されるEULAや課金条件への同意を伴います。対象アカウントで同意権限を持つ管理者が、Bedrockの契約操作と必要なAWS Marketplace権限を備えたプロファイルで実行します。この手順で扱うClaude 5.5の3モデルはAnthropic初回用途フォームの対象外です。 [AWS Marketplace権限と利用条件](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html)

上のブロックと同じPowerShellで、管理者プロファイルが対象アカウントを指すことを先に確認します。`admin` はプロファイル名の例です。契約候補の料金、利用条件、オファーIDを確認します。

```powershell
$agreementProfile = 'admin'
aws sts get-caller-identity --profile $agreementProfile --region $region --no-cli-pager
if ($LASTEXITCODE -ne 0) { throw '管理者プロファイルの認証を確認できませんでした。' }
$offerJson = aws bedrock list-foundation-model-agreement-offers --model-id $modelId --offer-type ALL --region $region --profile $agreementProfile --output json --no-cli-pager
if ($LASTEXITCODE -ne 0) { throw '契約候補を取得できませんでした。' }
$offers = ($offerJson | ConvertFrom-Json).offers
$offers | Select-Object offerId, @{Name='terms';Expression={$_.termDetails}} | ConvertTo-Json -Depth 12
```

オファートークンや期限付きの条件確認URLは手元だけで扱います。条件を承認したオファーIDを指定します。候補が取得できない場合は、対象アカウントの利用資格、管理者の権限、モデル提供条件を確認します。 [契約候補のCLI仕様](https://docs.aws.amazon.com/cli/latest/reference/bedrock/list-foundation-model-agreement-offers.html) · [契約作成のCLI仕様](https://docs.aws.amazon.com/cli/latest/reference/bedrock/create-foundation-model-agreement.html)

```powershell
$offerId = '<承認したオファーID>'
$selected = @($offers | Where-Object { $_.offerId -ceq $offerId })
if ($selected.Count -ne 1 -or -not $selected[0].offerToken) {
    throw '承認したオファーを一意に特定できませんでした。'
}
aws bedrock create-foundation-model-agreement --model-id $modelId --offer-token $selected[0].offerToken --region $region --profile $agreementProfile --no-cli-pager
if ($LASTEXITCODE -ne 0) { throw '契約作成が失敗しました。状態を照会してから再実行を判断してください。' }
```

## 3. 契約成立後にCDKで反映する

手順1を再実行し、契約が `AVAILABLE` で推論プロファイルが `ACTIVE` であることを確認します。[CDKデプロイ手順](deployment.md)に進み、配備後は[運用手順](operations.md)に沿って部署APIから合成データを使った推論を確認します。管理者権限での利用可否の照会と、Runtimeの実行ロールによる推論は別々に検証します。
