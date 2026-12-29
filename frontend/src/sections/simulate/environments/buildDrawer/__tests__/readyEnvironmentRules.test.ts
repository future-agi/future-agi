import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  type FitReading,
  adaptStepsOf,
  fitBlockOf,
  runRulesOf,
} from "../starts/readyEnvironment/agentFitRules";
import {
  buildAdaptationRequest,
  buildCustomizationRequest,
} from "../starts/readyEnvironment/readyWorldRequests";
import type {
  AgentFit,
  ReadyWorld,
  ToolPairing,
} from "../starts/readyEnvironment/readyWorld.types";
import { useStartKeys } from "../starts/readyEnvironment/useStartKeys";

const FIT: AgentFit = {
  rows: [
    { world: "get_order", agent: "order_details" },
    { world: "refund", agent: null },
  ],
  agent_tools: [{ name: "order_details" }],
  total: 5,
  unmeasured: ["a", "b", "c"],
};
const READ: FitReading = {
  version: { id: "version-1" },
  versionLoading: false,
  versionsError: null,
  notReady: null,
  fit: FIT,
  counted: true,
  reading: false,
  running: false,
  fitError: null,
  progress: null,
};
const WORLD: ReadyWorld = {
  id: "release-1",
  name: "Retail",
  digest: "sha256:ab",
  releaseName: "retail",
  scenarioCount: 5,
  records: {},
  toolList: [],
  rules: [],
  apps: [],
  exampleRequests: [],
  suite: { id: "suite-1", name: "retail_base", scenario_count: 5 },
};
const BENCHMARK: ReadyWorld = {
  ...WORLD,
  versionNumber: 2,
  benchmarkRelease: { isLocked: true, benchmarkName: "Tau" },
};

describe("what stands between a picked agent and starting", () => {
  it("is nothing once its fit is read", () => {
    expect(fitBlockOf(READ)).toBeNull();
  });

  it("is the version before anything about the fit", () => {
    const failedFit = { ...READ, fitError: { detail: "No fit." } };
    expect(fitBlockOf({ ...failedFit, version: null })).toEqual({
      kind: "text",
      text: "This agent has no version to use yet",
    });
    expect(fitBlockOf({ ...failedFit, notReady: "v1 failed." })).toEqual({
      kind: "text",
      text: "v1 failed.",
    });
    expect(fitBlockOf(failedFit)).toEqual({
      kind: "error",
      message: "No fit.",
    });
  });

  it("names the step that failed when the versions can't be read", () => {
    const unread = {
      ...READ,
      version: null,
      fit: null,
      versionsError: { detail: "Down." },
    };
    expect(fitBlockOf(unread)).toEqual({ kind: "adapting" });
    expect(adaptStepsOf(unread)[0]).toMatchObject({
      state: "failed",
      detail: "Couldn't read the agent's versions: Down.",
    });
  });
});

describe("the Run button", () => {
  const check = {
    fit: FIT,
    counted: true,
    lockedBenchmark: false,
    chatEndpoint: false,
  };

  it("runs the cases that count and says when they are few", () => {
    expect(runRulesOf(check)).toEqual({
      noAgentTools: false,
      cannotRun: false,
      runTip: "Only 2 of 5 cases can be measured.",
      runLabel: "Run the 2 measurable cases",
    });
  });

  it("is off when nothing counts or the pairing needs a review", () => {
    const none = { ...FIT, unmeasured: ["a", "b", "c", "d", "e"] };
    const review = { ...FIT, requires_mapping_review: true };
    expect(runRulesOf({ ...check, fit: none }).cannotRun).toBe(true);
    expect(runRulesOf({ ...check, fit: review }).cannotRun).toBe(true);
    expect(
      runRulesOf({ ...check, fit: review, lockedBenchmark: true }),
    ).toMatchObject({ cannotRun: false, runLabel: "Connect and run" });
  });

  it("needs tools to pair, except for benchmarks and chat endpoints", () => {
    const fit = { ...FIT, agent_tools: [] };
    expect(runRulesOf({ ...check, fit }).noAgentTools).toBe(true);
    expect(runRulesOf({ ...check, fit, counted: false }).noAgentTools).toBe(
      false,
    );
    expect(runRulesOf({ ...check, fit, chatEndpoint: true }).noAgentTools).toBe(
      false,
    );
  });
});

describe("what is sent", () => {
  it("adapts with the shown pairing under the benchmark's own name", () => {
    expect(
      buildAdaptationRequest({
        world: BENCHMARK,
        suiteId: "suite-1",
        agentVersionId: "version-1",
        agentName: "ShopMate",
        rows: FIT.rows,
        mode: "run",
        idempotencyKey: "key-1",
      }),
    ).toEqual({
      suite_id: "suite-1",
      agent_version_id: "version-1",
      name: "Tau v2 · ShopMate",
      idempotency_key: "key-1",
      pairing: { get_order: "order_details", refund: null },
      mode: "run",
    });
  });

  it("copies with sources only when some are attached", () => {
    expect(buildCustomizationRequest(WORLD, "Refunds need a manager")).toEqual({
      suite_id: "suite-1",
      name: "Retail copy",
      change: "Refunds need a manager",
    });
    expect(
      buildCustomizationRequest(WORLD, "", { document_ids: ["d"] }),
    ).toEqual({
      suite_id: "suite-1",
      name: "Retail copy",
      change: "",
      source_selection: { document_ids: ["d"] },
    });
  });
});

describe("the key a start is sent with", () => {
  it("stays for the same choice and changes with it or on request", () => {
    const pairing: ToolPairing = { get_order: "order_details" };
    const { result, rerender } = renderHook(
      ({ suiteId }) => useStartKeys("version-1", suiteId, pairing),
      { initialProps: { suiteId: "suite-1" } },
    );
    const first = result.current.keys;
    expect(first.run).not.toBe(first.review);

    rerender({ suiteId: "suite-1" });
    expect(result.current.keys).toEqual(first);

    rerender({ suiteId: "suite-2" });
    const second = result.current.keys;
    expect(second.run).not.toBe(first.run);

    act(() => result.current.renewKeys());
    expect(result.current.keys.run).not.toBe(second.run);
  });
});
