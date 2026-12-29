const HEALTHY_GATEWAY_STATES = new Set(["healthy", "connected"]);

function unwrapList(payload) {
  if (Array.isArray(payload)) return payload;
  if (Array.isArray(payload?.result)) return payload.result;
  if (Array.isArray(payload?.results)) return payload.results;
  if (Array.isArray(payload?.result?.results)) return payload.result.results;
  return [];
}

export function deriveCoreHealth(query) {
  if (query.isPending || query.isLoading) {
    return { state: "checking", detail: "Checking core API availability…" };
  }
  if (query.isError) {
    return {
      state: "unavailable",
      detail: "Core API health endpoint did not respond.",
    };
  }
  return { state: "healthy", detail: "API server is responding normally." };
}

export function deriveAuthHealth(query) {
  if (query.isPending || query.isLoading) {
    return {
      state: "checking",
      detail: "Checking database, cache, and token signing…",
    };
  }
  if (query.isError) {
    return {
      state: "unavailable",
      detail:
        "Sign-in dependencies (database, cache, or token crypto) are unavailable.",
    };
  }
  return {
    state: "healthy",
    detail: "Database, cache, and token signing checks passed.",
  };
}

export function deriveClickHouseHealth(query) {
  if (query.isPending || query.isLoading) {
    return { state: "checking", detail: "Checking analytics store status…" };
  }
  if (query.isError) {
    return {
      state: "unavailable",
      detail: "Analytics store health check could not be completed.",
    };
  }
  const status = String(
    query.data?.status || query.data?.result?.status || "",
  ).toLowerCase();
  if (status === "disabled") {
    return {
      state: "disabled",
      detail: "ClickHouse analytics backend is not enabled on this deployment.",
    };
  }
  if (status === "healthy") {
    return {
      state: "healthy",
      detail: "Analytics store is connected and healthy.",
    };
  }
  if (status === "degraded") {
    return {
      state: "degraded",
      detail:
        "Analytics store is reachable but reporting degraded replication health.",
    };
  }
  if (status === "unhealthy") {
    return {
      state: "unavailable",
      detail: "Analytics store reported unhealthy connectivity.",
    };
  }
  return {
    state: "unknown",
    detail: "Analytics store status was not reported.",
  };
}

export function deriveGatewayHealth(query) {
  if (query.isPending || query.isLoading) {
    return { state: "checking", detail: "Checking AI Gateway reachability…" };
  }
  if (query.isError) {
    return {
      state: "unavailable",
      detail: "Could not read AI Gateway status.",
    };
  }
  const gateways = unwrapList(query.data);
  if (gateways.length === 0) {
    return {
      state: "disabled",
      detail: "No AI Gateway instance is registered for this organization.",
    };
  }
  const healthyCount = gateways.filter((gw) =>
    HEALTHY_GATEWAY_STATES.has(String(gw?.status || "").toLowerCase()),
  ).length;
  if (healthyCount === gateways.length) {
    return {
      state: "healthy",
      detail: `${healthyCount} of ${gateways.length} gateway ${gateways.length === 1 ? "node" : "nodes"} reachable.`,
    };
  }
  if (healthyCount > 0) {
    return {
      state: "degraded",
      detail: `${healthyCount} of ${gateways.length} gateway nodes reachable.`,
    };
  }
  return {
    state: "unavailable",
    detail: `Gateway reported status: ${gateways[0]?.status || "unreachable"}.`,
  };
}

export function summarizeOverallState(states) {
  if (states.some((s) => s === "unavailable")) return "unavailable";
  if (states.some((s) => s === "degraded")) return "degraded";
  if (states.some((s) => s === "checking")) return "checking";
  if (states.some((s) => s === "healthy")) return "healthy";
  return "unknown";
}
