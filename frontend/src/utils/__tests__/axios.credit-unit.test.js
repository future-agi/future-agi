import { AxiosHeaders } from "axios";
import { expect, it } from "vitest";

import axiosInstance, { CREDIT_UNIT_HEADER, endpoints } from "../axios";

const send = (config) =>
  axiosInstance.interceptors.request.handlers
    .find((handler) => handler.fulfilled)
    .fulfilled({ headers: new AxiosHeaders(), ...config });

const unitOf = async (config) =>
  AxiosHeaders.from((await send(config)).headers).get(CREDIT_UNIT_HEADER);

const POLICY = "/simulate/api/run-policy/";
const RERUN = "/simulate/test-executions/exec-1/rerun-calls/";

it("names the credit unit with every run limit it sends", async () => {
  expect(
    await unitOf({ url: POLICY, method: "put", data: { max_run_credits: 5 } }),
  ).toBe("usd_1");
  expect(
    await unitOf({
      url: RERUN,
      method: "post",
      data: {
        rerun_type: "call_and_eval",
        unfinished_only: true,
        max_credits: 5,
      },
    }),
  ).toBe("usd_1");
});

// The bodies the Epoch serializers take (futureagi/simulate/serializers/
// agent_fix.py and evidence_import.py).
const ID = "7c0f5a3e-1b2d-4e6f-8a9b-0c1d2e3f4a5b";
const KEPT = { case_ids: [ID], surfaces: ["prompt"], budget_credits: 15 };

it.each([
  [
    "a launch from a run",
    endpoints.agentFixRuns.list(),
    {
      source_run_id: ID,
      target_scenario_keys: ["refund"],
      surfaces: ["prompt"],
      budget_credits: 15,
    },
  ],
  [
    "an extension",
    endpoints.agentFixRuns.continueRun(ID),
    { budget_credits: 25 },
  ],
  ["a launch from an issue", endpoints.agentFixIssues.run(ID), KEPT],
  [
    "a launch from imported evidence",
    `/simulate/api/harness-environments/${ID}/evidence-imports/${ID}/run-epoch/`,
    KEPT,
  ],
])("names the credit unit with the budget of %s", async (_from, url, data) => {
  expect(await unitOf({ url, method: "post", data })).toBe("usd_1");
});

it("names the credit unit with an agent's default budget", async () => {
  expect(
    await unitOf({
      url: endpoints.agentDefinitions.edit(ID),
      method: "put",
      data: { epoch_constraints: { budget_credits: 25 } },
    }),
  ).toBe("usd_1");
});

it("names the credit unit on simulation calls without a limit, and omits it elsewhere", async () => {
  expect(
    await unitOf({
      url: POLICY,
      method: "put",
      data: { max_run_credits: null },
    }),
  ).toBe("usd_1");
  expect(await unitOf({ url: POLICY, method: "get" })).toBe("usd_1");
  expect(
    await unitOf({
      url: endpoints.agentFixRuns.continueRun(ID),
      method: "post",
      data: { extra_minutes: 60 },
    }),
  ).toBe("usd_1");
  expect(
    await unitOf({ url: "/accounts/user-info/", method: "get" }),
  ).toBeFalsy();
});
