const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { App, BootstraplessSynthesizer, DefaultStackSynthesizer, Stack } = require("aws-cdk-lib");
const { CfnInclude } = require("aws-cdk-lib/cloudformation-include");

const output = join(__dirname, "out");
const deployment = JSON.parse(readFileSync(join(output, "deployment.json"), "utf8"));
const app = new App({ analyticsReporting: false });
const bucket = app.node.tryGetContext("bootstrapFileBucket");
const prefix = app.node.tryGetContext("bootstrapFilePrefix");
const account = process.env.CDK_DEFAULT_ACCOUNT;
const useBootstrap = bucket !== undefined || prefix !== undefined;
if (useBootstrap && (typeof bucket !== "string" || !bucket || typeof prefix !== "string" ||
    !prefix.endsWith("/") || !/^\d{12}$/.test(account ?? ""))) {
  throw new Error("CDK bootstrap mode requires a file bucket, a prefix ending in / and a resolved account.");
}
const stack = new Stack(app, deployment.project, {
  env: { region: deployment.region, ...(useBootstrap && { account }) },
  synthesizer: useBootstrap ? new DefaultStackSynthesizer({
    fileAssetsBucketName: bucket,
    bucketPrefix: prefix,
    generateBootstrapVersionRule: false,
  }) : new BootstraplessSynthesizer(),
});
new CfnInclude(stack, "Department", {
  templateFile: join(output, "template.yaml"),
  preserveLogicalIds: true,
});
app.synth();
