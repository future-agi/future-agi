import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  endpoints: {
    gateway: {
      connectorCatalog: undefined,
      orgConfig: { active: "/gateway/org-config/active" },
    },
    falconAI: {
      connectors: "/falcon/connectors",
    },
  },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: mocks.endpoints,
}));

import { fetchConnectors } from "../useFalconAPI";

describe("fetchConnectors catalog resilience", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.endpoints.gateway.connectorCatalog = undefined;
  });

  it("skips undefined connectorCatalog and flags catalogUnsupported without partial failure", async () => {
    mocks.get.mockImplementation((url) => {
      if (url === "/falcon/connectors") {
        return Promise.resolve({
          data: { results: [{ id: "legacy-1", name: "Slack" }] },
        });
      }
      if (url === "/gateway/org-config/active") {
        return Promise.resolve({ data: { result: { config: { mcp: {} } } } });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    const result = await fetchConnectors();
    expect(mocks.get).not.toHaveBeenCalledWith(undefined, expect.anything());
    expect(result.catalogUnsupported).toBe(true);
    expect(result.partial).toBe(false);
    expect(result.results).toEqual([{ id: "legacy-1", name: "Slack" }]);
  });

  it("marks partial=true when a configured connector source fails", async () => {
    mocks.endpoints.gateway.connectorCatalog = "/gateway/connector-catalog";
    mocks.get.mockImplementation((url) => {
      if (url === "/gateway/connector-catalog") {
        return Promise.reject(new Error("gateway timeout"));
      }
      if (url === "/falcon/connectors") {
        return Promise.resolve({ data: { results: [] } });
      }
      return Promise.resolve({ data: {} });
    });

    const result = await fetchConnectors();
    expect(result.catalogUnsupported).toBe(false);
    expect(result.partial).toBe(true);
    expect(result.results).toEqual([]);
  });
});
