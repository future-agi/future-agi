import { describe, expect, it } from "vitest";
import {
  APP_STATUS,
  READINESS_STATUS,
  confirmedAppCount,
  deriveAppReadiness,
  filterApps,
} from "../catalog-model";

function makePublicApp({ id, name, serverOverrides = {} }) {
  return {
    id,
    name,
    status: "connected",
    providers: [
      {
        id: "official",
        credential: { mode: "none", kind: "none" },
      },
    ],
    servers: [
      {
        server_id: id,
        catalog_ref: `${id}/official@1.0.0`,
        provider: "official",
        credential_mode: "none",
        enabled: true,
        connected: true,
        ...serverOverrides,
      },
    ],
  };
}

describe("public no-credential catalog connector readiness (OME-1894)", () => {
  const baseInputs = {
    orgId: "org-1",
    gatewayId: "gw-1",
    viewerId: "user-1",
    catalogCurrent: true,
    switchState: "on",
    readinessReleased: true,
  };

  it("counts applied and discovered public connectors under Connected after reload", () => {
    const awsKnowledge = makePublicApp({
      id: "aws-knowledge-mcp",
      name: "AWS Knowledge",
      serverOverrides: {
        reachable: true,
        healthy: true,
        discovered: true,
        tool_count: 2,
        status: "healthy",
        last_discovered_at: "2026-12-13T12:00:00Z",
        tools: ["search_documentation", "read_documentation"],
      },
    });
    const cloudflareDocs = makePublicApp({
      id: "cloudflare-docs-mcp",
      name: "Cloudflare Docs",
      serverOverrides: {
        reachable: true,
        healthy: true,
        discovered: true,
        tool_count: 3,
        status: "healthy",
      },
    });
    // Static stored tools without live discovery/reachability proof must NOT count as Confirmed.
    const savedUnverified = makePublicApp({
      id: "unverified-public-mcp",
      name: "Unverified Public",
      serverOverrides: {
        reachable: null,
        healthy: null,
        discovered: false,
        tool_count: 0,
        status: "configured",
        tools: ["saved_include_only_tool"],
      },
    });
    const apps = [awsKnowledge, cloudflareDocs, savedUnverified];

    const readiness = new Map(
      apps.map((app) => [app.id, deriveAppReadiness(app, baseInputs)]),
    );

    expect(readiness.get("aws-knowledge-mcp").confirmed).toBe(true);
    expect(readiness.get("aws-knowledge-mcp").status).toBe(APP_STATUS.CONNECTED);
    expect(readiness.get("cloudflare-docs-mcp").confirmed).toBe(true);
    expect(readiness.get("cloudflare-docs-mcp").status).toBe(APP_STATUS.CONNECTED);

    // Saved-but-unverified public connector stays in a separate state.
    expect(readiness.get("unverified-public-mcp").confirmed).toBe(false);
    expect(readiness.get("unverified-public-mcp").status).toBe(
      READINESS_STATUS.SETUP_SAVED,
    );

    const isConfirmed = (app) => readiness.get(app.id)?.confirmed === true;
    expect(confirmedAppCount(apps, isConfirmed)).toBe(2);
    const connected = filterApps(
      apps,
      { view: "connected", search: "" },
      { confirmed: isConfirmed },
    );
    expect(connected.map((app) => app.id)).toEqual([
      "aws-knowledge-mcp",
      "cloudflare-docs-mcp",
    ]);
  });

  it("does not count a saved but unreachable public connector as confirmed", () => {
    const unreachableByFlag = makePublicApp({
      id: "unreachable-flag-mcp",
      name: "Unreachable Flag",
      serverOverrides: { reachable: false, tools: ["stale_tool"] },
    });
    const unhealthyByStatus = makePublicApp({
      id: "unhealthy-status-mcp",
      name: "Unhealthy Status",
      serverOverrides: { health: "unhealthy", tool_count: 4 },
    });
    const unavailableLive = makePublicApp({
      id: "unavailable-live-mcp",
      name: "Unavailable Live",
      serverOverrides: { tools: ["stale_tool"] },
    });

    const r1 = deriveAppReadiness(unreachableByFlag, baseInputs);
    const r2 = deriveAppReadiness(unhealthyByStatus, baseInputs);
    const r3 = deriveAppReadiness(unavailableLive, {
      ...baseInputs,
      evidenceFor: () => ({ live: { state: "unavailable" } }),
    });

    for (const r of [r1, r2, r3]) {
      expect(r.confirmed).toBe(false);
      expect(r.status).toBe(READINESS_STATUS.UNCONFIRMED);
    }
    expect(
      confirmedAppCount(
        [unreachableByFlag, unhealthyByStatus, unavailableLive],
        (app) =>
          deriveAppReadiness(app, {
            ...baseInputs,
            ...(app.id === "unavailable-live-mcp"
              ? { evidenceFor: () => ({ live: { state: "unavailable" } }) }
              : {}),
          }).confirmed,
      ),
    ).toBe(0);
  });
});
