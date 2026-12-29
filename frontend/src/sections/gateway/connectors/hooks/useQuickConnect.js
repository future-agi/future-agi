import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";

import { useMCPReleaseGuard } from "../../mcp/hooks/useMCPReleaseFeatures";
import { markMCPOnFromSave } from "../../providers/hooks/gatewayConfigCache";
import { refreshGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import {
  authorizeTarget,
  deriveQuickConnectUrl,
  openSignIn,
} from "../connect-flow";
import { defaultConnectionScope } from "../connection-scope";
import { markSignInResume } from "../signin-result";
import { recordAppliedCatalogAdd } from "./useAppliedCatalogReadiness";
import { CATALOG_QUERY_KEY } from "./useConnectorCatalog";
import { MANAGED_MCP_QUERY_KEY } from "./useManagedMcp";
import { MY_CONNECTIONS_QUERY_KEY } from "./useMyConnections";

function unwrapQuickConnectResult(data) {
  if (!data || typeof data !== "object") return null;
  if (
    data.result &&
    typeof data.result === "object" &&
    !Array.isArray(data.result)
  ) {
    return data.result;
  }
  return data;
}

function quickConnectErrorText(err, appName) {
  const status = err?.statusCode ?? err?.response?.status;
  const code = err?.code ?? err?.response?.data?.code;
  const detail =
    err?.message ??
    err?.response?.data?.message ??
    err?.response?.data?.detail;
  if (status === 401 || status === 403 || code === "permission_denied") {
    return "An Owner or Admin is needed to connect this app.";
  }
  if (status === 429) {
    return `Too many connection attempts for ${appName}. Wait a moment and try again.`;
  }
  if (typeof detail === "string" && detail.trim()) {
    return detail.trim();
  }
  return `Could not connect ${appName}. Try again or open details.`;
}

// 1-Click Quick-Connect hook calling POST /agentcc/connectors/apps/<id>/quick-connect/
// with `withCredentials: true` so the backend's `__Host-` OAuth state cookie is
// stored cleanly before following `authorize_url`.
export function useQuickConnect(
  gatewayId,
  { onConnected, onRequiresInput, onError } = {},
) {
  const queryClient = useQueryClient();
  const { currentOrganizationId: orgId } = useOrganization();
  const { user } = useSafeAuthContext();
  const viewerId = user?.id;
  const requireFeature = useMCPReleaseGuard(gatewayId);

  const [connectingAppId, setConnectingAppId] = useState(null);
  const [redirectingApp, setRedirectingApp] = useState(null);
  const [recentlyConnected, setRecentlyConnected] = useState(() => new Map());
  const inFlightRef = useRef(null);
  const callbacksRef = useRef({ onConnected, onRequiresInput, onError });
  callbacksRef.current = { onConnected, onRequiresInput, onError };

  // Clear local optimistic connection and redirect state when org or gateway changes.
  useEffect(() => {
    setRecentlyConnected((prev) => (prev.size ? new Map() : prev));
    setRedirectingApp(null);
    setConnectingAppId(null);
    inFlightRef.current = null;
  }, [orgId, gatewayId, viewerId]);

  // Clear branded OAuth transition overlay when returning via browser back/bfcache.
  useEffect(() => {
    const onPageShow = (event) => {
      if (!event?.persisted) return;
      inFlightRef.current = null;
      setConnectingAppId(null);
      setRedirectingApp(null);
    };
    window.addEventListener("pageshow", onPageShow);
    return () => window.removeEventListener("pageshow", onPageShow);
  }, []);

  const clearRecentlyConnected = useCallback((appId) => {
    setRecentlyConnected((prev) => {
      if (prev.size === 0) return prev;
      if (!appId) return new Map();
      if (!prev.has(appId)) return prev;
      const next = new Map(prev);
      next.delete(appId);
      return next;
    });
  }, []);

  const pruneConfirmedConnections = useCallback((confirmedAppIds) => {
    if (!confirmedAppIds || confirmedAppIds.size === 0) return;
    setRecentlyConnected((prev) => {
      if (prev.size === 0) return prev;
      let changed = false;
      const next = new Map(prev);
      for (const appId of prev.keys()) {
        if (confirmedAppIds.has(appId)) {
          next.delete(appId);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, []);

  const dismissRedirectOverlay = useCallback(() => {
    setRedirectingApp(null);
    setConnectingAppId(null);
    inFlightRef.current = null;
  }, []);

  const refreshAfterConnect = useCallback(async () => {
    const queryKeys = [
      CATALOG_QUERY_KEY,
      MY_CONNECTIONS_QUERY_KEY,
      MANAGED_MCP_QUERY_KEY,
    ];
    await Promise.all(
      queryKeys.map((queryKey) => queryClient.cancelQueries({ queryKey })),
    );
    await Promise.all(
      queryKeys.map((queryKey) => queryClient.invalidateQueries({ queryKey })),
    );
    await refreshGatewayConfig(queryClient, ["agentcc-mcp-status"]);
  }, [queryClient]);

  const quickConnect = useCallback(
    async (app, options = {}) => {
      if (!app?.id) return { status: "ignored" };
      if (inFlightRef.current === app.id) return { status: "busy" };

      const target = deriveQuickConnectUrl(app, endpoints.gateway?.connectorAdd);
      if (!target) {
        callbacksRef.current.onRequiresInput?.({ app, result: null });
        return { status: "requires_input", mode: "fallback" };
      }

      try {
        requireFeature("catalogConnect");
      } catch (err) {
        const message = quickConnectErrorText(err, app.name || app.id);
        callbacksRef.current.onError?.({ app, message, error: err });
        return { status: "error", message };
      }

      // Send provider_id ONLY when the user explicitly picked a method so the
      // backend's 1-click / API-key fallback stays active.
      const explicitProviderId =
        typeof options.providerId === "string" && options.providerId.trim()
          ? options.providerId.trim()
          : undefined;
      const scope = options.scope || defaultConnectionScope(app.id);
      const returnTo =
        options.returnTo ||
        (typeof window !== "undefined"
          ? `${window.location.pathname}${window.location.search}`
          : undefined);

      const payload = {
        ...(explicitProviderId ? { provider_id: explicitProviderId } : {}),
        ...(scope ? { scope } : {}),
        ...(options.urlVariables && Object.keys(options.urlVariables).length
          ? { url_variables: options.urlVariables }
          : {}),
        ...(returnTo ? { return_to: returnTo } : {}),
      };

      inFlightRef.current = app.id;
      setConnectingAppId(app.id);
      let navigating = false;

      try {
        const { data } = await axios.post(target, payload, {
          withCredentials: true,
        });
        const result = unwrapQuickConnectResult(data);
        if (!result || typeof result !== "object") {
          callbacksRef.current.onRequiresInput?.({ app, result: null });
          return { status: "requires_input", mode: "fallback" };
        }

        if (result.status === "redirect") {
          const authUrl = authorizeTarget(result.authorize_url);
          if (!authUrl) {
            const message =
              "The sign-in page returned by the server could not be opened.";
            callbacksRef.current.onError?.({ app, message });
            return { status: "error", message };
          }
          // Back-button resume marker MUST reflect server-chosen scope and
          // provider_id rather than the client's requested values.
          const resolvedProviderId =
            result.provider_id ?? explicitProviderId ?? "";
          const resolvedScope = result.scope ?? scope;
          const methodScope = JSON.stringify([
            resolvedProviderId,
            result.server_id || app.id,
            resolvedScope === "workspace" || resolvedScope === "shared"
              ? "shared"
              : "user",
          ]);
          markSignInResume({
            orgId,
            viewerId,
            appId: app.id,
            methodScope,
          });
          navigating = true;
          setRedirectingApp({ app, authorizeUrl: authUrl });
          openSignIn(authUrl);
          return { status: "redirect", result, authorizeUrl: authUrl };
        }

        if (result.status === "connected") {
          const gatewaySynced = result.gateway_synced !== false;
          setRecentlyConnected((prev) => {
            const next = new Map(prev);
            next.set(app.id, {
              serverId: result.server_id || app.id,
              toolsCount: Number.isFinite(result.tools_count)
                ? result.tools_count
                : null,
              mcpUrl: result.mcp_url || null,
              mode: result.mode || "instant",
              scope: result.scope || scope,
              gatewaySynced,
              gatewayWarning: result.gateway_warning || null,
            });
            return next;
          });

          await markMCPOnFromSave(queryClient, {
            ...result,
            mcp_enabled: result.mcp_enabled !== false,
          });
          recordAppliedCatalogAdd(
            queryClient,
            {
              orgId,
              gatewayId,
              appId: app.id,
              providerId: result.provider_id || explicitProviderId || "",
            },
            {
              ...result,
              gateway_synced: gatewaySynced,
              server_id: result.server_id || app.id,
            },
          );
          await refreshAfterConnect().catch(() => {});
          callbacksRef.current.onConnected?.({
            app,
            result,
            scope: result.scope || scope,
            gatewaySynced,
          });
          return { status: "connected", result };
        }

        if (result.status === "requires_input") {
          callbacksRef.current.onRequiresInput?.({ app, result });
          return { status: "requires_input", result };
        }

        callbacksRef.current.onRequiresInput?.({ app, result });
        return { status: "requires_input", result };
      } catch (err) {
        const httpStatus = err?.statusCode ?? err?.response?.status;
        if (httpStatus === 404 || httpStatus === 405) {
          callbacksRef.current.onRequiresInput?.({ app, result: null });
          return { status: "requires_input", mode: "endpoint_unavailable" };
        }
        const message = quickConnectErrorText(err, app.name || app.id);
        callbacksRef.current.onError?.({ app, message, error: err });
        return { status: "error", message };
      } finally {
        if (inFlightRef.current === app.id) {
          inFlightRef.current = null;
        }
        if (!navigating) {
          setConnectingAppId((curr) => (curr === app.id ? null : curr));
        }
      }
    },
    [
      gatewayId,
      orgId,
      queryClient,
      refreshAfterConnect,
      requireFeature,
      viewerId,
    ],
  );

  return {
    quickConnect,
    connectingAppId,
    redirectingApp,
    dismissRedirectOverlay,
    recentlyConnected,
    clearRecentlyConnected,
    pruneConfirmedConnections,
  };
}
