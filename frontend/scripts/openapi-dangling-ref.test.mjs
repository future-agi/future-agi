import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../..");

test("generate-openapi-contract.mjs fails when swagger.json contains a dangling #/definitions/ $ref", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "openapi-dangling-ref-"));
  try {
    const fakeSwagger = {
      swagger: "2.0",
      paths: {
        "/model-hub/demo/": {
          get: {
            operationId: "demo_list",
            responses: {
              200: {
                description: "ok",
                schema: { $ref: "#/definitions/MissingDefinition" },
              },
            },
          },
        },
      },
      definitions: {},
    };

    const fakeRepo = path.join(tmpDir, "repo");
    fs.mkdirSync(path.join(fakeRepo, "api_contracts/openapi"), { recursive: true });
    fs.mkdirSync(path.join(fakeRepo, "frontend/scripts"), { recursive: true });
    fs.mkdirSync(path.join(fakeRepo, "frontend/src/api/contracts"), { recursive: true });
    fs.symlinkSync(
      path.join(repoRoot, "frontend/node_modules"),
      path.join(fakeRepo, "frontend/node_modules"),
    );
    fs.writeFileSync(
      path.join(fakeRepo, "api_contracts/openapi/swagger.json"),
      JSON.stringify(fakeSwagger),
    );
    fs.copyFileSync(
      path.join(repoRoot, "frontend/scripts/generate-openapi-contract.mjs"),
      path.join(fakeRepo, "frontend/scripts/generate-openapi-contract.mjs"),
    );

    let failed = false;
    let stderr = "";
    try {
      execFileSync(
        process.execPath,
        [
          path.join(fakeRepo, "frontend/scripts/generate-openapi-contract.mjs"),
          "--check",
        ],
        { cwd: path.join(fakeRepo, "frontend"), encoding: "utf8", stdio: "pipe" },
      );
    } catch (err) {
      failed = true;
      stderr = String(err.stderr || err.message || "");
    }

    assert.equal(failed, true, "expected generator to fail on dangling $ref");
    assert.match(stderr, /dangling #\/definitions\/ reference/i);
    assert.match(stderr, /MissingDefinition/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
