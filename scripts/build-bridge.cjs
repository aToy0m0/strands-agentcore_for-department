"use strict";

// Bundle the response bridge with its AG-UI SDK dependencies into one CommonJS file.
// The AWS SDK for JavaScript v3 stays external: the Node.js Lambda runtime provides it.
const { buildSync } = require("esbuild");
const { join } = require("node:path");

const ROOT = join(__dirname, "..");
const OUTFILE = join(ROOT, "out", "bridge", "response_stream.js");

function buildBridge() {
  buildSync({
    entryPoints: [join(ROOT, "response_stream.js")],
    outfile: OUTFILE,
    bundle: true,
    platform: "node",
    target: "node26",
    format: "cjs",
    external: ["@aws-sdk/*"],
    legalComments: "none",
    sourcemap: false,
    minify: false,
    logLevel: "warning",
  });
  return OUTFILE;
}

module.exports = { buildBridge, OUTFILE };

if (require.main === module) console.log(buildBridge());
