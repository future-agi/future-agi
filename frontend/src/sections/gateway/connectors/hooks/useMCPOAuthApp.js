import { useLayoutEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { useOrganization } from "src/contexts/OrganizationContext";
import { refreshGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { CATALOG_QUERY_KEY } from "./useConnectorCatalog";
import { MY_CONNECTIONS_QUERY_KEY } from "./useMyConnections";
import { withOAuthSwitchRead } from "./useMCPSwitch";

const route = (appId) =>
  apiPath("/agentcc/connectors/apps/{app_id}/oauth/", { app_id: appId });

const READ_FAILED = "Setup read was not confirmed";
const REQUEST = { timeout: 30000, _retry: true };
const WRITE_REFUSALS = new Set([
  "connector_mcp_turn_on_not_allowed",
  // A typed discovery refusal occurs before storage or vendor registration.
  "discovery_failed",
  "dcr_unavailable",
  "manual_client_unavailable",
  "oauth_configuration_refused",
  "registration_host_changed",
  "app_registration_off",
  // The vendor's own refusals: nothing was saved.
  "oauth_client_unavailable",
  "redirect_not_accepted",
  "vendor_busy",
]);

// Only safe configuration facts enter the cache. Neither the submitted host
// nor raw request/response/error objects are part of the setup read contract.
function configuration(result, source) {
  if (typeof result?.configured !== "boolean") throw new Error(READ_FAILED);
  return {
    configured: result.configured,
    mode: ["shared", "per_user"].includes(result.mode) ? result.mode : null,
    registration: ["manual", "dcr"].includes(result.registration)
      ? result.registration
      : null,
    app_registration_off: result.app_registration_off === true,
    redirect_uri: redirectUri(result.redirect_uri),
    version: Number.isInteger(result.version) ? result.version : null,
    gateway_synced:
      typeof result.gateway_synced === "boolean" ? result.gateway_synced : null,
    source,
  };
}

function redirectUri(value) {
  if (typeof value !== "string" || !value) return null;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) &&
      !url.username &&
      !url.password
      ? value
      : null;
  } catch {
    return null;
  }
}

const apiCodeOf = (error) => error?.code ?? error?.response?.data?.code;

// Whether the vendor was only too busy to describe its sign-in: its address
// and certificate are then no question.
export const vendorBusy = (error) => apiCodeOf(error) === "vendor_busy";

function writeRefusal(error) {
  const apiCode = apiCodeOf(error);
  if (WRITE_REFUSALS.has(apiCode)) return apiCode;
  const status = error?.statusCode ?? error?.response?.status;
  if (status === 401 || status === 403) return "forbidden";
  if (
    Number.isInteger(status) &&
    status >= 400 &&
    status < 500 &&
    status !== 408
  )
    return "refused";
  return "unknown";
}

