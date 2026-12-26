import { describe, expect, it, vi, beforeEach } from "vitest";
import axios from "src/utils/axios";
import {
  getGraderAgreement,
  getVerdictOverrides,
  kappaText,
  percent,
} from "../runCalibration";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

describe("runCalibration api", () => {
  beforeEach(() => vi.mocked(axios.get).mockReset());

  it("reads a run's verdict overrides from the contracted path", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { overrides: [{ id: "o1" }] },
    });
    await expect(getVerdictOverrides("run-1")).resolves.toEqual([{ id: "o1" }]);
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/test-executions/run-1/verdict-overrides/",
      { signal: undefined },
    );
  });

  it("reads per-grader agreement", async () => {
    vi.mocked(axios.get).mockResolvedValue({ data: { graders: [] } });
    await expect(getGraderAgreement("run-1")).resolves.toEqual([]);
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/test-executions/run-1/grader-agreement/",
      { signal: undefined },
    );
  });

  it("formats agreement and kappa", () => {
    expect(percent(0.704)).toBe("70%");
    expect(percent(null)).toBe("—");
    expect(kappaText(0.4)).toBe("0.40");
    expect(kappaText(null)).toBe("—");
  });
});
