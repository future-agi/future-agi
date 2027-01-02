import { useCallback, useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";

import {
  useMCPReleaseFeatures,
  useMCPReleaseGuard,
} from "../../mcp/hooks/useMCPReleaseFeatures";
import {
  GATEWAY_CONFIG_QUERY_KEY,
  markMCPOnFromSave,
} from "../../providers/hooks/gatewayConfigCache";
import { refreshGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { credentialRequestBody } from "../connect-request";
import { clearRemovedKeyReceipts } from "../key-attempts";
import { serverDisconnectTarget } from "../connect-flow";
import {
  beginRemovalHold,
  REMOVAL_NOT_SENT,
  settleRemovalHold,
  useRemovalHolds,
} from "../removal-hold";
import { CATALOG_QUERY_KEY } from "./connectorCatalogQueryKey";
import { ACCOUNT_TOOLS_QUERY_KEY } from "./useAccountTools";
import { isGatewayControlHidden } from "../../shell/page-status";
import { MY_CONNECTIONS_QUERY_KEY } from "./useMyConnections";
import { MANAGED_MCP_QUERY_KEY } from "./useManagedMcp";
import { recordAppliedCatalogAdd } from "./useAppliedCatalogReadiness";
import { withOAuthSwitchRead } from "./useMCPSwitch";
import { mcpSwitch } from "../mcp-turn-on";
import { registerCatalogHostSelectors } from "../tool-router-client";

// The connector catalog API and the MCP credential vault. The
// page reads every app the org can add or has added in one list and filters
// it in the browser, so search, categories and the Connected view answer at
// once and agree with each other.
export { CATALOG_QUERY_KEY };

const PAGE_SIZE = 200; // the API's largest page
const MAX_PAGES = 50;
const CATALOG_PAGE_CONCURRENCY = 6;

async function fetchCatalog({ onPartial, signal } = {}) {
  const fetchPage = async (page) => {
    const config = { params: { limit: PAGE_SIZE, page } };
    if (signal) config.signal = signal;
    const { data } = await axios.get(endpoints.gateway.connectorCatalog, config);
    return data;
  };

  const first = await fetchPage(1);
  if (signal?.aborted) {
    return { apps: [], catalog: first.catalog || null };
  }
  const apps = [...(first.results || [])];
  let catalog = first.catalog || null;
  registerCatalogHostSelectors(apps);

  if (!first.next) {
    return { apps, catalog, _partial: false };
  }

  // Render page 1 immediately so the connectors grid clears "Loading apps..."
  // as soon as the first page returns, then append pages 2..N progressively.
  onPartial?.({ apps: [...apps], catalog, _partial: true });

  const totalPages = Number.isInteger(first.total_pages)
    ? Math.min(first.total_pages, MAX_PAGES)
    : 1;

  if (totalPages > 1) {
    // Fetch remaining catalog pages in bounded parallel batches while preserving
    // exact page order and emitting progressive snapshots after each batch.
    const remainingPages = [];
    for (let p = 2; p <= totalPages; p += 1) remainingPages.push(p);

    for (let i = 0; i < remainingPages.length; i += CATALOG_PAGE_CONCURRENCY) {
      if (signal?.aborted) break;
      const batch = remainingPages.slice(i, i + CATALOG_PAGE_CONCURRENCY);
      const responses = await Promise.all(batch.map((p) => fetchPage(p)));
      if (signal?.aborted) break;
      for (const data of responses) {
        const pageApps = data.results || [];
        apps.push(...pageApps);
        registerCatalogHostSelectors(pageApps);
        catalog = data.catalog || catalog;
      }
      if (i + CATALOG_PAGE_CONCURRENCY < remainingPages.length) {
        onPartial?.({ apps: [...apps], catalog, _partial: true });
      }
    }
    return { apps, catalog, _partial: false };
  }

  // Fallback for cursor-only responses that omit `total_pages`.
  for (let page = 2; page <= MAX_PAGES; page += 1) {
    if (signal?.aborted) break;
    const data = await fetchPage(page);
    if (signal?.aborted) break;
    const pageApps = data.results || [];
    apps.push(...pageApps);
    registerCatalogHostSelectors(pageApps);
    catalog = data.catalog || catalog;
    if (!data.next || (Number.isInteger(data.total_pages) && page >= data.total_pages)) break;
    onPartial?.({ apps: [...apps], catalog, _partial: true });
  }
  return { apps, catalog, _partial: false };
}

// `enabled` false holds the read (the page sets it while the deployment
// runs with MCP off, when there is no app to connect).
export function useConnectorCatalog({
  enabled = true,
  gatewayId,
  orgId,
  viewerId,
  upstreamOAuth = false,
  k2Apps = false,
} = {}) {
  const queryClient = useQueryClient();
  const features = useMCPReleaseFeatures(gatewayId);
  // Read whenever the catalog is shown (also while the status loads or
  // fails, as v1.56 did); a catalog switch that is off holds the read.
  const catalog = features.shown?.catalog ?? features.catalog;
  const requireFeature = useMCPReleaseGuard(gatewayId);
  const queryKey = [
    ...CATALOG_QUERY_KEY,
    gatewayId,
    catalog,
    upstreamOAuth,
    k2Apps,
    ...(orgId || viewerId ? [orgId, viewerId] : []),
  ];
  const keySig = JSON.stringify(queryKey);
  const [progressive, setProgressive] = useState(null);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  useEffect(() => {
    setProgressive(null);
  }, [keySig]);

  const query = useQuery({
    // A capability change must not reuse a catalogue fetched while a feature was ON.
    queryKey,
    queryFn: async ({ signal }) => {
      requireFeature("catalog", { read: true });
      const existing = queryClient.getQueryData(queryKey);
      const hasCompleteCatalog = Boolean(existing && !existing._partial);
      const result = await fetchCatalog({
        signal,
        onPartial: hasCompleteCatalog
          ? undefined
          : (snapshot) => {
              if (signal?.aborted) return;
              // Push partial page snapshots straight into React Query's cache so
              // all mounted observers (including across React 18 StrictMode
              // double-mounts or deduped queryFn calls) render page 1 immediately
              // and keep search usable while pages 2..N stream in.
              queryClient.setQueryData(queryKey, snapshot);
              if (mountedRef.current) {
                setProgressive({ keySig, data: snapshot });
              }
            },
      });
      if (mountedRef.current && !signal?.aborted) {
        setProgressive(null);
      }
      return result;
    },
    staleTime: 30_000,
    enabled: enabled && catalog,
  });

  if (!catalog || !enabled) {
    return { ...query, data: undefined, isLoadingMore: false, isComplete: false };
  }
  const partialData =
    progressive && progressive.keySig === keySig ? progressive.data : undefined;
  const data = query.data ?? partialData;
  const isPartial = Boolean(data?._partial) || Boolean(partialData && !query.data);
  return {
    ...query,
    data,
    isLoading: query.isLoading && !data,
    isLoadingMore: Boolean(isPartial && query.isFetching),
    isComplete: Boolean(query.data && !query.data._partial),
  };
}

// Server-side catalog search while remaining pages 2..N are still streaming in,
// so users can search the entire catalog immediately from page 1 without waiting
// for the final catalog page to arrive.
export function useConnectorCatalogSearch({
  enabled = true,
  search = "",
  gatewayId,
  orgId,
  viewerId,
  upstreamOAuth = false,
  k2Apps = false,
} = {}) {
  const trimmed = String(search || "").trim();
  const [debounced, setDebounced] = useState(trimmed);
  useEffect(() => {
    if (!trimmed) {
      setDebounced("");
      return undefined;
    }
    const timer = window.setTimeout(() => setDebounced(trimmed), 150);
    return () => window.clearTimeout(timer);
  }, [trimmed]);

  return useQuery({
    queryKey: [
      ...CATALOG_QUERY_KEY,
      "search",
      debounced,
      gatewayId,
      upstreamOAuth,
      k2Apps,
      ...(orgId || viewerId ? [orgId, viewerId] : []),
    ],
    queryFn: async ({ signal }) => {
      const config = { params: { limit: PAGE_SIZE, page: 1, q: debounced } };
      if (signal) config.signal = signal;
      const { data } = await axios.get(endpoints.gateway.connectorCatalog, config);
      const apps = data.results || [];
      registerCatalogHostSelectors(apps);
      return { apps, catalog: data.catalog || null };
    },
    enabled: Boolean(enabled && debounced),
    staleTime: 15_000,
  });
}

// `awaitMCP`: the caller settles only once the organization's saved MCP
// setting and the MCP status are read again too. An add may turn MCP on, so
// it waits; a removal or a stored key never does, so they read both again
// without waiting.
function useRefreshInventories({ awaitMCP = false } = {}) {
  const queryClient = useQueryClient();
  return useCallback(async () => {
    const queryKeys = [
      CATALOG_QUERY_KEY,
      MY_CONNECTIONS_QUERY_KEY,
      MANAGED_MCP_QUERY_KEY,
    ];
    // Invalidation alone reuses an in-flight first read with no cached data.
    // Cancel every key variant before starting fresh post-mutation reads.
    await Promise.all(
      queryKeys.map((queryKey) => queryClient.cancelQueries({ queryKey })),
    );
    // Both inventories describe the same servers/accounts. Await active
    // refetches before callers report completion.
    await Promise.all(
      queryKeys.map((queryKey) => queryClient.invalidateQueries({ queryKey })),
    );
    const mcpRead = refreshGatewayConfig(queryClient, ["agentcc-mcp-status"]);
    if (awaitMCP) await mcpRead;
  }, [queryClient, awaitMCP]);
}

// Reads the catalog and the person's own accounts again, as after a change
// made elsewhere (a sign-in that finished in another page).
export function useRefreshConnectorState() {
  return useRefreshInventories();
}

// Explicit recovery uses only existing reads. These can check eligibility,
// not confirm an operation's gateway push.
export function useRefreshRemovalState() {
  const queryClient = useQueryClient();
  return useCallback(
    async ({ orgId, appId }) => {
      const keys = [
        CATALOG_QUERY_KEY,
        MY_CONNECTIONS_QUERY_KEY,
        MANAGED_MCP_QUERY_KEY,
        ["gateway-mcp-oauth-app", orgId, appId],
        ["agentcc-mcp-status"],
      ];
      await Promise.all(
        keys.map((queryKey) => queryClient.cancelQueries({ queryKey })),
      );
      await Promise.all([
        ...keys.map((queryKey) => queryClient.invalidateQueries({ queryKey })),
        refreshGatewayConfig(queryClient),
      ]);
    },
    [queryClient],
  );
}

// POST apps/{app}/add/ with an addRequestBody body, which carries the typed
// key; the result names the server and says its key is stored. Not
// a React Query mutation on purpose, as useStoreConnectorKey: a mutation
// keeps its variables (the key) and its error (a refusal may repeat the key)
// in the query client's cache; this keeps them only for the request.
export function useAddConnector(gatewayId, onResult) {
  const queryClient = useQueryClient();
  const { currentOrganizationId } = useOrganization();
  const requireFeature = useMCPReleaseGuard(gatewayId);
  const [isPending, setPending] = useState(false);
  const submit = useSubmitAdd(gatewayId, onResult, setPending);
  const add = useCallback(
    async (appId, body) => {
      requireFeature("catalogConnect");
      setPending(true);
      // A saved-off switch stays off until the config is read again after
      // this add; neither the receipt nor a cache update can turn it on.
      const config = queryClient.getQueryState([
        GATEWAY_CONFIG_QUERY_KEY,
        gatewayId,
      ]);
      const previous =
        config?.status === "success" && !config.isInvalidated
          ? mcpSwitch({ data: config.data })
          : null;
      return withOAuthSwitchRead(
        queryClient,
        currentOrganizationId,
        previous,
        () => submit(appId, body),
      );
    },
    [queryClient, requireFeature, currentOrganizationId, gatewayId, submit],
  );
  return { add, isPending };
}

function useSubmitAdd(gatewayId, onResult, setPending) {
  const queryClient = useQueryClient();
  const { currentOrganizationId } = useOrganization();
  const refresh = useRefreshInventories({ awaitMCP: true });
  return useCallback(
    async (appId, body) => {
      if (typeof endpoints.gateway?.connectorAdd !== "function") {
        throw new Error("Connector catalog routes are not available on this deployment.");
      }
      try {
        const { data } = await axios.post(
          endpoints.gateway.connectorAdd(appId),
          body,
        );
        const result = data?.result ?? null;
        // Record the write outcome before refreshing inventory; a saved row
        // alone cannot establish whether this write reached the gateway.
        onResult?.(result);
        // Reflect the saved switch before the inventories are read again.
        await markMCPOnFromSave(queryClient, result);
        recordAppliedCatalogAdd(
          queryClient,
          {
            orgId: currentOrganizationId,
            gatewayId,
            appId,
            providerId: body.provider,
          },
          result,
        );
        return result;
      } finally {
        try {
          await refresh();
        } finally {
          setPending(false);
        }
      }
    },
    [
      queryClient,
      refresh,
      currentOrganizationId,
      gatewayId,
      onResult,
      setPending,
    ],
  );
}

// A removal can evict only the affected tools in the initiating scope.
// Holds serialize IDs as strings; the query keys use the context's raw IDs.
function forgetAccountTools(queryClient, orgId, viewerId, serverIds) {
  if (orgId == null || viewerId == null) return;
  const affected = new Set(serverIds);
  queryClient.removeQueries({
    queryKey: [ACCOUNT_TOOLS_QUERY_KEY],
    predicate: ({ queryKey: [, org, viewer, server] }) =>
      String(org) === String(orgId) &&
      String(viewer) === String(viewerId) &&
      affected.has(server),
  });
}

// DELETE apps/{app}/add/: removes the app's servers and virtual servers and
// revokes their stored keys.
export function useRemoveConnector(gatewayId) {
  const requireFeature = useMCPReleaseGuard(gatewayId);
  const refresh = useRefreshRemovalState();
  const queryClient = useQueryClient();
  const scope = useRemovalHolds();
  const latest = useRef(scope);
  latest.current = scope;
  return useMutation({
    retry: false,
    // Never queue an offline removal to be sent after the user leaves.
    networkMode: "always",
    mutationFn: async ({
      appId,
      actionClass = "everyone",
      serverIds = [],
      orgId = scope.orgId,
      viewer = scope.viewer,
    }) => {
      requireFeature("catalogConnect");
      if (latest.current.orgId !== orgId || latest.current.viewer !== viewer) {
        throw new Error(REMOVAL_NOT_SENT);
      }
      const hold = beginRemovalHold({
        orgId,
        appSlug: appId,
        viewer,
        actionClass,
        serverIds,
      });
      if (!hold) throw new Error(REMOVAL_NOT_SENT);
      if (typeof endpoints.gateway?.connectorAdd !== "function") {
        settleRemovalHold(hold, {
          error: new Error(
            "Connector catalog routes are not available on this deployment.",
          ),
        });
        throw new Error(
          "Connector catalog routes are not available on this deployment.",
        );
      }
      try {
        const { data } = await axios.delete(
          endpoints.gateway.connectorAdd(appId),
          {
            headers: { "X-Organization-Id": orgId },
            // The shared 401 interceptor must not replay this request either.
            _retry: true,
            _sharedRetry: true,
          },
        );
        const outcome = settleRemovalHold(hold, { data });
        if (outcome !== "removed") return undefined;
        const removedServers = Array.isArray(data?.result?.removed_servers)
          ? data.result.removed_servers
          : [];
        clearRemovedKeyReceipts(queryClient, {
          orgId,
          gatewayId,
          appId,
          serverIds: removedServers,
        });
        forgetAccountTools(queryClient, orgId, viewer, removedServers);
        return data.result;
      } catch (error) {
        settleRemovalHold(hold, { error });
        throw error;
      } finally {
        // A follow-up read failure cannot turn a sent request into a refusal.
        await refresh({ orgId, appId }).catch(() => {});
      }
    },
  });
}

// Stores a shared key in the vault. Not a React Query mutation on purpose:
// a mutation keeps its variables, the key included, in the query client's
// cache; this keeps the key only for the length of the request.
export function useStoreConnectorKey(gatewayId, onResult) {
  const requireFeature = useMCPReleaseGuard(gatewayId);
  const refresh = useRefreshInventories();
  const [isPending, setPending] = useState(false);
  const store = useCallback(
    async (serverId, credential, value) => {
      requireFeature("catalogConnect");
      setPending(true);
      try {
        const { data } = await axios.post(
          endpoints.gateway.mcpCredentials,
          credentialRequestBody(serverId, credential, value),
        );
        onResult?.(data.result);
        return data.result;
      } finally {
        try {
          await refresh();
        } finally {
          setPending(false);
        }
      }
    },
    [refresh, requireFeature, onResult],
  );
  return { store, isPending };
}

// DELETE a sign-in account at the URL the API named for it, which the page
// has checked lies on the API's own sign-in path (connect-flow.js
// connectTarget): revokes the gateway's access to that account.
export function useDisconnectAccount() {
  const refresh = useRefreshInventories();
  const queryClient = useQueryClient();
  const { currentOrganizationId } = useOrganization();
  const { user } = useSafeAuthContext();
  return useMutation({
    mutationFn: async ({ url }) => {
      const { data } = await axios.delete(url);
      const result = data?.status === true ? data.result : undefined;
      if (
        result?.disconnected === true &&
        serverDisconnectTarget(url, result.server_id)
      ) {
        forgetAccountTools(queryClient, currentOrganizationId, user?.id, [
          result.server_id,
        ]);
      }
      return result;
    },
    onSettled: refresh,
  });
}

const MEMBER_RECHECK_MS = 30_000;

// An open Member drawer rechecks as one unit. No stale start or account
// tools should survive while only one of its inventories has returned.
export function useMemberConnectionCheck({
  scope,
  enabled,
  catalogRead,
  ownRead,
  oauthRead,
  configured,
}) {
  const inputs = useRef(null);
  inputs.current = { catalogRead, ownRead, oauthRead, configured };
  const inFlight = useRef(null);
  const [check, setCheck] = useState(null);
  // Revalidate a displayed setup, not a blank drawer's own setup read. Once
  // this visit has seen a setup, keep checking even if it stops being listed.
  const active =
    enabled && (configured || (check?.scope === scope && check.wasConfigured));
  if (check && (!active || check.scope !== scope)) setCheck(null);
  const recheck = useCallback(async () => {
    if (!active || inFlight.current?.scope === scope) return;
    const attempt = { scope };
    inFlight.current = attempt;
    const previous = inputs.current;
    setCheck((old) => ({
      scope,
      checking: true,
      wasConfigured:
        previous.configured || (old?.scope === scope && old.wasConfigured),
    }));
    try {
      const reads = [
        previous.catalogRead,
        previous.ownRead,
        previous.oauthRead,
      ].filter(Boolean);
      const results = await Promise.all(
        reads.map((read) => read.refetch({ cancelRefetch: false })),
      );
      if (inFlight.current !== attempt) return;
      setCheck((old) => ({
        ...old,
        checking: false,
        failed: results.some((result) => result.isError),
      }));
    } catch {
      if (inFlight.current !== attempt) return;
      setCheck((old) => ({ ...old, checking: false, failed: true }));
    } finally {
      if (inFlight.current === attempt) inFlight.current = null;
    }
  }, [active, scope]);
  useEffect(() => {
    if (!active) return undefined;
    const foreground = () => {
      if (document.visibilityState !== "hidden") recheck();
    };
    foreground();
    window.addEventListener("focus", foreground);
    document.addEventListener("visibilitychange", foreground);
    const interval = window.setInterval(foreground, MEMBER_RECHECK_MS);
    return () => {
      inFlight.current = null;
      window.removeEventListener("focus", foreground);
      document.removeEventListener("visibilitychange", foreground);
      window.clearInterval(interval);
    };
  }, [active, recheck]);
  const current = check?.scope === scope ? check : null;
  return {
    checking:
      active &&
      (!current ||
        current.checking ||
        catalogRead.isFetching ||
        ownRead?.isFetching ||
        oauthRead?.isFetching),
    failed:
      active &&
      (current?.failed ||
        catalogRead.isError ||
        ownRead?.isError ||
        oauthRead?.isError),
    wasConfigured: current?.wasConfigured,
    recheck,
  };
}

export function useUpdateConnectionScope() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ appId, connectionScope }) => {
      if (
        isGatewayControlHidden("connectorConnection") ||
        typeof endpoints.gateway?.connectorConnection !== "function"
      ) {
        throw new Error(
          "Connector connection routes are not available on this deployment.",
        );
      }
      const { data } = await axios.patch(
        endpoints.gateway.connectorConnection(appId),
        { connection_scope: connectionScope },
      );
      return data?.result || data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: CATALOG_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: MY_CONNECTIONS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: MANAGED_MCP_QUERY_KEY });
    },
  });
}