// The current GET is app-scoped, but a selected provider still needs a fresh
// read of that app. Write locks and negative receipts are app-wide: the API
// configures one setup slot per org/app, regardless of the selected provider.
export function useMCPOAuthApp(appId, { enabled = true, providerId } = {}) {
  const { currentOrganizationId } = useOrganization();
  const latestOrg = useRef(currentOrganizationId);
  useLayoutEffect(() => {
    latestOrg.current = currentOrganizationId;
  }, [currentOrganizationId]);
  const queryClient = useQueryClient();
  const queryKey = [
    "gateway-mcp-oauth-app",
    currentOrganizationId,
    appId,
    providerId,
  ];
  const evidenceKey = [
    "gateway-mcp-oauth-write-evidence",
    currentOrganizationId,
    appId,
  ];
  const { data: evidence } = useQuery({
    queryKey: evidenceKey,
    enabled: false,
    gcTime: Infinity,
  });
  const query = useQuery({
    queryKey,
    queryFn: async ({ signal }) => {
      try {
        const { data } = await axios.get(route(appId), {
          signal,
          timeout: REQUEST.timeout,
        });
        const setup = configuration(data?.result, "read");
        if (setup.configured && !signal.aborted) {
          const previous = queryClient.getQueryData(evidenceKey);
          // A reported sync failure stays blocking across refreshes without
          // authority. Only a positive report for its own revision resolves it.
          if (setup.gateway_synced === false && !previous?.negative) {
            queryClient.setQueryData(evidenceKey, {
              ...previous,
              negative: true,
              negativeVersion: setup.version,
            });
          } else if (
            setup.gateway_synced === true &&
            previous?.negativeVersion != null &&
            setup.version === previous.negativeVersion
          ) {
            queryClient.setQueryData(evidenceKey, {
              ...previous,
              negative: false,
              negativeVersion: null,
            });
          }
        }
        return setup;
      } catch {
        // Don't retain a server error, a request object, or an echoed value.
        throw new Error(READ_FAILED);
      }
    },
    staleTime: 0,
    retry: false,
    refetchOnReconnect: false,
    refetchOnWindowFocus: false,
    enabled,
    meta: { errorHandled: true },
  });
  const remember = (next) =>
    queryClient.setQueryData(evidenceKey, (prev) => ({ ...prev, ...next }));
  const refreshing = useRef(false);
  const checkAgain = async ({ afterRemoval = false } = {}) => {
    if (
      refreshing.current ||
      (!afterRemoval && queryClient.isFetching({ queryKey, exact: true }))
    )
      return false;
    refreshing.current = true;
    try {
      if (afterRemoval)
        await queryClient.cancelQueries({ queryKey, exact: true });
      const result = await query.refetch({ throwOnError: true });
      if (!result.isSuccess) return false;
      const previous = queryClient.getQueryData(evidenceKey);
      if (previous?.write === "unknown") remember({ write: null });
      if (afterRemoval && result.data.configured === false)
        remember({ negative: false, negativeVersion: null });
      return true;
    } catch {
      // A failed or canceled refetch is not evidence, even if the observer
      // still holds an older successful response.
      return false;
    } finally {
      refreshing.current = false;
    }
  };
  const refreshStartFacts = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: CATALOG_QUERY_KEY }),
      queryClient.invalidateQueries({ queryKey: MY_CONNECTIONS_QUERY_KEY }),
    ]);
  const discover = async (body) => {
    const target = apiPath(
      "/agentcc/connectors/apps/{app_id}/oauth/discovery/",
      {
        app_id: appId,
      },
    );
    const { data } = await axios.post(target, body, REQUEST);
    const result = data?.result;
    if (typeof result?.dcr_supported !== "boolean")
      throw new Error(READ_FAILED);
    return {
      dcr_supported: result.dcr_supported,
      registration_host:
        typeof result.registration_host === "string"
          ? result.registration_host.trim()
          : "",
    };
  };
  const save = async (body, mcp) => {
    if (queryClient.getQueryData(evidenceKey)?.write)
      return { outcome: "busy" };
    remember({ write: "saving", forbidden: false });
    let result;
    try {
      const { data } = await axios.post(route(appId), body, REQUEST);
      result = configuration(data?.result, "write");
      if (!result.configured) throw new Error(READ_FAILED);
    } catch (error) {
      const outcome = writeRefusal(error);
      remember({
        write: outcome === "unknown" ? "unknown" : null,
        forbidden: ["connector_mcp_turn_on_not_allowed", "forbidden"].includes(
          outcome,
        )
          ? outcome
          : null,
      });
      return { outcome };
    }
    // Supersede any setup read already in flight when the write completed.
    await queryClient.cancelQueries({ queryKey });
    queryClient.setQueryData(queryKey, result);
    remember({
      write: null,
      ...(result.gateway_synced !== null && {
        negativeVersion: result.gateway_synced ? null : result.version,
        negative: !result.gateway_synced,
      }),
    });
    if (latestOrg.current === currentOrganizationId) {
      // The write does not update the saved switch in the read cache. Refresh
      // the organization setting, gateway status and offers independently.
      void Promise.allSettled([
        refreshStartFacts(),
        withOAuthSwitchRead(queryClient, currentOrganizationId, mcp, () =>
          refreshGatewayConfig(queryClient, ["agentcc-mcp-status"]),
        ),
      ]);
    }
    return { outcome: "configured" };
  };
  const currentSetup = query.data;
  const versionMatches =
    evidence?.negativeVersion != null &&
    currentSetup?.version === evidence.negativeVersion;
  const syncState =
    currentSetup?.gateway_synced === false &&
    (currentSetup.source === "write" || versionMatches || !evidence?.negative)
      ? "waiting"
      : evidence?.negative &&
          !(versionMatches && currentSetup?.gateway_synced === true)
        ? "unresolved"
        : null;
  return {
    ...query,
    writeState: evidence?.write,
    forbidden: evidence?.forbidden,
    syncState,
    checkAgain,
    refreshStartFacts,
    discover,
    save,
  };
}
