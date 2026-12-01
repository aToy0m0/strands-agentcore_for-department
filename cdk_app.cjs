const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { App, BootstraplessSynthesizer, Stack } = require("aws-cdk-lib");
const { CfnInclude } = require("aws-cdk-lib/cloudformation-include");

const output = join(__dirname, "out");
const deployment = JSON.parse(readFileSync(join(output, "deployment.json"), "utf8"));
const app = new App({ analyticsReporting: false });
const stack = new Stack(app, deployment.project, {
  env: { region: deployment.region },
  synthesizer: new BootstraplessSynthesizer(),
});
new CfnInclude(stack, "Department", {
  templateFile: join(output, "template.yaml"),
  preserveLogicalIds: true,
});
app.synth();
