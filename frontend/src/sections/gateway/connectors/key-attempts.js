import { useCallback, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";

export const KEY_SAVED_UNCHECKED =
  "The key was saved. The gateway has not confirmed the connection yet.";

export function keyAttemptScope({
  orgId,
  gatewayId,
  appId,
  providerId,
  serverId,
  catalogRef,
}) {
  return JSON.stringify([
    orgId,
    gatewayId,
    appId,
    providerId,
    serverId,
    catalogRef,
  ]);
}

// Pending and unresolved outcomes survive a drawer remount but not the
// session. Entries contain only scope and outcome, never a key or error.
const attemptsByClient = new WeakMap();
export function keyAttemptsFor(client) {
  if (!attemptsByClient.has(client)) {
    let entries = new Map();
    const listeners = new Set();
    attemptsByClient.set(client, {
      read: (scope) => entries.get(scope),
      getSnapshot: () => entries,
      write(scope, value) {
        entries = new Map(entries);
        if (value) entries.set(scope, value);
        else entries.delete(scope);
        listeners.forEach((listener) => listener());
      },
      subscribe(listener) {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
    });
  }
  return attemptsByClient.get(client);
}

export function useUnconfirmedKeyReceipt(orgId, gatewayId) {
  const { subscribe, getSnapshot } = keyAttemptsFor(useQueryClient());
  const attempts = useSyncExternalStore(subscribe, getSnapshot);
  return useCallback(
    (app, server) => {
      if (
        !orgId ||
        !gatewayId ||
        !server.server_id ||
        !server.catalog_ref ||
        !server.provider
      )
        return false;
      const method = {
        orgId,
        gatewayId,
        appId: app.id,
        providerId: server.provider,
      };
      const add = attempts.get(keyAttemptScope(method));
      const repair = attempts.get(
        keyAttemptScope({
          ...method,
          serverId: server.server_id,
          catalogRef: server.catalog_ref,
        }),
      );
      return [add, repair].some(
        (entry) =>
          entry?.state === "unconfirmed" &&
          entry.serverId === server.server_id &&
          entry.catalogRef === server.catalog_ref,
      );
    },
    [attempts, orgId, gatewayId],
  );
}

const sameApp = (entry, { orgId, gatewayId, appId }) =>
  entry.state === "unconfirmed" &&
  String(entry.orgId) === String(orgId) &&
  entry.gatewayId === gatewayId &&
  entry.appId === appId;

// The receipt sentence belongs to the visit that made the attempt. Once that
// visit ends, later visits keep only the blocker.
export function acknowledgeKeyReceipts(client, { orgId, gatewayId, appId }) {
  if (!appId) return;
  const attempts = keyAttemptsFor(client);
  for (const [scope, entry] of attempts.getSnapshot()) {
    if (!entry.dismissed && sameApp(entry, { orgId, gatewayId, appId }))
      attempts.write(scope, { ...entry, dismissed: true });
  }
}

export function useKeyReceiptPending({ orgId, gatewayId, appId }) {
  const { subscribe, getSnapshot } = keyAttemptsFor(useQueryClient());
  const attempts = useSyncExternalStore(subscribe, getSnapshot);
  return [...attempts.values()].some(
    (entry) => !entry.dismissed && sameApp(entry, { orgId, gatewayId, appId }),
  );
}

export function clearRemovedKeyReceipts(
  client,
  { orgId, gatewayId, appId, serverIds },
) {
  const attempts = keyAttemptsFor(client);
  for (const [scope, entry] of attempts.getSnapshot()) {
    if (
      sameApp(entry, { orgId, gatewayId, appId }) &&
      serverIds.includes(entry.serverId)
    ) {
      attempts.write(scope, null);
    }
  }
}
