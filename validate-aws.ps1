param(
    [Parameter(Mandatory = $true)]
    [string]$Region,
    [string]$Config,
    [string]$ReadProfile = 'default',
    [string]$TemplatePath = (Join-Path $PSScriptRoot 'out/template.yaml')
)
$ErrorActionPreference = 'Stop'
$template = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($TemplatePath)
if (-not (Test-Path -LiteralPath $template -PathType Leaf)) {
    throw 'Generate out/template.yaml before validation.'
}
if ((Get-Item -LiteralPath $template).Length -gt 51200) {
    throw 'ValidateTemplate TemplateBody is limited to 51,200 bytes. Run local lint against the registry schema. An existing approved private TemplateURL is needed for remote validation.'
}
$names = @('PYTHONIOENCODING', 'PYTHONUTF8', 'AWS_CLI_FILE_ENCODING')
$previous = @{}
foreach ($name in $names) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
try {
    $env:PYTHONIOENCODING = 'utf-8'
    $env:PYTHONUTF8 = '1'
    $env:AWS_CLI_FILE_ENCODING = 'UTF-8'
    $profiles = aws configure list-profiles --no-cli-pager
    if ($LASTEXITCODE -ne 0 -or $ReadProfile -notin $profiles) { throw 'The selected profile is unavailable.' }
    foreach ($provider in @('login_session', 'sso_session', 'sso_start_url', 'credential_process', 'source_profile')) {
        $providerSetting = aws configure get $provider --profile $ReadProfile
        if ($providerSetting) { throw 'Use an already authenticated non-interactive profile.' }
    }
    $awsOptions = @('--profile', $ReadProfile, '--region', $Region, '--no-cli-pager')
    $identityJson = aws sts get-caller-identity --output json @awsOptions
    if ($LASTEXITCODE -ne 0) { throw 'Authentication failed.' }
    $identity = $identityJson | ConvertFrom-Json
    $account = $identity.Account
    $partition = $identity.Arn.Split(':')[1]

    if ($Config) {
        $settings = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $Config)) | ConvertFrom-Json
        if ($settings.region -cne $Region) { throw 'Deployment configuration and target Region differ.' }
        if ($settings.lambda.version -eq 'EXAMPLE_OBJECT_VERSION' -or $settings.runtime.version -eq 'EXAMPLE_RUNTIME_VERSION') {
            throw 'Use the deployment configuration for asset preflight.'
        }
        if ($settings.existingKeyLedgerName) {
            $ledgerName = $settings.existingKeyLedgerName
            $ledgerJson = aws dynamodb describe-table --table-name $ledgerName --query 'Table' --output json @awsOptions
            if ($LASTEXITCODE -ne 0) { throw 'Existing key ledger could not be read.' }
            $ledger = $ledgerJson | ConvertFrom-Json
            $pk = @($ledger.AttributeDefinitions | Where-Object AttributeName -CEQ 'pk')
            $expectedArn = "arn:${partition}:dynamodb:${Region}:${account}:table/${ledgerName}"
            if ($ledger.TableArn -cne $expectedArn -or $ledger.TableStatus -cne 'ACTIVE' -or
                $ledger.KeySchema.Count -ne 1 -or $ledger.KeySchema[0].AttributeName -cne 'pk' -or
                $ledger.KeySchema[0].KeyType -cne 'HASH' -or $pk.Count -ne 1 -or $pk[0].AttributeType -cne 'S' -or
                $ledger.SSEDescription.Status -cne 'ENABLED' -or $ledger.SSEDescription.SSEType -cne 'KMS') {
                throw 'Existing key ledger must be ACTIVE, local to this account and Region, with string pk as its only key and KMS encryption enabled.'
            }
            $ttlJson = aws dynamodb describe-time-to-live --table-name $ledgerName --query 'TimeToLiveDescription' --output json @awsOptions
            if ($LASTEXITCODE -ne 0) { throw 'Existing key ledger TTL could not be read.' }
            $ttl = $ttlJson | ConvertFrom-Json
            if ($ttl.TimeToLiveStatus -cne 'ENABLED' -or $ttl.AttributeName -cne 'deleteAfter') {
                throw 'Existing key ledger TTL must be enabled on deleteAfter.'
            }
        }
        $mounts = foreach ($department in $settings.departments.PSObject.Properties.Value) {
            if ($department.PSObject.Properties['s3Mounts']) { $department.s3Mounts } else { $department }
        }
        $buckets = @($settings.lambda.bucket) + @($mounts.bucket)
        foreach ($bucket in ($buckets | Sort-Object -Unique)) {
            $location = aws s3api get-bucket-location --bucket $bucket --expected-bucket-owner $account --query 'LocationConstraint' --output text @awsOptions
            if ($LASTEXITCODE -ne 0) { throw 'S3 bucket owner or location check failed.' }
            if ($location -eq 'None') { $location = 'us-east-1' }
            if ($location -cne $Region) { throw 'An S3 bucket is in a different Region.' }
        }
        $versioning = aws s3api get-bucket-versioning --bucket $settings.lambda.bucket --expected-bucket-owner $account --query 'Status' --output text @awsOptions
        if ($LASTEXITCODE -ne 0 -or $versioning -cne 'Enabled') { throw 'Distribution bucket versioning must be enabled.' }
        aws s3api head-object --bucket $settings.lambda.bucket --key $settings.lambda.key --version-id $settings.lambda.version --expected-bucket-owner $account @awsOptions | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Lambda ZIP ObjectVersion check failed.' }
        $runtimeZip = aws s3api head-object --bucket $settings.runtime.bucket --key $settings.runtime.key --version-id $settings.runtime.version --expected-bucket-owner $account --query '{VersionId:VersionId,Length:ContentLength,Encryption:ServerSideEncryption,KeyArn:SSEKMSKeyId}' --output json @awsOptions
        if ($LASTEXITCODE -ne 0) { throw 'Runtime ZIP ObjectVersion check failed.' }
        $runtimeZipInfo = $runtimeZip | ConvertFrom-Json
        if ($runtimeZipInfo.VersionId -cne $settings.runtime.version -or $runtimeZipInfo.Length -le 0) {
            throw 'Runtime ZIP must reference the expected non-empty object version.'
        }
        if ($settings.runtime.kmsKeyId) {
            $expectedKey = "arn:${partition}:kms:${Region}:${account}:key/$($settings.runtime.kmsKeyId)"
            if ($runtimeZipInfo.Encryption -cne 'aws:kms' -or $runtimeZipInfo.KeyArn -cne $expectedKey) {
                throw 'Runtime ZIP must use the configured SSE-KMS key in this account and Region.'
            }
        } elseif ($runtimeZipInfo.Encryption -cne 'AES256') {
            throw 'Set the Runtime ZIP KMS key ID for an SSE-KMS object.'
        }
        if ($settings.model -match '^(us|eu|au)\.anthropic\.') {
            $profileStatus = aws bedrock get-inference-profile --inference-profile-identifier $settings.model @awsOptions --query status --output text
            if ($LASTEXITCODE -ne 0 -or $profileStatus -ne 'ACTIVE') { throw 'Bedrock inference profile must be ACTIVE.' }
        } else {
            aws bedrock get-foundation-model --model-identifier $settings.model @awsOptions | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'Bedrock foundation model check failed.' }
        }
        foreach ($department in $settings.departments.PSObject.Properties.Value) {
            $knowledgeBases = if ($department.PSObject.Properties['knowledgeBases']) {
                $department.knowledgeBases
            } else { $department.kb }
            foreach ($kb in $knowledgeBases) {
                $status = aws bedrock-agent get-knowledge-base --knowledge-base-id $kb --query 'knowledgeBase.status' --output text @awsOptions
                if ($LASTEXITCODE -ne 0 -or $status -ne 'ACTIVE') { throw 'A departmental Knowledge Base is unavailable.' }
            }
        }
        foreach ($keyId in ($mounts.documentKeyId | Where-Object { $_ } | Sort-Object -Unique)) {
            aws kms describe-key --key-id $keyId @awsOptions | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'A departmental S3 KMS key is unavailable.' }
        }
        'Read-only asset checks passed.'
    }

    $registry = Join-Path $PSScriptRoot 'out/registry'
    [void][IO.Directory]::CreateDirectory($registry)
    $schema = aws cloudformation describe-type --type RESOURCE --type-name 'AWS::BedrockAgentCore::Runtime' --query 'Schema' --output text @awsOptions
    if ($LASTEXITCODE -ne 0) { throw 'Reading the public Runtime schema failed.' }
    $runtimeSchema = $schema | ConvertFrom-Json
    if (-not $runtimeSchema.definitions.FilesystemConfiguration.properties.S3BucketMount) {
        throw 'The regional CloudFormation registry does not have S3BucketMount.'
    }
    if (-not $runtimeSchema.definitions.AgentRuntimeArtifact.properties.CodeConfiguration -or
        -not $runtimeSchema.definitions.S3Location.properties.VersionId) {
        throw 'The regional CloudFormation registry does not have versioned Runtime CodeConfiguration.'
    }
    [IO.File]::WriteAllText((Join-Path $registry 'aws-bedrockagentcore-runtime.json'), ($schema -join [Environment]::NewLine))

    aws cloudformation validate-template --template-body "file://$template" --query '{Capabilities:Capabilities,Description:Description}' @awsOptions
    if ($LASTEXITCODE -ne 0) { throw 'CloudFormation ValidateTemplate failed.' }
} finally {
    foreach ($name in $names) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
}
