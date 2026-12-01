param(
    [Parameter(Mandatory = $true)]
    [string]$Region,
    [string]$Config
)
$ErrorActionPreference = 'Stop'
$template = Join-Path $PSScriptRoot 'out/template.yaml'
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
    if ($LASTEXITCODE -ne 0 -or 'cdkdep' -notin $profiles) { throw 'cdkdep is unavailable.' }
    foreach ($provider in @('login_session', 'sso_session', 'sso_start_url', 'credential_process', 'source_profile')) {
        $providerSetting = aws configure get $provider --profile cdkdep
        if ($providerSetting) { throw 'Use an already authenticated non-interactive cdkdep profile.' }
    }
    $account = aws sts get-caller-identity --profile cdkdep --region $Region --query 'Account' --output text --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'cdkdep authentication failed.' }

    if ($Config) {
        $settings = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $Config)) | ConvertFrom-Json
        if ($settings.region -cne $Region) { throw 'Deployment configuration and target Region differ.' }
        if ($settings.lambda.version -eq 'EXAMPLE_OBJECT_VERSION') { throw 'Use the deployment configuration for asset preflight.' }
        $awsOptions = @('--profile', 'cdkdep', '--region', $Region, '--no-cli-pager')
        $buckets = @($settings.lambda.bucket) + @($settings.departments.PSObject.Properties.Value.bucket)
        foreach ($bucket in ($buckets | Sort-Object -Unique)) {
            $location = aws s3api get-bucket-location --bucket $bucket --expected-bucket-owner $account --query 'LocationConstraint' --output text @awsOptions
            if ($LASTEXITCODE -ne 0) { throw 'S3 bucket owner or location check failed.' }
            if ($location -eq 'None') { $location = 'us-east-1' }
            if ($location -cne $Region) { throw 'An S3 bucket is in a different Region.' }
        }
        aws s3api head-object --bucket $settings.lambda.bucket --key $settings.lambda.key --version-id $settings.lambda.version --expected-bucket-owner $account @awsOptions | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Lambda ZIP ObjectVersion check failed.' }
        aws ecr describe-images --registry-id $account --repository-name $settings.runtime.repository --image-ids "imageDigest=$($settings.runtime.digest)" @awsOptions | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'ECR image digest check failed.' }
        aws bedrock get-foundation-model --model-identifier $settings.model @awsOptions | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Bedrock foundation model check failed.' }
        foreach ($department in $settings.departments.PSObject.Properties) {
            $status = aws bedrock-agent get-knowledge-base --knowledge-base-id $department.Value.kb --query 'knowledgeBase.status' --output text @awsOptions
            if ($LASTEXITCODE -ne 0 -or $status -ne 'ACTIVE') { throw 'A departmental Knowledge Base is unavailable.' }
            if ($department.Value.documentKeyId) {
                aws kms describe-key --key-id $department.Value.documentKeyId @awsOptions | Out-Null
                if ($LASTEXITCODE -ne 0) { throw 'A departmental S3 KMS key is unavailable.' }
            }
        }
        'Read-only asset checks passed.'
    }

    $registry = Join-Path $PSScriptRoot 'out/registry'
    [void][IO.Directory]::CreateDirectory($registry)
    $schema = aws cloudformation describe-type --type RESOURCE --type-name 'AWS::BedrockAgentCore::Runtime' --profile cdkdep --region $Region --query 'Schema' --output text --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'Reading the public Runtime schema failed.' }
    $runtimeSchema = $schema | ConvertFrom-Json
    if (-not $runtimeSchema.definitions.FilesystemConfiguration.properties.S3BucketMount) {
        throw 'The regional CloudFormation registry does not have S3BucketMount.'
    }
    [IO.File]::WriteAllText((Join-Path $registry 'aws-bedrockagentcore-runtime.json'), ($schema -join [Environment]::NewLine))

    aws cloudformation validate-template --template-body "file://$template" --profile cdkdep --region $Region --query '{Capabilities:Capabilities,Description:Description}' --no-cli-pager
    if ($LASTEXITCODE -ne 0) { throw 'CloudFormation ValidateTemplate failed.' }
} finally {
    foreach ($name in $names) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
}
