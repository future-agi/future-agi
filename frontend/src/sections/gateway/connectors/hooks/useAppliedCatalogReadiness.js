import { useCallback, useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { isSignInCredential } from "../catalog-model";

const VALID_FOR = 60_000;
const NONE = [];
const key = (orgId, gatewayId) => [
  "connector-applied-catalog-adds",
  orgId,
  gatewayId,
];

// Store only metadata from the affirmative, authorized add response, never
// the request body or the credential. The receipt must still match current
// catalog and gateway-config reads before it says anything about readiness.
export function recordAppliedCatalogAdd(
  client,
  { orgId, gatewayId, appId, providerId },
  result,
) {
  if (
    !orgId ||
    !gatewayId ||
    result?.gateway_synced !== true ||
    result?.mcp_enabled !== true ||
    !Number.isInteger(result.version) ||
    result.app !== appId ||
    result.provider !== providerId ||
    !result.server_id ||
    !result.catalog_ref ||
    !result.credential ||
    isSignInCredential(result.credential)
  )
    return;
  const method =
    result.credential.mode === "none"
      ? "no_key"
      : result.credential.mode === "shared"
        ? "key"
        : null;
  if (!method) return;
  const receipt = {
    state: "applied",
    orgId,
    gatewayId,
    appId,
    providerId,
    serverId: result.server_id,
    catalogRef: result.catalog_ref,
    method,
    setupRevision: result.version,
    validUntil: Date.now() + VALID_FOR,
  };
  client.setQueryData(key(orgId, gatewayId), (previous = NONE) => [
    ...previous.filter(
      (item) =>
        item.validUntil > Date.now() && item.serverId !== receipt.serverId,
    ),
    receipt,
  ]);
}

export function useAppliedCatalogReadiness(orgId, gatewayId, version) {
  const { data: receipts = NONE } = useQuery({
    queryKey: key(orgId, gatewayId),
    enabled: false,
    queryFn: () => NONE,
    gcTime: VALID_FOR,
  });
  const [clock, setClock] = useState(Date.now);
  const now = Math.max(clock, Date.now());
  const deadline = receipts.reduce(
    (first, entry) =>
      entry.validUntil > now ? Math.min(first, entry.validUntil) : first,
    Infinity,
  );
  useEffect(() => {
    if (!Number.isFinite(deadline)) return undefined;
    const timer = setTimeout(
      () => setClock(Date.now()),
      Math.max(0, deadline - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [deadline]);
  return useCallback(
    (app, server) => {
      const nowForRead = Math.max(clock, Date.now());
      const receipt = receipts.find(
        (entry) =>
          entry.appId === app.id &&
          entry.serverId === server.server_id &&
          entry.catalogRef === server.catalog_ref &&
          entry.setupRevision === version &&
          entry.validUntil > nowForRead,
      );
      return receipt
        ? { scope: { setupRevision: version }, applied: receipt }
        : {};
    },
    [clock, receipts, version],
  );
}
