import { describe, expect, it } from "vitest";
import { checkSourceForViolations } from "../../../../scripts/check-api-surface-usage.mjs";

describe("check-api-surface-usage checker", () => {
  it("flags raw const identifiers passed to HTTP clients", () => {
    const source = `
      import axios from "src/utils/axios";
      export const SESSION_EXCHANGE_PATH = "/accounts/omega/session-exchange/";
      export const exchange = () => axios.post(SESSION_EXCHANGE_PATH, { audience: "omega" });
    `;
    const violations = checkSourceForViolations(source, "fixture/const-bypass.js");
    expect(violations).toEqual([
      "fixture/const-bypass.js:4: /accounts/omega/session-exchange/",
    ]);
  });

  it("flags const-prefixed template literals and local route helpers (observeClient pattern)", () => {
    const source = `
      const OBSERVE_DEPLOYMENTS_ROOT = "/tracer/omega/deployments";
      const observeRoutes = Object.freeze({
        ensure: (id) => \`\${OBSERVE_DEPLOYMENTS_ROOT}/\${encodeURIComponent(String(id))}/observe/\`,
      });
      export async function ensure(http, id) {
        return http.post(observeRoutes.ensure(id), { name: "demo" });
      }
    `;
    const violations = checkSourceForViolations(source, "fixture/observe-bypass.js");
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain("/tracer/omega/deployments/");
  });

  it("flags array .join('/') path-splitting tricks", () => {
    const source = `
      import axios from "src/utils/axios";
      const EARLY_ACCESS_PATH = ["", "omega-rollout", "early-access", ""].join("/");
      export const load = () => axios.get(EARLY_ACCESS_PATH);
    `;
    const violations = checkSourceForViolations(source, "fixture/join-bypass.js");
    expect(violations).toEqual([
      "fixture/join-bypass.js:4: /omega-rollout/early-access/",
    ]);
  });

  it("flags unregistered uncontractedApiPath calls", () => {
    const source = `
      import axios from "src/utils/axios";
      import { uncontractedApiPath } from "src/api/contracts/api-surface";
      export const bad = () => axios.get(uncontractedApiPath("/model-hub/unregistered/"));
    `;
    const violations = checkSourceForViolations(source, "fixture/unregistered.js");
    expect(violations).toHaveLength(1);
    expect(violations[0]).toContain("not registered in api-contract-exceptions.js");
  });

  it("allows registered uncontractedApiPath constants and contracted apiPath route helpers", () => {
    const source = `
      import axios from "src/utils/axios";
      import { apiPath, uncontractedApiPath } from "src/api/contracts/api-surface";
      const SESSION_EXCHANGE_PATH = uncontractedApiPath("/accounts/omega/session-exchange/");
      const observeRoutes = Object.freeze({
        ensure: (deploymentId) =>
          apiPath("/tracer/omega/deployments/{deployment_id}/observe/", {
            deployment_id: deploymentId,
          }),
      });
      export const run = (id) => [
        axios.post(SESSION_EXCHANGE_PATH, {}),
        axios.post(observeRoutes.ensure(id), {}),
      ];
    `;
    expect(checkSourceForViolations(source, "fixture/valid.js")).toEqual([]);
  });
});
