import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ linked: {}, runner: vi.fn() }));
vi.mock("src/api/simulate-environments/evidenceReview", () => ({
  useLinkedEnvironments: () => h.linked,
}));
vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: (options) => h.runner(options),
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));

import { useSimulateReady } from "../useLoopSteps";

const ready = () => renderHook(() => useSimulateReady("p1")).result.current;
const ENV = { id: "e1", status: "completed", sourceKind: "github" };

beforeEach(() => {
  h.linked = { isSuccess: true, data: [ENV] };
  h.runner.mockReset().mockReturnValue({ data: { hostedRunnerReady: true } });
});

describe("whether Simulate fix is offered", () => {
  it("is where an environment takes the cases and can be run", () => {
    expect(ready()).toBe(true);
    h.linked = { isSuccess: true, data: [{ ...ENV, status: "building" }] };
    expect(ready()).toBe(false);
  });

  it("is not where this installation runs none: the whole plan is", () => {
    h.runner.mockReturnValue({ data: { hostedRunnerReady: false } });
    expect(ready()).toBe(false);
  });

  it("does not ask for a project without an environment", () => {
    h.linked = { isSuccess: true, data: [] };
    expect(ready()).toBe(false);
    expect(h.runner).toHaveBeenCalledWith({ enabled: false });
  });
});
