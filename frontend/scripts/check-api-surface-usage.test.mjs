import assert from "node:assert/strict";
import test from "node:test";
import { checkSource } from "./check-api-surface-usage.mjs";
import { API_SURFACE_PATHS } from "../src/api/contracts/api-surface.generated.js";

const SAMPLE_CONTRACT_PATH = Object.keys(API_SURFACE_PATHS)[0];

test("flags direct raw string and template literals in HTTP calls", () => {
  const source = `
    import axios from "src/utils/axios";
    export async function run(id) {
      await axios.post("/accounts/omega/session-exchange/");
      await fetch(\`/tracer/omega/deployments/\${id}/observe/\`);
    }
  `;
  const violations = checkSource(source, "src/example.js");
  assert.equal(violations.length, 2);
  assert.match(violations[0], /\/accounts\/omega\/session-exchange\//);
  assert.match(violations[1], /\/tracer\/omega\/deployments\/<expr>\/observe\//);
});

test("flags const identifiers holding raw string and template literals", () => {
  const source = `
    import axios from "src/utils/axios";
    const SESSION_URL = "/accounts/omega/session-exchange/";
    export async function run(id) {
      const observeUrl = \`/tracer/omega/deployments/\${id}/observe/\`;
      await axios.post(SESSION_URL);
      await fetch(observeUrl);
    }
  `;
  const violations = checkSource(source, "src/const-bypass.js");
  assert.equal(violations.length, 2);
  assert.match(violations[0], /\/accounts\/omega\/session-exchange\//);
  assert.match(violations[1], /\/tracer\/omega\/deployments\/<expr>\/observe\//);
});

test("flags inline and const-bound [...].join('/') path builders", () => {
  const source = `
    import axios from "src/utils/axios";
    const EARLY_ACCESS_URL = ["", "accounts", "early-access", ""].join("/");
    const SEGMENTS = ["", "accounts", "omega", "session-exchange", ""];
    export async function run(id) {
      await axios.post(["", "accounts", "omega", "session-exchange", ""].join("/"));
      await fetch(EARLY_ACCESS_URL);
      await axios.get(SEGMENTS.join("/"));
      const dynamicJoined = ["", "tracer", "omega", "deployments", id, "observe", ""].join("/");
      await fetch(dynamicJoined);
    }
  `;
  const violations = checkSource(source, "src/join-bypass.js");
  assert.equal(violations.length, 4);
  assert.match(violations[0], /\/accounts\/omega\/session-exchange\//);
  assert.match(violations[1], /\/accounts\/early-access\//);
  assert.match(violations[2], /\/accounts\/omega\/session-exchange\//);
  assert.match(violations[3], /\/tracer\/omega\/deployments\/<expr>\/observe\//);
});

test("flags string concatenation, helper functions, conditionals, and request({ url })", () => {
  const source = `
    import axios from "src/utils/axios";
    const buildUrl = () => ["", "accounts", "omega", "session-exchange", ""].join("/");
    const CONCAT_URL = "/accounts/" + "early-access/";
    export async function run(flag) {
      await axios.post(buildUrl());
      await fetch(CONCAT_URL);
      await axios.request({ url: flag ? "/accounts/a/" : "/tracer/b/" });
    }
  `;
  const violations = checkSource(source, "src/indirect-bypass.js");
  assert.equal(violations.length, 4);
  assert.match(violations[0], /\/accounts\/omega\/session-exchange\//);
  assert.match(violations[1], /\/accounts\/early-access\//);
  assert.match(violations[2], /\/accounts\/a\//);
  assert.match(violations[3], /\/tracer\/b\//);
});

test("allows valid apiPath() calls directly or via const binding and ignores non-API paths", () => {
  const source = `
    import axios, { apiPath } from "src/utils/axios";
    const VALID_URL = apiPath(${JSON.stringify(SAMPLE_CONTRACT_PATH)});
    export async function run(baseUrl) {
      await axios.get(apiPath(${JSON.stringify(SAMPLE_CONTRACT_PATH)}));
      await axios.post(VALID_URL);
      await fetch("/static/logo.png");
      await fetch(["a", "b"].join("/"));
      await fetch(\`\${baseUrl}/accounts/external-base/\`);
    }
  `;
  const violations = checkSource(source, "src/valid.js");
  assert.deepEqual(violations, []);
});

test("still rejects invalid or non-static apiPath() calls", () => {
  const source = `
    import { apiPath } from "src/utils/axios";
    export function run(x) {
      apiPath("/accounts/does-not-exist-in-swagger/");
      apiPath(x);
    }
  `;
  const violations = checkSource(source, "src/invalid-apipath.js");
  assert.equal(violations.length, 2);
  assert.match(violations[0], /not in generated Swagger surface/);
  assert.match(violations[1], /must be a static path/);
});
