// Step 30 (INT12 r3): the Ask AI gate said "Jev isn't available in this
// workspace yet", naming an internal model to users. It now says Ask AI.
import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const capability = { allowed: true, isLoading: false };
const keys = { data: [], isLoading: false };
const deployment = { isCloud: true, isSuccess: true, isLoading: false };

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: { project: {}, develop: { eval: {}, apiKey: {} } },
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { JEV_MODELS: "jev_models" },
  useFeatureAllowed: () => capability,
}));
vi.mock("src/api/model/api-keys", () => ({
  useApiKeysStatus: () => keys,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => deployment,
}));

import { useJevAvailability } from "../useJevAvailability";

describe("Ask AI availability wording", () => {
  it("names Ask AI, not an internal model, when the workspace lacks it", () => {
    capability.allowed = false;
    const { result } = renderHook(() => useJevAvailability());
    expect(result.current.available).toBe(false);
    expect(result.current.reason).toMatch(/^Ask AI isn't available/);
    expect(result.current.reason).not.toMatch(/\bJev\b/);
  });
});
