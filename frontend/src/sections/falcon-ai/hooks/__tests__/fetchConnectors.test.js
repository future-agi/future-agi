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

  it("reads a catalog that is switched off on the deployment as complete, not as a failed source", async () => {
    mocks.endpoints.gateway.connectorCatalog = "/gateway/connector-catalog";
    mocks.get.mockImplementation((url) => {
      if (url === "/gateway/connector-catalog") {
        // What src/utils/axios rejects with for this answer of the server.
        return Promise.reject({
          status: false,
          code: "mcp_catalog_disabled",
          message: "The MCP catalogue is off on this deployment.",
          statusCode: 404,
        });
      }
      if (url === "/falcon/connectors") {
        return Promise.resolve({ data: { results: [] } });
      }
      return Promise.resolve({ data: {} });
    });

    const result = await fetchConnectors();
    expect(result.partial).toBe(false);
    expect(result.legacyFailed).toBe(false);
    expect(result.results).toEqual([]);
  });

  it("lists Gateway catalog and active org-config custom servers without calling Falcon connectors when includeLegacy=false", async () => {
    mocks.endpoints.gateway.connectorCatalog = "/gateway/connector-catalog";
    mocks.get.mockImplementation((url) => {
      if (url === "/gateway/connector-catalog") {
        return Promise.resolve({
          data: {
            results: [
              {
                id: "github",
                name: "GitHub",
                connected: true,
                servers: [{ server_id: "github-gw", connected: true }],
              },
            ],
          },
        });
      }
      if (url === "/gateway/org-config/active") {
        return Promise.resolve({
          data: {
            result: {
              mcp: {
                enabled: true,
                servers: {
                  "github-gw": { enabled: true, name: "GitHub" },
                  "internal-wiki": { enabled: true, name: "Internal Wiki" },
                  "disabled-srv": { enabled: false, name: "Disabled Server" },
                },
              },
            },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    const result = await fetchConnectors({ includeLegacy: false });
    expect(mocks.get).not.toHaveBeenCalledWith(
      "/falcon/connectors",
      expect.anything(),
    );
    expect(mocks.get).not.toHaveBeenCalledWith("/falcon/connectors");
    expect(result.partial).toBe(false);
    expect(result.results.map((c) => c.id)).toEqual([
      "github-gw",
      "internal-wiki",
    ]);
    expect(result.byId["github"]?.name).toBe("GitHub");
    expect(result.byId["github-gw"]?.name).toBe("GitHub");
    expect(result.byId["internal-wiki"]?.name).toBe("Internal Wiki");
    expect(result.byId["disabled-srv"]).toBeUndefined();
  });

  it("omits org-config custom servers when org MCP is disabled and lists a Falcon connector next to the gateway's of the same name", async () => {
    mocks.endpoints.gateway.connectorCatalog = "/gateway/connector-catalog";
    mocks.get.mockImplementation((url) => {
      if (url === "/gateway/connector-catalog") {
        return Promise.resolve({
          data: {
            results: [
              {
                id: "slack",
                name: "Slack",
                connected: true,
                servers: [{ server_id: "slack-gw", connected: true }],
              },
            ],
          },
        });
      }
      if (url === "/gateway/org-config/active") {
        return Promise.resolve({
          data: {
            result: {
              mcp: {
                enabled: false,
                servers: {
                  "disabled-org-srv": { enabled: true, name: "Should Hide" },
                },
              },
            },
          },
        });
      }
      if (url === "/falcon/connectors") {
        return Promise.resolve({
          data: {
            results: [
              { id: "saved-falcon-slack", name: "Slack", is_verified: true },
              { id: "saved-falcon-jira", name: "Jira", is_verified: true },
            ],
          },
        });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    const result = await fetchConnectors();
    expect(result.partial).toBe(false);
    // Chat uses both, so both are listed and can be told apart.
    expect(result.results.map((c) => [c.id, c.name])).toEqual([
      ["slack-gw", "Slack (AI Gateway)"],
      ["saved-falcon-slack", "Slack"],
      ["saved-falcon-jira", "Jira"],
    ]);
    expect(result.byId["saved-falcon-slack"]?.name).toBe("Slack");
    expect(result.byId["disabled-org-srv"]).toBeUndefined();
  });

  it("keeps a Falcon connector listed when a server saved in the org config has its name", async () => {
    mocks.get.mockImplementation((url) => {
      if (url === "/gateway/org-config/active") {
        return Promise.resolve({
          data: {
            result: {
              mcp: { enabled: true, servers: { linear: { enabled: true } } },
            },
          },
        });
      }
      if (url === "/falcon/connectors") {
        return Promise.resolve({
          data: { results: [{ id: "saved-falcon-linear", name: "Linear" }] },
        });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    const result = await fetchConnectors();
    expect(result.results.map((c) => [c.id, c.name])).toEqual([
      ["linear", "linear (AI Gateway)"],
      ["saved-falcon-linear", "Linear"],
    ]);
  });

  it("omits org-config custom servers when mcp.enabled is omitted (matches backend mcp.enabled === true)", async () => {
    mocks.get.mockImplementation((url) => {
      if (url === "/gateway/org-config/active") {
        return Promise.resolve({
          data: {
            result: {
              mcp: {
                servers: {
                  "implicit-srv": { enabled: true, name: "Implicit Server" },
                },
              },
            },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    const result = await fetchConnectors({ includeLegacy: false });
    expect(result.partial).toBe(false);
    expect(result.results).toEqual([]);
    expect(result.byId["implicit-srv"]).toBeUndefined();
  });

  it("leaves a licence refusal of the legacy list to a caller that asks", async () => {
    mocks.get.mockImplementation((url) => {
      if (url === "/falcon/connectors") {
        return Promise.reject(
          Object.assign(new Error("Payment required"), { statusCode: 402 }),
        );
      }
      if (url === "/gateway/org-config/active") {
        return Promise.resolve({ data: { result: { config: { mcp: {} } } } });
      }
      return Promise.reject(new Error(`Unexpected URL: ${url}`));
    });

    const result = await fetchConnectors({ quietRefusal: true });
    expect(mocks.get).toHaveBeenCalledWith("/falcon/connectors", {
      upgradeRefusalHandled: true,
    });
    expect(result.results).toEqual([]);
    expect(result.partial).toBe(true);

    // Every other caller keeps the app's refusal toast.
    mocks.get.mockClear();
    await fetchConnectors();
    expect(mocks.get).toHaveBeenCalledWith("/falcon/connectors");
  });

  it("returns empty without throwing when no connector endpoints are enabled", async () => {
    const savedOrgConfig = mocks.endpoints.gateway.orgConfig;
    mocks.endpoints.gateway.orgConfig = undefined;
    try {
      const result = await fetchConnectors({ includeLegacy: false });
      expect(mocks.get).not.toHaveBeenCalled();
      expect(result.results).toEqual([]);
      expect(result.partial).toBe(false);
      expect(result.catalogUnsupported).toBe(true);
    } finally {
      mocks.endpoints.gateway.orgConfig = savedOrgConfig;
    }
  });
});
